"""OpenAI Images SDK-backed client-tool tests."""

import base64
import json
from collections.abc import Callable
from io import BytesIO

import httpx2
import pytest
from openai import AsyncOpenAI
from PIL import Image

from azents.core.enums import LLMProvider
from azents.core.openai_client_config import OpenAIResponsesClientConfig
from azents.engine.events.types import (
    ClientToolCallPayload,
    NativeArtifact,
    build_native_compat_key,
)
from azents.engine.run.types import FunctionToolError, FunctionToolResult
from azents.engine.tools.image_edit_references import PreparedImageUploads
from azents.engine.tools.openai_image_generation import (
    OPENAI_IMAGE_DEFAULT_MODEL,
    OpenAIImageGenerationExecutor,
    openai_images_client_factory,
    sanitize_image_tool_call,
)


def _image() -> bytes:
    image = Image.new("RGB", (2, 2), "blue")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _factory(
    transport: httpx2.MockTransport,
    *,
    base_url: str = "https://api.openai.com/v1",
    headers: dict[str, str] | None = None,
) -> Callable[[], AsyncOpenAI]:
    """Create an SDK client backed by an in-memory provider transport."""

    def create() -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="private-credential",
            base_url=base_url,
            default_headers=headers,
            http_client=httpx2.AsyncClient(transport=transport),
            max_retries=0,
        )

    return create


@pytest.mark.parametrize(
    ("provider", "base_url", "model"),
    [
        (LLMProvider.OPENAI, "https://api.openai.com/v1", "gpt-image-2.5-flare"),
        (
            LLMProvider.CHATGPT_OAUTH,
            "https://chatgpt.com/backend-api/codex",
            OPENAI_IMAGE_DEFAULT_MODEL,
        ),
    ],
)
async def test_generate_one_image_via_selected_endpoint_without_durable_base64(
    provider: LLMProvider,
    base_url: str,
    model: str,
) -> None:
    """Both credential modes use the SDK with model choice and account headers."""
    body = _image()
    encoded = base64.b64encode(body).decode()

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url == f"{base_url}/images/generations"
        assert request.headers["authorization"] == "Bearer private-credential"
        assert request.headers["chatgpt-account-id"] == "account-1"
        payload = json.loads(request.content)
        assert payload == {"model": model, "prompt": "Draw a blue square", "n": 1}
        return httpx2.Response(
            200, json={"created": 1, "data": [{"b64_json": encoded}]}
        )

    tool = OpenAIImageGenerationExecutor(
        provider=provider,
        model_identifier=model,
        client_factory=_factory(
            httpx2.MockTransport(respond),
            base_url=base_url,
            headers={"ChatGPT-Account-Id": "account-1"},
        ),
        refresh_credential=None,
    ).make_tool()

    result = await tool.handler('{"prompt":"Draw a blue square"}')

    assert isinstance(result, FunctionToolResult)
    assert result.output == []
    assert result.generated_files is not None
    assert len(result.generated_files) == 1
    assert result.generated_files[0].body == body
    assert encoded not in result.model_dump_json()


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        (LLMProvider.OPENAI, "https://api.openai.com/v1"),
        (LLMProvider.CHATGPT_OAUTH, "https://chatgpt.com/backend-api/codex"),
    ],
)
async def test_edit_uploads_references_in_order(
    provider: LLMProvider, base_url: str
) -> None:
    image = _image()
    jpeg_buffer = BytesIO()
    Image.new("RGB", (3, 3), "red").save(jpeg_buffer, format="JPEG")
    jpeg = jpeg_buffer.getvalue()
    png_b64 = base64.b64encode(image).decode()
    jpeg_b64 = base64.b64encode(jpeg).decode()
    calls: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(str(request.url))
        assert request.headers["authorization"] == "Bearer private-credential"
        if provider == LLMProvider.CHATGPT_OAUTH:
            assert request.headers["content-type"] == "application/json"
            assert request.headers["chatgpt-account-id"] == "account-1"
            assert json.loads(request.content) == {
                "model": OPENAI_IMAGE_DEFAULT_MODEL,
                "prompt": "Edit the first image",
                "n": 1,
                "images": [
                    {"image_url": f"data:image/png;base64,{png_b64}"},
                    {"image_url": f"data:image/jpeg;base64,{jpeg_b64}"},
                ],
            }
        else:
            assert request.headers["content-type"].startswith("multipart/form-data;")
            assert request.content.index(b"first.png") < request.content.index(
                b"second.jpg"
            )
            assert request.content.index(image) < request.content.index(jpeg)
        return httpx2.Response(
            200,
            json={
                "created": 1,
                "data": [{"b64_json": base64.b64encode(image).decode()}],
            },
        )

    async def load(paths: list[str], count: int | None) -> PreparedImageUploads:
        assert paths == ["exchange://target", "/workspace/reference.png"]
        assert count is None
        return PreparedImageUploads(
            [("first.png", image, "image/png"), ("second.jpg", jpeg, "image/jpeg")], ()
        )

    tool = OpenAIImageGenerationExecutor(
        provider=provider,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=_factory(
            httpx2.MockTransport(respond),
            base_url=base_url,
            headers={"ChatGPT-Account-Id": "account-1"},
        ),
        refresh_credential=None,
        load_references=load,
    ).make_tool()
    result = await tool.handler(
        json.dumps(
            {
                "prompt": "Edit the first image",
                "referenced_images": ["exchange://target", "/workspace/reference.png"],
            }
        )
    )
    assert calls == [f"{base_url}/images/edits"]
    assert isinstance(result, FunctionToolResult)
    assert result.generated_files and result.generated_files[0].body == image
    assert "data:image/" not in result.model_dump_json()


@pytest.mark.parametrize(
    ("status", "message"),
    [(413, "fewer or smaller"), (200, "invalid response")],
)
async def test_chatgpt_edit_failure_is_sanitized_and_never_falls_back(
    status: int, message: str
) -> None:
    requests = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        assert request.url.path == "/backend-api/codex/images/edits"
        return httpx2.Response(status, json={"error": request.content.decode()})

    async def load(_paths: list[str], _count: int | None) -> PreparedImageUploads:
        return PreparedImageUploads([("source.png", _image(), "image/png")], ())

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.CHATGPT_OAUTH,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=_factory(
            httpx2.MockTransport(respond),
            base_url="https://chatgpt.com/backend-api/codex",
        ),
        refresh_credential=None,
        load_references=load,
    ).make_tool()
    with pytest.raises(FunctionToolError, match=message) as error:
        await tool.handler(
            '{"prompt":"Make it green","referenced_images":["/source.png"]}'
        )
    assert requests == 1
    assert "data:image/" not in str(error.value)
    if status == 413:
        assert error.value.metadata["status"] == 413


@pytest.mark.parametrize(
    "selection",
    [
        {"referenced_images": ["/target.png"], "num_last_images_to_include": 1},
        {"num_last_images_to_include": 0},
        {"num_last_images_to_include": True},
        {"referenced_images": ["/target.png"] * 6},
    ],
)
async def test_invalid_selection_never_dispatches(selection: dict[str, object]) -> None:
    def unexpected_client() -> AsyncOpenAI:
        pytest.fail("An invalid selection must not dispatch")

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.OPENAI,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=unexpected_client,
        refresh_credential=None,
    ).make_tool()
    with pytest.raises(FunctionToolError):
        await tool.handler(json.dumps({"prompt": "Edit", **selection}))


@pytest.mark.parametrize(
    "reference", ["data:image/png;base64,test", "https://x.test/p?signature=test"]
)
@pytest.mark.parametrize("wrapped", [False, True])
def test_invalid_reference_does_not_enter_durable_call(
    reference: str, wrapped: bool
) -> None:
    arguments = json.dumps({"prompt": "Edit", "referenced_images": [reference]})
    if wrapped:
        arguments = json.dumps(
            {
                "tool_name": "image_generation",
                "arguments": arguments,
                "directory": "/workspace/outputs",
            }
        )
    name = "run_tool_to_file" if wrapped else "image_generation"
    call = ClientToolCallPayload(
        call_id="call-test",
        name=name,
        arguments=arguments,
        wire_dialect="json_function",
        native_artifact=NativeArtifact(
            compat_key=build_native_compat_key(
                adapter="openai",
                native_format="responses",
                provider="openai",
                model="test",
                schema_version="test",
            ),
            adapter="openai",
            native_format="responses",
            provider="openai",
            model="test",
            schema_version="test",
            item={"type": "function_call", "name": name, "arguments": arguments},
        ),
    )
    sanitized = sanitize_image_tool_call(call)
    assert reference not in sanitized.model_dump_json()
    assert sanitized.native_artifact.item["arguments"] == sanitized.arguments
    assert "[invalid reference]" in sanitized.arguments


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (401, "valid integration credential"),
        (403, "not permitted"),
        (429, "rate limit"),
        (500, "HTTP 500"),
    ],
)
async def test_provider_failures_are_sanitized(
    status_code: int,
    message: str,
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status_code,
            json={"error": {"message": "private credential must not leak"}},
        )

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.OPENAI,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=_factory(httpx2.MockTransport(respond)),
        refresh_credential=None,
    ).make_tool()

    with pytest.raises(FunctionToolError, match=message) as caught:
        await tool.handler('{"prompt":"Draw a blue square"}')
    assert "private credential must not leak" not in str(caught.value)


@pytest.mark.parametrize("data", [[], [{"b64_json": None}], [{"b64_json": "invalid"}]])
async def test_missing_or_invalid_image_fails_closed(
    data: list[dict[str, str | None]],
) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"created": 1, "data": data})

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.OPENAI,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=_factory(httpx2.MockTransport(respond)),
        refresh_credential=None,
    ).make_tool()

    with pytest.raises(FunctionToolError, match="image"):
        await tool.handler('{"prompt":"Draw a blue square"}')


async def test_tool_schema_hides_credentials_and_rejects_oversized_prompt() -> None:
    calls = 0

    def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(500)

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.OPENAI,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=_factory(httpx2.MockTransport(respond)),
        refresh_credential=None,
    ).make_tool()

    assert tool.spec.input_schema["type"] == "object"
    properties = tool.spec.input_schema["properties"]
    assert isinstance(properties, dict)
    assert set(properties) == {
        "prompt",
        "referenced_images",
        "num_last_images_to_include",
    }
    assert "private-credential" not in json.dumps(tool.spec.input_schema)
    assert OPENAI_IMAGE_DEFAULT_MODEL not in json.dumps(tool.spec.input_schema)
    with pytest.raises(FunctionToolError, match="at most 32000 characters"):
        await tool.handler(json.dumps({"prompt": "x" * 32_001}))
    assert calls == 0


@pytest.mark.parametrize(
    ("editing", "revoke_on_retry"), [(False, False), (True, False), (True, True)]
)
async def test_subscription_refreshes_once_after_image_unauthorized(
    editing: bool,
    revoke_on_retry: bool,
) -> None:
    body = _image()
    encoded = base64.b64encode(body).decode()
    credential = "expired-token"
    requests: list[str] = []
    refresh_count = 0
    guard_count = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.headers["authorization"])
        if editing:
            assert request.url.path.endswith("/images/edits")
            assert json.loads(request.content)["images"] == [
                {"image_url": f"data:image/png;base64,{encoded}"}
            ]
            assert guard_count == len(requests)
        else:
            assert request.url.path.endswith("/images/generations")
        if request.headers["authorization"] == "Bearer expired-token":
            return httpx2.Response(401, json={"error": {"message": "expired"}})
        return httpx2.Response(
            200, json={"created": 1, "data": [{"b64_json": encoded}]}
        )

    def create() -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key=credential,
            base_url="https://chatgpt.com/backend-api/codex",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            max_retries=0,
        )

    async def refresh() -> None:
        nonlocal credential, refresh_count
        credential = "refreshed-token"
        refresh_count += 1

    async def guard() -> bool:
        nonlocal guard_count
        guard_count += 1
        return not revoke_on_retry or guard_count == 1

    async def load(paths: list[str], count: int | None) -> PreparedImageUploads:
        assert not paths and count == 1
        return PreparedImageUploads([("reference.png", body, "image/png")], (guard,))

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.CHATGPT_OAUTH,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=create,
        refresh_credential=refresh,
        load_references=load,
    ).make_tool()
    arguments: dict[str, str | int] = {"prompt": "Draw an image"}
    if editing:
        arguments["num_last_images_to_include"] = 1
    if revoke_on_retry:
        with pytest.raises(FunctionToolError, match="reference is unavailable"):
            await tool.handler(json.dumps(arguments))
        assert requests == ["Bearer expired-token"]
    else:
        result = await tool.handler(json.dumps(arguments))
        assert isinstance(result, FunctionToolResult)
        assert requests == ["Bearer expired-token", "Bearer refreshed-token"]

    assert refresh_count == 1
    assert guard_count == (2 if editing else 0)


async def test_subscription_stops_after_second_unauthorized() -> None:
    refresh_count = 0
    requests = 0

    def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        return httpx2.Response(401, json={"error": {"message": "expired"}})

    async def refresh() -> None:
        nonlocal refresh_count
        refresh_count += 1

    tool = OpenAIImageGenerationExecutor(
        provider=LLMProvider.CHATGPT_OAUTH,
        model_identifier=OPENAI_IMAGE_DEFAULT_MODEL,
        client_factory=_factory(
            httpx2.MockTransport(respond),
            base_url="https://chatgpt.com/backend-api/codex",
        ),
        refresh_credential=refresh,
    ).make_tool()
    with pytest.raises(FunctionToolError, match="reconnect"):
        await tool.handler('{"prompt":"Draw an image"}')

    assert requests == 2
    assert refresh_count == 1


def test_factory_preserves_subscription_endpoint_and_account_headers() -> None:
    factory = openai_images_client_factory(
        OpenAIResponsesClientConfig(
            api_key="private-credential",
            base_url="https://chatgpt.com/backend-api/codex",
            organization=None,
            project=None,
            default_headers={"ChatGPT-Account-Id": "account-1"},
        )
    )
    client = factory()
    assert str(client.base_url) == "https://chatgpt.com/backend-api/codex/"

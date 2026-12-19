"""Auto-bound OpenAI Images API client tool."""

import asyncio
import base64
import dataclasses
import json
from collections.abc import Awaitable, Callable

import httpx2
from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    OpenAIError,
    PermissionDeniedError,
    RateLimitError,
)
from openai.types import ImagesResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from azents.core.enums import LLMProvider
from azents.core.openai_client_config import OpenAIResponsesClientConfig
from azents.engine.events.provider_output import generated_image_output
from azents.engine.events.types import ClientToolCallPayload
from azents.engine.run.errors import ModelCallError
from azents.engine.run.types import FunctionTool, FunctionToolError, FunctionToolResult
from azents.engine.tooling.make_tool import make_tool
from azents.engine.tools.image_edit_references import (
    MAX_IMAGE_REFERENCES,
    ImageUpload,
    PreparedImageUploads,
    supported_explicit_reference,
)
from azents.engine.tools.run_tool_to_file import (
    RUN_TOOL_TO_FILE_NAME,
    RunToolToFileInput,
)

OPENAI_IMAGE_DEFAULT_MODEL = "gpt-image-2"
OpenAIImagesClientFactory = Callable[[], AsyncOpenAI]
RefreshOpenAICredential = Callable[[], Awaitable[None]]
LoadImageReferences = Callable[[list[str], int | None], Awaitable[PreparedImageUploads]]


class OpenAIImageGenerationInput(BaseModel):
    """Model-visible image generation arguments."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=32_000)
    referenced_images: list[str] | None = Field(
        default=None,
        max_length=MAX_IMAGE_REFERENCES,
        description="Ordered managed file URIs or absolute Runtime image paths.",
    )
    num_last_images_to_include: int | None = Field(
        default=None,
        ge=1,
        le=MAX_IMAGE_REFERENCES,
        strict=True,
        description=(
            "Use this many recent conversation images instead of explicit references."
        ),
    )


def sanitize_image_tool_call(call: ClientToolCallPayload) -> ClientToolCallPayload:
    """Keep invalid input out of both durable representations of image calls."""
    outer: RunToolToFileInput | None = None
    arguments = call.arguments
    if call.name == RUN_TOOL_TO_FILE_NAME:
        try:
            raw = json.loads(arguments)
        except ValueError, RecursionError:
            return _with_safe_call_arguments(call, "{}")
        if not isinstance(raw, dict):
            return _with_safe_call_arguments(call, "{}")
        if raw.get("tool_name") != "image_generation":
            return call
        try:
            outer = RunToolToFileInput.model_validate(raw)
        except ValidationError:
            return _with_safe_call_arguments(call, "{}")
        arguments = outer.arguments
    elif call.name != "image_generation":
        return call

    if call.wire_dialect != "json_function":
        return _with_safe_call_arguments(call, "{}")

    try:
        decoded = OpenAIImageGenerationInput.model_validate_json(arguments)
    except ValidationError:
        decoded = None
    if decoded is not None and all(
        supported_explicit_reference(value) for value in decoded.referenced_images or ()
    ):
        replacement = decoded.model_dump_json(exclude_unset=True)
    else:
        replacement = (
            '{"prompt":"Edit image","referenced_images":["[invalid reference]"]}'
        )
    if outer is not None:
        replacement = outer.model_copy(
            update={"arguments": replacement}
        ).model_dump_json()
    return _with_safe_call_arguments(call, replacement)


def _with_safe_call_arguments(
    call: ClientToolCallPayload, arguments: str
) -> ClientToolCallPayload:
    item = dict(call.native_artifact.item)
    item.pop("arguments", None)
    item.pop("input", None)
    item["arguments" if call.wire_dialect == "json_function" else "input"] = arguments
    return call.model_copy(
        update={
            "arguments": arguments,
            "native_artifact": call.native_artifact.model_copy(update={"item": item}),
        }
    )


async def _edit_chatgpt_image(
    client: AsyncOpenAI, *, model: str, prompt: str, files: list[ImageUpload]
) -> ImagesResponse:
    """Send verified reference bytes in the Codex endpoint's JSON format."""
    response = await client.post(
        "/images/edits",
        cast_to=httpx2.Response,
        body={
            "model": model,
            "prompt": prompt,
            "n": 1,
            "images": [
                {
                    "image_url": (
                        f"data:{media_type};base64,{base64.b64encode(body).decode('ascii')}"
                    )
                }
                for _, body, media_type in files
            ],
        },
    )
    try:
        return ImagesResponse.model_validate(response.json())
    except ValueError:
        raise FunctionToolError(
            "OpenAI image editing returned an invalid response."
        ) from None


@dataclasses.dataclass(frozen=True)
class OpenAIImageGenerationExecutor:
    """Generate one image through the selected OpenAI integration."""

    provider: LLMProvider
    model_identifier: str
    client_factory: OpenAIImagesClientFactory
    refresh_credential: RefreshOpenAICredential | None
    load_references: LoadImageReferences | None = None

    def make_tool(self) -> FunctionTool:
        """Build the unprefixed semantic image-generation function tool."""

        async def image_generation(
            arguments: OpenAIImageGenerationInput,
        ) -> FunctionToolResult:
            """Generate or edit one image."""
            explicit = arguments.referenced_images or []
            recent = arguments.num_last_images_to_include
            if explicit and recent is not None:
                raise FunctionToolError(
                    "Provide image references or a recent-image count, not both."
                )
            editing = bool(explicit) or recent is not None
            uploads: PreparedImageUploads | None = None
            if editing:
                if self.load_references is None:
                    raise FunctionToolError("Image references are unavailable.")
                uploads = await self.load_references(explicit, recent)
                if not uploads.files:
                    raise FunctionToolError(
                        "No reference images are available to edit."
                    )
            operation = "image editing" if editing else "image generation"
            chatgpt_edit = editing and self.provider == LLMProvider.CHATGPT_OAUTH
            refreshed = False
            while True:
                try:
                    async with self.client_factory() as client:
                        if uploads is not None:
                            await uploads.validate_dispatch()
                            if chatgpt_edit:
                                response = await _edit_chatgpt_image(
                                    client,
                                    model=self.model_identifier,
                                    prompt=arguments.prompt,
                                    files=uploads.files,
                                )
                            else:
                                response = await client.images.edit(
                                    image=uploads.files,
                                    model=self.model_identifier,
                                    prompt=arguments.prompt,
                                    n=1,
                                )
                        else:
                            response = await client.images.generate(
                                model=self.model_identifier,
                                prompt=arguments.prompt,
                                n=1,
                            )
                except asyncio.CancelledError:
                    raise
                except AuthenticationError as exc:
                    if self.refresh_credential is not None and not refreshed:
                        await self.refresh_credential()
                        refreshed = True
                        continue
                    message = (
                        f"ChatGPT OAuth reconnect is required for {operation}."
                        if refreshed
                        else f"OpenAI {operation} requires a valid "
                        "integration credential."
                    )
                    raise FunctionToolError(message) from exc
                except PermissionDeniedError as exc:
                    raise FunctionToolError(
                        f"OpenAI {operation} is not permitted for this account."
                    ) from exc
                except RateLimitError as exc:
                    raise FunctionToolError(
                        f"OpenAI {operation} rate limit was exceeded. Try again later."
                    ) from exc
                except APIStatusError as exc:
                    message = f"OpenAI {operation} returned HTTP {exc.status_code}."
                    if chatgpt_edit and exc.status_code == 413:
                        message = (
                            "ChatGPT rejected the image edit request as too large. "
                            "Try fewer or smaller reference images."
                        )
                    raise FunctionToolError(
                        message,
                        metadata={
                            "provider": "openai",
                            "operation": "image_generation",
                            "code": "http_failure",
                            "status": exc.status_code,
                        },
                    ) from None
                except APIConnectionError as exc:
                    raise FunctionToolError(
                        f"OpenAI {operation} could not reach the provider."
                    ) from exc
                except OpenAIError as exc:
                    raise FunctionToolError(f"OpenAI {operation} failed.") from exc
                break

            encoded = response.data[0].b64_json if response.data else None
            if not encoded:
                raise FunctionToolError(f"OpenAI {operation} returned no image data.")
            try:
                generated = generated_image_output(encoded, output_index=0)
            except ModelCallError as exc:
                raise FunctionToolError(
                    f"OpenAI {operation} returned an invalid image."
                ) from exc
            return FunctionToolResult(
                output=[],
                metadata={"provider": "openai", "operation": "image_generation"},
                generated_files=[generated],
            )

        return make_tool(
            image_generation,
            name="image_generation",
            description=(
                "Generate one image from text or edit using up to five images. "
                "Use referenced_images for exact managed URIs or Runtime paths. "
                "Otherwise use num_last_images_to_include for the smallest recent "
                "window containing the intended images. Do not combine both. "
                "If targets cannot be identified, ask the user to reattach them."
            ),
        )


def openai_images_client_factory(
    config: OpenAIResponsesClientConfig,
) -> OpenAIImagesClientFactory:
    """Bind the existing integration endpoint, credential and account headers."""

    def create() -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            organization=config.organization,
            project=config.project,
            default_headers=config.default_headers,
            max_retries=0,
        )

    return create

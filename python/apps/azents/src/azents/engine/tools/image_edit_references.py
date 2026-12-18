"""Resolve ordered image edit inputs within the prepared call's file authority."""

import asyncio
import hashlib
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import PurePosixPath
from typing import Protocol, runtime_checkable

from azcommon.infra.s3.service import S3ObjectIdentity
from azcommon.result import Failure
from PIL import Image, UnidentifiedImageError

from azents.core.config import require_workspace_s3_bucket
from azents.core.session_resource_authority import SessionResourceAuthority
from azents.engine.events.file_parts import ModelFileLoweringContent, ModelFileResolver
from azents.engine.events.model_file_refs import file_parts
from azents.engine.events.output_parts import iter_output_parts
from azents.engine.events.types import (
    AttachmentOutputPart,
    ClientToolResultPayload,
    Event,
    FileOutputPart,
    ProviderToolCallPayload,
)
from azents.engine.run.types import FunctionToolError
from azents.engine.tools.import_resolver import (
    ArtifactImportResolver,
    ExchangeImportResolver,
    ImportResolveError,
    ResolvedArtifactImportSource,
    ResolvedExchangeImportSource,
)
from azents.services.artifact import ArtifactService
from azents.services.exchange_file import ExchangeFileService
from azents.services.model_file import ModelFileService

MAX_IMAGE_REFERENCES = 5
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_INPUT_BYTES = 40 * 1024 * 1024
_MAX_IMAGE_PIXELS = 40_000_000
_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}

ImageUpload = tuple[str, bytes, str]
SourceGuard = Callable[[], Awaitable[bool]]


@dataclass(frozen=True)
class LoadedImageReference:
    """Bounded source bytes and an authority check for dispatch."""

    body: bytes
    revalidate: SourceGuard


RuntimeImageReferenceReader = Callable[[str, int], Awaitable[LoadedImageReference]]


@dataclass(frozen=True)
class PreparedImageUploads:
    """Files and their current authority checks."""

    files: list[ImageUpload]
    guards: tuple[SourceGuard, ...]

    async def validate_dispatch(self) -> None:
        """Recheck every source before an outbound attempt."""
        for guard in self.guards:
            if not await guard():
                raise FunctionToolError(
                    "An image reference is unavailable. Reattach it and retry."
                )


@runtime_checkable
class ImageEditRuntimeToolkit(Protocol):
    """Expose a turn-specific authorized Runtime byte reader to the Engine."""

    def image_edit_runtime_reader(self) -> RuntimeImageReferenceReader | None:
        """Return a reader for the prepared Runtime Toolkit, if available."""
        ...


@dataclass(frozen=True)
class RecentImageReference:
    """Image occurrence selected by the originating model input view."""

    model_file_id: str
    original_uri: str | None
    original_id: str | None
    original_sha256: str | None


class RecentImageCapture:
    """Capture rich-image occurrences in the order the Responses lowerer emits them."""

    def __init__(
        self, resolver: ModelFileResolver, transcript: Sequence[Event]
    ) -> None:
        self.resolver: ModelFileResolver | None = resolver
        self.originals = _legacy_originals(transcript)
        self.references: deque[RecentImageReference] = deque(
            maxlen=MAX_IMAGE_REFERENCES
        )
        self.pending: dict[str, RecentImageReference] = {}

    def resolve(self, part: FileOutputPart) -> ModelFileLoweringContent | None:
        """Delegate model file lowering and capture eligible image identities."""
        if self.resolver is None:
            raise RuntimeError("Image reference capture already sealed")
        content = self.resolver.resolve(part)
        if (
            content is not None
            and part.media_type.startswith("image/")
            and content.data_url is not None
        ):
            # One FilePart identity represents one occurrence, even if a replay
            # path resolves it more than once while assembling that event.
            if part.model_file_id not in self.pending:
                uri = part.metadata.get("source_attachment_uri")
                original_id = part.metadata.get("source_attachment_id")
                legacy = self.originals.get(part.model_file_id)
                if uri is None and legacy is not None:
                    uri = legacy.uri
                    original_id = legacy.attachment_id
                self.pending[part.model_file_id] = RecentImageReference(
                    model_file_id=part.model_file_id,
                    original_uri=uri,
                    original_id=original_id,
                    original_sha256=part.metadata.get("source_sha256"),
                )
        return content

    def finish_event(self, retained: bool) -> None:
        """Keep occurrences only when their event's input survives pruning."""
        if retained:
            self.references.extend(self.pending.values())
        self.pending.clear()

    def seal(self) -> tuple[RecentImageReference, ...]:
        """Release lowering-only dependencies and freeze the ordered view."""
        self.resolver = None
        self.originals.clear()
        self.pending.clear()
        return tuple(self.references)


def _legacy_originals(transcript: Sequence[Event]) -> dict[str, AttachmentOutputPart]:
    """Identify older single-image materializations with a corroborating source hash."""
    originals: dict[str, AttachmentOutputPart] = {}
    for event in transcript:
        payload = event.payload
        if not isinstance(payload, (ClientToolResultPayload, ProviderToolCallPayload)):
            continue
        if payload.name != "image_generation" or payload.status != "completed":
            continue
        images = [
            part for part in file_parts(event) if part.media_type.startswith("image/")
        ]
        attachments = [
            part
            for part in iter_output_parts(payload.output)
            if isinstance(part, AttachmentOutputPart)
            and part.media_type.startswith("image/")
        ]
        if len(images) != 1 or len(attachments) != 1:
            continue
        image = images[0]
        if (
            image.metadata.get("source_call_id") == payload.call_id
            and image.metadata.get("source_sha256")
            and image.metadata.get("source_media_type") == attachments[0].media_type
        ):
            originals[image.model_file_id] = attachments[0]
    return originals


def supported_explicit_reference(value: str) -> bool:
    """Allow only canonical managed URI shapes and absolute Runtime paths."""
    if not value or any(ord(character) < 32 for character in value):
        return False
    if value.startswith(("exchange://", "artifact://")):
        _, _, key = value.partition("://")
        return (
            bool(key) and not key.startswith("/") and not any(c in key for c in "?#\\")
        )
    return value.startswith("/") and not value.startswith("//")


@dataclass
class ImageEditReferences:
    """Request-local source identity and current authority, never stored image bytes."""

    authority: SessionResourceAuthority | None
    exchange: ExchangeFileService
    artifacts: ArtifactService
    model_files: ModelFileService
    recent: tuple[RecentImageReference, ...] = ()
    runtime_reader: RuntimeImageReferenceReader | None = None

    async def load(
        self, explicit: Sequence[str], recent_count: int | None
    ) -> PreparedImageUploads:
        """Resolve every requested input or reject the edit without dispatch."""
        if self.authority is None:
            raise FunctionToolError("Image reference authority is unavailable.")
        if recent_count is not None and len(self.recent) < recent_count:
            raise FunctionToolError(
                "Not enough images are available in this conversation. "
                "Ask the user to reattach the target images."
            )
        if not all(supported_explicit_reference(value) for value in explicit):
            raise FunctionToolError(
                "Use Exchange or Artifact URIs or absolute Runtime paths. "
                "Attach external images first."
            )
        selected = explicit if recent_count is None else self.recent[-recent_count:]
        remaining = MAX_IMAGE_INPUT_BYTES
        uploads: list[ImageUpload] = []
        guards: list[SourceGuard] = []
        for index, source in enumerate(selected, start=1):
            maximum = min(MAX_IMAGE_BYTES, remaining)
            if maximum < 1:
                raise FunctionToolError("Image references exceed the input byte limit.")
            loaded = await self._read(source, maximum, self.authority)
            body = loaded.body
            if not 0 < len(body) <= maximum:
                raise FunctionToolError("Image references exceed the input byte limit.")
            extension, media_type = await asyncio.to_thread(_validate_image, body)
            uploads.append((f"reference-{index}.{extension}", body, media_type))
            guards.append(loaded.revalidate)
            remaining -= len(body)
        return PreparedImageUploads(uploads, tuple(guards))

    async def _read(
        self,
        source: str | RecentImageReference,
        maximum: int,
        authority: SessionResourceAuthority,
    ) -> LoadedImageReference:
        if isinstance(source, RecentImageReference):
            if source.original_uri is not None:
                return await self._read_managed(
                    source.original_uri, maximum, authority, source
                )
            downloaded = await self.model_files.download_for_authority(
                model_file_id=source.model_file_id,
                authority=authority,
                maximum_size=maximum,
            )
            if isinstance(downloaded, Failure):
                raise FunctionToolError(
                    "The conversation image is unavailable. Ask for reattachment."
                )
            model_file = downloaded.value.model_file

            async def revalidate() -> bool:
                return await self.model_files.validate_image_edit_source(
                    authority=authority, source=model_file
                )

            return LoadedImageReference(downloaded.value.body, revalidate)
        if source.startswith(("exchange://", "artifact://")):
            return await self._read_managed(source, maximum, authority, None)
        if self.runtime_reader is None:
            raise FunctionToolError(
                "Runtime image access is unavailable. "
                "Attach the image or use an authorized file URI."
            )
        return await self.runtime_reader(str(PurePosixPath(source)), maximum)

    async def _read_managed(
        self,
        uri: str,
        maximum: int,
        authority: SessionResourceAuthority,
        occurrence: RecentImageReference | None,
    ) -> LoadedImageReference:
        resolver = (
            ExchangeImportResolver(self.exchange, authority)
            if uri.startswith("exchange://")
            else ArtifactImportResolver(self.artifacts, authority)
        )
        try:
            resolved = await resolver.resolve(uri)
        except ImportResolveError:
            raise FunctionToolError(
                "A referenced image is unavailable or inaccessible. "
                "Reattach it or check the URI."
            ) from None
        match resolved:
            case ResolvedExchangeImportSource(source=source):
                file = source.file
                key = file.object_key
            case ResolvedArtifactImportSource(source=source):
                file = source.artifact
                key = file.storage_key
            case _:
                raise RuntimeError("Unexpected image reference source")
        if not 0 < resolved.size <= maximum:
            raise FunctionToolError("Image references exceed the input byte limit.")
        if (
            (file.expires_at is not None and file.expires_at <= datetime.now(UTC))
            or (
                occurrence is not None
                and occurrence.original_id is not None
                and occurrence.original_id != file.id
            )
            or (
                occurrence is not None
                and occurrence.original_sha256 is not None
                and occurrence.original_sha256 != file.sha256
            )
        ):
            raise FunctionToolError(
                "The original image is unavailable. Ask the user to reattach it."
            )
        body = await self.model_files.s3_service.download_exact_bytes(
            identity=S3ObjectIdentity(
                bucket=require_workspace_s3_bucket(
                    self.model_files.config.workspace_s3
                ),
                key=key,
            ),
            expected_size=resolved.size,
        )

        async def revalidate() -> bool:
            return await resolved.revalidate() and (
                file.expires_at is None or file.expires_at > datetime.now(UTC)
            )

        if body is None or hashlib.sha256(body).hexdigest() != file.sha256:
            raise FunctionToolError(
                "A referenced image is no longer available. Reattach it and try again."
            )
        return LoadedImageReference(body, revalidate)


def _validate_image(body: bytes) -> tuple[str, str]:
    try:
        with Image.open(BytesIO(body)) as image:
            image_format = _FORMATS.get(image.format or "")
            if image_format is None:
                raise FunctionToolError(
                    "Use a still PNG, JPEG, or WebP image reference."
                )
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise FunctionToolError("An image reference exceeds the pixel limit.")
            try:
                image.seek(1)
            except EOFError:
                image.seek(0)
            else:
                raise FunctionToolError("Animated image references are unsupported.")
            image.load()
            return image_format
    except Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError:
        raise FunctionToolError("A reference is not a valid supported image.") from None

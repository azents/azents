---
title: "Image Reference Editing Requirements"
created: 2026-12-19
tags: [engine, tools, security]
document_role: primary
document_type: requirements
snapshot_id: image-261219
---

# Image Reference Editing Requirements

- Snapshot: `image-261219`
- Document reference: `image-261219/REQ`

## Problem

The OpenAI image generation tool can create an image from text. An agent can see a user's attachment or a previous image result, but cannot pass that image to the image provider for a real edit. Describing the image in another prompt is not equivalent to editing it.

## Primary Context

### Primary Actor

A user working with images in an Azents Session that uses an edit-capable OpenAI image integration.

### Primary Scenario

The user asks, “Change only the background of the image you just made.” The agent uses that generated image as an edit input, returns a new image in the conversation, and leaves the original unchanged. The new result can be used for the next requested edit.

## Supporting Scenarios or Effects

- Edit an attached image or combine multiple images currently visible in the conversation.
- Edit a specific authorized attachment or retained artifact by its managed URI, even when another image is newer in the conversation.
- Edit a specified image in the active Session's Runtime.
- Generate a new image from text as before.

## Goals

- Support up to five actual image inputs through one of two reference modes: recent conversation images or explicit image references (managed file URIs and Runtime paths).
- Preserve existing delivery and reuse of generated assets.
- Reject unavailable, unauthorized, invalid, or ambiguous input without doing a different generation operation.

## Non-Goals

- Editing on xAI or other hosted image integrations in this snapshot.
- Direct external URL fetching, signed download URLs, inline image data as a reference, external provider file IDs, or generic VFS URI support.
- Widening existing managed-file access, automatic cross-Session history search, or cross-Runtime reference selection.
- New attachment UI, image selector, credential mode, or image model preference.
- New transparency, GIF output, masks, batch, quality, format, or size controls.

## Requirements

### REQ-1. Edit the referenced image rather than recreate it from text

**Acceptance criteria**

- With a valid reference selection, the edit instruction and the actual resolved images are sent to the selected integration for editing. A request with no reference selection still generates one new image using its existing settings.
- On success, the edit yields one new image with the existing preview, download, and model-reuse behavior. The source is not modified. In an immediate follow-up, the new result is eligible for another edit.
- This capability targets OpenAI API-key and ChatGPT OAuth image integrations that support editing. The current image-model choice is retained. Unsupported models or credential routes do not silently switch to another model, integration, or operation.

### REQ-2. Reference recent images from the current conversation

**Acceptance criteria**

- The agent can select the latest one to five images from the current Session's active model-visible context. Eligible images include user attachments, prior generated results, and other images already visible as model input. Non-image content does not consume a slot. An attachment plus its model-visible copy represents one occurrence, not two.
- Given visible images A, B, C from oldest to newest, selection of the last two uses B followed by C. Within one message or result, keep the displayed part order.
- The active view excludes reverted, compacted-out, and otherwise non-visible history. The tool does not widen the search to older or other Sessions when it cannot satisfy the selection. A selected image whose content cannot be resolved is not silently replaced by an older one.
- No Runtime is required for already-visible conversation images. If there are too few usable images or the target cannot be identified reliably, the agent can ask the user to reattach or clarify the target rather than send an unrelated edit.

### REQ-3. Reference specific images by managed URI or Runtime path

**Acceptance criteria**

- The agent can specify a published attachment or generated original by `exchange://` URI, an authorized retained Artifact by `artifact://` URI, or a file by absolute path in the current Session's authorized Runtime.
- Given an exact available and authorized managed URI, the referenced image is used even when it is not among the recent model-visible images. Resolving managed URIs does not require copying the image into or starting a Runtime. Existing ownership, availability, and expiry rules still apply.
- One explicit list can mix managed URIs and absolute Runtime paths. The total limit is five, and the images are delivered to the selected provider in the order supplied. An empty list selects no explicit images.
- A non-empty explicit list cannot be combined with recent-image selection in one call. A missing Runtime, disallowed path, or missing file returns a useful error without switching to another selection mode.

### REQ-4. Fail closed before dispatch when reference selection is invalid

**Acceptance criteria**

- Combining both selection modes or exceeding the reference count is rejected before any image provider call. A recent-image count outside one to five is rejected.
- Unsupported URI schemes are rejected without an external fetch. A managed URI is not itself proof of file access, and neither a managed storage URI nor a signed download URL is sent as the edit input.
- If any selected input is missing, unauthorized, expired, invalid, unsupported, or oversized, the operation fails as a whole rather than partially editing, substituting another image, or generating an unrelated new image. The failure provides an actionable next step when available.
- No source bytes, data URLs, or credentials appear in durable tool arguments/results or logs. Sources are resolved within current Session and Runtime authority and checked against per-image and aggregate input limits before provider dispatch.

## Fixed Constraints

- Keep the existing text-only generation behavior, configured model selection, and normal generated-file preview, download, and reuse contracts.
- Do not widen existing Runtime, Session, or attachment authorization.
- No existing file is overwritten and no new reference bytes are retained in durable tool history.

## Open Assumptions

- Shipping edits on both OpenAI credential routes is conditional on verifying the supported edit request contract for each route, including configured image models. Existing generation tests are not evidence of live edit compatibility.
- Exact input limits and treatment of original versus normalized input remain technical design work.

## Confirmation

The requester confirmed the first scope on 2026-12-19: managed file URIs, Runtime paths, and recent conversation images are in scope.

---
title: "Resolve and Transport Image Edit References"
created: 2026-12-19
tags: [architecture, engine, security]
document_role: primary
document_type: adr
snapshot_id: image-261219
---

# Resolve and Transport Image Edit References

- Snapshot: `image-261219`
- Document reference: `image-261219/ADR`
- Authority: [image-261219/REQ](../requirements/image-261219-image-reference-editing.md).
- Decision owner: requester (Collaborative mode).

## Fixed boundaries

- [image-261219/REQ-1](../requirements/image-261219-image-reference-editing.md#req-1-edit-the-referenced-image-rather-than-recreate-it-from-text) and the [existing client image execution ADR](image-260925-client-executed-openai-generation.md) retain the selected model and integration, the existing prompt-only generation path, and the existing generated-file delivery contract. Editing does not fall back to generation or change credentials or models.
- [image-261219/REQ-2](../requirements/image-261219-image-reference-editing.md#req-2-reference-recent-images-from-the-current-conversation) binds recent selection to the active model-visible conversation, not to all stored history. No Runtime is necessary for a recent reference.
- [image-261219/REQ-3](../requirements/image-261219-image-reference-editing.md#req-3-reference-specific-images-by-managed-uri-or-runtime-path) and [image-261219/REQ-4](../requirements/image-261219-image-reference-editing.md#req-4-fail-closed-before-dispatch-when-reference-selection-is-invalid) preserve existing file authority and require all references to resolve and validate before image-provider dispatch. Managed URIs never require Runtime and are not provider fetch targets.

## Material decision map

- `image-261219/ADR-D1` — **accepted:** use the verified original when linked; use the model copy for an occurrence that has only a model copy.
- `image-261219/ADR-D2` — **accepted:** bind up to five ordered occurrence descriptors to the exact prepared model call; resolve the selected files on demand.
- `image-261219/ADR-D3` — **accepted:** implement both credential routes with the supported SDK edit operation, assuming OAuth accepts multipart for development. Live acceptance is unverified; there is no direct-call exception.

## D1 — Canonical bytes for recent images

**Applies to:** `image-261219/REQ-1`, `image-261219/REQ-2`, and `image-261219/REQ-4`.

A conversation image can have an original Exchange file and a separate JPEG-normalized ModelFile. User attachment promotion records an explicit link. Generated image materialization emits the original and the model copy from the same prepared image with provenance. Other images may have only a ModelFile. These identities and lifecycles differ; a name or a neighboring output part alone is not proof that two files represent the same image.

- **A — Use the model copy for recent references.** Send the same authorized image representation used as model input, with no source join or separate original-file read. This is simpler but can lose resolution and alpha even when an intact original is available. An explicit managed URI still targets the specified original.
- **B — Prefer the verified original; use the model copy only when no original is linked.** Read the original under its current authority when the selected occurrence can be tied to it unambiguously. If the occurrence legitimately has only an authorized model copy, use that copy. If the linked original cannot be validated or accessed, fail the edit rather than substitute a different representation or older image. This preserves input fidelity where possible but requires provenance-aware resolution and makes original expiry observable even if the model copy remains visible.

**Recommendation:** B. Editing an attachment or prior generated asset should use the original image where Azents can prove its identity, including any pixel detail or alpha the chat projection discarded. This does not add a transparent-output option. Add no name-based matching, history backfill, or long-lived copy of the edit inputs.

**Decision (2026-12-19):** The requester selected B. Use the verified original when the active conversation occurrence has an unambiguous original link. If the linked original is unavailable or unauthorized, fail the edit. A conversation occurrence with only a model copy uses that authorized copy. Never substitute an older occurrence or look outside the authorized input view.

## D2 — Bind recent references to the originating model call

**Applies to:** `image-261219/REQ-2` and `image-261219/REQ-4`.

The foreground engine lowers the post-compaction transcript and returns a prepared model call with its own tool executor. Admitted tool calls execute through that executor. On an input-limit retry, preparation replaces the old call. On worker takeover an interrupted or orphaned call is settled as cancelled, not replayed. The effective input is the route's full logical context, including provider-retained continuation context where applicable, not necessarily the last HTTP envelope.

- **A — Capture the ordered candidate references when preparing the originating model call.** Bind up to five occurrence descriptors, not image bytes, to the same call's executor. A newly prepared model attempt gets a new view. Resolve and authorize the selected sources only if the call requests an edit. This needs provenance at input assembly but avoids re-running transcript selection inside the tool.
- **B — Derive candidates lazily in the tool from the originating call's retained input view.** Save the exact effective view and its image provenance until tool execution, then derive the list only when needed. This avoids candidate extraction for calls that do not edit, but retains a broader view across the tool boundary or duplicates the route's selection logic. Reading the latest Session transcript instead is not valid under the confirmed requirements.

**Recommendation:** A. Retain only the small ordered selection associated with the exact attempt, recompute on a new attempt, and preserve the existing cancellation/recovery contract. The snapshot does not grant access or extend file retention; an unavailable selected source still fails the edit.

**Decision (2026-12-19):** The requester selected A. Capture up to five ordered image occurrence descriptors from the effective input while preparing the exact model call; bind them to that call's tool executor without retaining additional image bytes or durable state. Recompute for a newly prepared attempt, and retain the existing interruption and takeover behavior. Upon an edit request, resolve only its selected references and check their current authority and availability again.

## D3 — Use the SDK edit operation for both credential routes

**Applies to:** `image-261219/REQ-1` and `image-261219/REQ-4`.

The locked OpenAI Python SDK `3.63.0` emits ordered multipart files through its public `images.edit` method. A mock transport check with the lockfile-verified SDK wheel captured a single edit request and preserved the order of two input files for both configured base URL shapes. This validates client serialization and route construction only. The [public OpenAI Images edit reference](https://developers.openai.com/api/reference/resources/images/methods/edit/) documents multipart and JSON. The [Codex edit implementation](https://github.com/openai/codex/blob/f5a2ea15a858a37d3c31a9430cebd580b4164969/codex-rs/codex-api/src/endpoint/images.rs#L77-L100) uses JSON `images` on its route; it is not evidence that ChatGPT OAuth rejects or accepts multipart. Existing Azents generation tests also do not establish live edit support.

- **A — Limit edits to supported SDK operations.** Use `images.edit` for the API-key route and verify the same SDK method with an authorized, edit-eligible ChatGPT OAuth test integration. If a reproducible format incompatibility remains, keep OAuth edits blocked until a supported SDK path is available or a new decision is made. This preserves one transport but could delay OAuth edit availability.
- **B — Use the SDK first; allow a conditional OAuth-only JSON exception.** Keep A's SDK-first behavior. If an authorized live check shows a reproducible OAuth format incompatibility with multipart and successful JSON editing, and no supported SDK image edit operation can supply that contract, select a fixed JSON edit adapter only for the verified OAuth route. The existing selected integration, account scope, token refresh, redaction, cancellation, and request bounds must still apply. This permits both credential routes without waiting for SDK support but adds a maintained protocol exception and separate compatibility tests.

**Recommendation:** B, contingent on the evidence above and explicit approval of the exception. Neither a missing test credential nor an auth, entitlement, quota, timeout, or generic provider failure establishes a format incompatibility. Use deterministic edit request-and-result tests for both credential routes, and require authorized real-provider evidence before calling either route live-supported. Do not switch formats, credentials, models, or operations on a user's failed edit request.

**Decision (2026-12-19):** The requester directed implementation assuming the SDK works for ChatGPT OAuth. Use the public SDK multipart operation on both routes without waiting for real-account validation. No JSON adapter, format fallback, or additional dispatch retry is authorized. Report deterministic and live evidence separately; actual provider acceptance remains unverified until tested.

## Additional feasibility evidence

- The foreground engine prepares the active transcript after compaction and materializes authorized ModelFiles before model lowering. The design must verify actual rich input selection and binding across model fallback and resumed execution for D2.
- File Exchange and Artifact resolvers already check current authority, file identity, availability, and retention without a Runtime. The Runtime image reader already uses a verified transfer boundary; its current public result is a normalized ModelFile, so reading an original for explicit path edits needs a bounded consumer of the verified source, not access to the server filesystem.

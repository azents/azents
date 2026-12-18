---
title: "Image Reference Editing Design"
created: 2026-12-19
tags: [architecture, engine, security]
document_role: primary
document_type: design
snapshot_id: image-261219
---

# Image Reference Editing Design

- Snapshot: `image-261219`
- Authorities: [image-261219/REQ](../requirements/image-261219-image-reference-editing.md), [image-261219/ADR](../adr/image-261219-image-reference-editing.md).

## Execution

The existing OpenAI client function keeps `prompt` and adds optional `referenced_images` (absolute Runtime paths, Exchange URIs, or Artifact URIs in order) and `num_last_images_to_include` (1–5). A nonempty explicit list and a recent count are mutually exclusive. An empty list alone does not select images. An omitted selection retains the existing generation operation. Mere presence of an invalid reference never falls back to generation. The client keeps the selected image model, existing credential/account settings, one OAuth authentication refresh, and the normal generated-file admission/preview path. Edits pass ordered file parts to the SDK `images.edit` operation. They do not send managed URIs, presigned URLs, or original content in durable events or add a fallback transport.

### Reference ownership

The foreground OpenAI lowering path captures at most five ordered image occurrences that were projected as rich image input, including reconstructable hosted-image results. The prepared tool retains their identities, not the image bytes or transcript. The same prepared call's executor owns resolution; input-limit recovery prepares a replacement view, and takeover retains existing cancelled-result semantics. Managed originals use canonical source linkage and current authority. A retained view is not permission to access an expired or revoked object. Inputs that have only ModelFiles use their authorized normalized copy. New generated image parts record their exact source attachment; replay of earlier one-image outputs can use the one paired attachment in the same result when the call and source digest corroborate the pairing.

Explicit managed references use the existing effect-free URI authority resolvers and bounded object reads. Resolve identifier, digest, length and availability before reading, validate bytes and revalidate authority before dispatch. Explicit Runtime paths use the currently admitted Runtime Toolkit's transfer and filesystem authority and the verified Runtime upload boundary; temporary transfer objects are not durable product files. URI-only and recent-image calls need no Runtime. Outbound upload limits apply before SDK dispatch (five files, 20 MiB per image, 40 MiB total, at most 40 million pixels per still image). Accept decoded PNG, JPEG or WebP bytes; do not trust the extension or inferred media type alone. Fail the whole edit on a bad selection. Validation and provider errors must not echo source bytes or secrets.

### Operations and compatibility

No schema migration or user setting. All references are ephemeral, with existing typed internal source provenance on newly admitted files. Existing file authorities, auth refresh, tool stop semantics, and output storage are unchanged. Only OpenAI API key and ChatGPT OAuth have the newly extended client-tool schema. The release has one SDK path without multipart/JSON negotiation. Live ChatGPT OAuth compatibility is assumed for implementation, not represented as tested. Reverting the code does not require resource rewriting.

## Design Authority

- Design revision: `1`

| ID | Material design mechanism | Authority | Classification |
| --- | --- | --- | --- |
| M1 | Existing OpenAI generation plus validated, mutually exclusive edit selectors and ordinary output delivery | `image-261219/REQ-1`, `image-261219/REQ-2`, `image-261219/REQ-3`, `image-261219/REQ-4` | `required` |
| M2 | Verified original linkage and occurrence-specific authorized ModelFile reads | `image-261219/ADR-D1` | `decided` |
| M3 | Bounded capture during preparation of the originating model call | `image-261219/ADR-D2` | `decided` |
| M4 | Bounded authorized managed/Runtime reads and validated still-image inputs | `image-261219/REQ-3`, `image-261219/REQ-4`, [existing file exchange](../spec/flow/file-exchange-storage.md) | `derived` |
| M5 | OpenAI SDK multipart editing on both credential routes; no new fallback | `image-261219/ADR-D3` | `decided` |

## Removal and Replacement

The OpenAI client tool's prompt-only description and schema are replaced by M1; the prompt-only behavior remains covered as the no-reference branch. No persisted state, provider, tool, Runtime or published endpoint is removed.

## Test Strategy

Cover generation, ordered multi-image edit, rejecting mutually exclusive and invalid selectors before dispatch, resolving existing sources, and preserving the generated attachment in the engine/public product flow. The existing deterministic image provider proxy is the credential-free E2E boundary; use the same workspace and image fixture with an edit response, capturing route and source count/order without persisting provider payloads. Unit tests cover prepared rich inputs, missing access, integrity and size bounds, the SDK's API-key and OAuth wire shapes, and the verified Runtime transfer consumer. Required CI uses deterministic fixtures; real provider tests require a separately authorized edit-eligible integration and are not needed to begin development. Missing live prerequisites are recorded as unverified, never as a live pass. No live verifier may retain a token or image body in its evidence.

## Feasibility and Implementation Direction

The existing verified transport and request-local model file projection supply the required boundaries. Public SDK multipart serialization has been captured under both configured origins; live OAuth behavior remains conditional. The requester's instruction on 2026-12-19 authorizes implementation of the agreed scope and decisions M1–M5 on that assumption, without a separate protocol exception or live acceptance claim.

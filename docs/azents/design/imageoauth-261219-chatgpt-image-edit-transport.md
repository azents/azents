---
title: "ChatGPT OAuth Image Edit Transport"
created: 2026-12-19
implemented: 2026-12-19
tags: [architecture, engine, tools]
document_role: primary
document_type: design
snapshot_id: imageoauth-261219
---

# ChatGPT OAuth Image Edit Transport

- Snapshot: `imageoauth-261219`
- Authorities: [Requirements](../requirements/imageoauth-261219-chatgpt-image-edit-transport.md), [ADR](../adr/imageoauth-261219-chatgpt-image-edit-transport.md).

Set the edit format from the selected integration's provider. The existing
reference resolver controls admission and verifies each source before dispatch,
including after an OAuth refresh. For OAuth edits, encode those bytes as ordered
`images[].image_url` data URLs and post JSON to the existing Codex edit endpoint
through the configured SDK client. Public API-key edits and text generation
retain their SDK operations. Successful images use the existing result
admission. Return safe guidance on HTTP 413 without retrying; malformed replies
and other errors do not expose source data. No schema, credential, storage, or
configuration migration is required.

## Design Authority

- Design revision: `1`

| ID | Material mechanism | Authority | Classification |
| --- | --- | --- | --- |
| M1 | Route OAuth edits to Codex JSON and retain existing public edits and generation | `imageoauth-261219/ADR-D1` | `decided` |
| M2 | Keep existing source limits and pre-dispatch authorization; surface an upstream size rejection without fallback | `imageoauth-261219/REQ-2`, `imageoauth-261219/ADR-D1` | `derived` |

## Removal and Replacement

| Existing behavior | Removal authority | Replacement | Boundary | Absence verification |
| --- | --- | --- | --- | --- |
| Multipart for OAuth edits | `imageoauth-261219/ADR-D1` | Codex JSON only for OAuth edits | Outbound image-tool dispatch and wire fixture; no public schema change | OAuth mock asserts JSON and exact ordered references; public mock asserts multipart |

## Test Strategy

Retain the required deterministic public OpenAI proxy E2E for tool dispatch and
result admission, with its existing fixture and no additional CI credentials.
Cover OAuth JSON shape, order, MIME, localized dispatch scope, 413, malformed
responses and authorization on retry at the SDK transport boundary. Use an
authorized live OAuth integration and synthetic PNGs for a one-image smoke
test and a near-limit two-image test through the updated executor. Record
only status, source and request sizes, and the decoded result dimensions.
Missing eligible OAuth access makes live evidence unverified rather than a CI
failure; an HTTP error or missing image fails the attempted smoke test.

## Design Approval

- Mode: Collaborative
- Decision owner: requester
- Approved on: 2026-12-19
- Approved Design revision: `1`
- Approved authority IDs: `M1`, `M2`
- Approved scope: OAuth-only JSON edit request, unchanged public transport,
  and live body-size verification within existing reference limits.

---
title: "Use Codex JSON for ChatGPT OAuth Image Edits"
created: 2026-12-19
tags: [architecture, engine, tools]
document_role: primary
document_type: adr
snapshot_id: imageoauth-261219
---

# Use Codex JSON for ChatGPT OAuth Image Edits

- Snapshot: `imageoauth-261219`
- Authority: [imageoauth-261219/REQ](../requirements/imageoauth-261219-chatgpt-image-edit-transport.md)
- Decision owner: requester (Collaborative mode).

## D1 — Replace multipart for the OAuth edit route only

**Applies to:** `imageoauth-261219/REQ-1` and `imageoauth-261219/REQ-2`.
Supersedes [image-261219/ADR-D3](image-261219-image-reference-editing.md#d3--use-the-sdk-edit-operation-for-both-credential-routes)
only where it requires multipart and excludes a JSON adapter for ChatGPT OAuth.
The remaining decisions and reference rules are unchanged.

With the same authorized OAuth integration, model, reference image and prompt,
SDK multipart returned HTTP 400 while the
[official Codex JSON shape](https://github.com/openai/codex/blob/530383e36de9c74cd79177a0c31d35609019134f/codex-rs/codex-api/src/endpoint/images.rs#L258-L295)
returned HTTP 200 and an image. Two PNGs totaling 41,792,028 source bytes also
succeeded with a 55,722,931-byte JSON body. This is evidence of acceptance at
that size, not a guaranteed provider maximum.

- **Keep multipart on both routes:** Reject. This preserves one wire format but
  leaves valid OAuth reference edits broken.
- **Retry with JSON after a failed multipart request:** Reject. This adds an
  unnecessary provider attempt and requires inferring format incompatibility
  from responses that can have other causes.
- **Select Codex JSON for OAuth edits; keep public API-key multipart:** Accept.
  This matches the verified protocol without introducing format negotiation,
  a separate credential path, or changes to text generation.

**Decision (2026-12-19):** The requester approved implementing the confirmed
OAuth-only JSON fix and asked to verify body size. Send ordered, verified MIME
data URLs over the existing SDK transport for OAuth edits. Keep source limits,
one persisted OAuth refresh, authorization rechecks and sanitized failure
handling. Do not persist the encoded body or add a fallback.

**Consequences:** Azents owns distinct edit wire tests. Base64 adds about one
third to source size; verify source limits before encoding. An upstream 413 is
actionable rather than a signal to retry with a different format. The private
OAuth protocol may change; reconsider this adapter if the provider changes its
contract or the SDK offers an equivalent edit operation.

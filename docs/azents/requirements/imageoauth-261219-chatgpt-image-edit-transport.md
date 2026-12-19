---
title: "Restore ChatGPT OAuth Image Editing"
created: 2026-12-19
implemented: 2026-12-19
tags: [engine, tools]
document_role: primary
document_type: requirements
snapshot_id: imageoauth-261219
---

# Restore ChatGPT OAuth Image Editing

- Snapshot: `imageoauth-261219`
- Document reference: `imageoauth-261219/REQ`

## Problem and outcome

Valid image references produce HTTP 400 on the ChatGPT OAuth edit route. An
Agent using this integration must be able to edit the actual selected images.

## REQ-1. Restore authorized reference edits without affecting other routes

- One or several valid references are sent in the requested order, and a
  successful edit yields an image through the ordinary tool result.
- OpenAI API-key edits, text-only image generation, and current source
  authority and failure boundaries remain unchanged. A failed edit does not
  generate from text or switch integrations.

## REQ-2. Verify request-size compatibility

- Measure the outbound body in a real OAuth test near the current aggregate
  source limit. Record the observed accepted size separately from any provider
  maximum.
- Retain existing source limits unless verification shows they are incompatible.
  A provider rejection because the request is too large tells the Agent to use
  fewer or smaller references.

## Confirmation

On 2026-12-19, the requester approved the focused OAuth edit fix after a live
comparison of both formats and explicitly requested verification of body size.

---
title: "Built-in Image Generation Skill Design"
created: 2026-12-19
implemented: 2026-12-19
tags: [architecture, engine, tools]
document_role: primary
document_type: design
snapshot_id: imagegen-261219
---

# Built-in Image Generation Skill Design

- Snapshot: `imagegen-261219`
- Authorities: [Requirements](../requirements/imagegen-261219-builtin-image-skill.md), [ADR](../adr/imagegen-261219-builtin-image-skill.md).

## Prepared-call Skill view

Bundle `azents://skills/azents/imagegen/SKILL.md` with the global release resources. The existing Run VFS snapshot remains the content authority, including on retry and takeover. A retained projection that does not contain this package never reads it from a newer release. A new Run may capture it normally.

Treat the reserved package as model-only: the ordinary Skill index, composer listing and action execution, and generic VFS read, grep, glob and import paths do not expose it. When building a foreground request, use the final projected client tool names and resolved provider-hosted declarations to determine image eligibility. A selected hosted tool must lower successfully for the request to be issued. The Skill also requires the trusted Skill Toolkit's `load_skill` to be visible. Read the exact snapshot entry, add its description and locator to the prompt, and bind its verified body to the corresponding prepared loader. Do not mutate the shared Toolkit or persist the call's permission. The tool's input/output envelope, ordinary Skills, provider validation, and history of previously completed calls are unchanged.

The Skill describes current OpenAI reference selection, xAI generation controls, and provider-hosted behavior without promising unsupported arguments or substituting text generation for an unavailable edit. Use the existing attachment and project-delivery paths; require no Runtime for the Skill itself.

## Design Authority

- Design revision: `1`

| ID | Material mechanism | Authority | Classification |
| --- | --- | --- | --- |
| M1 | Trust the same immutable Run snapshot as other release Skills | `imagegen-261219/ADR-D1` | `decided` |
| M2 | Bind discovery and loading to the final prepared model call; exclude composer and generic readers | `imagegen-261219/REQ-1`, `imagegen-261219/ADR-D1` | `derived` |
| M3 | Ship route-specific workflow guidance with no capability change | `imagegen-261219/REQ-2` | `required` |

## Removal and Replacement

None. No existing package, public API, model capability, or resource is replaced.

## Verification

The existing release catalog and `SkillToolkit` can resolve the exact retained entry without Runtime; the engine has an immutable tool catalog per prepared call before request dispatch. Reuse these seams without schema, migration, feature configuration, or recovery changes. Verify the two-way profile transition and same-Run loader isolation; a failed lowerer must not expose the prepared view to an actual model call. Missing package or loader means no discovery; normal tool failures remain normal tool results. Roll back by reverting the package and projection wiring together.

## Test Strategy

Extend the existing deterministic image-generation product E2E path with one call that discovers and loads the built-in Skill before image generation. Use the normal model request proxy, temporary Agent and release package; no live image provider or credential is required. Test exposure permutations, direct URI denial, generic VFS paths, and composer exclusion below E2E rather than duplicating full scenarios. CI evidence distinguishes request/attachment behavior from lower-layer assertions. A missing local fixture is not a successful E2E result.

## Design Approval

- Mode: Collaborative
- Decision owner: requester
- Approved on: 2026-12-19
- Approved Design revision: `1`
- Approved authority IDs: `M1`, `M2`, `M3`
- Approved scope: retained Run projection, capability-gated Agent discovery and loading, and adapted guidance without a composer action. The requester approved the approach and directed immediate implementation.

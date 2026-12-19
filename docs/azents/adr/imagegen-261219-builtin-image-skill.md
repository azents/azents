---
title: "Bind Built-in Image Skill Availability to the Prepared Model Call"
created: 2026-12-19
tags: [architecture, engine, tools]
document_role: primary
document_type: adr
snapshot_id: imagegen-261219
---

# Bind Built-in Image Skill Availability to the Prepared Model Call

- Snapshot: `imagegen-261219`
- Authority: [imagegen-261219/REQ](../requirements/imagegen-261219-builtin-image-skill.md)
- Decision owner: requester (Collaborative mode).

## Fixed boundaries

The bundled Skill has no composer action and does not grant image permissions. Its new discovery and loading must follow the effective image capability of the originating model call, not an Agent-wide switch, a credential check, or the availability of any other model. Existing executed tool results remain subject to ordinary transcript handling; the Skill gate does not create new transcript or retention behavior.

## Material decision map

- `imagegen-261219/ADR-D1` — **accepted:** retain Skill bytes in the existing immutable Run projection and grant access only in the prepared model call.

## D1 — Reuse the Run projection for conditional Skill content

**Applies to:** `imagegen-261219/REQ-1` and `imagegen-261219/REQ-2`.

The current [Skill lifecycle](../spec/tools/instructions.md) captures package content in the Run VFS before final model-call assembly. The composer consumes a separate preview or the active projection. The image tool is resolved later and can be an exposed client function or provider-hosted capability. A static VFS entry alone cannot establish availability.

- **A — Separate model-only release loader.** Resolve the Skill from the running release for each prepared call and keep it out of the general Run VFS and composer. This makes default hiding simple, but creates a second managed-content loading path and needs a separate consistency rule to avoid a package changing during Run recovery after a release update.
- **B — Existing immutable Run projection plus prepared-call access.** Retain the packaged content using the ordinary Run projection. Keep the package out of composer discovery and user Skill actions. Expose it to the model only in a call-scoped view using the final effective image capability, with the same gate for the Skill index and loader. Do not let generic managed-file tools offer an unconditional alternate access path. This preserves existing package and recovery authority, but requires verifying all current exposure paths.

**Recommendation:** B. Separate content identity from use eligibility without adding persistence, changing other Skill behavior, or defaulting to the live filesystem. Validate the supported-to-unsupported profile switch, unsupported direct locator, and both client and hosted capability routes. Model-side activation and composer exclusion must also hold without a Runtime.

**Decision (2026-12-19):** The requester selected B and requested immediate implementation. Retain the package in the immutable Run projection, separate from the current call's availability decision. Do not add a second content authority or a user-facing action.

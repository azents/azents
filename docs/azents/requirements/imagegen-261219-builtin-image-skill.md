---
title: "Built-in Image Generation Skill Requirements"
created: 2026-12-19
implemented: 2026-12-19
tags: [engine, tools]
document_role: primary
document_type: requirements
snapshot_id: imagegen-261219
---

# Built-in Image Generation Skill Requirements

- Snapshot: `imagegen-261219`
- Document reference: `imagegen-261219/REQ`

## Problem

Azents offers image generation and, on some routes, reference-based editing. Agents lack built-in guidance for choosing a supported image workflow and delivering its output.

## Primary System Outcome

When a user asks for a raster image and the current model call can generate images, the Agent can discover and load the bundled `imagegen` Skill without manual installation or invocation by the user.

## Goals

- Provide concise guidance for raster image creation, reference edits when supported, result review, and delivery.
- Match Skill availability to the image capability actually available in the current model call.

## Non-Goals

- A composer action or `/imagegen` menu entry.
- New image provider capabilities, credentials, shell or API fallback, or agent settings.
- Changes to the availability or permissions of other Skills or tools.

## Requirements

### REQ-1. Discover and load the Skill only with image generation available

**Acceptance criteria**

- An Agent presented with a callable image generation tool or a provider-hosted image generation capability can discover and load `imagegen` without requiring a Runtime to start for the Skill.
- When image generation is absent from the current prepared model call, the Agent is not offered the Skill and cannot newly load it, including by a previously known locator. A switch between supported and unsupported profiles updates availability on the corresponding call.
- User-facing composer discovery and user-triggered Skill actions do not offer the bundled `imagegen` Skill in either case.

### REQ-2. Guide the Agent using the active image capability

**Acceptance criteria**

- The Skill distinguishes text-only generation from editing with actual references, describes how to preserve what the user did not ask to change, and does not present generation as a substitute for unsupported or ambiguous edits.
- Guidance matches the advertised tool controls. OpenAI reference editing, xAI text generation and its supported controls, and provider-hosted use are distinguished without assuming identical schemas.
- Guidance uses normal Azents image and file delivery, including project placement when requested and available, without making project placement a prerequisite for chat delivery.

## Fixed Constraints

- This Skill supplies instructions; it grants no credentials or permissions and must not enable image generation on its own.
- Preserve existing image tool behavior and the discoverability and execution of unrelated Skills.

## Confirmation

The requester confirmed the first release scope on 2026-12-19: automatic Agent discovery and loading when the image capability is available, without a user-facing `/imagegen` action.

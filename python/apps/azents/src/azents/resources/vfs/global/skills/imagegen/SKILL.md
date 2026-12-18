---
name: imagegen
description: Create raster artwork or edit specific images with the available Azents image capability. Use for illustrations, photos, textures, sprites, mockups, and visual assets. Prefer an existing vector or code-native workflow when that is the requested output.
---

# Image generation and editing

1. Decide whether to make a new raster image or edit an existing one. Keep user-supplied text literal. Describe the intended use, subject, composition, and only the constraints that matter. For an edit, say exactly what changes and what stays the same; identify the role of each source image in the prompt.
2. Follow the image capability and schema available for this turn. If the selected route cannot edit the actual image, explain the limitation instead of creating a replacement from text or switching providers.
3. When `image_generation` exposes OpenAI edit selectors, use `prompt` alone for a new image. To use actual source images, choose exactly one selector:
   - `referenced_images`: use up to five exact authorized `exchange://` or `artifact://` URIs or absolute Runtime paths. Order them to match their roles in the prompt.
   - `num_last_images_to_include`: choose the smallest window of the last one to five eligible conversation images that includes the intended target. If the target is ambiguous or missing, ask the user to identify or reattach it.
   Do not pass external URLs, signed download URLs, or inline image data. If an edit source is unavailable, ask for an accessible copy.
4. On the xAI client route, use text generation. Set `aspect_ratio` or `resolution` only when relevant and supported by the advertised schema. On a provider-hosted route, request the intended image without assuming client-tool arguments.
5. Inspect the result against the request, especially exact text and details that should stay unchanged. For distinct assets or variants, use separate generation requests instead of inventing a batch argument.
6. Use the generated attachment for chat delivery. For a requested project asset, import the selected original into the agreed Runtime path when available and report the path. Do not overwrite an existing file without authorization. For external conversations, use the channel's file delivery operation when needed.

Use the provisioned image capability. Do not add a shell or API-key fallback, and do not promise masks, transparent output, or GIF controls that are absent from the active schema.

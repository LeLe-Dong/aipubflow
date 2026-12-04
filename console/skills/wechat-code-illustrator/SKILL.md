---
name: wechat-code-illustrator
description: Create 5–8 original, text-accurate illustrations for Chinese WeChat knowledge articles using local SVG, diagrams, Canvas, or procedural drawing. Use when AI image generation is unavailable or must be avoided. Do not use image-generation models.
---

# WeChat Code Illustrator

Create editorial explanation graphics from the article itself. Every visual is
authored locally in code; no image model is called.

## Choose the visual grammar

Use installed skills when they fit:

- `baoyu-diagram` for processes, rules, structures, and comparisons.
- `anatomy` for a polished isometric technical mechanism.
- `diagram-animation` for progressive node/edge/chart reveals.
- `whiteboard-animation` for draw-on explanations.
- `javascript-animation` for zero-asset animated explainers rendered to video.
- `animate` for short procedural stories in cut-paper, sketch, riso, pixel,
  crosshatch, isometric, or math styles.
- `bb-video` for code-drawn manga/anime explainers and animated scenes.
- `painted-anime-film` for theatrical 2D anime with painted background plates.
- `bb-video` pixel style for crisp 16-bit, grid-aligned editorial scenes.

For normal article images, prefer a still PNG so the WeChat draft editor can
upload it reliably. Animation outputs are separate assets and must include a
still PNG poster for the article.

## Article workflow

1. Read `article.md` and preserve every exact `##` heading.
2. Produce 5–8 image slots. Adjacent slots must explain different information.
3. For each slot, record:
   - exact heading;
   - verbatim source quote;
   - one visual grammar (`process`, `comparison`, `checklist`, `number`,
     `timeline`, `balance`, `layers`, or `summary`);
   - short headline and caption derived from the source.
4. Write or generate the image locally.
5. Save delivery files under the job's `imgs/` directory.
6. Insert images under their matching headings and write `image-map.json`.

Do not invent numbers, dates, institutions, diagnoses, quotations, interviews,
or scenes. Do not turn an illustration into evidence.

## Visual rules

- Warm white or paper background; ink, one accent, and at most two support
  colors.
- For anime mode, use cel shading: hard-edged shadow shapes, bold ink contours,
  expressive eyes and faces, grounded character poses, and one clear action.
  Avoid slide layouts where every fact is a bordered box.
- Use diagrams and recognizable objects, not decorative abstract blobs.
- Pixel mode must use a true low-resolution grid, a limited 12–20 color palette,
  nearest-neighbor scaling, and hard-edged sprites. Use store shelves, receipts,
  coupons, calculators, transit gates and public venues as the subjects. Avoid
  copying characters or signature assets from existing games.
- Vary the visual grammar across the series: scene, object close-up, pixel level
  map, comparison screen and infographic. At most two images may use a human
  character. Do not repeat the same character pose in every image.
- Image titles must occupy less than 20% of the canvas. Prefer short labels of
  no more than eight Chinese characters; the article heading stays outside the
  artwork.

### Local-benefit visual language

For city life, shopping, coupons and public benefits:

- Treat a five-image code set as: one object close-up, one store or street
  scene, one comparison screen, one step/level map and one result or receipt
  detail. Do not draw five versions of the same card.
- Use no more than two recurring characters in the whole article. Shopping
  baskets, receipts, coupon tickets, price tags, subway gates, shelves and
  calculators are stronger recurring anchors than a person holding a phone.
- Keep the title outside the illustration whenever possible. If a label is
  necessary, use a short in-scene sign rather than a large editorial heading.
- The hybrid workflow adds real licensed photos after the code set. Reserve
  code images for abstract comparisons or processes and leave storefront,
  shelf, counter and venue scenes to real photography.
- Keep text outside dense artwork. Chinese text must use a local CJK font and
  remain editable in the source where possible.
- Use one visual grammar consistently within a single article, while varying
  the composition between slots.
- Never reuse an image from another article. Adjacent images must not duplicate
  the same hierarchy, quote, or labels.

## Animation

For a short animation, use the selected animation skill's deterministic build
and render commands. Put source HTML/JS and the final MP4/GIF under
`animations/`, and a representative still under `imgs/`.

Include:

- the source files needed to regenerate the animation;
- the rendered MP4 or GIF;
- a poster PNG;
- a manifest with duration, dimensions, licence, and the exact build command.

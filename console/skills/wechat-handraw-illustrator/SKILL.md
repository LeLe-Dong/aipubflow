---
name: wechat-handraw-illustrator
description: Plan and generate coherent hand-drawn text-image illustrations for Chinese WeChat explainer articles. Use for knowledge, policy, cost, process, and comparison articles that benefit from 5–8 editorial illustrations; do not use for photojournalism or fabricated evidence.
---

# WeChat Handraw Illustrator

Create a coherent visual sequence, not a set of unrelated cute drawings.

This workflow is adapted from the article-illustration and cover-planning
methods in:

- https://github.com/yang0/handraw-style
- https://github.com/cxt888/handraw-style

Use the project implementation described here. Do not copy account-specific
characters, screenshots, signatures, or branding from either repository.

## Choose this mode

Use hand-drawn text-image illustrations for explainers about:

- cost, price, rules, insurance, comparison, or process;
- policy and service decisions where a visual metaphor reduces reading load;
- multi-step consumer guidance.

Use real photography for news scenes, named people, institutions, places, or
claims that require observational evidence. Never draw a fictional scene and
present it as a real event.

## Planning

Read the article before planning. Generate 5–8 image slots:

- Short articles: 5 images; medium: 6–7; long: 8.
- Adjacent images must serve different information points.
- Each image must have one exact heading anchor and a short source quote from
  the article.
- Use a visible object, action, comparison, or simple diagram. Avoid abstract
  adjectives and decorative mascots.
- Preserve quantitative claims exactly. Do not invent numbers, diagnoses,
  institutions, quotations, or scenes.

Each plan item contains:

```json
{
  "heading": "exact ## heading",
  "source_quote": "verbatim phrase from the article",
  "headline_lines": ["short exact line", "second line"],
  "caption_lines": ["one short explanation"],
  "scene": "visible subjects and action, no readable text"
}
```

## Generate

Read [references/visual-system.md](references/visual-system.md) before
generating.

The image model creates a **text-free illustration**. The project then overlays
all Chinese with local fonts. Never trust the image model to render Chinese.

Use `MiniMax-H3-Image` first for this workflow. Generate the first accepted
illustration, then pass it as a character/style reference to
`/v1/images/edits` for the remaining images. This keeps the orange-and-white
cat, collar, line weight, and palette stable across the whole article. The
runtime fallback order is H3, Gemini, then MiniMax `image-01`.

Run:

```bash
python3 scripts/generate_handraw.py --job <job.json>
```

The script creates the plan, generates the base images, validates relevance and
cross-article novelty, overlays exact text, inserts images, and writes
`handraw-plan.json`.

If a base image fails semantic review, regenerate that slot with the accepted
first image as reference. If the recurring character drifts, prefer a
cat-centred composition or partial owner view rather than presenting different
people as the same protagonist.

## Quality gate

Reject or regenerate when:

- the scene does not express the nearby paragraph;
- text is clipped, split incorrectly, or contradicts the article;
- a number, medical claim, or institution is invented;
- the same image appears in another article;
- line weight, palette, background, or character changes abruptly;
- the image looks like a real news photograph or medical evidence;
- AI-generated imagery is not labelled.

Finish with a short note listing: image count, headings covered, character
drift found, rejected slots, and whether all text was locally overlaid.

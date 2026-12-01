# Agent backend rollout

All production roles use the fixed `deepseek-flash` Codex backend:

“让 AI 定题” uses the same `deepseek-flash` model through a single direct
Responses API call instead of launching Codex. This avoids 30–60 seconds of CLI,
skill and plugin bootstrap time. The picker returns three distinct candidates at
once and caches them per account and vertical; reopening or choosing from the
batch normally completes in well under a second.

- `writer`
- `researcher`
- `operator`
- `reviewer`
- `style_coach` (uses the Hermes `writer` profile when Hermes is selected)
- `illustrator` (local SVG, diagram, canvas and animation generation)

`agent_runner.py` keeps the old Hermes adapter for debugging, but the platform
default enforces Codex with `deepseek-flash` for every role:

```sh
DEEPSEEK_ONLY=1
AGENT_BACKEND=codex
```

Codex roles use isolated roots under `/root/codex-agents/<role>` so business
skills from other content roles are not discoverable. Codex's built-in system
skills and the host-level `/root/.agents/skills` catalog remain available, but
each role's `AGENTS.md` restricts which skills may be used. Profiles are installed as
`/root/.codex/<role>.config.toml` and use the official DeepSeek provider with
`deepseek-flash`. All six role profiles use `model_reasoning_effort = "medium"`.

The `style_coach` role studies high-performing articles and produces separate
rules for concise and detailed writing. It also uses `deepseek-flash`:

```sh
AGENT_BACKEND_STYLE_COACH=codex
```

The `illustrator` role has an isolated workspace containing local diagram,
anime, manga, Canvas and animation skills. It never needs an image-generation
provider. Image policy modes:

- `code`: local original 2D anime-style illustrations
- `code_manga`: local black-and-white manga-style illustrations
- `code_agent`: Codex skills produce the illustrations and animations
- `real`: licensed photo search
- `handraw`: legacy image mode, disabled while fixed-model mode is on

External Gemini/MiniMax text and image model calls are disabled by
`DEEPSEEK_ONLY=1`. Covers and inline visuals use licensed photos or the Codex
illustration skills.

## Shadow evaluation

Do not enable Codex in production until the DeepSeek key is present and ten
writer outputs have been compared. For each sample, compare:

- pipeline `check` status and score
- `style_audit.py` score
- `claim_audit.py` score
- `benchmark_quality.py` score and missing dimensions
- `originality_audit.py` status
- inserted illustration count and cover backend
- wall-clock duration, process failures, and API cost

Use a copied historical job directory for the comparison. Never point the
experimental backend at a live workspace. A sample should only be accepted when
all hard gates pass and quality is not below the Hermes result.

Run up to ten historical jobs in one command:

```bash
python3 /root/content-console/agent_shadow.py \
  --backend codex --limit 10 \
  --job /root/wechat-skill/work/a/job-001 \
  --job /root/wechat-skill/work/a/job-002
```

Each job argument is copied under `/root/wechat-skill/work-shadow/`. The copied
`article.md` and old quality artifacts are preserved in `shadow-baseline/`.
Each report is written to the copy as `shadow-result.json`.

## Rollout order

1. `writer` shadow evaluation, ten articles
2. `researcher`
3. `operator`
4. `reviewer`
5. Production writer switch only after all ten samples pass

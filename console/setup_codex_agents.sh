#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="${1:-/root/content-console}"
CODEX_HOME="${CODEX_HOME:-/root/.codex}"
ROLE_ROOT="${CODEX_ROLE_ROOT:-/root/codex-agents}"

mkdir -p "$CODEX_HOME" "$ROLE_ROOT"
chmod 700 "$CODEX_HOME" "$ROLE_ROOT"

for role in writer researcher reviewer operator style_coach illustrator; do
  install -m 600 "$SOURCE_DIR/codex-profiles/$role.config.toml" \
    "$CODEX_HOME/$role.config.toml"
  mkdir -p "$ROLE_ROOT/$role/.agents/skills"
  install -m 600 "$SOURCE_DIR/codex-agents/$role/AGENTS.md" \
    "$ROLE_ROOT/$role/AGENTS.md"
done

if [ -f "$SOURCE_DIR/codex-agents/illustrator/bin/chromium" ]; then
  mkdir -p "$ROLE_ROOT/illustrator/bin"
  install -m 755 "$SOURCE_DIR/codex-agents/illustrator/bin/chromium" \
    "$ROLE_ROOT/illustrator/bin/chromium"
fi

link_skill() {
  local role="$1"
  local name="$2"
  local source="$3"
  local target="$ROLE_ROOT/$role/.agents/skills/$name"
  if [ ! -f "$source/SKILL.md" ]; then
    echo "missing skill source: $source/SKILL.md" >&2
    exit 1
  fi
  if [ -e "$target" ] && [ ! -L "$target" ]; then
    echo "refusing to replace non-symlink: $target" >&2
    exit 1
  fi
  ln -sfn "$source" "$target"
}

link_skill writer wechat-human-editor \
  "$SOURCE_DIR/skills/wechat-human-editor"
link_skill writer shuorenhua \
  "$SOURCE_DIR/skills/shuorenhua"
link_skill writer grounded-citations \
  "/root/.hermes/profiles/writer/skills/research/grounded-citations"

link_skill researcher wechat-write \
  "/root/.hermes/profiles/researcher/skills/redfox/wechat-write"
link_skill researcher wechat-10w-hot \
  "/root/.hermes/profiles/researcher/skills/redfox/wechat-10w-hot"
link_skill researcher wechat-title \
  "/root/.hermes/profiles/researcher/skills/redfox/wechat-title"
link_skill researcher wechat-cover \
  "/root/.hermes/profiles/researcher/skills/redfox/wechat-cover"

link_skill reviewer wechat-prohibited-word \
  "/root/.hermes/profiles/reviewer/skills/redfox/wechat-prohibited-word"
link_skill operator wechat-account-analyzer \
  "/root/.hermes/profiles/operator/skills/redfox/wechat-account-analyzer"

link_skill style_coach wechat-human-editor \
  "$SOURCE_DIR/skills/wechat-human-editor"
link_skill style_coach shuorenhua \
  "$SOURCE_DIR/skills/shuorenhua"
link_skill style_coach grounded-citations \
  "/root/.hermes/profiles/writer/skills/research/grounded-citations"

link_skill illustrator wechat-code-illustrator \
  "$SOURCE_DIR/skills/wechat-code-illustrator"

echo "Codex agent profiles and isolated skill workspaces are ready."

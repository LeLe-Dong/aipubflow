#!/usr/bin/env bash
set -euo pipefail

ROLE_ROOT="${CODEX_ROLE_ROOT:-/root/codex-agents}"
DEST="$ROLE_ROOT/illustrator/.agents/skills"
INSTALLER="${CODEX_HOME:-/root/.codex}/skills/.system/skill-installer/scripts/install-skill-from-github.py"
mkdir -p "$DEST"

install_sparse() {
  local name="$1"
  local repo="$2"
  local ref="$3"
  local path="$4"
  if [ -f "$DEST/$name/SKILL.md" ]; then
    return
  fi
  local tmp
  tmp="$(mktemp -d /tmp/illustration-skill.XXXXXX)"
  git -C "$tmp" init -q
  git -C "$tmp" remote add origin "https://github.com/$repo.git"
  git -C "$tmp" sparse-checkout init --cone
  git -C "$tmp" sparse-checkout set "$path"
  git -C "$tmp" fetch -q --depth 1 origin "$ref"
  git -C "$tmp" checkout -q FETCH_HEAD
  cp -a "$tmp/$path" "$DEST/$name"
  rm -rf "$tmp"
}

if [ ! -f "$DEST/anatomy/SKILL.md" ]; then
  python3 "$INSTALLER" --repo wheresryan22/anatomy \
    --ref 1482e8469b0a9e0d8cc18ea2740a01423d29ae80 \
    --path . --name anatomy --dest "$DEST" >/dev/null
fi
install_sparse animate cth9191/animate \
  7e5eb56feb2dd573f890e1b7b34748af43d58263 plugins/animate/skills/animate
install_sparse javascript-animation iart-ai/javascript-animation-skills \
  060f7467a6e5ae5b57c90c9cb1b3508c13b88e49 skills/javascript-animation
install_sparse baoyu-diagram JimLiu/baoyu-skills \
  bf1ff076e25f8da4a339eb1c8cf03361fea5ea4c skills/baoyu-diagram
install_sparse diagram-animation iart-ai/explainer-video-skills \
  3c13a1bc360c08503f24f9c9a99fda6d3d35de56 skills/diagram-animation
install_sparse whiteboard-animation iart-ai/explainer-video-skills \
  3c13a1bc360c08503f24f9c9a99fda6d3d35de56 skills/whiteboard-animation
install_sparse bb-video BubbleBrainBB/BB-Video \
  0b6e90e20cac5d64d55049dbc618abf9b3f87481 skills/bb-video
install_sparse painted-anime-film IshaanKalra2103/creative-skills \
  0ff554643924c03334b1d8f6f1c7774675210876 skills/painted-anime-film

echo "Illustration skills are installed under $DEST"

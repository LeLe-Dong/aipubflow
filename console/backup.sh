#!/bin/bash
# 把服务器上的归档快照、索引库和人工覆盖记录拉回本机。
# 服务器丢了也不至于连历史稿和草稿记录一起没。
#
#   ./backup.sh              备份到 ~/.local/share/content-console/backups/<日期>
#   ./backup.sh --keep 30    只保留最近 30 份（默认 14 份）
set -euo pipefail

HOST="${REMOTE_HOST:-124.222.221.182}"
SSH_USER="${REMOTE_USER:-root}"
SSH_KEY="${CONSOLE_SSH_KEY:-$HOME/.ssh/id_ed25519}"
KEEP=14
if [ "${1:-}" = "--keep" ] && [ -n "${2:-}" ]; then KEEP="$2"; fi

BASE="$HOME/.local/share/content-console/backups"
DEST="$BASE/$(date +%Y-%m-%d)"
mkdir -p "$DEST"

SSH=(ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=no)
echo "→ 从 ${SSH_USER}@${HOST} 拉取归档到 $DEST"
"${SSH[@]}" "${SSH_USER}@${HOST}" \
  "tar -C /root/content-console -czf - runs console.db overrides.json 2>/dev/null" \
  | tar -C "$DEST" -xzf -

echo "→ 本次备份：$(du -sh "$DEST" | cut -f1)"

# 只保留最近 N 份；macOS 的 ls -t 按时间倒序
cd "$BASE"
COUNT=$(ls -1 | wc -l | tr -d ' ')
if [ "$COUNT" -gt "$KEEP" ]; then
  ls -1t | tail -n +$((KEEP + 1)) | while read -r old; do
    echo "→ 清理旧备份 $old"
    rm -rf -- "$old"
  done
fi
echo "✓ 完成，当前共 $(ls -1 "$BASE" | wc -l | tr -d ' ') 份备份"

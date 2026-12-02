#!/bin/bash
# 本地开发 → 一键部署
#   ./deploy.sh            只部署本机（界面 + 本地代理）
#   ./deploy.sh --server   同时部署服务器端（app.py + index.html）
#
# 服务器端的改动必须在服务端生效（扫描/归档/核查都在那边跑）；
# 本机那份只负责界面和隧道代理。
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
HOST="${REMOTE_HOST:-124.222.221.182}"
SSH_USER="${REMOTE_USER:-root}"
SSH_KEY="${CONSOLE_SSH_KEY:-$HOME/.ssh/id_ed25519}"
LOCAL_DIR="$HOME/.local/share/content-console"
PLIST="$HOME/Library/LaunchAgents/com.lele.content-console.plist"

# 优先用密钥；没有密钥才退回密码
if [ -f "$SSH_KEY" ]; then
  SSH_BASE=(ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=no)
  SCP_BASE=(scp -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=no)
else
  : "${SSHPASS:?既没有 $SSH_KEY，也没有 export SSHPASS=服务器密码}"
  SSH_BASE=(sshpass -e ssh -o StrictHostKeyChecking=no)
  SCP_BASE=(sshpass -e scp -o StrictHostKeyChecking=no)
fi

echo "→ 本机部署到 $LOCAL_DIR"
mkdir -p "$LOCAL_DIR"
cp "$SRC/local_console.py" "$SRC/index.html" "$LOCAL_DIR/"

if [ "${1:-}" = "--server" ]; then
  echo "→ 服务器部署到 ${SSH_USER}@${HOST}:/root/content-console"
  REMOTE_SKILLS="/root/.hermes/profiles/writer/skills/content-creation"
  "${SSH_BASE[@]}" "${SSH_USER}@${HOST}" \
    "mkdir -p /root/content-console/skills '$REMOTE_SKILLS' /root/.config/systemd/user; \
     if [ -d '$REMOTE_SKILLS/article-writing' ] && [ ! -d '$REMOTE_SKILLS/article-writing.disabled' ]; then \
       mv '$REMOTE_SKILLS/article-writing' '$REMOTE_SKILLS/article-writing.disabled'; \
     fi"
  # 静态资源也要跟着走，否则新功能会因为缺文件而静默失效
  "${SCP_BASE[@]}" "$SRC/app.py" "$SRC/index.html" "$SRC/empty.html" \
    "$SRC/cloudflared-run.sh" \
    "$SRC/dm-sans-regular.ttf" "$SRC/public_pages.py" \
    "$SRC/auth.py" "$SRC/billing.py" "$SRC/requirements.txt" \
    "$SRC/vibepay.env.example" "$SRC/BILLING.md" \
    "$SRC/topic_bank.json" "$SRC/topic_bank_shanghai_benefits.json" \
    "$SRC/smoke_test.py" "$SRC/research.py" \
    "$SRC/auto_images.py" "$SRC/auto_cover.py" "$SRC/auto_growth.py" \
    "$SRC/review_article.py" "$SRC/learn_style.py" "$SRC/browser_images.js" \
    "$SRC/EDITORIAL_STYLE.md" "$SRC/style_audit.py" \
    "$SRC/title_audit.py" "$SRC/visual_audit.py" "$SRC/claim_audit.py" \
    "$SRC/compliance_scan.py" "$SRC/test_compliance.py" "$SRC/trend_research.py" \
    "$SRC/corpus.py" "$SRC/train_corpus.py" "$SRC/agent_runner.py" \
    "$SRC/agent_skills.py" "$SRC/setup_codex_agents.sh" \
    "$SRC/install_illustration_skills.sh" \
    "$SRC/agent-backends.env.example" "$SRC/AGENT_BACKENDS.md" \
    "$SRC/benchmark_quality.py" "$SRC/supervise.py" "$SRC/revise.py" \
    "$SRC/learning_quality.py" "$SRC/learning_guard.py" "$SRC/originality_audit.py" \
    "$SRC/image_history.py" \
    "$SRC/test_learning_quality.py" "$SRC/test_images.py" \
    "$SRC/test_ai_images.py" "$SRC/test_image_history.py" \
    "$SRC/test_billing.py" "$SRC/test_schedules.py" \
    "$SRC/test_agent_runner.py" "$SRC/test_agent_shadow.py" \
    "$SRC/test_writing_modes.py" "$SRC/test_style_coach.py" \
    "$SRC/test_shanghai_benefits.py" \
    "$SRC/test_code_illustrator.py" \
    "$SRC/agent_shadow.py" "$SRC/auto_learn.py" \
    "${SSH_USER}@${HOST}:/root/content-console/"
  "${SCP_BASE[@]}" "$SRC/auto-learn.service" "$SRC/auto-learn.timer" \
    "${SSH_USER}@${HOST}:/root/.config/systemd/user/"
  "${SCP_BASE[@]}" -r "$SRC/samples" \
    "${SSH_USER}@${HOST}:/root/content-console/"
  "${SCP_BASE[@]}" -r "$SRC/public-assets" \
    "${SSH_USER}@${HOST}:/root/content-console/"
  "${SCP_BASE[@]}" -r "$SRC/skills/wechat-human-editor" "$SRC/skills/shuorenhua" \
    "$SRC/skills/wechat-handraw-illustrator" "$SRC/skills/wechat-code-illustrator" \
    "${SSH_USER}@${HOST}:/root/content-console/skills/"
  "${SCP_BASE[@]}" -r "$SRC/skills/wechat-human-editor" "$SRC/skills/shuorenhua" \
    "${SSH_USER}@${HOST}:$REMOTE_SKILLS/"
  "${SCP_BASE[@]}" -r "$SRC/codex-profiles" "$SRC/codex-agents" \
    "${SSH_USER}@${HOST}:/root/content-console/"
  "${SCP_BASE[@]}" "$SRC/writer/SOUL.md" \
    "${SSH_USER}@${HOST}:/root/.hermes/profiles/writer/SOUL.md"
  "${SCP_BASE[@]}" "$SRC/content-console.service" \
    "${SSH_USER}@${HOST}:/root/.config/systemd/user/content-console.service"
  "${SSH_BASE[@]}" "${SSH_USER}@${HOST}" \
    "/root/.local/bin/hermes -p writer config set skills.disabled '[\"article-writing\"]' >/dev/null 2>&1 || true; \
     /root/.local/bin/hermes -p writer skills list >/dev/null && \
     chmod +x /root/content-console/setup_codex_agents.sh && \
     /root/content-console/setup_codex_agents.sh /root/content-console && \
     chmod +x /root/content-console/install_illustration_skills.sh && \
     /root/content-console/install_illustration_skills.sh && \
     if [ ! -x /root/content-console/.venv/bin/python ]; then \
       python3 -m venv /root/content-console/.venv; \
     fi; \
     /root/content-console/.venv/bin/pip install -q -r /root/content-console/requirements.txt && \
     systemctl --user daemon-reload && systemctl --user enable --now auto-learn.timer && \
     systemctl --user restart content-console && sleep 2 && \
     systemctl --user is-active content-console && systemctl --user is-active auto-learn.timer"
fi

echo "→ 重启本机服务"
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
sleep 4

# 注意：不要用 grep -q —— 它会提前关闭管道，配合 pipefail 会误判为失败
if launchctl list | grep content-console >/dev/null 2>&1; then
  echo "✓ 本机已就绪： http://127.0.0.1:8899"
else
  echo "✗ 启动失败，看日志： $LOCAL_DIR/console.err" >&2
  exit 1
fi

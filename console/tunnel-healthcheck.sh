#!/bin/bash
# 隧道健康检查。
#
# 为什么需要：Cloudflare 的 quick tunnel 大约三天就会失效，报
# "Unauthorized: Tunnel not found"。这时候 cloudflared 进程还活着，
# systemd 认为服务正常，但公网已经打不开了。
#
# 每 10 分钟跑一次：公网地址取不到 200 就重启隧道（会分配新地址，
# 新地址由 cloudflared-run.sh 自动写回 public-url.txt，控制台设置页会显示）。

set -uo pipefail

URL_FILE="/root/content-console/public-url.txt"
UNIT="cloudflared-content-console.service"

restart_tunnel() {
  echo "$(date -Is) $1，重启隧道"
  rm -f "$URL_FILE"
  systemctl restart "$UNIT"
}

URL="$(cat "$URL_FILE" 2>/dev/null || true)"
if [ -z "$URL" ]; then
  restart_tunnel "没有公网地址记录"
  exit 0
fi

CODE="$(curl -s -o /dev/null -m 20 -w '%{http_code}' "$URL/" 2>/dev/null || echo 000)"
if [ "$CODE" != "200" ]; then
  restart_tunnel "公网返回 $CODE"
  exit 0
fi

# 顺利的话什么都不打印，避免日志噪音
exit 0

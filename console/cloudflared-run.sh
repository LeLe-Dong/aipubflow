#!/bin/bash
# Cloudflare quick tunnel for the content console.
# Quick tunnels rotate their hostname. Keep both the public display URL and
# payment callbacks in sync whenever a new hostname is assigned.
set -uo pipefail

URL_FILE="${URL_FILE:-/root/content-console/public-url.txt}"
PAY_ENV="${PAY_ENV:-/root/content-console/vibepay.env}"
TARGET="${TARGET:-http://127.0.0.1:8443}"
CFD="${CFD:-/usr/bin/cloudflared}"

rm -f "$URL_FILE"
trap 'rm -f "$URL_FILE"' EXIT

"$CFD" tunnel --url "$TARGET" --no-autoupdate 2>&1 |
while IFS= read -r line; do
  printf '%s\n' "$line"
  if [ -s "$URL_FILE" ]; then
    continue
  fi
  url=$(printf '%s' "$line" |
    grep -oE 'https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com' |
    head -1)
  if [ -z "${url:-}" ]; then
    continue
  fi
  printf '%s' "$url" > "$URL_FILE"
  if [ -f "$PAY_ENV" ]; then
    sed -i \
      -e "s#^VIBEPAY_NOTIFY_URL=.*#VIBEPAY_NOTIFY_URL=$url/api/payments/alipay/notify#" \
      -e "s#^VIBEPAY_RETURN_URL=.*#VIBEPAY_RETURN_URL=$url/billing/return#" \
      "$PAY_ENV"
    systemctl --user restart content-console >/dev/null 2>&1 || true
  fi
  printf '%s\n' "==== 公网地址已同步: $url ===="
done

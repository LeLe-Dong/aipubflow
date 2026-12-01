# 公网访问

## 当前对外入口

```
https://parameters-hoped-article-diy.trycloudflare.com
```

`aipubflow.asia` 当前被腾讯云备案边缘层拦截，暂不作为对外入口。
Cloudflare quick tunnel 由 `cloudflared-content-console.service` 维护；
隧道重启后地址会变化，以 `/root/content-console/public-url.txt` 为准。

拓扑：

```
浏览器
  ↓ HTTPS（Let's Encrypt）
nginx :80/:443
  ↓ HTTP
内容控制台 127.0.0.1:8899
```

- DNS：DNSPod，`@` 与 `www` 均指向 `124.222.221.182`。
- 证书：`/etc/letsencrypt/live/aipubflow.asia/`，Nginx 自动续期。
- HTTP 会 301 跳转到 HTTPS。
- 登录接口 10 次/分钟限流，其他接口 180 次/分钟限流。
- 支付通知接口不套用普通接口限流，避免支付宝异步通知被误伤。

## 配置文件

| 文件 | 作用 |
| --- | --- |
| `/etc/nginx/sites-available/aipubflow.asia` | 正式域名反向代理 |
| `/root/content-console/public-url.txt` | 平台当前公网地址 |
| `/root/content-console/vibepay.env` | Vibe Pay 支付与回调配置 |
| `/etc/letsencrypt/live/aipubflow.asia/` | TLS 证书 |

仓库源文件：

- `console/nginx-aipubflow.conf`
- `console/vibepay.env.example`
- `console/deploy.sh`

## 检查命令

```bash
nginx -t
systemctl is-active nginx
systemctl --user is-active content-console
certbot certificates
curl -I https://aipubflow.asia/login
```

## 回退通道

ICP 备案完成前继续使用 Cloudflare quick tunnel。支付通知和返回地址也必须随隧道地址同步更新。

#!/usr/bin/env python3
"""本地内容工作台：把腾讯云上的控制台搬到本机访问。

本机只跑一个代理：界面在本地渲染，/api、/files、/preview 通过 SSH 隧道
转发到服务器上的控制台。执行后端（Hermes agent + 内容流水线）仍然在服务器上，
所以这里不需要任何云端公网暴露，也不需要登录鉴权。

用法：
    python3 local_console.py                 # 只听 127.0.0.1
    python3 local_console.py --lan           # 允许同局域网设备访问（注意风险）
    python3 local_console.py --port 9000     # 换本地端口

环境变量：
    REMOTE_HOST   服务器地址（默认 124.222.221.182）
    REMOTE_USER   SSH 用户（默认 root）
    REMOTE_PORT   服务器上控制台端口（默认 8899）
    CONSOLE_SSH_KEY  SSH 私钥路径（默认 ~/.ssh/id_ed25519）
    SSHPASS       仅在没有可用私钥时才用；不设则交互式输入一次
"""
from __future__ import annotations

import getpass
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REMOTE_HOST = os.environ.get("REMOTE_HOST", "124.222.221.182")
REMOTE_USER = os.environ.get("REMOTE_USER", "root")
REMOTE_PORT = int(os.environ.get("REMOTE_PORT", "8899"))
TUNNEL_PORT = int(os.environ.get("TUNNEL_PORT", "18899"))
LOCAL_PORT = int(os.environ.get("LOCAL_PORT", "8899"))
SSH_KEY = os.environ.get("CONSOLE_SSH_KEY") or str(Path.home() / ".ssh" / "id_ed25519")
LOCAL_ONLY = "--lan" not in sys.argv
if "--port" in sys.argv:
    LOCAL_PORT = int(sys.argv[sys.argv.index("--port") + 1])
BIND = "127.0.0.1" if LOCAL_ONLY else "0.0.0.0"

LOCAL_PATHS = {"/", "/index.html"}


# ---------------- SSH 隧道：进程存活期间保持，断了自动重连 ----------------

def ssh_base() -> list:
    """有私钥就走密钥登录，没有才退回密码。"""
    if Path(SSH_KEY).is_file():
        return ["ssh", "-i", SSH_KEY, "-o", "IdentitiesOnly=yes",
                "-o", "PreferredAuthentications=publickey"]
    return ["sshpass", "-e", "ssh"]


def ensure_password():
    if Path(SSH_KEY).is_file() or os.environ.get("SSHPASS"):
        return
    os.environ["SSHPASS"] = getpass.getpass(
        f"没有找到 {SSH_KEY}，请输入 {REMOTE_USER}@{REMOTE_HOST} 的 SSH 密码：")


def tunnel_worker():
    cmd = ssh_base() + [
        "-N",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-L", f"127.0.0.1:{TUNNEL_PORT}:127.0.0.1:{REMOTE_PORT}",
        f"{REMOTE_USER}@{REMOTE_HOST}",
    ]
    while True:
        try:
            subprocess.run(cmd, check=False)
        except FileNotFoundError:
            print("找不到 ssh/sshpass：确认系统里有 ssh，或装 sshpass", file=sys.stderr)
            os._exit(1)
        print("隧道断开，3 秒后重连…", file=sys.stderr)
        time.sleep(3)


def wait_for_tunnel(timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", TUNNEL_PORT), timeout=2):
                return True
        except OSError:
            time.sleep(0.4)
    return False


# ---------------- 代理 ----------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _local(self):
        body = (HERE / "index.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _proxy(self, method: str):
        n = int(self.headers.get("Content-Length") or 0)
        payload = self.rfile.read(n) if n else b""
        try:
            sock = socket.create_connection(("127.0.0.1", TUNNEL_PORT), timeout=30)
        except OSError as e:
            self.send_response(502)
            msg = f"隧道不可用：{e}".encode()
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return
        head = [f"{method} {self.path} HTTP/1.1"]
        for k, v in self.headers.items():
            if k.lower() in ("connection", "proxy-connection", "host"):
                continue
            head.append(f"{k}: {v}")
        head.append(f"Host: 127.0.0.1:{REMOTE_PORT}")
        head.append("Connection: close")
        raw_req = ("\r\n".join(head) + "\r\n\r\n").encode("utf-8")
        try:
            sock.sendall(raw_req + payload)
            chunks = []
            while True:
                b = sock.recv(65536)
                if not b:
                    break
                chunks.append(b)
        finally:
            sock.close()
        raw = b"".join(chunks)
        if b"\r\n\r\n" not in raw:
            self.send_response(502)
            self.end_headers()
            return
        head_raw, _, body = raw.partition(b"\r\n\r\n")
        lines = head_raw.split(b"\r\n")
        status = lines[0]
        hdrs = [l for l in lines[1:]
                if not l.lower().startswith((b"connection:", b"keep-alive:", b"content-length:"))]
        chunked = any(l.lower().startswith(b"transfer-encoding:") for l in hdrs)
        out = [status] + hdrs + [b"Connection: close"]
        if not chunked:
            out.append(b"Content-Length: " + str(len(body)).encode())
        self.wfile.write(b"\r\n".join(out) + b"\r\n\r\n" + body)

    def do_GET(self):
        if self.path.split("?")[0] in LOCAL_PATHS:
            self._local()
        else:
            self._proxy("GET")

    def do_POST(self):
        self._proxy("POST")

    def do_HEAD(self):
        self._proxy("HEAD")


def main():
    ensure_password()
    threading.Thread(target=tunnel_worker, daemon=True).start()
    if not wait_for_tunnel():
        print("隧道建立失败：检查网络、密码或服务器地址。", file=sys.stderr)
        sys.exit(2)
    url = f"http://127.0.0.1:{LOCAL_PORT}/"
    print(f"本地内容工作台已就绪：{url}")
    if not LOCAL_ONLY:
        print(f"⚠ 已开放局域网访问（{BIND}:{LOCAL_PORT}）——同网段任何人都能推草稿。")
    srv = ThreadingHTTPServer((BIND, LOCAL_PORT), Handler)
    if "--no-open" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()

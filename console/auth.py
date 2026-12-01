#!/usr/bin/env python3
"""多租户的账号与会话。

只用标准库：密码用 PBKDF2 存哈希，会话是 HMAC 签名的 cookie——服务端不存
会话表，重启后已登录的人不用重新登（签名密钥落在文件里）。

设计取舍：这里不做注册、不发邮件、不做验证码。第一个用户在网页上自己创建，
之后由管理员在平台里加人。对外做 SaaS 才需要的那套流程不在这个范围里。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets as pysecrets
import sqlite3
import time
from pathlib import Path

PBKDF2_ROUNDS = 120_000
SESSION_DAYS = 30
COOKIE_NAME = "console_session"


class Auth:
    def __init__(self, db_path: Path, key_path: Path):
        self.db_path = Path(db_path)
        self.key_path = Path(key_path)
        self._key = self._load_key()
        self._init_db()

    # ---------- 基础设施 ----------

    def _load_key(self) -> bytes:
        if self.key_path.is_file():
            raw = self.key_path.read_text(encoding="utf-8").strip()
            if len(raw) >= 32:
                return raw.encode()
        key = pysecrets.token_hex(32)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        self.key_path.write_text(key, encoding="utf-8")
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        return key.encode()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        conn = self._conn()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS users("
                "id TEXT PRIMARY KEY, name TEXT UNIQUE, salt TEXT, hash TEXT,"
                "role TEXT, created_at TEXT, last_login TEXT)")
            conn.commit()
        finally:
            conn.close()

    # ---------- 用户 ----------

    @staticmethod
    def _hash(password: str, salt: str) -> str:
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), PBKDF2_ROUNDS)
        return dk.hex()

    def needs_setup(self) -> bool:
        conn = self._conn()
        try:
            return conn.execute("SELECT COUNT(*) n FROM users").fetchone()["n"] == 0
        finally:
            conn.close()

    def create_user(self, name: str, password: str, role: str = "member") -> dict:
        name = (name or "").strip()[:32]
        if len(name) < 2:
            return {"ok": False, "error": "用户名至少 2 个字"}
        if len(password or "") < 8:
            return {"ok": False, "error": "密码至少 8 位"}
        salt = pysecrets.token_hex(16)
        uid = pysecrets.token_hex(8)
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO users(id,name,salt,hash,role,created_at,last_login)"
                " VALUES(?,?,?,?,?,?,?)",
                (uid, name, salt, self._hash(password, salt), role,
                 time.strftime("%Y-%m-%dT%H:%M:%S%z"), ""))
            conn.commit()
        except sqlite3.IntegrityError:
            return {"ok": False, "error": "用户名已经存在"}
        finally:
            conn.close()
        return {"ok": True, "user": {"id": uid, "name": name, "role": role}}

    def upsert_user(self, name: str, password: str, role: str) -> dict:
        """Create or reset a managed account, used for the public demo login."""
        name = (name or "").strip()[:32]
        if len(name) < 2 or len(password or "") < 8:
            return {"ok": False, "error": "体验账号配置无效"}
        salt = pysecrets.token_hex(16)
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT id FROM users WHERE name=?", (name,)).fetchone()
            if row:
                uid = row["id"]
                conn.execute(
                    "UPDATE users SET salt=?,hash=?,role=? WHERE id=?",
                    (salt, self._hash(password, salt), role, uid))
            else:
                uid = pysecrets.token_hex(8)
                conn.execute(
                    "INSERT INTO users(id,name,salt,hash,role,created_at,last_login)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (uid, name, salt, self._hash(password, salt), role,
                     time.strftime("%Y-%m-%dT%H:%M:%S%z"), ""))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "user": {"id": uid, "name": name, "role": role}}

    def verify(self, name: str, password: str):
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM users WHERE name=?", ((name or "").strip(),)).fetchone()
            if not row:
                return None
            if not hmac.compare_digest(row["hash"], self._hash(password or "", row["salt"])):
                return None
            conn.execute("UPDATE users SET last_login=? WHERE id=?",
                         (time.strftime("%Y-%m-%dT%H:%M:%S%z"), row["id"]))
            conn.commit()
            return {"id": row["id"], "name": row["name"], "role": row["role"]}
        finally:
            conn.close()

    def get_user(self, uid: str):
        if not uid:
            return None
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            return {"id": row["id"], "name": row["name"], "role": row["role"]} if row else None
        finally:
            conn.close()

    def list_users(self) -> list:
        conn = self._conn()
        try:
            return [{"id": r["id"], "name": r["name"], "role": r["role"],
                     "created_at": r["created_at"], "last_login": r["last_login"]}
                    for r in conn.execute("SELECT * FROM users ORDER BY created_at")]
        finally:
            conn.close()

    def set_password(self, uid: str, password: str) -> dict:
        if len(password or "") < 8:
            return {"ok": False, "error": "密码至少 8 位"}
        salt = pysecrets.token_hex(16)
        conn = self._conn()
        try:
            conn.execute("UPDATE users SET salt=?, hash=? WHERE id=?",
                         (salt, self._hash(password, salt), uid))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def set_role(self, uid: str, role: str) -> dict:
        """改角色。管理员能看到全部数据、也能管理账号和用户。"""
        if role not in ("admin", "member", "demo"):
            return {"ok": False, "error": "角色只能是 admin、member 或 demo"}
        conn = self._conn()
        try:
            row = conn.execute("SELECT role FROM users WHERE id=?", (uid,)).fetchone()
            if not row:
                return {"ok": False, "error": "没有这个用户"}
            if row["role"] == "admin" and role != "admin":
                # 别把最后一个管理员降级，否则没人能管了
                admins = conn.execute(
                    "SELECT COUNT(*) n FROM users WHERE role='admin'").fetchone()["n"]
                if admins <= 1:
                    return {"ok": False, "error": "至少要留一个管理员"}
            conn.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "role": role}

    def delete_user(self, uid: str) -> dict:
        conn = self._conn()
        try:
            n = conn.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
            if n <= 1:
                return {"ok": False, "error": "至少保留一个用户"}
            conn.execute("DELETE FROM users WHERE id=?", (uid,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    # ---------- 会话 ----------

    def make_cookie(self, uid: str) -> str:
        exp = int(time.time()) + SESSION_DAYS * 86400
        payload = "%s.%d" % (uid, exp)
        sig = hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()[:40]
        return payload + "." + sig

    def read_cookie(self, cookie: str):
        if not cookie:
            return None
        parts = cookie.split(".")
        if len(parts) != 3:
            return None
        uid, exp, sig = parts
        payload = "%s.%s" % (uid, exp)
        want = hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()[:40]
        if not hmac.compare_digest(sig, want):
            return None
        try:
            if int(exp) < time.time():
                return None
        except ValueError:
            return None
        return self.get_user(uid)


def parse_cookies(header: str) -> dict:
    out = {}
    for part in (header or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out

#!/usr/bin/env python3
"""按成功文章计费：额度预占、结算、Vibe Pay 订单与支付宝回调。

计费单位是可交付的文章，不是模型调用或建任务次数。任务开始时先冻结一次
额度，只有文章进入 ready/drafted 才结算；取消、中断或失败会退回。支付到账
只认服务端验签后的异步通知或主动查询，不信任浏览器返回页。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


CST = timezone(timedelta(hours=8))
FREE_TRIAL_ARTICLES = 5
PLANS = (
    {"id": "starter", "name": "起步包", "articles": 5,
     "amount_fen": 10, "note": "体验价，适合先验证完整成稿流程"},
    {"id": "standard", "name": "标准包", "articles": 15,
     "amount_fen": 990, "note": "适合个人账号稳定更新"},
    {"id": "studio", "name": "工作室包", "articles": 50,
     "amount_fen": 2990, "note": "适合内容工作室持续产出"},
    {"id": "team", "name": "团队包", "articles": 200,
     "amount_fen": 4990, "note": "适合团队批量生产"},
)
PLAN_BY_ID = {p["id"]: p for p in PLANS}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _now() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def _money(fen: int) -> str:
    return "%.2f" % (Decimal(int(fen)) / Decimal(100))


def _unit_price(fen: int, articles: int) -> str:
    value = (Decimal(int(fen)) / Decimal(100) / Decimal(int(articles)))
    text = format(value.quantize(Decimal("0.0001")), "f")
    return text.rstrip("0").rstrip(".")


def _fen(raw) -> int | None:
    try:
        value = Decimal(str(raw)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return int(value * 100)


@dataclass(frozen=True)
class PaymentConfig:
    enabled: bool = False
    enforce: bool = False
    admin_exempt: bool = True
    app_id: str = ""
    private_key_path: str = ""
    public_key_path: str = ""
    private_key: str = ""
    public_key: str = ""
    seller_id: str = ""
    notify_url: str = ""
    return_url: str = ""
    gateway: str = "https://openapi.alipay.com/gateway.do"

    @classmethod
    def from_env(cls) -> "PaymentConfig":
        return cls(
            enabled=_env_bool("VIBEPAY_ENABLED"),
            enforce=_env_bool("BILLING_ENFORCE"),
            admin_exempt=_env_bool("BILLING_ADMIN_EXEMPT", True),
            app_id=os.environ.get("VIBEPAY_APP_ID", "").strip(),
            private_key_path=os.environ.get("VIBEPAY_PRIVATE_KEY_PATH", "").strip(),
            public_key_path=os.environ.get("VIBEPAY_PUBLIC_KEY_PATH", "").strip(),
            private_key=os.environ.get("VIBEPAY_PRIVATE_KEY", ""),
            public_key=os.environ.get("VIBEPAY_PUBLIC_KEY", ""),
            seller_id=os.environ.get("VIBEPAY_SELLER_ID", "").strip(),
            notify_url=os.environ.get("VIBEPAY_NOTIFY_URL", "").strip(),
            return_url=os.environ.get("VIBEPAY_RETURN_URL", "").strip(),
            gateway=(os.environ.get("VIBEPAY_GATEWAY", "").strip()
                     or "https://openapi.alipay.com/gateway.do"),
        )

    def _key(self, path: str, inline: str) -> str:
        if path:
            try:
                return Path(path).read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return (inline or "").strip()

    @property
    def application_private_key(self) -> str:
        return self._key(self.private_key_path, self.private_key)

    @property
    def alipay_public_key(self) -> str:
        return self._key(self.public_key_path, self.public_key)

    def missing(self) -> list:
        missing = []
        if not self.app_id:
            missing.append("VIBEPAY_APP_ID")
        if not self.application_private_key:
            missing.append("VIBEPAY_PRIVATE_KEY_PATH")
        if not self.alipay_public_key:
            missing.append("VIBEPAY_PUBLIC_KEY_PATH")
        if not self.notify_url:
            missing.append("VIBEPAY_NOTIFY_URL")
        if not self.return_url:
            missing.append("VIBEPAY_RETURN_URL")
        return missing

    @property
    def configured(self) -> bool:
        return self.enabled and not self.missing()


def _raw_key(value: str) -> str:
    """SDK 接收无 PEM 头尾的原始密钥内容，磁盘上的密钥文件不变。"""
    return "".join(
        line.strip() for line in (value or "").splitlines()
        if line.strip() and not line.strip().startswith("-----"))


def sign_content(params: dict) -> bytes:
    pairs = []
    for key, value in params.items():
        if key in ("sign", "sign_type") or value is None or value == "":
            continue
        pairs.append((key, str(value)))
    pairs.sort(key=lambda item: item[0])
    return "&".join("%s=%s" % pair for pair in pairs).encode("utf-8")


class Billing:
    def __init__(self, db_path: Path, config: PaymentConfig | None = None):
        self.db_path = Path(db_path)
        self.config = config or PaymentConfig.from_env()
        self._sdk_client = None
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        conn = self._conn()
        try:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS billing_accounts("
                "user_id TEXT PRIMARY KEY, free_remaining INTEGER NOT NULL DEFAULT 5,"
                "paid_remaining INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS billing_orders("
                "out_trade_no TEXT PRIMARY KEY, user_id TEXT NOT NULL,"
                "plan_id TEXT NOT NULL, article_count INTEGER NOT NULL,"
                "amount_fen INTEGER NOT NULL, status TEXT NOT NULL,"
                "client_request_id TEXT NOT NULL, alipay_trade_no TEXT DEFAULT '',"
                "notify_id TEXT DEFAULT '', created_at TEXT NOT NULL,"
                "paid_at TEXT DEFAULT '', payload_json TEXT DEFAULT '{}',"
                "UNIQUE(user_id, client_request_id));"
                "CREATE INDEX IF NOT EXISTS billing_orders_user "
                "ON billing_orders(user_id, created_at DESC);"
                "CREATE TABLE IF NOT EXISTS billing_reservations("
                "hold_id TEXT PRIMARY KEY, run_id TEXT UNIQUE, user_id TEXT NOT NULL,"
                "source TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,"
                "settled_at TEXT DEFAULT '');"
                "CREATE INDEX IF NOT EXISTS billing_reservations_run "
                "ON billing_reservations(run_id);"
                "CREATE TABLE IF NOT EXISTS billing_ledger("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,"
                "delta INTEGER NOT NULL, kind TEXT NOT NULL, run_id TEXT DEFAULT '',"
                "order_no TEXT DEFAULT '', note TEXT DEFAULT '', at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS billing_refunds("
                "out_request_no TEXT PRIMARY KEY, order_no TEXT NOT NULL,"
                "amount_fen INTEGER NOT NULL, status TEXT NOT NULL,"
                "fund_change TEXT DEFAULT '', alipay_trade_no TEXT DEFAULT '',"
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
                "payload_json TEXT DEFAULT '{}');"
                "CREATE INDEX IF NOT EXISTS billing_refunds_order "
                "ON billing_refunds(order_no, created_at DESC);"
            )
            conn.commit()
        finally:
            conn.close()

    def ensure_account(self, user_id: str, conn=None):
        own = conn is None
        conn = conn or self._conn()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO billing_accounts"
                "(user_id,free_remaining,paid_remaining,updated_at) VALUES(?,?,?,?)",
                (user_id, FREE_TRIAL_ARTICLES, 0, _now()))
            if own:
                conn.commit()
        finally:
            if own:
                conn.close()

    def _ledger(self, conn, user_id: str, delta: int, kind: str,
                run_id: str = "", order_no: str = "", note: str = ""):
        conn.execute(
            "INSERT INTO billing_ledger(user_id,delta,kind,run_id,order_no,note,at)"
            " VALUES(?,?,?,?,?,?,?)",
            (user_id, delta, kind, run_id, order_no, note, _now()))

    def _activate(self, conn, reservation, hold_id: str, user_id: str) -> dict:
        row = conn.execute(
            "SELECT free_remaining,paid_remaining FROM billing_accounts WHERE user_id=?",
            (user_id,)).fetchone()
        if not row:
            return {"ok": False, "error": "计费账户不存在"}
        if row["free_remaining"] > 0:
            source, column = "free", "free_remaining"
        elif row["paid_remaining"] > 0:
            source, column = "paid", "paid_remaining"
        else:
            return {
                "ok": False, "needs_payment": True,
                "error": "免费和付费文章额度都已用完",
                "free_remaining": row["free_remaining"],
                "paid_remaining": row["paid_remaining"],
                "plans": self.plans(),
            }
        conn.execute(
            "UPDATE billing_accounts SET %s=%s-1,updated_at=? WHERE user_id=?"
            % (column, column), (_now(), user_id))
        if reservation:
            conn.execute(
                "UPDATE billing_reservations SET source=?,status='reserved',"
                "settled_at='' WHERE hold_id=?",
                (source, hold_id))
        else:
            conn.execute(
                "INSERT INTO billing_reservations"
                "(hold_id,run_id,user_id,source,status,created_at,settled_at)"
                " VALUES(?,NULL,?,?,'reserved',?,'')",
                (hold_id, user_id, source, _now()))
        updated = conn.execute(
            "SELECT free_remaining,paid_remaining FROM billing_accounts WHERE user_id=?",
            (user_id,)).fetchone()
        return {
            "ok": True, "hold_id": hold_id, "source": source,
            "free_remaining": updated["free_remaining"],
            "paid_remaining": updated["paid_remaining"],
        }

    def reserve(self, user_id: str, hold_id: str = "") -> dict:
        user_id = (user_id or "").strip()
        if not user_id:
            return {"ok": False, "error": "缺少计费用户"}
        hold_id = (hold_id or uuid.uuid4().hex).strip()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self.ensure_account(user_id, conn)
            existing = conn.execute(
                "SELECT * FROM billing_reservations WHERE hold_id=?",
                (hold_id,)).fetchone()
            if existing and existing["user_id"] != user_id:
                conn.rollback()
                return {"ok": False, "error": "额度预占不属于当前用户"}
            if existing and existing["status"] in ("reserved", "settled"):
                conn.rollback()
                return {"ok": True, "hold_id": hold_id,
                        "source": existing["source"], "idempotent": True}
            result = self._activate(conn, existing, hold_id, user_id)
            if not result.get("ok"):
                conn.rollback()
                return result
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_hold_active(self, hold_id: str, user_id: str) -> dict:
        if not hold_id:
            return {"ok": False, "error": "缺少额度预占"}
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM billing_reservations WHERE hold_id=?",
                (hold_id,)).fetchone()
            if row and row["user_id"] != user_id:
                conn.rollback()
                return {"ok": False, "error": "额度预占不属于当前用户"}
            if row and row["status"] in ("reserved", "settled"):
                conn.rollback()
                return {"ok": True, "source": row["source"]}
            self.ensure_account(user_id, conn)
            result = self._activate(conn, row, hold_id, user_id)
            if not result.get("ok"):
                conn.rollback()
                return result
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def bind(self, hold_id: str, run_id: str, user_id: str) -> dict:
        if not hold_id:
            return {"ok": False, "error": "缺少额度预占"}
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM billing_reservations WHERE hold_id=?",
                (hold_id,)).fetchone()
            if not row or row["user_id"] != user_id:
                conn.rollback()
                return {"ok": False, "error": "额度预占无效"}
            other = conn.execute(
                "SELECT hold_id FROM billing_reservations WHERE run_id=?",
                (run_id,)).fetchone()
            if other and other["hold_id"] != hold_id:
                conn.rollback()
                return {"ok": False, "error": "该任务已经绑定另一笔额度"}
            conn.execute(
                "UPDATE billing_reservations SET run_id=? WHERE hold_id=?",
                (run_id, hold_id))
            conn.commit()
            return {"ok": True}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _release(self, where: str, value: str) -> dict:
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM billing_reservations WHERE " + where,
                (value,)).fetchone()
            if not row or row["status"] != "reserved":
                conn.rollback()
                return {"ok": bool(row), "status": row["status"] if row else "missing"}
            column = ("free_remaining" if row["source"] == "free"
                      else "paid_remaining")
            conn.execute(
                "UPDATE billing_accounts SET %s=%s+1,updated_at=? WHERE user_id=?"
                % (column, column), (_now(), row["user_id"]))
            conn.execute(
                "UPDATE billing_reservations SET status='released',settled_at=? "
                "WHERE hold_id=?", (_now(), row["hold_id"]))
            self._ledger(conn, row["user_id"], 1, "release",
                         run_id=row["run_id"] or "",
                         note="任务未产出成稿，退回额度")
            conn.commit()
            return {"ok": True, "source": row["source"]}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def release_hold(self, hold_id: str) -> dict:
        return self._release("hold_id=?", hold_id)

    def release_run(self, run_id: str) -> dict:
        return self._release("run_id=?", run_id)

    def ensure_run_reservation(self, run_id: str, user_id: str) -> dict:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM billing_reservations WHERE run_id=?",
                (run_id,)).fetchone()
        finally:
            conn.close()
        if row:
            return self.ensure_hold_active(row["hold_id"], user_id)
        return self.reserve(user_id, "run:" + run_id)

    def settle_run(self, run_id: str) -> dict:
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM billing_reservations WHERE run_id=?",
                (run_id,)).fetchone()
            if not row:
                conn.rollback()
                return {"ok": False, "status": "missing"}
            if row["status"] == "settled":
                conn.rollback()
                return {"ok": True, "status": "settled", "idempotent": True}
            if row["status"] != "reserved":
                conn.rollback()
                return {"ok": False, "status": row["status"]}
            conn.execute(
                "UPDATE billing_reservations SET status='settled',settled_at=? "
                "WHERE hold_id=?", (_now(), row["hold_id"]))
            self._ledger(conn, row["user_id"], -1, "article",
                         run_id=run_id, note="成功生成一篇文章")
            conn.commit()
            return {"ok": True, "status": "settled", "source": row["source"]}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def plans(self) -> list:
        return [dict(p, amount=_money(p["amount_fen"]),
                     unit_price=_unit_price(p["amount_fen"], p["articles"]))
                for p in PLANS]

    def account_public(self, user_id: str, is_admin: bool = False) -> dict:
        unlimited = bool(is_admin and self.config.admin_exempt)
        free_remaining = paid_remaining = None
        if not unlimited:
            conn = self._conn()
            try:
                self.ensure_account(user_id, conn)
                conn.commit()
                row = conn.execute(
                    "SELECT free_remaining,paid_remaining FROM billing_accounts "
                    "WHERE user_id=?", (user_id,)).fetchone()
                free_remaining = row["free_remaining"]
                paid_remaining = row["paid_remaining"]
            finally:
                conn.close()
        return {
            "enforce": self.config.enforce,
            "enabled": self.config.enabled,
            "payment_configured": self.config.configured,
            "missing_config": self.config.missing(),
            "unlimited": unlimited,
            "free_remaining": free_remaining,
            "paid_remaining": paid_remaining,
            "total_remaining": (None if unlimited
                                else free_remaining + paid_remaining),
            "free_trial_articles": FREE_TRIAL_ARTICLES,
            "plans": self.plans(),
            "no_auto_renew": True,
        }

    def overview(self, user_id: str, is_admin: bool = False) -> dict:
        out = self.account_public(user_id, is_admin)
        conn = self._conn()
        try:
            orders = [dict(r) for r in conn.execute(
                "SELECT out_trade_no,plan_id,article_count,amount_fen,status,"
                "created_at,paid_at FROM billing_orders WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT 20", (user_id,)).fetchall()]
        finally:
            conn.close()
        for order in orders:
            order["amount"] = _money(order["amount_fen"])
            plan = PLAN_BY_ID.get(order["plan_id"]) or {}
            order["plan_name"] = plan.get("name") or order["plan_id"]
        out["orders"] = orders
        return out

    def create_order(self, user_id: str, plan_id: str,
                     client_request_id: str = "") -> dict:
        plan = PLAN_BY_ID.get((plan_id or "").strip())
        if not plan:
            return {"ok": False, "error": "没有这个文章次数包"}
        client_request_id = ((client_request_id or "").strip()
                             or secrets.token_hex(16))[:80]
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM billing_orders WHERE user_id=? AND client_request_id=?",
                (user_id, client_request_id)).fetchone()
            if existing:
                conn.rollback()
                return self._order_result(existing)
            order_no = "CC" + datetime.now(CST).strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:12].upper()
            conn.execute(
                "INSERT INTO billing_orders(out_trade_no,user_id,plan_id,"
                "article_count,amount_fen,status,client_request_id,created_at)"
                " VALUES(?,?,?,?,?,'created',?,?)",
                (order_no, user_id, plan["id"], plan["articles"],
                 plan["amount_fen"], client_request_id, _now()))
            row = conn.execute(
                "SELECT * FROM billing_orders WHERE out_trade_no=?",
                (order_no,)).fetchone()
            conn.commit()
            return self._order_result(row)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _order_result(self, row) -> dict:
        if not row:
            return {"ok": False, "error": "订单不存在"}
        plan = PLAN_BY_ID.get(row["plan_id"]) or {}
        return {
            "ok": True, "order": {
                "out_trade_no": row["out_trade_no"],
                "plan_id": row["plan_id"],
                "plan_name": plan.get("name") or row["plan_id"],
                "article_count": row["article_count"],
                "amount_fen": row["amount_fen"],
                "amount": _money(row["amount_fen"]),
                "status": row["status"],
                "created_at": row["created_at"],
                "paid_at": row["paid_at"],
            }
        }

    def order(self, out_trade_no: str, user_id: str = "") -> dict:
        conn = self._conn()
        try:
            if user_id:
                row = conn.execute(
                    "SELECT * FROM billing_orders WHERE out_trade_no=? AND user_id=?",
                    (out_trade_no, user_id)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM billing_orders WHERE out_trade_no=?",
                    (out_trade_no,)).fetchone()
            return self._order_result(row)
        finally:
            conn.close()

    def sign(self, params: dict) -> str:
        private_key = _raw_key(self.config.application_private_key)
        if not private_key:
            raise RuntimeError("未配置支付宝应用私钥")
        try:
            from alipay.aop.api.util.SignatureUtils import sign_with_rsa2
            return sign_with_rsa2(
                private_key, sign_content(params).decode("utf-8"), "utf-8")
        except Exception as exc:
            raise RuntimeError(
                "支付宝应用私钥或签名配置无效：%s" % str(exc)[:200])

    def verify(self, params: dict) -> bool:
        public_key = _raw_key(self.config.alipay_public_key)
        signature = str(params.get("sign") or "").strip()
        if not public_key or not signature:
            return False
        try:
            from alipay.aop.api.util.SignatureUtils import verify_with_rsa
            return bool(verify_with_rsa(
                public_key, sign_content(params), signature))
        except Exception:
            return False

    def _client(self):
        if self._sdk_client is not None:
            return self._sdk_client
        try:
            from alipay.aop.api.AlipayClientConfig import AlipayClientConfig
            from alipay.aop.api.DefaultAlipayClient import DefaultAlipayClient
        except ImportError as exc:
            raise RuntimeError("未安装 alipay-sdk-python") from exc
        cfg = AlipayClientConfig()
        cfg.server_url = self.config.gateway
        cfg.app_id = self.config.app_id
        cfg.app_private_key = _raw_key(self.config.application_private_key)
        cfg.alipay_public_key = _raw_key(self.config.alipay_public_key)
        cfg.charset = "utf-8"
        cfg.sign_type = "RSA2"
        self._sdk_client = DefaultAlipayClient(alipay_client_config=cfg)
        return self._sdk_client

    def _execute(self, request, response_key: str) -> dict:
        try:
            parsed = json.loads(self._client().execute(request) or "{}")
            if response_key in parsed:
                return dict(parsed.get(response_key) or {})
            # alipay-sdk-python 3.7.x 的 execute() 已直接返回业务响应体，
            # 某些兼容版本仍包一层 *_response。两种结构都要支持。
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception as exc:
            return {"code": "LOCAL_ERROR", "sub_msg": str(exc)[:240]}

    def checkout(self, out_trade_no: str, subject: str, amount_fen: int) -> dict:
        if not self.config.configured:
            return {
                "ok": False, "error": "支付通道尚未配置",
                "missing_config": self.config.missing(),
            }
        try:
            from alipay.aop.api.request.AlipayTradePagePayRequest import (
                AlipayTradePagePayRequest)
            from alipay.aop.api.domain.AlipayTradePagePayModel import (
                AlipayTradePagePayModel)
            request = AlipayTradePagePayRequest()
            if self.config.notify_url:
                request.notify_url = self.config.notify_url
            if self.config.return_url:
                request.return_url = self.config.return_url
            model = AlipayTradePagePayModel()
            model.out_trade_no = out_trade_no
            model.total_amount = _money(amount_fen)
            model.subject = subject[:128]
            model.product_code = "FAST_INSTANT_TRADE_PAY"
            model.timeout_express = "30m"
            request.biz_model = model
            payment_html = self._client().page_execute(request, "POST")
            return {"ok": True, "method": "HTML",
                    "payment_html": payment_html}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}

    def query_order(self, out_trade_no: str) -> dict:
        if not self.config.configured:
            return {"ok": False, "error": "支付通道尚未配置"}
        try:
            from alipay.aop.api.request.AlipayTradeQueryRequest import (
                AlipayTradeQueryRequest)
            from alipay.aop.api.domain.AlipayTradeQueryModel import (
                AlipayTradeQueryModel)
            request = AlipayTradeQueryRequest()
            model = AlipayTradeQueryModel()
            model.out_trade_no = out_trade_no
            request.biz_model = model
            response = self._execute(
                request, "alipay_trade_query_response")
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}
        if str(response.get("code")) != "10000":
            return {"ok": False, "error": response.get("sub_msg")
                    or response.get("msg") or "支付宝查询失败",
                    "alipay": response}
        return self.apply_trade(response, source="query")

    def apply_trade(self, trade: dict, source: str = "notify",
                    notify_id: str = "") -> dict:
        order_no = str(trade.get("out_trade_no") or "").strip()
        result = self.order(order_no)
        if not result.get("ok"):
            return {"ok": False, "error": "订单不存在"}
        order = result["order"]
        if order["amount_fen"] != _fen(trade.get("total_amount")):
            return {"ok": False, "error": "支付金额与订单不一致"}
        seller = self.config.seller_id
        if seller and trade.get("seller_id") and str(trade["seller_id"]) != seller:
            return {"ok": False, "error": "收款方不匹配"}
        status = str(trade.get("trade_status") or "")
        now = _now()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM billing_orders WHERE out_trade_no=?",
                (order_no,)).fetchone()
            if not row:
                conn.rollback()
                return {"ok": False, "error": "订单不存在"}
            if status in ("TRADE_SUCCESS", "TRADE_FINISHED"):
                if trade.get("out_biz_no") or trade.get("gmt_refund") \
                        or trade.get("refund_fee"):
                    conn.rollback()
                    return {"ok": True, "status": row["status"],
                            "credited": False, "event": "refund"}
                if row["status"] in ("paid", "refunded"):
                    conn.rollback()
                    return {"ok": True, "status": row["status"], "idempotent": True}
                self.ensure_account(row["user_id"], conn)
                conn.execute(
                    "UPDATE billing_orders SET status='paid',alipay_trade_no=?,"
                    "notify_id=?,paid_at=?,payload_json=? WHERE out_trade_no=?",
                    (str(trade.get("trade_no") or ""), notify_id or "",
                     str(trade.get("gmt_payment") or now),
                     json.dumps(trade, ensure_ascii=False)[:12000], order_no))
                conn.execute(
                    "UPDATE billing_accounts SET paid_remaining=paid_remaining+?,"
                    "updated_at=? WHERE user_id=?",
                    (row["article_count"], now, row["user_id"]))
                self._ledger(conn, row["user_id"], row["article_count"],
                             "purchase", order_no=order_no,
                             note="%s · %s" % (source, row["plan_id"]))
                conn.commit()
                return {"ok": True, "status": "paid",
                        "article_count": row["article_count"]}
            if status == "TRADE_CLOSED" and row["status"] in ("created", "pending"):
                conn.execute(
                    "UPDATE billing_orders SET status='closed',payload_json=? "
                    "WHERE out_trade_no=?",
                    (json.dumps(trade, ensure_ascii=False)[:12000], order_no))
                conn.commit()
                return {"ok": True, "status": "closed", "credited": False}
            conn.rollback()
            return {"ok": True, "status": row["status"], "credited": False,
                    "trade_status": status}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def notification(self, params: dict) -> dict:
        if not self.verify(params):
            return {"ok": False, "error": "通知验签失败"}
        if self.config.app_id and str(params.get("app_id") or "") != self.config.app_id:
            return {"ok": False, "error": "app_id 不匹配"}
        seller = str(params.get("seller_id") or "")
        if self.config.seller_id and seller != self.config.seller_id:
            return {"ok": False, "error": "seller_id 不匹配"}
        result = self.apply_trade(
            params, source="notify", notify_id=str(params.get("notify_id") or ""))
        if result.get("ok") and result.get("status") in ("paid", "closed"):
            return {"ok": True}
        return result

    def return_status(self, out_trade_no: str) -> dict:
        known = self.order(out_trade_no)
        if not known.get("ok"):
            return known
        if known["order"]["status"] in ("paid", "partially_refunded", "refunded"):
            return known
        if not self.config.configured:
            return known
        queried = self.query_order(out_trade_no)
        if not queried.get("ok"):
            return {"ok": True, "order": known["order"],
                    "query_error": queried.get("error")}
        latest = self.order(out_trade_no)
        return latest

    def close_order(self, out_trade_no: str) -> dict:
        if not self.config.configured:
            return {"ok": False, "error": "支付通道尚未配置"}
        known = self.order(out_trade_no)
        if not known.get("ok"):
            return known
        if known["order"]["status"] in (
                "paid", "partially_refunded", "refunded"):
            return {"ok": False, "error": "已支付订单不能直接关闭，请走退款"}
        try:
            from alipay.aop.api.request.AlipayTradeCloseRequest import (
                AlipayTradeCloseRequest)
            from alipay.aop.api.domain.AlipayTradeCloseModel import (
                AlipayTradeCloseModel)
            request = AlipayTradeCloseRequest()
            model = AlipayTradeCloseModel()
            model.out_trade_no = out_trade_no
            request.biz_model = model
            response = self._execute(request, "alipay_trade_close_response")
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}
        if str(response.get("code")) != "10000":
            return {"ok": False, "error": response.get("sub_msg")
                    or response.get("msg") or "关闭交易失败",
                    "alipay": response}
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE billing_orders SET status='closed' "
                "WHERE out_trade_no=? AND status IN ('created','pending')",
                (out_trade_no,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "status": "closed"}

    def refund_order(self, out_trade_no: str, amount_fen: int,
                     out_request_no: str = "", reason: str = "") -> dict:
        if not self.config.configured:
            return {"ok": False, "error": "支付通道尚未配置"}
        known = self.order(out_trade_no)
        if not known.get("ok"):
            return known
        order = known["order"]
        if order["status"] not in ("paid", "partially_refunded"):
            return {"ok": False, "error": "只有已支付订单可以退款"}
        amount_fen = int(amount_fen or 0)
        if amount_fen <= 0 or amount_fen > order["amount_fen"]:
            return {"ok": False, "error": "退款金额不合法"}
        out_request_no = ((out_request_no or "").strip()
                          or "RF" + uuid.uuid4().hex[:24].upper())
        conn = self._conn()
        try:
            existing = conn.execute(
                "SELECT * FROM billing_refunds WHERE out_request_no=?",
                (out_request_no,)).fetchone()
            if existing:
                if existing["order_no"] != out_trade_no:
                    return {"ok": False,
                            "error": "退款请求号已用于其他订单"}
                if existing["status"] == "success":
                    return {"ok": True, "status": "success",
                            "idempotent": True,
                            "out_request_no": out_request_no}
                if existing["status"] in ("created", "processing"):
                    return self.query_refund(out_trade_no, out_request_no)
            used = conn.execute(
                "SELECT COALESCE(SUM(amount_fen),0) total FROM billing_refunds "
                "WHERE order_no=? AND status IN "
                "('created','processing','success')",
                (out_trade_no,)).fetchone()["total"] or 0
            if used + amount_fen > order["amount_fen"]:
                return {"ok": False, "error": "累计退款金额超过订单金额"}
            if not existing:
                conn.execute(
                    "INSERT INTO billing_refunds(out_request_no,order_no,"
                    "amount_fen,status,created_at,updated_at) "
                    "VALUES(?,?,?,'created',?,?)",
                    (out_request_no, out_trade_no, amount_fen,
                     _now(), _now()))
                conn.commit()
        finally:
            conn.close()
        try:
            from alipay.aop.api.request.AlipayTradeRefundRequest import (
                AlipayTradeRefundRequest)
            from alipay.aop.api.domain.AlipayTradeRefundModel import (
                AlipayTradeRefundModel)
            request = AlipayTradeRefundRequest()
            model = AlipayTradeRefundModel()
            model.out_trade_no = out_trade_no
            model.refund_amount = _money(amount_fen)
            model.out_request_no = out_request_no
            model.refund_reason = (reason or "用户退款")[:200]
            request.biz_model = model
            response = self._execute(
                request, "alipay_trade_refund_response")
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240],
                    "out_request_no": out_request_no}
        if str(response.get("code")) != "10000":
            self._set_refund_status(
                out_request_no, "failed", "", response)
            return {"ok": False, "error": response.get("sub_msg")
                    or response.get("msg") or "退款请求失败",
                    "alipay": response,
                    "out_request_no": out_request_no}
        fund_change = str(response.get("fund_change") or "")
        if fund_change == "Y":
            self._finish_full_refund(
                out_request_no, amount_fen, response)
            return {"ok": True, "status": "success",
                    "out_request_no": out_request_no,
                    "refund_fee": response.get("refund_fee")}
        self._set_refund_status(
            out_request_no, "processing", fund_change, response)
        return {"ok": True, "status": "processing",
                "out_request_no": out_request_no,
                "fund_change": fund_change}

    def _set_refund_status(self, out_request_no: str, status: str,
                           fund_change: str, response: dict):
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE billing_refunds SET status=?,fund_change=?,"
                "alipay_trade_no=?,payload_json=?,updated_at=? "
                "WHERE out_request_no=?",
                (status, fund_change or "",
                 str(response.get("trade_no") or ""),
                 json.dumps(response, ensure_ascii=False)[:12000],
                 _now(), out_request_no))
            conn.commit()
        finally:
            conn.close()

    def _finish_full_refund(self, out_request_no: str, amount_fen: int,
                            response: dict):
        self._set_refund_status(out_request_no, "success", "Y", response)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            refund = conn.execute(
                "SELECT * FROM billing_refunds WHERE out_request_no=?",
                (out_request_no,)).fetchone()
            if not refund:
                conn.rollback()
                return
            order = conn.execute(
                "SELECT * FROM billing_orders WHERE out_trade_no=?",
                (refund["order_no"],)).fetchone()
            if not order:
                conn.rollback()
                return
            refunded = conn.execute(
                "SELECT COALESCE(SUM(amount_fen),0) total FROM billing_refunds "
                "WHERE order_no=? AND status='success'",
                (refund["order_no"],)).fetchone()["total"] or 0
            status = ("refunded" if refunded >= order["amount_fen"]
                      else "partially_refunded")
            conn.execute(
                "UPDATE billing_orders SET status=? WHERE out_trade_no=?",
                (status, refund["order_no"]))
            if status == "refunded":
                account = conn.execute(
                    "SELECT paid_remaining FROM billing_accounts WHERE user_id=?",
                    (order["user_id"],)).fetchone()
                if account and account["paid_remaining"] >= order["article_count"]:
                    conn.execute(
                        "UPDATE billing_accounts SET paid_remaining=paid_remaining-?,"
                        "updated_at=? WHERE user_id=?",
                        (order["article_count"], _now(), order["user_id"]))
                    self._ledger(
                        conn, order["user_id"], -order["article_count"],
                        "refund", order_no=refund["order_no"],
                        note="整单退款，扣回未使用文章额度")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def query_refund(self, out_trade_no: str, out_request_no: str) -> dict:
        if not self.config.configured:
            return {"ok": False, "error": "支付通道尚未配置"}
        try:
            from alipay.aop.api.request.AlipayTradeFastpayRefundQueryRequest import (
                AlipayTradeFastpayRefundQueryRequest)
            from alipay.aop.api.domain.AlipayTradeFastpayRefundQueryModel import (
                AlipayTradeFastpayRefundQueryModel)
            request = AlipayTradeFastpayRefundQueryRequest()
            model = AlipayTradeFastpayRefundQueryModel()
            model.out_trade_no = out_trade_no
            model.out_request_no = out_request_no
            request.biz_model = model
            response = self._execute(
                request, "alipay_trade_fastpay_refund_query_response")
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}
        if str(response.get("code")) != "10000":
            return {"ok": False, "error": response.get("sub_msg")
                    or response.get("msg") or "退款查询失败",
                    "alipay": response}
        refund_status = str(response.get("refund_status") or "")
        if refund_status == "REFUND_SUCCESS":
            amount = _fen(response.get("refund_amount")) or 0
            self._finish_full_refund(
                out_request_no, amount, response)
            return {"ok": True, "status": "success",
                    "refund_amount": response.get("refund_amount")}
        status = "processing" if refund_status else "unknown"
        self._set_refund_status(out_request_no, status, "", response)
        return {"ok": True, "status": status,
                "refund_status": refund_status,
                "refund_amount": response.get("refund_amount")}

    def grant(self, user_id: str, article_count: int,
              note: str = "管理员发放") -> dict:
        count = max(0, int(article_count))
        if not user_id or not count:
            return {"ok": False, "error": "用户和文章次数必须有效"}
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self.ensure_account(user_id, conn)
            conn.execute(
                "UPDATE billing_accounts SET paid_remaining=paid_remaining+?,"
                "updated_at=? WHERE user_id=?", (count, _now(), user_id))
            self._ledger(conn, user_id, count, "grant", note=note[:200])
            row = conn.execute(
                "SELECT free_remaining,paid_remaining FROM billing_accounts "
                "WHERE user_id=?", (user_id,)).fetchone()
            conn.commit()
            return {"ok": True, "free_remaining": row["free_remaining"],
                    "paid_remaining": row["paid_remaining"]}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


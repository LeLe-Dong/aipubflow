#!/usr/bin/env python3
"""按成功文章计费与支付宝通知的回归测试。"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import rsa

import billing


class BillingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key_dir = tempfile.TemporaryDirectory()
        root = Path(cls.key_dir.name)
        cls.private_key = root / "private.pem"
        cls.public_key = root / "public.pem"
        public, private = rsa.newkeys(2048)
        cls.private_key.write_bytes(private.save_pkcs1("PEM"))
        subprocess.run(
            ["openssl", "rsa", "-pubout", "-in", str(cls.private_key),
             "-out", str(cls.public_key)],
            check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.key_dir.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = billing.PaymentConfig(
            enabled=True, enforce=True, admin_exempt=True,
            app_id="2026000000000001",
            private_key_path=str(self.private_key),
            public_key_path=str(self.public_key),
            seller_id="2088000000000001",
            notify_url="https://example.com/api/payments/alipay/notify",
            return_url="https://example.com/billing/return",
        )
        self.billing = billing.Billing(
            Path(self.temp.name) / "console.db", self.config)

    def tearDown(self):
        self.temp.cleanup()

    def ledger(self):
        conn = self.billing._conn()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM billing_ledger ORDER BY id").fetchall()]
        finally:
            conn.close()

    def test_new_user_has_five_free_articles(self):
        account = self.billing.account_public("user-1")
        self.assertEqual(account["free_remaining"], 5)
        self.assertEqual(account["paid_remaining"], 0)
        self.assertEqual(account["total_remaining"], 5)

    def test_prices_increase_with_package_size(self):
        plans = {plan["id"]: plan for plan in self.billing.plans()}
        self.assertEqual(plans["starter"]["amount_fen"], 10)
        self.assertEqual(plans["standard"]["amount_fen"], 990)
        self.assertEqual(plans["studio"]["amount_fen"], 2990)
        self.assertEqual(plans["team"]["amount_fen"], 4990)
        self.assertEqual(plans["team"]["unit_price"], "0.2495")

    def test_reservation_settles_once_and_release_returns_credit(self):
        hold = self.billing.reserve("user-1", "hold-a")
        self.assertTrue(hold["ok"])
        self.assertEqual(hold["source"], "free")
        self.assertEqual(
            self.billing.account_public("user-1")["total_remaining"], 4)
        self.billing.bind("hold-a", "run-a", "user-1")
        first = self.billing.settle_run("run-a")
        second = self.billing.settle_run("run-a")
        self.assertEqual(first["status"], "settled")
        self.assertTrue(second["idempotent"])
        self.assertEqual(
            self.billing.account_public("user-1")["total_remaining"], 4)
        self.assertEqual([x["kind"] for x in self.ledger()], ["article"])

        hold2 = self.billing.reserve("user-1", "hold-b")
        self.assertTrue(hold2["ok"])
        self.billing.bind("hold-b", "run-b", "user-1")
        self.billing.release_run("run-b")
        self.assertEqual(
            self.billing.account_public("user-1")["total_remaining"], 4)

    def test_retry_reactivates_released_reservation_without_double_charge(self):
        self.billing.reserve("user-1", "hold-retry")
        self.billing.bind("hold-retry", "run-retry", "user-1")
        self.billing.release_run("run-retry")
        again = self.billing.ensure_run_reservation("run-retry", "user-1")
        self.assertTrue(again["ok"])
        self.billing.settle_run("run-retry")
        self.assertEqual(
            self.billing.account_public("user-1")["total_remaining"], 4)

    def test_exhausted_quota_returns_payment_options(self):
        for i in range(5):
            result = self.billing.reserve("user-1", "hold-%s" % i)
            self.assertTrue(result["ok"])
        blocked = self.billing.reserve("user-1", "hold-6")
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["needs_payment"])
        self.assertEqual(blocked["free_remaining"], 0)
        self.assertEqual(len(blocked["plans"]), 4)

    def test_paid_notification_is_verified_and_idempotent(self):
        created = self.billing.create_order("user-1", "starter", "request-1")
        order = created["order"]
        params = {
            "app_id": self.config.app_id,
            "seller_id": self.config.seller_id,
            "out_trade_no": order["out_trade_no"],
            "trade_no": "2026112522000000000001",
            "trade_status": "TRADE_SUCCESS",
            "total_amount": order["amount"],
            "notify_id": "notify-1",
        }
        params["sign_type"] = "RSA2"
        params["sign"] = self.billing.sign(params)
        self.assertTrue(self.billing.verify(params))
        first = self.billing.notification(params)
        second = self.billing.notification(params)
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        account = self.billing.account_public("user-1")
        self.assertEqual(account["paid_remaining"], 5)
        purchases = [x for x in self.ledger() if x["kind"] == "purchase"]
        self.assertEqual(len(purchases), 1)

    def test_notification_rejects_amount_seller_and_app_mismatch(self):
        created = self.billing.create_order("user-1", "starter", "request-2")
        base = {
            "app_id": self.config.app_id,
            "seller_id": self.config.seller_id,
            "out_trade_no": created["order"]["out_trade_no"],
            "trade_no": "2026112522000000000002",
            "trade_status": "TRADE_SUCCESS",
            "total_amount": created["order"]["amount"],
            "notify_id": "notify-2",
        }
        for field, value in (("total_amount", "0.01"),
                             ("seller_id", "wrong"),
                             ("app_id", "wrong")):
            params = dict(base)
            params[field] = value
            params["sign"] = self.billing.sign(params)
            result = self.billing.notification(params)
            self.assertFalse(result["ok"], field)
        self.assertEqual(
            self.billing.account_public("user-1")["paid_remaining"], 0)

    def test_checkout_contains_rsa2_page_pay_fields(self):
        created = self.billing.create_order("user-1", "standard", "request-3")
        checkout = self.billing.checkout(
            created["order"]["out_trade_no"], "内容工作台测试",
            created["order"]["amount_fen"])
        self.assertTrue(checkout["ok"])
        self.assertEqual(checkout["method"], "HTML")
        self.assertIn("alipay.trade.page.pay", checkout["payment_html"])
        self.assertIn("RSA2", checkout["payment_html"])
        self.assertIn("FAST_INSTANT_TRADE_PAY", checkout["payment_html"])

    def test_execute_accepts_direct_sdk_response_body(self):
        class Client:
            def execute(self, _request):
                return '{"code":"40004","sub_msg":"交易不存在"}'

        with mock.patch.object(
                self.billing, "_client", return_value=Client()):
            result = self.billing._execute(
                object(), "alipay_trade_query_response")
        self.assertEqual(result["code"], "40004")
        self.assertEqual(result["sub_msg"], "交易不存在")

    def test_trade_finished_credits_once(self):
        created = self.billing.create_order("user-1", "starter", "request-4")
        trade = {
            "out_trade_no": created["order"]["out_trade_no"],
            "total_amount": created["order"]["amount"],
            "seller_id": self.config.seller_id,
            "trade_status": "TRADE_FINISHED",
        }
        self.assertTrue(self.billing.apply_trade(trade)["ok"])
        self.assertTrue(self.billing.apply_trade(trade)["idempotent"])
        self.assertEqual(
            self.billing.account_public("user-1")["paid_remaining"], 5)

    def test_refund_and_close_delegate_to_sdk_contracts(self):
        created = self.billing.create_order("user-1", "starter", "request-5")
        order_no = created["order"]["out_trade_no"]
        self.billing.apply_trade({
            "out_trade_no": order_no, "total_amount": created["order"]["amount"],
            "seller_id": self.config.seller_id,
            "trade_status": "TRADE_SUCCESS",
        })
        responses = {
            "alipay_trade_refund_response": {
                "code": "10000", "fund_change": "Y",
                "refund_fee": created["order"]["amount"],
                "trade_no": "trade-1"},
            "alipay_trade_fastpay_refund_query_response": {
                "code": "10000", "refund_status": "REFUND_SUCCESS",
                "refund_amount": created["order"]["amount"]},
            "alipay_trade_close_response": {
                "code": "10000", "out_trade_no": order_no},
        }

        def execute(_request, response_key):
            return responses[response_key]

        with mock.patch.object(self.billing, "_execute", side_effect=execute):
            refunded = self.billing.refund_order(
                order_no, created["order"]["amount_fen"],
                "refund-request-1", "测试退款")
            closed = self.billing.close_order(order_no)
        self.assertEqual(refunded["status"], "success")
        self.assertFalse(closed["ok"])
        self.assertEqual(
            self.billing.account_public("user-1")["paid_remaining"], 0)


class BillingSubmitIntegrationTest(unittest.TestCase):
    def setUp(self):
        import app
        self.app = app
        self.temp = tempfile.TemporaryDirectory()
        config = billing.PaymentConfig(enabled=False, enforce=True,
                                       admin_exempt=True)
        self.billing = billing.Billing(
            Path(self.temp.name) / "console.db", config)
        self.old_billing = app.BILLING
        app.BILLING = self.billing
        self.payload = {
            "account": "a",
            "lane": "brief",
            "topic": "宠物医院收费差异怎么判断",
            "content": "从分项报价、检查项目、麻醉与复诊收费讲清楚账单差异。" * 3,
            "owner": "user-1",
            "_is_admin": False,
        }

    def tearDown(self):
        self.app.BILLING = self.old_billing
        self.temp.cleanup()

    def test_submit_blocks_sixth_task_and_forwards_hold_to_creator(self):
        seen = []
        with mock.patch.object(self.app, "user_accounts", return_value=["a"]), \
                mock.patch.object(self.app, "account_busy", return_value=False), \
                mock.patch.object(self.app, "create_job",
                                  side_effect=lambda p: seen.append(p) or {"ok": True}):
            for _ in range(5):
                self.assertTrue(self.app.submit_job(dict(self.payload))["ok"])
            blocked = self.app.submit_job(dict(self.payload))
        self.assertTrue(blocked["needs_payment"])
        self.assertEqual(len(seen), 5)
        self.assertTrue(all(x.get("_billing_hold_id") for x in seen))

    def test_create_failure_releases_reserved_article(self):
        hold = self.billing.reserve("user-1", "hold-fail")
        payload = dict(self.payload, _billing_hold_id=hold["hold_id"],
                       _billing_user_id="user-1")
        with mock.patch.object(
                self.app, "_create_job_locked_impl",
                return_value={"ok": False, "error": "init failed"}):
            result = self.app.create_job(payload)
        self.assertFalse(result["ok"])
        self.assertEqual(
            self.billing.account_public("user-1")["total_remaining"], 5)


if __name__ == "__main__":
    unittest.main()

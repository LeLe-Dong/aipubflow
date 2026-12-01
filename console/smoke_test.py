#!/usr/bin/env python3
"""内容工作台冒烟自检。

把每个接口都打一遍，报告是否正常。原则是「只读优先」：
写接口只测校验路径或幂等路径，绝不对真实数据造成副作用。

用法：
    python3 smoke_test.py
    python3 smoke_test.py --base http://127.0.0.1:8899
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8899"
RESULTS = []
OPENER = None


def call(method: str, path: str, body=None, timeout: int = 90, raw: bool = False):
    """返回 (http_status, payload, error)。raw=True 时 payload 是 bytes。"""
    req = urllib.request.Request(BASE + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        opener = OPENER or urllib.request
        with opener.open(req, data=data, timeout=timeout) as r:
            blob = r.read()
            if raw:
                return r.status, blob, ""
            try:
                return r.status, json.loads(blob or b"{}"), ""
            except ValueError:
                return r.status, {}, "返回的不是 JSON（%s 字节）" % len(blob)
    except urllib.error.HTTPError as e:
        try:
            body_bytes = e.read()
        except Exception:
            body_bytes = b""
        if raw:
            return e.code, body_bytes, ""
        try:
            return e.code, json.loads(body_bytes or b"{}"), ""
        except ValueError:
            return e.code, {}, "HTTP %s" % e.code
    except Exception as e:
        return 0, {}, str(e)[:160]


def check(name: str, ok: bool, detail: str = ""):
    RESULTS.append((name, bool(ok), detail))
    print("%s %-32s %s" % ("✓" if ok else "✗", name, detail))


def main():
    global BASE, OPENER
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--user", default="", help="平台用户名（开了登录之后要填）")
    ap.add_argument("--password", default="", help="平台密码")
    args = ap.parse_args()
    BASE = args.base.rstrip("/")

    jar = http.cookiejar.CookieJar()
    OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    st, sess, err = call("GET", "/api/session")
    if st == 200 and not sess.get("authed"):
        if sess.get("needs_setup"):
            print("平台还没建管理员，先在浏览器里打开 %s 创建\n" % BASE)
            return 1
        if not (args.user and args.password):
            print("平台已经开了登录，需要带账号跑：\n"
                  "  python3 smoke_test.py --user 用户名 --password 密码\n")
            return 1
        st, r, err = call("POST", "/api/login",
                          {"name": args.user, "password": args.password})
        if not r.get("ok"):
            print("登录失败：%s" % (r.get("error") or err))
            return 1
        print("已用 %s 登录\n" % args.user)

    st, d, err = call("GET", "/api/health")
    writer_skills = (d or {}).get("writer_skills") or {}
    required_skills = ("wechat-human-editor", "shuorenhua", "grounded-citations")
    skills_ok = all(writer_skills.get(name) == "ok" for name in required_skills)
    check("健康检查 /api/health",
          st == 200 and d.get("ok") and d.get("editorial_style") and d.get("style_audit")
          and d.get("title_audit") and d.get("visual_audit") and d.get("claim_audit")
          and d.get("learning_quality") and d.get("learning_guard")
          and d.get("originality_audit") and d.get("handraw_illustrator")
          and skills_ok,
          "版本 %s · 编辑规范 %s · 写作技能 %s" % (
              d.get("version", err or "?"),
              "已加载" if all((d.get("editorial_style"), d.get("style_audit"),
                                d.get("title_audit"), d.get("visual_audit"),
                                d.get("claim_audit"))) else "缺失",
              "已加载" if skills_ok else str(writer_skills)))

    st, blob, err = call("GET", "/", raw=True)
    check("首页可访问", st == 200 and b"<" in blob[:400], "%s 字节" % len(blob))

    st, o, err = call("GET", "/api/overview")
    keys = ("stats", "engine", "providers", "quota", "billing",
            "live", "queue", "recent", "drafts")
    missing = [k for k in keys if k not in (o or {})]
    check("概览 /api/overview", st == 200 and not missing,
          ("缺字段 %s" % missing) if missing else
          "任务 %s · 模型 %s/%s 可用" % (o["stats"]["total"],
                                        o["providers"]["ok"], o["providers"]["total"]))

    st, bill, err = call("GET", "/api/billing")
    check("文章额度 /api/billing",
          st == 200 and isinstance(bill.get("plans"), list)
          and bill.get("free_trial_articles") == 5,
          "剩余 %s 篇 · 支付%s" % (
              bill.get("total_remaining") if not bill.get("unlimited") else "不限",
              "已配置" if bill.get("payment_configured") else "未配置"))

    st, runs, err = call("GET", "/api/runs")
    items = (runs or {}).get("runs") or []
    check("任务列表 /api/runs", st == 200 and bool(items), "共 %s 条" % (runs or {}).get("count"))
    if not items:
        return finish()
    # 只读检查要挑一条有产物的：正在写的任务此刻还没有 article.md
    rid = next((r["run_id"] for r in items if r.get("body_chars")), items[0]["run_id"])

    st, d, err = call("GET", "/api/runs/%s" % rid)
    check("任务详情 /api/runs/<id>",
          st == 200 and d.get("run_id") == rid and isinstance(d.get("stages"), dict),
          "state=%s" % d.get("state", err))

    st, w, err = call("GET", "/api/runs/%s/workflow" % rid)
    steps = (w or {}).get("steps") or []
    # 配了检索 Key 的任务会多一个「查资料」节点，所以是 7 或 8 个。
    check("实时工作流 /workflow", st == 200 and len(steps) in (7, 8),
          "%s 阶段 · %s" % (len(steps), (w or {}).get("state", err)))

    st, lg, err = call("GET", "/api/runs/%s/log" % rid)
    check("执行日志 /log", st == 200 and "tail" in (lg or {}), "%s 字节" % (lg or {}).get("size"))

    st, fc, err = call("GET", "/api/runs/%s/factcheck" % rid)
    check("内容核查 /factcheck", st == 200 and "items" in (fc or {}),
          "%s 条数字论断" % (fc or {}).get("total"))

    st, blob, err = call("GET", "/files/%s/article.md" % rid, raw=True)
    check("归档文件 /files/<id>/…", st == 200 and len(blob) > 50, "article.md %s 字节" % len(blob))

    st, blob, err = call("GET", "/preview/%s" % rid, raw=True)
    check("正文预览 /preview/<id>", st == 200 and b"<" in blob[:200], "%s 字节" % len(blob))

    st, blob, err = call("GET", "/preview/nosuchrun", raw=True)
    check("预览容错（未知 id）", st == 200, "返回空页而不是报错")

    st, pv, err = call("GET", "/api/providers")
    check("供应商列表 /api/providers", st == 200 and len((pv or {}).get("items") or []) == 1,
          "%s/%s 可用" % ((pv or {}).get("ok"), (pv or {}).get("total")))

    st, pv2, err = call("POST", "/api/providers/check", {}, timeout=180)
    check("供应商检测 /check", st == 200 and "items" in (pv2 or {}),
          "%s/%s 可用（真发 1 token 请求）" % ((pv2 or {}).get("ok"), (pv2 or {}).get("total")))

    st, rc, err = call("GET", "/api/research/config")
    check("检索配置 /api/research/config",
          st == 200 and rc.get("ok") is True and "configured" in rc
          and rc.get("provider") == "minimax-cn"
          and rc.get("model") == "MiniMax-M3.1-Flash"
          and "key" not in rc,
          "MiniMax M Plan M3.1 Flash · " + (
              "已配置" if (rc or {}).get("configured")
              else "未配置（写作时自动跳过）"))
    st, rb, err = call("POST", "/api/research/config", {"key": ""})
    check("检索配置不再接收单独 Key", st == 200 and rb.get("ok") is False
          and "MiniMax M Plan" in (rb.get("error") or ""),
          (rb.get("error") or "")[:34])

    st, ic, err = call("GET", "/api/images/config")
    check("图库配置 /api/images/config",
          st == 200 and "pixabay" in ic and "key" not in ic,
          "Pixabay " + ("已配置" if (ic or {}).get("pixabay") else "未配置"))
    if (ic or {}).get("pixabay"):
        st, im, err = call("POST", "/api/images/search",
                           {"query": "veterinary clinic", "source": "pixabay"},
                           timeout=60)
        check("Pixabay 搜索 /api/images/search",
              st == 200 and len((im or {}).get("items") or []) >= 1,
              "%s 条 · %s" % (len((im or {}).get("items") or []),
                              ((im or {}).get("items") or [{}])[0].get("source")))

    st, q, err = call("GET", "/api/queue")
    check("队列读取 /api/queue", st == 200 and "items" in (q or {}), "%s 条" % (q or {}).get("count"))

    st, sc, err = call("GET", "/api/schedules")
    check("自动排程 /api/schedules", st == 200 and "items" in (sc or {}),
          "%s 条排程" % (sc or {}).get("count"))

    st, r, err = call("POST", "/api/schedules",
                      {"account": "nosuchacct", "interval_hours": 6})
    check("排程账号边界", st == 200 and r.get("ok") is False,
          (r.get("error") or "")[:34])

    st, r, err = call("POST", "/api/queue/thereisno/remove", {})
    check("队列移除（不存在）", st == 200 and r.get("ok") is False, "正确返回未命中")

    st, r, err = call("POST", "/api/queue/thereisno/move", {"delta": -1})
    check("队列排序（不存在）", st == 200 and r.get("ok") is False, "正确返回未命中")

    st, r, err = call("POST", "/api/queue/start", {})
    check("队列触发 /start", st == 200 and "started" in (r or {}),
          "启动 %s 轮" % len((r or {}).get("started") or []))

    st, r, err = call("POST", "/api/topics", {"title": "自检临时选题请忽略"})
    tid = (r or {}).get("item", {}).get("id")
    check("选题新增 /api/topics", st == 200 and r.get("ok") and tid, "id=%s" % tid)
    if tid:
        st, t, err = call("GET", "/api/topics")
        found = any(i.get("id") == tid for i in (t or {}).get("items") or [])
        check("选题列表 /api/topics", st == 200 and found,
              "归档预设 %s" % (t or {}).get("archive", {}).get("preset"))
        st, r, err = call("POST", "/api/topics/%s/remove" % tid, {})
        check("选题删除", st == 200 and r.get("ok"), "已清理自检数据")

    st, r, err = call("POST", "/api/topics", {"title": "短"})
    check("选题校验（太短）", st == 200 and r.get("ok") is False, "正确拒绝")

    st, r, err = call("POST", "/api/topics/suggest", {})
    check("自动选题建议 /suggest", st == 200 and len(r.get("topic") or "") >= 4
          and len(r.get("brief") or "") >= 20,
          "%s ← %s" % (r.get("topic"), r.get("source")))

    st, v, err = call("GET", "/api/verticals")
    verticals = (v or {}).get("items") or []
    check("内容垂类 /api/verticals", st == 200 and len(verticals) >= 7,
          "%s 个垂类" % len(verticals))

    st, r, err = call("POST", "/api/topics/suggest",
                      {"vertical": "education", "use_model": False})
    bad_words = ("猫", "狗", "养宠", "铲屎")
    check("垂类选题不串行", st == 200 and r.get("vertical") == "education"
          and not any(w in (r.get("topic") or "") for w in bad_words),
          "%s ← %s" % (r.get("topic"), r.get("source")))

    st, r, err = call("POST", "/api/jobs/auto", {"dry_run": True})
    picked = (r or {}).get("picked") or {}
    check("一键开题 /api/jobs/auto (dry)",
          st == 200 and picked.get("topic")
          and (picked.get("topic_card") or {}).get("information_gain"),
          "选题链路通：%s · %s" % (
              picked.get("topic"), (picked.get("topic_card") or {}).get("goal_label")))

    st, m, err = call("GET", "/api/metrics")
    check("复盘读取 /api/metrics", st == 200 and "metrics" in (m or {}),
          "%s 条记录" % len((m or {}).get("metrics") or {}))
    st, r, err = call("POST", "/api/metrics", {"reads": 1})
    check("复盘校验（缺 run_id）", st == 200 and r.get("ok") is False, "正确拒绝")

    st, dr, err = call("GET", "/api/drafts", timeout=120)
    # 这里刻意断言 total 是数字：token 被别的调用顶掉时接口会返回 error，
    # 只判断「有 items 字段」是抓不到的。
    check("草稿列表 /api/drafts",
          st == 200 and isinstance((dr or {}).get("total"), int) and not (dr or {}).get("error"),
          "共 %s 篇%s" % ((dr or {}).get("total"), (dr or {}).get("error") or ""))
    thumb_item = next((i for i in (dr or {}).get("items") or []
                       if i.get("thumb_media_id")), None)
    mid = (thumb_item or {}).get("thumb_media_id")
    if mid:
        thumb_account = (thumb_item or {}).get("account") or ""
        thumb_query = "?media_id=%s" % mid
        if thumb_account:
            thumb_query += "&account=%s" % thumb_account
        st, blob, err = call(
            "GET", "/api/drafts/thumb" + thumb_query, raw=True, timeout=60)
        check("草稿封面代理 /drafts/thumb", st == 200 and blob[:1] != b"{",
              "%s 字节" % len(blob))
    st, r, err = call("POST", "/api/drafts/delete", {})
    check("草稿删除校验（空 id）", st == 200 and r.get("ok") is False, "正确拒绝，未删任何草稿")

    # ---- 公众号账号管理（新增只测校验路径，不写配置）----
    st, acc, err = call("GET", "/api/accounts")
    check("账号列表 /api/accounts", st == 200 and (acc or {}).get("count", 0) >= 1,
          "共 %s 个" % (acc or {}).get("count"))
    configured = [x for x in (acc or {}).get("items") or [] if x.get("has_secret")]
    check("账号密钥完整读取", st == 200 and all(x.get("appid_show") for x in configured),
          "%s 个已配置账号" % len(configured))

    first_acct = ((acc or {}).get("items") or [{}])[0].get("id", "a")
    st, mine, err = call("GET", "/api/runs?account=%s" % first_acct)
    check("按账号过滤任务", st == 200 and (mine or {}).get("count", 0) >= 1
          and all(r.get("account") == first_acct for r in (mine or {}).get("runs", [])),
          "%s 名下 %s 条" % (first_acct, (mine or {}).get("count")))

    st, none, err = call("GET", "/api/runs?account=nosuchacct")
    # 别人的账号 / 不存在的账号：要么 403 拒绝，要么返回空，都不能漏数据
    check("过滤不存在的账号",
          st in (200, 403) and ((none or {}).get("count") in (0, None)),
          "拒绝或返回 0 条（HTTP %s）" % st)

    st, ov, err = call("GET", "/api/overview?account=%s" % first_acct)
    check("概览按账号过滤", st == 200 and (ov or {}).get("scope") == first_acct,
          "scope=%s 任务=%s" % ((ov or {}).get("scope"),
                                ((ov or {}).get("stats") or {}).get("total")))

    st, r, err = call("POST", "/api/accounts",
                      {"id": "Bad Id!", "appid": "x", "secret": "y"})
    check("账号标识校验", st == 200 and r.get("ok") is False,
          (r.get("error") or "")[:34])

    st, r, err = call("POST", "/api/accounts",
                      {"id": "smokeonly", "appid": "wxsmoketest000000",
                       "secret": "smoketestsecret000000"}, timeout=60)
    check("新增账号需先验凭证", st == 200 and r.get("ok") is False
          and "验证" in (r.get("error") or ""),
          (r.get("error") or "")[:44])

    st, r, err = call("POST", "/api/accounts/nosuchacct/delete", {})
    check("删除不存在的账号", st in (200, 403) and r.get("ok") is not True,
          (r.get("error") or "")[:30])

    st, r, err = call("POST", "/api/accounts/%s/test" % (acc or {}).get("items", [{}])[0].get("id", "a"),
                      {}, timeout=60)
    check("账号连通测试 /test", st == 200 and r.get("ok") is True,
          "昵称 %s%s" % (r.get("nickname") or "—",
                       "（已认证）" if r.get("verified") else "（未认证）"))

    st, r, err = call("POST", "/api/jobs", {})
    check("建任务校验（空内容）", st == 200 and r.get("ok") is False, (r.get("error") or "")[:38])

    st, r, err = call("POST", "/api/jobs", {"content": "# 太短"})
    check("建任务校验（太短）", st == 200 and r.get("ok") is False, (r.get("error") or "")[:38])

    for act, label in (("push", "推送"), ("retry", "重试"), ("cancel", "取消")):
        st, r, err = call("POST", "/api/runs/nosuchrun/%s" % act, {})
        check("未知任务%s校验" % label, st in (200, 403, 404) and r.get("ok") is not True,
              (r.get("error") or "")[:34])

    st, r, err = call("POST", "/api/runs/bad!!id/archive", {})
    # 路由用正则挡住了非法 id，落到兜底 404，同样是拒绝，不是成功
    check("非法 run_id 拦截", st in (200, 404) and r.get("ok") is not True,
          (r.get("error") or "")[:34])

    st, r, err = call("POST", "/api/runs/%s/verify" % rid, {"by": "smoke"})
    check("核查标记 /verify", st == 200 and r.get("ok") is True, "只写归档快照，不动正文")

    return finish()


def finish():
    ok = sum(1 for _, o, _ in RESULTS if o)
    bad = [(n, d) for n, o, d in RESULTS if not o]
    print("\n%s" % ("─" * 64))
    print("通过 %s / %s" % (ok, len(RESULTS)))
    if bad:
        print("失败项：")
        for n, d in bad:
            print("  ✗ %s  %s" % (n, d))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

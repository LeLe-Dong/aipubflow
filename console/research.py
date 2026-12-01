#!/usr/bin/env python3
"""写作前的资料抓取层。

用 MiniMax M Plan 的官方联网搜索在拉起写作 agent 之前把公开资料抓下来，
写成一个 research.md 交给它。搜索和写作共用 M Plan Key。

为什么放在平台层而不是让 agent 自己搜：
  写作 agent 一次要完成检索、写作、编辑和质检，容易为了赶时间跳过搜索。
  这里先用同一个模型独立完成检索并落盘，写作阶段只读资料卡和补搜。

模型、Provider 和搜索都固定使用 MiniMax-M3.1-Flash。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

SEARCH_HOSTS = ("https://api.minimax.cn", "https://api.minimax.io")
SEARCH_PATH = "/v1/coding_plan/search"
CST = timezone(timedelta(hours=8))


def available() -> bool:
    """MiniMax M Plan 凭据是否存在于当前进程或 Hermes profile。"""
    if (os.environ.get("MINIMAX_CN_API_KEY") or "").strip():
        return True
    for path in (
        "/root/.hermes/profiles/researcher/.env",
        "/root/.hermes/.env",
    ):
        try:
            for line in open(path, encoding="utf-8"):
                if line.strip().startswith("MINIMAX_CN_API_KEY="):
                    return bool(line.split("=", 1)[1].strip())
        except OSError:
            pass
    return False


def _key() -> str:
    key = (os.environ.get("MINIMAX_CN_API_KEY") or "").strip()
    if key:
        return key
    for path in (
        "/root/.hermes/profiles/researcher/.env",
        "/root/.hermes/.env",
    ):
        try:
            for line in open(path, encoding="utf-8"):
                if line.strip().startswith("MINIMAX_CN_API_KEY="):
                    return line.split("=", 1)[1].strip()
        except OSError:
            pass
    return ""


def _search_host(host: str, query: str, key: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        host.rstrip("/") + SEARCH_PATH,
        data=json.dumps({"q": query}).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "ContentConsole/0.8 (+minimax-research)",
        })
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def search(query: str, key: str = "", count: int = 8, need_content: bool = False,
           ori_question: str = "", timeout: int = 20) -> dict:
    """用 MiniMax M Plan 搜索一次网页。"""
    q = (query or "").strip()[:128]
    if not q:
        return {"ok": False, "results": [], "error": "搜索词为空"}
    key = key or _key()
    if not key:
        return {"ok": False, "results": [], "error": "未配置 MINIMAX_CN_API_KEY"}
    errors = []
    for host in SEARCH_HOSTS:
        try:
            data = _search_host(host, q, key, timeout=timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:220]
            errors.append("%s HTTP %s: %s" % (host, e.code, body))
            continue
        except Exception as e:
            errors.append("%s: %s" % (host, str(e)[:150]))
            continue
        base_resp = data.get("base_resp") or {}
        status_code = base_resp.get("status_code")
        if status_code not in (None, 0):
            errors.append("%s: API %s %s" % (
                host, status_code, (base_resp.get("status_msg") or "")[:120]))
            continue
        organic = data.get("organic") or data.get("results") or []
        results = []
        for item in organic:
            url = item.get("link") or item.get("url") or ""
            if not url:
                continue
            results.append({
                "title": item.get("title") or "(无标题)",
                "url": url,
                "snippet": item.get("snippet") or item.get("summary") or "",
                "date": item.get("date") or "",
                "site_name": urlparse(url).netloc,
            })
        return {"ok": bool(results), "results": results[:max(1, min(10, count))],
                "error": None if results else "没有搜到结果"}
    return {"ok": False, "results": [],
            "error": " | ".join(errors)[:500] or "MiniMax 搜索不可用"}


def build_queries(topic: str, brief: str, limit: int = 3) -> list:
    """从主题和 brief 里拼搜索词。

    不调模型：主题当第一条，brief 的前两条要点各做一条，去掉编号和符号。
    """
    out = []
    topic = (topic or "").strip()
    if topic:
        out.append(topic)
    for line in (brief or "").splitlines():
        s = re.sub(r"^[\s\-*•\d.、)]+", "", line).strip()
        if len(s) < 6:
            continue
        # 保留一整条要点：逗号在这里是语义的一部分，
        # 截成「同一有效成分」反而会把查询变得又短又泛。
        s = s.strip("。；; ")
        if len(s) >= 6:
            out.append(s[:60])
    seen, uniq = set(), []
    for q in out:
        if q and q not in seen:
            seen.add(q)
            uniq.append(q)
    return uniq[:limit]


def collect(topic: str, brief: str, key: str = "", per_query: int = 10,
            workers: int = 3, timeout: int = 20) -> dict:
    """并发完成最多 3 条 MiniMax M Plan 搜索，并按 URL 去重。"""
    queries = build_queries(topic, brief)
    if not queries:
        return {"ok": False, "results": [], "error": "没有可用的搜索词", "queries": []}
    key = key or _key()
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(queries)))) as pool:
        outs = list(pool.map(
            lambda q: search(q, key, per_query, ori_question=topic, timeout=timeout),
            queries))
    merged, seen, errors = [], set(), []
    for query, result in zip(queries, outs):
        if not result.get("ok"):
            errors.append("%s: %s" % (query, result.get("error") or "失败"))
            continue
        for item in result.get("results") or []:
            url = item.get("url") or ""
            if not url or url in seen:
                continue
            seen.add(url)
            item = dict(item)
            item["_query"] = query
            merged.append(item)
    return {"ok": bool(merged), "results": merged, "queries": queries,
            "errors": errors, "error": None if merged else "没有搜到结果"}


def probe(key: str = "") -> dict:
    """设置页的连通性测试：发一条真实 MiniMax 搜索。"""
    started = time.time()
    r = search("国家卫生健康委 2024 肺癌筛查方案", key=key, count=1, timeout=20)
    out = {"ok": r["ok"], "ms": int((time.time() - started) * 1000),
           "count": len(r.get("results") or []), "error": r.get("error")}
    if r.get("results"):
        out["sample"] = (r["results"][0].get("title") or "")[:80]
    return out


def render_markdown(topic: str, data: dict, limit: int = 12) -> str:
    """把结果整理成给写作 agent 看的资料卡。"""
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M")
    lines = [
        "# 参考资料：%s" % (topic or ""),
        "",
        "> 由 MiniMax M Plan 联网检索，时间 %s。共 %d 条。" % (
            now, min(limit, len(data.get("results") or []))),
        "> 引用数字时以这里的来源为准；多个来源互相矛盾时，写成区间或直接不写。",
        "> 这些是摘要，不是原文；没有出现在这里的数字不要凭印象补。",
        "",
    ]
    for i, it in enumerate((data.get("results") or [])[:limit], 1):
        title = (it.get("title") or "(无标题)").strip()
        url = it.get("url") or ""
        site = it.get("site_name") or ""
        date = (it.get("date") or "")[:10]
        summary = (it.get("summary") or it.get("snippet") or "").strip()
        if len(summary) > 900:
            summary = summary[:900].rstrip() + "…"
        meta = " · ".join(x for x in [site, date] if x)
        lines.append("## %d. %s" % (i, title))
        if meta:
            lines.append("- 来源：%s" % meta)
        lines.append("- 链接：%s" % url)
        if summary:
            lines.append("- 摘要：%s" % summary)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"

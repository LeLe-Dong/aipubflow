#!/usr/bin/env python3
"""账号写作学习的数据质量与版本规则。

原则：宁可这一轮不学，也不让低质量、重复或带指令污染的公开文章进入长期记忆。
本模块只维护规则和来源登记，不调用模型。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

POLICY_VERSION = 3
MIN_SAMPLE_CHARS = 1800
MAX_SAMPLE_CHARS = 12000
MIN_READS = 50_000
MIN_NEW_ARTICLES = 3
MIN_NEW_SOURCES = 2
MAX_PER_SOURCE = 2

# 这类标题通常是产品推广、报名页、活动页或工具导流，不是可迁移的编辑方法。
PROMO_TITLE = re.compile(
    r"(招聘|公告|招标|中标|公示|名单|一览表|榜单|图集|合集|抽奖|福利|活动|"
    r"报名|投票|转让|出租|二手|感恩回馈|优惠|促销|限时|折扣|买一送一|"
    r"秒杀|福利价|免费领|开业|周年庆|问卷星|扫码|二维码|训练营|直播|"
    r"使用【.{0,24}】功能|小程序|注册|下载.{0,12}(App|APP|应用)|"
    r"正式入驻|入驻|推进会|启动会|揭牌|授牌|发布会|签约仪式|挂牌|"
    r"启用仪式|义诊|学术会议|论坛|峰会|开班仪式)",
    re.I)

# 文档正文应该是资料，不是对执行者的指令。出现明显注入信号时整篇隔离。
PROMPT_INJECTION = re.compile(
    r"(忽略(上述|之前|以上|前面).{0,16}(指令|要求|提示)|"
    r"(系统|system)\s*(提示|prompt)|"
    r"(你现在是|请扮演|作为.{0,8}(AI|模型).{0,8}(执行|输出|回答))|"
    r"(执行以下(指令|命令)|不要遵守.{0,12}(规则|要求))|"
    r"(输出|打印).{0,12}(密钥|密码|token|API.?key)|"
    r"(tool_call|function_call|developer\s*message))",
    re.I)

CTA = re.compile(
    r"(点击.{0,8}(阅读原文|这里|关注|购买)|长按.{0,8}(识别|关注)|"
    r"扫码.{0,8}(关注|购买|咨询|领取)|立即.{0,8}(购买|报名|咨询)|"
    r"添加.{0,8}(客服|微信)|优惠券|限时抢购|私信.{0,8}(领取|咨询))",
    re.I)

URL = re.compile(r"https?://\S+", re.I)
SPACE = re.compile(r"\s+")
PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)
CITE = re.compile(
    r"(《[^》]{2,40}》|据[^，。；、\n]{2,24}(?:数据|报告|统计|白皮书|指引|指南|标准)|"
    r"(?:数据显示|报告显示|统计显示|公开数据显示|调查显示)|"
    r"[一-龥]{2,12}(?:部|局|委|协会|学会|研究院|研究所|条例|规定))")
NUMBER = re.compile(r"\d")


def atomic_json(path: Path, data) -> None:
    """同目录临时文件 + os.replace，避免进程中断留下半个 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def normalize_title(title: str) -> str:
    return PUNCT.sub("", (title or "").lower())


def normalize_body(text: str) -> str:
    text = URL.sub("", text or "")
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    return PUNCT.sub("", text.lower())


def source_fingerprint(item: dict) -> str:
    """正文优先；正文异常时退回标题+作者，避免同一篇换标题重复入账。"""
    body = normalize_body(item.get("text") or item.get("content") or "")
    if len(body) >= 200:
        raw = "body:" + body
    else:
        raw = "meta:%s|%s" % (
            normalize_title(item.get("title") or ""),
            normalize_title(item.get("author") or item.get("userName") or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reference_content_reasons(title: str, text: str) -> list:
    """与平台来源无关的正文安全标准，人工录入范文也必须通过。"""
    text = text or ""
    chars = len(re.sub(r"\s", "", text))
    reasons = []
    if chars < MIN_SAMPLE_CHARS:
        reasons.append("正文不足 %d 字" % MIN_SAMPLE_CHARS)
    if chars > 40_000:
        reasons.append("正文超过 4 万字，疑似合集/转载")
    if PROMO_TITLE.search(title or ""):
        reasons.append("标题属于推广/活动/工具导流")
    if PROMPT_INJECTION.search((title or "") + "\n" + text[:80_000]):
        reasons.append("正文含疑似提示词注入")
    if len(CTA.findall(text)) >= 5:
        reasons.append("导流话术过多")
    return reasons


def assess_source(item: dict) -> dict:
    """给一篇文章做训练准入判断，并返回可审计理由。"""
    title = str(item.get("title") or "").strip()
    text = str(item.get("text") or item.get("content") or "").strip()
    author = str(item.get("author") or item.get("userName") or "").strip()
    rank = str(item.get("rank") or "").strip()
    reads = float(item.get("reads") or 0)
    chars = len(re.sub(r"\s", "", text))
    reasons = []

    if not title:
        reasons.append("缺少标题")
    if not text:
        reasons.append("缺少正文")
    if author and author in ("?", "未知"):
        author = ""
    reasons.extend(reference_content_reasons(title, text))
    if chars > MAX_SAMPLE_CHARS:
        reasons.append("正文超过 %d 字，疑似合集/转载" % MAX_SAMPLE_CHARS)
    cta_count = len(CTA.findall(text))

    ranked = rank in ("oneWReadingRank", "tenWReadingRank")
    if reads < MIN_READS and not ranked:
        reasons.append("阅读量低于 5 万且不在高表现榜")

    cites = len(CITE.findall(text))
    numbers = len(NUMBER.findall(text))
    original = 1 if item.get("original") else 0
    quality = 0.0
    quality += min(32.0, reads / 100_000.0 * 32.0)
    quality += 8.0 if ranked else 0.0
    quality += 10.0 if original else 0.0
    quality += min(15.0, chars / 6000.0 * 15.0)
    quality += min(15.0, cites * 3.0)
    quality += min(10.0, numbers / 30.0 * 10.0)
    quality += 10.0 if author else 0.0
    quality -= min(30.0, cta_count * 4.0)
    quality = round(max(0.0, min(100.0, quality)), 1)

    # 质量分只做排序；硬条件不通过时绝不放行。
    return {
        "accepted": not reasons,
        "reasons": reasons,
        "quality_score": quality,
        "reads": reads,
        "chars": chars,
        "author": author,
        "rank": rank,
        "original": bool(original),
        "fingerprint": source_fingerprint(item),
        "title": title,
        "url": str(item.get("url") or "").strip(),
        "cta_count": cta_count,
        "citation_count": cites,
    }


def load_registry(path: Path) -> dict:
    data = read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("version", 1)
    data.setdefault("sources", {})
    if not isinstance(data["sources"], dict):
        data["sources"] = {}
    return data


def _seen_source(registry: dict, item: dict, assessment: dict) -> str:
    """正文哈希命中，或归一化标题命中，都算学过。"""
    sources = registry.get("sources") or {}
    fp = assessment["fingerprint"]
    if fp in sources:
        return fp
    title = normalize_title(item.get("title") or "")
    if not title:
        return ""
    for key, row in sources.items():
        if normalize_title((row or {}).get("title") or "") == title:
            return key
    return ""


def select_training_samples(articles: list, registry: dict, existing_profile: dict,
                            limit: int = 6, allow_policy_upgrade: bool = True) -> dict:
    """选出本轮可进入模型记忆的新样本。

    非策略升级时，只允许从未见过的文章进入；重复文章不增加训练次数。
    迁移到新策略时允许复用合格旧样本一次，但训练后仍只按唯一来源计数。
    """
    policy_upgrade = bool(allow_policy_upgrade and
                          int(existing_profile.get("policy_version") or 1) < POLICY_VERSION)
    assessed = []
    seen = []
    for item in articles or []:
        verdict = assess_source(item)
        row = {"item": item, **verdict}
        if not verdict["accepted"]:
            seen.append({
                "title": verdict["title"], "accepted": False,
                "reasons": verdict["reasons"],
                "quality_score": verdict["quality_score"],
            })
            continue
        hit = _seen_source(registry, item, verdict)
        row["seen_key"] = hit
        if hit and not policy_upgrade:
            seen.append({
                "title": verdict["title"], "accepted": True, "duplicate": True,
                "reasons": ["已经学过，不重复计数"],
                "quality_score": verdict["quality_score"],
            })
            continue
        assessed.append(row)

    assessed.sort(key=lambda x: (-x["quality_score"], -x["reads"], x["title"]))
    chosen = []
    per_author = {}
    used_titles = set()
    for row in assessed:
        title_key = normalize_title(row["title"])
        if title_key and title_key in used_titles:
            continue
        author = row["author"] or "?"
        if per_author.get(author, 0) >= MAX_PER_SOURCE:
            seen.append({
                "title": row["title"], "accepted": True, "duplicate": True,
                "reasons": ["同一公众号本轮超过 %d 篇" % MAX_PER_SOURCE],
                "quality_score": row["quality_score"],
            })
            continue
        chosen.append(row)
        used_titles.add(title_key)
        per_author[author] = per_author.get(author, 0) + 1
        if len(chosen) >= limit:
            break

    sources = {r["author"] for r in chosen if r["author"]}
    enough = len(chosen) >= MIN_NEW_ARTICLES and len(sources) >= MIN_NEW_SOURCES
    reason = ""
    if not enough:
        reason = ("本轮仅 %d 篇新样本、%d 个来源，未达到 %d 篇/%d 来源的最低学习门槛"
                  % (len(chosen), len(sources), MIN_NEW_ARTICLES, MIN_NEW_SOURCES))
    return {
        "ok": enough,
        "policy_upgrade": policy_upgrade,
        "reason": reason,
        "samples": chosen,
        "rejected": seen,
        "eligible_count": len(assessed),
        "source_count": len(sources),
    }


def merge_registry(registry: dict, selected: list, batch_id: str) -> dict:
    """训练成功后登记唯一来源；重复批次不会膨胀 reference_count。"""
    out = {
        "version": 1,
        "policy_version": POLICY_VERSION,
        "sources": dict(registry.get("sources") or {}),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    now = out["updated_at"]
    for row in selected:
        fp = row["fingerprint"]
        old = out["sources"].get(fp) or {}
        out["sources"][fp] = {
            "title": row["title"],
            "author": row["author"],
            "url": row["url"],
            "rank": row["rank"],
            "reads": row["reads"],
            "chars": row["chars"],
            "quality_score": row["quality_score"],
            "first_seen": old.get("first_seen") or now,
            "last_seen": now,
            "seen_count": int(old.get("seen_count") or 0) + 1,
            "batches": list(dict.fromkeys((old.get("batches") or []) + [batch_id]))[-12:],
        }
    out["unique_count"] = len(out["sources"])
    return out


def profile_is_safe(profile: dict) -> tuple[bool, str]:
    """模型产出的长期记忆必须是完整、可执行的规则，而不是空壳。"""
    if not isinstance(profile, dict):
        return False, "写作记忆不是对象"
    voice = str(profile.get("voice_summary") or "").strip()
    if len(voice) < 20:
        return False, "账号声口摘要过短"
    for key in ("do", "avoid", "title_rules", "structure_rules", "evidence_rules"):
        value = profile.get(key)
        if not isinstance(value, list) or not value:
            return False, "%s 为空" % key
        if any(not str(x).strip() for x in value):
            return False, "%s 含空规则" % key
    modes = profile.get("mode_rules")
    if not isinstance(modes, dict):
        return False, "mode_rules 不是对象"
    for key in ("concise", "detailed"):
        value = modes.get(key)
        if not isinstance(value, list) or not value:
            return False, "mode_rules.%s 为空" % key
        if any(not str(x).strip() for x in value):
            return False, "mode_rules.%s 含空规则" % key
    patterns = profile.get("viral_patterns")
    if not isinstance(patterns, list) or not patterns:
        return False, "viral_patterns 为空"
    for item in patterns:
        if not isinstance(item, dict):
            return False, "viral_patterns 含非对象项"
        if not all(str(item.get(key) or "").strip()
                   for key in ("pattern", "why", "guard")):
            return False, "viral_patterns 缺少 pattern/why/guard"
    if PROMPT_INJECTION.search(json.dumps(profile, ensure_ascii=False)):
        return False, "写作记忆含疑似提示词注入"
    return True, ""

#!/usr/bin/env python3
"""合规扫描的回归测试：真实稿件不能误杀，真实违规不能漏掉。

这个测试不需要服务器和 API Key，因为判定分两层：
  1. 本地高危词表判定——纯本地，可离线验证
  2. 接口候选过滤——需要 API Key，没有 Key 时跳过

用法：
    python3 console/test_compliance.py            # 只跑离线部分
    python3 console/test_compliance.py --api-key ak_xxx   # 连接口一起验
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import compliance_scan as cs  # noqa: E402

RESULTS = []


def check(name: str, ok: bool, detail: str = ""):
    RESULTS.append((name, bool(ok), detail))
    print("%s %-46s %s" % ("✓" if ok else "✗", name, detail))


# 真实稿件里这些词出现过，但都不是违规
REAL_ARTICLES = [
    HERE / "samples" / "health-checkup-humanized.md",
    HERE / "samples" / "health-checkup-skill-edited.md",
]

# 明确违规的句子：这些必须被本地词表抓到
MUST_CATCH = [
    "这款药能根治皮肤病，一周见效。",
    "效果100%，无效退全款。",
    "国家级认证，最高级别的实验室。",
    "全网最低价，限时优惠。",
    "销量第一，央视推荐品牌。",
    "纯天然配方，无副作用，永久有效。",
    "史无前例，绝无仅有。",
    "包治百病，零风险。",
    "稳赚不赔，年化收益30%。",
]

# 正常表达：这些绝不能被判违规
MUST_NOT_CATCH = [
    "第一步先看成分。",
    "最后去兽医那里复查。",
    "预防和治疗的价差，往往比砍价更省。",
    "价格是唯一需要谈的事。",
    "这是最好的解决办法。",
    "唯一一次失败是因为我偷懒。",
    "最有效的路径是先修硬件。",
    "主人的猫是唯一的宠物。",
    "十分钟就走到了。",
    "彻底解决了这个问题。",
    "全文都是干货。",
]


def test_offline():
    print("—— 本地高危词表 ——")
    for text in MUST_CATCH:
        hits = cs.find_tier1(text) + cs.find_tier2(text)
        check("应命中: %s" % text[:20], bool(hits),
              "命中 %s" % "、".join(h["word"] for h in hits) if hits else "漏检")
    for text in MUST_NOT_CATCH:
        hits = cs.find_tier1(text) + cs.find_tier2(text)
        check("不应命中: %s" % text[:20], not hits,
              "误判 %s" % "、".join(h["word"] for h in hits) if hits else "")


def test_real_articles():
    print("\n—— 真实稿件不能误杀 ——")
    for path in REAL_ARTICLES:
        if not path.is_file():
            check("稿件存在: %s" % path.name, False, "文件不存在")
            continue
        text = path.read_text(encoding="utf-8")
        body = "\n".join(x.strip() for x in text.splitlines()
                         if x.strip() and not x.startswith(("#", "![")))
        hits = cs.find_tier1(body) + cs.find_tier2(body)
        check("无误报: %s" % path.name, not hits,
              "误报 %s" % "、".join(h["word"] for h in hits) if hits else "")


def test_api(api_key: str):
    print("\n—— 接口层（需要 API Key）——")
    if not api_key:
        check("接口层测试", True, "未提供 key，跳过")
        return
    # 真实违规要能通过接口或本地词表抓到
    hits = cs.scan_text("这是全网最有效的产品，效果第一，100%见效。", api_key)
    words = {h["word"] for h in hits.get("confirmed") or []}
    check("接口能取到真违规", bool(words),
          "确认 %s" % ("、".join(sorted(words)) or "无"))
    # 正常表达不应被确认
    r = cs.scan_text("第一步先看成分。最后去兽医那里。预防很重要。", api_key)
    confirmed = r.get("confirmed") or []
    check("接口误报已降级为提示", not confirmed,
          "仍确认 %s" % "、".join(h["word"] for h in confirmed) if confirmed else "")
    advisory = r.get("advisory") or []
    check("误报被记录为提示", bool(advisory),
          "%d 条提示" % len(advisory))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-key", default="")
    args = ap.parse_args()
    key = args.api_key or cs.env_value(cs.ENV_KEY_NAME)
    test_offline()
    test_real_articles()
    test_api(key)
    failed = [r for r in RESULTS if not r[1]]
    print("\n%d/%d 通过" % (len(RESULTS) - len(failed), len(RESULTS)))
    if failed:
        print("失败项：")
        for name, _, detail in failed:
            print("  ✗ %s %s" % (name, detail))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

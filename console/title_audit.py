#!/usr/bin/env python3
"""给公众号标题候选打分。

评分只判断标题是否清楚、具体、可兑现以及是否带有明显模板腔，不预测阅读量。
真实点击率仍要由发布后的数据验证。
"""
from __future__ import annotations

import argparse
import json
import re


BAD_PATTERNS = {
    "震惊": 12, "必看": 12, "再不看就晚了": 15, "全网疯传": 12,
    "封神": 8, "炸裂": 8, "一夜之间": 6, "所有人都": 6,
    "真正": 4, "本质上": 5, "底层逻辑": 6, "你必须": 7,
    "一文读懂": 5, "深度解析": 4, "关于.*的思考": 5,
}

CONCRETE_WORDS = (
    "钱", "价格", "费用", "成本", "工资", "房租", "医保", "报销",
    "政策", "规则", "医院", "学校", "家长", "孩子", "员工", "公司",
    "门店", "平台", "品牌", "药", "体检", "检查", "随访", "咖啡",
    "餐饮", "汽车", "手机", "电脑", "AI", "模型", "工具", "服务",
)

CHANGE_WORDS = (
    "涨", "降", "跌", "变", "停", "取消", "新增", "免费", "收费",
    "贵", "便宜", "差", "省", "亏", "赚", "风险", "误区", "陷阱",
    "为什么", "怎么", "该不该", "值不值", "先买", "选择", "比较",
)


def add_issue(issues: list, points: int, message: str, fix: str):
    issues.append({"penalty": points, "message": message, "fix": fix})


def audit_title(title: str) -> dict:
    text = re.sub(r"\s+", " ", title or "").strip()
    score = 100.0
    issues, strengths = [], []

    if len(text) < 8:
        score -= 10
        add_issue(issues, 10, "标题太短，信息对象不完整", "补清具体对象和变化")
    elif len(text) > 32:
        score -= 8
        add_issue(issues, 8, "标题超过 32 字", "压掉背景和修饰，只留对象、变化和后果")
    else:
        strengths.append("长度适合信息流")

    for pattern, penalty in BAD_PATTERNS.items():
        if re.search(pattern, text):
            score -= penalty
            add_issue(issues, penalty, f"出现模板或夸张表达“{pattern}”",
                      "改成可核验的对象、动作或代价")

    if re.search(r"不是.{0,18}而是", text):
        score -= 20
        add_issue(issues, 20, "使用“不是 A 而是 B”的反转模板",
                  "直接写 B，并保留 B 成立的原因")

    if re.search(r"[!！]{2,}|[?？]{2,}", text):
        score -= 6
        add_issue(issues, 6, "连续感叹号或问号，表达用力过猛",
                  "保留一个正常句末标点")

    if len(re.findall(r"[，。；：!?！？]", text)) >= 4:
        score -= 5
        add_issue(issues, 5, "标题分句过多，手机首屏难以读完",
                  "删掉次要限定，只保留一个核心冲突")

    anchors = [w for w in CONCRETE_WORDS if w.lower() in text.lower()]
    changes = [w for w in CHANGE_WORDS if w in text]
    if anchors:
        strengths.append("有具体对象：" + "、".join(anchors[:3]))
    else:
        score -= 10
        add_issue(issues, 10, "没有明显的人、机构、商品或生活对象",
                  "把抽象主题换成读者能立刻识别的对象")

    if changes:
        strengths.append("有变化或阅读理由：" + "、".join(changes[:3]))
    elif re.search(r"\d", text):
        strengths.append("包含具体数字")
    else:
        score -= 8
        add_issue(issues, 8, "看不出变化、代价或读者能获得什么",
                  "补一个具体变化、风险、利益或判断问题")

    if re.search(r"^(?:浅谈|关于|聊聊|说说|对.+的思考)", text):
        score -= 6
        add_issue(issues, 6, "开头像栏目名或作者备忘录",
                  "直接从读者会搜索的问题或正在发生的变化写起")

    status = "strong" if score >= 82 else "usable" if score >= 65 else "weak"
    return {
        "score": round(max(0, score), 1),
        "status": status,
        "issues": issues,
        "strengths": strengths,
    }


def rank_titles(items: list) -> list:
    out = []
    for item in items:
        row = dict(item)
        row.update(audit_title(row.get("title") or ""))
        out.append(row)
    out.sort(key=lambda x: x.get("score", 0), reverse=True)
    return out


def audit_cover_line(line: str, article_title: str = "") -> dict:
    text = re.sub(r"\s+", "", line or "")
    score = 100.0
    issues, strengths = [], []
    if not 4 <= len(text) <= 14:
        score -= 25
        issues.append({"penalty": 25, "message": "封面文字不在 4—14 字范围",
                       "fix": "压缩到手机缩略图能读完的一句钩子"})
    elif len(text) <= 10:
        strengths.append("短句适合手机缩略图")
    if article_title and re.sub(r"\s+", "", text) == re.sub(r"\s+", "", article_title):
        score -= 12
        issues.append({"penalty": 12, "message": "封面直接复用文章标题",
                       "fix": "另写一个短钩子，补充标题放不下的信息"})
    if any(w in text for w in ("必看", "震惊", "错过", "封神", "炸裂")):
        score -= 18
        issues.append({"penalty": 18, "message": "封面使用夸张或恐吓表达",
                       "fix": "改成文章能兑现的具体变化或代价"})
    if not any(w in text for w in CONCRETE_WORDS + CHANGE_WORDS) and not re.search(r"\d", text):
        score -= 12
        issues.append({"penalty": 12, "message": "封面看不出具体对象或变化",
                       "fix": "保留一个对象和一个人人看得懂的冲突"})
    else:
        strengths.append("包含具体对象或变化")
    return {"score": round(max(0, score), 1), "issues": issues, "strengths": strengths}


def rank_cover_lines(lines: list, article_title: str = "") -> list:
    out = []
    for line in lines:
        row = {"text": line}
        row.update(audit_cover_line(line, article_title))
        out.append(row)
    out.sort(key=lambda x: x.get("score", 0), reverse=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("titles", nargs="+")
    args = ap.parse_args()
    rows = rank_titles([{"title": x} for x in args.titles])
    print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

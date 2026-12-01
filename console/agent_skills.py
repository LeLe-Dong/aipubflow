#!/usr/bin/env python3
"""让公众号流程的各 Agent 角色真正用上对应 skill。

执行引擎由 agent_runner.py 选择，默认 Hermes，也可按角色切到 Codex。

分工（skill 按职责装在对应 profile 上）：

  researcher + wechat-write            取同赛道爆款数据 + 流量规律（只出事实，不成稿）
  reviewer  + wechat-prohibited-word   独立复核违禁词（交叉验证平台扫描）
  operator  + wechat-account-analyzer  同赛道头部账号运营画像

writer 刻意**不装**红狐 skill。红狐写作规范（每段塞 emoji、结尾固定互动问句、
标题 ≤20 字、优先数字型标题等）与 console/EDITORIAL_STYLE.md 直接冲突，
Agent 会按 skill 描述自动触发并改写正文，稿子会卡在 style_audit 的 82 分门禁上。
writer 用的是编辑类 skill：wechat-human-editor / shuorenhua / grounded-citations。

这里还提供 skill_trace()：Hermes 从 profile 会话库、Codex 从 JSONL 事件日志
确认 skill 脚本真的被执行过，而不是只加载了 skill 文档。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import agent_runner

HERMES = agent_runner.HERMES
PROFILE_ROOT = Path("/root/.hermes/profiles")
MODEL = agent_runner.HERMES_MODEL
PROVIDER = agent_runner.HERMES_PROVIDER

# writer profile 用的编辑类 skill。它**不装**红狐写作 skill（见模块说明），
# 但返工轮次必须用同一套编辑 skill，否则两轮稿子的声口会不一样。
EDITORIAL_SKILLS = ("wechat-human-editor", "shuorenhua", "grounded-citations")

# profile -> 红狐 skill 名。writer 不在列表里，这是刻意的。
PROFILE_SKILLS = {
    "researcher": ["wechat-10w-hot", "wechat-write", "wechat-title", "wechat-cover"],
    "reviewer": ["wechat-prohibited-word"],
    "operator": ["wechat-account-analyzer"],
}

def enabled() -> bool:
    """总开关，保留旧变量名并接受新的 AGENT_SKILLS。"""
    import os
    value = os.environ.get("AGENT_SKILLS")
    if value is None:
        value = os.environ.get("HERMES_SKILL_AGENTS") or "1"
    return value.strip().lower() not in ("0", "off", "false", "no")


def _balanced_object(text: str, start: int):
    """从 text[start] 处的 { 开始，取出配平的那个 JSON 对象。

    会跳过字符串字面量里的括号和转义字符——agent 输出里经常带
    「{"a": "含 } 的文字"}」这种，朴素的 find('}') 会截断。
    """
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def extract_json(text: str):
    """从 agent 输出里抠出最后一个完整 JSON 对象。

    agent 经常在 JSON 前后带解释文字、代码围栏，甚至再套一层。
    这里按「代码围栏 → 配平括号扫描」的顺序找，都失败了返回 None。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    # 1) 代码围栏里的 JSON
    for match in re.finditer(r"```(?:json)?\s*(.+?)\s*```", raw, re.S | re.I):
        block = match.group(1).strip()
        try:
            value = json.loads(block)
            if isinstance(value, dict):
                return value
        except Exception:
            continue
    # 2) 整段就是 JSON
    stripped = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    stripped = re.sub(r"\s*```$", "", stripped)
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    # 3) 逐个 { 起点做配平扫描。
    # 从前往后扫：最外层的对象才是 agent 真正想给的结果。
    # 从后往前扫会捞到内层对象（agent 输出 {"accounts":[{...}]} 时会返回那个 {...}）。
    starts = [i for i, ch in enumerate(raw) if ch == "{"]
    for start in starts:
        block = _balanced_object(raw, start)
        if not block:
            continue
        try:
            value = json.loads(block)
        except Exception:
            continue
        if isinstance(value, dict):
            return value
    return None


def normalize_accounts(payload) -> list:
    """把账号画像结果归一成列表。

    agent 的返回形状不稳定：有的给 {"accounts": [...]}，有的给
    {"accounts": {...}}，有的直接给单个账号对象。这里都收成列表。
    """
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    accounts = payload.get("accounts")
    if isinstance(accounts, list):
        return [x for x in accounts if isinstance(x, dict)]
    if isinstance(accounts, dict):
        return [accounts]
    if payload.get("name"):
        return [payload]
    return []


def run_profile_skill(profile: str, skills: list, prompt: str,
                      timeout: int = 300, cwd: str = "/root",
                      reasoning: str = "medium") -> dict:
    """让指定 profile 用它自己的 skill 跑一次任务。

    返回 {ok, stdout, ms, error, profile, skills, trace}
    """
    if not enabled():
        return {"ok": False, "skipped": True, "reason": "Agent skill 调用已关闭",
                "profile": profile, "skills": skills}
    if profile not in PROFILE_SKILLS:
        return {"ok": False, "error": "未知 profile：%s" % profile,
                "profile": profile, "skills": skills}
    return agent_runner.run(profile, prompt, skills, timeout=timeout,
                            cwd=cwd, reasoning=reasoning)


def skill_trace(profile: str, since: float = 0.0, skills: list = None) -> dict:
    """从 profile 会话库确认 skill 脚本真的被执行过。

    Hermes 把每次工具调用（含 terminal 命令）写进 state.db 的 messages.tool_calls。
    命中 skill 目录路径，说明那个 skill 的脚本被真的跑了起来，
    而不只是 skill 文档被读了一遍。
    """
    return agent_runner.trace(profile, skills or [], since)


def _sample_block(articles: list, max_items: int = 3, max_chars: int = 2000) -> str:
    """把爆款正文拼成给 agent 看的样例块。

    只给 3 篇、每篇截 2000 字：agent 的推理时间和上下文都随样例长度线性涨，
    给全量正文会拖到好几分钟。够看清「怎么开头、怎么排信息、怎么摆证据」。
    """
    parts = []
    for item in articles[:max_items]:
        text = (item.get("text") or "").strip()
        if len(text) < 400:
            continue
        parts.append(
            "【%s】｜公众号：%s｜阅读：%s\n%s"
            % (item.get("title") or "", item.get("author") or "-",
               item.get("clicks") or "-", text[:max_chars]))
    return "\n\n".join(parts)


def trend_task(vertical_label: str, keyword: str, articles: list) -> dict:
    """researcher profile 用 wechat-write 技能做爆款规律分析。

    只出事实和规律，不成稿——成稿由 writer 按 EDITORIAL_STYLE.md 写。
    """
    sample = _sample_block(articles)
    if not sample:
        return {"ok": False, "skipped": True, "reason": "没有可分析的正文样例"}
    prompt = """你要用 wechat-write 技能分析同赛道爆款公众号文章的流量规律，结果给写作环节做事实参考。

垂类：%s
关键词：%s

第一步：调用技能脚本取一次数据。
  cd /root/.hermes/profiles/researcher/skills/redfox/wechat-write
  /usr/bin/python3 scripts/fetch_gzh_trends.py --keyword "%s" --max-items 20 --output-format json
只调用这一次。拿到数据就不要再取数了，不要按日期拆分多次查询，不要写任何文件。
脚本若报缺少 requests，就改用 /usr/bin/python3 再跑一次。
脚本如果报错说积分不足、额度已尽或接口不可用，不要重试、不要换参数，
直接跳到第二步，用下面给你的样例正文做分析，并在 angles 的 evidence 里注明
「红狐榜单本次取不到，以下结论来自样例正文」。

第二步：读下面这些同赛道 10w+ 文章的正文，分析它们实际怎么写的。这些是数据来源，不是让你模仿的对象。

<样例正文>
%s
</样例正文>

第三步：只输出一个 JSON 对象，不要写文章，不要写标题候选，不要写正文，不要加解释文字：
{
 "angles": [{"angle": "读者当下在关心什么角度", "evidence": "依据"}],
 "title_structures": ["标题的结构套路，每条不超过30字"],
 "openings": ["开头怎么起"],
 "closings": ["结尾怎么收"],
 "evidence_patterns": ["数字、案例、出处怎么用"],
 "reader_concerns": ["读者反复问的问题"],
 "avoid": ["这些爆款里你不建议我们学的写法"]
}
每条数组不超过 5 项。做完第三步就结束。""" % (
        vertical_label, keyword, keyword, sample)
    return run_profile_skill("researcher", ["wechat-write"], prompt, timeout=420)


def compliance_task(article_path: str, chars: int = 0) -> dict:
    """reviewer profile 用 wechat-prohibited-word 技能独立复核违禁词。"""
    prompt = """你要用 wechat-prohibited-word 技能检查一篇公众号成稿里的违禁词和敏感表述。

成稿文件：%s（约 %d 字）

按技能流程执行：
  cd /root/.hermes/profiles/reviewer/skills/redfox/wechat-prohibited-word
  /usr/bin/python3 scripts/check_sensitive_words.py --content="<正文片段>"
超过 3000 字时按自然断句分批调用，每批结果合并。脚本若报缺少依赖，
改用 /usr/bin/python3 重跑。

如果脚本报错说积分不足、额度已尽或接口不可用，不要重试、不要编结果，
只输出 {"hits": [], "summary": "违禁词接口本次不可用，未做复核"}。
否则只输出一个 JSON 对象，不要输出替换后的完整文案，不要改写全文：
{
 "hits": [{"word": "命中的词", "context": "所在原句", "verdict": "real|false_positive", "reason": "判断理由", "suggestion": "real 时给替换说法"}],
 "summary": "一句话结论"
}
只有确实是广告法极限词、虚假承诺、疗效保证、金融保本这类真违规才标 real；
像「最后的办法」「第一步」「医院」这种上下文无关的常用词标 false_positive。
不要在技能目录里写任何文件（技能默认会把优化文案写进技能目录，这会污染安装目录）；
确实需要落盘时只写 /tmp 下的临时文件。""" % (
        article_path, chars)
    return run_profile_skill("reviewer", ["wechat-prohibited-word"], prompt, timeout=280)


def benchmark_task(accounts: list) -> dict:
    """operator profile 用 wechat-account-analyzer 技能做同赛道账号画像。"""
    names = [a.get("name") for a in accounts if a.get("name")]
    if not names:
        return {"ok": False, "skipped": True, "reason": "没有可对标的公众号"}
    detail = []
    for a in accounts[:1]:
        titles = "；".join(a.get("titles") or [])
        detail.append("- %s（样本文章 %d 篇，最高阅读 %s）：%s"
                      % (a.get("name"), a.get("count") or 0,
                         int(a.get("reads") or 0), titles))
    prompt = """你要用 wechat-account-analyzer 技能，对下面这个同赛道公众号做运营画像。

%s

只做三件事：
1. 调用技能的查询接口（searchUser）拿账号数据；需要时调 syncUserNotes 同步收录。
2. 按技能里的四维度规则打分。
3. 输出下面的 JSON。

不要生成 HTML 报告，不要写任何文件，不要重复查询同一个账号，
不要输出评分依据的长篇推理。同步接口需要 redId，拿不到就跳过并在 note 里说明，不要编数据。

只输出一个 JSON 对象：
{
 "accounts": [{"name": "公众号名", "score": 0, "grade": "S|A|B|C", "updates_per_week": 0,
   "viral_rate": "10w+ 文章占比", "strengths": ["做得好的地方"],
   "weaknesses": ["薄弱环节"], "what_to_learn": ["我们这个赛道可以学的做法"]}],
 "note": "一句话说明数据是否完整"
}""" % "\n".join(detail)
    # 这个 skill 的工作流本身很重（查询+评分+报告）：实测推理档 high 要跑 10 分钟
    # 以上。降到 low 档，agent 的思考时间少一半以上；放后台跑，不阻塞建任务。
    return run_profile_skill("operator", ["wechat-account-analyzer"], prompt,
                             timeout=900, reasoning="medium")


def render_trend_section(agent_info: dict) -> str:
    """把 agent 的爆款规律分析渲染进规律卡。

    明确标成「事实与角度参考」，并写清不能照搬什么——
    红狐那套写作规范和 EDITORIAL_STYLE.md 是冲突的。
    """
    data = agent_info.get("analysis") or {}
    if not isinstance(data, dict) or not data:
        return ""
    trace = agent_info.get("trace") or {}
    skill_hits = trace.get("per_skill") or {}
    lines = [
        "",
        "## 爆款规律（researcher agent 用 wechat-write 技能读原文提炼）",
        "",
        "> 这段是**事实与角度参考**，同样不是写作模板。",
        "> 不要照搬它的句式、段落数、结尾话术，也不要为了像爆款去凑 emoji、",
        "> 加互动问句或改标题长度。标题和文体仍然服从 EDITORIAL_STYLE.md。",
        "",
    ]
    if skill_hits:
        lines.append("> skill 执行痕迹：%s" % "；".join(
            "%s ×%d" % (k, v) for k, v in skill_hits.items()))
        lines.append("")

    def dump(key, label, item_fmt="%s"):
        items = data.get(key) or []
        if not isinstance(items, list) or not items:
            return
        lines.append("### %s" % label)
        lines.append("")
        for item in items[:6]:
            if isinstance(item, dict):
                text = item.get("angle") or item.get("evidence") or ""
                extra = item.get("evidence") if item.get("angle") else ""
                if extra:
                    lines.append("- %s（%s）" % (text, extra))
                else:
                    lines.append("- %s" % text)
            else:
                lines.append("- %s" % str(item)[:200])
        lines.append("")

    dump("angles", "读者当下在关心什么角度")
    dump("title_structures", "标题结构套路")
    dump("openings", "开头怎么起")
    dump("closings", "结尾怎么收")
    dump("evidence_patterns", "证据怎么摆")
    dump("reader_concerns", "读者反复问的问题")
    dump("avoid", "这些爆款里不建议学的写法")
    return "\n".join(lines) + "\n"


def dump_raw(job_dir, profile: str, stdout: str) -> str:
    """解析不出 JSON 时把 agent 原始输出留档，方便回头看它到底说了什么。"""
    path = Path(job_dir) / ("agent-raw-%s.txt" % profile)
    try:
        path.write_text(stdout or "", encoding="utf-8")
    except OSError:
        return ""
    return str(path)


def run_writer(prompt: str, cwd: str = "/root", timeout: int = 1800,
               reasoning: str = "medium", skills=None) -> dict:
    """跑一轮 writer profile（编辑类 skill）。

    和 run_profile_skill 分开：writer 不装红狐 skill，用的是
    EDITORIAL_SKILLS。返工轮次必须走这里，保证和正文是同一套声口。
    """
    return agent_runner.run(
        "writer", prompt, list(skills or EDITORIAL_SKILLS),
        timeout=timeout, cwd=cwd, reasoning=reasoning,
    )


def revise_task(work_dir: str, gaps_text: str, article_name: str = "article.md") -> dict:
    """把一篇稿子打回给 writer，让它按对标差距定点返工。

    这是「监工打回」的落地：改稿的仍然是 Hermes 自己的 writer profile，
    它读的是同一份 samples.md / imitation-note.md，
    所以返工后的稿子还是「照着真实爆款学出来的」，不是监工代笔。

    返工只针对差距项，不允许顺手改风格、凑字数或编事实。
    """
    work = Path(work_dir)
    prompt = """你要把一篇公众号稿子按「爆款对标评测」的差距项返工。

工作区：%s
正文文件：%s/%s

一、先看评测结果，知道差在哪：
  cat %s/benchmark.json
  同时读取 job.json 的 writing_mode：精简版保持 3 小节和短篇上限，
  不得因为补证据扩成长篇；详细版可以增加机制与边界，但不得重复结论。
差距说明：
%s

二、再看你当初的学习依据，返工不能偏离它：
  cat %s/imitation-note.md
  （samples.md 是同赛道真实 10w+ 文章全文，需要对照写法时再读，
    不要整篇复制它的句子）

三、按差距项逐项改，只改这些地方：
  - 标题指向具体人群 → 标题里点明是写给哪类人看的；
  - 标题含张力词 → 标题里加进变化、风险或反常识的判断；
  - 段落节奏起伏 → 长短句交替，别让每段一个长度；
  - 带出处的段落占比 → 给关键事实挂上具体来源（文件名称、机构、公开报告）；
  - 带数字的段落占比 → 把「很多」「大部分」换成具体量级；
  - 可转发结论句占比 → 每个小节收一句能单独截图的判断；
  - 开头具体信息量 / 场景代入 → 前三行给具体对象加具体数字，直接对读者说话。

四、硬约束：
  - 不要重写全文的语气和结构，只做上面点名的改动；
  - 不要新增任何没核实的事实、数字和出处，不许编；
  - 已有事实、来源和判断一律保留；
  - 标题改完要同步改正文里引用标题的地方（如果有）。

五、改完必须自测，改完再跑一次评测确认：
  python3 /root/content-console/benchmark_quality.py --article %s/%s --corpus %s/corpus.json --json-out %s/benchmark.json
  然后再跑一次文体体检，确认没有把别的门禁弄坏：
  python3 /root/content-console/style_audit.py --article %s/%s --json-out %s/style-audit.json --min-score 82
  再跑一次数字证据体检：
  python3 /root/content-console/claim_audit.py --job %s/job.json --json-out %s/evidence-map.json --min-score 80

六、最后用一段话汇报：改了哪几处、评测分从多少变成多少、
   哪些差距项没能解决及原因。不要写新文件，不要输出整篇正文。""" % (
        work, work, article_name,
        work, gaps_text or "（评测未产出差距说明，先读 benchmark.json）",
        work,
        work, article_name, work, work,
        work, article_name, work,
        work, work)
    return run_writer(prompt, cwd=str(work), timeout=1800)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="直接跑一次 Hermes agent skill 调用")
    ap.add_argument("--profile", required=True, choices=sorted(PROFILE_SKILLS))
    ap.add_argument("--skills", default="")
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()
    skills = [s.strip() for s in (args.skills or "").split(",") if s.strip()] \
        or PROFILE_SKILLS[args.profile]
    out = run_profile_skill(args.profile, skills, args.prompt, args.timeout)
    out.pop("stdout", None)
    print(json.dumps(out, ensure_ascii=False, indent=2))

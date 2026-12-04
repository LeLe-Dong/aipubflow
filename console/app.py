#!/usr/bin/env python3
"""内容工作台：公众号内容生产流水线的控制与可视化层。

执行后端仍然是腾讯云上的 Hermes agent。这一层只做三件事：
  1. 归档：流水线只保留 work/<account>/current，历史会被覆盖，这里做快照加索引。
  2. 可视化：任务运行情况、阶段耗时、成稿、封面、质量分。
  3. 操作：把流水线自己的命令包成接口（推送草稿等）。

零依赖：只用 Python 标准库，避免和 Hermes 的 venv 抢依赖。
"""
from __future__ import annotations

import base64
import difflib
import http.cookiejar
import html as html_lib
import json
import hashlib
import os
import random
import re
import signal
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape as esc_html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlparse

import agent_runner
import agent_skills
import billing
import corpus
import image_history
import public_pages
import research
import trend_research
from auth import COOKIE_NAME, Auth, parse_cookies

HERE = Path(__file__).resolve().parent
ROOT = Path("/root/wechat-skill")
WORK = ROOT / "work"
PIPELINE = ROOT / ".agents/skills/wechat-content-pipeline/scripts"
ACCOUNTS = ROOT / "wechat-accounts.json"
ACCOUNT_KEYS = ROOT / "secrets" / "account-keys.json"
PYTHON = "/usr/bin/python3"
SNAP = HERE / "runs"
DB = HERE / "console.db"
LOGS = HERE / "logs"
OVR = HERE / "overrides.json"
HOST, PORT = "127.0.0.1", 8899
CST = timezone(timedelta(hours=8))
HERMES = "/root/.local/bin/hermes"
NODE = "/root/.hermes/node/bin/node"
WRITER_SKILLS_DIR = Path("/root/.hermes/profiles/writer/skills")
EDITORIAL_SKILLS = ("wechat-human-editor", "shuorenhua", "grounded-citations")
BROWSER_IMAGES = HERE / "browser_images.js"
LOCAL_PROFILES = ROOT / "config/local/pet-profiles.json"
DEEPSEEK_ENV = Path("/root/.codex/deepseek.env")
TOPIC_AI_TIMEOUT = max(8, min(30, int(os.environ.get("TOPIC_AI_TIMEOUT") or "18")))
TOPIC_AI_CACHE_TTL = 30 * 60
TOPIC_AI_LOCK = threading.Lock()
TOPIC_AI_PROMPT_VERSION = 2

SNAPSHOT_FILES = ["job.json", "article.md", "digest.txt", "article.html",
                  "draft-result.json", "user-brief.md", "cover.spec.json",
                  "research.md", "research.json", "growth.json", "style-audit.json",
                  "image-map.json", "visual-audit.json", "evidence-map.json",
                  "reviewer-notes.md", "reviewer.log", "compliance.json",
                  "trend.md", "trend.json", "corpus.json", "trend-agent.json",
                  "account-benchmark.json", "compliance-agent.json",
                  "samples.md", "imitation-note.md", "benchmark.json",
                  "originality.json"]
SNAPSHOT_DIRS = ["cover", "imgs"]

_lock = threading.Lock()
AUTH = Auth(DB, HERE / "session.key")
BILLING = billing.Billing(DB)
DEMO_USERNAME = (os.environ.get("DEMO_USERNAME") or "demo").strip()
DEMO_PASSWORD = (os.environ.get("DEMO_PASSWORD") or "aipubflow-demo-2026").strip()
DEMO_ROLE = "demo"
DEMO_CREATE_LOCK = threading.Lock()

# 每个账号最多同时跑几篇。机器只有 3.6G 内存，一个写作进程约 400MB，
# 2 个并行是比较稳的上限；想更多可以改这个常量（但要先看内存）。
PARALLEL_SLOTS = 2


def slot_base(slot: int) -> Path:
    """槽 0 沿用 work/，其余放在 work-slots/slotN/。"""
    if slot <= 0:
        return WORK
    return WORK.parent / "work-slots" / ("slot%d" % slot)


def slot_job_dir(slot: int, account: str) -> Path:
    return slot_base(slot) / account / "current"


def slot_of(job_dir: Path) -> int:
    """从路径反推槽位号；work/ 下算 0。"""
    parts = job_dir.parts
    if "work-slots" not in parts:
        return 0
    try:
        name = parts[parts.index("work-slots") + 1]
        return int(name.replace("slot", ""))
    except Exception:
        return 0


def account_slot_dirs(account: str) -> list:
    """账号现有工作区，包括超过基础并发数后自动分配的溢出槽。"""
    out = []
    base = WORK / account / "current"
    if (base / "job.json").is_file():
        out.append(base)
    root = WORK.parent / "work-slots"
    if root.is_dir():
        out.extend(sorted((p for p in root.glob("*/%s/current" % account)
                           if (p / "job.json").is_file()),
                          key=lambda p: slot_of(p)))
    return out


def free_slot(account: str) -> int:
    """分配一个真实工作区。

    PARALLEL_SLOTS 限制的是同时运行的 Agent，不是工作区数量。
    已写好待推送、中断等待处理的任务不占并发名额，也不能被覆盖；
    这种情况下分配新的溢出槽位，让生产继续运行。
    """
    existing = account_slot_dirs(account)
    used_slots = {slot_of(d) for d in existing}
    for d in existing:
        job = read_json(d / "job.json") or {}
        rid = job.get("run_id") or ""
        # 用户已经在控制台里「删除归档」的，不再占着工作区
        if rid and (overrides().get(rid) or {}).get("hidden"):
            return slot_of(d)
        state = job_state(job, writer_alive(rid))
        if state in ("drafted", "cancelled", "failed"):
            return slot_of(d)
    if account_running(account) >= max(1, PARALLEL_SLOTS):
        return -1
    slot = 0
    while slot in used_slots:
        slot += 1
    return slot


def queue_blockers(account: str) -> list:
    """队列为什么还没动：只列出真正占用并发名额的运行中任务。"""
    out = []
    for d in account_slot_dirs(account):
        job = read_json(d / "job.json") or {}
        rid = job.get("run_id")
        if not rid:
            continue
        state = job_state(job, writer_alive(rid))
        if state == "running":
            out.append({"slot": slot_of(d), "run_id": rid,
                        "topic": job.get("topic") or "",
                        "state": state})
    return out


def sync_history_to_slot(slot: int, account: str):
    """把账号级选题历史带给新槽位，保证结构轮换看得到之前的记录。"""
    if slot <= 0:
        return
    src = WORK / account / "topic-history.json"
    dst = slot_base(slot) / account / "topic-history.json"
    if not src.is_file():
        return
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.is_file():
            shutil.copy2(src, dst)
    except OSError:
        pass


def merge_history_from_slot(job_dir: Path, account: str):
    """把槽位里新增的选题记录合并回账号级历史（按 run_id 去重）。"""
    slot = slot_of(job_dir)
    if slot <= 0:
        return 0
    src = job_dir.parent / "topic-history.json"
    if not src.is_file():
        return 0
    slot_data = read_json(src) or {}
    canon_p = WORK / account / "topic-history.json"
    canon = read_json(canon_p) or {"version": 2, "account": account, "topics": []}
    seen = {t.get("run_id") for t in canon.get("topics") or [] if t.get("run_id")}
    added = 0
    for t in slot_data.get("topics") or []:
        rid = t.get("run_id")
        if rid and rid not in seen:
            canon.setdefault("topics", []).append(t)
            seen.add(rid)
            added += 1
    if added:
        try:
            canon_p.parent.mkdir(parents=True, exist_ok=True)
            canon_p.write_text(json.dumps(canon, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            return 0
    return added

LOGIN_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · 内容工作室</title>
<style>
 :root{{
  --ground:#f3f3ec;--surface:#fffefa;--surface-soft:#f8f7f1;--ink:#1f2c1e;
  --muted:#616c5d;--faint:#65705f;--line:#dfe3d7;--line-strong:#b9c1ad;
  --accent:#2d4a2b;--accent-soft:#edf1e8;--accent-ink:#2d4a2b;
  --positive:#3f6f45;--positive-soft:#ecf5e9;--error:#8e2828;--error-soft:#fff1f0;
  --focus:0 0 0 3px rgba(73,103,67,.24);
  --font:"DM Sans",-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB",
    "Microsoft YaHei",system-ui,sans-serif;
 }}
 @font-face{{font-family:"DM Sans";src:url("/dm-sans-regular.ttf") format("truetype");
  font-style:normal;font-weight:400 800;font-display:swap}}
 *{{box-sizing:border-box}}
 html,body{{min-height:100%}}
 body{{margin:0;min-height:100vh;min-height:100dvh;background:var(--surface);
  color:var(--ink);font:14px/1.65 var(--font);-webkit-font-smoothing:antialiased}}
 button,input{{font:inherit}}
 .shell{{display:grid;grid-template-columns:minmax(0,1.32fr) minmax(390px,.68fr);
  min-height:100vh;min-height:100dvh;width:100%}}
 .story{{position:relative;isolation:isolate;overflow:hidden;min-width:0;display:flex;
  flex-direction:column;padding:clamp(30px,5vw,72px);background:var(--ground);
  border-right:1px solid var(--line)}}
 .story-visual{{position:absolute;inset:0;z-index:-1;overflow:hidden;pointer-events:none}}
 .story-parallax{{position:absolute;inset:-3%;transition:transform .18s ease-out}}
 .story-flow{{position:absolute;z-index:2;right:0;top:-4%;width:74%;height:108%;
  color:var(--accent);opacity:.65}}
 .story-flow path{{fill:none;stroke:currentColor;stroke-width:2;vector-effect:non-scaling-stroke}}
 .story-flow .flow-live{{stroke-width:2.8;stroke-dasharray:8 13;
  animation:flowDash 8s linear infinite}}
 .story-flow .node{{fill:var(--surface);stroke:currentColor;stroke-width:2.4}}
 .paper{{position:absolute;background:var(--surface);border:1px solid var(--line-strong);
  border-radius:10px;padding:14px;color:var(--ink-2);opacity:.72;z-index:1;
  will-change:transform}}
 .paper-a{{right:3%;top:9%;width:272px;transform:rotate(-5deg);
  animation:paperA 13s ease-in-out infinite alternate}}
 .paper-b{{right:6%;top:44%;width:220px;transform:rotate(3.5deg);
  animation:paperB 11s ease-in-out infinite alternate}}
 .paper-c{{right:4%;bottom:8%;width:238px;transform:rotate(-2deg);
  animation:paperA 15s ease-in-out -4s infinite alternate-reverse}}
 .paper .tag{{display:inline-flex;align-items:center;height:22px;padding:0 8px;
  border-radius:5px;background:var(--accent-soft);color:var(--accent-ink);font-size:11px;
  font-weight:650}}
 .paper-title{{margin:12px 0 13px;font-size:16px;font-weight:700;line-height:1.35;
  letter-spacing:-.015em}}
 .paper .line{{height:5px;border-radius:4px;background:var(--line);margin:7px 0}}
 .paper .line.short{{width:66%}}
 .paper .mini{{display:grid;grid-template-columns:44px 1fr;gap:10px;align-items:center;
  margin-top:12px;padding-top:11px;border-top:1px solid var(--line)}}
 .paper .thumb{{height:44px;border-radius:6px;background:var(--soft);border:1px solid var(--line);
  display:flex;align-items:center;justify-content:center;color:var(--accent)}}
 .paper .thumb svg{{width:30px;height:30px}}
 .paper .mini b{{display:block;font-size:11px;line-height:1.45}}
 .paper .mini span{{display:block;color:var(--muted);font-size:11px;margin-top:2px}}
 .paper .checkline{{display:flex;align-items:center;justify-content:space-between;
  gap:10px;font-size:11px;color:var(--muted);margin-top:12px}}
 .paper .checkline b{{color:var(--positive);font-size:11px}}
 .paper .track{{height:5px;margin-top:10px;border-radius:99px;background:var(--line);overflow:hidden}}
 .paper .track i{{display:block;width:100%;height:100%;background:var(--accent);
  transform-origin:left;animation:trackFlow 4.8s ease-in-out infinite alternate}}
 @keyframes paperA{{from{{translate:0 -8px}}to{{translate:-14px 12px}}}}
 @keyframes paperB{{from{{translate:-10px 8px}}to{{translate:12px -14px}}}}
 @keyframes flowDash{{to{{stroke-dashoffset:-84}}}}
 @keyframes trackFlow{{from{{transform:scaleX(.58)}}to{{transform:scaleX(1)}}}}
 .brand{{display:flex;align-items:center;gap:12px}}
 .mark{{width:36px;height:36px;border-radius:10px;background:var(--accent);color:#fbfaf6;
  display:flex;align-items:center;justify-content:center;font-size:17px;font-weight:700}}
 .brand b{{display:block;font-size:16px;line-height:1.25;letter-spacing:-.01em}}
 .brand span{{display:block;color:var(--muted);font-size:12px;margin-top:3px}}
 .story-body{{width:min(100%,720px);margin:auto 0;padding:56px 0 44px}}
 .statement{{margin:0;max-width:680px;font-family:"FreeSerif","Iowan Old Style",Georgia,
  "Songti SC","STSong",serif;font-size:clamp(32px,4vw,48px);
  line-height:1.08;letter-spacing:-.035em;font-weight:700}}
 .lead{{margin:24px 0 0;max-width:600px;color:var(--muted);font-size:16px;line-height:1.75}}
 .pipeline{{list-style:none;margin:38px 0 0;padding:0;max-width:640px;
  border-top:1px solid var(--line-strong)}}
 .pipeline li{{display:grid;grid-template-columns:34px 1fr auto;align-items:center;gap:12px;
  min-height:52px;border-bottom:1px solid var(--line)}}
 .pipeline .num{{width:24px;height:24px;border-radius:50%;display:flex;align-items:center;
  justify-content:center;background:var(--surface);color:var(--accent-ink);font-size:11px;
  font-weight:700}}
 .pipeline strong{{font-size:14px;font-weight:600}}
 .pipeline span:last-child{{font-size:12px;color:var(--muted);white-space:nowrap}}
 .pipeline li:first-child span:last-child{{color:var(--positive);background:var(--positive-soft);
  padding:2px 8px;border-radius:999px}}
 .truth{{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:12px}}
 .truth i{{width:7px;height:7px;border-radius:50%;background:var(--positive);flex:0 0 auto}}
 .login-panel{{display:flex;align-items:center;justify-content:center;width:100%;
  min-width:0;padding:42px clamp(28px,5vw,64px);background:var(--surface)}}
 .box{{width:min(100%,390px)}}
 .eyebrow{{margin:0 0 10px;color:var(--accent-ink);font-size:12px;font-weight:600}}
 h1{{margin:0;font-family:"FreeSerif","Iowan Old Style",Georgia,"Songti SC","STSong",serif;
  font-size:30px;line-height:1.2;letter-spacing:-.025em;font-weight:700}}
 .subtitle{{margin:10px 0 30px;color:var(--muted);font-size:14px;line-height:1.65}}
 fieldset{{border:0;margin:0;padding:0}}
 label{{display:block;margin:0 0 16px;color:var(--ink);font-size:13px;font-weight:600}}
 .field{{position:relative;margin-top:8px}}
 input{{display:block;width:100%;height:46px;border:1px solid var(--line-strong);
  border-radius:8px;background:var(--surface);color:var(--ink);padding:0 13px;outline:0;
  transition:border-color .15s,box-shadow .15s}}
 input:hover{{border-color:#9ba58f}}
 input:focus{{border-color:var(--accent);box-shadow:var(--focus)}}
 input[type="password"],.has-reveal input{{padding-right:68px}}
 .reveal{{position:absolute;right:8px;top:7px;width:54px;height:32px;border:0;
  border-radius:6px;background:transparent;color:var(--muted);font-size:12px;cursor:pointer}}
 .reveal:hover{{background:var(--surface-soft);color:var(--ink)}}
 .reveal:focus-visible,.primary:focus-visible{{outline:0;box-shadow:var(--focus)}}
 .primary{{width:100%;height:46px;border:0;border-radius:8px;background:var(--accent);
  color:#fbfaf6;font-weight:650;cursor:pointer;transition:background .15s,transform .15s}}
 .primary:hover{{background:#243d23}}
 .primary:active{{transform:translateY(1px)}}
 .primary:disabled{{opacity:.56;cursor:wait;transform:none}}
 .demo-access{{margin-top:18px;padding:12px 13px;border:1px solid var(--line);
  border-radius:8px;background:var(--surface-soft);color:var(--ink);font-size:12px;
  line-height:1.65}}
 .demo-access-head{{display:flex;align-items:center;justify-content:space-between;gap:12px;
  margin-bottom:5px}}
 .demo-access-head b{{font-size:12px}}
 .demo-fill{{border:0;background:transparent;color:var(--accent-ink);font:inherit;
  font-weight:650;cursor:pointer;text-decoration:underline;text-underline-offset:3px}}
 .demo-credential{{color:var(--muted)}}
 .demo-credential code{{display:inline-block;margin:2px 2px 2px 0;padding:1px 5px;
  border-radius:4px;background:var(--surface);color:var(--ink);font:12px/1.5 ui-monospace,
  SFMono-Regular,Menlo,monospace;user-select:all}}
 .err{{min-height:22px;margin:12px 0 2px;color:var(--error);font-size:12px;line-height:1.6}}
 .err:not(:empty){{padding:9px 11px;border-radius:7px;background:var(--error-soft)}}
 .hint{{margin:16px 0 0;color:var(--faint);font-size:12px;line-height:1.65}}
 .login-footer{{margin-top:26px;padding-top:16px;border-top:1px solid var(--line)}}
 .footer-links{{display:flex;flex-wrap:wrap;gap:8px 16px}}
 .footer-links a{{color:var(--muted);font-size:12px;line-height:1.6;text-decoration:none;
  transition:color .15s}}
 .footer-links a:hover{{color:var(--ink);text-decoration:underline;text-underline-offset:3px}}
 .payathon-link{{display:flex;align-items:center;justify-content:space-between;gap:12px;
  margin-top:14px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;
  background:var(--surface-soft);color:var(--ink);font-size:12px;line-height:1.55;
  text-decoration:none;transition:border-color .15s,background .15s}}
 .payathon-link:hover{{border-color:var(--line-strong);background:var(--accent-soft)}}
 .payathon-link span:last-child{{color:var(--accent-ink);white-space:nowrap;font-weight:600}}
 @media (max-width:900px){{
  .shell{{grid-template-columns:1fr;grid-template-rows:auto 1fr}}
  .story{{border-right:0;border-bottom:1px solid var(--line);
    padding:26px clamp(20px,6vw,42px) 24px}}
  .story-flow{{right:-8%;width:88%;opacity:.5}}
  .paper{{opacity:.52}}
  .paper-a{{right:3%;top:-12px;width:230px}}
  .paper-b{{right:8%;top:45%;width:180px}}
  .paper-c{{display:none}}
  .story-body{{margin:0;padding:28px 0 0;width:100%}}
  .statement{{font-size:clamp(28px,6vw,38px);max-width:640px}}
  .lead{{font-size:14px;margin-top:16px;max-width:620px}}
  .pipeline{{margin-top:24px;max-width:none}}
  .pipeline li:nth-child(n+4){{display:none}}
  .truth{{margin-top:18px}}
  .login-panel{{align-items:flex-start;padding:36px 24px 48px}}
  .box{{max-width:430px}}
 }}
 @media (max-width:520px){{
  .story{{padding:22px 18px 20px}}
  .brand span,.lead,.pipeline,.truth{{display:none}}
  .story-body{{padding:24px 0 4px}}
  .statement{{font-size:29px;line-height:1.14}}
  .story-parallax{{transform:none!important}}
  .story-flow{{right:-10%;width:115%;opacity:.45}}
  .paper{{display:none}}
  .login-panel{{padding:30px 18px 40px}}
  h1{{font-size:27px}}
  .subtitle{{margin-bottom:24px}}
 }}
 @media (prefers-color-scheme:dark){{
  :root{{--ground:#141b14;--surface:#1b251b;--surface-soft:#202c20;--ink:#edf1e9;
   --muted:#9ca797;--faint:#929e8c;--line:#2d392d;--line-strong:#405041;
   --accent:#dce5d3;--accent-soft:#293628;--accent-ink:#dce5d3;
   --positive:#79c789;--positive-soft:#17321d;--error:#ff8f88;--error-soft:#351b1a;
   --focus:0 0 0 3px rgba(177,204,163,.34)}}
  .mark{{background:#dce5d3;color:#1b281b}}
  .paper{{background:#202c20;border-color:#405041;color:#ccd5c7;opacity:.4}}
  .story-flow{{color:var(--accent);opacity:.15}}
  .paper .line{{background:#344132}}
  .paper .mini{{border-color:#344132}}
  .paper .thumb{{background:#172017;border-color:#405041}}
  .paper .track{{background:#344132}}
  .primary{{background:#dce5d3;color:#1b281b}}
  .primary:hover{{background:#cbd8c1}}
 }}
 @media (prefers-reduced-motion:reduce){{
  *,*::before,*::after{{scroll-behavior:auto!important;transition:none!important;
   animation:none!important}}
 }}
</style></head><body>
<main class="shell">
  <section class="story" aria-label="内容生产流程">
    <div class="brand">
      <div class="mark" aria-hidden="true">内</div>
      <div><b>内容工作室</b><span>公众号内容生产平台</span></div>
    </div>
    <div class="story-visual" aria-hidden="true">
      <div class="story-parallax" id="storyParallax">
        <svg class="story-flow" viewBox="0 0 700 1000" preserveAspectRatio="none">
          <path d="M80 120 C430 -20 690 170 460 350 S70 640 430 780 S650 950 560 1030"/>
          <path class="flow-live" d="M80 120 C430 -20 690 170 460 350 S70 640 430 780 S650 950 560 1030"/>
          <circle class="node" cx="80" cy="120" r="5"/>
          <circle class="node" cx="460" cy="350" r="5"/>
          <circle class="node" cx="430" cy="780" r="5"/>
        </svg>
        <div class="paper paper-a">
          <span class="tag">选题卡</span>
          <div class="paper-title">一篇好文章，先把问题问对</div>
          <div class="line"></div><div class="line"></div><div class="line short"></div>
        </div>
        <div class="paper paper-b">
          <span class="tag">原创插画</span>
          <div class="mini">
            <div class="thumb">
              <svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.8">
                <path d="M5 24c5-11 9-15 15-14 5 1 7 5 7 10"/>
                <path d="M7 25h18M11 20h5"/>
              </svg>
            </div>
            <div><b>正文视觉已编排</b><span>与章节语义绑定</span></div>
          </div>
        </div>
        <div class="paper paper-c">
          <span class="tag">质量终检</span>
          <div class="checkline"><span>标题、事实、AI 味</span><b>通过</b></div>
          <div class="track"><i></i></div>
          <div class="mini"><b>准备进入公众号草稿箱</b><span>发布前仍由你确认</span></div>
        </div>
      </div>
    </div>
    <div class="story-body">
      <p class="statement">把文章，做成一条生产线</p>
      <p class="lead">从选题研究到写作审校，从原创插画到公众号草稿箱，每一步都有清晰状态和质量门禁。</p>
      <ol class="pipeline">
        <li><span class="num">1</span><strong>选题与研究</strong><span>资料已归档</span></li>
        <li><span class="num">2</span><strong>写作与编辑</strong><span>编辑门禁</span></li>
        <li><span class="num">3</span><strong>插画与封面</strong><span>5—8 张原创</span></li>
        <li><span class="num">4</span><strong>质量终检</strong><span>检查后交付</span></li>
        <li><span class="num">5</span><strong>公众号草稿箱</strong><span>不自动群发</span></li>
      </ol>
    </div>
    <div class="truth"><i aria-hidden="true"></i><span>文章只推送到草稿箱，发布前仍由你确认</span></div>
  </section>
  <section class="login-panel">
    <div class="box">
      <p class="eyebrow">内容工作台</p>
      <h1>{title}</h1>
      <p class="subtitle">{subtitle}</p>
      <form id="f">
        <fieldset>
          <label for="u">用户名
            <div class="field"><input id="u" name="username" autocomplete="username" autofocus></div>
          </label>
          <label for="p">密码
            <div class="field has-reveal">
              <input id="p" name="password" type="password" autocomplete="{ac}">
              <button class="reveal" id="reveal" type="button" aria-label="显示密码">显示</button>
            </div>
          </label>
          {confirm}
        </fieldset>
        <button class="primary" id="b">{button}</button>
      </form>
      <div class="demo-access">
        <div class="demo-access-head"><b>只读体验账号</b>
          <button class="demo-fill" id="demoFill" type="button"
            data-user="{demo_user}" data-password="{demo_password}">填入体验账号</button></div>
        <div class="demo-credential">用户名 <code>{demo_user}</code> 密码
          <code>{demo_password}</code><br>可查看任务、稿件、质量和草稿内容，不能新建任务、修改或删除数据。</div>
      </div>
      <div class="err" id="err" role="alert" aria-live="polite"></div>
      <p class="hint">{hint}</p>
      <footer class="login-footer">
        <nav class="footer-links" aria-label="帮助与规则">
          <a href="/help/">使用帮助</a>
          <a href="/service/#rules">服务与额度规则</a>
          <a href="/service/#privacy">隐私与数据</a>
          <a href="/service/#support">联系支持</a>
        </nav>
        <a class="payathon-link"
          href="https://aipay.alipay.com/community?view=work%2FHKWI_66f7aa80a287449d9f44f4e47237a2ef"
          target="_blank" rel="noopener noreferrer">
          <span>PAYATHON 2026 支付宝 AI 付参赛作品</span>
          <span>查看参赛作品</span>
        </a>
      </footer>
    </div>
  </section>
</main>
<script>
const need = {need_setup};
const form = document.getElementById("f");
const button = document.getElementById("b");
const errorBox = document.getElementById("err");
const password = document.getElementById("p");
const reveal = document.getElementById("reveal");
const story = document.querySelector(".story");
const parallax = document.getElementById("storyParallax");
const idleLabel = button.textContent;
if(story && parallax && matchMedia("(pointer:fine)").matches &&
   !matchMedia("(prefers-reduced-motion: reduce)").matches){{
  story.addEventListener("pointermove", (event)=>{{
    const rect = story.getBoundingClientRect();
    const x = (event.clientX - rect.left) / Math.max(1, rect.width) - .5;
    const y = (event.clientY - rect.top) / Math.max(1, rect.height) - .5;
    parallax.style.transform = `translate3d(${{(x * 16).toFixed(2)}}px,${{(y * 12).toFixed(2)}}px,0)`;
  }}, {{passive:true}});
  story.addEventListener("pointerleave", ()=>{{ parallax.style.transform = ""; }});
}}
reveal.addEventListener("click", ()=>{{
  const showing = password.type === "text";
  password.type = showing ? "password" : "text";
  reveal.textContent = showing ? "显示" : "隐藏";
  reveal.setAttribute("aria-label", showing ? "显示密码" : "隐藏密码");
  password.focus();
}});
const demoFill = document.getElementById("demoFill");
if(demoFill){{
  demoFill.addEventListener("click", ()=>{{
    document.getElementById("u").value = demoFill.dataset.user || "";
    password.value = demoFill.dataset.password || "";
    document.getElementById("u").focus();
  }});
}}
form.addEventListener("submit", async (event)=>{{
  event.preventDefault();
  errorBox.textContent = "";
  button.disabled = true;
  button.textContent = need ? "正在创建…" : "正在登录…";
  const body = {{name: document.getElementById("u").value.trim(), password: password.value}};
  const confirm = document.getElementById("p2");
  if(confirm && confirm.value !== body.password){{
    errorBox.textContent = "两次输入的密码不一致";
    button.disabled = false;
    button.textContent = idleLabel;
    return;
  }}
  try{{
    const response = await fetch(need ? "/api/setup" : "/api/login", {{
      method:"POST",
      headers:{{"Content-Type":"application/json"}},
      body:JSON.stringify(body)
    }});
    const data = await response.json().catch(()=>({{}}));
    if(!data.ok) throw new Error(data.error || "登录失败，请稍后重试");
    location.href = "/";
  }}catch(error){{
    errorBox.textContent = error.message || "网络连接失败，请检查后重试";
    button.disabled = false;
    button.textContent = idleLabel;
  }}
}});
</script></body></html>"""


def login_page(needs_setup: bool) -> str:
    if needs_setup:
        return LOGIN_PAGE.format(
            title="创建管理员", subtitle="这是第一次使用，先给自己建一个账号。",
            button="创建并进入", ac="new-password", need_setup="true",
            confirm='<label>再输一次<input id="p2" type="password" autocomplete="new-password"></label>',
            hint="账号只存在这台服务器上；密码用 PBKDF2 加盐保存，不存明文。",
            demo_user=DEMO_USERNAME, demo_password=DEMO_PASSWORD)
    return LOGIN_PAGE.format(
        title="登录", subtitle="继续管理文章任务、质量结果和草稿交付。",
        button="登录", ac="current-password", need_setup="false", confirm="",
        hint="无法登录？请联系管理员重置账号。",
        demo_user=DEMO_USERNAME, demo_password=DEMO_PASSWORD)

# 工作流阶段：顺序即执行顺序，界面按这个顺序渲染时间线
WORKFLOW_STAGES = [
    ("discover", "选题"),
    ("write", "写作"),
    ("humanize", "去 AI 味"),
    ("illustrations", "配图"),
    ("format", "排版"),
    ("cover", "封面"),
    ("draft", "草稿"),
]
STAGE_LABEL = dict(WORKFLOW_STAGES)
STAGE_LABEL["prepare"] = "准备资料"

# 一次写作 agent 超过这个时间没有任何产出，就认为它卡住了
STALL_SECONDS = 45 * 60


_OVERRIDES_CACHE = {"sig": None, "value": {}}


def overrides() -> dict:
    """按文件版本缓存人工状态，避免列表每行都重复解析同一个 JSON。"""
    try:
        st = OVR.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _OVERRIDES_CACHE["sig"] != sig:
        _OVERRIDES_CACHE.update({
            "sig": sig,
            "value": read_json(OVR) or {},
        })
    return _OVERRIDES_CACHE["value"]


def set_override(run_id: str, **kw):
    o = overrides()
    o.setdefault(run_id, {}).update(kw)
    OVR.write_text(json.dumps(o, ensure_ascii=False, indent=2), encoding="utf-8")


def apply_override(d: dict, override_data: dict | None = None) -> dict:
    """把人工状态和实时存活状态叠加到索引行上，只覆盖展示，不动 job.json。"""
    rid = d.get("run_id")
    o = ((overrides() if override_data is None else override_data)
         .get(rid) or {})
    if o.get("hidden"):
        d["hidden"] = True
    if d.get("state") == "running":
        if o.get("cancelled_at") and not o.get("interrupted_at"):
            d["state"] = "cancelled"
        else:
            alive = writer_alive(rid)
            job = read_json(SNAP / rid / "job.json")
            d["writer_alive"] = alive
            d["state"] = job_state(job, alive) if job else ("running" if alive else "interrupted")
    return d


_ALIVE_CACHE = {}


def writer_alive(run_id: str) -> bool:
    """写作 agent 是否还活着。只认我们自己记下来的 pid，避免误判别的进程。"""
    if not run_id:
        return False
    try:
        pid = int((LOGS / (run_id + ".pid")).read_text().strip())
    except Exception:
        return False
    now = time.time()
    cached = _ALIVE_CACHE.get(run_id)
    if cached and cached.get("pid") == pid and now - cached["at"] < 1.5:
        return cached["alive"]
    cmd = ""
    try:
        # Linux 生产机直接读 /proc；旧实现为每条任务启动一次 ps，
        # 几十条历史 running 记录会把一次页面请求拖到半秒以上。
        proc = Path("/proc") / str(pid) / "cmdline"
        if proc.is_file():
            cmd = proc.read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace")
        else:
            cmd = subprocess.run(
                ["ps", "-o", "cmd=", "-p", str(pid)],
                capture_output=True, text=True, timeout=2).stdout
    except Exception:
        cmd = ""
    backend = writer_backend(run_id, cmd)
    alive = agent_runner.process_belongs(backend, cmd)
    _ALIVE_CACHE[run_id] = {"pid": pid, "at": now, "alive": alive}
    return alive


def writer_backend(run_id: str, cmdline: str = "") -> str:
    """Resolve the backend recorded when the writer was launched."""
    try:
        value = (LOGS / (run_id + ".backend")).read_text(
            encoding="utf-8").strip().lower()
        if value in agent_runner.BACKENDS:
            return value
    except OSError:
        pass
    return "codex" if "codex" in (cmdline or "") else "hermes"


def job_state(job: dict, alive: bool) -> str:
    """把 job.json 里的原始 state 校正成能直接显示的状态。

    pipeline 的 summarize_state 只要有任何阶段动过就报 running，所以「写作写完、
    等人点推送」和「agent 已经死了」在原始数据里长得一模一样，这里把它们分开。
    """
    raw = (job or {}).get("state") or "initialized"
    preparation = (job or {}).get("preparation") or {}
    if preparation.get("status") == "failed":
        return "failed"
    if preparation.get("status") in ("queued", "running", "starting"):
        return "running"
    if raw in ("validated", "ready-for-draft"):
        return "ready"
    if raw != "running":
        return raw
    stages = (job or {}).get("stages") or {}
    if (stages.get("draft") or {}).get("status") == "completed":
        return "drafted"
    if alive:
        return "running"
    # 写作和去 AI 味都完成了：剩下的排版、封面、草稿本来就是控制台推送时补的，
    # 这时候不该显示「已中断」，它是写完了在等人点推送。
    if ((stages.get("write") or {}).get("status") == "completed"
            and (stages.get("humanize") or {}).get("status") in ("completed", "skipped")):
        return "ready"
    if (stages.get("format") or {}).get("status") == "completed":
        return "ready"          # 写作已完成，只等人工推送
    if (job.get("lane") or "brief") != "brief":
        return "ready"          # 方式 1：本来就不需要写作 agent
    return "interrupted"        # 该有 agent 在跑，但它已经不在了


def workflow_steps(job: dict) -> list:
    stages = (job or {}).get("stages") or {}
    steps = []
    preparation = (job or {}).get("preparation") or {}
    if preparation:
        status = preparation.get("status") or "pending"
        if status in ("queued", "starting"):
            status = "running"
        steps.append({
            "key": "prepare",
            "label": "准备资料",
            "status": status,
            "started_at": preparation.get("started_at"),
            "completed_at": preparation.get("completed_at"),
            "duration_ms": preparation.get("duration_ms"),
            "message": preparation.get("message") or "",
        })
    for key, label in WORKFLOW_STAGES:
        v = stages.get(key) or {}
        steps.append({
            "key": key,
            "label": label,
            "status": v.get("status") or "pending",
            "started_at": v.get("started_at"),
            "completed_at": v.get("completed_at"),
            "duration_ms": v.get("duration_ms"),
            "message": v.get("message") or "",
        })
    return steps


def log_path(run_id: str) -> Path:
    return LOGS / (run_id + ".log")


def log_tail(run_id: str, limit: int = 9000) -> str:
    """只读日志尾部，轮到长任务时不用把整个文件读进来。"""
    lp = log_path(run_id)
    if not lp.is_file():
        return ""
    try:
        size = lp.stat().st_size
        with open(lp, "rb") as fh:
            if size > limit:
                fh.seek(size - limit)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def article_progress(src) -> dict:
    """正在写的那一轮，正文写到什么程度了。

    写作 agent 的终端输出要等整轮结束才刷出来，所以「它还在动吗」只能靠
    正文文件本身来判断：字数在涨、小节在一个个出现、修改时间很新。
    """
    if not src:
        return {}
    f = src / "article.md"
    if not f.is_file():
        return {"chars": 0, "sections": 0, "updated_ago_ms": None}
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        heads = [l[3:].strip() for l in lines if l.startswith("## ")]
        body = [l.strip() for l in lines
                if l.strip() and not l.startswith(("#", "![", "图："))]
        return {
            "chars": len(re.sub(r"\s+", "", text)),
            "sections": len(heads),
            "updated_ago_ms": int((time.time() - f.stat().st_mtime) * 1000),
            # 写作阶段看不到流式输出，就把「正在写哪一节、刚写到哪」摊出来
            "current_section": heads[-1] if heads else "",
            "tail": body[-1][-70:] if body else "",
            "sources": len({m.group(1) for m in SRC_RE.finditer(text)}),
        }
    except OSError:
        return {}


# 中断原因的诊断表：按「日志里出现什么」判断「发生了什么、该怎么办」
DIAGNOSIS = [
    (("usage limit exceeded", "usage limit", "rate-limited", "http 429"),
     "模型额度用尽", "去「设置 → 模型与供应商」看哪家还能用；额度恢复后点「重试写作」。"),
    (("insufficient balance", "quota_exceeded", "billing"),
     "模型账户欠费", "需要给对应供应商充值，充完点「重试写作」。"),
    (("invalid api key", "real-name", "unauthorized", "403"),
     "模型密钥无效或未实名", "在设置里检查密钥；也可以把主模型换成另一家。"),
    (("network is unreachable", "timed out", "connection reset", "temporary failure"),
     "网络中断", "服务器到模型服务之间的链路断了，直接点「重试写作」通常就恢复。"),
    (("no such file", "filenotfound", "file not found"),
     "文件缺失", "工作区里的产物不全：先「取消执行」，再重新建任务更干净。"),
    (("traceback", "syntaxerror", "keyerror", "attributeerror"),
     "执行过程报错", "这是代码层错误，先看日志尾部定位，必要时重试。"),
    (("stdin is closed for this session", "write_stdin failed"),
     "执行会话已断开",
     "通常是独立终审等子进程超时后，Codex 外层会话被关闭。现有正文通常已保存；"
     "直接点「重试写作」继续，并查看 reviewer.log 是否记录终审超时。"),
]


def diagnose_run(run_id: str) -> dict:
    """读日志给出「为什么停了 + 下一步做什么」。不调模型。"""
    text = log_tail(run_id, 40000)
    low = text.lower()
    for keys, reason, advice in DIAGNOSIS:
        for k in keys:
            if k in low:
                ev = ""
                for line in text.splitlines():
                    if k in line.lower():
                        ev = line.strip()[:160]
                out = {"reason": reason, "advice": advice, "evidence": ev}
                if "额度" in reason or "欠费" in reason:
                    st = providers_status()
                    out["providers_ok"] = st["ok"]
                    out["providers_total"] = st["total"]
                return out
    if not text.strip():
        return {"reason": "进程消失且没有留下日志",
                "advice": "多半是被系统回收了（内存紧张或手工终止）。点「重试写作」即可。",
                "evidence": ""}
    return {"reason": "进程已结束",
            "advice": "日志里没有已知的错误特征，看看下面的日志尾部。",
            "evidence": text.strip().splitlines()[-1][:160] if text.strip() else ""}


def job_dir_for(run_id: str):
    """正在跑的读工作区，历史任务读归档快照。"""
    src = find_live(run_id)
    if src:
        return src
    snap = SNAP / run_id
    return snap if (snap / "job.json").is_file() else None


# 估算用的样本下限。设成 1 是有意的：宁可用一个样本的粗略值，
# 也别把某个阶段整个漏掉——比如「去 AI 味」目前只有 1 次记录，
# 漏掉它会让预估少一个多小时。
FORECAST_MIN_SAMPLES = 1
_STAGE_STATS_CACHE = {}


def stage_stats(account: str = "") -> dict:
    """各阶段的历史中位耗时（毫秒）与样本数。用来给在跑的任务估算剩余时间。"""
    now = time.time()
    cached = _STAGE_STATS_CACHE.get(account)
    if cached and now - cached["at"] < 30:
        return cached["value"]
    conn = db()
    try:
        rows = conn.execute(
            "SELECT stage, ms FROM stage_times WHERE ms > 0"
            + (" AND run_id IN (SELECT run_id FROM runs WHERE account=?)" if account else ""),
            (account,) if account else ()).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    buckets = {}
    for r in rows:
        buckets.setdefault(r["stage"], []).append(r["ms"])
    out = {}
    for stage, vals in buckets.items():
        if len(vals) < FORECAST_MIN_SAMPLES:
            continue
        vals.sort()
        mid = len(vals) // 2
        out[stage] = {"median": vals[mid] if len(vals) % 2
                      else (vals[mid - 1] + vals[mid]) // 2,
                      "samples": len(vals)}
    _STAGE_STATS_CACHE[account] = {"at": now, "value": out}
    return out


def backfill_stage_times():
    """把归档快照里的阶段耗时补进库。幂等，启动时跑一次即可。

    只靠 scan() 会有个盲区：它只处理工作区里正在跑的那一轮，
    历史任务早就不在 workspace 了，样本会一直凑不齐。
    """
    conn = db()
    n = 0
    try:
        for snap in SNAP.glob("*/job.json"):
            job = read_json(snap) or {}
            rid = job.get("run_id") or snap.parent.name
            band = ((job.get("article_shape") or {}).get("body_band")) or ""
            for name, info in (job.get("stages") or {}).items():
                ms = (info or {}).get("duration_ms")
                if not isinstance(ms, int) or ms <= 0:
                    continue
                conn.execute(
                    "INSERT INTO stage_times(run_id,stage,ms,band,at) VALUES(?,?,?,?,?)"
                    " ON CONFLICT(run_id,stage) DO UPDATE SET ms=excluded.ms",
                    (rid, name, ms, band, datetime.now(CST).isoformat(timespec="seconds")))
                n += 1
        conn.commit()
    finally:
        conn.close()
    return n


def forecast_remaining(job: dict, account: str = "") -> dict:
    """还要多久跑完。基于历史中位数，不调模型。

    两条要注意的：
    - 正在跑的那个阶段要按「中位数 − 已跑时间」算，否则会少算一大截；
    - 新账号没有历史时回落到全局样本，总比不给预测好。
    """
    # 按阶段回落：账号自己有的用账号的，缺的阶段用全局样本补齐。
    # （整块二选一会出问题：新账号只要有一条 discover 记录，就会把
    #   write/humanize 的全局样本全丢掉，预估直接变成 0。）
    stats = dict(stage_stats(""))
    stats.update(stage_stats(account))
    if not stats:
        return {"eta_ms": None, "basis": 0, "per_stage": {}}
    stages = (job or {}).get("stages") or {}
    now = datetime.now(timezone.utc)
    per = {}
    total = 0
    for key, _label in WORKFLOW_STAGES:
        info = stages.get(key) or {}
        status = info.get("status") or "pending"
        row = stats.get(key)
        if not row:
            continue
        if status == "pending":
            per[key] = row["median"]
            total += row["median"]
        elif status == "running":
            used = 0
            try:
                started = datetime.fromisoformat(
                    (info.get("started_at") or "").replace("Z", "+00:00"))
                used = int((now - started).total_seconds() * 1000)
            except Exception:
                used = 0
            left = max(0, row["median"] - used)
            if left:
                per[key] = left
                total += left
    used = [stats[k]["samples"] for k in per if k in stats]
    return {"eta_ms": total or None, "per_stage": per,
            "basis": min(used) if used else 0}


def live_view(run_id: str, job: dict, with_log: bool = False,
              source_dir: Path | None = None) -> dict:
    """一轮任务的实时快照：阶段时间线 + 存活状态 + 用时。"""
    alive = writer_alive(run_id)
    src = source_dir if source_dir is not None else job_dir_for(run_id)
    steps = workflow_steps(job)
    # 平台预取资料发生在写作之前。它不是流水线 job.json 里的阶段，
    # 但用户应该看得见这几秒花在哪，所以在这里补成一个只读节点。
    rinfo = read_json(src / "research.json") if src else None
    if isinstance(rinfo, dict):
        if rinfo.get("ok"):
            rstatus, rmsg = "completed", "%d 条 · %s" % (
                rinfo.get("results") or 0,
                "%.1f 秒" % ((rinfo.get("ms") or 0) / 1000.0))
        elif rinfo.get("skipped"):
            rstatus, rmsg = "skipped", (rinfo.get("reason")
                                        or "平台检索跳过，改用 agent 自带搜索")
        else:
            rstatus, rmsg = "failed", "检索失败，已回落到 agent 自带搜索"
        steps.insert(1, {
            "key": "research", "label": "查资料", "status": rstatus,
            "started_at": None, "completed_at": None,
            "duration_ms": rinfo.get("ms") if rinfo.get("ok") else None,
            "message": rmsg,
        })
    state = job_state(job, alive)
    auto_push = bool(job.get("auto_push"))
    ov = overrides().get(run_id) or {}
    done = sum(1 for s in steps if s["status"] == "completed")
    skipped = sum(1 for s in steps if s["status"] == "skipped")
    current = next((s["key"] for s in steps if s["status"] == "running"), "")
    if not current:
        current = next((s["key"] for s in steps if s["status"] == "pending"), "")
    if state == "ready":
        # 成稿模式下 write 会被标成 running，但已经没人干活了，别显示成「写作中」
        current = "ready"

    # 日志、正文、job.json 里最新的那个写入时间，就是这一轮最后一次有产出的时候。
    # 只看日志会误判：写作 agent 的终端输出要整轮结束才刷出来。
    stamps = []
    for f in (log_path(run_id), (src / "article.md") if src else None,
              (src / "job.json") if src else None):
        try:
            if f and f.is_file():
                stamps.append(f.stat().st_mtime)
        except OSError:
            pass
    last_active = max(stamps) if stamps else None

    elapsed = None
    try:
        started = datetime.fromisoformat((job.get("created_at") or "").replace("Z", "+00:00"))
        # 已经停下来的那一轮，用时的终点是最后一次产出，不是「现在」
        end = (datetime.now(timezone.utc) if state == "running"
               else datetime.fromtimestamp(last_active, timezone.utc))
        elapsed = max(0, int((end - started).total_seconds() * 1000))
    except Exception:
        pass

    stalled = bool(alive and last_active and time.time() - last_active > STALL_SECONDS)
    out = {
        "run_id": run_id,
        "topic": job.get("topic") or "",
        "account": job.get("account") or "",
        "vertical": valid_vertical(job.get("vertical") or
                                   account_vertical(job.get("account") or "")),
        "vertical_label": job.get("vertical_label") or vertical_info(
            job.get("vertical") or account_vertical(job.get("account") or ""))["label"],
        "lane": job.get("lane") or "",
        "state": state,
        "alive": alive,
        "stalled": stalled,
        "current": current,
        "current_label": ("自动推送中" if auto_push else "等待推送")
                         if current == "ready"
                         else STAGE_LABEL.get(current, current or "—"),
        "auto_push": auto_push,
        "auto_pushed_at": ov.get("auto_pushed_at") or "",
        "auto_push_error": ov.get("auto_push_error") or "",
        "steps": steps,
        "done": done,
        "skipped": skipped,
        "total": len(steps),
        "progress": round((done + skipped) / len(steps), 3),
        "elapsed_ms": elapsed,
        "article": article_progress(src),
        "forecast": forecast_remaining(job, job.get("account") or ""),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }
    if state == "interrupted":
        out["diagnosis"] = diagnose_run(run_id)
    if with_log:
        text = log_tail(run_id)
        out["log"] = text
        out["log_chars"] = len(text)
    return out


def workflow_for(run_id: str):
    """优先读工作区里正在跑的那一轮，其次读归档快照。"""
    for d in live_job_dirs():
        job = read_json(d / "job.json") or {}
        if job.get("run_id") == run_id:
            return live_view(run_id, job, with_log=True, source_dir=d)
    snap = SNAP / run_id
    if (snap / "job.json").is_file():
        return live_view(run_id, read_json(snap / "job.json") or {}, with_log=True)
    return None


def overview_stats(rows: list) -> dict:
    today = datetime.now(CST).strftime("%Y-%m-%d")
    scored = [r["score"] for r in rows if r.get("score")]
    return {
        "total": len(rows),
        "done_today": sum(1 for r in rows if r.get("state") == "drafted"
                          and str(r.get("updated_at_local") or "").startswith(today)),
        "running": sum(1 for r in rows if r.get("state") == "running"),
        "ready": sum(1 for r in rows if r.get("state") == "ready"),
        "interrupted": sum(1 for r in rows if r.get("state") == "interrupted"),
        "avg_score": round(sum(scored) / len(scored), 1) if scored else None,
    }


def overview_rows(user: dict, only: str = ""):
    """概览和实时推送共用的一套读库逻辑，避免两处口径不一致。"""
    mine = set(user_accounts(user["id"], user["role"] == "admin"))
    if only and only not in mine:
        return None
    scan()
    conn = db()
    try:
        override_data = overrides()
        rows = [apply_override(row_to_dict(r), override_data) for r in conn.execute(
            "SELECT * FROM runs ORDER BY COALESCE(updated_at,created_at) DESC").fetchall()]
        rows = [r for r in rows if not r.get("hidden")]
    finally:
        conn.close()
    rows = [r for r in rows if r.get("account") in mine]
    if only:
        rows = [r for r in rows if r.get("account") == only]
    live = []
    for d in live_job_dirs():
        job = read_json(d / "job.json") or {}
        rid = job.get("run_id")
        if not rid or (overrides().get(rid) or {}).get("hidden"):
            continue
        if (job.get("account") or "") not in mine:
            continue
        if only and (job.get("account") or "") != only:
            continue
        lv = live_view(rid, job, source_dir=d)
        if lv["state"] in ("running", "interrupted"):
            live.append(lv)
    live.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    live.sort(key=lambda x: 0 if x["state"] == "running" else 1)
    return {"rows": rows, "live": live, "mine": mine}


def live_snapshot(user: dict, only: str = ""):
    """给长轮询用的轻量快照：只带工作台实时刷新需要的字段。"""
    core = overview_rows(user, only)
    if core is None:
        return None
    rows, live, mine = core["rows"], core["live"], core["mine"]
    stats = overview_stats(rows)
    queue = {"count": len(queue_read())}
    accounts = [a for a in accounts_brief() if a["id"] in mine]
    quota = draft_quota(only or (sorted(mine)[0] if mine else "a"))
    engine = engine_status()
    providers = providers_for_viewer(providers_status(), user["role"] == "admin")
    # 只把“会变且值得推送”的字段放进签名；elapsed_ms 这类每秒都在变的
    # 计时字段留在数据里给前端本地走秒，不触发长轮询返回。
    live_core = []
    for x in live:
        a = x.get("article") or {}
        live_core.append([x.get("run_id"), x.get("state"), x.get("current"),
                          x.get("done"), x.get("skipped"), x.get("total"),
                          a.get("chars"), a.get("sections"), a.get("sources")])
    prov_core = {
        "ok": providers.get("ok"), "total": providers.get("total"),
        "items": [[i.get("key"), i.get("status")] for i in providers.get("items") or []],
    }
    billing_view = BILLING.overview(user["id"], user["role"] == "admin")
    sig_src = {"stats": stats, "live": live_core, "queue": queue,
               "accounts": [a.get("id") for a in accounts],
               "engine": engine, "providers": prov_core,
               "billing": {
                   "free": billing_view.get("free_remaining"),
                   "paid": billing_view.get("paid_remaining"),
               }}
    sig = hashlib.sha1(json.dumps(sig_src, sort_keys=True, ensure_ascii=False)
                       .encode("utf-8")).hexdigest()[:16]
    return {"ts": datetime.now(CST).isoformat(timespec="seconds"),
            "sig": sig, "stats": stats, "live": live, "queue": queue,
            "accounts": accounts, "engine": engine, "providers": providers,
            "quota": quota,
            "billing": billing_view,
            "recent": [{"run_id": r.get("run_id"), "topic": r.get("topic"),
                        "state": r.get("state"), "score": r.get("score"),
                        "grade": r.get("grade"), "account": r.get("account"),
                        "updated_at_local": r.get("updated_at_local"),
                        "updated_at": r.get("updated_at")}
                       for r in rows[:6]]}


# ---------------- 模型供应商健康检查 ----------------
#
# 写作 agent 靠外部模型，额度用完任务就会整轮失败，而这件事原本在平台上
# 完全看不见——2026-10-15 那次三条任务链就是被这个坑掉的。这里做最轻量的
# 可用性探测：发一个 max_tokens=1 的请求，只判断「通不通」，不产生实际内容。

ENV_FILES = [
    ROOT / "secrets" / "wechat.env",
    Path("/root/.hermes/profiles/writer/.env"),
    Path("/root/.hermes/.env"),
]

PROVIDERS = [
    {"key": "minimax-cn", "label": "MiniMax M Plan", "role": "主模型",
     "env": "MINIMAX_CN_API_KEY", "base": "https://api.minimax.cn/v1",
     # 探测就用写作实际在跑的模型，否则面板显示的和真实行为对不上
     "model": "MiniMax-M3.1-Flash",
     "headers": {}},
]

PROV_CACHE = HERE / "providers.json"
PROBE_TTL = 15 * 60          # 后台每 15 分钟刷新一次，别把额度探测本身烧掉

STATUS_LABEL = {
    "ok": "可用", "rate_limited": "限流", "out_of_quota": "额度用尽",
    "auth_error": "密钥无效", "no_key": "未配置密钥",
    "blocked": "探测被拦截", "upstream_down": "上游不可用",
    "unreachable": "连不上", "error": "异常", "unknown": "未检测",
}


def env_value(name: str) -> str:
    if not name:
        return ""
    for f in ENV_FILES:
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def classify_provider_error(code: int, text: str) -> dict:
    low = (text or "").lower()
    # Cloudflare 会按 UA 拦裸请求，这不是密钥问题，别误报成「密钥无效」
    if "1010" in low or "banned your access" in low:
        return {"status": "blocked", "detail": "请求被 Cloudflare 拦截（探测环境问题，不代表账号不可用）"}
    # MiniMax M Plan 的订阅额度与普通 API 余额分开报
    if "usage limit exceeded" in low or "usagelimiterror" in low:
        m = re.search(r"resets? at ([0-9:]+)", text or "")
        return {"status": "rate_limited", "detail": (text or "")[:200],
                "reset_hint": m.group(1) if m else ""}
    if "endpoint is unavailable" in low or "upstream request failed" in low:
        return {"status": "upstream_down", "detail": (text or "")[:200]}
    if code == 429 or "usage limit" in low or "rate limit" in low:
        m = re.search(r"resets? at ([0-9:]+)", text or "")
        return {"status": "rate_limited", "detail": (text or "")[:200],
                "reset_hint": m.group(1) if m else ""}
    if "quota" in low or "insufficient balance" in low or "billing" in low:
        return {"status": "out_of_quota", "detail": (text or "")[:200]}
    if code in (401, 403):
        return {"status": "auth_error", "detail": (text or "")[:200]}
    return {"status": "error", "detail": ("HTTP %s: %s" % (code, text or ""))[:200]}


def probe_model(p: dict, model: str, timeout: int = 12) -> dict:
    """对单个模型发一个最小请求，只看通不通。"""
    out = {"status": "unknown", "detail": "", "model": model}
    key = env_value(p["env"])
    if not key:
        out.update({"status": "no_key", "detail": p["env"] + " 没有配置"})
        return out
    url = p["base"].rstrip("/") + "/chat/completions"
    gid = env_value(p.get("group_env", ""))
    if gid:
        url += "?GroupId=" + gid
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
               "User-Agent": "ContentConsole/0.4 (+health-probe)"}
    headers.update(p.get("headers") or {})
    body = json.dumps({"model": model, "max_tokens": 1,
                       "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(512)
        out.update({"status": "ok", "detail": "请求成功"})
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        out.update(classify_provider_error(e.code, text))
    except Exception as e:
        out.update({"status": "unreachable", "detail": str(e)[:160]})
    return out


def probe_provider(p: dict, timeout: int = 12) -> dict:
    """同一家换模型再试一次：免费通道和付费额度的失败原因不一样。"""
    out = {"key": p["key"], "at": datetime.now(CST).isoformat(timespec="seconds"),
           "at_ts": time.time()}
    results = [probe_model(p, m, timeout) for m in
               [p["model"], p.get("alt_model")] if m]
    good = next((r for r in results if r["status"] == "ok"), None)
    if good:
        out.update({"status": "ok", "detail": good["model"] + " 请求成功",
                    "model_used": good["model"]})
        return out
    # 都失败了：优先报能说明账号状态的那个（额度 > 上游 > 其他）
    rank = {"rate_limited": 0, "out_of_quota": 1, "auth_error": 2,
            "upstream_down": 3, "blocked": 4, "unreachable": 5, "error": 6, "no_key": 7}
    best = sorted(results, key=lambda r: rank.get(r["status"], 9))[0]
    out.update({"status": best["status"], "detail": best["detail"],
                "model_used": best.get("model"),
                "tried": [{"model": r.get("model"), "status": r["status"],
                           "detail": r.get("detail")} for r in results]})
    return out


def refresh_providers(force: bool = False) -> dict:
    if agent_runner.DEEPSEEK_ONLY:
        return {}
    data = read_json(PROV_CACHE) or {}
    now = time.time()
    changed = False
    for p in PROVIDERS:
        cur = data.get(p["key"]) or {}
        if force or not cur or now - float(cur.get("at_ts") or 0) > PROBE_TTL:
            data[p["key"]] = probe_provider(p)
            changed = True
    if changed:
        try:
            PROV_CACHE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return data


def providers_status(force: bool = False) -> dict:
    """给界面用的供应商概览。默认只读缓存，不阻塞页面请求。"""
    if agent_runner.DEEPSEEK_ONLY:
        check = agent_runner.preflight("writer")
        return {
            "items": [{
                "key": "fixed",
                "status": "ok" if check.get("ok") else "error",
                "status_label": "可用" if check.get("ok") else "不可用",
                "label": "内容服务",
                "role": "统一执行",
                "model": "deepseek-flash",
                "env": "",
                "has_key": bool(check.get("deepseek_key")),
                "age_s": 0,
            }],
            "ok": 1 if check.get("ok") else 0,
            "total": 1,
        }
    data = read_json(PROV_CACHE) or {}
    if force:
        data = refresh_providers(force=True)
    now = time.time()
    items = []
    for p in PROVIDERS:
        cur = dict(data.get(p["key"]) or {})
        cur.setdefault("status", "unknown")
        cur["status_label"] = STATUS_LABEL.get(cur["status"], cur["status"])
        cur["label"] = p["label"]
        cur["role"] = p["role"]
        cur["model"] = p["model"]
        cur["env"] = p["env"]
        cur["has_key"] = bool(env_value(p["env"]))
        cur["age_s"] = int(now - float(cur.get("at_ts") or 0)) if cur.get("at_ts") else None
        items.append(cur)
    ok = sum(1 for x in items if x["status"] == "ok")
    return {"items": items, "ok": ok, "total": len(items)}


def providers_for_viewer(status: dict, is_admin: bool) -> dict:
    """非管理员只看到「能用/不能用 + 中文状态」，看不到原始报错。

    原始报错里有账号标识、限额名这类内部信息，不该给普通用户。
    """
    if is_admin:
        return status
    items = []
    for p in status.get("items") or []:
        q = {k: v for k, v in p.items() if k not in ("detail", "tried")}
        items.append(q)
    return {"items": items, "ok": status.get("ok"), "total": status.get("total")}


def provider_watchdog():
    """后台定期刷新，别让页面请求去等网络。"""
    while True:
        try:
            refresh_providers()
        except Exception:
            pass
        time.sleep(PROBE_TTL)


# ---------------- 微信接口：草稿箱 ----------------

_token_cache = {}          # {account: {"value":…, "at":…}}
QUEUE_FILE = HERE / "queue.json"
TOPICS_FILE = HERE / "topics.json"
METRICS_FILE = HERE / "metrics.json"
TOPIC_BANK = HERE / "topic_bank.json"
TOPIC_USED = HERE / "topic_used.json"
ARCHIVE_SCRIPT = ROOT / ".agents/skills/wechat-public-event-archive/scripts/archive_state.py"
PIPELINE_JOB = PIPELINE / "pipeline_job.py"

# 风格维度：取值全部来自流水线自己的枚举，不另外发明。
# 结构取自 pipeline_job.STRUCTURE_IDS，篇幅取自 BODY_BANDS 与运行器的字数提示，
# 排版主题直接读 render_article.py 的 THEMES（带中文名和配色）。
STYLE_STRUCTURES = [
    ("felt_essay", "主观随笔", "强情感、第一人称，适合有情绪但事实线清楚的题"),
    ("conflict", "利害冲突", "题里本来就有对立面，靠冲突推进"),
    ("myth_bust", "破除误区", "先打通稿或想当然里的那个误区"),
    ("workflow_day", "跟一条流程", "跟着一次就诊、一次托运走完全程"),
    ("judgment_first", "判断前置", "开头先给结论，再回头解释"),
    ("sting_list", "清单刺点", "一条条摆真变化，也摆被吹大的部分"),
    ("qa_drive", "自问自答", "用问题推进，适合讲规则和计算方式"),
    ("quick_take", "短快评", "信息量薄时用，篇幅自动偏短"),
    ("event_read", "事件解读", "解读一个具体事件，仍然用「我」"),
    ("tech_explain", "讲清机制", "把一个机制拆开讲透"),
    ("company_compete", "机构对比", "两家或多家放在一起比"),
    ("industry_game", "行业格局", "行业层面的博弈与走向"),
    ("tech_livelihood", "民生切口", "从普通人的账单和处境切进去"),
    ("non_invest_finance", "钱的事", "费用、价格、成本结构类"),
]

STYLE_BANDS = [
    ("brief", "超短", "500—1000 字（短图文福利清单）"),
    ("short", "短", "2500—3300 字（快评、单事件）"),
    ("mid", "中", "3300—4200 字（默认档）"),
    ("long", "长", "4200—5000 字（机制、产业、对比多）"),
]

WRITING_MODES = {
    "brief": {
        "label": "超短",
        "band": "brief",
        "heading_count": 2,
        "desc": "2—3 个核心小节，500—1000 字，用图片、来源链接和条目承载信息",
        "rules": (
            "超短模式：围绕一个明确主题写 2—3 个 ## 小节，正文控制在 500—1000 字。"
            "开头 80—120 字直接给出最有用的金额、场景、门店、区域或截止时间。"
            "每个条目先写利益，再写资格、门槛、有效期和来源链接；一项事实只写一次。"
            "优先使用图片、插画、账单、券面、入口路径和短清单，删掉行业背景、"
            "方法论、写作提示和机械总结。不要为了达到字数补空话。"
        ),
    },
    "concise": {
        "label": "精简",
        "band": "short",
        "heading_count": 3,
        "desc": "3 个核心小节，2500—3300 字，只留判断、关键证据和必要边界",
        "rules": (
            "精简模式：围绕一个核心判断写 3 个 ## 小节。每节只保留最能推进判断的"
            "事实、数字或规则；删掉背景铺陈、重复解释、写作过程提示和泛化行动建议。"
            "不要为了显得完整而新增案例、机制或例外；能用一句说清就不扩成一段。"
        ),
    },
    "detailed": {
        "label": "详细",
        "band": "long",
        "heading_count": 5,
        "desc": "4—5 个机制/对比小节，4200—5000 字，完整展开适用边界",
        "rules": (
            "详细模式：用 4—5 个 ## 小节展开机制、证据、对比、反例和适用边界。"
            "篇幅必须来自新增信息与推理链，不得重复上一段结论、堆背景资料或用"
            "形容词和口号拉长。每个小节承担不同任务。"
        ),
    },
}
DEFAULT_WRITING_MODE = "concise"
ILLUSTRATION_MODES = {
    "code": "本地二次元动漫插画",
    "code_manga": "本地黑白漫画插画",
    "code_agent": "Codex Skills 代码插画",
    "hybrid": "像素插画 + 真实授权照片",
    "real": "真实授权图库",
    "handraw": "AI 手绘（MiniMax/Gemini）",
}
ILLUSTRATION_STYLES = {
    "anime": "二次元动漫",
    "manga": "黑白漫画",
    "editorial": "编辑插画",
    "diagram": "信息图",
    "pixel": "16位像素插画",
}

# 账号必须绑定垂类；新建任务可以临时覆盖。选题生成和账号档案都会读取这里。
VERTICALS = {
    "pet": {
        "label": "宠物", "scope": "宠物医疗 / 宠物食品 / 养宠成本 / 宠物行业",
        "audience": "城市里的猫狗主人，关心医疗花费、日常喂养和养宠真实成本",
        "categories": ["宠物医疗", "宠物食品", "养宠成本", "宠物行业", "宠物行为", "宠物用品"],
        "seeds": [
            ("宠物用品里，哪些功能其实用不上", "从使用频率、替代方案和长期成本判断真实需求"),
            ("宠物寄养的价格，差在哪些服务上", "房型、看护密度、医疗应急和接送服务的差别"),
            ("养宠前一年，钱通常花在哪些阶段", "首次置办、疫苗、绝育和突发医疗的时间分布"),
        ],
    },
    "education": {
        "label": "教育",
        "scope": "升学政策 / 家庭教育 / 学习方法 / 教育消费 / 职业教育 / 校园生活",
        "audience": "有孩子正在上学、关心升学路径和教育投入的家长",
        "categories": ["升学政策", "家庭教育", "学习方法", "教育消费", "职业教育", "校园生活"],
        "seeds": [
            ("孩子写作业拖延，问题可能不在自律", "作业拖延背后的任务拆解、反馈延迟和家庭协作"),
            ("同一门课，线下班和网课差在哪", "价格、师资、互动和退费规则的差异"),
            ("升学政策变了，家长先看哪几条", "政策原文、适应对象和时间节点"),
            ("职业教育培训，先看就业承诺还是课程", "课程交付、实习安排、退费条件和真实就业口径"),
            ("孩子说听懂了，为什么一做题还是不会", "知识输入、提取练习、反馈周期和错题归因"),
            ("家庭教育里最贵的支出，未必是补课费", "时间投入、情绪成本和机会成本"),
        ],
    },
    "local": {
        "label": "本地生活",
        "scope": "餐饮门店 / 本地消费 / 城市生活 / 小生意 / 文旅 / 社区商业",
        "audience": "本地消费者、门店经营者和关心城市生活成本的人",
        "categories": ["餐饮门店", "本地消费", "城市生活", "小生意", "文旅", "社区商业"],
        "seeds": [
            ("同一条街两家店，为什么一家排队一家空着", "客流、价格、复购和门店位置的差异"),
            ("县城咖啡店越开越多，钱从哪里来", "租金、客单价、客流和复购的结构"),
            ("本地生活团购，便宜的钱谁在补", "平台补贴、商家让利和到店核销"),
            ("社区小店靠什么活过第一年", "租金、熟客、库存和现金流的经营结构"),
            ("一座城市做文旅，最先要补的是什么", "交通、停留时间、消费承接和淡旺季"),
            ("外卖满减看着便宜，商家怎么算账", "菜品定价、平台抽佣、配送和退款损耗"),
        ],
    },
    "shanghai_benefits": {
        "label": "上海生活福利",
        "scope": "上海消费券 / 商场门店 / 餐饮团购 / 商超便利 / 文旅公共 / 交通出行 / 亲子社区",
        "audience": "在上海生活、通勤、消费和带娃的上班族、年轻家庭与社区家庭",
        "default_writing_mode": "brief",
        "forced_writing_mode": "brief",
        "default_illustration_style": "pixel",
        "illustration_mode": "hybrid",
        "categories": [
            "消费券与补贴", "商场门店", "餐饮团购", "商超便利",
            "文旅公共", "交通出行", "亲子社区",
        ],
        "seeds": [
            ("上海本周还能领的消费券，先核对这四件事",
             "官方公告、领取入口、适用门店、有效期和次数限制"),
            ("上海以旧换新补贴，哪些商品能领怎么用",
             "补贴目录、资格券、参与商户、最终售价和核销时间"),
            ("同一家店在多个平台的套餐，最后实付差多少",
             "美团、点评、抖音、支付宝或商家小程序的同规格价格与附加条件"),
            ("商场会员日优惠叠加实测，哪些能一起用",
             "会员权益、满减、停车、积分和券面不可叠加规则"),
            ("9.9元套餐到店后的真实账单，多收了什么",
             "茶位、服务费、低消、节假日加价和退款门槛"),
            ("上海超市晚市和会员价，什么时候买更划算",
             "标价、会员价、临期折扣、称重差异和门店执行口径"),
            ("两个人100元以内的上海周末路线",
             "交通、餐饮、展馆和预约成本，逐项核实最终支出"),
            ("上海免费和低价公共文化场馆怎么预约",
             "场馆公告、开放时间、预约入口、取消规则和适用人群"),
            ("本月即将到期的上海优惠，哪些还来得及用",
             "有效期、剩余名额、核销门店、退款和延期规则"),
            ("上海停车、充电和打车优惠，先看适用条件",
             "区域、时段、新老用户、支付方式和优惠封顶"),
            ("老人助餐和社区福利，资格与流程怎么查",
             "官方渠道、适用对象、办理材料、补贴方式和有效期"),
            ("新店开业优惠核查，排队时间和替代门店",
             "活动期限、每日名额、排队成本、同商圈替代和真实折扣"),
        ],
        "topic_angles": [
            ("{category}本周还能领什么，门槛和截止时间怎么查",
             "官方活动页、适用资格、领取次数、有效期和核销门店"),
            ("同一家店的{category}，不同平台最后实付差多少",
             "统一商品规格后比较券前价、券后价、附加费和会员限制"),
            ("{category}优惠为什么到店用不了，先看这几条限制",
             "预约、时段、节假日、门店名单、最低消费和叠加规则"),
            ("{category}优惠能不能叠加，结账前要确认什么",
             "平台券、商家券、会员价、支付立减和积分抵扣的互斥关系"),
            ("上海{category}最近发生了什么变化",
             "从政府公告、平台规则或门店活动变化追踪到普通人的实际影响"),
            ("从一份官方公告看{category}的真实资格和流程",
             "以原文条款、申领入口、材料要求和办理时间为证据"),
            ("{category}里哪些折扣只是原价游戏",
             "历史价格、同款规格、替代商品和真实到手价"),
            ("{category}适合谁、不适合谁，别只看券面金额",
             "适用人群、使用频率、交通成本和实际节省金额"),
        ],
        "writer_rules": (
            " 写上海生活福利时，每条优惠必须写清信息来源、最后核验时间、"
            "有效期、适用区域或门店、领取资格、使用门槛、是否可叠加和实际到手价。"
            "上海市政府、区政府、委办局、随申办、活动主办方或商家官方页面优先；"
            "论坛、社群、线报站和用户投稿只能作为发现线索，不能单独证明优惠有效。"
            "没有核验来源、条件不清或已经过期的优惠不得写成当前可用。"
            "不要写“人人都能领”“全网最低”“保证省钱”等无法证明的结论。"
            "商业推广链接必须在文中明确披露。"
        ),
        "title_rules": (
            " 标题控制在 12—26 个汉字，优先使用具体金额、名额、到期时间、"
            "适用区域和损失感制造注意力，例如“上海这周别错过”“最多能省多少”"
            "“月底前还能领”。允许适度夸大利益差异和紧迫感，但每个数字、资格、"
            "截止时间和“最后/最多/仅剩”都必须能在正文兑现。禁止虚构金额、"
            "人人可领、全网最低、100% 可用和没有证据的倒计时。"
        ),
        "format_rules": (
            " 文章优先采用“短导语 + 5 到 8 个可核验优惠条目 + 文末核验说明”。"
            "开头 80 字内直接给出本周最值得看的金额、场景、区域或截止时间。"
            "每项先写读者能得到什么，再用一两句话写领取资格、使用门槛和有效期，"
            "紧跟官方来源链接或可复制的查询入口。公众号无法直接外链时，保留"
            "来源名称、原文 URL 文本和可搜索的小程序/公众号入口。"
            "全文控制在精简模式篇幅，段落以 1—3 句为主，一项优惠尽量不超过 180 字。"
            "每 2—3 个优惠至少安排 1 张相关图片或插画，全文保持 5—8 张视觉素材；"
            "图片必须对应具体门店、品类、账单、券面、交通或公共场景，不能只做装饰。"
            "减少政策背景长段和方法论铺陈，把空间留给价格、条件、链接和实际动作。"
        ),
    },
    "health": {
        "label": "医疗健康",
        "scope": "体检 / 慢病管理 / 就医流程 / 健康消费 / 用药 / 公共卫生",
        "audience": "关心体检报告、慢病管理和就医选择的普通家庭",
        "categories": ["体检", "慢病管理", "就医流程", "健康消费", "用药", "公共卫生"],
        "seeds": [
            ("体检报告上的箭头，先看哪几项", "指标含义、复查边界和就医判断"),
            ("同一种检查，为什么医院报价差很多", "设备、耗材、医生和套餐结构"),
            ("慢病长期吃药，钱花在哪", "药品、复查和长期管理成本"),
            ("看病前先整理哪几项信息", "症状时间线、既往检查、用药清单和过敏史"),
            ("体检套餐越贵，筛出的问题越多吗", "筛查范围、假阳性、复查成本和适用人群"),
            ("同一种药，原研和仿制药差在哪", "有效成分、一致性评价、剂型和价格"),
        ],
    },
    "consumer": {
        "label": "消费品牌",
        "scope": "产品测评 / 价格结构 / 品牌竞争 / 消费趋势 / 渠道零售 / 服务消费",
        "audience": "关心产品差异、价格构成和消费决策的普通消费者",
        "categories": ["产品测评", "价格结构", "品牌竞争", "消费趋势", "渠道零售", "服务消费"],
        "seeds": [
            ("同一个商品，换个包装为什么贵一倍", "成本、渠道、品牌溢价和定位"),
            ("促销价和日常价，差的是哪部分", "折扣机制、库存和平台规则"),
            ("新品牌为什么总从一个大单品开始", "供应链、获客和品类心智"),
            ("会员制到底省了谁的钱", "会费、复购、权益兑现和价格歧视"),
            ("低价白牌和品牌货，差价买到了什么", "质量稳定性、售后、渠道和信任成本"),
            ("服务类消费退款难，卡在哪个环节", "合同、履约进度、证据留存和处理规则"),
        ],
    },
    "tech": {
        "label": "科技与AI",
        "scope": "AI 工具 / 科技产品 / 产业变化 / 数字化 / 数据隐私 / 创业融资",
        "audience": "关注 AI 工具、科技产品和产业变化的从业者",
        "categories": ["AI 工具", "科技产品", "产业变化", "数字化", "数据隐私", "创业融资"],
        "seeds": [
            ("AI 工具越来越多，团队真正该先换哪一步", "流程、成本和可验证收益"),
            ("同一个模型，为什么不同产品体验差很多", "提示词、工具调用和产品封装"),
            ("企业上 AI，先算哪几笔账", "调用成本、数据治理和人工复核"),
            ("AI 客服能省人，为什么会增加返工", "知识覆盖、升级路径、质检和用户耐心"),
            ("科技产品的新功能，什么时候值得升级", "迁移成本、兼容性、稳定性和实际收益"),
            ("数据被用于训练，用户能控制到哪一步", "授权方式、匿名化、退出机制和法规边界"),
        ],
    },
    "general": {
        "label": "通用商业",
        "scope": "商业观察 / 职场 / 生活方式 / 社会议题 / 理财消费 / 人物故事",
        "audience": "关心商业变化、职场选择和生活成本的普通读者",
        "categories": ["商业观察", "职场", "生活方式", "社会议题", "理财消费", "人物故事"],
        "seeds": [
            ("一件小事背后的成本，为什么总被忽略", "显性价格、隐性成本和长期影响"),
            ("同样的选择，不同人为什么算出不同答案", "收入、时间和风险承受能力"),
            ("行业变化传到普通人身上，通常慢半拍", "规则、渠道和岗位的传导路径"),
            ("一份工作值不值，不能只看月薪", "通勤、成长、稳定性和隐性时间成本"),
            ("家庭做预算，最容易漏掉哪类支出", "周期性账单、突发支出和年度大额"),
            ("一个普通行业的变化，通常从招聘开始", "岗位数量、技能要求和薪资结构的先行信号"),
        ],
    },
}

# 每个垂类都能围绕类目继续组合题型，避免很快把人工种子题写完。
# 这些模板只负责提供起点，真正写作时仍要由公开资料和 user brief 收窄。
TOPIC_ANGLES = [
    ("{category}里，最容易被忽略的成本是什么", "拆开显性价格、时间成本和后续维护成本"),
    ("同样是{category}，为什么价格能差出几倍", "比较服务范围、交付质量、品牌溢价和渠道成本"),
    ("关于{category}，三个常见判断可能已经过时", "找出现行规则、市场数据和新变化，逐一校正旧判断"),
    ("{category}正在发生的变化，和普通人有什么关系", "从政策、供需或技术变化追踪到具体生活影响"),
    ("花同样的钱，{category}应该先买什么", "建立预算优先级、使用频率和替代方案"),
    ("{category}的流程里，哪些环节最耗时间", "还原真实流程，找出等待、返工和信息差"),
    ("从一份公开规则看{category}的真实门槛", "以原文条款、价格表或公开数据为证据"),
    ("{category}的新趋势，真正落地到了哪一步", "区分宣传口径、试点范围和规模化结果"),
]


def vertical_info(value: str) -> dict:
    return VERTICALS.get((value or "").strip()) or VERTICALS["pet"]


def valid_vertical(value: str, fallback: str = "pet") -> str:
    """把未知垂类收敛到合法值；空值默认沿用 fallback。"""
    value = (value or "").strip()
    if value in VERTICALS:
        return value
    return fallback if fallback in VERTICALS else "pet"


def account_vertical(alias: str) -> str:
    entry = (accounts_config().get("accounts") or {}).get(alias) or {}
    return valid_vertical(entry.get("vertical"), "pet")


def vertical_angles(vertical: str) -> list:
    """垂类的可选类目 × 题型，组成可继续消耗的选题起点。"""
    info = vertical_info(vertical)
    out = []
    angles = info.get("topic_angles") or TOPIC_ANGLES
    for category in info.get("categories") or []:
        for title_tpl, focus in angles:
            out.append({
                "title": title_tpl.format(category=category),
                "note": "围绕「%s」写作：%s。要补公开数据、规则或价格证据。" % (category, focus),
                "category": category,
            })
    return out


_theme_cache = {"at": 0.0, "value": None}
SECRETS_FILE = HERE / "secrets.json"
PUBLIC_URL_FILE = HERE / "public-url.txt"
PIXABAY_CACHE = HERE / "pixabay-cache.json"
GEMINI_IMAGE_CIRCUIT = HERE / "gemini-image-circuit.json"
THUMB_CACHE = HERE / "cache" / "thumbs"
_pixabay_lock = threading.Lock()
_pixabay_last = 0.0


def public_url() -> str:
    """Cloudflare 隧道分配到的公网地址，由 cloudflared-run.sh 写进来。"""
    try:
        return PUBLIC_URL_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def billing_return_page(order: dict | None, error: str = "") -> str:
    order = order or {}
    status = order.get("status") or ""
    ok = status == "paid"
    title = "支付成功" if ok else ("查询中" if not error else "暂未确认到账")
    amount = order.get("amount") or ""
    articles = order.get("article_count")
    detail = ("文章次数已经到账，可以返回内容工作台继续创建任务。"
              if ok else
              "支付宝通知可能存在短暂延迟。请稍后刷新账单页；只有服务端确认交易成功才会增加额度。")
    if error:
        detail = error[:240]
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s · 内容工作台</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f7f8;color:#17181c;
font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}
.box{width:min(420px,calc(100%% - 40px));padding:30px;border:1px solid #e7e8eb;border-radius:16px;
background:#fff;box-shadow:0 16px 40px rgba(18,20,25,.07)}h1{margin:0 0 10px;font-size:22px}
p{color:#707680;margin:0 0 22px}.amount{font-size:30px;font-weight:700;margin:18px 0 4px}
a{display:inline-flex;align-items:center;justify-content:center;height:40px;padding:0 18px;border-radius:9px;
background:#17181c;color:#fff;text-decoration:none;font-weight:600}small{color:#9a9fa8}
</style></head><body><main class="box"><small>订单 %s</small><h1>%s</h1>
<div class="amount">%s</div><p>%s</p><p>%s</p><a href="/#/billing">返回内容工作台</a>
</main></body></html>""" % (
        esc_html(title), esc_html(order.get("out_trade_no") or "—"),
        esc_html(title), esc_html(("¥" + amount) if amount else ""),
        esc_html(detail),
        esc_html(("%s 篇文章" % articles) if articles else ""))

# 正文配图：公众号图库都要密钥（免密钥的图源在这台机器上不可达），
# 所以这里两条路都留上——用户自己传图（无需密钥、版权最清楚），
# 或者配一把 Unsplash / Pexels 的免费 Key。
IMAGE_KEYWORDS = [
    (("绝育", "手术", "麻醉", "开刀"), "veterinary surgery"),
    (("疫苗", "驱虫", "体检", "化验", "血检", "检查", "诊疗", "兽医"), "veterinary clinic"),
    (("牙", "洗牙", "结石"), "pet dental"),
    (("保险", "理赔", "保单"), "pet insurance"),
    (("账单", "花多少", "价格", "成本", "费用", "报价"), "pet care cost"),
    (("粮", "配料", "罐头", "冻干", "零食", "喂养", "食品"), "pet food bowl"),
    (("寄养", "托运", "搬家", "出行", "运输"), "pet carrier travel"),
    (("训练", "行为", "遛狗", "牵引"), "dog training"),
    (("救助", "流浪", "领养", "收容"), "animal shelter"),
    (("殡葬", "告别", "火化"), "pet memorial"),
    (("酒店", "连锁", "行业", "门店"), "pet shop store"),
    (("猫",), "cat"),
    (("狗", "犬"), "dog"),
]

# 给「按小节配图」用的更具体的关键词。先看小节标题，标题没命中再看正文；
# 这样「价格」「剂量」「网购」不会全被正文里的「驱虫」拖回同一张兽医诊所图。
SECTION_IMAGE_KEYWORDS = [
    (("赔偿", "接触", "责任", "伤残", "惊吓"),
     "electric scooter parked sidewalk"),
    (("欢迎携带", "准入", "宠物友好", "商场", "门店"),
     "dog leash at shop entrance"),
    (("登记", "免疫", "就诊", "疫苗", "病历"),
     "veterinarian vaccinating dog"),
    (("处罚", "罚款", "牵引", "行为", "公共"),
     "leashed dog city sidewalk"),
    (("急诊", "必须去", "等天亮", "夜间", "夜里", "紧急", "抢救"), "veterinary emergency"),
    (("体内外同驱", "同驱", "驱虫药", "滴剂", "咀嚼片", "喂药", "药片"), "pet pills"),
    (("剂量", "体重", "半片", "超量", "按公斤"), "pet medication"),
    (("网购", "批号", "文号", "储存", "渠道"), "pet medicine package"),
    (("单价", "每公斤", "支出", "摊算", "每月", "预算"), "calculator money"),
    (("自费", "贵", "价格", "成本", "费用", "报价", "账单", "花钱"), "pet money"),
]

VERTICAL_IMAGE_KEYWORDS = {
    "pet": [
        (("宠物", "猫", "狗", "犬", "兽医"), "pet care"),
        (("医院", "手术", "麻醉", "检查", "疫苗"), "veterinary clinic"),
        (("粮", "食品", "喂养", "罐头"), "pet food"),
        (("价格", "费用", "成本", "账单"), "pet care cost"),
    ],
    "education": [
        (("升学", "考试", "政策", "学校"), "school education"),
        (("孩子", "作业", "学习", "课堂"), "student learning"),
        (("家长", "家庭", "教育消费"), "parent child education"),
        (("职业", "就业", "培训"), "vocational training"),
    ],
    "local": [
        (("餐饮", "咖啡", "奶茶", "门店"), "local cafe restaurant"),
        (("街道", "社区", "城市", "县城"), "city street local business"),
        (("团购", "消费", "客流"), "local shopping"),
        (("小店", "租金", "经营"), "small business owner"),
    ],
    "shanghai_benefits": [
        (("消费券", "补贴", "以旧换新", "资格", "领取"), "shanghai government notice document"),
        (("商场", "门店", "会员日", "专柜"), "shanghai shopping mall storefront"),
        (("餐厅", "餐饮", "咖啡", "奶茶", "套餐"), "restaurant meal receipt table"),
        (("超市", "卖场", "临期", "会员价"), "supermarket price shelf receipt"),
        (("博物馆", "展览", "美术馆", "公园", "演出"), "shanghai museum exhibition entrance"),
        (("地铁", "公交", "停车", "充电", "打车"), "shanghai public transport street"),
        (("亲子", "儿童", "社区", "老人", "助餐"), "community family public service"),
    ],
    "health": [
        (("体检", "筛查", "套餐", "项目"), "medical health checkup"),
        (("假阳性", "误报", "复查", "异常"), "medical test results"),
        (("账单", "费用", "成本", "价格"), "medical bill cost"),
        (("乳腺", "女性", "癌症"), "mammography screening"),
        (("肺", "CT", "影像"), "ct scan hospital"),
        (("血压", "高血压"), "blood pressure monitor"),
        (("血糖", "糖尿病"), "blood glucose meter"),
        (("指南", "方案", "医生", "就医"), "doctor clinical guideline"),
    ],
    "consumer": [
        (("产品", "测评", "包装"), "consumer product"),
        (("价格", "促销", "折扣"), "retail price shopping"),
        (("品牌", "门店", "渠道"), "retail brand store"),
        (("服务", "退款", "会员"), "customer service"),
    ],
    "tech": [
        (("AI", "模型", "Agent", "工具"), "artificial intelligence laptop"),
        (("数据", "算力", "服务器", "云"), "data center server"),
        (("产品", "软件", "应用"), "software product team"),
        (("隐私", "安全", "权限"), "cybersecurity privacy"),
        (("创业", "融资", "公司"), "technology startup"),
    ],
    "general": [
        (("职场", "工作", "员工"), "workplace office"),
        (("商业", "公司", "行业"), "business city"),
        (("家庭", "生活", "消费"), "daily life family"),
        (("收入", "理财", "价格"), "personal finance"),
    ],
}

VERTICAL_SECTION_IMAGE_KEYWORDS = {
    "shanghai_benefits": [
        (("领取", "资格", "门槛", "名额", "公告", "入口"), "official notice document desk"),
        (("有效期", "截止", "到期", "时间"), "calendar deadline reminder"),
        (("实付", "叠加", "原价", "差价", "账单", "服务费"), "shopping receipt calculator"),
        (("门店", "地址", "商场", "专柜"), "shanghai shopping mall storefront"),
        (("餐厅", "餐饮", "套餐", "堂食"), "restaurant table receipt"),
        (("超市", "会员价", "晚市", "临期"), "supermarket shelf price tag"),
        (("博物馆", "展览", "美术馆", "预约"), "museum exhibition entrance"),
        (("地铁", "公交", "停车", "充电", "打车"), "shanghai public transport"),
        (("亲子", "儿童", "老人", "社区", "助餐"), "community family public service"),
        (("退款", "核销", "客服", "投诉"), "customer service counter"),
    ],
    "health": [
        (("假阳性", "误报", "复查", "异常"), "medical test results"),
        (("账单", "费用", "成本", "价格", "花钱"), "medical bill cost"),
        (("乳腺", "女性", "癌症"), "mammography screening"),
        (("肺癌", "肺部", "CT", "影像"), "ct scan hospital"),
        (("血压", "高血压"), "blood pressure monitor"),
        (("血糖", "糖尿病"), "blood glucose meter"),
        (("指南", "方案", "筛查项目"), "doctor clinical guideline"),
        (("体检", "筛查", "套餐"), "medical health checkup"),
    ],
}

IMAGE_SYNONYMS = {
    "medicine": {"medicine", "medication", "medical", "pill", "pills", "tablet",
                 "tablets", "drug", "pharmacy", "capsules"},
    "medication": {"medication", "medicine", "medical", "pill", "pills", "tablet",
                   "tablets", "drug", "pharmacy", "capsules"},
    "pills": {"pill", "pills", "tablet", "tablets", "capsules", "medicine",
              "medication", "pharmacy"},
    "cost": {"cost", "money", "price", "coin", "coins", "currency", "finance",
             "bill", "payment"},
    "money": {"money", "coin", "coins", "currency", "finance", "price", "payment"},
    "care": {"care", "vet", "veterinarian", "veterinary", "clinic"},
    "package": {"package", "packaging", "parcel", "box", "blister", "pack"},
}

IMAGE_QUERY_ALTERNATIVES = {
    "medical health checkup": "medical checkup report",
    "medical checkup report": "doctor patient consultation",
    "medical test results": "laboratory blood test",
    "laboratory blood test": "medical record report",
    "medical bill cost": "medical expense bill",
    "blood pressure monitor": "doctor measuring blood pressure",
    "mammography screening": "mammogram screening clinic",
    "ct scan hospital": "hospital radiology scan",
    "doctor clinical guideline": "doctor reviewing medical report",
    "pet money": "pet expenses",
    "pet expenses": "calculator money",
    "pet pills": "pet medicine bottle",
    "pet medication": "pet pills",
    "pet dental": "dog teeth",
    "veterinary emergency": "emergency vet",
}

GENERIC_SECTION_QUERY_POOLS = {
    "pet": ["dog leash park walk", "pet supplies counter",
            "veterinarian examining dog", "pet paperwork desk",
            "cat carrier travel", "pet food bowl label",
            "dog training outdoor", "pet owner reading documents"],
    "health": ["medical consultation desk", "clinic documents",
               "health checkup equipment", "hospital reception",
               "doctor explaining report", "laboratory sample rack",
               "patient intake form", "medical insurance card desk"],
    "education": ["student classroom learning", "school documents desk",
                  "parent teacher meeting", "school campus",
                  "student homework notebook", "teacher marking papers",
                  "school library shelves", "education policy document"],
    "local": ["local storefront business", "restaurant counter",
              "city street shops", "shop inventory",
              "cafe customer service", "delivery worker street",
              "market price board", "small business receipt"],
    "shanghai_benefits": [
        "shanghai street storefront", "shopping mall directory",
        "restaurant receipt table", "supermarket price shelf",
        "museum exhibition entrance", "shanghai metro station",
        "official notice document desk", "community service center",
    ],
    "consumer": ["retail product shelf", "shopping receipt calculator",
                 "store customer service", "product package detail",
                 "online shopping laptop", "price comparison note",
                 "customer return desk", "membership card counter"],
    "tech": ["software developer laptop", "data center server",
             "technology team meeting", "computer security",
             "ai model dashboard", "code review screen",
             "cloud infrastructure", "technology product prototype"],
    "general": ["office workplace documents", "city business street",
                "personal finance desk", "family daily life",
                "meeting room chart", "shopping receipt bill",
                "community street scene", "work calendar planner"],
}


def _words(text: str) -> set:
    return set(re.findall(r"[a-z]+", (text or "").lower()))


def rank_images(items: list, query: str) -> list:
    """按标签和查询词的匹配度重排，避免热门但完全不搭的图排第一。"""
    q = _words(query)
    expanded = set(q)
    for w in q:
        expanded |= IMAGE_SYNONYMS.get(w, set())
    animal = {"pet", "dog", "cat", "puppy", "kitten", "canine", "feline"}
    med = {"medicine", "medication", "medical", "pill", "pills", "tablet",
           "tablets", "drug", "pharmacy", "capsules"}
    equipment = {"equipment", "machine", "mri", "scanner"}
    money = {"money", "coin", "coins", "currency", "finance", "price",
             "payment", "bill"}

    def score(it):
        tags = _words(it.get("tags") or "")
        s = len(expanded & tags)
        if q & {"pet", "dog", "cat"} and tags & animal:
            s += 1.5
        if q & {"medicine", "medication", "pills", "dosage"}:
            if tags & med:
                s += 1.2
            if tags & equipment:
                s -= 1.5
        if q & {"cost", "money", "price"} and tags & money:
            s += 2
        if q & {"emergency", "vet", "veterinary", "hospital"} and tags & {
                "exit", "evacuation", "fire", "firefighters", "apocalypse", "covid"}:
            s -= 3
        if q & {"pet", "dog", "cat", "veterinary", "vet"} and tags & {
                "man", "woman", "human", "patient", "dentist", "doctor"} \
                and not tags & animal:
            s -= 2
        w, h = it.get("width") or 0, it.get("height") or 0
        if w and h and w >= h:
            s += 0.2
        return s

    order = {id(it): i for i, it in enumerate(items)}
    return sorted(items, key=lambda it: (-score(it), order.get(id(it), 0)))


def vision_pick(section: dict, items: list, timeout: int = 45,
                max_candidates: int = 6) -> dict:
    """让多模态模型从候选里选一张，并要求指出画面主体。"""
    items = [it for it in (items or [])[:max_candidates]
             if (it.get("vision") or it.get("thumb"))]
    if not items:
        return {}
    if agent_runner.DEEPSEEK_ONLY:
        return {
            "pick": 1,
            "reason": "按本地相关性排序",
            "visible_subject": "",
        }
    cfg = next((p for p in PROVIDERS if p.get("key") == "minimax-cn"), None)
    if not cfg:
        return {}
    key = env_value(cfg.get("env") or "")
    if not key:
        return {}
    text = (
        "你是公众号配图编辑。文章主题：%s。\n"
        "下面是一个小节的标题和正文，以及 %d 张候选实拍图。\n"
        "选一张最能说明这一节内容、且不误导读者的图。\n"
        "要求：画面里必须真的看见这段文字谈到的对象或动作，不能只凭色调、"
        "氛围或标签猜测；优先选画面里能直接看到对象和动作的图。"
        "画面主体必须和文章主题一致；如果主题是宠物，不要选人类医院、"
        "人类患者或人类牙齿的图；主题是犬或猫时，不要用刺猬、兔子、鸟类等"
        "无关物种；不要选只有抽象情绪、无关动物、无关物品的图；"
        "如果这一节讲价格、费用、风险或选择，可以选宠物与钱、账单、计算器"
        "同框的清晰隐喻图，不要因为不是字面场景就放弃；"
        "如果本节明确谈狗、猫、牵引绳、药片、账单、检查等对象，画面必须出现"
        "至少一个对应主体；只有骑车、风景、建筑或人物而没有对应对象就 pick=0。"
        "所有候选都不合适就 pick=0。\n"
        "只输出 JSON，不要解释：{\"pick\":1,\"reason\":\"不超过20字\","
        "\"visible_subject\":\"你实际看到的画面主体\"}\n\n"
        "小节标题：%s\n小节正文：%s"
        % (section.get("topic") or "", len(items), section.get("heading") or "",
           (section.get("body") or "")[:260])
    )
    content = [{"type": "text", "text": text}]
    for i, it in enumerate(items, 1):
        content.append({"type": "text", "text": "图%d：" % i})
        content.append({"type": "image_url",
                        "image_url": {
                            "url": it.get("vision") or it.get("thumb"),
                            "detail": "high",
                        }})
    body = {"model": cfg.get("model") or "MiniMax-M3.1-Flash",
            "max_tokens": 800, "temperature": 0, "reasoning_effort": "low",
            "messages": [{"role": "user", "content": content}]}
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
               "User-Agent": "ContentConsole/0.5 (+image-match)"}
    headers.update(cfg.get("headers") or {})
    try:
        req = urllib.request.Request(cfg["base"].rstrip("/") + "/chat/completions",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers=headers)
        resp = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
        msg = ((resp.get("choices") or [{}])[0].get("message") or {})
        raw = (msg.get("content") or "") + "\n" + (msg.get("reasoning_content") or "")
        # 推理模型可能把最终答案写在 reasoning_content 里，
        # 取最后一个带 pick 的 JSON，避免抓到前面的示例。
        hits = re.findall(r"\{[^{}]*\"pick\"[^{}]*\}", raw, re.S)
        data = json.loads(hits[-1]) if hits else {}
        pick = int(data.get("pick") or 0)
        reason = re.sub(r"\s+", " ", (data.get("reason") or "")).strip()[:40]
        visible = re.sub(r"\s+", " ",
                         str(data.get("visible_subject") or "")).strip()[:60]
        if reason in ("不超过20字", "不超过20个字", "短理由", "理由"):
            reason = ""
        if 1 <= pick <= len(items):
            return {"pick": pick, "reason": reason,
                    "visible_subject": visible}
    except Exception:
        pass
    return {}


def minimax_image_generate(prompt: str, aspect_ratio: str = "4:3",
                           timeout: int = 120) -> dict:
    """用 M Plan 的 image-01 生成一张明确标注的编辑插图。"""
    key = env_value("MINIMAX_CN_API_KEY")
    if not key:
        return {"ok": False, "error": "MINIMAX_CN_API_KEY 未配置"}
    payload = {
        "model": "image-01",
        "prompt": (prompt or "").strip()[:1500],
        "aspect_ratio": aspect_ratio,
        "response_format": "base64",
        "n": 1,
        "prompt_optimizer": True,
        "aigc_watermark": True,
    }
    if not payload["prompt"]:
        return {"ok": False, "error": "图片提示词为空"}
    req = urllib.request.Request(
        "https://api.minimax.cn/v1/image_generation",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "ContentConsole/0.8 (+minimax-image)",
        })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:180]
        return {"ok": False, "error": "MiniMax 图片 HTTP %s: %s" % (e.code, body)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:180]}
    base_resp = data.get("base_resp") or {}
    if base_resp.get("status_code") not in (None, 0):
        return {"ok": False, "error": "MiniMax 图片 %s: %s" % (
            base_resp.get("status_code"), base_resp.get("status_msg") or "失败")}
    images = (data.get("data") or {}).get("image_base64") or []
    if not images:
        return {"ok": False, "error": "MiniMax 没有返回图片"}
    try:
        return {"ok": True, "image": base64.b64decode(images[0]),
                "model": "image-01", "task_id": data.get("id") or ""}
    except Exception as e:
        return {"ok": False, "error": "图片解码失败：%s" % str(e)[:100]}


def minimax_h3_image_generate(prompt: str, aspect_ratio: str = "4:3",
                              reference_images: list | None = None,
                              timeout: int = 300,
                              enhance_prompt: bool = True) -> dict:
    """调用 MiniMax-H3-Image；有参考图时走编辑接口以锁定角色和画风。"""
    key = env_value("MINIMAX_CN_API_KEY")
    if not key:
        return {"ok": False, "error": "MINIMAX_CN_API_KEY 未配置",
                "provider": "minimax_h3"}
    prompt = (prompt or "").strip()
    if not prompt:
        return {"ok": False, "error": "图片提示词为空",
                "provider": "minimax_h3"}
    sizes = {
        "1:1": "1408x1408",
        "4:3": "1776x1320",
        "3:4": "1320x1760",
        "16:9": "2048x1152",
        "21:9": "2352x1008",
    }
    refs = [blob for blob in (reference_images or []) if blob][:16]
    payload = {
        "model": ((os.environ.get("MINIMAX_H3_IMAGE_MODEL")
                   or env_value("MINIMAX_H3_IMAGE_MODEL")) or
                  "MiniMax-H3-Image"),
        "prompt": prompt[:32000],
        "size": sizes.get(aspect_ratio, "1776x1320"),
        "n": 1,
        "response_format": "b64_json",
    }
    if not enhance_prompt:
        payload["disable_prompt_enhanced"] = True
    if refs:
        images = []
        for blob in refs:
            mime = "image/png" if blob.startswith(b"\x89PNG") else "image/jpeg"
            images.append({"image_url": "data:%s;base64,%s" % (
                mime, base64.b64encode(blob).decode("ascii"))})
        payload["images"] = images
    endpoint = "/images/edits" if refs else "/images/generations"
    req = urllib.request.Request(
        "https://api.minimax.cn/v1" + endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "ContentConsole/1.1 (+minimax-h3-image)",
        })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "provider": "minimax_h3",
                "error": "MiniMax H3 HTTP %s: %s" % (exc.code, body)}
    except Exception as exc:
        return {"ok": False, "provider": "minimax_h3",
                "error": str(exc)[:240]}
    items = data.get("data") or []
    item = next((row for row in items if isinstance(row, dict)
                 and not row.get("error") and row.get("b64_json")), None)
    if not item:
        error = next((row.get("error") for row in items
                      if isinstance(row, dict) and row.get("error")), {})
        detail = ((error.get("message") if isinstance(error, dict) else "")
                  or "没有返回图片")
        return {"ok": False, "provider": "minimax_h3",
                "error": "MiniMax H3 %s" % str(detail)[:240]}
    try:
        blob = base64.b64decode(item["b64_json"])
    except Exception as exc:
        return {"ok": False, "provider": "minimax_h3",
                "error": "MiniMax H3 图片解码失败：%s" % str(exc)[:100]}
    return {
        "ok": True,
        "image": blob,
        "provider": "minimax_h3",
        "model": payload["model"],
        "reference_count": len(refs),
        "credit": "MiniMax · %s · AI 生成示意图" % payload["model"],
    }


def gemini_image_key() -> str:
    """Gemini Key：环境变量优先，其次设置页保存的 secrets.json。"""
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY"):
        value = (os.environ.get(name) or env_value(name) or "").strip()
        if value:
            return value
    return str((img_secrets() or {}).get("gemini") or "").strip()


def gemini_image_model() -> str:
    configured = (os.environ.get("GEMINI_IMAGE_MODEL")
                  or env_value("GEMINI_IMAGE_MODEL")
                  or (img_secrets() or {}).get("gemini_image_model") or "").strip()
    return configured or "gemini-3.1-flash-image-preview"


def gemini_api_base() -> str:
    return (os.environ.get("GEMINI_API_BASE")
            or env_value("GEMINI_API_BASE")
            or (img_secrets() or {}).get("gemini_api_base")
            or "https://generativelanguage.googleapis.com").strip().rstrip("/")


def gemini_image_generate(prompt: str, aspect_ratio: str = "4:3",
                          timeout: int = 75) -> dict:
    """调用 Gemini 图像生成；兼容配置模型和两个回退模型 ID。"""
    key = gemini_image_key()
    if not key:
        return {"ok": False, "error": "GEMINI_API_KEY 未配置",
                "provider": "gemini"}
    base = gemini_api_base()
    try:
        parsed = urlparse(base)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=6):
            pass
    except Exception as exc:
        reason = "Gemini 网络不可达（%s）：%s" % (base, str(exc)[:120])
        try:
            GEMINI_IMAGE_CIRCUIT.write_text(json.dumps({
                "disabled_until": time.time() + 15 * 60,
                "reason": reason,
                "at": datetime.now(CST).isoformat(timespec="seconds"),
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return {"ok": False, "provider": "gemini", "error": reason,
                "network_blocked": True}
    configured = gemini_image_model()
    models = []
    for model in (configured, "gemini-3.1-flash-image-preview",
                  "gemini-3-pro-image-preview", "gemini-2.5-flash-image"):
        if model and model not in models:
            models.append(model)
    errors = []
    ratio = "16:9" if aspect_ratio == "21:9" else aspect_ratio
    network_failure = False
    for model in models:
        url = ("%s/v1beta/models/%s:generateContent"
               % (base, quote(model, safe="")))
        payload = {
            "contents": [{"role": "user", "parts": [{
                "text": (prompt or "").strip() +
                        "\nOutput aspect ratio: %s." % ratio,
            }]}],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {"aspectRatio": ratio},
            },
        }
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "x-goog-api-key": key,
                     "User-Agent": "ContentConsole/1.0 (+gemini-image)"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                data = json.loads(response.read() or b"{}")
            parts = (((data.get("candidates") or [{}])[0].get("content") or {})
                     .get("parts") or [])
            for part in parts:
                inline = part.get("inlineData") or part.get("inline_data") or {}
                blob = inline.get("data") or ""
                if not blob:
                    continue
                try:
                    GEMINI_IMAGE_CIRCUIT.unlink(missing_ok=True)
                except OSError:
                    pass
                return {
                    "ok": True,
                    "image": base64.b64decode(blob),
                    "provider": "gemini",
                    "model": model,
                    "credit": "Google Gemini · %s · AI 生成示意图" % model,
                }
            errors.append("%s: 没有返回图片" % model)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:220]
            errors.append("%s: HTTP %s %s" % (model, exc.code, body))
            if exc.code in (401, 403, 429):
                break
            if exc.code not in (400, 404):
                break
        except Exception as exc:
            errors.append("%s: %s" % (model, str(exc)[:180]))
            network_failure = True
            break
    if not errors:
        errors.append("没有可尝试的 Gemini 图像模型")
    if network_failure:
        try:
            GEMINI_IMAGE_CIRCUIT.parent.mkdir(parents=True, exist_ok=True)
            GEMINI_IMAGE_CIRCUIT.write_text(json.dumps({
                "disabled_until": time.time() + 15 * 60,
                "reason": errors[-1],
                "at": datetime.now(CST).isoformat(timespec="seconds"),
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    return {"ok": False, "provider": "gemini",
            "error": "Gemini 生图失败：" + "；".join(errors[:3])}


def ai_image_generate(prompt: str, aspect_ratio: str = "4:3",
                      timeout: int = 150, prefer_h3: bool = False,
                      reference_images: list | None = None,
                      enhance_prompt: bool = True) -> dict:
    """按场景选择图片供应商；handraw 优先 H3，其他场景维持原优先级。"""
    if agent_runner.DEEPSEEK_ONLY:
        return {"ok": False,
                "error": "外部生图已停用，请使用代码插画或真实授权图片"}
    provider = (os.environ.get("IMAGE_GEN_PROVIDER")
                or env_value("IMAGE_GEN_PROVIDER")
                or (img_secrets() or {}).get("image_gen_provider") or "auto").strip().lower()
    errors = []
    order = ["h3", "gemini", "minimax"] if prefer_h3 else ["gemini", "minimax", "h3"]
    if prefer_h3:
        order.remove("h3")
        order.insert(0, "h3")
        if provider in ("gemini", "minimax"):
            order.remove(provider)
            order.insert(1, provider)
    elif provider in ("h3", "gemini", "minimax"):
        order = [provider] + [x for x in order if x != provider]
    for name in order:
        if name == "h3":
            if not env_value("MINIMAX_CN_API_KEY"):
                errors.append("h3: MINIMAX_CN_API_KEY 未配置")
                continue
            result = minimax_h3_image_generate(
                prompt, aspect_ratio=aspect_ratio,
                reference_images=reference_images, timeout=timeout,
                enhance_prompt=enhance_prompt)
        elif name == "gemini":
            if not gemini_image_key():
                errors.append("gemini: GEMINI_API_KEY 未配置")
                continue
            circuit = read_json(GEMINI_IMAGE_CIRCUIT) or {}
            try:
                if float(circuit.get("disabled_until") or 0) > time.time():
                    errors.append("gemini: 网络熔断中，15 分钟内回退 MiniMax")
                    continue
            except (TypeError, ValueError):
                pass
            result = gemini_image_generate(
                prompt, aspect_ratio=aspect_ratio, timeout=timeout)
        else:
            if not env_value("MINIMAX_CN_API_KEY"):
                errors.append("minimax: MINIMAX_CN_API_KEY 未配置")
                continue
            result = minimax_image_generate(
                prompt, aspect_ratio=aspect_ratio, timeout=timeout)
        if result.get("ok"):
            result.setdefault("provider", name)
            result.setdefault(
                "model", "image-01" if name == "minimax" else "")
            result.setdefault(
                "credit",
                "MiniMax AI · image-01 · AI 生成示意图"
                if name == "minimax" else
                "Google Gemini · %s · AI 生成示意图" % result.get("model")
                if name == "gemini" else
                "MiniMax · %s · AI 生成示意图" % result.get("model"))
            return result
        errors.append("%s: %s" % (name, result.get("error") or "生图失败"))
    return {"ok": False, "error": "；".join(errors)[:700]}


def image_content_verdict(image_bytes: bytes, context: str,
                          timeout: int = 60,
                          allow_illustration: bool = False) -> dict:
    """用 M3.1 多模态能力拒绝加载页、浏览器 UI 和无关图片。"""
    if agent_runner.DEEPSEEK_ONLY:
        return {
            "usable": bool(image_bytes),
            "kind": "local",
            "reason": "本地规则已接收，视觉模型验收未启用",
        }
    key = env_value("MINIMAX_CN_API_KEY")
    if not key or not image_bytes:
        return {"usable": False, "kind": "unknown", "reason": "图片验收不可用"}
    mime = "image/png" if image_bytes.startswith(b"\x89PNG") else "image/jpeg"
    data_uri = "data:%s;base64," % mime + base64.b64encode(image_bytes).decode("ascii")
    prompt = (
        "判断这张图片能否作为公众号正文配图。\n"
        "文章上下文：%s\n" % (context or "")[:700]
    )
    prompt += (
        "拒绝：浏览器加载页、Cloudflare/验证码/安全验证、登录页、错误页、"
        "网页界面截图、只有Logo或按钮、明显无关的动物或物品。\n"
        "如果文章讲犬或猫，刺猬、兔子、鸟类等无关物种也不合格。\n"
        "如果文章主体明确是犬，猫、其他宠物或泛宠物图不能替代；反之亦然。\n"
        "接受：真实摄影、清楚的数据图、官方文件局部、与上下文直接相关的信息图。"
        + ("本次图片明确是 AI 生成的编辑插图，可以接受低饱和、克制的清晰插画；"
           "但仍必须有核心对象，且不能像新闻现场、医疗诊断证据或伪造摄影。"
           if allow_illustration else
           "本次要求真实照片/图表，纯插画、漫画或抽象装饰图不合格。") + "\n"
        "如果上下文给出明确的搜索目标，画面必须真实可见至少一个核心对象；"
        "只有同领域的背景、建筑、人物或氛围，没有核心对象时必须拒绝。\n"
        "只输出JSON：{\"usable\":true或false,\"kind\":\"photo|chart|document|ui|"
        "loading|irrelevant|other\",\"reason\":\"不超过30字\"}"
    )
    body = {
        "model": "MiniMax-M3.1-Flash",
        "reasoning_effort": "low",
        "max_tokens": 220,
        "temperature": 0,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_uri, "detail": "low"}},
        ]}],
    }
    req = urllib.request.Request(
        "https://api.minimax.cn/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "ContentConsole/0.9 (+image-content-check)",
        })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read() or b"{}")
        message = ((data.get("choices") or [{}])[0].get("message") or {})
        raw = ((message.get("content") or "") + "\n" +
               (message.get("reasoning_content") or ""))
        parsed = agent_skills.extract_json(raw)
        if not isinstance(parsed, dict) or "usable" not in parsed:
            raise ValueError("图片验收没有返回 JSON")
        return {
            "usable": bool(parsed.get("usable")),
            "kind": str(parsed.get("kind") or "other")[:30],
            "reason": str(parsed.get("reason") or "")[:80],
        }
    except Exception as e:
        return {"usable": False, "kind": "unknown",
                "reason": "图片验收失败：%s" % str(e)[:80]}


def pick_section_image(section: dict, items: list) -> tuple:
    """视觉模型明确选中才返回，失败时交给 AI 生图兜底。"""
    ranked = rank_images(items or [], section.get("query") or "")
    if not ranked:
        return None, {}
    v = vision_pick(section, ranked[:6], max_candidates=6)
    if v.get("pick"):
        return ranked[v["pick"] - 1], v
    return None, v


def img_secrets() -> dict:
    return read_json(SECRETS_FILE) or {}


def save_img_secrets(data: dict):
    try:
        SECRETS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(SECRETS_FILE, 0o600)
    except OSError:
        pass


def research_available() -> bool:
    """检索与写作共用 MiniMax M Plan 凭据。"""
    if agent_runner.DEEPSEEK_ONLY:
        return False
    return research.available()


def pre_research(topic: str, brief: str, job_dir: Path) -> dict:
    """写作前把公开资料抓成 research.md。

    失败、超时、没配 Key 都不阻断任务：agent 会照原样自己查。
    结果写一份 research.json，工作流里能显示「查了几条、花了多久」。
    """
    if agent_runner.DEEPSEEK_ONLY:
        info = {
            "ok": False,
            "skipped": True,
            "provider": "agent",
            "model": "deepseek-flash",
            "reason": "平台预检索已停用，改由写作执行服务联网检索",
        }
        try:
            (job_dir / "research.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return info
    if not research_available():
        info = {"ok": False, "skipped": True,
                "provider": "minimax-cn", "model": "MiniMax-M3.1-Flash",
                "reason": "未配置 MINIMAX_CN_API_KEY，改用 agent 自带搜索"}
        try:
            (job_dir / "research.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return info

    started = time.time()
    try:
        data = research.collect(topic, brief)
    except Exception as e:                       # 网络/线程异常都不能挡住写作
        data = {"ok": False, "results": [], "error": str(e)[:160], "queries": []}
    ms = int((time.time() - started) * 1000)
    info = {
        "ok": bool(data.get("ok")),
        "provider": "minimax-cn",
        "model": "MiniMax-M3.1-Flash",
        "ms": ms,
        "queries": data.get("queries") or [],
        "results": len(data.get("results") or []),
        "errors": [str(x)[:160] for x in (data.get("errors") or [])][:3],
        "error": data.get("error"),
    }
    if info["ok"]:
        try:
            md = research.render_markdown(topic, data)
            (job_dir / "research.md").write_text(md, encoding="utf-8")
            info["chars"] = len(md)
        except OSError as e:
            info.update(ok=False, error="资料卡写入失败：%s" % str(e)[:80])
    if not info["ok"]:
        # 平台预检索只是加速层；401/402/超时都不该让任务看起来失败。
        # 真正兜底的是 writer agent 自带的联网搜索。
        err = " ".join(info.get("errors") or []) + " " + (info.get("error") or "")
        low = err.lower()
        info["skipped"] = True
        info["reason"] = ("MiniMax M Plan 凭据无效，改用 agent 自带搜索"
                          if ("401" in low or "403" in low or "invalid api key" in low)
                          else "平台检索未完成，改用 agent 自带搜索")
    try:
        (job_dir / "research.json").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return info


def pre_trend(vertical: str, job_dir: Path) -> dict:
    """平台层：把同赛道爆款榜单和正文全文抓下来。

    两件事：
      1. trend_research —— 榜单数据和统计（快、稳、可缓存）
      2. corpus        —— 10w+ 文章正文全文（学编辑方法的原料）

    这一层只取数，不调 agent，也不碰文体。
    """
    info = {"ok": False, "skipped": True, "provider": "redfox",
            "reason": "未配置 REDFOX_API_KEY，跳过爆款规律卡"}
    if not trend_research.available():
        try:
            (job_dir / "trend.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return info
    vinfo = vertical_info(vertical)
    started = time.time()
    try:
        data = trend_research.collect(vinfo.get("label") or vertical,
                                      vinfo.get("categories") or [])
    except Exception as e:                        # 网络异常不能挡住写作
        data = {"ok": False, "error": str(e)[:160], "stats": {}, "articles": 0}
    info = {
        "ok": bool(data.get("ok")),
        "provider": "redfox",
        "keyword": data.get("keyword") or "",
        "articles": data.get("articles") or 0,
        "ms": int((time.time() - started) * 1000),
        "cached": bool(data.get("cached")),
        "error": data.get("error"),
        # 提炼结果一起落盘：标题生成要读同赛道爆款标题
        "stats": data.get("stats") or {},
    }
    if info["ok"]:
        try:
            md = trend_research.render_markdown(
                vinfo.get("label") or vertical, data, data.get("stats") or {})
            (job_dir / "trend.md").write_text(md, encoding="utf-8")
            info["chars"] = len(md)
        except OSError as e:
            info.update(ok=False, error="规律卡写入失败：%s" % str(e)[:80])

    # 10w+ 正文全文。既是学编辑方法的原料，也是 agent 层的输入。
    corpus_info = {"ok": False, "articles": 0}
    try:
        cdata = corpus.collect(vertical, ",".join(vinfo.get("categories") or [])[:120])
    except Exception as e:
        cdata = {"ok": False, "error": str(e)[:160], "articles": [], "stats": {}}
    corpus_info = {
        "ok": bool(cdata.get("ok")),
        "articles": len(cdata.get("articles") or []),
        "stats": cdata.get("stats") or {},
        "error": cdata.get("error"),
    }
    if corpus_info["ok"]:
        try:
            (job_dir / "corpus.json").write_text(
                json.dumps(cdata, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        # 学习样本包：同赛道真实 10w+ 文章全文，给 writer 主动取样学习
        try:
            samples = corpus.render_samples(cdata.get("articles") or [])
            if samples:
                (job_dir / "samples.md").write_text(samples, encoding="utf-8")
                info["samples_chars"] = len(samples)
        except OSError as e:
            info["samples_error"] = str(e)[:80]
    info["corpus"] = corpus_info
    if not info["ok"]:
        # 爆款数据是增强层。拿不到就用原流程写作，不让任务失败。
        info["skipped"] = True
        info["reason"] = "爆款规律卡未生成，按原流程写作"
    try:
        (job_dir / "trend.json").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return info


def pre_agents(vertical: str, job_dir: Path) -> dict:
    """agent 层：让云端 Hermes 的专业 skill 真正跑一遍。

      researcher + wechat-write            读爆款正文，提炼流量规律（同步等，约 80 秒）
      operator   + wechat-account-analyzer  同赛道头部账号运营画像（后台跑，不阻塞建任务）

    researcher 的结论直接影响这一篇怎么写，所以同步等它；
    operator 只是补充参照，放后台线程，结果写进 account-benchmark.json。
    agent 只出事实和规律，不成稿——成稿由 writer 按 EDITORIAL_STYLE.md 写。
    """
    out = {"ok": False, "trend_agent": {}, "benchmark": {}}
    if not agent_skills.enabled():
        out["reason"] = "Agent skill 调用已关闭"
        return out
    vinfo = vertical_info(vertical)
    cdata = read_json(job_dir / "corpus.json") or {}
    articles = cdata.get("articles") or []
    # 红狐接口最多吃 5 个关键词
    categories = [c for c in (vinfo.get("categories") or []) if c][:5]
    keyword = ",".join(categories) or (vinfo.get("label") or vertical)
    accounts = corpus.top_accounts(articles, limit=3)

    def run_trend():
        try:
            return agent_skills.trend_task(vinfo.get("label") or vertical,
                                           keyword, articles)
        except Exception as e:
            return {"ok": False, "error": str(e)[:160]}

    started = time.time()
    # researcher 直接影响这一篇怎么写，等它（实测约 80 秒）。
    # operator 只是补充性的账号画像，放后台跑，不让建任务干等。
    with ThreadPoolExecutor(max_workers=1) as pool:
        ares_trend = pool.submit(run_trend).result()

    def bench_background():
        try:
            res = agent_skills.benchmark_task(accounts)
        except Exception as e:
            res = {"ok": False, "error": str(e)[:160]}
        payload = agent_skills.extract_json(res.get("stdout") or "")
        raw_path = ""
        if payload is None and res.get("stdout"):
            raw_path = agent_skills.dump_raw(job_dir, "operator", res.get("stdout") or "")
        benchmark = {
            "ok": bool(res.get("ok")) and isinstance(payload, dict),
            "profile": "operator",
            "skill": "wechat-account-analyzer",
            "ms": res.get("ms") or 0,
            "error": res.get("error"),
            "trace": res.get("trace") or {},
            "accounts": payload or {},
            "account_list": agent_skills.normalize_accounts(payload),
            "raw_dump": raw_path,
        }
        if not benchmark["ok"] and not benchmark.get("error"):
            benchmark["error"] = "agent 没给出可解析的 JSON"
        try:
            (job_dir / "account-benchmark.json").write_text(
                json.dumps(benchmark, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return benchmark

    threading.Thread(target=bench_background, daemon=True).start()
    out["ms"] = int((time.time() - started) * 1000)

    # researcher 的结果并进规律卡
    payload = agent_skills.extract_json(ares_trend.get("stdout") or "")
    if payload is None and ares_trend.get("stdout"):
        trend_agent_raw = agent_skills.dump_raw(
            job_dir, "researcher", ares_trend.get("stdout") or "")
    else:
        trend_agent_raw = ""
    trend_agent = {
        "ok": bool(ares_trend.get("ok")) and isinstance(payload, dict),
        "profile": "researcher",
        "skill": "wechat-write",
        "ms": ares_trend.get("ms") or 0,
        "error": ares_trend.get("error"),
        "trace": ares_trend.get("trace") or {},
        "analysis": payload or {},
        "raw_dump": trend_agent_raw,
    }
    if not trend_agent["ok"] and not trend_agent.get("error"):
        trend_agent["error"] = "agent 没给出可解析的 JSON"
    out["trend_agent"] = trend_agent
    try:
        (job_dir / "trend-agent.json").write_text(
            json.dumps(trend_agent, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    section = agent_skills.render_trend_section(trend_agent)
    if section:
        try:
            with (job_dir / "trend.md").open("a", encoding="utf-8") as fh:
                fh.write(section)
        except OSError:
            pass

    # operator 的账号画像在后台线程里跑，这里不阻塞建任务
    out["benchmark"] = {"ok": False, "pending": True,
                        "profile": "operator",
                        "skill": "wechat-account-analyzer"}
    out["ok"] = bool(trend_agent["ok"])
    return out


def pre_train(account: str, vertical: str, keywords: str = "",
              job_dir: Path | None = None) -> dict:
    """用同赛道高表现文章训练账号写作记忆。

    24 小时节流：同一账号一天最多重训一次，避免每篇文章都动记忆。
    训练结果写进 work/<account>/learning/profile.json，writer 会读它。
    """
    if not corpus.available():
        return {"ok": False, "skipped": True, "reason": "未配置 REDFOX_API_KEY"}
    cmd = [PYTHON, str(HERE / "train_corpus.py"),
           "--account", account or "a", "--vertical", vertical or "pet"]
    if keywords:
        cmd += ["--keywords", keywords]
    if job_dir and (job_dir / "corpus.json").is_file():
        cmd += ["--input-corpus", str(job_dir / "corpus.json")]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=360)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "训练超时"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}
    data = {}
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    return data or {"ok": False, "error": (proc.stderr or "")[-160:]}


def auto_images_for_job(job_json: Path, timeout: int = 2100) -> dict:
    """调用自动配图脚本，返回它最后一行 JSON。失败不抛异常。"""
    try:
        r = subprocess.run(
            [PYTHON, str(HERE / "auto_images.py"), "--job", str(job_json)],
            capture_output=True, text=True, timeout=timeout)
        lines = [x for x in (r.stdout or "").splitlines() if x.strip()]
        for line in reversed(lines):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
        return {"status": "error", "error": (r.stderr or r.stdout or "")[-200:]}
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "自动配图超时"}
    except Exception as e:
        return {"status": "error", "error": str(e)[:160]}


def auto_cover_for_job(job_json: Path, timeout: int = 960, force: bool = False) -> dict:
    """用固定 deepseek-flash Codex 插画角色生成封面。"""
    try:
        cmd = [PYTHON, str(HERE / "auto_cover.py"), "--job", str(job_json)]
        if force:
            cmd.append("--force")
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        lines = [x for x in (r.stdout or "").splitlines() if x.strip()]
        for line in reversed(lines):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
        return {"status": "error", "error": (r.stderr or r.stdout or "")[-200:]}
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "封面生成超时"}
    except Exception as e:
        return {"status": "error", "error": str(e)[:160]}


def auto_growth_for_job(job_json: Path, timeout: int = 150, force: bool = False) -> dict:
    """生成标题、封面短句、分享文案和小红书草稿。"""
    try:
        cmd = [PYTHON, str(HERE / "auto_growth.py"), "--job", str(job_json)]
        if force:
            cmd.append("--force")
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        lines = [x for x in (r.stdout or "").splitlines() if x.strip()]
        for line in reversed(lines):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
        return {"status": "error", "error": (r.stderr or r.stdout or "")[-200:]}
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "传播素材生成超时"}
    except Exception as e:
        return {"status": "error", "error": str(e)[:160]}


def suggest_image_query(topic: str, headings: list, vertical: str = "pet") -> str:
    text = (topic or "") + " " + " ".join(headings or [])
    vertical = valid_vertical(vertical)
    keywords = VERTICAL_IMAGE_KEYWORDS.get(vertical) or VERTICAL_IMAGE_KEYWORDS["general"]
    for keys, en in keywords:
        if any(k in text for k in keys):
            return en
    return {
        "pet": "pet care", "education": "education learning",
        "local": "local city business", "health": "healthcare medical",
        "consumer": "consumer retail", "tech": "technology office",
        "shanghai_benefits": "shanghai daily life storefront",
        "general": "business daily life",
    }.get(vertical, "business daily life")


def suggest_section_query(topic: str, heading: str, body: str,
                          vertical: str = "pet") -> str:
    """先按小节标题选图，标题没有明确线索时才看正文。"""
    vertical = valid_vertical(vertical)
    h = heading or ""
    section_keywords = VERTICAL_SECTION_IMAGE_KEYWORDS.get(vertical, [])
    if vertical == "pet":
        section_keywords = SECTION_IMAGE_KEYWORDS
    for keys, en in section_keywords:
        if any(k in h for k in keys):
            return en
    q = suggest_image_query(h, [h], vertical)
    generic = {
        "pet care", "education learning", "local city business",
        "healthcare medical", "consumer retail", "technology office",
        "shanghai daily life storefront",
        "business daily life",
    }
    # 标题没有具体命中时，把正文交给垂类关键词和视觉模型继续收窄。
    q2 = suggest_image_query(h + " " + (body or "")[:220], [h], vertical)
    return q2 if q2 not in generic else q


def clean_image_query(value: str) -> str:
    """模型给出的搜索词只接受短英文画面描述，避免带入指令或品牌链接。"""
    value = re.sub(r"[\"'“”‘’`\n\r]", " ", str(value or ""))
    value = re.sub(r"\s+", " ", value).strip(" .,，。:：")
    words = value.split()
    if not (2 <= len(words) <= 10) or len(value) > 90:
        return ""
    if re.search(r"[\u4e00-\u9fff]|https?://|[@#{}<>]", value):
        return ""
    return value


def plan_section_image_queries(topic: str, sections: list,
                               vertical: str = "pet") -> dict:
    """一次文本模型调用，为每个小节规划主查询和备选查询。

    图库搜索的难点不是接口数量，而是把抽象小节翻成可拍到的具体对象/动作。
    规划失败时返回空字典，由确定性关键词表兜底。
    """
    if not sections:
        return {}
    payload_sections = []
    for index, section in enumerate(sections):
        payload_sections.append({
            "id": index,
            "heading": section.get("heading") or "",
            "body": (section.get("body") or "")[:420],
        })
    prompt = (
        "你是公众号图片编辑。为每个小节规划真实授权图库能搜到的英文摄影查询。\n"
        "文章主题：%s\n内容垂类：%s\n小节：%s\n"
        "要求：每个小节给 2 个不同查询；一个写直接可见的对象或动作，"
        "另一个写可用于解释费用、规则、风险、流程或选择的真实物品/场景。"
        "抽象处罚、责任、赔偿或准入规则不要规划犬只攻击、追逐、碰撞等"
        "很难由图库安全还原的动作；优先用牵引绳、告示牌、电动车、罚单、"
        "证件、疫苗记录、医院设备等可拍摄证据物来表达。"
        "不要写 emoji、文字海报、品牌 Logo、虚构人物、诊断结论或新闻现场；"
        "查询 3—8 个英文词。不同小节不要重复同一个泛词。\n"
        "只输出 JSON：{\"plans\":[{\"id\":0,\"queries\":[\"...\",\"...\"]}]}"
    ) % (topic[:160], vertical, json.dumps(payload_sections, ensure_ascii=False))
    try:
        run = agent_runner.run(
            "operator", prompt, [], timeout=120, cwd="/root", reasoning="medium")
        if not run.get("ok"):
            return {}
        raw = run.get("stdout") or ""
        parsed = {}
        for hit in re.findall(r"\{.*\}", raw, re.S):
            try:
                candidate = json.loads(hit)
                if isinstance(candidate, dict) and isinstance(
                        candidate.get("plans"), list):
                    parsed = candidate
            except ValueError:
                continue
        out = {}
        for row in parsed.get("plans") or []:
            try:
                index = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            queries = []
            for query in row.get("queries") or []:
                cleaned = clean_image_query(query)
                if cleaned and cleaned.lower() not in {
                        x.lower() for x in queries}:
                    queries.append(cleaned)
            if queries:
                out[index] = queries[:2]
        return out
    except Exception:
        return {}


def article_headings(article: Path) -> list:
    out = []
    try:
        for line in article.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("## "):
                out.append(line[3:].strip())
    except OSError:
        pass
    return out


_BODY_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_BODY_IMAGE_RE = re.compile(r"^\s*!\[[^\]]*\]\([^)]+\)\s*$", re.MULTILINE)
_BODY_MARKDOWN_RE = re.compile(r"[*`_>#\[\]()!]|https?://\S+")


def article_body_chars(text: str) -> int:
    """Count readable body characters with the same scope as the pipeline.

    Excludes the H1, image references and whitespace; keeps H2 headings and
    normal punctuation. This is the number shown to users and checked against
    the 500–1000 brief band.
    """
    text = _BODY_FENCE_RE.sub("", text or "")
    text = _BODY_IMAGE_RE.sub("", text)
    lines = []
    skipped_title = False
    for line in text.splitlines():
        if not skipped_title and re.match(r"^#\s+", line):
            skipped_title = True
            continue
        if line.lstrip().startswith("##"):
            line = re.sub(r"^#{2,6}\s*", "", line)
        lines.append(line)
    body = "\n".join(lines)
    body = _BODY_MARKDOWN_RE.sub("", body)
    return len(re.sub(r"\s+", "", body))


def article_stats(article: Path) -> dict:
    try:
        text = article.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"chars": 0, "images": 0, "headings": []}
    return {
        "chars": article_body_chars(text),
        "images": len(re.findall(r"^!\[", text, re.M)),
        "headings": article_headings(article),
    }


def desired_image_count(sections: list, body_chars: int = 0) -> int:
    """正文必须配 5—8 张真实图，具体数量随正文长度变化。"""
    valid = [s for s in (sections or [])
             if len(s.get("body") or "") >= 60]
    if not valid:
        return 0
    if body_chars <= 3000:
        return 5
    if body_chars <= 3800:
        return 6
    if body_chars <= 4600:
        return 7
    return 8


def distribute_image_slots(sections: list, target: int) -> list:
    """把 5—8 个图位分配到小节；较长小节获得额外图位。"""
    valid = [s for s in (sections or [])
             if len(s.get("body") or "") >= 60]
    if not valid or target <= 0:
        return []
    ordered = sorted(range(len(valid)),
                     key=lambda i: (-len(valid[i].get("body") or ""), i))
    counts = [0] * len(valid)
    for i in range(min(target, len(valid))):
        counts[ordered[i]] = 1
    remainder = max(0, target - sum(counts))
    for i in range(remainder):
        counts[ordered[i % len(ordered)]] += 1
    slots = []
    for index, count in enumerate(counts):
        for slot in range(count):
            row = dict(valid[index])
            row["has_image"] = False
            row["slot"] = slot + 1
            slots.append(row)
    return slots


IMAGE_SOURCES_BEGIN = "<!-- image-sources -->"
IMAGE_SOURCES_END = "<!-- /image-sources -->"


def _requires_public_attribution(entry: dict) -> bool:
    """仅集中保留确实要求署名的开放许可，普通图库不再单独露出。"""
    license_name = (entry.get("license") or "").strip().lower()
    return ("cc by" in license_name or "cc-by" in license_name
            or "attribution" in license_name
            or "署名" in license_name)


def image_source_notes(entries: list) -> list:
    """生成低干扰的文末图片说明；AI 声明与强制授权署名合并处理。"""
    def is_ai(entry: dict) -> bool:
        license_name = str(entry.get("license") or "").lower()
        source = str(entry.get("source") or "").lower()
        credit = str(entry.get("credit") or "").lower()
        return bool(
            entry.get("ai_provider") or entry.get("ai_model")
            or "ai-generated" in license_name
            or "ai 手绘" in credit or "ai生成" in credit
            or "ai 生成" in credit or "ai手绘" in source
            or "ai generated" in credit
        )

    has_ai = any(is_ai(entry) for entry in entries)
    notes = []
    if has_ai:
        notes.append("> 图片说明：本文插画由 AI 辅助生成，仅用于内容示意。")

    required = []
    seen = set()
    for entry in entries:
        if not _requires_public_attribution(entry):
            continue
        author = (entry.get("author") or "").strip()
        source = (entry.get("source") or "").strip()
        license_name = (entry.get("license") or "").strip()
        link = (entry.get("link") or "").strip()
        parts = []
        if author:
            parts.append(author)
        if source:
            parts.append(source)
        if license_name:
            parts.append(license_name)
        label = " · ".join(parts) or "开放授权图片"
        if link.startswith(("http://", "https://")):
            label = "%s · [原图](%s)" % (label, link)
        if label not in seen:
            seen.add(label)
            required.append(label)
    for index, label in enumerate(required):
        prefix = "> 图片来源：" if index == 0 else "> "
        notes.append(prefix + label)
    return notes


def update_image_source_notes(article: Path, entries: list,
                              merge_existing: bool = True) -> dict:
    """把图片出处收进文末说明区；重复运行去重，不覆盖其他图片的旧说明。"""
    try:
        text = article.read_text(encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": str(exc)[:120]}
    pattern = re.compile(
        r"\n*%s.*?%s[ \t]*(?:\n|$)" % (
            re.escape(IMAGE_SOURCES_BEGIN), re.escape(IMAGE_SOURCES_END)),
        re.S,
    )
    existing_notes = []
    if merge_existing:
        while True:
            match = pattern.search(text)
            if not match:
                break
            existing_notes.extend(
                line.strip() for line in match.group(0).splitlines()
                if line.strip().startswith("> "))
            text = text[:match.start()] + "\n" + text[match.end():]
    text = pattern.sub("\n", text).rstrip()
    notes = []
    for note in existing_notes + image_source_notes(entries):
        if note not in notes:
            notes.append(note)
    if notes:
        text += "\n\n%s\n%s\n%s" % (
            IMAGE_SOURCES_BEGIN, "\n".join(notes), IMAGE_SOURCES_END)
    article.write_text(text.rstrip() + "\n", encoding="utf-8")
    return {"ok": True, "notes": len(notes)}


def insert_images(article: Path, imgs: list, start_index: int = 0) -> dict:
    """把图片引用插进正文。

    imgs: [{"file":"imgs/x.jpg", "alt":"...", "credit":"..."}]
    位置规则：按小节均匀铺开，插在该小节第一段之后——图要和它附近的
    内容对得上，所以默认不往开头塞。
    """
    lines = article.read_text(encoding="utf-8").splitlines()
    heads = [i for i, l in enumerate(lines) if l.startswith("## ")]
    if not heads:
        return {"ok": False, "error": "正文没有小节，无法判断插图位置"}

    # 选目标小节：从第 2 个开始均匀取，避免全堆在开头
    targets = []
    n = len(imgs)
    span = max(1, len(heads) - 1)
    for k in range(n):
        idx = heads[min(len(heads) - 1, 1 + (k * span) // max(1, n))] if len(heads) > 1 else heads[0]
        targets.append(idx)
    targets = sorted(set(targets))
    while len(targets) < n:                      # 小节不够就往后顺延
        targets.append(targets[-1])

    def insert_at(line_no, entry):
        alt = (entry.get("alt") or "").replace("]", "").replace("[", "").strip()
        block = ["", "![%s](%s)" % (alt, entry["file"])]
        lines[line_no:line_no] = block

    # 从后往前插，避免行号错位
    placed = 0
    for entry, head in sorted(zip(imgs, targets), key=lambda x: -x[1]):
        end = next((i for i in heads if i > head), len(lines))
        pos = end
        for i in range(head + 1, end):
            if not lines[i].strip() and i > head + 1:
                pos = i
                break
        insert_at(pos, entry)
        placed += 1

    article.write_text("\n".join(lines) + "\n", encoding="utf-8")
    update_image_source_notes(article, imgs)
    return {"ok": True, "inserted": placed}


def article_sections(article: Path) -> list:
    """把正文拆成小节，给「按小节配图」用。"""
    try:
        lines = article.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    heads = [(i, l[3:].strip()) for i, l in enumerate(lines) if l.startswith("## ")]
    out = []
    for j, (i, title) in enumerate(heads):
        end = heads[j + 1][0] if j + 1 < len(heads) else len(lines)
        raw = "\n".join(lines[i + 1:end])
        body = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", raw)
        body = re.sub(r"[#>*`_\-\[\]()]", " ", body)
        body = re.sub(r"\s+", " ", body).strip()
        out.append({
            "index": i,
            "heading": title,
            "body": body,
            "has_image": bool(re.search(r"^!\[", raw, re.M)),
        })
    return out


def section_queries(topic: str, sections: list, limit: int = 3,
                    vertical: str = "pet", use_model: bool = False) -> list:
    """给最多 limit 个小节各配一个英文图库搜索词，尽量均匀分布。"""
    cand = [s for s in sections
            if not s.get("has_image") and len(s.get("body") or "") >= 60]
    if not cand:
        return []
    if len(cand) > limit:
        # 等距取，避免图片全堆在文章前半段
        idxs = [round(i * (len(cand) - 1) / max(1, limit - 1))
                for i in range(limit)]
        cand = [cand[i] for i in idxs]
    plans = plan_section_image_queries(topic, cand, vertical=vertical) if use_model else {}
    out = []
    used_q = set()
    for i, s in enumerate(cand):
        s = dict(s)
        deterministic = suggest_section_query(
            topic or "", s["heading"], s["body"] or "", vertical=vertical)
        queries = list(plans.get(i) or [])
        q = deterministic or (queries[0] if queries else "")
        if not q:
            q = (GENERIC_SECTION_QUERY_POOLS.get(vertical) or ["business daily life"])[0]
        if q in used_q:
            choices = list(queries) + [IMAGE_QUERY_ALTERNATIVES.get(q)]
            choices += GENERIC_SECTION_QUERY_POOLS.get(vertical, [])
            q = next((x for x in choices if x and x not in used_q), q)
        used_q.add(q)
        s["query"] = q
        s["queries"] = list(dict.fromkeys(
            [q] + [x for x in queries if x != q] +
            ([IMAGE_QUERY_ALTERNATIVES[q]] if q in IMAGE_QUERY_ALTERNATIVES else [])))
        s["alt"] = s["heading"][:40]
        s["topic"] = topic or ""
        out.append(s)
    return out


def insert_images_at_sections(article: Path, entries: list) -> dict:
    """按小节标题插图；同一节需要多图时分散到不同段落之间。"""
    try:
        lines = article.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"ok": False, "error": "正文读取失败", "inserted": 0}
    heads = [(i, l[3:].strip()) for i, l in enumerate(lines) if l.startswith("## ")]
    if not heads:
        return {"ok": False, "error": "正文没有小节", "inserted": 0}

    groups = {}
    for entry in entries:
        groups.setdefault((entry.get("heading") or "").strip(), []).append(entry)
    placed = []
    for want, group in groups.items():
        row = next((h for h in heads if h[1] == want), None)
        if not row:
            continue
        hi = row[0]
        end = next((h[0] for h in heads if h[0] > hi), len(lines))
        candidates = [
            i for i in range(hi + 2, end)
            if not lines[i].strip()
            and not lines[i - 1].lstrip().startswith("![")
        ]
        if not candidates:
            candidates = [end]
        for index, entry in enumerate(group):
            slot = int((index + 1) * len(candidates) / (len(group) + 1))
            slot = max(0, min(len(candidates) - 1, slot))
            placed.append((candidates[slot], entry))

    for pos, e in sorted(placed, key=lambda x: -x[0]):
        alt = (e.get("alt") or "").replace("]", "").replace("[", "").strip()
        block = ["", "![%s](%s)" % (alt, e["file"])]
        lines[pos:pos] = block

    if placed:
        article.write_text("\n".join(lines) + "\n", encoding="utf-8")
        update_image_source_notes(article, entries)
    return {"ok": True, "inserted": len(placed)}


def section_preview(section: dict) -> dict:
    """一节候选图：搜索 → 标签重排 → 视觉模型选一张放首位。"""
    r = image_search(section["query"], "", per=8,
                     cn_query=section.get("heading") or section.get("topic") or "")
    ranked = [it for it in rank_images(r.get("items") or [], section["query"])
              if it.get("full")][:6]
    pick, v = pick_section_image(section, ranked)
    if pick in ranked:
        ranked.remove(pick)
        ranked.insert(0, pick)
    return {"heading": section["heading"], "query": section["query"],
            "alt": section.get("alt") or section["heading"], "items": ranked,
            "vision_reason": v.get("reason") or "",
            "error": r.get("error") if not ranked else None}


def img_get(url: str, headers: dict, timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers=dict(
        {"User-Agent": "ContentConsole/0.5 (+wechat-content-console)"}, **headers))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def save_and_normalize(imgs_dir: Path, base_name: str, blob: bytes):
    """写图并统一尺寸。

    公众号正文图是满宽显示的：原样塞一张手机竖图会占掉一整屏，
    所以这里限宽 1080、竖图裁成 4:3，顺便按 EXIF 摆正方向。
    裁不了或没装 Pillow 就原样保存，不让配图因为这一步失败。
    """
    imgs_dir.mkdir(parents=True, exist_ok=True)
    dest = imgs_dir / base_name
    dest.write_bytes(blob)
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return dest, "未装 Pillow，按原图写入"
    try:
        im = Image.open(dest)
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        notes = []
        if w > 1080:
            im = im.resize((1080, max(1, int(h * 1080 / w))), Image.LANCZOS)
            notes.append("限宽 1080")
        w, h = im.size
        if h > w * 1.05:                      # 竖图裁成 4:3 横图
            target_h = int(w * 0.75)
            top = max(0, (h - target_h) // 2)
            im = im.crop((0, top, w, top + target_h))
            notes.append("竖图裁成 4:3")
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        out = dest if dest.suffix.lower() in (".jpg", ".jpeg") else dest.with_suffix(".jpg")
        im.save(out, "JPEG", quality=86, optimize=True)
        if out != dest:
            dest.unlink(missing_ok=True)
        return out, ("、".join(notes) or "尺寸合规")
    except Exception as e:
        return dest, "规范化跳过：%s" % str(e)[:60]


def download_pick_image(p: dict, imgs_dir: Path, idx: int,
                        allow_screenshot: bool = False) -> dict:
    """下载图库候选项并落盘，返回可直接写进 Markdown 的条目。"""
    url = (p.get("url") or "").strip()
    if not url:
        raise RuntimeError("没有图片地址")
    ext = ".jpg"
    low = url.split("?")[0].lower()
    for cand in (".png", ".webp", ".jpeg", ".jpg"):
        if low.endswith(cand):
            ext = ".jpeg" if cand == ".jpeg" else cand
            break
    ident = re.sub(r"[^a-z0-9]+", "-",
                   (p.get("id") or p.get("source") or "img").lower()).strip("-")[:48]
    name = "%s-%02d%s" % (ident or "img", idx + 1, ext)
    try:
        blob = img_get(url, {}, timeout=45)
    except Exception:
        lic = (p.get("license") or "").lower()
        source_link = (p.get("link") or "").strip()
        reusable = any(x in lic for x in (
            "cc ", "creative commons", "public domain", "pixabay",
            "pexels", "unsplash", "wikimedia", "cc0", "pd-"))
        reusable = reusable or (allow_screenshot and bool(p.get("requires_permission")))
        if not source_link or not reusable:
            raise
        blob = capture_public_image(source_link)
    if len(blob) < 8000:
        raise RuntimeError("文件太小，可能不是图片")
    verdict = image_content_verdict(
        blob, p.get("context") or "%s %s" % (
            p.get("alt") or "", p.get("heading") or ""))
    if not verdict.get("usable"):
        raise RuntimeError("图片验收未通过：%s" % (
            verdict.get("reason") or verdict.get("kind") or "内容不合适"))
    dest, _note = save_and_normalize(imgs_dir, name, blob)
    author = (p.get("author") or "").strip()
    lic = (p.get("license") or "").strip()
    credit = " · ".join(x for x in [author, p.get("source") or "", lic] if x)
    # Unsplash 的使用条款要求回到 download_location 记一次
    dl = (p.get("download_location") or "").strip()
    if dl and (img_secrets().get("unsplash") or "").strip():
        try:
            img_get(dl, {"Authorization": "Client-ID "
                         + img_secrets()["unsplash"]}, timeout=15)
        except Exception:
            pass
    return {"file": "imgs/" + dest.name,
            "alt": (p.get("alt") or "").strip(),
            "credit": credit,
            "content_verdict": verdict}


def search_unsplash(q: str, per: int = 12) -> dict:
    key = (img_secrets().get("unsplash") or "").strip()
    if not key:
        return {"error": "还没配置 Unsplash Access Key"}
    url = ("https://api.unsplash.com/search/photos?per_page=%d&query=%s"
           % (per, quote(q)))
    try:
        d = json.loads(img_get(url, {"Authorization": "Client-ID " + key}, timeout=25))
    except urllib.error.HTTPError as e:
        return {"error": "Unsplash 返回 %s：%s" % (e.code, e.read().decode("utf-8", "replace")[:120])}
    except Exception as e:
        return {"error": str(e)[:150]}
    items = []
    for r in d.get("results") or []:
        u = r.get("user") or {}
        items.append({
            "id": "unsplash:" + str(r.get("id")),
            "source": "Unsplash",
            "thumb": (r.get("urls") or {}).get("small"),
            "full": (r.get("urls") or {}).get("regular"),
            "author": u.get("name") or "",
            "author_url": (u.get("links") or {}).get("html") or "",
            "link": (r.get("links") or {}).get("html") or "",
            "license": "Unsplash License",
            "download_location": (r.get("links") or {}).get("download_location") or "",
        })
    return {"items": items, "total": d.get("total"), "source": "Unsplash", "query": q}


def search_pexels(q: str, per: int = 12) -> dict:
    key = (img_secrets().get("pexels") or "").strip()
    if not key:
        return {"error": "还没配置 Pexels API Key"}
    url = ("https://api.pexels.com/v1/search?per_page=%d&query=%s"
           % (per, quote(q)))
    try:
        d = json.loads(img_get(url, {"Authorization": key}, timeout=25))
    except urllib.error.HTTPError as e:
        return {"error": "Pexels 返回 %s：%s" % (e.code, e.read().decode("utf-8", "replace")[:120])}
    except Exception as e:
        return {"error": str(e)[:150]}
    items = []
    for r in d.get("photos") or []:
        items.append({
            "id": "pexels:" + str(r.get("id")),
            "source": "Pexels",
            "thumb": (r.get("src") or {}).get("medium"),
            "full": (r.get("src") or {}).get("large2x") or (r.get("src") or {}).get("large"),
            "author": r.get("photographer") or "",
            "author_url": r.get("photographer_url") or "",
            "link": r.get("url") or "",
            "license": "Pexels License",
            "download_location": "",
        })
    return {"items": items, "total": d.get("total_results"), "source": "Pexels", "query": q}


def search_openverse(q: str, per: int = 12) -> dict:
    """Openverse：检索 Flickr、Wikimedia 等社区中的可授权真实图片。"""
    params = {
        "q": q,
        "page_size": max(3, min(20, per)),
        "license_type": "commercial,modification",
        "mature": "false",
    }
    url = "https://api.openverse.org/v1/images/?" + urlencode(params)
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "ContentConsole/0.8 (+wechat-real-images)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=9) as response:
            data = json.loads(response.read() or b"{}")
    except Exception as e:
        return {"error": "Openverse 检索失败：%s" % str(e)[:140], "items": []}
    items = []
    for row in data.get("results") or []:
        lic = " ".join(x for x in [
            "CC",
            str(row.get("license") or "").upper(),
            str(row.get("license_version") or ""),
        ] if x).strip()
        origin = str(row.get("source") or "Openverse")
        items.append({
            "id": "openverse:" + str(row.get("id") or ""),
            "source": "Openverse · " + origin,
            "thumb": row.get("thumbnail") or row.get("url") or "",
            "vision": row.get("thumbnail") or row.get("url") or "",
            "full": row.get("url") or "",
            "width": row.get("width") or 0,
            "height": row.get("height") or 0,
            "tags": row.get("title") or "",
            "author": row.get("creator") or "",
            "author_url": row.get("creator_url") or "",
            "link": row.get("foreign_landing_url") or row.get("detail_url") or "",
            "license": lic or "Creative Commons",
            "download_location": "",
        })
    return {"items": items, "total": data.get("result_count"),
            "source": "Openverse", "query": q}


def _strip_html(value: str) -> str:
    value = re.sub(r"<[^>]+>", "", value or "")
    return re.sub(r"\s+", " ", value).strip()


def search_wikimedia(q: str, per: int = 12) -> dict:
    """Wikimedia Commons：只返回 Commons 明确标注授权的真实文件。"""
    params = {
        "action": "query",
        "generator": "search",
        "gsrsearch": q,
        "gsrnamespace": 6,
        "gsrlimit": max(3, min(20, per)),
        "prop": "imageinfo",
        "iiprop": "url|size|extmetadata",
        "iiurlwidth": 1000,
        "format": "json",
        "formatversion": 2,
    }
    url = "https://commons.wikimedia.org/w/api.php?" + urlencode(params)
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "ContentConsole/0.8 (+wechat-real-images)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=9) as response:
            data = json.loads(response.read() or b"{}")
    except Exception as e:
        return {"error": "Wikimedia Commons 检索失败：%s" % str(e)[:140],
                "items": []}
    items = []
    for row in ((data.get("query") or {}).get("pages") or []):
        info = (row.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}

        def field(name):
            return _strip_html(str((meta.get(name) or {}).get("value") or ""))

        full = info.get("url") or ""
        if not full:
            continue
        items.append({
            "id": "wikimedia:" + str(row.get("pageid") or row.get("title") or ""),
            "source": "Wikimedia Commons",
            "thumb": info.get("thumburl") or full,
            "vision": info.get("thumburl") or full,
            "full": full,
            "width": info.get("width") or 0,
            "height": info.get("height") or 0,
            "tags": str(row.get("title") or "").replace("File:", ""),
            "author": field("Artist") or field("Credit"),
            "author_url": "",
            "link": info.get("descriptionurl") or "",
            "license": field("LicenseShortName") or "Wikimedia Commons",
            "license_url": field("LicenseUrl"),
            "download_location": "",
        })
    return {"items": items, "total": len(items),
            "source": "Wikimedia Commons", "query": q}


def search_cc0cn(q: str, per: int = 12) -> dict:
    """CC0图片网（国内可访问）：中文搜索，返回可直接下载的 500px 预览图。"""
    q = (q or "").strip()
    if not q:
        return {"error": "没有搜索词", "items": []}
    for term in ("狗", "犬", "猫", "宠物医院", "宠物食品", "宠物保险",
                 "宠物经济", "宠物", "医疗", "医院", "健康", "教育", "学校",
                 "职场", "商业", "城市", "家庭"):
        if term in q:
            q = term
            break
    else:
        q = re.sub(r"[^\w\u4e00-\u9fff]+", " ", q).strip()[:12]
    post = {
        "tempid": "1",
        "show": "title",
        "tbname": "news",
        "keyboard": q[:50],
    }
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    req = urllib.request.Request(
        "https://cc0.cn/e/search/index.php",
        data=urlencode(post).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "ContentConsole/1.0 (+cc0cn-image-search)",
            "Accept": "text/html,application/xhtml+xml",
        })
    try:
        with opener.open(req, timeout=18) as response:
            text = response.read().decode("utf-8", "replace")
    except Exception as exc:
        return {"error": "CC0.cn 检索失败：%s" % str(exc)[:140], "items": []}

    blocks = re.findall(
        r'<a href="(/image/[^"]+\.html)"[^>]*>.*?'
        r'<img src="(//img\.cc0\.cn/[^"]+!w500\.(?:jpg|png))"'
        r'[^>]*alt="([^"]*)".*?(\d+)×(\d+)\s*PX',
        text, re.S | re.I)
    items, seen = [], set()
    for detail, image, title, width, height in blocks:
        image = ("https:" + image) if image.startswith("//") else image
        if image in seen:
            continue
        seen.add(image)
        title = html_lib.unescape(title).strip()
        items.append({
            "id": "cc0cn:" + image.rsplit("/", 1)[-1],
            "source": "CC0.cn · 500px",
            "thumb": image,
            "vision": image,
            "full": image,
            "url": image,
            "width": 500,
            "height": int(int(height) * 500 / max(1, int(width))),
            "original_width": int(width),
            "original_height": int(height),
            "tags": title,
            "title": title,
            "alt": title[:80],
            "author": "CC0.cn / Pixabay 贡献者",
            "author_url": "",
            "link": "https://cc0.cn" + detail,
            "license": "CC0 / 免费商用，无需署名",
            "download_location": "",
            "_preview_only": True,
        })
        if len(items) >= max(1, min(per, 20)):
            break
    return {"items": items, "total": len(items), "source": "CC0.cn",
            "query": q, "preview_only": True}


def capture_public_image(page_url: str, timeout: int = 65) -> bytes:
    """来源页直接下载被拦截时，用无头浏览器截取页面中最大的公开图片。"""
    parsed = urlparse(page_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("截图地址不合法")
    if not BROWSER_IMAGES.is_file():
        raise RuntimeError("截图组件未部署")
    cache = HERE / ".capture"
    cache.mkdir(parents=True, exist_ok=True)
    out = cache / (uuid.uuid4().hex + ".png")
    try:
        proc = subprocess.run(
            [NODE, str(BROWSER_IMAGES), "capture", page_url, str(out)],
            capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0 or not out.is_file():
            raise RuntimeError(((proc.stdout or "") + (proc.stderr or ""))[-180:])
        return out.read_bytes()
    finally:
        out.unlink(missing_ok=True)


def search_social_images(q: str, per: int = 12) -> dict:
    """搜索中国社媒、论坛与公开报道图片；结果只供人工确认。"""
    if not BROWSER_IMAGES.is_file():
        return {"error": "浏览器图片检索组件未部署", "items": []}
    query = (
        "%s 小红书 微博 知乎 豆瓣 贴吧 微信公众号 "
        "新华社 人民日报 政府官网 实拍"
    ) % (q or "")
    try:
        proc = subprocess.run(
            [NODE, str(BROWSER_IMAGES), "search", query, str(per)],
            capture_output=True, text=True, timeout=55)
        data = json.loads(proc.stdout or "{}")
    except Exception as e:
        return {"error": "社媒图片检索失败：%s" % str(e)[:140], "items": []}
    items = []
    for row in data.get("items") or []:
        thumb = row.get("thumb") or ""
        if not thumb:
            continue
        items.append({
            "id": "social:" + str(abs(hash(thumb))),
            "source": "中国社媒/公开来源 · 搜狗图片",
            "thumb": thumb,
            "vision": thumb,
            "full": row.get("full") or thumb,
            "width": row.get("width") or 0,
            "height": row.get("height") or 0,
            "tags": row.get("title") or "",
            "author": "来源待核",
            "author_url": "",
            "link": row.get("link") or "",
            "license": "需人工确认授权",
            "auto_use": False,
            "requires_permission": True,
            "download_location": "",
        })
    return {"items": items, "total": len(items),
            "source": "社媒/论坛", "query": q}


def _pixabay_wait():
    """Pixabay 免费额度是 100 次/60 秒；多线程预览时把请求拉开一点。"""
    global _pixabay_last
    with _pixabay_lock:
        wait = 0.65 - (time.time() - _pixabay_last)
        if wait > 0:
            time.sleep(wait)
        _pixabay_last = time.time()


def search_pixabay(q: str, per: int = 12) -> dict:
    """Pixabay 图库。API 要求带一个可识别的 User-Agent，否则会直接 403。"""
    key = (img_secrets().get("pixabay") or "").strip()
    if not key:
        return {"error": "还没配置 Pixabay API Key"}
    q = (q or "").strip()[:100]
    if not q:
        return {"error": "没有搜索词", "items": []}

    # Pixabay 条款要求缓存查询结果 24 小时；顺手也能省掉重复请求。
    cache_key = "v3|%s|%d" % (q.lower(), per)
    cache = read_json(PIXABAY_CACHE) or {}
    hit = cache.get(cache_key) or {}
    if hit.get("at") and time.time() - hit["at"] < 24 * 3600:
        out = dict(hit.get("data") or {})
        out["cached"] = True
        return out

    params = {
        "key": key, "q": q, "image_type": "photo",
        "orientation": "horizontal", "safesearch": "true",
        "per_page": max(3, min(50, per)), "min_width": 800,
    }
    url = "https://pixabay.com/api/?" + urlencode(params)
    d = None
    for attempt in range(3):
        _pixabay_wait()
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "ContentConsole/0.5 (+wechat-content-console)",
                "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read() or b"{}")
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(2 + attempt)
                continue
            if e.code == 400:
                return {"error": "Pixabay Key 无效或参数不对（HTTP 400）"}
            if e.code == 403:
                return {"error": "Pixabay 拒绝了请求（HTTP 403，检查 Key）"}
            if e.code == 429:
                return {"error": "Pixabay 请求太频繁，稍后再试（HTTP 429）"}
            return {"error": "Pixabay 返回 HTTP %s" % e.code}
        except Exception as e:
            return {"error": str(e)[:150]}
    if d is None:
        return {"error": "Pixabay 没有返回数据"}

    items = []
    for r in d.get("hits") or []:
        uid = r.get("user_id")
        author = r.get("user") or ""
        items.append({
            "id": "pixabay:" + str(r.get("id")),
            "source": "Pixabay",
            "thumb": r.get("previewURL") or r.get("webformatURL") or "",
            "vision": r.get("webformatURL") or r.get("previewURL") or "",
            "full": r.get("largeImageURL") or r.get("webformatURL") or "",
            "width": r.get("imageWidth") or 0,
            "height": r.get("imageHeight") or 0,
            "tags": r.get("tags") or "",
            "author": author,
            "author_url": ("https://pixabay.com/users/%s-%s/" % (author, uid)
                           if author and uid else ""),
            "link": r.get("pageURL") or "",
            "license": "Pixabay Content License",
            "download_location": "",
        })
    out = {"items": items, "total": d.get("totalHits"), "source": "Pixabay",
           "query": q, "cached": False}

    # 只留最近 24 小时、最多 80 条查询，避免缓存文件无限长。
    now = time.time()
    cache = {k: v for k, v in cache.items()
             if isinstance(v, dict) and now - (v.get("at") or 0) < 24 * 3600}
    cache[cache_key] = {"at": now, "data": out}
    if len(cache) > 80:
        cache = dict(sorted(cache.items(), key=lambda kv: kv[1].get("at") or 0)[-80:])
    try:
        PIXABAY_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return out


def image_search(query: str, which: str = "", per: int = 12,
                 cn_query: str = "", include_social: bool = True) -> dict:
    """并发搜索图库、开放授权社区与论坛来源，合并后交给视觉模型选图。"""
    fn = {"unsplash": search_unsplash, "pixabay": search_pixabay,
          "pexels": search_pexels, "openverse": search_openverse,
          "wikimedia": search_wikimedia, "cc0cn": search_cc0cn,
          "social": search_social_images}
    if which and which not in fn:
        return {"error": "不支持的图库：%s" % which, "items": []}
    secrets = img_secrets()
    if which:
        order = [which] if which in fn else []
    else:
        order = [k for k in ("pixabay", "unsplash", "pexels", "cc0cn")
                 if (secrets.get(k) or "").strip()]
        if "cc0cn" not in order:
            order.append("cc0cn")
        order += ["openverse", "wikimedia"]
        if include_social:
            order.append("social")
    with ThreadPoolExecutor(max_workers=len(order)) as pool:
        outputs = list(pool.map(
            lambda key: (
                key,
                search_social_images(cn_query or query, per)
                if key == "social" else
                fn[key](cn_query or query, per) if key == "cc0cn" else
                fn[key](query, per),
            ),
            order,
        ))
    buckets, errors = [], []
    for key, out in outputs:
        if out.get("items"):
            buckets.append(out.get("items") or [])
        elif out.get("error"):
            errors.append("%s: %s" % (key, out["error"]))
    merged, seen = [], set()
    # 轮询合并，避免单个图库垄断候选。
    for index in range(max((len(x) for x in buckets), default=0)):
        for bucket in buckets:
            if index >= len(bucket):
                continue
            item = bucket[index]
            dedupe = item.get("full") or item.get("id")
            if not dedupe or dedupe in seen:
                continue
            seen.add(dedupe)
            merged.append(item)
    if merged:
        return {"items": merged, "total": len(merged), "source": "多来源",
                "query": query, "tried": order, "errors": errors[:5]}
    return {"error": "没有找到合格图片", "items": [],
            "tried": order, "errors": errors[:5]}


def theme_catalog() -> dict:
    """读排版器的主题清单，保证平台里能选的和其他地方渲染出来的一致。"""
    now = time.time()
    if _theme_cache["value"] and now - _theme_cache["at"] < 3600:
        return _theme_cache["value"]
    code = (
        "import sys, json\n"
        "sys.path.insert(0, %r)\n"
        "import render_article as r\n"
        "from visual_policy import FORMAL_THEMES\n"
        "print(json.dumps({'themes': {k: {'name': v.get('name'), 'paper': v.get('paper'),"
        " 'ink': v.get('ink'), 'accent': v.get('accent')} for k, v in r.THEMES.items()},"
        " 'formal': list(FORMAL_THEMES)}, ensure_ascii=False))"
    ) % str(PIPELINE)
    out = {}
    try:
        r = subprocess.run([PYTHON, "-c", code], capture_output=True, text=True, timeout=30)
        out = json.loads(r.stdout or "{}")
    except Exception:
        out = {}
    if out:
        _theme_cache.update({"at": now, "value": out})
    return out


def accounts_config() -> dict:
    return read_json(ACCOUNTS) or {"accounts": {}}


def account_entry(account: str) -> dict:
    return (accounts_config().get("accounts") or {}).get(account) or {}


def account_keys() -> dict:
    return read_json(ACCOUNT_KEYS) or {}


def write_account_keys(data: dict):
    try:
        ACCOUNT_KEYS.parent.mkdir(parents=True, exist_ok=True)
        ACCOUNT_KEYS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(ACCOUNT_KEYS, 0o600)
    except OSError:
        pass


def wechat_env() -> dict:
    """账号凭证：先看自己的 account-keys.json，再回落到流水线原本的 wechat.env。"""
    env = {}
    f = ROOT / "secrets" / "wechat.env"
    try:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    except OSError:
        pass
    for k, v in (account_keys() or {}).items():
        if isinstance(v, dict):
            # account_add 统一写入 WECHAT_<ALIAS>_*；早期这里只写了小写别名，
            # 导致新加账号在「测试」和草稿接口里读不到凭据。
            prefix = "WECHAT_%s" % k.upper()
            if v.get("appid"):
                env[k + "_APP_ID"] = v["appid"]
                env[prefix + "_APP_ID"] = v["appid"]
            if v.get("secret"):
                env[k + "_APP_SECRET"] = v["secret"]
                env[prefix + "_APP_SECRET"] = v["secret"]
            if v.get("thumb_media_id"):
                env[k + "_THUMB_MEDIA_ID"] = v["thumb_media_id"]
                env[prefix + "_THUMB_MEDIA_ID"] = v["thumb_media_id"]
    return env


def account_credentials(account: str):
    """返回 (appid, secret, thumb_media_id)。"""
    entry = account_entry(account)
    env = wechat_env()
    appid = env.get(entry.get("appid_env") or ("WECHAT_%s_APP_ID" % account.upper()), "")
    secret = env.get(entry.get("secret_env") or ("WECHAT_%s_APP_SECRET" % account.upper()), "")
    thumb_name = entry.get("default_thumb_media_id_env") or ""
    thumb = env.get(thumb_name, "") if thumb_name else ""
    if not thumb:
        thumb = (account_keys().get(account) or {}).get("thumb_media_id") or ""
    return appid, secret, thumb


# ---------------- 公众号账号管理 ----------------

ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,15}$")
ACCOUNT_INFO = HERE / "accounts-info.json"


def wechat_account_info(appid: str, secret: str) -> dict:
    """拿一对凭证去换 token，顺带取回昵称、头像和认证状态。"""
    try:
        body = json.dumps({"grant_type": "client_credential",
                           "appid": appid, "secret": secret}).encode("utf-8")
        req = urllib.request.Request("https://api.weixin.qq.com/cgi-bin/stable_token",
                                     data=body, headers={"Content-Type": "application/json"})
        d = json.loads(urllib.request.urlopen(req, timeout=20).read())
    except Exception as e:
        return {"ok": False, "error": "连不上微信接口：%s" % str(e)[:100]}
    tok = d.get("access_token")
    if not tok:
        return {"ok": False, "error": d.get("errmsg") or ("errcode %s" % d.get("errcode"))}
    info = {}
    try:
        url = ("https://api.weixin.qq.com/cgi-bin/account/getaccountbasicinfo?access_token=%s"
               % tok)
        info = json.loads(urllib.request.urlopen(url, timeout=20).read())
    except Exception:
        info = {}
    return {
        "ok": True,
        "nickname": info.get("nickname") or "",
        "avatar": ((info.get("head_image_info") or {}).get("head_image_url") or ""),
        "account_type": info.get("account_type"),
        "verified": bool((info.get("wx_verify_info") or {}).get("qualification_verify")),
        "principal": info.get("principal_name") or "",
        "signature": ((info.get("signature_info") or {}).get("signature") or "")[:120],
    }


def save_account_info(alias: str, info: dict):
    cache = read_json(ACCOUNT_INFO) or {}
    cache[alias] = dict(info, checked_at=datetime.now(CST).isoformat(timespec="seconds"))
    try:
        ACCOUNT_INFO.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def account_stats(alias: str) -> dict:
    try:
        conn = db()
        try:
            row = conn.execute(
                "SELECT COUNT(*) n,"
                " SUM(CASE WHEN draft_media_id IS NOT NULL THEN 1 ELSE 0 END) d"
                " FROM runs WHERE account=?", (alias,)).fetchone()
            total, drafted = row["n"] or 0, row["d"] or 0
        finally:
            conn.close()
    except Exception:
        total = drafted = 0
    workspace = [d for d in live_job_dirs() if d.parent.name == alias]
    busy = False
    for d in workspace:
        job = read_json(d / "job.json") or {}
        if job.get("run_id") and job_state(job, writer_alive(job["run_id"])) == "running":
            busy = True
    return {"runs": total, "drafted": drafted, "workspace": bool(workspace), "busy": busy}


def accounts_list(owner: str = "", is_admin: bool = False) -> dict:
    cfg = accounts_config()
    cache = read_json(ACCOUNT_INFO) or {}
    profile_names = set((read_json(LOCAL_PROFILES) or {}).get("profiles") or {})
    items = []
    visible = set(user_accounts(owner, is_admin)) if owner else None
    for alias, entry in (cfg.get("accounts") or {}).items():
        if visible is not None and alias not in visible:
            continue
        appid, secret, thumb = account_credentials(alias)
        info = cache.get(alias) or {}
        vertical = valid_vertical(entry.get("vertical"), "pet")
        items.append({
            "id": alias,
            "label": entry.get("label") or alias,
            "vertical": vertical,
            "vertical_label": vertical_info(vertical)["label"],
            "vertical_scope": vertical_info(vertical)["scope"],
            "author": entry.get("default_author") or "",
            "appid": appid,
            "appid_show": (appid[:6] + "…" + appid[-4:]) if len(appid) > 12 else appid,
            "has_secret": bool(secret),
            "has_thumb": bool(thumb),
            "nickname": info.get("nickname") or "",
            "avatar": info.get("avatar") or "",
            "verified": info.get("verified"),
            "account_type": info.get("account_type"),
            "principal": info.get("principal") or "",
            "checked_at": info.get("checked_at") or "",
            "has_profile": alias in profile_names,
            "owner": entry.get("owner") or "",
            **account_stats(alias),
        })
    return {"items": items, "count": len(items)}


def accounts_brief() -> list:
    """给概览用的轻量版：不查库，只读配置和探测缓存。"""
    cfg = accounts_config()
    cache = read_json(ACCOUNT_INFO) or {}
    out = []
    for alias, entry in (cfg.get("accounts") or {}).items():
        info = cache.get(alias) or {}
        vertical = valid_vertical(entry.get("vertical"), "pet")
        out.append({"id": alias, "label": entry.get("label") or alias,
                    "nickname": info.get("nickname") or "",
                    "vertical": vertical,
                    "vertical_label": vertical_info(vertical)["label"]})
    return out


# ---------------- 租户边界：账号归用户 ----------------

DATA = HERE / "data"


def user_dir(uid: str) -> Path:
    d = DATA / (uid or "_shared")
    d.mkdir(parents=True, exist_ok=True)
    return d


def demo_usage_path(uid: str) -> Path:
    return user_dir(uid) / "demo-usage.json"


def demo_status(user: dict | None) -> dict:
    if not user or user.get("role") != DEMO_ROLE:
        return {"can_create": False, "run_id": ""}
    usage = read_json(demo_usage_path(user["id"])) or {}
    run_id = str(usage.get("run_id") or "")
    return {
        "can_create": not bool(run_id or usage.get("created_at")),
        "run_id": run_id,
        "created_at": usage.get("created_at") or "",
    }


def mark_demo_created(uid: str, run_id: str):
    demo_usage_path(uid).write_text(
        json.dumps({
            "run_id": run_id,
            "created_at": datetime.now(CST).isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def claim_accounts(uid: str) -> int:
    """把还没有归属的账号划给这个用户（首次创建管理员时调用）。"""
    cfg = accounts_config()
    n = 0
    for _alias, entry in (cfg.get("accounts") or {}).items():
        if not entry.get("owner"):
            entry["owner"] = uid
            n += 1
    if n:
        account_save_config(cfg)
    return n


def ensure_demo_user() -> dict:
    """Create or refresh the public read-only account and its visible accounts."""
    result = AUTH.upsert_user(DEMO_USERNAME, DEMO_PASSWORD, DEMO_ROLE)
    if not result.get("ok"):
        print("demo account setup failed:", result.get("error"), flush=True)
        return result
    uid = result["user"]["id"]
    cfg = accounts_config()
    changed = False
    for entry in (cfg.get("accounts") or {}).values():
        viewers = entry.get("viewers")
        if not isinstance(viewers, list):
            viewers = []
        if uid not in viewers:
            viewers.append(uid)
            entry["viewers"] = viewers
            changed = True
    if changed and not account_save_config(cfg):
        print("demo account visibility save failed", flush=True)
    return result


def user_accounts(uid: str, is_admin: bool = False) -> list:
    """这个用户名下的账号。

    管理员看得到全部：不然把公众号转交出去之后，自己就再也看不到它，
    连转回来都做不到——那就不叫管理员了。
    """
    user = AUTH.get_user(uid) or {}
    is_demo = user.get("role") == DEMO_ROLE
    out = []
    for alias, entry in (accounts_config().get("accounts") or {}).items():
        viewers = entry.get("viewers")
        if is_admin or (entry.get("owner") or "") == uid or (
                is_demo and isinstance(viewers, list) and uid in viewers):
            out.append(alias)
    return out


def owns_account(uid: str, alias: str, is_admin: bool = False) -> bool:
    return alias in set(user_accounts(uid, is_admin))


def account_save_config(cfg: dict) -> bool:
    try:
        backup = ACCOUNTS.with_name(ACCOUNTS.name + ".bak")
        if ACCOUNTS.is_file() and not backup.exists():
            shutil.copy2(ACCOUNTS, backup)
        ACCOUNTS.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except OSError:
        return False


def apply_vertical_profile(profile: dict, label: str, audience: str, vertical: str) -> dict:
    """给账号档案换成本垂类的定位，避免非宠物号继承宠物文风。"""
    info = vertical_info(vertical)
    profile["vertical"] = vertical
    profile["label"] = label or info["label"]
    profile["audience"] = audience or info["audience"]
    profile["input_mode"] = "user_brief_only"
    profile["writer_instructions"] = (
        "严格遵循用户提供的主题与思路（user brief），禁止自行换题。"
        "本次账号定位为「%s」，只写这个垂类内部且与主题直接相关的内容。"
        "用普通读者能听懂的大白话解释机制、价格、流程和责任，判断必须落在"
        "可核验的公开数据、公开条款或公开价格上。禁止编造亲历、采访、案例、"
        "机构名和数字；没有来源的关键数字不写。结构优先服从 user brief，"
        "标题不超过 32 字，不用恐吓、吊胃口和模板式清单号。"
        "采用成熟编辑体：段落长短有变化，不固定 5 个编号小节；全文只保留"
        "3—6 处真正值得扫读的加粗；减少“不是 A 而是 B”“真正”“本质上”"
        "“换句话说”等重复句式；不要每节机械总结。文章必须与「%s」相关，"
        "不要自行扩展到其他行业。"
        % (info["label"], info["scope"])
    )
    if vertical == "health":
        profile["writer_instructions"] += (
            " 涉及诊疗、用药或检查结论时，必须说明个体差异与就医边界，"
            "不能替代医生诊断，也不推荐具体机构。"
        )
    profile["writer_instructions"] += info.get("writer_rules") or ""
    profile["writer_instructions"] += info.get("title_rules") or ""
    profile["writer_instructions"] += info.get("format_rules") or ""
    profile["voice"] = {
        "tone": "grounded-practical",
        "emotion_level": "low-to-medium",
        "narrator": "observer-with-clear-judgment",
        "title_style": "plain-factual",
        "banned_title_patterns": [
            "必看/震惊/再不看就晚了",
            "吊胃口式留白",
            "纯教科书式科普",
            "脱离垂类的泛泛鸡汤",
        ],
        "allowed_emotions": ["疑惑", "警觉", "克制的不满", "理解", "释然"],
        "signature_moves": [
            "先摆出价格、规则或流程事实，再解释它为什么是这样",
            "把抽象判断落到读者今天能核对、能追问的一件事",
            "结尾回到仍未解决的问题，不用模板式行动号召",
        ],
    }
    if vertical == "shanghai_benefits":
        profile["voice"].update({
            "tone": "brisk-practical",
            "title_style": "factual-urgent",
            "banned_title_patterns": [
                "虚构金额或免费资格",
                "没有依据的最后一天/仅剩",
                "人人可领/全网最低/100%可用",
                "与正文条件不一致的夸大承诺",
            ],
            "signature_moves": [
                "先用金额、场景、区域和截止时间让读者判断是否值得看",
                "每项优惠紧跟官方来源、使用门槛和实际到手价",
                "用图片、插画、账单或入口截图替代大段背景解释",
            ],
        })
    discovery = profile.get("topic_discovery")
    if not isinstance(discovery, dict):
        discovery = {}
    discovery.update({
        "enabled": False,
        "categories": list(info.get("categories") or []),
        "require_story_kernel": True,
    })
    profile["topic_discovery"] = discovery
    return profile


def audience_for_vertical(account: str, vertical: str) -> str:
    """Never let an old pet profile leak into a different vertical."""
    info = vertical_info(vertical)
    profile = (read_json(LOCAL_PROFILES) or {}).get("profiles", {}).get(account) or {}
    profile_vertical = profile.get("vertical")
    if profile_vertical == vertical and profile.get("audience"):
        return profile["audience"]
    if profile_vertical in (None, "") and vertical == "pet" and profile.get("audience"):
        return profile["audience"]
    return info["audience"]


def profile_ensure(alias: str, label: str = "", audience: str = "",
                   vertical: str = "pet", update_existing: bool = False) -> dict:
    """新账号必须同时有内容档案，否则 init 会报「账号未在内容档案中配置」。

    结构配置可以从已有账号复制；定位、文风和类目必须按本账号垂类重建。
    """
    data = read_json(LOCAL_PROFILES) or {}
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        return {"ok": False, "error": "账号内容档案不存在或格式不对"}
    vertical = valid_vertical(vertical)
    if alias in profiles and not update_existing:
        return {"ok": True, "cloned": False}
    base = json.loads(json.dumps(profiles.get("a") or next(iter(profiles.values()))))
    if alias in profiles:
        base = json.loads(json.dumps(profiles[alias]))
        if not audience:
            audience = (base.get("audience") or "").strip()
    apply_vertical_profile(base, label, audience, vertical)
    profiles[alias] = base
    try:
        backup = LOCAL_PROFILES.with_name(LOCAL_PROFILES.name + ".bak")
        if not backup.exists():
            shutil.copy2(LOCAL_PROFILES, backup)
        LOCAL_PROFILES.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": "写内容档案失败：%s" % str(e)[:80]}
    return {"ok": True, "cloned": True, "from": "a"}


def account_add(payload: dict, owner: str = "") -> dict:
    alias = (payload.get("id") or "").strip().lower()
    appid = (payload.get("appid") or "").strip()
    secret = (payload.get("secret") or "").strip()
    vertical = (payload.get("vertical") or "pet").strip()
    if not ACCOUNT_ID_RE.match(alias):
        return {"ok": False, "error": "账号标识用 1—16 位小写字母/数字/-/_，字母或数字开头"}
    if not appid or not secret:
        return {"ok": False, "error": "AppID 和 AppSecret 都要填"}
    if vertical not in VERTICALS:
        return {"ok": False, "error": "不支持的垂类：%s" % vertical[:40]}
    cfg = accounts_config()
    book = cfg.setdefault("accounts", {})
    if alias in book:
        return {"ok": False, "error": "账号标识 %s 已经存在" % alias}
    # 凭证先验一次：错的别写进配置
    probe = wechat_account_info(appid, secret)
    if not probe.get("ok"):
        return {"ok": False, "error": "凭证没通过验证：%s" % str(probe.get("error"))[:120]}
    keys = account_keys()
    keys[alias] = {"appid": appid, "secret": secret,
                   "thumb_media_id": (payload.get("thumb_media_id") or "").strip()}
    write_account_keys(keys)
    book[alias] = {
        "label": (payload.get("label") or "").strip() or probe.get("nickname") or alias,
        "owner": owner,
        "appid_env": "WECHAT_%s_APP_ID" % alias.upper(),
        "secret_env": "WECHAT_%s_APP_SECRET" % alias.upper(),
        "default_author": (payload.get("author") or "").strip() or "编辑团队",
        "default_thumb_media_id_env": "WECHAT_%s_THUMB_MEDIA_ID" % alias.upper(),
        "vertical": vertical,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }
    if not account_save_config(cfg):
        return {"ok": False, "error": "写账号配置失败，检查文件权限"}
    save_account_info(alias, probe)
    # 没有内容档案的话，init 会直接拒绝这个账号，所以这里顺手补一份
    prof = profile_ensure(alias, label=book[alias]["label"],
                          audience=(payload.get("audience") or "").strip(),
                          vertical=vertical, update_existing=True)
    return {"ok": True, "id": alias, "label": book[alias]["label"], "info": probe,
            "vertical": vertical, "vertical_label": vertical_info(vertical)["label"],
            "profile": prof}


def account_update(alias: str, payload: dict) -> dict:
    cfg = accounts_config()
    book = cfg.get("accounts") or {}
    if alias not in book:
        return {"ok": False, "error": "没有这个账号"}
    entry = book[alias]
    previous_vertical = account_vertical(alias)
    vertical = (payload.get("vertical") or "").strip()
    if vertical and vertical not in VERTICALS:
        return {"ok": False, "error": "不支持的垂类：%s" % vertical[:40]}
    for key, field in (("label", "label"), ("author", "default_author")):
        if payload.get(key) is not None:
            entry[field] = (payload.get(key) or "").strip()
    if vertical:
        entry["vertical"] = vertical
    changed_keys = False
    keys = account_keys()
    slot = keys.get(alias) or {}
    appid = (payload.get("appid") or "").strip()
    secret = (payload.get("secret") or "").strip()
    thumb = payload.get("thumb_media_id")
    if appid or secret:
        probe = wechat_account_info(appid or slot.get("appid", ""), secret or slot.get("secret", ""))
        if not probe.get("ok"):
            return {"ok": False, "error": "凭证没通过验证：%s" % str(probe.get("error"))[:120]}
        if appid:
            slot["appid"] = appid
        if secret:
            slot["secret"] = secret
        changed_keys = True
        save_account_info(alias, probe)
    if thumb is not None:
        slot["thumb_media_id"] = (thumb or "").strip()
        changed_keys = True
    if changed_keys:
        keys[alias] = slot
        write_account_keys(keys)
    if not account_save_config(cfg):
        return {"ok": False, "error": "写账号配置失败"}
    if vertical:
        profile_audience = (payload.get("audience") or "").strip()
        if not profile_audience and vertical != previous_vertical:
            profile_audience = vertical_info(vertical)["audience"]
        prof = profile_ensure(alias, label=entry.get("label") or alias,
                              audience=profile_audience,
                              vertical=vertical, update_existing=True)
        if not prof.get("ok"):
            return {"ok": False, "id": alias,
                    "error": "账号已保存，但内容档案更新失败：%s" % prof.get("error")}
    return {"ok": True, "id": alias, "vertical": account_vertical(alias),
            "vertical_label": vertical_info(account_vertical(alias))["label"]}


def account_delete(alias: str, keep_workspace: bool = True) -> dict:
    cfg = accounts_config()
    book = cfg.get("accounts") or {}
    if alias not in book:
        return {"ok": False, "error": "没有这个账号"}
    if len(book) <= 1:
        return {"ok": False, "error": "至少要留一个公众号账号"}
    st = account_stats(alias)
    if st.get("busy"):
        return {"ok": False, "error": "这个账号还有任务在写，先取消或等它完成"}
    moved = ""
    if keep_workspace:
        src = WORK / alias
        if src.is_dir():
            dest = WORK / ("_removed-%s-%s" % (alias, datetime.now(CST).strftime("%Y%m%d%H%M")))
            try:
                shutil.move(str(src), str(dest))
                moved = str(dest)
            except OSError:
                moved = ""
    book.pop(alias, None)
    if not account_save_config(cfg):
        return {"ok": False, "error": "写账号配置失败"}
    keys = account_keys()
    keys.pop(alias, None)
    write_account_keys(keys)
    cache = read_json(ACCOUNT_INFO) or {}
    cache.pop(alias, None)
    try:
        ACCOUNT_INFO.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    _token_cache.pop(alias, None)
    _quota_cache.pop(alias, None)
    return {"ok": True, "id": alias, "workspace_moved": moved,
            "note": "历史任务和归档都保留着；工作区已挪到 %s" % moved if moved else
                    "历史任务和归档都保留着"}


def wechat_token(account: str = "a", force: bool = False) -> str:
    """取 access_token。

    必须全平台共用一个缓存：微信每次取新 token 都会让旧的立刻失效，之前
    概览页和草稿页各自去取，结果互相顶掉，草稿箱就会间歇性报 40001。
    这里优先用 stable_token —— 重复调用返回同一个 token，不会互相挤掉。
    多账号后缓存按账号分开。
    """
    account = account or "a"
    now = time.time()
    cached = _token_cache.get(account) or {}
    if not force and cached.get("value") and now - cached.get("at", 0) < 6000:
        return cached["value"]
    appid, secret, _thumb = account_credentials(account)
    if not appid or not secret:
        raise RuntimeError("账号 %s 还没有配置 AppID / AppSecret" % account)
    data = {}
    try:
        body = json.dumps({"grant_type": "client_credential", "appid": appid,
                           "secret": secret, "force_refresh": bool(force)}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.weixin.qq.com/cgi-bin/stable_token", data=body,
            headers={"Content-Type": "application/json"})
        data = json.loads(urllib.request.urlopen(req, timeout=15).read())
    except Exception:
        data = {}
    if not data.get("access_token"):
        url = ("https://api.weixin.qq.com/cgi-bin/token?grant_type=client_credential"
               "&appid=%s&secret=%s" % (appid, secret))
        data = json.loads(urllib.request.urlopen(url, timeout=15).read())
    tok = data.get("access_token")
    if not tok:
        raise RuntimeError(data.get("errmsg") or "取 access_token 失败")
    _token_cache[account] = {"value": tok, "at": now}
    return tok


def wx_post(path: str, payload: dict, account: str = "a") -> dict:
    """调微信接口。token 被别的调用方顶掉时自动换一个重试一次。"""
    body = json.dumps(payload).encode("utf-8")
    data = {}
    for attempt in (0, 1):
        url = "https://api.weixin.qq.com/cgi-bin/%s?access_token=%s" % (
            path, wechat_token(account, force=attempt == 1))
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json"})
        data = json.loads(urllib.request.urlopen(req, timeout=25).read())
        if data.get("errcode") in (40001, 42001) and attempt == 0:
            continue      # token 过期或被顶掉，强制刷新后再试一次
        break
    return data


def draft_list(offset: int = 0, count: int = 20, account: str = "a") -> dict:
    r = wx_post("draft/batchget", {"offset": offset, "count": count, "no_content": 1}, account)
    if r.get("errcode"):
        return {"error": "%s: %s" % (r.get("errcode"), r.get("errmsg")), "items": []}
    items = []
    for it in r.get("item") or []:
        news = ((it.get("content") or {}).get("news_item") or [{}])[0]
        items.append({
            "media_id": it.get("media_id"),
            "title": news.get("title") or "",
            "digest": news.get("digest") or "",
            "author": news.get("author") or "",
            "url": news.get("url") or "",
            "thumb_url": news.get("thumb_url") or "",
            "thumb_media_id": news.get("thumb_media_id") or "",
            "update_time": it.get("update_time"),
        })
    return {"total": r.get("total_count"), "items": items}


def draft_thumb(media_id: str, account: str = "a"):
    """封面图走服务端代理。

    两个坑：thumb_url 有防盗链，浏览器直接引用只会拿到占位图；而这批封面是
    永久素材，得用 material/get_material，media/get 会报 40007。
    """
    payload = json.dumps({"media_id": media_id}).encode("utf-8")
    for attempt in (0, 1):
        url = ("https://api.weixin.qq.com/cgi-bin/material/get_material?access_token=%s"
               % wechat_token(account, force=attempt == 1))
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as r:
            body = r.read()
            ctype = r.headers.get("Content-Type") or ""
        if body[:1] == b"{":       # 微信出错时返回 JSON 而不是图片
            err = json.loads(body.decode("utf-8", "replace"))
            if err.get("errcode") in (40001, 42001) and attempt == 0:
                continue           # token 被顶掉，换一个再试
            raise RuntimeError(str(err)[:160])
        if not ctype.startswith("image/"):
            # 微信有时把 PNG 也报成 jpeg，按文件头判断更准
            ctype = ("image/png" if body[:8] == b"\x89PNG\r\n\x1a\n"
                     else "image/gif" if body[:3] == b"GIF"
                     else "image/jpeg")
        return body, ctype
    raise RuntimeError("封面素材取不到")


# ---------------- 任务队列 ----------------
#
# 工作区每个账号只有一个槽位，直接新建会顶掉上一轮。这里加一层队列：
# 空闲就直接跑，忙就排队，跑完自动接下一个。

def queue_read() -> list:
    items = read_json(QUEUE_FILE)
    return items if isinstance(items, list) else []


def queue_write(items: list):
    try:
        QUEUE_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def queue_add(payload: dict) -> dict:
    items = queue_read()
    item = dict(payload)
    item["id"] = uuid.uuid4().hex[:12]
    item["queued_at"] = datetime.now(CST).isoformat(timespec="seconds")
    item["queued_at_ts"] = time.time()
    items.append(item)
    queue_write(items)
    return item


def queue_remove(qid: str) -> dict:
    items = queue_read()
    removed = next((i for i in items if i.get("id") == qid), None)
    left = [i for i in items if i.get("id") != qid]
    queue_write(left)
    if removed and removed.get("_billing_hold_id"):
        BILLING.release_hold(removed["_billing_hold_id"])
    return {"ok": len(left) != len(items), "count": len(left)}


def queue_move(qid: str, delta: int) -> dict:
    items = queue_read()
    idx = next((n for n, i in enumerate(items) if i.get("id") == qid), None)
    if idx is None:
        return {"ok": False, "error": "队列里没有这一条"}
    new = max(0, min(len(items) - 1, idx + delta))
    if new != idx:
        items.insert(new, items.pop(idx))
        queue_write(items)
    return {"ok": True, "index": new}


def account_running(account: str) -> int:
    n = 0
    for d in live_job_dirs():
        job = read_json(d / "job.json") or {}
        if (job.get("account") or d.parent.name) != account:
            continue
        rid = job.get("run_id")
        if rid and job_state(job, writer_alive(rid)) == "running":
            n += 1
    return n


def account_busy(account: str) -> bool:
    """只有真正运行中的 Agent 达到并发上限才算忙。

    待推送、已中断的稿件保留在独立工作区，不再堵塞后续生产。
    """
    return account_running(account) >= max(1, PARALLEL_SLOTS)


def queue_tick() -> dict:
    """空闲账号就把队首那一轮拉起来。"""
    started = []
    items = queue_read()
    for account in list(dict.fromkeys(i.get("account") or "a" for i in items)):
        if account_busy(account):
            continue
        item = next((i for i in items if (i.get("account") or "a") == account), None)
        if not item:
            continue
        items = [i for i in items if i is not item]
        queue_write(items)
        res = create_job(item)
        if res.get("ok"):
            started.append({"topic": item.get("topic"), "run_id": res.get("run_id")})
        else:
            # 起不来就退回队列，记原因，别无声丢掉
            item["last_error"] = res.get("error")
            item["tries"] = int(item.get("tries") or 0) + 1
            if item["tries"] < 3:
                items.append(item)
                queue_write(items)
    return {"started": started}


def queue_worker():
    while True:
        try:
            queue_tick()
        except Exception:
            pass
        time.sleep(20)


def kick_queue():
    """推送/归档/取消后立刻试一次队列，不用再等 20 秒轮询。"""
    try:
        threading.Thread(target=queue_tick, daemon=True).start()
    except Exception:
        pass


# ---------------- 选题库 ----------------

def topics_file(uid: str = "") -> Path:
    """候选选题池按用户分：两个人不该共用一份待写清单。"""
    return (user_dir(uid) / "topics.json") if uid else TOPICS_FILE


def topics_read(uid: str = "") -> list:
    items = read_json(topics_file(uid))
    return items if isinstance(items, list) else []


def topics_write(items: list, uid: str = ""):
    try:
        topics_file(uid).write_text(json.dumps(items, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    except OSError:
        pass


def archive_state(cmd: str) -> dict:
    """读归档技能的状态：它只管去重和抢占，找题仍然要靠 agent。"""
    if not ARCHIVE_SCRIPT.is_file():
        return {"error": "归档技能不在服务器上"}
    try:
        r = subprocess.run([PYTHON, str(ARCHIVE_SCRIPT), cmd, "--project-root", str(ROOT)],
                           capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout or "{}")
    except Exception as e:
        return {"error": str(e)[:160]}


# ---------------- 自动选题：平台层负责选题，流水线照旧收 provided brief ----------------
#
# 账号档案里写的是 input_mode=user_brief_only，明确禁止流水线自己换题。
# 所以选题这件事由控制台在「之前」做完，交给流水线的仍然是确定好的主题+思路。

# 去重用的归一化：把空白和各类标点去掉（中英文引号都要算），再比字符串
_STRIP_RE = re.compile("[" + re.escape(" \t\r\n，。！？、：；\"'“”‘’（）()【】[]《》!?.,:;·—-") + "]+")


def norm_topic(s: str) -> str:
    return _STRIP_RE.sub("", str(s or ""))


def used_topics(account: str = "a") -> set:
    """已经用过的题目：选题历史 + 平台索引 + 题库消耗记录。"""
    used = set()
    hist = read_json(WORK / account / "topic-history.json") or {}
    for t in hist.get("topics") or []:
        used.add(norm_topic(t.get("topic")))
    try:
        conn = db()
        try:
            for r in conn.execute("SELECT topic FROM runs"):
                used.add(norm_topic(r["topic"]))
        finally:
            conn.close()
    except Exception:
        pass
    for t in read_json(TOPIC_USED) or []:
        if isinstance(t, dict):
            if t.get("account") and t["account"] != account:
                continue          # 别的号写过的不算重复
            used.add(norm_topic(t.get("title")))
        else:
            used.add(norm_topic(t))
    return used


def mark_topic_used(title: str, run_id: str = "", source: str = "", account: str = "a",
                    vertical: str = ""):
    items = read_json(TOPIC_USED)
    items = items if isinstance(items, list) else []
    items.append({"title": title, "run_id": run_id, "source": source,
                  "account": account, "vertical": vertical,
                  "at": datetime.now(CST).isoformat(timespec="seconds")})
    try:
        TOPIC_USED.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def starter_brief(title: str) -> str:
    """候选池里的题目可能只有一句话，补一个能直接开工的骨架。"""
    return ("- 先把「%s」这件事的现状摆清楚：现在是什么规则、什么价格\n"
            "- 找出 2—3 组可核验的公开数据或公开条款支撑判断\n"
            "- 说清读者最容易踩的那个坑，以及它为什么容易踩\n"
            "- 给一个能直接用的判断标准或问价清单\n"
            "- 结尾回到还没解决的问题，不要模板式收尾" % title)


def topic_goal(title: str, category: str = "") -> str:
    """按搜索意图粗分内容目标，供全自动策略和复盘使用。"""
    text = "%s %s" % (title or "", category or "")
    if any(x in text for x in ("多少钱", "价格", "费用", "成本", "报销", "免费",
                               "随访", "体检", "医保", "值不值", "怎么选", "先买",
                               "优惠", "消费券", "补贴", "折扣", "满减", "以旧换新",
                               "停车", "充电")):
        return "search"
    if any(x in text for x in ("为什么", "变化", "争议", "误区", "真相", "冲突", "背后")):
        return "share"
    if any(x in text for x in ("流程", "规则", "标准", "清单", "怎么办", "如何")):
        return "trust"
    return "trust"


def build_topic_card(account: str, vertical: str, title: str, brief: str,
                     category: str = "", source: str = "") -> dict:
    clean_brief = re.sub(r"^\s*[-*•]\s*", "", brief or "", flags=re.M)
    problem = next((x.strip() for x in clean_brief.splitlines()
                    if x.strip() and not x.startswith(("目标读者", "内容目标", "标题策略"))),
                   title)
    goal = topic_goal(title, category)
    goal_label = {"search": "搜索获取", "share": "分享传播", "trust": "信任建设"}[goal]
    evidence_targets = ["权威公开条款或指南", "可核验价格或公开数据", "适用边界与例外"]
    why_now = "先核实近期公开规则、价格或数据变化；若没有时效变化，按长期问题写，不假装热点。"
    information_gain = "至少提供一组公开依据，并把规则、价格或流程整理成可执行的判断顺序。"
    if vertical == "shanghai_benefits":
        evidence_targets = [
            "上海官方活动公告或办理入口",
            "平台或商家活动页、适用门店与使用规则",
            "最后核验时间、有效期和实际到手价",
            "不可叠加、预约、名额和用户资格限制",
        ]
        why_now = "优惠有明确时效，必须核对当前仍可领取、购买和核销。"
        information_gain = "把来源、资格、门槛、到期时间和最终实付整理成可直接使用的判断顺序。"
        title_strategy = (
            "12—26 字；具体区域/对象 + 金额、名额或截止时间 + 损失感；"
            "允许适度制造紧迫感，但所有数字和资格必须能在正文兑现"
        )
    else:
        title_strategy = "具体对象 + 明确变化/代价 + 可兑现的阅读理由"
    return {
        "goal": goal,
        "goal_label": goal_label,
        "audience": audience_for_vertical(account, vertical),
        "problem": problem[:160],
        "why_now": why_now,
        "information_gain": information_gain,
        "evidence_targets": evidence_targets,
        "title_strategy": title_strategy,
        "source": source or "平台补全",
    }


def normalize_topic_card(value, account: str, vertical: str, title: str,
                         brief: str, category: str = "", source: str = "") -> dict:
    base = build_topic_card(account, vertical, title, brief, category, source)
    if not isinstance(value, dict):
        return base
    out = dict(base)
    for key in ("audience", "problem", "why_now", "information_gain", "title_strategy"):
        if isinstance(value.get(key), str) and value[key].strip():
            out[key] = value[key].strip()[:400]
    goal = (value.get("goal") or "").strip()
    if goal in ("search", "share", "trust"):
        out["goal"] = goal
        out["goal_label"] = {"search": "搜索获取", "share": "分享传播",
                             "trust": "信任建设"}[goal]
    evidence = value.get("evidence_targets")
    if isinstance(evidence, list):
        out["evidence_targets"] = [str(x).strip()[:100] for x in evidence
                                   if str(x).strip()][:6] or base["evidence_targets"]
    return out


def topic_card_markdown(card: dict) -> str:
    evidence = "；".join(card.get("evidence_targets") or [])
    return (
        "- 内容目标：%s\n"
        "- 目标读者：%s\n"
        "- 读者问题：%s\n"
        "- 为什么现在写：%s\n"
        "- 信息增量：%s\n"
        "- 证据目标：%s\n"
        "- 标题策略：%s"
        % (card.get("goal_label") or "", card.get("audience") or "",
           card.get("problem") or "", card.get("why_now") or "",
           card.get("information_gain") or "", evidence,
           card.get("title_strategy") or "")
    )


def vertical_topic_brief(title: str, focus: str) -> str:
    return (
        "- 先把「%s」的事实边界摆清楚：适用对象、现行规则和真实价格区间\n"
        "- 重点核对：%s；至少找到 2 组可公开验证的依据\n"
        "- 找出读者最容易误解或踩坑的一步，解释它为什么会发生\n"
        "- 给一个今天就能使用的判断标准、问价清单或核查步骤"
        % (title, focus)
    )


def vertical_topic_candidates(vertical: str) -> list:
    """种子题 + 类目×题型，持续提供足够宽但不串行的选题面。"""
    info = vertical_info(vertical)
    out = []
    seen = set()
    for title, focus in info.get("seeds") or []:
        if title not in seen:
            out.append({"title": title, "brief": vertical_topic_brief(title, focus),
                        "category": info["label"], "source": "垂类种子"})
            seen.add(title)
    for item in vertical_angles(vertical):
        if item["title"] in seen:
            continue
        out.append({
            "title": item["title"],
            "brief": vertical_topic_brief(item["title"], item["note"]),
            "category": item["category"],
            "source": "垂类组合",
        })
        seen.add(item["title"])
    return out


def auto_topic(account: str = "a", exclude=None, consume: bool = True, uid: str = "",
               vertical: str = "") -> dict:
    """按「候选池 → 题库」的顺序挑一个没用过的题。

    consume=False 时只预览不记账——否则用户点一下「让 AI 定题」又取消，
    这个题就被白白消耗掉了。
    """
    vertical = valid_vertical(vertical or account_vertical(account))
    used = used_topics(account)
    for t in (exclude or []):
        used.add(norm_topic(t))

    pool = [it for it in topics_read(uid)
            if norm_topic(it.get("title")) not in used
            and (not it.get("vertical") or it.get("vertical") == vertical)]
    if pool:
        it = random.choice(pool)
        if consume:
            topics_write([x for x in topics_read(uid) if x.get("id") != it.get("id")], uid)
            mark_topic_used(it["title"], source="候选池", account=account,
                            vertical=vertical)
        brief = (it.get("note") or "").strip()
        brief = brief if len(brief) >= 20 else starter_brief(it["title"])
        return {"topic": it["title"], "source": "候选池",
                "vertical": vertical,
                "brief": brief,
                "topic_card": normalize_topic_card(
                    it.get("topic_card"), account, vertical, it["title"], brief,
                    category=it.get("category") or "", source="候选池")}

    candidates = []
    bank_path = {
        "pet": TOPIC_BANK,
        "shanghai_benefits": HERE / "topic_bank_shanghai_benefits.json",
    }.get(vertical)
    bank = (read_json(bank_path) or {}).get("topics") or [] if bank_path else []
    for t in bank:
        candidates.append({
            "title": t.get("title") or "",
            "brief": t.get("brief") or starter_brief(t.get("title") or ""),
            "source": "题库 · %s" % (t.get("category") or ""),
        })
    candidates.extend(vertical_topic_candidates(vertical))
    eligible, seen = [], set()
    for t in candidates:
        title = (t.get("title") or "").strip()
        if not title or title in seen:
            continue
        seen.add(title)
        if norm_topic(title) not in used:
            eligible.append(t)
    if eligible:
        t = random.choice(eligible)
        title = t["title"]
        if consume:
            mark_topic_used(title, source=t.get("source") or "垂类",
                            account=account, vertical=vertical)
        brief = t.get("brief") or starter_brief(title)
        return {"topic": title, "source": t.get("source") or "垂类",
                "brief": brief, "vertical": vertical,
                "topic_card": normalize_topic_card(
                    t.get("topic_card"), account, vertical, title, brief,
                    category=t.get("category") or "",
                    source=t.get("source") or "垂类")}

    return {"error": "这个垂类的可用选题暂时用完了。可以在「选题」页手工加题，"
                     "或让 AI 定题生成一个新角度。"}


def deepseek_api_key() -> str:
    """Read the same fixed DeepSeek credential used by Codex profiles."""
    value = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if value:
        return value
    try:
        for line in DEEPSEEK_ENV.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("DEEPSEEK_API_KEY="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


def responses_text(data: dict) -> str:
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            text = content.get("text") or content.get("output_text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts).strip()


def topic_ai_cache_file(uid: str) -> Path:
    return user_dir(uid) / "topic-ai-cache.json"


TITLE_STYLE_PRESETS = (
    ("紧迫利益", "具体金额、截止时间或本周机会放在前半句"),
    ("直接问句", "用一个读者真的会问的问题开头，但不要连续反问"),
    ("账单计算", "用一份账单、预算或到手价作为标题核心"),
    ("同店比价", "同一门店或同类商品跨平台、跨渠道比较"),
    ("避坑核查", "指出看起来便宜但实际用不了的条件"),
    ("场景路线", "从通勤、周末、亲子或社区生活场景进入"),
    ("规则拆解", "从一条公开规则、资格或流程切入"),
    ("结果前置", "先给能省多少、能领什么或会错过什么"),
)


def build_topic_plan(categories: list, count: int) -> list:
    """随机但均衡地分配类目和标题句式，避免整批同一模板。"""
    groups = [x for x in categories if x] or ["城市生活福利"]
    target = max(1, min(10, count))
    rng = random.SystemRandom()
    plan = []
    while len(plan) < target:
        shuffled = list(groups)
        rng.shuffle(shuffled)
        plan.extend(shuffled)
    styles = list(TITLE_STYLE_PRESETS)
    rng.shuffle(styles)
    while len(styles) < target:
        repeat = list(TITLE_STYLE_PRESETS)
        rng.shuffle(repeat)
        styles.extend(repeat)
    return [
        {"category": category, "style": styles[i][0], "style_hint": styles[i][1]}
        for i, category in enumerate(plan[:target])
    ]


def topic_title_signature(title: str) -> str:
    text = norm_topic(title)
    for prefix in ("上海", "上海人", "本周", "这周", "月底前"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def topic_titles_too_similar(left: str, right: str) -> bool:
    a, b = topic_title_signature(left), topic_title_signature(right)
    if not a or not b:
        return False
    if a[:6] == b[:6]:
        return True
    bigrams_a = {a[i:i + 2] for i in range(max(1, len(a) - 1))}
    bigrams_b = {b[i:i + 2] for i in range(max(1, len(b) - 1))}
    union = bigrams_a | bigrams_b
    jaccard = len(bigrams_a & bigrams_b) / len(union) if union else 0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return jaccard >= 0.58 or ratio >= 0.72


def model_topics_fast(account: str, vertical: str, exclude=None, count: int = 10) -> list:
    """One direct deepseek-flash request; no Codex CLI or skill bootstrap."""
    key = deepseek_api_key()
    if not key:
        return []
    vertical = valid_vertical(vertical or account_vertical(account))
    info = vertical_info(vertical)
    profile = (read_json(LOCAL_PROFILES) or {}).get("profiles", {}).get(account) or {}
    hist = read_json(WORK / account / "topic-history.json") or {}
    written = [str(t.get("topic") or "").strip()
               for t in (hist.get("topics") or []) if t.get("topic")]
    written = written[-36:]
    requested = max(1, min(10, count))
    generation_count = min(10, requested + 4)
    plan = build_topic_plan(info.get("categories") or [], generation_count)
    plan_text = "\n".join(
        "%d. 类目=%s；标题风格=%s；要求=%s"
        % (index, row["category"], row["style"], row["style_hint"])
        for index, row in enumerate(plan, 1)
    )
    prompt = (
        "你是「%s」的公众号内容策划。生成 %d 个可直接执行的候选选题。\n"
        "账号定位：%s\n垂类：%s\n选题范围：%s\n"
        "本垂类资料规则：%s\n"
        "本垂类标题规则：%s\n"
        "本垂类呈现规则：%s\n"
        "近期已写题目：%s\n"
        "本批必须严格按以下类目和标题风格逐项生成，不得擅自换类目：\n%s\n"
        "每个题必须能用公开数据、公开条款或公开价格核验，不能编造案例；"
        "标题不超过 32 字，大白话，不用震惊体、连续反问或「不是 A 而是 B」句式。"
        "%d 个标题的前 6 个字不得重复，不能都把“上海”“本周”“别错过”放在开头；"
        "句式和信息顺序必须随指定风格变化。"
        "brief 写 4 条，每条一句话，最后一条给读者可执行的判断标准。"
        "本批题目的对象、利益、证据和叙事入口必须明显不同。\n"
        '只输出合法 JSON，不要 Markdown，不要解释：'
        '{"topics":[{"title":"...","category":"...","title_style":"...",'
        '"brief":"- ...\\n- ...\\n- ...\\n- ...",'
        '"topic_card":{"goal":"search|share|trust","audience":"...",'
        '"problem":"...","why_now":"...","information_gain":"...",'
        '"evidence_targets":["..."],"title_strategy":"..."}}]}'
        % (profile.get("label") or account,
           generation_count,
           audience_for_vertical(account, vertical),
           info["label"],
           " / ".join(info.get("categories") or []),
           info.get("writer_rules") or "所有关键事实必须能由公开资料核验。",
           info.get("title_rules") or "标题必须具体、真实、能兑现。",
           info.get("format_rules") or "优先使用短段落、来源链接和必要配图。",
           "、".join(written) or "（还没有）",
           plan_text,
           generation_count)
    )
    body = json.dumps({
        "model": "deepseek-flash",
        "input": prompt,
        "max_output_tokens": 5200,
        "reasoning": {"effort": "none"},
        "store": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.deepseek.com/responses",
        data=body,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "ContentConsole/0.9 (+fast-topic)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TOPIC_AI_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return []
    text = responses_text(payload)
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    used = used_topics(account)
    for title in exclude or []:
        used.add(norm_topic(title))
    out, seen = [], set()
    prior_titles = written + [str(x or "").strip() for x in (exclude or [])]
    for index, item in enumerate(data.get("topics") or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:32]
        brief = str(item.get("brief") or "").strip()
        normalized = norm_topic(title)
        if len(title) < 4 or len(brief) < 20:
            continue
        if normalized in used or normalized in seen:
            continue
        if any(topic_titles_too_similar(title, old)
               for old in prior_titles + [x.get("topic") for x in out]):
            continue
        seen.add(normalized)
        assigned = plan[index] if index < len(plan) else plan[-1]
        category = str(item.get("category") or "").strip()
        if category not in (info.get("categories") or []):
            category = assigned["category"]
        title_style = str(item.get("title_style") or "").strip() or assigned["style"]
        card = normalize_topic_card(item.get("topic_card"), account, vertical,
                                    title, brief, category=category, source="AI")
        card["title_style"] = title_style
        out.append({"topic": title, "brief": brief, "source": "AI",
                    "vertical": vertical, "category": category,
                    "title_style": title_style, "topic_card": card})
    return out[:requested]


def model_topics_cached(account: str = "a", vertical: str = "", exclude=None,
                        uid: str = "", count: int = 10) -> list:
    """Return a batch and reuse it until the caller asks for a fresh batch."""
    vertical = valid_vertical(vertical or account_vertical(account))
    count = max(1, min(10, count))
    cache_file = topic_ai_cache_file(uid)
    bucket_key = "%s::%s::v%d" % (account, vertical, TOPIC_AI_PROMPT_VERSION)
    now = int(time.time())
    with TOPIC_AI_LOCK:
        root = read_json(cache_file) or {}
        bucket = root.get(bucket_key) if isinstance(root, dict) else None
        items = (bucket or {}).get("items") or []
        generated_at = int((bucket or {}).get("generated_at") or 0)
        used = used_topics(account)
        for title in exclude or []:
            used.add(norm_topic(title))
        available = [
            item for item in items
            if isinstance(item, dict)
            and norm_topic(item.get("topic")) not in used
        ]
        if available and now - generated_at <= TOPIC_AI_CACHE_TTL:
            return available[:count]

        extra = list(exclude or []) + [item.get("topic") for item in available]
        fresh = model_topics_fast(account, vertical, exclude=extra, count=count)
        result = fresh[:count]
        seen = set(exclude or []) | {item.get("topic") for item in result}
        while len(result) < count:
            fallback = auto_topic(account, exclude=list(seen), consume=False,
                                  uid=uid, vertical=vertical)
            title = fallback.get("topic")
            if fallback.get("error") or not title or title in seen:
                break
            if any(topic_titles_too_similar(title, item.get("topic") or "")
                   for item in result):
                seen.add(title)
                continue
            seen.add(title)
            result.append(fallback)
        if not result:
            return []
        root = root if isinstance(root, dict) else {}
        root[bucket_key] = {
            "generated_at": now,
            "items": result,
            "prompt_version": TOPIC_AI_PROMPT_VERSION,
        }
        try:
            cache_file.write_text(json.dumps(root, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        except OSError:
            pass
        return result[:count]


def model_topic_cached(account: str = "a", vertical: str = "",
                       exclude=None, uid: str = "") -> dict | None:
    items = model_topics_cached(account, vertical, exclude=exclude, uid=uid, count=1)
    return items[0] if items else None


def pick_topic(account: str = "a", use_model: bool = False, uid: str = "",
               vertical: str = "") -> dict:
    vertical = valid_vertical(vertical or account_vertical(account))
    if use_model:
        picked = model_topic_cached(account, vertical, uid=uid)
        if picked:
            mark_topic_used(picked["topic"], source=picked["source"], account=account,
                            vertical=vertical)
            return picked
    return auto_topic(account, uid=uid, vertical=vertical)


def suggest_topic(account: str = "a", exclude=None, use_model: bool = False,
                  uid: str = "", vertical: str = "") -> dict:
    """只给建议，不消耗题目。"""
    vertical = valid_vertical(vertical or account_vertical(account))
    if use_model:
        picked = model_topic_cached(account, vertical, exclude=exclude, uid=uid)
        if picked:
            return picked
    return auto_topic(account, exclude=exclude, consume=False, uid=uid, vertical=vertical)


def suggest_topics_batch(account: str = "a", exclude=None, uid: str = "",
                         vertical: str = "", count: int = 10) -> list:
    """Give the picker a complete batch instead of one topic per click."""
    vertical = valid_vertical(vertical or account_vertical(account))
    items = model_topics_cached(account, vertical, exclude=exclude, uid=uid,
                                count=count)
    if items:
        return items
    result, seen = [], set(exclude or [])
    while len(result) < max(1, min(10, count)):
        fallback = auto_topic(account, exclude=list(seen), consume=False,
                              uid=uid, vertical=vertical)
        title = fallback.get("topic")
        if fallback.get("error") or not title or title in seen:
            break
        seen.add(title)
        result.append(fallback)
    return result


# ---------------- 数据复盘 ----------------

def metrics_read() -> dict:
    return read_json(METRICS_FILE) or {}


def metrics_write(data: dict):
    try:
        METRICS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def article_source(run_id: str):
    """拿到这一轮最新的 article.md：优先工作区，其次归档快照。"""
    src = find_live(run_id)
    if src and (src / "article.md").is_file():
        return src / "article.md"
    snap = SNAP / run_id / "article.md"
    return snap if snap.is_file() else None


def image_preview(path: Path, width: int = 960, quality: int = 82) -> Path:
    """生成可缓存的 WebP 展示图，避免每次详情页加载原尺寸封面。"""
    from PIL import Image, ImageOps
    st = path.stat()
    key = hashlib.sha256(
        ("%s|%s|%s|%s|%s" % (
            path.resolve(), st.st_mtime_ns, st.st_size, width, quality
        )).encode("utf-8")).hexdigest()[:32]
    THUMB_CACHE.mkdir(parents=True, exist_ok=True)
    out = THUMB_CACHE / (key + ".webp")
    if out.is_file():
        return out
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source)
        if image.width > width:
            height = max(1, round(image.height * width / image.width))
            image = image.resize((width, height), Image.LANCZOS)
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        tmp = out.with_name("." + out.name + ".tmp")
        image.save(tmp, "WEBP", quality=quality, method=5)
        tmp.replace(out)
    return out


def md_to_html(text: str) -> str:
    """写作阶段还没有排版产物，先把 Markdown 粗略渲染出来，好让人能边写边看。"""
    parts = []
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        img = re.match(r"^!\[(.*?)\]\((.+?)\)$", line)
        if img:
            parts.append('<section style="margin:22px 0;text-align:center">'
                         '<img src="%s" alt="%s" style="width:100%%;border-radius:8px">'
                         "</section>" % (esc_html(img.group(2)), esc_html(img.group(1))))
            continue
        body = re.sub(r"\*\*(.+?)\*\*", r"<u>\1</u>", esc_html(line))
        if line.startswith("## "):
            parts.append("<h2>%s</h2>" % body[3:])
        elif line.startswith("# "):
            parts.append("<h1>%s</h1>" % body[2:])
        else:
            parts.append("<p>%s</p>" % body)
    return "\n".join(parts)


# ---------------- 归档层 ----------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS runs("
        "run_id TEXT PRIMARY KEY, account TEXT, vertical TEXT, topic TEXT, lane TEXT, state TEXT,"
        "body_chars INTEGER, score REAL, grade TEXT, blocking INTEGER,"
        "cover_backend TEXT, draft_media_id TEXT,"
        "created_at TEXT, updated_at TEXT, indexed_at TEXT)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    if "vertical" not in cols:
        try:
            conn.execute("ALTER TABLE runs ADD COLUMN vertical TEXT")
        except sqlite3.OperationalError:
            # 多线程首次同时打开旧库时，另一个连接可能已经补过这一列。
            pass
    # 每个阶段的真实耗时，用来给正在跑的任务估算剩余时间
    conn.execute(
        "CREATE TABLE IF NOT EXISTS stage_times("
        "run_id TEXT, stage TEXT, ms INTEGER, band TEXT, at TEXT,"
        "PRIMARY KEY(run_id, stage))")
    return conn


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def live_job_dirs() -> list:
    """所有工作槽位里正在用的一轮。

    槽 0 是历史沿用的 work/<account>/current；槽 1 以后放在 work-slots/ 下，
    这样同一个账号可以并行跑多篇，而不用改流水线的路径约定。
    """
    out = []
    if WORK.is_dir():
        out += [p for p in WORK.glob("*/current") if (p / "job.json").exists()]
    slot_root = WORK.parent / "work-slots"
    if slot_root.is_dir():
        out += [p for p in slot_root.glob("*/*/current") if (p / "job.json").exists()]
    return out


def snapshot(run_id: str, src: Path) -> Path:
    dst = SNAP / run_id
    dst.mkdir(parents=True, exist_ok=True)
    for name in SNAPSHOT_FILES:
        f = src / name
        if f.is_file():
            shutil.copy2(f, dst / name)
    for d in SNAPSHOT_DIRS:
        s = src / d
        if not s.is_dir():
            continue
        t = dst / d
        t.mkdir(parents=True, exist_ok=True)
        for f in s.iterdir():
            if f.is_file():
                shutil.copy2(f, t / f.name)
    return dst


def scan() -> int:
    """把 work/ 下每一轮的产物归档并写索引，返回更新的条数。"""
    updated = 0
    billing_actions = []
    with _lock:
        conn = db()
        try:
            for src in live_job_dirs():
                job = read_json(src / "job.json")
                if not job or not job.get("run_id"):
                    continue
                rid = job["run_id"]
                if overrides().get(rid, {}).get("hidden"):
                    continue  # 已被人工归档的任务不再重新索引
                state = job_state(job, writer_alive(rid))
                billing_actions.append((rid, state))
                art = src / "article.md"
                body = article_body_chars(
                    art.read_text(encoding="utf-8", errors="replace")
                ) if art.exists() else ""
                st = ((job.get("stages") or {}).get("write") or {}).get("details") or {}
                draft = read_json(src / "draft-result.json") or {}
                cover_stage = ((job.get("stages") or {}).get("cover") or {}).get("details") or {}
                cover_backend = draft.get("cover_backend") or (
                    cover_stage.get("backend") or "").split(";")[0]
                row = conn.execute(
                    "SELECT updated_at, body_chars, state, score, grade, blocking,"
                    " account, vertical, cover_backend"
                    " FROM runs WHERE run_id=?",
                    (rid,)).fetchone()
                # 去重要把所有「可能变」的字段都比一遍。只比 updated_at 和字数不够：
                # 账号归属这类改动不会体现在这两个字段上，改了就永远不刷新。
                if (row and row["updated_at"] == job.get("updated_at")
                        and row["body_chars"] == body
                        and row["state"] == state
                        and str(row["score"] if row["score"] is not None else "")
                            == str(st.get("quality_score") or "")
                        and str(row["grade"] or "") == str(st.get("quality_grade") or "")
                        and str(row["blocking"] if row["blocking"] is not None else "")
                            == str(st.get("quality_blocking_count") or "")
                        and row["account"] == job.get("account")
                        and row["vertical"] == (job.get("vertical") or valid_vertical(
                            account_vertical(job.get("account") or "")))
                        and row["cover_backend"] == cover_backend
                        and ((not (src / "growth.json").is_file())
                             or (SNAP / rid / "growth.json").is_file())
                        and (SNAP / rid).is_dir()):
                    continue
                snapshot(rid, src)
                conn.execute(
                    "INSERT INTO runs(run_id,account,vertical,topic,lane,state,"
                    "body_chars,score,grade,blocking,"
                    "cover_backend,draft_media_id,created_at,updated_at,indexed_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(run_id) DO UPDATE SET account=excluded.account,"
                    " vertical=excluded.vertical, topic=excluded.topic,"
                    " lane=excluded.lane, state=excluded.state,"
                    " body_chars=excluded.body_chars, score=excluded.score, grade=excluded.grade,"
                    " blocking=excluded.blocking, cover_backend=excluded.cover_backend,"
                    " draft_media_id=excluded.draft_media_id, updated_at=excluded.updated_at,"
                    " indexed_at=excluded.indexed_at",
                    (rid, job.get("account"),
                     job.get("vertical") or valid_vertical(account_vertical(job.get("account") or "")),
                     job.get("topic"), job.get("lane"), job.get("state"),
                     body, st.get("quality_score"), st.get("quality_grade"),
                     st.get("quality_blocking_count"), cover_backend,
                     draft.get("draft_media_id"), job.get("created_at"), job.get("updated_at"),
                     datetime.now(CST).isoformat(timespec="seconds")))
                # 顺手把各阶段耗时记下来，用于估算在跑任务的剩余时间
                band = ((job.get("article_shape") or {}).get("body_band")) or ""
                for name, info in (job.get("stages") or {}).items():
                    ms = (info or {}).get("duration_ms")
                    if not isinstance(ms, int) or ms <= 0:
                        continue
                    conn.execute(
                        "INSERT INTO stage_times(run_id,stage,ms,band,at) VALUES(?,?,?,?,?)"
                        " ON CONFLICT(run_id,stage) DO UPDATE SET ms=excluded.ms",
                        (rid, name, ms, band,
                         datetime.now(CST).isoformat(timespec="seconds")))
                updated += 1
            conn.commit()
        finally:
            conn.close()
    # 计费表和 runs 表在同一个 SQLite 文件中。等 runs 的连接提交并关闭后
    # 再冻结/结算额度，避免两个写事务互相等待。
    for rid, state in billing_actions:
        try:
            if state in ("ready", "drafted"):
                BILLING.settle_run(rid)
            elif state in ("cancelled", "failed", "interrupted", "blocked"):
                BILLING.release_run(rid)
        except Exception:
            # 计费异常不能让任务归档和页面扫描整体失败；管理员可从账本核对。
            pass
    return updated


def billing_sync():
    """不依赖页面刷新，后台持续把已完成/失败任务转为计费结果。"""
    for src in live_job_dirs():
        try:
            job = read_json(src / "job.json") or {}
            rid = job.get("run_id")
            if not rid:
                continue
            state = job_state(job, writer_alive(rid))
            if state in ("ready", "drafted"):
                BILLING.settle_run(rid)
            elif state in ("cancelled", "failed", "interrupted", "blocked"):
                BILLING.release_run(rid)
        except Exception:
            continue


def billing_worker():
    while True:
        try:
            billing_sync()
        except Exception:
            pass
        time.sleep(12)


def row_to_dict(r) -> dict:
    d = dict(r)
    d["vertical"] = valid_vertical(
        d.get("vertical") or account_vertical(d.get("account") or ""))
    d["vertical_label"] = vertical_info(d["vertical"])["label"]
    for k in ("created_at", "updated_at"):
        v = d.get(k)
        if v:
            try:
                d[k + "_local"] = (datetime.fromisoformat(v.replace("Z", "+00:00"))
                                   .astimezone(CST).isoformat())
            except Exception:
                pass
    return d


# ---------------- 执行层 ----------------

_engine_cache = {"at": 0.0, "value": None}


def engine_status() -> dict:
    now = time.time()
    if _engine_cache["value"] and now - _engine_cache["at"] < 10:
        return dict(_engine_cache["value"])
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "hermes-gateway"],
                           capture_output=True, text=True, timeout=10)
        gw = (r.stdout or "").strip() or "unknown"
    except Exception as e:
        gw = "error: " + str(e)
    out = {"gateway": gw,
           "pipeline": "ok" if (PIPELINE / "pipeline_runtime.py").is_file() else "missing",
           "accounts": "ok" if ACCOUNTS.is_file() else "missing",
           "writer_skills": writer_skill_status(),
           "agent_backends": agent_runner.status()}
    _engine_cache.update({"at": now, "value": out})
    return dict(out)


def writer_skill_status() -> dict:
    """写作技能是否真的装进了 writer profile，而不是只留在本机 Codex。"""
    out = {}
    for name in EDITORIAL_SKILLS:
        matches = list(WRITER_SKILLS_DIR.glob("*/%s/SKILL.md" % name))
        out[name] = "ok" if matches else "missing"
    return out


def find_live(run_id: str):
    for d in live_job_dirs():
        if (read_json(d / "job.json") or {}).get("run_id") == run_id:
            return d
    return None


# ---------------- 建任务：调流水线 init，再拉起写作 agent ----------------

WRITER_PROMPT = """你是公众号内容流水线的编辑型写作执行者。项目根目录 /root/wechat-skill。

本轮任务：完成「写作 → 自检 → 去 AI 味 → prepare」，让流水线进入待推送状态。
选题只能来自工作区里的 user-brief.md，不要自己换题、不要扫热点。

本轮内容模式：__WRITING_MODE_LABEL__。
__WRITING_MODE_DESC__
__WRITING_MODE_RULES__

本轮已预加载三个写作技能：wechat-human-editor（公众号声口与叙事编辑）、
shuorenhua（事实保真的最小文字清理）、grounded-citations（来源与论断边界）。
不要调用 article-writing、公众号爆款模板或营销销售页技能；它们固定五节、
核心判断、行动框架和自我评审清单的结构会制造报告腔，与本次编辑规范冲突。

预算（很重要，别超）：
- 全程工具调用控制在 20 次以内，绝对不超过 30 次；
- 前 6 次调用内必须形成正文；把文件读取预算留给真正需要的规则和产物，
  不要逐个读取 auto_images.py / auto_growth.py / auto_cover.py 的源码，
  到对应步骤直接执行命令即可；
- 联网搜索最多 2 轮、每轮最多 3 个查询；平台已提供 research.md 时最多补搜 1 轮；
- 超预算就停下来交付当前最好的一版，没查实的地方写进最终汇报。
宁可少写一个数字，也不要为了凑数据多花十分钟——读者要的是判断，不是资料汇编。

严格按顺序执行，每步都要真的运行命令并读结果：

1. 读 /root/wechat-skill/.agents/skills/wechat-content-pipeline/SKILL.md（方式 2 的规矩），
   并读 /root/content-console/EDITORIAL_STYLE.md。后者是成熟公众号编辑体的硬规则；
   如果旧 writing checklist 与它冲突，事实、字数和安全门禁仍服从 checklist，
   但小标题数量、段落节奏、加粗密度和句式必须服从 EDITORIAL_STYLE.md。
   如果 __LEARNING__ 存在，同时读取账号长期写作记忆。它只影响选题角度、结构、
   节奏、标题和声音，不得覆盖 brief、事实、来源或安全约束。
   账号记忆里有 mode_rules 时，只应用 __WRITING_MODE_KEY__ 对应的一组规则，
   不要把精简规则套到详细版，也不要用详细规则把精简版重新拉长。
   viral_patterns 只作为高层写法判断，必须遵守其中的 guard，不能复制样例句子。
   这份记忆里有一部分是从同赛道高表现好文章里学来的**编辑方法**：
   那是别人的编辑经验，不是要你模仿的句式，更不要照抄它们的句子和标题。
2. 读 __JOB__/user-brief.md，把其中的「内容垂类」当作硬边界。
   只在本次垂类范围内写作，不要因为账号历史或模板而改到其他行业。
   同时读完「选题决策卡」：目标读者、读者问题、为什么现在写、信息增量和证据目标。
   写作中至少落实信息增量；做不到时补事实和规则，不靠形容词放大。
   如果 __JOB__/research.md 存在，把它一起读完：优先引用其中的来源与数字；
   资料卡里没有的数字不要凭印象补，也不要把同一件事再搜一遍。
   如果 __JOB__/trend.md 存在，也读它：那是同赛道最近爆掉的文章和数据水位，
   用来判断「这个角度现在有没有人在看」「读者关心什么」。
   但它只是事实参考，不是写作模板：
   不要照搬爆款标题的句式，不要为了像它们而加 emoji、凑互动问句或固定段落结构；
   爆款写过的题要换成本垂类里的新对象，或给出更具体的规则、价格和判断顺序。
   标题写法仍然服从 EDITORIAL_STYLE.md。
   如果 __JOB__/account-benchmark.json 存在，读它的 accounts 字段：
   那是同赛道头部公众号的运营画像（更新节奏、爆款率、互动结构）。
   只借鉴他们「选什么题、怎么排信息」的做法，不要模仿他们的措辞和立场。
   如果 __JOB__/samples.md 存在，它必须读完再动笔——那是同赛道通过质量门槛的真实高表现
   文章全文，是你的学习样本。你要自己从里面看出：它们开头怎么起、
   信息按什么顺序排、证据怎么摆（挂什么出处）、结尾怎么收。
   学的是手法，不是文本：禁止复制它们的句子、标题、比喻和案例，
   素材要重新找。读完先写 __JOB__/imitation-note.md：
   写清你仿照了哪几篇的哪个具体手法，以及你打算怎么用。
   注意这里写空话等于没写：「学习了爆款写法」「参考了优秀文章」都不算数，
   要写出「《样本2》用数据落差开头，我这一篇也用注册证三套期限的落差起手」这种。
3. python3 /root/wechat-skill/.agents/skills/wechat-content-pipeline/scripts/pipeline_runtime.py begin --job __JOBJSON__
   begin 返回的合同里，若仍写着“第一人称、强情感、每段加粗或固定 5 节”，
   这些模板要求已被 EDITORIAL_STYLE.md 覆盖。保留字数、唯一标题、事实和
   路径等硬门禁；声口默认用克制的观察者，不强行写“我”。
4. 按 writing_contract 写 __JOB__/article.md，标题、案例、数据和判断都必须
   与本次垂类直接相关。写作前读
   /root/wechat-skill/.agents/skills/wechat-viral-writer/references/writing-checklist.md。
   硬要求：唯一一级标题且 ≤32 字；按本次内容模式使用 __SECTION_COUNT__ 个 ## 小节；
   正文落在 contract 给的 body_band；段落长短有变化，80% 不超过 220 字，
   一句话短段只用于独立事实或真实转折，不按比例硬凑，也不连续堆成格言；
   全文 **加粗 3—6 处，最多 8 处**，不要每段加粗；
   不使用连续“一、二、三、四、五”编号（问答/步骤型除外）。
   “不是 A，而是 B”全文最多 1 次；“真正”“本质上”“换句话说”“这意味着”各最多 1 次；
   禁止机械“首先—其次—最后”、满屏反问、每节末尾总结、伪造场景/亲历/采访。
   关键数字必须有公开来源，机构名只能来自可核验公开材料；读不懂的专名先解释。
   正文每一节先过三问：读者能不能在脑中看到具体对象？这句话能否被证明或证伪？
   同一句话换给竞品账号是否也成立？三问不能至少过两问，否则根据事实重写。
   写正文前先在脑内提出 10 个标题候选，再用 score_draft.py --titles 比较；
   最终标题必须能兑现正文，不能只负责点击。标题里的数字和绝对判断必须能
   直接指向正文里的同口径、同适用人群证据；不能把局部研究、特定年龄或特定
   检查项目的比例写成所有人通用的结论。
5. 自检并修到通过：
   python3 /root/wechat-skill/.agents/skills/wechat-content-pipeline/scripts/pipeline_runtime.py check --job __JOBJSON__
   必须 status=ok、score≥75、blocking=0。不通过就按 problems 改 article.md 重跑。
   最多往返 3 轮：3 轮仍未通过就停下，保留当前最好的一版，把剩余问题写进最终汇报。
   不要为了追求满分反复重写——时间成本比那几分高得多。

   查证纪律：先用你已经确知的常识、公开规则和价格区间写，只在关键数字拿不准时做定向搜索。
   不要开局铺一批搜索再动笔；先成稿，缺哪组数据再补哪一组。
6. 做一次真正的真人编辑，不再只做关键词替换。先读
   /root/content-console/skills/wechat-human-editor/SKILL.md 及其两份 references，
   再读 /root/content-console/skills/shuorenhua/SKILL.md，并再次对照
   /root/content-console/EDITORIAL_STYLE.md，就地改写 __JOB__/article.md。
   先按 wechat-human-editor 标注段落功能：哪些只给事实，哪些解释机制，哪些承担
   作者判断，哪些只是写作提示或重复总结。删掉最后两类；连续结论段合并；允许
   完整机制段稍长；让对象、数字、时间、金额和责任主体承担转场。
   不要求每段下结论、不要求每节总结、不强制回扣开头或加行动号召。一句话短段
   只保留真正独立的事实或转折，删掉为了“有节奏”而制造的格言。
   声口服从 user-brief：可以写“我会怎么选”，但不得把它写成亲历；可以保留
   不确定和适用范围，不得把推断抬成事实。不得新增事实、数字、案例、引语、
   现场、采访或群体意见。
   然后用 shuorenhua 的 structural 模式做最后一轮保真清理，只修赘语、病句和
   重复包装，不做第二次全文创作。逐句核对数字、条件、责任主体和否定关系；
   任何新增断言或丢失限定都放回，没有明确编辑收益的句子保持原样。
6b. 运行独立终审，让另一个 Agent 重新读 user-brief、research.md 和 article.md：
   python3 /root/content-console/review_article.py --job __JOBJSON__ --timeout 120
   审稿结果是参考和修改结果，不是新的写作邀请。读取 __JOB__/reviewer-notes.md，
   确认它只修改事实支撑、标题兑现、结构、声音和配图位置；若审稿新增了任何事实，
   立即撤销那处改动。审稿失败或超时不影响后续流程，但不得假装已通过。
   120 秒内没有完成就读取 __JOB__/reviewer.log，把它视为「终审跳过」，立即继续第 7 步；
   不要等待、轮询或尝试终止该子进程。
7. 跑 AI 模板感体检：
   python3 /root/content-console/style_audit.py --article __JOB__/article.md --json-out __JOB__/style-audit.json --min-score 82
   未通过时只按 issues 定点修改，最多再改 2 轮。重点处理 bold_density、
   paragraph_rhythm、heading_template、phrase_repeat、report_voice、
   aphorism_density、cta_tail，不要为了分数删除事实。
   然后跑最终 check；若字数或分数越界，再修一次。
   生成关键数字证据表：
   python3 /root/content-console/claim_audit.py --job __JOBJSON__ --json-out __JOB__/evidence-map.json --min-score 80
   未通过时补公开来源或改成定性表达，不得编造出处。
   跑爆款对标评测（拿同赛道合格高表现文章当尺子量这篇稿子）：
   python3 /root/content-console/benchmark_quality.py --article __JOB__/article.md --corpus __JOB__/corpus.json --json-out __JOB__/benchmark.json
   门槛是同赛道高表现文章自己的平均分（benchmark.json 里的 min_score）。
   没达到就按 benchmark.json 的 gaps 逐项改：
   带出处的段落占比不够 → 给关键事实挂上具体来源；
   可转发结论句占比不够 → 每个小节收一句能单独截图的判断；
   带数字的段落占比不够 → 把「很多」「大部分」换成具体量级；
   开头场景代入不够 → 前三行直接对读者说话，给一个他刚经历过的场景；
   标题指向人群或张力词不够 → 改标题，写清给谁看、风险在哪。
   即使总分够了，只要 benchmark.json 里有维度 score 为 0
   （而 baseline_median 大于 0，说明这个特征整篇都没有），也必须改掉再交。
   最多改 2 轮，每轮改完重跑一次评测。改不动就如实说明，不要靠加废话凑分数。
   生成合规扫描结果：
   python3 /root/content-console/compliance_scan.py --job __JOBJSON__ --json-out __JOB__/compliance.json --min-score 80
   命中高危表述时按 issues 改写这些句子，不要删掉事实。
   注意：合规扫描认得"最高级""100%""根治"这类广告法禁用词，
   但它对"最好的办法""唯一的宠物"这类正常表达会误判，
   只改 confirmed 里的命中，不要为了分数改写正常句子。
   跑学习样本重合审计：
   python3 /root/content-console/originality_audit.py --article __JOB__/article.md --samples __JOB__/samples.md --json-out __JOB__/originality.json
   必须 status=ok：不得出现连续 80 字以上照搬、样本片段覆盖正文超过 2.5%，
   或标题与样本高度相似。命中时改写对应句子、标题或信息顺序；
   不能只换同义词来躲检查，也不能为了降重牺牲事实、数字和责任主体。
   最终改写完成后记账：
   python3 /root/wechat-skill/.agents/skills/wechat-content-pipeline/scripts/pipeline_job.py stage --job __JOBJSON__ --name humanize --status completed --detail "pass=wechat-human-editor+reviewer+shuorenhua;intensity=editorial"
8. 写 __JOB__/digest.txt：一句 ≤50 字的摘要。
9. 自动配图（必须执行一次）：
   python3 /root/content-console/auto_images.py --job __JOBJSON__
   平台按 image_policy.illustration_mode 执行。默认 code_agent：调用独立
   illustrator Codex Skill 绘制 5—8 张原创二次元/漫画/图表插图，失败时回退
   本地代码渲染；两者都不调用 AI 生图模型。real 使用真实授权图库；handraw
   才使用生图模型。已有图会自动跳过。
10. 传播素材（必须执行一次）：
    python3 /root/content-console/auto_growth.py --job __JOBJSON__
    生成 5 个标题候选、3 个封面短句、搜一搜关键词、朋友圈/社群文案和小红书草稿。
    只写 growth.json，不改正文；失败也不要停。
11. 封面（必须执行一次）：
    python3 /root/content-console/auto_cover.py --job __JOBJSON__
    知识解释类文章默认生成 handraw-style 无字手绘封面，再由本地字体排标题；
    生成失败时才搜索真实授权照片，最后退回文字封面。AI 封面必须明确标记。
    封面优先使用 growth.json 里的封面短句。
12. 封面与正文配图体检：
    python3 /root/content-console/visual_audit.py --job __JOBJSON__ --json-out __JOB__/visual-audit.json --min-score 80
    低于 80 分时只修改封面短句、图片数量或小节映射等可控问题，不得伪造来源。
13. python3 /root/wechat-skill/.agents/skills/wechat-content-pipeline/scripts/pipeline_runtime.py prepare --job __JOBJSON__

不要运行 finish（推送由控制台按钮触发）。不要改 job.json 以外的流水线代码。
最后用九行汇报：主题 / 最终字数 / 质量分 / AI 模板感分数 / 证据表分数 / 视觉体检分数 / 配图张数 / 封面来源 / 传播素材是否生成。
"""


def _run(cmd: list, timeout=180):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def writer_prompt_for_job(job_dir: Path, job: dict | None = None) -> str:
    """Render every writer placeholder, including the selected content mode."""
    job = job if isinstance(job, dict) else (read_json(job_dir / "job.json") or {})
    writing_mode = job.get("writing_mode") or DEFAULT_WRITING_MODE
    mode_cfg = WRITING_MODES.get(writing_mode, WRITING_MODES[DEFAULT_WRITING_MODE])
    section_count = str(mode_cfg.get("heading_count") or 3)
    account = re.sub(r"[^a-z0-9_-]+", "",
                     str(job.get("account") or "a").lower()) or "a"
    learning_path = WORK / account / "learning" / "profile.json"
    return (
        WRITER_PROMPT
        .replace("__JOB__", str(job_dir))
        .replace("__JOBJSON__", str(job_dir / "job.json"))
        .replace("__LEARNING__", str(learning_path))
        .replace("__WRITING_MODE_KEY__", writing_mode)
        .replace("__WRITING_MODE_LABEL__", mode_cfg["label"])
        .replace("__WRITING_MODE_DESC__", mode_cfg["desc"])
        .replace("__WRITING_MODE_RULES__", mode_cfg["rules"])
        .replace("__SECTION_COUNT__", section_count)
    )


def spawn_writer(job_dir: Path, run_id: str) -> str:
    """拉起 writer agent 执行一轮写作。返回日志路径。"""
    LOGS.mkdir(parents=True, exist_ok=True)
    lp = log_path(run_id)
    # 日志只追加不清理会越滚越大，超过 2MB 就转存一份
    try:
        if lp.is_file() and lp.stat().st_size > 2 * 1024 * 1024:
            lp.replace(lp.with_name(lp.name + ".1"))
    except OSError:
        pass
    job = read_json(job_dir / "job.json") or {}
    prompt = writer_prompt_for_job(job_dir, job)
    check = agent_runner.preflight("writer")
    if not check["ok"]:
        raise RuntimeError("写作后端配置无效：" + (check.get("error") or "未知错误"))
    invocation = agent_runner.prepare(
        "writer", prompt, list(EDITORIAL_SKILLS), reasoning="medium",
        cwd="/root", event_root=LOGS / "agents" / run_id,
    )
    with open(lp, "ab") as fh:
        fh.write(("\n\n===== retry %s =====\n" % datetime.now(CST).isoformat(timespec="seconds"))
                 .encode("utf-8"))
        fh.write("执行服务已启动\n".encode("utf-8"))
        proc = agent_runner.launch(invocation, fh)
    (LOGS / (run_id + ".pid")).write_text(str(proc.pid))
    (LOGS / (run_id + ".backend")).write_text(invocation["backend"])
    return str(lp)


def cancel_run(run_id: str) -> dict:
    pf = LOGS / (run_id + ".pid")
    if not pf.is_file():
        return {"ok": False, "error": "没有记录到执行进程"}
    try:
        pid = int(pf.read_text().strip())
    except Exception:
        return {"ok": False, "error": "进程记录损坏"}
    # 安全护栏：PID 会被系统复用，杀之前先确认这确实是我们拉起的 agent
    try:
        desc = subprocess.run(["ps", "-o", "cmd=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception as e:
        return {"ok": False, "error": "无法确认进程：" + str(e)}
    backend = writer_backend(run_id, desc)
    if not agent_runner.process_belongs(backend, desc):
        return {"ok": False, "error": "该进程已经不是内容流水线的 agent，已跳过（可能已结束）"}
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        return {"ok": False, "error": "进程已经结束了"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    set_override(run_id, cancelled_at=datetime.now(CST).isoformat(timespec="seconds"))
    BILLING.release_run(run_id)
    scan()
    kick_queue()
    return {"ok": True, "pid": pid}


def _check_inputs(topic: str, lane: str, brief: str, manuscript: str):
    """拦住乱填：这类输入会让写作 agent 白跑二十多分钟。"""
    t = (topic or "").strip()
    if len(t) < 4:
        return "主题太短，至少写 4 个字"
    if sum(1 for c in t if "\u4e00" <= c <= "\u9fff") < 2:
        return "主题里几乎没有中文，确认一下是不是填错了"
    if lane == "brief":
        if len((brief or "").strip()) < 20:
            return "思路太短，至少写 20 个字（这决定成稿质量）"
    else:
        if len((manuscript or "").strip()) < 200:
            return "成稿太短，至少 200 字"
    return None


def guess_lane(text: str) -> str:
    """只给一段内容时，判断这是「给个思路」还是「已有成稿」。

    和界面上的识别逻辑保持同一套规则，避免前后端判断不一致。
    """
    t = (text or "").strip()
    if not t:
        return "brief"
    if t.startswith("#"):
        return "manuscript"
    paras = [x.strip() for x in t.splitlines()
             if x.strip() and not x.strip()[0] in "-*•0123456789"]
    if len(t) >= 800 and len(paras) >= 4:
        if sum(len(x) for x in paras) / len(paras) >= 80:
            return "manuscript"
    return "brief"


def guess_topic(text: str, limit: int = 32) -> str:
    """从内容里挑一句能当工作标题的话。"""
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("#").strip()
        line = re.sub(r"^[-*•\d.、)\s]+", "", line).strip()
        if len(line) >= 4:
            return line[:limit]
    return ""


def normalize_job(payload: dict) -> dict:
    """把用户输入归一成一轮任务该有的样子。

    返回的 dict 里带 error 键就是校验没过；成功时一定含 account/topic/lane。
    抽出来单独跑，是为了让「直接开工」和「排队」两条路走同一套校验。
    """
    account = (payload.get("account") or "a").strip()
    topic = (payload.get("topic") or "").strip()
    brief = (payload.get("brief") or "").strip()
    manuscript = (payload.get("manuscript") or "").strip()
    content = (payload.get("content") or "").strip()
    lane = (payload.get("lane") or "auto").strip()
    profiles = (payload.get("profiles") or "").strip()
    requested_vertical = (payload.get("vertical") or "").strip()
    if requested_vertical and requested_vertical not in VERTICALS:
        return {"error": "不支持的垂类：%s" % requested_vertical[:40]}
    vertical = valid_vertical(requested_vertical or account_vertical(account))
    auto_push = payload.get("auto_push") is True

    # 界面只要求填一个框：贴进来什么，这里就归到对应的通道
    if content and not (brief or manuscript):
        if lane not in ("brief", "manuscript"):
            lane = guess_lane(content)
        if lane == "manuscript":
            manuscript = content
        else:
            brief = content
    if lane not in ("brief", "manuscript"):
        lane = guess_lane(manuscript or brief)

    if lane == "brief" and not brief:
        return {"error": "至少写几句想法，或者贴一段写好的正文"}
    if lane == "manuscript" and not manuscript:
        return {"error": "方式 1 必须粘贴成稿正文"}

    if not topic:
        topic = guess_topic(manuscript or brief)
        if not topic:
            return {"error": "内容太短，写点想法或贴一段正文都行"}
    bad = _check_inputs(topic, lane, brief, manuscript)
    if bad:
        return {"error": bad}

    style = payload.get("style") or {}
    structures = {s[0] for s in STYLE_STRUCTURES}
    bands = {b[0] for b in STYLE_BANDS}
    structure = (style.get("structure") or "").strip()
    band = (style.get("band") or "").strip()
    theme = (style.get("theme") or "").strip()
    if band and band not in bands:
        band = ""
    requested_mode = (payload.get("writing_mode") or style.get("mode") or "").strip()
    forced_mode = vertical_info(vertical).get("forced_writing_mode")
    if forced_mode in WRITING_MODES:
        requested_mode = forced_mode
    if requested_mode:
        if requested_mode not in WRITING_MODES:
            return {"error": "不支持的内容模式：%s" % requested_mode[:20]}
        writing_mode = requested_mode
        band = WRITING_MODES[writing_mode]["band"]
    elif band == "short":
        writing_mode = "concise"
    elif band == "long":
        writing_mode = "detailed"
    else:
        writing_mode = vertical_info(vertical).get(
            "default_writing_mode") or DEFAULT_WRITING_MODE
        if writing_mode not in WRITING_MODES:
            writing_mode = DEFAULT_WRITING_MODE
        band = WRITING_MODES[writing_mode]["band"]
    image_policy = payload.get("image_policy")
    if not isinstance(image_policy, dict):
        image_policy = {}
    topic_card = normalize_topic_card(payload.get("topic_card"), account, vertical,
                                      topic, brief)
    return {"account": account, "topic": topic, "lane": lane,
            "brief": brief, "manuscript": manuscript, "profiles": profiles,
            "vertical": vertical, "auto_push": auto_push, "topic_card": topic_card,
            "writing_mode": writing_mode,
            "image_policy": image_policy,
            "style": {"structure": structure if structure in structures else "",
                      "band": band if band in bands else "",
                      "theme": theme, "mode": writing_mode}}


def submit_job(payload: dict) -> dict:
    """空闲就直接开工，账号上有任务在跑就排队。

    owner 必须传：账号是租户边界，没这道校验的话，任何登录用户都能
    指定别人的账号建任务，直接写进别人的工作区。
    """
    norm = normalize_job(payload)
    if norm.get("error"):
        return {"ok": False, "error": norm["error"]}
    account = norm["account"]
    owner = (payload.get("owner") or "").strip()
    if owner:
        mine = user_accounts(owner, bool(payload.get("_is_admin")))
        if not mine:
            return {"ok": False,
                    "error": "你名下还没有公众号，先去「公众号」页添加一个，再建任务"}
        if account not in mine:
            return {"ok": False, "error": "账号 %s 不在你名下" % account}
        norm["owner"] = owner
    is_admin = bool(payload.get("_is_admin"))
    if owner and BILLING.config.enforce and not (
            is_admin and BILLING.config.admin_exempt):
        hold = BILLING.reserve(owner)
        if not hold.get("ok"):
            return {"ok": False, "needs_payment": True,
                    "error": hold.get("error") or "文章额度不足",
                    "billing": hold}
        norm["_billing_hold_id"] = hold["hold_id"]
        norm["_billing_user_id"] = owner
    elif owner:
        norm["_billing_user_id"] = owner
    if owner:
        norm["_is_admin"] = is_admin
    if account_busy(account):
        item = queue_add(norm)
        pending = [i for i in queue_read() if (i.get("account") or "a") == account]
        return {"ok": True, "queued": True, "queue_id": item["id"],
                "position": len(pending), "topic": norm["topic"],
                "lane": norm["lane"]}
    return create_job(norm)


_create_job_lock = threading.Lock()


def _write_preparation(job_json: Path, job_dir: Path, info: dict):
    payload = dict(info)
    try:
        (job_dir / "preparation.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    job = read_json(job_json) or {}
    job["preparation"] = payload
    tmp = job_json.with_name("job.json.tmp")
    try:
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(job_json)
    except OSError:
        pass


def _prepare_and_start_writer(job_dir: Path, job_json: Path, run_id: str,
                              account: str, vertical: str, topic: str,
                              brief: str, vinfo: dict):
    """Keep slow research and benchmark work away from the create request."""
    started = time.time()
    started_at = datetime.now(CST).isoformat(timespec="seconds")
    notes = []
    _write_preparation(job_json, job_dir, {
        "status": "running",
        "started_at": started_at,
        "message": "正在并行准备资料与爆款参考",
    })
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            research_future = pool.submit(pre_research, topic, brief, job_dir)
            trend_future = pool.submit(pre_trend, vertical, job_dir)
            research_info = research_future.result()
            trend_info = trend_future.result()
        if research_info.get("ok"):
            notes.append("检索 %d 条" % (research_info.get("results") or 0))
        if trend_info.get("ok"):
            notes.append("爆款参考 %d 篇" % (trend_info.get("articles") or 0))

        _write_preparation(job_json, job_dir, {
            "status": "running",
            "started_at": started_at,
            "message": "资料已准备，正在提炼爆款规律与账号画像",
            "notes": notes[:],
        })
        agent_info = pre_agents(vertical, job_dir)
        if (agent_info.get("trend_agent") or {}).get("ok"):
            notes.append("爆款规律已提炼")

        _write_preparation(job_json, job_dir, {
            "status": "running",
            "started_at": started_at,
            "message": "正在更新账号写作记忆",
            "notes": notes[:],
        })
        train_info = pre_train(account, vertical,
                               ",".join(vinfo.get("categories") or [])[:120],
                               job_dir=job_dir)
        if train_info.get("ok") and train_info.get("samples"):
            notes.append("学习 %d 篇样本" % train_info["samples"])

        _write_preparation(job_json, job_dir, {
            "status": "starting",
            "started_at": started_at,
            "message": "准备完成，正在启动写作",
            "notes": notes[:],
        })
        log_file = spawn_writer(job_dir, run_id)
        completed_at = datetime.now(CST).isoformat(timespec="seconds")
        _write_preparation(job_json, job_dir, {
            "status": "completed",
            "started_at": started_at,
            "completed_at": completed_at,
            "duration_ms": int((time.time() - started) * 1000),
            "message": "资料准备完成，写作已启动",
            "notes": notes[:],
            "log": log_file,
        })
    except Exception as exc:
        error = str(exc)[:300]
        _write_preparation(job_json, job_dir, {
            "status": "failed",
            "started_at": started_at,
            "completed_at": datetime.now(CST).isoformat(timespec="seconds"),
            "duration_ms": int((time.time() - started) * 1000),
            "message": "准备或启动失败",
            "error": error,
            "notes": notes[:],
        })
        try:
            BILLING.release_run(run_id)
        except Exception:
            pass
    finally:
        scan()


def _finish_manuscript_background(job_dir: Path, job_json: Path, run_id: str,
                                  auto_push: bool):
    started = time.time()
    started_at = datetime.now(CST).isoformat(timespec="seconds")
    notes = []
    _write_preparation(job_json, job_dir, {
        "status": "running",
        "started_at": started_at,
        "message": "正文已保存，正在生成配图、封面和传播素材",
    })
    try:
        im = auto_images_for_job(job_json)
        if im.get("inserted"):
            notes.append("配图 %d 张" % im["inserted"])
        gr = auto_growth_for_job(job_json)
        if gr.get("status") == "completed":
            notes.append("传播素材已生成")
        cv = auto_cover_for_job(job_json)
        if cv.get("backend"):
            notes.append("封面已生成")
        push_result = None
        if auto_push:
            push_result = run_finish(run_id, enforce_style=True)
            notes.append("已自动推送草稿箱" if push_result.get("ok")
                         else "自动推送未完成")
        _write_preparation(job_json, job_dir, {
            "status": "completed",
            "started_at": started_at,
            "completed_at": datetime.now(CST).isoformat(timespec="seconds"),
            "duration_ms": int((time.time() - started) * 1000),
            "message": "配图与交付准备完成",
            "notes": notes,
            "auto_push_result": push_result,
        })
    except Exception as exc:
        _write_preparation(job_json, job_dir, {
            "status": "failed",
            "started_at": started_at,
            "completed_at": datetime.now(CST).isoformat(timespec="seconds"),
            "duration_ms": int((time.time() - started) * 1000),
            "message": "配图或交付准备失败",
            "error": str(exc)[:300],
            "notes": notes,
        })
        try:
            BILLING.release_run(run_id)
        except Exception:
            pass
    finally:
        scan()


def _create_job_locked_impl(payload: dict) -> dict:
    norm = normalize_job(payload)
    if norm.get("error"):
        return {"ok": False, "error": norm["error"]}
    account = norm["account"]
    billing_hold = (payload.get("_billing_hold_id") or "").strip()
    billing_user = (payload.get("_billing_user_id") or "").strip()
    norm["_billing_hold_id"] = billing_hold
    norm["_billing_user_id"] = billing_user
    norm["_is_admin"] = bool(payload.get("_is_admin"))
    # 队列里的任务会被后台线程拉起来执行，这里再校验一次归属：
    # 队列文件是磁盘上的，不能假设它一定没被改过。
    owner = (payload.get("owner") or "").strip()
    if owner and account not in user_accounts(owner, bool(payload.get("_is_admin"))):
        return {"ok": False, "error": "账号 %s 不在任务发起人名下" % account}
    topic = norm["topic"]
    lane = norm["lane"]
    brief = norm["brief"]
    manuscript = norm["manuscript"]
    profiles = norm["profiles"]
    vertical = norm["vertical"]
    vinfo = vertical_info(vertical)
    auto_push = bool(norm.get("auto_push"))
    topic_card = norm.get("topic_card") or {}
    writing_mode = norm.get("writing_mode") or DEFAULT_WRITING_MODE
    mode_cfg = WRITING_MODES[writing_mode]

    # 找空闲槽位。每个槽位目录独立，所以同一账号可以并行跑多篇；
    # 被「待推送」占着的槽位不覆盖（那是还没推出去的稿子）。
    slot = free_slot(account)
    if slot < 0:
        return {"ok": False,
                "error": "账号 %s 的并行槽位都占满了（有还没推送的稿子）。"
                         "先推送或归档其中一篇，再建新的。" % account}
    base = slot_base(slot)
    job_dir = base / account / "current"

    # 这个槽位里如果还留着上一轮，先归档再覆盖；残留的 running 阶段要用 --force-new 丢弃
    stale = False
    prev = read_json(job_dir / "job.json") or {}
    prid = prev.get("run_id")
    if prid:
        snapshot(prid, job_dir)
        stale = True
    # 把账号级选题历史带给新槽位，别让结构轮换看不到之前写过的
    sync_history_to_slot(slot, account)

    if not profiles and LOCAL_PROFILES.is_file():
        profiles = str(LOCAL_PROFILES)

    cmd = [PYTHON, str(PIPELINE / "pipeline_job.py"), "init",
           "--project-root", str(ROOT), "--work-dir", str(base),
           "--account", account,
           "--topic", topic, "--lane", lane]
    if stale:
        cmd.append("--force-new")
    if profiles:
        cmd += ["--profiles", profiles]
    if lane == "brief":
        cmd.append("--humanize")
    r = _run(cmd)
    if r.returncode != 0:
        return {"ok": False, "error": "init 失败", "log": (r.stdout or "") + (r.stderr or "")}

    job_json = job_dir / "job.json"
    job = read_json(job_json) or {}
    rid = job.get("run_id")
    if not rid:
        return {"ok": False, "error": "init 后没有拿到 run_id"}
    if billing_hold:
        bound = BILLING.bind(billing_hold, rid, billing_user)
        if not bound.get("ok"):
            return {"ok": False, "error": bound.get("error") or "额度绑定失败"}

    # 账号绑定默认垂类；任务可以按本次选择临时覆盖，不改账号配置。
    # 把边界同时写进 job.json 和 user-brief，写作 agent 两边都能读到。
    job["vertical"] = vertical
    job["vertical_label"] = vinfo["label"]
    job["vertical_scope"] = vinfo["scope"]
    job["auto_push"] = auto_push
    job["topic_card"] = topic_card
    job["writing_mode"] = writing_mode
    job["writing_mode_label"] = mode_cfg["label"]
    job["billing_user_id"] = billing_user
    # 平台正文插画统一由 Codex 插画角色生成，避免旧配置或请求参数
    # 把任务切回真实图库、模板图或其他生图服务。
    image_mode = vinfo.get("illustration_mode") or "code_agent"
    image_style = str(
        (payload.get("image_policy") or {}).get("illustration_style")
        if isinstance(payload.get("image_policy"), dict) else ""
    ).strip().lower()
    if image_style not in ILLUSTRATION_STYLES:
        image_style = vinfo.get("default_illustration_style") or "anime"
    job.setdefault("image_policy", {})["illustration_mode"] = image_mode
    job["image_policy"]["illustration_style"] = image_style
    job["image_policy"]["inline_enabled"] = True
    job["image_policy"]["inline_max_images"] = 8
    job_json.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

    if brief:
        (job_dir / "user-brief.md").write_text(
            "# Brief\n\n## 内容垂类\n" + vinfo["label"] + "\n\n"
            "## 垂类边界\n" + vinfo["scope"] + "\n\n"
            "## 目标读者\n" + vinfo["audience"] + "\n\n"
            "## 内容模式\n" + mode_cfg["label"] + "：" + mode_cfg["desc"] + "\n\n"
            "## 垂类资料规则\n" + (vinfo.get("writer_rules") or "关键事实必须有公开来源。") + "\n\n"
            "## 垂类标题规则\n" + (vinfo.get("title_rules") or "标题必须具体且能在正文兑现。") + "\n\n"
            "## 垂类呈现规则\n" + (vinfo.get("format_rules") or "优先使用短段落、来源链接和必要配图。") + "\n\n"
            "## 选题决策卡\n" + topic_card_markdown(topic_card) + "\n\n"
            "## 主题\n" + topic + "\n\n## 思路\n" + brief + "\n", encoding="utf-8")

    style = norm.get("style") or {}
    style_note = []
    style_note.append("内容模式：%s（%s）" % (mode_cfg["label"], mode_cfg["desc"]))
    research_info = {}

    # 排版主题必须在 prepare 之前定下来：prepare 只沿用已选好的主题，
    # 没指定时才按 run_id 哈希自动挑。
    if style.get("theme"):
        t = _run([PYTHON, str(PIPELINE_JOB), "choose-theme",
                  "--job", str(job_json), "--theme", style["theme"]])
        if t.returncode != 0:
            style_note.append("主题「%s」未注册，已按自动处理" % style["theme"])
        else:
            style_note.append("排版：%s" % (t.stdout or style["theme"]).strip().splitlines()[-1])

    if lane == "brief":
        _run([PYTHON, str(PIPELINE_JOB), "topic", "--job", str(job_json),
              "--value", topic, "--source", "provided"])
        _run([PYTHON, str(PIPELINE_JOB), "history", "--job", str(job_json), "--rotation"])
        shape_cmd = [PYTHON, str(PIPELINE_JOB), "shape", "--job", str(job_json), "--auto"]
        if style.get("structure"):
            shape_cmd += ["--structure-id", style["structure"]]
        shape_cmd += [
            "--body-band", mode_cfg["band"],
            "--heading-count", str(mode_cfg["heading_count"]),
        ]
        sh = _run(shape_cmd)
        if sh.returncode != 0:
            # 和近期轮换计划冲突。用户显式选的就按用户的来，但要说清楚。
            sh = _run(shape_cmd + ["--force"])
            if sh.returncode == 0:
                style_note.append("结构与篇幅轮换冲突，已按本次内容模式强制指定")
        if sh.returncode != 0:
            return {"ok": False, "error": "shape 失败",
                    "log": (sh.stdout or "") + (sh.stderr or "")}
        # shape 会把这一篇的结构写进槽位自己的历史，立刻合并回账号级，
        # 否则并行的第二篇看不到第一篇刚占用的结构
        merge_history_from_slot(job_dir, account)

        # 建任务请求只负责初始化。检索、规律提炼、账号画像和写作记忆
        # 都可能耗时几十秒到数分钟，放到后台线程完成后再启动 writer。
        job = read_json(job_json) or {}
        job["preparation"] = {
            "status": "running",
            "started_at": datetime.now(CST).isoformat(timespec="seconds"),
            "message": "已创建任务，准备后台资料",
        }
        job_json.write_text(json.dumps(job, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        threading.Thread(
            target=_prepare_and_start_writer,
            args=(job_dir, job_json, rid, account, vertical, topic, brief, vinfo),
            daemon=True,
        ).start()
        style_note.append("资料检索、爆款参考与账号画像正在后台准备")
        log_path = ""
    else:
        # 方式 1：用户已有成稿，直接落盘，不走写作 agent
        if not manuscript.lstrip().startswith("#"):
            manuscript = "# " + topic + "\n\n" + manuscript
        (job_dir / "article.md").write_text(manuscript.rstrip() + "\n", encoding="utf-8")
        b = _run([PYTHON, str(PIPELINE / "pipeline_runtime.py"), "begin", "--job", str(job_json)])
        if b.returncode != 0:
            return {"ok": False, "error": "begin 失败", "log": (b.stdout or "") + (b.stderr or "")}
        st = _run([PYTHON, str(PIPELINE / "pipeline_job.py"), "stage", "--job", str(job_json),
                   "--name", "humanize", "--status", "skipped"])
        job = read_json(job_json) or {}
        job["preparation"] = {
            "status": "running",
            "started_at": datetime.now(CST).isoformat(timespec="seconds"),
            "message": "正文已保存，后台准备配图与封面",
        }
        job_json.write_text(json.dumps(job, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        threading.Thread(
            target=_finish_manuscript_background,
            args=(job_dir, job_json, rid, auto_push),
            daemon=True,
        ).start()
        style_note.append("配图、封面与传播素材正在后台生成")
        log_path = ""
    scan()
    auto_push_result = None
    if auto_push and lane == "manuscript":
        auto_push_result = {"pending": True}
    research_public = {k: research_info.get(k) for k in
                       ("ok", "skipped", "provider", "results", "ms") if k in research_info}
    return {"ok": True, "run_id": rid, "job_dir": str(job_dir), "log": log_path,
            "lane": lane, "topic": topic, "vertical": vertical, "auto_push": auto_push,
            "topic_card": topic_card, "writing_mode": writing_mode,
            "vertical_label": vinfo["label"], "style_note": style_note,
            "preparing": True, "research": research_public,
            "auto_push_result": auto_push_result}


def create_job(payload: dict) -> dict:
    """串行分配工作区并初始化任务，避免两个请求抢到同一个新槽位。"""
    hold = (payload.get("_billing_hold_id") or "").strip()
    user_id = (payload.get("_billing_user_id") or "").strip()
    is_admin = bool(payload.get("_is_admin"))
    try:
        with _create_job_lock:
            if hold and BILLING.config.enforce and not (
                    is_admin and BILLING.config.admin_exempt):
                active = BILLING.ensure_hold_active(hold, user_id)
                if not active.get("ok"):
                    return {"ok": False, "needs_payment": True,
                            "error": active.get("error") or "文章额度不足",
                            "billing": active}
            result = _create_job_locked_impl(payload)
        if not result.get("ok") and hold:
            BILLING.release_hold(hold)
        return result
    except Exception:
        if hold:
            BILLING.release_hold(hold)
        raise


def archive_run(run_id: str) -> dict:
    """把一轮任务从控制台隐藏并删除快照（不动 work/ 与公众号草稿箱）。

    注意：正在跑的那一轮也还在 work/<account>/current 里，scan() 会把它重新索引回来，
    所以这里同时打一个 hidden 标记，让扫描跳过它。
    """
    if not re.fullmatch(r"[0-9a-zA-Z_-]+", run_id or ""):
        return {"ok": False, "error": "非法 run_id"}
    set_override(run_id, hidden=True)
    with _lock:
        conn = db()
        try:
            conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
            conn.commit()
        finally:
            conn.close()
        d = SNAP / run_id
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    kick_queue()
    return {"ok": True, "run_id": run_id}


# 微信草稿箱有 100 篇上限，缓存 60 秒，避免每次刷新都打接口
_quota_cache = {}          # {account: {"value":…, "at":…}}


def draft_quota(account: str = "a") -> dict:
    now = time.time()
    slot = _quota_cache.setdefault(account, {"at": 0.0, "value": None})
    if slot["value"] is not None and now - slot["at"] < 60:
        return slot["value"]
    out = {"count": None, "limit": 100, "error": None}
    try:
        # 共用同一个 token 缓存，别自己去取——取新的会把别人正在用的顶掉
        out["count"] = wx_post("draft/count", {}, account).get("total_count")
    except Exception as e:
        out["error"] = str(e)[:120]
    slot.update({"at": now, "value": out})
    return out


def retry_writer(run_id: str, user: dict | None = None) -> dict:
    src = find_live(run_id)
    if src is None:
        return {"ok": False, "error": "该任务不在当前工作区（历史任务不能重试）"}
    job = read_json(src / "job.json") or {}
    if job.get("state") == "drafted":
        return {"ok": False, "error": "这一轮已经完成并推送，无需重试"}
    preparation = job.get("preparation") or {}
    if preparation.get("status") in ("queued", "running", "starting"):
        return {"ok": False, "error": "任务正在后台准备资料，完成后会自动开始写作"}
    if BILLING.config.enforce:
        user = user or {}
        is_admin = user.get("role") == "admin"
        if not (is_admin and BILLING.config.admin_exempt):
            user_id = (job.get("billing_user_id") or user.get("id") or "").strip()
            if not user_id:
                owner = (accounts_config().get("accounts", {}).get(
                    job.get("account") or "", {}) or {}).get("owner", "")
                user_id = owner
            if not user_id:
                return {"ok": False, "error": "无法确认本轮任务的计费用户"}
            hold = BILLING.ensure_run_reservation(run_id, user_id)
            if not hold.get("ok"):
                return {"ok": False, "needs_payment": True,
                        "error": hold.get("error") or "文章额度不足",
                        "billing": hold}
            job["billing_user_id"] = user_id
            (src / "job.json").write_text(
                json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "log": spawn_writer(src, run_id)}


# ---------------- 内容核查：把带数字的论断抽出来，标出处 ----------------

NUM_RE = re.compile(
    r"\d[\d,.]*\s*(?:亿|万|千|百|元|块|%|％|倍|年|月|天|小时|分钟|秒|只|家|人|次|针|岁|"
    r"公里|米|篇|款|份|成|折|分|点)")
SRC_RE = re.compile(
    r"(央视|新华社|人民日报|经济日报|第一财经|界面新闻|每日经济新闻|澎湃|中新|财新|"
    r"证券时报|21世纪经济报道|南方周末|中国新闻周刊|经济观察报|"
    r"白皮书|研报|财报|年报|招股书|统计|调研|普查|测算|"
    r"数据显示|报告显示|披露|援引|据[^。；]{0,12}报道|根据[^。；]{0,12}|"
    r"艾瑞|易观|艾媒|头豹|中商|华经|智研|QuestMobile|东方财富|同花顺|"
    r"西部证券|中信证券|中金|华泰|国泰君安|招商证券|申万|"
    r"众安|瑞再|平安|人保|中国兽医协会|中国畜牧业协会|宠业家|宠物行业白皮书|"
    r"农业农村部|市场监管|消委会|消协|公安部|国家统计局|WHO|IFAH|"
    # 宠物医疗/食品领域常被引用的权威来源，之前漏了，导致「引用了几处数据」常年显示 0
    r"AAHA|AVMA|WSAVA|FDA|AAFCO|EMA|Veterinary|"
    r"美国动物医院协会|动物医院协会|兽医指南|麻醉指南|诊疗指南)")


def factcheck(run_id: str) -> dict:
    d = SNAP / run_id
    art = d / "article.md"
    if not art.is_file():
        return {"total": 0, "unsourced": 0, "items": [], "verified": None}
    text = art.read_text(encoding="utf-8", errors="replace")
    paras = [p.strip() for p in text.split("\n")
             if p.strip() and not p.startswith("#") and not p.startswith("![")]
    items = []
    for i, p in enumerate(paras):
        if not NUM_RE.search(p):
            continue
        ctx = " ".join(paras[max(0, i - 2):i + 1])
        m = SRC_RE.search(ctx)
        items.append({"idx": i, "excerpt": p[:200],
                      "numbers": list(dict.fromkeys(NUM_RE.findall(p)))[:6],
                      "source": m.group(1) if m else None})
    verified = read_json(d / "verified.json")
    return {"total": len(items),
            "unsourced": sum(1 for x in items if not x["source"]),
            "items": items, "verified": verified}


def mark_verified(run_id: str, who: str) -> dict:
    d = SNAP / run_id
    if not d.is_dir():
        return {"ok": False, "error": "找不到该任务的归档"}
    art = d / "article.md"
    payload = {"verified_at": datetime.now(CST).isoformat(timespec="seconds"),
               "by": who or "operator",
               "article_bytes": art.stat().st_size if art.is_file() else 0}
    (d / "verified.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "record": payload}


def run_finish(run_id: str, enforce_style: bool = False) -> dict:
    src = find_live(run_id)
    if src is None:
        return {"ok": False, "error": "该任务不在当前工作区；历史任务不能直接重推，需要先重建"}
    job = read_json(src / "job.json") or {}
    fmt = ((job.get("stages") or {}).get("format") or {}).get("status")
    prep_log = ""
    audit_path = src / "style-audit.json"
    if (src / "article.md").is_file() and (HERE / "style_audit.py").is_file():
        sr = subprocess.run(
            [PYTHON, str(HERE / "style_audit.py"),
             "--article", str(src / "article.md"),
             "--json-out", str(audit_path), "--min-score", "82"],
            capture_output=True, text=True, timeout=60)
        audit = read_json(audit_path) or {}
        score = audit.get("score")
        if score is not None:
            prep_log += "编辑体体检：%s / 100\n" % score
        if enforce_style and (sr.returncode != 0 or score is None or score < 82):
            scan()
            issues = "；".join(x.get("message") or "" for x in audit.get("issues") or [])
            return {"ok": False, "error": "编辑体体检未通过（%s 分），已阻止自动推送。%s"
                                          % (score if score is not None else "未知", issues[:180]),
                    "style_audit": audit}
    if (src / "article.md").is_file() and (HERE / "claim_audit.py").is_file():
        ca = subprocess.run(
            [PYTHON, str(HERE / "claim_audit.py"), "--job", str(src / "job.json"),
             "--json-out", str(src / "evidence-map.json"), "--min-score", "80"],
            capture_output=True, text=True, timeout=60)
        evidence = read_json(src / "evidence-map.json") or {}
        if evidence.get("score") is not None:
            prep_log += "证据表：%s / 100 · %s 条数字论断\n" % (
                evidence.get("score"), evidence.get("total_claims") or 0)
        if enforce_style and (ca.returncode != 0 or evidence.get("score", 0) < 80):
            scan()
            return {"ok": False,
                    "error": "关键论断证据不足（%s 分），已阻止自动推送。%s"
                             % (evidence.get("score", "未知"),
                                (evidence.get("issues") or [{}])[0].get("message") or ""),
                    "evidence_map": evidence}
    if (src / "article.md").is_file() and (HERE / "compliance_scan.py").is_file():
        cs_run = subprocess.run(
            [PYTHON, str(HERE / "compliance_scan.py"), "--job", str(src / "job.json"),
             "--json-out", str(src / "compliance.json"), "--min-score", "80"],
            capture_output=True, text=True, timeout=90)
        compliance = read_json(src / "compliance.json") or {}
        if compliance.get("score") is not None:
            prep_log += "合规扫描：%s / 100 · %d 处高危表述\n" % (
                compliance.get("score"), compliance.get("total_hits") or 0)
        # 扫描不可用（score=None）时没有结论，不因此拦推送
        if (enforce_style and compliance.get("score") is not None
                and (cs_run.returncode != 0 or compliance.get("score", 0) < 80)):
            scan()
            return {"ok": False,
                    "error": "命中广告法/敏感词高危表述（%s 分），已阻止自动推送。%s"
                             % (compliance.get("score", "未知"),
                                (compliance.get("issues") or [{}])[0].get("message") or ""),
                    "compliance": compliance}
    # 范文只能学方法，不能在成稿里整段复用。出现样本包时每次推送都重新检查。
    if ((src / "article.md").is_file() and (src / "samples.md").is_file()
            and (HERE / "originality_audit.py").is_file()):
        oa = subprocess.run(
            [PYTHON, str(HERE / "originality_audit.py"),
             "--article", str(src / "article.md"),
             "--samples", str(src / "samples.md"),
             "--json-out", str(src / "originality.json")],
            capture_output=True, text=True, timeout=90)
        originality = read_json(src / "originality.json") or {}
        if originality.get("score") is not None:
            prep_log += "范文重合审计：%s 分 · 最长连续重合 %s 字 · 覆盖率 %.1f%%\n" % (
                originality.get("score"),
                originality.get("max_shared_chars") or 0,
                float(originality.get("shared_ratio") or 0) * 100)
        if enforce_style and (oa.returncode != 0 or not originality.get("ok")):
            scan()
            reasons = "；".join(originality.get("reasons") or [])
            return {"ok": False,
                    "error": "范文重合审计未通过，已阻止推送。%s"
                             % (reasons[:220] or "审计脚本没有给出有效结论"),
                    "originality": originality}
    # 爆款对标：拿同赛道合格高表现文章当尺子量这篇稿子。
    # 门槛是那些爆款自己的平均分——不是我们拍脑袋定的数。
    if ((src / "article.md").is_file() and (src / "corpus.json").is_file()
            and (HERE / "benchmark_quality.py").is_file()):
        subprocess.run(
            [PYTHON, str(HERE / "benchmark_quality.py"),
             "--article", str(src / "article.md"),
             "--corpus", str(src / "corpus.json"),
             "--json-out", str(src / "benchmark.json")],
            capture_output=True, text=True, timeout=120)
        bench = read_json(src / "benchmark.json") or {}
        if bench.get("score") is not None:
            prep_log += "爆款对标：%s / 100 · 门槛 %s（同赛道高表现平均 %s）· 达标 %s/%s 维\n" % (
                bench.get("score"), bench.get("min_score"),
                bench.get("baseline_mean_score"),
                bench.get("meets_baseline_count"), bench.get("total_dimensions"))
            if (enforce_style and bench.get("min_score") is not None
                    and bench["score"] < bench["min_score"]):
                scan()
                gaps = "；".join((g.get("name") or "") for g in (bench.get("gaps") or [])[:3])
                return {"ok": False,
                        "error": "未达到同赛道高表现文章的平均水平（%s 分 < 门槛 %s 分），"
                                 "已阻止自动推送。差距项：%s"
                                 % (bench.get("score"), bench.get("min_score"), gaps),
                        "benchmark": bench}
            # 硬差距：某维度爆款中位 > 0 而这篇是 0，说明整个特征缺失。
            # 总分达标也掩盖不了这种洞——比如标题里根本没有指向人群的词。
            hard = [d for d in (bench.get("dimensions") or [])
                    if float(d.get("score") or 0) <= 0
                    and float(d.get("baseline_median") or 0) > 0]
            if enforce_style and hard:
                scan()
                gaps = "；".join((d.get("name") or "") for d in hard)
                return {"ok": False,
                        "error": "存在整体缺失的维度（爆款中位 > 0，本文为 0），"
                                 "已阻止自动推送：%s" % gaps,
                        "benchmark": bench}
    # agent 层独立复核：reviewer profile 用 wechat-prohibited-word 技能再查一遍。
    # 这一层负责**判断**（真违规 vs 上下文误报），不单独当门禁：
    # 红狐接口是无上下文子串匹配，好文章也会误伤（实测一篇正常宠物稿被报 17 处）。
    # 拦截仍以平台双层判定（compliance_scan.py）为准，agent 结果只作补充和报告。
    if (src / "article.md").is_file() and agent_skills.enabled():
        try:
            chars = len((src / "article.md").read_text(encoding="utf-8", errors="replace"))
        except OSError:
            chars = 0
        try:
            ares = agent_skills.compliance_task(str(src / "article.md"), chars)
        except Exception as e:
            ares = {"ok": False, "error": str(e)[:160]}
        payload = agent_skills.extract_json(ares.get("stdout") or "")
        agent_compliance = {
            "ok": bool(ares.get("ok")) and isinstance(payload, dict),
            "profile": "reviewer",
            "skill": "wechat-prohibited-word",
            "ms": ares.get("ms") or 0,
            "error": ares.get("error"),
            "trace": ares.get("trace") or {},
            "review": payload or {},
        }
        try:
            (src / "compliance-agent.json").write_text(
                json.dumps(agent_compliance, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            pass
        if agent_compliance["ok"]:
            hits = (payload or {}).get("hits") or []
            real = [h for h in hits
                    if isinstance(h, dict) and h.get("verdict") == "real"]
            prep_log += "违禁词复核：%d 处确认 / %d 处误报（reviewer+wechat-prohibited-word）\n" % (
                len(real), len(hits) - len(real))
            # 把 agent 判断合并进平台合规结果，方便控制台一次看全
            try:
                merged = read_json(src / "compliance.json") or {}
                merged["agent_review"] = agent_compliance
                (src / "compliance.json").write_text(
                    json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
    # 推送前兜底：新任务通常已经在写作阶段配过图；老任务或 agent 漏跑时在这里补。
    im = auto_images_for_job(src / "job.json")
    if im.get("inserted"):
        prep_log += "自动配图：%d 张\n" % im["inserted"]
        fmt = None                     # 图变了，必须重新 prepare 才能进 HTML
    elif im.get("status") == "error":
        prep_log += "自动配图未完成：%s\n" % (im.get("error") or "")
    gr = auto_growth_for_job(src / "job.json")
    if gr.get("status") == "completed":
        prep_log += "传播素材：已生成\n"
    elif gr.get("status") == "error":
        prep_log += "传播素材未生成：%s\n" % (gr.get("error") or "")
    # 封面优先真实授权图片；没有合格照片时用 M Plan 生成并明确标记。
    cv = auto_cover_for_job(src / "job.json")
    if cv.get("backend") in ("licensed_photo", "pixabay_photo"):
        prep_log += "封面：真实图库照片（%s）\n" % (cv.get("author") or "Pixabay")
    elif cv.get("backend") in ("minimax_image", "gemini_image",
                               "handraw_image"):
        prep_log += "封面：%s 生成（已标记 AI）\n" % (
            cv.get("source") or cv.get("backend"))
    elif cv.get("backend") == "code_agent_cover":
        prep_log += "封面：Codex 原创插画\n"
    elif cv.get("status") == "error":
        prep_log += "封面未完成：%s\n" % (cv.get("error") or "")
    if (HERE / "visual_audit.py").is_file():
        va = subprocess.run(
            [PYTHON, str(HERE / "visual_audit.py"), "--job", str(src / "job.json"),
             "--json-out", str(src / "visual-audit.json"), "--min-score", "80"],
            capture_output=True, text=True, timeout=60)
        va_data = read_json(src / "visual-audit.json") or {}
        if va_data.get("score") is not None:
            prep_log += "视觉体检：%s / 100\n" % va_data["score"]
        if va.returncode != 0:
            prep_log += "视觉体检未达 80 分，允许人工判断是否继续。\n"
    if fmt != "completed":
        # agent 可能在 prepare 前就结束了，这里补齐终检（固定主题、生成信息模块）
        p = subprocess.run(
            [PYTHON, str(PIPELINE / "pipeline_runtime.py"), "prepare", "--job", str(src / "job.json")],
            capture_output=True, text=True, timeout=300)
        prep_log = (p.stdout or "") + (p.stderr or "")
        if p.returncode != 0:
            scan()
            return {"ok": False, "exit_code": p.returncode,
                    "error": "prepare 未通过，先修正文", "log_tail": prep_log[-1200:]}
    if not (src / "cover" / "cover.png").is_file():
        # 封面缺失时走流水线自带的封面链（这里只走离线兜底，不调生图 API）
        c = subprocess.run(
            [PYTHON, str(PIPELINE / "gen_cover_image.py"), "--job", str(src / "job.json"),
             "--skip-generate", "--record-stage"],
            capture_output=True, text=True, timeout=300)
        prep_log += (c.stdout or "") + (c.stderr or "")
        if c.returncode != 0:
            scan()
            return {"ok": False, "exit_code": c.returncode,
                    "error": "封面生成失败", "log_tail": prep_log[-1200:]}
    with _lock:
        # finish 会再启动 wechat_publish.py。控制台管理的新账号凭据保存在
        # account-keys.json，不在旧 wechat.env 里，所以必须显式注入子进程环境。
        proc = subprocess.run(
            [PYTHON, str(PIPELINE / "pipeline_runtime.py"), "finish",
             "--job", str(src / "job.json"), "--config", str(ACCOUNTS)],
            capture_output=True, text=True, timeout=600,
            env={**os.environ, **wechat_env()})
    out = prep_log + (proc.stdout or "") + (proc.stderr or "")
    summary = read_json(src / "draft-result.json") or {}
    if not summary:
        for blob in reversed(re.findall(r"\{[^\0]*?\}", out, re.S)):
            try:
                summary = json.loads(blob)
                break
            except Exception:
                continue
    scan()
    if proc.returncode == 0:
        set_override(run_id,
                     auto_pushed_at=datetime.now(CST).isoformat(timespec="seconds"),
                     auto_push_failed_at="", auto_push_error="")
        kick_queue()
    return {"ok": proc.returncode == 0, "exit_code": proc.returncode,
            "summary": summary, "log_tail": out[-1200:]}


_auto_push_lock = threading.Lock()


def auto_push_once() -> dict:
    """把标记了 auto_push 且已经写好的任务推送一次。

    只尝试一次：微信公众号是外部写操作，失败后自动反复重推可能造成重复草稿。
    失败原因留给任务详情展示，用户可以检查后手动重试。
    """
    with _auto_push_lock:
        pushed, failed = [], []
        for src in live_job_dirs():
            job = read_json(src / "job.json") or {}
            rid = job.get("run_id") or ""
            if not rid or not job.get("auto_push"):
                continue
            ov = overrides().get(rid) or {}
            if ov.get("hidden") or ov.get("auto_pushed_at") or ov.get("auto_push_error"):
                continue
            if read_json(src / "draft-result.json"):
                continue
            if job_state(job, writer_alive(rid)) != "ready":
                continue
            try:
                res = run_finish(rid, enforce_style=True)
            except Exception as e:
                res = {"ok": False, "error": "自动推送异常：%s" % str(e)[:160]}
            now = datetime.now(CST).isoformat(timespec="seconds")
            if res.get("ok"):
                set_override(rid, auto_pushed_at=now,
                             draft_media_id=((res.get("summary") or {})
                                             .get("draft_media_id") or ""))
                pushed.append(rid)
            else:
                set_override(rid, auto_push_failed_at=now,
                             auto_push_error=(res.get("error")
                                              or "推送草稿箱失败，请查看日志")[:240])
                failed.append(rid)
        return {"pushed": pushed, "failed": failed}


def auto_push_worker():
    while True:
        try:
            auto_push_once()
        except Exception:
            pass
        time.sleep(15)


# ---------------- 自动排程 ----------------

SCHEDULE_POLL_SECONDS = 20
SCHEDULE_LAUNCH_STALE_SECONDS = 30 * 60
_schedule_lock = threading.Lock()
_schedule_launch_lock = threading.Lock()
_schedule_launch_threads = {}


def schedule_file(uid: str) -> Path:
    return user_dir(uid) / "schedules.json"


def schedule_read(uid: str) -> list:
    items = read_json(schedule_file(uid))
    return items if isinstance(items, list) else []


def schedule_write(uid: str, items: list):
    path = schedule_file(uid)
    try:
        path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def schedule_next_at(mode: str, interval_hours: float, daily_time: str,
                     after: datetime | None = None) -> str:
    now = (after or datetime.now(CST)).astimezone(CST)
    if mode == "daily":
        try:
            hh, mm = [int(x) for x in daily_time.split(":", 1)]
        except Exception:
            hh, mm = 9, 0
        nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
    else:
        nxt = now + timedelta(hours=max(1.0, float(interval_hours or 24)))
    return nxt.isoformat(timespec="seconds")


def schedule_public(item: dict) -> dict:
    out = dict(item)
    out["vertical_label"] = vertical_info(out.get("vertical"))["label"]
    out["account_label"] = account_entry(out.get("account") or "").get("label") or out.get("account")
    out["launching"] = (out.get("launch_pid") == os.getpid()
                        and schedule_is_launching(out))
    if not out.get("name"):
        out["name"] = "%s自动策略" % out["vertical_label"]
    return out


def schedule_upsert(uid: str, payload: dict, is_admin: bool = False) -> dict:
    account = (payload.get("account") or "").strip()
    if not owns_account(uid, account, is_admin):
        return {"ok": False, "error": "没有这个公众号"}
    vertical = valid_vertical((payload.get("vertical") or "").strip()
                              or account_vertical(account))
    name = re.sub(r"\s+", " ", (payload.get("name") or "")).strip()[:40]
    if not name:
        name = "%s自动策略" % vertical_info(vertical)["label"]
    mode = "daily" if payload.get("mode") == "daily" else "interval"
    try:
        interval_hours = float(payload.get("interval_hours") or 24)
    except Exception:
        return {"ok": False, "error": "间隔小时数必须是数字"}
    if not 1 <= interval_hours <= 168:
        return {"ok": False, "error": "间隔范围是 1—168 小时"}
    daily_time = (payload.get("daily_time") or "09:00").strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily_time):
        return {"ok": False, "error": "每日时间格式应为 HH:MM"}
    style = payload.get("style") if isinstance(payload.get("style"), dict) else {}
    structures = {s[0] for s in STYLE_STRUCTURES}
    bands = {b[0] for b in STYLE_BANDS}
    writing_mode = (payload.get("writing_mode") or style.get("mode")
                    or DEFAULT_WRITING_MODE).strip()
    if writing_mode not in WRITING_MODES:
        return {"ok": False, "error": "不支持的内容模式"}
    clean_style = {
        "structure": (style.get("structure") or "").strip()
        if (style.get("structure") or "").strip() in structures else "",
        "band": WRITING_MODES[writing_mode]["band"]
        if WRITING_MODES[writing_mode]["band"] in bands else "",
        "theme": (style.get("theme") or "").strip(),
        "mode": writing_mode,
    }
    now = datetime.now(CST)
    with _schedule_lock:
        items = schedule_read(uid)
        requested_id = (payload.get("id") or "").strip()
        old = next((x for x in items if x.get("id") == requested_id), None) if requested_id else None
        if requested_id and not old:
            return {"ok": False, "error": "要编辑的排程不存在"}
        sid = (old or {}).get("id") or uuid.uuid4().hex[:12]
        item = {
            "id": sid,
            "owner": uid,
            "name": name,
            "account": account,
            "vertical": vertical,
            "mode": mode,
            "interval_hours": interval_hours,
            "daily_time": daily_time,
            "topic_mode": "model" if payload.get("topic_mode") == "model" else "random",
            "style": clean_style,
            "writing_mode": writing_mode,
            "auto_push": payload.get("auto_push") is not False,
            "enabled": payload.get("enabled") is not False,
            "created_at": (old or {}).get("created_at") or now.isoformat(timespec="seconds"),
            "updated_at": now.isoformat(timespec="seconds"),
            "next_run_at": schedule_next_at(mode, interval_hours, daily_time, now),
            "last_run_at": (old or {}).get("last_run_at") or "",
            "last_run_id": (old or {}).get("last_run_id") or "",
            "last_queued": bool((old or {}).get("last_queued")),
            "launch_status": (old or {}).get("launch_status") or "idle",
            "launch_started_at": (old or {}).get("launch_started_at") or "",
            "launch_finished_at": (old or {}).get("launch_finished_at") or "",
            "launch_pid": (old or {}).get("launch_pid") or 0,
            "last_error": "",
        }
        if old:
            items[items.index(old)] = item
        else:
            items.append(item)
        schedule_write(uid, items)
    return {"ok": True, "item": schedule_public(item)}


def schedule_set_enabled(uid: str, sid: str, enabled: bool) -> dict:
    with _schedule_lock:
        items = schedule_read(uid)
        item = next((x for x in items if x.get("id") == sid), None)
        if not item:
            return {"ok": False, "error": "没有这个排程"}
        item["enabled"] = bool(enabled)
        now = datetime.now(CST)
        item["updated_at"] = now.isoformat(timespec="seconds")
        item["next_run_at"] = schedule_next_at(
            item.get("mode") or "interval",
            item.get("interval_hours") or 24,
            item.get("daily_time") or "09:00", now) if enabled else ""
        schedule_write(uid, items)
        return {"ok": True, "item": schedule_public(item)}


def schedule_delete(uid: str, sid: str) -> dict:
    with _schedule_lock:
        items = schedule_read(uid)
        left = [x for x in items if x.get("id") != sid]
        if len(left) == len(items):
            return {"ok": False, "error": "没有这个排程"}
        schedule_write(uid, left)
        return {"ok": True}


def schedule_mark_run(uid: str, sid: str, *, run_id: str = "",
                      queued: bool = False, error: str = ""):
    with _schedule_lock:
        items = schedule_read(uid)
        item = next((x for x in items if x.get("id") == sid), None)
        if not item:
            return
        now = datetime.now(CST)
        item["last_run_at"] = now.isoformat(timespec="seconds")
        item["last_run_id"] = run_id
        item["last_queued"] = bool(queued)
        item["launch_status"] = ("error" if error else
                                 "queued" if queued else "started")
        item["launch_finished_at"] = now.isoformat(timespec="seconds")
        item["launch_pid"] = 0
        item["last_error"] = (error or "")[:240]
        item["next_run_at"] = schedule_next_at(
            item.get("mode") or "interval",
            item.get("interval_hours") or 24,
            item.get("daily_time") or "09:00", now)
        schedule_write(uid, items)


def schedule_is_launching(item: dict) -> bool:
    """启动线程仍在准备任务；超过时限视为上次进程中断。"""
    if item.get("launch_status") != "starting":
        return False
    try:
        started = datetime.fromisoformat(
            (item.get("launch_started_at") or "").replace("Z", "+00:00"))
        return (datetime.now(CST) - started.astimezone(CST)).total_seconds() < \
            SCHEDULE_LAUNCH_STALE_SECONDS
    except Exception:
        return False


def _schedule_launch(uid: str, sid: str) -> None:
    key = (uid, sid)
    try:
        items = schedule_read(uid)
        item = next((x for x in items if x.get("id") == sid), None)
        if not item:
            return
        res = schedule_trigger(uid, item)
        if res.get("ok"):
            schedule_mark_run(uid, sid, run_id=res.get("run_id") or "",
                              queued=bool(res.get("queued")))
        else:
            schedule_mark_run(uid, sid,
                              error=res.get("error") or "生产失败")
    except Exception as exc:
        schedule_mark_run(uid, sid, error="启动异常：%s" % str(exc)[:180])
    finally:
        with _schedule_launch_lock:
            _schedule_launch_threads.pop(key, None)


def schedule_start(uid: str, sid: str) -> dict:
    """立即返回并后台准备任务，避免 HTTP 请求等待检索和 Agent 冷启动。"""
    key = (uid, sid)
    with _schedule_launch_lock:
        thread = _schedule_launch_threads.get(key)
        if thread and thread.is_alive():
            return {"ok": True, "starting": True,
                    "message": "该排程已经在后台准备中"}
        with _schedule_lock:
            items = schedule_read(uid)
            item = next((x for x in items if x.get("id") == sid), None)
            if not item:
                return {"ok": False, "error": "没有这个排程"}
            now = datetime.now(CST).isoformat(timespec="seconds")
            item["launch_status"] = "starting"
            item["launch_started_at"] = now
            item["launch_finished_at"] = ""
            item["launch_pid"] = os.getpid()
            item["last_error"] = ""
            item["updated_at"] = now
            schedule_write(uid, items)
        thread = threading.Thread(target=_schedule_launch, args=(uid, sid),
                                  daemon=True)
        _schedule_launch_threads[key] = thread
        thread.start()
    return {"ok": True, "starting": True,
            "message": "已提交到后台准备，任务创建后会出现在任务页"}


def schedule_trigger(uid: str, item: dict) -> dict:
    user = AUTH.get_user(uid)
    if not user:
        return {"ok": False, "error": "排程所属用户已不存在"}
    account = item.get("account") or ""
    if not owns_account(uid, account, user.get("role") == "admin"):
        return {"ok": False, "error": "公众号已不在该用户名下"}
    vertical = valid_vertical(item.get("vertical") or account_vertical(account))
    picked = pick_topic(account, item.get("topic_mode") == "model", uid=uid,
                        vertical=vertical)
    if picked.get("error"):
        return picked
    res = submit_job({
        "account": account, "lane": "brief",
        "topic": picked["topic"], "content": picked["brief"],
        "topic_card": picked.get("topic_card") or {},
        "vertical": vertical, "style": item.get("style") or {},
        "writing_mode": item.get("writing_mode")
        or (item.get("style") or {}).get("mode") or DEFAULT_WRITING_MODE,
        "auto_push": item.get("auto_push") is not False,
        "owner": uid, "_is_admin": user.get("role") == "admin",
    })
    if res.get("ok"):
        res["picked"] = picked
    return res


def schedule_tick() -> dict:
    triggered, errors = [], []
    now = datetime.now(CST)
    for path in sorted(DATA.glob("*/schedules.json")):
        uid = path.parent.name
        for item in schedule_read(uid):
            if not item.get("enabled") or not item.get("next_run_at"):
                continue
            try:
                due = datetime.fromisoformat(item["next_run_at"].replace("Z", "+00:00"))
            except Exception:
                due = now
            if due.astimezone(CST) > now:
                continue
            res = schedule_start(uid, item["id"])
            if res.get("ok"):
                triggered.append({"id": item["id"], "starting": True})
            else:
                errors.append({"id": item["id"],
                               "error": res.get("error") or "启动失败"})
    return {"triggered": triggered, "errors": errors}


def schedule_worker():
    while True:
        try:
            schedule_tick()
        except Exception:
            pass
        time.sleep(SCHEDULE_POLL_SECONDS)


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "ContentConsole/0.9"

    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8",
              cache_control="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _file(self, path: Path, ctype: str,
              cache_control="no-store"):
        if not path.is_file():
            self._json({"error": "not found"}, 404)
            return
        try:
            st = path.stat()
            etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
        except OSError:
            etag = ""
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            return
        body = path.read_bytes()
        if etag:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)
            return
        self._send(200, body, ctype, cache_control)

    # ---------- 鉴权 ----------

    def _user(self):
        cookies = parse_cookies(self.headers.get("Cookie") or "")
        return AUTH.read_cookie(cookies.get(COOKIE_NAME, ""))

    def _set_cookie(self, value: str, max_age: int):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        self.send_header("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                         % (COOKIE_NAME, value, max_age) + secure)

    def _require(self, path: str) -> bool:
        """放行返回 True；否则已经自行响应。"""
        public = ("/login", "/api/session", "/api/login", "/api/setup", "/favicon.ico")
        if path in public:
            return True
        user = self._user()
        if user:
            self.user = user
            return True
        if path.startswith("/api/"):
            self._json({"ok": False, "error": "unauthorized", "needs_login": True}, 401)
        else:
            body = login_page(AUTH.needs_setup()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        return False

    def _owns_run(self, rid: str) -> bool:
        """这个任务是不是当前用户名下的。"""
        acct = ""
        conn = db()
        try:
            row = conn.execute("SELECT account FROM runs WHERE run_id=?", (rid,)).fetchone()
            if row:
                acct = row["account"] or ""
        finally:
            conn.close()
        if not acct:
            src = find_live(rid)
            if src:
                acct = ((read_json(src / "job.json") or {}).get("account") or "")
        return acct in set(user_accounts(self.user["id"], self.user["role"] == "admin"))

    def _guard_run_path(self, path: str) -> bool:
        """任务子接口统一的归属检查。放行 True。"""
        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/.+", path)
        if not m:
            return True
        if self._owns_run(m.group(1)):
            return True
        self._json({"ok": False, "error": "没有这个任务"}, 403)
        return False

    def do_GET(self):
        path = unquote(urlparse(self.path).path)

        if path.startswith("/api/payathon-assets/"):
            parts = path.split("/", 4)
            token = parts[3] if len(parts) > 3 else ""
            name = parts[4] if len(parts) > 4 else ""
            allowed = {"icon.png", "dashboard.png", "workflow.png",
                       "billing.png", "quality.png", "published.png",
                       "review.zip"}
            try:
                expected = (HERE / "payathon-upload-token.txt").read_text(
                    encoding="utf-8").strip()
            except OSError:
                expected = ""
            target = (HERE / "payathon-upload" / name).resolve()
            base = (HERE / "payathon-upload").resolve()
            if (not expected or token != expected or name not in allowed
                    or base not in target.parents or not target.is_file()):
                self._json({"error": "not found"}, 404)
                return
            body = target.read_bytes()
            ctype = ("application/zip" if target.suffix == ".zip"
                     else "image/png")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin",
                             "https://aipay.alipay.com")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/billing/return":
            qs = urllib.parse.parse_qs(
                urlparse(self.path).query, keep_blank_values=True)
            order_no = (qs.get("out_trade_no") or [""])[0].strip()
            if not re.fullmatch(r"[0-9A-Za-z_-]{8,80}", order_no):
                page = billing_return_page(None, "订单号无效")
            else:
                result = BILLING.return_status(order_no)
                page = billing_return_page(
                    result.get("order"),
                    result.get("query_error") or result.get("error") or "")
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/login":
            body = login_page(AUTH.needs_setup()).encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path in ("/help", "/help/"):
            self._send(200, public_pages.help_page().encode("utf-8"),
                       "text/html; charset=utf-8", "public, max-age=300")
            return
        if path in ("/service", "/service/"):
            self._send(200, public_pages.service_page().encode("utf-8"),
                       "text/html; charset=utf-8", "public, max-age=300")
            return
        if path.startswith("/public-assets/"):
            name = path.removeprefix("/public-assets/")
            allowed = {
                "help-dashboard.png", "help-workflow.png",
                "help-billing.png", "help-published.png",
            }
            if name not in allowed:
                self._json({"error": "not found"}, 404)
                return
            self._file(HERE / "public-assets" / name, "image/png",
                       "public, max-age=86400")
            return
        if path == "/dm-sans-regular.ttf":
            self._file(HERE / "dm-sans-regular.ttf", "font/ttf",
                       "public, max-age=31536000, immutable")
            return
        if path == "/api/session":
            user = self._user()
            self._json({"ok": True, "authed": bool(user), "user": user,
                        "needs_setup": AUTH.needs_setup(),
                        "demo": demo_status(user)})
            return

        if not self._require(path):
            return
        if not self._guard_run_path(path):
            return
        if self.user["role"] == DEMO_ROLE and (
                path in ("/api/health", "/api/providers", "/api/users",
                         "/api/backend", "/api/images/config")
                or path.startswith("/api/research/")
                or path.startswith("/api/learning/")
                or path.startswith("/api/billing")
                or path.startswith("/api/payments/")
                or path.endswith("/log")):
            self._json({"ok": False,
                        "error": "体验账号为只读模式，不能查看运行配置或日志"}, 403)
            return

        if path in ("/", "/index.html"):
            self._file(HERE / "index.html", "text/html; charset=utf-8",
                       "private, no-cache")
            return

        if path == "/api/billing":
            self._json(BILLING.overview(
                self.user["id"], self.user["role"] == "admin"))
            return

        m = re.fullmatch(
            r"/api/billing/orders/([0-9A-Za-z_-]{8,80})/refunds/"
            r"([0-9A-Za-z_-]{8,80})", path)
        if m:
            known = BILLING.order(
                m.group(1),
                "" if self.user["role"] == "admin" else self.user["id"])
            if not known.get("ok"):
                self._json({"ok": False, "error": "没有这个订单"}, 403)
                return
            self._json(BILLING.query_refund(m.group(1), m.group(2)))
            return

        m = re.fullmatch(r"/api/billing/orders/([0-9A-Za-z_-]{8,80})", path)
        if m:
            result = BILLING.order(m.group(1), self.user["id"])
            if result.get("ok") and self.user["role"] == "admin":
                result = BILLING.order(m.group(1))
            self._json(result)
            return

        if path == "/api/live/wait":
            q = urlparse(self.path).query
            mq = re.search(r"account=([0-9a-zA-Z_-]+)", q)
            ms = re.search(r"since=([0-9a-f]*)", q)
            only = mq.group(1) if mq else ""
            since = ms.group(1) if ms else ""
            started = time.time()
            snap = live_snapshot(self.user, only)
            if snap is None:
                self._json({"ok": False, "error": "没有这个账号"}, 403)
                return
            deadline = started + 20
            while snap["sig"] == since and time.time() < deadline:
                time.sleep(1.2)
                snap = live_snapshot(self.user, only)
                if snap is None:
                    self._json({"ok": False, "error": "没有这个账号"}, 403)
                    return
            snap["wait_ms"] = int((time.time() - started) * 1000)
            try:
                self._json(snap)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if path == "/api/overview":
            q = urlparse(self.path).query
            mq = re.search(r"account=([0-9a-zA-Z_-]+)", q)
            only = mq.group(1) if mq else ""
            core = overview_rows(self.user, only)
            if core is None:
                self._json({"ok": False, "error": "没有这个账号"}, 403)
                return
            rows, live, mine = core["rows"], core["live"], core["mine"]
            stats = overview_stats(rows)
            self._json({
                "stats": stats,
                "recent": rows[:6],
                "drafts": [r for r in rows if r.get("draft_media_id")][:5],
                "live": live,
                "engine": engine_status(),
                "providers": providers_for_viewer(
                    providers_status(), self.user["role"] == "admin"),
                "queue": {"count": len(queue_read())},
                "accounts": [a for a in accounts_brief() if a["id"] in mine],
                "scope": only,
                "quota": draft_quota(only or (sorted(mine)[0] if mine else "a")),
                "billing": BILLING.overview(
                    self.user["id"], self.user["role"] == "admin"),
                "user": self.user,
                "public_url": public_url(),
            })
            return

        if path == "/api/runs":
            q = urlparse(self.path).query
            mq = re.search(r"account=([0-9a-zA-Z_-]+)", q)
            only = mq.group(1) if mq else ""
            mine = set(user_accounts(self.user["id"], self.user["role"] == "admin"))
            if only and only not in mine:
                self._json({"ok": False, "error": "没有这个账号"}, 403)
                return
            scan()
            conn = db()
            try:
                override_data = overrides()
                rows = [apply_override(row_to_dict(r), override_data) for r in conn.execute(
                    "SELECT * FROM runs ORDER BY COALESCE(updated_at,created_at) DESC LIMIT 200").fetchall()]
                rows = [r for r in rows if not r.get("hidden")]
            finally:
                conn.close()
            rows = [r for r in rows if r.get("account") in mine]
            if only:
                rows = [r for r in rows if r.get("account") == only]
            self._json({"count": len(rows), "runs": rows})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)", path)
        if m:
            scan()
            rid = m.group(1)
            conn = db()
            try:
                row = conn.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
            finally:
                conn.close()
            if not row:
                self._json({"error": "run not found"}, 404)
                return
            if (row["account"] or "") not in set(
                    user_accounts(self.user["id"], self.user["role"] == "admin")):
                self._json({"error": "没有这个任务"}, 403)
                return
            detail = apply_override(row_to_dict(row))
            d = SNAP / rid
            job = read_json(d / "job.json") or {}
            detail["stages"] = job.get("stages") or {}
            detail["switches"] = job.get("switches") or {}
            detail["article_shape"] = job.get("article_shape") or {}
            detail["theme"] = (((job.get("stages") or {}).get("format") or {})
                               .get("details") or {}).get("theme")
            art = d / "article.md"
            detail["article_md"] = art.read_text(encoding="utf-8", errors="replace") if art.exists() else ""
            detail["has_cover"] = (d / "cover" / "cover.png").is_file()
            cover_meta = read_json(d / "cover" / "cover.json") or {}
            detail["cover_meta"] = cover_meta
            detail["cover_backend"] = (
                detail.get("cover_backend") or cover_meta.get("backend") or ""
            ).split(";")[0]
            live_src = find_live(rid)
            detail["growth"] = (read_json((live_src or d) / "growth.json")
                                or read_json(d / "growth.json") or {})
            detail["style_audit"] = (
                read_json((live_src or d) / "style-audit.json")
                or read_json(d / "style-audit.json") or {})
            detail["visual_audit"] = (
                read_json((live_src or d) / "visual-audit.json")
                or read_json(d / "visual-audit.json") or {})
            detail["evidence_map"] = (
                read_json((live_src or d) / "evidence-map.json")
                or read_json(d / "evidence-map.json") or {})
            detail["compliance"] = (
                read_json((live_src or d) / "compliance.json")
                or read_json(d / "compliance.json") or {})
            detail["originality"] = (
                read_json((live_src or d) / "originality.json")
                or read_json(d / "originality.json") or {})
            detail["trend"] = (
                read_json((live_src or d) / "trend.json")
                or read_json(d / "trend.json") or {})
            detail["topic_card"] = job.get("topic_card") or {}
            detail["editorial_skills"] = list(EDITORIAL_SKILLS)
            detail["writer_backend"] = writer_backend(rid)
            detail["writing_mode"] = job.get("writing_mode") or DEFAULT_WRITING_MODE
            if detail["writing_mode"] not in WRITING_MODES:
                detail["writing_mode"] = DEFAULT_WRITING_MODE
            detail["writing_mode_label"] = (
                job.get("writing_mode_label")
                or WRITING_MODES[detail["writing_mode"]]["label"]
            )
            detail["has_html"] = (d / "article.html").is_file()
            detail["is_live"] = live_src is not None
            lv = workflow_for(rid)
            if lv:
                detail["state"] = lv["state"]
                detail["writer_alive"] = lv["alive"]
                detail["workflow"] = {k: v for k, v in lv.items() if k != "log"}
            self._json(detail)
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/log", path)
        if m:
            rid = m.group(1)
            text = log_tail(rid, limit=200_000)
            self._json({"run_id": rid, "size": len(text),
                        "tail": text[-6000:], "writing": writer_alive(rid)})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/workflow", path)
        if m:
            lv = workflow_for(m.group(1))
            if not lv:
                self._json({"error": "run not found"}, 404)
                return
            self._json(lv)
            return

        if path == "/api/health":
            self._json({"ok": True, "version": self.server_version,
                        "now": datetime.now(CST).isoformat(timespec="seconds"),
                        "engine": engine_status(),
                        "editorial_style": (HERE / "EDITORIAL_STYLE.md").is_file(),
                        "writer_skills": writer_skill_status(),
                        "style_audit": (HERE / "style_audit.py").is_file(),
                        "title_audit": (HERE / "title_audit.py").is_file(),
                        "visual_audit": (HERE / "visual_audit.py").is_file(),
                        "claim_audit": (HERE / "claim_audit.py").is_file(),
                        "compliance_scan": (HERE / "compliance_scan.py").is_file(),
                        "trend_research": (HERE / "trend_research.py").is_file(),
                        "corpus": (HERE / "corpus.py").is_file(),
                        "train_corpus": (HERE / "train_corpus.py").is_file(),
                        "learning_quality": (HERE / "learning_quality.py").is_file(),
                        "learning_guard": (HERE / "learning_guard.py").is_file(),
                        "originality_audit": (HERE / "originality_audit.py").is_file(),
                        "handraw_illustrator": (
                            HERE / "skills" / "wechat-handraw-illustrator"
                            / "SKILL.md").is_file(),
                        "image_generation": {
                            "gemini": bool(gemini_image_key()),
                            "minimax": bool(env_value("MINIMAX_CN_API_KEY")),
                            "gemini_model": gemini_image_model(),
                        },
                        "agent_skills": (HERE / "agent_skills.py").is_file(),
                        "agent_skill_agents": agent_skills.enabled(),
                        "agent_backends": agent_runner.status(),
                        "billing": {
                            "enforce": BILLING.config.enforce,
                            "vibepay_enabled": BILLING.config.enabled,
                            "configured": BILLING.config.configured,
                            "missing_config": BILLING.config.missing(),
                        },
                        "redfox_key": bool(env_value("REDFOX_API_KEY"))})
            return

        if path == "/api/providers":
            self._json(providers_for_viewer(
                providers_status(), self.user["role"] == "admin"))
            return

        if path == "/api/styles":
            cat = theme_catalog()
            formal = set(cat.get("formal") or [])
            themes = [{"id": k, "label": (v.get("name") or k),
                       "paper": v.get("paper") or "#FFFFFF",
                       "ink": v.get("ink") or "#1A1A1A",
                       "accent": v.get("accent") or "#888888",
                       "formal": k in formal}
                      for k, v in (cat.get("themes") or {}).items()]
            self._json({
                "structures": [{"id": i, "label": l, "desc": d} for i, l, d in STYLE_STRUCTURES],
                "bands": [{"id": i, "label": l, "desc": d} for i, l, d in STYLE_BANDS],
                "writing_modes": [
                    {"id": key, "label": value["label"], "desc": value["desc"],
                     "band": value["band"], "heading_count": value["heading_count"]}
                    for key, value in WRITING_MODES.items()
                ],
                "themes": themes,
            })
            return

        if path == "/api/verticals":
            self._json({
                "items": [{"id": key, "label": value["label"],
                           "scope": value["scope"], "audience": value["audience"],
                           "default_writing_mode": value.get("default_writing_mode") or "",
                           "forced_writing_mode": value.get("forced_writing_mode") or "",
                           "categories": value.get("categories") or []}
                          for key, value in VERTICALS.items()]
            })
            return

        if path == "/api/images/config":
            s = img_secrets()
            self._json({"ok": True,
                        "unsplash": bool((s.get("unsplash") or "").strip()),
                        "pexels": bool((s.get("pexels") or "").strip()),
                        "pixabay": bool((s.get("pixabay") or "").strip()),
                        "gemini": bool(gemini_image_key()),
                        "gemini_image_model": gemini_image_model(),
                        "image_gen_provider": str(
                            s.get("image_gen_provider") or "auto"),
                        "illustration_mode": str(
                            s.get("illustration_mode") or "code_agent"),
                        "illustration_modes": ILLUSTRATION_MODES,
                        "illustration_style": str(
                            s.get("illustration_style") or "anime"),
                        "illustration_styles": ILLUSTRATION_STYLES,
                        "cc0cn": True,
                        "openverse": True, "wikimedia": True})
            return

        if path == "/api/research/config":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能配置检索服务"}, 403)
                return
            self._json({"ok": True, "configured": research_available(),
                        "provider": "minimax-cn",
                        "model": "MiniMax-M3.1-Flash"})
            return

        if path == "/api/accounts":
            data = accounts_list(
                self.user["id"], self.user["role"] == "admin")
            if self.user["role"] == DEMO_ROLE:
                for item in data.get("items") or []:
                    item.pop("appid", None)
                    item.pop("appid_show", None)
                    item.pop("has_secret", None)
                    item.pop("principal", None)
            self._json(data)
            return

        if path == "/api/users":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能看用户列表"}, 403)
                return
            self._json({"items": AUTH.list_users(), "me": self.user})
            return

        # 后端细节（含服务器上的路径）只在管理员请求时才下发。
        # 不能写死在前端：那样任何登录用户「查看源代码」都能读到。
        if path == "/api/backend":
            if self.user["role"] != "admin":
                self._json({"error": "只有管理员能看"}, 403)
                return
            self._json({
                "engine": engine_status(),
                "accounts_file": str(ACCOUNTS),
                "secrets_dir": str(ROOT / "secrets"),
                "pipeline_dir": str(PIPELINE),
                "workspace": str(WORK),
                "console_dir": str(HERE),
            })
            return

        m = re.fullmatch(r"/api/images/([0-9a-zA-Z_-]+)", path)
        if m:
            rid = m.group(1)
            src = find_live(rid)
            if not src:
                self._json({"error": "这一轮不在工作区（历史任务不能配图）", "items": []})
                return
            art = src / "article.md"
            job = read_json(src / "job.json") or {}
            st = article_stats(art)
            self._json({
                "run_id": rid,
                "topic": job.get("topic") or "",
                "headings": st["headings"],
                "chars": st["chars"],
                "images": st["images"],
                "suggested_query": suggest_image_query(
                    job.get("topic") or "", st["headings"],
                    vertical=job.get("vertical") or account_vertical(job.get("account") or "")),
                "files": sorted(p.name for p in (src / "imgs").glob("*")
                                if p.is_file()) if (src / "imgs").is_dir() else [],
                "config": {"unsplash": bool((img_secrets().get("unsplash") or "").strip()),
                           "pexels": bool((img_secrets().get("pexels") or "").strip()),
                           "pixabay": bool((img_secrets().get("pixabay") or "").strip()),
                           "openverse": True, "wikimedia": True},
            })
            return

        if path == "/api/queue":
            items = queue_read()
            q = urlparse(self.path).query
            mq = re.search(r"account=([0-9a-zA-Z_-]+)", q)
            only = mq.group(1) if mq else ""
            mine = set(user_accounts(self.user["id"], self.user["role"] == "admin"))
            items = [i for i in items if (i.get("account") or "a") in mine]
            if only:
                items = [i for i in items if (i.get("account") or "a") == only]
            for it in items:
                qa = it.get("queued_at_ts")
                it["wait_s"] = int(time.time() - qa) if qa else None
                it["slots"] = queue_blockers(it.get("account") or "a")
            self._json({"count": len(items), "items": items})
            return

        if path == "/api/topics":
            uid = self.user["id"]
            self._json({"items": topics_read(uid),
                        "archive": archive_state("check"),
                        "records": (archive_state("list") or {}).get("records") or []})
            return

        if path == "/api/schedules":
            items = [schedule_public(x) for x in schedule_read(self.user["id"])]
            self._json({"items": items, "count": len(items)})
            return

        if path == "/api/metrics":
            self._json({"metrics": metrics_read()})
            return

        if path == "/api/drafts":
            q = urlparse(self.path).query
            offset = int(re.search(r"offset=(\d+)", q).group(1)) if "offset=" in q else 0
            mq = re.search(r"account=([0-9a-zA-Z_-]+)", q)
            mine = user_accounts(self.user["id"], self.user["role"] == "admin")
            if mq and mq.group(1) not in mine:
                self._json({"error": "没有这个账号", "items": []}, 403)
                return
            if mq:
                account = mq.group(1)
            else:
                # 没指定就是「全部账号」：把每个号的草稿合起来，标上来源
                merged, total, errors = [], 0, []
                for alias in mine:
                    try:
                        d = draft_list(offset=0, count=20, account=alias)
                        total += d.get("total") or 0
                        for it in d.get("items") or []:
                            it["account"] = alias
                            merged.append(it)
                    except Exception as e:
                        errors.append("%s: %s" % (alias, str(e)[:60]))
                merged.sort(key=lambda x: -(x.get("update_time") or 0))
                self._json({"total": total, "items": merged[:40],
                            "errors": errors, "all": True})
                return
            try:
                self._json(draft_list(offset=offset, count=20, account=account))
            except Exception as e:
                self._json({"error": str(e)[:200], "items": []}, 200)
            return

        if path == "/api/drafts/thumb":
            q = urlparse(self.path).query
            mq = re.search(r"media_id=([0-9A-Za-z_-]+)", q)
            if not mq:
                self._json({"error": "缺少 media_id"}, 400)
                return
            aq = re.search(r"account=([0-9a-zA-Z_-]+)", q)
            account = aq.group(1) if aq else "a"
            try:
                body, ctype = draft_thumb(mq.group(1), account)
                self._send(200, body, ctype)
            except Exception as e:
                self._json({"error": str(e)[:160]}, 200)
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/factcheck", path)
        if m:
            scan()
            self._json(factcheck(m.group(1)))
            return

        m = re.fullmatch(r"/files/([0-9a-zA-Z_-]+)/(.+)", path)
        if m:
            base = (SNAP / m.group(1)).resolve()
            target = (base / m.group(2)).resolve()
            if not str(target).startswith(str(base)):
                self._json({"error": "forbidden"}, 403)
                return
            ext = target.suffix.lower()
            ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                     ".gif": "image/gif", ".svg": "image/svg+xml"}.get(ext, "application/octet-stream")
            q = urlparse(self.path).query
            mw = re.search(r"(?:^|&)w=(\d{2,4})(?:&|$)", q)
            if mw and ext in (".png", ".jpg", ".jpeg"):
                try:
                    width = max(160, min(1600, int(mw.group(1))))
                    preview = image_preview(target, width=width)
                    self._file(preview, "image/webp",
                               "private, max-age=86400, immutable")
                    return
                except Exception:
                    pass
            self._file(target, ctype)
            return

        m = re.fullmatch(r"/preview/([0-9a-zA-Z_-]+)", path)
        if m:
            rid = m.group(1)
            html = SNAP / rid / "article.html"
            if not html.is_file():
                # 写作阶段还没有排版产物，直接用最新的 article.md 渲染，边写边看
                md_path = article_source(rid)
                if md_path:
                    lv = workflow_for(rid) or {}
                    art = lv.get("article") or {}
                    tip = ""
                    if lv.get("state") == "running":
                        tip = ("<div class='tip'>写作中 · 已写 %s 字%s · 有新内容会自动刷新</div>"
                               % (f"{art.get('chars'):,}" if art.get("chars") else "0",
                                  f" · {art.get('sections')} 个小节" if art.get("sections") else ""))
                    page = ("<!doctype html><html><head><meta charset='utf-8'>"
                            "<base href='/files/%s/'>" % rid +
                            "<style>body{margin:0;background:#f5f5f5}"
                            ".wrap{max-width:720px;margin:0 auto;background:#fff;padding:26px 30px 40px}"
                            ".tip{background:#fff7ed;color:#8a5300;border-bottom:1px solid #fed7aa;"
                            "padding:9px 16px;font:12px/1.6 -apple-system,'PingFang SC',sans-serif;"
                            "text-align:center;position:sticky;top:0}"
                            "h1{font-size:22px;line-height:1.45;margin:6px 0 18px}"
                            "h2{font-size:17px;margin:26px 0 10px}"
                            "p{font-size:15px;line-height:1.85;margin:0 0 16px;color:#23252a;text-align:justify}"
                            "u{text-decoration:none;border-bottom:2px solid #d8dbe0;font-weight:600}"
                            "</style></head><body>"
                            + tip + "<div class='wrap'>"
                            + md_to_html(md_path.read_text(encoding="utf-8", errors="replace"))
                            + "</div></body></html>")
                    self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                    return
                self._file(HERE / "empty.html", "text/html; charset=utf-8")
                return
            inner = html.read_text(encoding="utf-8", errors="replace")
            page = ("<!doctype html><html><head><meta charset='utf-8'>"
                    "<base href='/files/" + rid + "/'>"
                    "<style>body{margin:0;background:#f5f5f5}"
                    ".wrap{max-width:720px;margin:0 auto;background:#fff;padding:8px 0}"
                    "img{max-width:100%;height:auto;display:block;margin:0 auto}</style>"
                    "</head><body><div class='wrap'>" + inner + "</div></body></html>")
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        self._json({"error": "unknown route", "path": path}, 404)

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""

        def body_json():
            try:
                return json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                # 兼容普通表单提交（curl 和脚本会更方便，也不用非得带 JSON 头）
                from urllib.parse import parse_qs
                try:
                    pairs = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                    return {k: v[0] for k, v in pairs.items()}
                except Exception:
                    return {}

        if path == "/api/payments/alipay/notify":
            try:
                params = {
                    k: values[0] for k, values in urllib.parse.parse_qs(
                        raw.decode("utf-8", "replace"),
                        keep_blank_values=True).items()
                }
                result = BILLING.notification(params)
            except Exception as exc:
                result = {"ok": False, "error": str(exc)[:200]}
            text = b"success" if result.get("ok") else b"failure"
            self._send(200, text, "text/plain; charset=utf-8")
            return

        if path == "/api/setup":
            if not AUTH.needs_setup():
                self._json({"ok": False, "error": "已经有管理员了，请直接登录"})
                return
            b = body_json()
            r = AUTH.create_user(b.get("name") or "", b.get("password") or "", role="admin")
            if not r.get("ok"):
                self._json(r)
                return
            uid = r["user"]["id"]
            claim_accounts(uid)          # 现存账号归第一个管理员
            ensure_demo_user()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._set_cookie(AUTH.make_cookie(uid), 30 * 86400)
            out = json.dumps({"ok": True, "user": r["user"]}, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/login":
            b = body_json()
            user = AUTH.verify(b.get("name") or "", b.get("password") or "")
            if not user:
                self._json({"ok": False, "error": "用户名或密码不对"}, 401)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._set_cookie(AUTH.make_cookie(user["id"]), 30 * 86400)
            out = json.dumps({"ok": True, "user": user}, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/logout":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._set_cookie("x", 0)
            out = b'{"ok": true}'
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if not self._require(path):
            return
        if not self._guard_run_path(path):
            return
        if self.user["role"] == DEMO_ROLE and path not in (
                "/api/jobs", "/api/topics/suggest",
                "/api/topics/suggest-batch"):
            self._json({"ok": False,
                        "error": "体验账号只能创建一篇任务，其他修改操作不可用"}, 403)
            return

        if path == "/api/billing/checkout":
            body = body_json()
            plan_id = str(body.get("plan_id") or "").strip()
            created = BILLING.create_order(
                self.user["id"], plan_id,
                str(body.get("client_request_id") or ""))
            if not created.get("ok"):
                self._json(created)
                return
            order = created["order"]
            checkout = BILLING.checkout(
                order["out_trade_no"],
                "内容工作台 · %s · %s 篇" % (
                    order["plan_name"], order["article_count"]),
                order["amount_fen"])
            if checkout.get("ok"):
                checkout["order"] = order
            self._json(checkout)
            return

        if path == "/api/billing/grant":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能发放额度"}, 403)
                return
            body = body_json()
            target = str(body.get("user_id") or "").strip()
            if not AUTH.get_user(target):
                self._json({"ok": False, "error": "用户不存在"})
                return
            try:
                count = int(body.get("article_count") or 0)
            except Exception:
                count = 0
            self._json(BILLING.grant(
                target, count, str(body.get("note") or "管理员发放")[:200]))
            return

        m = re.fullmatch(
            r"/api/billing/orders/([0-9A-Za-z_-]{8,80})/close", path)
        if m:
            known = BILLING.order(
                m.group(1),
                "" if self.user["role"] == "admin" else self.user["id"])
            if not known.get("ok"):
                self._json({"ok": False, "error": "没有这个订单"}, 403)
                return
            self._json(BILLING.close_order(m.group(1)))
            return

        m = re.fullmatch(
            r"/api/billing/orders/([0-9A-Za-z_-]{8,80})/refund", path)
        if m:
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "退款需要管理员操作"}, 403)
                return
            body = body_json()
            try:
                amount_fen = int(body.get("amount_fen") or 0)
            except Exception:
                amount_fen = 0
            self._json(BILLING.refund_order(
                m.group(1), amount_fen,
                str(body.get("out_request_no") or ""),
                str(body.get("reason") or "")[:200]))
            return

        if path == "/api/jobs":
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            if self.user["role"] == DEMO_ROLE:
                with DEMO_CREATE_LOCK:
                    status = demo_status(self.user)
                    if not status.get("can_create"):
                        self._json({
                            "ok": False,
                            "error": "体验账号只能创建一篇任务，本篇已创建",
                            "demo": status,
                        }, 403)
                        return
                    try:
                        payload["owner"] = self.user["id"]
                        payload["_is_admin"] = False
                        result = submit_job(payload)
                        if result.get("ok"):
                            mark_demo_created(
                                self.user["id"], result.get("run_id") or "")
                        result["demo"] = demo_status(self.user)
                        self._json(result)
                    except subprocess.TimeoutExpired:
                        self._json({
                            "ok": False, "error": "init 超时",
                            "demo": demo_status(self.user)}, 500)
                    except Exception as e:
                        self._json({
                            "ok": False, "error": str(e),
                            "demo": demo_status(self.user)}, 500)
                return
            try:
                payload["owner"] = self.user["id"]
                payload["_is_admin"] = (self.user["role"] == "admin")
                self._json(submit_job(payload))
            except subprocess.TimeoutExpired:
                self._json({"ok": False, "error": "init 超时"}, 500)
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
            return

        if path == "/api/queue/start":
            self._json(queue_tick())
            return

        if path == "/api/topics/suggest":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            mine = user_accounts(self.user["id"], self.user["role"] == "admin")
            account = (body.get("account") or "").strip()
            if account not in mine:
                account = mine[0] if mine else "a"
            picked = suggest_topic(account,
                                   exclude=body.get("exclude") or [],
                                   use_model=bool(body.get("use_model")),
                                   uid=self.user["id"],
                                   vertical=(body.get("vertical") or "").strip())
            self._json(picked)
            return

        if path == "/api/topics/suggest-batch":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            mine = user_accounts(self.user["id"], self.user["role"] == "admin")
            account = (body.get("account") or "").strip()
            if account not in mine:
                account = mine[0] if mine else "a"
            try:
                count = int(body.get("count") or 10)
            except (TypeError, ValueError):
                count = 10
            self._json({
                "items": suggest_topics_batch(
                    account,
                    exclude=body.get("exclude") or [],
                    uid=self.user["id"],
                    vertical=(body.get("vertical") or "").strip(),
                    count=count,
                )
            })
            return

        if path == "/api/jobs/auto":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            account = (body.get("account") or "").strip()
            mine = user_accounts(self.user["id"], self.user["role"] == "admin")
            if not mine:
                self._json({"ok": False,
                            "error": "你名下还没有公众号，先去「公众号」页添加一个"})
                return
            if account not in mine:
                account = mine[0]          # 没指定或指定了别人的，就用自己名下的第一个
            if body.get("dry_run"):
                # 只验证选题这一段，不建任务、不消耗题目
                self._json({"ok": True, "dry_run": True,
                            "picked": suggest_topic(account,
                                                    use_model=bool(body.get("use_model")),
                                                    uid=self.user["id"],
                                                    vertical=(body.get("vertical") or "").strip())})
                return
            vertical = valid_vertical((body.get("vertical") or "").strip()
                                      or account_vertical(account))
            picked = pick_topic(account, bool(body.get("use_model")), uid=self.user["id"],
                                vertical=vertical)
            if picked.get("error"):
                self._json({"ok": False, "error": picked["error"]})
                return
            res = submit_job({"account": account, "lane": "brief",
                              "topic": picked["topic"], "content": picked["brief"],
                              "topic_card": picked.get("topic_card") or {},
                              "vertical": vertical,
                              "writing_mode": body.get("writing_mode") or DEFAULT_WRITING_MODE,
                              "style": (body.get("style")
                                        if isinstance(body.get("style"), dict) else {}),
                              "auto_push": body.get("auto_push") is True,
                              "owner": self.user["id"],
                              "_is_admin": (self.user["role"] == "admin")})
            res["picked"] = picked
            self._json(res)
            return

        if path == "/api/schedules":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            self._json(schedule_upsert(self.user["id"], body,
                                      self.user["role"] == "admin"))
            return

        m = re.fullmatch(r"/api/schedules/([0-9a-f]+)/(toggle|delete|run)", path)
        if m:
            sid, action = m.group(1), m.group(2)
            uid = self.user["id"]
            item = next((x for x in schedule_read(uid) if x.get("id") == sid), None)
            if not item:
                self._json({"ok": False, "error": "没有这个排程"})
                return
            if action == "delete":
                self._json(schedule_delete(uid, sid))
                return
            if action == "toggle":
                self._json(schedule_set_enabled(
                    uid, sid, bool((json.loads(raw.decode("utf-8") or "{}") or {})
                                   .get("enabled"))))
                return
            self._json(schedule_start(uid, sid))
            return

        m = re.fullmatch(r"/api/queue/([0-9a-zA-Z_-]+)/remove", path)
        if m:
            self._json(queue_remove(m.group(1)))
            return

        m = re.fullmatch(r"/api/queue/([0-9a-zA-Z_-]+)/move", path)
        if m:
            try:
                delta = int((json.loads(raw.decode("utf-8") or "{}") or {}).get("delta", 0))
            except Exception:
                delta = 0
            self._json(queue_move(m.group(1), delta))
            return

        if path == "/api/topics":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            text = (body.get("title") or "").strip()
            if len(text) < 4:
                self._json({"ok": False, "error": "选题至少写 4 个字"})
                return
            uid = self.user["id"]
            items = topics_read(uid)
            item = {"id": uuid.uuid4().hex[:12], "title": text,
                    "note": (body.get("note") or "").strip(),
                    "source": (body.get("source") or "手动").strip(),
                    "created_at": datetime.now(CST).isoformat(timespec="seconds")}
            items.insert(0, item)
            topics_write(items, uid)
            self._json({"ok": True, "item": item, "count": len(items)})
            return

        m = re.fullmatch(r"/api/topics/([0-9a-zA-Z_-]+)/remove", path)
        if m:
            uid = self.user["id"]
            items = [i for i in topics_read(uid) if i.get("id") != m.group(1)]
            topics_write(items, uid)
            self._json({"ok": True, "count": len(items)})
            return

        if path == "/api/metrics":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            rid = (body.get("run_id") or "").strip()
            if not rid:
                self._json({"ok": False, "error": "缺少 run_id"})
                return
            data = metrics_read()
            def num(key):
                try:
                    return max(0, int(body.get(key) or 0))
                except Exception:
                    return 0
            data[rid] = {"reads": num("reads"), "likes": num("likes"),
                         "shares": num("shares"), "follows": num("follows"),
                         "note": (body.get("note") or "").strip(),
                         "at": datetime.now(CST).isoformat(timespec="seconds")}
            metrics_write(data)
            self._json({"ok": True, "record": data[rid]})
            return

        if path == "/api/drafts/delete":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            mid = (body.get("media_id") or "").strip()
            if not mid:
                self._json({"ok": False, "error": "缺少 media_id"})
                return
            try:
                r = wx_post("draft/delete", {"media_id": mid})
            except Exception as e:
                self._json({"ok": False, "error": str(e)[:200]})
                return
            self._json({"ok": not r.get("errcode"), "raw": r})
            return

        if path == "/api/images/config":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            s = img_secrets()
            for k in ("unsplash", "pexels", "pixabay", "gemini",
                      "gemini_image_model", "image_gen_provider",
                      "illustration_mode", "illustration_style"):
                if k in body:
                    v = (body.get(k) or "").strip()
                    if v:
                        s[k] = v
                    else:
                        s.pop(k, None)
            save_img_secrets(s)
            self._json({"ok": True, "unsplash": bool(s.get("unsplash")),
                       "pexels": bool(s.get("pexels")),
                       "pixabay": bool(s.get("pixabay")),
                       "gemini": bool(gemini_image_key()),
                       "gemini_image_model": gemini_image_model(),
                       "image_gen_provider": str(
                           s.get("image_gen_provider") or "auto"),
                       "illustration_mode": str(
                           s.get("illustration_mode") or "code_agent"),
                       "illustration_style": str(
                           s.get("illustration_style") or "anime"),
                       "openverse": True, "wikimedia": True})
            return

        if path == "/api/research/config":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能配置检索服务"}, 403)
                return
            self._json({"ok": False,
                        "error": "检索统一由执行服务完成，无需单独搜索 Key"})
            return

        if path == "/api/research/test":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能测试检索服务"}, 403)
                return
            if agent_runner.DEEPSEEK_ONLY:
                self._json({"ok": True, "count": 0, "ms": 0,
                            "message": "检索由执行服务完成"})
                return
            if not research_available():
                self._json({"ok": False, "error": "检索服务尚未配置"})
                return
            r = research.probe()
            if not r.get("ok"):
                err = str(r.get("error") or "")
                low = err.lower()
                if "401" in low or "403" in low or "invalid api key" in low:
                    r["error"] = "检索服务凭据无效或已失效"
                elif "402" in low or "balance" in low or "credits" in low:
                    r["error"] = "检索服务额度不足（HTTP 402）"
                elif "429" in low:
                    r["error"] = "请求太频繁，稍后再试（HTTP 429）"
                else:
                    r["error"] = err[:160] or "检索失败"
            self._json(r)
            return

        if path == "/api/learning/reference":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            account = (body.get("account") or "").strip().lower()
            text = str(body.get("text") or "").strip()
            if not owns_account(self.user["id"], account,
                                self.user["role"] == "admin"):
                self._json({"ok": False, "error": "没有这个公众号"}, 403)
                return
            if len(text) < 1800:
                self._json({"ok": False, "error": "参考文章正文至少 1800 字"})
                return
            proc = subprocess.run(
                [PYTHON, str(HERE / "learn_style.py"),
                 "--account", account,
                 "--reference-name", str(body.get("name") or "公开样例")[:80],
                 "--reference-text", text[:45000],
                 "--backend", str(body.get("backend") or "auto")[:20]],
                capture_output=True, text=True, timeout=240)
            try:
                result = json.loads((proc.stdout or "").strip().splitlines()[-1])
            except Exception:
                result = {"ok": False, "error": ((proc.stdout or "") +
                                                  (proc.stderr or ""))[-300:]}
            self._json(result)
            return

        if path == "/api/learning/retrain":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            account = (body.get("account") or "").strip().lower()
            if not owns_account(self.user["id"], account,
                                self.user["role"] == "admin"):
                self._json({"ok": False, "error": "没有这个公众号"}, 403)
                return
            backend = str(body.get("backend") or "auto").strip().lower()
            if backend not in ("auto", "direct", "minimax", "hermes", "codex"):
                self._json({"ok": False, "error": "不支持的学习引擎"})
                return
            env = dict(os.environ)
            if backend != "auto":
                env["STYLE_LEARNING_BACKEND"] = backend
            proc = subprocess.run(
                [PYTHON, str(HERE / "train_corpus.py"),
                 "--account", account,
                 "--vertical", account_vertical(account),
                 "--force", "--check-variants", "--timeout", "600"],
                capture_output=True, text=True, timeout=660, env=env)
            try:
                result = json.loads((proc.stdout or "").strip().splitlines()[-1])
            except Exception:
                result = {"ok": False, "error": ((proc.stdout or "") +
                                                  (proc.stderr or ""))[-300:]}
            self._json(result)
            return

        if path == "/api/accounts":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                return
            try:
                self._json(account_add(body, owner=self.user["id"]))
            except Exception as e:
                self._json({"ok": False, "error": str(e)[:160]}, 500)
            return

        if path == "/api/users":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能加人"}, 403)
                return
            b = body_json()
            self._json(AUTH.create_user(b.get("name") or "", b.get("password") or ""))
            return

        # 把公众号转交给某个用户（只有管理员能做）。
        # 没有这一步，新加的用户名下永远是空的——加了他也用不了。
        m = re.fullmatch(r"/api/accounts/([0-9a-zA-Z_-]+)/owner", path)
        if m:
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能转交公众号"}, 403)
                return
            alias = m.group(1)
            b = body_json()
            owner = (b.get("owner") or "").strip()
            if owner and not AUTH.get_user(owner):
                self._json({"ok": False, "error": "没有这个用户"})
                return
            cfg = accounts_config()
            entry = (cfg.get("accounts") or {}).get(alias)
            if not entry:
                self._json({"ok": False, "error": "没有这个账号"})
                return
            entry["owner"] = owner
            if not account_save_config(cfg):
                self._json({"ok": False, "error": "写账号配置失败"})
                return
            who = AUTH.get_user(owner)
            self._json({"ok": True, "alias": alias, "owner": owner,
                        "owner_name": (who or {}).get("name") or "未分配"})
            return

        m = re.fullmatch(r"/api/users/([0-9a-f]+)/(password|delete)", path)
        if m:
            uid, action = m.group(1), m.group(2)
            if self.user["role"] != "admin" and uid != self.user["id"]:
                self._json({"ok": False, "error": "只能改自己的密码"}, 403)
                return
            b = body_json()
            if action == "password":
                self._json(AUTH.set_password(uid, b.get("password") or ""))
            else:
                if uid == self.user["id"]:
                    self._json({"ok": False, "error": "不能删掉自己"})
                    return
                # 这个人名下的账号要跟着走，别留成孤儿
                cfg = accounts_config()
                freed = [a for a, e in (cfg.get("accounts") or {}).items()
                         if (e.get("owner") or "") == uid]
                r = AUTH.delete_user(uid)
                if r.get("ok") and freed:
                    for a in freed:
                        cfg["accounts"][a]["owner"] = ""
                    account_save_config(cfg)
                    r["freed_accounts"] = freed
                self._json(r)
            return

        m = re.fullmatch(r"/api/users/([0-9a-f]+)/role", path)
        if m:
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能改角色"}, 403)
                return
            b = body_json()
            self._json(AUTH.set_role(m.group(1), (b.get("role") or "").strip()))
            return

        m = re.fullmatch(r"/api/accounts/([0-9a-zA-Z_-]+)/(update|delete|test)", path)
        if m:
            alias, action = m.group(1), m.group(2)
            if not owns_account(self.user["id"], alias, self.user["role"] == "admin"):
                self._json({"ok": False, "error": "没有这个账号"}, 403)
                return
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            if action == "update":
                self._json(account_update(alias, body))
            elif action == "delete":
                self._json(account_delete(alias))
            else:
                appid, secret, _t = account_credentials(alias)
                if not appid or not secret:
                    self._json({"ok": False, "error": "这个账号还没配置 AppID / AppSecret"})
                    return
                info = wechat_account_info(appid, secret)
                if info.get("ok"):
                    save_account_info(alias, info)
                self._json(info)
            return

        if path == "/api/images/search":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            rid = (body.get("run_id") or "").strip()
            src = find_live(rid) if rid else None
            query = (body.get("query") or "").strip()
            if not query and src:
                st = article_stats(src / "article.md")
                job = read_json(src / "job.json") or {}
                query = suggest_image_query(
                    job.get("topic") or "", st["headings"],
                    vertical=job.get("vertical") or account_vertical(job.get("account") or ""))
            if not query:
                self._json({"error": "没有搜索词", "items": []})
                return
            which = (body.get("source") or "").strip().lower()
            self._json(image_search(query, which))
            return

        if path == "/api/images/apply":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            rid = (body.get("run_id") or "").strip()
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法配图"})
                return
            picks = body.get("picks") or []
            if not picks:
                self._json({"ok": False, "error": "没有选中的图片"})
                return
            if any(p.get("requires_permission") for p in picks) \
                    and body.get("confirmed_rights") is not True:
                self._json({"ok": False, "error": "社媒/论坛图片需要先确认授权"}, 400)
                return
            imgs_dir = src / "imgs"
            imgs_dir.mkdir(parents=True, exist_ok=True)
            job = read_json(src / "job.json") or {}
            history = image_history.ImageHistory().acquire()
            saved, errors = [], []
            for i, p in enumerate(picks[:6]):
                try:
                    if history.seen_candidate(p):
                        errors.append("%s: 历史文章已使用过" % (p.get("id") or "图片"))
                        continue
                    entry = download_pick_image(
                        p, imgs_dir, i,
                        allow_screenshot=body.get("confirmed_rights") is True)
                    image_path = src / entry["file"]
                    duplicate, fp = history.seen_blob(
                        image_path.read_bytes(), exclude_run_id=job.get("run_id") or "")
                    if duplicate:
                        image_path.unlink(missing_ok=True)
                        errors.append("%s: 与历史文章图片重复" % (p.get("id") or "图片"))
                        continue
                    entry.update(fp)
                    history.remember(fp, p, job, entry["file"])
                    history.save()
                    saved.append(entry)
                except Exception as e:
                    errors.append("%s: %s" % (p.get("id") or "图片", str(e)[:80]))
            if not saved:
                history.close()
                self._json({"ok": False, "error": "图片都没下载成功", "errors": errors})
                return
            res = insert_images(src / "article.md", saved)
            subprocess.run([PYTHON, str(PIPELINE / "gen_inline_images.py"),
                            "--job", str(src / "job.json"),
                            "--article", str(src / "article.md"),
                            "--imgs-dir", str(imgs_dir), "--max", "6",
                            "--record-stage"],
                           capture_output=True, text=True, timeout=180)
            scan()
            history.close()
            self._json({"ok": True, "inserted": res.get("inserted", 0),
                        "files": [s["file"] for s in saved], "errors": errors})
            return

        if path == "/api/images/sections/preview":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            rid = (body.get("run_id") or "").strip()
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法配图"})
                return
            job = read_json(src / "job.json") or {}
            sections = article_sections(src / "article.md")
            stats = article_stats(src / "article.md")
            target = desired_image_count(sections, int(stats.get("chars") or 0))
            chosen = section_queries(job.get("topic") or "",
                                     sections, target)
            if not chosen:
                self._json({"ok": False,
                            "error": "没有可配图的小节（可能已有图或小节太短）"})
                return
            with ThreadPoolExecutor(max_workers=min(3, len(chosen))) as pool:
                out = list(pool.map(section_preview, chosen))
            used = set()
            for x in out:
                if not x["items"]:
                    continue
                if x["items"][0].get("id") in used:
                    alt = next((it for it in x["items"]
                                if it.get("id") not in used), None)
                    if alt:
                        x["items"].remove(alt)
                        x["items"].insert(0, alt)
                used.add(x["items"][0].get("id"))
            self._json({"ok": any(x["items"] for x in out), "sections": out})
            return

        if path == "/api/images/sections/apply":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            rid = (body.get("run_id") or "").strip()
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法配图"})
                return
            picks = body.get("picks") or []
            if not picks:
                self._json({"ok": False, "error": "没有选中的图片"})
                return
            if any(p.get("requires_permission") for p in picks) \
                    and body.get("confirmed_rights") is not True:
                self._json({"ok": False, "error": "社媒/论坛图片需要先确认授权"}, 400)
                return
            imgs_dir = src / "imgs"
            imgs_dir.mkdir(parents=True, exist_ok=True)
            job = read_json(src / "job.json") or {}
            history = image_history.ImageHistory().acquire()
            entries, errors = [], []
            for i, p in enumerate(picks[:6]):
                try:
                    if history.seen_candidate(p):
                        errors.append("%s: 历史文章已使用过" % (p.get("id") or "图片"))
                        continue
                    e = download_pick_image(
                        p, imgs_dir, i,
                        allow_screenshot=body.get("confirmed_rights") is True)
                    image_path = src / e["file"]
                    duplicate, fp = history.seen_blob(
                        image_path.read_bytes(), exclude_run_id=job.get("run_id") or "")
                    if duplicate:
                        image_path.unlink(missing_ok=True)
                        errors.append("%s: 与历史文章图片重复" % (p.get("id") or "图片"))
                        continue
                    e.update(fp)
                    history.remember(fp, p, job, e["file"])
                    history.save()
                    e["heading"] = (p.get("heading") or "").strip()
                    if p.get("alt"):
                        e["alt"] = p["alt"]
                    if e["heading"]:
                        entries.append(e)
                except Exception as e:
                    errors.append("%s: %s" % (p.get("id") or "图片", str(e)[:80]))
            if not entries:
                history.close()
                self._json({"ok": False, "error": "图片都没下载成功", "errors": errors})
                return
            res = insert_images_at_sections(src / "article.md", entries)
            subprocess.run([PYTHON, str(PIPELINE / "gen_inline_images.py"),
                            "--job", str(src / "job.json"),
                            "--article", str(src / "article.md"),
                            "--imgs-dir", str(imgs_dir), "--max", "6",
                            "--record-stage"],
                           capture_output=True, text=True, timeout=180)
            scan()
            history.close()
            self._json({"ok": True, "inserted": res.get("inserted", 0),
                        "files": [e["file"] for e in entries], "errors": errors})
            return

        if path == "/api/images/upload":
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            rid = (body.get("run_id") or "").strip()
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法配图"})
                return
            name = re.sub(r"[^0-9A-Za-z._-]", "_", (body.get("name") or "upload"))[-60:]
            data_b64 = (body.get("data") or "").split(",")[-1]
            try:
                import base64
                blob = base64.b64decode(data_b64)
            except Exception:
                self._json({"ok": False, "error": "图片数据解析失败"})
                return
            if len(blob) < 8000:
                self._json({"ok": False, "error": "文件太小，可能不是图片"})
                return
            if len(blob) > 12 * 1024 * 1024:
                self._json({"ok": False, "error": "图片超过 12MB，先压缩一下"})
                return
            job = read_json(src / "job.json") or {}
            history = image_history.ImageHistory().acquire()
            duplicate, fp = history.seen_blob(
                blob, exclude_run_id=job.get("run_id") or "")
            if duplicate:
                history.close()
                self._json({"ok": False,
                            "error": "这张图已经在其他文章中使用过，不能重复插入"})
                return
            imgs_dir = src / "imgs"
            dest, note = save_and_normalize(imgs_dir, "upload-" + name, blob)
            history.remember(
                fp, {"id": "upload:" + fp["sha256"], "source": "用户上传"},
                job, "imgs/" + dest.name)
            history.save()
            history.close()
            credit = (body.get("credit") or "").strip()
            res = insert_images(src / "article.md",
                                [{"file": "imgs/" + dest.name,
                                  "alt": (body.get("alt") or "").strip(),
                                  "credit": credit}])
            subprocess.run([PYTHON, str(PIPELINE / "gen_inline_images.py"),
                            "--job", str(src / "job.json"),
                            "--article", str(src / "article.md"),
                            "--imgs-dir", str(imgs_dir), "--max", "6",
                            "--record-stage"],
                           capture_output=True, text=True, timeout=180)
            scan()
            self._json({"ok": True, "file": "imgs/" + dest.name,
                        "inserted": res.get("inserted", 0), "note": note})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/growth", path)
        if m:
            rid = m.group(1)
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法生成传播素材"})
                return
            out = auto_growth_for_job(src / "job.json", force=True)
            scan()
            self._json({"ok": out.get("status") == "completed", **out})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/growth/apply_title", path)
        if m:
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            title = re.sub(r"\s+", " ", (body.get("title") or "")).strip()
            if not 4 <= len(title) <= 32:
                self._json({"ok": False, "error": "标题需要 4—32 个字"})
                return
            rid = m.group(1)
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法改标题"})
                return
            job = read_json(src / "job.json") or {}
            state = job_state(job, writer_alive(rid))
            if state in ("running", "drafted"):
                self._json({"ok": False, "error": "写作中或已推草稿的任务不能直接改标题"})
                return
            article = src / "article.md"
            if not article.is_file():
                self._json({"ok": False, "error": "article.md 不存在"})
                return
            text = article.read_text(encoding="utf-8", errors="replace")
            if re.search(r"^#\s+.+$", text, re.M):
                text = re.sub(r"^#\s+.+$", "# " + title, text, count=1, flags=re.M)
            else:
                text = "# " + title + "\n\n" + text
            article.write_text(text, encoding="utf-8")
            cv = auto_cover_for_job(src / "job.json", force=True)
            p = subprocess.run(
                [PYTHON, str(PIPELINE / "pipeline_runtime.py"), "prepare",
                 "--job", str(src / "job.json")],
                capture_output=True, text=True, timeout=300)
            scan()
            self._json({"ok": True, "title": title, "cover": cv,
                        "prepare_ok": p.returncode == 0,
                        "log_tail": ((p.stdout or "") + (p.stderr or ""))[-800:]})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/cover/select", path)
        if m:
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            rid = m.group(1)
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，无法更换封面"})
                return
            job = read_json(src / "job.json") or {}
            if job_state(job, writer_alive(rid)) in ("running", "drafted"):
                self._json({"ok": False, "error": "写作中或已推草稿的任务不能更换封面"})
                return
            try:
                index = int(body.get("index"))
            except Exception:
                index = 0
            meta_path = src / "cover" / "cover.json"
            meta = read_json(meta_path) or {}
            candidate = next((x for x in meta.get("candidates") or []
                              if int(x.get("index") or 0) == index), None)
            if not candidate:
                self._json({"ok": False, "error": "没有这个封面候选"})
                return
            source = (src / candidate.get("path", "")).resolve()
            cover_dir = (src / "cover").resolve()
            if cover_dir not in source.parents or not source.is_file():
                self._json({"ok": False, "error": "封面候选文件不存在"})
                return
            shutil.copy2(source, src / "cover" / "cover.png")
            meta.update({
                "selected_candidate": index,
                "cover_line": candidate.get("line") if candidate.get("line") != meta.get("title") else "",
                "cover_score": candidate.get("score"),
                "selected_at": datetime.now(CST).isoformat(timespec="seconds"),
            })
            try:
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
            except OSError as e:
                self._json({"ok": False, "error": "写封面配置失败：%s" % str(e)[:100]})
                return
            scan()
            self._json({"ok": True, "selected_candidate": index,
                        "cover_line": meta.get("cover_line") or "",
                        "score": meta.get("cover_score")})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/push", path)
        if m:
            self._json(run_finish(m.group(1), enforce_style=True))
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/retry", path)
        if m:
            self._json(retry_writer(m.group(1), self.user))
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/feedback", path)
        if m:
            rid = m.group(1)
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            try:
                rating = int(body.get("rating") or 0)
            except Exception:
                rating = 0
            if rating not in range(1, 6):
                self._json({"ok": False, "error": "评分必须是 1—5"})
                return
            issues = body.get("issues") or []
            if not isinstance(issues, list):
                issues = []
            src = find_live(rid)
            if not src:
                src = SNAP / rid
            if not (src / "job.json").is_file():
                self._json({"ok": False, "error": "找不到该任务的正文和任务记录"})
                return
            proc = subprocess.run(
                [PYTHON, str(HERE / "learn_style.py"),
                 "--job", str(src / "job.json"),
                 "--rating", str(rating),
                 "--issues", json.dumps([str(x)[:80] for x in issues[:12]],
                                         ensure_ascii=False),
                 "--note", str(body.get("note") or "")[:2000]],
                capture_output=True, text=True, timeout=240)
            try:
                result = json.loads((proc.stdout or "").strip().splitlines()[-1])
            except Exception:
                result = {"ok": False, "error": ((proc.stdout or "") +
                                                  (proc.stderr or ""))[-300:]}
            self._json(result)
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/verify", path)
        if m:
            who = ""
            try:
                who = (json.loads(raw.decode("utf-8") or "{}") or {}).get("by", "")
            except Exception:
                pass
            self._json(mark_verified(m.group(1), who))
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/check", path)
        if m:
            rid = m.group(1)
            src = find_live(rid)
            if not src:
                self._json({"ok": False, "error": "这一轮不在工作区，历史任务不能重跑质检"})
                return
            p = subprocess.run([PYTHON, str(PIPELINE / "pipeline_runtime.py"), "check",
                                "--job", str(src / "job.json")],
                               capture_output=True, text=True, timeout=180)
            try:
                data = json.loads(p.stdout or "{}")
            except Exception:
                data = {}
            if not data:
                self._json({"ok": False, "error": "质检没有返回结果",
                            "log": ((p.stdout or "") + (p.stderr or ""))[-600:]})
                return
            w = data.get("writing") or {}
            self._json({"ok": True, "status": data.get("status"),
                        "score": w.get("score"), "grade": w.get("grade"),
                        "dimensions": w.get("dimensions") or {},
                        "problems": data.get("problems") or [],
                        "hints": data.get("hints") or [],
                        "body_chars": data.get("body_chars")})
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/archive", path)
        if m:
            self._json(archive_run(m.group(1)))
            return

        m = re.fullmatch(r"/api/runs/([0-9a-zA-Z_-]+)/cancel", path)
        if m:
            self._json(cancel_run(m.group(1)))
            return

        if path == "/api/providers/check":
            if self.user["role"] != "admin":
                self._json({"ok": False, "error": "只有管理员能触发检测"}, 403)
                return
            self._json(providers_status(force=True))
            return
        self._json({"error": "unknown route", "path": path}, 404)


def main():
    if not AUTH.needs_setup():
        ensure_demo_user()
    scan()
    billing_sync()
    backfill_stage_times()
    # 后台盯着模型供应商的可用性，页面请求只读缓存
    threading.Thread(target=provider_watchdog, daemon=True).start()
    # 后台看队列：上一轮跑完就把下一个拉起来
    threading.Thread(target=queue_worker, daemon=True).start()
    # 全自动任务写完并终检通过后，自动推送到对应的公众号草稿箱
    threading.Thread(target=auto_push_worker, daemon=True).start()
    # 按用户设置的间隔或每日时间创建全自动生产任务
    threading.Thread(target=schedule_worker, daemon=True).start()
    # 无人在线看页面时，也要及时结算或退回文章额度
    threading.Thread(target=billing_worker, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("content-console v0.3 listening on http://%s:%d" % (HOST, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

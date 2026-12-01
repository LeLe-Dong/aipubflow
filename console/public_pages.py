"""Public help and service pages for the Content Studio."""
from __future__ import annotations

import os
from html import escape


PUBLIC_CSS = """
:root {
  --ground: #f3f3ec;
  --surface: #fffefa;
  --soft: #e9ede2;
  --ink: #1f2c1e;
  --muted: #616c5d;
  --faint: #65705f;
  --line: #dfe3d7;
  --line-strong: #b9c1ad;
  --accent: #2d4a2b;
  --accent-ink: #2d4a2b;
  --accent-soft: #edf1e8;
  --positive: #3f6f45;
  --warning: #7b4512;
  --radius: 10px;
  --font: "DM Sans", -apple-system, BlinkMacSystemFont, "PingFang SC",
    "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif;
  --display: "FreeSerif", "Iowan Old Style", Georgia, "Songti SC", "STSong", serif;
}
@font-face {
  font-family: "DM Sans";
  src: url("/dm-sans-regular.ttf") format("truetype");
  font-style: normal;
  font-weight: 400 800;
  font-display: swap;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--ground);
  color: var(--ink);
  font: 16px/1.7 var(--font);
  -webkit-font-smoothing: antialiased;
}
a { color: inherit; }
button, input { font: inherit; }
.skip {
  position: fixed;
  left: 18px;
  top: -80px;
  z-index: 100;
  padding: 10px 14px;
  border-radius: 8px;
  background: var(--ink);
  color: #fff;
}
.skip:focus { top: 16px; }
.site-header {
  position: sticky;
  top: 0;
  z-index: 20;
  background: var(--surface);
}
.header-inner {
  width: min(1180px, calc(100% - 40px));
  min-height: 66px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  gap: 16px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 11px;
  text-decoration: none;
}
.brand-mark {
  width: 34px;
  height: 34px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  background: var(--ink);
  color: #fff;
  font-size: 16px;
  font-weight: 700;
}
.brand-copy b {
  display: block;
  font-size: 15px;
  line-height: 1.25;
}
.brand-copy span {
  display: block;
  color: var(--muted);
  font-size: 12px;
  margin-top: 2px;
}
.site-nav {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 4px;
}
.site-nav a {
  padding: 8px 10px;
  border-radius: 7px;
  color: var(--muted);
  font-size: 13px;
  text-decoration: none;
}
.site-nav a:hover,
.site-nav a[aria-current="page"] {
  background: var(--accent-soft);
  color: var(--accent-ink);
}
.nav-login {
  margin-left: 6px;
  padding: 8px 13px !important;
  background: #e9ede2;
  color: var(--ink) !important;
  font-weight: 600;
}
.wrap {
  width: min(1180px, calc(100% - 40px));
  margin: 0 auto;
}
.hero {
  padding: 68px 0 54px;
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(320px, .75fr);
  gap: 56px;
  align-items: end;
}
.hero h1 {
  margin: 0;
  max-width: 760px;
  font-family: var(--display);
  font-size: clamp(38px, 5vw, 62px);
  line-height: 1.06;
  letter-spacing: -.04em;
}
.hero-lead {
  margin: 22px 0 0;
  max-width: 650px;
  color: var(--muted);
  font-size: 18px;
  line-height: 1.75;
}
.hero-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 28px;
}
.button {
  min-height: 44px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0 16px;
  border: 0;
  border-radius: 8px;
  background: #e9ede2;
  color: var(--ink);
  font-size: 14px;
  font-weight: 600;
  text-decoration: none;
}
.button:hover { border-color: #9ba58f; }
.button.primary {
  border-color: var(--ink);
  background: var(--ink);
  color: #fff;
}
.product-board {
  border: 0;
  border-radius: var(--radius);
  background: var(--surface);
  padding: 18px;
}
.board-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--line); /* taste-skill-ignore hairline: product UI fragment */
  font-size: 13px;
}
.board-head b { font-size: 15px; }
.status {
  color: var(--positive);
  font-size: 12px;
  font-weight: 600;
}
.step-list {
  list-style: none;
  margin: 12px 0 0;
  padding: 0;
}
.step-list li {
  min-height: 44px;
  display: grid;
  grid-template-columns: 26px 1fr auto;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid var(--line); /* taste-skill-ignore hairline: product UI fragment */
  font-size: 13px;
}
.step-list li:last-child { border-bottom: 0; }
.step-number {
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--soft);
  color: var(--accent-ink);
  font-size: 11px;
  font-weight: 700;
}
.step-meta { color: var(--faint); font-size: 11px; }
.section-band {
  padding: 58px 0;
}
.section-head {
  display: grid;
  grid-template-columns: minmax(0, .75fr) minmax(0, 1.25fr);
  gap: 48px;
  margin-bottom: 28px;
  align-items: start;
}
.section-head h2 {
  margin: 0;
  font-family: var(--display);
  font-size: clamp(26px, 3vw, 38px);
  line-height: 1.15;
  letter-spacing: -.025em;
}
.section-head p {
  margin: 2px 0 0;
  color: var(--muted);
  font-size: 15px;
  line-height: 1.75;
  max-width: 68ch;
}
.search-box {
  width: 100%;
  min-height: 56px;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 16px;
  border: 0;
  border-radius: var(--radius);
  background: var(--surface);
}
.search-box svg { width: 19px; height: 19px; color: var(--muted); }
.search-box input {
  width: 100%;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--ink);
  font-size: 16px;
}
.search-box:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px rgba(73, 103, 67, .18); /* taste-skill-ignore shadow: focus ring */
}
.guide-layout {
  display: grid;
  grid-template-columns: 230px minmax(0, 1fr);
  gap: 44px;
  align-items: start;
}
.guide-nav {
  position: sticky;
  top: 92px;
  display: grid;
  gap: 3px;
}
.guide-nav a {
  padding: 8px 10px;
  border-radius: 7px;
  color: var(--muted);
  font-size: 14px;
  text-decoration: none;
}
.guide-nav a:hover {
  background: var(--surface);
  color: var(--ink);
}
.guide-group { margin-bottom: 34px; }
.guide-group h2 {
  margin: 0 0 12px;
  font-family: var(--display);
  font-size: 24px;
  letter-spacing: -.02em;
}
.guide-entry {
  margin-bottom: 8px;
  padding: 18px;
  border-radius: 8px;
  background: var(--surface);
}
.guide-entry h3 {
  margin: 0 0 7px;
  font-size: 17px;
}
.guide-entry p {
  margin: 0;
  max-width: 68ch;
  color: var(--ink);
  line-height: 1.75;
}
.guide-entry code {
  padding: 2px 5px;
  border-radius: 4px;
  background: var(--soft);
  color: var(--ink);
  font-size: 13px;
}
.notice {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 8px;
  background: var(--accent-soft);
  color: #2f482c;
  font-size: 13px;
  line-height: 1.7;
  max-width: 68ch;
}
.empty-search {
  display: none;
  padding: 28px;
  border-radius: var(--radius);
  background: var(--surface);
  color: var(--muted);
}
.faq-list {
  display: grid;
  gap: 8px;
}
.faq-list details {
  border-radius: 8px;
  background: var(--surface);
}
.faq-list summary {
  min-height: 62px;
  display: flex;
  align-items: center;
  padding: 14px 18px;
  cursor: pointer;
  font-size: 16px;
  font-weight: 600;
  list-style: none;
}
.faq-list summary::-webkit-details-marker { display: none; }
.faq-list summary::after {
  content: "+";
  margin-left: auto;
  color: var(--accent-ink);
  font-size: 22px;
  font-weight: 400;
}
.faq-list details[open] summary::after { content: "−"; }
.faq-list p {
  margin: 0;
  padding: 0 18px 18px;
  max-width: 68ch;
  color: var(--ink);
  line-height: 1.75;
}
.gallery {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.gallery figure {
  margin: 0;
  overflow: hidden;
  border: 0;
  border-radius: var(--radius);
  background: var(--surface);
}
.gallery img {
  display: block;
  width: 100%;
  height: auto;
}
.gallery figcaption {
  padding: 10px 13px;
  color: var(--muted);
  font-size: 13px;
}
.service-layout {
  display: grid;
  grid-template-columns: 250px minmax(0, 1fr);
  gap: 56px;
  align-items: start;
}
.service-index {
  position: sticky;
  top: 92px;
  padding: 16px;
  border-radius: var(--radius);
  background: var(--surface);
}
.service-index strong {
  display: block;
  margin-bottom: 8px;
  font-size: 13px;
}
.service-index a {
  display: block;
  padding: 7px 4px;
  color: var(--muted);
  font-size: 14px;
  text-decoration: none;
}
.service-index a:hover { color: var(--accent-ink); }
.legal-section {
  padding: 0 0 52px;
  scroll-margin-top: 90px;
}
.legal-section + .legal-section {
  padding-top: 48px;
}
.legal-section h2 {
  margin: 0 0 18px;
  font-family: var(--display);
  font-size: 30px;
  letter-spacing: -.025em;
}
.legal-section h3 {
  margin: 26px 0 8px;
  font-size: 17px;
}
.legal-section p,
.legal-section li {
  color: var(--ink);
  line-height: 1.8;
}
.legal-section p { margin: 0 0 12px; max-width: 68ch; }
.legal-section ul { margin: 8px 0 0; padding-left: 20px; }
.rule-table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 16px;
  background: var(--surface);
}
.rule-table th,
.rule-table td {
  padding: 13px 15px;
  border-bottom: 1px solid var(--line); /* taste-skill-ignore hairline: real table */ 
  text-align: left;
  vertical-align: top;
}
.rule-table th {
  color: var(--muted);
  font-size: 13px;
  font-weight: 600;
}
.rule-table td { color: var(--ink); font-size: 14px; }
.support-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  margin-top: 20px;
}
.support-card {
  padding: 18px;
  border-radius: var(--radius);
  background: var(--surface);
}
.support-card h3 { margin-top: 0; }
.support-card p { margin-bottom: 10px; }
.support-card a {
  color: var(--accent-ink);
  font-weight: 600;
  text-underline-offset: 3px;
}
.site-footer {
  background: var(--surface);
}
.footer-inner {
  width: min(1180px, calc(100% - 40px));
  margin: 0 auto;
  padding: 28px 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  color: var(--muted);
  font-size: 13px;
}
.footer-links {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
}
.footer-links a { text-decoration: none; }
.footer-links a:hover { color: var(--ink); text-decoration: underline; }
.reveal {
  animation: rise .55s ease-out both;
}
.reveal:nth-child(2) {
  animation-delay: .08s;
}
@keyframes rise {
  from { opacity: 0; transform: translateY(18px); }
  to { opacity: 1; transform: translateY(0); }
}
.section-head,
.guide-entry,
.faq-list details,
.gallery figure,
.legal-section h2,
.legal-section p,
.legal-section ul,
.support-card {
  animation: rise .5s ease-out both;
}
@media (max-width: 900px) {
  .hero {
    grid-template-columns: 1fr;
    gap: 30px;
    padding-top: 46px;
  }
  .section-head,
  .guide-layout,
  .service-layout {
    grid-template-columns: 1fr;
    gap: 26px;
  }
  .guide-nav,
  .service-index {
    position: static;
  }
  .guide-nav,
  .service-index {
    display: flex;
    flex-wrap: wrap;
    gap: 3px 10px;
  }
  .service-index strong { width: 100%; }
}
@media (max-width: 620px) {
  .header-inner,
  .wrap,
  .footer-inner {
    width: min(100% - 32px, 1180px);
  }
  .header-inner {
    min-height: 60px;
  }
  .brand-copy span { display: none; }
  .site-nav a:not(.nav-login) { display: none; }
  .hero {
    padding: 38px 0 42px;
  }
  .hero h1 {
    font-size: 36px;
    line-height: 1.1;
  }
  .hero-lead { font-size: 16px; }
  .section-band { padding: 46px 0; }
  .gallery,
  .support-grid { grid-template-columns: 1fr; }
  .rule-table { display: block; overflow-x: auto; }
  .footer-inner {
    align-items: flex-start;
    flex-direction: column;
    padding: 24px 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  .reveal { animation: none; }
}
"""


def _header(active: str) -> str:
    current_help = ' aria-current="page"' if active == "help" else ""
    current_service = ' aria-current="page"' if active == "service" else ""
    return f"""
<header class="site-header">
  <div class="header-inner">
    <a class="brand" href="/help/">
      <span class="brand-mark" aria-hidden="true">内</span>
      <span class="brand-copy"><b>内容工作室</b><span>公众号内容生产平台</span></span>
    </a>
    <nav class="site-nav" aria-label="主导航">
      <a href="/help/"{current_help}>使用帮助</a>
      <a href="/service/"{current_service}>服务中心</a>
      <a class="nav-login" href="/login">登录平台</a>
    </nav>
  </div>
</header>"""


def _footer() -> str:
    return """
<footer class="site-footer">
  <div class="footer-inner">
    <span>内容工作室 · 公众号内容生产平台</span>
    <nav class="footer-links" aria-label="页面底部导航">
      <a href="/help/">使用帮助</a>
      <a href="/service/#rules">服务与额度规则</a>
      <a href="/service/#privacy">隐私与数据</a>
      <a href="/service/#support">联系支持</a>
      <a href="/login">登录</a>
    </nav>
  </div>
</footer>"""


def _shell(title: str, description: str, active: str, body: str, scripts: str = "") -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{escape(title)} · 内容工作室</title>
  <meta name="description" content="{escape(description)}">
  <style>{PUBLIC_CSS}</style>
</head>
<body>
  <a class="skip" href="#main">跳到主要内容</a>
  {_header(active)}
  {body}
  {_footer()}
  {scripts}
</body>
</html>"""


def help_page() -> str:
    body = """
<main id="main">
  <section class="wrap hero reveal">
    <div>
      <h1>公众号内容生产帮助</h1>
      <p class="hero-lead">从登录、选题、写作和原创配图，到终检与草稿箱交付。先按当前问题找到对应步骤，再回到工作台继续。</p>
      <div class="hero-actions">
        <a class="button primary" href="/login">进入工作台</a>
        <a class="button" href="/service/#rules">查看额度规则</a>
      </div>
    </div>
    <aside class="product-board" data-ui aria-label="生产流程摘要">
      <div class="board-head"><b>一条文章生产线</b><span class="status">流程可见</span></div>
      <ol class="step-list">
        <li><span class="step-number">1</span><span>选题与研究</span><span class="step-meta">资料</span></li>
        <li><span class="step-number">2</span><span>写作与编辑</span><span class="step-meta">正文</span></li>
        <li><span class="step-number">3</span><span>插画与封面</span><span class="step-meta">5—8 张</span></li>
        <li><span class="step-number">4</span><span>质量终检</span><span class="step-meta">核查</span></li>
        <li><span class="step-number">5</span><span>公众号草稿箱</span><span class="step-meta">交付</span></li>
      </ol>
    </aside>
  </section>

  <section class="wrap section-band" aria-labelledby="search-title">
    <div class="section-head">
      <h2 id="search-title">查找具体问题</h2>
      <div>
        <label class="search-box" for="helpSearch">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <circle cx="11" cy="11" r="6"></circle><path d="M16 16l4 4"></path>
          </svg>
          <input id="helpSearch" type="search" placeholder="输入登录、配图、草稿箱、支付等问题" autocomplete="off">
        </label>
        <div class="notice">结果会即时筛选。输入“支付”“失败”“封面”等关键词也可以。</div>
      </div>
    </div>

    <div class="guide-layout">
      <nav class="guide-nav" aria-label="帮助目录">
        <a href="#start">开始使用</a>
        <a href="#create">新建任务</a>
        <a href="#write">写作与配图</a>
        <a href="#deliver">终检与草稿箱</a>
        <a href="#billing">额度与支付</a>
        <a href="#faq">常见问题</a>
      </nav>
      <div id="helpResults">
        <section class="guide-group" id="start">
          <h2>开始使用</h2>
          <article class="guide-entry" data-search="登录 账号 密码 管理员">
            <h3>登录账号</h3>
            <p>使用管理员分配的账号和密码登录。评审账号的凭据只放在评审私有附件中，不在公开页面展示。</p>
          </article>
          <article class="guide-entry" data-search="公众号 账号 绑定 权限 萌宠">
            <h3>确认公众号权限</h3>
            <p>登录后打开“公众号”，确认当前账号拥有至少一个公众号。成员只能看到分配给自己的公众号、任务和草稿。</p>
          </article>
        </section>

        <section class="guide-group" id="create">
          <h2>新建任务</h2>
          <article class="guide-entry" data-search="新建任务 选题 AI 定题 自动生产">
            <h3>从主题或思路开始</h3>
            <p>点击“新建任务”，输入主题、角度或完整思路。内容至少需要 20 个字，选择公众号后即可创建。没有方向时可以点击“让 AI 定题”。</p>
          </article>
          <article class="guide-entry" data-search="全自动 自动排程 无人值守">
            <h3>全自动生产</h3>
            <p>“全自动生产”会按账号垂类、选题模式、篇幅和排版策略创建任务；需要定时运行时，在“自动排程”中配置。</p>
          </article>
        </section>

        <section class="guide-group" id="write">
          <h2>写作与配图</h2>
          <article class="guide-entry" data-search="精简 详细 写作模式 篇幅">
            <h3>选择写作模式</h3>
            <p>精简模式适合观点明确的中短篇，详细模式会展开 4—5 个章节。两种模式都经过标题、事实、AI 模板感和重复观点检查。</p>
          </article>
          <article class="guide-entry" data-search="插画 配图 封面 重复 5到8张">
            <h3>正文插画与封面</h3>
            <p>正文默认生成 5—8 张原创插画，并与章节内容绑定。封面使用固定比例原创插画并自动排版中文标题。同账号历史图片会参与去重。</p>
          </article>
          <article class="guide-entry" data-search="等待 很慢 任务 卡住 中断 重试">
            <h3>任务时间较长</h3>
            <p>完整文章需要经历检索、写作、编辑、视觉和终检。可以在任务详情查看当前阶段；失败、取消或中断的任务不会计费。</p>
          </article>
        </section>

        <section class="guide-group" id="deliver">
          <h2>终检与草稿箱</h2>
          <article class="guide-entry" data-search="质量 终检 评分 审核">
            <h3>查看质量结果</h3>
            <p>任务详情会展示标题、事实、结构、原创性和视觉检查结果。未达到质量门禁时，平台不会把内容标记为可交付。</p>
          </article>
          <article class="guide-entry" data-search="草稿箱 推送 发布 群发">
            <h3>推送公众号草稿箱</h3>
            <p>终检通过后可以手动或按策略自动推送草稿箱。平台不会直接群发，正式发布前仍需在公众号后台确认。</p>
          </article>
        </section>

        <section class="guide-group" id="billing">
          <h2>额度与支付</h2>
          <article class="guide-entry" data-search="免费额度 5篇 新用户 计费">
            <h3>额度如何扣除</h3>
            <p>新用户获赠 5 篇文章额度。成功产出可交付文章扣 1 篇；取消、失败或中断会自动退回。重试同一任务不会重复扣费。</p>
          </article>
          <article class="guide-entry" data-search="支付宝 支付 订单 到账 回调">
            <h3>支付后额度没有到账</h3>
            <p>返回账单页并刷新。平台以支付宝服务端验签和交易查询结果为准，不要仅凭前端页面判断。仍未到账时，请保留订单号联系支持。</p>
          </article>
        </section>

        <section class="guide-group" id="faq">
          <h2>常见问题</h2>
          <div class="faq-list">
            <details><summary>为什么不能创建任务？</summary><p>先检查是否已有公众号、额度是否足够，以及写作服务是否在线。若提示写作服务不可用，请稍后重试或联系管理员。</p></details>
            <details><summary>为什么文章没有出现在草稿箱？</summary><p>确认任务状态为终检通过，再执行推送。公众号接口授权过期、草稿数量达到上限或微信接口异常都会导致推送失败。</p></details>
            <details><summary>可以自动发布到公众号吗？</summary><p>当前只推送到草稿箱，不自动群发。发布动作由你在公众号后台完成。</p></details>
            <details><summary>插画为什么需要重新生成？</summary><p>当配图与章节内容不匹配、出现重复素材、文字错误或画面质量不达标时，可以单独重试配图或封面。</p></details>
            <details><summary>账号密码忘记怎么办？</summary><p>请联系平台管理员重置。管理员不会通过公开页面发送密码。</p></details>
            <details><summary>价格在哪里查看？</summary><p>登录后进入“账单”。价格、次数包和当前额度均以账单页为准。</p></details>
          </div>
        </section>
        <div class="empty-search" id="helpEmpty">没有找到匹配内容。可以换用“登录”“插画”“额度”等更短的关键词。</div>
      </div>
    </div>
  </section>

  <section class="wrap section-band" aria-labelledby="examples">
    <div class="section-head">
      <h2 id="examples">界面示例</h2>
      <p>以下是平台内的真实页面，分别对应任务总览、生产流程、账单和文章效果。</p>
    </div>
    <div class="gallery">
      <figure><img src="/public-assets/help-dashboard.png" width="1440" height="1000" loading="lazy" alt="内容工作室工作台"><figcaption>工作台与任务总览</figcaption></figure>
      <figure><img src="/public-assets/help-workflow.png" width="1440" height="1000" loading="lazy" alt="文章生产流程与任务详情"><figcaption>生产流程与任务详情</figcaption></figure>
      <figure><img src="/public-assets/help-billing.png" width="1440" height="1000" loading="lazy" alt="文章额度与订单页面"><figcaption>文章额度与支付宝订单</figcaption></figure>
      <figure><img src="/public-assets/help-published.png" width="1410" height="600" loading="lazy" alt="公众号文章发布后的预览"><figcaption>终稿与公众号文章效果</figcaption></figure>
    </div>
  </section>
</main>
"""
    scripts = """
<script>
const query = document.getElementById("helpSearch");
const entries = [...document.querySelectorAll(".guide-entry")];
const groups = [...document.querySelectorAll(".guide-group")];
const empty = document.getElementById("helpEmpty");
function filterHelp(){
  const q = query.value.trim().toLowerCase();
  let visible = 0;
  entries.forEach(entry => {
    const haystack = ((entry.dataset.search || "") + " " + entry.textContent).toLowerCase();
    const show = !q || haystack.includes(q);
    entry.hidden = !show;
    if(show) visible++;
  });
  groups.forEach(group => {
    group.hidden = ![...group.querySelectorAll(".guide-entry")].some(entry => !entry.hidden);
  });
  empty.style.display = visible ? "none" : "block";
}
query.addEventListener("input", filterHelp);
</script>"""
    return _shell(
        "使用帮助",
        "内容工作室公众号内容生产平台的使用帮助、操作说明和常见问题。",
        "help",
        body,
        scripts,
    )


def service_page() -> str:
    support_email = (os.environ.get("SUPPORT_EMAIL") or "").strip()
    if support_email:
        support_contact = (
            '<p>支持邮箱：<a href="mailto:%s">%s</a></p>'
            % (escape(support_email, quote=True), escape(support_email))
        )
    else:
        support_contact = (
            "<p>当前支持入口由平台管理员处理。请登录平台后联系管理员，"
            "并附上问题发生时间、任务编号和相关截图。</p>"
        )
    body = f"""
<main id="main">
  <section class="wrap hero reveal">
    <div>
      <h1>服务与数据规则</h1>
      <p class="hero-lead">这里说明文章额度的扣除方式、支付处理、数据使用边界和获得支持时需要提供的信息。</p>
      <div class="hero-actions">
        <a class="button primary" href="/login">进入工作台</a>
        <a class="button" href="/help/">查看使用帮助</a>
      </div>
    </div>
    <aside class="product-board" data-ui aria-label="服务规则摘要">
      <div class="board-head"><b>规则摘要</b><span class="status">当前版本</span></div>
      <ol class="step-list">
        <li><span class="step-number">1</span><span>新用户赠送</span><span class="step-meta">5 篇</span></li>
        <li><span class="step-number">2</span><span>成功成稿</span><span class="step-meta">扣 1 篇</span></li>
        <li><span class="step-number">3</span><span>失败或取消</span><span class="step-meta">自动退回</span></li>
        <li><span class="step-number">4</span><span>内容交付</span><span class="step-meta">仅草稿箱</span></li>
      </ol>
    </aside>
  </section>

  <section class="wrap section-band">
    <div class="service-layout">
      <nav class="service-index" aria-label="服务规则目录">
        <strong>页面目录</strong>
        <a href="#rules">服务与额度规则</a>
        <a href="#privacy">隐私与数据</a>
        <a href="#support">联系支持</a>
        <a href="#updates">页面更新</a>
      </nav>
      <div>
        <section class="legal-section" id="rules">
          <h2>服务与额度规则</h2>
          <p>内容工作室提供公众号选题、研究、写作、编辑、原创插画、封面、质量检查、排版和草稿箱推送能力。实际生成结果会受账号授权、公开资料、模型服务和微信接口状态影响。</p>
          <h3>文章额度</h3>
          <ul>
            <li>新用户首次开通时赠送 5 篇文章额度。</li>
            <li>成功产出可交付成稿后扣除 1 篇。取消、失败、阻塞或中断的任务自动退回额度。</li>
            <li>同一任务重试不会重复扣费。并发任务会先预占额度，结束后结算或释放。</li>
            <li>次数包当前永久有效，不自动续费。具体价格和剩余额度以登录后的账单页为准。</li>
          </ul>
          <h3>支付与订单</h3>
          <ul>
            <li>网页支付由支付宝处理，平台不保存银行卡信息或支付密码。</li>
            <li>订单以平台创建记录、支付宝服务端验签、金额核对和交易查询结果为准。</li>
            <li>重复通知使用幂等入账，同一笔成功订单不会重复增加额度。</li>
            <li>支付失败不会增加额度。已扣款但未到账时，请保留支付宝订单号联系支持核验。</li>
          </ul>
          <h3>内容交付</h3>
          <ul>
            <li>平台可以把终检通过的文章推送到公众号草稿箱，不会自动群发。</li>
            <li>发布前的标题、事实、引用、授权和合规责任仍需由公众号运营者确认。</li>
            <li>平台不承诺阅读量、涨粉、商业转化或任何特定传播结果。</li>
          </ul>
          <h3>使用边界</h3>
          <ul>
            <li>只能接入你有权管理和发布的公众号。</li>
            <li>不得用平台生成违法、侵权、虚假宣传、骚扰或批量垃圾内容。</li>
            <li>引用公开资料时应保留必要出处；图片使用应遵守来源许可和平台规则。</li>
          </ul>
        </section>

        <section class="legal-section" id="privacy">
          <h2>隐私与数据</h2>
          <p>平台只在提供内容生产、账户管理、支付结算、质量检查和安全运行所需的范围内处理数据。</p>
          <table class="rule-table">
            <thead><tr><th>数据类别</th><th>用途</th></tr></thead>
            <tbody>
              <tr><td>账号与权限</td><td>登录、区分公众号归属、限制成员可见范围。</td></tr>
              <tr><td>任务与文章内容</td><td>选题、检索、写作、编辑、配图、质量检查和草稿交付。</td></tr>
              <tr><td>公众号配置</td><td>调用公众号接口、推送草稿和读取账号基础信息。</td></tr>
              <tr><td>订单与额度</td><td>创建支付订单、验签、入账、退款和审计。</td></tr>
              <tr><td>运行日志</td><td>故障排查、安全审计、任务恢复和服务稳定性。</td></tr>
            </tbody>
          </table>
          <h3>处理方式</h3>
          <ul>
            <li>密码使用加盐哈希保存，平台不保存可还原的明文密码。</li>
            <li>公网访问使用 HTTPS，登录 Cookie 设置 HttpOnly 和 Secure。</li>
            <li>平台不会出售用户数据，也不会把个人凭据展示在公开作品页。</li>
            <li>为完成生成任务，必要的主题、稿件片段和检索上下文会发送给平台配置的模型服务商处理。</li>
            <li>支付宝支付信息由支付宝按支付服务规则处理，平台只接收完成订单所需的结果。</li>
          </ul>
          <h3>访问与删除</h3>
          <p>成员只能访问分配给自己的公众号、任务和草稿；管理员可以管理全部账号。任务、归档和运行记录会按实际服务需要保留。需要更正或删除数据时，请联系支持并提供用户名及相关任务或订单编号。</p>
        </section>

        <section class="legal-section" id="support">
          <h2>联系支持</h2>
          <p>提交问题前，请先记录用户名、任务编号、订单号、发生时间和页面提示。支付问题不要发送支付宝密码、短信验证码或完整支付凭据。</p>
          {support_contact}
          <div class="support-grid">
            <article class="support-card">
              <h3>账号或任务问题</h3>
              <p>说明预期结果、实际结果和对应任务编号。涉及草稿箱时，附上公众号后台的错误提示。</p>
              <a href="/help/#create">查看新建任务说明</a>
            </article>
            <article class="support-card">
              <h3>支付或额度问题</h3>
              <p>提供平台订单号与支付宝交易号，不要发送支付密码或验证码。平台会通过订单记录和服务端查单核验。</p>
              <a href="/login">登录后查看账单</a>
            </article>
          </div>
        </section>

        <section class="legal-section" id="updates">
          <h2>页面更新</h2>
          <p>最后更新：2026-11-26。服务规则或数据处理方式发生重要变化时，平台会更新本页内容。</p>
        </section>
      </div>
    </div>
  </section>

  <section class="wrap section-band" aria-labelledby="service-examples">
    <div class="section-head">
      <h2 id="service-examples">规则对应的界面</h2>
      <p>任务详情显示阶段与质量结果，账单页显示文章额度、支付宝订单和支付状态。</p>
    </div>
    <div class="gallery">
      <figure><img src="/public-assets/help-dashboard.png" width="1440" height="1000" loading="lazy" alt="内容工作室工作台"><figcaption>工作台与任务总览</figcaption></figure>
      <figure><img src="/public-assets/help-workflow.png" width="1440" height="1000" loading="lazy" alt="文章生产流程"><figcaption>生产流程与阶段状态</figcaption></figure>
      <figure><img src="/public-assets/help-billing.png" width="1440" height="1000" loading="lazy" alt="文章额度与支付宝账单"><figcaption>文章额度与支付宝订单</figcaption></figure>
      <figure><img src="/public-assets/help-published.png" width="1410" height="600" loading="lazy" alt="公众号文章预览"><figcaption>交付后的公众号文章效果</figcaption></figure>
    </div>
  </section>
</main>
"""
    return _shell(
        "服务与数据规则",
        "内容工作室的文章额度、支付、内容交付、隐私数据和支持规则。",
        "service",
        body,
    )

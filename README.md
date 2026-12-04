<p align="center">
  <img src="docs/logo.png" width="88" alt="Content Studio logo">
</p>

<h1 align="center">Content Studio</h1>

<h3 align="center">把一次选题，变成可交付的公众号内容生产线</h3>

<p align="center">
  从资料研究、长文写作、编辑重构到原创插画、质量门禁和公众号草稿箱，<br>
  每个环节都有状态、有产物、有检查结果，也有可恢复的执行记录。
</p>

<p align="center">
  <a href="https://aipubflow.asia/"><strong>在线体验</strong></a>
  ·
  <a href="#产品能力">产品能力</a>
  ·
  <a href="#生产流程">生产流程</a>
  ·
  <a href="#界面">界面</a>
  ·
  <a href="#系统架构">系统架构</a>
  ·
  <a href="#本地运行">本地运行</a>
</p>

<p align="center">
  <img alt="Production" src="https://img.shields.io/badge/status-production-c96d2c?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/Python-3-1d2733?style=flat-square&logo=python&logoColor=white">
  <img alt="Codex" src="https://img.shields.io/badge/Agent-Codex-1d2733?style=flat-square">
  <img alt="WeChat" src="https://img.shields.io/badge/WeChat-draft%20delivery-07c160?style=flat-square">
  <img alt="License" src="https://img.shields.io/badge/license-source--available-8a5a20?style=flat-square">
</p>

<p align="center">
  <a href="https://aipubflow.asia/">
    <img src="docs/screenshots/dashboard.png" alt="Content Studio 工作台" width="100%">
  </a>
</p>

<p align="center">
  <sub>当前生产版本。任务统计、评分和草稿产出集中在同一个工作台。</sub>
</p>

---

## 产品概述

公众号运营的难点经常藏在写作之外：选题是否重复，资料是否可靠，长文有没有 AI 腔，图片是否和章节对得上，封面是否与主题相关，终检结果能不能追溯，最后又是否能稳定进入草稿箱。

Content Studio 将这些动作组织成一条统一的生产流水线。运营者给出主题或已有成稿，平台按角色拆分任务，在独立工作区生成内容，执行质量门禁，再把通过检查的稿件交付到公众号草稿箱。

它面向需要持续生产的个人创作者、小型内容团队、MCN 和品牌内容部门。

## 产品能力

| 生产过程 | 平台如何解决 |
| --- | --- |
| 选题决策 | 结合账号垂类、历史任务和候选池生成题目，同时记录目标读者、信息增量和证据目标 |
| 资料研究 | 优先收集公开来源，区分事实、推断和缺口，避免模型凭记忆编造链接或数据 |
| 长文写作 | 支持精简和详细两种模式，先确认文章增量，再进入结构与正文生成 |
| 真人编辑 | 清理提纲提示、结论瀑布、同构小节、格言堆叠和空泛总结，保留数字、主体、条件和不确定性 |
| 原创视觉 | 生成 5 到 8 张绑定文章章节的视觉素材；上海福利模板使用 16 位像素插画并混入真实授权门店、账单和公共场景照片 |
| 质量门禁 | 检查标题、事实、结构、编辑体、原创性、合规和图片映射 |
| 草稿交付 | 调用微信公众号接口写入草稿箱，正式发布仍由运营者确认 |
| 运营复盘 | 记录阅读、在看、分享和新增关注，为后续选题与写法提供反馈 |
| 垂类模板 | 内置宠物、教育、医疗健康、消费品牌、科技与 AI、本地生活和上海生活福利模板；上海福利默认使用 500—1000 字超短图文模式 |

### 六个专业 Agent

| Agent | 职责 |
| --- | --- |
| `writer` | 按任务合同完成精简或详细文章 |
| `researcher` | 收集公开资料，提炼事实与内容规律 |
| `reviewer` | 执行事实、合规、结构和原创性终检 |
| `operator` | 分析指定公众号的公开内容结构 |
| `style_coach` | 从高质量文章提炼可迁移的编辑方法 |
| `illustrator` | 生成正文插画和主题封面 |

每个 Agent 使用隔离工作区。生产环境统一使用 `deepseek-flash`，全部角色使用 `medium` 推理等级。

## 生产流程

```mermaid
flowchart LR
    A[主题 / 已有成稿] --> B[选题决策]
    B --> C[资料研究]
    C --> D[写作与编辑]
    D --> E[插画与封面]
    E --> F[质量门禁]
    F -->|通过| G[公众号草稿箱]
    F -->|未通过| D
```

每个任务都有独立目录和阶段性产物：

```text
job.json              任务合同与状态
user-brief.md         读者、目标、信息增量
research.md           资料卡与来源
article.md            正文
style-audit.json      编辑体检查
image-map.json        图片与章节映射
cover/                封面与候选
article.html          公众号排版
draft-result.json     草稿箱交付回执
```

## 质量体系

平台将“看起来能发”拆成可检查的质量项：

| 门禁 | 主要检查 |
| --- | --- |
| 标题 | 具体对象、变化或代价、承诺能否在正文兑现、模板化表达 |
| 事实 | 数字、日期、机构、主体、范围和引用来源 |
| 编辑体 | 开篇是否进入事实、段落节奏、小节同构、加粗密度和结尾方式 |
| 原创性 | 标题高仿、整段照搬和过量片段复用 |
| 合规 | 广告法、医疗、金融、虚假承诺和高危表述 |
| 视觉 | 图片数量、章节映射、主题相关性和跨文章重复 |
| 交付 | 终检状态、推送回执、额度结算和失败恢复 |

质量报告会随任务保留。失败、取消或中断不会扣文章额度，重试同一个任务也不会重复扣费。

## 界面

| 任务生产流程 | 任务与质量结果 |
| :---: | :---: |
| [![任务生产流程](docs/screenshots/workflow.png)](docs/screenshots/workflow.png) | [![任务与质量结果](docs/screenshots/quality.png)](docs/screenshots/quality.png) |
| 查看从选题到草稿箱的阶段、耗时、状态和传播素材。 | 快速扫描垂类、状态、质量分、正文长度和封面来源。 |

<p align="center">
  <a href="docs/screenshots/billing.png">
    <img src="docs/screenshots/billing.png" alt="文章额度与支付" width="82%">
  </a>
</p>

<p align="center">
  <sub>文章额度预占、结算和释放与支付宝支付回执保持同一套服务端事务。</sub>
</p>

## 系统架构

```mermaid
flowchart TB
    U[浏览器] --> N[Nginx / Cloudflare]
    N --> C[内容控制台]

    subgraph Control[控制面]
        C --> A[认证与多租户]
        C --> J[任务与队列]
        C --> S[排程与恢复]
        C --> B[额度与支付]
        C --> W[公众号接口]
    end

    subgraph Execution[执行面]
        J --> X[Codex 角色调度]
        X --> R[Research]
        X --> T[Writing]
        X --> Q[Review]
        X --> I[Illustration]
    end

    R --> F[任务文件工作区]
    T --> F
    Q --> F
    I --> F
    F --> W
    C --> DB[(SQLite)]
```

控制台负责权限、任务状态、计费、排程和外部接口。Agent 在隔离工作区内生成内容。任务产物以文件工作区为事实源，SQLite 保存查询索引、订单、额度和审计事务。

设计目标是任务可观察、失败可恢复、外部写操作可幂等。公众号推送和支付通知都不依赖浏览器返回结果。

## 技术栈

<table>
  <tr>
    <td><strong>控制面</strong></td>
    <td>Python HTTP 服务、SQLite、多租户认证、队列、自动排程</td>
  </tr>
  <tr>
    <td><strong>Agent</strong></td>
    <td>Codex CLI、六个隔离角色、DeepSeek <code>deepseek-flash</code></td>
  </tr>
  <tr>
    <td><strong>内容处理</strong></td>
    <td>Markdown、HTML、Pillow、图片哈希与感知去重</td>
  </tr>
  <tr>
    <td><strong>外部服务</strong></td>
    <td>微信公众号 API、支付宝 Vibe Pay、图库与公开资料检索</td>
  </tr>
  <tr>
    <td><strong>部署</strong></td>
    <td>systemd、Nginx、Cloudflare Tunnel、HTTPS</td>
  </tr>
</table>

## 本地运行

当前版本优先面向单机或云服务器部署，部分路径默认位于 `/root`。本地开发前需要检查并调整运行路径。

```bash
git clone git@github.com:LeLe-Dong/aipubflow.git
cd aipubflow/console

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python app.py
```

默认地址：

```text
http://127.0.0.1:8899
```

### 生产配置

部署前需要配置：

- 平台登录密钥和用户初始化数据；
- Codex CLI、DeepSeek 凭据与角色 Profile；
- 微信公众号 AppID、AppSecret 和接口白名单；
- 图片图库或本地插画依赖；
- 支付宝 Vibe Pay 应用、RSA2 密钥及公网回调；
- HTTPS 域名、Nginx 或 Cloudflare Tunnel。

配置示例文件：

```text
console/agent-backends.env.example
console/vibepay.env.example
```

所有密钥、Token、数据库和运行产物都只保存在服务器端，不进入版本库。

## 安全边界

- 公众号接口只写入草稿箱，不自动群发。
- 支付状态只认可支付宝服务端验签、金额核对和主动查询。
- 同一支付通知幂等入账，重复回调不会重复增加额度。
- 公众号、任务、草稿、图片历史和学习档案按账号权限隔离。
- 外部写操作记录幂等键和回执，未知状态先查询再决定是否重试。
- 前端不展示模型、供应商、密钥和基础设施配置。

## 仓库结构

```text
.
├── console/                内容控制台、任务流水线、Agent、计费和质检
│   ├── codex-agents/       六个角色的隔离工作区说明
│   ├── codex-profiles/     固定模型与推理等级
│   ├── public-assets/      产品帮助页截图
│   ├── skills/             写作、编辑和插画 Skills
│   └── test_*.py           业务模块回归测试
├── web/                    对外产品页面
├── docs/screenshots/       当前生产版本 UI 截图
├── ARCHITECTURE.md         系统原理、模块与数据流
├── PRODUCT.md              产品定位、用户和能力边界
├── DESIGN.md               界面与设计规范
└── LICENSE                 PolyForm Strict 1.0.0
```

## 文档

- [系统架构](ARCHITECTURE.md)
- [产品说明](PRODUCT.md)
- [设计规范](DESIGN.md)
- [Agent 后端说明](console/AGENT_BACKENDS.md)
- [计费与支付](console/BILLING.md)
- [配图体系](console/IMAGES.md)
- [资料检索](console/RESEARCH.md)

## 许可证与商业使用

本项目采用 [PolyForm Strict License 1.0.0](LICENSE) 进行源码可见发布，不是 OSI 认可的开源许可证。

- 允许个人研究、实验、测试和个人学习等非商业用途。
- 不授予商业使用、分发、修改或基于本项目制作新作品的权利。
- 商业使用、白标、私有部署、二次开发和合作授权必须取得版权持有人的书面许可。
- 第三方组件继续适用各自许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

---

<p align="center">
  <strong>从一个真实选题开始，查看完整内容生产线。</strong><br><br>
  <a href="https://aipubflow.asia/">进入 Content Studio</a>
</p>

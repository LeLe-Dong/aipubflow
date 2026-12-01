# 内容工作室 / Content Studio

面向公众号内容团队的 AI 内容生产线。它把选题、资料检索、写作、编辑、原创插画、质量检查和公众号草稿箱交付组织成一条可观察、可恢复、可审计的流水线。

[在线体验](https://aipubflow.asia/) · [系统架构](ARCHITECTURE.md) · [产品说明](PRODUCT.md) · [设计规范](DESIGN.md)

<p align="center">
  <a href="https://aipubflow.asia/">
    <img src="docs/screenshots/dashboard.png" alt="内容工作室工作台" width="100%">
  </a>
</p>

> UI 截图来自当前生产版本；页面中的任务和账号使用演示数据。

## 核心能力

- **完整内容流水线**：选题 → 研究 → 写作 → 去 AI 味 → 配图 → 封面 → 终检 → 公众号草稿箱。
- **多 Agent 协作**：writer、researcher、reviewer、operator、style_coach、illustrator 分工执行，统一使用 `deepseek-flash`。
- **账号级写作学习**：从公开高质量文章中提炼可迁移的编辑方法，执行质量对比和退化回滚，不复制原文。
- **原创图文**：为正文生成 5—8 张与章节绑定的插画，并生成主题相关封面；跨文章执行图片哈希去重。
- **质量门禁**：检查标题、事实、结构、原创性、合规、编辑体、配图数量与图片章节映射。
- **公众号交付**：调用微信公众号接口将终检通过的稿件写入草稿箱，不自动群发。
- **多用户与多公众号**：账号、任务、草稿、图片历史和学习档案按权限隔离。
- **额度与支付**：文章额度预占、结算和释放具备幂等处理，支持支付宝 Vibe Pay 真实订单。

## 产品界面

### 任务生产流程

每个任务都能看到当前阶段、已用时间、质量结果和交付状态。

![任务生产流程](docs/screenshots/workflow.png)

### 任务与质量结果

任务列表集中展示垂类、状态、质量分、正文长度、封面来源和更新时间。

![任务与质量结果](docs/screenshots/quality.png)

### 文章额度与支付

新用户默认获得 5 篇文章额度。成功交付后结算，失败、取消或中断自动释放。

![文章额度与支付](docs/screenshots/billing.png)

## 架构

```mermaid
flowchart LR
    U[浏览器] --> N[Nginx / Cloudflare]
    N --> C[Python 内容控制台]

    C --> A[认证与多租户]
    C --> J[任务、队列与排程]
    C --> B[额度与支付]
    C --> W[微信公众号 API]

    J --> X[Codex Agent 执行层]
    X --> R[研究]
    X --> T[写作与编辑]
    X --> Q[审核与质量门禁]
    X --> I[插画与封面]

    R --> F[任务文件工作区]
    T --> F
    Q --> F
    I --> F
    F --> D[公众号草稿箱]
```

控制台负责登录、权限、任务状态、计费、排程和外部接口；Agent 在独立角色工作区内执行内容生产。任务产物以文件工作区为事实源，SQLite 用于查询索引和业务事务。

## 技术栈

- Python 标准库 HTTP 服务与控制台
- SQLite 业务数据与任务索引
- Codex CLI 多角色 Agent
- DeepSeek `deepseek-flash`
- Pillow 图片处理
- 微信公众平台草稿箱 API
- 支付宝 Vibe Pay
- Nginx、Cloudflare Tunnel 和 systemd

## 本地运行

当前版本优先面向单机或云服务器部署，部分路径默认位于 `/root`。本地开发前需要根据环境调整配置。

```bash
cd console
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

默认监听：

```text
http://127.0.0.1:8899
```

生产部署前还需要配置：

- 平台登录密钥和用户初始化数据；
- 微信公众号 AppID、AppSecret 与接口白名单；
- Codex CLI、DeepSeek 凭据和各角色 Profile；
- 图片图库或本地插画依赖；
- 支付宝 Vibe Pay 应用、RSA2 密钥和公网回调；
- HTTPS 域名、Nginx 或 Cloudflare Tunnel。

所有密钥、Token、数据库和运行产物都应在服务器端配置，不要提交到 Git。

## 目录

```text
console/            内容控制台、任务流水线、计费、Agent 调度与质量检查
web/                对外产品页面和静态素材
docs/screenshots/   当前生产版本 UI 截图
ARCHITECTURE.md     系统原理与模块说明
PRODUCT.md          产品定位、用户和能力边界
DESIGN.md           界面与设计规范
```

## 安全说明

- 前端不展示模型、供应商和基础设施配置。
- 公众号凭据、支付私钥、会话密钥和 API Key 不进入版本库。
- 微信接口只推送草稿箱，正式发布由运营者确认。
- 支付到账只认可支付宝服务端验签和交易查询结果。

## 许可证与商业使用

本项目采用 [PolyForm Strict License 1.0.0](LICENSE) 进行源码可见发布，不是 OSI 认可的开源许可证。

- 允许个人研究、实验、测试和个人学习等非商业用途。
- 不授予商业使用、分发、修改或基于本项目制作新作品的权利。
- 商业使用、白标、私有部署、二次开发和合作授权必须取得版权持有人的书面许可。
- 第三方组件仍适用各自许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

项目仍在持续开发，公开仓库用于产品展示、架构审阅和 Payathon 作品说明。

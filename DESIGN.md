---
name: 内容工作室
description: Forest Canopy 风格的公众号内容生产工作台
colors:
  forest: "#2d4a2b"
  sage: "#7d8471"
  olive: "#a4ac86"
  ivory: "#faf9f6"
  ground: "#f3f3ec"
  surface: "#fffefa"
  ink: "#1f2c1e"
  ink-soft: "#394637"
  muted: "#616c5d"
  line: "#dfe3d7"
  success: "#3f6f45"
  warning: "#b56d22"
  danger: "#b64343"
typography:
  display:
    fontFamily: "Georgia, Songti SC, STSong, Noto Serif CJK SC, serif"
    fontSize: "clamp(38px, 4.2vw, 60px)"
    fontWeight: 700
    lineHeight: 1.06
    letterSpacing: "-0.035em"
  headline:
    fontFamily: "Georgia, Songti SC, STSong, Noto Serif CJK SC, serif"
    fontSize: "22px"
    fontWeight: 700
    lineHeight: 1.3
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, PingFang SC, Microsoft YaHei, sans-serif"
    fontSize: "13.5px"
    fontWeight: 400
    lineHeight: 1.65
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, PingFang SC, Microsoft YaHei, sans-serif"
    fontSize: "11px"
    fontWeight: 600
    lineHeight: 1.5
rounded:
  sm: "8px"
  md: "12px"
  lg: "14px"
spacing:
  xs: "6px"
  sm: "10px"
  md: "16px"
  lg: "24px"
components:
  button-primary:
    backgroundColor: "{colors.forest}"
    textColor: "{colors.ivory}"
    rounded: "{rounded.sm}"
    padding: "0 13px"
    height: "34px"
  button-secondary:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "0 13px"
    height: "34px"
  card:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "16px 18px"
---

# Design System: 内容工作室

## Overview

**Creative North Star: "The Working Grove"**

内容工作室是一套面向持续生产的操作界面。Forest Canopy 在这里不是装饰性的自然主题，而是把稳定、生长和可审阅性映射到工作流：象牙色纸张承载内容，深林绿承担主动作与当前状态，鼠尾草和橄榄色负责层级与辅助信息。密度保持接近专业后台，但标题和引导页使用衬线字体增加编辑感。

**Key Characteristics:**

- 清晰的任务状态优先于品牌表演。
- 象牙纸面、深林绿和低饱和绿色共同构成工作环境。
- 页面标题和引导叙事使用衬线，表格、导航和表单使用无衬线。
- 引导页使用产品界面示意与文字成对说明，不用纯文案清单。

## Colors

森林色板以四种官方颜色为根：深林绿、鼠尾草、橄榄和象牙。

### Primary

- **Deep Forest**：主按钮、品牌标记、当前导航和关键结论。
- **Working Ivory**：页面底色与内容纸面，保证长时间阅读不刺眼。

### Secondary

- **Sage**：次级边框、说明和进度背景，不承担最终决策。
- **Olive**：柔和的状态背景与图形填充。

### Neutral

- **Ink Green**：正文和标题。
- **Quiet Moss**：辅助文字、占位符和时间信息。
- **Canopy Line**：边框、分隔线与输入框轮廓。

**The Working Color Rule.** 绿色表示产品动作与完成状态，不用来制造无意义的装饰渐变。

## Typography

**Display Font:** Georgia / Songti / Noto Serif CJK  
**Body Font:** 系统中文无衬线

**Character:** 标题带有编辑出版物的克制感，工作数据与操作控件保持熟悉、紧凑和易扫读。

### Hierarchy

- **Display**（700，响应式 38–60px，1.06）：引导页主标题。
- **Headline**（700，22px，1.3）：页面与图文步骤标题。
- **Title**（600，14px）：卡片标题、任务标题。
- **Body**（400，13.5px，1.65）：任务、说明和表单内容。
- **Label**（600，11px）：导航分组、状态和辅助标签。

**The Two-Voice Rule.** 衬线只用于需要阅读和理解的标题，操作控件不追随标题字体。

## Layout

桌面端使用固定侧栏加全宽工作区；主内容按 12–22px 间距组织，任务表和大面积状态区域优先占据宽度。引导页使用不对称三列图文流程，中间步骤略微下沉以形成阅读节奏。小于 780px 时侧栏变为抽屉，引导步骤改为单列，主操作保持在首屏。

## Elevation & Depth

默认使用边框和色调分层，不用装饰性发光。只有抽屉、弹窗和提示层使用带偏移的柔和阴影。任务状态圆点可以动，但只在它代表真实运行状态时。

### Shadow Vocabulary

- **Popup**（`0 18px 44px rgba(29,42,28,.18)`）：弹出层和移动导航。
- **Card**（`0 1px 2px rgba(29,42,28,.05)`）：低层级纸面。

## Shapes

卡片和容器使用 12px 圆角，输入框与按钮使用 8px。边框细而完整，不使用单侧色条。引导视觉区使用 14px 圆角产品窗口，内部以界面组件和几何封面构成图示。

## Components

### Buttons

- **Shape:** 8px rounded rectangle.
- **Primary:** 深林绿背景、象牙文字，用于新建任务和继续主流程。
- **Secondary:** 纸面背景、深林绿文字，用于返回、查看工作台和辅助操作。
- **Focus:** 3px 半透明绿色外环。

### Cards

- **Corner Style:** 12px.
- **Background:** 纸面或次级纸面。
- **Border:** 完整 1px Canopy Line。
- **Internal Padding:** 16–18px.

### Inputs

- **Style:** 纸面背景、完整边框、8px 圆角。
- **Focus:** 深林绿边框和柔和外环。
- **Error:** 低饱和红色底与深红文字。

### Navigation

桌面侧栏固定，当前项使用浅绿色背景和深林绿文字。移动端收纳为抽屉，顶部保留新建任务与额度状态。

### Guide Steps

每一步由一个产品界面示意图和一段说明组成。图示分别是任务输入、自动生产状态和公众号草稿结果，让新用户不读长文也能理解产品如何工作。

## Do's and Don'ts

### Do:

- **Do** 用深林绿强调主动作、当前状态和已完成结果。
- **Do** 让引导页同时展示操作入口与实际产品界面。
- **Do** 保持任务、队列、额度和草稿状态的扫描效率。

### Don't:

- **Don't** 在前端展示模型或供应商名称。
- **Don't** 用装饰渐变、发光阴影或单侧色条替代信息层级。
- **Don't** 把草稿箱状态描述成已发布或已群发。

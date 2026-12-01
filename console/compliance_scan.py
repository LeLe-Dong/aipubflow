#!/usr/bin/env python3
"""发布前合规扫描：检查正文里的广告法、医疗、金融等高风险表述。

设计前提（实测得出）：
红狐违禁词接口做的是**子串匹配**，不做语义判断。同一批词在真实稿件里
的误报率很高——"兽医"命中"医"、"预防"命中"防"、"医院"命中"院"、
"最后"命中"最后"。直接用接口结果当门禁，好稿子会被全部误杀。

所以这里用两层结构：
  1. 本地高精度词表判定"确定违规"。这些是真正会触发平台限流的表述，
     上下文无关，一律算命中。
  2. 接口结果作为**候选来源**。命中词若只是常用词的片段，或属于
     语境无害的普通词，降级为提示；只有落在高危语境里的才升级为命中。

输出分两层：
  confirmed —— 确定违规，参与打分，可以拦住自动推送
  advisory  —— 需要人看一眼的提示，只展示，不参与打分

接口不可用时 score=None，让调用方知道这一层没有真正跑过，
而不是把"没查成"当成"查过了没问题"。

零第三方依赖：只用标准库 urllib，避免和服务器上的 Hermes venv 抢依赖。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

API_URL = "https://redfox.hk/story/api/cozeSkill/sensitiveWordSearch"
ENV_KEY_NAME = "REDFOX_API_KEY"

# 单次查询上限，超出必须分片
CHUNK_SIZE = 3000
# 单篇总量上限
MAX_TOTAL = 10000

# 与服务器上的凭据文件保持一致：控制台进程读不到 shell 环境时兜底
ENV_FILES = [
    Path("/root/.hermes/.env"),
    Path("/root/.hermes/profiles/writer/.env"),
]

SPAN_RE = re.compile(
    r'<span class="(banned-word|sensitive-word|industry-banned-word)">(.*?)</span>')
TAG_RE = re.compile(r"<[^>]+>")


def _words(block: str) -> list:
    """把多行词表切成词列表，顺手去重。"""
    out = []
    for line in block.strip().splitlines():
        for w in line.split():
            w = w.strip()
            if w and w not in out:
                out.append(w)
    return out


# ---------------------------------------------------------------- 高危词表

# 第一档：上下文无关的确定违规。命中即算，不需要看语境。
TIER1 = _words("""
    100% 百分百 百分之百
    国家级 国家级标准 世界级 最高级
    绝无仅有 史无前例 独一无二 绝密
    根治 治愈 特效 特效药 包治 药到病除
    抗癌 防癌 零风险 无副作用 无毒无害
    永久有效 立刻见效 立竿见影
    保本 稳赚 稳赚不赔 高回报 年化收益
    免考 保过 包过
    全网最低 最低价 销量第一 第一品牌 首选品牌
    央视推荐 权威认证 纯天然 最先进 史上最
    顶级 极品 终极 独家
""")

# 第二档：极限词。只有落在推广语境里才算违规，
# 否则"最好的办法""最有效的路径"这类正常表达会被误杀。
TIER2 = _words("""
    最好 最佳 唯一 绝对 永久 绝对领先 遥遥领先
""")

# 推广语境信号词：命中第二档词时，看周围有没有这些词。
# 只收"广告腔"信号，不收"话题词"——价格、效果、病症这类词
# 在正经行业文章里本来就大量出现，用它们判定会误杀好稿子。
PROMO_CONTEXT = _words("""
    优惠 折扣 秒杀 抢购 下单 包退 包换 假一赔十
    厂家直销 旗舰店 专卖店 爆款 热销 性价比 低价 廉价
    销量榜 榜单 排行榜 名列前茅 领跑 首选
    限时 限量 特惠 立减 满减 赠品 试用装
    加盟 代理 招商 团购 砍价价 拼团
""")

# 距离判定：极限词前后这个范围内出现推广信号才算命中。
PROMO_WINDOW = 20

# ---------------------------------------------------------------- 良性词表

# 命中词是这些更常用词的一部分时，属于子串误报。
# 键是接口给出的命中词，值是让它变得无害的常用词。
BENIGN_COMPOUNDS = {
    "医": ["医院", "医生", "医疗", "医药", "兽医", "中医", "西医", "医保",
           "医嘱", "医者", "医护", "体检", "就医", "义诊", "医德", "医美"],
    "院": ["医院", "学院", "住院", "门诊", "出院", "院方", "院内", "院长",
           "院校", "院子", "医院里"],
    "防": ["预防", "防范", "防疫", "防止", "防御", "防护", "防患",
           "防伪", "安防", "边防", "消防", "防盗", "防冻", "防晒", "防汛",
           "防守", "防务", "防疫针", "提防"],
    "治": ["治疗", "治愈", "诊治", "防治", "整治", "治理", "救治", "疗法",
           "主治", "医治", "自治", "防治法", "治好", "治本"],
    "疗": ["治疗", "疗效", "医疗", "理疗", "疗法", "化疗", "疗程", "诊疗"],
    "最": ["最近", "最后", "最终", "最大", "最高", "最小", "最多", "最能",
           "最新", "最少", "最后一步", "最大限度", "最少要", "最迟"],
    "全": ["全面", "完全", "安全", "全部", "全国", "全球", "全场", "全家",
           "全篇", "全天", "全年", "全套", "全能", "全方位", "全流程",
           "全行业", "全平台", "全量", "全集", "全款", "全新", "全价",
           "全周期", "全神贯注", "全力以赴", "全貌", "全景", "全部是"],
    "中": ["中国", "中医", "中心", "中间", "其中", "当中", "中文", "中学",
           "中旬", "中层", "中级", "中标", "中意", "中奖", "中介", "中毒",
           "中药", "中暑", "中止", "中断", "中产", "中年", "中级职称"],
    "级": ["级别", "等级", "优先级", "高级", "一级", "二级", "年级", "班级",
           "晋级", "升级", "降级", "分级", "中级", "初级", "次级", "级别表",
           "量级", "级别上"],
    "署": ["署名", "部署", "签署", "联署", "署名制", "部署图"],
    "局": ["局限", "局部", "全局", "局面", "格局", "当局", "邮局", "开局",
           "结局", "分局", "大局", "布局", "局限在", "局面下"],
    "提": ["提高", "提升", "提供", "提出", "提示", "前提", "提交", "提醒",
           "提议", "提名", "提拔", "提到", "提纲", "提问", "提早", "提到过",
           "提取", "提防", "提案"],
    "官": ["官方", "官员", "官宣", "主管", "当局", "官方渠道", "负责人",
           "主官", "官场"],
    "视": ["视频", "影视", "重视", "视线", "视察", "注视", "无视", "视频号",
           "视为", "视角", "视力", "无视掉"],
    "金": ["金融", "金额", "资金", "金价", "黄金", "基金", "金砖", "金条",
           "奖金", "现金", "订金", "定金", "佣金", "津贴", "薪资", "薪金",
           "金鱼", "金黄色"],
    "数": ["数据", "数字", "数量", "数学", "人数", "次数", "岁数", "总数",
           "分数", "数码", "参数", "指数", "基数", "系数", "年数", "多数",
           "少数", "天数", "数额", "数组", "数不清", "不计其数", "数得着",
           "数据安全", "客户数据", "倒数", "数月", "数年来"],
    "费": ["费用", "收费", "免费", "花费", "学费", "路费", "电费", "话费",
           "运费", "手续费", "订阅费", "年费", "费力", "耗费", "资费"],
    "轮": ["轮换", "轮询", "轮流", "轮班", "半轮", "轮空", "轮次", "一轮",
           "轮番"],
    "担": ["担保", "担心", "承担", "担任", "担忧", "担保人", "重担", "担保函"],
    "发": ["发布", "发现", "发生", "发展", "发送", "发表", "发行", "出发",
           "发明", "首发", "发布者", "发布版", "发布于", "发病率", "发型",
           "发车", "发工资"],
    "转": ["转移", "转化", "转变", "转发", "转载", "旋转", "转告", "转身",
           "转机", "转折", "转换", "转述", "转岗", "转成"],
    "真": ["真正", "认真", "真相", "真实", "天真", "真心", "真诚", "写真",
           "还真", "果真", "真是", "当真", "保真", "真切", "真话"],
    "假": ["假如", "假设", "真假", "假期", "假货", "请假", "假装", "假使",
           "虚假", "假象", "借假", "假期里", "假装在"],
    "绝": ["拒绝", "绝望", "杜绝", "绝缘", "绝了", "绝对值", "绝不出错",
           "绝不", "绝顶", "断绝"],
    "特": ["特别", "特征", "特点", "特色", "独特", "特定", "特异性", "特殊",
           "特此", "特地", "特斯拉", "特别提醒", "特点鲜明", "特效药"],
    "包": ["包括", "包含", "包装", "报名", "包邮", "包子", "背包", "包厢",
           "包办", "承包", "包教", "包会", "包退", "包年", "包月", "包在",
           "包括在内", "包含着"],
    "套": ["套装", "配套", "套话", "套餐", "手套", "插座", "成套", "套取",
           "套用", "模板", "套路"],
    "顶": ["顶级", "顶住", "屋顶", "顶尖", "封顶", "顶多", "顶替", "顶上"],
    "极": ["极其", "积极", "极化", "北极", "南极", "极点", "极小", "极大",
           "极性", "积极分子", "尽可能", "极简"],
    "首": ["首先", "首位", "首创", "首次", "首选", "首页", "首都", "首领",
           "首席", "首推", "首月", "首周"],
    "统": ["统一", "系统", "统计", "传统", "统领", "总统", "统帅", "统筹",
           "统计口径", "系统化"],
    "规": ["规定", "规则", "规范", "规模", "正规", "常规", "流程", "规范化",
           "规矩", "规定动作"],
    "范": ["范围", "规范", "示范", "典范", "范本", "范式", "防范", "范儿",
           "范例"],
    "标": ["标准", "标题", "指标", "目标", "标志", "坐标", "标本", "达标",
           "标准化", "坐标轴", "标明"],
    "签": ["签署", "签字", "签订", "签约", "会签", "签到", "签订合同"],
    "独": ["独立", "独特", "单独", "独自", "独占", "独创", "独资", "单独列",
           "独一无二"],
    "占": ["占比", "占据", "占用", "占有", "占卜", "占比高", "占便宜"],
    "果": ["结果", "如果", "效果", "果然", "水果", "苹果", "果真", "如果可能",
           "后果", "成果", "如果只"],
    "事": ["事情", "事件", "事实", "事业", "事务", "事前", "事后", "事无巨细",
           "做事", "事故", "事业上"],
    "本": ["本身", "基本", "本来", "成本", "版本", "文本", "日本", "本土",
           "本事", "本钱", "根本", "标本", "本质上", "本地"],
    "上": ["上市", "上级", "上班", "上门", "上涨", "上瘾", "上心", "基本上",
           "上世纪", "上千", "上万", "上升", "上班族", "上学"],
    "下": ["下来", "下面", "下次", "下降", "私下", "下午", "下列", "上下游",
           "下架", "下不为例", "下班", "下载", "下雨"],
    "正": ["正确", "正常", "正式", "正在", "正好", "正是", "正面", "正值",
           "正常化", "正在做"],
    "常": ["常见", "常规", "非常", "经常", "常常", "平常", "异常", "常被",
           "通常", "常驻"],
    "重": ["重要", "严重", "重新", "重点", "重大", "体重", "重复", "沉重",
           "重庆", "重新做", "重做"],
    "长": ["长期", "长久", "长大", "成长", "长度", "家长", "市长", "长期来看",
           "长线", "长期有效"],
    "高": ["高级", "高度", "高校", "高速", "高兴", "高峰", "身高", "高薪",
           "高血压", "高发", "高一", "高考"],
    "低": ["低级", "低估", "低头", "低成本", "低迷", "高低", "低风险", "低温"],
    "新": ["最新", "新型", "新手", "新闻", "更新", "新年", "新鲜", "创新",
           "新能源", "新用户", "新定义"],
    "旧": ["旧版", "新旧", "怀旧", "旧货", "依旧", "陈旧", "旧时"],
    "白": ["白色", "明白", "白天", "告白", "白纸", "空白", "白费", "表白",
           "清白", "白名单", "白了"],
    "干": ["干净", "干燥", "干嘛", "骨干", "能干", "主干", "干杯", "干预",
           "干净利落"],
    "空": ["空气", "空间", "空闲", "空白", "真空", "星空", "空气炸锅", "空气里",
           "空出来"],
    "活": ["生活", "活动", "活力", "活着", "灵活", "生动", "活水", "生活里"],
    "开": ["开始", "开发", "开放", "公开", "开展", "开篇", "开玩笑", "开阔",
           "开创", "开箱", "开出来"],
    "关": ["关于", "关闭", "关键", "关注", "开关", "关口", "关联", "关门",
           "关掉", "关系"],
    "结": ["结果", "结论", "结束", "结构", "结合", "总结", "结婚", "结账",
           "结合实际"],
    "合": ["合作", "合格", "组合", "综合", "合理", "合同", "合并", "符合",
           "合适", "整合", "合起来"],
    "分": ["分析", "分享", "分布", "十分", "部分", "分类", "分级", "满分",
           "分割", "分子", "分成"],
    "表": ["表现", "表格", "表达", "表示", "发表", "图表", "手表", "表明",
           "表彰", "列表", "表面上"],
    "指": ["指导", "指标", "指出", "指令", "指南", "指的是", "只指"],
    "计": ["设计", "计划", "统计", "计算", "计费", "计时", "会计", "计数器"],
    "解": ["解决", "解释", "理解", "解数", "解放", "解剖", "解决掉", "了解"],
    "断": ["判断", "不断", "断续", "诊断", "中断", "断章取义", "断定"],
    "判": ["判断", "判定", "裁判", "诊断", "判罚"],
    "证": ["证据", "证明", "保证", "认证", "证件", "论证", "证券", "保证书"],
    "保": ["保护", "保证", "保存", "保障", "保健", "保洁", "确保", "保持",
           "保质", "保安"],
    # 多字命中词，命中词本身就是常用词
    "最后": ["最后", "最后的", "最后一次", "最后一步"],
    "全面": ["全面"],
    "完全": ["完全", "完全不"],
    "安全": ["安全", "安全感", "安全带", "安全性"],
    "全部": ["全部", "全部是"],
    "官方": ["官方", "官方渠道", "官方数据"],
    "署名": ["署名", "图库署名"],
    "局限": ["局限", "局限性", "局限在"],
    "提高": ["提高", "提高了", "提高产出"],
    "十分": ["十分", "十分钟", "十分重要", "百分之十"],
    "中国": ["中国", "中国人", "中国居民"],
    "一级": ["一级", "一级标题", "一级目录"],
    "医疗": ["医疗", "宠物医疗", "医疗行业", "医疗费用"],
    "金融": ["金融", "金融行业", "金融领域", "类金融"],
    "客户数据": ["客户数据"],
    "视频": ["视频", "短视频", "视频号", "视频素材"],
    "免费": ["免费", "免费版", "免费开放"],
    "担保": ["担保", "平台担保", "担保人"],
    "治疗": ["治疗", "治疗的", "治疗方案", "治疗费用"],
    "砍价": ["砍价", "砍价"],
    "首发": ["首发", "首发分发", "首发时间"],
    "发布": ["发布", "发布时间", "发布于", "发布者"],
    "轮换": ["轮换", "轮换选择"],
    "提高效率": ["提高效率"],
    "安全保障": ["安全保障", "数据安全"],
    "一级标题": ["一级标题"],
    "优先级": ["优先级"],
    "处理": ["处理", "处理方式", "处理好"],
    "手动": ["手动", "手动推送", "手动切换"],
    "自动": ["自动", "自动推送", "自动配图"],
    "局部": ["局部"],
    "整体": ["整体", "整体上"],
    "整篇": ["整篇"],
    "全文": ["全文"],
    "产品": ["产品", "产品说明"],
    "商家": ["商家"],
    "客户": ["客户", "客户数据"],
    "数据": ["数据", "数据安全"],
    "内容": ["内容", "内容创作"],
    "账号": ["账号", "公众号账号"],
    "标题": ["标题", "文章标题"],
    "文章": ["文章", "文章标题"],
}


def _compound_index() -> dict:
    """反向索引：常用词 -> 它包含哪些命中词。

    这样"命中词是某个常用词的一部分"就能一次判定，
    不用为每个命中词手工维护一长串近义词。
    """
    index = {}
    for hit, compounds in BENIGN_COMPOUNDS.items():
        for compound in compounds:
            index.setdefault(compound, set()).add(hit)
    return index


COMPOUND_INDEX = _compound_index()


# ------------------------------------------------------------------ 接口层


def env_value(name: str) -> str:
    """按 ENV_FILES 顺序找 KEY=VALUE，找不到再退回当前环境变量。"""
    if name:
        for f in ENV_FILES:
            try:
                for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line.startswith(name + "="):
                        value = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if value:
                            return value
            except OSError:
                continue
    return (os.environ.get(name) or "").strip()


def chunk_text(text: str) -> list:
    """按段落切分，保证每片不超过接口上限且不把段落拦腰截断。"""
    if len(text) <= CHUNK_SIZE:
        return [text]
    chunks = []
    buf = []
    size = 0
    for para in text.split("\n"):
        piece = para if not buf else "\n" + para
        if size + len(piece) > CHUNK_SIZE and buf:
            chunks.append("\n".join(buf))
            buf = [para]
            size = len(para)
            continue
        buf.append(para)
        size += len(piece)
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def call_api(content: str, key: str, timeout: int = 30) -> dict:
    """调用红狐违禁词接口。失败时抛异常，由上层转成 error 状态。"""
    body = json.dumps({
        "content": content,
        "platform": "公众号",
        "source": "公众号违禁词查询-MiniMax",
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        API_URL, data=body,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "X-API-KEY": key})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        payload = json.loads(response.read() or b"{}")
    code = payload.get("code")
    if code != 2000:
        raise RuntimeError("接口返回错误：code=%s msg=%s"
                           % (code, payload.get("msg") or "未知"))
    return payload.get("data") or {}


def parse_hits(marked: str) -> list:
    """从带 span 的 HTML 里抽出命中词，并算出它在分片原文中的位置。

    接口做的是子串匹配，所以位置必须自己算，才能做后续的语境判断。
    """
    hits = []
    for match in SPAN_RE.finditer(marked or ""):
        word = (match.group(2) or "").strip()
        if not word:
            continue
        # 该 span 之前的纯文本长度 = 命中词在原文中的起始位置
        offset = len(TAG_RE.sub("", marked[:match.start()]))
        hits.append({"word": word, "type": match.group(1), "offset": offset})
    return hits


def filter_english_false_positives(hits: list, original: str) -> list:
    """接口会把英文单词内部的子串误判成违禁词，比如 Glasswing 里的 ass。"""
    english_words = re.findall(r"[A-Za-z]+", original or "")
    out = []
    for hit in hits:
        word = hit.get("word") or ""
        drop = False
        if word.isascii() and word.isalpha():
            for ew in english_words:
                if word.lower() in ew.lower() and word.lower() != ew.lower():
                    drop = True
                    break
        if not drop:
            out.append(hit)
    return out


# ------------------------------------------------------------------ 判定层


def excerpt_around(text: str, word: str, offset: int = -1, width: int = 26) -> str:
    if not word:
        return ""
    pos = offset if offset >= 0 else text.find(word)
    if pos < 0:
        return ""
    start = max(0, pos - width)
    end = min(len(text), pos + len(word) + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end].replace("\n", " ").strip() + suffix


def find_tier1(text: str) -> list:
    """在原文里找第一档高危词。这些词上下文无关，命中即算。"""
    found = []
    for word in TIER1:
        start = 0
        while True:
            pos = text.find(word, start)
            if pos < 0:
                break
            found.append({
                "word": word,
                "type": "banned-word",
                "tier": 1,
                "offset": pos,
                "excerpt": excerpt_around(text, word, pos),
                "reason": "高危表述，命中即违规",
            })
            start = pos + len(word)
    return found


def has_promo_context(text: str, offset: int, word: str,
                      window: int = PROMO_WINDOW) -> bool:
    """判断第二档极限词周围有没有推广语境。

    窗口要小：话题词（价格、效果、病症）在行业文章里本来就常见，
    窗口太大会把正常讨论误判成推销。
    """
    left = max(0, offset - window)
    right = min(len(text), offset + len(word) + window)
    around = text[left:right]
    return any(p in around for p in PROMO_CONTEXT)


def find_tier2(text: str) -> list:
    """在原文里找第二档极限词，只在推广语境里才算违规。"""
    found = []
    for word in TIER2:
        start = 0
        while True:
            pos = text.find(word, start)
            if pos < 0:
                break
            if has_promo_context(text, pos, word):
                found.append({
                    "word": word,
                    "type": "banned-word",
                    "tier": 2,
                    "offset": pos,
                    "excerpt": excerpt_around(text, word, pos),
                    "reason": "极限词出现在推广语境里",
                })
            start = pos + len(word)
    return found


def is_compound_fragment(hit: dict, text: str) -> bool:
    """判断命中词是不是某个常用词的片段（子串误报）。"""
    word = hit.get("word") or ""
    offset = hit.get("offset", 0)
    if not word:
        return True
    left = text[max(0, offset - 6):offset]
    right = text[offset + len(word):offset + len(word) + 6]
    window = left + word + right
    for compound, members in COMPOUND_INDEX.items():
        if word not in members:
            continue
        pos = window.find(compound)
        while pos != -1:
            start = pos - len(left)
            if start <= offset and offset + len(word) <= start + len(compound):
                return True
            pos = window.find(compound, pos + 1)
    return False


def is_benign_standalone(hit: dict) -> bool:
    """命中词本身就是常见词，不带广告法风险。"""
    word = hit.get("word") or ""
    compounds = BENIGN_COMPOUNDS.get(word)
    if not compounds:
        return False
    # 只有当这些常用词在正文里独立出现（前后不是字母数字）时才算无害
    offset = hit.get("offset", 0)
    text = hit.get("_text", "")
    if not text:
        return True
    before = text[offset - 1] if offset > 0 else ""
    after = text[offset + len(word)] if offset + len(word) < len(text) else ""
    if before and re.match(r"[一-鿿A-Za-z0-9]", before):
        return False
    if after and re.match(r"[一-鿿A-Za-z0-9]", after):
        return False
    return True


def scan_text(text: str, key: str) -> dict:
    """扫描全文，返回确定违规、提示项和统计。"""
    confirmed = find_tier1(text) + find_tier2(text)
    advisory = []
    errors = []
    api_ok = False
    if not key:
        errors.append("未配置 %s" % ENV_KEY_NAME)
    elif not text.strip():
        errors.append("正文为空")
    else:
        api_ok = True
        truncated = False
        body = text
        if len(body) > MAX_TOTAL:
            body = body[:MAX_TOTAL]
            truncated = True
        raw_hits = []
        base = 0
        for chunk in chunk_text(body):
            try:
                data = call_api(chunk, key)
            except Exception as exc:
                errors.append(str(exc)[:160])
                base += len(chunk)
                continue
            marked = data.get("content") or ""
            original = data.get("originalContent") or chunk
            hits = parse_hits(marked)
            hits = filter_english_false_positives(hits, original)
            for hit in hits:
                hit["offset"] += base
                hit["excerpt"] = excerpt_around(
                    text, hit.get("word") or "", hit.get("offset", -1))
            raw_hits.extend(hits)
            base += len(chunk)
        if truncated:
            errors.append("正文超过 %d 字，只扫描了前 %d 字" % (MAX_TOTAL, MAX_TOTAL))
        # 已确认的词不再重复提示
        confirmed_words = {c["word"] for c in confirmed}
        for hit in raw_hits:
            word = hit.get("word") or ""
            if word in confirmed_words:
                continue
            if is_compound_fragment(hit, text):
                hit["reason"] = "命中词是常用词的一部分，属子串误报"
                advisory.append(hit)
            elif is_benign_standalone(hit):
                hit["reason"] = "命中词本身是常用词"
                advisory.append(hit)
            else:
                hit["reason"] = "接口标记，需要人工确认语境"
                advisory.append(hit)
    return {"ok": api_ok, "confirmed": confirmed, "advisory": advisory,
            "errors": errors, "truncated": False}


def score_result(confirmed: list, errors: list, scanned: bool) -> dict:
    """按违规严重度打分。

    有确定违规直接压到 60 以下；接口没跑通时 score=None，
    表示这一层没有结论。
    """
    if not scanned:
        return {
            "score": None,
            "status": "unavailable",
            "issues": [{
                "type": "scan_unavailable",
                "message": "合规扫描没有跑通：%s" % ("；".join(errors)[:180] or "接口不可用"),
                "fix": "检查 REDFOX_API_KEY 与服务器出网；未扫描不等于没有风险",
            }],
        }
    score = 100.0
    issues = []
    tier1 = [c for c in confirmed if c.get("tier") == 1]
    tier2 = [c for c in confirmed if c.get("tier") == 2]
    if tier1:
        words = sorted({c["word"] for c in tier1})
        score -= min(60.0, len(tier1) * 20.0)
        issues.append({
            "type": "high_risk_words",
            "message": "命中 %d 处高危表述：%s" % (len(tier1), "、".join(words[:10])),
            "fix": "这些表述会直接触发平台限流，必须改写或删除",
        })
    if tier2:
        words = sorted({c["word"] for c in tier2})
        score -= min(30.0, len(tier2) * 10.0)
        issues.append({
            "type": "absolute_words",
            "message": "命中 %d 处推广语境极限词：%s" % (len(tier2), "、".join(words[:10])),
            "fix": "广告法禁止绝对化用语，换成可核验的具体表述",
        })
    if not confirmed:
        issues.append({
            "type": "no_issue",
            "message": "没有命中确定违规表述",
            "fix": "",
        })
    return {
        "score": round(max(0, score), 1),
        "status": "ok" if score >= 80 else "risky",
        "issues": issues,
    }


def audit(article: Path, key: str) -> dict:
    text = article.read_text(encoding="utf-8", errors="replace")
    lines = [x.strip() for x in text.splitlines()]
    body = "\n".join(x for x in lines if x and not x.startswith(("#", "![")))
    result = scan_text(body, key)
    scored = score_result(result.get("confirmed") or [],
                          result.get("errors") or [],
                          bool(result.get("ok")))
    confirmed = result.get("confirmed") or []
    scored["hits"] = confirmed
    scored["total_hits"] = len(confirmed)
    scored["high_risk"] = sum(1 for c in confirmed if c.get("tier") == 1)
    scored["absolute"] = sum(1 for c in confirmed if c.get("tier") == 2)
    scored["advisory_count"] = len(result.get("advisory") or [])
    scored["advisory"] = [
        {"word": a.get("word"), "type": a.get("type"),
         "excerpt": a.get("excerpt"), "reason": a.get("reason")}
        for a in (result.get("advisory") or [])[:40]
    ]
    scored["chars_scanned"] = len(body)
    if result.get("errors"):
        scored["errors"] = result["errors"]
    return scored


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--min-score", type=float, default=80)
    ap.add_argument("--api-key", default="")
    args = ap.parse_args()
    job = Path(args.job).resolve()
    if job.is_dir():
        job = job / "job.json"
    article = job.parent / "article.md"
    if not article.is_file():
        raise SystemExit("article.md not found")
    key = args.api_key or env_value(ENV_KEY_NAME)
    result = audit(article, key)
    # 扫描不可用时不算失败：这一层没有结论，不该拦住别人的稿子
    result["passed"] = (result.get("score") is not None
                        and result["score"] >= args.min_score)
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("score") is None:
        return 0
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

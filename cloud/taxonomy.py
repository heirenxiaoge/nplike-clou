"""标准分类词表 v2（以用户核对的 7 个站分类为准）。

为什么要这一层：
  7 个片源（wujin/zuidazy/yinghua/niuniu/sdzy/maotai/jisu）的分类字段写法不同，
  但「大类 + 子类」这两级基本对得上：
    - wujin 有 `vod_class`（剧情/动作/韩国/篮球…），一个字段里混了题材、地区和类型；
    - zuidazy/niuniu/sdzy/maotai/jisu 的 `vod_class` 空，只有 `type_name`；
    - yinghua 只有 33 个分类，缺短剧/体育/伦理细分。
  所以先定一套标准两级词表（用户手工核对过 7 站，基本无遗漏），
  再把各站原始值映射过来：**大类 = 电影/剧集/动漫/综艺/短剧/伦理片/…**，
  **子类 = 动作片/国产剧/日韩动漫/…**。

维度：
  kind  大类：电影 / 剧集 / 动漫 / 综艺 / 短剧 / 预告片 / 影视解说 / 科普学习 / 伦理片 / 体育赛事
  cat   子类：见 CAT（预告片 / 影视解说 / 科普学习 没有子类，App 里就是平铺列表）
  area  地区：中国大陆 / 中国香港 / … / 欧美 / 其他
  lang  语言：国语 / 粤语 / 英语 / …

用法：
    from taxonomy import tag_vod
    t = tag_vod(vod)     # vod 是苹果 CMS 那条原始 JSON
    t == {"kind": "电影", "cat": "动作片", "areas": ["美国"], "langs": ["英语"]}
"""

import json
import os
import re

# ---------------------------------------------------------------- 标准词表

KIND = ["电影", "剧集", "动漫", "综艺", "短剧", "预告片", "影视解说", "科普学习", "伦理片", "体育赛事"]

CAT = {
    "电影": [
        "4K电影", "Netflix电影", "动作片", "科幻片", "战争片", "灾难片", "恐怖片",
        "纪录片", "悬疑片", "剧情片", "喜剧片", "爱情片", "犯罪片", "奇幻片",
        "动画片", "邵氏电影",
    ],
    "剧集": [
        "Netflix自制剧", "国产剧", "香港剧", "欧美剧", "韩国剧", "台湾剧",
        "日本剧", "海外剧", "泰剧",
    ],
    "综艺": ["大陆综艺", "日韩综艺", "港台综艺", "欧美综艺", "演唱会", "儿童儿歌"],
    "动漫": ["国产动漫", "日韩动漫", "欧美动漫", "港台动漫", "海外动漫"],
    "短剧": [
        "AI短剧", "AI动漫", "重生民国", "有声动漫", "女频恋爱", "反转爽剧",
        "脑洞悬疑", "年代穿越", "古装仙侠", "现代都市", "言情总裁", "擦边短剧",
    ],
    "预告片": [],
    "影视解说": [],
    "科普学习": [],
    "伦理片": ["港台三级", "韩国伦理", "西方伦理", "日本伦理", "两性课堂", "写真热舞"],
    "体育赛事": ["篮球", "足球", "台球", "网球", "LPL", "其他赛事"],
}

AREA = [
    "中国大陆", "中国香港", "中国台湾", "美国", "日本", "韩国", "英国", "法国",
    "德国", "印度", "泰国", "丹麦", "瑞典", "巴西", "加拿大", "俄罗斯", "意大利",
    "比利时", "爱尔兰", "西班牙", "澳大利亚", "新加坡", "马来西亚", "新西兰",
    "欧美", "其他",
]

LANG = [
    "国语", "粤语", "英语", "日语", "韩语", "泰语", "法语", "德语", "俄语",
    "西班牙语", "意大利语", "葡萄牙语", "印地语", "闽南语", "丹麦语", "波兰语",
    "瑞典语", "挪威语", "其他",
]

# 源站用来占位的「语言」值，不是真语言
_IGNORE_LANG = {"暂无", "未知", "无", "-", "其它", "其他语言"}

# 「[资讯]」这一类整类丢弃：公告/头条/新闻资讯都是站务或资讯内容，不是影片
DROP_CLASS = {"资讯", "公告", "头条", "新闻资讯", "电影资讯", "娱乐新闻", "站务公告", "公告列表"}

# ---------------------------------------------------------------- 站点分类 → (大类, 子类)
#
# 这张表是「7 站 ac=list 的 class 字段」逐条核对出来的，key 是源站 type_name 原样。
# 用户手工转换过的几条也在这里（日本动漫→日韩动漫、斯诺克→台球、美国剧→欧美剧、
# 港剧→香港剧、台剧→台湾剧、日剧→日本剧、韩剧→韩国剧、穿越现代/穿越年代→年代穿越、
# 悬疑烧脑→脑洞悬疑、AI动漫/漫剧/AI漫剧→AI动漫）。
SRC_CLASS = {
    # ---------------- 电影
    "电影": ("电影", ""),
    "影片": ("电影", ""),
    "动作片": ("电影", "动作片"),
    "喜剧片": ("电影", "喜剧片"),
    "爱情片": ("电影", "爱情片"),
    "科幻片": ("电影", "科幻片"),
    "恐怖片": ("电影", "恐怖片"),
    "惊悚片": ("电影", "恐怖片"),   # 词表无「惊悚片」，最接近恐怖片
    "剧情片": ("电影", "剧情片"),
    "战争片": ("电影", "战争片"),
    "灾难片": ("电影", "灾难片"),
    "悬疑片": ("电影", "悬疑片"),
    "犯罪片": ("电影", "犯罪片"),
    "奇幻片": ("电影", "奇幻片"),
    "动画片": ("电影", "动画片"),
    "动画电影": ("电影", "动画片"),
    "动漫电影": ("电影", "动画片"),
    "记录片": ("电影", "纪录片"),
    "纪录片": ("电影", "纪录片"),
    "邵氏电影": ("电影", "邵氏电影"),
    "4K电影": ("电影", "4K电影"),
    "Netflix电影": ("电影", "Netflix电影"),
    # ---------------- 剧集
    "连续剧": ("剧集", ""),
    "电视剧": ("剧集", ""),
    "国产剧": ("剧集", "国产剧"),
    "内地剧": ("剧集", "国产剧"),
    "香港剧": ("剧集", "香港剧"),
    "港剧": ("剧集", "香港剧"),
    "台湾剧": ("剧集", "台湾剧"),
    "台剧": ("剧集", "台湾剧"),
    "欧美剧": ("剧集", "欧美剧"),
    "美国剧": ("剧集", "欧美剧"),
    "美剧": ("剧集", "欧美剧"),
    "韩国剧": ("剧集", "韩国剧"),
    "韩剧": ("剧集", "韩国剧"),
    "日本剧": ("剧集", "日本剧"),
    "日剧": ("剧集", "日本剧"),
    "泰剧": ("剧集", "泰剧"),
    "泰国剧": ("剧集", "泰剧"),
    "马泰剧": ("剧集", "泰剧"),     # 极速的「马泰剧」= 马来+泰国，归泰剧
    "海外剧": ("剧集", "海外剧"),
    "Netflix自制剧": ("剧集", "Netflix自制剧"),
    # ---------------- 综艺
    "综艺": ("综艺", ""),
    "综艺片": ("综艺", ""),
    "大陆综艺": ("综艺", "大陆综艺"),
    "日韩综艺": ("综艺", "日韩综艺"),
    "港台综艺": ("综艺", "港台综艺"),
    "欧美综艺": ("综艺", "欧美综艺"),
    "演唱会": ("综艺", "演唱会"),
    "儿童儿歌": ("综艺", "儿童儿歌"),
    # ---------------- 动漫
    "动漫": ("动漫", ""),
    "动画": ("动漫", ""),
    "国产动漫": ("动漫", "国产动漫"),
    "中国动漫": ("动漫", "国产动漫"),
    "日韩动漫": ("动漫", "日韩动漫"),
    "日本动漫": ("动漫", "日韩动漫"),
    "欧美动漫": ("动漫", "欧美动漫"),
    "港台动漫": ("动漫", "港台动漫"),
    "海外动漫": ("动漫", "海外动漫"),
    # ---------------- 短剧
    "短剧": ("短剧", ""),
    "短剧大全": ("短剧", ""),
    "微短剧": ("短剧", ""),
    "爽文短剧": ("短剧", "反转爽剧"),
    "AI短剧": ("短剧", "AI短剧"),
    "AI动漫": ("短剧", "AI动漫"),
    "AI漫剧": ("短剧", "AI动漫"),
    "漫剧": ("短剧", "AI动漫"),
    "重生民国": ("短剧", "重生民国"),
    "有声动漫": ("短剧", "有声动漫"),
    "女频恋爱": ("短剧", "女频恋爱"),
    "反转爽剧": ("短剧", "反转爽剧"),
    "脑洞悬疑": ("短剧", "脑洞悬疑"),
    "悬疑烧脑": ("短剧", "脑洞悬疑"),
    "年代穿越": ("短剧", "年代穿越"),
    "穿越现代": ("短剧", "年代穿越"),
    "穿越年代": ("短剧", "年代穿越"),
    "古装仙侠": ("短剧", "古装仙侠"),
    "现代都市": ("短剧", "现代都市"),
    "言情总裁": ("短剧", "言情总裁"),
    "擦边短剧": ("短剧", "擦边短剧"),
    # ---------------- 伦理片（原「福利」大类整体并入）
    "伦理": ("伦理片", ""),
    "伦理片": ("伦理片", ""),
    "理论片": ("伦理片", ""),
    "福利": ("伦理片", ""),
    "港台三级": ("伦理片", "港台三级"),
    "三级": ("伦理片", "港台三级"),
    "三级片": ("伦理片", "港台三级"),
    "韩国伦理": ("伦理片", "韩国伦理"),
    "西方伦理": ("伦理片", "西方伦理"),
    "日本伦理": ("伦理片", "日本伦理"),
    "两性课堂": ("伦理片", "两性课堂"),
    "写真热舞": ("伦理片", "写真热舞"),
    # ---------------- 体育赛事
    "体育": ("体育赛事", ""),
    "体育赛事": ("体育赛事", ""),
    "篮球": ("体育赛事", "篮球"),
    "NBA": ("体育赛事", "篮球"),
    "CBA": ("体育赛事", "篮球"),
    "足球": ("体育赛事", "足球"),
    "英超": ("体育赛事", "足球"),
    "西甲": ("体育赛事", "足球"),
    "意甲": ("体育赛事", "足球"),
    "德甲": ("体育赛事", "足球"),
    "欧冠": ("体育赛事", "足球"),
    "世界杯": ("体育赛事", "足球"),
    "斯诺克": ("体育赛事", "台球"),
    "台球": ("体育赛事", "台球"),
    "网球": ("体育赛事", "网球"),
    "LPL": ("体育赛事", "LPL"),
    "其他赛事": ("体育赛事", "其他赛事"),
    # ---------------- 无子类的大类
    "预告片": ("预告片", ""),
    "影视解说": ("影视解说", ""),
    "科普学习": ("科普学习", ""),
}

# 源站可能只写「动作」「喜剧」这种不带「片」的词，等价于「动作片」
for _cat in CAT["电影"]:
    if _cat.endswith("片"):
        SRC_CLASS.setdefault(_cat[:-1], ("电影", _cat))

# 题材词 → 电影子类：type_name 只给了「电影」，但 vod_class 里有「动作/科幻」
GENRE_TO_CAT = {
    "动作": "动作片", "喜剧": "喜剧片", "爱情": "爱情片", "科幻": "科幻片",
    "恐怖": "恐怖片", "剧情": "剧情片", "战争": "战争片", "灾难": "灾难片",
    "悬疑": "悬疑片", "犯罪": "犯罪片", "奇幻": "奇幻片", "动画": "动画片",
    "惊悚": "恐怖片", "冒险": "动作片", "武侠": "动作片", "古装": "剧情片",
    "历史": "剧情片", "传记": "剧情片", "家庭": "剧情片", "青春": "剧情片",
}

# 地区 → 剧集子类（type_name 只给「电视剧/连续剧」时兜底）
AREA_TO_DRAMA = {
    "中国大陆": "国产剧", "中国香港": "香港剧", "中国台湾": "台湾剧",
    "美国": "欧美剧", "欧美": "欧美剧", "英国": "欧美剧", "法国": "欧美剧",
    "韩国": "韩国剧", "日本": "日本剧", "泰国": "泰剧",
}

# 剧集子类 → 它该在的地区。站点经常把「地区」和「分类」写矛盾（例：2010 年大陆年代剧
# 《步步惊心》在最大资源网被归到「泰剧」），这时以地区为准把子类纠正回来，
# 否则 App 里「国产剧」筛不到它、反而出现在「泰剧」里。
CAT_AREAS = {
    "国产剧": {"中国大陆", "大陆"},
    "香港剧": {"中国香港", "香港"},
    "台湾剧": {"中国台湾", "台湾"},
    "日本剧": {"日本"},
    "韩国剧": {"韩国"},
    "泰剧": {"泰国"},
    "欧美剧": {"美国", "欧美", "英国", "法国", "加拿大", "德国", "西班牙", "意大利"},
}


def _harmonize_drama(cat: str, area: str) -> str:
    """剧集子类与地区矛盾时以地区为准；地区不在词表里时按「是否中国」归到海外剧/国产剧。"""
    allowed = CAT_AREAS.get(cat)
    if not allowed or not area or area in allowed:
        return cat
    mapped = AREA_TO_DRAMA.get(area)
    if mapped:
        return mapped
    return "国产剧" if area in ("中国大陆", "大陆") else "海外剧"


def harmonize(kind: str, cat: str, area: str) -> str:
    """聚合阶段的最后一道校正（片子的 kind/cat/area 都已定下来之后调用）。

    单条线路打标时 area 常常是空的（站点把地区放在另一个字段），所以分类矛盾只能在
    聚合完、拿到整部片子的地区之后再纠正。
    """
    if not cat:
        return cat
    if kind == "剧集":
        return _harmonize_drama(cat, area)
    return cat


# ------------------------------------------------------- 赛事转播（标题级纠偏）
# 站点把赛事转播当成电影/动漫上架，type_name 给的是「电影」，分类字段甚至空着，例如
#   「11月28日 26-27赛季NBA常规赛 热火VS尼克斯」「11月28日 26-27赛季英超第12轮 …VS…」
# 这类片子的标题本身就带强信号（赛季 + VS、或联赛名），聚合时按标题纠一次最可靠。
_SPORT_LEAGUE = (
    "NBA", "CBA", "英超", "西甲", "意甲", "德甲", "法甲", "中超", "欧冠", "亚冠",
    "世界杯", "亚洲杯", "欧洲杯", "斯诺克", "台球", "网球", "温网", "美网", "LPL",
    "季前赛", "季后赛", "全明星",
)
# 「赛季 + 对阵」这两条同时出现，基本可以确定是比赛而不是影视作品
_SPORT_PAIR_RE = re.compile(r"赛季|常规赛|季后赛|季前赛|第\s*\d+\s*轮")


def looks_like_sport(title: str) -> bool:
    """标题是不是一场比赛（而不是影视作品）。"""
    if not title:
        return False
    # 中文紧贴 VS 时 \b 不成立（火VS尼 里 V 前后都是 \w），所以直接大写后找子串
    if "VS" not in title.upper():
        return False
    if _SPORT_PAIR_RE.search(title):
        return True
    return any(league.lower() in title.lower() for league in _SPORT_LEAGUE)


def sport_cat(title: str) -> str:
    """比赛标题 → 体育赛事子类（词表：篮球/足球/台球/网球/LPL/其他赛事）。"""
    t = title or ""
    if any(k in t for k in ("NBA", "CBA", "篮球", "男篮", "女篮")):
        return "篮球"
    if any(k in t for k in ("英超", "西甲", "意甲", "德甲", "法甲", "中超", "欧冠", "亚冠", "足球", "世预赛")):
        return "足球"
    if any(k in t for k in ("网球", "温网", "美网", "法网", "ATP", "WTA")):
        return "网球"
    if any(k in t for k in ("斯诺克", "台球", "桌球")):
        return "台球"
    if any(k in t for k in ("LPL", "KPL", "英雄联盟", "王者荣耀")):
        return "LPL"
    return "其他赛事"


# ------------------------------------------------------------------ 题材（genre）
# 站点 vod_class 里的题材词，单独做成 subject_tags.dim='genre'，App 筛选栏第五行「题材」。
#
# 只收「子类没覆盖」的词：电影的子类本身就是题材（动作片/剧情片/悬疑片…），要是这里
# 再来一份「动作/剧情/悬疑」，筛选栏就会出现两排意思一样、数字还不一样的按钮。
# 剧集/动漫/综艺的子类是地区桶（国产剧/日韩综艺…），题材词才有信息量，所以这几类全收。
GENRE_EXTRA = (
    "真人秀", "同性", "冒险", "历史", "音乐", "传记", "运动", "短片",
    "武侠", "儿童", "脱口秀", "歌舞", "青春", "西部", "访谈", "校园",
    "戏曲", "情色",
)
# 剧情/喜剧/爱情 这些在电影里等于子类，但在剧集/动漫里没有地方显示，所以按大类区分
GENRE_PLOT = ("剧情", "喜剧", "爱情", "动作", "惊悚", "犯罪", "恐怖", "悬疑", "科幻", "家庭")

GENRE_BY_KIND: dict[str, set[str]] = {
    "电影": {g for g in GENRE_EXTRA if g not in ("真人秀", "脱口秀", "访谈")},
    "剧集": set(GENRE_EXTRA) | set(GENRE_PLOT),
    "动漫": set(GENRE_EXTRA) | set(GENRE_PLOT) | {"热血", "治愈", "搞笑", "奇幻", "机甲"},
    "综艺": {"真人秀", "脱口秀", "访谈", "音乐", "歌舞", "儿童", "喜剧", "纪实", "美食"},
    "伦理片": {"情色"},
}

# 站点常见写法归一
GENRE_ALIAS = {
    "惊竦": "惊悚", "惊栗": "惊悚", "记录": "纪录片", "纪实": "纪实",
    "脱口秀": "脱口秀", "真人骚": "真人秀", "综艺秀": "真人秀",
    "BL": "同性", "耽美": "同性", "百合": "同性",
}


def genre_tags(kind: str, raw_classes) -> list[str]:
    """从站点题材词（vod_class）里挑出这部片子的题材标签。

    `raw_classes` 是若干条原始字符串（同一部片子在 7 个站各有各的题材串），
    逗号/斜杠/顿号分隔，取并集后按大类白名单过滤。
    """
    allowed = GENRE_BY_KIND.get(kind)
    if not allowed:
        return []
    out: list[str] = []
    for raw in raw_classes:
        for tok in _tokens(raw or ""):
            tok = GENRE_ALIAS.get(tok, tok)
            if tok in allowed and tok not in out:
                out.append(tok)
    return out


# 地区 → 动漫子类（type_name 只给「动漫」时兜底）
AREA_TO_ANIME = {
    "中国大陆": "国产动漫", "中国台湾": "港台动漫", "中国香港": "港台动漫",
    "日本": "日韩动漫", "韩国": "日韩动漫",
    "美国": "欧美动漫", "欧美": "欧美动漫",
}

# 地区 → 综艺子类（type_name 只给「综艺/综艺片」时兜底）
AREA_TO_VARIETY = {
    "中国大陆": "大陆综艺", "中国香港": "港台综艺", "中国台湾": "港台综艺",
    "日本": "日韩综艺", "韩国": "日韩综艺",
    "美国": "欧美综艺", "欧美": "欧美综艺", "英国": "欧美综艺", "法国": "欧美综艺",
}

# 地区 → 伦理片子类（type_name 只给「伦理片/伦理/福利」时兜底）
AREA_TO_EROTIC = {
    "中国香港": "港台三级", "中国台湾": "港台三级",
    "日本": "日本伦理", "韩国": "韩国伦理",
    "美国": "西方伦理", "欧美": "西方伦理", "英国": "西方伦理", "法国": "西方伦理",
}

# 题材词 → 短剧子类（type_name 只说「短剧」，靠 vod_class 猜）
SHORT_TO_CAT = {
    "重生": "重生民国", "民国": "重生民国", "穿越": "年代穿越", "年代": "年代穿越",
    "古装": "古装仙侠", "仙侠": "古装仙侠", "玄幻": "古装仙侠",
    "都市": "现代都市", "言情": "言情总裁", "总裁": "言情总裁",
    "反转": "反转爽剧", "爽文": "反转爽剧", "逆袭": "反转爽剧",
    "悬疑": "脑洞悬疑", "脑洞": "脑洞悬疑",
    "AI": "AI短剧", "ai": "AI短剧",
}

# ---------------------------------------------------------------- 子类反查：子类名 → 大类
# 新加的资源站常常把「子类」当「大类」用（整站只有一个分类叫「女频恋爱」）。
# 这类词不用改词表，直接反查回它所属的大类即可（用户 2026-11-27 定的规则 3）。


def _cat_index() -> dict[str, str]:
    idx: dict[str, str] = {}
    for kind, cats in CAT.items():
        for cat in cats:
            if cat and cat not in idx:
                idx[cat] = kind
    return idx


CAT_TO_KIND = _cat_index()

# ---------------------------------------------------------------- 地区/语言别名

# 地区别名
ALIAS_AREA = {
    "中国大陆": "中国大陆", "大陆": "中国大陆", "内地": "中国大陆", "国产": "中国大陆",
    "中国": "中国大陆", "中国香港": "中国香港", "香港": "中国香港", "港": "中国香港",
    "港台": "中国香港", "中国台湾": "中国台湾", "台湾": "中国台湾", "台": "中国台湾",
    "美国": "美国", "美": "美国", "日本": "日本", "日": "日本", "日韩": "日本",
    "韩国": "韩国", "韩": "韩国", "英国": "英国", "法国": "法国", "德国": "德国",
    "印度": "印度", "泰国": "泰国", "丹麦": "丹麦", "瑞典": "瑞典", "巴西": "巴西",
    "加拿大": "加拿大", "俄罗斯": "俄罗斯", "意大利": "意大利", "比利时": "比利时",
    "爱尔兰": "爱尔兰", "西班牙": "西班牙", "澳大利亚": "澳大利亚", "澳洲": "澳大利亚",
    "马来西亚": "马来西亚", "新加坡": "新加坡", "新西兰": "新西兰",
    "欧美": "欧美", "欧洲": "欧美", "其他": "其他",
}

# 语言别名
ALIAS_LANG = {
    "国语": "国语", "汉语普通话": "国语", "普通话": "国语", "汉语": "国语",
    "中文": "国语", "chinese": "国语", "粤语": "粤语", "广东话": "粤语",
    "英语": "英语", "英文": "英语", "日语": "日语", "日文": "日语",
    "韩语": "韩语", "朝鲜语": "韩语", "泰语": "泰语", "法语": "法语",
    "德语": "德语", "俄语": "俄语", "西班牙语": "西班牙语", "意大利语": "意大利语",
    "葡萄牙语": "葡萄牙语", "印地语": "印地语", "闽南语": "闽南语",
    "丹麦语": "丹麦语", "波兰语": "波兰语", "瑞典语": "瑞典语", "挪威语": "挪威语",
    "阿拉伯语": "其他", "其他": "其他",
}

for _a in AREA:
    ALIAS_AREA.setdefault(_a, _a)
for _l in LANG:
    ALIAS_LANG.setdefault(_l, _l)

_SPLIT = re.compile(r"[,，/、|;；\s]+")


def _tokens(*raws):
    out = []
    for raw in raws:
        if not raw:
            continue
        for tok in _SPLIT.split(str(raw)):
            tok = tok.strip()
            if tok:
                out.append(tok)
    return out


def _uniq(seq):
    seen = set()
    out = []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _clean(tok: str) -> str:
    """去掉源站分类词里常见的装饰：首尾空白、书名号、【】、(高清) 之类后缀。"""
    t = (tok or "").strip().strip("【】[]《》 ")
    t = re.sub(r"[（(][^）)]*[）)]$", "", t).strip()
    return t


# 本轮没认出来的原始分类词：{原词: {"kind": 猜测, "hits": n, "samples": [...]}}
UNMAPPED_CLASS: dict[str, dict] = {}

# 词表里没有、但被兜底规则收下的原始词（供人工核对，不阻断）
GUESSED: dict[str, dict] = {}


def _refine(pair, tname: str, vod_class: str, area: str):
    """大类已定、子类还空着时，用地区/题材补一刀。

    7 站里有一批「光有大类」的分类：茅台只写「综艺片」、极速只写「短剧/伦理片」、
    多数站只写「电视剧/动漫」。这些不补子类，App 里点大类进去会看到一堆没归类的东西。
    """
    kind, cat = pair
    # 规则 4（影片层）：新源常把题材词放在 vod_class 里，而 type 只是个更宽的地区桶
    # （如 type=大陆综艺、class=真人秀）。只要这个词是自动接线新登记的子类，
    # 就用它当子类——「更具体的题材」优先于「更宽的地区桶」。
    if kind and AUTO_CATS:
        for tok in _tokens(vod_class):
            tok = _clean(tok)
            if tok in AUTO_CATS and tok in CAT.get(kind, ()):
                return (kind, tok)
    if cat:
        return (kind, _harmonize_drama(cat, area)) if kind == "剧集" else (kind, cat)
    if kind == "电影":
        for tok in _tokens(vod_class, tname):
            hit = GENRE_TO_CAT.get(_clean(tok))
            if hit:
                cat = hit
                break
    elif kind == "剧集":
        cat = AREA_TO_DRAMA.get(area, "")
    elif kind == "动漫":
        cat = AREA_TO_ANIME.get(area, "")
    elif kind == "综艺":
        cat = AREA_TO_VARIETY.get(area, "")
    elif kind == "伦理片":
        # 词表里的伦理子类是按地域分的（港台三级/日本/韩国/西方），菲律宾、泰国这类
        # 既不在港台也不在日韩的，归到「西方伦理」这个非日韩港台的兜底桶里。
        cat = AREA_TO_EROTIC.get(area, "") or "西方伦理"
    elif kind == "体育赛事":
        # 只写「体育赛事」不写子类的（茅台最典型），词表里有「其他赛事」这个桶。
        cat = "其他赛事"
    elif kind == "短剧":
        for tok in _tokens(vod_class, tname):
            hit = SHORT_TO_CAT.get(_clean(tok))
            if hit:
                cat = hit
                break
    if kind == "剧集":
        cat = _harmonize_drama(cat, area)
    return (kind, cat)


def class_of(type_name: str = "", vod_class: str = "", area: str = "", ep_count: int = 0, site: str = ""):
    """源站分类字段 → (kind, cat)；返回 None 表示这条不是影片（资讯类），应丢弃。

    优先级：
      0. 人工接线命中（按 site 精确匹配）——用户在 App 里接的线最大；
      1. type_name 精确命中 SRC_CLASS（覆盖 7 站绝大多数条目）；
      2. vod_class 里任意词命中 SRC_CLASS；
      3. 按大类兜底：type_name 说「电影」就用 vod_class 的题材猜子类，
         「剧集/动漫」用地区猜子类；
      4. 都猜不出 → (kind, "") 并把原词记进 GUESSED，最后给用户看。
    """
    tname = _clean(type_name)
    if site and SITE_MAP:
        hit_manual = SITE_MAP.get((site, tname))
        if hit_manual:
            return hit_manual
        for tok in _tokens(vod_class):
            hit_manual = SITE_MAP.get((site, _clean(tok)))
            if hit_manual:
                return hit_manual
    if tname in DROP_CLASS:
        return None
    hit = SRC_CLASS.get(tname)
    if hit:
        return _refine(hit, tname, vod_class, area)

    # 源站的 type_name 有时带「片/剧」以外的尾巴，例如「动作片 1080P」
    for suffix in ("高清", "超清", "1080P", "720P", "4K"):
        if tname.endswith(suffix):
            tname = tname[: -len(suffix)].strip()
            if tname in SRC_CLASS:
                return _refine(SRC_CLASS[tname], tname, vod_class, area)

    # 规则 3：新源把子类名当大类用 → 直接归到那个子类
    if tname in CAT_TO_KIND:
        return (CAT_TO_KIND[tname], tname)

    for tok in _tokens(vod_class):
        tok = _clean(tok)
        if tok in DROP_CLASS:
            continue
        if tok in SRC_CLASS:
            return _refine(SRC_CLASS[tok], tname, vod_class, area)
        if tok in CAT_TO_KIND:
            return (CAT_TO_KIND[tok], tok)

    # ---- 兜底：先定大类，再猜子类
    kind = ""
    for tok in _tokens(tname, vod_class):
        tok = _clean(tok)
        for k in KIND:
            if tok == k or tok.startswith(k):
                kind = k
                break
        if kind:
            break
    if not kind:
        if ep_count and ep_count > 1:
            kind = "剧集"
        elif ep_count == 1:
            kind = "电影"
        else:
            kind = ""

    cat = ""
    if kind == "电影":
        for tok in _tokens(vod_class, tname):
            g = GENRE_TO_CAT.get(_clean(tok))
            if g:
                cat = g
                break
    kind, cat = _refine((kind, cat), tname, vod_class, area)

    if tname and tname not in SRC_CLASS:
        GUESSED[tname] = GUESSED.get(tname) or {"kind": kind, "cat": cat, "hits": 0}
        GUESSED[tname]["hits"] += 1
    return (kind, cat)


def unknown_class(type_name: str = "", vod_class: str = "") -> list[str]:
    """返回这条里完全没认出来的原始分类词（给未覆盖清单用）。

    「认识」的判定必须覆盖所有映射表，否则会把已经能归类的词反复报成未命中：
    SRC_CLASS / GENRE_TO_CAT / ALIAS_AREA / SHORT_TO_CAT / CAT_TO_KIND。
    """
    out = []
    for raw in (type_name, vod_class):
        for tok in _tokens(raw):
            tok = _clean(tok)
            if not tok or tok in DROP_CLASS:
                continue
            if tok in SRC_CLASS or tok in GENRE_TO_CAT or tok in ALIAS_AREA:
                continue
            if tok in SHORT_TO_CAT or tok in CAT_TO_KIND:
                continue
            if any(tok == k or tok.startswith(k) for k in KIND):
                continue
            out.append(tok)
    return out


def map_areas(vod_area="", type_name="", vod_class=""):
    areas = []
    for tok in _tokens(vod_area, vod_class):
        hit = ALIAS_AREA.get(_clean(tok))
        if hit:
            areas.append(hit)
    if not areas:
        for tok in _tokens(type_name):
            for hint, area in (("国产", "中国大陆"), ("大陆", "中国大陆"), ("港台", "中国香港"),
                               ("香港", "中国香港"), ("台湾", "中国台湾"), ("欧美", "欧美"),
                               ("美剧", "美国"), ("美国", "美国"), ("韩国", "韩国"),
                               ("日韩", "日本"), ("日本", "日本"), ("泰国", "泰国"), ("泰", "泰国")):
                if tok.startswith(hint) or tok.endswith(hint):
                    areas.append(area)
                    break
    return _uniq(areas)


def map_langs(vod_lang=""):
    langs = []
    for tok in _tokens(vod_lang):
        if tok in _IGNORE_LANG:
            continue
        hit = ALIAS_LANG.get(tok)
        if hit:
            langs.append(hit)
        elif tok.endswith("语"):
            langs.append("其他")
    return _uniq(langs)


def tag_vod(vod, site: str = ""):
    """苹果 CMS 的原始 vod dict → 标准标签。

    site 传进来才能用上 App 里手工接的线（同一分类词在不同站可以归到不同子类）。
    返回 {"kind": 单个值, "cat": 单个值, "areas": [...], "langs": [...]}；
    kind 为 None 表示「资讯」这类应丢弃的条目。
    """
    vod = vod or {}
    try:
        ep_count = int(vod.get("ep_count") or 0)
    except (TypeError, ValueError):
        ep_count = 0
    vod_class = str(vod.get("vod_class") or "")
    type_name = str(vod.get("type_name") or "")
    areas = map_areas(str(vod.get("vod_area") or ""), type_name, vod_class)
    kind_cat = class_of(type_name, vod_class, areas[0] if areas else "", ep_count, site)
    if kind_cat is None:
        return {"kind": None, "cat": "", "areas": areas, "langs": map_langs(str(vod.get("vod_lang") or ""))}
    kind, cat = kind_cat
    return {
        "kind": kind,
        "cat": cat,
        "areas": areas,
        "langs": map_langs(str(vod.get("vod_lang") or "")),
    }


def vocab():
    """给 /api/v1/taxonomy 用的标准词表。"""
    return {
        "kind": KIND,
        "cat": CAT,
        "area": AREA,
        "lang": LANG,
    }


# ---------------------------------------------------------------- 自动词表（增量加源）
# 用户 2026-11-27 定的规则：
#   1. 大类永远不加，只有 KIND 里这 10 个；
#   2. 新源的「大类」在现有大类/子类里都没有 → 只报告，不自动入库（见 tax_auto.py 报告）；
#   3. 新源的「大类」等于现有某个子类名 → 直接归到那个子类（CAT_TO_KIND 已处理）；
#   4. 新源的「子类」现有词表里没有 → 追加到它所属大类下，写进本文件的 json。
AUTO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "taxonomy_auto.json")
# 自动接线登记过的子类名（不含手写词表）——只有这些词才允许「题材优先于地区桶」。
AUTO_CATS: set[str] = set()

# 人工接线：(源站 key, 该站自己的分类词) -> (kind, cat)。
# 来源是 App「设置 → 数据源」里手动接的线，由 sync_from_worker.py 落成本地 json。
# 它比任何自动规则都优先，也是唯一能区分「A 站的玄幻是电影、B 站的玄幻是动漫」的机制。
MAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "taxonomy_map.json")
SITE_MAP: dict[tuple[str, str], tuple[str, str]] = {}


def apply_map(path: str = "") -> int:
    """把 out/taxonomy_map.json 读进来；返回生效的接线条数。"""
    target = path or MAP_PATH
    if not target or not os.path.exists(target):
        return 0
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        return 0
    n = 0
    for row in data.get("map") or []:
        if not isinstance(row, dict):
            continue
        site = str(row.get("site") or "").strip()
        raw = str(row.get("raw") or "").strip()
        kind = str(row.get("kind") or "").strip()
        cat = str(row.get("cat") or "").strip()
        if not site or not raw or kind not in KIND or not cat or cat in KIND:
            continue
        SITE_MAP[(site, raw)] = (kind, cat)
        if cat not in CAT.setdefault(kind, []):
            CAT[kind].append(cat)
        AUTO_CATS.add(cat)
        n += 1
    _rebuild_cat_index()
    return n


def _rebuild_cat_index() -> None:
    global CAT_TO_KIND
    CAT_TO_KIND = _cat_index()


def apply_auto(path: str = "") -> list[str]:
    """把 out/taxonomy_auto.json 合并进 SRC_CLASS / CAT；返回新增的子类（形如「短剧›豪门虐恋」）。"""
    target = path or AUTO_PATH
    added: list[str] = []
    if not target or not os.path.exists(target):
        return added
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        return added
    for raw, pair in (data.get("class") or {}).items():
        try:
            kind, cat = pair
        except (TypeError, ValueError):
            continue
        raw, kind, cat = str(raw).strip(), str(kind).strip(), str(cat).strip()
        if not raw or kind not in KIND or not cat or cat in KIND:
            continue
        if raw not in SRC_CLASS:
            SRC_CLASS[raw] = (kind, cat)
        if cat not in CAT.setdefault(kind, []):
            CAT[kind].append(cat)
            added.append(f"{kind}›{cat}")
        AUTO_CATS.add(cat)
    _rebuild_cat_index()
    return added


apply_auto()
apply_map()


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        sample = [
            {"vod_name": "疾速追杀4", "vod_class": "动作,惊悚,犯罪", "type_name": "动作片",
             "vod_area": "美国", "vod_lang": "英语", "ep_count": 1},
            {"vod_name": "两京十五日", "vod_class": "", "type_name": "国产剧",
             "vod_area": "中国大陆", "vod_lang": "汉语普通话", "ep_count": 12},
            {"vod_name": "斗罗大陆", "vod_class": "动画,奇幻", "type_name": "国产动漫",
             "vod_area": "大陆", "vod_lang": "国语", "ep_count": 200},
            {"vod_name": "某综艺", "vod_class": "", "type_name": "综艺片",
             "vod_area": "中国大陆", "ep_count": 12},
            {"vod_name": "某短剧", "vod_class": "", "type_name": "漫剧", "ep_count": 60},
            {"vod_name": "某公告", "vod_class": "", "type_name": "公告", "ep_count": 1},
            {"vod_name": "未知分类片", "vod_class": "西部", "type_name": "电影",
             "vod_area": "美国", "ep_count": 1},
        ]
        for v in sample:
            print(json.dumps({"name": v["vod_name"], "tag": tag_vod(v),
                              "unknown": unknown_class(v.get("type_name", ""), v.get("vod_class", ""))},
                             ensure_ascii=False))

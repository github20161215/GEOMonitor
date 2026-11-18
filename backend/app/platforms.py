"""发布平台元数据：追踪链接识别、导入已发布下拉、卡片平台标签共用一份。"""

# (URL 关键词小写, code, 中文名) —— 按域名识别发布平台
LINK_PLATFORMS = [
    ("mp.weixin.qq.com", "weixin", "微信公众号"),
    ("zhihu.com", "zhihu", "知乎"),
    ("toutiao.com", "toutiao", "今日头条"),
    ("baijiahao.baidu.com", "baijiahao", "百家号"),
    ("sohu.com", "sohu", "搜狐号"),
    ("csdn.net", "csdn", "CSDN"),
    ("juejin.cn", "juejin", "掘金"),
    ("jianshu.com", "jianshu", "简书"),
    ("163.com", "wangyi", "网易号"),
    ("sina.com.cn", "sina", "新浪看点"),
    ("qq.com", "tencent", "腾讯新闻"),
    ("51cto.com", "51cto", "51CTO"),
    ("eefocus.com", "eefocus", "电子发烧友"),
]

# code → 中文名（含官网；导入已发布下拉、卡片平台标签展示用）
PLATFORM_LABEL: dict = {code: name for _, code, name in LINK_PLATFORMS}
PLATFORM_LABEL["guanwang"] = "官网"

# 内置 AI 采集平台：可在品牌下编辑配置，但平台代码不允许修改/删除。
# 与 seed.py 的 seed_catalog 以及前端「分配采集设置」的来源判断保持一致。
BUILTIN_AI_PLATFORM_CODES = (
    "chatgpt", "claude", "deepseek", "doubao", "gemini",
    "kimi", "perplexity", "qwen", "wenxin", "yuanbao", "baidu_ai",
)
BUILTIN_AI_PLATFORM_SET = set(BUILTIN_AI_PLATFORM_CODES)

# 列表展示排序：国内平台在前、海外平台在后（/api/meta、采集设置、分配采集等共用）。
# 未列出的平台（含自定义）排在已列出平台之后，按 code 字母序。
PLATFORM_DISPLAY_ORDER = (
    # 国内
    "deepseek", "doubao", "yuanbao", "kimi", "qwen", "wenxin", "baidu_ai",
    # 海外
    "chatgpt", "gemini", "claude", "perplexity",
)


def platform_sort_key(code: str) -> tuple:
    """平台 code → 排序键：国内在前，海外在后，未知平台最后。"""
    c = (code or "").strip()
    try:
        return (0, PLATFORM_DISPLAY_ORDER.index(c), c)
    except ValueError:
        return (1, 0, c)


def platform_label(code_or_name: str) -> str:
    """code 或自由文本 → 展示名。已知 code 翻译成中文，其余原样返回（自定义平台名）。"""
    v = (code_or_name or "").strip()
    return PLATFORM_LABEL.get(v, v)

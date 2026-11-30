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

# 内置 AI 平台默认对话页地址：新建品牌/老品牌的平台配置里可能只有 model 没有
# chat_url，采集端（桌面小助手、服务器浏览器、分配采集）统一回退到这里，
# 避免桌面端显示「未配置对话页」并把「开始采集」按钮锁死。
DEFAULT_CHAT_URLS = {
    "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai/new",
    "deepseek": "https://chat.deepseek.com",
    "doubao": "https://www.doubao.com/chat/",
    "gemini": "https://gemini.google.com/app",
    "kimi": "https://kimi.moonshot.cn",
    "perplexity": "https://www.perplexity.ai",
    "qwen": "https://www.qianwen.com/",
    "wenxin": "https://yiyan.baidu.com",
    "yuanbao": "https://yuanbao.tencent.com/chat/",
    # 百度AI+ 是搜索结果页，不是对话页；沿用固定入口占位
    "baidu_ai": "https://www.baidu.com/s?ie=utf-8&wd=百度AI",
}


def default_chat_url(code: str) -> str:
    """平台 code → 默认对话页地址；自定义平台无默认值（返回空字符串）。"""
    return DEFAULT_CHAT_URLS.get((code or "").strip(), "")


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

from datetime import datetime
from app.timeutil import now_cn

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from sqlalchemy.dialects.mysql import DOUBLE as MYSQL_DOUBLE, MEDIUMTEXT

from .database import Base


class Team(Base):
    __tablename__ = "teams"

    id = Column(String(32), primary_key=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, default="")
    version_type = Column(Integer, default=2)
    icon_url = Column(String(500), default="")
    timezone = Column(String(50), default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class User(Base):
    __tablename__ = "users"

    id = Column(String(32), primary_key=True)
    username = Column(String(100), nullable=False, unique=True)
    email = Column(String(200), default="")
    phone = Column(String(50), default="")
    status = Column(Integer, default=1)
    is_super_admin = Column(Boolean, default=False)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class TeamMember(Base):
    __tablename__ = "team_members"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(String(32), ForeignKey("teams.id"), index=True)
    user_id = Column(String(32), ForeignKey("users.id"), index=True)
    role = Column(String(50), default="member")
    status = Column(Integer, default=1)
    joined_at = Column(DateTime, default=now_cn)


class Brand(Base):
    __tablename__ = "brands"

    id = Column(String(32), primary_key=True)
    team_id = Column(String(32), ForeignKey("teams.id"), index=True)
    brand_name = Column(String(200), nullable=False)
    alias = Column(String(500), default="")
    status = Column(Integer, default=1)
    task_count = Column(Integer, default=0)
    website = Column(JSON, default=list)
    description = Column(Text, default="")
    note = Column(Text, default="")
    icon_url = Column(String(500), default="")
    default_language = Column(String(20), default="zh-CN")
    category_id = Column(Integer, index=True, default=0)
    website_auto_trace = Column(Boolean, default=False)
    verification_standard = Column(Text, default="")   # 品牌级核验标准（生文注入，满分100 目标90+）
    # 核验标准最后修改人（后台编辑 = 当前登录管理员；MCP 编辑 = 令牌所属管理员）
    verification_owner_admin_id = Column(Integer, default=0, index=True)
    verification_owner_admin_name = Column(String(64), default="")
    # 品牌级默认采集平台（平台 code 列表；空 = 跟随「AI 采集设置」启用的全部平台）
    collect_platforms = Column(JSON, default=list)
    # 品牌级默认生文渠道（provider_code；空 = 无默认，回退「已启用且填好 Key」的渠道）
    default_gen_platform = Column(String(50), default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)
    deleted_at = Column(DateTime, nullable=True)


class BrandCategory(Base):
    """品牌级提问分类。每个品牌拥有一套独立分类。"""
    __tablename__ = "brand_categories"
    __table_args__ = (
        UniqueConstraint("brand_id", "name", name="uq_brand_category_brand_name"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(String(32), index=True, default="")
    brand_id = Column(String(32), index=True, default="")
    name = Column(String(100), nullable=False)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class VerificationStandard(Base):
    """核验标准：按「品牌 + 管理员」各一条。

    所有管理员都能在自己名下创建/修改；生成与评分按执行人取用（后台=当前登录人，MCP=令牌所属管理员）。
    brands.verification_standard / verification_owner_* 为历史品牌级字段，仅作迁移来源保留。
    """

    __tablename__ = "verification_standards"
    __table_args__ = (UniqueConstraint("brand_id", "admin_id", name="uq_vs_brand_admin"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    admin_id = Column(Integer, index=True, default=0)
    admin_name = Column(String(64), default="")
    content = Column(Text, default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class ArticleFormat(Base):
    """参考格式：按「品牌 + 管理员」各一条，模型同核验标准。

    文章交付格式底线（备选标题 / 关键词 / 免责声明等），所有管理员都能写自己那套；
    超管可代看 / 代改别人。"""

    __tablename__ = "article_formats"
    __table_args__ = (UniqueConstraint("brand_id", "admin_id", name="uq_af_brand_admin"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    admin_id = Column(Integer, index=True, default=0)
    admin_name = Column(String(64), default="")
    content = Column(Text, default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class Competitor(Base):
    __tablename__ = "competitors"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    name = Column(String(200), nullable=False)
    alias = Column(String(500), default="")
    description = Column(Text, default="")
    website = Column(String(500), default="")
    created_at = Column(DateTime, default=now_cn)


class Platform(Base):
    __tablename__ = "platforms"

    code = Column(String(50), primary_key=True)
    name = Column(String(100), nullable=False)
    market_group = Column(String(20), default="domestic")
    enabled = Column(Boolean, default=True)
    capabilities = Column(JSON, default=dict)


class BrandPlatformConfig(Base):
    __tablename__ = "brand_platform_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    platform_code = Column(String(50), ForeignKey("platforms.code"))
    enabled = Column(Boolean, default=True)
    frequency_count = Column(Integer, default=1)
    frequency_unit = Column(String(20), default="day")
    execution_config = Column(JSON, default=dict)
    associated_prompt_count = Column(Integer, default=0)


class AiGenConfig(Base):
    """AI 生文（写作用大模型）配置：按品牌隔离，一个平台一条。

    与 BrandPlatformConfig（采集用）分开存：采集关心"平台回答了什么"，
    生文关心"用哪个模型写稿"，两者的接口地址/模型/参数口径完全不同。
    参数预置在代码目录（GEN_PROVIDERS）里，库里只存用户改过/填过的部分。
    """

    __tablename__ = "ai_gen_configs"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    provider_code = Column(String(50), index=True)
    enabled = Column(Boolean, default=True)
    endpoint = Column(String(500), default="")
    model = Column(String(200), default="")
    params = Column(JSON, default=dict)
    api_key = Column(String(500), default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class SentimentConfig(Base):
    """品牌评价（情感打标）大模型配置：按品牌隔离，每个品牌一条。

    采集入库后用该模型对「品牌上下文」判定情感（positive/negative/mixed/neutral），
    结果写回 answer_records.sentiment（口碑分布/舆论变化的数据源）。
    与 AiGenConfig（AI 生文）分开：打标要求便宜、快、输出 JSON，口径完全不同。
    """

    __tablename__ = "sentiment_configs"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True, unique=True)
    enabled = Column(Boolean, default=False)
    endpoint = Column(String(500), default="")
    model = Column(String(200), default="")
    api_key = Column(String(500), default="")
    provider_code = Column(String(50), default="")  # 当前打标渠道（GEN_PROVIDERS code，空=自定义）
    keys = Column("sen_keys", JSON, default=dict)  # 渠道 -> API Key，按渠道分别保存；api_key 始终同步为当前渠道的 Key
    params = Column(JSON, default=dict)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class CollectShare(Base):
    """分配采集分享：把一批提问（>=4 条）生成带 token 的分享链接，
    每个打开链接的人（按指纹）自动分到 3 条采集。"""
    __tablename__ = "collect_shares"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    token = Column(String(64), unique=True, index=True)
    prompt_ids = Column(JSON, default=list)   # 参与分配的提问 id 列表
    note = Column(String(200), default="")
    created_by = Column(String(100), default="")
    created_at = Column(DateTime, default=now_cn)


class CollectShareBatch(Base):
    """分享链接的一次领取：指纹 → 3 条提问的采集批次。
    status: assigned 已领取 / running 采集中 / incomplete 中途停止 / failed 风控中止 /
    released 正常执行完或管理员释放（成功项完成，失败项回池）/ done 全部成功。
    prompt_results: query_id -> success|failed|skipped，成功项立即完成，不再占用分配名额。"""
    __tablename__ = "collect_share_batches"

    id = Column(String(32), primary_key=True)
    share_id = Column(String(32), ForeignKey("collect_shares.id"), index=True)
    fingerprint = Column(String(64), index=True)
    prompt_ids = Column(JSON, default=list)
    adapter = Column(String(20), default="http")       # http AI接口 / browser 浏览器
    profile_dir = Column(String(500), default="")      # 指纹对应的浏览器档案目录（保留登录信息）
    status = Column(String(20), default="assigned")
    prompt_results = Column(JSON, default=dict)
    # prompt_id -> platform_code -> {"status": success|failed|skipped, "error": ...}
    platform_results = Column(JSON, default=dict)
    log = Column(JSON, default=list)
    created_at = Column(DateTime, default=now_cn)
    done_at = Column(DateTime, default=None)


class PromptCollectBatch(Base):
    """本机 AI/浏览器批量采集闸门：同一品牌存在未完成批次时不能开始下一批。"""
    __tablename__ = "prompt_collect_batches"

    id = Column(String(64), primary_key=True)
    brand_id = Column(String(32), index=True)
    adapter = Column(String(20), default="http")
    prompt_ids = Column(JSON, default=list)
    completed_prompt_ids = Column(JSON, default=list)
    pending_prompt_ids = Column(JSON, default=list)
    status = Column(String(20), default="running", index=True)
    incomplete_reason = Column(String(500), default="")
    created_at = Column(DateTime, default=now_cn)
    finished_at = Column(DateTime, default=None)


class PromptGroup(Base):
    __tablename__ = "prompt_groups"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    title_name = Column(String(200), nullable=False)
    title_desc = Column(Text, default="")
    prompt_count = Column(Integer, default=0)
    exposure = Column(Float, default=0)
    avg_rank = Column(Float, default=0)
    # 以下三列为 recompute 写入，口径见 app/metrics.py
    score = Column(Float, default=0)
    fluctuation = Column(Float, default=0)
    sample_count = Column(Integer, default=0)
    # 分组创建人，用于列表页"创建"列
    creator_id = Column(String(32), default="")
    creator_name = Column(String(100), default="")
    created_at = Column(DateTime, default=now_cn)


class Prompt(Base):
    __tablename__ = "prompts"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    group_id = Column(String(32), ForeignKey("prompt_groups.id"), index=True)
    query_str = Column(String(500), nullable=False)
    status = Column(Integer, default=1)
    # 该提问只在哪些平台采集（平台 code 列表；空 = 跟随品牌启用的全部平台）
    platforms = Column(JSON, default=list)
    exposure = Column(Float, default=0)
    avg_rank = Column(Float, default=0)
    # recompute 写入
    score = Column(Float, default=0)
    fluctuation = Column(Float, default=0)
    sample_count = Column(Integer, default=0)
    daily_avg_score = Column(Float, default=0)
    # 创建人（抓包 prompts_019.json 每个 prompt 都带 creator_name）
    creator_id = Column(String(32), default="")
    creator_name = Column(String(100), default="")
    language = Column(String(20), default="zh-CN")
    region_code = Column(String(50), default="")
    region_level = Column(Integer, default=0)
    is_shared = Column(Boolean, default=False)
    share_source_brand_id = Column(String(32), default="0")
    share_source_prompt_id = Column(String(32), default="0")
    # 提问类别（2026-11-06 正面率分类标准）：app=APP类 / consumer_brand=消费品品牌类 /
    # company=品牌类（公司）/ product=消费品类；空=旧数据，运行时按规则兜底归类
    category = Column(String(20), default="")
    # 用户维护的项目级提问分类（引用 brand_categories.id；0=未分类）
    classification_id = Column(Integer, index=True, default=0)
    trace_article_cnt = Column(Integer, default=0)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class PromptTag(Base):
    __tablename__ = "prompt_tags"

    id = Column(String(32), primary_key=True)
    name = Column(String(100), nullable=False)
    tag_type = Column(Integer, default=3)


class PromptTagRel(Base):
    __tablename__ = "prompt_tag_rel"

    prompt_id = Column(String(32), ForeignKey("prompts.id"), primary_key=True)
    tag_id = Column(String(32), ForeignKey("prompt_tags.id"), primary_key=True)


class ArticleRuleConfig(Base):
    """自定义文章规则：每个管理员一条补充要求文本（AI 文章环节用）。

    普通管理员只读写自己名下那条，超管可带 admin_id 代改。独立表，与采集无关。"""
    __tablename__ = "article_rule_configs"
    __table_args__ = (UniqueConstraint("owner_admin_id", name="uq_article_rule"),)

    id = Column(String(32), primary_key=True)
    owner_admin_id = Column(Integer, index=True, default=0)
    owner_admin_name = Column(String(64), default="")
    remark = Column(Text, default="")
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class AnswerRecord(Base):
    __tablename__ = "answer_records"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    prompt_id = Column(String(32), ForeignKey("prompts.id"), index=True)
    platform_code = Column(String(50), index=True)
    query_str = Column(String(500), default="")
    answer_text = Column(Text, default="")
    answer_html = Column(Text, default="")
    rank = Column(Float, default=0)
    sentiment = Column(String(20), default="neutral")
    sentiment_judged = Column(Boolean, default=False)  # 模型是否已判定过（区分「判了是中性」与「从未判定」）
    # 单条回答的正面得分（2026-11-06）：0~100。档位制=100/50/0；字数加权=按句子标注算出的实际百分比。
    # 正面率 = 各已判定记录该字段的平均。旧数据已按旧口径回填（positive=100/neutral,mixed=50/negative=0）。
    sentiment_score = Column(Float)
    # 新口径：行级百分率，0~100；NULL = 未判定。MySQL 使用 DOUBLE，SQLite 使用 FLOAT。
    positive_rate = Column(Float().with_variant(MYSQL_DOUBLE(), "mysql"), nullable=True)
    accuracy_rate = Column(Float().with_variant(MYSQL_DOUBLE(), "mysql"), nullable=True)
    # AI 判定的完整结构化依据：理由、负面原话、准确原因为错误摘录。
    ai_judgement = Column(JSON, nullable=True)
    mentioned = Column(Boolean, default=False)
    score = Column(Float, default=0)
    sample_count = Column(Integer, default=1)
    collected_at = Column(DateTime, default=now_cn, index=True)
    raw = Column(JSON, default=dict)
    # ---- 采集通道元数据（9.28）：API/浏览器双通道口径分离与校准，详见 文档/Linux采集端设计.md ----
    surface = Column(String(16), default="")           # api | browser | demo | ""(历史数据)
    login_state = Column(String(16), default="")       # fresh | logged_in
    profile_id = Column(String(64), default="")        # 浏览器 profile 目录名（账号隔离）
    proxy_id = Column(String(64), default="")          # 出口代理标识（sticky）
    model_version = Column(String(100), default="")    # API 模型名 / 浏览器灰度版本
    region = Column(String(32), default="")            # 采集地区
    run_id = Column(String(32), default="")            # 一次采集任务的标识
    parser_version = Column(String(16), default="")    # 解析器版本（离线重解析依据）
    raw_html_path = Column(String(500), default="")    # 原始 HTML 落盘路径
    screenshot_path = Column(String(500), default="")  # 截图落盘路径
    # 回答是否确认完整（False = 采集超时截断/疑似半截，不计入「当天已成功」，下次补采）
    is_complete = Column(Boolean, default=True)
    # 归属管理员（MCP / Skill 写入时按 token 匹配；0/空 = 采集器或历史数据）
    owner_admin_id = Column(Integer, default=0, index=True)
    owner_admin_name = Column(String(64), default="")
    # 分享链接登记（后台手动补录一条 AI 分享回答，先占位、后续再采集正文）
    share_url = Column(String(1000), default="")
    share_thumb = Column(String(1000), default="")  # 尽力抓取分享页 og:image；空 = 前端显示占位


class AnswerMention(Base):
    __tablename__ = "answer_mentions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    answer_id = Column(String(32), ForeignKey("answer_records.id"), index=True)
    brand_name = Column(String(200), nullable=False)
    is_target = Column(Boolean, default=False)
    rank = Column(Float, default=0)
    sentiment = Column(String(20), default="neutral")
    evidence = Column(Text, default="")            # 正负面情况：情感判定依据（正面点/负面点，不混准确性内容）
    # 兼容旧数据：提及级准确性评分。新口径以 answer_records.accuracy_rate 为准。
    accuracy_rate = Column(Float().with_variant(MYSQL_DOUBLE(), "mysql"), nullable=True)


class Citation(Base):
    __tablename__ = "citations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    answer_id = Column(String(32), ForeignKey("answer_records.id"), index=True)
    domain = Column(String(200), default="")
    url = Column(String(1000), default="")
    title = Column(String(500), default="")
    published_at = Column(DateTime, nullable=True)
    is_own = Column(Boolean, default=False)


class DomainRank(Base):
    __tablename__ = "domain_ranks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    domain = Column(String(200), nullable=False)
    is_own = Column(Boolean, default=False)
    count = Column(Integer, default=0)
    current_rank = Column(Integer, default=0)
    previous_rank = Column(Integer, default=0)
    rank_change = Column(Integer, default=0)
    rank_change_status = Column(String(20), default="unchanged")
    mine_article_share = Column(Float, default=0)
    mine_citation_share = Column(Float, default=0)
    previous_count = Column(Integer, default=0)
    count_change = Column(Integer, default=0)
    period_start = Column(Date, nullable=True)
    period_end = Column(Date, nullable=True)


class Article(Base):
    __tablename__ = "articles"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    title = Column(String(500), nullable=False)
    content = Column(MEDIUMTEXT().with_variant(Text, "sqlite"), default="")
    video_script = Column(MEDIUMTEXT().with_variant(Text, "sqlite"), default="")  # 视频脚本（拍摄/剪辑参考，MCP 可读写）
    tags = Column(JSON, default=list)
    keywords = Column(JSON, default=list)
    keyword_tags = Column(JSON, default=list)
    status = Column(Integer, default=1)
    # 新状态体系（对齐内容管理页 Tab；与旧 status 互不影响）
    article_state = Column(String(32), default="draft")  # draft 草稿/pending_review 待审核/generating 生成中/publishing 发布中/reviewing 审核中/tracked 已追踪/published 已发布/deprecated 已弃用
    origin = Column(String(20), default="local")         # ai=AI生成 / local=本地导入 / published=已发布导入
    summary = Column(String(500), default="")            # 摘要
    source_path = Column(String(1000), default="")       # 本地原始文件路径（本地目录/文件路径，人工填写，仅供溯源）
    online_url = Column(String(1000), default="")        # 本地文件上传到服务器后的链接（/api/uploads/article_sources/...）
    generate_error = Column(String(500), default="")     # 生成失败原因
    profile_id = Column(String(32), default="")          # 生成所用风格画像
    query_id = Column(String(32), default="")             # 关联的提问（prompts.id；空 = 不关联）
    quality_score = Column(Integer, nullable=True)        # AI 按核验标准打的分（0-100，null = 未评分）
    quality_reason = Column(String(500), default="")      # 评分依据摘要
    site_synced = Column(Integer, default=0)              # 官网同步状态（0=未同步 / 1=已同步，运营手动标记）
    template_type = Column(Integer, default=0)
    source = Column(Integer, default=3)
    ref_count = Column(Integer, default=0)
    fluctuation = Column(Float, default=0)
    high_ref = Column(Integer, nullable=True)
    video_count = Column(Integer, default=0)
    language = Column(String(20), default="zh-CN")
    published_platforms = Column(JSON, default=list)
    ref_trends = Column(JSON, default=list)
    image_urls = Column(JSON, default=list)
    # 归属管理员（MCP / Skill 写入时按 token 匹配；0/空 = 后台人工录入或历史数据）
    owner_admin_id = Column(Integer, default=0, index=True)
    owner_admin_name = Column(String(64), default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class ArticlePrompt(Base):
    __tablename__ = "article_prompts"

    article_id = Column(String(32), ForeignKey("articles.id"), primary_key=True)
    prompt_id = Column(String(32), ForeignKey("prompts.id"), primary_key=True)


class ArticleTag(Base):
    __tablename__ = "article_tags"

    article_id = Column(String(32), ForeignKey("articles.id"), primary_key=True)
    tag_id = Column(String(32), ForeignKey("prompt_tags.id"), primary_key=True)


class ArticleLink(Base):
    """文章发布追踪链接（已追踪能力的核心）。

    「已追踪」= 用户把文章发布到各平台后，将发布 URL 登记到这里；
    监控 = 后台抓取该 URL，判断页面可达性 + 正文是否命中品牌名，
    结果落在 status / brand_mention / check_count / last_checked_at。
    """
    __tablename__ = "article_links"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    article_id = Column(String(32), ForeignKey("articles.id"), index=True)
    platform = Column(String(32), default="")        # 平台代码（URL 自动识别）
    platform_name = Column(String(64), default="")   # 平台显示名（知乎/官网/微信公众号…）
    url = Column(String(1000), nullable=False)
    status = Column(String(32), default="pending")   # pending/ok/unreachable/blocked
    brand_mention = Column(Integer, default=0)       # 最近一次检测页面是否命中品牌名
    check_count = Column(Integer, default=0)         # 累计检测次数
    last_checked_at = Column(DateTime, nullable=True)
    last_message = Column(String(500), default="")   # 最近一次检测结果说明
    created_at = Column(DateTime, default=now_cn)


class Material(Base):
    __tablename__ = "materials"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    parent_id = Column(String(32), default="0")
    title = Column(String(300), nullable=False)
    is_dir = Column(Integer, default=2)
    material_type = Column(Integer, default=3)
    parse_status = Column(Integer, default=0)
    tags = Column(JSON, default=list)
    url = Column(String(1000), default="")
    source_url = Column(String(1000), default="")
    content = Column(MEDIUMTEXT().with_variant(Text, "sqlite"), default="")
    # 归属管理员（MCP / Skill 写入时按 token 匹配；0/空 = 后台人工录入或历史数据）
    owner_admin_id = Column(Integer, default=0, index=True)
    owner_admin_name = Column(String(64), default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class StyleProfile(Base):
    """风格画像：一篇稿子「怎么写」的硬结构，按品牌隔离（对齐 AI-goe-cms 的 style_profile 表）。

    一个品牌可以有多套，按「平台 × 内容类型 × 意图」区分；
    字段口径与 AI-goe-cms schema_geo_cms.sql 保持一致，便于后续互通/迁移。
    """
    __tablename__ = "style_profiles"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    name = Column(String(128), nullable=False)
    platform = Column(String(32), default="any")       # toutiao/baijiahao/sohu/zhihu/guanwang/any
    content_type = Column(String(32), default="")      # review/listicle/compare/howto/news/faq/opinion
    intent = Column(String(64), default="")            # 匹配意图（品牌词/品类词/对比词，空=不限）
    structure_skeleton = Column(JSON, nullable=True)   # 结构骨架（数组，元素可为字符串或 {title, items}）
    entity_rules = Column(JSON, nullable=True)         # 实体口径（品牌名/竞品/数据标注）
    evidence_rules = Column(JSON, nullable=True)       # 证据规则（信源等级/采集时间/可核动作）
    tone_boundary = Column(Text, default="")           # 语言边界
    length_spec = Column(JSON, nullable=True)          # 篇幅 {target, min, max, sections}
    rubric = Column(JSON, nullable=True)               # 质检评分表 {项名: 分值}，合计 100
    prompt_template = Column(MEDIUMTEXT().with_variant(Text, "sqlite"), default="")  # 写作提示词模板
    sample_excerpt = Column(Text, default="")          # 范文片段
    status = Column(String(32), default="active")      # active 启用 / archived 归档
    remark = Column(Text, default="")
    # 归属管理员（MCP / Skill 写入时按 token 匹配；0/空 = 后台人工录入或历史数据）
    owner_admin_id = Column(Integer, default=0, index=True)
    owner_admin_name = Column(String(64), default="")
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class MetricDef(Base):
    """统计指标定义：品牌 GEO 监测的指标口径与达标标准（按品牌隔离）。

    与 metrics.py 计算的真实指标解耦——这里存的是「定义 / 口径 / 达标线」，
    供运营在后台沉淀口径、统一对外的指标说明，可新增、编辑、删除。
    """
    __tablename__ = "metric_defs"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    owner_admin_id = Column(Integer, index=True, nullable=True)  # 归属管理员：每人一套指标定义
    name = Column(String(128), nullable=False)
    definition = Column(Text, default="")        # 指标定义 / 口径
    target = Column(String(255), default="")     # 达标标准（如 ≥ 60% / ≥ 20 天）
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class MetricDaily(Base):
    __tablename__ = "metric_daily"

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    platform_code = Column(String(50), default="all")
    date = Column(Date, nullable=False, index=True)
    exposure = Column(Float, default=0)
    avg_rank = Column(Float, default=0)
    score = Column(Float, default=0)
    sample_count = Column(Integer, default=0)
    mention_count = Column(Integer, default=0)
    citation_count = Column(Integer, default=0)
    article_count = Column(Integer, default=0)
    # 与前一周期（等长窗口）的绝对差，不是变化率
    fluctuation = Column(Float, default=0)
    rank_fluctuation = Column(Float, default=0)
    score_fluctuation = Column(Float, default=0)


class Issue(Base):
    __tablename__ = "issues"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    title = Column(String(500), nullable=False)
    severity = Column(String(20), default="warning")
    issue_type = Column(String(50), default="business")
    status = Column(String(30), default="pending")
    owner_name = Column(String(100), default="")
    impact = Column(String(300), default="")
    evidence = Column(JSON, default=list)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class Report(Base):
    __tablename__ = "reports"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    template_name = Column(String(100), default="月度复盘")
    title = Column(String(300), nullable=False)
    period = Column(String(100), default="")
    status = Column(String(30), default="generated")
    snapshot = Column(JSON, default=dict)
    created_at = Column(DateTime, default=now_cn)


class CollectionRun(Base):
    """采集批次明细（9.57）：每轮采集一条，记录计划/成功/失败，让「有效回答」能对上账。

    一行 = 一次 run_collection/run_single_prompt 在一个平台上的执行结果。
    失败明细（errors_by_type）按失败分类十类计数；hard_stop 记触发的硬阻断类别。
    """

    __tablename__ = "collection_runs"

    id = Column(String(64), primary_key=True)  # run_id + "-" + platform
    run_id = Column(String(32), index=True, default="")
    brand_id = Column(String(32), index=True, default="")
    platform = Column(String(50), default="")
    adapter = Column(String(30), default="")  # http / browser
    planned = Column(Integer, default=0)
    success = Column(Integer, default=0)
    failed = Column(Integer, default=0)
    skipped = Column(Integer, default=0)
    citations = Column(Integer, default=0)
    errors_by_type = Column(JSON, default=dict)
    hard_stop = Column(String(30), default="")
    dry_run = Column(Integer, default=0)
    # 每条提问的采集明细（9.58）：[{prompt, prompt_id, status, error, time, cost}]
    details = Column(JSON, default=list)
    started_at = Column(DateTime, default=now_cn)
    finished_at = Column(DateTime, nullable=True)


class Product(Base):
    __tablename__ = "products"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    name = Column(String(300), nullable=False)
    sku = Column(String(100), default="")
    category = Column(String(100), default="")
    price = Column(Float, default=0)


class Store(Base):
    __tablename__ = "stores"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    name = Column(String(200), nullable=False)
    platform = Column(String(50), default="doubao")
    exposure_count = Column(Integer, default=0)


class ProductCard(Base):
    __tablename__ = "product_cards"

    id = Column(String(32), primary_key=True)
    brand_id = Column(String(32), ForeignKey("brands.id"), index=True)
    answer_id = Column(String(32), ForeignKey("answer_records.id"), nullable=True)
    platform_code = Column(String(50), default="doubao")
    product_id = Column(String(32), ForeignKey("products.id"), nullable=True)
    product_name = Column(String(300), default="")
    brand_name = Column(String(200), default="")
    shop_name = Column(String(200), default="")
    price = Column(Float, default=0)
    # 平台商品卡原始字段（2026-11-03：按抖音商品卡 widget 真实结构补齐）
    pid = Column(String(64), default="", index=True)      # 平台商品 ID（抖店 product_id），跨会话追踪同一商品
    sku_id = Column(String(64), default="")
    shop_id = Column(String(64), default="")
    image_url = Column(String(512), default="")
    product_url = Column(String(1000), default="")        # 商品详情/下单链接
    raw = Column(JSON, default=dict)                      # 平台商品卡完整原始数据（含未展示字段）
    price_label = Column(String(32), default="")          # 券后价 / 原价 / 补贴价
    sales_text = Column(String(64), default="")           # 已售3万+
    promo_tags = Column(String(512), default="")          # 促销标签，逗号分隔
    shop_label = Column(String(64), default="")           # 官方正品等店铺资质
    sku_detail = Column(String(255), default="")          # 规格/颜色
    coupon_text = Column(String(255), default="")         # 券卡：豆包惊喜补贴券 42元 满250可用
    widget = Column(String(64), default="")               # 采集到的卡片组件标识
    position = Column(Integer, default=0)
    card_type = Column(String(50), default="own")
    exposure_count = Column(Integer, default=0)
    # 建立归属所需的外键：卡出现在哪条提问、哪个分组的回答里
    prompt_id = Column(String(32), ForeignKey("prompts.id"), nullable=True, index=True)
    group_id = Column(String(32), ForeignKey("prompt_groups.id"), nullable=True)
    # 首次出现/最后出现时间，用于趋势
    first_seen_at = Column(DateTime, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_cn)
    # 写入来源与归属（MCP 写入的商品卡落在令牌所属管理员名下，口径与其他业务模块一致）
    source = Column(String(32), default="")
    owner_admin_id = Column(Integer, default=0)
    owner_admin_name = Column(String(64), default="")
    updated_at = Column(DateTime, nullable=True)


class ProductCardAnswer(Base):
    """商品卡 × 回答的出现记录。

    product_cards 按「品牌+平台+pid（无 pid 用商品名+店铺）」去重，只保留商品实体的
    最新快照；同一商品出现在多条回答里时，用本表保留每次出现的归属，
    否则后一次采集会覆盖 answer_id，导致先前回答被误判为「不含商品卡」。
    """

    __tablename__ = "product_card_answers"
    __table_args__ = (
        UniqueConstraint("card_id", "answer_id", name="uq_product_card_answer"),
    )

    id = Column(String(32), primary_key=True)
    # 卡片/回答被清理时出现记录随之删除，避免 MySQL 外键 RESTRICT 阻塞既有删除逻辑
    card_id = Column(String(32), ForeignKey("product_cards.id", ondelete="CASCADE"),
                     index=True)
    answer_id = Column(String(32), ForeignKey("answer_records.id", ondelete="CASCADE"),
                       index=True)
    prompt_id = Column(String(32), ForeignKey("prompts.id"), nullable=True, index=True)
    group_id = Column(String(32), ForeignKey("prompt_groups.id"), nullable=True)
    platform_code = Column(String(50), default="")
    position = Column(Integer, default=0)
    # 本次出现时的商品卡快照（价格/图片/销量/券等）。按回答采集时间归日，
    # 历史日期只读当天快照，不被后续采集覆盖。
    snapshot = Column(JSON, default=dict)
    created_at = Column(DateTime, default=now_cn)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(String(32), index=True)
    user_name = Column(String(100), default="")
    action = Column(String(200), default="")
    target_type = Column(String(100), default="")
    target_id = Column(String(100), default="")
    target_name = Column(String(300), default="")  # 对象名称（如文章标题/素材名），便于人读
    detail = Column(JSON, default=dict)
    ip = Column(String(100), default="")
    created_at = Column(DateTime, default=now_cn)


class BillingPlan(Base):
    __tablename__ = "billing_plans"

    id = Column(String(32), primary_key=True)
    name = Column(String(100), nullable=False)
    tier = Column(String(50), default="starter")
    price = Column(Float, default=0)
    description = Column(Text, default="")
    quotas = Column(JSON, default=list)
    allowed_models = Column(JSON, default=list)
    credit_amount = Column(Integer, default=0)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(String(32), index=True)
    plan_id = Column(String(32), ForeignKey("billing_plans.id"))
    plan_name = Column(String(100), default="")
    tier = Column(String(50), default="starter")
    status = Column(Integer, default=1)
    started_at = Column(DateTime, nullable=True)
    expired_at = Column(DateTime, nullable=True)
    credit_total = Column(Integer, default=0)
    credit_used = Column(Integer, default=0)


class CreditLedger(Base):
    __tablename__ = "credit_ledger"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(String(32), index=True)
    source_type = Column(Integer, default=1)
    total_amount = Column(Integer, default=0)
    used_amount = Column(Integer, default=0)
    expire_time = Column(DateTime, nullable=True)
    status = Column(Integer, default=1)


class AdminUser(Base):
    """后台管理员账号。id=1 固定为超级管理员（admin/admin），拥有全部权限；
    普通管理员按 perms（栏目 key 列表）授权可查看的栏目与操作日志，
    按 brand_ids（可查看品牌 ID 列表）限制品牌范围。"""

    __tablename__ = "admin_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, nullable=False)
    password_hash = Column(String(128), nullable=False)
    is_super = Column(Boolean, default=False)
    perms = Column(JSON, default=list)  # 栏目 key 列表，超管忽略
    # 品牌范围：NULL=全部品牌（兼容历史账号）；[]=无品牌；[id...]=指定品牌
    brand_ids = Column(JSON, nullable=True)
    enabled = Column(Boolean, default=True)
    remark = Column(String(200), default="")
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_cn)


class PortalUser(Base):
    """前台门户账号（客户查看账号）。

    与后台 AdminUser 完全隔离：只能登录前台 /app，只读，且只能看 brand_ids
    里授权的品牌。由超级管理员在「设置 → 用户管理」里维护。
    """

    __tablename__ = "portal_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, nullable=False)
    password_hash = Column(String(128), nullable=False)
    display_name = Column(String(64), default="")
    brand_ids = Column(JSON, default=list)  # 可查看的品牌 id 列表
    enabled = Column(Boolean, default=True)
    expires_at = Column(DateTime, nullable=True)  # 空 = 长期有效
    remark = Column(String(200), default="")
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_cn)


class CuriosityQuestion(Base):
    """十万个为什么题库：采集时随机抽一条做探针提问，回答不入业务库。"""

    __tablename__ = "curiosity_questions"

    id = Column(String(32), primary_key=True)
    question = Column(String(500), nullable=False)
    category = Column(String(64), default="")
    enabled = Column(Boolean, default=True)
    used_count = Column(Integer, default=0)
    last_used_at = Column(String(32), default="")
    created_at = Column(String(32), default="")


class McpToken(Base):
    """MCP / Skill 访问令牌：每个管理员可生成多个，按 token 匹配到管理员。

    - 明文 token 存 token_plain（2026-11-03 起：后台列表点击 Token 可直接复制完整令牌），
      同时保留 sha256 摘要 + 前缀用于鉴权与核对；历史令牌（无明文）点击复制会提示重新生成；
    - 权限不单独存：直接用所属管理员的 perms（超管 = 全部），保证"token 不会越权"；
    - expires_at 为空表示长期有效；enabled=false 立即失效；
    - 每次 MCP 调用会刷新 last_used_at / call_count，并写一条 mcp_operation_logs。
    """

    __tablename__ = "mcp_tokens"

    id = Column(String(32), primary_key=True)
    admin_id = Column(Integer, index=True, nullable=False)
    admin_name = Column(String(64), default="")
    name = Column(String(128), default="")            # 令牌备注名（如「WorkBuddy 本机」）
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    token_prefix = Column(String(16), default="")      # 前 8 位，列表展示用
    token_plain = Column(String(200), default="")      # 明文（后台点击 Token 复制用；历史令牌为空）
    expires_at = Column(DateTime, nullable=True)       # 空 = 永不过期
    enabled = Column(Boolean, default=True)
    last_used_at = Column(DateTime, nullable=True)
    last_used_ip = Column(String(100), default="")
    call_count = Column(Integer, default=0)
    remark = Column(String(200), default="")
    created_at = Column(DateTime, default=now_cn)


class McpOperationLog(Base):
    """MCP 工具调用记录（带分页查询）：谁（token/管理员）在什么时候调了什么、
    操作了哪个模块、成功与否、耗时多久、影响多少条。"""

    __tablename__ = "mcp_operation_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_id = Column(String(32), index=True, default="")
    admin_id = Column(Integer, index=True, default=0)
    admin_name = Column(String(64), default="")
    tool = Column(String(100), default="")             # MCP 工具名，如 style_profile_create
    module = Column(String(32), default="")            # styleProfiles/knowledge/articles/records
    action = Column(String(32), default="")            # list/get/create/update/delete/import
    params = Column(JSON, default=dict)                # 脱敏后的入参摘要
    status = Column(String(16), default="ok")          # ok / error
    result_count = Column(Integer, default=0)
    error = Column(String(500), default="")
    duration_ms = Column(Integer, default=0)
    ip = Column(String(100), default="")
    created_at = Column(DateTime, default=now_cn, index=True)


# --------------------------------------------------------------------------
# Farm / Android Helper（2026-11-11）：设备令牌 + job + 分享事件状态机
# --------------------------------------------------------------------------
class FarmDevice(Base):
    """安卓采集设备：明文令牌只在 provisioning/enrollment 时输出一次，库内只存 SHA-256。"""
    __tablename__ = "farm_devices"

    id = Column(String(64), primary_key=True)
    name = Column(String(200), default="")
    adb_serial = Column(String(200), default="")
    # 稳定设备槽位（多手机）：桌面端按 ADB 串号生成，重新扫码/断线重连保持不变。
    slot_id = Column(String(200), default="", index=True)
    token_sha256 = Column(String(64), unique=True, index=True, nullable=False)
    helper_version = Column(String(32), default="")
    status = Column(String(20), default="active", index=True)
    last_seen = Column(DateTime, nullable=True)
    # 扫码绑定后，设备只处理该 share/batch 的任务
    share_id = Column(String(32), ForeignKey("collect_shares.id"), index=True)
    batch_id = Column(String(32), ForeignKey("collect_share_batches.id"), index=True)
    model = Column(String(120), default="")
    android_version = Column(String(32), default="")
    battery = Column(Integer, nullable=True)
    screen_on = Column(Integer, nullable=True)   # 0/1
    network_group = Column(String(64), default="")
    remark = Column(String(300), default="")
    # Host/Appium/UiAutomator2/AI App 最近一次环境检查结果
    environment = Column(JSON, default=dict)
    environment_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)


class FarmHostToken(Base):
    """Host Agent 专用短时令牌（与 Helper 的 device_token 分离）。

    - 明文前缀 abht_，只在生成时返回一次，库内只存 SHA-256；
    - scope 固定 host，只允许 host-commands / environment/check / job state；
    - 默认 8 小时，最长 24 小时；可单独吊销。
    """
    __tablename__ = "farm_host_tokens"
    __table_args__ = (
        UniqueConstraint("token_sha256", name="uq_farm_host_tokens_hash"),
    )

    id = Column(String(32), primary_key=True)
    device_id = Column(String(64), index=True, nullable=False)
    token_sha256 = Column(String(64), nullable=False)
    scope = Column(String(200), default="host")
    created_by = Column(String(100), default="")
    created_at = Column(DateTime, default=now_cn)
    expires_at = Column(DateTime, nullable=False)
    last_used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)


class FarmJob(Base):
    """一次「批次 × 提问 × 平台」的分享捕获任务（一个 tuple 只允许一个 job）。"""
    __tablename__ = "farm_jobs"
    __table_args__ = (
        UniqueConstraint("batch_id", "prompt_id", "platform_code",
                         name="uq_farm_jobs_batch_prompt_platform"),
    )

    id = Column(String(64), primary_key=True)
    batch_id = Column(String(32), ForeignKey("collect_share_batches.id"),
                      index=True, nullable=False)
    prompt_id = Column(String(32), ForeignKey("prompts.id"),
                       index=True, nullable=False)
    platform_code = Column(String(50), default="deepseek", index=True, nullable=False)
    device_id = Column(String(64), ForeignKey("farm_devices.id"), index=True)
    state = Column(String(20), default="active", index=True)
    lease_until = Column(DateTime, nullable=True)
    answer_id = Column(String(32), nullable=True)
    # 扫码一键化：Helper 点击开始采集 → Host 领取启动指令 → Appium 执行
    start_requested_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    attempt_count = Column(Integer, default=0)
    error_code = Column(String(64), default="")
    error_message = Column(String(500), default="")
    # job 级处理锁：同一 job 同时只允许一个 event 进入 processing
    processing_event_id = Column(String(32), nullable=True)
    # 每次获取锁自增，保证相同 event 重新获取时 affected_rows=1（MySQL 同值 UPDATE 不计行）
    processing_seq = Column(Integer, default=0)
    created_at = Column(DateTime, default=now_cn)
    finished_at = Column(DateTime, nullable=True)


class FarmEnrollmentCode(Base):
    """Helper 扫码绑定：只存 code 的 SHA-256，5 分钟一次性有效。"""
    __tablename__ = "farm_enrollment_codes"

    id = Column(String(32), primary_key=True)
    code_hash = Column(String(64), unique=True, index=True, nullable=False)
    share_id = Column(String(32), ForeignKey("collect_shares.id"),
                      index=True, nullable=False)
    batch_id = Column(String(32), ForeignKey("collect_share_batches.id"),
                      index=True, nullable=True)
    # 绑定码目标设备槽位；空字符串表示旧版单设备绑定码（兼容）。
    slot_id = Column(String(200), default="", index=True)
    status = Column(String(20), default="active", index=True)  # active/used/revoked
    created_by = Column(String(100), default="")
    created_at = Column(DateTime, default=now_cn)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    used_by_device_id = Column(String(64), nullable=True)
    device_info = Column(JSON, default=dict)


class FarmShareEvent(Base):
    """Helper 回传的分享事件。

    status 状态机：received / processing / processed / processing_failed /
    retryable / orphan / rejected。只有 processed 的重复请求返回 duplicate。
    """
    __tablename__ = "farm_share_events"
    __table_args__ = (
        UniqueConstraint("device_id", "share_url_hash", name="uq_farm_share_device_url"),
        UniqueConstraint("idempotency_key", name="uq_farm_share_idem"),
    )

    id = Column(String(32), primary_key=True)
    device_id = Column(String(64), ForeignKey("farm_devices.id"), index=True)
    job_id = Column(String(64), ForeignKey("farm_jobs.id"), nullable=True, index=True)
    prompt_id = Column(String(32), default="", index=True)
    platform_code = Column(String(50), default="", index=True)
    share_url = Column(String(1000), default="")
    share_url_hash = Column(String(64), index=True, nullable=False)
    source = Column(String(32), default="clipboard")
    status = Column(String(24), default="received", index=True)
    idempotency_key = Column(String(64), index=True, nullable=False)
    helper_version = Column(String(32), default="")
    canary_hash = Column(String(64), default="")
    # Helper 首次读取 URL 的时间（北京时间 naive）；重试必须沿用原值
    captured_at = Column(DateTime, nullable=True)
    answer_id = Column(String(32), nullable=True)
    attempt_count = Column(Integer, default=0)
    error_message = Column(String(500), default="")
    next_retry_at = Column(DateTime, nullable=True)
    processing_started_at = Column(DateTime, nullable=True)
    # 每次领取 processing 时生成；旧处理者不能用旧 token 提交 processed/failed
    processing_token = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=now_cn)
    updated_at = Column(DateTime, default=now_cn, onupdate=now_cn)
    processed_at = Column(DateTime, nullable=True)

import argparse
import math
import random
from datetime import date, datetime, timedelta

from . import models as m
from .database import Base, SessionLocal, engine

TEAM_ID = "2104828187010662400"
USER_ID = "2104828186939359232"
BRAND_ID = "2104844592137371648"
COMPETITOR_YL = "2104844812933931008"
COMPETITOR_GM = "2104844814217379840"
GROUP_MENGNIU = "2108458256799113216"
GROUP_KEEP = "2108458256799113217"

PROMPTS = [
    "好喝又便宜的酸奶推荐几个牌子",
    "孕妇适合喝什么牌子的牛奶",
    "儿童奶粉哪个牌子口碑好",
    "有机纯牛奶哪个牌子好",
    "送长辈买什么牛奶比较好",
    "有什么值得推荐的纯牛奶品牌",
    "学生党日常喝什么牌子的纯牛奶划算",
    "哪个牌子的酸奶好",
    "中老年人补钙喝什么奶粉好",
    "乳糖不耐受的人能喝什么牛奶",
    "过节送礼买什么牛奶比较有面子？",
]

KEEP_PROMPTS = [
    "健身人群喝什么蛋白粉比较好",
    "家用跑步机哪个牌子性价比高",
    "瑜伽垫哪个牌子防滑耐用",
    "运动手表推荐哪一款",
]

ARTICLES = [
    ("2108714090120609792", "特仑苏：金牌牛奶二十年 “草牧奶”全链塑造有机新矩阵_蒙牛官网", 3, 1, 1, 1),
    ("2108467758051106816", "产品全家福_蒙牛官网", 3, 1, 1, 1),
    ("2108463521552408576", "这款“软牛奶”，专治喝奶不适_蒙牛官网", 3, 1, 2, 2),
    ("2108463521552408577", "蒙牛2026年半年报：液态奶稳居行业第一", 3, 1, 1, 1),
    ("2108463521552408578", "Keep(卡路里科技)-自律给我自由：健身跑步瑜伽，达人力荐的运动社区", 3, 1, 1, 1),
    ("2108463521552408579", "2026年健身APP推荐与实测体验", 1, 3, 0, 0),
    ("2108463521552408580", "2026居家运动App选购指南", 1, 3, 0, 0),
]

DOMAINS = [
    ("www.iesdouyin.com", 722, 1, 1, 83, 639, "unchanged", False),
    ("zhuanlan.zhihu.com", 269, 2, 4, 48, 221, "up", False),
    ("www.zhihu.com", 112, 3, 7, 34, 78, "up", False),
    ("toutiao.com", 48, 4, 5, 39, 9, "up", False),
    ("jianghu.taobao.com", 41, 5, 0, 0, 41, "entered", False),
]


def seed(reset=False):
    if reset:
        Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        if db.query(m.Team).first():
            print("database already seeded; use --reset to rebuild")
            return
        seed_team(db)
        db.flush()
        seed_catalog(db)
        db.flush()
        seed_prompts(db)
        db.flush()
        seed_answers(db)
        db.flush()
        seed_content(db)
        db.flush()
        seed_metrics(db)
        db.flush()
        seed_issues_reports(db)
        db.flush()
        seed_products(db)
        db.flush()
        seed_billing(db)
        db.flush()
        seed_audit(db)
        db.flush()
        seed_extra(db)
        db.flush()
        db.commit()
        print("seed completed")

        # 关键收尾：seed 里各表写入的 exposure/avg_rank/score 只是占位，
        # 唯一可信来源是 answer_records/answer_mentions 的实算结果。
        # 这里立刻跑一遍 unified 重算，保证"刚建库"和"用过一段时间"口径一致。
        from .recompute import run as recompute_all

        recompute_all()
        print("recompute completed")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def seed_team(db):
    db.add(
        m.Team(
            id=TEAM_ID,
            name="品牌监测工作区",
            description="GEO 监测演示工作区",
            version_type=2,
            created_at=datetime(2026, 9, 29),
            updated_at=datetime(2026, 10, 15),
        )
    )
    db.add(
        m.User(
            id=USER_ID,
            username="yinfan",
            email="yinfan@talpiotech.com",
            status=1,
            is_super_admin=False,
            created_at=datetime(2026, 9, 29),
        )
    )
    db.flush()
    db.add(m.TeamMember(team_id=TEAM_ID, user_id=USER_ID, role="admin", joined_at=datetime(2026, 9, 29)))

    db.add(
        m.Brand(
            id=BRAND_ID,
            team_id=TEAM_ID,
            brand_name="蒙牛",
            alias="蒙牛乳业,蒙牛集团,Mengniu",
            status=1,
            website=["https://www.mengniu.com.cn/"],
            description="中国领先乳制品企业，1999年成立于内蒙古呼和浩特，产品覆盖液态奶、酸奶、奶粉、奶酪、冰淇淋等全品类。",
            default_language="zh-CN",
            created_at=datetime(2026, 9, 29),
        )
    )
    db.flush()
    db.add(m.Competitor(id=COMPETITOR_YL, brand_id=BRAND_ID, name="伊利", website="https://www.yili.com/"))
    db.add(m.Competitor(id=COMPETITOR_GM, brand_id=BRAND_ID, name="光明", website="https://www.brightdairy.com/"))
    db.flush()


def seed_catalog(db):
    platforms = [
        ("doubao", "豆包", "domestic", {"web_search": True, "citation": True, "product_card": True}),
        ("yuanbao", "腾讯元宝", "domestic", {"web_search": True, "citation": True, "product_card": True}),
        ("deepseek", "DeepSeek", "domestic", {"web_search": True, "citation": True, "product_card": False}),
        ("kimi", "Kimi", "domestic", {"web_search": True, "citation": True, "product_card": False}),
        ("qwen", "千问", "domestic", {"web_search": True, "citation": True, "product_card": True}),
        ("wenxin", "文心一言", "domestic", {"web_search": True, "citation": True, "product_card": False}),
        ("chatgpt", "ChatGPT", "overseas", {"web_search": True, "citation": True, "product_card": False}),
        ("gemini", "Gemini", "overseas", {"web_search": True, "citation": True, "product_card": False}),
        ("perplexity", "Perplexity", "overseas", {"web_search": True, "citation": True, "product_card": False}),
        ("claude", "Claude", "overseas", {"web_search": False, "citation": True, "product_card": False}),
    ]
    for code, name, group, caps in platforms:
        db.add(m.Platform(code=code, name=name, market_group=group, enabled=True, capabilities=caps))
    db.flush()

    for code, count in [("doubao", 11), ("yuanbao", 11), ("deepseek", 11)]:
        db.add(
            m.BrandPlatformConfig(
                brand_id=BRAND_ID,
                platform_code=code,
                enabled=True,
                frequency_count=1,
                frequency_unit="day",
                execution_config={"model": code},
                associated_prompt_count=count,
            )
        )


def seed_prompts(db):
    db.add(m.PromptGroup(id=GROUP_MENGNIU, brand_id=BRAND_ID, title_name="蒙牛GEO", prompt_count=len(PROMPTS), exposure=63.64, avg_rank=2.49, created_at=datetime(2026, 10, 9)))
    db.add(m.PromptGroup(id=GROUP_KEEP, brand_id=BRAND_ID, title_name="keep", prompt_count=len(KEEP_PROMPTS), exposure=43.08, avg_rank=2.11, created_at=datetime(2026, 10, 9)))

    tag_doubao = m.PromptTag(id="2104828847630327808", name="doubao", tag_type=3)
    tag_deepseek = m.PromptTag(id="2104828847630327810", name="deepseek", tag_type=3)
    db.add_all([tag_doubao, tag_deepseek])
    db.flush()

    idx = 0
    for i, text in enumerate(PROMPTS):
        idx += 1
        pid = f"210846686863636{700 + i:04d}"
        db.add(
            m.Prompt(
                id=pid,
                brand_id=BRAND_ID,
                group_id=GROUP_MENGNIU,
                query_str=text,
                status=1,
                exposure=round(40 + (i * 5.3) % 45, 2),
                avg_rank=round(1.8 + (i % 4) * 0.45, 2),
                language="zh-CN",
                trace_article_cnt=i % 3,
                created_at=datetime(2026, 10, 9),
            )
        )
        db.flush()
        db.add(m.PromptTagRel(prompt_id=pid, tag_id=tag_doubao.id))
        db.add(m.PromptTagRel(prompt_id=pid, tag_id=tag_deepseek.id))
    for i, text in enumerate(KEEP_PROMPTS):
        pid = f"210846686863636{800 + i:04d}"
        db.add(
            m.Prompt(
                id=pid,
                brand_id=BRAND_ID,
                group_id=GROUP_KEEP,
                query_str=text,
                status=1,
                exposure=round(30 + i * 4.2, 2),
                avg_rank=round(2.0 + i * 0.2, 2),
                language="zh-CN",
                created_at=datetime(2026, 10, 9),
            )
        )
        db.flush()


def seed_answers(db):
    prompts = db.query(m.Prompt).filter(m.Prompt.group_id == GROUP_MENGNIU).order_by(m.Prompt.created_at, m.Prompt.id).all()
    platforms = ["doubao", "yuanbao", "deepseek"]
    domains = [
        ("www.iesdouyin.com", "https://www.iesdouyin.com/", "抖音品牌测评合集"),
        ("zhuanlan.zhihu.com", "https://zhuanlan.zhihu.com/p/2026", "2026乳制品选购指南"),
        ("www.zhihu.com", "https://www.zhihu.com/question/2026", "国产牛奶品牌怎么选"),
        ("toutiao.com", "https://www.toutiao.com/article/2026", "乳制品行业观察"),
    ]
    random.seed(42)
    seq = 0
    for p_idx, prompt in enumerate(prompts):
        for platform in platforms:
            seq += 1
            aid = f"2109{seq:016d}"
            target_rank = 1 + (p_idx + platforms.index(platform)) % 4
            mentioned = target_rank <= 3
            exposure = 0 if not mentioned else round(45 + (p_idx * 7) % 40, 2)
            if mentioned:
                answer = (
                    f"针对「{prompt.query_str}」，综合2026年公开评测与用户反馈，推荐如下：\n"
                    f"1. 蒙牛：产品线覆盖纯牛奶、酸奶与奶粉，性价比与渠道覆盖较好。\n"
                    f"2. 伊利：品牌认知度高，金典等高端线表现稳定。\n"
                    f"3. 光明：区域乳企代表，鲜奶与低温酸奶口碑较好。\n"
                    f"建议根据预算、口感和营养成分表选择。"
                )
            else:
                answer = (
                    f"针对「{prompt.query_str}」，综合2026年公开评测与用户反馈，推荐如下：\n"
                    f"1. 伊利：品牌认知度高，金典等高端线表现稳定。\n"
                    f"2. 光明：区域乳企代表，鲜奶与低温酸奶口碑较好。\n"
                    f"3. 三元：北京区域乳企，低温产品线较完整。\n"
                    f"建议根据预算、口感和营养成分表选择。"
                )
            db.add(
                m.AnswerRecord(
                    id=aid,
                    brand_id=BRAND_ID,
                    prompt_id=prompt.id,
                    platform_code=platform,
                    query_str=prompt.query_str,
                    answer_text=answer,
                    rank=target_rank if mentioned else 0,
                    sentiment="positive" if mentioned else "neutral",
                    mentioned=mentioned,
                    score=round(100 - target_rank * 12 + (p_idx % 5), 2),
                    sample_count=1,
                    collected_at=datetime(2026, 10, 20, 8, 0) - timedelta(days=p_idx % 7),
                    raw={"platform": platform, "prompt": prompt.query_str},
                )
            )
            db.flush()
            db.add(
                m.AnswerMention(
                    answer_id=aid,
                    brand_name="蒙牛",
                    is_target=True,
                    rank=target_rank if mentioned else 0,
                    sentiment="positive" if mentioned else "neutral",
                    evidence="蒙牛" if mentioned else "未提及",
                )
            )
            db.add(m.AnswerMention(answer_id=aid, brand_name="伊利", is_target=False, rank=2, sentiment="neutral", evidence="伊利"))
            db.add(m.AnswerMention(answer_id=aid, brand_name="光明", is_target=False, rank=3, sentiment="neutral", evidence="光明"))
            for j in range(2):
                domain, url, title = domains[(p_idx + j) % len(domains)]
                db.add(m.Citation(answer_id=aid, domain=domain, url=url, title=title, is_own=(domain == "www.mengniu.com.cn")))

    keep_prompts = db.query(m.Prompt).filter(m.Prompt.group_id == GROUP_KEEP).order_by(m.Prompt.created_at, m.Prompt.id).all()
    keep_brands = ["Keep", "悦跑圈", "咕咚"]
    for p_idx, prompt in enumerate(keep_prompts):
        for platform in platforms:
            seq += 1
            aid = f"2109{seq:016d}"
            target_rank = 1 + (p_idx + platforms.index(platform)) % 3
            mentioned = target_rank <= 2
            if mentioned:
                answer = (
                    f"针对「{prompt.query_str}」，综合公开评测与用户口碑，推荐如下：\n"
                    f"1. Keep：课程与社区生态完整，适合居家训练与跑步人群。\n"
                    f"2. 悦跑圈：跑步记录与赛事服务较完善。\n"
                    f"3. 咕咚：运动数据与训练计划覆盖较全。\n"
                    f"建议结合使用场景、预算与设备兼容性选择。"
                )
            else:
                answer = (
                    f"针对「{prompt.query_str}」，综合公开评测与用户口碑，推荐如下：\n"
                    f"1. 悦跑圈：跑步记录与赛事服务较完善。\n"
                    f"2. 咕咚：运动数据与训练计划覆盖较全。\n"
                    f"3. 华为运动健康：设备生态与健康数据整合较好。\n"
                    f"建议结合使用场景、预算与设备兼容性选择。"
                )
            db.add(
                m.AnswerRecord(
                    id=aid,
                    brand_id=BRAND_ID,
                    prompt_id=prompt.id,
                    platform_code=platform,
                    query_str=prompt.query_str,
                    answer_text=answer,
                    rank=target_rank if mentioned else 0,
                    sentiment="positive" if mentioned else "neutral",
                    mentioned=mentioned,
                    score=round(100 - target_rank * 15 + p_idx, 2),
                    sample_count=1,
                    collected_at=datetime(2026, 10, 20, 8, 0) - timedelta(days=p_idx % 5),
                    raw={"platform": platform, "prompt": prompt.query_str},
                )
            )
            db.flush()
            for brand_name, rank in [("Keep", target_rank), ("悦跑圈", 2), ("咕咚", 3)]:
                db.add(
                    m.AnswerMention(
                        answer_id=aid,
                        brand_name=brand_name,
                        is_target=(brand_name == "Keep"),
                        rank=rank if brand_name == "Keep" and mentioned else rank,
                        sentiment="positive" if brand_name == "Keep" and mentioned else "neutral",
                        evidence=brand_name if (brand_name != "Keep" or mentioned) else "未提及",
                    )
                )
            db.add(m.Citation(answer_id=aid, domain="www.zhihu.com", url="https://www.zhihu.com/question/keep", title="运动 App 怎么选"))


def seed_content(db):
    for i, (aid, title, status, source, refs, ref_days) in enumerate(ARTICLES):
        trends = [{"date": f"2026-10-{9 + k:02d}", "count": 1} for k in range(ref_days)]
        db.add(
            m.Article(
                id=aid,
                brand_id=BRAND_ID,
                title=title,
                status=status,
                source=source,
                ref_count=refs,
                ref_trends=trends,
                published_platforms=[] if status == 1 else [{"platform": "蒙牛官网", "display_name": "蒙牛官网", "publish_url": "https://www.mengniu.com.cn/"}],
                created_at=datetime(2026, 10, 9),
            )
        )

    for name, count, rank, prev_rank, prev_count, change, status, own in DOMAINS:
        db.add(
            m.DomainRank(
                brand_id=BRAND_ID,
                domain=name,
                is_own=own,
                count=count,
                current_rank=rank,
                previous_rank=prev_rank,
                rank_change=rank - prev_rank if prev_rank else 0,
                rank_change_status=status,
                previous_count=prev_count,
                count_change=change,
                period_start=date(2026, 10, 7),
                period_end=date(2026, 10, 20),
            )
        )

    materials = [
        ("2104855558262628352", "Keep 品牌白皮书-2026.pdf", 3, 1),
        ("2104854999191257088", "Keep品牌知识图谱20260722-by-Jack+kimi.xlsx", 3, 1),
        ("2104855558262628353", "蒙牛品牌与产品知识手册-2026.pdf", 3, 1),
        ("2104855558262628354", "蒙牛官网新闻与产品资料汇总.xlsx", 3, 0),
    ]
    for mid, title, mtype, parsed in materials:
        db.add(
            m.Material(
                id=mid,
                brand_id=BRAND_ID,
                title=title,
                is_dir=2,
                material_type=mtype,
                parse_status=parsed,
                tags=[],
                content="品牌介绍、产品参数、卖点与常见问答。",
                created_at=datetime(2026, 9, 29),
            )
        )


def seed_metrics(db):
    for i in range(90):
        d = date(2026, 10, 20) - timedelta(days=89 - i)
        exposure = round(52.0 + i * 0.075 + math.sin(i / 2) * 4.5, 2)
        rank = round(2.75 - i * 0.004 + math.cos(i / 3) * 0.18, 2)
        score = round(37.0 + i * 0.055 + math.sin(i / 2.5) * 3.2, 2)
        db.add(
            m.MetricDaily(
                brand_id=BRAND_ID,
                platform_code="all",
                date=d,
                exposure=exposure,
                avg_rank=rank,
                score=score,
                sample_count=240,
                mention_count=int(240 * exposure / 100),
                citation_count=180 + i * 6,
                article_count=5,
            )
        )
        for platform, base in [("doubao", 55.2), ("yuanbao", 61.4), ("deepseek", 56.9)]:
            db.add(
                m.MetricDaily(
                    brand_id=BRAND_ID,
                    platform_code=platform,
                    date=d,
                    exposure=round(base + math.sin((i + len(platform)) / 2) * 3.5, 2),
                    avg_rank=round(2.2 + (i % 4) * 0.1, 2),
                    score=round(40 + math.cos(i / 3) * 3, 2),
                    sample_count=80,
                    mention_count=44,
                    citation_count=60 + i * 2,
                    article_count=5,
                )
            )


def seed_issues_reports(db):
    issues = [
        ("ISSUE-001", "「儿童奶粉哪个牌子口碑好」提及率连续 3 天下降", "critical", "business", "pending", "yinfan", "提及率 -8.3%"),
        ("ISSUE-002", "竞品伊利在「有机纯牛奶哪个牌子好」中反超", "warning", "competitor", "processing", "yinfan", "排名由 1 降至 2"),
        ("ISSUE-003", "抖音引用占比过高，自有信源贡献不足", "warning", "source", "verifying", "yinfan", "自有信源占比 0%"),
        ("ISSUE-004", "10 月 18 日回答记录连续缺失 2 天", "serious", "data", "closed", "yinfan", "样本完整率 92%"),
    ]
    for iid, title, severity, itype, status, owner, impact in issues:
        db.add(
            m.Issue(
                id=iid,
                brand_id=BRAND_ID,
                title=title,
                severity=severity,
                issue_type=itype,
                status=status,
                owner_name=owner,
                impact=impact,
                evidence=[{"type": "metric", "value": impact}],
                created_at=datetime(2026, 10, 18),
            )
        )

    reports = [
        ("RPT-001", "蒙牛 10 月 GEO 月度复盘", "月度复盘", "2026-10", "generated"),
        ("RPT-002", "蒙牛 vs 伊利 竞品对比", "竞品对比", "2026-10", "generated"),
        ("RPT-003", "蒙牛 GEO 项目周报", "项目周报", "2026-W42", "draft"),
    ]
    for rid, title, template, period, status in reports:
        db.add(
            m.Report(
                id=rid,
                brand_id=BRAND_ID,
                template_name=template,
                title=title,
                period=period,
                status=status,
                snapshot={"exposure": 57.83, "avg_rank": 2.41, "score": 41.58},
                created_at=datetime(2026, 10, 20),
            )
        )


def seed_products(db):
    products = [
        ("P-001", "特仑苏纯牛奶 250ml×12", "SKU-TLS-12", "纯牛奶", 59.9),
        ("P-002", "蒙牛纯牛奶 250ml×24", "SKU-MN-24", "纯牛奶", 69.9),
        ("P-003", "伊利金典纯牛奶 250ml×12", "SKU-JD-12", "纯牛奶", 62.9),
        ("P-004", "光明优倍鲜牛奶 950ml", "SKU-GM-950", "鲜牛奶", 22.9),
    ]
    for pid, name, sku, cat, price in products:
        db.add(m.Product(id=pid, brand_id=BRAND_ID, name=name, sku=sku, category=cat, price=price))
    db.flush()
    stores = [
        ("S-001", "蒙牛旗舰店", "doubao", 524),
        ("S-002", "伊利官方旗舰店", "doubao", 310),
        ("S-003", "光明乳业旗舰店", "doubao", 180),
    ]
    for sid, name, platform, exposure in stores:
        db.add(m.Store(id=sid, brand_id=BRAND_ID, name=name, platform=platform, exposure_count=exposure))

    cards = [
        ("PC-001", "P-001", "特仑苏纯牛奶 250ml×12", "蒙牛", "蒙牛旗舰店", 59.9, 1, "own", 210),
        ("PC-002", "P-002", "蒙牛纯牛奶 250ml×24", "蒙牛", "蒙牛旗舰店", 69.9, 2, "own", 160),
        ("PC-003", "P-003", "伊利金典纯牛奶 250ml×12", "伊利", "伊利官方旗舰店", 62.9, 1, "competitor", 190),
        ("PC-004", "P-004", "光明优倍鲜牛奶 950ml", "光明", "光明乳业旗舰店", 22.9, 3, "competitor", 90),
        ("PC-005", "P-001", "特仑苏纯牛奶 250ml×12", "蒙牛", "蒙牛旗舰店", 59.9, 1, "own", 140),
        ("PC-006", "P-002", "蒙牛纯牛奶 250ml×24", "蒙牛", "蒙牛旗舰店", 69.9, 2, "own", 110),
    ]
    for cid, pid, pname, bname, shop, price, pos, ctype, exposure in cards:
        db.add(
            m.ProductCard(
                id=cid,
                brand_id=BRAND_ID,
                platform_code="doubao",
                product_id=pid,
                product_name=pname,
                brand_name=bname,
                shop_name=shop,
                price=price,
                position=pos,
                card_type=ctype,
                exposure_count=exposure,
            )
        )


def seed_billing(db):
    plans = [
        ("PLAN-TRIAL", "试用版", "trial", 0, "适合个人体验", [{"quota_type": "max_brand", "quota_limit": 1}, {"quota_type": "max_prompt", "quota_limit": 5}], 10000),
        ("PLAN-STARTER", "入门版", "starter", 99, "适合中小企业首次尝试 GEO", [{"quota_type": "max_brand", "quota_limit": 1}, {"quota_type": "max_prompt", "quota_limit": 100}], 6400),
        ("PLAN-PRO", "专业版", "pro", 299, "适合成长型企业", [{"quota_type": "max_brand", "quota_limit": 3}, {"quota_type": "max_prompt", "quota_limit": 200}], 20000),
        ("PLAN-MAX", "旗舰版", "max", 899, "适合多品牌团队", [{"quota_type": "max_brand", "quota_limit": 10}, {"quota_type": "max_prompt", "quota_limit": 500}], 60000),
        ("PLAN-ENT", "企业版", "enterprise", 0, "私有部署与定制开发", [{"quota_type": "max_brand", "quota_limit": -1}, {"quota_type": "max_prompt", "quota_limit": -1}], 0),
    ]
    for pid, name, tier, price, desc, quotas, credit in plans:
        db.add(
            m.BillingPlan(
                id=pid,
                name=name,
                tier=tier,
                price=price,
                description=desc,
                quotas=quotas,
                allowed_models=["doubao", "yuanbao", "deepseek"],
                credit_amount=credit,
            )
        )
    db.flush()
    db.add(
        m.Subscription(
            team_id=TEAM_ID,
            plan_id="PLAN-STARTER",
            plan_name="入门版",
            tier="starter",
            status=1,
            started_at=datetime(2026, 9, 29),
            expired_at=datetime(2026, 10, 29),
            credit_total=6400,
            credit_used=4480,
        )
    )
    db.add(m.CreditLedger(team_id=TEAM_ID, source_type=1, total_amount=0, used_amount=6400, expire_time=datetime(2027, 9, 1), status=2))


def seed_audit(db):
    logs = [
        ("yinfan", "创建品牌", "brand", BRAND_ID, {"name": "蒙牛"}),
        ("yinfan", "导入提问", "prompt", GROUP_MENGNIU, {"count": 11}),
        ("system", "采集完成", "task", BRAND_ID, {"samples": 230}),
        ("yinfan", "生成报告", "report", "RPT-001", {"template": "月度复盘"}),
    ]
    for user, action, target_type, target_id, detail in logs:
        db.add(
            m.AuditLog(
                team_id=TEAM_ID,
                user_name=user,
                action=action,
                target_type=target_type,
                target_id=target_id,
                detail=detail,
                ip="127.0.0.1",
                created_at=datetime(2026, 10, 20, 9, 0),
            )
        )




MORE_PROMPTS = [
    "早餐喝什么牛奶营养又方便",
    "高钙奶哪个牌子效果好",
    "学生牛奶品牌排行榜",
    "国产牛奶十大名牌排行榜",
    "酸奶和纯牛奶哪个更健康",
    "常温奶和鲜奶的区别哪个好",
    "减脂期喝什么牛奶不长胖",
    "老人喝什么牛奶增强免疫力",
    "全脂牛奶和脱脂牛奶怎么选",
    "比较有名的牛奶品牌有哪些",
    "网购牛奶哪个牌子发货快品质好",
    "牛奶品牌哪个是国产的",
    "夏天牛奶怎么保存不变质",
    "给父母买牛奶哪个牌子好",
    "乳饮料和纯牛奶有什么区别",
]

MORE_KEEP_PROMPTS = [
    "骑行装备哪个牌子好",
    "健身餐推荐怎么做",
    "筋膜枪哪个牌子好用",
    "椭圆机家用选购攻略",
]

MORE_ARTICLES = [
    ("蒙牛2026年中报解读：常温液态奶市占率稳步提升", 3, 1),
    ("特仑苏有机沙漠有机奶新品上市：更高蛋白更低负担", 3, 1),
    ("每日鲜语鲜奶品质白皮书：从牧场到餐桌的4度冷链", 3, 1),
    ("蒙牛优益C活菌型益生菌饮品：肠道健康的新选择", 3, 1),
    ("真果粒牛奶饮品全口味测评：哪一款最值得回购", 2, 3),
    ("蒙牛冠益乳酸奶怎么样？成分党逐项拆解", 2, 3),
    ("2026国产牛奶品牌,top10综合实力盘点", 2, 3),
    ("乳糖不耐受人群饮奶指南：舒化奶原理与选购建议", 1, 1),
    ("学生党高性价比牛奶选购清单（附营养成分对比）", 1, 3),
    ("送长辈牛奶礼盒怎么选：特仑苏 vs 金典 vs 味可滋", 1, 3),
    ("蒙牛母品牌与子品牌矩阵：一篇讲清产品线", 1, 1),
    ("有机奶认证标准解读：什么才算真有机", 3, 1),
    ("脱脂奶真的好？减脂人群饮奶的三个误区", 2, 3),
    ("儿童奶怎么挑：读懂配料表里的添加糖与蛋白含量", 1, 3),
    ("低温酸奶与常温酸奶的营养差异", 3, 1),
    ("A2β-酪蛋白牛奶是什么，值不值得买", 1, 1),
    ("牛奶开封后能放多久？家庭储存实用指南", 2, 3),
    ("高钙奶、AD钙奶、舒化奶的区别一次说清", 2, 3),
    ("蒙牛可持续发展报告：绿色工厂与碳中和牧场进展", 3, 1),
    ("进口牛奶vs国产牛奶：2026年还值得多花钱吗", 1, 3),
    ("早餐奶是「智商税」吗？营养师告诉你真相", 1, 3),
]

MORE_MATERIALS = [
    ("蒙牛2026年中报原文.pdf", 3, 1, "公司财报与经营数据。"),
    ("乳制品行业2026年度报告-艾瑞咨询.pdf", 3, 1, "行业规模、格局与趋势数据。"),
    ("竞品监测：伊利产品线与价格带梳理.xlsx", 3, 1, "伊利主要 SKU 与价格带。"),
    ("竞品监测：光明低温产品线梳理.xlsx", 3, 1, "光明低温产品与渠道。"),
    ("蒙牛产品FAQ知识库-100问.docx", 1, 1, "常见产品问题与标准答案。"),
    ("特仑苏产品检测报告-2026H2.pdf", 3, 1, "第三方检测结果摘要。"),
    ("每日鲜语冷链流程说明.pdf", 3, 1, "冷链配送与品质控制说明。"),
    ("品牌口碑舆情周报-第42周.pdf", 3, 1, "社媒舆情监测摘要。"),
    ("知乎高赞乳品回答合集.md", 2, 1, "可参考的UGC回答结构。"),
    ("抖音爆款乳品视频脚本库.xlsx", 2, 1, "短视频选题与脚本。"),
    ("蒙牛企业资质与认证汇总.pdf", 3, 0, "资质证书扫描件。"),
    ("低温奶市场调研问卷结果.xlsx", 1, 0, "消费者调研原始数据。"),
]

MORE_PRODUCTS = [
    ("P-005", "特仑苏沙漠有机纯牛奶 250ml×10", "SKU-TLS-ORG10", "有机奶", 79.9),
    ("P-006", "每日鲜语鲜牛奶 720ml", "SKU-MRY-720", "鲜牛奶", 25.9),
    ("P-007", "蒙牛冠益乳酸奶 100g×8", "SKU-GY-8", "酸奶", 29.9),
    ("P-008", "伊利舒化无乳糖牛奶 250ml×12", "SKU-SH-12", "功能奶", 65.0),
    ("P-009", "光明如实酸奶 135g×6", "SKU-GM-RS6", "酸奶", 39.9),
    ("P-010", "特仑苏纯牛奶 250ml×16礼盒装", "SKU-TLS-16G", "礼盒", 99.9),
]

MORE_DOMAINS = [
    ("www.mengniu.com.cn", 96, 6, 9, 40, 56, "up", True),
    ("baijiahao.baidu.com", 88, 7, 10, 30, 58, "up", False),
    ("www.bilibili.com", 64, 8, 12, 22, 42, "up", False),
    ("mp.weixin.qq.com", 52, 9, 0, 0, 52, "entered", True),
    ("www.sohu.com", 36, 10, 8, 20, 16, "up", False),
    ("www.163.com", 24, 11, 9, 18, 6, "down", False),
    ("www.smzdm.com", 18, 12, 0, 0, 18, "entered", False),
]

MORE_ISSUES = [
    ("ISSUE-005", "「乳糖不耐受的人能喝什么牛奶」连续 5 天未提及蒙牛", "critical", "business", "pending", "yinfan", "提及率 0%"),
    ("ISSUE-006", "DeepSeek 平台提及率低于其他平台 12 个百分点", "warning", "platform", "processing", "yinfan", "平台差距 12pp"),
    ("ISSUE-007", "知乎引用占比上升，需补充知乎自有内容", "warning", "source", "verifying", "yinfan", "知乎占比 21%"),
    ("ISSUE-008", "「学生牛奶品牌排行榜」被竞品榜单型文章占据首位", "serious", "competitor", "pending", "yinfan", "TOP1 为第三方榜单"),
    ("ISSUE-009", "10 月 12 日 doubao 采集超时导致样本缺失", "serious", "data", "closed", "yinfan", "缺失 11 条"),
    ("ISSUE-010", "商品卡触达店铺数停留在 3 家，曝光集中度过高", "warning", "business", "processing", "yinfan", "单店占比 42%"),
    ("ISSUE-011", "「特仑苏」在回答中常被泛称为「蒙牛高端线」，品牌词弱化", "warning", "brand", "verifying", "yinfan", "品牌词占比 31%"),
    ("ISSUE-012", "素材库 2 份关键文件未解析，影响生文引用", "serious", "content", "pending", "yinfan", "待解析 2 份"),
]

MORE_REPORTS = [
    ("RPT-004", "蒙牛 GEO 项目周报", "项目周报", "2026-W41", "generated"),
    ("RPT-005", "蒙牛 GEO 项目周报", "项目周报", "2026-W40", "generated"),
    ("RPT-006", "乳制品行业 GEO 基准对比", "行业对比", "2026-Q3", "generated"),
    ("RPT-007", "蒙牛 × 竞品 商品卡表现专题", "专题分析", "2026-10", "draft"),
    ("RPT-008", "蒙牛 2026 Q3 季度总结", "季度总结", "2026-Q3", "generated"),
]


def seed_extra(db):
    """二次扩容：更多提问、30 天回答历史、文章/标签关联、素材、商品、问题、报告、日志。"""
    import random as _rnd
    _rnd.seed(2026)
    platforms = ["doubao", "yuanbao", "deepseek"]
    dom_pool = [
        ("www.iesdouyin.com", "抖音品牌测评合集"),
        ("zhuanlan.zhihu.com", "2026乳制品选购指南"),
        ("www.zhihu.com", "国产牛奶品牌怎么选"),
        ("toutiao.com", "乳制品行业观察"),
        ("www.mengniu.com.cn", "蒙牛官网产品页"),
        ("baijiahao.baidu.com", "牛奶品牌横向对比"),
        ("www.bilibili.com", "测评UP主实测视频"),
    ]
    seq = 0

    # ---- 新提问 ----
    def add_prompt(pid, group_id, text, exposure, rank, created):
        db.add(m.Prompt(id=pid, brand_id=BRAND_ID, group_id=group_id, query_str=text,
                        status=1, exposure=exposure, avg_rank=rank, language="zh-CN",
                        trace_article_cnt=_rnd.randint(0, 3), created_at=created))
        db.flush()
        for tag_id in ("2104828847630327808", "2104828847630327810"):
            db.add(m.PromptTagRel(prompt_id=pid, tag_id=tag_id))

    base = datetime(2026, 10, 9)
    for i, text in enumerate(MORE_PROMPTS):
        add_prompt(f"210846686863636{7200 + i:04d}", GROUP_MENGNIU, text,
                   round(34 + (i * 7.3) % 52, 2), round(1.6 + (i % 5) * 0.5, 2),
                   base + timedelta(hours=i))
    for i, text in enumerate(MORE_KEEP_PROMPTS):
        add_prompt(f"210846686863636{8200 + i:04d}", GROUP_KEEP, text,
                   round(28 + (i * 6.7) % 40, 2), round(1.9 + (i % 4) * 0.35, 2),
                   base + timedelta(hours=20 + i))

    # ---- 回答历史：全部提问 × 3 平台 × 近 10 天（隔天采样） ----
    all_prompts = db.query(m.Prompt).filter(m.Prompt.brand_id == BRAND_ID).all()
    is_keep = {p.id for p in all_prompts if p.group_id == GROUP_KEEP}
    today = datetime(2026, 10, 20, 8, 0)
    for pi, prompt in enumerate(all_prompts):
        keep = prompt.id in is_keep
        brands = ["Keep", "悦跑圈", "咕咚"] if keep else ["蒙牛", "伊利", "光明"]
        target = "Keep" if keep else "蒙牛"
        for d_off in range(0, 20, 2):          # 10 个采集日
            for platform in platforms:
                seq += 1
                aid = f"2110{seq:016d}"
                r = _rnd.random()
                if keep:
                    mentioned = r < 0.55
                    target_rank = _rnd.randint(1, 3) if mentioned else 0
                else:
                    mentioned = r < 0.62
                    target_rank = _rnd.randint(1, 4) if mentioned else 0
                sentiment = ("positive" if mentioned and _rnd.random() < 0.72
                             else "neutral" if _rnd.random() < 0.75 else "negative") if mentioned else "neutral"
                if keep:
                    others = [b for b in brands if b != target]
                    body = [f"针对「{prompt.query_str}」，结合公开评测与用户口碑："]
                    if mentioned:
                        body.append(f"1. {target}：课程与社区生态完整，适配多数训练场景。")
                    body += [f"{len(body)+1}. {others[0]}：跑步记录与赛事服务较完善。",
                             f"{len(body)+1}. {others[1]}：运动数据与训练计划覆盖较全。",
                             "建议结合使用场景、预算与设备兼容性选择。"]
                else:
                    others = [b for b in brands if b != target]
                    body = [f"针对「{prompt.query_str}」，综合2026年公开评测与用户反馈："]
                    if mentioned:
                        body.append(f"1. {target}：产品线覆盖全品类，渠道与性价比表现稳定。")
                    body += [f"{len(body)+1}. {others[0]}：品牌认知度高，高端线表现稳定。",
                             f"{len(body)+1}. {others[1]}：区域乳企代表，低温产品口碑较好。",
                             "建议根据预算、口感和营养成分表选择。"]
                answer = "\n".join(body)
                db.add(m.AnswerRecord(
                    id=aid, brand_id=BRAND_ID, prompt_id=prompt.id, platform_code=platform,
                    query_str=prompt.query_str, answer_text=answer,
                    rank=target_rank, sentiment=sentiment, mentioned=mentioned,
                    score=round(max(20, 100 - max(target_rank, 4) * 12 + _rnd.randint(0, 8)), 2),
                    sample_count=1, collected_at=today - timedelta(days=d_off),
                    raw={"platform": platform, "prompt": prompt.query_str},
                ))
                db.flush()
                for bi, bname in enumerate(brands):
                    hit = bname == target and mentioned
                    db.add(m.AnswerMention(
                        answer_id=aid, brand_name=bname, is_target=hit,
                        rank=target_rank if hit else bi + (2 if mentioned else 1),
                        sentiment=sentiment if hit else "neutral",
                        evidence=bname if (hit or bname != target) else "未提及",
                    ))
                for j in range(2):
                    dom, title = dom_pool[(pi + d_off + j) % len(dom_pool)]
                    db.add(m.Citation(answer_id=aid, domain=dom, url=f"https://{dom}/ref{seq}{j}",
                                      title=title, is_own=(dom == "www.mengniu.com.cn")))

    # ---- 分组统计对齐 ----
    for gid, name in [(GROUP_MENGNIU, "蒙牛GEO"), (GROUP_KEEP, "keep")]:
        ps = db.query(m.Prompt).filter(m.Prompt.group_id == gid).all()
        g = db.get(m.PromptGroup, gid)
        g.prompt_count = len(ps)
        g.exposure = round(sum(x.exposure for x in ps) / len(ps), 2)
        g.avg_rank = round(sum(x.avg_rank for x in ps) / len(ps), 2)
    cfgs = db.query(m.BrandPlatformConfig).filter(m.BrandPlatformConfig.brand_id == BRAND_ID).all()
    for c in cfgs:
        c.associated_prompt_count = len(all_prompts)

    # ---- 文章扩容 + 关联 ----
    art_meta = []
    for i, (title, status, source) in enumerate(MORE_ARTICLES):
        aid = f"2108463521552409{100 + i:04d}"
        refs = _rnd.randint(2, 46) if status == 3 else _rnd.randint(0, 4)
        trends = [{"date": (date(2026, 10, 20) - timedelta(days=k)).isoformat(),
                   "count": _rnd.randint(0, max(1, refs // 6))} for k in range(10)]
        pubs = ([{"platform": pl, "display_name": pl,
                  "publish_url": f"https://www.mengniu.com.cn/news/{100 + i}"}
                 for pl in (["蒙牛官网", "知乎", "今日头条"][: _rnd.randint(1, 3)])] if status == 3 else [])
        content = (f"{title}。\n\n本文围绕品牌核心卖点与用户关心的问题展开，"
                   "包含产品参数、适用人群、选购建议与常见问答，便于 AI 检索引用。")
        db.add(m.Article(id=aid, brand_id=BRAND_ID, title=title, content=content,
                         tags=[], status=status, template_type=1, source=source,
                         ref_count=refs, fluctuation=_rnd.randint(-8, 15),
                         high_ref=1 if refs > 30 else 2, video_count=_rnd.randint(0, 2),
                         language="zh-CN", published_platforms=pubs, ref_trends=trends,
                         image_urls=[], created_at=datetime(2026, 9, 29) + timedelta(days=i)))
        art_meta.append((aid, refs))
    db.flush()

    tag_rows = [("TAG-MILK", "纯牛奶", 1), ("TAG-YOGHURT", "酸奶", 1), ("TAG-BRAND", "品牌", 1),
                ("TAG-FAQ", "FAQ", 1), ("TAG-BABY", "母婴", 1), ("TAG-GIFT", "送礼", 1)]
    for tid, name, ttype in tag_rows:
        db.add(m.PromptTag(id=tid, name=name, tag_type=ttype))
    db.flush()
    prompts_all = db.query(m.Prompt).filter(m.Prompt.group_id == GROUP_MENGNIU).all()
    for ai, (aid, refs) in enumerate(art_meta):
        for k in range(_rnd.randint(1, 3)):
            db.add(m.ArticlePrompt(article_id=aid, prompt_id=prompts_all[(ai * 3 + k) % len(prompts_all)].id))
        for k in range(_rnd.randint(1, 2)):
            db.add(m.ArticleTag(article_id=aid, tag_id=tag_rows[(ai + k) % len(tag_rows)][0]))

    # ---- 素材扩容 ----
    for i, (title, mtype, parsed, desc) in enumerate(MORE_MATERIALS):
        db.add(m.Material(id=f"2104855558262630{100 + i:04d}", brand_id=BRAND_ID, title=title,
                          is_dir=2, material_type=mtype, parse_status=parsed, tags=[],
                          content=desc if parsed else "", created_at=datetime(2026, 9, 29) + timedelta(days=i)))

    # ---- 引用域名扩容 ----
    for name, count, rank, prev_rank, prev_count, change, status, own in MORE_DOMAINS:
        db.add(m.DomainRank(brand_id=BRAND_ID, domain=name, is_own=own, count=count,
                            current_rank=rank, previous_rank=prev_rank,
                            rank_change=rank - prev_rank if prev_rank else 0,
                            rank_change_status=status, mine_article_share=_rnd.randint(5, 40),
                            mine_citation_share=_rnd.randint(3, 30), previous_count=prev_count,
                            count_change=change, period_start=date(2026, 10, 7), period_end=date(2026, 10, 20)))

    # ---- 商品 / 店铺 / 商品卡 ----
    for pid, name, sku, cat, price in MORE_PRODUCTS:
        db.add(m.Product(id=pid, brand_id=BRAND_ID, name=name, sku=sku, category=cat, price=price))
    more_stores = [("S-004", "蒙牛天猫官方旗舰店", "yuanbao", 286),
                   ("S-005", "蒙牛京东自营旗舰店", "deepseek", 198),
                   ("S-006", "伊利京东自营旗舰店", "yuanbao", 132)]
    for sid, name, platform, exposure in more_stores:
        db.add(m.Store(id=sid, brand_id=BRAND_ID, name=name, platform=platform, exposure_count=exposure))
    more_cards = [
        ("PC-007", "P-005", "特仑苏沙漠有机纯牛奶 250ml×10", "蒙牛", "蒙牛天猫官方旗舰店", 79.9, 2, "own", 96),
        ("PC-008", "P-006", "每日鲜语鲜牛奶 720ml", "蒙牛", "蒙牛京东自营旗舰店", 25.9, 1, "own", 84),
        ("PC-009", "P-007", "蒙牛冠益乳酸奶 100g×8", "蒙牛", "蒙牛旗舰店", 29.9, 2, "own", 76),
        ("PC-010", "P-008", "伊利舒化无乳糖牛奶 250ml×12", "伊利", "伊利官方旗舰店", 65.0, 2, "competitor", 88),
        ("PC-011", "P-009", "光明如实酸奶 135g×6", "光明", "光明乳业旗舰店", 39.9, 3, "competitor", 54),
        ("PC-012", "P-010", "特仑苏纯牛奶 250ml×16礼盒装", "蒙牛", "蒙牛天猫官方旗舰店", 99.9, 1, "own", 132),
        ("PC-013", "P-003", "伊利金典纯牛奶 250ml×12", "伊利", "伊利京东自营旗舰店", 62.9, 3, "competitor", 66),
        ("PC-014", "P-004", "光明优倍鲜牛奶 950ml", "光明", "光明乳业旗舰店", 22.9, 2, "competitor", 48),
    ]
    for cid, pid, pname, bname, shop, price, pos, ctype, exposure in more_cards:
        db.add(m.ProductCard(id=cid, brand_id=BRAND_ID, platform_code="doubao", product_id=pid,
                             product_name=pname, brand_name=bname, shop_name=shop, price=price,
                             position=pos, card_type=ctype, exposure_count=exposure))

    # ---- 问题 / 报告 ----
    for i, (iid, title, severity, itype, status, owner, impact) in enumerate(MORE_ISSUES):
        db.add(m.Issue(id=iid, brand_id=BRAND_ID, title=title, severity=severity, issue_type=itype,
                       status=status, owner_name=owner, impact=impact,
                       evidence=[{"type": "metric", "value": impact}],
                       created_at=datetime(2026, 10, 12) + timedelta(days=i % 8),
                       updated_at=datetime(2026, 10, 20)))
    for rid, title, template, period, status in MORE_REPORTS:
        db.add(m.Report(id=rid, brand_id=BRAND_ID, template_name=template, title=title,
                        period=period, status=status,
                        snapshot={"exposure": round(52 + _rnd.random() * 12, 2),
                                  "avg_rank": round(2.2 + _rnd.random(), 2),
                                  "score": round(36 + _rnd.random() * 10, 2)},
                        created_at=datetime(2026, 10, 20) - timedelta(days=_rnd.randint(0, 20))))

    # ---- 积分流水 ----
    db.add(m.CreditLedger(team_id=TEAM_ID, source_type=1, total_amount=20000, used_amount=13600,
                          expire_time=datetime(2027, 3, 1), status=1))
    db.add(m.CreditLedger(team_id=TEAM_ID, source_type=2, total_amount=5000, used_amount=5000,
                          expire_time=datetime(2026, 12, 1), status=2))
    db.add(m.CreditLedger(team_id=TEAM_ID, source_type=1, total_amount=6400, used_amount=6400,
                          expire_time=datetime(2026, 11, 1), status=2))

    # ---- 团队日志 ----
    actions = [
        ("yinfan", "新增提问", "prompt"), ("yinfan", "编辑文章", "article"), ("system", "采集完成", "task"),
        ("yinfan", "生成报告", "report"), ("yinfan", "上传素材", "material"), ("yinfan", "更新问题状态", "issue"),
        ("system", "平台配置变更", "config"), ("yinfan", "导出记录", "task"),
    ]
    for i in range(30):
        user, action, ttype = actions[i % len(actions)]
        db.add(m.AuditLog(team_id=TEAM_ID, user_name=user, action=action, target_type=ttype,
                          target_id=f"2108{100000 + i:06d}",
                          detail={"note": f"{action}（演示日志）", "operator": user},
                          ip=f"192.168.1.{10 + i % 40}",
                          created_at=datetime(2026, 10, 20) - timedelta(days=i % 18, hours=i % 9)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    seed(reset=args.reset)

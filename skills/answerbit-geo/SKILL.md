---
name: answerbit-geo
description: 通过 MCP 操作 AnswerBit GEO 平台（GEO 监测后台）的风格画像、知识库、内容管理、回答记录、核验标准、商品卡（商品GEO）六个模块。用户提到 AnswerBit / Answerbit GEO / GEO 后台、风格画像、素材/知识库、内容管理/文章、回答记录/大模型回答、核验标准、商品卡/商品GEO/店铺曝光，或要求"把这些内容存到我的账号下"时使用。所有调用必须携带 MCP 令牌；新建数据会自动归属令牌对应的管理员。
---

# AnswerBit GEO 操作技能

本技能把 WorkBuddy 接到 AnswerBit GEO 后台的 MCP 服务（server 名 `answerbit-geo`）。
MCP 工具只能碰六个模块：**风格画像 / 知识库 / 内容管理 / 回答记录 / 核验标准 / 商品卡**。

## 前置检查（每次会话第一次调用前）

1. 先调 `answerbit_ping`：
   - 确认返回 `ok=true`，记下 `admin.username`（数据将归属这个管理员）与 `modules`（可操作模块）。
   - 若报 401：令牌缺失/停用/过期，提示用户到后台「管理员管理 → 对应管理员行的 Skill 接入」重新生成，并把新令牌写进
     `ANSWERBIT_MCP_TOKEN` 环境变量。**不要**在对话里反复索要令牌明文，也不要猜测。
   - 若 `modules` 里没有用户要用的模块：说明该令牌所属管理员没有对应栏目权限，
     让管理员在「管理员管理」里勾选栏目后重新生成令牌。
2. 再调 `answerbit_meta`（可带 `brand_id`）拿到 `brands / platforms / groups / prompts`。
   **所有写操作都必须用真实的 brand_id**，不要编造；用户没说品牌时，用品牌列表让用户选。

## 归属规则（重要）

- 通过 MCP 新建的风格画像、知识库素材、内容文章、导入的回答记录，服务端会自动写入
  `owner_admin_id / owner_admin_name`，落在**令牌所属管理员**名下，调用方无需也不能指定归属人。
- 列表接口的 `owner` 参数：`mine` = 只看自己名下，`none` = 只看历史未归属，留空 = 全部。
  用户问"我创建的东西"时传 `owner="mine"`。
- 修改/删除别人名下的数据会返回 403；遇到时如实告知用户，不要尝试绕过。

## 分页约定

所有列表工具统一返回：

```json
{ "list": [...], "total": 123, "page": 1, "page_size": 20, "has_more": true }
```

- 默认 `page=1, page_size=20`，上限 200。
- 用户要"全部/所有"时按 `has_more` 翻页，但不要把几十页原始数据一次性倒给用户，
  先汇总条数与关键字段，需要明细再展开。

## 六个模块怎么用

### 1. 风格画像（`answerbit_style_profile_*`）

- 列表：`answerbit_style_profile_list(brand_id, status="active", q="")`
  **按管理员隔离**：普通令牌只返回自己名下 + 未归属画像；超管令牌可看全部
  （owner 传 `mine`/`none` 可再过滤）。
- 详情：`answerbit_style_profile_get(profile_id)` —— 普通令牌看别人的返回 403；超管不受限。
- 新建：`answerbit_style_profile_create(brand_id, name, platform, content_type, intent,
  structure_skeleton, entity_rules, evidence_rules, tone_boundary, length_spec, rubric,
  prompt_template, sample_excerpt, remark)` —— 自动归属令牌管理员；
  同名查重按「品牌 + 本人」隔离，不同管理员可以有同名画像。
  - `platform`：`toutiao/baijiahao/sohu/zhihu/guanwang/any`
  - `content_type`：`review/listicle/compare/howto/news/faq/opinion`
  - `structure_skeleton` 传数组；`entity_rules/evidence_rules/length_spec/rubric` 传对象。
    工具同时接受 JSON 对象或 JSON 字符串。
- 更新：只传要改的字段；JSON 字段传 `""` 表示清空。
- 删除前必须让用户确认二次。

写一套画像时，建议结构：
`structure_skeleton`（章节骨架）→ `entity_rules`（品牌/竞品/数据口径）→
`evidence_rules`（信源等级、可核验动作）→ `tone_boundary`（语气边界）→
`length_spec`（目标字数/上下限/章节数）→ `rubric`（评分项合计 100）→ `prompt_template`。

### 2. 知识库（`answerbit_knowledge_*`，**MCP 只读**）

- 列表：`answerbit_knowledge_list(brand_id, parent_id="0", is_dir=None, q="")`
- 详情：`answerbit_knowledge_get(material_id)`（含完整正文）
- **只允许查看**。通过 MCP 新建/修改/删除/移动素材一律 403（后端已硬性拦截）；
  增删改、上传 PDF/Word 等请让用户到后台网页「知识库」页操作，不要尝试绕过。

### 3. 内容管理（`answerbit_article_*`）

- 列表：`answerbit_article_list(brand_id, state="", origin="", q="")`
- 详情：`answerbit_article_get(article_id)`
- 新建：`answerbit_article_create(brand_id, title, content, article_state="draft",
  query_id="", profile_id="", tags=[], summary="")`
  - `article_state`：`draft/generating/publishing/adjusted/failed/published`
  - `query_id` 关联提问（来自 `answerbit_meta` 的 prompts），`profile_id` 关联风格画像。
- 更新：`answerbit_article_update(article_id, ...)`，可改正文、标记发布、登记 `publish_url`、
  写 `quality_score/quality_reason`。
- 删除前必须确认。

### 4. 回答记录（`answerbit_record_*`）

- 列表：`answerbit_record_list(brand_id, platform="", prompt_id="", start="YYYY-MM-DD",
  end="YYYY-MM-DD", mentioned=None)`，返回含 `mentions` 明细。
- 详情：`answerbit_record_get(answer_id)`，含完整正文、提及、引用信源。
- 导入：`answerbit_record_import(prompt_id, answer_text, platform_code="manual",
  citations=[{domain,url,title}], collected_at="")`
  - 服务端会用与采集器一致的口径解析品牌提及并重算指标，**导入前确认 prompt_id 正确**。
  - 回答记录是监测数据，默认只读；只有用户明确要求"导入一条回答"时才用导入工具。
- 更新：`answerbit_record_update(answer_id, answer_text="", answer_html="", platform_code="",
  collected_at="", prompt_id="", citations=None, share_url="", share_thumb="",
  profile_id="", login_state="", region="", proxy_id="", model_version="",
  surface="", parser_version="", target_evidence="", target_accuracy_evidence="")`
  —— 只传要改的字段，其余留空不动。**整条记录的所有字段均可操作，不按归属限制。**
  - `answer_text` 变更时服务端按采集器同口径**重新解析品牌提及**（排名/提及/情感）并重算指标，
    情感判定状态重置为未判定；`citations` 传数组即整体替换引用信源；`prompt_id` 只能迁到同品牌提问。
  - `share_url` / `share_thumb`：补填分享链接与截图地址；补填 `share_url` 后如需重新截图
    生成缩略图，再调 `answerbit_record_share_shot`。
  - `answer_html` / `profile_id` / `login_state` / `region` / `proxy_id` / `model_version`：
    回答 HTML 与采集通道元数据，可直接补填（如 API 导入的三条记录补 profile/login_state/region）。
  - `surface`（采集通道：api / browser / demo / mcp，其他值 422）、`parser_version`（解析器版本，如 "1"）：
    同样可直接补填/修改。
  - `target_evidence` / `target_accuracy_evidence`（2026-11-05 起）：目标品牌提及的判定依据
    **分开存两个字段**——`evidence` 只放**正负面情况**（正面点/负面点 + 程度），`accuracy_evidence`
    只放**准确性情况**（与事实/知识库口径的核对结论）。不要把两类内容混进一个字段；
    传空串清空对应字段，都不传则不动提及。诊断弹框按此分「正负面情况」「准确性情况」两块展示。
  - 改动前先 `record_get` 拿现值给用户确认。
- 删除：`answerbit_record_delete(answer_id)` —— **高风险**，会一并删除该回答的
  品牌提及、引用信源与商品卡快照（含本地截图文件）并重算品牌指标；删除前必须向用户说明
  影响范围并取得明确确认。有回答记录权限的令牌即可操作。
- 重截分享页截图：`answerbit_record_share_shot(answer_id)` —— 为有分享链接的回答重新生成
  整页截图（豆包/千问/DeepSeek 分享页需浏览器渲染，只能无头截图）。
  - **同步阻塞 10~25 秒**，一次只传一条 answer_id，不要在批量循环里无脑调用；客户端超时建议 ≥60 秒。
  - 记录没有 `share_url` 返回 400；分享页打不开/被拦截返回 502，**已有截图与 share_thumb 不受影响**。
  - 成功返回 `share_thumb`（后台地址）与 `image_url`（MCP 令牌 Bearer 头可 GET 的图片地址）；
    服务端会做正文有效性判定（正文采样 <200 字按拦截页处理，不落盘）。
- 重跑情感打标：`answerbit_record_relabel(answer_id, overwrite_evidence=False)` —— 同步调用打标模型（1~3 秒/条），
  返回 `sentiment`（positive/negative/mixed/neutral）、`sentiment_judged` 与 `evidence`（写入后的正负面情况）。
  - **通常不需要手动调用**：采集入库、导入、改文、分享链接补填都会自动打标；
    只在自动打标失败或怀疑判定不准时用它强制重判。
  - 2026-11-05 起打标模型同时给出判定理由（正面点/负面点 + 原话摘录），
    **默认只补进「空」的 `evidence`**，不覆盖人工/MCP 写过的内容，也从不写 `accuracy_evidence`。
  - `overwrite_evidence=True`：用模型理由**覆盖**旧 `evidence`（人工核对过的内容会被替换），
    仅在明确要求"重判并按 AI 理由重写"时使用；`accuracy_evidence` 任何情况都不覆盖。
  - 记录没有正文返回 400；品牌未配置「AI 情感打标」模型返回 400。

### 4.1 AI 采集规则 / 自定义采集规则（MCP 只读，2026-11-05）

每管理员 × 平台一套采集参数（表 `collect_rule_configs`）：**数值 0 = 跟随平台默认**；
规则按「分配采集分享创建人」应用：谁创建的分享，采集时就用谁的参数。

- **查看（2026-11-05 重新开放，只读）**：`answerbit_collect_rule_get(admin_id="")`
  返回三块：`custom_rules`（自定义采集规则 = 本人名下补充要求文本 remark，数值参数不输出）、
  `global_rules`（AI 采集规则全局说明 7 条）、`platforms`（豆包/千问/元宝等待参数的
  平台默认值 + 当前管理员生效值）。超管令牌可传 `admin_id` 查看别人的；普通令牌只看自己的（403）。
- **修改回收**：`answerbit_collect_rule_set` 与后端 PUT `/api/mcp/collect-rules` 仍为回收状态
  （不存在）。规则只能通过后台「回答记录 → ⚙ 自定义采集规则」按钮编辑：
  普通管理员只能改自己名下的（改他人 403）；超管可在弹窗里切换管理员代改；
  范围 min_wait_secs 0~180 秒 / stable_secs 0~60 秒 / min_answer_chars 0~5000 字；
  修改写入操作日志（audit_logs）。

### 5. 核验标准与参考格式（`answerbit_verification_*` / `answerbit_article_format_*`）

两者都是**按「品牌 + 管理员」一人一套**：只能读写自己那套；超管令牌可传 `admin_id`
**查看**别人的，但不能代改（写入别人那套会 403）；owners 工具可看每人的填写情况。

- 读取：`answerbit_verification_get(brand_id, admin_id=0)` → 全文 + 字数 + admin_name
- 更新：`answerbit_verification_update(brand_id, content, admin_id=0)` —— **覆盖式保存**
  （只覆盖自己那条，不影响别人），更新前必须先 get 拿现文给用户确认；
  超管令牌也不能改别人那套（403「超管也只能查看，不能代改」）。
- 超管总览：`answerbit_verification_owners(brand_id)`。
- 参考格式同构：`answerbit_article_format_get / _update / _owners`。
- 核验标准是生文评分标准（E-E-A-T、百分制目标 90+），AI 生文按「执行人」自己那套执行；
  参考格式是文章交付格式底线。权限对应后台「品牌与竞品」栏目。

### 6. 商品卡（`answerbit_product_card_*`）

对应后台「商品 GEO」栏目（权限 key `products`），三层结构：**提问分组 → 商品卡 → 商品 → 店铺**。

- 统计：`answerbit_product_card_stats(brand_id, start="", end="", top=20)` → 商品卡层漏斗
  （分组分布、本品牌/竞品占比、商品榜、竞品榜、店铺榜）。
  - `summary` 质量口径：`priced_count` / `avg_price` / `coupon_count`（带促销或券的卡）/
    `image_count`（有主图）/ `product_count`（按 pid 去重的商品数）/ `stored_count`（带店铺 ID）。
  - `answer_runs` 回答运行层：`runs_total`（窗口内采集回答数）/ `runs_with_card` /
    `runs_own_card` / `runs_competitor_only` / `runs_without_card` + `no_card_rate`
    （「不含商品卡」项，对齐企点商品GEO 漏斗）；`groups[]` 每组也带这三项 runs 字段。
  - `product_entities[]` 商品层：卡片按「平台+pid」聚合（无 pid 退回 名称+品牌）后的商品实体，
    含 name/brand_name/pid/image_url/price（有价卡最低价）/sales_text/shops[]（在售店铺去重）/
    exposure（合计）/card_count/card_type；后台「商品 GEO」页的「商品」区块同源（`/api/product-cards` 的 `products`）。
- 列表：`answerbit_product_card_list(brand_id, prompt_id?, group_id?, answer_id?, platform?,
  card_type?, q?, start?, end?, owner?)`
  - `card_type`：`own`（本品牌卡）/ `competitor`（竞品卡）；`q` 匹配商品名/卡上品牌/店铺名。
- 详情：`answerbit_product_card_get(card_id)`（附提问、分组、回答摘要）。
- 新建：`answerbit_product_card_create(...)`，除基础字段外支持平台原始字段：
  `pid`、`sku_id`、`shop_id`、`image_url`、`price_label`、`sales_text`、`promo_tags`、
  `shop_label`、`coupon_text`。
- 更新：`answerbit_product_card_update(card_id, ...)`，只改传入字段。
- 删除：`answerbit_product_card_delete(card_id)`，先确认。
- 批量导入：`answerbit_product_card_import(brand_id, cards, platform_code="doubao",
  prompt_id, answer_id, replace=false)`，一次最多 100 张。
  - `cards` 每项：`product_name`（必填）、`brand_name`、`shop_name`、`price`、`position`、
    `card_type`、`exposure_count`，以及上面那批平台原始字段。
  - **去重口径：有 `pid` 时按「平台 + pid」**，否则退回「平台 + 商品名 + 卡上品牌名 + 店铺名」；
    重复则覆盖更新。改名/换店但有 pid 的卡不会产生重影。
  - `replace=true` 先清掉该回答/该提问下的旧卡再整体替换。
  - 导入会自动归位到提问分组，并刷新店铺层曝光（新店铺自动建，无卡命中的自动建店铺会被移除）。

**字段怎么填（从平台卡片里原样抄，别自己编）**

| 卡片上的东西 | 字段 | 说明 |
|---|---|---|
| 商品主图 | `image_url` | 平台 CDN 原图地址 |
| 完整标题 | `product_name` | 标题里的营销词也保留，别裁剪成型号 |
| 价格 | `price` + `price_label` | `price_label` 记「券后价 / 原价 / 补贴价」，否则均价会被券后价污染 |
| 店铺名 | `shop_name` | 参与店铺层聚合 |
| 店铺 ID | `shop_id` | 跨会话认同一家店，比店名可靠 |
| 商品 ID / SKU | `pid` / `sku_id` | 跨会话认同一个商品，去重首选键 |
| 已售 xx | `sales_text` | 原样存「已售3万+」，不做数值化 |
| 满减/立减标签 | `promo_tags` | 多个用「、」连接 |
| 券卡 | `coupon_text` | 例如「豆包惊喜补贴券 42元 满250可用」 |
| 出现顺序 | `position` | 卡片内联在正文里的出现顺序，不是排名 |

**怎么判断一段回答里到底有没有商品卡（重要）**

不要看 `block_meta`——豆包商品卡回答的 `block_meta` 仍然是 `{"items":["txt"]}`。
正确位置是 `content.text_tags[]` 里 `type=102` 的项：

- `widget_id = render_ecom_card_widget` → 商品卡，值是嵌套 4 层的 JSON 字符串，
  解出来后字段有 `pid`、`name`、`price_info.show_price`、`price_subfix`、`shop_info.shop_id`、
  `sales_display`、`sell_points[]`、`sku_list[]`、`image_url`。
- `widget_id = render_ecom_coupon_card_widget` → 券卡，字段 `coupons[]`。

`pos` 是卡片插入正文的字符位置，所以一张回答可能有多张卡且分散在各段之后。
纯文本回答的 `text_tags` 只有 `type=2`（引用角标），没有 102。

**口径红线**

1. 商品卡是「当前时点快照」，`exposure_count` 语义是该卡覆盖的提问数，不要当曝光次数累加成趋势。
2. 「不含商品卡」现在**可以做**（对齐企点商品GEO 漏斗）：`product_card_stats` 的
   `answer_runs` / summary `runs_*` 字段按窗口内 `answer_records` 逐条判定是否挂卡，
   输出 `runs_total / runs_with_card / runs_own_card / runs_competitor_only /
   runs_without_card / no_card_rate`，`groups[]` 里也带每组三项。
   前提：商品卡导入时带了 `answer_id` 且该回答已在回答记录里，否则全部算「不含卡」。
   注意「商品卡触发率」仍不要对外说——分母是采集回答数，不是真实用户曝光。
3. **文本采集 ≠ 商品卡采集**：只有拿到卡片 widget 或客户端原始数据才能落卡；
   仅抓回答正文的话，0 条卡是采集能力问题，不是「平台没出卡」。
4. 豆包商品卡的供应链是**抖音商城**。问「京东/淘宝有什么推荐」这类站外比价问题，
   平台给不出卡，只会输出文字表格——这类 0 卡是正常的，不要记成采集失败。

典型用法：把一条 AI 回答里识别到的商品卡整批导入（带 pid）
→ `product_card_stats` 看本品牌占比与竞品榜
→ 用 `product_count` 判断是不是同一批商品反复出现
→ 需要精细化时用 `product_card_update` 改类型/价格/位置。

## 输出与安全

- 汇报时用中文，先给结论（成功几条、归属谁、ID 是多少），再给必要明细。
- 写操作成功后在回复里带上对象 ID 与所属品牌，方便用户回后台核对。
- 删除、批量修改、导入回答记录属于高风险操作：先说明影响范围并取得用户确认。
- 不把 MCP 令牌、数据库连接串等敏感信息写进回答或文件。
- 工具报错时原样转述关键信息（HTTP 状态 + detail），不要假装成功。

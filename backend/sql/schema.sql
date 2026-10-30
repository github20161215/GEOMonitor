CREATE DATABASE IF NOT EXISTS answerbit_geo CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

USE answerbit_geo;



CREATE TABLE audit_logs (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	team_id VARCHAR(32), 
	user_name VARCHAR(100), 
	action VARCHAR(200), 
	target_type VARCHAR(100), 
	target_id VARCHAR(100), 
	detail JSON, 
	ip VARCHAR(100), 
	created_at DATETIME, 
	PRIMARY KEY (id)
);

CREATE TABLE billing_plans (
	id VARCHAR(32) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	tier VARCHAR(50), 
	price FLOAT, 
	description TEXT, 
	quotas JSON, 
	allowed_models JSON, 
	credit_amount INTEGER, 
	PRIMARY KEY (id)
);

CREATE TABLE credit_ledger (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	team_id VARCHAR(32), 
	source_type INTEGER, 
	total_amount INTEGER, 
	used_amount INTEGER, 
	expire_time DATETIME, 
	status INTEGER, 
	PRIMARY KEY (id)
);

CREATE TABLE platforms (
	code VARCHAR(50) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	market_group VARCHAR(20), 
	enabled BOOL, 
	capabilities JSON, 
	PRIMARY KEY (code)
);

CREATE TABLE prompt_tags (
	id VARCHAR(32) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	tag_type INTEGER, 
	PRIMARY KEY (id)
);

CREATE TABLE teams (
	id VARCHAR(32) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	description TEXT, 
	version_type INTEGER, 
	icon_url VARCHAR(500), 
	timezone VARCHAR(50), 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id)
);

CREATE TABLE users (
	id VARCHAR(32) NOT NULL, 
	username VARCHAR(100) NOT NULL, 
	email VARCHAR(200), 
	phone VARCHAR(50), 
	status INTEGER, 
	is_super_admin BOOL, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (username)
);

CREATE TABLE brands (
	id VARCHAR(32) NOT NULL, 
	team_id VARCHAR(32), 
	brand_name VARCHAR(200) NOT NULL, 
	alias VARCHAR(500), 
	status INTEGER, 
	task_count INTEGER, 
	website JSON, 
	description TEXT, 
	note TEXT, 
	icon_url VARCHAR(500), 
	default_language VARCHAR(20), 
	website_auto_trace BOOL, 
	created_at DATETIME, 
	updated_at DATETIME, 
	deleted_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(team_id) REFERENCES teams (id)
);

CREATE TABLE subscriptions (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	team_id VARCHAR(32), 
	plan_id VARCHAR(32), 
	plan_name VARCHAR(100), 
	tier VARCHAR(50), 
	status INTEGER, 
	started_at DATETIME, 
	expired_at DATETIME, 
	credit_total INTEGER, 
	credit_used INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(plan_id) REFERENCES billing_plans (id)
);

CREATE TABLE team_members (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	team_id VARCHAR(32), 
	user_id VARCHAR(32), 
	`role` VARCHAR(50), 
	status INTEGER, 
	joined_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(team_id) REFERENCES teams (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE articles (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	title VARCHAR(500) NOT NULL, 
	status INTEGER, 
	template_type INTEGER, 
	source INTEGER, 
	ref_count INTEGER, 
	fluctuation FLOAT, 
	high_ref INTEGER, 
	video_count INTEGER, 
	language VARCHAR(20), 
	published_platforms JSON, 
	ref_trends JSON, 
	image_urls JSON, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE brand_platform_configs (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	brand_id VARCHAR(32), 
	platform_code VARCHAR(50), 
	enabled BOOL, 
	frequency_count INTEGER, 
	frequency_unit VARCHAR(20), 
	execution_config JSON, 
	associated_prompt_count INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id), 
	FOREIGN KEY(platform_code) REFERENCES platforms (code)
);

CREATE TABLE competitors (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	name VARCHAR(200) NOT NULL, 
	alias VARCHAR(500), 
	description TEXT, 
	website VARCHAR(500), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE domain_ranks (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	brand_id VARCHAR(32), 
	domain VARCHAR(200) NOT NULL, 
	is_own BOOL, 
	count INTEGER, 
	current_rank INTEGER, 
	previous_rank INTEGER, 
	rank_change INTEGER, 
	rank_change_status VARCHAR(20), 
	mine_article_share FLOAT, 
	mine_citation_share FLOAT, 
	previous_count INTEGER, 
	count_change INTEGER, 
	period_start DATE, 
	period_end DATE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE issues (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	title VARCHAR(500) NOT NULL, 
	severity VARCHAR(20), 
	issue_type VARCHAR(50), 
	status VARCHAR(30), 
	owner_name VARCHAR(100), 
	impact VARCHAR(300), 
	evidence JSON, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE materials (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	parent_id VARCHAR(32), 
	title VARCHAR(300) NOT NULL, 
	is_dir INTEGER, 
	material_type INTEGER, 
	parse_status INTEGER, 
	tags JSON, 
	url VARCHAR(1000), 
	source_url VARCHAR(1000), 
	content TEXT, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE metric_daily (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	brand_id VARCHAR(32), 
	platform_code VARCHAR(50), 
	date DATE NOT NULL, 
	exposure FLOAT, 
	avg_rank FLOAT, 
	score FLOAT, 
	sample_count INTEGER, 
	mention_count INTEGER, 
	citation_count INTEGER, 
	article_count INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE products (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	name VARCHAR(300) NOT NULL, 
	sku VARCHAR(100), 
	category VARCHAR(100), 
	price FLOAT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE prompt_groups (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	title_name VARCHAR(200) NOT NULL, 
	title_desc TEXT, 
	prompt_count INTEGER, 
	exposure FLOAT, 
	avg_rank FLOAT, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE reports (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	template_name VARCHAR(100), 
	title VARCHAR(300) NOT NULL, 
	period VARCHAR(100), 
	status VARCHAR(30), 
	snapshot JSON, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE stores (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	name VARCHAR(200) NOT NULL, 
	platform VARCHAR(50), 
	exposure_count INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id)
);

CREATE TABLE article_tags (
	article_id VARCHAR(32) NOT NULL, 
	tag_id VARCHAR(32) NOT NULL, 
	PRIMARY KEY (article_id, tag_id), 
	FOREIGN KEY(article_id) REFERENCES articles (id), 
	FOREIGN KEY(tag_id) REFERENCES prompt_tags (id)
);

CREATE TABLE prompts (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	group_id VARCHAR(32), 
	query_str VARCHAR(500) NOT NULL, 
	status INTEGER, 
	exposure FLOAT, 
	avg_rank FLOAT, 
	language VARCHAR(20), 
	region_code VARCHAR(50), 
	region_level INTEGER, 
	is_shared BOOL, 
	share_source_brand_id VARCHAR(32), 
	share_source_prompt_id VARCHAR(32), 
	trace_article_cnt INTEGER, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id), 
	FOREIGN KEY(group_id) REFERENCES prompt_groups (id)
);

CREATE TABLE answer_records (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	prompt_id VARCHAR(32), 
	platform_code VARCHAR(50), 
	query_str VARCHAR(500), 
	answer_text TEXT, 
	answer_html TEXT, 
	`rank` FLOAT, 
	sentiment VARCHAR(20), 
	mentioned BOOL, 
	score FLOAT, 
	sample_count INTEGER, 
	collected_at DATETIME, 
	raw JSON, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id), 
	FOREIGN KEY(prompt_id) REFERENCES prompts (id)
);

CREATE TABLE article_prompts (
	article_id VARCHAR(32) NOT NULL, 
	prompt_id VARCHAR(32) NOT NULL, 
	PRIMARY KEY (article_id, prompt_id), 
	FOREIGN KEY(article_id) REFERENCES articles (id), 
	FOREIGN KEY(prompt_id) REFERENCES prompts (id)
);

CREATE TABLE prompt_tag_rel (
	prompt_id VARCHAR(32) NOT NULL, 
	tag_id VARCHAR(32) NOT NULL, 
	PRIMARY KEY (prompt_id, tag_id), 
	FOREIGN KEY(prompt_id) REFERENCES prompts (id), 
	FOREIGN KEY(tag_id) REFERENCES prompt_tags (id)
);

CREATE TABLE answer_mentions (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	answer_id VARCHAR(32), 
	brand_name VARCHAR(200) NOT NULL, 
	is_target BOOL, 
	`rank` FLOAT, 
	sentiment VARCHAR(20), 
	evidence TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(answer_id) REFERENCES answer_records (id)
);

CREATE TABLE citations (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	answer_id VARCHAR(32), 
	domain VARCHAR(200), 
	url VARCHAR(1000), 
	title VARCHAR(500), 
	published_at DATETIME, 
	is_own BOOL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(answer_id) REFERENCES answer_records (id)
);

CREATE TABLE product_cards (
	id VARCHAR(32) NOT NULL, 
	brand_id VARCHAR(32), 
	answer_id VARCHAR(32), 
	platform_code VARCHAR(50), 
	product_id VARCHAR(32), 
	product_name VARCHAR(300), 
	brand_name VARCHAR(200), 
	shop_name VARCHAR(200), 
	price FLOAT, 
	position INTEGER, 
	card_type VARCHAR(50), 
	exposure_count INTEGER, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(brand_id) REFERENCES brands (id), 
	FOREIGN KEY(answer_id) REFERENCES answer_records (id), 
	FOREIGN KEY(product_id) REFERENCES products (id)
);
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
	pid VARCHAR(64),
	sku_id VARCHAR(64),
	shop_id VARCHAR(64),
	image_url VARCHAR(512),
	product_url VARCHAR(1000) DEFAULT '',
	raw JSON NULL,
	price_label VARCHAR(32),
	sales_text VARCHAR(64),
	promo_tags VARCHAR(512),
	shop_label VARCHAR(64),
	sku_detail VARCHAR(255),
	coupon_text VARCHAR(255),
	widget VARCHAR(64),
	prompt_id VARCHAR(32),
	group_id VARCHAR(32),
	first_seen_at DATETIME,
	last_seen_at DATETIME,
	source VARCHAR(32),
	owner_admin_id INTEGER,
	owner_admin_name VARCHAR(64),
	updated_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(brand_id) REFERENCES brands (id),
	FOREIGN KEY(answer_id) REFERENCES answer_records (id),
	FOREIGN KEY(product_id) REFERENCES products (id),
	FOREIGN KEY(prompt_id) REFERENCES prompts (id),
	FOREIGN KEY(group_id) REFERENCES prompt_groups (id)
);
CREATE TABLE IF NOT EXISTS product_card_answers (
	id VARCHAR(32) NOT NULL,
	card_id VARCHAR(32),
	answer_id VARCHAR(32),
	prompt_id VARCHAR(32),
	group_id VARCHAR(32),
	platform_code VARCHAR(50),
	position INTEGER,
	created_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_product_card_answer UNIQUE (card_id, answer_id),
	FOREIGN KEY(card_id) REFERENCES product_cards (id) ON DELETE CASCADE,
	FOREIGN KEY(answer_id) REFERENCES answer_records (id) ON DELETE CASCADE,
	FOREIGN KEY(prompt_id) REFERENCES prompts (id),
	FOREIGN KEY(group_id) REFERENCES prompt_groups (id)
);
-- Farm / Android Helper（2026-11-11）
CREATE TABLE IF NOT EXISTS farm_devices (
  id VARCHAR(64) NOT NULL,
  name VARCHAR(200) DEFAULT '',
  adb_serial VARCHAR(200) DEFAULT '',
  token_sha256 VARCHAR(64) NOT NULL,
  helper_version VARCHAR(32) DEFAULT '',
  status VARCHAR(20) DEFAULT 'active',
  last_seen DATETIME NULL,
  share_id VARCHAR(32) NULL,
  batch_id VARCHAR(32) NULL,
  model VARCHAR(120) DEFAULT '',
  android_version VARCHAR(32) DEFAULT '',
  battery INT NULL,
  screen_on TINYINT(1) NULL,
  network_group VARCHAR(64) DEFAULT '',
  remark VARCHAR(300) DEFAULT '',
  environment JSON NULL,
  environment_at DATETIME NULL,
  created_at DATETIME NULL,
  updated_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_farm_devices_token (token_sha256),
  KEY ix_farm_devices_status (status),
  KEY ix_farm_devices_share_id (share_id),
  KEY ix_farm_devices_batch_id (batch_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS farm_host_tokens (
  id VARCHAR(32) NOT NULL,
  device_id VARCHAR(64) NOT NULL,
  token_sha256 CHAR(64) NOT NULL,
  scope VARCHAR(200) NOT NULL DEFAULT 'host',
  created_by VARCHAR(100) DEFAULT '',
  created_at DATETIME NULL,
  expires_at DATETIME NOT NULL,
  last_used_at DATETIME NULL,
  revoked_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_farm_host_tokens_hash (token_sha256),
  KEY ix_farm_host_tokens_device (device_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS farm_jobs (
  id VARCHAR(64) NOT NULL,
  batch_id VARCHAR(32) NOT NULL,
  prompt_id VARCHAR(32) NOT NULL,
  platform_code VARCHAR(50) NOT NULL DEFAULT 'deepseek',
  device_id VARCHAR(64) NULL,
  state VARCHAR(20) DEFAULT 'active',
  lease_until DATETIME NULL,
  answer_id VARCHAR(32) NULL,
  start_requested_at DATETIME NULL,
  started_at DATETIME NULL,
  attempt_count INT DEFAULT 0,
  error_code VARCHAR(64) DEFAULT '',
  error_message VARCHAR(500) DEFAULT '',
  processing_event_id VARCHAR(32) NULL,
  processing_seq INT DEFAULT 0,
  created_at DATETIME NULL,
  finished_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_farm_jobs_batch_prompt_platform (batch_id, prompt_id, platform_code),
  KEY ix_farm_jobs_batch_id (batch_id),
  KEY ix_farm_jobs_prompt_id (prompt_id),
  KEY ix_farm_jobs_platform_code (platform_code),
  KEY ix_farm_jobs_device_id (device_id),
  KEY ix_farm_jobs_state (state),
  CONSTRAINT fk_farm_jobs_batch FOREIGN KEY (batch_id) REFERENCES collect_share_batches (id),
  CONSTRAINT fk_farm_jobs_prompt FOREIGN KEY (prompt_id) REFERENCES prompts (id),
  CONSTRAINT fk_farm_jobs_device FOREIGN KEY (device_id) REFERENCES farm_devices (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS farm_share_events (
  id VARCHAR(32) NOT NULL,
  device_id VARCHAR(64) NULL,
  job_id VARCHAR(64) NULL,
  prompt_id VARCHAR(32) DEFAULT '',
  platform_code VARCHAR(50) DEFAULT '',
  share_url VARCHAR(1000) DEFAULT '',
  share_url_hash VARCHAR(64) NOT NULL,
  source VARCHAR(32) DEFAULT 'clipboard',
  status VARCHAR(24) DEFAULT 'received',
  idempotency_key VARCHAR(64) NOT NULL,
  helper_version VARCHAR(32) DEFAULT '',
  canary_hash VARCHAR(64) DEFAULT '',
  captured_at DATETIME NULL,
  answer_id VARCHAR(32) NULL,
  attempt_count INT DEFAULT 0,
  error_message VARCHAR(500) DEFAULT '',
  next_retry_at DATETIME NULL,
  processing_started_at DATETIME NULL,
  processing_token VARCHAR(64) NULL,
  created_at DATETIME NULL,
  updated_at DATETIME NULL,
  processed_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_farm_share_device_url (device_id, share_url_hash),
  UNIQUE KEY uq_farm_share_idem (idempotency_key),
  KEY ix_farm_share_events_device_id (device_id),
  KEY ix_farm_share_events_job_id (job_id),
  KEY ix_farm_share_events_prompt_id (prompt_id),
  KEY ix_farm_share_events_platform_code (platform_code),
  KEY ix_farm_share_events_share_url_hash (share_url_hash),
  KEY ix_farm_share_events_status (status),
  CONSTRAINT fk_farm_share_device FOREIGN KEY (device_id) REFERENCES farm_devices (id),
  CONSTRAINT fk_farm_share_job FOREIGN KEY (job_id) REFERENCES farm_jobs (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS farm_enrollment_codes (
  id VARCHAR(32) NOT NULL,
  code_hash VARCHAR(64) NOT NULL,
  share_id VARCHAR(32) NOT NULL,
  batch_id VARCHAR(32) NULL,
  status VARCHAR(20) DEFAULT 'active',
  created_by VARCHAR(100) DEFAULT '',
  created_at DATETIME NULL,
  expires_at DATETIME NOT NULL,
  used_at DATETIME NULL,
  used_by_device_id VARCHAR(64) NULL,
  device_info JSON NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_farm_enrollment_code_hash (code_hash),
  KEY ix_farm_enrollment_codes_share_id (share_id),
  KEY ix_farm_enrollment_codes_batch_id (batch_id),
  KEY ix_farm_enrollment_codes_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

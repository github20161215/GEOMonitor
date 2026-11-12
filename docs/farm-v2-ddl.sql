-- Appium Farm v2 MySQL 8 DDL 草案
-- 仅用于评审和本地临时库验证，尚未进入产品迁移。

CREATE TABLE farm_devices (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    adb_serial VARCHAR(128) NOT NULL,
    name VARCHAR(128) NOT NULL DEFAULT '',
    model VARCHAR(128) NOT NULL DEFAULT '',
    android_version VARCHAR(32) NOT NULL DEFAULT '',
    helper_version VARCHAR(32) NOT NULL DEFAULT '',
    network_group VARCHAR(64) NOT NULL DEFAULT '',
    timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Shanghai',
    platform_accounts JSON NULL,
    enabled_platforms JSON NOT NULL,
    app_versions JSON NULL,
    daily_quota INT NOT NULL DEFAULT 0,
    status VARCHAR(32) NOT NULL DEFAULT 'OFFLINE',
    last_seen DATETIME NULL,
    provisioned_at DATETIME NULL,
    remark VARCHAR(500) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_farm_device_serial (adb_serial),
    KEY idx_farm_device_status (status, last_seen)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE farm_jobs (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    batch_id VARCHAR(32) NOT NULL,
    prompt_id VARCHAR(32) NOT NULL,
    platform_code VARCHAR(32) NOT NULL,
    device_id VARCHAR(32) NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    lease_until DATETIME NULL,
    heartbeat_at DATETIME NULL,
    attempt_count INT NOT NULL DEFAULT 0,
    idempotency_key VARCHAR(64) NOT NULL,
    attribution VARCHAR(16) NOT NULL DEFAULT '',
    answer_id VARCHAR(32) NULL,
    error_code VARCHAR(64) NOT NULL DEFAULT '',
    error_message VARCHAR(1000) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_farm_job (batch_id, prompt_id, platform_code),
    UNIQUE KEY uk_farm_job_idem (idempotency_key),
    KEY idx_farm_job_dispatch (state, platform_code, lease_until),
    KEY idx_farm_job_device (device_id, state),
    CONSTRAINT fk_farm_job_device
      FOREIGN KEY (device_id) REFERENCES farm_devices(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE farm_sessions (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    job_id VARCHAR(32) NOT NULL,
    appium_session_id VARCHAR(128) NOT NULL DEFAULT '',
    run_id VARCHAR(64) NOT NULL DEFAULT '',
    app_version VARCHAR(64) NOT NULL DEFAULT '',
    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME NULL,
    result VARCHAR(32) NOT NULL DEFAULT '',
    page_source_path VARCHAR(1000) NOT NULL DEFAULT '',
    error_code VARCHAR(64) NOT NULL DEFAULT '',
    error_message VARCHAR(1000) NOT NULL DEFAULT '',
    KEY idx_farm_session_job (job_id, started_at),
    KEY idx_farm_session_appium (appium_session_id),
    CONSTRAINT fk_farm_session_job
      FOREIGN KEY (job_id) REFERENCES farm_jobs(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE farm_share_events (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    device_id VARCHAR(32) NOT NULL,
    job_id VARCHAR(32) NULL,
    share_url VARCHAR(1000) NOT NULL,
    share_url_hash CHAR(64) NOT NULL COMMENT '规范化 share_url 的 SHA-256 小写 hex',
    source VARCHAR(32) NOT NULL DEFAULT '',
    status VARCHAR(32) NOT NULL DEFAULT 'received',
    answer_sha256 CHAR(64) NOT NULL DEFAULT '' COMMENT '规范化回答正文的 SHA-256 小写 hex',
    answer_probe JSON NULL COMMENT '8 个等距 20 字子串，用于分享页强归属校验',
    answer_chars INT NOT NULL DEFAULT 0 COMMENT '规范化回答正文字符数',
    idempotency_key VARCHAR(64) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    processed_at DATETIME NULL,
    error_message VARCHAR(1000) NOT NULL DEFAULT '',
    -- uk_farm_share 命中时：ON DUPLICATE KEY UPDATE 更新 status/answer_*，
    -- 或由应用层把 orphan/rejected 迁移为 bound 后复用同一行；禁止静默忽略重复。
    UNIQUE KEY uk_farm_share (device_id, share_url_hash),
    UNIQUE KEY uk_farm_share_idem (idempotency_key),
    KEY idx_farm_share_job (job_id, status),
    KEY idx_farm_share_status (status, created_at),
    CONSTRAINT fk_farm_share_device
      FOREIGN KEY (device_id) REFERENCES farm_devices(id),
    CONSTRAINT fk_farm_share_job
      FOREIGN KEY (job_id) REFERENCES farm_jobs(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE farm_device_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    device_id VARCHAR(32) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    detail JSON NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_farm_device_event (device_id, created_at),
    CONSTRAINT fk_farm_device_event
      FOREIGN KEY (device_id) REFERENCES farm_devices(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

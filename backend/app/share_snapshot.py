"""分享页本地复刻。

每次采集到分享链接后，把完整的分享页在服务器本地存一份：
  backend/data/share_snapshots/<record_id>/
    page.png   完整页面截图（预览弹窗里「本地快照」打开的页面）
    page.html  渲染后的完整 DOM（存档用）
    meta.json  原始链接 / 采集时间 / 状态

后台单线程扫描最近 7 天内带 share_url 且尚未快照的记录，串行抓取，
把状态写回 AnswerRecord.raw：
  share_snapshot_url / share_snapshot_status / share_snapshot_at / share_snapshot_error

分享链接可能过期或被平台限流，本地快照让后台始终能看到当时的分享页。
"""
from __future__ import annotations

import base64
import json
import logging
import queue
import threading
import time
from datetime import datetime, timedelta
from html import escape as html_escape
from pathlib import Path

from . import models as m
from .database import SessionLocal
from .share_shot import capture
from .timeutil import now_cn

log = logging.getLogger("uvicorn.error")

SNAPSHOT_ROOT = Path(__file__).resolve().parents[1] / "data" / "share_snapshots"
SNAPSHOT_URL = "/api/admin/records/{record_id}/share-page"
_MAX_ATTEMPTS = 3          # 同一记录最多尝试 3 次
_RETRY_SECONDS = 600       # 失败后至少隔 10 分钟再试
_RUNNING_STALE_SECONDS = 900  # running 超过 15 分钟视为进程中断
_SCAN_DAYS = 2             # 只回补最近 2 天的记录，避免上线时大量历史抓取
_INTERVAL = 12             # 空闲扫描间隔（秒）

_started = threading.Event()
_stop = threading.Event()
_queue: "queue.Queue[str]" = queue.Queue()
_queued: set[str] = set()
_queued_guard = threading.Lock()


def enqueue(record_id: str) -> None:
    """把指定回答加入快照队列（商品卡截图等按需回补用）。"""
    rid = str(record_id or "").strip()
    if not rid:
        return
    with _queued_guard:
        if rid in _queued:
            return
        _queued.add(rid)
    _queue.put(rid)


def snapshot_dir(record_id: str) -> Path:
    return SNAPSHOT_ROOT / str(record_id)


def page_png(record_id: str) -> Path | None:
    """本地复刻分享页的完整截图路径；未生成返回 None。"""
    png = snapshot_dir(record_id) / "page.png"
    return png if png.is_file() else None


def page_html(record_id: str, title: str = "分享页") -> str | None:
    """本地复刻分享页的 HTML（只含整页截图，按原始像素显示）。"""
    png = page_png(record_id)
    if png is None:
        return None
    data = base64.b64encode(png.read_bytes()).decode("ascii")
    safe_title = html_escape(str(title or "分享页"))[:200]
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>本地快照 · {safe_title}</title>
<style>
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; background: #fff; }}
  .wrap {{ display: flex; justify-content: center; }}
  /* 按截图原始像素尺寸显示：窗口更宽时不放大，窗口更窄时才等比缩小 */
  .wrap img {{ display: block; width: auto; max-width: 100%; height: auto; background: #fff; }}
</style></head>
<body>
  <div class="wrap"><img src="data:image/png;base64,{data}" alt="分享页本地快照"></div>
</body></html>"""


def _raw(rec) -> dict:
    return dict(rec.raw) if isinstance(rec.raw, dict) else {}


def _parse_ts(value) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


def _eligible(rec, now_ts: float) -> bool:
    if not (rec.share_url or "").strip():
        return False
    raw = _raw(rec)
    status = str(raw.get("share_snapshot_status") or "")
    if status == "ok":
        return False
    # 百度风控等环境问题写入的延后重试时间（避免冷却期内反复抓同一个平台）。
    retry_at = _parse_ts(raw.get("share_snapshot_retry_at"))
    if retry_at and now_ts < retry_at:
        return False
    if status == "running":
        return (now_ts - _parse_ts(raw.get("share_snapshot_started_at"))
                > _RUNNING_STALE_SECONDS)
    if status == "failed":
        attempts = int(raw.get("share_snapshot_attempts") or 0)
        if attempts >= _MAX_ATTEMPTS:
            return False
        return now_ts - _parse_ts(raw.get("share_snapshot_at")) > _RETRY_SECONDS
    return True


def _process(record_id: str) -> None:
    """抓取并落盘一条记录；异常只影响本条。"""
    db = SessionLocal()
    try:
        rec = db.get(m.AnswerRecord, record_id)
        if not rec or not (rec.share_url or "").strip():
            return
        raw = _raw(rec)
        raw["share_snapshot_status"] = "running"
        raw["share_snapshot_started_at"] = now_cn().isoformat()
        rec.raw = raw
        db.commit()

        folder = snapshot_dir(record_id)
        folder.mkdir(parents=True, exist_ok=True)
        png = folder / "page.png"
        html = folder / "page.html"
        result = capture(
            rec.share_url.strip(), png,
            platform_code=(rec.platform_code or ""),
            min_text_len=50,
            html_path=html,
        )

        raw = _raw(rec)
        raw["share_snapshot_at"] = now_cn().isoformat()
        raw.pop("share_snapshot_started_at", None)
        if result.get("verification_blocked"):
            # 百度安全验证属于出口 IP 层面的风控，不是单条记录的问题：
            # 不计入 3 次上限，只写延后重试时间，冷却后再试。
            delay = int(result.get("retry_after_seconds") or 900)
            raw["share_snapshot_retry_at"] = (
                now_cn() + timedelta(seconds=max(60, delay))).isoformat()
        else:
            raw["share_snapshot_attempts"] = int(
                raw.get("share_snapshot_attempts") or 0) + 1
        if result.get("ok"):
            raw["share_snapshot_url"] = SNAPSHOT_URL.format(record_id=record_id)
            raw["share_snapshot_status"] = "ok"
            raw["share_snapshot_error"] = ""
            raw.pop("share_snapshot_retry_at", None)
            status = "ok"
        else:
            raw["share_snapshot_status"] = "failed"
            raw["share_snapshot_error"] = str(result.get("reason") or "")[:300]
            status = "failed"
        rec.raw = raw
        db.commit()

        meta = {
            "record_id": record_id,
            "share_url": rec.share_url,
            "captured_at": raw.get("share_snapshot_at"),
            "status": status,
            "text_len": int(result.get("text_len") or 0),
            "bytes": png.stat().st_size if png.exists() else 0,
            "error": raw.get("share_snapshot_error", ""),
        }
        try:
            (folder / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        log.info("share snapshot %s: %s", record_id, status)
    except Exception as exc:  # noqa: BLE001
        log.warning("share snapshot %s failed: %s", record_id, exc)
        try:
            db.rollback()
            rec = db.get(m.AnswerRecord, record_id)
            if rec:
                raw = _raw(rec)
                raw["share_snapshot_status"] = "failed"
                raw["share_snapshot_at"] = now_cn().isoformat()
                raw["share_snapshot_attempts"] = int(
                    raw.get("share_snapshot_attempts") or 0) + 1
                raw["share_snapshot_error"] = f"{type(exc).__name__}: {exc}"[:300]
                rec.raw = raw
                db.commit()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()


def _scan_once() -> bool:
    """处理一条待快照记录；返回是否处理了记录。"""
    rid = ""
    db = SessionLocal()
    try:
        cutoff = now_cn() - timedelta(days=_SCAN_DAYS)
        rows = (
            db.query(m.AnswerRecord)
            .filter(m.AnswerRecord.share_url.isnot(None),
                    m.AnswerRecord.share_url != "",
                    m.AnswerRecord.collected_at >= cutoff)
            .order_by(m.AnswerRecord.collected_at.desc())
            .limit(150)
            .all()
        )
        now_ts = time.time()
        for rec in rows:
            if _eligible(rec, now_ts):
                rid = rec.id
                break
    finally:
        db.close()
    if not rid:
        return False
    _process(rid)
    return True


def _process_queued(record_id: str) -> bool:
    """按需队列：只处理仍符合条件（未成功/未超次数）的记录。"""
    db = SessionLocal()
    try:
        rec = db.get(m.AnswerRecord, record_id)
        if not rec or not _eligible(rec, time.time()):
            return False
    finally:
        db.close()
    _process(record_id)
    return True


def _loop() -> None:
    while not _stop.is_set():
        rid = ""
        try:
            rid = _queue.get(timeout=1)
        except queue.Empty:
            rid = ""
        if rid:
            with _queued_guard:
                _queued.discard(rid)
            try:
                _process_queued(rid)
            except Exception as exc:  # noqa: BLE001
                log.warning("share snapshot queued %s failed: %s", rid, exc)
            continue
        try:
            worked = _scan_once()
        except Exception as exc:  # noqa: BLE001
            log.warning("share snapshot scan failed: %s", exc)
            worked = False
        _stop.wait(2 if worked else _INTERVAL)


def start_worker() -> None:
    """启动一次（daemon 线程）；uvicorn 单进程部署下足够。"""
    if _started.is_set():
        return
    _started.set()
    threading.Thread(target=_loop, name="share-snapshot", daemon=True).start()
    log.info("share snapshot worker started")

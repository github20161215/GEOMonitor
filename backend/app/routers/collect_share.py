"""分配采集：把一批提问生成带 token 的分享链接，别人打开链接自动分到 3 条采集。

- 管理端（/api/admin/collect-assign*）：创建分享、查看统计、删除；走 prompts 栏目权限。
- 公开端（/api/collect-share/{token}）：无需登录，凭 token + 浏览器指纹领取批次、
  配置浏览器登录态、启动采集、查询进度。
  采集只走浏览器通道（拟人化）：开始前须按指纹逐平台完成登录配置——服务器弹出有头
  浏览器，登录态写入该指纹专属档案目录 data/browser_profiles/{fp}，实现按指纹保留
  登录信息、互不干扰。配置全部完成后才能开始采集；批次完成后数据从分享页消失。
"""
import importlib.util
import os
import re
import shutil
import threading
import secrets
from datetime import datetime, timedelta
from app.timeutil import now_cn
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import collector
from .. import models as m
from ..database import get_db, SessionLocal
from .auth_admin import guard, get_current_admin

router = APIRouter(prefix="/api/collect-share", tags=["collect-share"])
admin_router = APIRouter(prefix="/api/admin", dependencies=[Depends(guard)], tags=["collect-share"])

BATCH_SIZE = 3          # 每人每批分配的提问数
MIN_SHARE = 4           # 创建分享要求的最少勾选数
COOLDOWN = timedelta(minutes=10)   # 风控中止后的重试冷却时间

# 进行中的采集线程：batch_id -> None（仅用于防止同批重复启动）
_RUNNING: set[str] = set()

# 停止采集事件：batch_id -> Event（协作式中止，间隔等待期间也能立即响应）
_STOP_EVENTS: dict[str, threading.Event] = {}

# 指纹登录流程状态：fp -> {"status", "platform", "log", "error"}（同一指纹同时只允许一个登录流程）
_LOGIN_JOBS: dict[str, dict] = {}
_LOGIN_EVENTS: dict[str, threading.Event] = {}


def _profile_dir(fp: str) -> str:
    return os.path.abspath(os.path.join("data", "browser_profiles", fp))


def _login_flag(profile: str, platform: str) -> str:
    return os.path.join(profile, f"login_{platform}.flag")


def _new_id() -> str:
    ts = int(now_cn().timestamp() * 1000)
    return f"cs{ts}{secrets.token_hex(3)}"


def _row(x: m.CollectShare) -> dict:
    return {
        "id": x.id, "brand_id": x.brand_id, "token": x.token, "note": x.note,
        "prompt_ids": x.prompt_ids or [], "created_by": x.created_by,
        "created_at": (x.created_at.isoformat() if x.created_at else None),
    }


def _batch_row(b: m.CollectShareBatch, prompts: dict[str, str] | None = None) -> dict:
    results = dict(b.prompt_results or {})
    prompt_ids = b.prompt_ids or []
    return {
        "id": b.id, "status": b.status, "adapter": b.adapter,
        "fingerprint": b.fingerprint, "prompt_ids": prompt_ids,
        "prompt_results": results,
        "pending_prompt_ids": [pid for pid in prompt_ids if results.get(pid) != "success"],
        "log": (b.log or [])[-60:],
        "created_at": (b.created_at.isoformat() if b.created_at else None),
        "done_at": (b.done_at.isoformat() if b.done_at else None),
        "prompts": prompts or {},
    }


def _prompt_result(stats: dict | None) -> str:
    """一个勾选项只有在全部平台都成功时才完成；任一处失败/跳过都保留到下一轮补采。"""
    if not stats:
        return "failed"
    if stats.get("hard_stop") or int(stats.get("errors") or 0) > 0:
        return "failed"
    if int(stats.get("skipped_platforms") or 0) > 0:
        return "skipped"
    return "success" if int(stats.get("records") or 0) > 0 else "failed"


def _save_prompt_result(batch_id: str, prompt_id: str, status: str) -> None:
    """逐条落盘，服务重启或浏览器中断后也能知道哪些勾选项已经成功。"""
    with SessionLocal() as s:
        b = s.get(m.CollectShareBatch, batch_id)
        if not b:
            return
        results = dict(b.prompt_results or {})
        results[prompt_id] = status
        b.prompt_results = results
        s.commit()


# --------------------------------------------------------------------------
# 管理端：创建 / 统计 / 删除
# --------------------------------------------------------------------------
class ShareCreateBody(BaseModel):
    prompt_ids: list[str]
    note: str = ""


@admin_router.post("/collect-assign")
def create_share(payload: ShareCreateBody, db: Session = Depends(get_db)):
    ids = [i for i in dict.fromkeys(payload.prompt_ids) if i]
    if len(ids) < MIN_SHARE:
        raise HTTPException(400, f"分配采集至少勾选 {MIN_SHARE} 条提问（当前 {len(ids)} 条），少量本机采集即可")
    prompts = db.query(m.Prompt).filter(m.Prompt.id.in_(ids)).all()
    if len(prompts) != len(ids):
        raise HTTPException(400, "部分提问不存在，请刷新后重试")
    brand_id = prompts[0].brand_id
    if any(p.brand_id != brand_id for p in prompts):
        raise HTTPException(400, "勾选的提问跨品牌，请按品牌分别分配")
    # AI 采集还有未完成勾选项时，也不能换用分配采集开始下一批。
    ai_batch = (
        db.query(m.PromptCollectBatch)
        .filter(
            m.PromptCollectBatch.brand_id == brand_id,
            m.PromptCollectBatch.status.in_(("running", "incomplete")),
        )
        .order_by(m.PromptCollectBatch.created_at.desc())
        .first()
    )
    if ai_batch:
        completed = set(ai_batch.completed_prompt_ids or [])
        pending = [pid for pid in (ai_batch.prompt_ids or []) if pid not in completed]
        raise HTTPException(
            400,
            f"AI 采集还有 {len(pending)} 个勾选项未完成，必须先全部采成功，"
            "不能切换到分配采集开始下一批",
        )
    # 上个分配采集没跑完时不允许创建新分配（防止多份分享同时抢占提问）。
    # 注意：批次是分享页领取时才创建的，新分享可能 0 批次，所以必须按分享级进度判断，
    # 而不是数未完成批次（否则从未被领取的分享会被漏掉，导致可以重复创建）。
    blocked: m.CollectShare | None = None
    for s0 in db.query(m.CollectShare).filter(m.CollectShare.brand_id == brand_id).all():
        pids0 = s0.prompt_ids or []
        if not pids0:
            continue
        done0: set[str] = set()
        for b0 in db.query(m.CollectShareBatch).filter(m.CollectShareBatch.share_id == s0.id).all():
            if b0.status == "done":
                done0.update(b0.prompt_ids or [])
        if len(done0 & set(pids0)) < len(pids0):
            blocked = s0
            break
    if blocked is not None:
        raise HTTPException(
            400, f"上一个分配采集还没完成（{blocked.note or '无说明'}，创建于 "
                 f"{(blocked.created_at.strftime('%m-%d %H:%M') if blocked.created_at else '未知')}），"
                 "等它全部采集完成、或删除该分享后，再创建新的分配")
    x = m.CollectShare(
        id=_new_id(), brand_id=brand_id, token=secrets.token_urlsafe(16),
        prompt_ids=ids, note=(payload.note or "").strip()[:200],
        created_by=(get_current_admin().username if get_current_admin() else ""),
        created_at=now_cn(),
    )
    db.add(x)
    admin = get_current_admin()
    db.add(m.AuditLog(team_id="", user_name=admin.username if admin else "system",
                      action="创建分配采集分享", target_type="collect_share", target_id=x.id,
                      target_name=x.note or f"{len(ids)} 条提问",
                      detail={"count": len(ids)}, ip="admin-console",
                      created_at=now_cn()))
    db.commit()
    return {**_row(x), "min_share": MIN_SHARE, "batch_size": BATCH_SIZE}


@admin_router.get("/collect-assign")
def list_shares(db: Session = Depends(get_db)):
    shares = db.query(m.CollectShare).order_by(m.CollectShare.created_at.desc()).all()
    out = []
    for s in shares:
        batches = db.query(m.CollectShareBatch).filter(m.CollectShareBatch.share_id == s.id).all()
        done_pids: set[str] = set()
        active_pids: set[str] = set()
        for b in batches:
            if b.status == "done":
                done_pids.update(b.prompt_ids or [])
            else:
                active_pids.update(b.prompt_ids or [])
        total = s.prompt_ids or []
        out.append({
            **_row(s),
            "total": len(total),
            "done": len(done_pids & set(total)),
            "active": len(active_pids & set(total)),
            "remaining": len([p for p in total if p not in done_pids and p not in active_pids]),
            "batches": len(batches),
            "done_batches": sum(1 for b in batches if b.status == "done"),
            # 已完成提问明细：管理端据此把"上批未完成、待采集"的提问默认勾选
            "done_pids": sorted(done_pids & set(total)),
        })
    return {"list": out, "batch_size": BATCH_SIZE}


@admin_router.delete("/collect-assign/{share_id}")
def delete_share(share_id: str, db: Session = Depends(get_db)):
    s = db.get(m.CollectShare, share_id)
    if not s:
        raise HTTPException(404, "share not found")
    db.query(m.CollectShareBatch).filter(m.CollectShareBatch.share_id == share_id).delete(synchronize_session=False)
    admin = get_current_admin()
    db.add(m.AuditLog(team_id="", user_name=admin.username if admin else "system",
                      action="删除分配采集分享", target_type="collect_share", target_id=share_id,
                      target_name=s.note or "", detail={}, ip="admin-console",
                      created_at=now_cn()))
    db.delete(s)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 公开端：领取 / 启动 / 进度（凭 token，无需登录）
# --------------------------------------------------------------------------
def _get_share(db: Session, token: str) -> m.CollectShare:
    s = db.query(m.CollectShare).filter(m.CollectShare.token == token).first()
    if not s:
        raise HTTPException(404, "分享链接无效或已删除")
    return s


def _load_prompt_texts(db: Session, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = db.query(m.Prompt).filter(m.Prompt.id.in_(ids)).all()
    return {p.id: (p.query_str or "") for p in rows}


@router.get("/{token}")
def open_share(token: str, fp: str, db: Session = Depends(get_db)):
    """打开分享页：按指纹领取一批（3 条）或返回已有批次；整单串行推进。"""
    fp = (fp or "").strip()[:64]
    if not fp:
        raise HTTPException(400, "缺少浏览器指纹")
    # 锁分享主记录，确保两个不同指纹同时打开时也只有一个能创建下一批。
    # MySQL 下 with_for_update 会在整个批次创建/提交期间串行化领取。
    s = (
        db.query(m.CollectShare)
        .filter(m.CollectShare.token == token)
        .with_for_update()
        .first()
    )
    if not s:
        raise HTTPException(404, "分享链接无效或已删除")
    total = s.prompt_ids or []

    # 已有未完成批次 → 直接返回（指纹绑定，刷新/重开都在）
    batch = (db.query(m.CollectShareBatch)
             .filter(m.CollectShareBatch.share_id == s.id,
                     m.CollectShareBatch.fingerprint == fp,
                     m.CollectShareBatch.status != "done")
             .order_by(m.CollectShareBatch.created_at.desc())
             .first())
    if batch:
        return {"share": {"note": s.note, "created_at": s.created_at.isoformat() if s.created_at else None},
                "batch": _batch_row(batch, _load_prompt_texts(db, batch.prompt_ids or [])),
                "exhausted": False}

    # 分享级闸门：任意指纹的一批未完成时，整单停在当前批，其他指纹也不能领取下一批。
    # 同一指纹的未完成批次已在上方原样返回；这里拦截的只会是另一个指纹。
    locked = (
        db.query(m.CollectShareBatch)
        .filter(
            m.CollectShareBatch.share_id == s.id,
            m.CollectShareBatch.status != "done",
        )
        .order_by(m.CollectShareBatch.created_at.desc())
        .first()
    )
    if locked:
        raise HTTPException(
            409,
            "当前分享还有上一批未完成，必须等该批全部勾选项采集成功后才能领取下一批",
        )

    # 分配新批次：取尚未被占用（未完成批次）且未完成的提问。
    # 已完成批次采过的提问视为已交付，绝不重复分配（否则采完刷新又能领到同样的提问）
    taken: set[str] = set()
    done_pids: set[str] = set()
    for b in db.query(m.CollectShareBatch).filter(m.CollectShareBatch.share_id == s.id).all():
        if b.status == "done":
            done_pids.update(b.prompt_ids or [])
        else:
            taken.update(b.prompt_ids or [])
    remaining = [p for p in total if p not in taken and p not in done_pids]
    if not remaining:
        return {"share": {"note": s.note}, "batch": None, "exhausted": True}

    assign = remaining[:BATCH_SIZE]
    batch = m.CollectShareBatch(
        id=_new_id(), share_id=s.id, fingerprint=fp, prompt_ids=assign,
        adapter="browser", status="assigned", prompt_results={}, log=[], created_at=now_cn(),
    )
    db.add(batch)
    db.commit()
    return {"share": {"note": s.note, "created_at": s.created_at.isoformat() if s.created_at else None},
            "batch": _batch_row(batch, _load_prompt_texts(db, assign)),
            "exhausted": False, "batch_size": BATCH_SIZE}


class StartBody(BaseModel):
    fp: str
    adapter: str = "browser"   # 仅支持 browser（分配采集不做 AI 接口采集）
    headless: bool = False     # 采集浏览器是否无头运行；工作台默认有头（勾选框透传）


@router.post("/{token}/start")
def start_batch(token: str, payload: StartBody, db: Session = Depends(get_db)):
    fp = (payload.fp or "").strip()[:64]
    s = _get_share(db, token)
    batch = (db.query(m.CollectShareBatch)
             .filter(m.CollectShareBatch.share_id == s.id,
                     m.CollectShareBatch.fingerprint == fp,
                     m.CollectShareBatch.status != "done")
             .order_by(m.CollectShareBatch.created_at.desc())
             .first())
    if not batch:
        raise HTTPException(404, "没有进行中的批次，请刷新页面重新领取")
    if batch.id in _RUNNING or batch.status == "running":
        return {"ok": True, "status": "running"}
    if payload.adapter != "browser":
        raise HTTPException(400, "分配采集仅支持浏览器通道，请先完成登录配置")
    # 风控冷却：风控中止后 10 分钟内不允许重新启动（防止绕过页面倒计时直接调接口）
    if batch.status == "failed" and batch.done_at:
        left = (batch.done_at + COOLDOWN) - now_cn()
        if left.total_seconds() > 0:
            mm, ss = divmod(int(left.total_seconds()), 60)
            raise HTTPException(
                400, f"上次采集触发平台风控，冷却中：还剩约 {mm} 分 {ss} 秒，"
                     "期间请勿重新采集，避免加重风控")

    # 完成配置才允许采集：批次涉及的平台必须全部按指纹完成登录
    platforms = _required_platforms(db, s, batch.prompt_ids or [])
    missing = [p["code"] for p in _platform_states(platforms, fp) if not p["configured"]]
    if missing:
        raise HTTPException(400, f"还有平台未完成登录配置：{', '.join(missing)}，请先配置再开始采集")

    # 指纹 → 专属浏览器档案目录（保留该访客的浏览器登录信息）
    profile_dir = _profile_dir(fp)
    os.makedirs(profile_dir, exist_ok=True)

    batch.adapter = "browser"
    batch.profile_dir = profile_dir
    batch.status = "running"
    batch.log = (batch.log or []) + [
        f"[{now_cn().strftime('%H:%M:%S')}] 批次启动：{len(batch.prompt_ids or [])} 条提问 · "
        f"浏览器通道（指纹 {fp[:8]}… · {'无头' if payload.headless else '有头'}）"
    ]
    db.commit()

    _RUNNING.add(batch.id)
    stop_evt = threading.Event()
    _STOP_EVENTS[batch.id] = stop_evt
    threading.Thread(target=_run_batch, args=(batch.id, bool(payload.headless), stop_evt), daemon=True).start()
    return {"ok": True, "status": "running"}


def _run_batch(batch_id: str, headless: bool = False, stop_evt: threading.Event | None = None) -> None:
    logs: list[str] = []

    def log(msg: str) -> None:
        logs.append(f"[{now_cn().strftime('%H:%M:%S')}] {msg}")
        try:
            with SessionLocal() as s:
                b = s.get(m.CollectShareBatch, batch_id)
                if b:
                    b.log = (b.log or []) + logs[-1:]
                    s.commit()
        except Exception:  # noqa: BLE001
            pass

    aborted = False
    stopped = False   # 手动停止（区别于风控中止：不触发 10 分钟冷却）
    incomplete_reason = ""
    try:
        import random
        import time as _t

        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            pids = list(b.prompt_ids or []) if b else []
            profile_dir = (b.profile_dir if b else "") or ""
            results = dict(b.prompt_results or {}) if b else {}
        log(f"共 {len(pids)} 条，逐条采集中…")
        attempted = 0
        for i, pid in enumerate(pids, 1):
            if stop_evt is not None and stop_evt.is_set():
                stopped = True
                break
            with SessionLocal() as s:
                b = s.get(m.CollectShareBatch, batch_id)
                results = dict(b.prompt_results or {}) if b else {}
            if results.get(pid) == "success":
                log(f"—— 第 {i}/{len(pids)} 条 ——")
                log("完成：此前的成功结果已保留，本次不重复采集")
                continue
            # 拟人间隔：连续提问触发平台频率风控（如千问滑块），条与条之间随机停一会
            if attempted > 0:
                gap = random.uniform(15, 30)
                log(f"等待 {gap:.0f} 秒（拟人间隔，降低触发风控概率）…")
                # 等待期间也响应停止：Event.wait 等价于可打断的 sleep
                if stop_evt is not None and stop_evt.wait(gap):
                    stopped = True
                    break
                _t.sleep(0)
            attempted += 1
            log(f"—— 第 {i}/{len(pids)} 条 ——")
            hard = ""
            try:
                st = collector.run_single_prompt(pid, "browser", log_fn=log, profile_dir=profile_dir,
                                                 headless=headless)
                hard = (st or {}).get("hard_stop") or ""
                result_status = _prompt_result(st)
                _save_prompt_result(batch_id, pid, result_status)
                if result_status == "success":
                    log(f"完成：新增 {st.get('records', 0)} 条回答，引用 {st.get('citations', 0)} 条")
                else:
                    incomplete_reason = (
                        st.get("last_error")
                        or f"成功 {st.get('records', 0)}、失败 {st.get('errors', 0)}、"
                           f"跳过 {st.get('skipped_platforms', 0)}"
                    )
                    log(f"{'跳过' if result_status == 'skipped' else '失败'}：{incomplete_reason}")
            except SystemExit as e:
                incomplete_reason = str(e)
                _save_prompt_result(batch_id, pid, "failed")
                log(f"失败：{e}")
            except Exception as exc:  # noqa: BLE001
                incomplete_reason = str(exc)
                _save_prompt_result(batch_id, pid, "failed")
                log(f"失败：{exc}")
            if hard:
                # 触发风控/登录失效：立即中止本批，绝不接着采下一条（只会加重风控）
                from ..failures import LABELS as _FL
                log(f"⚠ 触发{_FL.get(hard, hard)}，本批剩余提问已中止；"
                    "未采集的提问保留在批次中，建议等 10 分钟以上再在本页重试")
                aborted = True
                break
            if incomplete_reason:
                log("本批仍有勾选项未完成，已停止推进下一批；请重试未完成项，全部成功后才释放")
                break
        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            if b:
                results = dict(b.prompt_results or {})
                pending = [pid for pid in (b.prompt_ids or []) if results.get(pid) != "success"]
                if stopped:
                    b.status = "incomplete"
                    b.done_at = None
                    b.log = (b.log or []) + [
                        "已手动停止采集；未完成项保留，全部成功前不能进入下一批"
                    ]
                elif aborted:
                    b.status = "failed"
                    b.done_at = now_cn()   # 风控冷却起点：前端/后端据此锁定 10 分钟
                    b.log = (b.log or []) + [
                        "本批因平台风控中止；未完成项保留，全部成功前不能进入下一批"
                    ]
                elif pending:
                    b.status = "incomplete"
                    b.done_at = None
                    b.log = (b.log or []) + [
                        f"本批仍有 {len(pending)} 个勾选项未完成，未释放分配名额"
                    ]
                else:
                    b.status = "done"
                    b.done_at = now_cn()
                    b.log = (b.log or []) + ["本批采集完成，分配数据已释放"]
                s.commit()
    except Exception as exc:  # noqa: BLE001
        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            if b:
                b.status = "incomplete"
                b.done_at = None
                b.log = (b.log or []) + [f"批次异常终止：{exc}"]
                s.commit()
    finally:
        _RUNNING.discard(batch_id)
        _STOP_EVENTS.pop(batch_id, None)


def _batch_adapter(batch_id: str) -> str:
    try:
        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            return (b.adapter if b else "http") or "http"
    except Exception:  # noqa: BLE001
        return "http"


@router.get("/{token}/status")
def batch_status(token: str, fp: str, db: Session = Depends(get_db)):
    s = _get_share(db, token)
    b = (db.query(m.CollectShareBatch)
         .filter(m.CollectShareBatch.share_id == s.id, m.CollectShareBatch.fingerprint == fp)
         .order_by(m.CollectShareBatch.created_at.desc())
         .first())
    if not b:
        raise HTTPException(404, "没有领取记录，请刷新页面")
    prompts = _load_prompt_texts(db, b.prompt_ids or [])
    # 新批次按逐 query 结果计进度；旧批次回退到日志解析。
    results = dict(b.prompt_results or {})
    if results:
        done_count = sum(1 for pid in (b.prompt_ids or []) if results.get(pid) == "success")
    else:
        done_count = sum(
            1 for line in (b.log or [])
            if line.split("] ", 1)[-1].startswith(("完成：", "跳过：", "失败："))
        )
    return {**_batch_row(b, prompts), "done_count": min(done_count, len(b.prompt_ids or [])),
            "released": b.status == "done"}


class StopBody(BaseModel):
    fp: str
    force: bool = False   # 强制停止：杀掉该指纹档案的浏览器进程（当前提问卡住时用）


def _kill_profile_browsers(fp: str) -> int:
    """强制停止：杀掉命令行里带有该指纹档案目录的浏览器进程树。
    卡在验证码/页面无响应时协作式停止等不到当前条结束，直接杀浏览器让 Playwright 立即报错退出。"""
    profile = _profile_dir(fp)
    marker = os.path.normpath(profile).lower()
    killed = 0
    try:
        if os.name == "nt":
            import subprocess
            script = (
                "Get-CimInstance Win32_Process | "
                f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
                "Select-Object -ExpandProperty ProcessId"
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                               capture_output=True, text=True, timeout=20)
            for line in (r.stdout or "").split():
                pid = line.strip()
                if pid.isdigit() and int(pid) != os.getpid():
                    subprocess.run(["taskkill", "/PID", pid, "/T", "/F"],
                                   capture_output=True, timeout=15)
                    killed += 1
        else:
            import subprocess
            r = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True, timeout=15)
            for pid in (r.stdout or "").split():
                if pid.strip().isdigit() and int(pid) != os.getpid():
                    subprocess.run(["pkill", "-f", marker], capture_output=True, timeout=15)
                    killed = 1
                    break
    except Exception:  # noqa: BLE001
        pass
    return killed


@router.post("/{token}/stop")
def stop_batch(token: str, payload: StopBody, db: Session = Depends(get_db)):
    """手动停止本指纹正在进行的采集批次。
    普通：协作式中止，当前这条采完即停；force：直接杀浏览器进程立即中断。"""
    fp = (payload.fp or "").strip()[:64]
    s = _get_share(db, token)
    b = (db.query(m.CollectShareBatch)
         .filter(m.CollectShareBatch.share_id == s.id, m.CollectShareBatch.fingerprint == fp,
                 m.CollectShareBatch.status == "running")
         .order_by(m.CollectShareBatch.created_at.desc())
         .first())
    if not b:
        raise HTTPException(400, "当前没有正在进行的采集")
    if b.id not in _RUNNING:
        # 孤儿批次：服务重启等导致采集线程丢失，直接复位为可重新开始
        b.status = "assigned"
        b.log = (b.log or []) + ["采集线程已丢失（如服务重启），批次已复位，可重新开始"]
        s.commit()
        return {"ok": True, "status": "reset"}
    evt = _STOP_EVENTS.get(b.id)
    if evt is None:
        raise HTTPException(400, "停止信号未就绪，请稍候 1-2 秒再点一次")
    evt.set()
    if payload.force:
        killed = _kill_profile_browsers(fp)
        if killed:
            b.log = (b.log or []) + ["已执行强制停止：关闭采集浏览器进程"]
            s.commit()
        return {"ok": True, "status": "force_stopping", "killed": killed}
    return {"ok": True, "status": "stopping"}


# --------------------------------------------------------------------------
# 浏览器采集配置：按指纹逐平台登录（登录窗口在采集服务器屏幕上弹出）
# --------------------------------------------------------------------------
def _required_platforms(db: Session, s: m.CollectShare, prompt_ids: list[str]) -> list[dict]:
    """批次实际会采集的平台：各提问勾选 > 品牌默认 collect_platforms > 品牌启用平台。"""
    prompts = db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids or [])).all()
    codes: list[str] = []
    for p in prompts:
        for x in (p.platforms or []):
            if x and x not in codes:
                codes.append(x)
    if not codes:
        brand = db.get(m.Brand, s.brand_id)
        for x in (getattr(brand, "collect_platforms", None) or []):
            if x and x not in codes:
                codes.append(x)
    if not codes:
        for c in (db.query(m.BrandPlatformConfig)
                  .filter(m.BrandPlatformConfig.brand_id == s.brand_id,
                          m.BrandPlatformConfig.enabled.is_(True))
                  .all()):
            if c.platform_code not in codes:
                codes.append(c.platform_code)

    names = {p.code: p.name for p in db.query(m.Platform).filter(m.Platform.code.in_(codes or ["-"])).all()}
    cfgs = {c.platform_code: (c.execution_config or {}) for c in
            db.query(m.BrandPlatformConfig)
            .filter(m.BrandPlatformConfig.brand_id == s.brand_id,
                    m.BrandPlatformConfig.platform_code.in_(codes or ["-"]))
            .all()}
    out = []
    for code in codes:
        out.append({"code": code, "name": names.get(code, code),
                    "chat_url": (cfgs.get(code) or {}).get("chat_url", "")})
    return out


def _platform_states(platforms: list[dict], fp: str) -> list[dict]:
    profile = _profile_dir(fp)
    out = []
    for p in platforms:
        configured = os.path.isfile(_login_flag(profile, p["code"]))
        out.append({**p, "configured": configured})
    return out


@router.get("/{token}/platforms")
def share_platforms(token: str, fp: str, db: Session = Depends(get_db)):
    """分享页配置清单：批次涉及的平台 + 每个平台按指纹是否已完成登录。"""
    fp = (fp or "").strip()[:64]
    s = _get_share(db, token)
    # 尚无批次时用整单提问算平台范围（领取后即为本批平台，二者通常一致）
    batch = (db.query(m.CollectShareBatch)
             .filter(m.CollectShareBatch.share_id == s.id,
                     m.CollectShareBatch.fingerprint == fp)
             .order_by(m.CollectShareBatch.created_at.desc())
             .first())
    pids = (batch.prompt_ids if batch and batch.prompt_ids else s.prompt_ids) or []
    platforms = _platform_states(_required_platforms(db, s, pids), fp)
    return {"platforms": platforms, "all_configured": all(p["configured"] for p in platforms) if platforms else False}


class FpPlatformBody(BaseModel):
    fp: str
    platform: str
    headless: bool = False   # 登录窗口是否无头运行；默认有头（工作台默认弹可见窗口）


@router.post("/{token}/login")
def share_login(token: str, payload: FpPlatformBody, db: Session = Depends(get_db)):
    """按指纹启动某平台的登录配置：服务器弹出有头浏览器（用该指纹专属档案目录）。"""
    if importlib.util.find_spec("playwright") is None and importlib.util.find_spec("patchright") is None:
        raise HTTPException(400, "服务器未安装 playwright/patchright，无法进行浏览器采集")
    fp = (payload.fp or "").strip()[:64]
    s = _get_share(db, token)
    job = _LOGIN_JOBS.get(fp)
    if job and job.get("status") == "running":
        # 同平台重复点击：幂等返回；不同平台：明确拒绝，防止误把 A 平台的登录流程当成 B 平台的
        if job.get("platform") == payload.platform:
            return {"ok": True, "status": "running"}
        raise HTTPException(
            400, f"平台 {job.get('platform')} 的登录窗口还没关闭（流程进行中）。"
                 "请先在该窗口完成登录并点「我已登录，保存」，再配置其他平台——"
                 "每个平台的登录要分别保存，不能共用一个窗口")
    platforms = _required_platforms(db, s, s.prompt_ids or [])
    target = next((p for p in platforms if p["code"] == payload.platform), None)
    if not target:
        raise HTTPException(404, "平台不在本任务的采集范围内")
    if not target["chat_url"]:
        raise HTTPException(400, f"平台 {payload.platform} 未配置对话页地址 chat_url，请联系管理员在 AI 采集设置里补齐")

    profile = _profile_dir(fp)
    os.makedirs(profile, exist_ok=True)
    evt = threading.Event()
    _LOGIN_EVENTS[fp] = evt
    _LOGIN_JOBS[fp] = {"status": "running", "platform": target["code"], "log":
                       [f"准备打开 {target['chat_url']}，请在弹出的浏览器窗口完成登录"], "error": ""}
    threading.Thread(target=_bg_share_login, args=(fp, target["code"], target["chat_url"], evt, bool(payload.headless)), daemon=True).start()
    return {"ok": True, "status": "running"}


def _bg_share_login(fp: str, platform: str, chat_url: str, evt: threading.Event, headless: bool = False) -> None:
    job = _LOGIN_JOBS[fp]

    def log(msg: str) -> None:
        job["log"] = (job.get("log") or [])[-30:] + [msg]

    profile = _profile_dir(fp)
    try:
        try:
            from patchright.sync_api import sync_playwright
        except ImportError:
            from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            channel = "chrome"
            try:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, channel=channel, headless=headless,
                    no_viewport=True, locale="zh-CN",
                )
            except Exception:  # noqa: BLE001
                channel = ""
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, headless=headless, no_viewport=True, locale="zh-CN",
                )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            log(f"已打开浏览器（{'系统 Chrome' if channel else '内置 Chromium'}{' · 无头运行' if headless else ''}），请在窗口内登录 {platform}")
            page.goto(chat_url, wait_until="domcontentloaded")
            deadline = datetime.now().timestamp() + 600
            while not evt.is_set() and datetime.now().timestamp() < deadline:
                threading.Event().wait(1.5)
                try:
                    if len(ctx.pages) == 0:
                        raise RuntimeError("浏览器窗口被关闭，登录未保存")
                except RuntimeError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            if not evt.is_set():
                raise RuntimeError("等待登录超时（10 分钟）：请在弹出的窗口内完成登录后，回到本页点「我已登录，保存」")
            # 用户可能已手动关闭窗口（持久化档案目录里登录态仍在），关闭句柄失败不影响保存
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
        # 留下配置完成标记：start 接口据此判断"该指纹该平台已配置"
        with open(_login_flag(profile, platform), "w", encoding="utf-8") as f:
            f.write(now_cn().isoformat())
        log(f"登录态已保存到指纹档案（{platform}）")
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "failed"
        job["error"] = str(exc)
        log(f"失败：{exc}")
    finally:
        _LOGIN_EVENTS.pop(fp, None)


@router.post("/{token}/login/save")
def share_login_save(token: str, payload: FpPlatformBody):
    """访客在该平台登录完成后点「我已登录，保存」，关闭浏览器窗口并落标记。"""
    fp = (payload.fp or "").strip()[:64]
    evt = _LOGIN_EVENTS.get(fp)
    if not evt:
        raise HTTPException(400, "没有进行中的登录流程，请先点「去登录」")
    evt.set()
    return {"ok": True}


@router.get("/{token}/login/status")
def share_login_status(token: str, fp: str):
    fp = (fp or "").strip()[:64]
    return {"job": _LOGIN_JOBS.get(fp) or {"status": "idle"}}


class FpBody(BaseModel):
    fp: str


def _clear_platform_cookies(profile: str, chat_url: str) -> None:
    """尽力清除该平台域名下的 Cookie（同一指纹档案被多平台共用，只摘该平台域）。"""
    from urllib.parse import urlparse
    host = (urlparse(chat_url or "").hostname or "").lower()
    if not host:
        return
    try:
        try:
            from patchright.sync_api import sync_playwright
        except ImportError:
            from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            try:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, channel="chrome", headless=True)
            except Exception:  # noqa: BLE001
                ctx = p.chromium.launch_persistent_context(user_data_dir=profile, headless=True)
            try:
                for ck in ctx.cookies():
                    dom = (ck.get("domain") or "").lstrip(".").lower()
                    if not dom:
                        continue
                    # 该平台自身域 或 其父域（.moonshot.cn 这类共享 Cookie）
                    if host == dom or host.endswith("." + dom):
                        try:
                            ctx.clear_cookies(name=ck.get("name"), domain=ck.get("domain"),
                                              path=ck.get("path") or "/")
                        except Exception:  # noqa: BLE001
                            pass
            finally:
                ctx.close()
    except Exception:  # noqa: BLE001
        pass


class FpPlatformBody2(BaseModel):
    fp: str
    platform: str


@router.post("/{token}/reset-platform")
def reset_platform(token: str, payload: FpPlatformBody2, db: Session = Depends(get_db)):
    """清除单个平台的登录数据：删该平台登录标记 + 尽力清掉该平台域 Cookie，需重新登录该平台。"""
    fp = (payload.fp or "").strip()[:64]
    if not re.fullmatch(r"[0-9a-fA-F_-]{8,64}", fp or ""):
        raise HTTPException(400, "浏览器指纹格式不正确")
    s = _get_share(db, token)
    job = _LOGIN_JOBS.get(fp)
    if job and job.get("status") == "running":
        raise HTTPException(400, "登录流程进行中，请先点「我已登录，保存」或等浏览器窗口关闭后再清除")
    running = (db.query(m.CollectShareBatch)
               .filter(m.CollectShareBatch.share_id == s.id,
                       m.CollectShareBatch.fingerprint == fp,
                       m.CollectShareBatch.status == "running")
               .first())
    if running:
        raise HTTPException(400, "本批采集正在进行，无法清除登录数据；请等采集完成或中止后再试")
    platforms = _required_platforms(db, s, s.prompt_ids or [])
    target = next((p for p in platforms if p["code"] == payload.platform), None)
    if not target:
        raise HTTPException(404, "平台不在本任务的采集范围内")
    profile = _profile_dir(fp)
    flag = _login_flag(profile, payload.platform)
    had = os.path.isfile(flag)
    if had:
        try:
            os.remove(flag)
        except OSError:
            pass
    cleared = False
    if os.path.isdir(profile):
        _clear_platform_cookies(profile, target.get("chat_url") or "")
        cleared = True
    return {"ok": True, "had": had, "cookies_cleared": cleared}


@router.post("/{token}/reset")
def reset_fingerprint(token: str, payload: FpBody, db: Session = Depends(get_db)):
    """清除该指纹的全部登录档案：删除浏览器 profile 目录（含各平台登录标记），需重新登录。"""
    fp = (payload.fp or "").strip()[:64]
    # 指纹仅允许十六进制/连字符/下划线，防止拼出越权路径
    if not re.fullmatch(r"[0-9a-fA-F_-]{8,64}", fp or ""):
        raise HTTPException(400, "浏览器指纹格式不正确")
    s = _get_share(db, token)
    job = _LOGIN_JOBS.get(fp)
    if job and job.get("status") == "running":
        raise HTTPException(400, "登录流程进行中，请先点「我已登录，保存」或等浏览器窗口关闭后再清除")
    running = (db.query(m.CollectShareBatch)
               .filter(m.CollectShareBatch.share_id == s.id,
                       m.CollectShareBatch.fingerprint == fp,
                       m.CollectShareBatch.status == "running")
               .first())
    if running:
        raise HTTPException(400, "本批采集正在进行，无法清除登录数据；请等采集完成或中止后再试")
    profile = _profile_dir(fp)
    existed = os.path.isdir(profile)
    if existed:
        shutil.rmtree(profile, ignore_errors=True)
    return {"ok": True, "removed": existed}

"""回归：分享创建时的整池预留批次不能整批交给桌面/网页指纹。

业务规则：每个指纹每天只领 3 条（BATCH_SIZE），第二天释放后可再领。
分享创建时会预建 __unbound__ 批次（持有全部提问）供安卓扫码；
桌面/网页首个领取方必须另建 3 条批次，而不是直接接管整池。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="share_batch_size_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'share.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _seed(db, n: int, tag: str):
    brand = m.Brand(id=f"brand-{tag}", brand_name=f"批量测试-{tag}")
    prompts = [
        m.Prompt(id=f"p-{tag}-{i}", brand_id=brand.id, query_str=f"问题 {tag} {i}",
                 platforms=["deepseek"])
        for i in range(n)
    ]
    db.add_all([brand, *prompts])
    db.commit()
    share = m.CollectShare(
        id=f"share-{tag}", brand_id=brand.id, token=f"token-{tag}",
        prompt_ids=[p.id for p in prompts], note="", created_at=now_cn(),
    )
    locked = m.CollectShareBatch(
        id=f"batch-{tag}-unbound", share_id=share.id, fingerprint="__unbound__",
        prompt_ids=[p.id for p in prompts], adapter="browser", status="assigned",
        prompt_results={}, platform_results={}, log=[], created_at=now_cn(),
    )
    db.add_all([share, locked])
    db.commit()
    return share, locked


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()

    # 大池（10 条）：首个指纹只领 3 条，预留批次保持未绑定
    share, locked = _seed(db, 10, "big")
    _, batch_a, exhausted = collect_share._claim_batch(db, share.token, "fp-a")
    assert not exhausted and batch_a is not None
    assert len(batch_a.prompt_ids) == collect_share.BATCH_SIZE, batch_a.prompt_ids
    assert batch_a.id != locked.id, "不能接管整池预留批次"
    db.refresh(locked)
    assert locked.fingerprint == "__unbound__", locked.fingerprint
    assert locked.status == "assigned", locked.status
    assert len(locked.prompt_ids) == 10

    # 同一指纹续用同一批
    _, again, _ = collect_share._claim_batch(db, share.token, "fp-a")
    assert again.id == batch_a.id

    # 另一个指纹领到另外 3 条，不重叠
    _, batch_b, _ = collect_share._claim_batch(db, share.token, "fp-b")
    assert len(batch_b.prompt_ids) == collect_share.BATCH_SIZE
    assert set(batch_b.prompt_ids) & set(batch_a.prompt_ids) == set()

    # 小池（3 条）：保持旧行为，直接绑定预留批次
    share_s, locked_s = _seed(db, collect_share.BATCH_SIZE, "small")
    _, batch_c, _ = collect_share._claim_batch(db, share_s.token, "fp-c")
    assert batch_c.id == locked_s.id, (batch_c.id, locked_s.id)
    assert batch_c.fingerprint == "fp-c"

    print("OK: 大池首指纹 3 条、续用同一批、不同指纹不重叠；小池直接绑定预留批次")
    db.close()


if __name__ == "__main__":
    main()

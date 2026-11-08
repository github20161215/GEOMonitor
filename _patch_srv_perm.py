"""在线上版本的 admin.py / auth_admin.py 上打补丁（恢复后重放本次改动）。

用法：python patch_srv.py <admin.py> <auth_admin.py>
"""
import io
import sys

ADMIN = sys.argv[1]
AUTH = sys.argv[2]
src = io.open(ADMIN, encoding="utf-8").read()
orig = src


def once(old, new):
    global src
    assert src.count(old) == 1, f"锚点命中 {src.count(old)} 次：{old[:60]}"
    src = src.replace(old, new)


# 1) 删除提问分组：仅超管
once(
    'def delete_group(group_id: str, db: Session = Depends(get_db)):\n    g = db.get(m.PromptGroup, group_id)',
    'def delete_group(group_id: str, db: Session = Depends(get_db)):\n'
    '    _require_super_only("删除提问分组")\n'
    '    g = db.get(m.PromptGroup, group_id)',
)

# 2) 删除提问（连带采集数据）：仅超管
once(
    'def delete_prompt(prompt_id: str, db: Session = Depends(get_db)):\n    p = db.get(m.Prompt, prompt_id)',
    'def delete_prompt(prompt_id: str, db: Session = Depends(get_db)):\n'
    '    _require_super_only("删除提问（含采集数据）")\n'
    '    p = db.get(m.Prompt, prompt_id)',
)

# 3) 删除统计指标定义：仅超管
once(
    'def delete_metric_def(def_id: str, db: Session = Depends(get_db)):\n    x = db.get(m.MetricDef, def_id)',
    'def delete_metric_def(def_id: str, db: Session = Depends(get_db)):\n'
    '    _require_super_only("删除统计指标定义")\n'
    '    x = db.get(m.MetricDef, def_id)',
)

# 4) 评分锁定线与前端一致（>93 锁定），超管可 force 强制重评
once(
    'SCORE_LOCK_THRESHOLD = 95   # 评分高于该值的文章视为已达优，禁止再评分（避免无意义重复消耗）',
    'SCORE_LOCK_THRESHOLD = 93   # 评分锁定线：高于该值视为已达优，禁止再评分（超管可 ?force=1 强制重评）',
)

once(
    '''@router.post("/articles/{article_id}/score")
def score_article(article_id: str, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    if (a.quality_score or 0) > SCORE_LOCK_THRESHOLD:
        raise HTTPException(
            400, f"该文章当前 {a.quality_score} 分，已超过 {SCORE_LOCK_THRESHOLD} 分，无需再评分")
    me = get_current_admin()
    return _score_article(db, a, std_owner_id=(me.id if me else None))''',
    '''@router.post("/articles/{article_id}/score")
def score_article(article_id: str, force: int = 0, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    me = get_current_admin()
    if (a.quality_score or 0) > SCORE_LOCK_THRESHOLD and not (force and me and me.is_super):
        raise HTTPException(
            409,
            f"该文章当前 {a.quality_score} 分，已超过 {SCORE_LOCK_THRESHOLD} 分并自动锁定评分；"
            "如确需重评，请由超级管理员强制评分")
    return _score_article(db, a, std_owner_id=(me.id if me else None))''',
)

assert src != orig
io.open(ADMIN, "w", encoding="utf-8", newline="\n").write(src)

# ---------------- auth_admin.py：补两个授权栏目（保留线上 share-shot 逻辑） ----------------
a = io.open(AUTH, encoding="utf-8").read()
a0 = a


def aonce(old, new):
    global a
    assert a.count(old) == 1, f"auth 锚点命中 {a.count(old)} 次：{old[:60]}"
    a = a.replace(old, new)


aonce(
    '    "overview", "brand", "prompts", "records", "styleProfiles",\n'
    '    "knowledge", "articles", "products", "issues", "reports", "audit",',
    '    "overview", "brand", "prompts", "records", "metricDefs", "collectRuns",\n'
    '    "styleProfiles", "knowledge", "articles", "products", "issues", "reports", "audit",',
)
aonce(
    '    ("/verification-standard", "brand"),\n',
    '    ("/verification-standard", "brand"),\n'
    '    ("/metric-defs", "metricDefs"),\n'
    '    ("/collection-runs", "collectRuns"),\n',
)
assert a != a0
io.open(AUTH, "w", encoding="utf-8", newline="\n").write(a)
print("patched OK")

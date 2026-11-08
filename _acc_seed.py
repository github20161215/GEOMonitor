"""验收用种子数据：team / brand / prompt_group / prompt（写进临时 SQLite）。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import SessionLocal  # noqa: E402
from app import models as m  # noqa: E402

TEAM = "t_acc_1"
BRAND = "b_acc_1"
GROUP = "g_acc_1"
PROMPT = "p_acc_1"

db = SessionLocal()
try:
    if not db.get(m.Team, TEAM):
        db.add(m.Team(id=TEAM, name="验收测试团队"))
    if not db.get(m.Brand, BRAND):
        db.add(m.Brand(id=BRAND, team_id=TEAM, brand_name="验收品牌"))
    if not db.get(m.PromptGroup, GROUP):
        db.add(m.PromptGroup(id=GROUP, brand_id=BRAND, title_name="验收分组"))
    if not db.get(m.Prompt, PROMPT):
        db.add(m.Prompt(id=PROMPT, brand_id=BRAND, group_id=GROUP, query_str="验收用提问：哪个品牌值得推荐？"))
    db.commit()
    print(f"seeded team={TEAM} brand={BRAND} group={GROUP} prompt={PROMPT}")
finally:
    db.close()

"""Per-user reading goals (yearly book target + daily minutes target)."""
from fastapi import APIRouter
from pydantic import BaseModel, Field

from .. import db
from ..auth import UserDep

router = APIRouter(prefix="/api")


class GoalsReq(BaseModel):
    yearly_books: int = Field(ge=0, le=1000)
    daily_minutes: int = Field(ge=0, le=1440)


def _compute_goals(user_id: int) -> dict:
    with db.conn() as con:
        g = con.execute("SELECT yearly_books, daily_minutes FROM reading_goals WHERE user_id=?",
                        (user_id,)).fetchone()
        yearly = g["yearly_books"] if g else 0
        daily = g["daily_minutes"] if g else 0
        finished_year = con.execute(
            """SELECT COUNT(*) c FROM reading_progress rp
               WHERE rp.user_id=? AND rp.pct>=100 AND rp.updated_at >= datetime('now', 'start of year')""",
            (user_id,),
        ).fetchone()["c"]
        minutes_today = round(con.execute(
            """SELECT COALESCE(SUM(minutes), 0) m FROM reading_sessions
               WHERE user_id=? AND date(ts) = date('now')""",
            (user_id,),
        ).fetchone()["m"])
    return {
        "yearly_books": yearly,
        "daily_minutes": daily,
        "finished_year": finished_year,
        "minutes_today": minutes_today,
        "yearly_pct": min(100, round((finished_year / yearly) * 100)) if yearly > 0 else 0,
        "daily_pct": min(100, round((minutes_today / daily) * 100)) if daily > 0 else 0,
    }


@router.get("/goals")
def get_goals(user=UserDep):
    return _compute_goals(user["id"])


@router.put("/goals")
def put_goals(req: GoalsReq, user=UserDep):
    with db.conn() as con:
        con.execute(
            """INSERT INTO reading_goals(user_id, yearly_books, daily_minutes, updated_at)
               VALUES(?,?,?,datetime('now'))
               ON CONFLICT(user_id) DO UPDATE SET
                 yearly_books=excluded.yearly_books,
                 daily_minutes=excluded.daily_minutes,
                 updated_at=datetime('now')""",
            (user["id"], req.yearly_books, req.daily_minutes),
        )
    return _compute_goals(user["id"])

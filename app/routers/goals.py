"""Per-user reading goals (yearly book target + daily minutes target)."""
from fastapi import APIRouter
from pydantic import BaseModel, Field

from .. import reading_activity
from ..auth import UserDep

router = APIRouter(prefix="/api")


class GoalsReq(BaseModel):
    yearly_books: int = Field(ge=0, le=1000)
    daily_minutes: int = Field(ge=0, le=1440)


@router.get("/goals")
def get_goals(user=UserDep):
    return reading_activity.get_reading_goals(user["id"])


@router.put("/goals")
def put_goals(req: GoalsReq, user=UserDep):
    return reading_activity.set_reading_goals(user["id"], req.yearly_books, req.daily_minutes)

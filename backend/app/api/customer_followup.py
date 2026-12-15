from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.customer_followup import Followup
from app.services import customer_followup as service

router = APIRouter(prefix="/api/customer-followup", tags=["客服待办"],
                   dependencies=[Depends(get_current_user)])


@router.get("")
def dashboard(db: Session = Depends(get_db)):
    return service.board(db)


@router.get("/pending-count")
def pending_count(db: Session = Depends(get_db)):
    return {"count": sum(1 for _ in service.visible_rows(db, open_only=True))}


class Decision(BaseModel):
    revision: int = Field(ge=1)
    state: Literal["open", "done", "dismissed"]


@router.post("/{key}/state")
def decide(key: str, change: Decision, db: Session = Depends(get_db),
           user=Depends(require_role("admin", "operator"))):
    row = db.scalar(select(Followup).where(Followup.key == key).with_for_update())
    if not row:
        raise HTTPException(404, "事项不存在")
    if row.revision != change.revision:
        raise HTTPException(409, "这条待办已更新，请刷新后重新查看")
    service.record(row, change.state, user.username)
    db.commit()
    return {"ok": True}

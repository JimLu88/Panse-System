from datetime import date
from hashlib import sha256
from typing import Literal
from fastapi.responses import Response
from app.models.import_file import ImportedFile
from app.services import import_storage
from app.page_permissions import is_user_allowed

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
def dashboard(db: Session = Depends(get_db), user=Depends(get_current_user),
              start: date | None = None, end: date | None = None):
    if start or end:
        start, end = start or end, end or start
        if start > end or end > service.last_shift_day():
            raise HTTPException(422, "请选择已结束的客服班次，今天的记录从 23:30 起可查")
    return service.board(db, start=start, end=end, include_sheets=is_user_allowed(user.role, user.page_perms, "/api/orders"))


@router.get("/{key}/sheets/{file_id}")
def sheet(key: str, file_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not all(is_user_allowed(user.role, user.page_perms, p) for p in ("/api/orders", "/api/customer-followup")):
        raise HTTPException(403, "需要订单和客服待办权限")
    missing = HTTPException(404, "没有有效制单图")
    row = db.get(Followup, key)
    if not row:
        raise missing
    number = row.fact.get("order_no")
    order = service.linked_orders(db, {number}).get(number) if number else None
    links = service.sheet_links(db, [(row, order)]).get((service.verified_peer(row), number), [])
    if not any(link["id"] == file_id for link in links):
        raise missing
    archive = db.get(ImportedFile, file_id)
    try:
        data = import_storage.read(archive.stored_path)
    except OSError:
        raise missing from None
    if sha256(data).hexdigest() != archive.file_hash:
        raise missing
    if data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    else:
        raise missing
    return Response(data, media_type=mime, headers={"Cache-Control":"private, no-store", "X-Content-Type-Options":"nosniff"})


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
    if change.state == "open":
        fact = dict(row.fact, progress="pending")
        number = fact.get("order_no")
        if not service.allowed(fact, service.linked_orders(db, {number}).get(number) if number else None):
            raise HTTPException(409, "缺少客户要求或客服承诺")
        row.fact = fact
    service.record(row, change.state, user.username)
    db.commit()
    return {"ok": True}

"""Private reads only. Search terms are POST bodies, never query-string logs."""
from datetime import date
import re
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.database import get_db
from app.dependencies import get_current_user
from app.models.customer_history import ChatCustomer as C, ChatMessage as M, ChatOrder as R
from app.models.order import Order

router = APIRouter(prefix="/api/customer-history", tags=["客户聊天档案"])


def permitted(response: Response, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    if user.role != "admin" and "customer-history" not in (user.page_perms or []):
        raise HTTPException(403, "需要单独开通客户聊天档案权限")
    return user


class Search(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    nickname: str = Field("", max_length=180)
    number: str = Field("", pattern=r"^[0-9]{0,24}$")
    start: date | None = None
    end: date | None = None
    keyword: str = Field("", max_length=200)
    page: int = Field(1, ge=1, le=1000000)


class History(Search):
    peer: str = Field(pattern=r"^[a-f0-9]{64}$")
    source: str = Field("", max_length=90)
    reveal: bool = False


def clauses(q):
    if q.start and q.end and q.start > q.end:
        raise HTTPException(400, "起始日期不能晚于结束日期")
    if q.start:
        yield M.day >= q.start
    if q.end:
        yield M.day <= q.end
    if q.keyword:
        yield M.body.icontains(q.keyword, autoescape=True)
    if q.number:
        yield M.peer.in_(select(R.peer).where(R.number == q.number))


@router.post("/search")
def search(q: Search, db: Session = Depends(get_db), user=Depends(permitted)):
    rows = select(M.peer, func.max(M.day).label("last"), func.count().label("hits")).where(*clauses(q))
    if q.nickname:
        rows = rows.where(M.peer.in_(select(C.peer).where(C.nickname.icontains(q.nickname, autoescape=True))))
    groups = rows.group_by(M.peer).subquery()
    statement = select(C.peer, C.nickname, groups.c.last, groups.c.hits,
                       func.count().over().label("total"), func.sum(groups.c.hits).over().label("messages")
                       ).join(groups, C.peer == groups.c.peer).order_by(
                           groups.c.last.desc().nullslast(), C.nickname, C.peer)
    result = db.execute(statement.offset((q.page-1)*25).limit(25)).all()
    return dict(total=result[0].total if result else 0, messages=int(result[0].messages) if result else 0,
                customers=[dict(peer=x.peer, nickname=x.nickname, last=x.last, count=x.hits) for x in result])


def linked(db, peer, user, reveal):
    # A shared reference does not establish which nickname owns the order.
    refs = db.execute(select(R.number, R.evidence).where(R.peer == peer).distinct()).all()
    numbers = {r.number for r in refs}
    if not numbers:
        return []
    explicit = {r.number for r in refs if r.evidence == "label"}
    shared = set(db.scalars(select(R.number).where(R.number.in_(numbers), R.peer != peer)))
    may_order = user.role == "admin" or "orders" in (user.page_perms or [])
    orders = {}
    if may_order:
        orders = {o.order_no:o for o in db.scalars(select(Order).where(
            Order.order_no.in_(explicit-shared), Order.platform == "淘宝",
            Order.shop.in_(["畔色木作","畔色店"]), Order.is_refill.is_(False)))}
    items = []
    for number in sorted(numbers):
        o = orders.get(number)
        item = dict(number=number, matched=bool(o), reason="多位客户提到" if number in shared else
                    "已关联" if o else "待核单号" if number in explicit else "聊天中提及")
        if o:
            item.update(product=o.product_name, day=o.order_date, status=o.status,
                        name=o.customer_name if reveal else ("已隐藏" if o.customer_name else None),
                        address=o.customer_address if reveal else ("已隐藏" if o.customer_address else None))
        items.append(item)
    return items


CONTACT = re.compile(r'((?:收货人|收件人|收货地址|联系地址|联系电话|手机号码|姓名)\s*[:：])[^\n]+')
PHONE = re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)')


def preview(body):
    return CONTACT.sub(r'\1［已隐藏］', PHONE.sub('［电话已隐藏］', body))


@router.post("/messages")
def messages(q: History, db: Session = Depends(get_db), user=Depends(permitted)):
    person = db.get(C,q.peer)
    if not person:
        raise HTTPException(404, "未找到客户")
    criteria = [M.peer == q.peer, *clauses(q)]
    sources = db.execute(select(M.source,func.count()).where(*criteria).group_by(M.source)).all()
    if q.source:
        criteria.append(M.source == q.source)
    total = sum(n for s,n in sources if not q.source or s == q.source)
    # Stable original sequence breaks ties, even for repeated acknowledgements.
    rows = db.scalars(select(M).where(*criteria).order_by(M.day.desc().nullslast(), M.clock.desc(),
                      M.source.desc(), M.seq.desc()).offset((q.page-1)*80).limit(80)).all()
    contacts = []
    if q.reveal:
        for body,day in db.execute(select(M.body,M.day).where(M.peer==q.peer).order_by(M.day.desc().nullslast())):
            for m in CONTACT.finditer(body):
                if '手机' not in m[1] and '电话' not in m[1] and m[0] not in {c["value"] for c in contacts}:
                    contacts.append(dict(day=day,value=m[0]))
    return dict(nickname=person.nickname, total=total, sources=dict(sources), contacts=contacts,
                orders=linked(db,q.peer,user,q.reveal),
                messages=[dict(day=x.day, at=x.clock, speaker=x.speaker, text=x.body if q.reveal else preview(x.body), label=x.label,
                               source=x.source, seq=x.seq, raw=x.original if q.reveal else None)
                          for x in reversed(rows)])

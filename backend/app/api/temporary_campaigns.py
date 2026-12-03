"""ERP-only temporary prices; no platform submissions, withdrawals or rotations."""
import csv
from io import StringIO
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.temporary_campaign import TemporaryCampaignVersion as Version, TemporaryCampaignExecution as Execution
from app.services import temporary_campaign_service as service
from app.services import dated_coupon_cost

router = APIRouter(prefix='/api/campaigns/temporary', tags=['temporary-campaign'])


@router.post('/read-official-file')
async def read_official_file(file: UploadFile = File(...), user=Depends(require_role('admin'))):
    raw = await file.read(12_000_001)
    if len(raw) > 12_000_000:
        raise HTTPException(422, '表格不能超过12MB')
    try:
        return {'rows': service.read_official_workbook(raw, file.filename or '官方结果.xlsx')}
    except Exception as exc:
        raise HTTPException(422, '无法读取官方结果：'+str(exc)) from exc


class Config(BaseModel):
    model_config = ConfigDict(extra='forbid')
    series: str = Field(min_length=1, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')
    name: str = Field(min_length=1, max_length=128)
    tier: Literal['mid', 'big']
    start_at: str
    end_at: str
    activation: Literal['after_success', 'scheduled']
    divisor: str = '0.90'
    official_rate: str
    official_rounding: Literal['floor_cent', 'half_up_cent', 'ceil_cent', 'ceil_yuan']
    window_source: str = Field(min_length=1, max_length=1024)
    official_rule_source: str = Field(min_length=1, max_length=1024)


class PrepareIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    config: Config
    platform_evidence: list[dict] = Field(default_factory=list, max_length=10000)
    previous_id: str | None = None


class Window(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=128)
    start_date: str
    end_date: str
    mode: Literal['full', 'normal'] = 'full'
    estimate_rate: str = '0.10'


class PolicyIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    windows: list[Window] = Field(max_length=100)
    previous_id: str | None = None


class RecalculateIn(BaseModel):
    previous_id: str | None = None


class CoverageIn(BaseModel):
    evidence_ref: str = Field(min_length=1, max_length=2048)
    previous_id: str | None = None


class ExecutionIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    item_id: str = Field(pattern=r'^\d+$')
    sku_id: str = Field(pattern=r'^\d+$')
    request_id: str = Field(min_length=1, max_length=80)
    status: Literal['success', 'failed', 'unknown', 'in_progress']
    modified_at: str | None = None
    signup_price: str | None = None
    single_discount: str | None = None
    evidence_ref: str = Field(min_length=1, max_length=2048)
    note: str = Field(default='', max_length=2000)


def actor(user):
    return str(getattr(user, 'username', None) or user.id)


def mutate(db, fn):
    try:
        value = fn()
        db.commit()
        return value
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, '记录已更新，请刷新；旧版本已保留') from exc


@router.get('/versions')
def versions(db: Session = Depends(get_db), user=Depends(get_current_user)):
    rows = db.execute(select(Version).where(Version.kind == 'pricing').order_by(Version.created_at.desc())).scalars()
    return [service.serialize(r, False) for r in rows]


@router.post('/versions')
def create_version(body: PrepareIn, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    return mutate(db, lambda: service.serialize(service.prepare(db, body.config.model_dump(),
        body.platform_evidence, actor(user), body.previous_id)))


@router.get('/versions/{version_id}')
def version(version_id: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    record = db.get(Version, version_id)
    if not record or record.kind != 'pricing':
        raise HTTPException(404, '调价单不存在')
    result = service.serialize(record)
    events = db.execute(select(Execution).where(Execution.version_id == version_id).order_by(Execution.created_at)).scalars()
    result['executions'] = [{'id': e.id, 'status': e.status, 'effective_at': str(e.effective_at) if e.effective_at else None,
                            'item_id': e.item_id, 'sku_id': e.sku_id, 'payload': e.payload} for e in events]
    return result


@router.post('/versions/{version_id}/executions')
def execution(version_id: str, body: ExecutionIn, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    event = mutate(db, lambda: service.record_execution(db, version_id, body.model_dump(), actor(user)))
    return {'id': event.id, 'status': event.status, 'effective_at': event.effective_at}


@router.get('/versions/{version_id}/summary.csv')
def summary_csv(version_id: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    record = db.get(Version, version_id)
    if not record or record.kind != 'pricing':
        raise HTTPException(404, '调价单不存在')
    fields = [('product_name','商品'),('spec','规格'),('sku_code','商家编码'),('item_id','商品ID'),('sku_id','SKU ID'),
              ('original_target','原ERP目标价'),('formula','调价公式'),('increase','加价金额'),
              ('target_price','新目标价'),('actual_signup_price','实际报名价'),('official_discount','官方立减'),
              ('new_single_discount','新单品立减'),('status','计算状态'),('execution_status','执行状态'),('issues','问题')]
    stream = StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(['活动','开始时间','结束时间（不含）','价格版本']+[label for _,label in fields])
    events = db.execute(select(Execution).where(Execution.version_id == version_id).order_by(Execution.created_at)).scalars()
    status = {(e.item_id,e.sku_id): e.status for e in events}
    for r in record.payload['rows']:
        row = dict(r, execution_status=status.get((r['item_id'],r['sku_id']), '未执行'))
        config = record.payload['config']
        values = [config['name'],config['start_at'],config['end_at'],record.payload['erp_price_version']]
        values.extend('；'.join(row[k]) if isinstance(row.get(k),list) else row.get(k,'') for k,_ in fields)
        # IDs stay text and user-supplied names cannot become spreadsheet formulas.
        writer.writerow(["'"+str(v) if str(v).startswith(('=','+','-','@')) or (str(v).isdigit() and len(str(v))>15) else v for v in values])
    return Response(('\ufeff'+stream.getvalue()).encode('utf-8'), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="temporary-prices.csv"'})


@router.get('/coupon-policy')
def policy(db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    record = dated_coupon_cost.latest_policy(db)
    calculation = service.latest(db, 'temporary-coupon-calculation')
    return {'policy': service.serialize(record) if record else None,
            'calculation': service.serialize(calculation, False) if calculation else None}


@router.post('/coupon-policy')
def save_policy(body: PolicyIn, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    return mutate(db, lambda: service.serialize(service.save_policy(db, [w.model_dump() for w in body.windows], actor(user), body.previous_id)))


@router.post('/recalculate-fees')
def recalculate(body: RecalculateIn, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    return mutate(db, lambda: service.serialize(service.recalculate_fees(db, actor(user), body.previous_id), False))


@router.get('/fee-calculations/{version_id}')
def calculation(version_id: str, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    record = db.get(Version, version_id)
    if not record or record.kind != 'fee_calculation':
        raise HTTPException(404, '计算版本不存在')
    return service.serialize(record)


@router.get('/fee-calculations')
def calculations(db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    return [service.serialize(r, False) for r in db.execute(select(Version).where(
        Version.kind == 'fee_calculation').order_by(Version.revision.desc())).scalars()]


@router.get('/fee-coverage/{order_no}')
def fee_coverage(order_no: str, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    record = service.latest(db, 'fee-coverage-'+order_no)
    evidence = dated_coupon_cost.load_evidence(db).get(order_no)
    return {'coverage': service.serialize(record) if record else None, 'settlement': evidence}


@router.post('/fee-coverage/{order_no}')
def confirm_coverage(order_no: str, body: CoverageIn, db: Session = Depends(get_db), user=Depends(require_role('admin'))):
    return mutate(db, lambda: service.serialize(service.confirm_fee_coverage(
        db, order_no, body.evidence_ref, actor(user), body.previous_id)))


@router.get('/versions/{version_id}/discount-at')
def discount_at(version_id: str, item_id: str, sku_id: str, at: str,
                db: Session = Depends(get_db), user=Depends(get_current_user)):
    try:
        return service.discount_at(db, version_id, item_id, sku_id, at)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(422, str(exc)) from exc

"""No model calls. Suggested filename tags are never approved image facts."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.models.gallery_annotation import GalleryAnnotation
from app.models.product import Product

INTERNAL_PURPOSES = ['宣传说明', '安装说明', '保养说明', '非产品图片']
PURPOSES = ['整体实拍', '尺寸图', '部位细节', '材质图', '买家秀/评价图'] + INTERNAL_PURPOSES
PARTS = ['整体', '桌腿', '柜腿', '床腿', '床板', '椅腿', '靠背', '坐面', '扶手', '台面', '柜门', '侧板', '抽屉', '抽屉围板', '抽屉底板', '背板', '层板', '五金', '把手', '脚垫', '走线孔', '内部', '木纹', '封边', '插座', '灯带']
MATERIALS = ['樱桃木', '黑胡桃木', '榉木', '桦木', '新西兰松木', '实木多层板', '海洋板', '岩板', '美耐板', '防火板', '珐琅板', '玻璃', '不锈钢']
VARIANTS = ['', 'glass', 'open', 'stone', 'perforated']


class AnnotationInput(BaseModel):
    path: str = Field(min_length=1, max_length=768)
    product_code: str = Field(pattern=r'^P[A-Z]{0,3}\d{8,}$', max_length=32)
    revision: int = Field(ge=0)
    # Binds the user's visible preview to the exact file reviewed.
    fingerprint: str = Field(min_length=1, max_length=100)
    rating: int = Field(default=0, ge=0, le=5, strict=True)
    purposes: list[str] = Field(default_factory=list, max_length=9)
    parts: list[str] = Field(default_factory=list, max_length=24)
    materials: list[str] = Field(default_factory=list, max_length=16)
    description: str = Field(default='', max_length=500)
    sku: str = Field(default='', max_length=128)
    variant: str = ''
    length_mm: int | None = Field(default=None, gt=0, le=10000)
    depth_mm: int | None = Field(default=None, gt=0, le=10000)
    height_mm: int | None = Field(default=None, gt=0, le=10000)
    reviewed: bool = False
    external_use: bool = False
    customer_photo: bool = False
    customer_use_approved: bool = False
    closeup: bool = False

    @model_validator(mode='after')
    def valid_metadata(self):
        for key, allowed in [('purposes', PURPOSES), ('parts', PARTS), ('materials', MATERIALS)]:
            values = getattr(self, key)
            if any(v not in allowed for v in values):
                raise ValueError('不支持的图片标签')
            setattr(self, key, list(dict.fromkeys(values)))
        if self.variant not in VARIANTS:
            raise ValueError('不支持的款式')
        if '买家秀/评价图' in self.purposes and not self.customer_photo:
            raise ValueError('评价图必须确认来自真实客户')
        if self.external_use and (not self.reviewed or not self.purposes or self.rating < 1):
            raise ValueError('可外发图片需完成内容核对、用途和评分')
        if self.external_use and self.customer_photo and not self.customer_use_approved:
            raise ValueError('客户图需确认可使用且已处理个人信息')
        if self.external_use and any(p in INTERNAL_PURPOSES for p in self.purposes):
            raise ValueError('说明及非产品图片仅用于图库整理，请另审发送版')
        return self


def image_path(relative: str, code: str | None = None) -> Path:
    from app.api.gallery import _safe_resolve, _root, _IMAGE_EXT
    path = _safe_resolve(relative)
    rel = path.relative_to(_root().resolve())
    match = re.match(r'^(P[A-Z]{0,3}\d{8,})(?=\s|$)', rel.parts[0] if rel.parts else '')
    if not match or (code and match[1] != code):
        raise HTTPException(422, '图片目录与产品编码不一致，请使用本产品目录')
    if not path.is_file() or path.suffix.lower() not in _IMAGE_EXT:
        raise HTTPException(404, '图片不存在')
    return path


def fingerprint(path: Path) -> str:
    stat = path.stat()
    return f'{stat.st_size}:{stat.st_mtime_ns}'


def suggestions(path: str) -> dict:
    purposes = []
    for words, label in [(('尺寸',), '尺寸图'), (('实拍', '场景'), '整体实拍'),
                         (('细节', '特写'), '部位细节'), (('材质图',), '材质图'),
                         (('买家秀', '评价图'), '买家秀/评价图')]:
        if any(w in path for w in words): purposes.append(label)
    return {'purposes': purposes, 'parts': [v for v in PARTS if v in path],
            'materials': []}  # Product folder names do not prove component material.


def serialize(row: GalleryAnnotation, path: Path | None = None) -> dict:
    try:
        current = fingerprint(path or image_path(row.path, row.product_code))
    except (OSError, HTTPException):
        current = ''
    fresh = current == row.fingerprint
    data = dict(row.payload)
    return dict(data, path=row.path, product_code=row.product_code, revision=row.revision,
                fingerprint=current, sha256=row.sha256, stale=not fresh,
                sendable=bool(fresh and data.get('reviewed') and data.get('external_use')
                              and (not data.get('customer_photo') or data.get('customer_use_approved'))),
                updated_at=row.updated_at.isoformat() if row.updated_at else None)


def save(db: Session, value: AnnotationInput, user: str) -> dict:
    if not db.scalar(select(Product.id).where(Product.code == value.product_code)):
        raise HTTPException(404, '产品不存在')
    path = image_path(value.path, value.product_code)
    from app.api.gallery import _root
    canonical = path.relative_to(_root().resolve()).as_posix()
    before = fingerprint(path)
    if before != value.fingerprint:
        raise HTTPException(409, '原图已变化，请刷新预览后重新核对')
    # Large originals still need tags. Delivery has its own strict size gate;
    # metadata-only reviews hash in bounded chunks without decoding the image.
    if value.external_use:
        from PIL import Image, UnidentifiedImageError
        try:
            with Image.open(path) as image:
                if image.format not in ('JPEG', 'PNG') or image.width * image.height > 24_000_000 or path.stat().st_size > 25 * 1024 * 1024:
                    raise HTTPException(422, '客服外发图需为JPG/PNG、最多2400万像素及25MB，请另存发送版后标注')
                image.verify()
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            raise HTTPException(422, '图片文件无法读取，请重新上传')
    sha = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''): sha.update(block)
    if fingerprint(path) != before:
        raise HTTPException(409, '原图正在变化，请稍后重新核对')
    payload = value.model_dump(exclude={'path', 'product_code', 'revision', 'fingerprint'})
    values = dict(product_code=value.product_code, fingerprint=before, sha256=sha.hexdigest(),
                  payload=payload, updated_by=user, revision=value.revision + 1)
    try:
        if value.revision == 0:
            db.add(GalleryAnnotation(path=canonical, **values))
        else:
            result = db.execute(update(GalleryAnnotation).where(
                GalleryAnnotation.path == canonical, GalleryAnnotation.revision == value.revision,
                GalleryAnnotation.product_code == value.product_code).values(**values))
            if result.rowcount != 1:
                db.rollback()
                raise HTTPException(409, '这张图的标注已更新，请刷新后再修改')
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, '这张图已被标注，请刷新后再修改')
    db.expire_all()
    return serialize(db.get(GalleryAnnotation, canonical), path)


def list_images(db: Session, code: str, offset: int = 0, limit: int = 48) -> dict:
    from app.api.gallery import _root, _IMAGE_EXT
    root = _root().resolve()
    if not root.is_dir(): raise HTTPException(503, '图库目录未挂载')
    # Exact brand+product boundary. Never inherit the old broad numeric match.
    paths = []
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir() or not (folder.name == code or folder.name.startswith(code + ' ')): continue
        paths.extend(p.relative_to(root).as_posix() for p in folder.rglob('*')
                     if p.is_file() and p.suffix.lower() in _IMAGE_EXT)
    paths.sort()
    page = paths[offset:offset + limit]
    rows = {r.path: r for r in db.scalars(select(GalleryAnnotation).where(GalleryAnnotation.path.in_(page)))} if page else {}
    items = []
    for rel in page:
        try: path = image_path(rel, code)
        except HTTPException: continue
        if rel in rows: item = serialize(rows[rel], path)
        else: item = dict(path=rel, product_code=code, revision=0, fingerprint=fingerprint(path),
                          rating=0, purposes=[], parts=[], materials=[], reviewed=False,
                          external_use=False, sendable=False, stale=False)
        item['suggestions'] = suggestions(rel)
        items.append(item)
    return {'items': items, 'total': len(paths), 'offset': offset, 'limit': limit}


def approved(db: Session, code: str) -> list[dict]:
    rows = db.scalars(select(GalleryAnnotation).where(GalleryAnnotation.product_code == code))
    items = [serialize(r) for r in rows]
    return sorted((r for r in items if r['sendable']), key=lambda r: (-r['rating'], r['path']))


def coverage(items: list[dict], requirements: list[str]) -> dict:
    counts = {tag: sum(tag in r.get('purposes', []) + r.get('parts', []) + r.get('materials', []) for r in items)
              for tag in requirements}
    return {'counts': counts, 'missing': [k for k, v in counts.items() if not v], 'complete': all(counts.values())}


def relocate(db: Session, moves: list[dict]) -> None:
    for move in moves:
        row = db.get(GalleryAnnotation, move['from'])
        if row and not db.get(GalleryAnnotation, move['to']):
            # copystat in gallery.move preserves mtime; changed bytes remain stale.
            db.execute(update(GalleryAnnotation).where(GalleryAnnotation.path == move['from'],
                GalleryAnnotation.revision == row.revision).values(path=move['to'], revision=row.revision + 1))
    db.commit()

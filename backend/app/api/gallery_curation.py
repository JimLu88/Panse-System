from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.services import gallery_curation as service

router = APIRouter(prefix='/api/gallery/curation', tags=['gallery-curation'])


@router.get('/options')
def options(_=Depends(get_current_user)):
    return {'purposes': service.PURPOSES, 'parts': service.PARTS, 'materials': service.MATERIALS}


@router.get('/images')
def images(product_code: str = Query(pattern=r'^P[A-Z]{0,3}\d{8,}$'),
           offset: int = Query(0, ge=0), limit: int = Query(48, ge=1, le=96),
           db: Session = Depends(get_db), _=Depends(get_current_user)):
    return service.list_images(db, product_code, offset, limit)


@router.put('/image')
def save_image(body: service.AnnotationInput, db: Session = Depends(get_db),
               user=Depends(require_role('admin', 'operator'))):
    return service.save(db, body, user.username)


@router.get('/approved')
def approved_images(product_code: str = Query(pattern=r'^P[A-Z]{0,3}\d{8,}$'),
                    db: Session = Depends(get_db), _=Depends(get_current_user)):
    return {'schema': 'panse.gallery-curation.v1', 'product_code': product_code,
            'items': service.approved(db, product_code)}


@router.get('/coverage')
def image_coverage(product_code: str = Query(pattern=r'^P[A-Z]{0,3}\d{8,}$'),
                   required: list[str] = Query(default=['整体实拍', '尺寸图', '部位细节', '买家秀/评价图'], max_length=30),
                   db: Session = Depends(get_db), _=Depends(get_current_user)):
    return service.coverage(service.approved(db, product_code), required)

import os
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from pydantic import ValidationError
from PIL import Image
from app.models.product import Product
from app.models.gallery_annotation import GalleryAnnotation
from app.services import gallery_curation as service

CODE = 'PPS26250181003'
OTHER = 'PFG26250181003'


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv('GALLERY_ROOT', str(tmp_path))
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Product.__table__.create(engine)
    GalleryAnnotation.__table__.create(engine)
    with Session(engine) as db:
        db.add(Product(code=CODE, name='测试柜'))
        db.commit()
        for folder in (CODE + ' 测试柜', OTHER + ' 同编号'):
            (tmp_path / folder).mkdir()
            Image.new('RGB',(16,16),'white').save(tmp_path / folder / '整体实拍.jpg')
        path = f'{CODE} 测试柜/整体实拍.jpg'
        yield db, tmp_path, path
    engine.dispose()


def value(root, path, **changes):
    return service.AnnotationInput(**dict(dict(path=path, product_code=CODE, revision=0,
        fingerprint=service.fingerprint(root/path), rating=4, purposes=['整体实拍'], parts=['整体'],
        reviewed=True, external_use=True), **changes))


def test_save_readback_and_revision_conflict(data):
    db, root, path = data
    result = service.save(db, value(root, path), 'test')
    assert result['sendable'] and result['revision'] == 1 and len(result['sha256']) == 64
    with pytest.raises(HTTPException) as err: service.save(db, value(root, path), 'other')
    assert err.value.status_code == 409
    result = service.save(db, value(root, path, revision=1, rating=5), 'test')
    assert result['rating'] == 5 and result['revision'] == 2
    with pytest.raises(HTTPException): service.save(db, value(root, path, revision=1), 'test')


@pytest.mark.parametrize('part',['椅腿','靠背','坐面','扶手'])
def test_chair_parts_are_saved_and_exported_without_changing_other_parts(data,part):
    db,root,path=data
    result=service.save(db,value(root,path,parts=[part],purposes=['部位细节']), 'test')
    assert result['parts']==[part]
    assert service.approved(db,CODE)[0]['parts']==[part]


def test_exact_product_and_suggestions_not_approved(data):
    db, root, path = data
    result = service.list_images(db, CODE)
    assert result['total'] == 1
    assert result['items'][0]['suggestions']['purposes'] == ['整体实拍']
    assert not result['items'][0]['sendable']
    assert service.approved(db, CODE) == []
    with pytest.raises(HTTPException): service.save(db, value(root, path.replace(CODE, OTHER).replace('测试柜','同编号')), 'test')


@pytest.mark.parametrize('material', ['桦木', '海洋板'])
def test_material_tags_survive_save_export_and_are_offered_by_editor(data, material):
    from app.api.gallery_curation import options
    db, root, path = data
    service.save(db, value(root, path, materials=[material]), 'test')
    assert service.approved(db, CODE)[0]['materials'] == [material]
    assert material in options()['materials']
    assert service.suggestions(f'{CODE} {material}/整体实拍.jpg')['materials'] == []


def test_large_original_can_be_catalogued_but_not_exported(data):
    db, root, path = data
    with (root/path).open('ab') as stream:
        stream.seek(31*1024*1024)
        stream.write(b'\0' * (31*1024*1024))
    result=service.save(db,value(root,path,external_use=False), 'test')
    assert result['reviewed'] and not result['sendable']
    assert service.approved(db,CODE)==[]
    with pytest.raises(HTTPException) as error:
        service.save(db,value(root,path,revision=1,external_use=True), 'test')
    assert error.value.status_code==422
    assert not service.serialize(db.get(GalleryAnnotation,path))['sendable']


@pytest.mark.parametrize('purpose',service.INTERNAL_PURPOSES)
def test_editorial_content_is_catalogued_without_becoming_product_photo(data,purpose):
    db,root,path=data
    result=service.save(db,value(root,path,external_use=False,purposes=[purpose]),'test')
    assert result['purposes']==[purpose] and not result['sendable']
    with pytest.raises(ValidationError):value(root,path,purposes=[purpose])


@pytest.mark.parametrize('change', [dict(rating=6), dict(rating=1.5), dict(parts=['未知部位']),
    dict(external_use=True, reviewed=False), dict(external_use=True, rating=0),
    dict(external_use=True, customer_photo=True), dict(purposes=['买家秀/评价图']), dict(variant='any')])
def test_invalid_annotations(data, change):
    _, root, path = data
    with pytest.raises(ValidationError): value(root, path, **change)


def test_review_image_permission_and_revocation(data):
    db, root, path = data
    service.save(db, value(root, path, purposes=['买家秀/评价图'], customer_photo=True, customer_use_approved=True), 'test')
    assert len(service.approved(db, CODE)) == 1
    service.save(db, value(root, path, revision=1, external_use=False), 'test')
    assert service.approved(db, CODE) == []


def test_replaced_file_requires_review_of_new_preview(data):
    db, root, path = data
    old = value(root, path)
    service.save(db, old, 'test')
    (root/path).write_bytes(b'replacement-content')
    assert service.approved(db, CODE) == []
    assert service.list_images(db, CODE)['items'][0]['stale']
    with pytest.raises(HTTPException) as err: service.save(db, old.model_copy(update={'revision': 1}), 'test')
    assert err.value.status_code == 409


def test_move_preserves_tags_and_blocks_stale_editor(data):
    from app.api.gallery import move_images, MoveImagesRequest
    db, root, path = data
    service.save(db, value(root, path), 'test')
    result = move_images(MoveImagesRequest(folder=CODE+' 测试柜', paths=[path], target_group='细节'), db)
    assert result['moved'] == 1
    photos = service.approved(db, CODE)
    assert len(photos) == 1 and photos[0]['path'].endswith('/细节/整体实拍.jpg')
    assert photos[0]['rating'] == 4 and photos[0]['revision'] == 2


def test_order_coverage_and_no_cross_brand(data):
    db, root, path = data
    service.save(db, value(root, path, rating=2), 'test')
    second = path.replace('整体实拍', '桌腿')
    Image.new('RGB',(16,16),'black').save(root/second)
    service.save(db, value(root, second, rating=5, purposes=['部位细节'], parts=['桌腿']), 'test')
    images = service.approved(db, CODE)
    assert images[0]['path'] == second
    assert service.approved(db, OTHER) == []
    cov = service.coverage(images, ['桌腿', '尺寸图', '买家秀/评价图'])
    assert cov['counts']['桌腿'] == 1
    assert cov['missing'] == ['尺寸图', '买家秀/评价图']


def test_pagination_and_missing_files(data):
    db, root, path = data
    service.save(db, value(root, path), 'test')
    assert service.list_images(db, CODE, 1, 1)['items'] == []
    (root/path).unlink()
    assert service.approved(db, CODE) == []


def test_path_escape(data):
    _, _, _ = data
    with pytest.raises(HTTPException): service.image_path('../escape.jpg', CODE)


def test_api_auth_and_read_write(data):
    from app.api.gallery_curation import router
    from app.database import get_db
    from app.dependencies import get_current_user, get_current_user_optional
    from types import SimpleNamespace
    db, root, path = data
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    assert client.get('/api/gallery/curation/images', params={'product_code': CODE}).status_code == 401
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username='test', role='operator')
    body = value(root, path).model_dump()
    assert client.put('/api/gallery/curation/image', json=body).status_code == 200
    assert client.get('/api/gallery/curation/approved', params={'product_code': CODE}).json()['items'][0]['rating'] == 4
    assert client.put('/api/gallery/curation/image', json=body).status_code == 409
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username='viewer', role='viewer')
    assert client.put('/api/gallery/curation/image', json=body).status_code == 403


def test_real_app_mounts_all_curation_routes():
    from app.main import app
    paths=app.openapi()['paths']
    assert all('/api/gallery/curation/'+suffix in paths for suffix in ['images','image','options','approved','coverage'])


def test_invalid_image_cannot_be_approved_for_sending(data):
    db, root, path = data
    (root/path).write_bytes(b'not-an-image')
    with pytest.raises(HTTPException) as err: service.save(db, value(root, path), 'test')
    assert err.value.status_code == 422


def test_cs_export_is_read_only_and_requires_key(data):
    from app.api.cs_integration import router, require_cs_key
    from app.database import get_db
    from app.models.settings import SystemSetting
    db, root, path = data
    SystemSetting.__table__.create(db.get_bind())
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    assert client.get('/api/cs/gallery-export', params={'codes': CODE}).status_code == 503
    app.dependency_overrides[require_cs_key] = lambda: True
    service.save(db, value(root, path), 'test')
    body = client.get('/api/cs/gallery-export', params=[('codes', CODE), ('codes', OTHER)]).json()
    assert len(body['products'][CODE]) == 1 and body['products'][OTHER] == []
    assert client.post('/api/cs/gallery-export', json={}).status_code == 405


def test_migration_creates_and_drops_only_annotation_table():
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path = Path(__file__).parents[1]/'alembic/versions/0161_gallery_annotations.py'
    spec=importlib.util.spec_from_file_location('gallery_migration', path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    from sqlalchemy import inspect
    engine=create_engine('sqlite://')
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            assert inspect(conn).get_table_names() == ['gallery_annotations']
            module.downgrade()
            assert inspect(conn).get_table_names() == []
    engine.dispose()

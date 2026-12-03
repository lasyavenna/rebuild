"""Restart, transaction, and evidence-byte regressions for durable storage."""
from pathlib import Path

import pytest

from app.models import Case, EvidenceItem, Upload, UploadKind
from app.store import Store


def connect(path: Path) -> Store:
    result = Store()
    result.connect_database('sqlite:///' + str(path))
    return result


def test_case_and_product_correction_survive_new_store(tmp_path):
    url = tmp_path / 'records.db'
    first = connect(url)
    case = Case(id='case_test', title='Synthetic persistence test')
    item = EvidenceItem(id='itm_test', case_id=case.id, name='Test chair')
    with first.lock:
        first.cases[case.id] = case
        first.items[item.id] = item
    with first.lock:
        current = first.items[item.id]
        first.items[item.id] = current.model_copy(update={
            'brand': 'Test brand', 'model': 'Test model', 'revision': 2,
            'agent_record': {'original': 'internal evidence'},
        })
    first.database.close()
    # A new instance has no old Python dictionaries or cache.
    second = connect(url)
    assert second.get_case(case.id).title == case.title
    restored = second.items[item.id]
    assert (restored.brand, restored.model, restored.revision) == ('Test brand', 'Test model', 2)
    assert restored.agent_record == {'original': 'internal evidence'}
    assert len(second.list_items(case.id)) == 1
    # Independent instances see edits immediately.
    first.items[item.id] = restored.model_copy(update={'brand': 'Updated brand'})
    assert second.items[item.id].brand == 'Updated brand'


def test_related_writes_roll_back_together(tmp_path):
    store = connect(tmp_path / 'records.db')
    with pytest.raises(RuntimeError):
        with store.lock:
            store.cases['case_rollback'] = Case(id='case_rollback', title='Rollback')
            with store.lock:
                store.items['itm_rollback'] = EvidenceItem(id='itm_rollback', case_id='case_rollback', name='Chair')
            raise RuntimeError('abort transaction')
    assert 'case_rollback' not in store.cases
    assert 'itm_rollback' not in store.items
    # Failure must release connection and transaction state.
    with store.lock:
        store.cases['case_ok'] = Case(id='case_ok', title='Committed')
    assert store.get_case('case_ok') is not None


def test_upload_bytes_and_excluded_path_survive_restart(tmp_path, monkeypatch):
    from app.services import storage
    from app.config import settings
    db_path = tmp_path / 'records.db'
    first = connect(db_path)
    rel = 'case_test/upl_test.jpg'
    content = b'\xff\xd8\xffsynthetic-image-bytes'
    upload = Upload(id='upl_test', case_id='case_test', kind=UploadKind.photo,
                    original_filename='test.jpg', content_type='image/jpeg',
                    size_bytes=len(content), sha256='test', stored_path=rel,
                    uploaded_by='test', url='/api/uploads/upl_test/file')
    first.database.save_file(rel, content)
    first.uploads[upload.id] = upload
    first.database.close()
    second = connect(db_path)
    monkeypatch.setattr(storage, 'store', second)
    monkeypatch.setattr(settings, 'upload_dir', tmp_path / 'new-empty-filesystem')
    restored = second.uploads[upload.id]
    assert restored.stored_path == rel
    path = storage.resolve_upload_path(restored)
    assert path.read_bytes() == content


def test_invalid_record_cannot_be_written_to_another_key(tmp_path):
    store = connect(tmp_path / 'records.db')
    with pytest.raises(ValueError):
        store.cases['wrong_id'] = Case(id='case_real', title='Wrong key')


def test_http_case_upload_correction_and_pdf_survive_process_restart(tmp_path):
    import json
    import os
    import subprocess
    import sys
    backend = Path(__file__).resolve().parents[1]
    env = dict(os.environ, STORE_BACKEND='postgres', DATABASE_URL='sqlite:///' + str(tmp_path / 'api.db'),
               UPLOAD_DIR=str(tmp_path / 'first-filesystem'), CREAO_MODE='mock')
    create = '''
import json, base64
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as c:
    case = c.post('/api/cases', json={'title': 'Restart regression'}).json()
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF1cAAAAASUVORK5CYII=')
    upload = c.post('/api/cases/'+case['id']+'/uploads', files={'file': ('room.png',png,'image/png')}, data={'kind':'photo'}).json()
    item = c.post('/api/cases/'+case['id']+'/items', json={'name':'Chair'}).json()
    patch = c.patch('/api/items/'+item['id'],json={'brand':'Test brand','model':'Test model','editor':'Test','if_revision':item['revision']})
    assert patch.status_code == 200, patch.text
    print(json.dumps({'case':case['id'],'item':item['id'],'upload':upload['id']}))
'''
    result = subprocess.run([sys.executable, '-c', create], cwd=backend, env=env,
                            check=True, capture_output=True, text=True)
    ids = json.loads(result.stdout.strip())
    env.update(UPLOAD_DIR=str(tmp_path / 'second-empty-filesystem'), TEST_IDS=json.dumps(ids))
    verify = '''
import json, os
from fastapi.testclient import TestClient
from app.main import app
ids = json.loads(os.environ['TEST_IDS'])
with TestClient(app) as c:
    review = c.get('/api/cases/'+ids['case']+'/review')
    assert review.status_code == 200, review.text
    item = review.json()['items'][0]
    assert item['brand'] == 'Test brand' and item['revision'] == 2
    photo = c.get('/api/uploads/'+ids['upload']+'/file')
    assert photo.status_code == 200 and photo.content.startswith(b'\\x89PNG'), photo.text
    pdf = c.get('/api/cases/'+ids['case']+'/export.pdf')
    assert pdf.status_code == 200 and pdf.content.startswith(b'%PDF-')
    assert c.get('/api/health').json()['storage']['persistent'] is True
'''
    result = subprocess.run([sys.executable, '-c', verify], cwd=backend, env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

import os, sys, tempfile
from pathlib import Path
os.environ.setdefault("TOKEN_SECRET","test-secret-long-enough")
os.environ.setdefault("ADMIN_TOKEN","test-admin")
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from fastapi.testclient import TestClient
import main
client=TestClient(main.app)
def test_health():
    r=client.get('/api/health'); assert r.status_code==200; assert r.json()['status']=='ok'
def test_auth_flow():
    email='smoke@example.com'
    r=client.post('/api/auth/register',json={'email':email,'password':'testing123','display_name':'Smoke'})
    if r.status_code==409:r=client.post('/api/auth/login',json={'email':email,'password':'testing123'})
    assert r.status_code==200; token=r.json()['token']
    me=client.get('/api/auth/me',headers={'Authorization':f'Bearer {token}'})
    assert me.status_code==200

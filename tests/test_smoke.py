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

def test_market_intelligence_is_bounded_and_explainable():
    points=[
        {'median':10.0}, {'median':11.0}, {'median':12.0}, {'median':12.5},
        {'median':13.0}, {'median':14.0}, {'median':14.5}, {'median':15.0},
    ]
    metrics={'sales':40,'volatility':12.5}
    outlook={'change_percent':20.0,'direction':'Rising'}
    result=main.market_intelligence(points,metrics,outlook)
    assert 0 <= result['score'] <= 100
    assert set(result['components']) == {'liquidity','stability','momentum','coverage'}
    assert result['rating'] in {'Strong','Positive','Neutral','Cautious','High risk','Insufficient data'}
    assert result['summary']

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
    assert set(result['components']) == {'liquidity','stability','momentum','coverage','confidence'}
    assert result['rating'] in {'Strong','Positive','Neutral','Cautious','High risk','Insufficient data'}
    assert result['summary']

def test_deal_evaluation_uses_conservative_value_and_fees(monkeypatch):
    payload={
        'metrics':{'median':100.0,'average':98.0,'sales':12,'volatility':20.0},
        'sales':[{'numeric_price':v} for v in [80,85,90,95,100,105,110,115]],
        'intelligence':{'risk':'Low','score':70},
    }
    monkeypatch.setattr(main,'analysis_payload',lambda *args,**kwargs:payload)
    result=main.deal_evaluation('test-card','Near Mint',60,5,0,0,10,5,20)
    assert result['total_cost']==65
    assert result['conservative_value']==88.75
    assert result['net_resale']==74.88
    assert result['estimated_profit']==9.88
    assert result['roi_percent']==15.2
    assert result['confidence']=='Moderate'
    assert result['verdict']=='Thin margin'
    assert result['break_even_resale']==77.78


def test_deal_evaluation_flags_insufficient_data(monkeypatch):
    payload={
        'metrics':{'median':50.0,'average':50.0,'sales':2,'volatility':10.0},
        'sales':[{'numeric_price':48.0},{'numeric_price':52.0}],
        'intelligence':{'risk':'Low','score':40},
    }
    monkeypatch.setattr(main,'analysis_payload',lambda *args,**kwargs:payload)
    result=main.deal_evaluation('test-card','Near Mint',20)
    assert result['verdict']=='Insufficient data'
    assert result['confidence']=='Low'
    assert result['sales_count']==2


def test_intelligence_fair_value_is_transparent_and_bounded():
    points=[{'median':90.0},{'median':95.0},{'median':100.0},{'median':105.0}]
    metrics={'sales':8,'median':100.0,'volatility':15.0}
    outlook={'change_percent':12.0,'direction':'Rising'}
    sales=[
        {'numeric_price':90.0,'date':'2026-01-01'},
        {'numeric_price':95.0,'date':'2026-02-01'},
        {'numeric_price':100.0,'date':'2026-03-01'},
        {'numeric_price':105.0,'date':'2026-04-01'},
        {'numeric_price':110.0,'date':'2026-05-01'},
    ]
    result=main.market_intelligence(points,metrics,outlook,sales)
    assert result['fair_value'] is not None
    assert result['valuation_range']['low'] < result['fair_value'] < result['valuation_range']['high']
    assert 0 <= result['confidence_score'] <= 100
    assert result['methodology']['minimum_sales_for_fair_value']==3

def test_intelligence_withholds_fair_value_for_thin_data():
    result=main.market_intelligence([{'median':20.0}],{'sales':2,'median':20.0,'volatility':5.0},{'change_percent':None,'direction':'Insufficient data'},[])
    assert result['fair_value'] is None
    assert result['rating']=='Insufficient data'
    assert result['safeguards']


def test_opportunity_score_is_bounded():
    result = {
        "roi_percent": 45.0,
        "discount_percent": 25.0,
        "confidence": "High",
        "sales_count": 30,
        "market_intelligence": {"score": 82},
    }
    assert 0 <= main.opportunity_score(result) <= 100


def test_scanner_row_model_limits_batch_size():
    from pydantic import ValidationError
    rows = [
        {
            "card_id": "base1-4",
            "market": "Near Mint",
            "listing_price": 10,
        }
        for _ in range(101)
    ]
    try:
        main.DealScanRequest(listings=rows)
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected validation error for more than 100 listings")

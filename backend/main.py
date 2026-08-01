from __future__ import annotations

import asyncio
import math
import sqlite3
import statistics
import json
import requests
import threading
import os
import time
import hmac
import hashlib
import secrets
import base64
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Depends, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core import APP_DIR, Card, CatalogDB, PublicDataClient, Sale, SalesHistoryDB
from services.market_intelligence import build_market_intelligence
from services.sale_quality import classify_sales
from services.listing_classifier import classify_listing, cohort_key

# Backward-compatible public name used by existing tests and callers.
market_intelligence = build_market_intelligence

APP_DIR.mkdir(parents=True, exist_ok=True)
catalog = CatalogDB(APP_DIR / "catalog.sqlite3")
history = SalesHistoryDB(APP_DIR / "sales_history.sqlite3")
client = PublicDataClient()

app = FastAPI(title="Pokémon Card Intelligence API", version="1.6.2")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["*"],
)
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

_rate_lock=threading.Lock(); _rate_hits:dict[str,list[float]]={}
@app.middleware("http")
async def basic_rate_limit(request:Request,call_next):
    if request.url.path.startswith("/api/"):
        key=request.client.host if request.client else "unknown"; now=time.time(); window=60; limit=int(os.getenv("RATE_LIMIT_PER_MINUTE","180"))
        with _rate_lock:
            hits=[t for t in _rate_hits.get(key,[]) if now-t<window]
            if len(hits)>=limit:
                from fastapi.responses import JSONResponse
                return JSONResponse({"detail":"Too many requests. Try again shortly."},status_code=429)
            hits.append(now);_rate_hits[key]=hits
    response=await call_next(request)
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["X-Frame-Options"]="DENY"
    response.headers["Referrer-Policy"]="strict-origin-when-cross-origin"
    return response


class UserDataDB:
    """Local account-aware store. Designed so tables can later migrate to PostgreSQL."""
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.conn:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL, display_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS watchlist_v2 (
                    user_id INTEGER NOT NULL, card_id TEXT NOT NULL, target_price REAL, notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL, PRIMARY KEY(user_id, card_id)
                );
                CREATE TABLE IF NOT EXISTS portfolio_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, card_id TEXT NOT NULL,
                    market TEXT NOT NULL DEFAULT 'Near Mint', quantity INTEGER NOT NULL DEFAULT 1,
                    cost_basis REAL NOT NULL DEFAULT 0, notes TEXT DEFAULT '', acquired_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS card_details_cache (
                    card_id TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS search_history_v2 (
                    user_id INTEGER NOT NULL, card_id TEXT NOT NULL, viewed_at TEXT NOT NULL,
                    view_count INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(user_id, card_id)
                );
                CREATE TABLE IF NOT EXISTS deal_checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, card_id TEXT NOT NULL,
                    market TEXT NOT NULL, listing_price REAL NOT NULL, shipping REAL NOT NULL DEFAULT 0,
                    fees REAL NOT NULL DEFAULT 0, market_median REAL, estimated_profit REAL, roi_percent REAL,
                    listing_url TEXT DEFAULT '', created_at TEXT NOT NULL
                );
            """)
            # Forward-compatible additions for the Deal Finder. SQLite lacks
            # IF NOT EXISTS for ADD COLUMN, so each migration is attempted safely.
            for column, ddl in {
                "tax": "REAL NOT NULL DEFAULT 0",
                "resale_fee_rate": "REAL NOT NULL DEFAULT 0",
                "outbound_shipping": "REAL NOT NULL DEFAULT 0",
                "conservative_value": "REAL",
                "net_resale": "REAL",
                "discount_percent": "REAL",
                "confidence": "TEXT DEFAULT ''",
                "verdict": "TEXT DEFAULT ''",
                "sales_count": "INTEGER NOT NULL DEFAULT 0",
                "target_roi": "REAL NOT NULL DEFAULT 20",
                "max_purchase_price": "REAL",
            }.items():
                try:
                    self.conn.execute(f"ALTER TABLE deal_checks ADD COLUMN {column} {ddl}")
                except sqlite3.OperationalError:
                    pass

    def create_user(self, email, password_hash, display_name):
        with self.lock, self.conn:
            try:
                cur=self.conn.execute("INSERT INTO users(email,password_hash,display_name,created_at) VALUES(?,?,?,?)",
                    (email.lower().strip(),password_hash,display_name.strip(),datetime.now().isoformat(timespec='seconds')))
                return int(cur.lastrowid)
            except sqlite3.IntegrityError:
                raise HTTPException(409, "An account with that email already exists")
    def user_by_email(self,email): return self.conn.execute("SELECT * FROM users WHERE email=?",(email.lower().strip(),)).fetchone()
    def user_by_id(self,user_id): return self.conn.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
    def watchlist(self,user_id): return [dict(r) for r in self.conn.execute("SELECT * FROM watchlist_v2 WHERE user_id=? ORDER BY created_at DESC",(user_id,))]
    def upsert_watch(self,user_id,card_id,target_price,notes):
        with self.lock,self.conn:self.conn.execute("""INSERT INTO watchlist_v2(user_id,card_id,target_price,notes,created_at) VALUES(?,?,?,?,?)
            ON CONFLICT(user_id,card_id) DO UPDATE SET target_price=excluded.target_price,notes=excluded.notes""",
            (user_id,card_id,target_price,notes,datetime.now().isoformat(timespec='seconds')))
    def remove_watch(self,user_id,card_id):
        with self.lock,self.conn:self.conn.execute("DELETE FROM watchlist_v2 WHERE user_id=? AND card_id=?",(user_id,card_id))
    def portfolio(self,user_id): return [dict(r) for r in self.conn.execute("SELECT * FROM portfolio_v2 WHERE user_id=? ORDER BY id DESC",(user_id,))]
    def add_holding(self,user_id,card_id,market,quantity,cost_basis,notes,acquired_at):
        with self.lock,self.conn:
            cur=self.conn.execute("""INSERT INTO portfolio_v2(user_id,card_id,market,quantity,cost_basis,notes,acquired_at,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                (user_id,card_id,market,quantity,cost_basis,notes,acquired_at,datetime.now().isoformat(timespec='seconds')));return int(cur.lastrowid)
    def remove_holding(self,user_id,holding_id):
        with self.lock,self.conn:self.conn.execute("DELETE FROM portfolio_v2 WHERE id=? AND user_id=?",(holding_id,user_id))
    def cached_details(self,card_id,max_age_days=30):
        row=self.conn.execute("SELECT payload,fetched_at FROM card_details_cache WHERE card_id=?",(card_id,)).fetchone()
        if not row:return None
        try:
            if (datetime.now()-datetime.fromisoformat(row['fetched_at'])).days>max_age_days:return None
            return json.loads(row['payload'])
        except Exception:return None
    def save_details(self,card_id,payload):
        with self.lock,self.conn:self.conn.execute("""INSERT INTO card_details_cache(card_id,payload,fetched_at) VALUES(?,?,?)
            ON CONFLICT(card_id) DO UPDATE SET payload=excluded.payload,fetched_at=excluded.fetched_at""",
            (card_id,json.dumps(payload),datetime.now().isoformat(timespec='seconds')))
    def record_search(self,user_id,card_id):
        with self.lock,self.conn:self.conn.execute("""INSERT INTO search_history_v2(user_id,card_id,viewed_at,view_count) VALUES(?,?,?,1)
            ON CONFLICT(user_id,card_id) DO UPDATE SET viewed_at=excluded.viewed_at,view_count=search_history_v2.view_count+1""",
            (user_id,card_id,datetime.now().isoformat(timespec='seconds')))
    def recent_searches(self,user_id,limit=8): return [dict(r) for r in self.conn.execute("SELECT * FROM search_history_v2 WHERE user_id=? ORDER BY viewed_at DESC LIMIT ?",(user_id,limit))]
    def clear_searches(self,user_id):
        with self.lock,self.conn:self.conn.execute("DELETE FROM search_history_v2 WHERE user_id=?",(user_id,))
    def add_deal(self,user_id,data):
        with self.lock,self.conn:
            cur=self.conn.execute("""INSERT INTO deal_checks(
                user_id,card_id,market,listing_price,shipping,fees,market_median,
                estimated_profit,roi_percent,listing_url,created_at,tax,resale_fee_rate,
                outbound_shipping,conservative_value,net_resale,discount_percent,
                confidence,verdict,sales_count,target_roi,max_purchase_price
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (user_id,data['card_id'],data['market'],data['listing_price'],data['shipping'],
                 data['fees'],data['market_median'],data['estimated_profit'],data['roi_percent'],
                 data.get('listing_url',''),datetime.now().isoformat(timespec='seconds'),
                 data.get('tax',0),data.get('resale_fee_rate',0),data.get('outbound_shipping',0),
                 data.get('conservative_value'),data.get('net_resale'),data.get('discount_percent'),
                 data.get('confidence',''),data.get('verdict',''),data.get('sales_count',0),
                 data.get('target_roi',20),data.get('max_purchase_price')))
            return int(cur.lastrowid)
    def deals(self,user_id,limit=100,verdict='',minimum_roi=None):
        sql="SELECT * FROM deal_checks WHERE user_id=?"; params=[user_id]
        if verdict:
            sql += " AND verdict=?"; params.append(verdict)
        if minimum_roi is not None:
            sql += " AND roi_percent>=?"; params.append(minimum_roi)
        sql += " ORDER BY id DESC LIMIT ?"; params.append(limit)
        return [dict(r) for r in self.conn.execute(sql,params)]
    def delete_deal(self,user_id,deal_id):
        with self.lock,self.conn:
            self.conn.execute("DELETE FROM deal_checks WHERE id=? AND user_id=?",(deal_id,user_id))


userdb = UserDataDB(APP_DIR / "user_data.sqlite3")

TOKEN_SECRET=os.getenv("TOKEN_SECRET") or "change-me-before-public-launch"
ADMIN_TOKEN=os.getenv("ADMIN_TOKEN") or "local-admin"
TOKEN_TTL=60*60*24*14

def _b64(data: bytes)->str:return base64.urlsafe_b64encode(data).decode().rstrip("=")
def hash_password(password:str)->str:
    salt=secrets.token_bytes(16); digest=hashlib.pbkdf2_hmac("sha256",password.encode(),salt,240000)
    return f"pbkdf2_sha256$240000${_b64(salt)}${_b64(digest)}"
def verify_password(password:str,stored:str)->bool:
    try:
        _,rounds,salt,digest=stored.split("$"); salt_b=base64.urlsafe_b64decode(salt+"=="); expected=base64.urlsafe_b64decode(digest+"==")
        actual=hashlib.pbkdf2_hmac("sha256",password.encode(),salt_b,int(rounds)); return hmac.compare_digest(actual,expected)
    except Exception:return False
def issue_token(user_id:int)->str:
    payload=f"{user_id}:{int(time.time())+TOKEN_TTL}"; sig=hmac.new(TOKEN_SECRET.encode(),payload.encode(),hashlib.sha256).hexdigest(); return _b64(payload.encode())+"."+sig
def current_user(authorization:str|None=Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):raise HTTPException(401,"Sign in required")
    try:
        token=authorization[7:]; enc,sig=token.split(".",1); payload=base64.urlsafe_b64decode(enc+"==").decode(); expected=hmac.new(TOKEN_SECRET.encode(),payload.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig,expected):raise ValueError
        uid,exp=payload.split(":");
        if int(exp)<time.time():raise HTTPException(401,"Session expired")
        row=userdb.user_by_id(int(uid));
        if not row:raise ValueError
        return dict(row)
    except HTTPException:raise
    except Exception:raise HTTPException(401,"Invalid session")



class RefreshResponse(BaseModel):
    cards: int
    last_updated: str

class WatchRequest(BaseModel):
    target_price: float | None = Field(default=None, ge=0)
    notes: str = Field(default="", max_length=1000)

class RegisterRequest(BaseModel):
    email: str = Field(min_length=5,max_length=200)
    password: str = Field(min_length=8,max_length=200)
    display_name: str = Field(default="",max_length=80)
class LoginRequest(BaseModel):
    email: str
    password: str
class DealRequest(BaseModel):
    card_id: str
    market: str = "All Raw"
    listing_price: float = Field(ge=0)
    shipping: float = Field(default=0, ge=0)
    tax: float = Field(default=0, ge=0)
    fees: float = Field(default=0, ge=0, description="Other buyer-side costs")
    resale_fee_rate: float = Field(default=13.25, ge=0, le=50)
    outbound_shipping: float = Field(default=5.0, ge=0)
    target_roi: float = Field(default=20, ge=-100, le=1000)
    listing_url: str = Field(default="", max_length=1000)


class ScannerListing(BaseModel):
    card_id: str
    market: str = "All Raw"
    listing_price: float = Field(ge=0)
    shipping: float = Field(default=0, ge=0)
    tax: float = Field(default=0, ge=0)
    fees: float = Field(default=0, ge=0)
    resale_fee_rate: float = Field(default=13.25, ge=0, le=50)
    outbound_shipping: float = Field(default=5.0, ge=0)
    listing_url: str = Field(default="", max_length=1000)
    title: str = Field(default="", max_length=300)

class DealScanRequest(BaseModel):
    listings: list[ScannerListing] = Field(min_length=1, max_length=100)
    maximum_budget: float | None = Field(default=None, ge=0)
    minimum_roi: float = Field(default=20, ge=-100, le=1000)
    minimum_sales: int = Field(default=3, ge=0, le=100000)
    minimum_confidence: Literal["Low", "Moderate", "High"] = "Low"
    save_candidates: bool = False

class HoldingRequest(BaseModel):
    card_id: str
    market: str = Field(default="Near Mint", max_length=80)
    quantity: int = Field(default=1, ge=1, le=100000)
    cost_basis: float = Field(default=0, ge=0)
    notes: str = Field(default="", max_length=1000)
    acquired_at: str = Field(default="", max_length=30)


def card_by_id(card_id: str) -> Card:
    row = catalog.conn.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Card not found")
    return Card(**dict(row))


def parse_price(value: str) -> float | None:
    import re
    match = re.search(r"\$?([0-9][0-9,]*(?:\.[0-9]{1,2})?)", value or "")
    if not match: return None
    try: return float(match.group(1).replace(",", ""))
    except ValueError: return None


def parse_date(value: str) -> datetime | None:
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%m/%d/%Y"):
        try: return datetime.strptime(value, fmt)
        except (TypeError, ValueError): pass
    return None


def days_for_timeframe(tf: str) -> int:
    return {"1w":7,"1m":30,"3m":90,"6m":180,"1y":365,"2y":730,"5y":1826,"all":36500}.get(tf,365)


def market_key(s: Sale) -> str:
    return cohort_key(s)


def sale_matches_market(s: Sale, market: str) -> bool:
    classification = classify_listing(s)
    if market in ("all", "All Markets"): return True
    if market == "All Raw": return classification.market_type == "raw"
    if market == "All Graded": return classification.market_type == "graded"
    if market.upper() in ("PSA", "CGC", "BGS", "TAG", "SGC"):
        return classification.grade_company == market.upper()
    return classification.cohort.lower() == market.lower()


def bucket_start(dt: datetime, tf: str) -> datetime:
    if tf == "1w": return datetime(dt.year,dt.month,dt.day)
    if tf in ("1m","3m"): return dt-timedelta(days=dt.weekday())
    if tf in ("6m","1y","2y"): return datetime(dt.year,dt.month,1)
    if tf == "5y": return datetime(dt.year,((dt.month-1)//3)*3+1,1)
    return datetime(dt.year,1,1)


def label_for_bucket(dt: datetime, tf: str) -> str:
    if tf in ("1w","1m","3m"): return dt.strftime("%b %d")
    if tf in ("6m","1y","2y"): return dt.strftime("%b %Y")
    if tf == "5y": return f"Q{((dt.month-1)//3)+1} {dt.year}"
    return str(dt.year)


def summarize(values: list[float]) -> dict:
    if not values: return {"sales":0,"average":None,"median":None,"low":None,"high":None,"range":None,"volatility":None}
    avg=statistics.fmean(values)
    volatility=(statistics.pstdev(values)/avg*100) if len(values)>1 and avg else 0
    return {"sales":len(values),"average":round(avg,2),"median":round(statistics.median(values),2),
            "low":round(min(values),2),"high":round(max(values),2),"range":round(max(values)-min(values),2),
            "volatility":round(volatility,1)}


def trend_explanation(points: list[dict], sales_count: int, market: str) -> dict:
    med=[p["median"] for p in points if p.get("median") is not None]
    if len(med)<2:
        return {"direction":"Insufficient data","change_percent":None,"confidence":"Low",
                "text":f"Only {sales_count} matching sale(s) are available for {market}. Collect more sales before relying on a trend."}
    first,last=med[0],med[-1]; change=((last-first)/first*100) if first else 0
    direction="Rising" if change>8 else "Falling" if change<-8 else "Mostly stable"
    confidence="Higher" if sales_count>=30 and len(med)>=6 else "Moderate" if sales_count>=10 else "Low"
    return {"direction":direction,"change_percent":round(change,1),"confidence":confidence,
            "text":f"The {market} market is {direction.lower()}. Bucket median moved from ${first:,.2f} to ${last:,.2f} ({change:+.1f}%). This uses {sales_count} matching sales across {len(med)} periods, so confidence is {confidence.lower()}."}





def analysis_payload(card_id: str, market: str, timeframe: str) -> dict:
    sales=[s for s in history.get(card_id,days_for_timeframe(timeframe)) if sale_matches_market(s,market)]
    valid=[(s,parse_date(s.date),parse_price(s.price)) for s in sales]
    valid=[x for x in valid if x[1] is not None and x[2] is not None and math.isfinite(x[2])]
    valid.sort(key=lambda x:x[1])
    accepted, excluded = classify_sales(valid, is_raw_market=market not in ("All Graded",) and not market.upper().startswith(("PSA ", "BGS ", "BECKETT ", "CGC ", "TAG ", "SGC ")) )
    groups: dict[datetime,list[float]]=defaultdict(list)
    for _,dt,price in accepted: groups[bucket_start(dt,timeframe)].append(price)
    points=[]
    for bucket in sorted(groups): points.append({"date":bucket.strftime("%Y-%m-%d"),"label":label_for_bucket(bucket,timeframe),**summarize(groups[bucket])})
    metrics=summarize([x[2] for x in accepted])
    breakdown: dict[str,list[float]]=defaultdict(list)
    for sale,_,price in accepted: breakdown[market_key(sale)].append(price)
    outlook=trend_explanation(points,len(accepted),market)
    return {"market":market,"timeframe":timeframe,"metrics":metrics,"outlook":outlook,
            "intelligence":market_intelligence(points,metrics,outlook,[asdict(s)|{"numeric_price":p} for s,_,p in accepted]),
            "points":points,"breakdown":[{"market":k,**summarize(v)} for k,v in sorted(breakdown.items())],
            "sales":[asdict(s)|{"numeric_price":p,"classification":classify_listing(s).to_dict()} for s,_,p in sorted(accepted,key=lambda x:x[1],reverse=True)],
            "excluded_sales":[asdict(x["sale"])|{"numeric_price":x["price"],"quality_category":x["category"],"quality_reasons":x["reasons"],"classification":x.get("classification") or classify_listing(x["sale"]).to_dict()} for x in sorted(excluded,key=lambda x:x["date"],reverse=True)],
            "data_quality":{"accepted":len(accepted),"excluded":len(excluded),"parsed":len(valid)},
            "stored_total":history.count(card_id)}


def snapshot(card_id: str, market: str="All Raw") -> dict:
    payload=analysis_payload(card_id,market,"1y")
    m=payload["metrics"]
    return {"market":market,"median":m["median"],"average":m["average"],"sales":m["sales"],
            "change_percent":payload["outlook"]["change_percent"],"direction":payload["outlook"]["direction"]}


@app.post("/api/auth/register")
def register(body:RegisterRequest):
    uid=userdb.create_user(body.email,hash_password(body.password),body.display_name or body.email.split("@")[0])
    row=userdb.user_by_id(uid); return {"token":issue_token(uid),"user":{"id":uid,"email":row["email"],"display_name":row["display_name"]}}
@app.post("/api/auth/login")
def login(body:LoginRequest):
    row=userdb.user_by_email(body.email)
    if not row or not verify_password(body.password,row["password_hash"]):raise HTTPException(401,"Incorrect email or password")
    return {"token":issue_token(row["id"]),"user":{"id":row["id"],"email":row["email"],"display_name":row["display_name"]}}
@app.get("/api/auth/me")
def me(user=Depends(current_user)): return {"id":user["id"],"email":user["email"],"display_name":user["display_name"],"role":user["role"]}

@app.get("/api/health")
def health():
    return {"status":"ok","version":"1.7.0","catalog_cards":catalog.count(),"catalog_updated":catalog.last_updated()}

@app.get("/api/cards")
def search_cards(name:str="",set_name:str=Query("",alias="set"),number:str="",limit:int=Query(100,ge=1,le=500)):
    cards=catalog.search(name,set_name,number,limit)
    return {"items":[asdict(c)|{"display":c.display} for c in cards],"count":len(cards)}


@app.get("/api/search")
def advanced_search(
    q: str = "",
    set_name: str = Query("", alias="set"),
    number: str = "",
    rarity: str = "",
    series: str = "",
    limit: int = Query(100, ge=1, le=250),
    offset: int = Query(0, ge=0),
):
    cards, total = catalog.search_advanced(q, set_name, number, rarity, series, limit, offset)
    return {
        "items": [asdict(c) | {"display": c.display} for c in cards],
        "count": len(cards),
        "total": total,
        "offset": offset,
        "limit": limit,
        "facets": catalog.facets(),
    }

@app.get("/api/search/facets")
def search_facets():
    return catalog.facets()

@app.get("/api/suggest")
def suggest_cards(q: str = "", limit: int = Query(12, ge=1, le=30)):
    term = " ".join(q.strip().split())
    if len(term) < 2:
        return {"items": []}
    cards, total = catalog.search_advanced(query=term, limit=limit)
    return {"items": [asdict(c) | {"display": c.display} for c in cards], "total": total}

def fetch_official_card_details(card_id: str) -> dict:
    cached = userdb.cached_details(card_id)
    if cached is not None:
        return cached | {"cache": "hit"}
    try:
        response = requests.get(f"https://api.pokemontcg.io/v2/cards/{card_id}", timeout=25, headers={"User-Agent":"PokemonCardIntelligence/26"})
        response.raise_for_status()
        data = response.json().get("data", {})
    except requests.RequestException as exc:
        raise HTTPException(502, f"Official card details are temporarily unavailable: {exc}")
    payload = {
        "artist": data.get("artist") or "",
        "hp": data.get("hp") or "",
        "types": data.get("types") or [],
        "supertype": data.get("supertype") or "",
        "subtypes": data.get("subtypes") or [],
        "evolves_from": data.get("evolvesFrom") or "",
        "evolves_to": data.get("evolvesTo") or [],
        "rules": data.get("rules") or [],
        "ancient_trait": (data.get("ancientTrait") or {}).get("text", ""),
        "attacks": data.get("attacks") or [],
        "weaknesses": data.get("weaknesses") or [],
        "resistances": data.get("resistances") or [],
        "retreat_cost": data.get("retreatCost") or [],
        "converted_retreat_cost": data.get("convertedRetreatCost"),
        "legalities": data.get("legalities") or {},
        "regulation_mark": data.get("regulationMark") or "",
        "images": data.get("images") or {},
        "tcgplayer_url": ((data.get("tcgplayer") or {}).get("url") or ""),
        "cardmarket_url": ((data.get("cardmarket") or {}).get("url") or ""),
    }
    userdb.save_details(card_id, payload)
    return payload | {"cache": "miss"}

@app.get("/api/cards/{card_id}/details")
async def card_details(card_id: str):
    card_by_id(card_id)
    return await asyncio.to_thread(fetch_official_card_details, card_id)

@app.post("/api/recent-searches/{card_id}")
def record_recent_search(card_id: str, user=Depends(current_user)):
    card_by_id(card_id)
    userdb.record_search(user["id"],card_id)
    return {"ok": True}

@app.get("/api/recent-searches")
def recent_searches(limit: int = Query(8, ge=1, le=20), user=Depends(current_user)):
    items=[]
    for row in userdb.recent_searches(user["id"],limit):
        try:
            c=card_by_id(row["card_id"])
        except HTTPException:
            continue
        items.append({"card": asdict(c), "viewed_at": row["viewed_at"], "view_count": row["view_count"]})
    return {"items": items}

@app.delete("/api/recent-searches")
def clear_recent_searches(user=Depends(current_user)):
    userdb.clear_searches(user["id"])
    return {"ok": True}

@app.get("/api/cards/{card_id}/related")
def related_cards(card_id: str, limit: int = Query(18, ge=1, le=60)):
    card=card_by_id(card_id)
    rows=catalog.conn.execute(
        """SELECT * FROM cards WHERE lower(name)=lower(?) AND card_id<>?
           ORDER BY release_date DESC, set_name, CAST(number AS INTEGER), number LIMIT ?""",
        (card.name, card_id, limit),
    ).fetchall()
    return {"items":[asdict(Card(**dict(r))) for r in rows]}

@app.get("/api/cards/{card_id}")
def get_card(card_id:str, authorization:str|None=Header(default=None)):
    c=card_by_id(card_id); watched=False
    if authorization:
        try:
            u=current_user(authorization); watched=any(x["card_id"]==card_id for x in userdb.watchlist(u["id"]))
        except HTTPException: pass
    return asdict(c)|{"display":c.display,"watched":watched}

@app.post("/api/catalog/refresh",response_model=RefreshResponse)
async def refresh_catalog(x_admin_token:str|None=Header(default=None)):
    if x_admin_token!=ADMIN_TOKEN: raise HTTPException(403,"Admin token required")
    def run():
        cards=client.fetch_catalog(); catalog.replace_cards(cards); return len(cards)
    count=await asyncio.to_thread(run)
    return RefreshResponse(cards=count,last_updated=catalog.last_updated())

@app.post("/api/cards/{card_id}/collect")
async def collect_sales(card_id:str):
    card=card_by_id(card_id)
    def run():
        sales,links=client.recent_sales(card,days=36500); history.merge(card.card_id,sales); return sales,links
    sales,links=await asyncio.to_thread(run)
    return {"fetched":len(sales),"stored":history.count(card.card_id),"links":links}

@app.get("/api/cards/{card_id}/markets")
def markets(card_id:str):
    card_by_id(card_id); sales=history.get(card_id,36500); counts:dict[str,int]=defaultdict(int)
    confidence:dict[str,list[int]]=defaultdict(list)
    for s in sales:
        classification=classify_listing(s)
        counts[classification.cohort]+=1
        confidence[classification.cohort].append(classification.confidence)
    raw=["All Raw"]+sorted(k for k in counts if not k.upper().startswith(("PSA ","BGS ","CGC ","TAG ","SGC ")))
    companies=sorted({k.split()[0] for k in counts if k.upper().startswith(("PSA ","BGS ","CGC ","TAG ","SGC "))})
    graded=["All Graded"]+companies+sorted(k for k in counts if k.upper().startswith(("PSA ","BGS ","CGC ","TAG ","SGC ")))
    return {"raw":raw,"graded":graded,"counts":counts,"total":len(sales),
            "classification_confidence":{k:round(sum(v)/len(v)) for k,v in confidence.items() if v}}

@app.get("/api/cards/{card_id}/analysis")
def analysis(card_id:str,market:str="All Raw",timeframe:Literal["1w","1m","3m","6m","1y","2y","5y","all"]="1y"):
    card_by_id(card_id); return analysis_payload(card_id,market,timeframe)

@app.get("/api/cards/{card_id}/comparison")
def comparison(card_id:str, markets:str=Query(""), timeframe:Literal["1w","1m","3m","6m","1y","2y","5y","all"]="1y", mode:Literal["price","performance"]="price"):
    card_by_id(card_id)
    selected=[x.strip() for x in markets.split("|") if x.strip()][:5]
    series=[]
    for market in selected:
        payload=analysis_payload(card_id,market,timeframe)
        points=[dict(point) for point in payload["points"]]
        if mode=="performance":
            baseline=next((float(p["median"]) for p in points if p.get("median") not in (None,0)),None)
            for point in points:
                point["value"]=round(float(point["median"])/baseline*100,2) if baseline and point.get("median") is not None else None
        else:
            for point in points: point["value"]=point.get("median")
        series.append({"market":market,"points":points,"data_quality":payload["data_quality"],"metrics":payload["metrics"]})
    return {"mode":mode,"timeframe":timeframe,"series":series}

@app.get("/api/watchlist")
def get_watchlist(user=Depends(current_user)):
    items=[]
    for row in userdb.watchlist(user["id"]):
        try: c=card_by_id(row["card_id"])
        except HTTPException: continue
        snap=snapshot(c.card_id)
        current=snap["median"]
        target=row["target_price"]
        items.append(row|{"card":asdict(c),"snapshot":snap,
            "target_met":bool(current is not None and target is not None and current<=target)})
    return {"items":items,"count":len(items)}

@app.put("/api/watchlist/{card_id}")
def put_watch(card_id:str, body:WatchRequest, user=Depends(current_user)):
    card_by_id(card_id); userdb.upsert_watch(user["id"],card_id,body.target_price,body.notes); return {"ok":True}

@app.delete("/api/watchlist/{card_id}")
def delete_watch(card_id:str, user=Depends(current_user)):
    userdb.remove_watch(user["id"],card_id); return {"ok":True}

@app.get("/api/portfolio")
def get_portfolio(user=Depends(current_user)):
    items=[]; total_cost=0.0; total_value=0.0
    for row in userdb.portfolio(user["id"]):
        try: c=card_by_id(row["card_id"])
        except HTTPException: continue
        snap=snapshot(c.card_id,row["market"]); unit=snap["median"] or 0
        cost=row["cost_basis"]*row["quantity"]; value=unit*row["quantity"]
        total_cost+=cost; total_value+=value
        items.append(row|{"card":asdict(c),"snapshot":snap,"estimated_value":round(value,2),
                          "total_cost":round(cost,2),"gain_loss":round(value-cost,2)})
    return {"items":items,"summary":{"holdings":len(items),"cost":round(total_cost,2),"value":round(total_value,2),
            "gain_loss":round(total_value-total_cost,2),"return_percent":round((total_value-total_cost)/total_cost*100,1) if total_cost else None}}

@app.post("/api/portfolio")
def post_portfolio(body:HoldingRequest, user=Depends(current_user)):
    card_by_id(body.card_id)
    hid=userdb.add_holding(user["id"],body.card_id,body.market,body.quantity,body.cost_basis,body.notes,body.acquired_at)
    return {"ok":True,"id":hid}

@app.delete("/api/portfolio/{holding_id}")
def delete_portfolio(holding_id:int, user=Depends(current_user)):
    userdb.remove_holding(user["id"],holding_id); return {"ok":True}

def deal_evaluation(card_id: str, market: str, listing_price: float, shipping: float = 0,
                    tax: float = 0, fees: float = 0, resale_fee_rate: float = 13.25,
                    outbound_shipping: float = 5.0, target_roi: float = 20) -> dict:
    payload = analysis_payload(card_id, market, "1y")
    metrics = payload["metrics"]
    intelligence = payload["intelligence"]
    median = metrics.get("median")
    prices = sorted(float(x["numeric_price"]) for x in payload["sales"] if x.get("numeric_price") is not None)
    conservative = None
    if prices:
        # Use the lower quartile when enough comparable sales exist; otherwise
        # fall back to the lower of median and average for a cautious estimate.
        if len(prices) >= 4:
            conservative = round(statistics.quantiles(prices, n=4, method="inclusive")[0], 2)
        else:
            candidates = [v for v in (metrics.get("median"), metrics.get("average")) if v is not None]
            conservative = round(min(candidates), 2) if candidates else None

    total_cost = round(listing_price + shipping + tax + fees, 2)
    fee_multiplier = max(0.0, 1 - resale_fee_rate / 100)
    net_resale = round(conservative * fee_multiplier - outbound_shipping, 2) if conservative is not None else None
    profit = round(net_resale - total_cost, 2) if net_resale is not None else None
    roi = round(profit / total_cost * 100, 1) if profit is not None and total_cost > 0 else None
    discount = round((median - total_cost) / median * 100, 1) if median and median > 0 else None
    break_even_resale = round((total_cost + outbound_shipping) / fee_multiplier, 2) if fee_multiplier > 0 else None
    required_net_multiple = 1 + target_roi / 100
    max_total_cost = net_resale / required_net_multiple if net_resale is not None and required_net_multiple > 0 else None
    max_purchase_price = round(max(0, max_total_cost - shipping - tax - fees), 2) if max_total_cost is not None else None

    sales = int(metrics.get("sales") or 0)
    volatility = metrics.get("volatility")
    if sales >= 20 and (volatility is not None and volatility <= 30):
        confidence = "High"
    elif sales >= 8 and (volatility is None or volatility <= 60):
        confidence = "Moderate"
    else:
        confidence = "Low"

    if sales < 3 or conservative is None:
        verdict = "Insufficient data"
    elif roi is not None and roi >= target_roi and confidence != "Low":
        verdict = "Strong candidate"
    elif roi is not None and roi >= target_roi:
        verdict = "Speculative candidate"
    elif roi is not None and roi >= 0:
        verdict = "Thin margin"
    else:
        verdict = "Over market"

    safeguards=[]
    if sales < 8: safeguards.append(f"Only {sales} matching sales were found in the last year.")
    if volatility is not None and volatility > 60: safeguards.append(f"Price volatility is high at {volatility:.1f}%.")
    if intelligence.get("risk") == "High": safeguards.append("The selected market has high pricing risk.")
    if median is not None and total_cost > median: safeguards.append("Total landed cost is above the current median.")
    if not safeguards: safeguards.append("Comparable-sale coverage and pricing stability pass the basic safeguards.")

    return {
        "card_id": card_id, "market": market, "listing_price": round(listing_price,2),
        "shipping": round(shipping,2), "tax": round(tax,2), "fees": round(fees,2),
        "resale_fee_rate": round(resale_fee_rate,2), "outbound_shipping": round(outbound_shipping,2),
        "target_roi": round(target_roi,1), "total_cost": total_cost, "market_median": median,
        "conservative_value": conservative, "net_resale": net_resale, "estimated_profit": profit,
        "roi_percent": roi, "discount_percent": discount, "break_even_resale": break_even_resale,
        "max_purchase_price": max_purchase_price, "sales_count": sales, "volatility": volatility,
        "confidence": confidence, "verdict": verdict, "safeguards": safeguards,
        "market_intelligence": intelligence,
    }


CONFIDENCE_ORDER = {"Low": 0, "Moderate": 1, "High": 2}

def opportunity_score(result: dict) -> int:
    """Rank candidates without allowing one extreme metric to dominate."""
    roi = result.get("roi_percent")
    discount = result.get("discount_percent")
    confidence = CONFIDENCE_ORDER.get(result.get("confidence", "Low"), 0)
    sales = int(result.get("sales_count") or 0)
    intelligence = (result.get("market_intelligence") or {}).get("score") or 0

    roi_component = _clamped_score((float(roi) if roi is not None else -50) + 20, 0, 100)
    discount_component = _clamped_score((float(discount) if discount is not None else -25) + 25, 0, 100)
    confidence_component = [25, 65, 100][confidence]
    coverage_component = _clamped_score(math.log1p(sales) / math.log1p(40) * 100 if sales else 0, 0, 100)

    return round(
        roi_component * 0.35
        + discount_component * 0.20
        + confidence_component * 0.15
        + coverage_component * 0.15
        + float(intelligence) * 0.15
    )

def _clamped_score(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))

@app.post("/api/deals/scan")
def scan_deals(body: DealScanRequest, user=Depends(current_user)):
    ranked = []
    rejected = []

    for index, listing in enumerate(body.listings, start=1):
        try:
            card = card_by_id(listing.card_id)
            result = deal_evaluation(
                listing.card_id,
                listing.market,
                listing.listing_price,
                listing.shipping,
                listing.tax,
                listing.fees,
                listing.resale_fee_rate,
                listing.outbound_shipping,
                body.minimum_roi,
            )
            result["listing_url"] = listing.listing_url
            result["title"] = listing.title
            result["card"] = asdict(card)
            result["source_index"] = index
            result["opportunity_score"] = opportunity_score(result)

            total_cost = result["total_cost"]
            reasons = []
            if body.maximum_budget is not None and total_cost > body.maximum_budget:
                reasons.append(f"Landed cost exceeds the ${body.maximum_budget:,.2f} budget.")
            if result.get("roi_percent") is None or result["roi_percent"] < body.minimum_roi:
                reasons.append(f"Projected ROI is below {body.minimum_roi:.1f}%.")
            if int(result.get("sales_count") or 0) < body.minimum_sales:
                reasons.append(f"Only {result.get('sales_count') or 0} comparable sales; minimum is {body.minimum_sales}.")
            if CONFIDENCE_ORDER.get(result.get("confidence", "Low"), 0) < CONFIDENCE_ORDER[body.minimum_confidence]:
                reasons.append(f"Confidence is below {body.minimum_confidence}.")

            if reasons:
                result["rejection_reasons"] = reasons
                rejected.append(result)
                continue

            if body.save_candidates:
                result["id"] = userdb.add_deal(user["id"], result)
            ranked.append(result)
        except HTTPException as exc:
            rejected.append({
                "source_index": index,
                "card_id": listing.card_id,
                "title": listing.title,
                "error": exc.detail,
                "rejection_reasons": [str(exc.detail)],
            })
        except Exception as exc:
            rejected.append({
                "source_index": index,
                "card_id": listing.card_id,
                "title": listing.title,
                "error": str(exc),
                "rejection_reasons": ["Unable to evaluate this row."],
            })

    ranked.sort(
        key=lambda item: (
            item.get("opportunity_score") or 0,
            item.get("roi_percent") if item.get("roi_percent") is not None else -10000,
            item.get("estimated_profit") if item.get("estimated_profit") is not None else -10000,
        ),
        reverse=True,
    )
    for position, item in enumerate(ranked, start=1):
        item["rank"] = position

    return {
        "items": ranked,
        "rejected": rejected,
        "summary": {
            "submitted": len(body.listings),
            "qualified": len(ranked),
            "rejected": len(rejected),
            "total_landed_cost": round(sum(item.get("total_cost") or 0 for item in ranked), 2),
            "projected_profit": round(sum(item.get("estimated_profit") or 0 for item in ranked), 2),
            "average_roi": round(
                statistics.fmean(item["roi_percent"] for item in ranked if item.get("roi_percent") is not None),
                1,
            ) if any(item.get("roi_percent") is not None for item in ranked) else None,
        },
        "criteria": {
            "maximum_budget": body.maximum_budget,
            "minimum_roi": body.minimum_roi,
            "minimum_sales": body.minimum_sales,
            "minimum_confidence": body.minimum_confidence,
            "save_candidates": body.save_candidates,
        },
    }


@app.post("/api/deals/evaluate")
def evaluate_deal(body:DealRequest,user=Depends(current_user)):
    card_by_id(body.card_id)
    data=deal_evaluation(body.card_id,body.market,body.listing_price,body.shipping,body.tax,
                         body.fees,body.resale_fee_rate,body.outbound_shipping,body.target_roi)
    data["listing_url"]=body.listing_url
    data["id"]=userdb.add_deal(user["id"],data)
    return data

@app.get("/api/deals")
def get_deals(limit:int=Query(100,ge=1,le=250),verdict:str="",minimum_roi:float|None=None,user=Depends(current_user)):
    items=[]
    for r in userdb.deals(user["id"],limit,verdict,minimum_roi):
        try:r["card"]=asdict(card_by_id(r["card_id"]))
        except HTTPException:continue
        items.append(r)
    summary={
        "checks":len(items),
        "candidates":sum(1 for x in items if x.get("verdict") in ("Strong candidate","Speculative candidate")),
        "average_roi":round(statistics.fmean([x["roi_percent"] for x in items if x.get("roi_percent") is not None]),1) if any(x.get("roi_percent") is not None for x in items) else None,
        "estimated_profit":round(sum(x.get("estimated_profit") or 0 for x in items),2),
    }
    return {"items":items,"summary":summary}

@app.delete("/api/deals/{deal_id}")
def delete_deal(deal_id:int,user=Depends(current_user)):
    userdb.delete_deal(user["id"],deal_id)
    return {"ok":True}

@app.get("/api/dashboard")
def dashboard(authorization:str|None=Header(default=None)):
    wl=[];pf=[]
    if authorization:
        try:
            u=current_user(authorization);wl=userdb.watchlist(u["id"]);pf=userdb.portfolio(u["id"])
        except HTTPException:pass
    return {"watchlist_count":len(wl),"holding_count":len(pf),"catalog_cards":catalog.count(),
            "stored_sales":int(history.conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]),
            "catalog_updated":catalog.last_updated()}

app.mount("/assets",StaticFiles(directory=FRONTEND),name="assets")
@app.get("/")
def index(): return FileResponse(FRONTEND/"index.html")
@app.get("/{path:path}")
def spa(path:str):
    candidate=FRONTEND/path
    return FileResponse(candidate if candidate.exists() and candidate.is_file() else FRONTEND/"index.html")



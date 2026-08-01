from __future__ import annotations

import csv
import html
import json
import io
import queue
import re
import sqlite3
import threading
import time
import zipfile
import webbrowser
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote_plus, urljoin

import requests
from bs4 import BeautifulSoup

APP_NAME = "Pokémon Card Intelligence v26"
APP_DIR = Path(__import__("os").environ.get("POKEMON_APP_DIR", Path.home() / ".pokemon_card_market_web"))
DB_PATH = APP_DIR / "catalog_v10.sqlite3"
CACHE_PATH = APP_DIR / "sales_cache.json"
HISTORY_DB_PATH = APP_DIR / "sales_history.sqlite3"
IMAGE_CACHE_DIR = APP_DIR / "card_images"
SYMBOL_CACHE_DIR = APP_DIR / "set_symbols"
TCG_API = "https://api.pokemontcg.io/v2"
TCGDEX_API = "https://api.tcgdex.net/v2/en"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
REQUEST_TIMEOUT = 25


@dataclass
class Card:
    card_id: str
    name: str
    set_id: str
    set_name: str
    set_series: str
    number: str
    printed_total: str
    release_date: str
    rarity: str
    image_small: str
    set_symbol: str

    @property
    def display(self) -> str:
        suffix = f"/{self.printed_total}" if self.printed_total else ""
        rarity = f" • {self.rarity}" if self.rarity else ""
        series = f" ({self.set_series})" if self.set_series else ""
        return f"{self.name} — {self.set_name}{series} — {self.number}{suffix}{rarity}"


@dataclass
class Sale:
    date: str
    title: str
    price: str
    condition: str
    source: str
    url: str
    confidence: str
    grade_company: str = ""
    grade_value: str = ""


class CatalogDB:
    def __init__(self, path: Path):
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self._init()

    def _init(self):
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS cards (
                    card_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    set_id TEXT,
                    set_name TEXT NOT NULL,
                    set_series TEXT DEFAULT '',
                    number TEXT,
                    printed_total TEXT,
                    release_date TEXT,
                    rarity TEXT,
                    image_small TEXT,
                    set_symbol TEXT DEFAULT ''
                )
            """)
            # Lightweight migration for catalogs created by older versions.
            columns = {r[1] for r in self.conn.execute("PRAGMA table_info(cards)").fetchall()}
            if "set_series" not in columns:
                self.conn.execute("ALTER TABLE cards ADD COLUMN set_series TEXT DEFAULT ''")
            if "set_symbol" not in columns:
                self.conn.execute("ALTER TABLE cards ADD COLUMN set_symbol TEXT DEFAULT ''")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_cards_name ON cards(name)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_cards_set ON cards(set_name)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_cards_number ON cards(number)")
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0])

    def last_updated(self) -> str:
        row = self.conn.execute("SELECT value FROM metadata WHERE key='last_updated'").fetchone()
        return row[0] if row else "Never"

    def replace_cards(self, cards: Iterable[Card]):
        # Build and validate the replacement before touching the working catalog.
        # This prevents a failed refresh from leaving the application with zero cards.
        clean = []
        seen = set()
        for c in cards:
            if not c.card_id.strip() or not c.name.strip() or c.card_id in seen:
                continue
            seen.add(c.card_id)
            clean.append(c)
        if not clean:
            raise ValueError("The downloaded catalog contained no usable card records.")
        rows = [(c.card_id, c.name, c.set_id, c.set_name, c.set_series, c.number, c.printed_total,
                 c.release_date, c.rarity, c.image_small, c.set_symbol) for c in clean]
        with self.lock, self.conn:
            self.conn.execute("CREATE TEMP TABLE cards_new AS SELECT * FROM cards WHERE 0")
            self.conn.executemany("""
                INSERT OR REPLACE INTO cards_new
                (card_id,name,set_id,set_name,set_series,number,printed_total,release_date,rarity,image_small,set_symbol)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, rows)
            self.conn.execute("DELETE FROM cards")
            self.conn.execute("INSERT INTO cards SELECT * FROM cards_new")
            self.conn.execute("DROP TABLE cards_new")
            self.conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('last_updated',?)",
                              (datetime.now().strftime("%Y-%m-%d %H:%M"),))

    def search_advanced(
        self,
        query: str = "",
        set_name: str = "",
        number: str = "",
        rarity: str = "",
        series: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[Card], int]:
        """Ranked local-catalog search used by autocomplete and full results.

        The free-text query is matched against card name, set, series, collector
        number, rarity, set ID, and catalog ID. Every token must match at least
        one searchable field, which makes mixed searches such as ``151 char 199``
        useful without requiring a remote API call.
        """
        query = " ".join(query.strip().split())
        tokens = [token for token in query.split(" ") if token]
        clauses: list[str] = []
        args: list[object] = []
        searchable = "lower(name || ' ' || set_name || ' ' || set_series || ' ' || number || ' ' || rarity || ' ' || set_id || ' ' || card_id)"
        for token in tokens:
            clauses.append(f"{searchable} LIKE ?")
            args.append(f"%{token.lower()}%")
        if set_name.strip():
            clauses.append("lower(set_name || ' ' || set_series || ' ' || set_id) LIKE ?")
            args.append(f"%{set_name.strip().lower()}%")
        if number.strip():
            raw_number = number.strip().split("/")[0].strip()
            clauses.append("lower(number)=lower(?)")
            args.append(raw_number)
        if rarity.strip():
            clauses.append("lower(rarity)=lower(?)")
            args.append(rarity.strip())
        if series.strip():
            clauses.append("lower(set_series)=lower(?)")
            args.append(series.strip())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rank_args: list[object] = []
        if query:
            order = """CASE
                WHEN lower(name)=lower(?) THEN 0
                WHEN lower(name) LIKE lower(?) THEN 1
                WHEN lower(set_name)=lower(?) THEN 2
                WHEN lower(card_id)=lower(?) THEN 3
                ELSE 4 END,"""
            rank_args = [query, f"{query}%", query, query]
        else:
            order = ""
        total = int(self.conn.execute(f"SELECT COUNT(*) FROM cards{where}", args).fetchone()[0])
        rows = self.conn.execute(
            f"SELECT * FROM cards{where} ORDER BY {order} release_date DESC, name, set_name, CAST(number AS INTEGER), number LIMIT ? OFFSET ?",
            args + rank_args + [limit, offset],
        ).fetchall()
        return [Card(**dict(r)) for r in rows], total

    def facets(self) -> dict[str, list[str]]:
        rarities = [r[0] for r in self.conn.execute("SELECT DISTINCT rarity FROM cards WHERE rarity<>'' ORDER BY rarity").fetchall()]
        series = [r[0] for r in self.conn.execute("SELECT DISTINCT set_series FROM cards WHERE set_series<>'' ORDER BY set_series").fetchall()]
        return {"rarities": rarities, "series": series}

    def search(self, name: str, set_name: str, number: str, limit: int = 500) -> list[Card]:
        clauses, args = [], []
        if name.strip():
            clauses.append("name LIKE ?")
            args.append(f"%{name.strip()}%")
        if set_name.strip():
            clauses.append("(set_name LIKE ? OR set_series LIKE ? OR set_id LIKE ?)")
            term = f"%{set_name.strip()}%"
            args.extend([term, term, term])
        if number.strip():
            raw_number = number.strip().split("/")[0].strip()
            clauses.append("number = ?")
            args.append(raw_number)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        # Rank exact and prefix matches ahead of broad substring matches so the
        # exact printing is easier to locate in large result sets.
        rank_args = []
        if name.strip():
            rank = "CASE WHEN lower(name)=lower(?) THEN 0 WHEN name LIKE ? THEN 1 ELSE 2 END,"
            rank_args = [name.strip(), f"{name.strip()}%"]
        else:
            rank = ""
        sql = f"SELECT * FROM cards{where} ORDER BY {rank} name, release_date DESC, set_name, CAST(number AS INTEGER), number LIMIT ?"
        args = args + rank_args + [limit]
        rows = self.conn.execute(sql, args).fetchall()
        return [Card(**dict(r)) for r in rows]


class SalesHistoryDB:
    """Persistent, deduplicated local history collected from public sale pages."""
    def __init__(self, path: Path):
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS sales (
                    card_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    date TEXT,
                    title TEXT,
                    price TEXT,
                    condition TEXT,
                    source TEXT,
                    url TEXT,
                    confidence TEXT,
                    grade_company TEXT DEFAULT '',
                    grade_value TEXT DEFAULT '',
                    first_seen TEXT,
                    last_seen TEXT,
                    PRIMARY KEY(card_id, fingerprint)
                )
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_card_date ON sales(card_id, date)")

    @staticmethod
    def _fingerprint(sale: Sale) -> str:
        normalized = re.sub(r"[^a-z0-9]+", " ", sale.title.lower()).strip()
        return "|".join((sale.date, sale.price, sale.source, normalized, sale.condition,
                         sale.grade_company, sale.grade_value))

    def merge(self, card_id: str, sales: Iterable[Sale]) -> int:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows=[]
        for sale in sales:
            rows.append((card_id, self._fingerprint(sale), sale.date, sale.title, sale.price,
                         sale.condition, sale.source, sale.url, sale.confidence,
                         sale.grade_company, sale.grade_value, now, now))
        if not rows:
            return 0
        with self.lock, self.conn:
            before=self.conn.total_changes
            self.conn.executemany("""
                INSERT INTO sales(card_id,fingerprint,date,title,price,condition,source,url,confidence,
                                  grade_company,grade_value,first_seen,last_seen)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(card_id,fingerprint) DO UPDATE SET
                    url=excluded.url, confidence=excluded.confidence, last_seen=excluded.last_seen
            """, rows)
            return self.conn.total_changes-before

    def get(self, card_id: str, days: int) -> list[Sale]:
        rows=self.conn.execute("SELECT * FROM sales WHERE card_id=?", (card_id,)).fetchall()
        cutoff=datetime.now()-timedelta(days=max(1,int(days)))
        out=[]
        for r in rows:
            try: dt=datetime.strptime(r['date'], '%Y-%m-%d')
            except (ValueError, TypeError): continue
            if dt < cutoff: continue
            out.append(Sale(r['date'],r['title'],r['price'],r['condition'],r['source'],r['url'],
                            r['confidence'],r['grade_company'],r['grade_value']))
        out.sort(key=lambda x:x.date, reverse=True)
        return out

    def count(self, card_id: str) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM sales WHERE card_id=?",(card_id,)).fetchone()[0])


class PublicDataClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    @staticmethod
    def _card_from_json(x: dict, fallback_set_id: str = "") -> Card:
        s = x.get("set") or {}
        images = x.get("images") or {}
        card_id = str(x.get("id", ""))
        derived_set_id = card_id.rsplit("-", 1)[0] if "-" in card_id else ""
        set_id = str(s.get("id") or fallback_set_id or derived_set_id)
        return Card(
            card_id=card_id,
            name=str(x.get("name", "")),
            set_id=set_id,
            set_name=str(s.get("name", "")),
            set_series=str(s.get("series", "")),
            number=str(x.get("number", "")),
            printed_total=str(s.get("printedTotal", "")),
            release_date=str(s.get("releaseDate", "")),
            rarity=str(x.get("rarity", "")),
            image_small=str(images.get("small", "")),
            set_symbol=str((s.get("images") or {}).get("symbol", "")),
        )

    @staticmethod
    def _set_meta_from_json(x: dict) -> dict:
        images = x.get("images") or {}
        return {
            "id": str(x.get("id", "")),
            "name": str(x.get("name", "")),
            "series": str(x.get("series", "")),
            "printedTotal": str(x.get("printedTotal", "")),
            "releaseDate": str(x.get("releaseDate", "")),
            "symbol": str(images.get("symbol") or (f"https://images.pokemontcg.io/{x.get('id')}/symbol.png" if x.get("id") else "")),
        }

    @staticmethod
    def _hydrate_card(card: Card, set_meta: dict[str, dict]) -> Card:
        sid = card.set_id or (card.card_id.rsplit("-", 1)[0] if "-" in card.card_id else "")
        m = set_meta.get(sid) or {}
        release = str(m.get("releaseDate") or card.release_date or "").replace("/", "-")
        symbol = str(m.get("symbol") or card.set_symbol or (f"https://images.pokemontcg.io/{sid}/symbol.png" if sid else ""))
        return Card(
            card_id=card.card_id, name=card.name, set_id=sid,
            set_name=str(m.get("name") or card.set_name),
            set_series=m.get("series") or card.set_series,
            number=card.number,
            printed_total=m.get("printedTotal") or card.printed_total,
            release_date=release,
            rarity=card.rarity, image_small=card.image_small,
            set_symbol=symbol,
        )

    def _fetch_sets_api(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        page = 1
        while True:
            r = self.session.get(f"{TCG_API}/sets", params={"page": page, "pageSize": 250, "orderBy": "releaseDate"}, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            payload = r.json()
            data = payload.get("data", [])
            for x in data:
                m = self._set_meta_from_json(x)
                if m["id"]:
                    out[m["id"]] = m
            if not data or len(out) >= int(payload.get("totalCount", len(out))):
                break
            page += 1
        return out

    def _fetch_sets_tcgdex(self) -> dict[str, dict]:
        """Secondary public, keyless set source used to repair missing metadata."""
        out: dict[str, dict] = {}
        r = self.session.get(f"{TCGDEX_API}/sets", timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        payload = r.json()
        rows = payload if isinstance(payload, list) else payload.get("data", payload.get("sets", []))
        for x in rows if isinstance(rows, list) else []:
            if not isinstance(x, dict):
                continue
            sid = str(x.get("id", ""))
            if not sid:
                continue
            serie = x.get("serie") or x.get("series") or {}
            if isinstance(serie, dict):
                series_name = str(serie.get("name", ""))
            else:
                series_name = str(serie or "")
            counts = x.get("cardCount") or {}
            printed = counts.get("official") or counts.get("total") or x.get("printedTotal") or ""
            symbol = x.get("symbol") or f"https://assets.tcgdex.net/en/{sid}/symbol.png"
            out[sid] = {
                "id": sid, "name": str(x.get("name", "")), "series": series_name,
                "printedTotal": str(printed), "releaseDate": str(x.get("releaseDate", "")),
                "symbol": str(symbol),
            }
        return out

    @staticmethod
    def _merge_set_maps(*maps: dict[str, dict]) -> dict[str, dict]:
        merged: dict[str, dict] = {}
        for source in maps:
            for sid, meta in source.items():
                dest = merged.setdefault(sid, {"id": sid})
                for key, value in meta.items():
                    if value not in (None, "", 0, {}):
                        dest[key] = value
        return merged

    @staticmethod
    def _validate_catalog(cards: list[Card]) -> None:
        if not cards:
            raise RuntimeError("No cards were returned by the public catalog.")
        usable = [c for c in cards if c.card_id.strip() and c.name.strip()]
        if not usable:
            raise RuntimeError("The public catalog returned records, but none had a card ID and name.")

    def _fetch_catalog_api(self, progress=None) -> list[Card]:
        """Use the API first, with retries and a conservative page size."""
        cards: list[Card] = []
        try:
            primary_sets = self._fetch_sets_api()
        except Exception:
            primary_sets = {}
        try:
            secondary_sets = self._fetch_sets_tcgdex()
        except Exception:
            secondary_sets = {}
        set_meta = self._merge_set_maps(secondary_sets, primary_sets)
        page = 1
        page_size = 100
        while True:
            last_error = None
            for attempt in range(4):
                try:
                    r = self.session.get(
                        f"{TCG_API}/cards",
                        params={"page": page, "pageSize": page_size, "orderBy": "id"},
                        timeout=REQUEST_TIMEOUT,
                    )
                    if r.status_code >= 500:
                        raise requests.HTTPError(f"Pokémon TCG API returned HTTP {r.status_code}", response=r)
                    r.raise_for_status()
                    payload = r.json()
                    break
                except (requests.RequestException, ValueError) as exc:
                    last_error = exc
                    if attempt == 3:
                        raise
                    time.sleep(1.5 * (attempt + 1))
            else:
                raise last_error or RuntimeError("Unknown API error")

            data = payload.get("data", [])
            cards.extend(self._card_from_json(x) for x in data)
            total = int(payload.get("totalCount", len(cards)))
            if progress:
                progress(len(cards), total)
            if not data or len(cards) >= total:
                break
            page += 1
            time.sleep(0.15)
        hydrated = [self._hydrate_card(c, set_meta) for c in cards]
        self._validate_catalog(hydrated)
        return hydrated

    def _fetch_catalog_github(self, progress=None) -> list[Card]:
        """Download the public PokémonTCG data repository and join every card file to sets/en.json."""
        last_error = None
        for branch in ("master", "main"):
            try:
                url = f"https://codeload.github.com/PokemonTCG/pokemon-tcg-data/zip/refs/heads/{branch}"
                r = self.session.get(url, timeout=120)
                r.raise_for_status()
                cards: list[Card] = []
                set_meta: dict[str, dict] = {}
                with zipfile.ZipFile(io.BytesIO(r.content)) as archive:
                    set_files = [n for n in archive.namelist() if n.replace("\\", "/").endswith("/sets/en.json")]
                    if not set_files:
                        raise RuntimeError("sets/en.json was not found in the public repository archive.")
                    raw_sets = json.loads(archive.read(set_files[0]).decode("utf-8-sig"))
                    if isinstance(raw_sets, dict):
                        raw_sets = raw_sets.get("data") or raw_sets.get("sets") or list(raw_sets.values())
                    for x in raw_sets if isinstance(raw_sets, list) else []:
                        if isinstance(x, dict):
                            m = self._set_meta_from_json(x)
                            if m["id"]:
                                set_meta[m["id"]] = m

                    names = sorted(
                        n for n in archive.namelist()
                        if "/cards/en/" in n.replace("\\", "/") and n.lower().endswith(".json")
                    )
                    if not names:
                        raise RuntimeError("No English card JSON files were found in the public repository archive.")
                    total_files = len(names)
                    for index, name in enumerate(names, 1):
                        try:
                            data = json.loads(archive.read(name).decode("utf-8-sig"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if isinstance(data, dict):
                            data = data.get("data") or data.get("cards") or []
                        if isinstance(data, list):
                            file_set_id = Path(name).stem
                            meta = set_meta.get(file_set_id, {})
                            for x in data:
                                if not isinstance(x, dict):
                                    continue
                                card = self._card_from_json(x, file_set_id)
                                # Repository card files intentionally omit the nested set object.
                                # Attach the authoritative set row by the card file's set ID.
                                sid = file_set_id or card.set_id
                                cards.append(Card(
                                    card_id=card.card_id,
                                    name=card.name,
                                    set_id=sid,
                                    set_name=str(meta.get("name") or card.set_name or f"Set {sid}"),
                                    set_series=str(meta.get("series") or card.set_series),
                                    number=card.number,
                                    printed_total=str(meta.get("printedTotal") or card.printed_total),
                                    release_date=str(meta.get("releaseDate") or card.release_date).replace("/", "-"),
                                    rarity=card.rarity,
                                    image_small=card.image_small or (f"https://images.pokemontcg.io/{sid}/{card.number}.png" if sid and card.number else ""),
                                    set_symbol=str(meta.get("symbol") or (f"https://images.pokemontcg.io/{sid}/symbol.png" if sid else "")),
                                ))
                        if progress:
                            progress(index, total_files)
                self._validate_catalog(cards)
                return cards
            except Exception as exc:
                last_error = exc
        raise RuntimeError(f"GitHub public catalog failed: {last_error}")

    def fetch_catalog(self, progress=None) -> list[Card]:
        # The repository is one bulk download and is substantially more reliable
        # than hundreds of anonymous paginated API calls.
        try:
            return self._fetch_catalog_github(progress)
        except Exception as github_error:
            try:
                return self._fetch_catalog_api(progress)
            except Exception as api_error:
                raise RuntimeError(
                    "Both public catalog sources failed. "
                    f"GitHub error: {github_error}. API error: {api_error}"
                ) from api_error

    @staticmethod
    def _norm(text: str) -> str:
        text = html.unescape(text).lower()
        text = re.sub(r"[^a-z0-9]+", " ", text)
        return " ".join(text.split())

    @staticmethod
    def _set_tokens(card: Card) -> set[str]:
        """Build conservative aliases for the exact printed set."""
        raw = [card.set_name, card.set_series, card.set_id]
        aliases = {
            "sv": "scarlet violet", "swsh": "sword shield", "sm": "sun moon",
            "xy": "xy", "bw": "black white", "hgss": "heartgold soulsilver",
        }
        tokens: set[str] = set()
        for value in raw:
            norm = PublicDataClient._norm(value.replace("Pokémon", "Pokemon"))
            tokens.update(w for w in norm.split() if len(w) > 1 and w not in {"pokemon", "the", "and", "set"})
        sid = PublicDataClient._norm(card.set_id)
        prefix = re.match(r"[a-z]+", sid)
        if prefix and prefix.group(0) in aliases:
            tokens.update(aliases[prefix.group(0)].split())
        return tokens

    @staticmethod
    def _number_matches(text: str, card: Card) -> bool:
        t = PublicDataClient._norm(text)
        n = re.escape(PublicDataClient._norm(card.number))
        if not n:
            return False
        # Accept 123, #123, or 123/198 but not digits embedded in a larger number.
        return bool(re.search(rf"(?<![a-z0-9])#?{n}(?:\s*/\s*{re.escape(PublicDataClient._norm(card.printed_total))})?(?![a-z0-9])", t))

    def _match_confidence(self, title: str, card: Card) -> str:
        t = self._norm(title)
        name_words = [w for w in self._norm(card.name).split() if w]
        set_tokens = self._set_tokens(card)
        score = 0
        if name_words and all(w in t.split() for w in name_words):
            score += 6
        elif name_words and sum(w in t.split() for w in name_words) >= max(1, len(name_words) - 1):
            score += 3
        if self._number_matches(title, card):
            score += 5
        present_set = sum(1 for w in set_tokens if w in t.split())
        if set_tokens and present_set >= max(1, min(2, len(set_tokens))):
            score += 4
        elif present_set:
            score += 1
        if card.release_date[:4] and card.release_date[:4] in t:
            score += 1
        if any(term in t.split() for term in ("lot", "bundle", "proxy", "custom", "reprint")):
            score -= 6
        if score >= 13:
            return "High"
        if score >= 9:
            return "Medium"
        return "Low"

    @staticmethod
    def _parse_price(text: str) -> Optional[str]:
        """Return the last currency amount in a text block.

        Sold rows can contain a Time Warp subscription price before the actual
        sale price (for example, "$6/month ... $430.00").  Reading the first
        dollar amount therefore makes every sale appear to have the same price.
        """
        matches = re.findall(r"\$\s?([0-9][0-9,]*(?:\.\d{1,2})?)", text)
        if not matches:
            return None
        value = matches[-1]
        if "." in value:
            dollars, cents = value.rsplit(".", 1)
            value = f"{dollars}.{cents.ljust(2, '0')}"
        return f"${value}"

    @classmethod
    def _parse_sale_price(cls, row, marketplace_link) -> Optional[str]:
        """Extract the actual sold price from the row's price cell.

        PriceCharting rows include unrelated dollar figures in the Time Warp
        subscription cell.  The true transaction price is normally in a cell
        after the marketplace/title cell.  We inspect those cells first and
        only fall back to the final currency amount in the whole row.
        """
        title_cell = marketplace_link.find_parent(["td", "th"])
        if title_cell is not None:
            sibling = title_cell.find_next_sibling(["td", "th"])
            while sibling is not None:
                text = " ".join(sibling.get_text(" ", strip=True).split())
                # A sale-price cell is typically a bare dollar value.  Avoid
                # subscription and recurring-price copy if the layout changes.
                if "/month" not in text.lower() and "subscribe" not in text.lower():
                    amounts = re.findall(r"\$\s?([0-9][0-9,]*(?:\.\d{1,2})?)", text)
                    if amounts:
                        return cls._parse_price(text)
                sibling = sibling.find_next_sibling(["td", "th"])

        cells = row.find_all(["td", "th"], recursive=False)
        for cell in reversed(cells):
            text = " ".join(cell.get_text(" ", strip=True).split())
            if "/month" in text.lower() or "subscribe" in text.lower():
                continue
            price = cls._parse_price(text)
            if price:
                return price

        return cls._parse_price(" ".join(row.get_text(" ", strip=True).split()))

    @staticmethod
    def _parse_date(text: str) -> str:
        patterns = [
            r"(?:Sold|Ended)\s+([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})",
            r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})",
            r"(\d{4}-\d{2}-\d{2})",
            r"(\d{1,2}/\d{1,2}/\d{4})",
        ]
        for p in patterns:
            m = re.search(p, text)
            if m: return m.group(1)
        return "Unknown"

    @staticmethod
    def _grading_details(text: str, section_context: str = "") -> tuple[str, str]:
        """Return a supported grading company and explicit numeric grade.

        Marketplace titles vary substantially (for example ``PSA GEM MT 10``,
        ``TAG Graded 10`` and ``CGC 10 Pristine``).  The previous expression
        required the company and grade to be almost adjacent and therefore
        missed valid graded sales.  This version accepts a small, controlled
        group of grading words between them and can use the PriceCharting table
        heading as grade context when the title names the company but omits the
        number.
        """
        raw = f" {text.lower()} "
        t = " " + re.sub(r"[^a-z0-9.+/-]+", " ", raw) + " "
        ctx = " " + re.sub(r"[^a-z0-9.+/-]+", " ", section_context.lower()) + " "
        company_patterns = [
            ("PSA", r"psa"),
            ("Beckett", r"(?:bgs|beckett)"),
            ("CGC", r"cgc"),
            ("TAG", r"tag"),
        ]
        filler = r"(?:graded|grade|gem|mint|mt|nm|pristine|perfect|black|label|gold|standard|authentic)"
        grade_token = r"(10|[1-9](?:\.5)?)"

        def normalize(value: str) -> str:
            number = float(value)
            return str(int(number)) if number.is_integer() else str(number)

        for company, cp in company_patterns:
            if not re.search(rf"\b{cp}\b", t):
                continue
            patterns = [
                rf"\b{cp}\b(?:\s+{filler}){{0,5}}\s*{grade_token}(?!\d)",
                rf"(?<!\d){grade_token}(?:\s+{filler}){{0,5}}\s*\b{cp}\b",
                rf"\b{cp}\s*{grade_token}(?!\d)",  # PSA10 / CGC9.5
            ]
            for pattern in patterns:
                m = re.search(pattern, t)
                if m:
                    values = [g for g in m.groups() if g and re.fullmatch(r"10|[1-9](?:\.5)?", g)]
                    if values:
                        return company, normalize(values[-1])

            # PriceCharting separates sales into named grade tables.  Use that
            # heading only after the listing itself has identified the grader.
            context_patterns = [
                rf"\b{cp}\b(?:\s+{filler}){{0,4}}\s*{grade_token}(?!\d)",
                rf"\bgrade\s*{grade_token}(?!\d)",
            ]
            for pattern in context_patterns:
                m = re.search(pattern, ctx)
                if m:
                    values = [g for g in m.groups() if g and re.fullmatch(r"10|[1-9](?:\.5)?", g)]
                    if values:
                        return company, normalize(values[-1])
        return "", ""

    @staticmethod
    def _sale_section_context(row) -> str:
        """Find the nearby PriceCharting sold-listing heading for a row."""
        parts: list[str] = []
        table = row.find_parent("table")
        if table is not None:
            for attr in ("id", "class", "data-grade", "data-condition"):
                value = table.get(attr)
                if isinstance(value, list):
                    parts.extend(value)
                elif value:
                    parts.append(str(value))
            heading = table.find_previous(["h1", "h2", "h3", "h4", "button", "a"])
            if heading is not None:
                parts.append(heading.get_text(" ", strip=True))
        parent = row.find_parent(["div", "section"])
        if parent is not None:
            for attr in ("id", "class", "data-grade", "data-condition"):
                value = parent.get(attr)
                if isinstance(value, list):
                    parts.extend(value)
                elif value:
                    parts.append(str(value))
        return " ".join(parts)

    @staticmethod
    def _grade_bucket(grade: str) -> str:
        try:
            return str(max(1, min(10, int(float(grade)))))
        except (TypeError, ValueError):
            return ""

    @classmethod
    def _condition(cls, text: str, section_context: str = "") -> tuple[str, str, str]:
        """Classify only explicitly stated conditions.

        Unclear seller descriptions are deliberately placed in Other. This is
        safer than inferring a condition from vague adjectives or card defects.
        """
        company, grade = cls._grading_details(text, section_context)
        if company and grade:
            return "Graded", company, grade

        t = " " + re.sub(r"[^a-z0-9.+/-]+", " ", text.lower()) + " "
        rules = [
            ("Damaged", [r"\bdamaged\b", r"\bdmg\b"]),
            ("Heavily Played", [r"\bheavily played\b", r"\bheavy played\b", r"\bheavy play\b", r"\bcondition\s*[:\-]?\s*hp\b", r"\braw\s+hp\b"]),
            ("Moderately Played", [r"\bmoderately played\b", r"\bmoderate played\b", r"\bmoderate play\b", r"(?:^|[ /,;\[(])mp(?:$|[ /,;\])])"]),
            ("Lightly Played", [r"\blightly played\b", r"\blight played\b", r"\blight play\b", r"(?:^|[ /,;\[(])lp(?:$|[ /,;\])])"]),
            ("Near Mint", [r"\bnear mint\b", r"\bnm[- /]?mt\b", r"(?:^|[ /,;\[(])nm(?:$|[ /,;\])])"]),
        ]
        for label, patterns in rules:
            if any(re.search(pattern, t) for pattern in patterns):
                return label, "", ""
        return "Unstated / Other", "", ""

    @staticmethod
    def _is_jumbo_listing(text: str) -> bool:
        t = " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "
        return any(re.search(p, t) for p in (
            r"\bjumbo\b", r"\boversized\b", r"\bover sized\b",
            r"\bgiant card\b", r"\blarge promo card\b", r"\b8 x 10\b",
        ))

    def _sale_identity_is_safe(self, title: str, row_text: str, card: Card) -> bool:
        """Reject obvious wrong-format or wrong-card rows before display."""
        combined = f"{title} {row_text}"
        if self._is_jumbo_listing(combined):
            return False
        t = self._norm(combined)
        blocked = ("proxy", "custom", "reprint", "replica", "digital card", "code card")
        if any(term in t for term in blocked):
            return False
        # Lots frequently mix conditions and printings, so they are not valid
        # individual-card comparable sales.
        if re.search(r"\b(lot|bundle|collection)\b", t):
            return False
        name_words = [w for w in self._norm(card.name).split() if w]
        if name_words and not all(w in t.split() for w in name_words):
            return False
        # If the listing states a collector number, it must be the selected one.
        number_mentions = re.findall(r"(?<![a-z0-9])#?(\d{1,4})(?:\s*/\s*(\d{1,4}))?(?![a-z0-9])", t)
        plausible = [(a, b) for a, b in number_mentions if b or a == self._norm(card.number)]
        if plausible and not self._number_matches(combined, card):
            return False
        return True

    def _pricecharting_search_url(self, card: Card) -> str:
        # PriceCharting works best with card name + collector number. Including every
        # catalog field can over-constrain its search and return no products.
        query = f"{card.name} {card.number} {card.set_name}".strip()
        return "https://www.pricecharting.com/search-products?q=" + quote_plus(query) + "&type=prices"

    def _pricecharting_candidate_score(self, text: str, href: str, card: Card) -> int:
        t = self._norm(text + " " + href.replace("-", " "))
        words = set(t.split())
        score = 0

        name_words = [w for w in self._norm(card.name).split() if w]
        if name_words and all(w in words for w in name_words):
            score += 12
        elif name_words:
            score += 3 * sum(w in words for w in name_words)

        if self._number_matches(text + " " + href, card):
            score += 10
        else:
            # Product slugs usually end with the collector number.
            num = self._norm(card.number)
            if num and re.search(rf"(?:^|\s){re.escape(num)}(?:$|\s)", t):
                score += 6

        set_phrase = self._norm(card.set_name)
        if set_phrase and set_phrase in t:
            score += 12
        else:
            meaningful = [w for w in set_phrase.split() if w not in {"pokemon", "the", "and", "set"}]
            score += 3 * sum(w in words for w in meaningful)

        # Series and release year are useful tie-breakers, but are not required because
        # PriceCharting frequently omits them from search-result text.
        series_words = [w for w in self._norm(card.set_series).split() if w not in {"pokemon", "the", "and"}]
        score += sum(w in words for w in series_words)
        if card.release_date[:4] and card.release_date[:4] in words:
            score += 1

        return score

    def find_pricecharting_product(self, card: Card) -> tuple[Optional[str], str]:
        search_url = self._pricecharting_search_url(card)
        # Use staged searches. The first is set-specific; later searches improve recall
        # when PriceCharting names a set differently from the Pokémon TCG catalog.
        queries = [
            f"{card.name} {card.number} {card.set_name}",
            f"{card.name} {card.number}",
            f"{card.name} #{card.number}",
        ]
        candidates: dict[str, tuple[int, str]] = {}
        last_response_url = search_url

        for query in queries:
            r = self.session.get(
                "https://www.pricecharting.com/search-products",
                params={"q": query, "type": "prices"},
                timeout=REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            last_response_url = r.url

            # A unique search can redirect directly to the product page.
            if "/game/pokemon-" in r.url:
                score = self._pricecharting_candidate_score(r.url, r.url, card)
                candidates[r.url] = max(candidates.get(r.url, (-1, "")), (score, r.url))
                continue

            soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.select('a[href*="/game/pokemon-"]'):
                href = urljoin(r.url, a.get("href", ""))
                title = " ".join(a.get_text(" ", strip=True).split())
                container = a.find_parent(["tr", "li", "div", "article"])
                combined = " ".join(container.get_text(" ", strip=True).split()) if container else title
                score = self._pricecharting_candidate_score(combined, href, card)
                old = candidates.get(href)
                if old is None or score > old[0]:
                    candidates[href] = (score, combined)

            if candidates and max(v[0] for v in candidates.values()) >= 28:
                break

        if not candidates:
            return None, last_response_url

        ranked = sorted(((score, url, text) for url, (score, text) in candidates.items()), reverse=True)
        best_score, best_url, _ = ranked[0]
        # Require exact name plus either exact set or a strong collector-number match.
        # This threshold is intentionally lower than v4 because PriceCharting search
        # results often omit series/set metadata even when the product is correct.
        return (best_url if best_score >= 20 else None), last_response_url

    def pricecharting_sales(self, card: Card) -> tuple[list[Sale], Optional[str]]:
        """Read public eBay and TCGPlayer sold rows aggregated on PriceCharting.

        PriceCharting exposes both marketplaces in the sold-listing tables.  The
        layout includes Time Warp/subscription links before the actual marketplace
        link, so selecting the first anchor (the old behavior) produced unreadable
        rows.  This parser targets marketplace links and accepts ISO sale dates.
        """
        product_url, search_url = self.find_pricecharting_product(card)
        if not product_url:
            return [], search_url
        r = self.session.get(product_url, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        sales: list[Sale] = []
        seen = set()

        # Scan all rows because PriceCharting uses a separate table for each grade.
        # Only rows containing an eBay or TCGPlayer marketplace link are accepted.
        for row in soup.select("tr"):
            marketplace_link = row.select_one(
                'a[href*="ebay.com"], a[href*="ebay.us"], '
                'a[href*="tcgplayer.com"], a[href*="partner.tcgplayer.com"]'
            )
            if marketplace_link is None:
                continue

            text = " ".join(row.get_text(" ", strip=True).split())
            price = self._parse_sale_price(row, marketplace_link)
            date = self._parse_date(text)
            if not price or date == "Unknown":
                continue

            href = urljoin(product_url, marketplace_link.get("href", ""))
            title = " ".join(
                (marketplace_link.get("title") or marketplace_link.get_text(" ", strip=True)).split()
            )
            if not title:
                continue

            href_lower = href.lower()
            row_lower = text.lower()
            if "tcgplayer" in href_lower or "[tcgplayer]" in row_lower:
                source = "TCGPlayer"
            elif "ebay" in href_lower or "[ebay]" in row_lower:
                source = "eBay"
            else:
                continue

            # Exclude jumbo, lots, proxies, and clearly mismatched card numbers.
            if not self._sale_identity_is_safe(title, text, card):
                continue
            confidence = self._match_confidence(title + " " + text, card)
            # The product page is already selected for the exact printing, but a
            # low-confidence marketplace row is still placed under review only
            # when its identity checks pass.
            section_context = self._sale_section_context(row)
            condition, grade_company, grade_value = self._condition(text, section_context)
            key = (date, title, price, source, condition, grade_company, grade_value)
            if key in seen:
                continue
            seen.add(key)
            sales.append(Sale(
                date, title, price, condition, source, href, confidence,
                grade_company, grade_value
            ))

        # Do not globally truncate here. PriceCharting groups the page by grade,
        # so an early 100-row cap can consume only PSA 10 rows and discard later
        # PSA grades, CGC, Beckett, and TAG tables. recent_sales() applies the
        # requested limit of 10 independently to every condition/company/grade.
        return sales, product_url

    def ebay_sales(self, card: Card) -> tuple[list[Sale], str]:
        """Return an eBay sold-search URL without scraping it.

        eBay now redirects unauthenticated automated sold-search requests to its
        sign-in service, which produces HTTP 403 errors. The user's normal browser
        can still open the search and use their existing eBay session. Keeping this
        manual avoids unreliable bypasses, stored credentials, and API keys.
        """
        number = card.number
        if card.printed_total:
            number = f"{card.number}/{card.printed_total}"
        query = f'{card.name} {number} "{card.set_name}" pokemon card'
        url = "https://www.ebay.com/sch/i.html?_nkw=" + quote_plus(query) + "&LH_Sold=1&LH_Complete=1&_sop=13"
        return [], url

    def recent_sales(self, card: Card, days: int = 30) -> tuple[list[Sale], dict[str, str]]:
        all_sales: list[Sale] = []
        links: dict[str, str] = {}
        errors = []
        try:
            pc, pc_url = self.pricecharting_sales(card)
            all_sales.extend(pc)
            if pc_url: links["PriceCharting"] = pc_url
        except Exception as e:
            errors.append(f"PriceCharting: {e}")
        # eBay sold results are opened in the user's browser rather than fetched
        # by requests, because automated keyless requests are redirected to sign-in.
        eb, eb_url = self.ebay_sales(card)
        all_sales.extend(eb)
        links["eBay sold search"] = eb_url

        def date_key(s: Sale):
            for fmt in ("%Y-%m-%d", "%b %d, %Y", "%m/%d/%Y"):
                try: return datetime.strptime(s.date, fmt)
                except ValueError: pass
            return datetime.min

        # "Last 10" means newest first. Confidence is a tie-breaker for
        # multiple records on the same date, not the primary sort key.
        rank = {"High": 3, "Medium": 2, "Low": 1}
        all_sales.sort(key=lambda x: (date_key(x), rank.get(x.confidence, 0)), reverse=True)
        unique, seen = [], set()
        for s in all_sales:
            fingerprint = (self._norm(s.title), s.price, s.date)
            if fingerprint in seen: continue
            seen.add(fingerprint)
            unique.append(s)
        # Return every readable sale in the selected time window.  The public
        # product page determines how much history is available; no arbitrary
        # ten-row cap is applied.
        cutoff = datetime.now() - timedelta(days=max(1, int(days)))
        organized = [s for s in unique if date_key(s) >= cutoff]
        organized.sort(key=lambda x: (date_key(x), rank.get(x.confidence, 0)), reverse=True)
        if errors:
            links["Errors"] = " | ".join(errors)
        return organized, links



import os
import re
import json
import sqlite3
import threading
import time
import secrets
import requests
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from functools import lru_cache
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import feedparser
from bs4 import BeautifulSoup
from flask import Flask, jsonify, request, send_from_directory
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash
from openai import OpenAI

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

# ------------------------------
# Load environment variables (before reading config/DB env vars)
# ------------------------------
try:
    from dotenv import load_dotenv
    env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
    else:
        config_example = Path(__file__).parent.parent / "config.env.example"
        if config_example.exists():
            load_dotenv(config_example)
except ImportError:
    pass

app = Flask(__name__, static_folder="../public", static_url_path="")
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", secrets.token_hex(32))

# ------------------------------
# Database (Neon Postgres via DATABASE_URL, or SQLite for local dev)
# ------------------------------
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")
DB_PATH = os.getenv("DB_PATH", str(Path(__file__).parent / "app.db"))

DB_INTEGRITY_ERRORS: Tuple[type, ...] = (
    (sqlite3.IntegrityError, psycopg.IntegrityError)
    if psycopg is not None
    else (sqlite3.IntegrityError,)
)

_db_init_lock = threading.Lock()
_db_initialized = False


class _PostgresConnection:
    """Thin adapter around a psycopg connection matching sqlite3's ? placeholder API."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> Any:
        pg_sql = sql.replace("?", "%s")
        return self._conn.execute(pg_sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def _use_postgres() -> bool:
    return bool(DATABASE_URL)


def _open_raw_db() -> Any:
    if _use_postgres():
        if psycopg is None:
            raise RuntimeError("DATABASE_URL is set but psycopg is not installed. Run: pip install 'psycopg[binary]'")
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        return _PostgresConnection(conn)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db() -> Any:
    ensure_db_initialized()
    return _open_raw_db()


def now_iso() -> str:
    return datetime.utcnow().isoformat()


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def get_table_columns(conn: sqlite3.Connection, name: str) -> List[str]:
    rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
    return [row["name"] for row in rows]


def ensure_preferences_table(conn: sqlite3.Connection) -> None:
    legacy_pref = False
    if table_exists(conn, "preferences"):
        columns = get_table_columns(conn, "preferences")
        legacy_pref = "id" not in columns
    if legacy_pref:
        conn.execute("ALTER TABLE preferences RENAME TO preferences_legacy")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS preferences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            topic TEXT,
            region TEXT,
            lang TEXT,
            sources TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        """
    )

    if table_exists(conn, "preferences_legacy"):
        legacy_columns = get_table_columns(conn, "preferences_legacy")
        created_field = "updated_at" if "updated_at" in legacy_columns else None
        if created_field:
            conn.execute(
                """
                INSERT INTO preferences (user_id, topic, region, lang, sources, created_at)
                SELECT user_id, topic, region, lang, sources, updated_at
                FROM preferences_legacy
                """
            )
        conn.execute("DROP TABLE preferences_legacy")

    if table_exists(conn, "saved_preferences"):
        conn.execute("ALTER TABLE saved_preferences RENAME TO saved_preferences_legacy")

    if table_exists(conn, "saved_preferences_legacy"):
        conn.execute(
            """
            INSERT INTO preferences (user_id, topic, region, lang, sources, created_at)
            SELECT user_id, topic, region, lang, sources, created_at
            FROM saved_preferences_legacy
            """
        )
        conn.execute("DROP TABLE saved_preferences_legacy")


def _init_postgres_db(conn: _PostgresConnection) -> None:
    statements = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id BIGSERIAL PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            username TEXT,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS preferences (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            topic TEXT,
            region TEXT,
            lang TEXT,
            sources TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS notification_settings (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            digest_time TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            last_sent_date TEXT,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS notifications (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            read_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS password_resets (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS digests (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            digest_date TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
    ]
    for stmt in statements:
        conn.execute(stmt)
    conn.commit()


def init_db() -> None:
    conn = _open_raw_db()
    try:
        if _use_postgres():
            _init_postgres_db(conn)
            return
        schema = """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            username TEXT,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notification_settings (
            user_id INTEGER PRIMARY KEY,
            digest_time TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            last_sent_date TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            read_at TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS password_resets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS digests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            digest_date TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        """
        conn.executescript(schema)
        # Best-effort migration for older databases.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
        except sqlite3.OperationalError:
            pass
        ensure_preferences_table(conn)
        conn.commit()
    finally:
        conn.close()


def ensure_db_initialized() -> None:
    global _db_initialized
    if _db_initialized:
        return
    with _db_init_lock:
        if _db_initialized:
            return
        init_db()
        _db_initialized = True


serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"])


def generate_token(user_id: int) -> str:
    return serializer.dumps({"user_id": user_id})


def verify_token(token: str, max_age_seconds: int = 60 * 60 * 24 * 14) -> Optional[int]:
    try:
        data = serializer.loads(token, max_age=max_age_seconds)
        return int(data.get("user_id"))
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None


def require_auth() -> Optional[int]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.replace("Bearer ", "", 1).strip()
        return verify_token(token)
    return None

# ------------------------------
# Config: Ollama, Groq, Gemini, and OpenAI
# ------------------------------
IS_VERCEL = bool(os.getenv("VERCEL"))

# Ollama local URL and default model (local development only)
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/v1")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
# Longer timeout when Ollama is the fallback: the model may need a cold load into VRAM first
OLLAMA_FALLBACK_TIMEOUT = 90.0

# Groq config (OpenAI-compatible API, recommended primary)
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
GROQ_MODEL = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")

# Gemini config (OpenAI-compatible API, recommended cloud fallback)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_BASE_URL = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

# OpenAI config (optional)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL")  # optional (e.g., proxy)
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

# Behavior:
# - You may force primary provider via ENV: AI_PROVIDER=ollama|groq|gemini|openai|auto
# - In auto mode: local Ollama (when not on Vercel) -> Groq -> Gemini -> OpenAI
AI_PROVIDER = os.getenv("AI_PROVIDER", "auto").lower()


def is_ollama_available(timeout: float = 1.0) -> bool:
    """Check whether Ollama local server appears to be running."""
    if IS_VERCEL:
        return False
    try:
        resp = requests.get(f"{OLLAMA_URL}/models", timeout=timeout)
        if resp.status_code == 200:
            return True
        resp2 = requests.get(OLLAMA_URL, timeout=timeout)
        return resp2.status_code == 200
    except Exception:
        return False


def get_openai_client() -> Optional[OpenAI]:
    """Create a native OpenAI client if OPENAI_API_KEY is set."""
    if not OPENAI_API_KEY:
        return None
    try:
        if OPENAI_BASE_URL:
            return OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)
        return OpenAI(api_key=OPENAI_API_KEY)
    except Exception as e:
        print("Error initializing OpenAI client:", e)
        return None


def get_groq_client() -> Optional[OpenAI]:
    """Create a Groq client using OpenAI-compatible API."""
    if not GROQ_API_KEY:
        return None
    try:
        return OpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)
    except Exception as e:
        print("Error initializing Groq client:", e)
        return None


def get_gemini_client() -> Optional[OpenAI]:
    """Create a Gemini client using Google's OpenAI-compatible API."""
    if not GEMINI_API_KEY:
        return None
    try:
        return OpenAI(api_key=GEMINI_API_KEY, base_url=GEMINI_BASE_URL)
    except Exception as e:
        print("Error initializing Gemini client:", e)
        return None


def get_llm_provider() -> Dict[str, Any]:
    """
    Decide which provider to use first and return a descriptor dict:
    {
        "provider": "ollama" | "groq" | "gemini" | "openai" | "none",
        ...
    }
    """
    # 1) Explicit selection via env
    if AI_PROVIDER == "ollama":
        if is_ollama_available():
            return {"provider": "ollama", "model": OLLAMA_MODEL}
        return {"provider": "none", "reason": "OLLAMA_FORCED_but_unavailable"}

    if AI_PROVIDER == "groq":
        client = get_groq_client()
        if client:
            return {"provider": "groq", "client": client, "model": GROQ_MODEL}
        # Allow fallback to Gemini if Groq key is missing
        gemini_client = get_gemini_client()
        if gemini_client:
            return {"provider": "gemini", "client": gemini_client, "model": GEMINI_MODEL}
        return {"provider": "none", "reason": "GROQ_FORCED_but_no_api_key"}

    if AI_PROVIDER == "gemini":
        client = get_gemini_client()
        if client:
            return {"provider": "gemini", "client": client, "model": GEMINI_MODEL}
        return {"provider": "none", "reason": "GEMINI_FORCED_but_no_api_key"}

    if AI_PROVIDER == "openai":
        client = get_openai_client()
        if client:
            return {"provider": "openai", "client": client, "model": OPENAI_MODEL}
        return {"provider": "none", "reason": "OPENAI_FORCED_but_no_api_key"}

    # 2) Auto mode: prefer Ollama (local) -> Groq -> Gemini -> OpenAI
    if is_ollama_available():
        return {"provider": "ollama", "model": OLLAMA_MODEL}

    groq_client = get_groq_client()
    if groq_client:
        return {"provider": "groq", "client": groq_client, "model": GROQ_MODEL}

    gemini_client = get_gemini_client()
    if gemini_client:
        return {"provider": "gemini", "client": gemini_client, "model": GEMINI_MODEL}

    openai_client = get_openai_client()
    if openai_client:
        return {"provider": "openai", "client": openai_client, "model": OPENAI_MODEL}

    return {"provider": "none", "reason": "no_provider_available"}



# ------------------------------
# Unified LLM call helper
# ------------------------------
def _parse_ollama_response(resp_json: Dict) -> str:
    """
    Attempt to parse various Ollama response shapes.
    Common shapes:
    - {"choices":[{"message":{"content":"..."}}], ...}
    - {"message":{"content":"..."}}
    - {"choices":[{"content":"..."}]}
    """
    if not isinstance(resp_json, dict):
        return str(resp_json)
    # Try choices -> message -> content
    try:
        choices = resp_json.get("choices")
        if choices and isinstance(choices, list) and len(choices) > 0:
            first = choices[0]
            # nested message
            if isinstance(first, dict) and "message" in first and isinstance(first["message"], dict):
                return first["message"].get("content", "")
            # direct content
            if isinstance(first, dict) and "content" in first:
                return first.get("content", "")
        # fallback to top-level message.content
        if "message" in resp_json and isinstance(resp_json["message"], dict):
            return resp_json["message"].get("content", "")
    except Exception:
        pass
    # last resort: return json dump
    return json.dumps(resp_json)


def ask_ollama(model: str, messages: List[Dict], max_tokens: int, temperature: float, timeout: float) -> str:
    """Send a chat completion to local Ollama; raises on HTTP or connection errors."""
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    r = requests.post(f"{OLLAMA_URL}/chat/completions", json=payload, timeout=timeout)
    r.raise_for_status()
    return _parse_ollama_response(r.json())


def _call_openai_compat(
    client: OpenAI,
    model: str,
    messages: List[Dict],
    max_tokens: int,
    temperature: float,
    timeout: float,
) -> str:
    """Call an OpenAI-compatible chat completions endpoint and reject empty completions."""
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout,
    )
    content = resp.choices[0].message.content
    if not content:
        # Reasoning models can spend the whole token budget thinking and return no answer
        raise ValueError(
            f"empty completion (finish_reason={resp.choices[0].finish_reason}, max_tokens={max_tokens})"
        )
    return content


def _build_fallback_chain(primary: str) -> List[str]:
    """Return ordered fallback provider names after the primary provider."""
    order = ["groq", "gemini", "openai", "ollama"]
    return [name for name in order if name != primary]


def _is_llm_error(text: Optional[str]) -> bool:
    if not text:
        return True
    return bool(re.match(r"^\[[^\]]*Error\]", text))


def ask_llm(messages: List[Dict], max_tokens: int = 500, temperature: float = 0.7, timeout: float = 30.0) -> str:
    """
    messages: list of {"role":"system|user|assistant", "content": "..."}
    Returns: generated text (or error string starting with [<Provider> Error])
    """
    provider = get_llm_provider()

    if provider["provider"] == "none":
        return "[Error] No LLM provider available: " + provider.get("reason", "")

    primary_name = provider["provider"]
    errors: List[str] = []

    def try_provider(name: str, is_fallback: bool) -> Optional[str]:
        if name == "ollama":
            if not is_ollama_available():
                return None
            try:
                req_timeout = OLLAMA_FALLBACK_TIMEOUT if is_fallback else timeout
                return ask_ollama(OLLAMA_MODEL, messages, max_tokens, temperature, req_timeout)
            except Exception as e:
                label = "[Ollama Fallback Error]" if is_fallback else "[Ollama Error]"
                print("LLM provider failed:", {"provider": name, "model": OLLAMA_MODEL, "error": str(e)})
                errors.append(f"{label} {e}")
                return None

        client_map = {
            "groq": (get_groq_client, GROQ_MODEL, "Groq"),
            "gemini": (get_gemini_client, GEMINI_MODEL, "Gemini"),
            "openai": (get_openai_client, OPENAI_MODEL, "OpenAI"),
        }
        factory, model, title = client_map[name]
        client = provider.get("client") if not is_fallback else factory()
        if not client:
            return None
        try:
            return _call_openai_compat(client, model, messages, max_tokens, temperature, timeout)
        except Exception as e:
            label = f"[{title} Fallback Error]" if is_fallback else f"[{title} Error]"
            print("LLM provider failed:", {"provider": name, "model": model, "error": str(e)})
            errors.append(f"{label} {e}")
            return None

    result = try_provider(primary_name, is_fallback=False)
    if result is not None:
        return result

    for fallback_name in _build_fallback_chain(primary_name):
        result = try_provider(fallback_name, is_fallback=True)
        if result is not None:
            return result

    return " | ".join(errors) if errors else "[Error] All LLM providers failed"



# ------------------------------
# Region config and feed helpers
# ------------------------------
REGION_CONFIG: Dict[str, Dict[str, str]] = {
    # 亞洲
    "tw": {"hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant", "name": "Taiwan"},
    "hk": {"hl": "zh-HK", "gl": "HK", "ceid": "HK:zh-Hant", "name": "Hong Kong"},
    "cn": {"hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans", "name": "China"},
    "jp": {"hl": "ja", "gl": "JP", "ceid": "JP:ja", "name": "Japan"},
    "kr": {"hl": "ko", "gl": "KR", "ceid": "KR:ko", "name": "South Korea"},
    "sg": {"hl": "en-SG", "gl": "SG", "ceid": "SG:en", "name": "Singapore"},
    "in": {"hl": "en-IN", "gl": "IN", "ceid": "IN:en", "name": "India"},
    # 美洲
    "us": {"hl": "en-US", "gl": "US", "ceid": "US:en", "name": "United States"},
    "ca": {"hl": "en-CA", "gl": "CA", "ceid": "CA:en", "name": "Canada"},
    "mx": {"hl": "es-MX", "gl": "MX", "ceid": "MX:es", "name": "Mexico"},
    "br": {"hl": "pt-BR", "gl": "BR", "ceid": "BR:pt", "name": "Brazil"},
    # 歐洲
    "uk": {"hl": "en-GB", "gl": "GB", "ceid": "GB:en", "name": "United Kingdom"},
    "de": {"hl": "de", "gl": "DE", "ceid": "DE:de", "name": "Germany"},
    "fr": {"hl": "fr", "gl": "FR", "ceid": "FR:fr", "name": "France"},
    "it": {"hl": "it", "gl": "IT", "ceid": "IT:it", "name": "Italy"},
    "es": {"hl": "es", "gl": "ES", "ceid": "ES:es", "name": "Spain"},
    "nl": {"hl": "nl", "gl": "NL", "ceid": "NL:nl", "name": "Netherlands"},
    # 大洋洲
    "au": {"hl": "en-AU", "gl": "AU", "ceid": "AU:en", "name": "Australia"},
    "nz": {"hl": "en-NZ", "gl": "NZ", "ceid": "NZ:en", "name": "New Zealand"},
}
DEFAULT_REGION = REGION_CONFIG["us"]

# Extra spellings users type for a country, mapped to REGION_CONFIG keys.
# Keys and English names from REGION_CONFIG are matched automatically.
REGION_ALIASES: Dict[str, str] = {
    "usa": "us", "u.s.": "us", "u.s.a.": "us", "america": "us", "united states of america": "us", "美國": "us",
    "台灣": "tw", "臺灣": "tw", "taiwan roc": "tw", "roc": "tw",
    "香港": "hk", "中國": "cn", "中国": "cn", "日本": "jp", "korea": "kr", "韓國": "kr", "新加坡": "sg", "印度": "in",
    "加拿大": "ca", "墨西哥": "mx", "巴西": "br",
    "gb": "uk", "great britain": "uk", "britain": "uk", "england": "uk", "scotland": "uk", "wales": "uk", "英國": "uk",
    "德國": "de", "法國": "fr", "義大利": "it", "西班牙": "es", "荷蘭": "nl", "the netherlands": "nl", "holland": "nl",
    "澳洲": "au", "澳大利亞": "au", "紐西蘭": "nz",
}

# News source presets from the home page select, mapped to the site they restrict Google News to.
SOURCE_SITES: Dict[str, str] = {
    "bbc_world": "bbc.com",
    "cnn_world": "cnn.com",
    "cnn_international": "cnn.com",
    "nyt_world": "nytimes.com",
    "nyt_top": "nytimes.com",
    "guardian_world": "theguardian.com",
    "wapo_world": "washingtonpost.com",
    "wsj_world": "wsj.com",
    "latimes_world": "latimes.com",
    "cnbc_international": "cnbc.com",
    "cnbc_us": "cnbc.com",
    "yahoo_news": "news.yahoo.com",
    "yahoo_mostviewed": "news.yahoo.com",
    "huffpost_world": "huffpost.com",
    "fox_news": "foxnews.com",
    "toi_world": "timesofindia.indiatimes.com",
    "ndtv_world": "ndtv.com",
    "reddit_worldnews": "reddit.com/r/worldnews",
    "politico_playbook": "politico.com",
}
GOOGLE_NEWS_SOURCES = {"", "google_top"}


class UnknownRegionError(ValueError):
    """The location text does not name a supported country."""


class UnknownSourceError(ValueError):
    """The source id is not one of the home page presets."""


class LocationLookupError(RuntimeError):
    """The LLM could not be reached or returned an unreadable answer while resolving a location."""


class ResolvedLocation(NamedTuple):
    region_key: str
    # City or area to add to the news search, written in the region's news language; "" for a whole country
    place: str


@lru_cache(maxsize=512)
def resolve_location(location: str) -> ResolvedLocation:
    """Turn rough location text such as "台北", "bay area" or "Chicago, USA" into a supported region plus a place.

    A bare country name is matched from the static table; anything else is resolved by the LLM.
    """
    text = location.strip().lower()
    lookup: Dict[str, str] = {**REGION_ALIASES}
    for key, config in REGION_CONFIG.items():
        lookup[key] = key
        lookup[config["name"].lower()] = key
    if text in lookup:
        return ResolvedLocation(region_key=lookup[text], place="")

    supported = ", ".join(config["name"] for config in REGION_CONFIG.values())
    if not text:
        raise UnknownRegionError(f"Location is empty. Enter a city or country. Supported countries: {supported}")

    codes = "\n".join(f"{key}: {config['name']} (news language {config['hl']})" for key, config in REGION_CONFIG.items())
    prompt = f"""Identify where this location text refers to: "{location.strip()}"

Supported country codes:
{codes}

Reply with JSON only, no other text:
{{"country": "<one code from the list, or null if the place is not in any listed country>", "place": "<the city or area name written in that country's news language, or an empty string if the text names only a country>"}}"""
    out = ask_llm([{"role": "user", "content": prompt}], max_tokens=1000, temperature=0.0, timeout=30.0)
    match = re.search(r"\{.*\}", out or "", re.DOTALL)
    if not match:
        raise LocationLookupError(f"Could not resolve location {location!r}: LLM returned {out!r}")
    try:
        answer = json.loads(match.group(0))
    except json.JSONDecodeError as e:
        raise LocationLookupError(f"Could not resolve location {location!r}: invalid JSON {out!r}") from e
    country = str(answer.get("country") or "").strip().lower()
    if country not in REGION_CONFIG:
        raise UnknownRegionError(f"Location {location!r} is not in a supported country. Supported: {supported}")
    return ResolvedLocation(region_key=country, place=str(answer.get("place") or "").strip())


def resolve_source_site(source_id: str) -> Optional[str]:
    """Return the site to restrict Google News to, or None for plain Google News."""
    if source_id in GOOGLE_NEWS_SOURCES:
        return None
    if source_id not in SOURCE_SITES:
        raise UnknownSourceError(f"Unknown source {source_id!r}. Supported: {', '.join(sorted(SOURCE_SITES))}")
    return SOURCE_SITES[source_id]
MAX_NEWS_COUNT = 15


@app.route("/")
def serve_index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/auth/signup")
def signup():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not email or not password:
        return jsonify({"error": "email_and_password_required"}), 400
    if len(password) < 8:
        return jsonify({"error": "password_too_short"}), 400
    if not username:
        username = email.split("@")[0] if "@" in email else email

    created_at = now_iso()
    password_hash = generate_password_hash(password)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO users (email, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (email, username, password_hash, created_at),
        )
        conn.commit()
        user_row = conn.execute("SELECT id, email, username FROM users WHERE email = ?", (email,)).fetchone()
        user_id = user_row["id"]
    except DB_INTEGRITY_ERRORS:
        return jsonify({"error": "email_already_exists"}), 409
    finally:
        conn.close()

    token = generate_token(user_id)
    return jsonify({"token": token, "user": {"id": user_id, "email": email, "username": user_row["username"]}})


@app.post("/api/auth/login")
def login():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""
    if not email or not password:
        return jsonify({"error": "email_and_password_required"}), 400

    conn = get_db()
    try:
        row = conn.execute("SELECT id, email, username, password_hash FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "invalid_credentials"}), 401

    token = generate_token(row["id"])
    return jsonify({"token": token, "user": {"id": row["id"], "email": row["email"], "username": row["username"]}})


@app.post("/api/auth/request-reset")
def request_password_reset():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "email_required"}), 400

    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if row:
            user_id = row["id"]
            now = now_iso()
            expires_at = (datetime.utcnow() + timedelta(minutes=30)).isoformat()
            conn.execute(
                "UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                (now, user_id),
            )
            token = secrets.token_urlsafe(32)
            conn.execute(
                """
                INSERT INTO password_resets (user_id, token, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, token, now, expires_at),
            )
            conn.commit()
            return jsonify({"status": "ok", "token": token, "expires_at": expires_at})
    finally:
        conn.close()

    return jsonify({"status": "ok"})


@app.post("/api/auth/reset-password")
def reset_password():
    payload = request.get_json(silent=True) or {}
    token = (payload.get("token") or "").strip()
    new_password = payload.get("new_password") or ""
    if not token or not new_password:
        return jsonify({"error": "token_and_password_required"}), 400
    if len(new_password) < 8:
        return jsonify({"error": "password_too_short"}), 400

    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT id, user_id, expires_at
            FROM password_resets
            WHERE token = ? AND used_at IS NULL
            """,
            (token,),
        ).fetchone()
        if not row:
            return jsonify({"error": "invalid_or_expired"}), 400
        expires_at = row["expires_at"]
        try:
            if datetime.utcnow() > datetime.fromisoformat(expires_at):
                return jsonify({"error": "invalid_or_expired"}), 400
        except ValueError:
            return jsonify({"error": "invalid_or_expired"}), 400

        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_password), row["user_id"]),
        )
        conn.execute(
            "UPDATE password_resets SET used_at = ? WHERE id = ?",
            (now_iso(), row["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok"})


@app.get("/api/me")
def me():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        row = conn.execute("SELECT id, email, username, created_at FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"error": "user_not_found"}), 404
    return jsonify(
        {
            "user": {
                "id": row["id"],
                "email": row["email"],
                "username": row["username"],
                "created_at": row["created_at"],
            }
        }
    )


@app.post("/api/auth/change-password")
def change_password():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    current_password = payload.get("current_password") or ""
    new_password = payload.get("new_password") or ""
    if not current_password or not new_password:
        return jsonify({"error": "passwords_required"}), 400
    if len(new_password) < 8:
        return jsonify({"error": "password_too_short"}), 400

    conn = get_db()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row or not check_password_hash(row["password_hash"], current_password):
            return jsonify({"error": "invalid_current_password"}), 401
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_password), user_id),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok"})


@app.post("/api/auth/update-profile")
def update_profile():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    username = (payload.get("username") or "").strip()
    if not username:
        return jsonify({"error": "username_required"}), 400
    if len(username) < 2 or len(username) > 30:
        return jsonify({"error": "username_invalid_length"}), 400

    conn = get_db()
    try:
        conn.execute("UPDATE users SET username = ? WHERE id = ?", (username, user_id))
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok", "username": username})


@app.get("/api/notification-settings")
def get_notification_settings():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT digest_time, enabled, last_sent_date, updated_at FROM notification_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    tz_name = _get_digest_timezone()
    if not row:
        return jsonify({"settings": None, "timezone": tz_name})
    return jsonify(
        {
            "timezone": tz_name,
            "settings": {
                "digest_time": row["digest_time"],
                "enabled": bool(row["enabled"]),
                "last_sent_date": row["last_sent_date"],
                "updated_at": row["updated_at"],
            }
        }
    )


@app.put("/api/notification-settings")
def update_notification_settings():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    digest_time = (payload.get("digest_time") or "").strip()
    enabled = bool(payload.get("enabled"))
    if not digest_time:
        return jsonify({"error": "digest_time_required"}), 400

    updated_at = now_iso()
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO notification_settings (user_id, digest_time, enabled, last_sent_date, updated_at)
            VALUES (?, ?, ?, NULL, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                digest_time=excluded.digest_time,
                enabled=excluded.enabled,
                last_sent_date=NULL,
                updated_at=excluded.updated_at
            """,
            (user_id, digest_time, int(enabled), updated_at),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok", "updated_at": updated_at, "timezone": _get_digest_timezone()})


@app.post("/api/notifications/send-now")
def send_notification_now():
    """Generate and deliver a digest notification immediately for the authenticated user."""
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    try:
        created = create_digest_and_notification(user_id)
    except (UnknownRegionError, UnknownSourceError) as e:
        return jsonify({"error": str(e)}), 400
    except LocationLookupError as e:
        return jsonify({"error": str(e)}), 502

    if not created:
        return jsonify({"error": "no_news_found"}), 404
    return jsonify({"status": "ok"})


@app.get("/api/notifications")
def list_notifications():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT id, title, body, created_at, read_at
            FROM notifications
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 100
            """,
            (user_id,),
        ).fetchall()
    finally:
        conn.close()

    items = []
    for row in rows:
        items.append(
            {
                "id": row["id"],
                "title": row["title"],
                "body": row["body"],
                "created_at": row["created_at"],
                "read_at": row["read_at"],
            }
        )
    return jsonify({"items": items})


@app.post("/api/notifications/<int:notification_id>/read")
def mark_notification_read(notification_id: int):
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        cur = conn.execute(
            """
            UPDATE notifications
            SET read_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (now_iso(), notification_id, user_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return jsonify({"error": "not_found"}), 404
    finally:
        conn.close()

    return jsonify({"status": "ok"})


@app.delete("/api/notifications/<int:notification_id>")
def delete_notification(notification_id: int):
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        cur = conn.execute(
            "DELETE FROM notifications WHERE id = ? AND user_id = ?",
            (notification_id, user_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return jsonify({"error": "not_found"}), 404
    finally:
        conn.close()

    return jsonify({"status": "ok"})


@app.get("/api/preferences")
def get_preferences():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT topic, region, lang, sources, created_at
            FROM preferences
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"preferences": None})
    return jsonify(
        {
            "preferences": {
                "topic": row["topic"],
                "region": row["region"],
                "lang": row["lang"],
                "sources": json.loads(row["sources"]) if row["sources"] else None,
                "updated_at": row["created_at"],
            }
        }
    )


@app.put("/api/preferences")
def update_preferences():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    topic = (payload.get("topic") or "").strip() or None
    region = (payload.get("region") or "").strip().lower() or None
    lang = (payload.get("lang") or "").strip().lower() or None
    sources = payload.get("sources")
    sources_json = json.dumps(sources) if sources is not None else None
    created_at = now_iso()

    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO preferences (user_id, topic, region, lang, sources, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, topic, region, lang, sources_json, created_at),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok", "updated_at": created_at})


@app.get("/api/saved-preferences")
def list_saved_preferences():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT id, topic, region, lang, sources, created_at
            FROM preferences
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (user_id,),
        ).fetchall()
    finally:
        conn.close()

    items = []
    for row in rows:
        items.append(
            {
                "id": row["id"],
                "topic": row["topic"],
                "region": row["region"],
                "lang": row["lang"],
                "sources": json.loads(row["sources"]) if row["sources"] else None,
                "created_at": row["created_at"],
            }
        )
    return jsonify({"items": items})


@app.post("/api/saved-preferences")
def save_preferences():
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    topic = (payload.get("topic") or "").strip() or None
    region = (payload.get("region") or "").strip().lower() or None
    lang = (payload.get("lang") or "").strip().lower() or None
    sources = payload.get("sources")
    sources_json = json.dumps(sources) if sources is not None else None

    if not any([topic, region, lang, sources]):
        conn = get_db()
        try:
            row = conn.execute(
                """
                SELECT topic, region, lang, sources
                FROM preferences
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        finally:
            conn.close()
        if row:
            topic = topic or row["topic"]
            region = region or row["region"]
            lang = lang or row["lang"]
            sources_json = sources_json or row["sources"]

    if not any([topic, region, lang, sources_json]):
        return jsonify({"error": "no_preferences"}), 400

    created_at = now_iso()
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO preferences (user_id, topic, region, lang, sources, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, topic, region, lang, sources_json, created_at),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"status": "ok", "created_at": created_at})


@app.delete("/api/saved-preferences/<int:pref_id>")
def delete_saved_preference(pref_id: int):
    user_id = require_auth()
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    try:
        cur = conn.execute(
            "DELETE FROM preferences WHERE id = ? AND user_id = ?",
            (pref_id, user_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            return jsonify({"error": "not_found"}), 404
    finally:
        conn.close()

    return jsonify({"status": "ok"})


@app.get("/api/test-llm")
def test_llm():
    """
    Test the active LLM provider by running a tiny prompt.
    Response returns the provider decision and the LLM reply.
    """
    provider = get_llm_provider()
    test_prompt = [{"role": "user", "content": "Say: test"}]
    reply = ask_llm(test_prompt, max_tokens=10)
    return jsonify({"provider": provider.get("provider"), "model": provider.get("model"), "reply": reply})


@app.get("/api/regions")
def get_regions():
    regions = []
    for key, config in REGION_CONFIG.items():
        regions.append({"code": key, "name": config.get("name", key.upper())})
    return jsonify({"regions": regions})


@app.get("/api/news")
def get_news():
    topic = request.args.get("topic", "").strip() or "trending"
    location = request.args.get("region", "").strip()
    source_id = request.args.get("presetId", "").strip()
    custom_url = request.args.get("customUrl", "").strip()
    lang = request.args.get("lang", "en").lower()

    try:
        resolved = resolve_location(location)
        site = resolve_source_site(source_id)
    except UnknownRegionError as e:
        return jsonify({"error": str(e), "code": "unsupported_location", "region": location}), 400
    except UnknownSourceError as e:
        return jsonify({"error": str(e), "presetId": source_id}), 400
    except LocationLookupError as e:
        return jsonify({"error": str(e), "region": location}), 502

    feed_url = custom_url or build_google_news_feed(topic, resolved.place, REGION_CONFIG[resolved.region_key], site)
    entries = fetch_feed_entries(feed_url)

    if not entries:
        return jsonify({"items": [], "takeaway": None, "source": feed_url})

    news_items = [serialize_entry(e) for e in entries[:MAX_NEWS_COUNT]]

    takeaways = generate_bilingual_takeaways(news_items)
    takeaway = takeaways["zh"] if lang.startswith("zh") else takeaways["en"]

    return jsonify({"items": news_items, "source": feed_url, "takeaway": takeaway, "takeaways": takeaways})


def generate_bilingual_takeaways(news_items: List[Dict]) -> Dict[str, Optional[Dict[str, str]]]:
    """Generate the English and Traditional Chinese takeaways in parallel for the side-by-side digest."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {lang: pool.submit(generate_takeaway, news_items, lang) for lang in ("en", "zh")}
    results: Dict[str, Optional[Dict[str, str]]] = {}
    for lang, future in futures.items():
        try:
            results[lang] = future.result()
        except Exception as e:
            print("LLM generate_takeaway error:", lang, e)
            results[lang] = None
    return results


def build_google_news_feed(topic: str, place: str, region: Dict[str, str], site: Optional[str]) -> str:
    query = " ".join(part for part in (topic, place, f"site:{site}" if site else "") if part)
    return (
        "https://news.google.com/rss/search?q="
        f"{quote_plus(query)}+when:1d&hl={region['hl']}&gl={region['gl']}&ceid={region['ceid']}"
    )


def fetch_feed_entries(feed_url: str) -> List[feedparser.FeedParserDict]:
    parsed = feedparser.parse(feed_url)
    entries = parsed.entries or []
    if parsed.bozo and not entries:
        return []
    # sort by published time (most recent first)
    entries.sort(key=lambda x: (x.get("published_parsed") or (1970, 1, 1, 0, 0, 0, 0, 0, 0)), reverse=True)
    return entries


def serialize_entry(entry: feedparser.FeedParserDict) -> Dict[str, Optional[str]]:
    published = normalize_published(entry)
    return {"title": entry.get("title", "(無標題)"), "link": entry.get("link"), "published": published}


def sanitize_html(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator=" ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_published(entry: feedparser.FeedParserDict) -> Optional[str]:
    if "published_parsed" in entry and entry.published_parsed:
        dt = datetime(*entry.published_parsed[:6])
        return dt.strftime("%Y-%m-%d %H:%M")
    return entry.get("published")


def generate_takeaway(news_items: List[Dict], lang: str = "zh") -> Optional[Dict[str, str]]:
    """Generate a short summary/takeaway using the configured LLM provider."""
    titles = [item["title"] for item in news_items[:10]]
    news_text = "\n".join([f"{i+1}. {t}" for i, t in enumerate(titles)])

    if lang.startswith("zh"):
        system_prompt = "你是一位專業的新聞分析師，擅長從多則新聞中提取關鍵洞察。"
        user_prompt = f"""以下是今天最新的新聞標題：

{news_text}

請根據這些新聞標題，為我總結：
1. 今天需要注意的事情（2-3個重點，每點簡潔明瞭）
2. 一個關鍵的 take away（一句話總結最重要的洞察）

請用繁體中文回答，格式如下：
【今天需要注意的事情】
1. ...
2. ...
3. ...

【Take Away】
..."""
    else:
        system_prompt = "You are a professional news analyst skilled at extracting key insights from multiple news articles."
        user_prompt = f"""Here are today's latest news headlines:

{news_text}

Please summarize based on these headlines:
1. Things to watch today (2-3 key points, concise and clear)
2. A key takeaway (one sentence summarizing the most important insight)

Please respond in English in the following format:
【Things to Watch Today】
1. ...
2. ...
3. ...

【Take Away】
..."""

    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]

    # Budget covers the reasoning tokens of models like gpt-oss on top of the ~300-token answer
    out = ask_llm(messages, max_tokens=2000, temperature=0.7)
    if not _is_llm_error(out):
        # The UI renders plain text, so drop Markdown bold markers the model sometimes adds
        out = out.replace("**", "")
        # Try to parse sections
        if lang.startswith("zh"):
            things_to_watch = extract_section(out, "今天需要注意的事情")
            takeaway = extract_section(out, "Take Away")
        else:
            things_to_watch = extract_section(out, "Things to Watch Today")
            takeaway = extract_section(out, "Take Away")
        return {"things_to_watch": things_to_watch or out, "takeaway": takeaway or out}
    return {"things_to_watch": out, "takeaway": out}


def build_user_digest_payload(user_id: int) -> Optional[Dict]:
    conn = get_db()
    try:
        pref = conn.execute(
            """
            SELECT topic, region, lang, sources
            FROM preferences
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
    finally:
        conn.close()

    topic = "trending"
    location = "us"
    lang = "en"
    sources = None
    if pref:
        topic = pref["topic"] or topic
        location = pref["region"] or location
        lang = pref["lang"] or lang
        sources = json.loads(pref["sources"]) if pref["sources"] else None

    resolved = resolve_location(location)
    site = resolve_source_site(sources[0]) if sources else None
    feed_url = build_google_news_feed(topic, resolved.place, REGION_CONFIG[resolved.region_key], site)
    entries = fetch_feed_entries(feed_url)
    if not entries:
        return None

    news_items = [serialize_entry(e) for e in entries[:MAX_NEWS_COUNT]]
    takeaway = generate_takeaway(news_items, lang)
    return {"items": news_items, "takeaway": takeaway, "lang": lang}


def create_digest_and_notification(user_id: int) -> bool:
    payload = build_user_digest_payload(user_id)
    if not payload:
        return False

    digest_date = _now_in_digest_timezone().strftime("%Y-%m-%d")
    summary_json = json.dumps(payload)
    created_at = now_iso()
    title = "Daily Digest"
    body = payload.get("takeaway", {}).get("takeaway") or "Your daily digest is ready."

    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO digests (user_id, digest_date, summary_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, digest_date, summary_json, created_at),
        )
        conn.execute(
            """
            INSERT INTO notifications (user_id, title, body, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, title, body, created_at),
        )
        conn.execute(
            "UPDATE notification_settings SET last_sent_date = ? WHERE user_id = ?",
            (digest_date, user_id),
        )
        conn.commit()
    finally:
        conn.close()

    return True


def _get_digest_timezone() -> str:
    return os.getenv("DIGEST_TIMEZONE", "America/Chicago")


def _now_in_digest_timezone() -> datetime:
    tz_name = _get_digest_timezone()
    try:
        return datetime.now(ZoneInfo(tz_name))
    except ZoneInfoNotFoundError:
        return datetime.utcnow()


def run_due_notifications() -> Dict[str, int]:
    """Generate daily digests and notifications for all enabled users whose digest_time has arrived today."""
    now_local = _now_in_digest_timezone()
    current_time = now_local.strftime("%H:%M")
    today = now_local.strftime("%Y-%m-%d")

    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT user_id, digest_time, enabled, last_sent_date
            FROM notification_settings
            WHERE enabled = 1
            """
        ).fetchall()
    finally:
        conn.close()

    sent = 0
    skipped = 0
    errors = 0
    for row in rows:
        if row["last_sent_date"] == today:
            skipped += 1
            continue
        if current_time < row["digest_time"]:
            skipped += 1
            continue
        try:
            if create_digest_and_notification(row["user_id"]):
                sent += 1
            else:
                skipped += 1
        except (UnknownRegionError, UnknownSourceError) as e:
            skipped += 1
            print("run_due_notifications skipped user:", {"user_id": row["user_id"], "error": str(e)})
        except Exception as e:
            errors += 1
            print("run_due_notifications error:", {"user_id": row["user_id"], "error": str(e)})

    return {"sent": sent, "skipped": skipped, "errors": errors}


@app.post("/api/cron/daily-digest")
def cron_daily_digest():
    """Endpoint invoked by Vercel Schedules to dispatch due daily digests."""
    cron_secret = os.getenv("CRON_SECRET", "")
    auth_header = request.headers.get("Authorization", "")
    expected = f"Bearer {cron_secret}"
    if not cron_secret or not secrets.compare_digest(auth_header, expected):
        return jsonify({"error": "unauthorized"}), 401

    stats = run_due_notifications()
    return jsonify({"status": "ok", **stats})


def notification_loop():
    while True:
        try:
            run_due_notifications()
        except Exception as e:
            print("notification_loop error:", e)
        time.sleep(60)


def start_notification_scheduler():
    t = threading.Thread(target=notification_loop, daemon=True)
    t.start()


def extract_section(text: str, section_name: str) -> Optional[str]:
    patterns = [
        rf"【{section_name}】\s*(.*?)(?=【|$)",
        rf"\[{section_name}\]\s*(.*?)(?=\[|$)",
        rf"{section_name}:\s*(.*?)(?=\n\n|$)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL | re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


if __name__ == "__main__":
    init_db()
    import socket

    host = os.getenv("FLASK_HOST", "0.0.0.0")
    default_port = int(os.getenv("FLASK_PORT", "5001"))
    debug = os.getenv("FLASK_DEBUG", "True").lower() == "true"
    should_start_scheduler = (not debug) or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    if should_start_scheduler:
        start_notification_scheduler()

    def find_free_port(start_port):
        port = start_port
        max_attempts = 10
        for _ in range(max_attempts):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("", port))
                sock.close()
                return port
            except OSError:
                port += 1
        return start_port

    port = int(os.environ.get("PORT", 5000))
    print("Current PORT:", os.getenv("PORT"))
    app.run(host=host, port=port, debug=debug)

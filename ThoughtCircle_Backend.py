"""
THOUGHT CIRCLE - complete backend in one Python file.
Think. Share. Inspire.

Run:  python backend/server.py
Docs: http://127.0.0.1:4000/docs

Storage: local SQLite by default (no external account needed).
Set THOUGHT_CIRCLE_DB to use another database file.
Set TC_ENV=production and TC_ADMIN_PASSWORD before a real deployment.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

BASE_DIR = Path(__file__).resolve().parent
if (BASE_DIR / "backend").is_dir():
    BASE_DIR = BASE_DIR / "backend"


def _load_env() -> None:
    path = BASE_DIR / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value and "<" not in value:
            os.environ.setdefault(key.strip(), value)


_load_env()

"""Supabase REST compatibility layer.

Implements the small SQL surface used by server.py on top of PostgREST, so the
backend works with only SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY (no DATABASE_URL).
Only the service-role key is used; it never reaches the browser or APK.
"""

import json
import os
import re
import contextvars
from typing import Any

import httpx


class Result:
    def __init__(self, rows: list[dict[str, Any]] | None = None, lastrowid: Any = None) -> None:
        self._rows = list(rows or [])
        self.lastrowid = lastrowid

    def fetchone(self) -> Any:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list[Any]:
        rows = self._rows
        self._rows = []
        return rows


_BOOL_COLS = {"read", "is_banned"}
CURRENT_VIEWER = None


def set_viewer(user_id):
    global CURRENT_VIEWER
    CURRENT_VIEWER = user_id


def _clean(value: Any, column: str = "") -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if column in _BOOL_COLS and str(value) in ("0", "1"):
        return "false" if str(value) == "0" else "true"
    if value is None:
        return "null"
    text = str(value)
    if text.startswith("%") and text.endswith("%"):
        return "*" + text.strip("%") + "*"
    return text


_SHARED_CLIENTS: dict[str, "httpx.Client"] = {}


def _get_shared_client(url: str, key: str) -> "httpx.Client":
    cache_key = url.rstrip("/") + "|" + key
    client = _SHARED_CLIENTS.get(cache_key)
    if client is None:
        client = httpx.Client(
            base_url=url.rstrip("/") + "/rest/v1",
            headers={
                "apikey": key,
                "Authorization": "Bearer " + key,
                "Accept": "application/json",
            },
            timeout=20,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        _SHARED_CLIENTS[cache_key] = client
    return client


class SupabaseCompat:
    def __init__(self, url: str, key: str) -> None:
        self.client = _get_shared_client(url, key)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        # Shared, pooled client is reused across requests; do not close it here.
        pass

    def executescript(self, _sql: str) -> None:
        # Schema is created by running database/schema.sql in Supabase SQL Editor.
        pass

    def _get(self, table: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        response = self.client.get(f"/{table}", params=params)
        response.raise_for_status()
        return response.json() if response.text.strip() else []

    def _write(self, method: str, table: str, payload: dict[str, Any], filters: dict[str, Any], prefer: str = "") -> list[dict[str, Any]]:
        headers = {"Prefer": prefer} if prefer else None
        kwargs: dict[str, Any] = {"params": filters, "headers": headers}
        if method == "POST":
            kwargs["json"] = payload
        elif method == "PATCH":
            kwargs["json"] = payload
        response = self.client.request(method, f"/{table}", **kwargs)
        response.raise_for_status()
        if not response.text.strip():
            return []
        return response.json()

    def execute(self, sql: str, params: Any = ()) -> Result:
        query = " ".join(sql.split())
        values = list(params or ())
        upper = query.upper()

        if upper.startswith("SELECT"):
            return self._select(query, values)
        if upper.startswith("INSERT"):
            return self._insert(query, values)
        if upper.startswith("UPDATE"):
            return self._update(query, values)
        if upper.startswith("DELETE"):
            return self._delete(query, values)
        raise RuntimeError(f"Unsupported SQL for Supabase REST: {query[:120]}")

    # ---------- SELECT ----------
    def _select(self, query: str, values: list[Any]) -> Result:
        q = query
        # Specific join shapes used by the app.
        if "FROM sessions s JOIN users u" in q:
            token, expires = values[0], values[1]
            sessions = self._get("sessions", {"token_hash": f"eq.{_clean(token)}", "expires_at": f"gt.{_clean(expires)}", "select": "user_id"})
            if not sessions:
                return Result([])
            return Result(self._get("users", {"id": f"eq.{sessions[0]['user_id']}", "is_banned": "eq.false", "select": "*"}))
        if "FROM posts p JOIN saves s" in q:
            saved = self._get("saves", {"user_id": f"eq.{_clean(values[0])}", "select": "post_id"})
            ids = [r["post_id"] for r in saved]
            if not ids:
                return Result([])
            return Result(self._get("posts", {"id": f"in.({','.join(map(str, ids))})", "select": "*", "order": "created_at.desc"}))
        if "FROM connections c JOIN users u" in q:
            me = values[2]
            rows = self._get("connections", {"or": f"(requester_id.eq.{_clean(me)},receiver_id.eq.{_clean(me)})", "select": "*", "order": "created_at.desc"})
            others = []
            for row in rows:
                other = row["receiver_id"] if row["requester_id"] == int(me) else row["requester_id"]
                row["other_id"] = other
                others.append(other)
            users = self._get("users", {"id": f"in.({','.join(map(str, others))})", "select": "id,username,display_name,avatar_id"}) if others else []
            by_id = {u["id"]: u for u in users}
            for row in rows:
                for key, value in by_id.get(row["other_id"], {}).items():
                    row.setdefault(key, value)
            return Result(rows)
        if "FROM blocks b JOIN users u" in q or "FROM mutes m JOIN users u" in q:
            table = "blocks" if "blocks" in q else "mutes"
            field = "blocker_id" if table == "blocks" else "muter_id"
            rows = self._get(table, {field: f"eq.{_clean(values[0])}", "select": "*", "order": "created_at.desc"})
            ids = [r["blocked_id" if table == "blocks" else "muted_id"] for r in rows]
            users = self._get("users", {"id": f"in.({','.join(map(str, ids))})", "select": "id,username,display_name,avatar_id"}) if ids else []
            by_id = {u["id"]: u for u in users}
            return Result([{**r, **by_id.get(r["blocked_id" if table == "blocks" else "muted_id"], {})} for r in rows])
        if "FROM badges b JOIN user_badges ub" in q:
            rows = self._get("user_badges", {"user_id": f"eq.{_clean(values[0])}", "select": "*", "order": "awarded_at.desc"})
            ids = [r["badge_id"] for r in rows]
            badges = self._get("badges", {"id": f"in.({','.join(ids)})", "select": "*"}) if ids else []
            by_id = {b["id"]: b for b in badges}
            merged = []
            for r in rows:
                badge = by_id.get(r["badge_id"], {})
                merged.append({"id": badge.get("id"), "name": badge.get("name"), "description": badge.get("description"), "awarded_at": r.get("awarded_at")})
            return Result(merged)

        match = re.match(r"SELECT\s+(.+?)\s+FROM\s+([\w]+)(?:\s+\w+)?(?:\s+WHERE\s+(.+?))?(?:\s+ORDER BY\s+(.+?))?(?:\s+LIMIT\s+(\?|\d+))?(?:\s+OFFSET\s+(\?|\d+))?$", q, re.I)
        if not match:
            raise RuntimeError(f"Unsupported SELECT: {q[:150]}")
        cols, table, where, order, limit, offset = match.groups()

        select = "*"
        count_distinct = None
        if "COUNT(DISTINCT" in cols.upper():
            count_distinct = re.search(r"COUNT\(DISTINCT\s+(\w+)\)", cols, re.I).group(1)
            select = count_distinct
        elif "COUNT(" in cols.upper():
            select = "*"
        elif cols.strip().upper() == "1":
            select = "*"
        elif cols.strip() != "*":
            select = ",".join(re.sub(r"^\w+\.", "", c.strip()) for c in cols.split(","))

        params: dict[str, Any] = {"select": select}
        vi = 0

        def take(token: str) -> str:
            nonlocal vi
            if token == "?":
                value = values[vi]
                vi += 1
                return _clean(value)
            return token.strip("'\"")

        if where:
            if re.search(r"\bOR\b", where, re.I):
                filtered = self._filter_or(table, where, values, params, select)
                rows = filtered
            else:
                for column, op, token in self._conditions(where):
                    params[self._column(column)] = self._op(op, take(token), column)
                rows = self._get(table, params)
        else:
            rows = self._get(table, params)

        if "COUNT(" in cols.upper():
            if count_distinct:
                value = len({r[count_distinct] for r in rows})
                return Result([{"count": value, 0: value}])
            value = len(rows)
            return Result([{"count": value, 0: value}])
        if cols.strip().upper() == "1":
            return Result([{"id": r.get("id")} for r in rows[:1]])

        if table == "posts" and select == "*" and rows:
            rows = self._enrich_posts(rows)
        if table == "users" and select == "*" and rows and CURRENT_VIEWER:
            viewer = CURRENT_VIEWER
            ids = [r["id"] for r in rows]
            in_ids = f"in.({','.join(map(str, ids))})"
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_following = pool.submit(self._get, "follows", {"follower_id": f"eq.{viewer}", "followed_id": in_ids, "select": "followed_id"})
                f_blocked = pool.submit(self._get, "blocks", {"blocker_id": f"eq.{viewer}", "blocked_id": in_ids, "select": "blocked_id"})
                f_muted = pool.submit(self._get, "mutes", {"muter_id": f"eq.{viewer}", "muted_id": in_ids, "select": "muted_id"})
                following = {f["followed_id"] for f in (f_following.result() or [])}
                blocked = {b["blocked_id"] for b in (f_blocked.result() or [])}
                muted = {m["muted_id"] for m in (f_muted.result() or [])}
            for row in rows:
                row.update({"following": row["id"] in following, "blocked": row["id"] in blocked, "muted": row["id"] in muted})

        if where and re.search(r"\bOR\b", where, re.I):
            rows = self._finish(rows, order, limit, offset, values, vi)
        else:
            rows = self._finish(rows, order, limit, offset, values, vi)
        return Result(rows)

    @staticmethod
    def _column(column: str) -> str:
        return re.sub(r"^\w+\.", "", column).strip()

    @staticmethod
    def _conditions(where: str) -> list[tuple[str, str, str]]:
        pattern = re.compile(r"([\w.]+)\s*(<=|>=|<>|=|>|<|LIKE|IN)\s*(\?|'[^']*'|\([^)]*\)|\d+)", re.I)
        return [(m.group(1), m.group(2).upper(), m.group(3)) for m in pattern.finditer(where)]

    @staticmethod
    def _op(op: str, value: str, column: str) -> str:
        if op == "=":
            return f"eq.{_clean(value, column)}"
        if op == ">":
            return f"gt.{_clean(value, column)}"
        if op == "<":
            return f"lt.{_clean(value, column)}"
        if op in ("<>", "!="):
            return f"neq.{_clean(value, column)}"
        if op == "LIKE":
            return f"like.{_clean(value)}"
        if op == "IN":
            return f"in.({value.strip('()')})"
        raise RuntimeError(f"Unsupported operator {op}")

    def _enrich_posts(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        post_ids = [r["id"] for r in rows]
        author_ids = sorted({r["author_id"] for r in rows})
        viewer = CURRENT_VIEWER
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_users = pool.submit(self._get, "users", {"id": f"in.({','.join(map(str, author_ids))})", "select": "id,username,display_name,avatar_id,avatar_settings"}) if author_ids else None
            f_reactions = pool.submit(self._get, "reactions", {"post_id": f"in.({','.join(map(str, post_ids))})", "select": "post_id"}) if post_ids else None
            f_comments = pool.submit(self._get, "comments", {"post_id": f"in.({','.join(map(str, post_ids))})", "status": "eq.published", "select": "post_id"}) if post_ids else None
            users = f_users.result() if f_users is not None else []
            reactions = f_reactions.result() if f_reactions is not None else []
            comments = f_comments.result() if f_comments is not None else []
        by_author = {u["id"]: u for u in users}
        reaction_counts = {pid: 0 for pid in post_ids}
        comment_counts = {pid: 0 for pid in post_ids}
        for r in reactions:
            reaction_counts[r["post_id"]] = reaction_counts.get(r["post_id"], 0) + 1
        for c in comments:
            comment_counts[c["post_id"]] = comment_counts.get(c["post_id"], 0) + 1
        saved_ids = set()
        blocked_ids = set()
        muted_ids = set()
        if viewer and post_ids:
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_saved = pool.submit(self._get, "saves", {"user_id": f"eq.{viewer}", "post_id": f"in.({','.join(map(str, post_ids))})", "select": "post_id"})
                f_blocked = pool.submit(self._get, "blocks", {"blocker_id": f"eq.{viewer}", "blocked_id": f"in.({','.join(map(str, author_ids))})", "select": "blocked_id"}) if author_ids else None
                f_muted = pool.submit(self._get, "mutes", {"muter_id": f"eq.{viewer}", "muted_id": f"in.({','.join(map(str, author_ids))})", "select": "muted_id"}) if author_ids else None
                saved_ids = {s["post_id"] for s in (f_saved.result() or [])}
                blocked_ids = {b["blocked_id"] for b in (f_blocked.result() or [])} if f_blocked is not None else set()
                muted_ids = {m["muted_id"] for m in (f_muted.result() or [])} if f_muted is not None else set()
        for row in rows:
            author = by_author.get(row["author_id"], {})
            row.update({
                "username": author.get("username", "unknown"),
                "display_name": author.get("display_name", "Unknown"),
                "avatar_id": author.get("avatar_id", "avatar_01"),
                "avatar_settings": author.get("avatar_settings", "{}"),
                "appreciations": reaction_counts.get(row["id"], 0),
                "comments": comment_counts.get(row["id"], 0),
                "saved": row["id"] in saved_ids,
                "blocked": row["author_id"] in blocked_ids,
                "muted": row["author_id"] in muted_ids,
            })
        return rows

    def _filter_or(self, table: str, where: str, values: list[Any], params: dict[str, Any], select: str) -> list[dict[str, Any]]:
        # OR clauses in this app are either day=? OR day='' or connection pairs.
        if "requester_id" in where and "receiver_id" in where:
            base = dict(params)
            allowed = self._conditions(where)
            statuses = next((t for c, o, t in allowed if c.lower().endswith("status")), None)
            if statuses and statuses.startswith("("):
                base["status"] = f"in.{statuses}"
            else:
                base["status"] = "in.(pending,accepted)"
            return self._get(table, base)
        if "day" in where:
            base = dict(params)
            if "status" in where:
                base["status"] = "eq.active"
            rows = self._get(table, base)
            target = None
            for column, op, token in self._conditions(where):
                if self._column(column) == "day" and token == "?":
                    target = values[0]
            day = str(target) if target is not None else ""
            return [r for r in rows if r.get("day") in (day, "")]
        raise RuntimeError(f"Unsupported OR clause: {where}")

    @staticmethod
    def _finish(rows: list[dict[str, Any]], order: str | None, limit: str | None, offset: str | None, values: list[Any], vi: int) -> list[dict[str, Any]]:
        # Ordering/filters are applied in PostgREST for normal queries. Keep a
        # deterministic fallback for OR-filtered results.
        if order:
            parts = order.strip().split()
            column = SupabaseCompat._column(parts[0])
            reverse = len(parts) > 1 and parts[1].lower() == "desc"
            if any(column not in r for r in rows):
                return rows
            rows = sorted(rows, key=lambda r: str(r.get(column) or ""), reverse=reverse)
        if limit:
            n = int(values[vi]) if limit == "?" else int(limit)
            if limit == "?":
                vi += 1
            rows = rows[:n]
        if offset:
            n = int(values[vi]) if offset == "?" else int(offset)
            rows = rows[n:]
        return rows

    # ---------- writes ----------
    def _insert(self, query: str, values: list[Any]) -> Result:
        match = re.match(r"INSERT INTO\s+(\w+)\s*\(([^)]*)\)\s*VALUES\s*\((.*?)\)(?:\s+ON CONFLICT\s*\(([^)]*)\))?", query, re.I)
        if not match:
            raise RuntimeError(f"Unsupported INSERT: {query[:150]}")
        table, columns, raw_values, conflict = match.groups()
        cols = [c.strip() for c in columns.split(",")]
        vals = [v.strip() for v in raw_values.split(",")]
        payload: dict[str, Any] = {}
        vi = 0
        for col, token in zip(cols, vals):
            if token == "?":
                payload[col] = values[vi]
                vi += 1
            else:
                payload[col] = token.strip("'\"")
        prefer = "return=representation"
        if "DO NOTHING" in query.upper():
            prefer += ",resolution=ignore-duplicates"
        elif "DO UPDATE" in query.upper() and conflict:
            prefer += ",resolution=merge-duplicates"
        filters = {"on_conflict": ",".join(c.strip() for c in conflict.split(","))} if conflict and "DO UPDATE" in query.upper() else {}
        inserted = self._write("POST", table, payload, filters, prefer)
        lastrowid = inserted[0].get("id") if inserted else None
        return Result([], lastrowid)

    def _update(self, query: str, values: list[Any]) -> Result:
        match = re.match(r"UPDATE\s+(\w+)\s+SET\s+(.+?)(?:\s+WHERE\s+(.+?))?$", query, re.I)
        if not match:
            raise RuntimeError(f"Unsupported UPDATE: {query[:150]}")
        table, raw_set, where = match.groups()
        payload: dict[str, Any] = {}
        vi = 0
        for assignment in raw_set.split(","):
            column, token = assignment.split("=", 1)
            column = column.strip()
            token = token.strip()
            if token == "?":
                payload[column] = values[vi]
                vi += 1
            else:
                payload[column] = token.strip("'\"")
        filters: dict[str, Any] = {}
        if where:
            for column, op, token in self._conditions(where):
                if token == "?":
                    value = values[vi]
                    vi += 1
                else:
                    value = token.strip("'\"")
                filters[self._column(column)] = self._op(op, _clean(value, column).replace("eq.", ""), column)
        self._write("PATCH", table, payload, filters)
        return Result([])

    def _delete(self, query: str, values: list[Any]) -> Result:
        match = re.match(r"DELETE FROM\s+(\w+)(?:\s+WHERE\s+(.+?))?$", query, re.I)
        if not match:
            raise RuntimeError(f"Unsupported DELETE: {query[:150]}")
        table, where = match.groups()
        filters: dict[str, Any] = {}
        vi = 0
        if where:
            for column, op, token in self._conditions(where):
                if token == "?":
                    value = values[vi]
                    vi += 1
                else:
                    value = token.strip("'\"")
                filters[self._column(column)] = self._op(op, _clean(value, column).replace("eq.", ""), column)
        self._write("DELETE", table, {}, filters)
        return Result([])


DB_PATH = Path(os.getenv("THOUGHT_CIRCLE_DB", str(BASE_DIR / "thought_circle.db")))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
TC_SQLITE_TEST = os.getenv("TC_SQLITE_TEST", "0") == "1"
USE_PG = bool(DATABASE_URL) and not TC_SQLITE_TEST
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = (os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
                or os.getenv("SUPABASE_ANON_KEY", "").strip())
USE_REST = bool(SUPABASE_URL and SUPABASE_KEY and not DATABASE_URL and not TC_SQLITE_TEST)
SCHEMA_PATH = BASE_DIR.parent / "database" / "schema.sql"
if not SCHEMA_PATH.exists():
    SCHEMA_PATH = BASE_DIR / "database" / "schema.sql"
SCHEMA_SQL = SCHEMA_PATH.read_text(encoding="utf-8") if SCHEMA_PATH.exists() else ""
ENV = os.getenv("TC_ENV", "development").lower()
if USE_PG and psycopg is None:
    raise RuntimeError("DATABASE_URL is set but psycopg is not installed. Run: pip install 'psycopg[binary]'")
if USE_PG and not SCHEMA_SQL:
    raise RuntimeError(f"Supabase schema not found at {SCHEMA_PATH}")
PBKDF2_ROUNDS = 120_000
SESSION_DAYS = 30
CATEGORIES = {
    "Positive Thought", "Life Lesson", "Daily Gratitude",
    "Small Win", "Kindness Story", "Inspiration",
}
BAD_WORDS = (
    "idiot", "stupid", "hate you", "kill yourself", "bitch",
    "doxx", " threatens ", "rape", "slur",
)
AVATARS = [
    ("avatar_01", "Sunny", "🌞", "#F6C177"),
    ("avatar_02", "Bloom", "🌸", "#E8A0BF"),
    ("avatar_03", "Sprout", "🌱", "#8CC08E"),
    ("avatar_04", "Ocean", "🐬", "#7FB3D5"),
    ("avatar_05", "Owl", "🦉", "#B8A1D9"),
    ("avatar_06", "Fox", "🦊", "#E9A36B"),
    ("avatar_07", "Cat", "🐱", "#D9B08C"),
    ("avatar_08", "Panda", "🐼", "#BFC9CA"),
    ("avatar_09", "Star", "⭐", "#F4D35E"),
    ("avatar_10", "Moon", "🌙", "#A9B7E8"),
    ("avatar_11", "Tree", "🌳", "#79A87A"),
    ("avatar_12", "Bird", "🐦", "#8EC5E8"),
    ("avatar_13", "Butterfly", "🦋", "#C8A2E0"),
    ("avatar_14", "Coffee", "☕", "#C89B7B"),
    ("avatar_15", "Book", "📚", "#9BB8D3"),
    ("avatar_16", "Compass", "🧭", "#E29179"),
    ("avatar_17", "Mountain", "🏔️", "#A8B8C8"),
    ("avatar_18", "Rainbow", "🌈", "#E7B8CF"),
    ("avatar_19", "Lantern", "🏮", "#E09A7A"),
    ("avatar_20", "Spark", "✨", "#EAC86A"),
]
BADGE_SEED = [
    ("first_light", "First Light", "Share your first approved thought."),
    ("kindness_champion", "Kindness Champion", "Complete 10 kindness challenges."),
    ("thought_creator", "Thought Creator", "Share 25 approved thoughts."),
    ("inspiration", "Inspiration", "Receive 50 appreciations."),
    ("consistency_star", "Consistency Star", "Complete a daily challenge on seven days."),
    ("mind_explorer", "Mind Explorer", "Play 10 Mind Ladders games."),
]

app = FastAPI(title="Thought Circle API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173", "http://127.0.0.1:5173",
        "http://localhost", "http://127.0.0.1",
        "https://localhost", "http://localhost:8000", "capacitor://localhost",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_rate_bucket: dict[str, list[float]] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS).hex()


def verify_password(password: str, salt_hex: str, stored: str) -> bool:
    candidate = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(candidate, stored)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def rate_limit(key: str, limit: int = 12, window: int = 60) -> None:
    stamp = time.time()
    hits = [t for t in _rate_bucket.get(key, []) if stamp - t < window]
    if len(hits) >= limit:
        raise HTTPException(status_code=429, detail="Too many attempts. Please slow down.")
    hits.append(stamp)
    _rate_bucket[key] = hits


def flagged(text: str) -> bool:
    low = " " + text.lower() + " "
    return any(word in low for word in BAD_WORDS)


ID_TABLES = {
    "users", "posts", "comments", "reports", "challenges",
    "journal_entries", "announcements", "connections",
}


class PGResult:
    """Small adapter so existing SQLite-style code works on psycopg."""

    def __init__(self, cursor: Any, lastrowid: int | None = None) -> None:
        self._cursor = cursor
        self.lastrowid = lastrowid

    def fetchone(self) -> Any:
        return self._cursor.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()


class PGCompat:
    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def execute(self, sql: str, params: Any = ()) -> PGResult:
        translated = sql.replace("?", "%s")
        translated = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", translated, flags=re.I)
        translated = re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO", "INSERT INTO", translated, flags=re.I)
        head = translated.strip().upper()
        lastrowid = None
        if head.startswith("INSERT"):
            match = re.search(r"INTO\s+([A-Za-z_][A-Za-z0-9_]*)", translated, re.I)
            if match and match.group(1).lower() in ID_TABLES and "RETURNING" not in head:
                translated = translated.rstrip().rstrip(";") + " RETURNING id"
        cursor = self.conn.cursor(row_factory=dict_row)
        cursor.execute(translated, tuple(params))
        if "RETURNING ID" in translated.upper():
            row = cursor.fetchone()
            lastrowid = row["id"] if row else None
        return PGResult(cursor, lastrowid)

    def executescript(self, _sql: str) -> None:
        self.conn.execute(SCHEMA_SQL)

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def close(self) -> None:
        self.conn.close()


@contextmanager
def db() -> Generator[Any, None, None]:
    if USE_REST:
        conn = SupabaseCompat(SUPABASE_URL, SUPABASE_KEY)
    elif USE_PG:
        conn = PGCompat(psycopg.connect(DATABASE_URL))
    else:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                department TEXT NOT NULL DEFAULT '',
                year TEXT NOT NULL DEFAULT '',
                avatar_id TEXT NOT NULL DEFAULT 'avatar_01',
                avatar_settings TEXT NOT NULL DEFAULT '{}',
                bio TEXT NOT NULL DEFAULT '',
                visibility TEXT NOT NULL DEFAULT 'public',
                role TEXT NOT NULL DEFAULT 'student',
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                created_at TEXT NOT NULL,
                is_banned INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                category TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'published',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                author_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'published',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reactions (
                post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS saves (
                post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS follows (
                follower_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                followed_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (follower_id, followed_id)
            );
            CREATE TABLE IF NOT EXISTS connections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                requester_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                receiver_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocks (
                blocker_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                blocked_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (blocker_id, blocked_id)
            );
            CREATE TABLE IF NOT EXISTS mutes (
                muter_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                muted_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (muter_id, muted_id)
            );
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reporter_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                target_type TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                resolution TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS challenges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                day TEXT NOT NULL DEFAULT '',
                start_date TEXT NOT NULL DEFAULT '',
                end_date TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active'
            );
            CREATE TABLE IF NOT EXISTS challenge_completions (
                challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                reflection TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY (challenge_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS journal_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS badges (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_badges (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                badge_id TEXT NOT NULL REFERENCES badges(id) ON DELETE CASCADE,
                awarded_at TEXT NOT NULL,
                PRIMARY KEY (user_id, badge_id)
            );
            CREATE TABLE IF NOT EXISTS thoughts_of_day (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                text TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT 'Thought Lab',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'info',
                read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id);
            CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id);
            """
        )
        for badge_id, name, description in BADGE_SEED:
            conn.execute(
                "INSERT INTO badges(id,name,description) VALUES (?,?,?) ON CONFLICT (id) DO NOTHING",
                (badge_id, name, description),
            )
        for old, new in {
            "CSE": "Computer Science", "ECE": "Electronics",
            "ME": "Mechanical", "Civil": "Civil Engineering",
        }.items():
            conn.execute("UPDATE users SET department=? WHERE department=?", (new, old))
        for old, new in {
            "1st Year": "1st year", "2nd Year": "2nd year",
            "3rd Year": "3rd year", "4th Year": "4th year",
        }.items():
            conn.execute("UPDATE users SET year=? WHERE year=?", (new, old))
        admin_email = os.getenv("TC_ADMIN_EMAIL", "").strip().lower()
        admin_password = os.getenv("TC_ADMIN_PASSWORD", "")
        if admin_email and admin_password:
            if not conn.execute("SELECT 1 FROM users WHERE email=?", (admin_email,)).fetchone():
                salt = secrets.token_bytes(16)
                username = admin_email.split("@", 1)[0]
                conn.execute(
                    """INSERT INTO users(email,username,display_name,department,year,avatar_id,
                       role,password_hash,salt,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (admin_email, username, "Thought Lab Admin", "Thought Lab", "-", "avatar_09",
                     "admin", hash_password(admin_password, salt), salt.hex(), now_iso()),
                )


init_db()


def user_public(row: sqlite3.Row) -> dict[str, Any]:
    settings = row["avatar_settings"]
    try:
        settings_value = json.loads(settings) if settings else {}
    except (TypeError, ValueError):
        settings_value = {}
    return {
        "id": row["id"],
        "email": row["email"],
        "username": row["username"],
        "display_name": row["display_name"],
        "department": row["department"],
        "year": row["year"],
        "avatar_id": row["avatar_id"],
        "avatar_settings": settings_value,
        "bio": row["bio"],
        "visibility": row["visibility"],
        "role": row["role"],
        "created_at": row["created_at"],
    }


def post_public(conn: sqlite3.Connection, row: sqlite3.Row, viewer_id: int | None) -> dict[str, Any]:
    if "username" in row and "appreciations" in row:
        settings = row["avatar_settings"]
        if isinstance(settings, str):
            try:
                settings = json.loads(settings or "{}")
            except (TypeError, ValueError):
                settings = {}
        return {
            "id": row["id"], "author_id": row["author_id"],
            "username": row["username"], "display_name": row["display_name"],
            "avatar_id": row["avatar_id"], "avatar_settings": settings or {},
            "category": row["category"], "text": row["text"],
            "created_at": row["created_at"], "status": row["status"],
            "appreciations": row["appreciations"], "comments": row["comments"],
            "saved": bool(row["saved"]), "blocked": bool(row.get("blocked")),
            "muted": bool(row.get("muted")),
        }
    author = conn.execute("SELECT * FROM users WHERE id=?", (row["author_id"],)).fetchone()
    appreciations = conn.execute(
        "SELECT COUNT(*) FROM reactions WHERE post_id=?", (row["id"],)
    ).fetchone()[0]
    comments = conn.execute(
        "SELECT COUNT(*) FROM comments WHERE post_id=? AND status='published'", (row["id"],)
    ).fetchone()[0]
    saved = False
    blocked = False
    muted = False
    if viewer_id:
        saved = conn.execute(
            "SELECT 1 FROM saves WHERE post_id=? AND user_id=?", (row["id"], viewer_id)
        ).fetchone() is not None
        blocked = conn.execute(
            "SELECT 1 FROM blocks WHERE blocker_id=? AND blocked_id=?",
            (viewer_id, row["author_id"]),
        ).fetchone() is not None
        muted = conn.execute(
            "SELECT 1 FROM mutes WHERE muter_id=? AND muted_id=?",
            (viewer_id, row["author_id"]),
        ).fetchone() is not None
    return {
        "id": row["id"],
        "author_id": row["author_id"],
        "username": author["username"] if author else "unknown",
        "display_name": author["display_name"] if author else "Unknown",
        "avatar_id": author["avatar_id"] if author else "avatar_01",
        "avatar_settings": json.loads(author["avatar_settings"] or "{}") if author else {},
        "category": row["category"],
        "text": row["text"],
        "created_at": row["created_at"],
        "status": row["status"],
        "appreciations": appreciations,
        "comments": comments,
        "saved": saved,
        "blocked": blocked,
        "muted": muted,
    }


def get_user_row(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    return row


_SESSION_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SESSION_CACHE_TTL = 60.0


def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    token = authorization.split(" ", 1)[1].strip()
    th = token_hash(token)
    now = time.time()
    cached = _SESSION_CACHE.get(th)
    if cached is not None and (now - cached[0]) < _SESSION_CACHE_TTL:
        user = cached[1]
        if USE_REST:
            set_viewer(user["id"])
        return user
    with db() as conn:
        row = conn.execute(
            """SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
               WHERE s.token_hash=? AND s.expires_at>? AND u.is_banned=0""",
            (th, now_iso()),
        ).fetchone()
        if not row:
            _SESSION_CACHE.pop(th, None)
            raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
        if USE_REST:
            set_viewer(row["id"])
        user = user_public(row)
        _SESSION_CACHE[th] = (now, user)
        return user


def require_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] not in ("admin", "moderator"):
        raise HTTPException(status_code=403, detail="Moderator access required.")
    return user


def award_badge(conn: sqlite3.Connection, user_id: int, badge_id: str) -> None:
    conn.execute(
        "INSERT INTO user_badges(user_id,badge_id,awarded_at) VALUES (?,?,?) ON CONFLICT (user_id,badge_id) DO NOTHING",
        (user_id, badge_id, now_iso()),
    )


class SignupIn(BaseModel):
    email: str = Field(..., max_length=200)
    password: str = Field(..., min_length=8, max_length=200)
    username: str = Field(..., min_length=3, max_length=40)
    display_name: str | None = Field(default=None, max_length=80)
    department: str = Field(default="", max_length=80)
    year: str = Field(default="", max_length=40)


class LoginIn(BaseModel):
    email: str = Field(..., max_length=200)
    password: str = Field(..., max_length=200)


class ProfileIn(BaseModel):
    display_name: str | None = Field(default=None, max_length=80)
    bio: str | None = Field(default=None, max_length=400)
    department: str | None = Field(default=None, max_length=80)
    year: str | None = Field(default=None, max_length=40)
    avatar_id: str | None = Field(default=None, max_length=40)
    avatar_settings: dict[str, Any] | None = None
    visibility: str | None = Field(default=None, max_length=20)


class PostIn(BaseModel):
    category: str
    text: str = Field(..., min_length=1, max_length=2000)


class CommentIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)


class ReportIn(BaseModel):
    target_type: str
    target_id: int
    reason: str = Field(..., min_length=3, max_length=500)


class ChallengeCompleteIn(BaseModel):
    reflection: str = Field(default="", max_length=1000)


class JournalIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


class ResolveIn(BaseModel):
    action: str


class ThoughtIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    author: str = Field(default="Thought Lab", max_length=80)


class ChallengeIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)
    description: str = Field(..., min_length=1, max_length=1000)
    day: str = Field(default="", max_length=20)


class AnnouncementIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)
    text: str = Field(..., min_length=1, max_length=2000)


class RoleIn(BaseModel):
    role: str


@app.get("/health")
def health() -> dict[str, str]:
    mode = "supabase-rest" if USE_REST else ("postgres" if USE_PG else "sqlite")
    return {"status": "ok", "database": mode}


@app.get("/api/avatars")
def avatars() -> dict[str, Any]:
    return {"avatars": [
        {"id": i, "name": name, "emoji": emoji, "color": color}
        for i, name, emoji, color in AVATARS
    ]}


@app.post("/api/auth/signup", status_code=201)
def signup(payload: SignupIn, request: Request) -> dict[str, Any]:
    rate_limit(f"signup:{request.client.host if request.client else 'local'}", limit=8)
    email = payload.email.strip().lower()
    username = re.sub(r"[^a-zA-Z0-9_]", "", payload.username.strip())
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    if len(username) < 3:
        raise HTTPException(status_code=400, detail="Username must have at least 3 letters or digits.")
    display_name = (payload.display_name or payload.username).strip()
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise HTTPException(status_code=409, detail="That email is already registered.")
        if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise HTTPException(status_code=409, detail="That username is taken.")
        salt = secrets.token_bytes(16)
        cur = conn.execute(
            """INSERT INTO users(email,username,display_name,department,year,avatar_id,
               password_hash,salt,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (email, username, display_name, payload.department.strip(), payload.year.strip(),
             "avatar_01", hash_password(payload.password, salt), salt.hex(), now_iso()),
        )
        user_id = cur.lastrowid
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).isoformat()
        conn.execute(
            "INSERT INTO sessions(token_hash,user_id,expires_at,created_at) VALUES (?,?,?,?)",
            (token_hash(token), user_id, expires, now_iso()),
        )
        conn.execute(
            "INSERT INTO notifications(user_id,text,kind,created_at) VALUES (?,?,?,?)",
            (user_id, "Welcome to Thought Circle. Start with one small, kind thought.",
             "welcome", now_iso()),
        )
        user = user_public(get_user_row(conn, user_id))
    return {"token": token, "user": user}


@app.post("/api/auth/login")
def login(payload: LoginIn, request: Request) -> dict[str, Any]:
    rate_limit(f"login:{request.client.host if request.client else 'local'}", limit=10)
    email = payload.email.strip().lower()
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if not row or not verify_password(payload.password, row["salt"], row["password_hash"]):
            raise HTTPException(status_code=401, detail="Incorrect email or password.")
        if row["is_banned"]:
            raise HTTPException(status_code=403, detail="This account is restricted.")
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).isoformat()
        conn.execute(
            "INSERT INTO sessions(token_hash,user_id,expires_at,created_at) VALUES (?,?,?,?)",
            (token_hash(token), row["id"], expires, now_iso()),
        )
        user = user_public(row)
    return {"token": token, "user": user}


@app.post("/api/auth/logout")
def logout(authorization: str | None = Header(default=None)) -> dict[str, bool]:
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        _SESSION_CACHE.pop(token_hash(token), None)
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"user": user}


@app.patch("/api/profile/me")
def update_profile(payload: ProfileIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in ("display_name", "bio", "department", "year", "avatar_id", "visibility"):
        value = getattr(payload, key)
        if value is not None:
            fields[key] = value.strip()
    if payload.avatar_settings is not None:
        fields["avatar_settings"] = json.dumps(payload.avatar_settings)
    if "avatar_id" in fields and fields["avatar_id"] not in {a[0] for a in AVATARS}:
        raise HTTPException(status_code=400, detail="Choose an avatar from the in-app library.")
    if "visibility" in fields and fields["visibility"] not in ("public", "private"):
        raise HTTPException(status_code=400, detail="Visibility must be public or private.")
    with db() as conn:
        if fields:
            sets = ", ".join(f"{key}=?" for key in fields)
            conn.execute(f"UPDATE users SET {sets} WHERE id=?", (*fields.values(), user["id"]))
        return {"user": user_public(get_user_row(conn, user["id"]))}


@app.get("/api/profiles/{username}")
def profile(username: str, viewer: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Profile not found.")
        if row["visibility"] == "private" and row["id"] != viewer["id"]:
            limited = {
                "id": row["id"], "username": row["username"],
                "display_name": row["display_name"], "avatar_id": row["avatar_id"],
                "avatar_settings": json.loads(row["avatar_settings"] or "{}"),
                "visibility": "private",
            }
            return {"user": limited, "stats": {"posts": 0, "challenges": 0, "badges": 0}}
        posts = conn.execute(
            "SELECT COUNT(*) FROM posts WHERE author_id=? AND status='published'", (row["id"],)
        ).fetchone()[0]
        challenges = conn.execute(
            "SELECT COUNT(*) FROM challenge_completions WHERE user_id=?", (row["id"],)
        ).fetchone()[0]
        badges = conn.execute(
            "SELECT COUNT(*) FROM user_badges WHERE user_id=?", (row["id"],)
        ).fetchone()[0]
        return {
            "user": user_public(row),
            "stats": {"posts": posts, "challenges": challenges, "badges": badges},
        }


@app.post("/api/posts", status_code=201)
def create_post(payload: PostIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if payload.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Choose one of the six thought categories.")
    text = payload.text.strip()
    with db() as conn:
        status = "flagged" if flagged(text) else "published"
        cur = conn.execute(
            "INSERT INTO posts(author_id,category,text,status,created_at) VALUES (?,?,?,?,?)",
            (user["id"], payload.category, text, status, now_iso()),
        )
        if status == "published":
            count = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE author_id=? AND status='published'", (user["id"],)
            ).fetchone()[0]
            if count == 1:
                award_badge(conn, user["id"], "first_light")
            elif count >= 25:
                award_badge(conn, user["id"], "thought_creator")
        row = conn.execute("SELECT * FROM posts WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"post": post_public(conn, row, user["id"])}


@app.get("/api/posts/saved")
def saved_posts(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            """SELECT p.* FROM posts p JOIN saves s ON s.post_id=p.id
               WHERE s.user_id=? ORDER BY p.created_at DESC""", (user["id"],)
        ).fetchall()
        return {"posts": [post_public(conn, r, user["id"]) for r in rows]}


@app.get("/api/posts")
def posts(
    category: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    with db() as conn:
        clause = "WHERE p.status='published'"
        params: list[Any] = []
        if category:
            clause += " AND p.category=?"
            params.append(category)
        rows = conn.execute(
            f"SELECT p.* FROM posts p {clause} ORDER BY p.created_at DESC LIMIT ? OFFSET ?",
            (*params, limit + 1, offset),
        ).fetchall()
        blocked = {
            r["blocked_id"] for r in conn.execute(
                "SELECT blocked_id FROM blocks WHERE blocker_id=?", (user["id"],)
            ).fetchall()
        }
        visible = [r for r in rows[:limit] if r["author_id"] not in blocked]
        return {
            "posts": [post_public(conn, r, user["id"]) for r in visible],
            "has_more": len(rows) > limit,
        }


@app.get("/api/posts/{post_id}")
def post_detail(post_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Post not found.")
        return {"post": post_public(conn, row, user["id"])}


@app.delete("/api/posts/{post_id}")
def delete_post(post_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Post not found.")
        if row["author_id"] != user["id"] and user["role"] not in ("admin", "moderator"):
            raise HTTPException(status_code=403, detail="You can only delete your own post.")
        conn.execute("DELETE FROM posts WHERE id=?", (post_id,))
        return {"ok": True}


@app.post("/api/posts/{post_id}/appreciate")
def appreciate(post_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        if not conn.execute("SELECT 1 FROM posts WHERE id=?", (post_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Post not found.")
        existing = conn.execute(
            "SELECT 1 FROM reactions WHERE post_id=? AND user_id=?", (post_id, user["id"])
        ).fetchone()
        if existing:
            conn.execute("DELETE FROM reactions WHERE post_id=? AND user_id=?", (post_id, user["id"]))
            appreciated = False
        else:
            conn.execute(
                "INSERT INTO reactions(post_id,user_id,created_at) VALUES (?,?,?)",
                (post_id, user["id"], now_iso()),
            )
            appreciated = True
            count = conn.execute(
                "SELECT COUNT(*) FROM reactions WHERE post_id=?", (post_id,)
            ).fetchone()[0]
            if count >= 50:
                award_badge(conn, conn.execute(
                    "SELECT author_id FROM posts WHERE id=?", (post_id,)
                ).fetchone()["author_id"], "inspiration")
        total = conn.execute("SELECT COUNT(*) FROM reactions WHERE post_id=?", (post_id,)).fetchone()[0]
        return {"appreciated": appreciated, "count": total}


@app.post("/api/posts/{post_id}/save")
def save_post(post_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        existing = conn.execute(
            "SELECT 1 FROM saves WHERE post_id=? AND user_id=?", (post_id, user["id"])
        ).fetchone()
        if existing:
            conn.execute("DELETE FROM saves WHERE post_id=? AND user_id=?", (post_id, user["id"]))
            return {"saved": False}
        conn.execute(
            "INSERT INTO saves(post_id,user_id,created_at) VALUES (?,?,?)",
            (post_id, user["id"], now_iso()),
        )
        return {"saved": True}


@app.post("/api/posts/{post_id}/comments", status_code=201)
def create_comment(post_id: int, payload: CommentIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    text = payload.text.strip()
    with db() as conn:
        if not conn.execute("SELECT 1 FROM posts WHERE id=?", (post_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Post not found.")
        status = "flagged" if flagged(text) else "published"
        cur = conn.execute(
            "INSERT INTO comments(post_id,author_id,text,status,created_at) VALUES (?,?,?,?,?)",
            (post_id, user["id"], text, status, now_iso()),
        )
        row = conn.execute("SELECT * FROM comments WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"comment": comment_public(conn, row)}


def comment_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    author = conn.execute("SELECT * FROM users WHERE id=?", (row["author_id"],)).fetchone()
    return {
        "id": row["id"], "post_id": row["post_id"], "author_id": row["author_id"],
        "username": author["username"] if author else "unknown",
        "display_name": author["display_name"] if author else "Unknown",
        "avatar_id": author["avatar_id"] if author else "avatar_01",
        "avatar_settings": json.loads(author["avatar_settings"] or "{}") if author else {},
        "text": row["text"], "created_at": row["created_at"], "status": row["status"],
    }


@app.get("/api/posts/{post_id}/comments")
def comments(post_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            """SELECT * FROM comments WHERE post_id=? AND status='published'
               ORDER BY created_at ASC""", (post_id,)
        ).fetchall()
        return {"comments": [comment_public(conn, r) for r in rows]}


@app.get("/api/users")
def users(
    q: str = "", department: str = "", year: str = "",
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    with db() as conn:
        clause = "WHERE id<>? AND visibility='public'"
        params: list[Any] = [user["id"]]
        if q:
            clause += " AND (username LIKE ? OR display_name LIKE ?)"
            params += [f"%{q}%", f"%{q}%"]
        if department:
            clause += " AND department=?"
            params.append(department)
        if year:
            clause += " AND year=?"
            params.append(year)
        rows = conn.execute(
            f"SELECT * FROM users {clause} ORDER BY display_name ASC LIMIT 100", params
        ).fetchall()
        return {"users": [{
            "id": r["id"], "username": r["username"], "display_name": r["display_name"],
            "avatar_id": r["avatar_id"],
            "avatar_settings": json.loads(r["avatar_settings"] or "{}"),
            "department": r["department"], "year": r["year"],
            "following": (r["following"] if USE_REST and "following" in r else conn.execute(
                "SELECT 1 FROM follows WHERE follower_id=? AND followed_id=?",
                (user["id"], r["id"]),
            ).fetchone() is not None),
            "blocked": (r["blocked"] if USE_REST and "blocked" in r else conn.execute(
                "SELECT 1 FROM blocks WHERE blocker_id=? AND blocked_id=?",
                (user["id"], r["id"]),
            ).fetchone() is not None),
            "muted": (r["muted"] if USE_REST and "muted" in r else conn.execute(
                "SELECT 1 FROM mutes WHERE muter_id=? AND muted_id=?",
                (user["id"], r["id"]),
            ).fetchone() is not None),
        } for r in rows]}


@app.post("/api/follows/{user_id}")
def follow(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        if user_id == user["id"]:
            raise HTTPException(status_code=400, detail="You cannot follow yourself.")
        get_user_row(conn, user_id)
        existing = conn.execute(
            "SELECT 1 FROM follows WHERE follower_id=? AND followed_id=?", (user["id"], user_id)
        ).fetchone()
        if existing:
            conn.execute(
                "DELETE FROM follows WHERE follower_id=? AND followed_id=?", (user["id"], user_id)
            )
            return {"following": False}
        conn.execute(
            "INSERT INTO follows(follower_id,followed_id,created_at) VALUES (?,?,?)",
            (user["id"], user_id, now_iso()),
        )
        conn.execute(
            "INSERT INTO notifications(user_id,text,kind,created_at) VALUES (?,?,?,?)",
            (user_id, f"{user['display_name']} started following you.", "follow", now_iso()),
        )
        return {"following": True}


@app.delete("/api/follows/{user_id}")
def unfollow(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        conn.execute(
            "DELETE FROM follows WHERE follower_id=? AND followed_id=?", (user["id"], user_id)
        )
        return {"following": False}


@app.post("/api/connections/{user_id}")
def connect(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with db() as conn:
        if user_id == user["id"]:
            raise HTTPException(status_code=400, detail="You cannot connect with yourself.")
        target = get_user_row(conn, user_id)
        existing = conn.execute(
            """SELECT * FROM connections WHERE
               ((requester_id=? AND receiver_id=?) OR (requester_id=? AND receiver_id=?))
               AND status IN ('pending','accepted')""",
            (user["id"], user_id, user_id, user["id"]),
        ).fetchone()
        if existing:
            return {"status": existing["status"]}
        conn.execute(
            "INSERT INTO connections(requester_id,receiver_id,status,created_at) VALUES (?,?,?,?)",
            (user["id"], user_id, "pending", now_iso()),
        )
        conn.execute(
            "INSERT INTO notifications(user_id,text,kind,created_at) VALUES (?,?,?,?)",
            (user_id, f"{user['display_name']} sent you a connection request.",
             "connection", now_iso()),
        )
        return {"status": "pending"}


@app.post("/api/connections/{connection_id}/accept")
def accept_connection(connection_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with db() as conn:
        row = conn.execute("SELECT * FROM connections WHERE id=?", (connection_id,)).fetchone()
        if not row or row["receiver_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="Connection request not found.")
        conn.execute("UPDATE connections SET status='accepted' WHERE id=?", (connection_id,))
        return {"status": "accepted"}


@app.post("/api/connections/{connection_id}/reject")
def reject_connection(connection_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with db() as conn:
        row = conn.execute("SELECT * FROM connections WHERE id=?", (connection_id,)).fetchone()
        if not row or row["receiver_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="Connection request not found.")
        conn.execute("UPDATE connections SET status='rejected' WHERE id=?", (connection_id,))
        return {"status": "rejected"}


@app.get("/api/connections")
def connections(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            """SELECT c.*, u.username, u.display_name, u.avatar_id FROM connections c
               JOIN users u ON u.id = CASE WHEN c.requester_id=? THEN c.receiver_id ELSE c.requester_id END
               WHERE c.requester_id=? OR c.receiver_id=? ORDER BY c.created_at DESC""",
            (user["id"], user["id"], user["id"]),
        ).fetchall()
        return {"connections": [{
            "id": r["id"], "other_id": r["receiver_id"] if r["requester_id"] == user["id"] else r["requester_id"],
            "username": r["username"], "display_name": r["display_name"],
            "avatar_id": r["avatar_id"], "status": r["status"],
        } for r in rows]}


@app.post("/api/users/{user_id}/block")
def block_user(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        conn.execute(
            "INSERT INTO blocks(blocker_id,blocked_id,created_at) VALUES (?,?,?) ON CONFLICT (blocker_id,blocked_id) DO NOTHING",
            (user["id"], user_id, now_iso()),
        )
        return {"ok": True}


@app.post("/api/users/{user_id}/mute")
def mute_user(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        conn.execute(
            "INSERT INTO mutes(muter_id,muted_id,created_at) VALUES (?,?,?) ON CONFLICT (muter_id,muted_id) DO NOTHING",
            (user["id"], user_id, now_iso()),
        )
        return {"ok": True}


@app.delete("/api/users/{user_id}/block")
def unblock_user(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        conn.execute(
            "DELETE FROM blocks WHERE blocker_id=? AND blocked_id=?", (user["id"], user_id)
        )
        return {"ok": True}


@app.delete("/api/users/{user_id}/mute")
def unmute_user(user_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        conn.execute(
            "DELETE FROM mutes WHERE muter_id=? AND muted_id=?", (user["id"], user_id)
        )
        return {"ok": True}


@app.get("/api/blocks")
def blocked_users(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            """SELECT u.id,u.username,u.display_name,u.avatar_id FROM blocks b
               JOIN users u ON u.id=b.blocked_id WHERE b.blocker_id=?
               ORDER BY b.created_at DESC""", (user["id"],)
        ).fetchall()
        return {"blocked": [dict(r) for r in rows]}


@app.get("/api/mutes")
def muted_users(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            """SELECT u.id,u.username,u.display_name,u.avatar_id FROM mutes m
               JOIN users u ON u.id=m.muted_id WHERE m.muter_id=?
               ORDER BY m.created_at DESC""", (user["id"],)
        ).fetchall()
        return {"muted": [dict(r) for r in rows]}


@app.post("/api/reports", status_code=201)
def report(payload: ReportIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if payload.target_type not in ("post", "comment", "user"):
        raise HTTPException(status_code=400, detail="Invalid report target.")
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO reports(reporter_id,target_type,target_id,reason,status,created_at)
               VALUES (?,?,?,?,?,?)""",
            (user["id"], payload.target_type, payload.target_id, payload.reason, "open", now_iso()),
        )
        row = conn.execute("SELECT * FROM reports WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"report": dict(row)}


@app.get("/api/announcements")
def announcements(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM announcements ORDER BY created_at DESC LIMIT 10"
        ).fetchall()
        return {"announcements": [dict(r) for r in rows]}


@app.get("/api/challenges/today")
def today(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        day = datetime.now().strftime("%A")
        challenge = conn.execute(
            "SELECT * FROM challenges WHERE (day=? OR day='') AND status='active' ORDER BY id DESC LIMIT 1",
            (day,),
        ).fetchone()
        thought = conn.execute("SELECT * FROM thoughts_of_day WHERE id=1").fetchone()
        return {
            "challenge": dict(challenge) if challenge else None,
            "thought": {"text": thought["text"], "author": thought["author"]} if thought else None,
        }


@app.get("/api/challenges")
def challenges(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM challenges ORDER BY id DESC").fetchall()
        return {"challenges": [dict(r) for r in rows]}


@app.post("/api/challenges/{challenge_id}/complete")
def complete_challenge(
    challenge_id: int, payload: ChallengeCompleteIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, bool]:
    with db() as conn:
        if not conn.execute("SELECT 1 FROM challenges WHERE id=?", (challenge_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Challenge not found.")
        conn.execute(
            """INSERT INTO challenge_completions(challenge_id,user_id,reflection,created_at)
               VALUES (?,?,?,?)
               ON CONFLICT (challenge_id, user_id) DO UPDATE SET
                 reflection=EXCLUDED.reflection, created_at=EXCLUDED.created_at""",
            (challenge_id, user["id"], payload.reflection, now_iso()),
        )
        count = conn.execute(
            "SELECT COUNT(DISTINCT challenge_id) FROM challenge_completions WHERE user_id=?",
            (user["id"],),
        ).fetchone()[0]
        if count >= 7:
            award_badge(conn, user["id"], "consistency_star")
        if count >= 10:
            award_badge(conn, user["id"], "kindness_champion")
        return {"ok": True, "completed": True}


@app.get("/api/journal")
def journal(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM journal_entries WHERE user_id=? ORDER BY created_at DESC", (user["id"],)
        ).fetchall()
        return {"entries": [dict(r) for r in rows]}


@app.post("/api/journal", status_code=201)
def add_journal(payload: JournalIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO journal_entries(user_id,text,created_at) VALUES (?,?,?)",
            (user["id"], payload.text.strip(), now_iso()),
        )
        row = conn.execute("SELECT * FROM journal_entries WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"entry": dict(row)}


@app.delete("/api/journal/{entry_id}")
def delete_journal(entry_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        row = conn.execute("SELECT * FROM journal_entries WHERE id=?", (entry_id,)).fetchone()
        if not row or row["user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="Journal entry not found.")
        conn.execute("DELETE FROM journal_entries WHERE id=?", (entry_id,))
        return {"ok": True}


@app.get("/api/badges")
def badges(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM badges ORDER BY id").fetchall()
        return {"badges": [dict(r) for r in rows]}


@app.get("/api/badges/me")
def my_badges(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            """SELECT b.id,b.name,b.description,ub.awarded_at FROM badges b
               JOIN user_badges ub ON ub.badge_id=b.id WHERE ub.user_id=? ORDER BY ub.awarded_at DESC""",
            (user["id"],),
        ).fetchall()
        return {"badges": [dict(r) for r in rows]}


@app.get("/api/notifications")
def notifications(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (user["id"],)
        ).fetchall()
        return {"notifications": [{
            "id": r["id"], "text": r["text"], "kind": r["kind"],
            "created_at": r["created_at"], "read": bool(r["read"]),
        } for r in rows]}


@app.post("/api/notifications/read")
def read_notifications(user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    with db() as conn:
        conn.execute("UPDATE notifications SET read=1 WHERE user_id=?", (user["id"],))
        return {"ok": True}


@app.get("/api/admin/reports")
def admin_reports(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM reports ORDER BY created_at DESC"
        ).fetchall()
        result = []
        for r in rows:
            content = ""
            if r["target_type"] == "post":
                row = conn.execute("SELECT text FROM posts WHERE id=?", (r["target_id"],)).fetchone()
                content = row["text"] if row else "Content removed"
            elif r["target_type"] == "comment":
                row = conn.execute("SELECT text FROM comments WHERE id=?", (r["target_id"],)).fetchone()
                content = row["text"] if row else "Content removed"
            else:
                row = conn.execute("SELECT username FROM users WHERE id=?", (r["target_id"],)).fetchone()
                content = row["username"] if row else "Account removed"
            item = dict(r)
            item["content"] = content
            result.append(item)
        return {"reports": result}


@app.post("/api/admin/reports/{report_id}/resolve")
def resolve_report(
    report_id: int, payload: ResolveIn, admin: dict[str, Any] = Depends(require_admin)
) -> dict[str, Any]:
    if payload.action not in ("remove", "dismiss", "warn", "restrict"):
        raise HTTPException(status_code=400, detail="Invalid moderation action.")
    with db() as conn:
        row = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Report not found.")
        if payload.action == "remove":
            table = {"post": "posts", "comment": "comments"}.get(row["target_type"])
            if table:
                conn.execute(f"UPDATE {table} SET status='removed' WHERE id=?", (row["target_id"],))
        elif payload.action == "restrict":
            target = conn.execute(
                "SELECT id FROM users WHERE id=?", (row["target_id"],)
            ).fetchone()
            if target:
                conn.execute("UPDATE users SET is_banned=1 WHERE id=?", (row["target_id"],))
        elif payload.action == "warn":
            conn.execute(
                "INSERT INTO notifications(user_id,text,kind,created_at) VALUES (?,?,?,?)",
                (row["reporter_id"], "A moderator reviewed your report. Thank you for speaking up.",
                 "moderation", now_iso()),
            )
        conn.execute(
            "UPDATE reports SET status='resolved',resolution=? WHERE id=?",
            (payload.action, report_id),
        )
        return {"report": dict(conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone())}


@app.post("/api/admin/thought-of-day")
def set_thought(payload: ThoughtIn, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, bool]:
    with db() as conn:
        conn.execute(
            """INSERT INTO thoughts_of_day(id,text,author,created_at) VALUES (1,?,?,?)
               ON CONFLICT (id) DO UPDATE SET text=EXCLUDED.text,
               author=EXCLUDED.author, created_at=EXCLUDED.created_at""",
            (payload.text, payload.author, now_iso()),
        )
        return {"ok": True}


@app.post("/api/admin/challenges", status_code=201)
def create_challenge(payload: ChallengeIn, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO challenges(title,description,day,status) VALUES (?,?,?,?)",
            (payload.title, payload.description, payload.day, "active"),
        )
        return {"challenge": dict(conn.execute("SELECT * FROM challenges WHERE id=?", (cur.lastrowid,)).fetchone())}


@app.post("/api/admin/announcements", status_code=201)
def create_announcement(payload: AnnouncementIn, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO announcements(title,text,created_at) VALUES (?,?,?)",
            (payload.title, payload.text, now_iso()),
        )
        return {"announcement": dict(conn.execute("SELECT * FROM announcements WHERE id=?", (cur.lastrowid,)).fetchone())}


@app.get("/api/admin/metrics")
def admin_metrics(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    with db() as conn:
        def count(table: str, where: str = "") -> int:
            return conn.execute(f"SELECT COUNT(*) FROM {table} {where}").fetchone()[0]
        return {"metrics": {
            "users": count("users"),
            "posts": count("posts", "WHERE status='published'"),
            "reports_open": count("reports", "WHERE status='open'"),
            "challenge_completions": count("challenge_completions"),
        }}


@app.post("/api/admin/users/{user_id}/role")
def set_role(user_id: int, payload: RoleIn, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, bool]:
    if payload.role not in ("admin", "moderator", "student"):
        raise HTTPException(status_code=400, detail="Invalid role.")
    with db() as conn:
        get_user_row(conn, user_id)
        conn.execute("UPDATE users SET role=? WHERE id=?", (payload.role, user_id))
        return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "4100")))

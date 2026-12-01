"""Camada de persistência SQLite (WAL) para usuários, sessões, marcas e histórico."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


BRAND_PALETTE = [
    "#06B6D4",  # cyan
    "#10B981",  # emerald
    "#F59E0B",  # amber
    "#EC4899",  # pink
    "#8B5CF6",  # violet
    "#3B82F6",  # blue
    "#EF4444",  # red
    "#14B8A6",  # teal
    "#F97316",  # orange
    "#A855F7",  # purple
]


class Database:
    """SQLite thread-safe em modo WAL."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    full_name TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    department TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL DEFAULT '',
                    auth_type TEXT NOT NULL DEFAULT 'ldap',
                    role TEXT NOT NULL DEFAULT 'operator',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_login TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    full_name TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    department TEXT NOT NULL DEFAULT '',
                    auth_type TEXT NOT NULL DEFAULT 'ldap',
                    role TEXT NOT NULL DEFAULT 'operator',
                    server_verified INTEGER NOT NULL DEFAULT 0,
                    server_verified_path TEXT NOT NULL DEFAULT '',
                    server_verified_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS brands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    color TEXT NOT NULL DEFAULT '#06B6D4',
                    reference_images_json TEXT NOT NULL DEFAULT '[]',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_by TEXT NOT NULL DEFAULT 'sistema',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    video_name TEXT NOT NULL,
                    video_path TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'local',
                    brands_json TEXT NOT NULL DEFAULT '[]',
                    engine_mode TEXT NOT NULL DEFAULT 'local',
                    status TEXT NOT NULL DEFAULT 'running',
                    frames_analyzed INTEGER NOT NULL DEFAULT 0,
                    detections_count INTEGER NOT NULL DEFAULT 0,
                    templates_generated INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    estimated_cost_brl REAL NOT NULL DEFAULT 0.0,
                    tokens_in INTEGER NOT NULL DEFAULT 0,
                    tokens_out INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Migração segura para bancos criados em versões anteriores
            cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            for col_name, col_def in (
                ("estimated_cost_brl", "REAL NOT NULL DEFAULT 0.0"),
                ("tokens_in", "INTEGER NOT NULL DEFAULT 0"),
                ("tokens_out", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

    # --- Users ---
    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (username,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_user(
        self,
        username: str,
        full_name: str,
        email: str,
        department: str,
        password_hash: str,
        auth_type: str,
        role: str = "operator",
    ) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT role, created_at FROM users WHERE LOWER(username)=LOWER(?)", (username,)
            ).fetchone()
            final_role = existing["role"] if existing else role
            created_at = existing["created_at"] if existing else now
            conn.execute(
                """
                INSERT OR REPLACE INTO users
                (username, full_name, email, department, password_hash, auth_type, role, active, created_at, last_login)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    username.lower(),
                    full_name or username,
                    email or "",
                    department or "",
                    password_hash,
                    auth_type,
                    final_role,
                    created_at,
                    now,
                ),
            )

    def touch_user_login(self, username: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_login = ? WHERE LOWER(username) = LOWER(?)",
                (now, username),
            )

    # --- Sessions ---
    def create_session(
        self,
        token: str,
        username: str,
        full_name: str,
        email: str,
        department: str,
        auth_type: str,
        role: str,
        expires_at: str,
    ) -> Dict[str, Any]:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions
                (token, username, full_name, email, department, auth_type, role, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (token, username.lower(), full_name, email, department, auth_type, role, now, expires_at),
            )
        return self.get_session(token) or {}

    def get_session(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE token = ?", (token,)).fetchone()
            if not row:
                return None
            sess = dict(row)
            if sess["expires_at"] < datetime.now().isoformat(timespec="seconds"):
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                return None
            sess["server_verified"] = bool(sess.get("server_verified", 0))
            return sess

    def update_session_server_status(self, token: str, verified: bool, path: str) -> None:
        now = datetime.now().isoformat(timespec="seconds") if verified else ""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET server_verified = ?, server_verified_path = ?, server_verified_at = ?
                WHERE token = ?
                """,
                (1 if verified else 0, path if verified else "", now, token),
            )

    def delete_session(self, token: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    # --- Brands ---
    def _row_to_brand(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["aliases"] = json.loads(d.pop("aliases_json", "[]") or "[]")
        d["reference_images"] = json.loads(d.pop("reference_images_json", "[]") or "[]")
        d["active"] = bool(d.get("active", 1))
        return d

    def list_brands(self, active_only: bool = False) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            q = "SELECT * FROM brands"
            if active_only:
                q += " WHERE active = 1"
            q += " ORDER BY name COLLATE NOCASE ASC"
            return [self._row_to_brand(r) for r in conn.execute(q).fetchall()]

    def get_brand(self, brand_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM brands WHERE id = ?", (brand_id,)).fetchone()
            return self._row_to_brand(row) if row else None

    def get_brands_by_ids(self, brand_ids: List[int]) -> List[Dict[str, Any]]:
        if not brand_ids:
            return []
        placeholders = ",".join("?" for _ in brand_ids)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM brands WHERE id IN ({placeholders}) ORDER BY name COLLATE NOCASE ASC",
                tuple(brand_ids),
            ).fetchall()
            return [self._row_to_brand(r) for r in rows]

    def create_brand(
        self,
        name: str,
        aliases: Optional[List[str]] = None,
        color: Optional[str] = None,
        created_by: str = "sistema",
    ) -> Dict[str, Any]:
        clean_name = " ".join(name.strip().split())
        if not clean_name:
            raise ValueError("Nome da marca não pode ser vazio.")
        clean_aliases = []
        for a in aliases or []:
            ca = " ".join(str(a).strip().split())
            if ca and ca.lower() != clean_name.lower() and ca not in clean_aliases:
                clean_aliases.append(ca)
        now = datetime.now().isoformat(timespec="seconds")

        with self._lock, self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM brands").fetchone()[0]
            chosen_color = color or BRAND_PALETTE[count % len(BRAND_PALETTE)]
            cur = conn.execute(
                """
                INSERT INTO brands (name, aliases_json, color, reference_images_json, active, created_by, created_at, updated_at)
                VALUES (?, ?, ?, '[]', 1, ?, ?, ?)
                """,
                (
                    clean_name,
                    json.dumps(clean_aliases, ensure_ascii=False),
                    chosen_color,
                    created_by,
                    now,
                    now,
                ),
            )
            brand_id = cur.lastrowid
        return self.get_brand(int(brand_id)) or {}

    def update_brand(
        self,
        brand_id: int,
        name: Optional[str] = None,
        aliases: Optional[List[str]] = None,
        color: Optional[str] = None,
        active: Optional[bool] = None,
        reference_images: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        existing = self.get_brand(brand_id)
        if not existing:
            return None
        new_name = " ".join(name.strip().split()) if name is not None else existing["name"]
        if not new_name:
            raise ValueError("Nome da marca não pode ser vazio.")
        new_aliases = existing["aliases"] if aliases is None else [
            " ".join(str(a).strip().split()) for a in aliases if str(a).strip()
        ]
        new_color = color if color is not None else existing["color"]
        new_active = existing["active"] if active is None else bool(active)
        new_refs = existing["reference_images"] if reference_images is None else reference_images
        now = datetime.now().isoformat(timespec="seconds")

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE brands
                SET name = ?, aliases_json = ?, color = ?, reference_images_json = ?, active = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_name,
                    json.dumps(new_aliases, ensure_ascii=False),
                    new_color,
                    json.dumps(new_refs, ensure_ascii=False),
                    1 if new_active else 0,
                    now,
                    brand_id,
                ),
            )
        return self.get_brand(brand_id)

    def delete_brand(self, brand_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM brands WHERE id = ?", (brand_id,))
            return cur.rowcount > 0

    # --- Jobs & Dashboard ---
    def save_job(self, job: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO jobs
                (id, video_name, video_path, source_type, brands_json, engine_mode, status,
                 frames_analyzed, detections_count, templates_generated, estimated_cost_usd,
                 estimated_cost_brl, tokens_in, tokens_out, created_by, created_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["id"],
                    job.get("video_name", ""),
                    job.get("video_path", ""),
                    job.get("source_type", "local"),
                    json.dumps(job.get("brands", []), ensure_ascii=False),
                    job.get("engine_mode", "local"),
                    job.get("status", "running"),
                    int(job.get("frames_analyzed", 0)),
                    int(job.get("detections_count", 0)),
                    int(job.get("templates_generated", 0)),
                    float(job.get("estimated_cost_usd", 0.0)),
                    float(job.get("estimated_cost_brl", 0.0)),
                    int(job.get("tokens_in", 0)),
                    int(job.get("tokens_out", 0)),
                    job.get("created_by", ""),
                    job.get("created_at", datetime.now().isoformat(timespec="seconds")),
                    job.get("finished_at", ""),
                ),
            )

    def increment_job_templates(self, job_id: str, added_count: int) -> None:
        if not job_id or added_count <= 0:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET templates_generated = templates_generated + ? WHERE id = ?",
                (int(added_count), job_id),
            )

    def list_jobs(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["brands"] = json.loads(d.pop("brands_json", "[]") or "[]")
                out.append(d)
            return out

    def get_dashboard_summary(self) -> Dict[str, Any]:
        """Retorna KPIs históricos da estação, ranking de marcas e gasto acumulado da API Gemini."""
        with self._lock, self._connect() as conn:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_jobs,
                    COALESCE(SUM(frames_analyzed), 0) AS total_frames,
                    COALESCE(SUM(detections_count), 0) AS total_detections,
                    COALESCE(SUM(templates_generated), 0) AS total_templates,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                    COALESCE(SUM(estimated_cost_brl), 0.0) AS total_cost_brl,
                    COALESCE(SUM(tokens_in), 0) AS total_tokens_in,
                    COALESCE(SUM(tokens_out), 0) AS total_tokens_out
                FROM jobs
                """
            ).fetchone()
            recent = self.list_jobs(limit=20)

        brand_freq: Dict[str, int] = {}
        for j in recent:
            for b in j.get("brands") or []:
                brand_freq[b] = brand_freq.get(b, 0) + 1
        top_brands = sorted(
            [{"name": k, "jobs_count": v} for k, v in brand_freq.items()],
            key=lambda x: x["jobs_count"],
            reverse=True,
        )[:8]

        return {
            "total_jobs": int(agg["total_jobs"] or 0),
            "total_frames": int(agg["total_frames"] or 0),
            "total_detections": int(agg["total_detections"] or 0),
            "total_templates": int(agg["total_templates"] or 0),
            "total_cost_usd": round(float(agg["total_cost_usd"] or 0.0), 4),
            "total_cost_brl": round(float(agg["total_cost_brl"] or 0.0), 2),
            "total_tokens": int((agg["total_tokens_in"] or 0) + (agg["total_tokens_out"] or 0)),
            "top_brands": top_brands,
            "recent_jobs": recent,
        }

"""多租户 + 用户体系。

采用 SQLite 轻量方案：
- 用户表（id, username, password_hash, tenant_id, role, created_at）
- 租户表（id, name, slug, created_at）

数据隔离策略：
- 每个租户的运行数据存储在 data/{tenant_slug}/ 下
- runs/, repairs/, drafts/, events/, swarm_sessions/ 按租户隔离
- runtime_prompts/ 按租户隔离（首次从全局模板复制）
- config/ 共享（Flow YAML 是全局的）

认证：JWT Token，存在 HTTP Header 或 Cookie 中。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径配置
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "platform.db"
DATA_ROOT = PROJECT_ROOT / "data"

# 单租户模式下的默认租户（向后兼容）
DEFAULT_TENANT_SLUG = "default"

# JWT 密钥（生产环境应从环境变量读取）
JWT_SECRET = os.environ.get("PLATFORM_JWT_SECRET", "platform-dev-secret-change-me")
JWT_EXPIRE_HOURS = 24

# ---------------------------------------------------------------------------
# 当前请求的租户上下文（线程安全）
# ---------------------------------------------------------------------------

_thread_local = threading.local()


def get_current_tenant() -> str:
    """获取当前线程的租户 slug。"""
    return getattr(_thread_local, "tenant_slug", DEFAULT_TENANT_SLUG)


def set_current_tenant(slug: str):
    """设置当前线程的租户 slug。"""
    _thread_local.tenant_slug = slug


@contextmanager
def tenant_context(slug: str):
    """租户上下文管理器。"""
    old = get_current_tenant()
    set_current_tenant(slug)
    try:
        yield
    finally:
        set_current_tenant(old)


def get_tenant_data_dir(subdir: str = "") -> Path:
    """获取当前租户的数据目录。

    例：get_tenant_data_dir("runs") → data/default/runs/
    """
    slug = get_current_tenant()
    base = DATA_ROOT / slug
    if subdir:
        base = base / subdir
    base.mkdir(parents=True, exist_ok=True)
    return base


# ---------------------------------------------------------------------------
# 数据库初始化
# ---------------------------------------------------------------------------

_db_lock = threading.Lock()


def _get_db() -> sqlite3.Connection:
    """获取数据库连接（自动建表）。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tenants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            slug TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            tenant_id INTEGER NOT NULL REFERENCES tenants(id),
            role TEXT NOT NULL DEFAULT 'user',
            display_name TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.commit()

    # 确保默认租户存在
    row = conn.execute("SELECT id FROM tenants WHERE slug=?", (DEFAULT_TENANT_SLUG,)).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO tenants (name, slug) VALUES (?, ?)",
            ("默认租户", DEFAULT_TENANT_SLUG),
        )
        conn.commit()

    return conn


def get_db():
    with _db_lock:
        return _get_db()


# ---------------------------------------------------------------------------
# 密码哈希
# ---------------------------------------------------------------------------


def _hash_password(password: str, salt: str = "") -> str:
    """PBKDF2-SHA256 密码哈希（比纯 SHA-256 安全，兼容已有 salt:hash 格式）。"""
    if not salt:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
    return f"{salt}:{dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    if ":" not in stored:
        return False
    salt = stored.split(":")[0]
    # 兼容旧格式（sha256，64位hex）和新格式（pbkdf2，64位hex）
    new_hash = _hash_password(password, salt)
    if secrets.compare_digest(new_hash, stored):
        return True
    # 旧格式兼容：sha256
    old_h = hashlib.sha256(f"{salt}:{password}".encode()).hexdigest()
    return secrets.compare_digest(f"{salt}:{old_h}", stored)


# ---------------------------------------------------------------------------
# JWT（简易实现，不依赖外部库）
# ---------------------------------------------------------------------------

import base64
import hmac


def _jwt_encode(payload: dict) -> str:
    """生成 JWT token（HS256）。"""
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "HS256", "typ": "JWT"}).encode()
    ).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(
        json.dumps(payload).encode()
    ).rstrip(b"=").decode()
    sig_input = f"{header}.{body}"
    sig = hmac.new(JWT_SECRET.encode(), sig_input.encode(), "sha256").digest()
    signature = base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
    return f"{header}.{body}.{signature}"


def _jwt_decode(token: str) -> dict | None:
    """验证并解码 JWT token。"""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header, body, signature = parts
        # 验签
        sig_input = f"{header}.{body}"
        expected_sig = base64.urlsafe_b64encode(
            hmac.new(JWT_SECRET.encode(), sig_input.encode(), "sha256").digest()
        ).rstrip(b"=").decode()
        if not hmac.compare_digest(signature, expected_sig):
            return None
        # 解码 payload
        padding = 4 - len(body) % 4
        if padding != 4:
            body += "=" * padding
        payload = json.loads(base64.urlsafe_b64decode(body))
        # 检查过期
        if "exp" in payload:
            from datetime import datetime as dt
            if dt.fromisoformat(payload["exp"]) < dt.now():
                return None
        return payload
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 用户/租户 CRUD
# ---------------------------------------------------------------------------


def create_tenant(name: str, slug: str) -> int:
    """创建租户，返回 tenant_id。"""
    db = get_db()
    cursor = db.execute(
        "INSERT INTO tenants (name, slug) VALUES (?, ?)", (name, slug)
    )
    db.commit()
    # 初始化租户数据目录
    tenant_dir = DATA_ROOT / slug
    tenant_dir.mkdir(parents=True, exist_ok=True)
    return cursor.lastrowid


def create_user(
    username: str, password: str, tenant_id: int,
    role: str = "user", display_name: str = "",
) -> int:
    """创建用户，返回 user_id。"""
    db = get_db()
    pw_hash = _hash_password(password)
    cursor = db.execute(
        "INSERT INTO users (username, password_hash, tenant_id, role, display_name) "
        "VALUES (?, ?, ?, ?, ?)",
        (username, pw_hash, tenant_id, role, display_name),
    )
    db.commit()
    return cursor.lastrowid


def authenticate(username: str, password: str) -> dict | None:
    """验证用户名密码，成功返回 {token, user, tenant}。"""
    db = get_db()
    row = db.execute(
        "SELECT u.id, u.username, u.password_hash, u.role, u.display_name, "
        "t.id as tenant_id, t.name as tenant_name, t.slug as tenant_slug "
        "FROM users u JOIN tenants t ON u.tenant_id = t.id "
        "WHERE u.username = ?",
        (username,),
    ).fetchone()
    if not row:
        return None
    if not _verify_password(password, row["password_hash"]):
        return None

    exp = (datetime.now() + timedelta(hours=JWT_EXPIRE_HOURS)).isoformat()
    payload = {
        "user_id": row["id"],
        "username": row["username"],
        "tenant_slug": row["tenant_slug"],
        "role": row["role"],
        "exp": exp,
    }
    token = _jwt_encode(payload)
    return {
        "token": token,
        "user": {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
        },
        "tenant": {
            "id": row["tenant_id"],
            "name": row["tenant_name"],
            "slug": row["tenant_slug"],
        },
    }


def verify_token(token: str) -> dict | None:
    """验证 JWT token，返回 payload。"""
    return _jwt_decode(token)


def list_tenants() -> list[dict]:
    db = get_db()
    rows = db.execute("SELECT id, name, slug, created_at FROM tenants ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def list_users(tenant_id: int | None = None) -> list[dict]:
    db = get_db()
    if tenant_id:
        rows = db.execute(
            "SELECT u.id, u.username, u.display_name, u.role, t.name as tenant_name "
            "FROM users u JOIN tenants t ON u.tenant_id = t.id WHERE u.tenant_id = ?",
            (tenant_id,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT u.id, u.username, u.display_name, u.role, t.name as tenant_name "
            "FROM users u JOIN tenants t ON u.tenant_id = t.id",
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 初始化脚本：创建默认管理员
# ---------------------------------------------------------------------------


def ensure_admin():
    """确保默认管理员账户存在。"""
    db = get_db()
    admin = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()
    if admin:
        return
    tenant = db.execute("SELECT id FROM tenants WHERE slug=?", (DEFAULT_TENANT_SLUG,)).fetchone()
    if not tenant:
        return
    create_user("admin", "admin123", tenant["id"], role="admin", display_name="管理员")

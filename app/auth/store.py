"""主机账号、会话与店铺授权的 SQLite 存储。

独立于运行代次、索引库与业务 Git 快照：数据库固定位于
`config.DATA_ROOT / "remote-access" / "accounts.db"`，切换数据代次不影响登录。

只保存凭证的派生结果与摘要：
- 密码按随机盐 + 固定 PBKDF2 参数派生，不存明文
- 会话只存 token 的 SHA-256 摘要，原始 token 只出现在 Cookie 中
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import secrets
import sqlite3
import threading
from pathlib import Path

from .. import config

PASSWORD_ITERATIONS = 240_000
PASSWORD_ALGORITHM = "pbkdf2_sha256"
SESSION_DAYS = 365

ACCOUNTS_DDL = """
CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY,                   -- 账号 UUID，不复用
  username TEXT NOT NULL,                -- 展示名（保留大小写与原始写法）
  username_key TEXT NOT NULL UNIQUE,     -- casefold 后的唯一键
  role TEXT NOT NULL CHECK (role IN ('admin','operator','visitor')),
  shops_all INTEGER NOT NULL DEFAULT 0,  -- 1 = 全部店铺（动态包含以后新增）
  password_algorithm TEXT NOT NULL,
  password_iterations INTEGER NOT NULL,
  password_salt TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  credentials_changed_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,           -- 会话 token 的 SHA-256 摘要
  account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_account ON sessions(account_id);

CREATE TABLE IF NOT EXISTS account_shops (
  account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  shop_uid TEXT NOT NULL,                -- 店铺 sync_uid，避免改号后错配权限
  PRIMARY KEY (account_id, shop_uid)
);
"""


def accounts_path() -> Path:
    return config.DATA_ROOT / "remote-access" / "accounts.db"


def _now() -> str:
    return config.now_iso()


class AccountStore:
    """账号库访问：单一连接 + 互斥锁，全部写操作在同一事务内完成。"""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else accounts_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock, self._conn:
            self._conn.executescript(ACCOUNTS_DDL)

    # ---------- 连接与事务 ----------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _read(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    # ---------- 账号读取 ----------

    def list_accounts(self) -> list[sqlite3.Row]:
        return self._read("SELECT * FROM accounts ORDER BY created_at, id")

    def get_account(self, account_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM accounts WHERE id = ?", (account_id,))

    def get_by_username(self, username: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM accounts WHERE username_key = ?",
                         (username.strip().casefold(),))

    def shop_uids(self, account_id: str) -> list[str]:
        rows = self._read("SELECT shop_uid FROM account_shops WHERE account_id = ? ORDER BY shop_uid",
                          (account_id,))
        return [row["shop_uid"] for row in rows]

    # ---------- 账号写入 ----------

    @staticmethod
    def _derive(password: str, salt: str, iterations: int) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                   bytes.fromhex(salt), iterations).hex()

    def create_account(self, *, username: str, password: str, role: str,
                       shop_uids: list[str] | None = None, shops_all: bool = False) -> str:
        """创建账号；shop_uids 为空列表表示「指定集合且当前为空」。"""
        account_id = secrets.token_hex(16)
        salt = secrets.token_hex(16)
        digest = self._derive(password, salt, PASSWORD_ITERATIONS)
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO accounts (id, username, username_key, role, shops_all, "
                "password_algorithm, password_iterations, password_salt, password_hash, "
                "credentials_changed_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (account_id, username, username.casefold(), role, 1 if shops_all else 0,
                 PASSWORD_ALGORITHM, PASSWORD_ITERATIONS, salt, digest, now, now, now))
            if not shops_all:
                self._write_shops(account_id, shop_uids or [])
        return account_id

    def _write_shops(self, account_id: str, shop_uids: list[str]) -> None:
        self._conn.execute("DELETE FROM account_shops WHERE account_id = ?", (account_id,))
        for uid in dict.fromkeys(shop_uids):
            self._conn.execute(
                "INSERT OR IGNORE INTO account_shops (account_id, shop_uid) VALUES (?, ?)",
                (account_id, uid))

    def update_account(self, account_id: str, *, username: str | None = None,
                       role: str | None = None) -> bool:
        sets, params = [], []
        if username is not None:
            sets += ["username = ?", "username_key = ?"]
            params += [username, username.casefold()]
        if role is not None:
            sets.append("role = ?")
            params.append(role)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(_now())
        params.append(account_id)
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?", tuple(params))
        return cur.rowcount > 0

    def set_shops(self, account_id: str, shop_uids: list[str], shops_all: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE accounts SET shops_all = ?, updated_at = ? WHERE id = ?",
                (1 if shops_all else 0, _now(), account_id))
            self._write_shops(account_id, [] if shops_all else shop_uids)

    def delete_account(self, account_id: str) -> bool:
        """删除账号与其全部会话（同一事务）。"""
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        return cur.rowcount > 0

    def reset_password(self, account_id: str, password: str) -> bool:
        """重置密码并撤销该账号全部会话（同一事务）。"""
        salt = secrets.token_hex(16)
        digest = self._derive(password, salt, PASSWORD_ITERATIONS)
        now = _now()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE accounts SET password_algorithm = ?, password_iterations = ?, "
                "password_salt = ?, password_hash = ?, credentials_changed_at = ?, "
                "updated_at = ? WHERE id = ?",
                (PASSWORD_ALGORITHM, PASSWORD_ITERATIONS, salt, digest, now, now, account_id))
            if cur.rowcount > 0:
                self._conn.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))
        return cur.rowcount > 0

    # ---------- 登录 ----------

    def login_session(self, username: str, password: str) -> tuple[sqlite3.Row, str] | None:
        """校验用户名密码并在同一把锁内创建会话；凭据错误返回 None。

        读取账号、比对派生值与写入会话必须连续完成：若拆成两次调用，密码重置可能
        落在校验之后、建会话之前，让旧密码换到重置后新建且不会被本次重置撤销的会话。
        重置密码同样持有这把锁，因此两者严格串行。
        """
        key = (username or "").strip().casefold()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE username_key = ?", (key,)).fetchone()
            if row is None:
                return None
            expected = self._derive(password, row["password_salt"], row["password_iterations"])
            if not hmac.compare_digest(expected, row["password_hash"]):
                return None
            return row, self._insert_session(row["id"])

    # ---------- 会话 ----------

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _insert_session(self, account_id: str) -> str:
        """写入一条会话并返回原始 token；数据库只保存摘要。调用方须已持有锁。"""
        token = secrets.token_urlsafe(32)
        now = datetime.datetime.now().astimezone()
        expires = (now + datetime.timedelta(days=SESSION_DAYS)).isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO sessions (token_hash, account_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (self._digest(token), account_id, now.isoformat(), expires))
        return token

    def session_account(self, token: str) -> sqlite3.Row | None:
        """按 token 取有效会话对应的账号；过期会话视为无效并顺手清理。"""
        if not token:
            return None
        digest = self._digest(token)
        row = self._one(
            "SELECT s.expires_at, a.* FROM sessions s JOIN accounts a ON a.id = s.account_id "
            "WHERE s.token_hash = ?", (digest,))
        if row is None:
            return None
        # 解析比较而不是字符串比较：跨夏令时偏移变化时字符串序会误判
        try:
            expired = datetime.datetime.fromisoformat(row["expires_at"]) <= \
                datetime.datetime.now().astimezone()
        except ValueError:
            expired = True
        if expired:
            self.revoke_session(token)
            return None
        return row

    def revoke_session(self, token: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE token_hash = ?",
                               (self._digest(token),))

    def revoke_account_sessions(self, account_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))

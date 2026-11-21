"""SQLite persistence layer for Local Anti-Detect IP & Account Studio."""

from __future__ import annotations

import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REGION_DEFAULTS: dict[str, dict[str, str]] = {
    "CN": {"country_name": "中国大陆", "timezone": "Asia/Shanghai", "locale": "zh-CN"},
    "US": {"country_name": "美国", "timezone": "America/New_York", "locale": "en-US"},
    "CA": {"country_name": "加拿大", "timezone": "America/Toronto", "locale": "en-CA"},
    "UK": {"country_name": "英国", "timezone": "Europe/London", "locale": "en-GB"},
    "DE": {"country_name": "德国", "timezone": "Europe/Berlin", "locale": "de-DE"},
    "FR": {"country_name": "法国", "timezone": "Europe/Paris", "locale": "fr-FR"},
    "EU": {"country_name": "欧洲", "timezone": "Europe/Berlin", "locale": "en-GB"},
    "JP": {"country_name": "日本", "timezone": "Asia/Tokyo", "locale": "ja-JP"},
    "SG": {"country_name": "新加坡", "timezone": "Asia/Singapore", "locale": "en-SG"},
    "OTHER": {"country_name": "其他地区", "timezone": "UTC", "locale": "en-US"},
}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


class Database:
    """Thread-safe SQLite wrapper for proxies, accounts, settings, and launch logs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS proxies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    protocol TEXT NOT NULL DEFAULT 'socks5',
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    username TEXT DEFAULT '',
                    password TEXT DEFAULT '',
                    region TEXT NOT NULL DEFAULT 'OTHER',
                    country_name TEXT DEFAULT '',
                    city TEXT DEFAULT '',
                    exit_ip TEXT DEFAULT '',
                    timezone TEXT DEFAULT '',
                    locale TEXT DEFAULT '',
                    latency_ms INTEGER DEFAULT -1,
                    status TEXT NOT NULL DEFAULT 'untested',
                    last_checked_at TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    platform TEXT NOT NULL DEFAULT 'TikTok',
                    group_name TEXT NOT NULL DEFAULT '北美',
                    region TEXT NOT NULL DEFAULT 'US',
                    proxy_id INTEGER REFERENCES proxies(id) ON DELETE SET NULL,
                    strict_unique_ip INTEGER NOT NULL DEFAULT 1,
                    user_agent TEXT DEFAULT '',
                    screen_res TEXT NOT NULL DEFAULT '1440x900',
                    timezone TEXT DEFAULT '',
                    locale TEXT DEFAULT '',
                    webrtc_mode TEXT NOT NULL DEFAULT 'disable_non_proxied_udp',
                    fingerprint_seed TEXT NOT NULL,
                    profile_dir TEXT NOT NULL,
                    target_url TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_launched_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS launch_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
                    account_name TEXT NOT NULL,
                    proxy_id INTEGER,
                    proxy_label TEXT DEFAULT '',
                    exit_ip TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    message TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ------------------------------------------------------------------
    # Proxies
    # ------------------------------------------------------------------
    def list_proxies(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM accounts a WHERE a.proxy_id = p.id) AS bound_count
                FROM proxies p
                ORDER BY p.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_proxy(self, proxy_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM proxies WHERE id = ?", (proxy_id,)).fetchone()
            return dict(row) if row else None

    def create_proxy(self, data: dict[str, Any]) -> int:
        region = (data.get("region") or "OTHER").upper()
        defaults = REGION_DEFAULTS.get(region, REGION_DEFAULTS["OTHER"])
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO proxies(
                    name, protocol, host, port, username, password,
                    region, country_name, city, exit_ip, timezone, locale,
                    latency_ms, status, last_checked_at, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("name") or f"{data['host']}:{data['port']}",
                    (data.get("protocol") or "socks5").lower(),
                    data["host"].strip(),
                    int(data["port"]),
                    data.get("username", ""),
                    data.get("password", ""),
                    region,
                    data.get("country_name") or defaults["country_name"],
                    data.get("city", ""),
                    data.get("exit_ip", ""),
                    data.get("timezone") or defaults["timezone"],
                    data.get("locale") or defaults["locale"],
                    int(data.get("latency_ms", -1)),
                    data.get("status", "untested"),
                    data.get("last_checked_at", ""),
                    data.get("notes", ""),
                    now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def update_proxy(self, proxy_id: int, data: dict[str, Any]) -> bool:
        allowed = {
            "name", "protocol", "host", "port", "username", "password",
            "region", "country_name", "city", "exit_ip", "timezone",
            "locale", "latency_ms", "status", "last_checked_at", "notes",
        }
        fields = {k: v for k, v in data.items() if k in allowed}
        if not fields:
            return False
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [proxy_id]
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE proxies SET {assignments} WHERE id = ?", values)
            return cur.rowcount > 0

    def delete_proxy(self, proxy_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM proxies WHERE id = ?", (proxy_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def list_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.*,
                       p.name AS proxy_name,
                       p.protocol AS proxy_protocol,
                       p.host AS proxy_host,
                       p.port AS proxy_port,
                       p.exit_ip AS proxy_exit_ip,
                       p.region AS proxy_region,
                       p.status AS proxy_status,
                       p.latency_ms AS proxy_latency_ms
                FROM accounts a
                LEFT JOIN proxies p ON a.proxy_id = p.id
                ORDER BY a.id DESC
                """
            ).fetchall()
            accounts = [dict(r) for r in rows]

        # Flag IP sharing conflicts on the same platform
        seen: dict[tuple[int, str], list[int]] = {}
        for acc in accounts:
            if acc["proxy_id"]:
                key = (acc["proxy_id"], acc["platform"].strip().lower())
                seen.setdefault(key, []).append(acc["id"])
        for acc in accounts:
            if acc["proxy_id"]:
                key = (acc["proxy_id"], acc["platform"].strip().lower())
                acc["ip_conflict"] = len(seen.get(key, [])) > 1
            else:
                acc["ip_conflict"] = False
        return accounts

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return dict(row) if row else None

    def create_account(self, data: dict[str, Any], profiles_root: Path) -> int:
        region = (data.get("region") or "US").upper()
        defaults = REGION_DEFAULTS.get(region, REGION_DEFAULTS["OTHER"])
        seed = data.get("fingerprint_seed") or uuid.uuid4().hex[:16]
        temp_dir_name = f"profile_{uuid.uuid4().hex[:10]}"
        profile_dir = str((profiles_root / temp_dir_name).resolve())
        os.makedirs(profile_dir, exist_ok=True)

        proxy_id = data.get("proxy_id")
        if proxy_id in ("", None, 0, "0"):
            proxy_id = None
        else:
            proxy_id = int(proxy_id)

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO accounts(
                    name, platform, group_name, region, proxy_id,
                    strict_unique_ip, user_agent, screen_res, timezone, locale,
                    webrtc_mode, fingerprint_seed, profile_dir, target_url,
                    notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["name"].strip(),
                    data.get("platform") or "TikTok",
                    data.get("group_name") or defaults["country_name"],
                    region,
                    proxy_id,
                    1 if data.get("strict_unique_ip", True) else 0,
                    data.get("user_agent", ""),
                    data.get("screen_res") or "1440x900",
                    data.get("timezone") or defaults["timezone"],
                    data.get("locale") or defaults["locale"],
                    data.get("webrtc_mode") or "disable_non_proxied_udp",
                    seed,
                    profile_dir,
                    data.get("target_url", ""),
                    data.get("notes", ""),
                    now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def update_account(self, account_id: int, data: dict[str, Any]) -> bool:
        allowed = {
            "name", "platform", "group_name", "region", "proxy_id",
            "strict_unique_ip", "user_agent", "screen_res", "timezone",
            "locale", "webrtc_mode", "target_url", "notes", "last_launched_at",
        }
        fields: dict[str, Any] = {}
        for k, v in data.items():
            if k not in allowed:
                continue
            if k == "proxy_id":
                fields[k] = None if v in ("", None, 0, "0") else int(v)
            elif k == "strict_unique_ip":
                fields[k] = 1 if v else 0
            else:
                fields[k] = v
        if not fields:
            return False
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [account_id]
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE accounts SET {assignments} WHERE id = ?", values)
            return cur.rowcount > 0

    def delete_account(self, account_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            return cur.rowcount > 0

    def auto_match_proxies(self) -> dict[str, Any]:
        """Bind unbound accounts to unused active/untested proxies in the same region."""
        proxies = self.list_proxies()
        accounts = self.list_accounts()

        used_by_platform: dict[str, set[int]] = {}
        for acc in accounts:
            if acc["proxy_id"]:
                plat = acc["platform"].strip().lower()
                used_by_platform.setdefault(plat, set()).add(acc["proxy_id"])

        matched = 0
        unmatched = 0
        details: list[dict[str, Any]] = []

        for acc in accounts:
            if acc["proxy_id"]:
                continue
            plat = acc["platform"].strip().lower()
            region = acc["region"].upper()
            used_ids = used_by_platform.setdefault(plat, set())

            # Prefer active proxy in same region not used by same platform
            candidates = [
                p for p in proxies
                if p["id"] not in used_ids
                and (p["region"].upper() == region or (region == "EU" and p["region"].upper() in {"UK", "DE", "FR", "EU"}))
                and p["status"] != "error"
            ]
            # Sort active first, then lowest bound_count, then lowest latency
            candidates.sort(
                key=lambda p: (
                    0 if p["status"] == "active" else 1,
                    p.get("bound_count", 0),
                    p["latency_ms"] if p["latency_ms"] >= 0 else 99999,
                )
            )
            if candidates:
                chosen = candidates[0]
                update_fields: dict[str, Any] = {"proxy_id": chosen["id"]}
                if chosen.get("timezone"):
                    update_fields["timezone"] = chosen["timezone"]
                if chosen.get("locale"):
                    update_fields["locale"] = chosen["locale"]
                self.update_account(acc["id"], update_fields)
                used_ids.add(chosen["id"])
                matched += 1
                details.append({"account_id": acc["id"], "account_name": acc["name"], "proxy_id": chosen["id"], "proxy_name": chosen["name"]})
            else:
                unmatched += 1

        return {"matched": matched, "unmatched": unmatched, "details": details}

    # ------------------------------------------------------------------
    # Launch logs
    # ------------------------------------------------------------------
    def add_launch_log(
        self,
        account_id: int | None,
        account_name: str,
        proxy_id: int | None,
        proxy_label: str,
        exit_ip: str,
        status: str,
        message: str,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO launch_logs(account_id, account_name, proxy_id, proxy_label, exit_ip, status, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, account_name, proxy_id, proxy_label, exit_ip, status, message, now_iso()),
            )
            return int(cur.lastrowid)

    def list_launch_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM launch_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Export / Import
    # ------------------------------------------------------------------
    def export_all(self) -> dict[str, Any]:
        return {
            "exported_at": now_iso(),
            "proxies": self.list_proxies(),
            "accounts": self.list_accounts(),
        }

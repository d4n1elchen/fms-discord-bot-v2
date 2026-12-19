from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


DEFAULT_THRESHOLDS = (50, 10)
DEFAULT_REMIND_DAYS = (7, 3, 1)
DEFAULT_TIMEZONE = "Asia/Taipei"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bot_cursor (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_configs (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
    notify_new_item INTEGER NOT NULL DEFAULT 1,
    notify_new_collection INTEGER NOT NULL DEFAULT 1,
    notify_sold_out INTEGER NOT NULL DEFAULT 1,
    notify_restock INTEGER NOT NULL DEFAULT 1,
    notify_low_stock INTEGER NOT NULL DEFAULT 1,
    low_stock_thresholds TEXT NOT NULL DEFAULT '[50, 10]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_low_stock_state (
    channel_id INTEGER NOT NULL,
    variant_id INTEGER NOT NULL,
    last_alerted_threshold INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, variant_id)
);

CREATE TABLE IF NOT EXISTS user_prefs (
    user_id INTEGER PRIMARY KEY,
    timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
    remind_days TEXT NOT NULL DEFAULT '[7, 3, 1]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_subscriptions (
    user_id INTEGER NOT NULL,
    sub_type TEXT NOT NULL CHECK(sub_type IN ('item', 'vendor', 'all')),
    target TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, sub_type, target)
);

CREATE TABLE IF NOT EXISTS preorder_alerts_sent (
    user_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    days_before INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (user_id, item_id, days_before)
);

CREATE TABLE IF NOT EXISTS pending_channel_requests (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    guild_name TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    requester_id INTEGER NOT NULL,
    requester_name TEXT NOT NULL,
    low_stock_thresholds TEXT NOT NULL DEFAULT '[50, 10]',
    requested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_item_messages (
    channel_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    card_type TEXT NOT NULL,
    variant_id INTEGER,
    threshold INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_subs_type_target ON user_subscriptions(sub_type, target);
"""


def normalize_thresholds(values: list[int] | tuple[int, ...]) -> tuple[int, ...]:
    cleaned = sorted({int(v) for v in values if int(v) > 0}, reverse=True)
    return tuple(cleaned)


def normalize_remind_days(values: list[int] | tuple[int, ...]) -> tuple[int, ...]:
    cleaned = sorted({int(v) for v in values if int(v) > 0}, reverse=True)
    return tuple(cleaned)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ChannelConfig:
    channel_id: int
    guild_id: int
    timezone: str
    notify_new_item: bool
    notify_new_collection: bool
    notify_sold_out: bool
    notify_restock: bool
    notify_low_stock: bool
    low_stock_thresholds: tuple[int, ...]


@dataclass(frozen=True)
class UserPrefs:
    user_id: int
    timezone: str
    remind_days: tuple[int, ...]


@dataclass(frozen=True)
class UserSubscription:
    user_id: int
    sub_type: str  # 'item' | 'vendor' | 'all'
    target: str    # str(item_id) | vendor_name | '*'


@dataclass(frozen=True)
class PendingChannelRequest:
    channel_id: int
    guild_id: int
    guild_name: str
    channel_name: str
    requester_id: int
    requester_name: str
    low_stock_thresholds: tuple[int, ...]
    requested_at: str


@dataclass(frozen=True)
class TrackedItemMessage:
    channel_id: int
    item_id: int
    message_id: int
    card_type: str  # 'new_item' | 'low_stock' | 'restock' | 'sold_out'
    variant_id: int | None
    threshold: int | None
    updated_at: str


class BotStateDB:
    """Single-writer SQLite store for Discord bot configs, subscriptions, and alert state."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(channel_configs)").fetchall()
            }
            if "notify_new_collection" not in cols:
                conn.execute(
                    "ALTER TABLE channel_configs ADD COLUMN notify_new_collection INTEGER NOT NULL DEFAULT 1"
                )

    # --- Event cursor ---

    def get_cursor(self, key: str = "last_event_id") -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM bot_cursor WHERE key = ?", (key,)
            ).fetchone()
            return int(row["value"]) if row else None

    def set_cursor(self, value: int, key: str = "last_event_id") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_cursor (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, int(value)),
            )

    # --- Generic string metadata ---

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM bot_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def delete_meta(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM bot_meta WHERE key = ?", (key,))

    # --- Channel configs ---

    def _row_to_channel(self, r: sqlite3.Row) -> ChannelConfig:
        thresholds = normalize_thresholds(json.loads(r["low_stock_thresholds"]))
        return ChannelConfig(
            channel_id=int(r["channel_id"]),
            guild_id=int(r["guild_id"]),
            timezone=str(r["timezone"]),
            notify_new_item=bool(r["notify_new_item"]),
            notify_new_collection=bool(r["notify_new_collection"]),
            notify_sold_out=bool(r["notify_sold_out"]),
            notify_restock=bool(r["notify_restock"]),
            notify_low_stock=bool(r["notify_low_stock"]),
            low_stock_thresholds=thresholds,
        )

    def upsert_channel(
        self,
        channel_id: int,
        guild_id: int,
        *,
        timezone: str = DEFAULT_TIMEZONE,
        thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS,
        notify_new_item: bool = True,
        notify_new_collection: bool = True,
        notify_sold_out: bool = True,
        notify_restock: bool = True,
        notify_low_stock: bool = True,
    ) -> ChannelConfig:
        norm_t = normalize_thresholds(thresholds)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_configs (
                    channel_id, guild_id, timezone,
                    notify_new_item, notify_new_collection, notify_sold_out, notify_restock, notify_low_stock,
                    low_stock_thresholds, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id = excluded.guild_id,
                    timezone = excluded.timezone,
                    notify_new_item = excluded.notify_new_item,
                    notify_new_collection = excluded.notify_new_collection,
                    notify_sold_out = excluded.notify_sold_out,
                    notify_restock = excluded.notify_restock,
                    notify_low_stock = excluded.notify_low_stock,
                    low_stock_thresholds = excluded.low_stock_thresholds,
                    updated_at = excluded.updated_at
                """,
                (
                    channel_id,
                    guild_id,
                    timezone,
                    int(notify_new_item),
                    int(notify_new_collection),
                    int(notify_sold_out),
                    int(notify_restock),
                    int(notify_low_stock),
                    json.dumps(list(norm_t)),
                    _now_iso(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM channel_configs WHERE channel_id = ?", (channel_id,)
            ).fetchone()
        return self._row_to_channel(row)

    def get_channel(self, channel_id: int) -> ChannelConfig | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM channel_configs WHERE channel_id = ?", (channel_id,)
            ).fetchone()
        return self._row_to_channel(row) if row else None

    def list_channels(self) -> list[ChannelConfig]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM channel_configs ORDER BY channel_id").fetchall()
        return [self._row_to_channel(r) for r in rows]

    def remove_channel(self, channel_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM channel_configs WHERE channel_id = ?", (channel_id,)
            )
            conn.execute(
                "DELETE FROM channel_low_stock_state WHERE channel_id = ?", (channel_id,)
            )
            return cur.rowcount > 0

    # --- Low stock alert state ---

    def get_low_stock_state(self, channel_id: int, variant_id: int) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT last_alerted_threshold FROM channel_low_stock_state
                WHERE channel_id = ? AND variant_id = ?
                """,
                (channel_id, variant_id),
            ).fetchone()
        return int(row["last_alerted_threshold"]) if row else None

    def set_low_stock_state(self, channel_id: int, variant_id: int, threshold: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_low_stock_state (
                    channel_id, variant_id, last_alerted_threshold, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(channel_id, variant_id) DO UPDATE SET
                    last_alerted_threshold = excluded.last_alerted_threshold,
                    updated_at = excluded.updated_at
                """,
                (channel_id, variant_id, int(threshold), _now_iso()),
            )

    def clear_low_stock_state(self, channel_id: int, variant_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM channel_low_stock_state WHERE channel_id = ? AND variant_id = ?",
                (channel_id, variant_id),
            )

    # --- User preferences ---

    def get_user_prefs(self, user_id: int) -> UserPrefs:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_prefs WHERE user_id = ?", (user_id,)
            ).fetchone()
        if not row:
            return UserPrefs(
                user_id=user_id,
                timezone=DEFAULT_TIMEZONE,
                remind_days=DEFAULT_REMIND_DAYS,
            )
        return UserPrefs(
            user_id=user_id,
            timezone=str(row["timezone"]),
            remind_days=normalize_remind_days(json.loads(row["remind_days"])),
        )

    def upsert_user_prefs(
        self,
        user_id: int,
        *,
        timezone: str | None = None,
        remind_days: tuple[int, ...] | None = None,
    ) -> UserPrefs:
        current = self.get_user_prefs(user_id)
        tz = timezone if timezone is not None else current.timezone
        days = (
            normalize_remind_days(remind_days)
            if remind_days is not None
            else current.remind_days
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_prefs (user_id, timezone, remind_days, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    timezone = excluded.timezone,
                    remind_days = excluded.remind_days,
                    updated_at = excluded.updated_at
                """,
                (user_id, tz, json.dumps(list(days)), _now_iso()),
            )
        return UserPrefs(user_id=user_id, timezone=tz, remind_days=days)

    # --- Subscriptions ---

    def add_subscription(self, user_id: int, sub_type: str, target: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO user_subscriptions (user_id, sub_type, target, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, sub_type, target, _now_iso()),
            )
            return cur.rowcount > 0

    def remove_subscription(self, user_id: int, sub_type: str, target: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM user_subscriptions
                WHERE user_id = ? AND sub_type = ? AND target = ?
                """,
                (user_id, sub_type, target),
            )
            return cur.rowcount > 0

    def toggle_subscription(self, user_id: int, sub_type: str, target: str) -> bool:
        """Toggle subscription; returns True if now subscribed, False if unsubscribed."""
        if self.add_subscription(user_id, sub_type, target):
            return True
        self.remove_subscription(user_id, sub_type, target)
        return False

    def list_user_subscriptions(self, user_id: int) -> list[UserSubscription]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT user_id, sub_type, target FROM user_subscriptions
                WHERE user_id = ?
                ORDER BY sub_type, target
                """,
                (user_id,),
            ).fetchall()
        return [
            UserSubscription(
                user_id=int(r["user_id"]),
                sub_type=str(r["sub_type"]),
                target=str(r["target"]),
            )
            for r in rows
        ]

    def list_all_subscriptions(self) -> list[UserSubscription]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, sub_type, target FROM user_subscriptions"
            ).fetchall()
        return [
            UserSubscription(
                user_id=int(r["user_id"]),
                sub_type=str(r["sub_type"]),
                target=str(r["target"]),
            )
            for r in rows
        ]

    # --- Preorder DM deduplication ---

    def was_preorder_alert_sent(
        self, user_id: int, item_id: int, days_before: int
    ) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM preorder_alerts_sent
                WHERE user_id = ? AND item_id = ? AND days_before = ?
                """,
                (user_id, item_id, days_before),
            ).fetchone()
        return row is not None

    def mark_preorder_alert_sent(
        self, user_id: int, item_id: int, days_before: int
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO preorder_alerts_sent (user_id, item_id, days_before, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, item_id, days_before, _now_iso()),
            )

    # --- Subscription stats ---

    def get_subscription_stats(self) -> tuple[int, int]:
        """Return (unique_subscriber_count, total_subscription_count)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT user_id) AS users, COUNT(*) AS total FROM user_subscriptions"
            ).fetchone()
        return int(row["users"]), int(row["total"])

    # --- Pending channel approval requests ---

    def _row_to_pending(self, r: sqlite3.Row) -> PendingChannelRequest:
        return PendingChannelRequest(
            channel_id=int(r["channel_id"]),
            guild_id=int(r["guild_id"]),
            guild_name=str(r["guild_name"]),
            channel_name=str(r["channel_name"]),
            requester_id=int(r["requester_id"]),
            requester_name=str(r["requester_name"]),
            low_stock_thresholds=normalize_thresholds(
                json.loads(r["low_stock_thresholds"])
            ),
            requested_at=str(r["requested_at"]),
        )

    def upsert_pending_channel_request(
        self,
        *,
        channel_id: int,
        guild_id: int,
        guild_name: str,
        channel_name: str,
        requester_id: int,
        requester_name: str,
        thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS,
    ) -> PendingChannelRequest:
        norm_t = normalize_thresholds(thresholds)
        now_iso = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pending_channel_requests (
                    channel_id, guild_id, guild_name, channel_name,
                    requester_id, requester_name, low_stock_thresholds, requested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id = excluded.guild_id,
                    guild_name = excluded.guild_name,
                    channel_name = excluded.channel_name,
                    requester_id = excluded.requester_id,
                    requester_name = excluded.requester_name,
                    low_stock_thresholds = excluded.low_stock_thresholds,
                    requested_at = excluded.requested_at
                """,
                (
                    channel_id,
                    guild_id,
                    guild_name,
                    channel_name,
                    requester_id,
                    requester_name,
                    json.dumps(list(norm_t)),
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM pending_channel_requests WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        return self._row_to_pending(row)

    def get_pending_channel_request(
        self, channel_id: int
    ) -> PendingChannelRequest | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_channel_requests WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        return self._row_to_pending(row) if row else None

    def list_pending_channel_requests(self) -> list[PendingChannelRequest]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_channel_requests ORDER BY requested_at ASC"
            ).fetchall()
        return [self._row_to_pending(r) for r in rows]

    def delete_pending_channel_request(self, channel_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM pending_channel_requests WHERE channel_id = ?",
                (channel_id,),
            )
            return cur.rowcount > 0

    # --- Latest posted item card tracking (for live stock edits) ---

    def upsert_tracked_message(
        self,
        *,
        channel_id: int,
        item_id: int,
        message_id: int,
        card_type: str,
        variant_id: int | None = None,
        threshold: int | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_item_messages (
                    channel_id, item_id, message_id, card_type, variant_id, threshold, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, item_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    card_type = excluded.card_type,
                    variant_id = excluded.variant_id,
                    threshold = excluded.threshold,
                    updated_at = excluded.updated_at
                """,
                (
                    channel_id,
                    item_id,
                    message_id,
                    card_type,
                    variant_id,
                    threshold,
                    _now_iso(),
                ),
            )

    def get_tracked_message(
        self, channel_id: int, item_id: int
    ) -> TrackedItemMessage | None:
        with self._connect() as conn:
            r = conn.execute(
                """
                SELECT channel_id, item_id, message_id, card_type, variant_id, threshold, updated_at
                FROM channel_item_messages
                WHERE channel_id = ? AND item_id = ?
                """,
                (channel_id, item_id),
            ).fetchone()
        if not r:
            return None
        return TrackedItemMessage(
            channel_id=int(r["channel_id"]),
            item_id=int(r["item_id"]),
            message_id=int(r["message_id"]),
            card_type=str(r["card_type"]),
            variant_id=int(r["variant_id"]) if r["variant_id"] is not None else None,
            threshold=int(r["threshold"]) if r["threshold"] is not None else None,
            updated_at=str(r["updated_at"]),
        )

    def delete_tracked_message(self, channel_id: int, item_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM channel_item_messages WHERE channel_id = ? AND item_id = ?",
                (channel_id, item_id),
            )

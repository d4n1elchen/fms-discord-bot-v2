from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .vendors import (
    filter_categories_with_aliases,
    filter_vendors_with_aliases,
    resolve_category_alias,
    resolve_vendor_alias,
    vendor_matches,
)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class CatalogVariant:
    id: int
    item_id: int
    name: str
    price: str
    available: bool
    quantity: int


@dataclass(frozen=True)
class CatalogItem:
    id: int
    title: str
    vendor: str
    link: str
    product_type: str
    image_url: str | None
    published_at: datetime
    preorder_start: datetime | None
    preorder_end: datetime | None
    variants: tuple[CatalogVariant, ...] = ()


@dataclass(frozen=True)
class CatalogCollection:
    id: int
    handle: str
    title: str
    link: str
    image_url: str | None
    products_count: int
    published_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CatalogEvent:
    id: int
    sync_run_id: int
    event_type: str
    item_id: int
    variant_id: int | None
    old_available: bool | None
    new_available: bool | None
    old_quantity: int | None
    new_quantity: int | None
    created_at: datetime


@dataclass(frozen=True)
class SyncRunInfo:
    id: int
    started_at: datetime
    finished_at: datetime | None
    item_count: int
    variant_count: int
    event_count: int
    status: str
    error_message: str | None


@dataclass(frozen=True)
class CatalogStatus:
    active_items: int
    active_variants: int
    active_preorders: int
    latest_run: SyncRunInfo | None
    last_ok_run: SyncRunInfo | None


class CatalogReader:
    """Read-only accessor for catalog.db produced by fms-sync."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def exists(self) -> bool:
        return self.db_path.exists()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _row_to_item(
        self, row: sqlite3.Row, variants: tuple[CatalogVariant, ...] = ()
    ) -> CatalogItem:
        return CatalogItem(
            id=int(row["id"]),
            title=str(row["title"]),
            vendor=str(row["vendor"]),
            link=str(row["link"]),
            product_type=str(row["product_type"]),
            image_url=row["image_url"],
            published_at=_parse_iso(row["published_at"]) or datetime.now(timezone.utc),
            preorder_start=_parse_iso(row["preorder_start"]),
            preorder_end=_parse_iso(row["preorder_end"]),
            variants=variants,
        )

    def _fetch_variants_by_item(
        self, conn: sqlite3.Connection, item_ids: list[int]
    ) -> dict[int, list[CatalogVariant]]:
        if not item_ids:
            return {}
        placeholders = ",".join("?" for _ in item_ids)
        rows = conn.execute(
            f"""
            SELECT id, item_id, name, price, available, quantity
            FROM variants
            WHERE item_id IN ({placeholders}) AND is_active = 1
            ORDER BY id
            """,
            item_ids,
        ).fetchall()
        grouped: dict[int, list[CatalogVariant]] = {}
        for r in rows:
            v = CatalogVariant(
                id=int(r["id"]),
                item_id=int(r["item_id"]),
                name=str(r["name"]),
                price=str(r["price"]),
                available=bool(r["available"]),
                quantity=int(r["quantity"]),
            )
            grouped.setdefault(v.item_id, []).append(v)
        return grouped

    def get_latest_event_id(self) -> int:
        if not self.exists():
            return 0
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(id) AS max_id FROM catalog_events").fetchone()
            return int(row["max_id"]) if row and row["max_id"] is not None else 0

    def fetch_events_after(self, last_event_id: int, limit: int = 200) -> list[CatalogEvent]:
        if not self.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, sync_run_id, event_type, item_id, variant_id,
                       old_available, new_available, old_quantity, new_quantity, created_at
                FROM catalog_events
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (last_event_id, limit),
            ).fetchall()
        return [
            CatalogEvent(
                id=int(r["id"]),
                sync_run_id=int(r["sync_run_id"]),
                event_type=str(r["event_type"]),
                item_id=int(r["item_id"]),
                variant_id=int(r["variant_id"]) if r["variant_id"] is not None else None,
                old_available=(
                    bool(r["old_available"]) if r["old_available"] is not None else None
                ),
                new_available=(
                    bool(r["new_available"]) if r["new_available"] is not None else None
                ),
                old_quantity=(
                    int(r["old_quantity"]) if r["old_quantity"] is not None else None
                ),
                new_quantity=(
                    int(r["new_quantity"]) if r["new_quantity"] is not None else None
                ),
                created_at=_parse_iso(r["created_at"]) or datetime.now(timezone.utc),
            )
            for r in rows
        ]

    def get_random_available_item(self) -> CatalogItem | None:
        """Return a random active item that has at least one available variant."""
        if not self.exists():
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT i.* FROM items i
                WHERE i.is_active = 1
                  AND EXISTS (
                      SELECT 1 FROM variants v
                      WHERE v.item_id = i.id AND v.is_active = 1 AND v.available = 1
                  )
                ORDER BY RANDOM()
                LIMIT 1
                """
            ).fetchone()
            if not row:
                return None
            item_id = int(row["id"])
            variants = self._fetch_variants_by_item(conn, [item_id]).get(item_id, [])
            return self._row_to_item(row, tuple(variants))

    def get_collection(self, collection_id: int) -> CatalogCollection | None:
        if not self.exists():
            return None
        try:
            with self._connect() as conn:
                r = conn.execute(
                    """
                    SELECT id, handle, title, link, image_url, products_count, published_at, updated_at
                    FROM collections
                    WHERE id = ?
                    """,
                    (collection_id,),
                ).fetchone()
                if not r:
                    return None
                image_url = r["image_url"]
                if not image_url and r["title"]:
                    fallback = conn.execute(
                        """
                        SELECT image_url FROM items
                        WHERE is_active = 1 AND image_url IS NOT NULL AND title LIKE ?
                        ORDER BY published_at DESC
                        LIMIT 1
                        """,
                        (f"%{r['title']}%",),
                    ).fetchone()
                    if fallback:
                        image_url = fallback["image_url"]
        except sqlite3.OperationalError:
            return None
        return CatalogCollection(
            id=int(r["id"]),
            handle=str(r["handle"]),
            title=str(r["title"]),
            link=str(r["link"]),
            image_url=image_url,
            products_count=int(r["products_count"]),
            published_at=_parse_iso(r["published_at"]) or datetime.now(timezone.utc),
            updated_at=_parse_iso(r["updated_at"]) or datetime.now(timezone.utc),
        )

    def get_item(self, item_id: int) -> CatalogItem | None:
        if not self.exists():
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            if not row:
                return None
            variants = self._fetch_variants_by_item(conn, [item_id]).get(item_id, [])
            return self._row_to_item(row, tuple(variants))

    def get_variant(self, variant_id: int) -> CatalogVariant | None:
        if not self.exists():
            return None
        with self._connect() as conn:
            r = conn.execute(
                "SELECT id, item_id, name, price, available, quantity FROM variants WHERE id = ?",
                (variant_id,),
            ).fetchone()
            if not r:
                return None
            return CatalogVariant(
                id=int(r["id"]),
                item_id=int(r["item_id"]),
                name=str(r["name"]),
                price=str(r["price"]),
                available=bool(r["available"]),
                quantity=int(r["quantity"]),
            )

    def search_items(
        self, query: str, *, preorder_only: bool = False, limit: int = 10
    ) -> list[CatalogItem]:
        if not self.exists():
            return []
        q = query.strip()
        resolved = resolve_vendor_alias(q)
        like = f"%{q}%"
        like_resolved = f"%{resolved}%"
        where = "is_active = 1 AND (title LIKE ? OR vendor LIKE ? OR title LIKE ? OR vendor LIKE ?)"
        params: list[object] = [like, like, like_resolved, like_resolved]
        if preorder_only:
            now_iso = datetime.now(timezone.utc).isoformat()
            where += " AND preorder_end IS NOT NULL AND preorder_end > ?"
            params.append(now_iso)
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM items
                WHERE {where}
                ORDER BY published_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            vmap = self._fetch_variants_by_item(conn, ids)
            return [self._row_to_item(r, tuple(vmap.get(int(r["id"]), []))) for r in rows]

    def list_active_preorders(
        self, *, vendor: str | None = None, now: datetime | None = None, limit: int = 100
    ) -> list[CatalogItem]:
        if not self.exists():
            return []
        now_iso = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM items
                WHERE is_active = 1 AND preorder_end IS NOT NULL AND preorder_end > ?
                ORDER BY preorder_end ASC
                """,
                (now_iso,),
            ).fetchall()
            if vendor:
                rows = [r for r in rows if vendor_matches(vendor, str(r["vendor"]))]
            rows = rows[:limit]
            ids = [int(r["id"]) for r in rows]
            vmap = self._fetch_variants_by_item(conn, ids)
            return [self._row_to_item(r, tuple(vmap.get(int(r["id"]), []))) for r in rows]

    def list_low_stock(
        self,
        *,
        vendor: str | None = None,
        threshold: int = 50,
        limit: int = 25,
    ) -> tuple[list[tuple[CatalogItem, CatalogVariant]], int]:
        """Return (rows[:limit], total_count) of available variants with 0 < quantity <= threshold."""
        if not self.exists():
            return [], 0
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    i.id AS i_id, i.title, i.vendor, i.link, i.product_type,
                    i.image_url, i.published_at, i.preorder_start, i.preorder_end,
                    v.id AS v_id, v.name AS v_name, v.price AS v_price,
                    v.available AS v_available, v.quantity AS v_quantity
                FROM variants v
                JOIN items i ON i.id = v.item_id
                WHERE i.is_active = 1
                  AND v.is_active = 1
                  AND v.available = 1
                  AND v.quantity > 0
                  AND v.quantity <= ?
                ORDER BY v.quantity ASC, i.published_at DESC
                """,
                (int(threshold),),
            ).fetchall()

        vendor_filter = vendor.strip() if vendor else ""
        if vendor_filter.casefold() == "all":
            vendor_filter = ""

        matched: list[tuple[CatalogItem, CatalogVariant]] = []
        for r in rows:
            item_vendor = str(r["vendor"])
            if vendor_filter and not vendor_matches(vendor_filter, item_vendor):
                continue
            item = CatalogItem(
                id=int(r["i_id"]),
                title=str(r["title"]),
                vendor=item_vendor,
                link=str(r["link"]),
                product_type=str(r["product_type"]),
                image_url=r["image_url"],
                published_at=_parse_iso(r["published_at"]) or datetime.now(timezone.utc),
                preorder_start=_parse_iso(r["preorder_start"]),
                preorder_end=_parse_iso(r["preorder_end"]),
            )
            variant = CatalogVariant(
                id=int(r["v_id"]),
                item_id=item.id,
                name=str(r["v_name"]),
                price=str(r["v_price"]),
                available=bool(r["v_available"]),
                quantity=int(r["v_quantity"]),
            )
            matched.append((item, variant))

        return matched[:limit], len(matched)

    def browse_items(
        self,
        *,
        query: str | None = None,
        vendor: str | None = None,
        category: str | None = None,
        available_only: bool = False,
        limit: int = 25,
    ) -> tuple[list[CatalogItem], int]:
        """Flexible search/browse by optional keyword, vendor (with aliases/groups), category (with aliases), and availability."""
        if not self.exists():
            return [], 0

        clauses = ["is_active = 1"]
        params: list[object] = []

        if query and query.strip():
            q = query.strip()
            resolved_v = resolve_vendor_alias(q)
            resolved_c = resolve_category_alias(q)
            clauses.append(
                "(title LIKE ? OR vendor LIKE ? OR product_type LIKE ? OR vendor LIKE ? OR product_type LIKE ?)"
            )
            params.extend(
                [f"%{q}%", f"%{q}%", f"%{q}%", f"%{resolved_v}%", f"%{resolved_c}%"]
            )

        if category and category.strip():
            resolved_cat = resolve_category_alias(category)
            clauses.append("product_type = ?")
            params.append(resolved_cat)

        if available_only:
            clauses.append(
                "EXISTS (SELECT 1 FROM variants v WHERE v.item_id = items.id AND v.is_active = 1 AND v.available = 1)"
            )

        where = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM items WHERE {where} ORDER BY published_at DESC",
                params,
            ).fetchall()

            vendor_filter = vendor.strip() if vendor else ""
            if vendor_filter.casefold() == "all":
                vendor_filter = ""
            if vendor_filter:
                rows = [r for r in rows if vendor_matches(vendor_filter, str(r["vendor"]))]

            total = len(rows)
            sliced = rows[:limit]
            ids = [int(r["id"]) for r in sliced]
            vmap = self._fetch_variants_by_item(conn, ids)
            items = [
                self._row_to_item(r, tuple(vmap.get(int(r["id"]), [])))
                for r in sliced
            ]
        return items, total

    def list_categories(self, query: str = "", limit: int = 25) -> list[str]:
        if not self.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT product_type, COUNT(*) AS cnt FROM items
                WHERE is_active = 1 AND product_type != ''
                GROUP BY product_type
                ORDER BY cnt DESC, product_type ASC
                """
            ).fetchall()
        all_cats = [str(r["product_type"]) for r in rows]
        return filter_categories_with_aliases(all_cats, query, limit=limit)

    def list_vendors_with_counts(self) -> list[tuple[str, int]]:
        if not self.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT vendor, COUNT(*) AS cnt FROM items
                WHERE is_active = 1
                GROUP BY vendor
                ORDER BY cnt DESC, vendor ASC
                """
            ).fetchall()
        return [(str(r["vendor"]), int(r["cnt"])) for r in rows]

    def list_vendors(self, query: str = "", limit: int = 25) -> list[str]:
        all_vendors = [v for v, _ in self.list_vendors_with_counts()]
        return filter_vendors_with_aliases(all_vendors, query, limit=limit)

    def _row_to_sync_run(self, r: sqlite3.Row | None) -> SyncRunInfo | None:
        if r is None:
            return None
        return SyncRunInfo(
            id=int(r["id"]),
            started_at=_parse_iso(r["started_at"]) or datetime.now(timezone.utc),
            finished_at=_parse_iso(r["finished_at"]),
            item_count=int(r["item_count"]),
            variant_count=int(r["variant_count"]),
            event_count=int(r["event_count"]),
            status=str(r["status"]),
            error_message=r["error_message"],
        )

    def get_status(self, now: datetime | None = None) -> CatalogStatus | None:
        if not self.exists():
            return None
        now_iso = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        with self._connect() as conn:
            active_items = int(
                conn.execute("SELECT COUNT(*) FROM items WHERE is_active = 1").fetchone()[0]
            )
            active_variants = int(
                conn.execute("SELECT COUNT(*) FROM variants WHERE is_active = 1").fetchone()[0]
            )
            active_preorders = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM items
                    WHERE is_active = 1 AND preorder_end IS NOT NULL AND preorder_end > ?
                    """,
                    (now_iso,),
                ).fetchone()[0]
            )
            latest = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_ok = conn.execute(
                "SELECT * FROM sync_runs WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return CatalogStatus(
            active_items=active_items,
            active_variants=active_variants,
            active_preorders=active_preorders,
            latest_run=self._row_to_sync_run(latest),
            last_ok_run=self._row_to_sync_run(last_ok),
        )

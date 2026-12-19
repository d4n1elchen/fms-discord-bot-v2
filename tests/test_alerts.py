from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fms_bot.alerts import evaluate_low_stock, find_due_preorder_reminders
from fms_bot.catalog_reader import CatalogItem
from fms_bot.state_db import BotStateDB
from fms_bot.ui import build_grouped_preorder_dm_batches, preorder_end_key


class LowStockTests(unittest.TestCase):
    def test_tiered_thresholds_50_and_10(self) -> None:
        thresholds = (50, 10)

        # Above all thresholds -> no alert
        d = evaluate_low_stock(
            available=True, quantity=60, thresholds=thresholds, last_alerted_threshold=None
        )
        self.assertFalse(d.should_alert)
        self.assertIsNone(d.new_state_threshold)

        # Drop to 45 -> alert 50
        d = evaluate_low_stock(
            available=True, quantity=45, thresholds=thresholds, last_alerted_threshold=None
        )
        self.assertTrue(d.should_alert)
        self.assertEqual(d.triggered_threshold, 50)
        self.assertEqual(d.new_state_threshold, 50)

        # Drop to 25 (still in 50 tier) -> no duplicate alert
        d = evaluate_low_stock(
            available=True, quantity=25, thresholds=thresholds, last_alerted_threshold=50
        )
        self.assertFalse(d.should_alert)
        self.assertEqual(d.new_state_threshold, 50)

        # Drop to 8 -> alert 10
        d = evaluate_low_stock(
            available=True, quantity=8, thresholds=thresholds, last_alerted_threshold=50
        )
        self.assertTrue(d.should_alert)
        self.assertEqual(d.triggered_threshold, 10)
        self.assertEqual(d.new_state_threshold, 10)

        # Partial restock to 30 -> no alert, relax state to 50 so dropping <= 10 alerts again
        d = evaluate_low_stock(
            available=True, quantity=30, thresholds=thresholds, last_alerted_threshold=10
        )
        self.assertFalse(d.should_alert)
        self.assertEqual(d.new_state_threshold, 50)

        # Full restock to 80 -> clear state
        d = evaluate_low_stock(
            available=True, quantity=80, thresholds=thresholds, last_alerted_threshold=50
        )
        self.assertFalse(d.should_alert)
        self.assertIsNone(d.new_state_threshold)

    def test_untracked_negative_inventory_ignored(self) -> None:
        d = evaluate_low_stock(
            available=True, quantity=-1, thresholds=(50, 10), last_alerted_threshold=None
        )
        self.assertFalse(d.should_alert)
        self.assertIsNone(d.new_state_threshold)

    def test_restock_event_sets_state_without_duplicate_low_stock_alert(self) -> None:
        d = evaluate_low_stock(
            available=True,
            quantity=8,
            thresholds=(50, 10),
            last_alerted_threshold=None,
            is_restock_event=True,
        )
        self.assertFalse(d.should_alert)
        self.assertEqual(d.new_state_threshold, 10)


class PreorderReminderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_db = BotStateDB(Path(self._tmp.name) / "bot.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_preorder_item(
        self, item_id: int, vendor: str, end_time: datetime
    ) -> CatalogItem:
        now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        return CatalogItem(
            id=item_id,
            title=f"Item {item_id}",
            vendor=vendor,
            link=f"https://findmestore.thinkr.jp/products/{item_id}",
            product_type="Goods",
            image_url=None,
            published_at=now,
            preorder_start=now,
            preorder_end=end_time,
        )

    def test_dedup_across_item_vendor_all_and_windows(self) -> None:
        now = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        item = self._make_preorder_item(1, "KAF", now + timedelta(hours=36))  # 1.5 days left

        # User 1 subscribed via ALL THREE ways -> should only get ONE alert (3-day window)
        self.state_db.add_subscription(1, "item", "1")
        self.state_db.add_subscription(1, "vendor", "KAF")
        self.state_db.add_subscription(1, "all", "*")

        # User 2 subscribed to another vendor -> no alert
        self.state_db.add_subscription(2, "vendor", "RIM")

        due = find_due_preorder_reminders(
            preorder_items=[item], state_db=self.state_db, now=now
        )
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].user_id, 1)
        self.assertEqual(due[0].days_before, 3)

        # Mark 3-day alert sent -> no alert at same time
        self.state_db.mark_preorder_alert_sent(1, 1, 3)
        due_again = find_due_preorder_reminders(
            preorder_items=[item], state_db=self.state_db, now=now
        )
        self.assertEqual(len(due_again), 0)

        # Advance to 12 hours before end -> 1-day alert fires
        due_1d = find_due_preorder_reminders(
            preorder_items=[item],
            state_db=self.state_db,
            now=now + timedelta(hours=24),
        )
        self.assertEqual(len(due_1d), 1)
        self.assertEqual(due_1d[0].days_before, 1)

    def test_grouped_preorder_dm_batches_same_end_time(self) -> None:
        end_dt_1 = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)
        end_dt_2 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.assertNotEqual(preorder_end_key(end_dt_1), preorder_end_key(end_dt_2))
        items = [self._make_preorder_item(i, "梓川", end_dt_1) for i in range(1, 12)]
        batches = build_grouped_preorder_dm_batches(
            items, days_before=7, items_per_embed=8, embeds_per_message=10
        )
        # 11 items -> 1 DM message with 2 embeds (8 + 3)
        self.assertEqual(len(batches), 1)
        header, embeds = batches[0]
        self.assertIn("11 件商品", header)
        self.assertEqual(len(embeds), 2)


if __name__ == "__main__":
    unittest.main()

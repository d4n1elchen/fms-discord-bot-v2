from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fms_bot.alerts import (
    evaluate_catalog_freshness,
    evaluate_low_stock,
    find_due_preorder_reminders,
    is_preorder_ended,
    should_delete_superseded_card,
)
from fms_bot.catalog_reader import CatalogItem, CatalogVariant
from fms_bot.state_db import BotStateDB, TrackedItemMessage
from fms_bot.ui import (
    build_grouped_preorder_dm_batches,
    build_grouped_preorder_ended_batches,
    build_low_stock_embed,
    preorder_end_key,
)
from fms_bot.vendors import (
    filter_categories_with_aliases,
    filter_vendors_with_aliases,
    resolve_category_alias,
    resolve_vendor_alias,
    vendor_matches,
)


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

    def test_stock_increase_never_triggers_low_stock_alert(self) -> None:
        # 0 -> 4 or 3 -> 8 should NEVER fire a low-stock alert even if last_alerted_threshold is None
        d1 = evaluate_low_stock(
            available=True,
            quantity=4,
            old_quantity=0,
            thresholds=(50, 10),
            last_alerted_threshold=None,
        )
        self.assertFalse(d1.should_alert)
        self.assertEqual(d1.new_state_threshold, 10)

        d2 = evaluate_low_stock(
            available=True,
            quantity=8,
            old_quantity=3,
            thresholds=(50, 10),
            last_alerted_threshold=None,
        )
        self.assertFalse(d2.should_alert)
        self.assertEqual(d2.new_state_threshold, 10)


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

    def test_vendor_aliases_and_collab_matching(self) -> None:
        self.assertEqual(resolve_vendor_alias("kaf"), "花譜")
        self.assertEqual(resolve_vendor_alias("RIM"), "理芽")
        self.assertEqual(resolve_vendor_alias("vwp"), "V.W.P")

        # Subscribing to KAF / 花譜 matches both 花譜 and 花譜×理芽
        self.assertTrue(vendor_matches("KAF", "花譜"))
        self.assertTrue(vendor_matches("花譜", "花譜×理芽"))
        self.assertTrue(vendor_matches("理芽", "花譜×理芽"))
        self.assertTrue(vendor_matches("春猿火", "春猿火×ヰ世界情緒"))
        self.assertTrue(vendor_matches("明透", "明透・琶舞"))
        self.assertFalse(vendor_matches("花譜", "春猿火"))

        # Subscribing to V.W.P / VWP matches V.W.P + all 5 members + their collabs
        for member_vendor in ("V.W.P", "花譜", "理芽", "春猿火", "ヰ世界情緒", "幸祜", "花譜×理芽", "春猿火×ヰ世界情緒"):
            self.assertTrue(vendor_matches("VWP", member_vendor), member_vendor)
        self.assertFalse(vendor_matches("VWP", "DUSTCELL"))
        self.assertFalse(vendor_matches("花譜", "廻花"))

        # Subscribing to Albemuth matches Albemuth + 明透 + 存流 + 明透・琶舞
        for member_vendor in ("Albemuth", "明透", "存流", "明透・琶舞"):
            self.assertTrue(vendor_matches("Albemuth", member_vendor), member_vendor)
        self.assertFalse(vendor_matches("Albemuth", "花譜"))

        # Bidirectional: subscribing to member matches parent group, but NOT other members' solo items
        self.assertTrue(vendor_matches("花譜", "V.W.P"))
        self.assertTrue(vendor_matches("KAF", "V.W.P"))
        self.assertFalse(vendor_matches("花譜", "幸祜"))
        self.assertTrue(vendor_matches("明透", "Albemuth"))
        self.assertFalse(vendor_matches("明透", "存流"))

        # Category aliases (e.g. 娃娃 -> ぬいぐるみ)
        self.assertEqual(resolve_category_alias("娃娃"), "ぬいぐるみ")
        self.assertEqual(resolve_category_alias("立牌"), "アクリルスタンド・アクリルパネル")
        self.assertEqual(
            filter_categories_with_aliases(["CD", "ぬいぐるみ", "タオル"], "娃娃"),
            ["ぬいぐるみ"],
        )

        # Autocomplete finds 花譜 when typing 'kaf'
        res = filter_vendors_with_aliases(["DUSTCELL", "花譜", "理芽"], "kaf")
        self.assertEqual(res, ["花譜"])

        # Preorder reminder matches collab vendor when subscribed to 花譜
        now = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        collab_item = self._make_preorder_item(99, "花譜×理芽", now + timedelta(hours=12))
        self.state_db.add_subscription(42, "vendor", "花譜")
        due = find_due_preorder_reminders(
            preorder_items=[collab_item], state_db=self.state_db, now=now
        )
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].user_id, 42)

    def test_catalog_freshness_stale_cooldown_and_recovery(self) -> None:
        now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

        # Fresh (30m ago) -> no alert
        d = evaluate_catalog_freshness(
            last_ok_at=now - timedelta(minutes=30),
            stale_after_minutes=120,
            last_alerted_at=None,
            now=now,
        )
        self.assertEqual(d.action, "none")

        # Stale (130m ago), never alerted -> alert_stale
        d = evaluate_catalog_freshness(
            last_ok_at=now - timedelta(minutes=130),
            stale_after_minutes=120,
            last_alerted_at=None,
            now=now,
        )
        self.assertEqual(d.action, "alert_stale")

        # Still stale, alerted 60m ago (< 360m cooldown) -> no spam
        d = evaluate_catalog_freshness(
            last_ok_at=now - timedelta(minutes=190),
            stale_after_minutes=120,
            last_alerted_at=now - timedelta(minutes=60),
            now=now,
        )
        self.assertEqual(d.action, "none")

        # Still stale, alerted 370m ago (>= 360m cooldown) -> re-alert
        d = evaluate_catalog_freshness(
            last_ok_at=now - timedelta(minutes=500),
            stale_after_minutes=120,
            last_alerted_at=now - timedelta(minutes=370),
            now=now,
        )
        self.assertEqual(d.action, "alert_stale")

        # Recovered (5m ago) after previous alert -> alert_recovered
        d = evaluate_catalog_freshness(
            last_ok_at=now - timedelta(minutes=5),
            stale_after_minutes=120,
            last_alerted_at=now - timedelta(minutes=60),
            now=now,
        )
        self.assertEqual(d.action, "alert_recovered")

    def test_subscription_stats_and_pending_channel_requests(self) -> None:
        self.state_db.add_subscription(10, "all", "*")
        self.state_db.add_subscription(10, "vendor", "花譜")
        self.state_db.add_subscription(20, "item", "123")
        users, total = self.state_db.get_subscription_stats()
        self.assertEqual(users, 2)
        self.assertEqual(total, 3)

        req = self.state_db.upsert_pending_channel_request(
            channel_id=555,
            guild_id=999,
            guild_name="TestGuild",
            channel_name="alerts",
            requester_id=777,
            requester_name="alice",
            thresholds=(50, 10),
        )
        self.assertEqual(req.channel_id, 555)
        self.assertEqual(len(self.state_db.list_pending_channel_requests()), 1)
        self.assertTrue(self.state_db.delete_pending_channel_request(555))
        self.assertEqual(len(self.state_db.list_pending_channel_requests()), 0)

        # Latest tracked item card overwrites previous message_id
        self.state_db.upsert_tracked_message(
            channel_id=555, item_id=1001, message_id=9001, card_type="new_item"
        )
        t1 = self.state_db.get_tracked_message(555, 1001)
        self.assertIsNotNone(t1)
        assert t1 is not None
        self.assertEqual(t1.message_id, 9001)

        self.state_db.upsert_tracked_message(
            channel_id=555,
            item_id=1001,
            message_id=9002,
            card_type="low_stock",
            variant_id=2001,
            threshold=50,
        )
        t2 = self.state_db.get_tracked_message(555, 1001)
        assert t2 is not None
        self.assertEqual(t2.message_id, 9002)
        self.assertEqual(t2.card_type, "low_stock")
        self.assertEqual(t2.threshold, 50)
        self.state_db.delete_tracked_message(555, 1001)
        self.assertIsNone(self.state_db.get_tracked_message(555, 1001))

    def test_preorder_ended_classification_and_grouping(self) -> None:
        end_dt = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)
        # Non-preorder -> never preorder ended
        self.assertFalse(is_preorder_ended(None, end_dt))
        # Sold out 1 hour BEFORE deadline -> true sold out
        self.assertFalse(is_preorder_ended(end_dt, end_dt - timedelta(hours=1)))
        # Sold out 2 minutes before deadline (within 5m tolerance) or 5 minutes after -> preorder ended
        self.assertTrue(is_preorder_ended(end_dt, end_dt - timedelta(minutes=2)))
        self.assertTrue(is_preorder_ended(end_dt, end_dt + timedelta(minutes=5)))

        items = [self._make_preorder_item(i, "花譜", end_dt) for i in range(1, 10)]
        batches = build_grouped_preorder_ended_batches(items, items_per_embed=8)
        self.assertEqual(len(batches), 1)
        header, embeds = batches[0]
        self.assertIn("⌛ 預購已截止", header)
        self.assertIn("9 件商品", header)
        self.assertEqual(len(embeds), 2)

    def test_multi_variant_low_stock_embed_lists_all_variants_and_highlights_trigger(self) -> None:
        now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
        v_m = CatalogVariant(id=1, item_id=10, name="M", price="4500", available=True, quantity=8)
        v_l = CatalogVariant(id=2, item_id=10, name="L", price="4500", available=True, quantity=40)
        v_xl = CatalogVariant(id=3, item_id=10, name="XL", price="4500", available=False, quantity=0)
        item = CatalogItem(
            id=10,
            title="Test Tee",
            vendor="花譜",
            link="https://findmestore.thinkr.jp/products/test-tee",
            product_type="Tシャツ・カットソー",
            image_url=None,
            published_at=now,
            preorder_start=None,
            preorder_end=None,
            variants=(v_m, v_l, v_xl),
        )
        embed = build_low_stock_embed(item, v_m, 10, 12, thresholds=(50, 10))
        field_map = {f.name: f.value for f in embed.fields}
        self.assertEqual(field_map["本次通知規格"], "**M**")
        self.assertIn("👉 **M**", field_map["所有規格庫存"])
        self.assertIn("• L", field_map["所有規格庫存"])
        self.assertIn("• XL", field_map["所有規格庫存"])
        self.assertIn("完售", field_map["所有規格庫存"])

    def test_should_delete_superseded_card_progression(self) -> None:
        card_50 = TrackedItemMessage(
            channel_id=1, item_id=10, message_id=100, card_type="low_stock",
            variant_id=20, threshold=50, updated_at="",
        )
        card_10 = TrackedItemMessage(
            channel_id=1, item_id=10, message_id=101, card_type="low_stock",
            variant_id=20, threshold=10, updated_at="",
        )
        card_new = TrackedItemMessage(
            channel_id=1, item_id=10, message_id=102, card_type="new_item",
            variant_id=None, threshold=None, updated_at="",
        )

        # 50 -> 10 replaces 50
        self.assertTrue(
            should_delete_superseded_card(
                card_50, new_card_type="low_stock", new_variant_id=20, new_threshold=10
            )
        )
        # 10 -> sold_out replaces 10; 50 -> sold_out replaces 50
        self.assertTrue(
            should_delete_superseded_card(
                card_10, new_card_type="sold_out", new_variant_id=20
            )
        )
        self.assertTrue(
            should_delete_superseded_card(
                card_50, new_card_type="sold_out", new_variant_id=20
            )
        )
        # Never deletes new_item or another variant's card
        self.assertFalse(
            should_delete_superseded_card(
                card_new, new_card_type="low_stock", new_variant_id=20, new_threshold=50
            )
        )
        self.assertFalse(
            should_delete_superseded_card(
                card_50, new_card_type="low_stock", new_variant_id=99, new_threshold=10
            )
        )


if __name__ == "__main__":
    unittest.main()

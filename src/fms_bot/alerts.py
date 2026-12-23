from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Sequence

from .catalog_reader import CatalogItem
from .state_db import BotStateDB, TrackedItemMessage
from .vendors import vendor_matches


@dataclass(frozen=True)
class LowStockDecision:
    should_alert: bool
    triggered_threshold: int | None
    new_state_threshold: int | None  # None means clear state


def evaluate_low_stock(
    *,
    available: bool,
    quantity: int,
    thresholds: Sequence[int],
    last_alerted_threshold: int | None,
    old_quantity: int | None = None,
    is_restock_event: bool = False,
) -> LowStockDecision:
    """
    Evaluate tiered low-stock alerting rules for a single (channel, variant).

    - Untracked/unlimited stock (available=True and quantity <= 0) never alerts.
    - When quantity increases (old_quantity is known and quantity > old_quantity),
      never fires a low-stock alert; only updates/relaxes stored tier state.
    - When quantity drops to/below a threshold tighter than last_alerted_threshold,
      fires an alert for the tightest breached threshold.
    - On a restock event, records the current breached tier without firing a
      duplicate low-stock alert alongside the restock message.
    """
    norm_thresholds = sorted({int(t) for t in thresholds if int(t) > 0}, reverse=True)
    if not norm_thresholds:
        return LowStockDecision(False, None, None)

    if not available:
        # Sold out: clear low-stock state
        return LowStockDecision(False, None, None)

    if quantity <= 0:
        # Untracked / unlimited Shopify inventory sentinel (-1 or 0 while available=True)
        return LowStockDecision(False, None, last_alerted_threshold)

    breached = [t for t in norm_thresholds if quantity <= t]
    if not breached:
        # Above all thresholds -> fully reset state
        return LowStockDecision(False, None, None)

    tightest = min(breached)

    if is_restock_event:
        return LowStockDecision(False, None, tightest)

    if old_quantity is not None and quantity > old_quantity:
        # Stock increased (e.g. 0 -> 4 or 3 -> 8): never trigger a low-stock alert
        return LowStockDecision(False, None, tightest)

    if last_alerted_threshold is None or tightest < last_alerted_threshold:
        return LowStockDecision(True, tightest, tightest)

    if tightest > last_alerted_threshold:
        # Quantity increased into a higher (less severe) tier -> relax state without alerting
        return LowStockDecision(False, None, tightest)

    return LowStockDecision(False, None, last_alerted_threshold)


@dataclass(frozen=True)
class DuePreorderAlert:
    user_id: int
    item: CatalogItem
    days_before: int
    timezone: str


def find_due_preorder_reminders(
    *,
    preorder_items: Sequence[CatalogItem],
    state_db: BotStateDB,
    now: datetime | None = None,
) -> list[DuePreorderAlert]:
    """
    Compute deduplicated personal preorder DM reminders due at `now`.

    A user can match an item via 'item', 'vendor', or 'all' subscriptions.
    For each (user, item), we pick the tightest remind_days window covering the
    remaining time so users never receive a burst of 7d + 3d + 1d all at once.
    """
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    subs = state_db.list_all_subscriptions()
    if not subs or not preorder_items:
        return []

    by_item: dict[str, set[int]] = {}
    by_vendor: dict[str, set[int]] = {}
    all_users: set[int] = set()

    for sub in subs:
        if sub.sub_type == "item":
            by_item.setdefault(sub.target, set()).add(sub.user_id)
        elif sub.sub_type == "vendor":
            by_vendor.setdefault(sub.target, set()).add(sub.user_id)
        elif sub.sub_type == "all":
            all_users.add(sub.user_id)

    prefs_cache = {}
    due: list[DuePreorderAlert] = []

    for item in preorder_items:
        if not item.preorder_end:
            continue
        remaining = item.preorder_end - now_utc
        if remaining <= timedelta(0):
            continue

        matched_users = set(all_users) | by_item.get(str(item.id), set())
        for sub_vendor, uids in by_vendor.items():
            if vendor_matches(sub_vendor, item.vendor):
                matched_users.update(uids)
        for user_id in sorted(matched_users):
            prefs = prefs_cache.get(user_id)
            if prefs is None:
                prefs = state_db.get_user_prefs(user_id)
                prefs_cache[user_id] = prefs

            if not prefs.remind_days:
                continue

            # Find tightest window d such that remaining <= d days
            covering = [d for d in prefs.remind_days if remaining <= timedelta(days=d)]
            if not covering:
                continue
            tightest_day = min(covering)

            if state_db.was_preorder_alert_sent(user_id, item.id, tightest_day):
                continue

            due.append(
                DuePreorderAlert(
                    user_id=user_id,
                    item=item,
                    days_before=tightest_day,
                    timezone=prefs.timezone,
                )
            )

    return due


@dataclass(frozen=True)
class StaleCheckDecision:
    action: str  # 'none' | 'alert_stale' | 'alert_recovered'
    age_minutes: float | None


def evaluate_catalog_freshness(
    *,
    last_ok_at: datetime | None,
    stale_after_minutes: int,
    last_alerted_at: datetime | None,
    realert_cooldown_minutes: int = 360,
    now: datetime | None = None,
) -> StaleCheckDecision:
    """
    Decide whether to send a stale-DB alert or recovery DM to the bot owner.

    - If `last_ok_at` is None or older than `stale_after_minutes`:
      alert if never alerted or `realert_cooldown_minutes` has elapsed.
    - If `last_ok_at` is fresh and `last_alerted_at` is set:
      send a recovery notice once.
    """
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    if last_ok_at is None:
        if last_alerted_at is None or (
            now_utc - last_alerted_at.astimezone(timezone.utc)
            >= timedelta(minutes=realert_cooldown_minutes)
        ):
            return StaleCheckDecision("alert_stale", None)
        return StaleCheckDecision("none", None)

    age = (now_utc - last_ok_at.astimezone(timezone.utc)).total_seconds() / 60.0
    if age >= stale_after_minutes:
        if last_alerted_at is None or (
            now_utc - last_alerted_at.astimezone(timezone.utc)
            >= timedelta(minutes=realert_cooldown_minutes)
        ):
            return StaleCheckDecision("alert_stale", age)
        return StaleCheckDecision("none", age)

    if last_alerted_at is not None:
        return StaleCheckDecision("alert_recovered", age)

    return StaleCheckDecision("none", age)


def is_preorder_ended(
    preorder_end: datetime | None,
    event_time: datetime,
    *,
    tolerance_minutes: int = 5,
) -> bool:
    """Return True if a sold_out event occurred at/after the item's preorder deadline."""
    if preorder_end is None:
        return False
    end_utc = preorder_end.astimezone(timezone.utc)
    ev_utc = event_time.astimezone(timezone.utc)
    return ev_utc >= (end_utc - timedelta(minutes=tolerance_minutes))


def should_delete_superseded_card(
    tracked: TrackedItemMessage | None,
    *,
    new_card_type: str,
    new_variant_id: int | None,
    new_threshold: int | None = None,
) -> bool:
    """
    Decide whether an existing tracked channel card should be deleted before posting
    a higher-severity card in the progression: low_stock (50) -> low_stock (10) -> sold_out.

    Never deletes `new_item` or `restock` cards.
    """
    if tracked is None or tracked.card_type != "low_stock":
        return False
    if tracked.variant_id != new_variant_id:
        return False
    if new_card_type == "sold_out":
        return True
    if (
        new_card_type == "low_stock"
        and tracked.threshold is not None
        and new_threshold is not None
        and new_threshold < tracked.threshold
    ):
        return True
    return False

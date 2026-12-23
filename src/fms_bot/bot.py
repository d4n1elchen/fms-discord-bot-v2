from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .alerts import (
    evaluate_catalog_freshness,
    evaluate_low_stock,
    find_due_preorder_reminders,
    is_preorder_ended,
    should_delete_superseded_card,
)
from .catalog_reader import CatalogItem, CatalogReader
from .state_db import (
    BotStateDB,
    normalize_remind_days,
    normalize_thresholds,
)
from .ui import (
    ApproveChannelButton,
    RejectChannelButton,
    SubscribeItemButton,
    build_channel_approval_view,
    build_grouped_preorder_dm_batches,
    build_grouped_preorder_ended_batches,
    build_item_subscribe_view,
    build_low_stock_embed,
    build_new_collection_embed,
    build_new_item_embed,
    build_restock_embed,
    build_sold_out_embed,
    format_discord_time,
    preorder_end_key,
    variant_label,
)
from .vendors import (
    MEMBER_GROUPS,
    VENDOR_ALIASES,
    VENDOR_GROUPS,
    format_category_choice_label,
    format_vendor_choice_label,
    resolve_category_alias,
    resolve_vendor_alias,
)

log = logging.getLogger("fms_bot")


def _parse_int_csv(raw: str) -> tuple[int, ...]:
    parts = [p.strip() for p in raw.replace(" ", ",").split(",") if p.strip()]
    return tuple(int(p) for p in parts)


class FMSBot(commands.Bot):
    def __init__(
        self,
        *,
        catalog_db: str | Path,
        bot_db: str | Path,
        test_guild_id: int | None = None,
        stale_minutes: int = 120,
    ):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.catalog = CatalogReader(catalog_db)
        self.state_db = BotStateDB(bot_db)
        self.test_guild_id = test_guild_id
        self.stale_minutes = max(int(stale_minutes), 1)
        self._owner_users_cache: list[discord.User] | None = None

    async def _get_owner_users(self) -> list[discord.User]:
        if self._owner_users_cache is not None:
            return self._owner_users_cache
        app_info = await self.application_info()
        owners: list[discord.User] = []
        if app_info.team is not None:
            for member in app_info.team.members:
                user = self.get_user(member.id) or await self.fetch_user(member.id)
                owners.append(user)
        elif app_info.owner is not None:
            owners.append(app_info.owner)
        self._owner_users_cache = owners
        return owners

    async def setup_hook(self) -> None:
        self.add_dynamic_items(
            SubscribeItemButton, ApproveChannelButton, RejectChannelButton
        )
        _register_commands(self)

        if self.test_guild_id is not None:
            guild = discord.Object(id=self.test_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Synced slash commands to test guild %s", self.test_guild_id)
        else:
            await self.tree.sync()
            log.info("Synced global slash commands")

        self.poll_catalog_events.start()
        self.check_preorder_reminders.start()
        self.check_catalog_freshness.start()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None:
            return
        if self.user not in message.mentions:
            return
        # Ignore implicit reply pings (replying to a bot card without explicitly @mentioning the bot)
        bot_id = self.user.id
        if f"<@{bot_id}>" not in message.content and f"<@!{bot_id}>" not in message.content:
            return

        is_configured_channel = (
            message.guild is not None
            and self.state_db.get_channel(message.channel.id) is not None
        )

        if is_configured_channel:
            item = self.catalog.get_random_available_item()
            if item is not None:
                embed = discord.Embed(
                    title=f"🎲 隨機推薦：{item.title}",
                    url=item.link,
                    color=discord.Color.magenta(),
                )
                embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
                embed.add_field(name="分類", value=item.product_type or "-", inline=True)
                if item.preorder_end:
                    embed.add_field(
                        name="預購截止",
                        value=format_discord_time(item.preorder_end),
                        inline=False,
                    )
                avail_variants = [v for v in item.variants if v.available]
                if avail_variants:
                    if len(avail_variants) == 1 and not avail_variants[0].name:
                        v = avail_variants[0]
                        st = str(v.quantity) if v.quantity > 0 else "有貨"
                        embed.add_field(name="價格", value=f"¥{v.price}", inline=True)
                        embed.add_field(name="庫存", value=st, inline=True)
                    else:
                        v_lines = []
                        for v in avail_variants[:5]:
                            st = f"庫存 {v.quantity}" if v.quantity > 0 else "有貨"
                            v_lines.append(f"• {variant_label(v)} — ¥{v.price}（{st}）")
                        if len(avail_variants) > 5:
                            v_lines.append(f"... 共 {len(avail_variants)} 種可購規格")
                        embed.add_field(name="可購規格", value="\n".join(v_lines), inline=False)
                if item.image_url:
                    embed.set_thumbnail(url=item.image_url)

                view = (
                    build_item_subscribe_view(item.id)
                    if item.preorder_end
                    else None
                )
                try:
                    if view is not None:
                        await message.reply(
                            content="今天推薦給你這個！かふかふ🌸",
                            embed=embed,
                            view=view,
                            mention_author=False,
                        )
                    else:
                        await message.reply(
                            content="今天推薦給你這個！かふかふ🌸",
                            embed=embed,
                            mention_author=False,
                        )
                except discord.HTTPException as exc:
                    log.warning(
                        "Failed replying with recommendation in channel %d: %s",
                        message.channel.id,
                        exc,
                    )
                return

        lines = [
            "嗨！我是 **FindMeStore 通知小幫手**，可以幫你追蹤 FindMeStore 的商品動態：",
            "• 🔍 **查詢商品**：`/search` 查商品與庫存、`/preorders` 看進行中預購、`/artists` 看藝人與別名、`/status` 看資料庫更新狀態",
            "• 📢 **頻道通知**：新上架、完售、補貨，以及可自訂門檻的分級低庫存警告（預設 `50, 10`）",
            "• 🔔 **個人預購私訊提醒**：用 `/subscribe` 訂閱單一商品、藝人（含別名與聯名）或全部預購，截止前自動 DM 提醒",
            "• 📖 輸入 `/help` 可查看完整指令說明",
        ]

        if message.guild is not None:
            lines.append(
                "\n💡 **這個頻道目前尚未啟用通知喔！**\n"
                "有「管理頻道」權限的成員可以輸入 `/channel setup`（或自訂門檻 `/channel setup thresholds:50,10`）開啟通知。"
            )

        lines.append("\nかふかふ🌸")

        try:
            await message.reply("\n".join(lines), mention_author=False)
        except discord.HTTPException as exc:
            log.warning("Failed replying to mention in channel %d: %s", message.channel.id, exc)

    @tasks.loop(seconds=60)
    async def poll_catalog_events(self) -> None:
        if not self.catalog.exists():
            return

        cursor = self.state_db.get_cursor("last_event_id")
        if cursor is None:
            latest = self.catalog.get_latest_event_id()
            self.state_db.set_cursor(latest, "last_event_id")
            log.info("Initialized event cursor to %d", latest)
            return

        events = self.catalog.fetch_events_after(cursor, limit=200)
        if not events:
            return

        channels = self.state_db.list_channels()
        pending_edits: set[tuple[int, int]] = set()
        ended_preorders: dict[tuple[int, str], dict[int, CatalogItem]] = {}
        for event in events:
            if event.event_type == "new_collection":
                col = self.catalog.get_collection(event.item_id)
                if col is not None:
                    embed = build_new_collection_embed(col)
                    for ch_cfg in channels:
                        if not ch_cfg.notify_new_collection:
                            continue
                        channel = self.get_channel(ch_cfg.channel_id)
                        if channel is None:
                            try:
                                channel = await self.fetch_channel(ch_cfg.channel_id)
                            except discord.HTTPException:
                                log.warning("Unable to fetch channel %d", ch_cfg.channel_id)
                                continue
                        if not isinstance(channel, discord.abc.Messageable):
                            continue
                        try:
                            await channel.send(embed=embed)
                            await asyncio.sleep(0.5)
                        except discord.HTTPException as exc:
                            log.warning(
                                "Failed sending new_collection %d to channel %d: %s",
                                event.id,
                                ch_cfg.channel_id,
                                exc,
                            )
                self.state_db.set_cursor(event.id, "last_event_id")
                continue

            item = self.catalog.get_item(event.item_id)
            if not item:
                self.state_db.set_cursor(event.id, "last_event_id")
                continue

            variant = (
                self.catalog.get_variant(event.variant_id)
                if event.variant_id is not None
                else None
            )

            for ch_cfg in channels:
                channel = self.get_channel(ch_cfg.channel_id)
                if channel is None:
                    try:
                        channel = await self.fetch_channel(ch_cfg.channel_id)
                    except discord.HTTPException:
                        log.warning("Unable to fetch channel %d", ch_cfg.channel_id)
                        continue
                if not isinstance(channel, discord.abc.Messageable):
                    continue

                sent_new_card = False
                try:
                    if event.event_type == "new_item" and ch_cfg.notify_new_item:
                        embed = build_new_item_embed(item)
                        view = (
                            build_item_subscribe_view(item.id)
                            if item.preorder_end
                            else None
                        )
                        if view is not None:
                            sent = await channel.send(embed=embed, view=view)
                        else:
                            sent = await channel.send(embed=embed)
                        self.state_db.upsert_tracked_message(
                            channel_id=ch_cfg.channel_id,
                            item_id=item.id,
                            message_id=sent.id,
                            card_type="new_item",
                        )
                        sent_new_card = True

                    elif event.event_type == "sold_out" and variant is not None:
                        self.state_db.clear_low_stock_state(ch_cfg.channel_id, variant.id)
                        if is_preorder_ended(item.preorder_end, event.created_at):
                            if ch_cfg.notify_sold_out and item.preorder_end is not None:
                                end_key = preorder_end_key(item.preorder_end)
                                ended_preorders.setdefault(
                                    (ch_cfg.channel_id, end_key), {}
                                )[item.id] = item
                            pending_edits.add((ch_cfg.channel_id, item.id))
                        elif ch_cfg.notify_sold_out:
                            prev = self.state_db.get_tracked_message(
                                ch_cfg.channel_id, item.id
                            )
                            if (
                                should_delete_superseded_card(
                                    prev,
                                    new_card_type="sold_out",
                                    new_variant_id=variant.id,
                                )
                                and prev is not None
                                and hasattr(channel, "get_partial_message")
                            ):
                                try:
                                    await channel.get_partial_message(prev.message_id).delete()  # type: ignore[attr-defined]
                                except discord.HTTPException as exc:
                                    log.warning(
                                        "Failed deleting superseded card %d in channel %d: %s",
                                        prev.message_id,
                                        ch_cfg.channel_id,
                                        exc,
                                    )
                            sent = await channel.send(embed=build_sold_out_embed(item, variant))
                            self.state_db.upsert_tracked_message(
                                channel_id=ch_cfg.channel_id,
                                item_id=item.id,
                                message_id=sent.id,
                                card_type="sold_out",
                                variant_id=variant.id,
                            )
                            sent_new_card = True
                        else:
                            pending_edits.add((ch_cfg.channel_id, item.id))

                    elif event.event_type == "restock" and variant is not None:
                        if ch_cfg.notify_restock:
                            sent = await channel.send(embed=build_restock_embed(item, variant))
                            self.state_db.upsert_tracked_message(
                                channel_id=ch_cfg.channel_id,
                                item_id=item.id,
                                message_id=sent.id,
                                card_type="restock",
                                variant_id=variant.id,
                            )
                            sent_new_card = True
                        else:
                            pending_edits.add((ch_cfg.channel_id, item.id))
                        # Update low-stock state silently so we don't double-alert right after restock
                        last_t = self.state_db.get_low_stock_state(
                            ch_cfg.channel_id, variant.id
                        )
                        decision = evaluate_low_stock(
                            available=variant.available,
                            quantity=variant.quantity,
                            thresholds=ch_cfg.low_stock_thresholds,
                            last_alerted_threshold=last_t,
                            is_restock_event=True,
                        )
                        if decision.new_state_threshold is None:
                            self.state_db.clear_low_stock_state(
                                ch_cfg.channel_id, variant.id
                            )
                        else:
                            self.state_db.set_low_stock_state(
                                ch_cfg.channel_id,
                                variant.id,
                                decision.new_state_threshold,
                            )

                    elif event.event_type == "stock_change" and variant is not None:
                        if ch_cfg.notify_low_stock:
                            last_t = self.state_db.get_low_stock_state(
                                ch_cfg.channel_id, variant.id
                            )
                            decision = evaluate_low_stock(
                                available=variant.available,
                                quantity=variant.quantity,
                                thresholds=ch_cfg.low_stock_thresholds,
                                last_alerted_threshold=last_t,
                                old_quantity=event.old_quantity,
                                is_restock_event=False,
                            )
                            if decision.new_state_threshold is None:
                                self.state_db.clear_low_stock_state(
                                    ch_cfg.channel_id, variant.id
                                )
                            else:
                                self.state_db.set_low_stock_state(
                                    ch_cfg.channel_id,
                                    variant.id,
                                    decision.new_state_threshold,
                                )
                            if (
                                decision.should_alert
                                and decision.triggered_threshold is not None
                            ):
                                prev = self.state_db.get_tracked_message(
                                    ch_cfg.channel_id, item.id
                                )
                                if (
                                    should_delete_superseded_card(
                                        prev,
                                        new_card_type="low_stock",
                                        new_variant_id=variant.id,
                                        new_threshold=decision.triggered_threshold,
                                    )
                                    and prev is not None
                                    and hasattr(channel, "get_partial_message")
                                ):
                                    try:
                                        await channel.get_partial_message(prev.message_id).delete()  # type: ignore[attr-defined]
                                    except discord.HTTPException as exc:
                                        log.warning(
                                            "Failed deleting superseded card %d in channel %d: %s",
                                            prev.message_id,
                                            ch_cfg.channel_id,
                                            exc,
                                        )
                                embed = build_low_stock_embed(
                                    item,
                                    variant,
                                    decision.triggered_threshold,
                                    event.old_quantity,
                                    thresholds=ch_cfg.low_stock_thresholds,
                                )
                                sent = await channel.send(embed=embed)
                                self.state_db.upsert_tracked_message(
                                    channel_id=ch_cfg.channel_id,
                                    item_id=item.id,
                                    message_id=sent.id,
                                    card_type="low_stock",
                                    variant_id=variant.id,
                                    threshold=decision.triggered_threshold,
                                )
                                sent_new_card = True
                        if not sent_new_card:
                            pending_edits.add((ch_cfg.channel_id, item.id))

                    if sent_new_card:
                        pending_edits.discard((ch_cfg.channel_id, item.id))
                        await asyncio.sleep(0.5)
                except discord.HTTPException as exc:
                    log.warning(
                        "Failed sending event %d to channel %d: %s",
                        event.id,
                        ch_cfg.channel_id,
                        exc,
                    )

            self.state_db.set_cursor(event.id, "last_event_id")

        # Send merged "Preorder Ended" messages grouped by exact preorder_end per channel
        for (channel_id, _end_key), items_map in ended_preorders.items():
            channel = self.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except discord.HTTPException:
                    continue
            if not isinstance(channel, discord.abc.Messageable):
                continue
            batches = build_grouped_preorder_ended_batches(list(items_map.values()))
            for header, embeds in batches:
                try:
                    await channel.send(content=header, embeds=embeds)
                    await asyncio.sleep(0.5)
                except discord.HTTPException as exc:
                    log.warning(
                        "Failed sending merged preorder-ended notice to channel %d: %s",
                        channel_id,
                        exc,
                    )

        # Live-update stock on the latest tracked card for items that changed without a new card
        now_utc = datetime.now(timezone.utc)
        for channel_id, item_id in pending_edits:
            tracked = self.state_db.get_tracked_message(channel_id, item_id)
            if tracked is None:
                continue
            item = self.catalog.get_item(item_id)
            if item is None:
                continue

            channel = self.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except discord.HTTPException:
                    continue
            if not isinstance(channel, discord.abc.Messageable) or not hasattr(
                channel, "get_partial_message"
            ):
                continue

            updated_embed: discord.Embed | None = None
            if tracked.card_type == "new_item":
                updated_embed = build_new_item_embed(item, stock_updated_at=now_utc)
            elif tracked.variant_id is not None:
                v = self.catalog.get_variant(tracked.variant_id)
                if v is not None:
                    if tracked.card_type == "low_stock" and tracked.threshold is not None:
                        ch_cfg_for_edit = self.state_db.get_channel(channel_id)
                        updated_embed = build_low_stock_embed(
                            item,
                            v,
                            tracked.threshold,
                            None,
                            thresholds=(
                                ch_cfg_for_edit.low_stock_thresholds
                                if ch_cfg_for_edit
                                else None
                            ),
                            stock_updated_at=now_utc,
                        )
                    elif tracked.card_type == "restock":
                        updated_embed = build_restock_embed(
                            item, v, stock_updated_at=now_utc
                        )
                    elif tracked.card_type == "sold_out":
                        updated_embed = build_sold_out_embed(
                            item, v, stock_updated_at=now_utc
                        )

            if updated_embed is None:
                continue

            try:
                partial_msg = channel.get_partial_message(tracked.message_id)  # type: ignore[attr-defined]
                await partial_msg.edit(embed=updated_embed)
                await asyncio.sleep(0.5)
            except (discord.NotFound, discord.Forbidden):
                self.state_db.delete_tracked_message(channel_id, item_id)
            except discord.HTTPException as exc:
                log.warning(
                    "Failed live-editing message %d in channel %d: %s",
                    tracked.message_id,
                    channel_id,
                    exc,
                )

    @poll_catalog_events.before_loop
    async def _before_poll_events(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=5)
    async def check_preorder_reminders(self) -> None:
        if not self.catalog.exists():
            return

        preorders = self.catalog.list_active_preorders(limit=500)
        due_alerts = find_due_preorder_reminders(
            preorder_items=preorders,
            state_db=self.state_db,
        )
        if not due_alerts:
            return

        # Merge alerts expiring at the exact same timestamp per (user, days_before)
        grouped: dict[tuple[int, int, str], list] = {}
        for alert in due_alerts:
            end_key = (
                preorder_end_key(alert.item.preorder_end)
                if alert.item.preorder_end
                else "unknown"
            )
            grouped.setdefault((alert.user_id, alert.days_before, end_key), []).append(
                alert
            )

        for (user_id, days_before, _end_key), alerts in grouped.items():
            items = [a.item for a in alerts]
            batches = build_grouped_preorder_dm_batches(items, days_before)
            try:
                user = self.get_user(user_id) or await self.fetch_user(user_id)
                for header, embeds in batches:
                    await user.send(content=header, embeds=embeds)
                    await asyncio.sleep(0.5)
                for alert in alerts:
                    self.state_db.mark_preorder_alert_sent(
                        alert.user_id, alert.item.id, alert.days_before
                    )
            except discord.Forbidden:
                log.warning(
                    "Cannot DM user %d (DMs disabled); marking %d alerts sent to avoid retry spam",
                    user_id,
                    len(alerts),
                )
                for alert in alerts:
                    self.state_db.mark_preorder_alert_sent(
                        alert.user_id, alert.item.id, alert.days_before
                    )
            except discord.HTTPException as exc:
                log.warning("Failed sending DM to user %d: %s", user_id, exc)

    @check_preorder_reminders.before_loop
    async def _before_preorder_reminders(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=10)
    async def check_catalog_freshness(self) -> None:
        status = self.catalog.get_status()
        last_ok_at = (
            status.last_ok_run.finished_at
            if (status and status.last_ok_run and status.last_ok_run.finished_at)
            else None
        )
        raw_alerted = self.state_db.get_meta("stale_last_alerted_at")
        last_alerted_at = (
            datetime.fromisoformat(raw_alerted) if raw_alerted else None
        )

        decision = evaluate_catalog_freshness(
            last_ok_at=last_ok_at,
            stale_after_minutes=self.stale_minutes,
            last_alerted_at=last_alerted_at,
        )
        if decision.action == "none":
            return

        owners = await self._get_owner_users()
        if not owners:
            log.warning("No bot owner found for catalog freshness alert")
            return

        now_iso = datetime.now(timezone.utc).isoformat()
        if decision.action == "alert_stale":
            embed = discord.Embed(
                title="🚨 商品資料庫過久未更新",
                description=f"`catalog.db` 已超過 **{self.stale_minutes} 分鐘** 沒有成功同步紀錄，請檢查 `workstation` 的 `fms-sync`。",
                color=discord.Color.red(),
            )
            if last_ok_at is not None:
                embed.add_field(
                    name="最後成功更新",
                    value=format_discord_time(last_ok_at),
                    inline=False,
                )
            else:
                embed.add_field(
                    name="最後成功更新",
                    value="找不到資料庫或尚無成功紀錄",
                    inline=False,
                )
            if (
                status
                and status.latest_run
                and status.latest_run.status != "ok"
                and status.latest_run.error_message
            ):
                embed.add_field(
                    name="最近一次錯誤",
                    value=status.latest_run.error_message[:500],
                    inline=False,
                )

            sent_any = False
            for owner in owners:
                try:
                    await owner.send(embed=embed)
                    sent_any = True
                except discord.HTTPException as exc:
                    log.warning("Failed sending stale alert DM to owner %d: %s", owner.id, exc)
            if sent_any:
                self.state_db.set_meta("stale_last_alerted_at", now_iso)

        elif decision.action == "alert_recovered":
            embed = discord.Embed(
                title="✅ 商品資料庫已恢復更新",
                color=discord.Color.green(),
            )
            if last_ok_at is not None:
                embed.add_field(
                    name="最新更新時間",
                    value=format_discord_time(last_ok_at),
                    inline=False,
                )
            for owner in owners:
                try:
                    await owner.send(embed=embed)
                except discord.HTTPException as exc:
                    log.warning("Failed sending recovery DM to owner %d: %s", owner.id, exc)
            self.state_db.delete_meta("stale_last_alerted_at")

    @check_catalog_freshness.before_loop
    async def _before_catalog_freshness(self) -> None:
        await self.wait_until_ready()


def _register_commands(bot: FMSBot) -> None:
    @bot.tree.command(name="help", description="顯示 FindMeStore Bot 的所有指令說明")
    async def help_cmd(interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="📖 FindMeStore Bot 指令說明",
            description="提供商品查詢、個人預購截止私訊提醒，以及伺服器頻道的上架／完售／補貨／分級低庫存通知。",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="🔍 商品查詢",
            value=(
                "`/search [關鍵字] [分類] [藝人] [只看有貨]` — 搜尋或依分類瀏覽商品（分類支援中文如 `娃娃`、`立牌`）\n"
                "`/preorders [藝人]` — 列出目前進行中的預購商品\n"
                "`/low-stock [藝人] [門檻]` — 查詢低庫存商品（預設全部藝人、門檻 `50`）\n"
                "`/artists` — 查看所有藝人／品牌列表與支援的別名\n"
                "`/status` — 查看商品資料庫更新時間與同步狀態"
            ),
            inline=False,
        )
        embed.add_field(
            name="🔔 個人預購私訊訂閱（DM）",
            value=(
                "`/subscribe item <商品>` — 訂閱單一商品的預購截止提醒\n"
                "`/subscribe artist <藝人>` — 訂閱特定藝人／品牌的所有預購\n"
                "`/subscribe all` — 訂閱全部預購商品\n"
                "`/unsubscribe item|artist|all` — 取消對應訂閱\n"
                "`/my-subscriptions` — 查看目前的訂閱清單與偏好\n"
                "`/settings <remind_days>` — 設定提前提醒天數（預設 `7,3,1`）"
            ),
            inline=False,
        )
        embed.add_field(
            name="📢 伺服器頻道通知（需「管理頻道」權限）",
            value=(
                "`/channel setup [thresholds]` — 啟用此頻道通知（預設低庫存門檻 `50,10`）\n"
                "`/channel thresholds <門檻>` — 修改分級低庫存門檻（例如 `50,10` 或 `100,30,5`）\n"
                "`/channel toggle [new_item] [sold_out] [restock] [low_stock]` — 開關各類通知\n"
                "`/channel status` — 查看此頻道目前的設定\n"
                "`/channel remove` — 停用此頻道通知"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="artists", description="列出所有藝人 / 品牌與支援的別名")
    async def artists_cmd(interaction: discord.Interaction) -> None:
        vendors = bot.catalog.list_vendors_with_counts()
        if not vendors:
            await interaction.response.send_message(
                "目前資料庫中沒有任何藝人／品牌資料。", ephemeral=True
            )
            return

        lines: list[str] = []
        for vendor, count in vendors:
            aliases = VENDOR_ALIASES.get(vendor)
            if aliases:
                alias_str = " / ".join(aliases[:4])
                lines.append(f"• **{vendor}**（`{alias_str}`）— {count} 件")
            else:
                lines.append(f"• **{vendor}** — {count} 件")

        # Split into multiple embeds if description exceeds 3800 chars
        embeds: list[discord.Embed] = []
        buf: list[str] = []
        buf_len = 0
        for line in lines:
            if buf and buf_len + len(line) + 1 > 3800:
                embeds.append(
                    discord.Embed(
                        title=f"🎤 藝人 / 品牌列表（共 {len(vendors)} 個）"
                        if not embeds
                        else None,
                        description="\n".join(buf),
                        color=discord.Color.blurple(),
                    )
                )
                buf = []
                buf_len = 0
            buf.append(line)
            buf_len += len(line) + 1
        if buf:
            embeds.append(
                discord.Embed(
                    title=f"🎤 藝人 / 品牌列表（共 {len(vendors)} 個）"
                    if not embeds
                    else None,
                    description="\n".join(buf),
                    color=discord.Color.blurple(),
                )
            )

        embeds[-1].set_footer(
            text="訂閱藝人會自動包含聯名與所屬團體（V.W.P／Albemuth）；訂閱團體也會自動包含所有成員"
        )
        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    @bot.tree.command(name="status", description="顯示商品資料庫的更新狀態與統計")
    async def status_cmd(interaction: discord.Interaction) -> None:
        status = bot.catalog.get_status()
        if status is None:
            await interaction.response.send_message(
                "⚠️ 尚未找到商品資料庫（`catalog.db` 尚未建立或同步尚未完成）。",
                ephemeral=True,
            )
            return

        latest = status.latest_run
        last_ok = status.last_ok_run

        if latest is None:
            color = discord.Color.light_grey()
            state_label = "尚無同步紀錄"
        elif latest.status == "ok":
            color = discord.Color.green()
            state_label = f"✅ 正常（#{latest.id}，當次事件 {latest.event_count} 筆）"
        else:
            color = discord.Color.orange()
            err = (latest.error_message or "未知錯誤")[:150]
            state_label = f"⚠️ 最近一次失敗（#{latest.id}）：{err}"

        embed = discord.Embed(title="📊 商品資料庫更新狀態", color=color)
        embed.add_field(name="同步狀態", value=state_label, inline=False)

        if last_ok and last_ok.finished_at:
            embed.add_field(
                name="最後成功更新",
                value=format_discord_time(last_ok.finished_at),
                inline=False,
            )
        else:
            embed.add_field(name="最後成功更新", value="尚無成功紀錄", inline=False)

        if latest and latest.status != "ok" and latest.finished_at:
            embed.add_field(
                name="最近失敗時間",
                value=format_discord_time(latest.finished_at),
                inline=False,
            )

        embed.add_field(name="上架商品數", value=str(status.active_items), inline=True)
        embed.add_field(name="規格總數", value=str(status.active_variants), inline=True)
        embed.add_field(name="進行中預購", value=str(status.active_preorders), inline=True)

        # Owner-only DM summary: subscriber count + configured channels
        if interaction.guild is None and await bot.is_owner(interaction.user):
            user_cnt, sub_cnt = bot.state_db.get_subscription_stats()
            embed.add_field(
                name="👤 個人預購訂閱人數",
                value=f"{user_cnt} 人（共 {sub_cnt} 筆訂閱）",
                inline=False,
            )

            channels = bot.state_db.list_channels()
            if channels:
                ch_lines = []
                for cfg in channels:
                    guild = bot.get_guild(cfg.guild_id)
                    ch = bot.get_channel(cfg.channel_id)
                    g_name = guild.name if guild else f"Guild {cfg.guild_id}"
                    c_name = f"#{getattr(ch, 'name', cfg.channel_id)}"
                    t_str = ",".join(str(t) for t in cfg.low_stock_thresholds)
                    ch_lines.append(
                        f"• **{g_name}** / `{c_name}` (`{cfg.channel_id}`) — 門檻 `{t_str}`"
                    )
                embed.add_field(
                    name=f"📢 已設定通知頻道（{len(channels)} 個）",
                    value="\n".join(ch_lines)[:1024],
                    inline=False,
                )
            else:
                embed.add_field(
                    name="📢 已設定通知頻道（0 個）",
                    value="目前尚未設定任何通知頻道",
                    inline=False,
                )

            pending = bot.state_db.list_pending_channel_requests()
            if pending:
                p_lines = [
                    f"• **{r.guild_name}** / `#{r.channel_name}` (`{r.channel_id}`) — 申請人 `{r.requester_name}`"
                    for r in pending
                ]
                embed.add_field(
                    name=f"⏳ 待審核頻道申請（{len(pending)} 筆）",
                    value="\n".join(p_lines)[:1024],
                    inline=False,
                )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def item_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        items = bot.catalog.search_items(current, preorder_only=True, limit=25)
        if not items:
            items = bot.catalog.search_items(current, preorder_only=False, limit=25)
        return [
            app_commands.Choice(name=f"{it.title[:80]} ({it.vendor})"[:100], value=str(it.id))
            for it in items
        ]

    async def vendor_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        vendors = bot.catalog.list_vendors(current, limit=25)
        return [
            app_commands.Choice(name=format_vendor_choice_label(v), value=v)
            for v in vendors
        ]

    async def category_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        cats = bot.catalog.list_categories(current, limit=25)
        return [
            app_commands.Choice(name=format_category_choice_label(c), value=c)
            for c in cats
        ]

    @bot.tree.command(name="search", description="搜尋或依分類／藝人瀏覽 FindMeStore 商品")
    @app_commands.describe(
        query="商品名稱或關鍵字（可選）",
        category="商品分類或中文別名，例如 娃娃、立牌、手燈（可選）",
        artist="藝人／品牌或別名，例如 花譜、KAF、VWP（可選）",
        available_only="是否只顯示目前有貨可購買的商品（預設 False）",
    )
    @app_commands.autocomplete(category=category_autocomplete, artist=vendor_autocomplete)
    async def search_cmd(
        interaction: discord.Interaction,
        query: str | None = None,
        category: str | None = None,
        artist: str | None = None,
        available_only: bool = False,
    ) -> None:
        if not query and not category and not artist and not available_only:
            await interaction.response.send_message(
                "請至少指定一個條件（`query`、`category`、`artist` 或 `available_only:True`），例如 `/search category:娃娃`。",
                ephemeral=True,
            )
            return

        items, total = bot.catalog.browse_items(
            query=query,
            vendor=artist,
            category=category,
            available_only=available_only,
            limit=25,
        )
        if not items:
            await interaction.response.send_message(
                "找不到符合條件的商品。", ephemeral=True
            )
            return

        # Compact list mode when browsing > 5 matches (e.g. listing all plushies)
        if total > 5:
            lines: list[str] = []
            for it in items:
                avail_vs = [v for v in it.variants if v.available]
                if avail_vs:
                    tracked_qty = sum(v.quantity for v in avail_vs if v.quantity > 0)
                    st = f"庫存 {tracked_qty}" if tracked_qty > 0 else "有貨"
                    price = avail_vs[0].price
                else:
                    st = "完售"
                    price = it.variants[0].price if it.variants else "-"
                lines.append(
                    f"• [{it.title}]({it.link})（{it.vendor}）— ¥{price}（{st}）"
                )

            filter_parts = []
            if category:
                filter_parts.append(resolve_category_alias(category))
            if artist:
                filter_parts.append(resolve_vendor_alias(artist))
            if query:
                filter_parts.append(f"「{query}」")
            if available_only:
                filter_parts.append("僅有貨")
            title_suffix = " / ".join(filter_parts)

            embeds: list[discord.Embed] = []
            buf: list[str] = []
            buf_len = 0
            for line in lines:
                if buf and buf_len + len(line) + 1 > 3800:
                    embeds.append(
                        discord.Embed(
                            title=f"🔍 搜尋結果：{title_suffix}" if not embeds else None,
                            description="\n".join(buf),
                            color=discord.Color.blurple(),
                        )
                    )
                    buf = []
                    buf_len = 0
                buf.append(line)
                buf_len += len(line) + 1
            if buf:
                embeds.append(
                    discord.Embed(
                        title=f"🔍 搜尋結果：{title_suffix}" if not embeds else None,
                        description="\n".join(buf),
                        color=discord.Color.blurple(),
                    )
                )

            footer = (
                f"依上架時間由新到舊顯示前 {len(items)} 筆（共 {total} 筆符合）"
                if total > len(items)
                else f"共 {total} 筆符合（依上架時間由新到舊）"
            )
            embeds[-1].set_footer(text=footer)
            await interaction.response.send_message(embeds=embeds, ephemeral=True)
            return

        embeds = []
        for it in items:
            embed = discord.Embed(title=it.title, url=it.link, color=discord.Color.blurple())
            embed.add_field(name="藝人 / 品牌", value=it.vendor, inline=True)
            if it.product_type:
                embed.add_field(name="分類", value=it.product_type, inline=True)
            if it.preorder_end:
                embed.add_field(
                    name="預購截止",
                    value=format_discord_time(it.preorder_end),
                    inline=False,
                )
            if len(it.variants) == 1 and not it.variants[0].name:
                v = it.variants[0]
                st = (
                    str(v.quantity)
                    if (v.available and v.quantity > 0)
                    else ("有貨" if v.available else "完售")
                )
                embed.add_field(name="價格", value=f"¥{v.price}", inline=True)
                embed.add_field(name="庫存", value=st, inline=True)
            else:
                lines = []
                for v in it.variants[:6]:
                    st = (
                        f"庫存 {v.quantity}"
                        if (v.available and v.quantity > 0)
                        else ("有貨" if v.available else "完售")
                    )
                    lines.append(f"• {variant_label(v)} — ¥{v.price}（{st}）")
                if lines:
                    embed.add_field(name="規格", value="\n".join(lines), inline=False)
            if it.image_url:
                embed.set_thumbnail(url=it.image_url)
            embeds.append(embed)

        view = (
            build_item_subscribe_view(items[0].id)
            if len(items) == 1 and items[0].preorder_end
            else None
        )
        if view is not None:
            await interaction.response.send_message(embeds=embeds, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embeds=embeds, ephemeral=True)

    @bot.tree.command(name="preorders", description="列出目前進行中的預購商品")
    @app_commands.describe(artist="可選：篩選特定藝人 / 品牌")
    @app_commands.autocomplete(artist=vendor_autocomplete)
    async def preorders_cmd(
        interaction: discord.Interaction, artist: str | None = None
    ) -> None:
        items = bot.catalog.list_active_preorders(vendor=artist, limit=15)
        if not items:
            await interaction.response.send_message(
                "目前沒有進行中的預購商品。", ephemeral=True
            )
            return
        lines = []
        for it in items:
            end_str = (
                format_discord_time(it.preorder_end) if it.preorder_end else "-"
            )
            lines.append(f"• [{it.title}]({it.link})（{it.vendor}）— 截止 {end_str}")
        embed = discord.Embed(
            title=f"📅 預購中商品{f'（{resolve_vendor_alias(artist)}）' if artist else ''}",
            description="\n".join(lines)[:4000],
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="low-stock", description="查詢目前低於指定門檻的低庫存商品")
    @app_commands.describe(
        artist="可選：篩選特定藝人／品牌或別名（預設全部）",
        threshold="庫存門檻（預設 50）",
    )
    @app_commands.autocomplete(artist=vendor_autocomplete)
    async def low_stock_cmd(
        interaction: discord.Interaction,
        artist: str | None = None,
        threshold: app_commands.Range[int, 1, 10000] = 50,
    ) -> None:
        vendor_clean = artist.strip() if artist else None
        if vendor_clean and vendor_clean.casefold() == "all":
            vendor_clean = None
        display_vendor = resolve_vendor_alias(vendor_clean) if vendor_clean else None

        rows, total = bot.catalog.list_low_stock(
            vendor=vendor_clean, threshold=threshold, limit=25
        )
        if not rows:
            scope = f"「{display_vendor}」" if display_vendor else "全站"
            await interaction.response.send_message(
                f"目前{scope}沒有庫存 ≤ `{threshold}` 的商品。",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for item, var in rows:
            var_suffix = f" / {var.name}" if var.name else ""
            lines.append(
                f"• [{item.title}]({item.link})（{item.vendor}{var_suffix}）— 剩餘 **{var.quantity}** 件"
            )

        title_scope = f"（{display_vendor}）" if display_vendor else "（全部）"
        color = discord.Color.from_rgb(235, 69, 45) if threshold <= 10 else discord.Color.gold()

        embeds: list[discord.Embed] = []
        buf: list[str] = []
        buf_len = 0
        for line in lines:
            if buf and buf_len + len(line) + 1 > 3800:
                embeds.append(
                    discord.Embed(
                        title=f"⚠️ 低庫存商品 ≤ {threshold}{title_scope}"
                        if not embeds
                        else None,
                        description="\n".join(buf),
                        color=color,
                    )
                )
                buf = []
                buf_len = 0
            buf.append(line)
            buf_len += len(line) + 1
        if buf:
            embeds.append(
                discord.Embed(
                    title=f"⚠️ 低庫存商品 ≤ {threshold}{title_scope}"
                    if not embeds
                    else None,
                    description="\n".join(buf),
                    color=color,
                )
            )

        if total > len(rows):
            embeds[-1].set_footer(
                text=f"依庫存由少到多顯示前 {len(rows)} 筆（共 {total} 筆符合）"
            )
        else:
            embeds[-1].set_footer(text=f"共 {total} 筆符合（依庫存由少到多排序）")

        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    # --- Personal Preorder Subscriptions ---

    sub_group = app_commands.Group(name="subscribe", description="訂閱個人預購截止私訊提醒")

    @sub_group.command(name="item", description="訂閱單一商品的預購截止提醒")
    @app_commands.describe(item="選擇要訂閱的商品")
    @app_commands.autocomplete(item=item_autocomplete)
    async def sub_item_cmd(interaction: discord.Interaction, item: str) -> None:
        try:
            item_id = int(item)
        except ValueError:
            await interaction.response.send_message("請從自動完成清單中選擇商品。", ephemeral=True)
            return
        found = bot.catalog.get_item(item_id)
        if not found:
            await interaction.response.send_message("找不到該商品。", ephemeral=True)
            return
        added = bot.state_db.add_subscription(interaction.user.id, "item", str(item_id))
        msg = (
            f"✅ 已訂閱商品「{found.title}」的預購截止私訊提醒！"
            if added
            else f"ℹ️ 你已經訂閱過「{found.title}」了。"
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @sub_group.command(name="artist", description="訂閱特定藝人 / 品牌的所有預購商品（含聯名與別名）")
    @app_commands.describe(artist="藝人 / 品牌名稱或別名（如 花譜、KAF、RIM、VWP）")
    @app_commands.autocomplete(artist=vendor_autocomplete)
    async def sub_artist_cmd(interaction: discord.Interaction, artist: str) -> None:
        canonical = resolve_vendor_alias(artist)
        added = bot.state_db.add_subscription(interaction.user.id, "vendor", canonical)
        members = VENDOR_GROUPS.get(canonical)
        parent_groups = MEMBER_GROUPS.get(canonical)
        if members:
            extra = f"（含成員：{'／'.join(members)} 及聯名商品）"
        elif parent_groups:
            extra = f"（含所屬團體：{'／'.join(parent_groups)} 及聯名商品）"
        else:
            extra = "（含相關聯名商品）"
        msg = (
            f"✅ 已訂閱「{canonical}」{extra}的所有預購截止私訊提醒！"
            if added
            else f"ℹ️ 你已經訂閱過「{canonical}」了。"
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @sub_group.command(name="all", description="訂閱全部預購商品的截止提醒")
    async def sub_all_cmd(interaction: discord.Interaction) -> None:
        added = bot.state_db.add_subscription(interaction.user.id, "all", "*")
        msg = (
            "✅ 已訂閱全部預購商品的截止私訊提醒！"
            if added
            else "ℹ️ 你已經訂閱「全部預購商品」了。"
        )
        await interaction.response.send_message(msg, ephemeral=True)

    bot.tree.add_command(sub_group)

    unsub_group = app_commands.Group(name="unsubscribe", description="取消個人預購截止私訊提醒")

    @unsub_group.command(name="item", description="取消單一商品訂閱")
    @app_commands.autocomplete(item=item_autocomplete)
    async def unsub_item_cmd(interaction: discord.Interaction, item: str) -> None:
        removed = bot.state_db.remove_subscription(interaction.user.id, "item", item.strip())
        await interaction.response.send_message(
            "🔕 已取消該商品訂閱。" if removed else "你尚未訂閱該商品。",
            ephemeral=True,
        )

    @unsub_group.command(name="artist", description="取消藝人 / 品牌訂閱")
    @app_commands.describe(artist="要取消訂閱的藝人 / 品牌名稱或別名")
    @app_commands.autocomplete(artist=vendor_autocomplete)
    async def unsub_artist_cmd(interaction: discord.Interaction, artist: str) -> None:
        canonical = resolve_vendor_alias(artist)
        removed = bot.state_db.remove_subscription(
            interaction.user.id, "vendor", canonical
        ) or bot.state_db.remove_subscription(interaction.user.id, "vendor", artist)
        await interaction.response.send_message(
            f"🔕 已取消「{canonical}」訂閱。" if removed else f"你尚未訂閱「{canonical}」。",
            ephemeral=True,
        )

    @unsub_group.command(name="all", description="取消「全部預購商品」訂閱")
    async def unsub_all_cmd(interaction: discord.Interaction) -> None:
        removed = bot.state_db.remove_subscription(interaction.user.id, "all", "*")
        await interaction.response.send_message(
            "🔕 已取消「全部預購商品」訂閱。" if removed else "你尚未訂閱「全部預購商品」。",
            ephemeral=True,
        )

    bot.tree.add_command(unsub_group)

    @bot.tree.command(name="my-subscriptions", description="查看目前的個人預購訂閱與偏好設定")
    async def my_subs_cmd(interaction: discord.Interaction) -> None:
        prefs = bot.state_db.get_user_prefs(interaction.user.id)
        subs = bot.state_db.list_user_subscriptions(interaction.user.id)
        lines = []
        for s in subs:
            if s.sub_type == "all":
                lines.append("• **全部預購商品**")
            elif s.sub_type == "vendor":
                lines.append(f"• 藝人 / 品牌：`{s.target}`")
            elif s.sub_type == "item":
                it = bot.catalog.get_item(int(s.target))
                label = f"[{it.title}]({it.link})" if it else f"商品 ID `{s.target}`"
                lines.append(f"• 單一商品：{label}")
        embed = discord.Embed(title="🔔 我的預購提醒設定", color=discord.Color.blue())
        embed.add_field(
            name="提醒天數",
            value=", ".join(f"{d}天前" for d in prefs.remind_days),
            inline=False,
        )
        embed.add_field(
            name="訂閱項目",
            value="\n".join(lines) if lines else "目前沒有任何訂閱（使用 `/subscribe` 新增）",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="settings", description="設定個人預購提醒天數")
    @app_commands.describe(
        remind_days="提前提醒天數（逗號分隔），例如 7,3,1",
    )
    async def settings_cmd(
        interaction: discord.Interaction,
        remind_days: str,
    ) -> None:
        try:
            parsed_days = normalize_remind_days(_parse_int_csv(remind_days))
            if not parsed_days:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "提醒天數格式錯誤，請輸入正整數並用逗號分隔，例如 `7,3,1`。",
                ephemeral=True,
            )
            return

        prefs = bot.state_db.upsert_user_prefs(
            interaction.user.id, remind_days=parsed_days
        )
        await interaction.response.send_message(
            f"✅ 已更新個人提醒天數：`{','.join(str(d) for d in prefs.remind_days)}` 天前。",
            ephemeral=True,
        )

    # --- Server Channel Config (Channel Admins or Bot Owner) ---

    class ChannelGroup(app_commands.Group):
        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if await bot.is_owner(interaction.user):
                return True
            if (
                isinstance(interaction.user, discord.Member)
                and interaction.permissions.manage_channels
            ):
                return True
            await interaction.response.send_message(
                "❌ 此指令僅限頻道管理員或 Bot 擁有者使用。",
                ephemeral=True,
            )
            return False

    ch_group = ChannelGroup(
        name="channel",
        description="設定此頻道的上架 / 完售 / 低庫存通知",
        guild_only=True,
    )

    @ch_group.command(name="setup", description="啟用此頻道的商品變動通知")
    @app_commands.describe(
        thresholds="低庫存分級門檻（逗號分隔，預設 50,10）",
    )
    async def ch_setup_cmd(
        interaction: discord.Interaction,
        thresholds: str = "50,10",
    ) -> None:
        assert interaction.guild_id is not None and interaction.channel_id is not None
        try:
            parsed = normalize_thresholds(_parse_int_csv(thresholds))
            if not parsed:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "門檻格式錯誤，請輸入正整數並用逗號分隔，例如 `50,10`。", ephemeral=True
            )
            return

        is_owner = await bot.is_owner(interaction.user)
        existing = bot.state_db.get_channel(interaction.channel_id)

        if is_owner or existing is not None:
            cfg = bot.state_db.upsert_channel(
                interaction.channel_id,
                interaction.guild_id,
                thresholds=parsed,
            )
            bot.state_db.delete_pending_channel_request(interaction.channel_id)
            await interaction.response.send_message(
                f"✅ 已在此頻道啟用通知！\n"
                f"• 低庫存分級門檻：`{', '.join(str(t) for t in cfg.low_stock_thresholds)}`",
                ephemeral=True,
            )
            return

        # Non-owner channel admin requesting a new channel -> require owner approval
        guild_name = interaction.guild.name if interaction.guild else str(interaction.guild_id)
        channel_name = getattr(interaction.channel, "name", str(interaction.channel_id))
        requester_name = str(interaction.user)

        req = bot.state_db.upsert_pending_channel_request(
            channel_id=interaction.channel_id,
            guild_id=interaction.guild_id,
            guild_name=guild_name,
            channel_name=channel_name,
            requester_id=interaction.user.id,
            requester_name=requester_name,
            thresholds=parsed,
        )

        owners = await bot._get_owner_users()
        t_str = ", ".join(str(t) for t in req.low_stock_thresholds)
        review_embed = discord.Embed(
            title="📩 新的頻道通知啟用申請",
            color=discord.Color.gold(),
        )
        review_embed.add_field(name="伺服器", value=f"{guild_name} (`{req.guild_id}`)", inline=False)
        review_embed.add_field(name="頻道", value=f"#{channel_name} (`{req.channel_id}`)", inline=False)
        review_embed.add_field(
            name="申請人",
            value=f"<@{req.requester_id}> (`{requester_name}`)",
            inline=True,
        )
        review_embed.add_field(name="申請門檻", value=f"`{t_str}`", inline=True)

        view = build_channel_approval_view(req.channel_id)
        for owner in owners:
            try:
                await owner.send(embed=review_embed, view=view)
            except discord.HTTPException as exc:
                log.warning("Failed sending channel approval DM to owner %d: %s", owner.id, exc)

        owner_contact = (
            " 或直接私訊聯絡 " + " / ".join(f"<@{o.id}>" for o in owners)
            if owners
            else "，或直接私訊聯絡 Bot 擁有者"
        )
        await interaction.response.send_message(
            f"📨 已送出此頻道的通知啟用申請！\n"
            f"請等待 Bot 擁有者審核通過{owner_contact}。",
            ephemeral=True,
        )

    @ch_group.command(name="thresholds", description="修改此頻道的低庫存分級門檻")
    @app_commands.describe(thresholds="低庫存門檻（逗號分隔），例如 50,10 或 100,30,5")
    async def ch_thresholds_cmd(
        interaction: discord.Interaction, thresholds: str
    ) -> None:
        assert interaction.guild_id is not None and interaction.channel_id is not None
        current = bot.state_db.get_channel(interaction.channel_id)
        if not current:
            await interaction.response.send_message(
                "此頻道尚未啟用通知，請先執行 `/channel setup`。", ephemeral=True
            )
            return
        try:
            parsed = normalize_thresholds(_parse_int_csv(thresholds))
            if not parsed:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "門檻格式錯誤，請輸入正整數並用逗號分隔，例如 `50,10`。", ephemeral=True
            )
            return
        cfg = bot.state_db.upsert_channel(
            current.channel_id,
            current.guild_id,
            timezone=current.timezone,
            thresholds=parsed,
            notify_new_item=current.notify_new_item,
            notify_new_collection=current.notify_new_collection,
            notify_sold_out=current.notify_sold_out,
            notify_restock=current.notify_restock,
            notify_low_stock=current.notify_low_stock,
        )
        await interaction.response.send_message(
            f"✅ 已更新低庫存分級門檻為：`{', '.join(str(t) for t in cfg.low_stock_thresholds)}`",
            ephemeral=True,
        )

    @ch_group.command(name="toggle", description="開關此頻道的各類通知")
    async def ch_toggle_cmd(
        interaction: discord.Interaction,
        new_item: bool | None = None,
        new_collection: bool | None = None,
        sold_out: bool | None = None,
        restock: bool | None = None,
        low_stock: bool | None = None,
    ) -> None:
        assert interaction.channel_id is not None
        current = bot.state_db.get_channel(interaction.channel_id)
        if not current:
            await interaction.response.send_message(
                "此頻道尚未啟用通知，請先執行 `/channel setup`。", ephemeral=True
            )
            return
        cfg = bot.state_db.upsert_channel(
            current.channel_id,
            current.guild_id,
            timezone=current.timezone,
            thresholds=current.low_stock_thresholds,
            notify_new_item=current.notify_new_item if new_item is None else new_item,
            notify_new_collection=(
                current.notify_new_collection
                if new_collection is None
                else new_collection
            ),
            notify_sold_out=current.notify_sold_out if sold_out is None else sold_out,
            notify_restock=current.notify_restock if restock is None else restock,
            notify_low_stock=current.notify_low_stock if low_stock is None else low_stock,
        )
        await interaction.response.send_message(
            f"✅ 已更新通知開關：\n"
            f"• 新上架：{'開' if cfg.notify_new_item else '關'}\n"
            f"• 新專區：{'開' if cfg.notify_new_collection else '關'}\n"
            f"• 完售：{'開' if cfg.notify_sold_out else '關'}\n"
            f"• 補貨：{'開' if cfg.notify_restock else '關'}\n"
            f"• 低庫存：{'開' if cfg.notify_low_stock else '關'}",
            ephemeral=True,
        )

    @ch_group.command(name="status", description="查看此頻道目前的通知設定")
    async def ch_status_cmd(interaction: discord.Interaction) -> None:
        assert interaction.channel_id is not None
        cfg = bot.state_db.get_channel(interaction.channel_id)
        if not cfg:
            await interaction.response.send_message(
                "此頻道尚未啟用通知（可用 `/channel setup` 啟用）。", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"📢 **頻道通知設定**\n"
            f"• 低庫存分級門檻：`{', '.join(str(t) for t in cfg.low_stock_thresholds)}`\n"
            f"• 新上架：{'開' if cfg.notify_new_item else '關'} ｜ 新專區：{'開' if cfg.notify_new_collection else '關'} ｜ 完售：{'開' if cfg.notify_sold_out else '關'} ｜ 補貨：{'開' if cfg.notify_restock else '關'} ｜ 低庫存：{'開' if cfg.notify_low_stock else '關'}",
            ephemeral=True,
        )

    @ch_group.command(name="remove", description="停用並移除此頻道的通知設定")
    async def ch_remove_cmd(interaction: discord.Interaction) -> None:
        assert interaction.channel_id is not None
        removed = bot.state_db.remove_channel(interaction.channel_id)
        await interaction.response.send_message(
            "🗑️ 已停用此頻道的通知。" if removed else "此頻道原本就沒有啟用通知。",
            ephemeral=True,
        )

    bot.tree.add_command(ch_group)

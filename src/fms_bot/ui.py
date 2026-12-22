from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Sequence

import discord

from .catalog_reader import CatalogCollection, CatalogItem, CatalogVariant
from .state_db import BotStateDB


def format_discord_time(dt: datetime, *, include_relative: bool = True) -> str:
    """Format a datetime using Discord's native per-viewer timestamp tags."""
    ts = int(dt.timestamp())
    if include_relative:
        return f"<t:{ts}:f>（<t:{ts}:R>）"
    return f"<t:{ts}:f>"


def variant_label(variant: CatalogVariant) -> str:
    return variant.name if variant.name else "預設規格"


def build_new_collection_embed(col: CatalogCollection) -> discord.Embed:
    embed = discord.Embed(
        title=f"🎉 新專區上線：{col.title}",
        url=col.link,
        color=discord.Color.purple(),
    )
    embed.add_field(name="商品數量", value=f"{col.products_count} 件", inline=True)
    embed.add_field(
        name="更新 / 上架時間",
        value=format_discord_time(col.updated_at),
        inline=False,
    )
    embed.add_field(
        name="專區建立時間",
        value=format_discord_time(col.published_at, include_relative=False),
        inline=False,
    )
    if col.image_url:
        embed.set_image(url=col.image_url)
    return embed


def _apply_stock_updated_footer(
    embed: discord.Embed, stock_updated_at: datetime | None
) -> discord.Embed:
    if stock_updated_at is not None:
        embed.timestamp = stock_updated_at
        embed.set_footer(text="🔄 庫存已自動更新")
    return embed


def build_new_item_embed(
    item: CatalogItem, *, stock_updated_at: datetime | None = None
) -> discord.Embed:
    embed = discord.Embed(
        title=f"🆕 新上架：{item.title}",
        url=item.link,
        color=discord.Color.green(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    embed.add_field(name="分類", value=item.product_type or "-", inline=True)
    if item.preorder_end:
        embed.add_field(
            name="預購截止",
            value=format_discord_time(item.preorder_end),
            inline=False,
        )
    if item.variants:
        if len(item.variants) == 1 and not item.variants[0].name:
            v = item.variants[0]
            status = (
                f"{v.quantity}"
                if (v.available and v.quantity > 0)
                else ("有貨" if v.available else "完售")
            )
            embed.add_field(name="價格", value=f"¥{v.price}", inline=True)
            embed.add_field(name="庫存", value=status, inline=True)
        else:
            lines = []
            for v in item.variants[:10]:
                status = (
                    f"庫存 {v.quantity}"
                    if (v.available and v.quantity > 0)
                    else ("有貨" if v.available else "完售")
                )
                lines.append(f"• {variant_label(v)} — ¥{v.price}（{status}）")
            if len(item.variants) > 10:
                lines.append(f"... 共 {len(item.variants)} 種規格")
            embed.add_field(name="規格", value="\n".join(lines), inline=False)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return _apply_stock_updated_footer(embed, stock_updated_at)


def _variant_status_text(v: CatalogVariant) -> str:
    if v.available and v.quantity > 0:
        return f"庫存 {v.quantity}"
    return "有貨" if v.available else "完售"


def _add_all_variants_field(
    embed: discord.Embed,
    item: CatalogItem,
    *,
    highlight_variant_id: int | None = None,
    field_name: str = "所有規格庫存",
) -> None:
    """For multi-variant items, append a field listing all variants with the triggering one highlighted."""
    if not item.variants or (len(item.variants) == 1 and not item.variants[0].name):
        return

    display_variants = list(item.variants[:10])
    if highlight_variant_id is not None and not any(
        v.id == highlight_variant_id for v in display_variants
    ):
        match = next((v for v in item.variants if v.id == highlight_variant_id), None)
        if match is not None:
            display_variants[-1] = match

    lines = []
    for v in display_variants:
        label = variant_label(v)
        status = _variant_status_text(v)
        if highlight_variant_id is not None and v.id == highlight_variant_id:
            lines.append(f"👉 **{label}** — ¥{v.price}（**{status}**）")
        else:
            lines.append(f"• {label} — ¥{v.price}（{status}）")
    if len(item.variants) > 10:
        lines.append(f"... 共 {len(item.variants)} 種規格")
    embed.add_field(name=field_name, value="\n".join(lines)[:1024], inline=False)


def build_sold_out_embed(
    item: CatalogItem,
    variant: CatalogVariant,
    *,
    stock_updated_at: datetime | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=f"❌ 已完售：{item.title}",
        url=item.link,
        color=discord.Color.red(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    if variant.name:
        embed.add_field(name="本次通知規格", value=f"**{variant.name}**", inline=True)
    embed.add_field(name="價格", value=f"¥{variant.price}", inline=True)
    if len(item.variants) > 1:
        _add_all_variants_field(embed, item, highlight_variant_id=variant.id)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return _apply_stock_updated_footer(embed, stock_updated_at)


def build_restock_embed(
    item: CatalogItem,
    variant: CatalogVariant,
    *,
    stock_updated_at: datetime | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=f"🔄 補貨通知：{item.title}",
        url=item.link,
        color=discord.Color.teal(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    if variant.name:
        embed.add_field(name="本次通知規格", value=f"**{variant.name}**", inline=True)
    qty_str = (
        str(variant.quantity)
        if (variant.available and variant.quantity > 0)
        else ("有貨" if variant.available else "已完售")
    )
    embed.add_field(name="目前庫存", value=qty_str, inline=True)
    if len(item.variants) > 1:
        _add_all_variants_field(embed, item, highlight_variant_id=variant.id)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return _apply_stock_updated_footer(embed, stock_updated_at)


def _low_stock_style(
    threshold: int, thresholds: Sequence[int] | None = None
) -> tuple[str, discord.Color]:
    """Return (title_prefix, embed_color) scaled by severity tier."""
    sorted_t = sorted({int(t) for t in (thresholds or ()) if int(t) > 0}, reverse=True)
    if len(sorted_t) >= 2 and threshold <= sorted_t[-1]:
        return f"🔥 庫存告急（≤ {threshold}）", discord.Color.from_rgb(235, 69, 45)
    if len(sorted_t) >= 3 and threshold < sorted_t[0]:
        return f"⚠️ 低庫存警告（≤ {threshold}）", discord.Color.orange()
    if not sorted_t and threshold <= 10:
        return f"🔥 庫存告急（≤ {threshold}）", discord.Color.from_rgb(235, 69, 45)
    return f"⚠️ 低庫存警告（≤ {threshold}）", discord.Color.gold()


def build_low_stock_embed(
    item: CatalogItem,
    variant: CatalogVariant,
    threshold: int,
    old_quantity: int | None,
    *,
    thresholds: Sequence[int] | None = None,
    stock_updated_at: datetime | None = None,
) -> discord.Embed:
    prefix, color = _low_stock_style(threshold, thresholds)
    embed = discord.Embed(
        title=f"{prefix}：{item.title}",
        url=item.link,
        color=color,
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    if variant.name:
        embed.add_field(name="本次通知規格", value=f"**{variant.name}**", inline=True)
    if not variant.available:
        qty_text = "**已完售**"
    elif old_quantity is not None:
        qty_text = f"{old_quantity} → **{variant.quantity}**"
    else:
        qty_text = f"**{variant.quantity}**"
    embed.add_field(name="剩餘庫存", value=qty_text, inline=True)
    if len(item.variants) > 1:
        _add_all_variants_field(embed, item, highlight_variant_id=variant.id)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return _apply_stock_updated_footer(embed, stock_updated_at)


def preorder_end_key(dt: datetime) -> str:
    """Group preorders by exact UTC end timestamp."""
    return dt.astimezone(timezone.utc).isoformat()


def build_preorder_dm_embed(item: CatalogItem, days_before: int) -> discord.Embed:
    end_str = format_discord_time(item.preorder_end) if item.preorder_end else "-"
    embed = discord.Embed(
        title=f"⏰ 預購即將截止（剩餘 ≤ {days_before} 天）",
        description=f"[{item.title}]({item.link})",
        color=discord.Color.blue(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    embed.add_field(name="截止時間", value=end_str, inline=True)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return embed


def build_grouped_preorder_dm_batches(
    items: Sequence[CatalogItem],
    days_before: int,
    *,
    items_per_embed: int = 8,
    embeds_per_message: int = 10,
) -> list[tuple[str, list[discord.Embed]]]:
    """
    Build merged DM message batches for preorder items expiring on the same day.
    Returns a list of (content_header, embeds) tuples.
    """
    if not items:
        return []

    sorted_items = sorted(
        items,
        key=lambda it: (
            it.preorder_end or datetime.max.replace(tzinfo=timezone.utc),
            it.vendor,
            it.title,
        ),
    )

    unique_ends = {it.preorder_end for it in sorted_items if it.preorder_end is not None}
    shared_end = next(iter(unique_ends)) if len(unique_ends) == 1 else None

    batches: list[tuple[str, list[discord.Embed]]] = []
    idx = 0
    total = len(sorted_items)
    while idx < total:
        embeds: list[discord.Embed] = []
        batch_count = 0
        while len(embeds) < embeds_per_message and idx < total:
            chunk = sorted_items[idx : idx + items_per_embed]
            lines = []
            for it in chunk:
                if shared_end is not None or it.preorder_end is None:
                    lines.append(f"• [{it.title}]({it.link})（{it.vendor}）")
                else:
                    lines.append(
                        f"• [{it.title}]({it.link})（{it.vendor}）— {format_discord_time(it.preorder_end)}"
                    )

            desc = "\n".join(lines)
            if shared_end is not None and len(embeds) == 0:
                desc = f"截止時間：{format_discord_time(shared_end)}\n\n{desc}"

            embed = discord.Embed(
                description=desc[:4096],
                color=discord.Color.blue(),
            )
            if len(embeds) == 0 and chunk[0].image_url:
                embed.set_thumbnail(url=chunk[0].image_url)
            embeds.append(embed)
            batch_count += len(chunk)
            idx += len(chunk)

        header = f"### ⏰ 預購即將截止（剩餘 ≤ {days_before} 天）— 以下 {batch_count} 件商品"
        batches.append((header, embeds))

    return batches


def build_grouped_preorder_ended_batches(
    items: Sequence[CatalogItem],
    *,
    items_per_embed: int = 8,
    embeds_per_message: int = 10,
) -> list[tuple[str, list[discord.Embed]]]:
    """
    Build merged channel message batches for preorder items that ended at the same time.
    Returns a list of (content_header, embeds) tuples.
    """
    if not items:
        return []

    sorted_items = sorted(items, key=lambda it: (it.vendor, it.title))
    unique_ends = {it.preorder_end for it in sorted_items if it.preorder_end is not None}
    shared_end = next(iter(unique_ends)) if len(unique_ends) == 1 else None

    batches: list[tuple[str, list[discord.Embed]]] = []
    idx = 0
    total = len(sorted_items)
    while idx < total:
        embeds: list[discord.Embed] = []
        batch_count = 0
        while len(embeds) < embeds_per_message and idx < total:
            chunk = sorted_items[idx : idx + items_per_embed]
            lines = [f"• [{it.title}]({it.link})（{it.vendor}）" for it in chunk]
            desc = "\n".join(lines)
            if shared_end is not None and len(embeds) == 0:
                desc = f"截止時間：{format_discord_time(shared_end)}\n\n{desc}"

            embed = discord.Embed(
                description=desc[:4096],
                color=discord.Color.light_grey(),
            )
            if len(embeds) == 0 and chunk[0].image_url:
                embed.set_thumbnail(url=chunk[0].image_url)
            embeds.append(embed)
            batch_count += len(chunk)
            idx += len(chunk)

        header = f"### ⌛ 預購已截止 — 以下 {batch_count} 件商品"
        batches.append((header, embeds))

    return batches


class SubscribeItemButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fms:sub:item:(?P<item_id>[0-9]+)",
):
    """Persistent button allowing any user to toggle personal preorder alerts for an item."""

    def __init__(self, item_id: int):
        super().__init__(
            discord.ui.Button(
                label="🔔 訂閱 / 取消預購提醒",
                style=discord.ButtonStyle.primary,
                custom_id=f"fms:sub:item:{item_id}",
            )
        )
        self.item_id = item_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> SubscribeItemButton:
        return cls(int(match["item_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        client = interaction.client
        state_db: BotStateDB = client.state_db  # type: ignore[attr-defined]
        subscribed = state_db.toggle_subscription(
            interaction.user.id, "item", str(self.item_id)
        )
        if subscribed:
            await interaction.response.send_message(
                "✅ 已訂閱此商品的預購截止私訊提醒！可用 `/my-subscriptions` 或 `/settings` 管理。",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "🔕 已取消此商品的預購截止提醒。",
                ephemeral=True,
            )


def build_item_subscribe_view(item_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(SubscribeItemButton(item_id))
    return view


class ApproveChannelButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fms:ch_approve:(?P<channel_id>[0-9]+)",
):
    """Persistent owner-only button to approve a pending channel setup request."""

    def __init__(self, channel_id: int):
        super().__init__(
            discord.ui.Button(
                label="✅ 核准啟用",
                style=discord.ButtonStyle.success,
                custom_id=f"fms:ch_approve:{channel_id}",
            )
        )
        self.channel_id = channel_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> ApproveChannelButton:
        return cls(int(match["channel_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        if not await bot.is_owner(interaction.user):  # type: ignore[attr-defined]
            await interaction.response.send_message("❌ 僅限 Bot 擁有者審核。", ephemeral=True)
            return

        state_db: BotStateDB = bot.state_db  # type: ignore[attr-defined]
        req = state_db.get_pending_channel_request(self.channel_id)
        if req is None:
            await interaction.response.edit_message(
                content="ℹ️ 此申請已處理過或不存在。", view=None
            )
            return

        cfg = state_db.upsert_channel(
            req.channel_id,
            req.guild_id,
            thresholds=req.low_stock_thresholds,
        )
        state_db.delete_pending_channel_request(req.channel_id)

        t_str = ", ".join(str(t) for t in cfg.low_stock_thresholds)
        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        if embed is not None:
            embed.color = discord.Color.green()
            embed.title = "✅ 已核准頻道通知申請"
            await interaction.response.edit_message(embed=embed, view=None)
        else:
            await interaction.response.edit_message(
                content=f"✅ 已核准 `{req.guild_name} / #{req.channel_name}`（門檻 `{t_str}`）",
                view=None,
            )

        # Notify the approved channel (best-effort)
        try:
            channel = bot.get_channel(req.channel_id) or await bot.fetch_channel(req.channel_id)
            if isinstance(channel, discord.abc.Messageable):
                await channel.send(
                    f"✅ Bot 擁有者已核准此頻道的商品變動通知！（低庫存分級門檻：`{t_str}`）\nかふかふ🌸"
                )
        except discord.HTTPException:
            pass


class RejectChannelButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fms:ch_reject:(?P<channel_id>[0-9]+)",
):
    """Persistent owner-only button to reject a pending channel setup request."""

    def __init__(self, channel_id: int):
        super().__init__(
            discord.ui.Button(
                label="❌ 拒絕申請",
                style=discord.ButtonStyle.danger,
                custom_id=f"fms:ch_reject:{channel_id}",
            )
        )
        self.channel_id = channel_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> RejectChannelButton:
        return cls(int(match["channel_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        if not await bot.is_owner(interaction.user):  # type: ignore[attr-defined]
            await interaction.response.send_message("❌ 僅限 Bot 擁有者審核。", ephemeral=True)
            return

        state_db: BotStateDB = bot.state_db  # type: ignore[attr-defined]
        req = state_db.get_pending_channel_request(self.channel_id)
        if req is None:
            await interaction.response.edit_message(
                content="ℹ️ 此申請已處理過或不存在。", view=None
            )
            return

        state_db.delete_pending_channel_request(req.channel_id)

        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        if embed is not None:
            embed.color = discord.Color.red()
            embed.title = "❌ 已拒絕頻道通知申請"
            await interaction.response.edit_message(embed=embed, view=None)
        else:
            await interaction.response.edit_message(
                content=f"❌ 已拒絕 `{req.guild_name} / #{req.channel_name}` 的申請。",
                view=None,
            )

        # Notify applicant via DM (best-effort)
        try:
            user = bot.get_user(req.requester_id) or await bot.fetch_user(req.requester_id)
            await user.send(
                f"很抱歉，你在 `{req.guild_name}` / `#{req.channel_name}` 提交的商品通知啟用申請未獲核准；如有需要可直接私訊聯絡 Bot 擁有者。"
            )
        except discord.HTTPException:
            pass


def build_channel_approval_view(channel_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ApproveChannelButton(channel_id))
    view.add_item(RejectChannelButton(channel_id))
    return view

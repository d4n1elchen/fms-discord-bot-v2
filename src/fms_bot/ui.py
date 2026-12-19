from __future__ import annotations

import re
from datetime import datetime

import discord
import pytz

from .catalog_reader import CatalogItem, CatalogVariant
from .state_db import BotStateDB


def format_local_time(dt: datetime, tz_name: str) -> str:
    try:
        tz = pytz.timezone(tz_name)
    except pytz.UnknownTimeZoneError:
        tz = pytz.timezone("Asia/Taipei")
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")


def variant_label(variant: CatalogVariant) -> str:
    return variant.name if variant.name else "預設規格"


def build_new_item_embed(item: CatalogItem, tz_name: str) -> discord.Embed:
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
            value=format_local_time(item.preorder_end, tz_name),
            inline=False,
        )
    if item.variants:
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
    return embed


def build_sold_out_embed(item: CatalogItem, variant: CatalogVariant) -> discord.Embed:
    embed = discord.Embed(
        title=f"❌ 已完售：{item.title}",
        url=item.link,
        color=discord.Color.red(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    embed.add_field(name="規格", value=variant_label(variant), inline=True)
    embed.add_field(name="價格", value=f"¥{variant.price}", inline=True)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return embed


def build_restock_embed(item: CatalogItem, variant: CatalogVariant) -> discord.Embed:
    embed = discord.Embed(
        title=f"🔄 補貨通知：{item.title}",
        url=item.link,
        color=discord.Color.teal(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    embed.add_field(name="規格", value=variant_label(variant), inline=True)
    qty_str = str(variant.quantity) if variant.quantity > 0 else "有貨"
    embed.add_field(name="目前庫存", value=qty_str, inline=True)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return embed


def build_low_stock_embed(
    item: CatalogItem,
    variant: CatalogVariant,
    threshold: int,
    old_quantity: int | None,
) -> discord.Embed:
    embed = discord.Embed(
        title=f"⚠️ 低庫存警告（≤ {threshold}）：{item.title}",
        url=item.link,
        color=discord.Color.orange(),
    )
    embed.add_field(name="藝人 / 品牌", value=item.vendor, inline=True)
    embed.add_field(name="規格", value=variant_label(variant), inline=True)
    qty_text = (
        f"{old_quantity} → **{variant.quantity}**"
        if old_quantity is not None
        else f"**{variant.quantity}**"
    )
    embed.add_field(name="剩餘庫存", value=qty_text, inline=True)
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return embed


def build_preorder_dm_embed(
    item: CatalogItem, days_before: int, tz_name: str
) -> discord.Embed:
    end_str = (
        format_local_time(item.preorder_end, tz_name) if item.preorder_end else "-"
    )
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

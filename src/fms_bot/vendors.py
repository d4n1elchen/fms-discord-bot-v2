from __future__ import annotations

import re
from typing import Iterable

# Canonical FindMeStore vendor name -> common aliases (English / romaji / shorthand)
VENDOR_ALIASES: dict[str, tuple[str, ...]] = {
    "花譜": ("KAF", "花", "かふ"),
    "理芽": ("RIM", "芽", "りめ"),
    "春猿火": ("HARUSARUHI", "HARU", "春", "はるさるひ"),
    "ヰ世界情緒": ("ISEKAIJOUCHO", "JOUCHO", "情緒", "情", "いせかいじょうちょ"),
    "幸祜": ("KOKO", "幸", "ここ"),
    "V.W.P": ("VWP", "魔女"),
    "CIEL": ("シエル",),
    "明透": ("ASU", "あす"),
    "存流": ("ARU", "ある"),
    "Albemuth": ("アルベマス",),
    "DUSTCELL": ("ダストセル",),
    "VALIS": ("ヴァリス",),
    "梓川": ("AZSAGAWA", "AZUSAGAWA", "あずさがわ"),
    "詩道": ("SHIDOU", "SHIDO", "しどう"),
    "廻花": ("KAIKA", "かいか"),
    "琶舞": ("BEMA", "べま"),
    "少女革命計画": ("SHOUJO KAKUMEI", "SKK", "少革"),
    "神椿市建設中。": ("KAMITSUBAKI CITY", "神椿市建設中", "建設中"),
    "KAMITSUBAKI CARD GAME（神椿TCG）": ("TCG", "神椿TCG", "CARD GAME"),
    "KAMITSUBAKI STUDIO": ("KAMITSUBAKI", "神椿"),
    "音楽的同位体": ("CEVIO", "VOICEPEAK", "可不", "星界", "裏命", "狐子", "羽累"),
    "獅子志司": ("SHISHISHISHI", "しししし"),
    "空爽": ("KUSOU", "くそう"),
    "雨宿り": ("AMAYADORI", "あまやどり"),
    "御伽噺": ("OTOGIBANASHI", "おとぎばなし"),
    "跳亜": ("TOA", "とあ"),
    "大沼パセリ": ("ONUMA PARSLEY", "PARSLEY"),
    "平田義久": ("HIRATA YOSHIHISA",),
    "ど〜ぱみん": ("DOPAMINE", "どーぱみん"),
}

# Group vendor -> member vendors automatically matched when subscribing to the group
VENDOR_GROUPS: dict[str, tuple[str, ...]] = {
    "V.W.P": ("花譜", "理芽", "春猿火", "ヰ世界情緒", "幸祜"),
    "Albemuth": ("明透", "存流"),
}

# Member vendor -> parent groups automatically matched when subscribing to the member
MEMBER_GROUPS: dict[str, tuple[str, ...]] = {}
for _grp, _members in VENDOR_GROUPS.items():
    for _m in _members:
        MEMBER_GROUPS[_m] = MEMBER_GROUPS.get(_m, ()) + (_grp,)

_COLLAB_SPLIT_RE = re.compile(r"[×xX・＋+／/&_]+")


def _norm(s: str) -> str:
    return s.strip().casefold()


# Precomputed alias -> canonical lookup (exact normalized match)
_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _canonical, _aliases in VENDOR_ALIASES.items():
    _ALIAS_TO_CANONICAL[_norm(_canonical)] = _canonical
    for _alias in _aliases:
        _ALIAS_TO_CANONICAL[_norm(_alias)] = _canonical


def resolve_vendor_alias(raw: str) -> str:
    """Resolve an alias (e.g. 'KAF', 'kaf', 'RIM') to its canonical FindMeStore vendor name."""
    cleaned = raw.strip()
    if not cleaned:
        return cleaned
    return _ALIAS_TO_CANONICAL.get(_norm(cleaned), cleaned)


def vendor_matches(subscribed_vendor: str, item_vendor: str) -> bool:
    """
    Return True if `item_vendor` matches `subscribed_vendor`.

    Supports:
    - Exact match (case-insensitive)
    - Alias resolution (e.g. subscribed 'KAF' matches '花譜' and '花譜×理芽')
    - Group expansion (e.g. subscribed 'V.W.P' also matches its 5 members and their collabs)
    - Collaboration / compound vendor names (e.g. '花譜' matches '花譜×理芽',
      '明透' matches '明透・琶舞', '神椿市建設中。' matches 'REGENERATE_神椿市建設中。')
    """
    sub_canon = resolve_vendor_alias(subscribed_vendor)
    item_canon = resolve_vendor_alias(item_vendor)

    sub_n = _norm(sub_canon)
    item_n = _norm(item_canon)
    if not sub_n or not item_n:
        return False

    if sub_n == item_n:
        return True

    # Expand group subscriptions (e.g. V.W.P -> 5 members)
    members = VENDOR_GROUPS.get(sub_canon)
    if members and any(vendor_matches(m, item_canon) for m in members):
        return True

    # Match parent group when subscribing to an individual member (e.g. 花譜 -> V.W.P)
    # Does NOT expand sideways to other members' solo items.
    parent_groups = MEMBER_GROUPS.get(sub_canon)
    if parent_groups and item_canon in parent_groups:
        return True

    # Split compound / collab vendor names into tokens
    tokens = [t.strip() for t in _COLLAB_SPLIT_RE.split(item_n) if t.strip()]
    if sub_n in tokens:
        return True

    # Also allow substring match for CJK / multi-char compound names (e.g. REGENERATE_神椿市建設中。)
    if len(sub_n) >= 2 and sub_n in item_n:
        return True

    return False


def format_vendor_choice_label(vendor: str) -> str:
    """Format a vendor label for Discord autocomplete, showing primary alias if any."""
    aliases = VENDOR_ALIASES.get(vendor)
    if aliases:
        return f"{vendor} ({aliases[0]})"[:100]
    return vendor[:100]


def filter_vendors_with_aliases(
    vendors: Iterable[str], query: str, limit: int = 25
) -> list[str]:
    """Filter available vendor names matching either the vendor name or any of its aliases."""
    q = _norm(query)
    if not q:
        return list(vendors)[:limit]

    exact: list[str] = []
    partial: list[str] = []
    for v in vendors:
        v_n = _norm(v)
        aliases_n = [_norm(a) for a in VENDOR_ALIASES.get(v, ())]
        if q == v_n or q in aliases_n:
            exact.append(v)
        elif q in v_n or any(q in a for a in aliases_n):
            partial.append(v)
    return (exact + partial)[:limit]


# Canonical FindMeStore product_type -> Chinese / English aliases
CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "ぬいぐるみ": ("娃娃", "玩偶", "布偶", "公仔", "plush", "nuigurumi"),
    "アクリルスタンド・アクリルパネル": ("立牌", "壓克力", "壓克力立牌", "壓克力板", "acrylic"),
    "キーホルダー": ("吊飾", "鑰匙圈", "keychain", "keyholder"),
    "バッジ・ピンバッジ": ("徽章", "胸章", "別針", "badge"),
    "ポスター・アート": ("海報", "複製畫", "畫作", "poster", "art"),
    "ステッカー・カード": ("貼紙", "卡片", "小卡", "sticker", "card"),
    "セット商品": ("套組", "組合", "set"),
    "Tシャツ・カットソー": ("T恤", "短袖", "上衣", "tshirt", "t-shirt"),
    "スウェット・パーカー": ("帽T", "大學T", "衛衣", "連帽衫", "hoodie"),
    "アウター": ("外套", "大衣", "jacket", "outer"),
    "ボトムス": ("褲子", "下身", "pants"),
    "アパレルその他": ("服飾", "衣服", "apparel"),
    "タオル": ("毛巾", "浴巾", "towel"),
    "バッグ・ポーチ": ("包包", "袋子", "收納包", "手提袋", "bag", "pouch"),
    "アクセサリー": ("飾品", "項鍊", "戒指", "耳環", "accessory"),
    "ペンライト": ("手燈", "應援棒", "螢光棒", "penlight"),
    "ラバーバンド": ("手環", "矽膠手環", "rubber band"),
    "カードゲーム・グッズ": ("卡牌", "TCG", "神椿TCG"),
    "CD": ("專輯", "單曲", "album"),
    "Blu-ray・DVD": ("藍光", "BD", "DVD", "bluray"),
    "LP": ("黑膠", "vinyl"),
    "本": ("書", "畫冊", "設定集", "寫真集", "book"),
    "オルゴール": ("音樂盒", "music box"),
    "ライフスタイル雑貨": ("生活雜貨", "雜貨", "lifestyle"),
    "キッチン雑貨": ("餐具", "杯子", "馬克杯", "水壺", "kitchen"),
    "PC・モバイル": ("手機", "3C", "滑鼠墊", "手機殼", "mobile"),
    "ステーショナリー": ("文具", "筆記本", "資料夾", "stationery"),
    "コスメ・フレグランス": ("香水", "香氛", "美妝", "perfume"),
    "食品": ("食物", "零食", "茶", "food"),
    "デジタルコンテンツ": ("數位", "digital"),
    "ソフトウェア": ("軟體", "software"),
    "ゲームソフト": ("遊戲", "game"),
}

_CAT_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _cat_canon, _cat_aliases in CATEGORY_ALIASES.items():
    _CAT_ALIAS_TO_CANONICAL[_norm(_cat_canon)] = _cat_canon
    for _ca in _cat_aliases:
        _CAT_ALIAS_TO_CANONICAL[_norm(_ca)] = _cat_canon


def resolve_category_alias(raw: str) -> str:
    """Resolve a Chinese/English category alias (e.g. '娃娃') to FindMeStore product_type ('ぬいぐるみ')."""
    cleaned = raw.strip()
    if not cleaned:
        return cleaned
    return _CAT_ALIAS_TO_CANONICAL.get(_norm(cleaned), cleaned)


def format_category_choice_label(category: str) -> str:
    aliases = CATEGORY_ALIASES.get(category)
    if aliases:
        return f"{category} ({aliases[0]})"[:100]
    return category[:100]


def filter_categories_with_aliases(
    categories: Iterable[str], query: str, limit: int = 25
) -> list[str]:
    q = _norm(query)
    if not q:
        return list(categories)[:limit]

    exact: list[str] = []
    partial: list[str] = []
    for c in categories:
        c_n = _norm(c)
        aliases_n = [_norm(a) for a in CATEGORY_ALIASES.get(c, ())]
        if q == c_n or q in aliases_n:
            exact.append(c)
        elif q in c_n or any(q in a for a in aliases_n):
            partial.append(c)
    return (exact + partial)[:limit]

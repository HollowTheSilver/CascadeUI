"""
V2 Pagination -- CascadeUI V2 Paginated Content
=================================================

Demonstrates PaginatedLayoutView, CascadeUI's V2 pagination pattern.
Pages are built as V2 component trees (Container, TextDisplay) instead
of embeds. Navigation controls, jump buttons, and go-to-page modal
all work identically to the V1 PaginatedView.

V2 advantages shown here:

    - Pages as accent-colored cards via card() helper
    - Multiple content blocks per page (not limited to one embed)
    - Inline page metadata alongside content
    - Jump buttons and go-to-page modal for large page counts
    - ``auto_exit_button`` for an Exit button kept through page turns

Two construction modes:

    - ``from_data(items, per_page, formatter)`` -- eager mode. The full
      list is in memory; the paginator chunks and formats up front.
    - ``from_cursor(fetch, total, per_page, formatter)`` -- cursor mode.
      The paginator fetches one page at a time via an async callable,
      caches up to ``cache_size`` pages in an LRU keyed on page index,
      and protects the currently-displayed page from eviction. Use when
      the dataset is large enough that eager load would waste
      bandwidth/memory, or when the data lives behind an async source
      (database, HTTP API).

Each mode has its own view class. ``instance_limit`` is keyed on the
class, so one shared class would mean the two commands compete for one
open browser.

Commands:
    /v2pages    Browse the inventory in eager mode (from_data)
    /v2cursor   Browse the inventory in cursor mode (from_cursor with
                a simulated database fetch callable)

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import asyncio

import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import TextDisplay

from cascadeui import PaginatedLayoutView, card, divider

# // ========================================( Data )======================================== // #


# Sample inventory -- enough items to trigger jump buttons (>5 pages at 4/page)
SAMPLE_ITEMS = [
    # Common (pages 1-2)
    {"name": "Iron Sword", "rarity": "Common", "value": 50},
    {"name": "Steel Shield", "rarity": "Common", "value": 75},
    {"name": "Health Potion", "rarity": "Common", "value": 25},
    {"name": "Mana Potion", "rarity": "Common", "value": 30},
    {"name": "Leather Armor", "rarity": "Common", "value": 60},
    {"name": "Wooden Bow", "rarity": "Common", "value": 45},
    {"name": "Cloth Robe", "rarity": "Common", "value": 35},
    {"name": "Bronze Ring", "rarity": "Common", "value": 20},
    # Uncommon (pages 3-4)
    {"name": "Fire Staff", "rarity": "Uncommon", "value": 200},
    {"name": "Ice Bow", "rarity": "Uncommon", "value": 225},
    {"name": "Thunder Gauntlets", "rarity": "Uncommon", "value": 250},
    {"name": "Shadow Cloak", "rarity": "Uncommon", "value": 275},
    {"name": "Wind Boots", "rarity": "Uncommon", "value": 300},
    {"name": "Stone Hammer", "rarity": "Uncommon", "value": 180},
    {"name": "Silver Amulet", "rarity": "Uncommon", "value": 220},
    {"name": "Enchanted Quiver", "rarity": "Uncommon", "value": 260},
    # Rare (pages 5-6)
    {"name": "Dragon Scale Mail", "rarity": "Rare", "value": 800},
    {"name": "Phoenix Feather Wand", "rarity": "Rare", "value": 900},
    {"name": "Void Dagger", "rarity": "Rare", "value": 850},
    {"name": "Crystal Orb", "rarity": "Rare", "value": 750},
    {"name": "Moonstone Tiara", "rarity": "Rare", "value": 820},
    {"name": "Abyssal Trident", "rarity": "Rare", "value": 880},
    {"name": "Runic Shield", "rarity": "Rare", "value": 770},
    {"name": "Starlight Bow", "rarity": "Rare", "value": 910},
    # Legendary (page 7)
    {"name": "Titan's Hammer", "rarity": "Legendary", "value": 2500},
    {"name": "Celestial Crown", "rarity": "Legendary", "value": 3000},
    {"name": "Excalibur", "rarity": "Legendary", "value": 5000},
    {"name": "Aegis of the Ancients", "rarity": "Legendary", "value": 4500},
]

RARITY_COLORS = {
    "Common": discord.Color.light_grey(),
    "Uncommon": discord.Color.green(),
    "Rare": discord.Color.blue(),
    "Legendary": discord.Color.gold(),
}

# Lowest to highest. A rarity named in neither table ranks lowest and draws grey.
RARITY_ORDER = ["Common", "Uncommon", "Rare", "Legendary"]


def _rank(rarity: str) -> int:
    return RARITY_ORDER.index(rarity) if rarity in RARITY_ORDER else -1


# // ========================================( View )======================================== // #


class InventoryView(PaginatedLayoutView):
    """Paginated inventory with an Exit button below navigation."""

    owner_only = True
    instance_limit = 1
    instance_scope = "user_guild"
    instance_policy = "reject"
    instance_limit_message = "Your inventory is already open. Close it before opening another."
    # A disposable browse session, so Exit removes the message rather than
    # leaving a frozen card behind.
    exit_policy = "delete"
    timeout = 300.0
    state_scope = None
    # Adds the Exit button below the navigation row and keeps it there as
    # the pages turn.
    auto_exit_button = True


class CursorInventoryView(InventoryView):
    """Cursor-mode browser, subclassed so it has an instance limit of its own.

    ``instance_limit`` is keyed on the class, not on the command that
    opened the view. Both commands here construct one browser each, so
    sharing a class would let ``/v2pages`` use up the limit and turn
    the first ``/v2cursor`` into a rejection naming a browser the user
    did not knowingly open.
    """


# // ========================================( Formatter )======================================== // #


def format_page(items: list) -> list:
    """Format a page of items as V2 components.

    Each page gets an accent-colored card with item rows and a
    summary footer. The accent color matches the highest rarity
    item on the page.
    """
    if not items:
        # Rows deleted since the count was taken can leave the last page empty.
        return [card("## Inventory", "Nothing is left on this page.")]

    lines = []
    best_rarity = "Common"

    for item in items:
        rarity = item["rarity"]
        if _rank(rarity) > _rank(best_rarity):
            best_rarity = rarity

        rarity_tag = f"` {rarity} `"
        lines.append(f"**{item['name']}** {rarity_tag} - {item['value']}g")

    color = RARITY_COLORS.get(best_rarity, discord.Color.light_grey())
    total_value = sum(item["value"] for item in items)

    return [
        card(
            "## Inventory",
            TextDisplay("\n".join(lines)),
            divider(),
            TextDisplay(
                f"-# {len(items)} item{'s' if len(items) != 1 else ''} "
                f"\N{MIDDLE DOT} worth {total_value:,}g"
            ),
            color=color,
        )
    ]


# // ========================================( Cog )======================================== // #


class V2PaginationExample(commands.Cog, name="v2_pagination_example"):
    """V2 pagination demonstrating Container-based page content with jump controls."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="v2pages",
        description="Browse a paginated inventory using V2 components.",
    )
    async def v2pages(self, context: Context) -> None:
        """Browse a paginated item inventory.

        Pages are accent-colored cards. The accent shifts with the
        rarity tier: grey for Common, green for Uncommon, blue for
        Rare, gold for Legendary. With 7 pages, jump buttons and
        a go-to-page modal are shown automatically.
        """
        view = await InventoryView.from_data(
            items=SAMPLE_ITEMS,
            per_page=4,
            formatter=format_page,
            context=context,
        )
        await view.send()

    @commands.hybrid_command(
        name="v2cursor",
        description="Browse the inventory in cursor mode (lazy page fetch).",
    )
    async def v2cursor(self, context: Context) -> None:
        """Browse the same inventory through a simulated database cursor.

        ``from_cursor`` accepts a ``fetch(offset, limit) -> list``
        callable plus a ``total`` count. The paginator calls ``fetch``
        on demand, caches the result keyed on page index, and protects
        the currently-displayed page from LRU eviction so navigation
        never re-fetches the page the user is looking at.

        Real bots back ``fetch`` with a database query or HTTP API call.
        Here the callable slices ``SAMPLE_ITEMS`` and sleeps briefly to
        simulate I/O latency, so the network-bound pattern is visible
        without a database.
        """

        async def fetch_inventory_page(offset: int, limit: int) -> list:
            # Simulated round-trip cost. Real implementations replace this
            # with an ``await session.execute(stmt)`` or HTTP fetch.
            await asyncio.sleep(0.05)
            return SAMPLE_ITEMS[offset : offset + limit]

        # ``from_cursor`` is a synchronous classmethod, unlike ``from_data``
        # which awaits its formatter during initial chunking. Cursor mode
        # defers the first fetch until ``send()``, so the constructor has
        # nothing to await.
        view = CursorInventoryView.from_cursor(
            fetch_inventory_page,
            total=len(SAMPLE_ITEMS),
            per_page=4,
            formatter=format_page,
            # Seven pages, at most three held at once: turning past the third
            # evicts the least recently seen one, never the page on screen.
            cache_size=3,
            context=context,
        )
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(V2PaginationExample(bot=bot))

"""Seeded random page turns that overlap, on every kind of host.

Each run starts two to four moves at random moments. Their loads end in any
order, fail, or make a move of their own, and their edits land late or never
reach Discord. Once all has ended, the position, the data the hook loaded, the
view's tree, and its message must name one page. When the last edit was lost,
one more redraw is made first, since nothing could have reached the message.
So it is when the load of a page gone back to failed: the view must know it.

A move cancelled while its edit is out is left out: nobody can say whether
that edit landed, so the next redraw puts it right. ``CASCADEUI_INTERLEAVING_SEEDS``
sets how many runs each case makes (40 by default).
"""

import asyncio
import contextvars
import os
import random

import aiohttp
import pytest
from discord.ui import TextDisplay

from cascadeui import (
    PaginatedLayoutView,
    PaginatedRegion,
    StatefulLayoutView,
    TabLayoutView,
    WizardLayoutView,
)
from cascadeui.testing import StubMessage, _component_factory, stub_interaction

SEEDS = int(os.environ.get("CASCADEUI_INTERLEAVING_SEEDS", "40"))

# Whether the running hook is the one the test's own move called, not one that heard a move back.
_LEADS = contextvars.ContextVar("leads", default=None)


class _World:
    """The page last loaded, and what may go wrong in this run."""

    def __init__(self, seed, faults):
        self.random, self.faults = random.Random(seed), faults
        self.loaded, self.lost_last, self.log = 0, False, []

    def chance(self, fault, odds):
        return fault in self.faults and self.random.random() < odds

    async def pause(self, most=14):
        for _ in range(self.random.randrange(most)):
            await asyncio.sleep(0)

    async def load(self, page, move):
        """The hook: load ``page``, or fail, or send the person on to another page."""
        leads = _LEADS.get()
        first = bool(leads and leads.pop())
        fails, moves_on = first and self.chance("fail", 0.4), first and self.chance("nest", 0.3)
        fails = fails or self.chance("again", 0.4)
        await self.pause()
        to = page
        if moves_on:
            to = self.random.randrange(4)
            await move(to)
        if fails:
            self.log.append(f"load {page} failed")
            raise ConnectionError(page)
        if to == page:
            self.loaded = page
            self.log.append(f"loaded {page}")

    async def edit(self, message, **kwargs):
        drawn = kwargs["view"].to_components()
        lost = self.chance("drop", 0.3)
        await self.pause()
        self.lost_last = lost
        if lost:
            raise aiohttp.ClientConnectionError("gone")
        message.edits.append(kwargs)
        message.components = [_component_factory(part) for part in drawn]
        return message


def _host(kind, world):
    """A host of ``kind``: its class, its arguments, and how to move it and read where it is."""

    def text(view):
        return TextDisplay(f"page {where(view)}, loaded {world.loaded}")

    if kind in ("region", "region per render"):

        class Region(PaginatedRegion):
            async def on_page_changed(self, page):
                await world.load(page, self.host.region.show_page)

        class Host(StatefulLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.region = Region(items=list("abcd"), per_page=1)

            def build_ui(self):
                self.clear_items()
                if kind == "region per render":
                    self.region = Region(items=list("abcd"), per_page=1)
                controls = self.region.controls(self)
                self.add_item(text(self))
                for item in controls:
                    self.add_item(item)

        def where(view):
            return view.region.page

        return Host, {}, lambda view, page: view.region.show_page(page), where

    held = []
    if kind == "pages":

        class Host(PaginatedLayoutView):
            async def on_page_changed(self, page):
                await world.load(page, self.show_page)

        kwargs = {
            "pages": [lambda: [text(held[0]) if held else TextDisplay("-")] for _ in range(4)]
        }
        move, name = "show_page", "current_page"
    else:

        async def build():
            await world.pause(4)
            return text(held[0])

        if kind == "tabs":

            class Host(TabLayoutView):
                async def on_tab_switched(self, index):
                    await world.load(index, self.show_tab)

            kwargs, move, name = {"tabs": {n: build for n in "abcd"}}, "show_tab", "current_tab"
        else:

            class Host(WizardLayoutView):
                async def on_step_entered(self, index):
                    await world.load(index, self.show_step)

            steps = [{"name": n, "builder": build} for n in "abcd"]
            kwargs, move, name = {"steps": steps}, "show_step", "current_step"

    def where(view):
        if not held:
            held.append(view)
        return getattr(view, name)

    return Host, kwargs, lambda view, page: getattr(view, move)(page), where


def _texts(tree):
    found, pending = [], list(tree)
    while pending:
        part = pending.pop(0)
        if "loaded" in (getattr(part, "content", None) or ""):
            found.append(part.content)
        pending[:0] = getattr(part, "children", None) or ()
    return found


@pytest.mark.parametrize(
    "faults",
    [
        (),
        ("fail",),
        ("drop",),
        ("nest",),
        ("fail", "drop", "nest"),
        ("again", "drop"),
        ("again", "drop", "nest"),
    ],
    ids=lambda faults: "+".join(faults) or "none",
)
@pytest.mark.parametrize("kind", ["pages", "tabs", "steps", "region", "region per render"])
async def test_moves_that_overlap_end_on_one_page(kind, faults, monkeypatch):
    monkeypatch.setattr("cascadeui.views._interaction._SWAP_SETTLE_SECONDS", 0)
    for seed in range(SEEDS):
        world = _World(seed, faults)
        cls, kwargs, move, where = _host(kind, world)
        view = cls(interaction=stub_interaction(), **kwargs)
        where(view)
        await view.send()

        async def edit(self, **kwargs):
            return await world.edit(self, **kwargs)

        async def moves(page):
            await world.pause(25)
            _LEADS.set([True])
            world.log.append(f"move to {page} from {where(view)}")
            try:
                await move(view, page)
            except ConnectionError:
                pass

        with monkeypatch.context() as patched:
            patched.setattr(StubMessage, "edit", edit)
            pages = [world.random.randrange(4) for _ in range(world.random.randrange(2, 5))]
            running = [asyncio.create_task(moves(page)) for page in pages]
            done, stuck = await asyncio.wait(running, timeout=10)
            for task in stuck:
                task.cancel()
            assert not stuck, f"seed {seed}: {world.log}"
            for task in done:
                task.result()
            for _ in range(80):
                await asyncio.sleep(0)
            if world.lost_last or view._owes_data():
                world.faults = ()
                await view.redraw()

            want = [f"page {where(view)}, loaded {where(view)}"]
            assert _texts(view._message.components) == want, f"message, seed {seed}: {world.log}"
            assert _texts(view.children) == want, f"tree, seed {seed}: {world.log}"
        await view.exit()

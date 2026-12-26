"""Tests for PersistentLayoutView (V2 persistent views)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from discord.ui import LayoutView
from helpers import make_interaction as _make_interaction

from cascadeui.views.layout import StatefulLayoutView
from cascadeui.views.persistent import PersistentLayoutView, _persistent_view_classes


class TestPersistentLayoutViewInit:
    """Init, registry, and validation tests."""

    def test_is_subclass_of_stateful_layout_view(self):
        assert issubclass(PersistentLayoutView, StatefulLayoutView)

    def test_is_subclass_of_layout_view(self):
        assert issubclass(PersistentLayoutView, LayoutView)

    def test_subclass_auto_registered(self):
        class _TestV2Panel(PersistentLayoutView):
            pass

        key = _TestV2Panel._class_session_key()
        assert key in _persistent_view_classes
        assert _persistent_view_classes[key] is _TestV2Panel
        # Qualified path keeps unrelated cogs from colliding on bare class name.
        assert key.endswith("._TestV2Panel")

    def test_persistence_key_required(self):
        with pytest.raises(ValueError, match="persistence_key"):

            class _NoKeyV2(PersistentLayoutView):
                pass

            _NoKeyV2()

    def test_timeout_forced_to_none(self):
        class _TimeoutV2(PersistentLayoutView):
            pass

        view = _TimeoutV2(persistence_key="test:v2:timeout")
        assert view.timeout is None

    def test_owner_only_defaults_false(self):
        class _OwnerV2(PersistentLayoutView):
            pass

        view = _OwnerV2(persistence_key="test:v2:owner")
        assert view.owner_only is False

    def test_persistent_marker(self):
        class _MarkerV2(PersistentLayoutView):
            pass

        view = _MarkerV2(persistence_key="test:v2:marker")
        assert view._persistent is True


class TestPersistentLayoutViewSend:
    """Send method validation tests."""

    async def test_ephemeral_raises(self):
        class _EphV2(PersistentLayoutView):
            pass

        interaction = _make_interaction()
        view = _EphV2(interaction=interaction, persistence_key="test:v2:eph")

        with pytest.raises(ValueError, match="cannot be sent as ephemeral"):
            await view.send(ephemeral=True)


class TestBuilderCustomIdsSurviveRestart:
    """Auto-generated ids are per-instance, so a persistent view must reject them.

    ``_stabilize_custom_ids`` rewrites auto ids to anchors prefixed with the
    view's own uuid. That rewrite clears both signals the validator used to
    detect a missing id: the 32-hex pattern stops matching, and discord.py's
    ``custom_id`` setter flips ``_provided_custom_id`` to True. The rewrite
    marks itself instead.
    """

    @staticmethod
    async def _cb(interaction):
        pass

    def test_builder_without_custom_id_is_rejected(self):
        from cascadeui.components.patterns.v2 import button_row

        class _Panel(PersistentLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(button_row({"Yes": TestBuilderCustomIdsSurviveRestart._cb}))

        view = _Panel(persistence_key="p")
        view.build_ui()

        with pytest.raises(ValueError, match="missing a custom_id"):
            view._validate_custom_ids()

    @pytest.mark.parametrize("version", ["v1", "v2"])
    @pytest.mark.parametrize("given", [True, False])
    def test_a_given_id_of_32_hex_characters_counts_as_given(self, version, given):
        """The check read any 32-hex id as one discord.py generated, so a panel
        whose id was ``uuid4().hex`` or an md5 was refused as missing one.
        discord.py decides from whether the id was passed, as the check now does."""
        import uuid

        import discord

        from cascadeui import PersistentView
        from cascadeui.components.base import StatefulButton

        base = PersistentView if version == "v1" else PersistentLayoutView
        custom_id = uuid.uuid4().hex if given else None
        button = StatefulButton(label="Open", custom_id=custom_id, callback=self._cb)
        view = base(persistence_key="p")
        view.add_item(button if version == "v1" else discord.ui.ActionRow(button))

        if given:
            view._validate_custom_ids()
        else:
            with pytest.raises(ValueError, match="missing a custom_id"):
                view._validate_custom_ids()

    def test_builder_with_custom_id_yields_ids_stable_across_instances(self):
        from cascadeui.components.patterns.v2 import button_row, confirm_section, tab_nav

        cb = TestBuilderCustomIdsSurviveRestart._cb

        class _Panel(PersistentLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(button_row({"Yes": cb, "No": cb}, custom_id="vote"))
                self.add_item(tab_nav({"A": cb, "B": cb}, custom_id="tab"))
                for item in confirm_section("Sure?", on_confirm=cb, on_cancel=cb, custom_id="ok"):
                    self.add_item(item)

        def ids_for_a_fresh_instance():
            view = _Panel(persistence_key="p")
            view.build_ui()
            view._validate_custom_ids()
            return [c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)]

        first = ids_for_a_fresh_instance()
        assert first == [
            "vote_0",
            "vote_1",
            "tab_0",
            "tab_1",
            "ok_confirm",
            "ok_cancel",
        ]
        # A restart builds a new instance; the ids Discord holds must still match.
        assert ids_for_a_fresh_instance() == first

    def test_a_keyed_button_keeps_its_id_after_a_restart_with_a_row_changed(self):
        """A panel kept its posted ids by position, so a deploy that removed a
        button moved the next one onto the removed button's id."""
        from cascadeui.components.patterns.v2 import RowButton, button_row

        cb = TestBuilderCustomIdsSurviveRestart._cb

        class _Feed(PersistentLayoutView):
            labels = ()

            def build_ui(self):
                self.clear_items()
                entries = [RowButton(label, cb, key=label.lower()) for label in self.labels]
                self.add_item(button_row(entries, custom_id="feed"))

        def ids_after_a_restart(labels):
            view = _Feed(persistence_key="feed")
            view.labels = labels
            view.build_ui()
            view._validate_custom_ids()
            return {
                c.label: c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)
            }

        before = ids_after_a_restart(("Wins", "Biggest", "Near"))
        after = ids_after_a_restart(("Wins", "Near"))

        assert after == {"Wins": "feed_wins", "Near": "feed_near"}
        assert after["Near"] == before["Near"]

    def test_keyed_tabs_and_choices_keep_their_ids_after_a_restart_with_one_removed(self):
        """tab_nav and choice_row numbered by position as button_row did, and a
        dropdown's option values were positions too."""
        from discord.ui import Button, Select

        from cascadeui.components.patterns.v2 import Choice, RowButton, choice_row, tab_nav

        cb = TestBuilderCustomIdsSurviveRestart._cb

        async def pick(interaction, value):
            pass

        class _Panel(PersistentLayoutView):
            labels = ()

            def build_ui(self):
                self.clear_items()
                keyed = [(label, label.lower()) for label in self.labels]
                self.add_item(tab_nav([RowButton(l, cb, key=k) for l, k in keyed], custom_id="tab"))
                choices = [Choice(l, k, key=k) for l, k in keyed]
                self.add_item(choice_row(choices, on_select=pick, custom_id="pick"))
                self.add_item(
                    choice_row(choices, on_select=pick, custom_id="menu", button_threshold=0)
                )

        def after_a_restart(labels):
            view = _Panel(persistence_key="p")
            view.labels = labels
            view.build_ui()
            view._validate_custom_ids()
            buttons = [c for c in view.walk_children() if isinstance(c, Button)]
            (menu,) = [c for c in view.walk_children() if isinstance(c, Select)]
            return sorted(b.custom_id for b in buttons), [o.value for o in menu.options]

        before_ids, before_values = after_a_restart(("Stats", "Gone", "Help"))
        after_ids, after_values = after_a_restart(("Stats", "Help"))

        assert after_ids == ["pick_help", "pick_stats", "tab_help", "tab_stats"]
        assert set(after_ids) <= set(before_ids)
        assert after_values == ["stats", "help"]
        assert set(after_values) <= set(before_values)

    def test_stabilization_leaves_non_interactive_items_alone(self):
        """Every discord.ui.Item sets _provided_custom_id, so the walk must
        discriminate by type or it stamps ids onto display components.
        """
        from discord.ui import ActionRow, Container, Separator, TextDisplay

        from cascadeui.components.base import StatefulButton

        class _View(StatefulLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(
                    Container(
                        TextDisplay("hello"),
                        Separator(),
                        ActionRow(
                            StatefulButton(
                                label="Go",
                                callback=TestBuilderCustomIdsSurviveRestart._cb,
                            )
                        ),
                    )
                )

        view = _View(interaction=_make_interaction())
        view.build_ui()

        stamped = {
            type(c).__name__
            for c in view.walk_children()
            if getattr(c, "_cascadeui_stabilized", False)
        }
        assert stamped == {"StatefulButton"}


# // ========================================( Class )======================================== // #


class TestPersistentValidateCoversIds:
    """``validate()`` on a persistent view runs the id check ``send()`` runs.

    The base entry runs uniqueness and placement. A persistent ``send()`` runs
    a third check for auto-generated ids, which is the one that catches the
    dead-buttons-after-restart shape. Without the override, a test written to
    the documented offline recipe passes a panel that would be rejected at
    send, leaving that class uncoverable offline.
    """

    @staticmethod
    async def _cb(interaction):
        pass

    def test_auto_generated_id_rejected(self):
        from discord.ui import ActionRow

        from cascadeui.components.base import StatefulButton

        cb = TestPersistentValidateCoversIds._cb

        class _Panel(PersistentLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Go", callback=cb)))

        view = _Panel(persistence_key="panel:auto")
        view.build_ui()
        with pytest.raises(ValueError, match="missing a custom_id"):
            view.validate()

    def test_explicit_id_passes(self):
        from discord.ui import ActionRow

        from cascadeui.components.base import StatefulButton

        cb = TestPersistentValidateCoversIds._cb

        class _Panel(PersistentLayoutView):
            def build_ui(self):
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="p_go", callback=cb)))

        view = _Panel(persistence_key="panel:explicit")
        view.build_ui()
        view.validate()


class TestBuildAsRestored:
    """``build_as_restored()`` runs the restore's own steps, in its order, offline."""

    @staticmethod
    def _panel_class(seen):
        from discord.ui import ActionRow

        from cascadeui import StatefulButton

        class _Restored(PersistentLayoutView):
            def build_ui(self):
                seen.append(("build_ui", self.bot))
                self.clear_items()

                async def cb(interaction):
                    pass

                self.add_item(
                    ActionRow(StatefulButton(label="Open", custom_id="restored_open", callback=cb))
                )

            async def on_bind(self, bot):
                seen.append(("on_bind", bot))

        return _Restored

    async def test_a_class_with_a_read_only_bot_builds_as_at_a_restart(self):
        # The restore stores the bot in the private slot; the helper wrote the
        # public property, which a class may make read-only.
        from cascadeui.testing import build_as_restored, stub_client

        own = stub_client()

        class ReadOnly(self._panel_class([])):
            @property
            def bot(self):
                return own

        bot = stub_client()
        view = await build_as_restored(ReadOnly, "readonly", bot=bot)
        assert view.bot is own and view._bot is bot

    async def test_the_panel_is_drawn_from_build_ui_before_on_bind(self):
        from cascadeui.testing import build_as_restored, stub_client

        seen = []
        bot = stub_client()

        view = await build_as_restored(
            self._panel_class(seen), "restored:1", bot=bot, user_id=7, guild_id=8
        )

        # As at a restart: the draw runs with no bot yet, on_bind after it.
        assert seen == [("build_ui", None), ("on_bind", bot)]
        assert [b.custom_id for row in view.children for b in row.children] == ["restored_open"]
        assert (view.user_id, view.guild_id, view.bot) == (7, 8, bot)
        assert view._message is None

    async def test_the_restore_and_the_helper_share_their_steps(self, monkeypatch):
        # A change to what a restore does before the message is reached by both.
        from cascadeui.persistence import manager
        from cascadeui.testing import build_as_restored

        ran = []

        async def ready(view, *, user_id=None, guild_id=None):
            ran.append((view, user_id, guild_id))

        monkeypatch.setattr(manager, "_ready_as_restored", ready)

        view = await build_as_restored(self._panel_class([]), "restored:2", user_id=7, guild_id=9)

        assert ran == [(view, 7, 9)]

    async def test_a_panel_whose_ids_a_restart_cannot_route_raises(self):
        from discord.ui import ActionRow

        from cascadeui import StatefulButton
        from cascadeui.testing import build_as_restored

        class _Unkeyed(PersistentLayoutView):
            def build_ui(self):
                async def cb(interaction):
                    pass

                self.add_item(ActionRow(StatefulButton(label="Open", callback=cb)))

        with pytest.raises(ValueError, match="custom_id"):
            await build_as_restored(_Unkeyed, "restored:3")

    async def test_a_view_that_is_not_persistent_is_refused(self):
        from cascadeui.testing import build_as_restored

        with pytest.raises(TypeError, match="takes a persistent view class"):
            await build_as_restored(StatefulLayoutView, "restored:4")


class TestARestoreSaysItRunsNoOnLoad:
    """A restore draws a panel from build_ui() before anything loads it. A
    build_ui() reading what on_load() fetches failed with a bare TypeError
    naming neither the restore nor where the data belongs."""

    @staticmethod
    def _panel(reads_loaded):
        from discord.ui import ActionRow, TextDisplay

        from cascadeui import StatefulButton

        class Board(PersistentLayoutView):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.rows = None if reads_loaded else ["a"]

            async def on_load(self):
                self.rows = ["a", "b"]

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay(f"first: {self.rows[0]}"))
                self.add_item(ActionRow(StatefulButton(label="Go", custom_id="board_go")))

        return Board

    async def test_a_build_ui_reading_loaded_data_names_the_restore(self):
        from cascadeui.testing import build_as_restored

        with pytest.raises(TypeError, match="not subscriptable") as held:
            await build_as_restored(self._panel(reads_loaded=True), "board:1")

        if hasattr(held.value, "add_note"):
            note = "\n".join(held.value.__notes__)
            assert "a restore drew Board from build_ui()" in note
            assert "on_restore()" in note

    async def test_a_build_ui_drawn_from_init_restores(self):
        from cascadeui.testing import build_as_restored

        view = await build_as_restored(self._panel(reads_loaded=False), "board:2")

        assert view.children

    async def test_without_notes_the_restore_draw_is_logged_once_per_class(self, caplog):
        """Python 3.10 has no add_note(): the same text goes to the log, once."""
        import logging

        from discord.ui import TextDisplay

        from cascadeui.testing import build_as_restored

        class NoNotes(Exception):
            def __getattribute__(self, name):
                if name == "add_note":
                    raise AttributeError(name)
                return super().__getattribute__(name)

        class Panel(PersistentLayoutView):
            def build_ui(self):
                raise NoNotes("rows not loaded")

        caplog.set_level(logging.WARNING, logger="cascadeui.persistence.manager")
        for n in range(2):
            with pytest.raises(NoNotes, match="rows not loaded"):
                await build_as_restored(Panel, f"nonotes:{n}")

        logged = [r for r in caplog.records if "a restore drew Panel" in r.getMessage()]
        assert len(logged) == 1
        assert "NoNotes: rows not loaded" in logged[0].getMessage()

    async def test_a_panel_drawn_only_in_on_load_is_named_at_restore(self, caplog):
        """Restored with nothing drawn, its message's clicks reached nothing and
        nothing was logged."""
        import logging

        from discord.ui import TextDisplay

        from cascadeui.testing import build_as_restored

        class OnlyOnLoad(PersistentLayoutView):
            async def on_load(self):
                self.add_item(TextDisplay("rows"))

        caplog.set_level(logging.WARNING, logger="cascadeui.persistence.manager")
        view = await build_as_restored(OnlyOnLoad, "onlyonload:1")

        assert not view.children
        assert any(
            "OnlyOnLoad was restored with nothing to click" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize("draws", [True, False])
    async def test_a_panel_its_on_restore_draws_is_not_named(self, caplog, monkeypatch, draws):
        """The remedy the warning gives logged the warning at every start."""
        import logging
        from unittest.mock import AsyncMock, MagicMock

        from discord.ui import ActionRow, TextDisplay

        from cascadeui import StatefulButton
        from cascadeui.persistence import PersistenceManager
        from cascadeui.state.singleton import get_store
        from cascadeui.testing import build_as_restored

        class LoadsInRestore(PersistentLayoutView):
            async def on_restore(self, bot):
                if draws:
                    self.add_item(
                        ActionRow(StatefulButton(label="Go", custom_id="go", callback=print))
                    )

        monkeypatch.setattr("cascadeui.persistence.manager._restore_empty_warned", set())
        manager = PersistenceManager(store=get_store())
        manager._bot = MagicMock(wait_until_ready=AsyncMock())
        caplog.set_level(logging.WARNING, logger="cascadeui.persistence.manager")
        view = await build_as_restored(LoadsInRestore, "desk:22")
        assert not caplog.records, "judged before on_restore() ran"

        await manager._run_post_ready_restore([view])

        named = [r.getMessage() for r in caplog.records if "nothing to click" in r.getMessage()]
        assert len(named) == (0 if draws else 1)
        assert draws or "panel 'desk:22'" in named[0]

    async def test_a_test_builds_the_panel_as_a_restart_leaves_it(self):
        """The restore marks its tree as not yet on screen, so a pick of an option
        only the last run offered is delivered. The testing helper left the mark
        out, and the same pick was dropped in a test."""
        import discord
        from discord.ui import ActionRow

        from cascadeui import StatefulSelect
        from cascadeui.testing import build_as_restored, pick, stub_message

        picked = []

        class Periods(PersistentLayoutView):
            def build_ui(self):
                self.clear_items()
                options = [discord.SelectOption(label="All", value="all")]
                self.add_item(
                    ActionRow(
                        StatefulSelect(options=options, custom_id="period", callback=self.chosen)
                    )
                )

            async def chosen(self, interaction, values):
                picked.append(values)

        panel = await build_as_restored(Periods, "periods:1")
        panel.message = stub_message()

        await pick(panel, "period", ["2024"])
        assert picked == [["2024"]]

        await panel.redraw()
        await pick(panel, "period", ["2024"], raise_errors=False)
        assert picked == [["2024"]]

    @pytest.mark.parametrize("shown", ["buttons", "text"])
    async def test_a_panel_whose_buttons_wait_for_its_data_is_named_at_restore(
        self, shown, caplog, monkeypatch
    ):
        """It drew one "Loading" text, so it was not empty, and every button its
        message still showed reached nothing with nothing logged. A panel whose
        message shows no button has nothing to miss."""
        import logging

        from discord.ui import ActionRow, TextDisplay

        from cascadeui import StatefulButton, get_store
        from cascadeui.persistence import manager
        from cascadeui.testing import stub_interaction

        monkeypatch.setattr(manager, "_restore_empty_warned", set())

        class Feed(PersistentLayoutView):
            rows = None

            async def on_load(self):
                self.rows = ["one"]

            def build_ui(self):
                self.clear_items()
                self.add_item(TextDisplay("rows" if self.rows else "Loading..."))
                if self.rows and shown == "buttons":
                    self.add_item(ActionRow(StatefulButton(label="Go", custom_id="feed:go")))

        posted = Feed(interaction=stub_interaction(), persistence_key="feed:1")
        await posted.send()
        restarted = manager.PersistenceManager(store=get_store())
        restarted._bot = MagicMock()
        caplog.set_level(logging.WARNING, logger="cascadeui.persistence.manager")

        restored = []
        await restarted._reattach_one(
            {"persistence_key": "feed:1"}, Feed, {}, posted.message, "Feed", restored
        )

        # What the warning and the guide say to call in on_restore() draws the buttons.
        [panel] = restored
        assert not panel.is_dispatchable()
        await panel.reload()
        assert panel.is_dispatchable() is (shown == "buttons")

        named = [r for r in caplog.records if "Feed was restored with nothing" in r.getMessage()]
        assert len(named) == (1 if shown == "buttons" else 0)

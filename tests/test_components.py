"""Tests for component creation and callback wrapping."""

import asyncio
import functools
import inspect
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ui import ActionRow
from helpers import RenderableLayoutView
from helpers import make_interaction as _make_interaction
from helpers import signatures_compare_with_type

from cascadeui.components.base import StatefulButton, StatefulComponent, StatefulSelect
from cascadeui.components.selects import Dropdown, MentionableSelect, RoleSelect, UserSelect
from cascadeui.components.v1_composition import (
    CompositeComponent,
    get_component,
    register_component,
)
from cascadeui.utils.hooks import accepts_second_positional


class TestStatefulComponent:
    """StatefulButton and StatefulSelect store original callbacks and pass-through args."""

    def test_button_stores_original_callback(self):
        async def my_cb(interaction):
            pass

        btn = StatefulButton(label="Test", callback=my_cb)
        assert btn.original_callback is my_cb

    def test_button_without_callback(self):
        btn = StatefulButton(label="No CB")
        assert btn.original_callback is None

    def test_select_stores_original_callback(self):
        async def my_cb(interaction):
            pass

        sel = StatefulSelect(options=[discord.SelectOption(label="A", value="a")], callback=my_cb)
        assert sel.original_callback is my_cb

    def test_button_passes_style_through(self):
        btn = StatefulButton(label="Danger", style=discord.ButtonStyle.danger)
        assert btn.style == discord.ButtonStyle.danger

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_a_button_in_a_plain_discord_view_works_as_a_plain_one(self, version):
        """The click ran the callback and then raised AttributeError on every
        click, reporting state to a view with no store behind it."""
        ran = []

        async def go(interaction):
            ran.append(interaction)

        button = StatefulButton(label="Go", custom_id="go", callback=go)
        if version == "v1":
            view = discord.ui.View()
            view.add_item(button)
        else:
            view = discord.ui.LayoutView()
            view.add_item(ActionRow(button))

        await button.callback(_make_interaction())

        assert len(ran) == 1

    @pytest.mark.parametrize("version", ["v1", "v2"])
    async def test_owner_only_on_a_plain_discord_view_refuses_without_raising(self, version):
        """The refusal called hooks a plain view does not have, so another
        user's click raised AttributeError inside the button."""
        ran = []

        async def go(interaction):
            ran.append(interaction.user.id)

        button = StatefulButton(label="Go", custom_id="go", callback=go, owner_only=True)
        if version == "v1":
            view = discord.ui.View()
            view.add_item(button)
        else:
            view = discord.ui.LayoutView()
            view.add_item(ActionRow(button))
        view.user_id = 100

        await button.callback(_make_interaction(user_id=200))
        await button.callback(_make_interaction(user_id=100))

        assert ran == [100]


class TestCallbackArityRefusal:
    """``create_stateful_callback`` refuses, at construction, a callback the
    component cannot call. A wrong signature otherwise survives until the
    first click and surfaces as a bare arity ``TypeError`` from inside the
    wrapper -- "This interaction failed" with nothing naming the mistake.
    """

    def _make_view(self):
        view = MagicMock()
        view.user_id = 1
        view.id = "view-under-test"
        view.is_finished = MagicMock(return_value=False)
        view.dispatch = AsyncMock()
        return view

    def test_button_refuses_two_param_callback(self):
        async def cb(interaction, value):
            pass

        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            StatefulButton(label="Test", callback=cb)

    def test_a_callback_that_fits_builds_no_refusal_text(self, monkeypatch):
        """The refusal text reads the callback's signature, about 15 us, and was
        built for every control constructed; a form rebuilt its controls on each
        field change. It is built only when the check refuses."""
        from cascadeui.components import base, buttons, wrappers
        from cascadeui.components.patterns import confirm_section, toggle_section, v2

        described = []

        def describe(fn):
            described.append(fn)
            return "described"

        for module in (base, buttons, v2, wrappers):
            monkeypatch.setattr(module, "_describe_callback", describe)

        async def one(interaction):
            pass

        async def two(interaction, value):
            pass

        StatefulButton(label="Go", callback=one)
        StatefulSelect(options=[discord.SelectOption(label="a")], callback=two)
        buttons.ToggleButton(label="On", callback=two)
        toggle_section("Text", on_toggle=two, active=False)
        confirm_section("Sure?", on_confirm=one, on_cancel=one)
        wrappers.with_confirmation(StatefulButton(label="Go", callback=one), on_cancel=one)

        assert described == []

    def test_unbound_method_refused_with_its_signature(self):
        """The message prints the signature back, so the stray ``self`` of a
        function pulled off a class body is visible in the refusal."""

        class Cog:
            async def on_click(self, interaction):
                pass

        with pytest.raises(TypeError, match=r"on_click\(self, interaction\)"):
            StatefulButton(label="Test", callback=Cog.on_click)

    def test_bound_method_accepted(self):
        class Cog:
            async def on_click(self, interaction):
                pass

        btn = StatefulButton(label="Test", callback=Cog().on_click)
        assert btn.original_callback is not None

    def test_a_callback_that_cannot_be_called_is_refused(self):
        """The arity check reads an unreadable signature as allowed, and a
        value that is not callable has none, so ``callback="x"`` built a
        button whose every click failed with "'str' object is not callable"."""
        with pytest.raises(TypeError, match=r"StatefulButton callback must be callable, got str"):
            StatefulButton(label="Test", callback="on_click")

    @staticmethod
    def _called_by_mistake():
        import cascadeui as c
        from cascadeui.testing import stub_interaction

        class Tabbed(c.TabLayoutView):
            pass

        return {
            "StatefulButton": lambda co: StatefulButton(label="x", callback=co),
            "StatefulSelect": lambda co: StatefulSelect(
                options=[discord.SelectOption(label="a")], callback=co
            ),
            "Modal": lambda co: c.Modal(title="t", inputs=[c.TextInput(label="a")], callback=co),
            "choice_row": lambda co: c.choice_row({"a": "a", "b": "b"}, on_select=co),
            "with_confirmation": lambda co: c.with_confirmation(
                StatefulButton(label="x", callback=AsyncMock()), on_cancel=co
            ),
            "WizardStep": lambda co: c.WizardStep(name="x", builder=co),
            "TabLayoutView": lambda co: Tabbed(interaction=stub_interaction(), tabs={"A": co}),
            "from_cursor": lambda co: c.PaginatedLayoutView.from_cursor(
                co, total=2, per_page=1, formatter=str, interaction=stub_interaction()
            ),
            "store.on": lambda co: c.get_store().on("THING_HAPPENED", co),
        }

    @pytest.mark.parametrize(
        "site",
        [
            "StatefulButton",
            "StatefulSelect",
            "Modal",
            "choice_row",
            "with_confirmation",
            "WizardStep",
            "TabLayoutView",
            "from_cursor",
            "store.on",
        ],
    )
    async def test_a_method_called_by_mistake_is_refused_and_closed(self, site):
        """``builder=self.build_step()`` passes what an ``async def`` returned.
        The refusal says to drop the ``()`` and closes the coroutine, so no
        "was never awaited" warning follows it; the component callbacks
        accepted one and failed at the click."""
        import gc
        import warnings

        async def build_step(*args):
            return None

        coroutine = build_step()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with pytest.raises(TypeError, match=r"Fix: pass build_step without the \(\) after it"):
                self._called_by_mistake()[site](coroutine)
            gc.collect()
        assert coroutine.cr_frame is None, "the refusal closes the coroutine"
        assert not [w for w in caught if "never awaited" in str(w.message)]

    def test_an_async_generator_given_by_mistake_gets_the_fix_line(self):
        """An ``async def`` with a ``yield`` returns an async generator, which
        was refused without saying to drop the ``()``."""
        from cascadeui import StatefulButton

        async def on_click(*args):
            yield None

        with pytest.raises(TypeError, match=r"Fix: pass on_click without the \(\) after it"):
            StatefulButton(label="Go", callback=on_click())

    def test_star_args_callback_accepted(self):
        def cb(*args):
            pass

        btn = StatefulButton(label="Test", callback=cb)
        assert btn.original_callback is cb

    @staticmethod
    def _strict(call):
        """A callable object whose ``__eq__`` reads the other side's attribute.

        Reading its signature compared it with ``type`` on Python 3.12 and
        earlier, and its ``__eq__`` raised ``AttributeError`` from inside the
        library. The tests below put that comparison back on every interpreter.
        """

        class Strict:
            tag = "t"

            def __eq__(self, other):
                return self.tag == other.tag

            __hash__ = object.__hash__

            __call__ = call

        return Strict()

    async def _values_reaching(self, callback, received):
        view = RenderableLayoutView(user_id=1, guild_id=2)
        select = StatefulSelect(
            custom_id="strict",
            options=[discord.SelectOption(label="L", value="v")],
            callback=callback,
        )
        view.add_item(ActionRow(select))
        await select.callback(_make_interaction())
        assert received == [select.values]

    @pytest.mark.skipif(sys.version_info < (3, 14), reason="read when evaluated from 3.14")
    @pytest.mark.parametrize("shape", ["plain", "partial"])
    async def test_a_callback_annotated_with_a_type_checking_import_receives_values(self, shape):
        # Before 3.14 such an annotation fails at the def; from 3.14 reading
        # the signature evaluated it, and building the select raised NameError.
        # A plain function is counted from its code; a partial needs the signature.
        namespace = {}
        exec(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from discord import Interaction\n"
            "received = []\n"
            "async def picked(interaction: Interaction, values: list[str]):\n"
            "    received.append(values)\n",
            namespace,
        )
        picked = namespace["picked"]
        if shape == "partial":
            picked = functools.partial(picked)
        await self._values_reaching(picked, namespace["received"])

    def test_a_callable_object_whose_eq_reads_the_other_side_is_accepted(self, monkeypatch):
        signatures_compare_with_type(monkeypatch)

        async def call(self, interaction):
            pass

        callback = self._strict(call)
        btn = StatefulButton(label="Test", callback=callback)
        assert btn.original_callback is callback

    async def test_a_callable_object_whose_eq_reads_the_other_side_receives_values(
        self, monkeypatch
    ):
        signatures_compare_with_type(monkeypatch)
        received = []

        async def call(self, interaction, values):
            received.append(values)

        await self._values_reaching(self._strict(call), received)

    def test_a_callable_object_whose_eq_reads_the_other_side_is_refused_by_arity(self, monkeypatch):
        signatures_compare_with_type(monkeypatch)

        async def call(self, interaction, extra, more):
            pass

        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            StatefulButton(label="Test", callback=self._strict(call))

    def test_a_partial_around_a_callable_object_whose_eq_reads_the_other_side_is_accepted(
        self, monkeypatch
    ):
        signatures_compare_with_type(monkeypatch)

        async def call(self, prefix, interaction):
            pass

        callback = functools.partial(self._strict(call), "prefix")
        btn = StatefulButton(label="Test", callback=callback)
        assert btn.original_callback is callback

    async def test_a_wraps_adapter_around_a_callable_object_whose_eq_reads_the_other_side_receives_values(
        self, monkeypatch
    ):
        signatures_compare_with_type(monkeypatch)
        received = []

        async def call(self, interaction, values):
            received.append(values)

        target = self._strict(call)

        @functools.wraps(target)
        async def adapter(*args, **kwargs):
            await target(*args, **kwargs)

        await self._values_reaching(adapter, received)

    async def test_star_args_callback_receives_one_argument(self):
        """Variadic callbacks keep the one-argument contract: only a declared
        second positional parameter opts into a value."""
        received = []

        def cb(*args):
            received.append(args)

        btn = StatefulButton(label="Test", callback=cb)
        btn._view = self._make_view()

        from helpers import make_interaction

        await btn.callback(make_interaction())

        assert [len(args) for args in received] == [1]

    def test_unreadable_signature_accepted(self):
        # ``min`` is a C builtin whose signature cannot be read. The premise
        # is asserted first, so an interpreter that grows one fails here at
        # the proxy rather than silently changing what this test measures.
        with pytest.raises(ValueError):
            inspect.signature(min)

        btn = StatefulButton(label="Test", callback=min)
        assert btn.original_callback is min

    def test_select_accepts_two_param_callback(self):
        async def cb(interaction, values):
            pass

        sel = StatefulSelect(options=[discord.SelectOption(label="A", value="a")], callback=cb)
        assert sel.original_callback is cb

    def test_select_refuses_zero_param_callback(self):
        with pytest.raises(TypeError, match=r"\(interaction\) or \(interaction, values\)"):
            StatefulSelect(
                options=[discord.SelectOption(label="A", value="a")],
                callback=lambda: None,
            )

    async def test_select_one_param_callback_receives_one_argument(self):
        received = []

        def cb(*args):
            received.append(args)

        sel = StatefulSelect(options=[discord.SelectOption(label="A", value="a")], callback=cb)
        sel._view = self._make_view()

        from helpers import make_interaction

        await sel.callback(make_interaction())

        assert [len(args) for args in received] == [1]

    async def test_a_narrowing_wraps_adapter_is_not_handed_a_second_argument(self):
        """The refusal and the dispatch have to read the same signature.

        ``functools.wraps`` copies the wrapped function's signature onto the
        wrapper, so an adapter that narrows two parameters to one advertises
        a second positional it cannot accept. Deciding on the advertisement
        elected the two-argument call and failed on the first click, from
        inside the library, naming the wrapped function rather than the
        wrapper that could not take the argument.
        """
        received = []

        async def real_handler(interaction, values):
            received.append(values)

        @functools.wraps(real_handler)
        async def narrowed(interaction):
            received.append("one-arg")

        view = RenderableLayoutView(user_id=1, guild_id=2)
        select = StatefulSelect(
            custom_id="narrowed",
            options=[discord.SelectOption(label="L", value="v")],
            callback=narrowed,
        )
        view.add_item(ActionRow(select))

        await select.callback(_make_interaction())

        assert received == ["one-arg"]

    def test_a_transparent_wraps_adapter_still_receives_the_value(self):
        """A wrapper that really can take both keeps the two-argument call.

        The fix must not cost the shape it was protecting: an adapter
        declared ``(*args, **kwargs)`` can honor the advertisement.
        """

        async def real_handler(interaction, values):
            pass

        @functools.wraps(real_handler)
        async def transparent(*args, **kwargs):
            await real_handler(*args, **kwargs)

        assert accepts_second_positional(transparent) is True

    async def test_a_transparent_wraps_adapter_receives_the_value_on_dispatch(self):
        """The predicate answer above has to survive to the real call."""
        received = []

        async def real_handler(interaction, values):
            received.append(values)

        @functools.wraps(real_handler)
        async def transparent(*args, **kwargs):
            await real_handler(*args, **kwargs)

        view = RenderableLayoutView(user_id=1, guild_id=2)
        select = StatefulSelect(
            custom_id="transparent",
            options=[discord.SelectOption(label="L", value="v")],
            callback=transparent,
        )
        view.add_item(ActionRow(select))

        await select.callback(_make_interaction())

        assert received == [select.values]

    def test_a_widening_wraps_adapter_is_refused(self):
        """The mirror of the narrowing adapter, and the harder direction.

        A wrapper that requires ``(interaction, values)`` while advertising
        the one-parameter function it wraps reads as one-argument to the
        dispatch and passes a refusal that asks whether EITHER arity binds.
        Refusing against the arity the dispatch actually chose is what
        catches it: the select picks the one-argument call, and the callback
        cannot take one.
        """

        async def declared(interaction):
            pass

        @functools.wraps(declared)
        async def widening(interaction, values):
            pass

        with pytest.raises(TypeError, match=r"cannot be called with"):
            StatefulSelect(
                custom_id="widening",
                options=[discord.SelectOption(label="L", value="v")],
                callback=widening,
            )

    def test_an_unbound_method_is_not_handed_a_second_argument(self):
        """Three declared positionals, and it cannot be called with two."""

        class Holder:
            async def handler(self, interaction, values):
                pass

        assert accepts_second_positional(Holder.handler) is False


class TestStatefulSelectEmptyOptions:
    """Empty ``options=[]`` must not crash Discord with error 50035.

    ``StatefulSelect`` substitutes a disabled placeholder when the caller
    passes an empty list, so dynamically-filtered selects render cleanly
    through the empty state without a bespoke fallback branch at every
    usage site.
    """

    def test_empty_options_substitutes_placeholder(self):
        sel = StatefulSelect(options=[], placeholder="Nothing to pick")
        assert len(sel.options) == 1
        assert sel.options[0].value == "__cascadeui_empty__"

    def test_empty_options_forces_disabled(self):
        # Forced regardless of caller intent -- an enabled empty select
        # would still hit the same Discord constraint on interaction.
        sel = StatefulSelect(options=[], disabled=False)
        assert sel.disabled is True

    def test_nonempty_options_untouched(self):
        original = [
            discord.SelectOption(label="A", value="a"),
            discord.SelectOption(label="B", value="b"),
        ]
        sel = StatefulSelect(options=original)
        assert len(sel.options) == 2
        assert [o.value for o in sel.options] == ["a", "b"]
        assert sel.disabled is False

    @pytest.mark.parametrize("low, high, expected", [(2, 5, (1, 1)), (0, 3, (0, 1))])
    def test_empty_options_fit_the_bounds_to_the_one_placeholder(self, low, high, expected):
        """A multi-select whose filter came back empty kept its bounds, so a
        minimum of 2 against the one placeholder failed the send."""
        sel = StatefulSelect(options=[], min_values=low, max_values=high)
        assert (sel.min_values, sel.max_values) == expected


class TestSelectValueBounds:
    """``min_values`` and ``max_values`` are checked when a select is built.

    discord.py stores both unchecked on every select type, so a value Discord
    refuses failed only at send, naming no select.
    """

    @pytest.mark.parametrize(
        "kwargs, error, refusal",
        [
            ({"min_values": "2"}, TypeError, r"min_values must be an int from 0 to 25, got '2'"),
            ({"max_values": True}, TypeError, r"max_values must be an int from 1 to 25"),
            ({"max_values": 26}, ValueError, r"max_values must be an int from 1 to 25, got 26"),
            ({"max_values": 0}, ValueError, r"max_values must be an int from 1 to 25, got 0"),
            ({"min_values": -1}, ValueError, r"min_values must be an int from 0 to 25"),
            ({"min_values": 3, "max_values": 2}, ValueError, r"min_values=3 is above max_values=2"),
        ],
        ids=["str", "bool", "past-25", "zero-max", "negative-min", "min-above-max"],
    )
    @pytest.mark.parametrize(
        "make",
        [
            lambda **kw: StatefulSelect(
                options=[discord.SelectOption(label=f"o{i}", value=f"v{i}") for i in range(4)],
                **kw,
            ),
            lambda **kw: Dropdown(options=[{"label": "a", "value": "a"}], **kw),
            RoleSelect,
            MentionableSelect,
        ],
        ids=["stateful", "dropdown", "role", "mentionable"],
    )
    def test_a_bound_discord_refuses_is_refused_at_construction(self, make, kwargs, error, refusal):
        with pytest.raises(error, match=refusal):
            make(**kwargs)

    def test_the_refusal_names_the_select(self):
        with pytest.raises(ValueError, match=r"^RoleSelect 'pick': max_values"):
            RoleSelect(custom_id="pick", max_values=26)

    def test_the_documented_extremes_are_accepted(self):
        sel = UserSelect(min_values=0, max_values=25)
        assert (sel.min_values, sel.max_values) == (0, 25)


class TestStatefulSelectOptionShape:
    """Entries are checked at construction, not by discord.py at send.

    ``Dropdown`` is the seam that accepts dict shorthand. Its base class
    accepted the same shapes without converting them, so a dict, a bare
    mapping, or a plain string reached Discord as an option carrying
    neither a label nor a value.
    """

    def test_bare_mapping_rejected(self):
        # len() of a mapping is its key count, so a bare mapping cleared
        # both the empty check and the 25-option cap before this guard.
        with pytest.raises(TypeError, match="not a single mapping"):
            StatefulSelect(options={"label": "A", "value": "a"})

    def test_dict_entry_rejected_naming_the_index(self):
        with pytest.raises(TypeError, match=r"options\[0\] must be a SelectOption"):
            StatefulSelect(options=[{"label": "A", "value": "a"}])

    def test_string_entry_rejected_naming_the_index(self):
        with pytest.raises(TypeError, match=r"options\[1\] must be a SelectOption"):
            StatefulSelect(options=[discord.SelectOption(label="A", value="a"), "b"])

    def test_rejection_points_at_the_sibling_that_accepts_dicts(self):
        with pytest.raises(TypeError, match="Dropdown"):
            StatefulSelect(options=[{"label": "A", "value": "a"}])

    def test_dropdown_still_converts_dict_shorthand(self):
        # The guard must not collapse the distinction it points users at.
        from cascadeui.components.selects import Dropdown

        drop = Dropdown(options=[{"label": "A", "value": "a"}])
        assert isinstance(drop.options[0], discord.SelectOption)
        assert drop.options[0].value == "a"


class TestStatefulSelectSetSelected:
    """``set_selected`` / ``get_selected`` reflect state into option defaults.

    Mirrors the native ``Select.values`` always-list convention so single-
    and multi-select call sites share one accessor shape.
    """

    def _make(self, **kwargs):
        return StatefulSelect(
            options=[
                discord.SelectOption(label="A", value="a"),
                discord.SelectOption(label="B", value="b"),
                discord.SelectOption(label="C", value="c"),
            ],
            **kwargs,
        )

    def test_none_clears_all_defaults(self):
        sel = self._make()
        for opt in sel.options:
            opt.default = True
        sel.set_selected(None)
        assert all(opt.default is False for opt in sel.options)
        assert sel.get_selected() == []

    def test_empty_iterable_clears_all_defaults(self):
        sel = self._make()
        sel.options[0].default = True
        sel.set_selected([])
        assert sel.get_selected() == []

    def test_single_string_marks_one(self):
        sel = self._make()
        sel.set_selected("b")
        assert sel.get_selected() == ["b"]

    def test_iterable_marks_multiple(self):
        sel = self._make(max_values=2)
        sel.set_selected(["a", "c"])
        assert sel.get_selected() == ["a", "c"]

    def test_unknown_value_silent_noop(self):
        sel = self._make()
        sel.set_selected("zzz")
        assert sel.get_selected() == []

    def test_round_trip_single(self):
        sel = self._make()
        sel.set_selected("a")
        assert sel.get_selected() == ["a"]
        sel.set_selected("c")
        assert sel.get_selected() == ["c"]

    def test_string_not_iterated_as_chars(self):
        """Correctness-critical: ``"ab"`` must not be treated as ``{"a","b"}``."""
        sel = self._make()
        sel.set_selected("a")
        # Only the literal "a" value should match, never character-split.
        assert sel.get_selected() == ["a"]

    def test_empty_placeholder_select_safe(self):
        sel = StatefulSelect(options=[])
        sel.set_selected("anything")  # must not crash
        assert sel.get_selected() == []


class TestCompositeComponent:
    """V1 CompositeComponent registration, retrieval, and child management."""

    def test_add_and_retrieve_components(self):
        comp = CompositeComponent()
        btn = StatefulButton(label="Child")
        comp.add_component(btn)
        assert btn in comp.components

    def test_register_and_get_component(self):
        register_component("test_comp", CompositeComponent)
        cls = get_component("test_comp")
        assert cls is CompositeComponent

    def test_get_unknown_component_returns_none(self):
        result = get_component("nonexistent_component_xyz")
        assert result is None

    async def test_a_nested_composite_adds_its_components_in_place(self):
        inner = CompositeComponent().add_component(StatefulButton(label="B"))
        outer = CompositeComponent().add_component(StatefulButton(label="A"))
        outer.add_component(inner).add_component(StatefulButton(label="C"))
        view = discord.ui.View()

        outer.add_to_view(view)

        assert [child.label for child in view.children] == ["A", "B", "C"]

    def test_a_class_defining_the_old_build_name_is_refused(self):
        with pytest.raises(
            TypeError, match=r"(?s)Grouped defines create_discord_components\(\).*add_component"
        ):

            class Grouped(CompositeComponent):
                def create_discord_components(self):
                    return list(self.components)


class TestV1CompositeAck:
    """A V1 composite with no callback of its own acks the click, and the
    auto-defer backstop, which runs outside the interaction lock, can take the
    response slot between the is_done() check and the defer."""

    @staticmethod
    def _raced_interaction():
        interaction = _make_interaction(is_done=False)
        response = MagicMock(status=400, reason="Bad Request")
        interaction.response.defer = AsyncMock(
            side_effect=discord.HTTPException(
                response, {"code": 40060, "message": "Interaction has already been acknowledged."}
            )
        )
        return interaction

    async def test_a_page_turn_the_backstop_acked_first_does_not_raise(self):
        from cascadeui import PaginationControls

        controls = PaginationControls(page_count=3)

        await controls._on_next(self._raced_interaction())

        assert controls.current_page == 1

    async def test_a_toggle_group_pick_the_backstop_acked_first_does_not_raise(self):
        from cascadeui import ToggleGroup

        # On a plain view the group acknowledges the pick itself.
        view = discord.ui.View()
        group = ToggleGroup(options=["A", "B"])
        group.add_to_view(view)
        button = next(b for b in view.children if getattr(b, "label", None) == "B")
        interaction = self._raced_interaction()

        await button.callback(interaction)

        assert group.selected == "B"
        interaction.response.defer.assert_awaited_once()


class TestV1ConfirmationButtonsDoubleClick:
    """The V1 sibling of confirm_section: one answer, however many clicks the
    render sent. The view drops one user's double-click on its own, so these
    tests send the clicks from two users."""

    @pytest.mark.parametrize("label", ["Yes", "No"])
    async def test_an_answer_clicked_twice_at_once_runs_once(self, label):
        from helpers import make_interaction

        from cascadeui import ConfirmationButtons, StatefulView

        calls = []

        async def answer(interaction):
            calls.append(interaction)
            await asyncio.sleep(0)

        view = StatefulView(interaction=make_interaction())
        view.owner_only = False
        ConfirmationButtons(on_confirm=answer, on_cancel=answer).add_to_view(view)
        button = next(b for b in view.children if getattr(b, "label", None) == label)

        await asyncio.gather(
            view._scheduled_task(button, make_interaction(user_id=100)),
            view._scheduled_task(button, make_interaction(user_id=101)),
        )

        assert len(calls) == 1

    async def test_the_prompt_takes_one_answer(self):
        """A No sent from the same render as a Yes ran after the Yes acted."""
        from helpers import make_interaction

        from cascadeui import ConfirmationButtons, StatefulView

        calls = []

        async def yes(interaction):
            calls.append("yes")
            await asyncio.sleep(0)

        async def no(interaction):
            calls.append("no")

        view = StatefulView(interaction=make_interaction())
        view.owner_only = False
        prompt = ConfirmationButtons(on_confirm=yes, on_cancel=no)
        prompt.add_to_view(view)

        await asyncio.gather(
            view._scheduled_task(prompt.confirm_button, make_interaction(user_id=100)),
            view._scheduled_task(prompt.cancel_button, make_interaction(user_id=101)),
        )

        assert calls == ["yes"]


class TestV1CompositeCallbackArity:
    """The V1 composites hold the same callback contract as the builders:
    value-carrying controls refuse a callback that cannot receive the value,
    value-less buttons refuse one that demands a second argument."""

    def _make_view(self):
        view = MagicMock()
        view.user_id = 1
        view.id = "view-under-test"
        view.is_finished = MagicMock(return_value=False)
        view.dispatch = AsyncMock()
        return view

    def test_toggle_group_refuses_one_param_on_select(self):
        from cascadeui.components.patterns.v1 import ToggleGroup

        async def cb(interaction):
            pass

        with pytest.raises(
            TypeError, match=r"ToggleGroup: on_select callback .* \(interaction, value\)"
        ):
            ToggleGroup(options=["A", "B"], on_select=cb)

    async def test_pagination_controls_take_the_old_keyword_with_a_warning(self):
        from cascadeui.components.patterns.v1 import PaginationControls

        async def turn(interaction, page):
            pass

        with pytest.warns(DeprecationWarning, match=r"pass on_page_changed= instead"):
            controls = PaginationControls(page_count=3, on_page_change=turn)
        assert controls.on_page_changed is turn
        with pytest.warns(DeprecationWarning, match="use on_page_changed instead"):
            assert controls.on_page_change is turn
        with pytest.raises(TypeError, match="got both"):
            PaginationControls(page_count=3, on_page_changed=turn, on_page_change=turn)

    def test_pagination_controls_refuses_one_param_on_page_change(self):
        from cascadeui.components.patterns.v1 import PaginationControls

        async def cb(interaction):
            pass

        with pytest.raises(
            TypeError,
            match=r"PaginationControls: on_page_changed callback .* \(interaction, page\)",
        ):
            PaginationControls(page_count=3, on_page_changed=cb)

    def test_confirmation_buttons_refuse_two_param_callback(self):
        from cascadeui.components.patterns.v1 import ConfirmationButtons

        async def cb(interaction, value):
            pass

        with pytest.raises(TypeError, match=r"cannot be called with \(interaction\)"):
            ConfirmationButtons(on_confirm=cb)

    async def test_toggle_group_on_select_receives_the_value(self):
        from helpers import make_interaction

        from cascadeui.components.patterns.v1 import ToggleGroup

        received = []

        async def cb(interaction, value):
            received.append(value)

        group = ToggleGroup(options=["A", "B"], on_select=cb)
        button = group._buttons[1]
        button._view = self._make_view()

        await button.callback(make_interaction())

        assert received == ["B"]

    async def test_pagination_controls_report_the_new_page(self):
        from helpers import make_interaction

        from cascadeui.components.patterns.v1 import PaginationControls

        received = []

        async def cb(interaction, page):
            received.append(page)

        controls = PaginationControls(page_count=3, on_page_changed=cb)
        button = controls.next_button
        button._view = self._make_view()

        await button.callback(make_interaction())

        assert received == [1]

    @pytest.mark.parametrize("direction", ["next", "prev"])
    async def test_pagination_controls_return_when_the_render_raises(self, direction):
        # The callback draws the page, so a raise leaves the old page on
        # screen; the next press must move from there, not skip one.
        from helpers import make_interaction

        from cascadeui.components.patterns.v1 import PaginationControls

        async def cb(interaction, page):
            raise RuntimeError("database unavailable")

        controls = PaginationControls(page_count=3, current_page=1, on_page_changed=cb)
        button = controls.next_button if direction == "next" else controls.prev_button
        button._view = self._make_view()

        with pytest.raises(RuntimeError, match="database unavailable"):
            await button.callback(make_interaction())

        assert controls.current_page == 1
        assert controls.indicator.label == "Page 2/3"
        assert not controls.prev_button.disabled
        assert not controls.next_button.disabled

    async def test_pagination_controls_keep_the_move_on_a_cancel(self):
        # A cancel can land after the callback's edit did, so the move stays.
        import asyncio

        from helpers import make_interaction

        from cascadeui.components.patterns.v1 import PaginationControls

        async def cb(interaction, page):
            raise asyncio.CancelledError()

        controls = PaginationControls(page_count=3, on_page_changed=cb)
        button = controls.next_button
        button._view = self._make_view()

        with pytest.raises(asyncio.CancelledError):
            await button.callback(make_interaction())

        assert controls.current_page == 1

    async def test_pagination_controls_answer_a_next_past_the_last_page(self):
        # A Next queued behind the click that reached the last page moves
        # nothing, and the component still answers it, as it does Previous
        # on the first page.
        from helpers import make_interaction

        from cascadeui.components.patterns.v1 import PaginationControls

        received = []

        async def cb(interaction, page):
            received.append(page)

        controls = PaginationControls(page_count=3, current_page=2, on_page_changed=cb)
        button = controls.next_button
        button._view = self._make_view()
        interaction = make_interaction()

        await button.callback(interaction)

        assert received == [] and controls.current_page == 2
        interaction.response.defer.assert_awaited_once()


class TestV1CompositeInputs:
    """Each V1 composite refuses a wrong input where it is passed, naming the
    parameter, rather than at a render or a click that names nothing."""

    @pytest.mark.parametrize(
        "options, error, match",
        [
            ("abc", TypeError, "options must be a list of option labels"),
            ([1, 2], TypeError, "each option must be a str"),
            ([], ValueError, "options must not be empty"),
        ],
        ids=["str", "ints", "empty"],
    )
    def test_toggle_group_refuses_options_it_cannot_label(self, options, error, match):
        """A str made one toggle per character; ints raised AttributeError on .lower()."""
        from cascadeui.components.patterns.v1 import ToggleGroup

        with pytest.raises(error, match=f"ToggleGroup: {match}"):
            ToggleGroup(options=options)

    def test_toggle_group_refuses_a_default_that_is_not_an_option(self):
        """No toggle showed as selected, and nothing said why."""
        from cascadeui.components.patterns.v1 import ToggleGroup

        with pytest.raises(ValueError, match="default 'C' is not one of the options"):
            ToggleGroup(options=["A", "B"], default="C")
        assert ToggleGroup(options=["A", "B"], default="B").selected == "B"

    @pytest.mark.parametrize(
        "kwargs", [{"page_count": 2.5}, {"page_count": "5"}, {"current_page": "1"}]
    )
    def test_pagination_controls_refuse_a_count_that_is_not_an_int(self, kwargs):
        """A float count showed "Page 1/2.5"; a str raised a comparison error."""
        from cascadeui.components.patterns.v1 import PaginationControls

        kwargs = {"page_count": 3, **kwargs}
        with pytest.raises(TypeError, match="PaginationControls: .* must be an int"):
            PaginationControls(**kwargs)

    def test_pagination_controls_still_clamp_any_int(self):
        from cascadeui.components.patterns.v1 import PaginationControls

        controls = PaginationControls(page_count=0, current_page=9)
        assert (controls.page_count, controls.current_page) == (1, 0)

    @pytest.mark.parametrize(
        "kwargs, match",
        [
            ({"total": "100"}, "total must be a number"),
            ({"width": 2.5}, "width must be an int"),
            ({"fill_char": 5}, "fill_char must be a str"),
            ({"empty_char": None}, "empty_char must be a str"),
        ],
        ids=["total", "width", "fill", "empty"],
    )
    def test_progress_bar_refuses_what_its_render_cannot_use(self, kwargs, match):
        """Each constructed and then failed at render, or drew "50" for the fill."""
        from cascadeui.components.patterns.v1 import ProgressBar

        with pytest.raises(TypeError, match=f"ProgressBar: {match}"):
            ProgressBar(**kwargs)

    def test_progress_bar_render_refuses_a_current_that_is_not_a_number(self):
        from cascadeui.components.patterns.v1 import ProgressBar

        bar = ProgressBar(width=4)
        assert bar.render(50) == "██░░ 50%"
        with pytest.raises(TypeError, match="ProgressBar: current must be a number"):
            bar.render("50")

    @pytest.mark.parametrize(
        "kwargs, match",
        [
            ({"total": float("nan")}, "total must be a number, got nan"),
            ({"width": 0}, "width must be positive, got 0"),
            ({"width": -3}, "width must be positive, got -3"),
        ],
        ids=["nan-total", "zero-width", "negative-width"],
    )
    def test_progress_bar_refuses_a_value_that_draws_no_bar(self, kwargs, match):
        """A NaN total drew an empty 0% and a width of zero or less the
        percentage alone, where render_progress() refuses both."""
        from cascadeui.components.patterns.v1 import ProgressBar

        with pytest.raises(ValueError, match=f"ProgressBar: {match}"):
            ProgressBar(**kwargs)

    def test_progress_bar_render_refuses_a_nan_current(self):
        from cascadeui.components.patterns.v1 import ProgressBar

        with pytest.raises(ValueError, match="ProgressBar: current must be a number, got nan"):
            ProgressBar(width=4).render(float("nan"))

    def test_progress_bar_keeps_drawing_a_total_of_zero(self):
        """Zero of zero is a real count (an empty task list), drawn as 0%."""
        from cascadeui.components.patterns.v1 import ProgressBar

        assert ProgressBar(total=0, width=4).render(0) == "░░░░ 0%"

    @pytest.mark.parametrize(
        "value, total, cells, percent",
        [(5, 8, 5, 63), (7, 8, 7, 88), (11, 16, 6, 69), (199, 200, 7, 99), (8, 8, 8, 100)],
        ids=["half-percent", "exact-cell", "half-cell", "nearly", "done"],
    )
    def test_progress_bar_rounds_halves_up(self, value, total, cells, percent):
        """It rounded down: 5 of 8 read 62% and 11 of 16 drew five cells."""
        from cascadeui.components.patterns.v1 import ProgressBar

        assert ProgressBar(total=total, width=8).render(value) == (
            f"{'█' * cells}{'░' * (8 - cells)} {percent}%"
        )

    @pytest.mark.parametrize(
        "value, total, cells, percent",
        [(0.285, 1, 2, 29), (0.9, 1.6, 5, 56)],
        ids=["half-percent", "half-cell"],
    )
    def test_progress_bar_rounds_a_float_as_it_reads(self, value, total, cells, percent):
        """Rounded on the binary value, 0.285 of 1 read 28%."""
        from cascadeui.components.patterns.v1 import ProgressBar

        assert ProgressBar(total=total, width=8).render(value) == (
            f"{'█' * cells}{'░' * (8 - cells)} {percent}%"
        )

    def test_progress_bar_draws_what_render_progress_draws(self):
        """The two bars rounded by different rules, so one value read differently."""
        from cascadeui import render_progress
        from cascadeui.components.patterns.v1 import ProgressBar

        bar = ProgressBar(total=16, width=8)
        for value in range(17):
            assert f"[{bar.render(value).replace(' ', '] ', 1)}" == render_progress(
                value, 16, width=8
            )


class TestComponentInteractionRecord:
    """The store records a click under the id the button carries when clicked."""

    async def test_a_click_is_recorded_under_the_id_discord_holds(self):
        """The record was keyed by the id discord.py drew when the button was
        built, which the view replaces before the send, so every click on a
        button rebuilt each render added an entry no other id named."""

        class Host(RenderableLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.build_ui()

            async def _bump(self, interaction):
                self.build_ui()
                await self.refresh()

            def build_ui(self):
                self.clear_items()
                self.add_item(ActionRow(StatefulButton(label="Bump", callback=self._bump)))

        view = Host(interaction=_make_interaction())
        await view.send()
        clicked = set()
        for _ in range(3):
            button = next(c for c in view.walk_children() if isinstance(c, discord.ui.Button))
            clicked.add(button.custom_id)
            interaction = _make_interaction(message=view._message)
            interaction.data = {"component_type": 2, "custom_id": button.custom_id}
            await view._scheduled_task(button, interaction)

        components = view.state_store.state["components"]
        assert set(components) == clicked
        assert len(next(iter(components.values()))["interactions"]) == 3


class TestStatefulCallbackTokenDiscipline:
    """``_CURRENT_INTERACTION`` resets after ``stateful_callback`` returns,
    regardless of which exit path the wrapped callback takes.

    The contextvar binds the live interaction for the ``refresh()``
    fast path. A leaked token would keep a stale interaction visible
    to the next acting dispatch on the same task, so the ``finally``
    block that resets it is a correctness contract worth locking down.
    """

    def _make_component(self, view):
        component = MagicMock()
        component.custom_id = "test-btn"
        component.view = view
        return component

    def _make_view(self, is_finished=False):
        view = MagicMock()
        view.is_finished = MagicMock(return_value=is_finished)
        view.dispatch = AsyncMock()
        view.id = "view-under-test"
        return view

    async def test_normal_exit_resets_contextvar(self):
        from helpers import make_interaction

        from cascadeui.state.store import _CURRENT_INTERACTION

        async def user_cb(interaction):
            pass

        view = self._make_view(is_finished=False)
        component = self._make_component(view)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        assert _CURRENT_INTERACTION.get() is None
        await stateful_cb(make_interaction())
        assert _CURRENT_INTERACTION.get() is None
        view.dispatch.assert_awaited_once()

    async def test_is_finished_early_return_resets_contextvar(self):
        from helpers import make_interaction

        from cascadeui.state.store import _CURRENT_INTERACTION

        async def user_cb(interaction):
            pass  # view becomes "finished" during this await

        view = self._make_view(is_finished=True)
        component = self._make_component(view)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        assert _CURRENT_INTERACTION.get() is None
        await stateful_cb(make_interaction())
        assert _CURRENT_INTERACTION.get() is None
        # is_finished() short-circuits before dispatch.
        view.dispatch.assert_not_called()

    async def test_callback_exception_resets_contextvar(self):
        from helpers import make_interaction

        from cascadeui.state.store import _CURRENT_INTERACTION

        async def user_cb(interaction):
            raise RuntimeError("boom")

        view = self._make_view(is_finished=False)
        component = self._make_component(view)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        assert _CURRENT_INTERACTION.get() is None
        with pytest.raises(RuntimeError, match="boom"):
            await stateful_cb(make_interaction())
        assert _CURRENT_INTERACTION.get() is None
        view.dispatch.assert_not_called()

    async def test_a_click_destroyed_after_its_loop_is_gone_raises_nothing(self):
        # A coroutine destroyed unfinished is closed with GeneratorExit from
        # another context, where resetting the token raised "created in a
        # different Context" out of close().
        import contextvars

        from helpers import make_interaction

        stalled = asyncio.get_running_loop().create_future()

        async def user_cb(interaction):
            await stalled

        view = self._make_view(is_finished=False)
        component = self._make_component(view)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)
        click = stateful_cb(make_interaction())
        assert contextvars.copy_context().run(click.send, None) is stalled
        try:
            await asyncio.to_thread(click.close)
        finally:
            stalled.cancel()


class TestButtonOwnerOnly:
    """``StatefulButton(owner_only=True)`` gates the callback on
    ``interaction.user.id == view.user_id``. Mismatches route through
    ``view.on_unauthorized(interaction)`` instead of invoking the
    user callback. Pairs with view-level ``owner_only=False`` to
    express open-view + host-only-button (lobby Start/Disband,
    ticket Close, poll End).

    Tests exercise the inner ``stateful_callback`` directly via a
    MagicMock component (matching ``TestStatefulCallbackTokenDiscipline``
    above) -- the gate logic lives there, and bypassing ``StatefulButton``
    construction avoids mutating the discord.py ``view`` property at
    the class level.

    The gate compares ``_button_owner_only is True``, which is what lets
    any mock component reach a callback at all: ``getattr`` returns
    another MagicMock for an unset attribute, truthy under ``bool()`` and
    not ``True`` under identity. This class sets the attribute on every
    component it builds, so the dependency is not visible here -- it is
    the classes that build a mock component without setting it that the
    identity check protects.
    """

    def _make_view(self, owner_id=1):
        view = MagicMock()
        view.user_id = owner_id
        view.id = "view-under-test"
        view.is_finished = MagicMock(return_value=False)
        view.dispatch = AsyncMock()
        view.on_unauthorized = AsyncMock()
        return view

    def _make_component(self, view, *, owner_only=False):
        component = MagicMock()
        component.custom_id = "host-btn"
        component.view = view
        component._button_owner_only = owner_only
        return component

    def _make_interaction(self, user_id):
        from helpers import make_interaction

        interaction = make_interaction()
        interaction.user.id = user_id
        return interaction

    async def test_owner_click_invokes_callback(self):
        callback_calls = []

        async def user_cb(interaction):
            callback_calls.append(True)

        view = self._make_view(owner_id=1)
        component = self._make_component(view, owner_only=True)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        await stateful_cb(self._make_interaction(user_id=1))

        assert callback_calls == [True]
        view.on_unauthorized.assert_not_awaited()

    async def test_non_owner_click_routes_to_on_unauthorized(self):
        callback_calls = []

        async def user_cb(interaction):
            callback_calls.append(True)

        view = self._make_view(owner_id=1)
        component = self._make_component(view, owner_only=True)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        await stateful_cb(self._make_interaction(user_id=999))

        assert callback_calls == []
        view.on_unauthorized.assert_awaited_once()
        view.dispatch.assert_not_called()

    async def test_default_owner_only_false_preserves_existing_behavior(self):
        """Omitting owner_only, or passing False, runs the callback for any
        user, as a plain button does."""
        callback_calls = []

        async def user_cb(interaction):
            callback_calls.append(True)

        view = self._make_view(owner_id=1)
        component = self._make_component(view, owner_only=False)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        await stateful_cb(self._make_interaction(user_id=999))

        assert callback_calls == [True]
        view.on_unauthorized.assert_not_awaited()

    async def test_view_without_user_id_skips_check(self):
        """Anonymous flows (no view.user_id) skip the gate entirely
        so background or system-driven views still work."""
        callback_calls = []

        async def user_cb(interaction):
            callback_calls.append(True)

        view = self._make_view(owner_id=None)
        component = self._make_component(view, owner_only=True)
        stateful_cb = StatefulComponent().create_stateful_callback(component, user_cb)

        await stateful_cb(self._make_interaction(user_id=999))

        assert callback_calls == [True]
        view.on_unauthorized.assert_not_awaited()

    async def test_kwarg_stored_on_button_instance(self):
        """Verify the kwarg actually lands on the button as
        ``_button_owner_only`` so the integration path through
        ``StatefulButton.__init__`` is wired correctly."""
        btn_default = StatefulButton(label="Default")
        btn_owner = StatefulButton(label="Host", owner_only=True)

        assert btn_default._button_owner_only is False
        assert btn_owner._button_owner_only is True

    @pytest.mark.parametrize("value", [1, "true", None])
    @pytest.mark.parametrize(
        "build, keyword",
        [
            (lambda v: StatefulButton(label="Host", owner_only=v), "owner_only"),
            (lambda v: StatefulButton(label="Step", allow_double_click=v), "allow_double_click"),
            (
                lambda v: StatefulSelect(options=[discord.SelectOption(label="a")], owner_only=v),
                "owner_only",
            ),
        ],
        ids=["button-owner_only", "button-allow_double_click", "select-owner_only"],
    )
    def test_a_setting_that_is_not_a_bool_is_refused(self, build, keyword, value):
        """The gate reads only ``True``, so ``owner_only=1`` built a control
        open to every user with nothing raised."""
        message = f"{keyword} must be a bool, got {type(value).__name__}"

        with pytest.raises(TypeError, match=message):
            build(value)


class TestOwnerOnlyReachesEveryControl:
    """``owner_only`` on the typed selects and through the builders.

    The four typed selects refused the keyword and no builder forwarded it,
    while the guide taught it for "a single button or select". Each case
    builds the real control and drives its real callback.
    """

    def _host(self):
        view = MagicMock()
        view.user_id = 1
        view.id = "view-under-test"
        view.is_finished = MagicMock(return_value=False)
        view.dispatch = AsyncMock()
        view.on_unauthorized = AsyncMock()
        return view

    def _interaction(self, user_id):
        interaction = _make_interaction()
        interaction.user.id = user_id
        return interaction

    async def _drive(self, control, view):
        control._view = view
        await control.callback(self._interaction(user_id=999))
        await control.callback(self._interaction(user_id=1))

    @pytest.mark.parametrize(
        "cls", ["RoleSelect", "ChannelSelect", "UserSelect", "MentionableSelect"]
    )
    async def test_a_typed_select_takes_owner_only(self, cls):
        from cascadeui.components import selects

        picks = []

        async def picked(interaction):
            picks.append(interaction.user.id)

        view = self._host()
        await self._drive(getattr(selects, cls)(callback=picked, owner_only=True), view)
        assert picks == [1]
        view.on_unauthorized.assert_awaited_once()

    @pytest.mark.parametrize("cls", ["RoleSelect", "MentionableSelect"])
    def test_a_typed_select_refuses_an_owner_only_that_is_not_a_bool(self, cls):
        from cascadeui.components import selects

        with pytest.raises(TypeError, match="owner_only must be a bool"):
            getattr(selects, cls)(owner_only=1)

    async def test_the_builders_forward_owner_only(self):
        from cascadeui import RowButton, action_section, button_row, tab_nav

        presses = []

        async def pressed(interaction):
            presses.append(interaction.user.id)

        controls = [
            action_section("Start", label="Start", callback=pressed, owner_only=True).accessory,
            button_row([RowButton("Start", pressed, owner_only=True)]).children[0],
            tab_nav([RowButton("Admin", pressed, owner_only=True)]).children[0],
        ]
        view = self._host()
        for control in controls:
            await self._drive(control, view)
        assert presses == [1, 1, 1]
        assert view.on_unauthorized.await_count == 3

    def test_a_builder_names_itself_when_owner_only_is_not_a_bool(self):
        """The button's own check would refuse it too, naming ``StatefulButton``."""
        from cascadeui import RowButton, action_section, button_row, tab_nav

        async def pressed(interaction):
            pass

        builds = {
            "button_row": lambda: button_row([RowButton("Start", pressed, owner_only=1)]),
            "tab_nav": lambda: tab_nav([RowButton("Start", pressed, owner_only=1)]),
            "action_section": lambda: action_section(
                "Start", label="Start", callback=pressed, owner_only=1
            ),
        }
        for name, build in builds.items():
            with pytest.raises(
                TypeError, match=f"^{name}(, the [a-z]+ at position 0)?: owner_only must be a bool"
            ):
                build()


class TestToggleButton:
    """``ToggleButton`` flips inside the shared stateful callback.

    The class used to build its own callback and assign it over
    ``self.callback``, which replaced the wrapper every guard rides:
    ``owner_only`` was accepted and never read, the finished-view skip
    never ran, the dispatch preceded the user callback, and the acting
    interaction was never bound. These drive the real class rather than
    a mock component, so a future callback assignment that bypasses
    the wrapper fails here.
    """

    def _make_button(self, **kwargs):
        from cascadeui.components.buttons import ToggleButton

        view = MagicMock()
        view.user_id = 1
        view.id = "view-under-test"
        view.is_finished = MagicMock(return_value=False)
        view.dispatch = AsyncMock()
        view.on_unauthorized = AsyncMock()

        button = ToggleButton(label="Mode", **kwargs)
        button._view = view
        return button, view

    def _interaction(self, user_id):
        from helpers import make_interaction

        interaction = make_interaction()
        interaction.user.id = user_id
        return interaction

    async def test_non_owner_cannot_toggle(self):
        calls = []

        async def user_cb(interaction):
            calls.append(True)

        button, view = self._make_button(callback=user_cb, owner_only=True)

        await button.callback(self._interaction(user_id=999))

        assert calls == []
        assert button.is_toggled is False
        view.on_unauthorized.assert_awaited_once()
        view.dispatch.assert_not_awaited()

    async def test_owner_toggles_and_relabels(self):
        button, view = self._make_button(toggled_label="Mode on", owner_only=True)

        await button.callback(self._interaction(user_id=1))

        assert button.is_toggled is True
        assert button.label == "Mode on"
        assert button.style is discord.ButtonStyle.success

        await button.callback(self._interaction(user_id=1))

        assert button.is_toggled is False
        assert button.label == "Mode"
        assert button.style is discord.ButtonStyle.secondary

    async def test_dispatched_value_is_the_state_it_ended_on(self):
        button, view = self._make_button()

        await button.callback(self._interaction(user_id=1))

        payload = view.dispatch.await_args.args[1]
        assert payload["value"] is True

    async def test_sync_callback_is_accepted(self):
        calls = []
        button, _ = self._make_button(callback=lambda interaction: calls.append(True))

        await button.callback(self._interaction(user_id=1))

        assert calls == [True]
        assert button.is_toggled is True

    async def test_finished_view_skips_dispatch(self):
        button, view = self._make_button()
        view.is_finished = MagicMock(return_value=True)

        await button.callback(self._interaction(user_id=1))

        view.dispatch.assert_not_awaited()

    async def test_two_param_callback_receives_post_flip_state(self):
        received = []

        async def cb(interaction, toggled):
            received.append(toggled)

        button, _ = self._make_button(callback=cb)

        await button.callback(self._interaction(user_id=1))
        await button.callback(self._interaction(user_id=1))

        assert received == [True, False]

    async def test_two_param_callback_from_toggled_start(self):
        received = []

        async def cb(interaction, toggled):
            received.append(toggled)

        button, _ = self._make_button(callback=cb, toggled=True)

        await button.callback(self._interaction(user_id=1))

        assert received == [False]

    async def test_one_param_callback_receives_one_argument(self):
        received = []

        async def cb(*args):
            received.append(args)

        button, _ = self._make_button(callback=cb)

        await button.callback(self._interaction(user_id=1))

        assert [len(args) for args in received] == [1]

    def test_zero_param_callback_refused(self):
        from cascadeui.components.buttons import ToggleButton

        with pytest.raises(TypeError) as caught:
            ToggleButton(label="Mode", callback=lambda: None)
        message = str(caught.value)

        assert "ToggleButton callback" in message
        # Both supported shapes are named, and the second one especially:
        # a message that omitted it would read as though this control
        # passes no value, which is what the generic button message says
        # and what this class does not do.
        assert "(interaction, toggled)" in message
        assert "passes no second value" not in message

    async def test_callback_is_the_shared_wrapper(self):
        """The toggle rides ``create_stateful_callback``; the raw
        ``_toggle`` coroutine is never installed as the callback."""
        button, _ = self._make_button()

        assert button.callback.__name__ == "stateful_callback"
        assert button.original_callback == button._toggle


class TestBuilderCustomIdAndDisabled:
    """Interactive builders expose custom_id so persistent panels can use them.

    Without it, every builder-produced button carries an auto id anchored
    on the view instance, which changes on every restart.
    """

    @staticmethod
    async def _cb(interaction):
        pass

    @staticmethod
    async def _cb_value(interaction, value):
        pass

    def test_button_row_suffixes_per_button(self):
        from cascadeui.components.patterns.v2 import button_row

        row = button_row({"Yes": self._cb, "No": self._cb}, custom_id="vote")
        assert [b.custom_id for b in row.children] == ["vote_0", "vote_1"]

    def test_button_row_without_custom_id_is_unchanged(self):
        from cascadeui.components.patterns.v2 import button_row

        row = button_row({"Yes": self._cb})
        assert row.children[0]._provided_custom_id is False

    def test_confirm_section_names_each_half(self):
        from cascadeui.components.patterns.v2 import confirm_section

        _, row = confirm_section("Sure?", on_confirm=self._cb, on_cancel=self._cb, custom_id="wipe")
        assert [b.custom_id for b in row.children] == ["wipe_confirm", "wipe_cancel"]

    @pytest.mark.parametrize("param", ["on_confirm", "on_cancel"])
    def test_confirm_section_refuses_a_two_parameter_callback(self, param):
        """Refused where the prompt is built, naming the parameter, not on
        the first click."""
        from cascadeui.components.patterns.v2 import confirm_section

        callbacks = {"on_confirm": self._cb, "on_cancel": self._cb, param: self._cb_value}
        with pytest.raises(TypeError, match=rf"confirm_section: {param} .*\(interaction\)"):
            confirm_section("Sure?", **callbacks)

    def test_tab_nav_suffixes_per_tab(self):
        from cascadeui.components.patterns.v2 import tab_nav

        row = tab_nav({"A": self._cb, "B": self._cb}, custom_id="tab")
        assert [b.custom_id for b in row.children] == ["tab_0", "tab_1"]

    def test_cycle_and_toggle_buttons_take_custom_id(self):
        from cascadeui.components.patterns.v2 import cycle_button, toggle_button

        cycler = cycle_button(values=["a", "b"], on_change=self._cb_value, custom_id="preset")
        toggler = toggle_button(active=True, on_toggle=self._cb_value, custom_id="dark")
        assert cycler.custom_id == "preset"
        assert toggler.custom_id == "dark"

    def test_link_section_takes_disabled_like_its_siblings(self):
        from cascadeui.components.patterns.v2 import link_section

        section = link_section("Docs", label="Open", url="https://x.dev", disabled=True)
        assert section.accessory.disabled is True

    def test_image_section_renders_multiple_text_lines(self):
        from cascadeui.components.patterns.v2 import image_section

        section = image_section("Ada", "12W / 20G", url="https://x.dev/a.png")
        assert [c.content for c in section.children] == ["Ada", "12W / 20G"]

    def test_image_section_rejects_a_fourth_line(self):
        from cascadeui.components.patterns.v2 import image_section

        with pytest.raises(ValueError, match="a Section holds at most 3"):
            image_section("a", "b", "c", "d", url="https://x.dev/a.png")

    def test_gallery_takes_per_item_spoilers(self):
        from cascadeui.components.patterns.v2 import gallery

        g = gallery("https://x.dev/1.png", "https://x.dev/2.png", spoilers=[True, False])
        assert [i.spoiler for i in g.items] == [True, False]

    def test_gallery_spoilers_length_must_match(self):
        from cascadeui.components.patterns.v2 import gallery

        with pytest.raises(ValueError, match="spoilers length"):
            gallery("https://x.dev/1.png", spoilers=[True, False])

    def test_stats_card_takes_spoiler_like_card(self):
        from cascadeui.components.patterns.v2 import stats_card

        assert stats_card("Title", {"a": 1}, spoiler=True).spoiler is True

    @pytest.mark.parametrize(
        "builder",
        [
            "toggle_button",
            "cycle_button",
            "choice_row",
            "button_row",
            "confirm_section",
            "action_section",
            "tab_nav",
            "ConfirmationButtons",
            "PaginationControls",
        ],
    )
    def test_a_custom_id_that_is_not_a_str_is_refused(self, builder):
        """Four builders raised len()'s message naming nothing, and the composing
        ones shipped "5_confirm". discord.py refuses an int id itself."""
        from cascadeui.components.patterns import v1, v2

        make = {
            "toggle_button": lambda: v2.toggle_button(
                active=True, on_toggle=self._cb_value, custom_id=5
            ),
            "cycle_button": lambda: v2.cycle_button(
                values=[1, 2], on_change=self._cb_value, custom_id=5
            ),
            "choice_row": lambda: v2.choice_row(
                {"a": 1, "b": 2}, on_select=self._cb_value, custom_id=5
            ),
            "button_row": lambda: v2.button_row({"a": self._cb}, custom_id=5),
            "confirm_section": lambda: v2.confirm_section(
                "ok?", on_confirm=self._cb, on_cancel=self._cb, custom_id=5
            ),
            "action_section": lambda: v2.action_section(
                "text", label="Go", callback=self._cb, custom_id=5
            ),
            "tab_nav": lambda: v2.tab_nav({"a": self._cb}, custom_id=5),
            "ConfirmationButtons": lambda: v1.ConfirmationButtons(custom_id=5),
            "PaginationControls": lambda: v1.PaginationControls(page_count=3, custom_id=5),
        }[builder]
        with pytest.raises(TypeError, match=rf"^{builder}: custom_id must be a str, got int"):
            make()

    async def test_pagination_controls_rebuilt_per_render_keep_their_ids(self):
        """The buttons called methods bound to the controls, and generated ids
        compare a bound method's object by identity, so controls rebuilt on
        every render gave Previous and Next new ids each time and a page step
        sent while a render was on its way was dropped as stale."""
        from cascadeui import StatefulView
        from cascadeui.components.patterns.v1 import PaginationControls

        received = []

        async def cb(interaction, page):
            received.append(page)

        view = StatefulView(interaction=_make_interaction())

        def render():
            view.clear_items()
            controls = PaginationControls(page_count=3, current_page=1, on_page_changed=cb)
            controls.add_to_view(view)
            view._stabilize_custom_ids()
            return controls, [item.custom_id for item in view.children]

        _, first = render()
        controls, second = render()

        assert second == first
        await controls.next_button.callback(_make_interaction())
        assert received == [2]

    @pytest.mark.parametrize("kind", ["pagination", "confirmation"])
    async def test_a_persistent_view_sends_the_composite_given_a_custom_id(self, kind):
        """A persistent view refuses a generated id, and neither composite
        took one: the send told the caller to set a custom_id the class
        offered no way to pass."""
        from cascadeui import PersistentView
        from cascadeui.components.patterns.v1 import ConfirmationButtons, PaginationControls

        async def page(interaction, page):
            pass

        async def answer(interaction):
            pass

        def build(custom_id):
            if kind == "pagination":
                return PaginationControls(page_count=3, on_page_changed=page, custom_id=custom_id)
            return ConfirmationButtons(on_confirm=answer, on_cancel=answer, custom_id=custom_id)

        class Panel(PersistentView):
            def __init__(self, *args, custom_id=None, **kwargs):
                super().__init__(*args, **kwargs)
                build(custom_id).add_to_view(self)

        refused = Panel(interaction=_make_interaction(), persistence_key=f"{kind}_none")
        with pytest.raises(ValueError, match="is missing a custom_id"):
            await refused.send()

        view = Panel(interaction=_make_interaction(), persistence_key=f"{kind}_set", custom_id="pg")
        assert await view.send() is not None
        expected = (
            ["pg_prev", "pg_indicator", "pg_next"]
            if kind == "pagination"
            else ["pg_confirm", "pg_cancel"]
        )
        assert [item.custom_id for item in view.children] == expected


class TestComposedCustomIdLength:
    """The builders concatenate, so the composed length is theirs to answer for.

    A base well inside Discord's 100-char cap can be pushed past it by a
    suffix the caller never sees, and discord.py stores custom_id
    unchecked, so it would surface as an HTTP 400 naming no component.
    """

    @staticmethod
    async def _cb(interaction):
        pass

    def test_confirm_section_rejects_an_overlong_composition(self):
        from cascadeui.components.patterns.v2 import confirm_section

        with pytest.raises(ValueError, match="over Discord's 100-character cap"):
            confirm_section("Sure?", on_confirm=self._cb, on_cancel=self._cb, custom_id="x" * 95)

    def test_button_row_boundary_is_exactly_100(self):
        from cascadeui.components.patterns.v2 import button_row

        row = button_row({"A": self._cb}, custom_id="x" * 98)
        assert len(row.children[0].custom_id) == 100

        with pytest.raises(ValueError, match="100-character cap"):
            button_row({"A": self._cb}, custom_id="x" * 99)

    def test_error_names_the_shortening_target(self):
        from cascadeui.components.patterns.v2 import tab_nav

        with pytest.raises(ValueError, match="at most 98 characters"):
            tab_nav({"A": self._cb}, custom_id="x" * 99)

    def test_a_composite_custom_id_too_long_for_its_suffix_is_refused(self):
        """The longest suffix is checked first, so the length a refusal names
        fits every id the controls compose. Checked in order, a 96-character
        base was told 95, which the next suffix refused again."""
        from cascadeui.components.patterns.v1 import PaginationControls

        with pytest.raises(
            ValueError, match=r"(?s)custom_id 'x+_indicator' is 106 characters.*at most 90 "
        ):
            PaginationControls(page_count=2, custom_id="x" * 96)
        assert PaginationControls(page_count=2, custom_id="x" * 90).indicator.custom_id


class TestImageSectionEmptyLines:
    """An empty line is dropped rather than rendered.

    Discord rejects a text display with empty content and fails the whole
    message, so a formatter returning "" for one entry would otherwise
    take down every component beside it.
    """

    def test_empty_secondary_is_dropped(self):
        from cascadeui.components.patterns.v2 import image_section

        section = image_section("Ada", "", url="https://x.dev/a.png")
        assert [c.content for c in section.children] == ["Ada"]

    def test_empty_middle_line_is_dropped(self):
        from cascadeui.components.patterns.v2 import image_section

        section = image_section("Ada", "", "12W", url="https://x.dev/a.png")
        assert [c.content for c in section.children] == ["Ada", "12W"]

    def test_all_lines_empty_raises(self):
        from cascadeui.components.patterns.v2 import image_section

        with pytest.raises(ValueError, match="at least one non-empty text line"):
            image_section("", "", url="https://x.dev/a.png")

    def test_a_dropped_line_still_leaves_a_valid_section(self):
        """A Section with one text child and an accessory is legal, which is
        why dropping beats raising here.
        """
        from cascadeui.components.patterns.v2 import image_section
        from cascadeui.views._placement import validate_placement

        view = RenderableLayoutView()
        view.add_item(image_section("Ada", "", url="https://x.dev/a.png"))
        validate_placement(view)


# // ========================================( Checked when built )======================================== // #


class TestTheToggledLabelIsChecked:
    """A ``ToggleButton``'s toggled label shows only after a click, so the
    send's check never saw it and the click that showed it was refused."""

    def test_a_toggled_label_past_the_cap_is_refused(self):
        from cascadeui.components.buttons import ToggleButton

        with pytest.raises(ValueError, match=r"ToggleButton toggled_label is 81 characters"):
            ToggleButton(label="a", toggled_label="x" * 81)

    def test_the_default_toggled_label_is_checked_too(self):
        from cascadeui.components.buttons import ToggleButton

        with pytest.raises(ValueError, match=r"toggled_label \(the default, .* is 81 characters"):
            ToggleButton(label="y" * 79)
        ToggleButton(label="y" * 78)


class TestADropdownOptionKeyIsChecked:
    """A misspelled option key was read as absent: ``"valeu"`` sent the
    label as the value, so the pick never matched what the code compared."""

    @pytest.mark.parametrize(
        "option",
        [{"label": "Red", "valeu": "r"}, {"label": "Red", "value": "r", "desciption": "warm"}],
        ids=["value", "description"],
    )
    def test_a_misspelled_key_is_refused(self, option):
        with pytest.raises(TypeError, match=r"Dropdown options\[0\]"):
            Dropdown(options=[option])

    def test_every_key_it_reads_is_taken(self):
        drop = Dropdown(
            options=[
                {
                    "label": "Red",
                    "value": "r",
                    "description": "warm",
                    "emoji": "\N{LARGE RED CIRCLE}",
                    "default": True,
                }
            ]
        )
        assert drop.options[0].value == "r"


class TestAToggleGroupClickAnswersOnce:
    """A ``ToggleGroup`` changes its own buttons, as ``ToggleButton`` and ``cycle_button`` do:
    the click's one answer carries the restyle. It edited the message for the buttons and
    then again for what ``on_select`` drew."""

    @staticmethod
    async def _sent(on_select=None):
        from cascadeui import StatefulView, ToggleGroup
        from cascadeui.testing import stub_interaction

        view = StatefulView(interaction=stub_interaction())
        group = ToggleGroup(options=["A", "B"], on_select=on_select)
        group.add_to_view(view)
        message = await view.send(content="start")
        return view, group, message

    async def test_a_pick_whose_callback_draws_makes_one_request(self):
        from cascadeui.testing import click

        holder = {}

        async def picked(interaction, value):
            await holder["view"].refresh(content=f"picked {value}")

        view, group, message = await self._sent(picked)
        holder["view"] = view
        before = len(message.edits)

        await click(view, "B")

        assert len(message.edits) - before == 1
        assert message.content == "picked B"
        assert {b.label: b.style for b in view.children} == {
            "A": discord.ButtonStyle.secondary,
            "B": discord.ButtonStyle.primary,
        }

    async def test_a_pick_with_no_callback_shows_the_restyle(self):
        from cascadeui.testing import click

        view, group, message = await self._sent()
        before = len(message.edits)

        interaction = await click(view, "B")

        assert interaction.answered
        assert len(message.edits) - before == 1
        assert group.selected == "B"

    async def test_a_click_on_a_closed_host_edits_nothing(self):
        view, group, message = await self._sent()
        await view.exit()
        before = len(message.edits)
        button = next(b for b in group._buttons if b.label == "B")

        from cascadeui.testing import stub_interaction

        await button.callback(
            stub_interaction(type=discord.InteractionType.component, message=message)
        )

        assert len(message.edits) == before

    async def test_on_a_plain_discord_view_the_click_is_acknowledged(self):
        from cascadeui import ToggleGroup
        from cascadeui.testing import stub_interaction

        view = discord.ui.View()
        group = ToggleGroup(options=["A", "B"])
        group.add_to_view(view)
        interaction = stub_interaction(type=discord.InteractionType.component)

        await group._buttons[1].callback(interaction)

        assert interaction.answered
        assert group.selected == "B"

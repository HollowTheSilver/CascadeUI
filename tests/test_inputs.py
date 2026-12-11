"""Tests for modal input wrappers and Modal construction contracts.

Covers the canonical validator-attachment API: validators live on
input wrapper instances (TextInput, Checkbox, CheckboxGroup, RadioGroup,
FileUpload) and are auto-collected by ``Modal`` at construction time.
"""

import asyncio
import datetime
import io
import logging
import sys
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import ActionRow, TextDisplay
from helpers import make_interaction, until

from cascadeui.components.base import StatefulButton
from cascadeui.components.inputs import (
    Checkbox,
    CheckboxGroup,
    FileUpload,
    Modal,
    RadioGroup,
    TextInput,
    _assign_submitted_value,
)
from cascadeui.state.singleton import get_store
from cascadeui.testing import StubMessage, stub_interaction, stub_message
from cascadeui.validation import min_length, regex
from cascadeui.views.layout import StatefulLayoutView

# // ========================================( TextInput._slug )======================================== // #


class TestTextInputSlug:
    """TextInput._slug converts labels to deterministic custom_id fragments."""

    def test_basic_label(self):
        assert TextInput._slug("Username") == "input_username"

    def test_label_with_spaces(self):
        assert TextInput._slug("Full Name") == "input_full_name"

    def test_label_mixed_case(self):
        assert TextInput._slug("Email Address") == "input_email_address"

    def test_slug_matches_construction(self):
        field = TextInput(label="Username")
        assert field.custom_id == TextInput._slug("Username")

    def test_slug_is_classmethod(self):
        # Reachable both on the class and on an instance; no instance state required
        assert TextInput._slug("Foo") == "input_foo"
        assert TextInput(label="Bar")._slug("Foo") == "input_foo"

    def test_slug_delegates_to_slugify(self):
        # Punctuation collapses to a single underscore (the shared slugify
        # rule) instead of surviving verbatim, keeping modal input ids safe.
        from cascadeui import slugify

        assert TextInput._slug("A/B Test!") == "input_a_b_test"
        assert TextInput._slug("A/B Test!") == f"input_{slugify('A/B Test!')}"


# // ========================================( TextInput.validators )======================================== // #


class TestTextInputValidators:
    """TextInput stores and exposes validators from the kwarg."""

    def test_default_is_empty_list(self):
        field = TextInput(label="Username")
        assert field.validators == []

    def test_validators_kwarg_stored(self):
        v1 = min_length(3)
        v2 = regex(r"^[a-z]+$", "lowercase only")
        field = TextInput(label="Username", validators=[v1, v2])
        assert field.validators == [v1, v2]

    def test_validators_defensive_copy(self):
        # Mutating the source list after construction must not leak into the instance
        source = [min_length(3)]
        field = TextInput(label="Username", validators=source)
        source.append(regex(r"^[a-z]+$", "lowercase only"))
        assert len(field.validators) == 1

    def test_none_validators_becomes_empty_list(self):
        field = TextInput(label="Username", validators=None)
        assert field.validators == []


# // ========================================( Modal auto-collection )======================================== // #


class TestModalValidatorAutoCollect:
    """Modal auto-collects validators from all five input wrapper types."""

    def test_no_validators_produces_empty_dict(self):
        modal = Modal(
            title="Test",
            inputs=[TextInput(label="Username"), TextInput(label="Email")],
        )
        assert modal.validators == {}

    def test_single_field_validators_collected(self):
        v = min_length(3)
        modal = Modal(
            title="Test",
            inputs=[TextInput(label="Username", validators=[v])],
        )
        assert modal.validators == {"input_username": [v]}

    def test_multiple_fields_collected_under_custom_ids(self):
        v1 = min_length(3)
        v2 = regex(r"@", "must contain @")
        modal = Modal(
            title="Test",
            inputs=[
                TextInput(label="Username", validators=[v1]),
                TextInput(label="Email", validators=[v2]),
                TextInput(label="Bio"),  # no validators -- not in dict
            ],
        )
        assert modal.validators == {
            "input_username": [v1],
            "input_email": [v2],
        }
        assert "input_bio" not in modal.validators

    def test_modal_collects_defensive_copy(self):
        # Mutating TextInput.validators after Modal construction must not leak
        v1 = min_length(3)
        field = TextInput(label="Username", validators=[v1])
        modal = Modal(title="Test", inputs=[field])
        field.validators.append(regex(r"^[a-z]+$", "lowercase only"))
        assert len(modal.validators["input_username"]) == 1

    def test_raw_discord_textinput_escape_hatch(self):
        # Raw discord.ui.TextInput items still work but carry no validators
        raw = discord.ui.TextInput(label="Raw", custom_id="raw_field")
        modal = Modal(
            title="Test",
            inputs=[TextInput(label="Username", validators=[min_length(3)]), raw],
        )
        assert "input_username" in modal.validators
        assert "raw_field" not in modal.validators
        assert "raw_field" in modal.inputs


# // ========================================( Modal view_id dispatch wiring )======================================== // #


class TestModalViewIdWiring:
    """Modal stores view_id for callback routing back to the originating view."""

    def test_view_id_stored_from_kwargs(self):
        modal = Modal(title="Test", inputs=[TextInput(label="X")], view_id="view_abc")
        assert modal.view_id == "view_abc"

    def test_view_id_defaults_to_none(self):
        modal = Modal(title="Test", inputs=[TextInput(label="X")])
        assert modal.view_id is None

    def test_an_unrecognized_keyword_is_refused(self):
        """``on_submit`` is the method discord.py subclasses override.

        Reaching for it as the constructor keyword left the handler unset,
        and the modal then acknowledged every submission, ran nothing, and
        logged nothing.
        """
        with pytest.raises(TypeError, match="on_submit"):
            Modal(title="Test", inputs=[TextInput(label="X")], on_submit=lambda i, v: None)

    def test_custom_id_reaches_discord_py(self):
        """A real ``discord.ui.Modal`` parameter was discarded with the rest."""
        modal = Modal(title="Test", inputs=[TextInput(label="X")], custom_id="settings_modal")
        assert modal.custom_id == "settings_modal"

    def test_a_custom_id_that_is_not_a_str_is_refused(self):
        """discord.py stores a modal's id unchecked, and a submission, whose id
        is text, was then discarded as unknown: the modal opened and its
        submit ran nothing."""
        with pytest.raises(TypeError, match="Modal: custom_id must be a str, got int: 5"):
            Modal(title="Test", inputs=[TextInput(label="X")], custom_id=5)

    def test_a_custom_id_over_100_characters_is_refused(self):
        """discord.py documents the cap and does not check it, so the modal
        constructed and opened; every builder already refused one."""
        with pytest.raises(ValueError, match="Modal: custom_id .* is 101 characters"):
            Modal(title="Test", inputs=[TextInput(label="X")], custom_id="x" * 101)
        assert Modal(title="Test", inputs=[TextInput(label="X")], custom_id="x" * 100)

    def test_an_empty_custom_id_is_refused(self):
        """discord.py keeps ``""`` and sends it; Discord takes 1 to 100 characters,
        so the modal failed to open on the click."""
        with pytest.raises(ValueError, match="Modal custom_id is empty; Discord takes 1 to 100"):
            Modal(title="Test", inputs=[TextInput(label="X")], custom_id="")

    def test_a_one_parameter_callback_is_refused(self):
        """``on_submit`` calls the handler with the collected values, always.

        A one-parameter callback could only ever raise a bare arity error at
        submit time, from inside the library.
        """

        async def handler(interaction):
            pass

        with pytest.raises(TypeError, match=r"cannot be called with \(interaction, values\)"):
            Modal(title="Test", inputs=[TextInput(label="X")], callback=handler)

    def test_a_two_parameter_callback_is_accepted(self):
        async def handler(interaction, values):
            pass

        modal = Modal(title="Test", inputs=[TextInput(label="X")], callback=handler)

        assert modal.user_callback is handler


# // ========================================( TextInput.value + Modal.values_by_input )======================================== // #


class TestSubmittedValuePropagation:
    """After submit, each wrapped TextInput instance owns its submitted value."""

    def test_textinput_value_defaults_to_none(self):
        field = TextInput(label="Username")
        assert field.value is None

    def test_modal_values_by_input_empty_before_submit(self):
        modal = Modal(title="T", inputs=[TextInput(label="X")])
        assert modal.values_by_input == {}

    async def test_rejected_value_is_not_written_to_the_wrapper(self):
        """The wrapper is documented as populated only after validation passes.

        The write-back used to run before the validation gate, so a caller
        reading ``.value`` after a failed submit saw the rejected input.
        """
        from unittest.mock import AsyncMock, MagicMock

        from cascadeui.validation import ValidationResult

        def reject(value, field, all_values):
            return ValidationResult(False, "no")

        field = TextInput(label="Email", required=True, validators=[reject])
        modal = Modal(title="T", inputs=[field])
        for wrapped, discord_input in modal._wrapped_pairs:
            discord_input._value = "rejected"

        interaction = MagicMock()
        interaction.user.id = 1
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        await modal.on_submit(interaction)

        assert field.value is None  # not populated on failure
        assert modal.values_by_input == {}

    def test_wrapped_pairs_track_input_instances(self):
        a = TextInput(label="Name")
        b = TextInput(label="Age")
        modal = Modal(title="T", inputs=[a, b])
        assert len(modal._wrapped_pairs) == 2
        assert modal._wrapped_pairs[0][0] is a
        assert modal._wrapped_pairs[1][0] is b

    async def test_on_submit_stamps_value_onto_instances(self):
        # discord.ui.TextInput.value is a real property over discord.py
        # internals and cannot be set directly. Replace the paired children
        # with lightweight shims exposing only the attributes on_submit reads.
        a = TextInput(label="Name")
        b = TextInput(label="Age")

        captured = {}

        async def callback(interaction, values):
            captured["a"] = a.value
            captured["b"] = b.value
            captured["by_input_a"] = interaction._modal.values_by_input[a]

        modal = Modal(title="T", inputs=[a, b], callback=callback)

        class _Shim:
            def __init__(self, custom_id, value):
                self.custom_id = custom_id
                self.value = value

        shim_a = _Shim("input_name", "Kael")
        shim_b = _Shim("input_age", "42")
        modal._wrapped_pairs = [(a, shim_a), (b, shim_b)]
        # ``self.children`` is a read-only property on discord.ui.Modal; patch
        # it on the type for the duration of this call so the legacy
        # values-dict collection loop sees the shims instead of the real
        # discord.ui.TextInput children (whose ``.value`` is unwritable).
        from unittest.mock import patch

        class _Response:
            def __init__(self):
                self._done = False

            def is_done(self):
                return self._done

            async def defer(self):
                self._done = True

        class _Interaction:
            def __init__(self, modal):
                self.response = _Response()
                self._modal = modal
                self.user = type("U", (), {"id": 1})()

        interaction = _Interaction(modal)
        with patch.object(type(modal).__mro__[1], "children", new=[shim_a, shim_b], create=True):
            await modal.on_submit(interaction)

        assert a.value == "Kael"
        assert b.value == "42"
        assert modal.values_by_input == {a: "Kael", b: "42"}
        assert captured == {"a": "Kael", "b": "42", "by_input_a": "Kael"}


class TestModalAckBackstop:
    """discord.py's modal dispatch has no auto-defer timer, so ``on_submit``
    arms one before the (potentially slow, I/O-bound) validators run on the 3s
    interaction clock.
    """

    async def test_timer_fires_during_slow_validator(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from cascadeui.validation import ValidationResult

        deferred_during = {}

        async def slow_reject(value, field, all_values):
            # Simulate a DB-backed validator on the 3s clock.
            await asyncio.sleep(0.15)
            deferred_during["value"] = interaction.response.defer.called
            return ValidationResult(False, "no")

        field = TextInput(label="Email", required=True, validators=[slow_reject])
        modal = Modal(title="T", inputs=[field])
        modal.auto_defer_delay = 0.05  # fires before the 0.15s validator ends
        for wrapped, discord_input in modal._wrapped_pairs:
            discord_input._value = "x"

        interaction = MagicMock()
        interaction.user.id = 1
        interaction.response.is_done.return_value = False

        def answered(*args, **kwargs):
            interaction.response.is_done.return_value = True

        interaction.response.send_message = AsyncMock(side_effect=answered)
        interaction.response.defer = AsyncMock(side_effect=answered)
        interaction.followup.send = AsyncMock()

        await modal.on_submit(interaction)

        assert deferred_during["value"] is True
        # The deferred submission's errors go out as a followup.
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()

    async def test_scheduled_task_covers_slow_interaction_check(self):
        """A slow interaction_check override is acked before the 3s wall.

        discord.py's dispatcher runs interaction_check before on_submit, so
        on_submit's own timer cannot cover it; the Modal._scheduled_task
        override arms a backstop for the whole dispatch.
        """
        import asyncio

        from helpers import make_interaction

        acked_during_check = {}

        class SlowCheckModal(Modal):
            auto_defer_delay = 0.05

            async def interaction_check(self, interaction):
                await asyncio.sleep(0.15)
                acked_during_check["value"] = interaction.response.defer.await_count >= 1
                return True

            async def on_submit(self, interaction):
                pass

        modal = SlowCheckModal(title="T", inputs=[])
        interaction = make_interaction()

        await modal._scheduled_task(interaction, [], {})

        assert acked_during_check["value"] is True

    async def test_scheduled_task_acks_on_raise(self):
        """A fast-raising on_submit does not leave the interaction unacked.

        discord.py's Modal.on_error only logs, so without the override's
        post-dispatch defer a raising validator or callback would strand the
        interaction as "This interaction failed".
        """
        from helpers import make_interaction

        class RaiseModal(Modal):
            async def interaction_check(self, interaction):
                return True

            async def on_submit(self, interaction):
                raise RuntimeError("fast failure")

        modal = RaiseModal(title="T", inputs=[])
        interaction = make_interaction()

        await modal._scheduled_task(interaction, [], {})

        assert interaction.response.is_done()

    @staticmethod
    def _refusing_send(interaction):
        """Refuse a second answer with InteractionResponded, as discord.py does."""
        answer = interaction.response.send_message

        async def refuse(*args, **kwargs):
            if interaction.response.is_done():
                raise discord.InteractionResponded(interaction)
            return await answer(*args, **kwargs)

        interaction.response.send_message = AsyncMock(side_effect=refuse)
        return interaction

    async def test_an_on_error_answer_the_timer_beat_is_reported(self, caplog):
        """An on_error override answering through interaction.response after
        the submission's timer acknowledged it raised InteractionResponded out
        of the dispatch, and the log named no cause."""
        import logging

        class LateModal(Modal):
            auto_defer_delay = 0.05

            async def interaction_check(self, interaction):
                return True

            async def on_submit(self, interaction):
                raise RuntimeError("boom")

            async def on_error(self, interaction, error):
                await until(interaction.response.is_done)
                await interaction.response.send_message("Sorry!", ephemeral=True)

        modal = LateModal(title="T", inputs=[])
        interaction = self._refusing_send(make_interaction())

        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            await modal._scheduled_task(interaction, [], {})

        assert any(
            "respond()" in r.getMessage() and "LateModal" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui") and r.levelno == logging.WARNING
        )

    async def test_an_on_error_answering_twice_itself_still_raises(self):
        """Only an answer the acknowledgement beat is caught; a second answer
        the override made itself raises, as in discord.py."""

        class TwiceModal(Modal):
            async def interaction_check(self, interaction):
                return True

            async def on_submit(self, interaction):
                raise RuntimeError("boom")

            async def on_error(self, interaction, error):
                await interaction.response.send_message("one", ephemeral=True)
                await interaction.response.send_message("two", ephemeral=True)

        modal = TwiceModal(title="T", inputs=[])
        interaction = self._refusing_send(make_interaction())

        with pytest.raises(discord.InteractionResponded):
            await modal._scheduled_task(interaction, [], {})

    def test_negative_auto_defer_delay_rejected_at_definition(self):
        """A non-positive auto_defer_delay fails when the Modal subclass is defined."""
        with pytest.raises(ValueError, match="auto_defer_delay must be a positive number"):

            class BadModal(Modal):
                auto_defer_delay = -1

    def test_auto_defer_delay_at_the_3s_deadline_rejected_at_definition(self):
        """Raising the backstop for a slow validator only helps below Discord's
        deadline; a value at or past it can never land in time."""
        with pytest.raises(ValueError, match="acknowledgment deadline"):

            class BadModal(Modal):
                auto_defer_delay = 3.0

    def test_auto_defer_delay_just_under_the_deadline_accepted(self):
        class SlowValidatorModal(Modal):
            auto_defer_delay = 2.9

        assert SlowValidatorModal.auto_defer_delay == 2.9


class TestModalPostSubmitDeferHardening:
    """The trailing post-submit ack mirrors the view's ``_scheduled_task``
    defer: a dead (10062) or already-acked interaction must not turn a
    successful submission into an unhandled error routed to ``on_error``."""

    async def test_post_submit_defer_swallows_dead_interaction(self):
        from unittest.mock import AsyncMock, MagicMock

        modal = Modal(title="T", inputs=[])

        interaction = MagicMock()
        interaction.user = MagicMock(id=1)
        interaction.response = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.defer = AsyncMock(side_effect=discord.NotFound(MagicMock(), ""))

        await modal.on_submit(interaction)  # must not raise

    async def test_post_submit_defer_swallows_already_acked_race(self):
        from unittest.mock import AsyncMock, MagicMock

        modal = Modal(title="T", inputs=[])

        interaction = MagicMock()
        interaction.user = MagicMock(id=1)
        interaction.response = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.defer = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=400), {"code": 40060})
        )

        await modal.on_submit(interaction)  # must not raise


# // ========================================( Checkbox )======================================== // #


class TestCheckbox:
    """Checkbox input derives custom_id from label and stores boolean value."""

    def test_custom_id_from_label(self):
        cb = Checkbox(label="Accept Terms")
        assert cb.custom_id == "input_accept_terms"

    def test_default_value(self):
        cb = Checkbox(label="Opt In")
        assert cb.value is None
        assert cb.default is False

    def test_default_true(self):
        cb = Checkbox(label="Opt In", default=True)
        assert cb.default is True

    def test_validators_stored(self):
        v = min_length(1)  # not meaningful for bool, but tests the plumbing
        cb = Checkbox(label="Check", validators=[v])
        assert cb.validators == [v]

    def test_builds_its_discord_component(self):
        cb = Checkbox(label="Check", default=True)
        comp = cb._create_discord_component()
        assert isinstance(comp, discord.ui.Label)
        assert comp.text == "Check"
        inner = comp.component
        assert isinstance(inner, discord.ui.Checkbox)
        assert inner.custom_id == "input_check"
        assert inner.default is True


# // ========================================( CheckboxGroup )======================================== // #


class TestCheckboxGroup:
    """CheckboxGroup input derives custom_id from label and stores multi-values."""

    def test_custom_id_from_label(self):
        cg = CheckboxGroup(label="Toppings", options=[{"label": "Cheese", "value": "cheese"}])
        assert cg.custom_id == "input_toppings"

    def test_values_default_none(self):
        cg = CheckboxGroup(label="X", options=[{"label": "A", "value": "a"}])
        assert cg.values is None

    def test_empty_options_rejected_at_construction(self):
        """Discord accepts 1-10 checkbox options; the bound is enforced at
        construction so the mistake surfaces where the options are built,
        not as an HTTP 400 when the modal opens.
        """
        with pytest.raises(ValueError, match="accepts 1-10"):
            CheckboxGroup(label="Empty", options=[])

    def test_eleven_options_rejected_at_construction(self):
        options = [{"label": f"O{i}", "value": str(i)} for i in range(11)]
        with pytest.raises(ValueError, match="accepts 1-10"):
            CheckboxGroup(label="Overfull", options=options)

    def test_ten_options_accepted(self):
        options = [{"label": f"O{i}", "value": str(i)} for i in range(10)]
        cg = CheckboxGroup(label="Full", options=options)
        assert len(cg.options) == 10

    def test_dict_options_converted(self):
        cg = CheckboxGroup(
            label="Toppings",
            options=[
                {"label": "Cheese", "value": "cheese"},
                {"label": "Bacon"},
            ],
        )
        assert len(cg.options) == 2
        assert isinstance(cg.options[0], discord.CheckboxGroupOption)
        assert cg.options[1].value == "Bacon"  # defaults to label

    def test_native_options_passthrough(self):
        opt = discord.CheckboxGroupOption(label="A", value="a")
        cg = CheckboxGroup(label="X", options=[opt])
        assert cg.options[0] is opt

    def test_builds_its_discord_component(self):
        cg = CheckboxGroup(
            label="Sizes",
            options=[discord.CheckboxGroupOption(label="S", value="s")],
            min_values=1,
            max_values=3,
        )
        comp = cg._create_discord_component()
        assert isinstance(comp, discord.ui.Label)
        assert comp.text == "Sizes"
        inner = comp.component
        assert isinstance(inner, discord.ui.CheckboxGroup)
        assert inner.custom_id == "input_sizes"
        assert inner.min_values == 1
        assert inner.max_values == 3

    def test_validators_collected_by_modal(self):
        v = min_length(1)
        cg = CheckboxGroup(
            label="Picks",
            options=[discord.CheckboxGroupOption(label="A", value="a")],
            validators=[v],
        )
        modal = Modal(title="T", inputs=[cg])
        assert modal.validators == {"input_picks": [v]}

    def test_wrapped_pairs_include_checkbox_group(self):
        cg = CheckboxGroup(
            label="X",
            options=[discord.CheckboxGroupOption(label="A", value="a")],
        )
        modal = Modal(title="T", inputs=[cg])
        assert len(modal._wrapped_pairs) == 1
        assert modal._wrapped_pairs[0][0] is cg


# // ========================================( RadioGroup )======================================== // #


class TestConstructionBoundValidation:
    """Documented numeric bounds raise a directed ValueError at construction,
    instead of a Discord HTTP 400 when the modal opens."""

    def test_textinput_min_length_out_of_range(self):
        with pytest.raises(ValueError, match="min_length=5000"):
            TextInput(label="X", min_length=5000)

    def test_textinput_max_length_out_of_range(self):
        with pytest.raises(ValueError, match="max_length=5000"):
            TextInput(label="X", max_length=5000)

    def test_textinput_valid_bounds_ok(self):
        ti = TextInput(label="X", min_length=0, max_length=100)
        assert ti.min_length == 0 and ti.max_length == 100

    def test_textinput_none_bounds_ok(self):
        ti = TextInput(label="X")
        assert ti.min_length is None and ti.max_length is None

    def test_checkboxgroup_max_values_out_of_range(self):
        with pytest.raises(ValueError, match="max_values=11"):
            CheckboxGroup(label="X", options=[{"label": "A", "value": "a"}], max_values=11)

    def test_fileupload_max_values_out_of_range(self):
        with pytest.raises(ValueError, match="max_values=11"):
            FileUpload(label="X", max_values=11)

    def test_fileupload_valid_bounds_ok(self):
        fu = FileUpload(label="X", min_values=0, max_values=5, required=False)
        assert fu.max_values == 5

    @pytest.mark.parametrize(
        "build",
        [
            lambda **kw: CheckboxGroup("Pick", options=[{"label": "a"}], **kw),
            lambda **kw: FileUpload("Files", **kw),
        ],
        ids=["checkbox_group", "file_upload"],
    )
    def test_no_minimum_on_a_required_input_raises(self, build):
        """Discord's reference: ``min_values`` "must be either omitted or at
        least 1 if required is omitted or true", so the modal failed to open."""
        with pytest.raises(ValueError, match="min_values=0 asks for no pick while required=True"):
            build(min_values=0)
        assert build(min_values=0, required=False).min_values == 0
        assert build(min_values=1).min_values == 1

    @pytest.mark.parametrize(
        "component",
        [
            lambda **kw: discord.ui.CheckboxGroup(
                options=[discord.CheckboxGroupOption(label="a", value="a")], **kw
            ),
            lambda **kw: discord.ui.FileUpload(**kw),
            lambda **kw: discord.ui.Select(options=[discord.SelectOption(label="a")], **kw),
        ],
        ids=["checkbox_group", "file_upload", "select"],
    )
    def test_no_minimum_on_a_required_raw_input_raises(self, component):
        """discord.py defaults these to required and sends the pair Discord refuses."""
        with pytest.raises(ValueError, match="Modal: .* min_values=0 asks for no pick"):
            Modal(title="T", inputs=[discord.ui.Label(text="X", component=component(min_values=0))])
        optional = component(min_values=0, required=False)
        assert Modal(title="T", inputs=[discord.ui.Label(text="X", component=optional)])

    def test_textinput_min_length_above_max_length_raises(self):
        with pytest.raises(ValueError, match="min_length=10 is above max_length=5"):
            TextInput(label="X", min_length=10, max_length=5)
        assert TextInput(label="X", min_length=5, max_length=5).min_length == 5

    def test_textinput_style_that_is_not_a_text_style_raises(self):
        """discord.py read ``.value`` off the style only when the modal opened,
        so ``style="long"`` raised AttributeError there, naming nothing."""
        with pytest.raises(TypeError, match="style must be a discord.TextStyle, got str"):
            TextInput(label="Bio", style="long")
        styled = TextInput(label="Bio", style=discord.TextStyle.paragraph)
        assert styled._create_discord_component().component.style is discord.TextStyle.paragraph

    def test_checkboxgroup_min_values_above_max_values_raises(self):
        options = [{"label": str(n), "value": str(n)} for n in range(4)]
        with pytest.raises(ValueError, match="min_values=3 is above max_values=2"):
            CheckboxGroup(label="X", options=options, min_values=3, max_values=2)

    def test_checkboxgroup_min_values_above_its_options_raises(self):
        options = [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}]
        with pytest.raises(ValueError, match="min_values=3 is above its 2 options"):
            CheckboxGroup(label="X", options=options, min_values=3)
        assert CheckboxGroup(label="X", options=options, min_values=2).min_values == 2

    def test_fileupload_min_values_above_max_values_raises(self):
        with pytest.raises(ValueError, match="min_values=4 is above max_values=2"):
            FileUpload(label="X", min_values=4, max_values=2)

    def test_statefulselect_option_cap_raises(self):
        from cascadeui.components.base import StatefulSelect

        options = [discord.SelectOption(label=f"o{i}", value=str(i)) for i in range(26)]
        with pytest.raises(ValueError, match="at most 25"):
            StatefulSelect(options=options)

    def test_statefulselect_at_cap_ok(self):
        from cascadeui.components.base import StatefulSelect

        options = [discord.SelectOption(label=f"o{i}", value=str(i)) for i in range(25)]
        sel = StatefulSelect(options=options)
        assert len(sel.options) == 25

    def test_statefulselect_repeated_value_raises(self):
        """Discord refuses a select whose options share a value (50035), and the
        refusal came after the callback that rebuilt the screen had acted."""
        from cascadeui.components.base import StatefulSelect

        options = [
            discord.SelectOption(label="Post 666", value="a47c3a95"),
            discord.SelectOption(label="Post 672", value="a47c3a95"),
        ]
        expected = "'Post 666' and 'Post 672' share the value 'a47c3a95'"
        with pytest.raises(ValueError, match=expected):
            StatefulSelect(options=options, max_values=2)

    def test_dropdown_repeated_value_raises(self):
        from cascadeui import Dropdown

        with pytest.raises(ValueError, match="'A' and 'B' share the value 'x'"):
            Dropdown(options=[{"label": "A", "value": "x"}, {"label": "B", "value": "x"}])

    def test_statefulselect_checks_values_not_labels(self):
        from cascadeui.components.base import StatefulSelect

        options = [
            discord.SelectOption(label="Same", value="a"),
            discord.SelectOption(label="Same", value="b"),
        ]
        assert [o.value for o in StatefulSelect(options=options).options] == ["a", "b"]


class TestRadioGroup:
    """RadioGroup input derives custom_id from label and stores single value."""

    def test_custom_id_from_label(self):
        rg = RadioGroup(
            label="Difficulty",
            options=[{"label": "Easy", "value": "e"}, {"label": "Hard", "value": "h"}],
        )
        assert rg.custom_id == "input_difficulty"

    def test_value_default_none(self):
        rg = RadioGroup(
            label="X",
            options=[{"label": "A", "value": "a"}, {"label": "B", "value": "b"}],
        )
        assert rg.value is None

    def test_single_option_rejected_at_construction(self):
        """Discord requires 2-10 radio options; the bound is enforced at
        construction so the mistake surfaces where the options are built.
        """
        with pytest.raises(ValueError, match="requires 2-10"):
            RadioGroup(label="Lonely", options=[{"label": "A", "value": "a"}])

    def test_eleven_options_rejected_at_construction(self):
        options = [{"label": f"O{i}", "value": str(i)} for i in range(11)]
        with pytest.raises(ValueError, match="requires 2-10"):
            RadioGroup(label="Overfull", options=options)

    def test_dict_options_converted(self):
        rg = RadioGroup(
            label="Size",
            options=[
                {"label": "Small", "value": "sm"},
                {"label": "Large"},
            ],
        )
        assert len(rg.options) == 2
        assert isinstance(rg.options[0], discord.RadioGroupOption)

    def test_builds_its_discord_component(self):
        rg = RadioGroup(
            label="Mode",
            options=[
                discord.RadioGroupOption(label="Easy", value="easy"),
                discord.RadioGroupOption(label="Hard", value="hard"),
            ],
        )
        comp = rg._create_discord_component()
        assert isinstance(comp, discord.ui.Label)
        assert comp.text == "Mode"
        inner = comp.component
        assert isinstance(inner, discord.ui.RadioGroup)
        assert inner.custom_id == "input_mode"

    def test_validators_collected_by_modal(self):
        v = regex(r"^easy$", "must be easy")
        rg = RadioGroup(
            label="Mode",
            options=[
                discord.RadioGroupOption(label="Easy", value="easy"),
                discord.RadioGroupOption(label="Hard", value="hard"),
            ],
            validators=[v],
        )
        modal = Modal(title="T", inputs=[rg])
        assert "input_mode" in modal.validators


# // ========================================( FileUpload )======================================== // #


class TestFileUpload:
    """FileUpload input derives custom_id from label and stores file values."""

    def test_custom_id_from_label(self):
        fu = FileUpload(label="Avatar")
        assert fu.custom_id == "input_avatar"

    def test_values_default_none(self):
        fu = FileUpload(label="X")
        assert fu.values is None

    def test_builds_its_discord_component(self):
        fu = FileUpload(label="Docs", min_values=1, max_values=5)
        comp = fu._create_discord_component()
        assert isinstance(comp, discord.ui.Label)
        assert comp.text == "Docs"
        inner = comp.component
        assert isinstance(inner, discord.ui.FileUpload)
        assert inner.custom_id == "input_docs"
        assert inner.min_values == 1
        assert inner.max_values == 5

    def test_wrapped_pairs_include_file_upload(self):
        fu = FileUpload(label="Upload")
        modal = Modal(title="T", inputs=[fu])
        assert len(modal._wrapped_pairs) == 1
        assert modal._wrapped_pairs[0][0] is fu


class TestTheOldBuildNameIsRefused:
    """Modal builds each input through a private method, so an input class
    defining the old public name, itself or through a mixin, is refused when
    it is defined instead of having its override silently skipped."""

    def test_an_input_defining_the_old_name_is_refused(self):
        with pytest.raises(
            TypeError, match=r"(?s)Shout defines create_discord_component\(\).*Label"
        ):

            class Shout(TextInput):
                def create_discord_component(self):
                    return super()._create_discord_component()

    def test_a_mixin_defining_the_old_name_is_refused(self):
        class Builds:
            def create_discord_component(self):
                return None

        with pytest.raises(TypeError, match=r"Builds defines create_discord_component\(\)"):

            class Picks(Builds, RadioGroup):
                pass

    def test_an_input_without_the_old_name_is_built(self):
        class Quiet(TextInput):
            pass

        comp = Quiet(label="Name")._create_discord_component()
        assert isinstance(comp.component, discord.ui.TextInput)


# // ========================================( ui.Label description )======================================== // #


class TestLabelDescription:
    """The ``description=`` kwarg lands on ``ui.Label.description`` for every wrapper."""

    def test_text_input_description(self):
        ti = TextInput(label="Name", description="Your full name")
        comp = ti._create_discord_component()
        assert isinstance(comp, discord.ui.Label)
        assert comp.description == "Your full name"

    def test_checkbox_description(self):
        cb = Checkbox(label="Agree", description="To the terms")
        comp = cb._create_discord_component()
        assert comp.description == "To the terms"

    def test_checkbox_group_description(self):
        cg = CheckboxGroup(
            label="Toppings",
            description="Pick any combination",
            options=[discord.CheckboxGroupOption(label="A", value="a")],
        )
        comp = cg._create_discord_component()
        assert comp.description == "Pick any combination"

    def test_radio_group_description(self):
        rg = RadioGroup(
            label="Mode",
            description="Choose one",
            options=[
                discord.RadioGroupOption(label="A", value="a"),
                discord.RadioGroupOption(label="B", value="b"),
            ],
        )
        comp = rg._create_discord_component()
        assert comp.description == "Choose one"

    def test_file_upload_description(self):
        fu = FileUpload(label="Docs", description="PDF or DOCX only")
        comp = fu._create_discord_component()
        assert comp.description == "PDF or DOCX only"

    def test_description_default_is_none(self):
        ti = TextInput(label="Name")
        comp = ti._create_discord_component()
        assert comp.description is None


# // ========================================( Modal child structure )======================================== // #


class TestModalChildStructure:
    """Modal carries ``ui.Label`` children for wrapped inputs; raw items pass through."""

    def test_wrapped_input_renders_as_label_child(self):
        ti = TextInput(label="Name")
        modal = Modal(title="T", inputs=[ti])
        # The modal's first child is a Label wrapping the TextInput
        children = list(modal.children)
        assert len(children) == 1
        assert isinstance(children[0], discord.ui.Label)
        assert isinstance(children[0].component, discord.ui.TextInput)

    def test_a_raw_button_is_refused(self):
        """A Button carries a custom_id, so it passed; Discord rejects the
        modal that holds one when it opens."""
        with pytest.raises(TypeError, match="Button is a message component"):
            Modal(title="T", inputs=[discord.ui.Button(label="Go", custom_id="go")])

    @pytest.mark.parametrize(
        "make",
        [
            lambda: discord.ui.Select(custom_id="pick", options=[discord.SelectOption(label="a")]),
            lambda: discord.ui.UserSelect(custom_id="who"),
        ],
        ids=["string", "user"],
    )
    def test_a_select_outside_a_label_is_refused(self, make):
        """On its own it rides an action row, which Discord refuses in a
        modal; there a select belongs inside a Label."""
        with pytest.raises(TypeError, match="only inside a ui.Label"):
            Modal(title="T", inputs=[make()])

    def test_a_select_inside_a_label_is_accepted(self):
        sel = discord.ui.Select(custom_id="pick", options=[discord.SelectOption(label="a")])

        modal = Modal(title="T", inputs=[discord.ui.Label(text="Pick", component=sel)])

        assert modal.inputs["pick"].component is sel

    def test_raw_label_passthrough(self):
        # User constructs ui.Label themselves -- escape hatch path
        raw_label = discord.ui.Label(
            text="Custom",
            component=discord.ui.TextInput(custom_id="raw_field"),
        )
        modal = Modal(title="T", inputs=[raw_label])
        children = list(modal.children)
        assert children[0] is raw_label
        # Modal indexes by inner component's custom_id
        assert "raw_field" in modal.inputs


# // ========================================( Modal mixed inputs )======================================== // #


class TestModalMixedInputs:
    """Modal correctly handles a mix of all five wrapper types."""

    def test_all_wrapper_types_accepted(self):
        inputs = [
            TextInput(label="Name"),
            Checkbox(label="Agree"),
            CheckboxGroup(
                label="Colors",
                options=[discord.CheckboxGroupOption(label="Red", value="r")],
            ),
            RadioGroup(
                label="Size",
                options=[
                    discord.RadioGroupOption(label="S", value="s"),
                    discord.RadioGroupOption(label="L", value="l"),
                ],
            ),
            FileUpload(label="File"),
        ]
        modal = Modal(title="Mixed", inputs=inputs)
        assert len(modal._wrapped_pairs) == 5
        assert set(modal.inputs.keys()) == {
            "input_name",
            "input_agree",
            "input_colors",
            "input_size",
            "input_file",
        }

    def test_validators_collected_across_types(self):
        v1 = min_length(1)
        v2 = regex(r".", "non-empty")
        inputs = [
            TextInput(label="Name", validators=[v1]),
            RadioGroup(
                label="Mode",
                options=[
                    discord.RadioGroupOption(label="A", value="a"),
                    discord.RadioGroupOption(label="B", value="b"),
                ],
                validators=[v2],
            ),
            Checkbox(label="Ok"),  # no validators
        ]
        modal = Modal(title="T", inputs=inputs)
        assert len(modal.validators) == 2
        assert "input_name" in modal.validators
        assert "input_mode" in modal.validators
        assert "input_ok" not in modal.validators

    async def test_write_back_uses_value_for_single_values(self):
        """Checkbox and RadioGroup write back to .value (singular)."""
        cb = Checkbox(label="Agree")
        rg = RadioGroup(
            label="Pick",
            options=[
                discord.RadioGroupOption(label="A", value="a"),
                discord.RadioGroupOption(label="B", value="b"),
            ],
        )
        modal = Modal(title="T", inputs=[cb, rg])

        class _ValShim:
            def __init__(self, custom_id, value):
                self.custom_id = custom_id
                self.value = value

        shim_cb = _ValShim("input_agree", True)
        shim_rg = _ValShim("input_pick", "a")
        modal._wrapped_pairs = [(cb, shim_cb), (rg, shim_rg)]

        class _Response:
            _done = False

            def is_done(self):
                return self._done

            async def defer(self):
                self._done = True

        class _Interaction:
            response = _Response()
            user = type("U", (), {"id": 1})()

        from unittest.mock import patch

        interaction = _Interaction()
        with patch.object(type(modal).__mro__[1], "children", new=[shim_cb, shim_rg], create=True):
            await modal.on_submit(interaction)

        assert cb.value is True
        assert rg.value == "a"

    async def test_write_back_uses_values_for_multi_values(self):
        """CheckboxGroup and FileUpload write back to .values (plural)."""
        cg = CheckboxGroup(
            label="Picks",
            options=[discord.CheckboxGroupOption(label="A", value="a")],
        )
        fu = FileUpload(label="Docs")
        modal = Modal(title="T", inputs=[cg, fu])

        class _ValsShim:
            def __init__(self, custom_id, values):
                self.custom_id = custom_id
                self.values = values

        shim_cg = _ValsShim("input_picks", ["a", "b"])
        shim_fu = _ValsShim("input_docs", ["attachment_obj"])
        modal._wrapped_pairs = [(cg, shim_cg), (fu, shim_fu)]

        class _Response:
            _done = False

            def is_done(self):
                return self._done

            async def defer(self):
                self._done = True

        class _Interaction:
            response = _Response()
            user = type("U", (), {"id": 1})()

        from unittest.mock import patch

        interaction = _Interaction()
        with patch.object(type(modal).__mro__[1], "children", new=[shim_cg, shim_fu], create=True):
            await modal.on_submit(interaction)

        assert cg.values == ["a", "b"]
        assert fu.values == ["attachment_obj"]
        assert modal.values_by_input[cg] == ["a", "b"]
        assert modal.values_by_input[fu] == ["attachment_obj"]


# // ========================================( Modal validation error label )======================================== // #


class TestModalValidationErrorLabel:
    """A failed validator surfaces the field label, not the custom_id slug."""

    async def test_error_message_uses_label_not_slug(self):
        from cascadeui.validation import ValidationResult

        def _always_fail(value, field, all_values):
            return ValidationResult(False, "Enter a single emoji.")

        # Required so the validator fires on the empty submitted value; an
        # optional blank field skips validation.
        field = TextInput(label="Emoji", required=True, validators=[_always_fail])
        assert field.custom_id == "input_emoji"  # the derived slug
        modal = Modal(title="T", inputs=[field])

        sent = {}

        class _Response:
            def is_done(self):
                return False

            async def send_message(self, content, **kwargs):
                sent["content"] = content

        class _Interaction:
            response = _Response()
            user = type("U", (), {"id": 1})()

        await modal.on_submit(_Interaction())

        assert "**Emoji**" in sent["content"]
        assert "input_emoji" not in sent["content"]


class TestStubInteraction:
    """``submit()`` asks for a double; ``cascadeui.testing`` supplies it.

    Left to build one, a consumer both over-builds and under-builds: the
    surface the library reads is checked against the double below, while
    the part that cannot be reached by measurement is which half answers a
    rejection, since that depends on whether an ack backstop had already
    fired.
    """

    @staticmethod
    def _modal():
        async def on_submitted(interaction, values):
            pass

        return Modal(
            title="V",
            inputs=[TextInput(label="Name", validators=[min_length(5)])],
            callback=on_submitted,
        )

    async def test_a_rejection_is_assertable_without_a_connection(self):
        interaction = stub_interaction()

        assert await self._modal().submit(interaction, {"Name": "ab"}) is False
        assert any("Name" in reply for reply in interaction.replies)
        assert interaction.answered is True

    async def test_an_acceptance_acknowledges_and_says_nothing(self):
        interaction = stub_interaction()

        assert await self._modal().submit(interaction, {"Name": "abcdef"}) is True
        assert interaction.replies == []
        assert interaction.deferred is True

    async def test_a_second_answer_is_refused_as_the_real_slot_refuses_it(self):
        """The double must not be more permissive than what it stands for.

        Permitting a double-response offline would let a test pass over a
        seam that raises in production, which is the failure the whole
        offline surface exists to remove.
        """
        interaction = stub_interaction()
        await interaction.response.send_message("first")

        with pytest.raises(discord.InteractionResponded):
            await interaction.response.send_message("second")

    async def test_opening_a_modal_counts_as_answered(self):
        """It spends the response slot, so the seam has answered."""
        interaction = stub_interaction()
        await interaction.response.send_modal(discord.ui.Modal(title="Form"))

        assert interaction.response.is_done() is True
        assert interaction.answered is True

    async def test_a_modal_that_is_not_one_is_refused_as_discord_py_refuses_it(self):
        """discord.py builds the payload with ``to_dict()`` before the request;
        the double recorded anything it was given."""
        interaction = stub_interaction()

        with pytest.raises(AttributeError, match="to_dict"):
            await interaction.response.send_modal("not a modal")

        assert interaction.modals == []
        assert interaction.response.is_done() is False

    async def test_an_answered_interaction_reports_that_before_the_modal(self):
        # discord.py checks the slot before it builds the payload.
        interaction = stub_interaction()
        await interaction.response.send_message("first")

        with pytest.raises(discord.InteractionResponded):
            await interaction.response.send_modal("not a modal")

    @pytest.mark.parametrize(
        "kind, thinking, expected",
        [
            ("modal_submit", False, "deferred_message_update"),
            ("component", False, "deferred_message_update"),
            ("modal_submit", True, "deferred_channel_message"),
            ("application_command", False, "deferred_channel_message"),
        ],
    )
    async def test_a_defer_records_the_type_discord_py_records(self, kind, thinking, expected):
        """A component or modal defer recorded a channel message, which
        discord.py sends only for a command or a defer with thinking=True."""
        interaction = stub_interaction()
        interaction.type = getattr(discord.InteractionType, kind)

        await interaction.response.defer(thinking=thinking)

        assert interaction.response.type is getattr(discord.InteractionResponseType, expected)
        assert interaction.deferred is True

    async def test_a_defer_of_any_other_type_sends_nothing(self):
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.autocomplete

        await interaction.response.defer()

        assert interaction.response.is_done() is False
        assert interaction.response.type is None

    @pytest.mark.parametrize("kind", ["application_command", "autocomplete"])
    async def test_an_edit_outside_a_component_or_modal_sends_nothing(self, kind):
        """discord.py edits only through a component or modal answer; the
        double claimed the slot and recorded the edit for any type."""
        interaction = stub_interaction()
        interaction.type = getattr(discord.InteractionType, kind)

        await interaction.response.edit_message(content="x")

        assert interaction.response.is_done() is False
        assert interaction.edits == []

    async def test_an_edit_of_a_component_answer_is_recorded(self):
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.component

        await interaction.response.edit_message(content="x")

        assert interaction.response.type is discord.InteractionResponseType.message_update
        assert interaction.edits == [{"content": "x"}]

    async def test_the_response_slot_reports_itself_spent(self):
        """A library path that checks before answering sees a real slot."""
        interaction = stub_interaction()
        assert interaction.response.is_done() is False

        await self._modal().submit(interaction, {"Name": "ab"})

        assert interaction.response.is_done() is True

    async def test_a_view_built_with_it_takes_its_user_and_guild(self):
        """``__init__`` read ``interaction.guild``, which the double did not
        carry, so a view could not be built with one."""
        from cascadeui.views.view import StatefulView

        view = StatefulView(interaction=stub_interaction(user_id=7, guild_id=9))
        in_dm = StatefulView(interaction=stub_interaction(user_id=7, guild_id=None))

        assert (view.user_id, view.guild_id) == (7, 9)
        assert (in_dm.user_id, in_dm.guild_id) == (7, None)

    async def test_a_view_refreshed_during_a_submission_renders(self):
        """A callback that refreshed the view its modal came from failed on
        the interaction's ``type``, which the double did not carry."""
        from cascadeui import RenderOutcome
        from cascadeui.views.view import StatefulView

        outcomes = []

        async def on_submitted(interaction, values):
            outcomes.append(await view.refresh(embed=discord.Embed(title="Saved")))

        view = StatefulView(interaction=make_interaction())
        await view.send()
        view._message.edit = AsyncMock(return_value=view._message)
        modal = Modal(title="V", inputs=[TextInput(label="Name")], callback=on_submitted)
        await view.open_modal(make_interaction(), modal)

        assert await modal.submit(stub_interaction(), {"Name": "Kael"}) is True

        assert outcomes == [RenderOutcome.RENDERED]
        assert view._message.edit.await_args.kwargs["embed"].title == "Saved"

    async def test_each_send_keeps_its_keywords(self):
        """Only the content was kept, so a test could not see the files,
        view, or ``ephemeral`` a reply carried, through either half."""
        interaction = stub_interaction()
        chart = discord.File(io.BytesIO(b"png"), filename="chart.png")
        panel = object()

        await interaction.response.send_message("Full Record", files=[chart], ephemeral=True)
        await interaction.followup.send("More", view=panel)

        assert interaction.replies == ["Full Record", "More"]
        assert interaction.sends == [
            {"content": "Full Record", "files": [chart], "ephemeral": True},
            {"content": "More", "view": panel},
        ]

    async def test_a_reply_with_no_text_is_an_empty_reply_and_a_none_send(self):
        """``respond()`` passes ``content=None`` for an embed alone, which
        ``replies`` kept as ``None``, so ``"x" in reply`` over the list raised."""
        interaction = stub_interaction()
        card = discord.Embed(title="Card")

        await interaction.response.send_message(embed=card)
        await interaction.followup.send(None, embed=card)
        await interaction.followup.send(embed=card)

        assert interaction.replies == ["", "", ""]
        assert interaction.sends == [{"content": None, "embed": card}] * 3

    async def test_each_defer_keeps_its_keywords(self):
        interaction = stub_interaction()

        await interaction.response.defer(thinking=True, ephemeral=True)

        assert interaction.defers == [{"thinking": True, "ephemeral": True}]
        assert interaction.deferred is True

    async def test_a_defer_that_sends_nothing_records_nothing(self):
        """discord.py answers nothing for an interaction type that takes no
        defer, so the double leaves the slot open and keeps no record."""
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.ping

        await interaction.response.defer()

        assert interaction.defers == []
        assert interaction.response.is_done() is False

    async def test_an_edit_spends_the_slot_and_is_recorded(self):
        interaction = stub_interaction()
        await interaction.response.edit_message(content="x")

        assert interaction.edits == [{"content": "x"}]
        assert interaction.response.type is discord.InteractionResponseType.message_update
        assert interaction.answered is True
        with pytest.raises(discord.InteractionResponded):
            await interaction.response.defer()

    @pytest.mark.parametrize(
        "call, says",
        [
            (lambda i: i.response.defer(True), "too many positional arguments"),
            (lambda i: i.response.defer(epheremal=True), "keyword argument 'epheremal'"),
            (lambda i: i.response.send_message("x", ephemral=True), "keyword argument 'ephemral'"),
            (lambda i: i.response.edit_message(conten="x"), "keyword argument 'conten'"),
            (lambda i: i.followup.send("x", delete_after=5), "keyword argument 'delete_after'"),
            (lambda i: i.edit_original_response(conten="x"), "keyword argument 'conten'"),
            (lambda i: i.response.send_modal(modal=object()), "positional-only arguments"),
        ],
        ids=[
            "defer-positional",
            "defer-typo",
            "send-typo",
            "edit-typo",
            "followup",
            "original",
            "modal-keyword",
        ],
    )
    async def test_a_call_discord_py_refuses_by_signature_raises(self, call, says):
        """The double took any keyword, so a test passed over a call that
        raises in production before a request is made, and the reply never
        went out (``delete_after`` is a response keyword, not a followup's)."""
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.component
        interaction.message = object()

        with pytest.raises(TypeError, match=says):
            await call(interaction)

        assert (interaction.sends, interaction.edits, interaction.defers) == ([], [], [])
        assert interaction.modals == []
        assert interaction.response.is_done() is False

    @pytest.mark.parametrize(
        "call, error, says",
        [
            (
                lambda i, e, f: i.response.send_message(embed=e, embeds=[e]),
                TypeError,
                "Cannot mix embed and embeds",
            ),
            (
                lambda i, e, f: i.response.send_message(embeds=[e] * 11),
                ValueError,
                "embeds has a maximum of 10",
            ),
            (
                lambda i, e, f: i.response.send_message(file=f, files=[f]),
                TypeError,
                "Cannot mix file and files",
            ),
            (
                lambda i, e, f: i.response.edit_message(embed=e, embeds=[e]),
                TypeError,
                "Cannot mix embed and embeds",
            ),
            (
                lambda i, e, f: i.followup.send(embed=e, embeds=[e]),
                TypeError,
                "Cannot mix embed and embeds",
            ),
        ],
        ids=["send-embeds", "send-eleven", "send-files", "edit-embeds", "followup-embeds"],
    )
    async def test_a_message_discord_py_refuses_raises(self, call, error, says):
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.component
        embed = discord.Embed(title="x")
        file = discord.File(io.BytesIO(b"x"), filename="x.txt")

        with pytest.raises(error, match=says):
            await call(interaction, embed, file)

        assert (interaction.sends, interaction.edits) == ([], [])

    async def test_a_call_discord_py_takes_is_recorded(self):
        interaction = stub_interaction()
        embed = discord.Embed(title="x")

        await interaction.response.send_message("x", ephemeral=True, embed=embed)
        await interaction.followup.send("y", embeds=[embed], wait=True)

        assert interaction.replies == ["x", "y"]

    async def test_a_keyword_given_as_missing_counts_as_left_out(self):
        """discord.py's own callers pass ``MISSING`` for each keyword they were
        not given (``commands.Context.send`` passes every one), and discord.py
        reads it as absent. Counted as given, ``file=MISSING, files=MISSING``
        was refused as a mix."""
        missing = discord.utils.MISSING
        unset = dict(embed=missing, embeds=missing, file=missing, files=missing, view=missing)
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.component
        interaction.message = stub_message()

        await interaction.response.send_message("x", **unset)
        await interaction.followup.send(missing, **unset)
        # An edit takes attachments, not file or files, as discord.py's does.
        await interaction.edit_original_response(
            content="z", embed=missing, embeds=missing, view=missing
        )

        assert interaction.sends == [{"content": "x"}, {"content": None}]
        assert interaction.edits == [{"content": "z"}]
        assert interaction.followup is not None and interaction.replies == ["x", ""]

    def test_it_has_no_command_as_an_interaction_from_a_component_or_modal_has_none(self):
        """A bot's error handler reads ``interaction.command``, which raised
        AttributeError on the double while a real interaction answers None."""
        assert hasattr(discord.Interaction, "command")
        assert stub_interaction().command is None

    def test_it_expires_fifteen_minutes_after_it_was_created(self):
        interaction = stub_interaction()

        assert interaction.expires_at - interaction.created_at == datetime.timedelta(minutes=15)
        assert interaction.is_expired() is False
        interaction.created_at -= datetime.timedelta(minutes=15, seconds=1)
        assert interaction.is_expired() is True

    async def test_a_hybrid_commands_context_answers_through_it(self):
        """A hybrid command's slash invocation gets a ``commands.Context`` whose
        ``interaction`` is set; its ``send()`` asks ``is_expired()`` and passes
        ``MISSING`` for every keyword it was not given. The stub had neither
        answer, so it could not stand in there."""
        from types import SimpleNamespace

        from discord.ext import commands

        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        interaction = stub_interaction(user_id=7)
        interaction.type = discord.InteractionType.application_command
        message = SimpleNamespace(
            id=1, author=interaction.user, guild=None, channel=None, _state=bot._connection
        )
        ctx = commands.Context(message=message, bot=bot, view=None, interaction=interaction)

        first = await ctx.send("hi", ephemeral=True)
        second = await ctx.send("again")
        view = StatefulLayoutView(context=ctx)
        view.add_item(TextDisplay("Score: 0"))
        posted = await view.send()

        assert interaction.replies == ["hi", "again", ""]
        assert first.flags.ephemeral and second is not None and not second.flags.ephemeral
        assert view.user_id == 7 and view.message is posted
        await view.exit()
        await bot.close()

    async def test_with_no_message_the_original_response_is_unknown(self):
        """The double posts nothing, so there is no original response to read
        back or edit. It answers as Discord does for a missing message, since
        the send reads the original response back until it gets one."""
        interaction = stub_interaction()

        for call in (interaction.original_response, interaction.edit_original_response):
            with pytest.raises(discord.NotFound) as raised:
                await call()
            assert raised.value.code == 10008

    async def test_with_a_message_the_original_response_is_that_message(self):
        message = object()
        interaction = stub_interaction()
        interaction.message = message

        assert await interaction.original_response() is message
        assert await interaction.edit_original_response(content="x") is message
        assert interaction.edits == [{"content": "x"}]

    async def test_a_view_sent_through_it_gets_the_message_its_reply_posted(self):
        """The reply is the original response, which the send reads back."""
        interaction = stub_interaction()
        view = StatefulLayoutView(interaction=interaction)
        view.add_item(TextDisplay("Score: 0"))

        message = await view.send()

        assert isinstance(message, StubMessage) and view.message is message
        assert await interaction.original_response() is message
        assert message.flags.components_v2 and not message.flags.ephemeral
        assert [c.content for c in message.components] == ["Score: 0"]
        await view.exit()

    async def test_a_render_after_the_send_edits_the_posted_message(self):
        view = StatefulLayoutView(interaction=stub_interaction())
        view.add_item(TextDisplay("Score: 0"))
        message = await view.send()
        view.clear_items()
        view.add_item(TextDisplay("Score: 1"))

        await view.refresh()

        assert [edit["view"] for edit in message.edits] == [view]
        assert [c.content for c in message.components] == ["Score: 1"]
        await view.exit()

    async def test_a_private_send_posts_a_private_message(self):
        view = StatefulLayoutView(interaction=stub_interaction())
        view.add_item(TextDisplay("Only you"))

        message = await view.send(ephemeral=True)

        assert message.flags.ephemeral
        await view.exit()

    async def test_each_reply_returns_the_message_it_posted(self):
        """The response slot's reply and the followup after it, as respond() sends them."""
        from cascadeui.utils.responses import respond_safe

        interaction = stub_interaction()

        first = await respond_safe(interaction, "One")
        second = await respond_safe(interaction, "Two")

        assert (first.content, second.content) == ("One", "Two")
        assert first.id != second.id
        assert await interaction.original_response() is first

    async def test_the_first_followup_after_a_deferred_reply_is_the_original_response(self):
        # Discord puts it in place of the "thinking" message, which keeps the
        # defer's visibility.
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.application_command
        await interaction.response.defer(ephemeral=True)
        posted = await interaction.followup.send("done", wait=True)
        assert await interaction.original_response() is posted
        assert posted.flags.ephemeral is True
        later = await interaction.followup.send("more", wait=True, ephemeral=False)
        assert later is not posted and await interaction.original_response() is posted

    async def test_a_reply_after_the_thinking_message_is_deleted_posts_as_it_asked(self):
        """The stub had no thinking message, so a private reply after the
        library's public defer was posted publicly, where Discord posts it
        privately once the library has deleted that message."""
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.application_command
        await interaction.response.defer()
        thinking = await interaction.original_response()
        assert thinking.flags.loading is True and thinking.flags.ephemeral is False

        await interaction.delete_original_response()
        posted = await interaction.followup.send("Only you", wait=True, ephemeral=True)

        assert posted.flags.ephemeral is True
        with pytest.raises(discord.NotFound):
            await interaction.original_response()

    async def test_the_library_answers_a_private_refusal_privately_after_its_own_defer(self):
        from cascadeui.utils.responses import _note_loading_shown, respond_safe

        interaction = stub_interaction()
        interaction.type = discord.InteractionType.application_command
        await interaction.response.defer()
        _note_loading_shown(interaction)

        posted = await respond_safe(interaction, "Refused", ephemeral=True)

        assert posted.flags.ephemeral is True and interaction.deleted is True

    async def test_a_followup_returns_its_message_only_when_asked_to_wait(self):
        interaction = stub_interaction()

        assert await interaction.followup.send("Quiet") is None
        assert (await interaction.followup.send("Kept", wait=True)).content == "Kept"

    async def test_a_click_answered_with_an_update_edits_the_clicked_message(self):
        message = stub_message()
        click = stub_interaction()
        click.type = discord.InteractionType.component
        click.message = message

        await click.response.edit_message(content="Picked")
        await click.edit_original_response(content="Picked again")

        assert message.edits == click.edits == [{"content": "Picked"}, {"content": "Picked again"}]
        assert message.content == "Picked again"

    def test_the_double_carries_every_attribute_the_library_reads(self):
        """A library change that reads something new off an interaction fails
        here rather than in a consumer's offline test.

        An interaction is any expression whose last name is lowercase and ends
        in ``interaction``, and a read through ``getattr`` / ``hasattr`` with a
        literal name counts. A read off an attribute the double leaves as
        ``None`` (``message``, ``guild``) is guarded by the code that makes it.
        """
        import ast
        from pathlib import Path

        import cascadeui

        def is_interaction(node):
            name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
            return isinstance(name, str) and name == name.lower() and name.endswith("interaction")

        root = Path(cascadeui.__file__).parent
        stub = stub_interaction()
        missing = set()
        for path in root.rglob("*.py"):
            if path == root / "testing.py":
                continue
            where = path.relative_to(root.parent).as_posix()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call):
                    args = node.args
                    if (
                        isinstance(node.func, ast.Name)
                        and node.func.id in ("getattr", "hasattr")
                        and len(args) >= 2
                        and is_interaction(args[0])
                        and isinstance(args[1], ast.Constant)
                        and not hasattr(stub, args[1].value)
                    ):
                        missing.add(f"{args[1].value} at {where}:{node.lineno}")
                if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
                    continue
                if is_interaction(node.value) and not hasattr(stub, node.attr):
                    missing.add(f"{node.attr} at {where}:{node.lineno}")
                if isinstance(node.value, ast.Attribute) and is_interaction(node.value.value):
                    inner = getattr(stub, node.value.attr, None)
                    if inner is not None and not hasattr(inner, node.attr):
                        missing.add(f"{node.value.attr}.{node.attr} at {where}:{node.lineno}")

        assert not missing, sorted(missing)


class TestStubMessage:
    async def test_an_edit_with_a_layout_view_marks_it_components_v2(self):
        # discord.py sends a V2 view's flag with the edit, and Discord keeps it.
        view = StatefulLayoutView(interaction=make_interaction())
        view.add_item(TextDisplay("hi"))
        message = stub_message()
        assert message.flags.components_v2 is False
        await message.edit(view=view)
        assert message.flags.components_v2 is True

    def test_it_is_a_message_in_the_channel_and_guild_given(self):
        message = stub_message(5, 7)

        assert isinstance(message, discord.Message)
        assert (message.channel.id, message.guild.id) == (5, 7)
        assert message.id != stub_message().id
        assert stub_message(guild_id=None).guild is None

    async def test_an_edit_keeps_what_it_leaves_out(self):
        embed = discord.Embed(title="Board")
        message = stub_message()

        await message.edit(content="Top", embed=embed)
        await message.edit(content="Top two")
        assert (message.content, message.embeds) == ("Top two", [embed])

        await message.edit(embed=None)
        assert message.embeds == [] and len(message.edits) == 3

    async def test_a_deleted_message_is_unknown_to_every_later_call(self):
        message = stub_message()

        await message.delete()

        assert message.deleted
        for call in (message.edit, message.delete, message.fetch):
            with pytest.raises(discord.NotFound) as raised:
                await call()
            assert raised.value.code == 10008
        assert message.edits == []

    async def test_an_edit_of_a_deleted_message_is_kept_as_refused_by_every_route(self):
        message = stub_message()
        click = stub_interaction(type=discord.InteractionType.component, message=message)
        await message.delete()

        with pytest.raises(discord.NotFound, match="Unknown Message"):
            await message.edit(content="a")
        with pytest.raises(discord.NotFound, match="Unknown Message"):
            await click.response.edit_message(content="b")
        with pytest.raises(discord.NotFound, match="Unknown Message"):
            await click.edit_original_response(content="c")

        assert message.refused_edits == [{"content": "a"}, {"content": "b"}, {"content": "c"}]
        assert message.edits == []
        # The refused answer left the response slot open, as a failed request does.
        assert not click.response.is_done()

    async def test_a_render_of_a_view_whose_message_was_deleted_is_seen_refused(self):
        view = StatefulLayoutView(interaction=stub_interaction())
        view.add_item(TextDisplay("Hi"))
        message = view.message = stub_message()
        await message.delete()

        await view.refresh()

        # The render tried the message, and the view let it go on the 404.
        assert len(message.refused_edits) == 1 and message.refused_edits[0]["view"] is view
        assert view.message is None

    async def test_a_message_never_deleted_refuses_nothing(self):
        message = stub_message()

        await message.edit(content="a")

        assert message.refused_edits == [] and message.edits == [{"content": "a"}]

    async def test_an_edit_discord_py_refuses_raises_here_too(self):
        message = stub_message()

        with pytest.raises(TypeError, match="conten"):
            await message.edit(conten="x")
        with pytest.raises(TypeError, match="Cannot mix embed and embeds"):
            await message.edit(embed=discord.Embed(), embeds=[])
        assert message.edits == []

    async def test_a_view_given_one_records_its_renders(self):
        class Scoreboard(StatefulLayoutView):
            async def on_load(self):
                self.clear_items()
                self.add_item(TextDisplay("Score: 3"))

        view = Scoreboard(user_id=1, guild_id=2)
        view.message = stub_message()

        await view.reload()

        assert [c.content for c in view.message.components] == ["Score: 3"]
        assert len(view.message.edits) == 1

    def test_it_carries_every_message_attribute_the_library_reads(self):
        """A library change that reads a new message attribute fails here
        rather than in a consumer's offline test.

        A read is one off an expression whose last name is lowercase and ends
        in ``message``, of an attribute ``discord.Message`` defines: the
        library's ``*_message`` templates and dicts keyed by message are named
        alike, and their ``format()`` or ``get()`` reads no message. A
        ``getattr`` with a default is guarded by that default.
        """
        import ast
        from pathlib import Path

        import cascadeui

        def is_message(node):
            name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
            return isinstance(name, str) and name == name.lower() and name.endswith("message")

        def lacks(name):
            return hasattr(discord.Message, name) and not hasattr(stub, name)

        root = Path(cascadeui.__file__).parent
        stub = stub_message()
        missing = set()
        for path in root.rglob("*.py"):
            if path == root / "testing.py":
                continue
            where = path.relative_to(root.parent).as_posix()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call):
                    args = node.args
                    if (
                        isinstance(node.func, ast.Name)
                        and node.func.id in ("getattr", "hasattr")
                        and len(args) == 2
                        and is_message(args[0])
                        and isinstance(args[1], ast.Constant)
                        and lacks(args[1].value)
                    ):
                        missing.add(f"{args[1].value} at {where}:{node.lineno}")
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, ast.Load)
                    and is_message(node.value)
                    and lacks(node.attr)
                ):
                    missing.add(f"{node.attr} at {where}:{node.lineno}")

        assert not missing, sorted(missing)


class TestStubClient:
    def test_building_one_logs_no_warning(self, caplog):
        """A suite counting WARNING records counts nothing per test client built.

        discord.py's connection state warns for each client built without the
        guilds intent. (Its once-per-process PyNaCl notice depends on what is
        installed, not on the client, so only the state's logger is read.)
        """
        from cascadeui.testing import stub_client

        with caplog.at_level(logging.WARNING, logger="discord.state"):
            stub_client()
            stub_client()

        assert [r.getMessage() for r in caplog.records if r.name == "discord.state"] == []


class TestStubInteractionKeywords:
    """``type``, ``message``, and ``guild`` stand the double in for other interactions."""

    def test_a_client_that_is_not_one_is_refused(self):
        with pytest.raises(TypeError, match="must be a discord.Client or None, got str"):
            stub_interaction(client="bot")

    def test_an_administrator_holds_every_permission(self):
        admin = stub_interaction(permissions=discord.Permissions(administrator=True))
        banner = stub_interaction(permissions=discord.Permissions(ban_members=True))

        assert admin.permissions == discord.Permissions.all()
        assert banner.permissions == discord.Permissions(ban_members=True)

    def test_left_out_they_keep_the_modal_from_a_slash_command(self):
        interaction = stub_interaction()

        assert interaction.type is discord.InteractionType.modal_submit
        assert (interaction.message, interaction.guild, interaction.channel_id) == (
            None,
            None,
            None,
        )

    async def test_a_clicks_custom_id_reads_as_discord_py_reads_it(self):
        """A callback shared by several buttons branches on interaction.custom_id;
        the double had none, so the callback raised under click() alone."""
        from cascadeui.testing import click

        seen = []

        class Shared(_Board):
            async def go(self, interaction):
                seen.append((interaction.custom_id, interaction.command_id))

        board = Shared(interaction=stub_interaction())
        board.build_ui()
        await board.send()
        await click(board, "go")

        assert seen == [("go", None)]

    def test_custom_id_and_command_id_follow_the_type(self):
        modal = stub_interaction()
        modal.data["custom_id"] = "form"
        command = stub_interaction(type=discord.InteractionType.application_command)
        command.data["id"] = "77"

        assert (modal.custom_id, modal.command_id) == ("form", None)
        assert (command.custom_id, command.command_id) == (None, 77)

    async def test_a_slash_command_defers_with_a_thinking_message(self):
        interaction = stub_interaction(type=discord.InteractionType.application_command)

        await interaction.response.defer()

        assert (await interaction.original_response()).flags.loading is True

    async def test_a_click_on_a_message_answers_by_editing_it(self):
        message = stub_message(channel_id=40)
        interaction = stub_interaction(type=discord.InteractionType.component, message=message)

        await interaction.response.edit_message(content="Saved")

        assert interaction.channel_id == 40
        assert message.edits == [{"content": "Saved"}] and message.content == "Saved"

    def test_a_guild_given_is_the_interactions_guild(self):
        guild = discord.Object(id=7)

        interaction = stub_interaction(guild_id=7, guild=guild)

        assert interaction.guild is guild and interaction.guild_id == 7

    def test_a_guild_whose_id_differs_from_guild_id_is_refused(self):
        with pytest.raises(ValueError, match="Pass guild_id=7 too"):
            stub_interaction(guild=discord.Object(id=7))

    def test_a_type_that_is_not_an_interaction_type_is_refused(self):
        with pytest.raises(TypeError, match="discord.InteractionType.component"):
            stub_interaction(type="component")


class _Board(StatefulLayoutView):
    """A sent panel with a button and a keyed dropdown, recording what ran."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ran = []
        self.release = None
        self.bump = False

    async def go(self, interaction):
        self.ran.append(("go", interaction.user.id))
        if self.bump:
            await self.dispatch("BOARD_BUMPED")
        if self.release is not None:
            await self.release.wait()

    async def chosen(self, interaction, value):
        self.ran.append(("pick", value))

    def build_ui(self):
        from cascadeui import Choice, choice_row

        self.clear_items()
        self.add_item(ActionRow(StatefulButton(label="Go", custom_id="go", callback=self.go)))
        options = [Choice(f"Size {n}", n, key=f"r{n}") for n in range(6)]
        self.add_item(choice_row(options, on_select=self.chosen, custom_id="size"))


async def _sent_board(**kwargs) -> _Board:
    view = _Board(interaction=stub_interaction(), **kwargs)
    view.build_ui()
    await view.send()
    return view


class TestClickAndPick:
    """``click()`` and ``pick()`` deliver a click as discord.py does, through the library's rules."""

    async def test_a_click_runs_the_callback_as_the_owner_and_is_answered(self):
        from cascadeui.testing import click

        view = _Board(interaction=stub_interaction(user_id=7))
        view.build_ui()
        await view.send()

        interaction = await click(view, "go")

        assert view.ran == [("go", 7)]
        assert interaction.answered
        # The shape of a click on the panel, as Discord sends one.
        assert interaction.type is discord.InteractionType.component
        assert interaction.message is view.message

    async def test_a_click_returns_after_the_other_views_heard_it(self):
        from cascadeui.testing import click

        view = await _sent_board()
        view.bump = True
        heard = []

        async def listener(state, action):
            await asyncio.sleep(0.05)
            heard.append(action["type"])

        store = get_store()
        store.subscribe("click_probe", listener, action_filter={"BOARD_BUMPED"})
        try:
            await click(view, "go")
            assert heard == ["BOARD_BUMPED"]
        finally:
            store.unsubscribe("click_probe")

    async def test_a_pick_reaches_the_callback_as_the_value_the_option_was_built_with(self):
        """The key Discord sends is mapped back, which a direct callback call skips."""
        from cascadeui.testing import pick

        view = await _sent_board()

        await pick(view, "size", ["r2"])

        assert view.ran == [("pick", 2)]

    async def test_a_pick_naming_a_removed_option_runs_nothing_and_is_answered(self):
        from cascadeui.testing import pick

        view = await _sent_board()

        interaction = await pick(view, "size", ["r9"])

        assert view.ran == []
        assert interaction.answered

    async def test_a_click_by_someone_else_is_refused(self):
        from cascadeui.testing import click

        view = await _sent_board()

        interaction = await click(view, "go", user_id=99)

        assert view.ran == []
        assert interaction.answered

    async def test_a_click_on_a_disabled_button_is_dropped(self):
        from cascadeui.testing import click

        view = await _sent_board()
        next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "go").disabled = (
            True
        )

        interaction = await click(view, "go")

        assert view.ran == []
        assert interaction.answered

    async def test_a_second_click_while_the_first_runs_is_dropped(self):
        from cascadeui.testing import click

        view = await _sent_board()
        view.release = asyncio.Event()

        first = asyncio.create_task(click(view, "go"))
        await until(lambda: view.ran)
        # The drop answers with the panel once the first click's turn ends.
        second = asyncio.create_task(click(view, "go"))
        await until(lambda: view._clicks_received == 2)
        view.release.set()
        await first

        assert view.ran == [("go", 1)]
        assert (await second).answered

    async def test_a_stopped_view_takes_no_click(self):
        from cascadeui.testing import click

        view = await _sent_board()
        view.stop()

        interaction = await click(view, "go")

        assert view.ran == []
        assert not interaction.answered

    async def test_the_helper_answers_as_discord_pys_view_store_does(self):
        """The same pick through the real view store runs the same callback with the same answer."""
        from cascadeui.testing import pick, stub_client

        through_helper = await _sent_board()
        helped = await pick(through_helper, "size", ["r3"])

        view = await _sent_board()
        store = stub_client()._connection._view_store
        store.add_view(view, view._message.id)
        interaction = stub_interaction()
        interaction.type = discord.InteractionType.component
        interaction.message = view._message
        # Discord sends the id on the message, which outside a persistent view is generated.
        shown = next(i for i in view.walk_children() if isinstance(i, discord.ui.Select)).custom_id
        interaction.data = {"custom_id": shown, "component_type": 3, "values": ["r3"]}
        store.dispatch_view(3, shown, interaction)
        await until(lambda: interaction.answered)

        assert view.ran == through_helper.ran == [("pick", 3)]
        assert interaction.response.type is helped.response.type

    async def test_a_builder_control_is_found_by_the_id_it_was_built_with(self):
        """Outside a persistent view a builder's composed id is replaced on the message."""
        from cascadeui import button_row
        from cascadeui.testing import click

        view = await _sent_board()
        ran = []

        async def save(interaction):
            ran.append("save")

        view.add_item(button_row({"Save": save}, custom_id="tools"))
        await view.refresh()
        saved = next(i for i in view.walk_children() if getattr(i, "label", None) == "Save")
        assert saved.custom_id != "tools_0"

        await click(view, "tools_0")

        assert ran == ["save"]

    async def test_two_controls_built_with_one_id_are_refused_by_name(self):
        from cascadeui import choice_row
        from cascadeui.testing import pick

        async def noop(interaction, value):
            pass

        view = await _sent_board()
        options = {f"n{n}": n for n in range(6)}
        view.add_item(choice_row(options, on_select=noop))
        view.add_item(choice_row(options, on_select=noop, selected=1))
        await view.refresh()

        with pytest.raises(ValueError, match="2 controls built with custom_id 'choice'"):
            await pick(view, "choice", ["0"])

    async def test_the_refusals_name_the_mistake(self):
        from cascadeui.testing import click, pick

        view = await _sent_board()
        with pytest.raises(ValueError, match=r"no control 'nope'.*by custom_id or label.*'go'"):
            await click(view, "nope")
        with pytest.raises(TypeError, match="Use pick"):
            await click(view, "size")
        with pytest.raises(TypeError, match="Use click"):
            await pick(view, "go", ["x"])
        with pytest.raises(TypeError, match=r"pass one value as \['r1'\]"):
            await pick(view, "size", "r1")
        with pytest.raises(TypeError, match="as text"):
            await pick(view, "size", [1])
        with pytest.raises(ValueError, match="twice"):
            await pick(view, "size", ["r1", "r1"])
        with pytest.raises(TypeError, match="takes a CascadeUI view"):
            await click(object(), "go")
        unsent = _Board(interaction=stub_interaction())
        unsent.build_ui()
        with pytest.raises(RuntimeError, match="Send the view first"):
            await click(unsent, "go")
        assert view.ran == []


@pytest.fixture
def clean_dynamic():
    """Restore the dynamic button registry and click hold a test's own button class joins."""
    from cascadeui.components.base import _dynamic_button_classes, _dynamic_clicks_in_flight

    classes = dict(_dynamic_button_classes)
    held = dict(_dynamic_clicks_in_flight)
    yield
    _dynamic_button_classes.clear()
    _dynamic_button_classes.update(classes)
    _dynamic_clicks_in_flight.clear()
    _dynamic_clicks_in_flight.update(held)


def _owner_bot(owner_id):
    """A bot that knows its owner, so ``is_owner()`` answers with no network call."""
    from discord.ext import commands

    return commands.Bot(command_prefix="!", intents=discord.Intents.none(), owner_id=owner_id)


class _OwnerScreen(StatefulLayoutView):
    """A screen whose check asks the bot the click carries, as an owner-only screen does."""

    owner_only = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pressed = []
        self.add_item(ActionRow(StatefulButton(label="Go", custom_id="go", callback=self.go)))

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        return await interaction.client.is_owner(interaction.user)

    async def go(self, interaction):
        self.pressed.append(interaction.user.id)


class TestWhatAClickCarriesAndFinds:
    """``click()`` and ``pick()`` carry the view's client, and find a control by itself or its label."""

    async def test_a_click_carries_the_views_own_bot(self):
        from cascadeui.testing import click

        view = _OwnerScreen(interaction=stub_interaction(user_id=5))
        view.bot = _owner_bot(5)
        await view.send()

        owner = await click(view, "go", user_id=5)
        other = await click(view, "go", user_id=6)

        assert owner.client is view.bot
        assert view.pressed == [5] and other.client is view.bot

    async def test_a_client_passed_wins_and_the_stub_takes_one(self):
        from cascadeui.testing import click

        bot = _owner_bot(5)
        view = _OwnerScreen(interaction=stub_interaction(user_id=5, client=_owner_bot(9)))
        await view.send()

        await click(view, "go", user_id=5)
        await click(view, "go", user_id=5, client=bot)

        # The view's interaction carried a bot owned by 9; the one passed is owned by 5.
        assert view.pressed == [5]
        assert stub_interaction(client=bot).client is bot

    async def test_the_control_itself_and_its_label_find_it(self):
        from cascadeui.testing import click

        view = await _sent_board()
        button = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == "go")

        await click(view, button)
        await click(view, "Go")

        assert view.ran == [("go", 1), ("go", 1)]

    async def test_a_control_not_on_the_view_or_a_shared_label_is_refused(self):
        from cascadeui.testing import click

        view = await _sent_board()
        stray = StatefulButton(label="Stray", custom_id="stray")
        with pytest.raises(ValueError, match="not on _Board's tree"):
            await click(view, stray)
        view.add_item(ActionRow(StatefulButton(label="Go", custom_id="go2", callback=view.go)))
        with pytest.raises(ValueError, match="2 buttons labelled 'Go'"):
            await click(view, "Go")
        assert view.ran == []

    async def test_a_dynamic_button_is_routed_by_its_template_to_a_copy(self, clean_dynamic):
        from cascadeui import DynamicPersistentButton
        from cascadeui.testing import click

        seen = []

        class _Close(DynamicPersistentButton, template=r"tclose:(?P<n>[0-9]+)"):
            required_permissions = discord.Permissions(manage_channels=True)

            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Close", custom_id=f"tclose:{n}"))
                self.n = n

            async def on_click(self, interaction):
                seen.append((self.n, self.view is view, interaction.client))
                await self.respond(interaction, "Closed.", ephemeral=True)

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5))
        view.bot = _owner_bot(5)
        view.add_item(ActionRow(_Close(n=7)))
        await view.send()

        refused = await click(view, "Close")
        allowed = await click(
            view, "tclose:7", permissions=discord.Permissions(manage_channels=True)
        )

        assert refused.replies == ["You need the **Manage Channels** permission to use this."]
        assert allowed.replies == ["Closed."]
        assert seen == [("7", False, view.bot)]

    async def test_a_dynamic_button_its_message_does_not_show_is_refused_by_name(
        self, clean_dynamic
    ):
        """discord.py routes the click from the message's components, so an empty message
        made the click do nothing and say nothing."""
        from cascadeui import DynamicPersistentButton
        from cascadeui.testing import click, stub_message

        ran = []

        class _Status(DynamicPersistentButton, template=r"tstatus:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Status", custom_id=f"tstatus:{n}"))

            async def on_click(self, interaction):
                ran.append("ran")
                await self.respond(interaction, "Fine.", ephemeral=True)

        view = StatefulLayoutView()
        view.add_item(discord.ui.Container(ActionRow(_Status(n=1))))
        view.message = stub_message()

        with pytest.raises(RuntimeError, match=r"not on its message.*await view\.refresh\(\)"):
            await click(view, "Status")
        assert ran == []

        await view.refresh()
        interaction = await click(view, "Status")

        assert ran == ["ran"] and interaction.replies == ["Fine."]

    async def test_a_user_select_hands_the_callback_members_in_a_server(self):
        from cascadeui import ChannelSelect, MentionableSelect, RoleSelect, UserSelect
        from cascadeui.testing import pick

        got = {}

        def keep(name):
            async def callback(interaction, values):
                got[name] = [(type(v).__name__, v.id) for v in values]

            return callback

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5, guild_id=2))
        for name, cls in (
            ("users", UserSelect),
            ("roles", RoleSelect),
            ("channels", ChannelSelect),
        ):
            view.add_item(ActionRow(cls(callback=keep(name), custom_id=name, max_values=2)))
        view.add_item(
            ActionRow(MentionableSelect(callback=keep("both"), custom_id="both", max_values=2))
        )
        await view.send()

        await pick(view, "users", [11, discord.Object(12)])
        await pick(view, "roles", [21])
        await pick(view, "channels", [31])
        await pick(
            view,
            "both",
            [discord.Object(11, type=discord.User), discord.Object(21, type=discord.Role)],
        )

        assert got["users"] == [("Member", 11), ("Member", 12)]
        assert got["roles"] == [("Role", 21)]
        assert got["channels"] == [("AppCommandChannel", 31)]
        assert sorted(got["both"]) == [("Member", 11), ("Role", 21)]

    async def test_a_user_select_outside_a_server_hands_users(self):
        from cascadeui import UserSelect
        from cascadeui.testing import pick

        got = []

        async def callback(interaction, values):
            got.extend(type(v).__name__ for v in values)

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5, guild_id=None))
        view.add_item(ActionRow(UserSelect(callback=callback, custom_id="who")))
        await view.send()

        await pick(view, "who", [11])

        assert got == ["User"]

    async def test_a_typed_pick_names_its_mistakes(self):
        from cascadeui import MentionableSelect, UserSelect
        from cascadeui.testing import pick

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5))
        view.add_item(ActionRow(UserSelect(custom_id="who")))
        view.add_item(ActionRow(MentionableSelect(custom_id="any")))
        await view.send()

        with pytest.raises(TypeError, match="picked objects or their ids"):
            await pick(view, "who", ["11"])
        with pytest.raises(TypeError, match=r"discord.Object\(id, type=discord.Role\)"):
            await pick(view, "any", [11])
        with pytest.raises(ValueError, match="twice"):
            await pick(view, "who", [11, discord.Object(11)])

    async def test_a_click_discord_never_sends_is_refused(self):
        from cascadeui.testing import click

        view = await _sent_board()
        view.add_item(ActionRow(discord.ui.Button(label="Docs", url="https://example.com")))
        view.add_item(ActionRow(StatefulButton(label="go", custom_id="other", callback=view.go)))

        with pytest.raises(TypeError, match="link button"):
            await click(view, "Docs")
        # "go" is one control's custom_id and another button's label.
        with pytest.raises(ValueError, match="custom_id and another button's label"):
            await click(view, "go")
        view.message.deleted = True
        with pytest.raises(RuntimeError, match="message was deleted"):
            await click(view, "Docs")
        assert view.ran == []

    async def test_a_control_added_after_the_send_is_refused_until_it_is_shown(self):
        """No person can click a control the message never showed, so a test that clicked one
        passed on something that cannot happen."""
        from cascadeui import Dropdown
        from cascadeui.testing import click, pick

        picked = []

        async def keep(interaction, values):
            picked.append(values)

        view = await _sent_board()
        view.add_item(ActionRow(StatefulButton(label="Late", custom_id="late", callback=view.go)))
        view.add_item(
            ActionRow(
                Dropdown(
                    options=[{"label": "A", "value": "a"}], custom_id="late_size", callback=keep
                )
            )
        )

        with pytest.raises(RuntimeError, match=r"'late' on _Board, but not on its message"):
            await click(view, "Late")
        with pytest.raises(RuntimeError, match=r"'late_size' on _Board, but not on its message"):
            await pick(view, "late_size", ["a"])
        assert view.ran == [] and picked == []

        await view.refresh()
        await click(view, "Late")
        await pick(view, "late_size", ["a"])

        assert view.ran == [("go", 1)] and picked == [["a"]]

    async def test_the_setups_the_docs_name_still_click(self):
        """A stub_message() given by hand, a view whose own client is a test's stand-in, and a
        stopped V1 view whose message lost its controls were refused by checks meant for
        clicks Discord never sends."""
        from cascadeui.testing import click, stub_message
        from cascadeui.views.view import StatefulView

        by_hand = _Board(interaction=stub_interaction())
        by_hand.build_ui()
        by_hand.message = stub_message()
        await click(by_hand, "go")

        stand_in = await _sent_board()
        stand_in._bot = MagicMock()
        carried = await click(stand_in, "go")

        closed = StatefulView(interaction=stub_interaction())
        closed.add_item(StatefulButton(label="Go", custom_id="v1go", callback=AsyncMock()))
        await closed.send()
        await closed.exit()
        after_close = await click(closed, "v1go")

        assert by_hand.ran == [("go", 1)] and stand_in.ran == [("go", 1)]
        assert carried.client is stand_in._bot
        assert not after_close.answered

    async def test_a_builders_id_that_is_another_buttons_label_is_refused(self):
        from cascadeui import button_row
        from cascadeui.testing import click

        view = await _sent_board()
        view.add_item(button_row({"Tools": view.go}, custom_id="tools"))
        view.add_item(ActionRow(StatefulButton(label="tools_0", callback=view.go)))
        await view.refresh()

        with pytest.raises(ValueError, match="custom_id and another button's label"):
            await click(view, "tools_0")

    async def test_a_channel_class_stands_for_every_type_it_covers(self):
        from cascadeui import ChannelSelect, RoleSelect
        from cascadeui.testing import pick, stub_message

        got = []

        async def keep(interaction, values):
            got.append([(type(v).__name__, v.id, v.type.name) for v in values])

        news = discord.ChannelType.news
        view = StatefulLayoutView(interaction=stub_interaction(user_id=5, guild_id=2))
        view.add_item(ActionRow(ChannelSelect(callback=keep, custom_id="n", channel_types=[news])))
        view.add_item(
            ActionRow(
                ChannelSelect(
                    callback=keep,
                    custom_id="t",
                    channel_types=[discord.ChannelType.private_thread],
                )
            )
        )
        await view.send()

        await pick(view, "n", [discord.Object(5, type=discord.TextChannel)])
        await pick(view, "t", [discord.Object(6, type=discord.Thread)])

        assert got == [
            [("AppCommandChannel", 5, "news")],
            [("AppCommandThread", 6, "private_thread")],
        ]

        # A view built with no server is still clicked in its message's server.
        roles = []

        async def keep_role(interaction, values):
            roles.extend(type(v).__name__ for v in values)

        unplaced = StatefulLayoutView()
        unplaced.add_item(ActionRow(RoleSelect(callback=keep_role, custom_id="r")))
        unplaced.message = stub_message()
        await pick(unplaced, "r", [7])

        assert roles == ["Role"]

    async def test_a_mock_message_is_not_read_for_what_it_shows(self):
        from cascadeui.testing import click

        view = _Board(interaction=stub_interaction())
        view.build_ui()
        view.message = MagicMock(spec=discord.Message, id=11, components=MagicMock())

        await click(view, "go")

        assert view.ran == [("go", 1)]

    async def test_a_dynamic_button_on_a_mock_message_names_what_it_needs(self, clean_dynamic):
        """It was told to refresh(), which a mock message can never answer."""
        from cascadeui import DynamicPersistentButton
        from cascadeui.testing import click

        class _Zap(DynamicPersistentButton, template=r"tzap:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Zap", custom_id=f"tzap:{n}"))

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5))
        view.add_item(ActionRow(_Zap(n=1)))
        view.message = MagicMock(spec=discord.Message, id=12, components=MagicMock())

        with pytest.raises(RuntimeError, match="records no components"):
            await click(view, "Zap")

    async def test_a_dynamic_button_its_message_shows_disabled_is_refused(self, clean_dynamic):
        from cascadeui import DynamicPersistentButton
        from cascadeui.testing import click

        ran = []

        class _Ping(DynamicPersistentButton, template=r"tping:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Ping", custom_id=f"tping:{n}"))

            async def on_click(self, interaction):
                ran.append("ran")

        ping = _Ping(n=1)
        view = StatefulLayoutView(interaction=stub_interaction(user_id=5))
        view.add_item(ActionRow(ping))
        await view.send()
        ping.item.disabled = True
        await view.refresh()

        with pytest.raises(RuntimeError, match="disabled on StatefulLayoutView's message"):
            await click(view, "Ping")
        with pytest.raises(ValueError, match="Its controls: 'tping:1'"):
            await click(view, "nothing")
        assert ran == []

    async def test_a_typed_pick_discord_never_sends_is_refused(self):
        from cascadeui import ChannelSelect, RoleSelect, UserSelect
        from cascadeui.testing import pick

        got = []

        async def keep(interaction, values):
            got.append([(type(v).__name__, v.id, v.type.name) for v in values])

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5, guild_id=2))
        view.add_item(ActionRow(UserSelect(custom_id="who")))
        view.add_item(
            ActionRow(
                ChannelSelect(
                    callback=keep, custom_id="room", channel_types=[discord.ChannelType.voice]
                )
            )
        )
        await view.send()
        direct = StatefulLayoutView(interaction=stub_interaction(user_id=5, guild_id=None))
        direct.add_item(ActionRow(RoleSelect(custom_id="role")))
        await direct.send()

        with pytest.raises(TypeError, match="picked objects or their ids"):
            await pick(view, "who", [{"id": 11}])
        with pytest.raises(TypeError, match="offers only users"):
            await pick(view, "who", [discord.Object(21, type=discord.Role)])
        with pytest.raises(ValueError, match="offering only voice channels"):
            await pick(view, "room", [discord.Object(31, type=discord.TextChannel)])
        with pytest.raises(ValueError, match="outside a server"):
            await pick(direct, "role", [21])
        # An id names no type, so it takes one the select offers.
        await pick(view, "room", [31])
        assert got == [[("AppCommandChannel", 31, "voice")]]

    async def test_picks_this_discord_py_cannot_read_fail_at_the_pick(self, monkeypatch):
        """discord.py reads the picks inside an ``except KeyError`` that hands the callback
        raw ids, so a payload missing a key a later release reads went unnoticed."""
        import discord.role

        from cascadeui import RoleSelect
        from cascadeui.testing import pick

        got = []

        async def keep(interaction, values):
            got.append(values)

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5, guild_id=2))
        view.add_item(ActionRow(RoleSelect(callback=keep, custom_id="role")))
        await view.send()
        update = discord.role.Role._update

        def reads_more(self, data):
            data["a_later_key"]
            return update(self, data)

        monkeypatch.setattr(discord.role.Role, "_update", reads_more)

        with pytest.raises(RuntimeError, match="'a_later_key'"):
            await pick(view, "role", [21])
        assert got == []

    async def test_a_client_or_permissions_click_cannot_carry_is_refused(self):
        from cascadeui.testing import click

        view = await _sent_board()

        with pytest.raises(TypeError, match="client= must be a discord.Client"):
            await click(view, "go", client="bot")
        with pytest.raises(TypeError, match="permissions= must be a discord.Permissions"):
            await click(view, "go", permissions=32)
        assert view.ran == []

    async def test_an_administrator_passes_a_permission_rule_through_click(self):
        from cascadeui.testing import click

        view = await _sent_board()
        view.set_class_attribute("required_permissions", discord.Permissions(manage_guild=True))

        await click(view, "go", permissions=discord.Permissions(administrator=True))

        assert view.ran == [("go", 1)]

    async def test_pick_takes_a_tuple(self):
        from cascadeui import Dropdown
        from cascadeui.testing import pick

        got = []

        async def keep(interaction, values):
            got.append(values)

        view = StatefulLayoutView(interaction=stub_interaction(user_id=5))
        options = [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}]
        view.add_item(
            ActionRow(Dropdown(options=options, custom_id="s", max_values=2, callback=keep))
        )
        await view.send()

        await pick(view, "s", ("a", "b"))

        assert got == [["a", "b"]]


class TestAClickThatFailsFailsTheTest:
    """click() and pick() returned normally when the click raised, as a click
    in production does (its error goes to on_error() and the log), so a test
    that did not read the log passed with the callback unfinished."""

    class _Raises(StatefulLayoutView):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.add_item(TextDisplay("x"))
            self.add_item(ActionRow(StatefulButton(label="Go", callback=self.go)))

        async def go(self, interaction):
            raise ValueError("callback broke")

    async def test_a_callback_error_is_raised_after_on_error_answered(self):
        from cascadeui.testing import click

        view = self._Raises(interaction=stub_interaction())
        await view.send()

        with pytest.raises(ValueError, match="callback broke"):
            await click(view, "Go")
        returned = await click(view, "Go", raise_errors=False)

        assert returned.answered

    async def test_a_state_render_the_click_set_off_raises(self):
        from cascadeui.testing import click

        class _RenderBreaks(StatefulLayoutView):
            subscribed_actions = {"BUMP"}

            def build_ui(self):
                if getattr(self, "bumped", False):
                    raise ValueError("render broke")
                self.clear_items()
                self.add_item(TextDisplay("x"))
                self.add_item(ActionRow(StatefulButton(label="Go", callback=self.go)))

            async def go(self, interaction):
                self.bumped = True
                await self.dispatch("BUMP")

        view = _RenderBreaks(interaction=stub_interaction())
        await view.send()

        with pytest.raises(ValueError, match="render broke"):
            await click(view, "Go")

    async def test_a_dynamic_buttons_error_is_raised(self, clean_dynamic):
        from cascadeui import DynamicPersistentButton
        from cascadeui.testing import click

        class _Breaks(DynamicPersistentButton, template=r"tbreak:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Break", custom_id=f"tbreak:{n}"))

            async def on_click(self, interaction):
                raise ValueError("dynamic broke")

        view = StatefulLayoutView(interaction=stub_interaction())
        view.add_item(ActionRow(_Breaks(n=1)))
        await view.send()

        with pytest.raises(ValueError, match="dynamic broke"):
            await click(view, "Break")

    class _Dispatches(StatefulLayoutView):
        action = None

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.add_item(TextDisplay("x"))
            self.add_item(ActionRow(StatefulButton(label="Go", callback=self.go)))

        async def go(self, interaction):
            await self.dispatch(self.action)

    async def test_a_reducer_error_the_click_set_off_raises(self):
        """The store logs a reducer's error and skips the change, so a test of
        the click passed while the state never changed."""
        from cascadeui.testing import click

        def broken(action, state):
            raise ValueError("reducer broke")

        view = self._Dispatches(interaction=stub_interaction())
        view.action = "CLICK_REDUCER_BREAKS"
        view.state_store._register_reducer(view.action, broken)
        await view.send()

        with pytest.raises(ValueError, match="reducer broke"):
            await click(view, "Go")

    async def test_a_store_hook_error_the_click_set_off_raises(self):
        from cascadeui.testing import click

        async def hook(action, state):
            raise ValueError("hook broke")

        view = self._Dispatches(interaction=stub_interaction())
        view.action = "CLICK_HOOK_BREAKS"
        view.state_store.on(view.action, hook)
        await view.send()

        with pytest.raises(ValueError, match="hook broke"):
            await click(view, "Go")

    async def test_a_post_event_hook_error_the_click_set_off_raises(self):
        """on_page_changed() and its siblings are logged and the render goes on,
        so a test turning the page passed over the crash."""
        from cascadeui import PaginatedLayoutView
        from cascadeui.testing import click

        class Pages(PaginatedLayoutView):
            async def on_page_changed(self, page):
                raise ValueError("page hook broke")

        view = Pages(interaction=stub_interaction(), pages=[[TextDisplay(t)] for t in "abc"])
        await view.send()
        forward = next(
            item
            for item in view.walk_children()
            if isinstance(item, discord.ui.Button) and "next" in (item.custom_id or "")
        )

        with pytest.raises(ValueError, match="page hook broke"):
            await click(view, forward)
        assert view.current_page == 1

    async def test_a_refusal_hook_error_on_a_dynamic_button_raises(self, clean_dynamic):
        from cascadeui import DynamicPersistentButton
        from cascadeui.testing import click

        class _Guarded(DynamicPersistentButton, template=r"tguard:(?P<n>[0-9]+)"):
            def __init__(self, *, n):
                super().__init__(discord.ui.Button(label="Guarded", custom_id=f"tguard:{n}"))

            async def interaction_check(self, interaction):
                return False

            async def on_unauthorized(self, interaction):
                raise ValueError("refusal broke")

            async def on_click(self, interaction):
                pass

        view = StatefulLayoutView(interaction=stub_interaction())
        view.add_item(ActionRow(_Guarded(n=1)))
        await view.send()

        with pytest.raises(ValueError, match="refusal broke"):
            await click(view, "Guarded")

    async def test_a_held_render_is_not_given_to_the_click_that_released_it(self, caplog):
        """A state render held behind a reload replays in the task that releases
        the turn, so its error was raised by that click, which never caused it."""
        from cascadeui.testing import click

        loading, gate = asyncio.Event(), asyncio.Event()

        class Panel(StatefulLayoutView):
            subscribed_actions = {"HELD_RENDER_BREAKS"}

            def build_ui(self):
                if getattr(self, "bumped", False):
                    raise ValueError("render broke")
                self.clear_items()
                self.add_item(TextDisplay("x"))
                self.add_item(
                    ActionRow(
                        StatefulButton(label="Wait", callback=self.wait),
                        StatefulButton(label="Bump", callback=self.bump),
                    )
                )

            async def on_load(self):
                if getattr(self, "slow", False):
                    loading.set()
                    await gate.wait()

            async def wait(self, interaction):
                self.slow = True
                async with self.release_turn():
                    await self.reload()

            async def bump(self, interaction):
                self.bumped = True
                await self.dispatch("HELD_RENDER_BREAKS")

        view = Panel(interaction=stub_interaction())
        await view.send()
        waiting = asyncio.create_task(click(view, "Wait"))
        await asyncio.wait_for(loading.wait(), 5)
        with caplog.at_level(logging.ERROR, logger="cascadeui"):
            await click(view, "Bump")
            gate.set()

            await asyncio.wait_for(waiting, 5)
            await view.state_store._flush_notifications()

        # The held render ran, and its error went to the log, not to the Wait click.
        assert any("render broke" in r.getMessage() for r in caplog.records)

    async def test_a_render_two_clicks_asked_for_raises_for_both(self):
        """A notification that folded into a render already running recorded no
        asking click, so the render's error went to the click whose render it
        was and the click whose change broke it returned normally."""
        from cascadeui.testing import click

        started, gate = asyncio.Event(), asyncio.Event()

        async def bump(action, state):
            app = dict(state.get("application", {}))
            app["n"] = app.get("n", 0) + 1
            return {**state, "application": app}

        class Watcher(StatefulLayoutView):
            subscribed_actions = {"FOLDED_BUMP"}

            async def on_state_changed(self, state):
                if not started.is_set():
                    started.set()
                    await gate.wait()
                if self.state_store.state["application"]["n"] >= 2:
                    raise ValueError("render of n=2 broke")

        class Panel(self._Dispatches):
            action = "FOLDED_BUMP"

        watcher = Watcher(interaction=stub_interaction(user_id=9))
        watcher.add_item(TextDisplay("w"))
        watcher.state_store._register_reducer("FOLDED_BUMP", bump)
        await watcher.send()
        first, second = (Panel(interaction=stub_interaction(user_id=n)) for n in (1, 2))
        await first.send()
        await second.send()

        async def outcome(view):
            try:
                await click(view, "Go")
            except ValueError as error:
                return str(error)
            return "returned"

        a = asyncio.create_task(outcome(first))
        await asyncio.wait_for(started.wait(), 5)
        b = asyncio.create_task(outcome(second))
        for _ in range(20):
            await asyncio.sleep(0)
        gate.set()

        assert await asyncio.wait_for(b, 5) == "render of n=2 broke"
        await asyncio.wait_for(a, 5)

    async def test_an_error_on_error_raises_is_raised_after_the_other_views_render(self):
        """An on_error() that raised escaped click() before the store's
        notifications to other views ran, and even with raise_errors=False."""
        from cascadeui.testing import click

        heard = []

        class Other(StatefulLayoutView):
            subscribed_actions = {"ON_ERROR_BUMP"}

            async def on_state_changed(self, state):
                # A render that takes some turns of the loop, as one that edits does.
                for _ in range(10):
                    await asyncio.sleep(0)
                heard.append(True)

        class Breaks(self._Dispatches):
            action = "ON_ERROR_BUMP"

            async def go(self, interaction):
                await self.dispatch(self.action)
                raise ValueError("callback broke")

            async def on_error(self, interaction, error, item):
                raise KeyError("on_error broke")

        other = Other(interaction=stub_interaction(user_id=9))
        other.add_item(TextDisplay("o"))
        await other.send()
        view = Breaks(interaction=stub_interaction())
        await view.send()

        with pytest.raises(KeyError, match="on_error broke"):
            await click(view, "Go", raise_errors=False)
        assert heard == [True]

    async def test_raise_errors_must_be_a_bool(self):
        from cascadeui.testing import click

        view = self._Raises(interaction=stub_interaction())
        await view.send()

        with pytest.raises(TypeError, match="raise_errors must be True or False"):
            await click(view, "Go", raise_errors=1)


class TestAPickedChannelResolves:
    """A ChannelSelect's docstring teaches resolve() or fetch(), then a check
    on the bot's permissions in the channel. Under pick(), resolve() found
    nothing and fetch() failed inside discord.py's HTTP client with an
    AttributeError naming nothing."""

    def _picker(self, seen):
        from cascadeui import ChannelSelect

        class _Picker(StatefulLayoutView):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.add_item(TextDisplay("Pick"))
                self.add_item(ActionRow(ChannelSelect(callback=self.on_pick, custom_id="room")))

            async def on_pick(self, interaction, values):
                resolved = values[0].resolve()
                fetched = await values[0].fetch()
                can_send = resolved.permissions_for(interaction.guild.me).send_messages
                seen.append((resolved, fetched, can_send))

        return _Picker

    @pytest.mark.parametrize("given", [1234, discord.Object(1234, type=discord.Thread)])
    async def test_the_recipe_runs_as_written(self, given):
        from cascadeui.testing import pick

        seen = []
        view = self._picker(seen)(interaction=stub_interaction(user_id=7))
        await view.send()

        await pick(view, "room", [given])

        ((resolved, fetched, can_send),) = seen
        assert resolved is not None and fetched is resolved and resolved.id == 1234
        assert can_send is True

    async def test_a_bot_that_never_connected_still_resolves_and_fetches(self):
        """A commands.Bot a test builds for is_owner() never connected, so its
        own fetch_channel() fails inside discord.py; the pick resolves into a
        stub kept for it, and the click still carries the test's bot."""
        from discord.ext import commands

        from cascadeui.testing import pick

        seen = []
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        view = self._picker(seen)(interaction=stub_interaction(user_id=7))
        view.bot = bot
        await view.send()

        interaction = await pick(view, "room", [1234], client=bot)

        ((resolved, fetched, _),) = seen
        assert fetched is resolved and resolved.id == 1234
        assert interaction.client is bot

    async def test_app_permissions_set_what_the_bot_holds(self):
        from cascadeui.testing import pick

        seen = []
        view = self._picker(seen)(interaction=stub_interaction(user_id=7))
        await view.send()

        await pick(view, "room", [1234], app_permissions=discord.Permissions.none())

        assert seen[0][2] is False

    async def test_a_stub_client_names_a_request_it_cannot_send(self):
        from cascadeui.testing import stub_client

        client = stub_client()

        with pytest.raises(RuntimeError, match="A StubClient sends nothing to Discord, so GET"):
            await client.fetch_user(1)
        with pytest.raises(discord.NotFound, match="Unknown Channel"):
            await client.fetch_channel(55)

    async def test_a_write_and_a_cdn_read_are_refused_with_their_own_fix(self):
        """A write was told to read the object from the cache, which only fits a
        GET, and a CDN read (Asset.read(), Attachment.read()) failed inside
        discord.py with an AttributeError naming nothing."""
        from cascadeui.testing import stub_client

        client = stub_client()
        route = discord.http.Route("POST", "/channels/{channel_id}/messages", channel_id=1)

        with pytest.raises(RuntimeError, match=r"POST .* Replace this call in the test"):
            await client.http.request(route)
        with pytest.raises(RuntimeError, match="reads nothing from Discord's CDN"):
            await client.http.get_from_cdn("https://cdn.discordapp.com/avatars/1/a.png")

    def test_app_permissions_are_every_permission_unless_given(self):
        assert stub_interaction().app_permissions == discord.Permissions.all()
        with pytest.raises(TypeError, match="app_permissions= must be a discord.Permissions"):
            stub_interaction(app_permissions=8)


class TestStubContext:
    """``stub_context()`` stands in for a prefix command's context."""

    async def test_a_view_sent_through_it_is_owned_and_on_the_message_it_posted(self):
        from cascadeui.testing import stub_context

        context = stub_context(user_id=7, guild_id=3, channel_id=40)
        view = StatefulLayoutView(context=context)
        view.add_item(TextDisplay("Score 0"))

        message = await view.send()
        view.clear_items()
        view.add_item(TextDisplay("Score 1"))
        await view.refresh()

        assert (view.user_id, view.guild_id) == (7, 3)
        assert isinstance(message, StubMessage) and message is view.message
        assert message.channel.id == 40 and context.sends[0]["view"] is view
        assert len(message.edits) == 1

    async def test_a_private_send_posts_publicly_as_discord_py_does(self):
        from cascadeui.testing import stub_context

        view = StatefulLayoutView(context=stub_context())
        view.add_item(TextDisplay("Hi"))

        message = await view.send(ephemeral=True)

        assert message.flags.ephemeral is False

    def test_the_bot_given_is_the_views_client(self):
        from cascadeui.testing import stub_client, stub_context

        bot = stub_client()
        view = StatefulLayoutView(context=stub_context(bot=bot))

        assert view._given_client() is bot

    async def test_a_send_discord_py_refuses_raises_here_too(self):
        from cascadeui.testing import stub_context

        context = stub_context()

        with pytest.raises(TypeError, match="conten"):
            await context.send(conten="x")
        assert context.sends == []


class _Detail(StatefulLayoutView):
    """A screen pushed from the board, recording what its load saw."""

    auto_back_button = True

    def __init__(self, *args, item_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.item_id = item_id
        self.loaded = []

    async def on_load(self):
        self.loaded.append(self.item_id)
        self.clear_items()
        self.add_item(TextDisplay(f"Item {self.item_id}"))


class TestPushed:
    """``pushed()`` makes the real push, so the new view is what production builds."""

    async def test_the_view_pushed_shows_on_the_parents_message_with_a_way_back(self):
        from cascadeui.testing import click, pushed

        hub = await _sent_board()
        shown = hub.message

        detail = await pushed(hub, _Detail, item_id=7)

        assert isinstance(detail, _Detail) and detail.loaded == [7]
        # The push hands the message on, as on Discord.
        assert detail.message is shown and hub.message is None and hub.current_view is detail
        assert detail.user_id == hub.user_id and detail.session_id == hub.session_id
        back = next(i for i in detail.walk_children() if getattr(i, "label", None) == "Back")

        await click(detail, back.custom_id)

        assert isinstance(detail.current_view, _Board)

    async def test_it_returns_after_the_other_views_heard_the_push(self):
        from cascadeui.testing import pushed

        heard = []

        async def listener(state, action):
            await asyncio.sleep(0.05)
            heard.append(action["type"])

        store = get_store()
        store.subscribe("pushed_probe", listener, action_filter={"NAVIGATION_PUSH"})
        try:
            await pushed(await _sent_board(), _Detail)
            # The push commits in one batch, which its listeners hear as one BATCH_COMPLETE.
            assert heard == ["BATCH_COMPLETE"]
        finally:
            store.unsubscribe("pushed_probe")

    async def test_a_parent_with_no_message_is_refused(self):
        from cascadeui.testing import pushed

        hub = _Board(interaction=stub_interaction())

        with pytest.raises(RuntimeError, match="Send the parent first"):
            await pushed(hub, _Detail)

    async def test_anything_but_a_view_is_refused(self):
        from cascadeui.testing import pushed

        with pytest.raises(TypeError, match="takes a CascadeUI view"):
            await pushed(object(), _Detail)


class TestModalSubmit:
    """``submit()`` drives the pipeline a real submission takes.

    The reason it exists is the validator pass. Reaching past it to the
    stored callback runs neither the validators nor the state dispatch,
    so a test written that way succeeds against input the modal would
    have rejected and reports coverage of a seam it never crossed.
    """

    @staticmethod
    def _modal(seen):
        name = TextInput(label="Name", validators=[min_length(3)], required=True)

        async def on_submitted(interaction, values):
            seen.append(values)

        return Modal(title="Profile", inputs=[name], callback=on_submitted)

    async def test_a_choice_left_out_keeps_the_option_marked_as_its_default(self):
        """discord.py gives a choice no value until a submission arrives, whatever option is marked."""
        seen = {}

        async def cb(interaction, values):
            seen.update(values)

        opts = [{"label": "A", "value": "a", "default": True}, {"label": "B", "value": "b"}]
        modal = Modal(
            title="T",
            inputs=[
                RadioGroup("Radio", opts, required=False),
                CheckboxGroup("Group", opts, required=False, min_values=0),
            ],
            callback=cb,
        )
        assert await modal.submit(stub_interaction(), {}) is True
        assert seen == {"input_radio": "a", "input_group": ["a"]}

    async def test_a_choice_an_earlier_submit_cleared_stays_cleared(self):
        """Whether a choice was ever given a value was read off the stored
        value, which a cleared choice shares, so the next submit refilled its
        defaults."""
        seen = {}

        async def cb(interaction, values):
            seen.update(values)

        opts = [{"label": "A", "value": "a", "default": True}, {"label": "B", "value": "b"}]
        modal = Modal(
            title="T",
            inputs=[
                RadioGroup("Radio", opts, required=False),
                CheckboxGroup("Group", opts, required=False, min_values=0),
            ],
            callback=cb,
        )
        assert await modal.submit(stub_interaction(), {"Radio": None, "Group": []}) is True
        assert await modal.submit(stub_interaction(), {}) is True
        assert seen == {"input_radio": None, "input_group": []}

    async def test_a_pick_list_discord_never_sends_is_refused(self):
        opts = [{"label": n, "value": n} for n in "abc"]
        modal = Modal(title="T", inputs=[CheckboxGroup("Tags", opts, required=False, max_values=2)])
        with pytest.raises(ValueError, match=r"'Tags' takes at most 2 picks, got 3"):
            await modal.submit(stub_interaction(), {"Tags": ["a", "b", "c"]})
        with pytest.raises(ValueError, match=r"'Tags' names an option more than once"):
            await modal.submit(stub_interaction(), {"Tags": ["a", "a"]})

    async def test_a_pick_under_min_values_is_refused_and_none_is_sent(self):
        """Live 12-10: with min_values=2 on an optional checkbox group and an
        optional string select, Discord sent no picks and two picks, and the
        client refused one ("Select at least 2")."""
        opts = [{"label": n, "value": n} for n in "abcd"]
        size = discord.ui.Select(
            custom_id="size",
            options=[discord.SelectOption(label=n, value=n) for n in "sml"],
            min_values=2,
            max_values=3,
            required=False,
        )
        modal = Modal(
            title="T",
            inputs=[
                CheckboxGroup("Toppings", opts, required=False, min_values=2, max_values=4),
                discord.ui.Label(text="Size", component=size),
            ],
        )
        with pytest.raises(ValueError, match=r"'Toppings' takes at least 2 picks .* got 1"):
            await modal.submit(stub_interaction(), {"Toppings": ["a"]})
        with pytest.raises(ValueError, match=r"'size' takes at least 2 picks .* got 1"):
            await modal.submit(stub_interaction(), {"size": ["m"]})
        assert await modal.submit(stub_interaction(), {"Toppings": [], "size": []}) is True
        assert await modal.submit(stub_interaction(), {"Toppings": ["b", "d"], "size": ["m", "l"]})

    async def test_a_choice_given_a_value_no_option_has_is_refused(self):
        opts = [{"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}]
        modal = Modal(title="T", inputs=[RadioGroup("Answer", opts, required=False)])
        with pytest.raises(TypeError, match=r"'Answer' takes option values as text, got True"):
            await modal.submit(stub_interaction(), {"Answer": True})
        with pytest.raises(ValueError, match=r"'maybe' is not an option of 'Answer'"):
            await modal.submit(stub_interaction(), {"Answer": "maybe"})

    async def test_a_rejected_value_reports_false_and_skips_the_callback(self):
        """The case the direct-callback route could not see."""
        seen = []
        modal = self._modal(seen)

        accepted = await modal.submit(make_interaction(), {"Name": "ab"})

        assert accepted is False
        assert seen == []

    @staticmethod
    def _sent(interaction):
        calls = (
            interaction.response.send_message.call_args_list
            + interaction.followup.send.call_args_list
        )
        return " ".join(str(c.args[0] if c.args else c.kwargs.get("content")) for c in calls)

    async def test_a_required_answer_of_only_spaces_is_refused(self):
        """Discord refuses an empty required box and accepts one of spaces."""
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        modal = Modal(title="Task", inputs=[TextInput(label="Title")], callback=on_submitted)
        interaction = make_interaction()

        assert await modal.submit(interaction, {"Title": "   "}) is False
        assert seen == []
        assert "**Title**: This field is required." in self._sent(interaction)

    async def test_a_blank_required_answer_skips_its_validators(self):
        modal = Modal(
            title="Code",
            inputs=[TextInput(label="Code", validators=[regex(r"^\d+$", "Digits only")])],
        )
        interaction = make_interaction()

        assert await modal.submit(interaction, {"Code": "  "}) is False
        sent = self._sent(interaction)
        assert "This field is required." in sent
        assert "Digits only" not in sent

    async def test_an_optional_answer_of_only_spaces_is_accepted(self):
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        modal = Modal(
            title="Note",
            inputs=[TextInput(label="Note", required=False)],
            callback=on_submitted,
        )

        assert await modal.submit(make_interaction(), {"Note": "  "}) is True
        assert seen == [{"input_note": "  "}]

    async def test_an_accepted_value_runs_the_whole_pipeline(self):
        seen = []
        modal = self._modal(seen)

        accepted = await modal.submit(make_interaction(), {"Name": "Ada"})

        assert accepted is True
        # The callback ran, and with the values a real submit assembles.
        assert seen == [{"input_name": "Ada"}]
        # The wrapper write-back and the by-input mapping both landed.
        assert modal.inputs["input_name"].value == "Ada"
        assert len(modal.values_by_input) == 1

    async def test_values_key_by_label_or_custom_id(self):
        """A caller writes labels; the internal mapping uses custom_ids."""
        by_label, by_id = [], []
        await self._modal(by_label).submit(make_interaction(), {"Name": "Ada"})
        await self._modal(by_id).submit(make_interaction(), {"input_name": "Ada"})

        assert by_label == by_id == [{"input_name": "Ada"}]

    async def test_an_unknown_key_is_refused_naming_the_valid_ones(self):
        modal = self._modal([])

        with pytest.raises(ValueError, match="no input named"):
            await modal.submit(make_interaction(), {"Nmae": "typo"})

    async def test_a_field_left_out_keeps_its_value(self):
        """A test supplies only the fields it cares about."""
        seen = []
        first = TextInput(label="First", required=False)
        second = TextInput(label="Second", required=False, default="kept")

        async def on_submitted(interaction, values):
            seen.append(values)

        modal = Modal(title="Two", inputs=[first, second], callback=on_submitted)
        await modal.submit(make_interaction(), {"First": "set"})

        assert seen == [{"input_first": "set", "input_second": "kept"}]

    async def test_the_state_dispatch_the_direct_route_skipped(self):
        """``MODAL_SUBMITTED`` reaches the store, as it does on a real submit."""
        store = get_store()
        fired = []
        store.on("MODAL_SUBMITTED", lambda action, state: fired.append(action))

        modal = self._modal([])
        modal.view_id = "view-under-test"
        await modal.submit(make_interaction(), {"Name": "Ada"})

        assert len(fired) == 1
        assert fired[0]["payload"]["values"] == {"input_name": "Ada"}

    async def test_a_raw_escape_hatch_input_is_reachable(self):
        """Raw items live in ``inputs`` but never in ``_wrapped_pairs``.

        Resolving from the pair list alone leaves a raw input unsettable
        and silent about it, so the submission runs against its default
        while the call reports success.
        """
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        raw = discord.ui.TextInput(custom_id="raw_field")
        modal = Modal(
            title="Mixed",
            inputs=[discord.ui.Label(text="Raw Field", component=raw)],
            callback=on_submitted,
        )

        assert await modal.submit(make_interaction(), {"raw_field": "R"}) is True
        assert raw.value == "R"

    async def test_a_raw_input_resolves_by_its_label_text(self):
        """A raw item's name is the text on the ``ui.Label`` wrapping it."""
        raw = discord.ui.TextInput(custom_id="rf2")

        async def on_submitted(interaction, values):
            pass

        modal = Modal(
            title="Labelled",
            inputs=[discord.ui.Label(text="Nice Name", component=raw)],
            callback=on_submitted,
        )
        await modal.submit(make_interaction(), {"Nice Name": "via label"})

        assert raw.value == "via label"

    async def test_a_custom_id_outranks_a_label_claiming_the_same_name(self):
        """A raw item carries any custom_id, so it can equal a label.

        The custom_id is that input's identity and its only name. The
        label is an alias, and one the wrapped input does not need, since
        its own custom_id resolves. So the identity wins and the alias is
        not registered: refusing the name instead would leave the raw
        input reachable by nothing at all.
        """
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        raw = discord.ui.TextInput(custom_id="Name")
        wrapped = TextInput(label="Name")
        modal = Modal(
            title="Clash",
            inputs=[
                discord.ui.Label(text="Raw", component=raw),
                wrapped,
            ],
            callback=on_submitted,
        )

        assert await modal.submit(make_interaction(), {"Name": "to the raw"}) is True
        assert raw.value == "to the raw"

        # And the input whose label lost the name is still reachable.
        assert await modal.submit(make_interaction(), {"input_name": "to the wrapper"}) is True
        assert wrapped.value == "to the wrapper"

    async def test_a_raising_validator_propagates_as_itself(self):
        """The validator's own exception reaches the caller, unconverted.

        A validator raising is a programmer error, not a rejection, so it
        must not arrive as the guard's "no verdict" RuntimeError, and
        ``values_by_input`` must be left the dict it is from construction
        onward rather than a ``None`` the class never otherwise exposes.

        The validator takes the three arguments ``validate_field`` calls
        it with. An earlier version took one, so the exception under test
        never fired: the arity mismatch raised first, and a broad
        ``pytest.raises`` could not tell the two apart.
        """

        def explode(value, field_def, all_values):
            raise RuntimeError("validator exploded")

        async def on_submitted(interaction, values):
            pass

        modal = Modal(
            title="Boom",
            inputs=[TextInput(label="Name", validators=[explode])],
            callback=on_submitted,
        )

        with pytest.raises(RuntimeError, match="validator exploded"):
            await modal.submit(make_interaction(), {"Name": "Ada"})

        assert modal.values_by_input == {}

    @staticmethod
    def _validated(cls=Modal, seen=None):
        async def on_submitted(interaction, values):
            if seen is not None:
                seen.append(values)

        return cls(
            title="V",
            inputs=[TextInput(label="Name", validators=[min_length(5)])],
            callback=on_submitted,
        )

    async def test_a_replacing_override_is_refused_rather_than_reported(self):
        """No verdict is not a rejection, and must not be returned as one.

        The verdict is what ``Modal.on_submit`` records as it runs. A
        subclass that replaces the method without calling up records
        nothing, so reporting ``False`` would call every submission
        rejected, silently, on a documented seam.
        """

        class Replaced(Modal):
            async def on_submit(self, interaction):
                pass

        with pytest.raises(RuntimeError, match="got no verdict"):
            await self._validated(Replaced).submit(make_interaction(), {"Name": "abcdef"})

    async def test_an_instance_assigned_handler_is_refused_too(self):
        """The call dispatches through the instance, so the check must.

        Comparing classes misses this shape entirely: nothing about the
        class changed, yet the pipeline did not run.
        """
        modal = self._validated()

        async def replacement(interaction):
            pass

        modal.on_submit = replacement

        with pytest.raises(RuntimeError, match="got no verdict"):
            await modal.submit(make_interaction(), {"Name": "abcdef"})

    async def test_an_override_that_calls_up_reports_both_outcomes(self):
        """The half the previous test never asked about.

        A cooperative override was verified only on the accepting path,
        so a rejection routed through one could raise unnoticed: the
        validation-error branch returns before the acceptance is recorded,
        and inferring the verdict from that made a correct override look
        like a broken one.
        """
        seen = []

        class Cooperative(Modal):
            async def on_submit(self, interaction):
                await super().on_submit(interaction)

        assert (
            await self._validated(Cooperative, seen).submit(make_interaction(), {"Name": "abcdef"})
            is True
        )
        assert seen == [{"input_name": "abcdef"}]

        seen.clear()
        assert (
            await self._validated(Cooperative, seen).submit(make_interaction(), {"Name": "ab"})
            is False
        )
        assert seen == []

    async def test_a_subclass_of_a_cooperative_override_reports_too(self):
        """Depth is irrelevant once no class comparison is involved."""

        class Cooperative(Modal):
            async def on_submit(self, interaction):
                await super().on_submit(interaction)

        class Deeper(Cooperative):
            pass

        assert await self._validated(Deeper).submit(make_interaction(), {"Name": "ab"}) is False

    async def test_a_dispatch_on_another_task_cannot_overwrite_the_verdict(self):
        """The verdict belongs to the task that asked for it.

        A modal instance is shared by every submission it receives, so a
        real one arriving from Discord while an offline drive is parked in
        its callback would, as instance state, overwrite what that drive
        was waiting to read. It would then report a rejection for a
        submission it had watched succeed.
        """
        parked, released = asyncio.Event(), asyncio.Event()

        async def slow_callback(interaction, values):
            parked.set()
            await released.wait()

        modal = Modal(
            title="T",
            inputs=[TextInput(label="Name", validators=[min_length(5)])],
            callback=slow_callback,
        )

        offline = asyncio.create_task(modal.submit(make_interaction(), {"Name": "abcdef"}))
        await asyncio.wait_for(parked.wait(), 5)

        # What discord.py does: fill the components, await on_submit, in
        # its own task. This submission is rejected by the validators.
        async def gateway():
            modal._resolve_submit_keys()["Name"]._value = "ab"
            await modal.on_submit(make_interaction())

        await asyncio.create_task(gateway())
        released.set()

        assert await offline is True

    @staticmethod
    def _with_select():
        sel = discord.ui.Select(
            custom_id="pick",
            options=[
                discord.SelectOption(label="A", value="a"),
                discord.SelectOption(label="B", value="b"),
            ],
        )
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        modal = Modal(
            title="Pick",
            inputs=[
                TextInput(label="Name"),
                discord.ui.Label(text="Pick one", component=sel),
            ],
            callback=on_submitted,
        )
        return modal, sel, seen

    async def test_a_modal_select_reaches_the_callback_offline(self):
        """A select is writable and listed, so it must also be delivered.

        Accepting the key, writing it, and returning True while dropping
        the value before the callback is a silent value loss certified as
        success, which is what this method exists to remove.
        """
        modal, sel, seen = self._with_select()

        assert await modal.submit(make_interaction(), {"Name": "Ada", "pick": ["b"]}) is True

        assert sel.values == ["b"]
        assert seen == [{"input_name": "Ada", "pick": ["b"]}]

    async def test_a_modal_select_reaches_the_callback_on_a_real_submission(self):
        """The same gap on the path a user actually takes.

        discord.py fills a modal select's storage on submission like any
        other child; the collection loop is what decides whether the
        callback ever sees it.
        """
        modal, sel, seen = self._with_select()
        sel._values = ["b"]

        await modal.on_submit(make_interaction())

        assert seen == [{"input_name": "", "pick": ["b"]}]

    def test_a_modal_child_with_no_custom_id_is_refused_by_name(self):
        """A component that submits nothing, other than text, cannot be an input."""

        async def on_submitted(interaction, values):
            pass

        with pytest.raises(TypeError, match="Separator carries no custom_id"):
            Modal(title="T", inputs=[discord.ui.Separator()], callback=on_submitted)

    async def test_text_is_shown_in_a_modal_and_submits_nothing(self):
        """Discord shows a TextDisplay in a modal, and the constructor refused
        it as an input with no custom_id."""
        received = []

        async def on_submitted(interaction, values):
            received.append(values)

        modal = Modal(
            title="T",
            inputs=[discord.ui.TextDisplay("Read this first"), TextInput(label="Name")],
            callback=on_submitted,
        )

        assert [c.to_component_dict()["type"] for c in modal.children] == [10, 18]
        assert await modal.submit(stub_interaction(), {"Name": "Ada"}) is True
        assert received == [{"input_name": "Ada"}]

    @pytest.mark.parametrize("route", ["inputs", "add_item"])
    def test_a_button_or_a_bare_select_is_refused_on_both_routes(self, route):
        """The refusal rode the constructor's loop, so ``add_item()`` let
        either through and ``open_modal()`` sent a modal Discord refuses."""

        async def on_submitted(interaction, values):
            pass

        select = discord.ui.Select(options=[discord.SelectOption(label="a")])
        for item, message in (
            (discord.ui.Button(label="B"), "a Button is a message component"),
            (select, "a Select passed on its own"),
        ):
            with pytest.raises(TypeError, match=message):
                if route == "inputs":
                    Modal(title="T", inputs=[item], callback=on_submitted)
                else:
                    Modal(title="T", inputs=[TextInput(label="N")], callback=on_submitted).add_item(
                        item
                    )

    async def test_a_label_two_inputs_claim_resolves_to_neither(self):
        """A name two inputs answer to is not a free name.

        Registering the first sends a value to whichever happened to be
        listed earlier, silently. Both keep their own custom_id, which is
        their identity and always resolves.
        """
        first = discord.ui.TextInput(custom_id="one")
        second = discord.ui.TextInput(custom_id="two")

        async def on_submitted(interaction, values):
            pass

        modal = Modal(
            title="Dup",
            inputs=[
                discord.ui.Label(text="Amount", component=first),
                discord.ui.Label(text="Amount", component=second),
            ],
            callback=on_submitted,
        )
        targets = modal._resolve_submit_keys()

        assert "Amount" not in targets
        assert targets["one"] is first
        assert targets["two"] is second

    async def test_an_uncontested_label_still_resolves(self):
        """The refusal must not cost the ordinary single-label case."""
        only = discord.ui.TextInput(custom_id="solo")

        async def on_submitted(interaction, values):
            pass

        modal = Modal(
            title="Solo",
            inputs=[discord.ui.Label(text="Amount", component=only)],
            callback=on_submitted,
        )

        assert modal._resolve_submit_keys()["Amount"] is only

    async def test_naming_one_input_twice_is_refused(self):
        """An input answers to two names, so one mapping can address it twice.

        Assigning both keeps whichever came last and loses the other with
        nothing said, which is the same silent overwrite the constructor
        already refuses two inputs for.
        """
        modal = self._validated()

        with pytest.raises(ValueError, match="both name the same input"):
            await modal.submit(make_interaction(), {"Name": "alpha", "input_name": "beta"})

    async def test_naming_two_different_inputs_is_fine(self):
        """The refusal must not fire on an ordinary two-field mapping."""
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        modal = Modal(
            title="Two",
            inputs=[TextInput(label="First"), TextInput(label="Second")],
            callback=on_submitted,
        )

        assert await modal.submit(make_interaction(), {"First": "a", "input_second": "b"}) is True
        assert seen == [{"input_first": "a", "input_second": "b"}]

    async def test_a_bad_key_writes_nothing_before_refusing(self):
        """Rejection precedes state mutation, as everywhere else here.

        Assigning as keys resolve leaves the modal half-populated up to
        whichever key the mapping happened to reach first, so the residue
        depended on dict order.
        """
        modal = self._validated()
        inner = modal._resolve_submit_keys()["Name"]

        with pytest.raises(ValueError, match="no input named"):
            await modal.submit(make_interaction(), {"Name": "abcdef", "Typo": 1})

        assert inner.value == ""

    def test_a_moved_upstream_attribute_raises_instead_of_testing_nothing(self):
        """A vanished storage attribute is refused, not written past.

        A component's value is a read-only property over a private
        attribute, which is what a real submission writes. If discord.py
        moves that attribute, a plain setattr would create a fresh one
        nothing reads, and the submission would run against defaults while
        reporting success. The attribute's presence is checked instead of
        the written value being read back, because a property that
        coerces its input answers a readback wrongly in both directions.
        """

        class Moved:
            """Exposes the property with nothing behind the old name."""

            @property
            def value(self):
                return "frozen"

        with pytest.raises(RuntimeError, match="has no '_value'"):
            _assign_submitted_value(Moved(), "Name", "Ada")

    def test_a_coercing_property_is_not_mistaken_for_a_moved_attribute(self):
        """The write lands even when the property reports something else.

        A text input returns ``''`` for a stored ``None``, so reading the
        value back would report no change for a write that landed and
        blame discord.py for the caller's own input.
        """
        inner = discord.ui.TextInput()

        _assign_submitted_value(inner, "Name", None)

        assert inner._value is None
        assert inner.value == ""

    def test_a_component_exposing_values_is_written_through_that_name(self):
        """The property name is read off the component, not matched.

        A select exposes ``values`` where a text input exposes ``value``,
        and it is a legal modal component discord.py already ships, so a
        fixed list of known types answers for it wrongly.
        """
        sel = discord.ui.Select(
            custom_id="pick",
            options=[discord.SelectOption(label="a", value="a")],
        )

        _assign_submitted_value(sel, "pick", ["a"])

        assert sel.values == ["a"]

    def test_writing_the_value_already_present_is_not_an_error(self):
        """The readback guard must not fire when nothing needed to change."""
        inner = discord.ui.TextInput(default="same")

        _assign_submitted_value(inner, "Name", "same")

        assert inner.value == "same"

    async def test_every_input_type_is_settable_not_just_text(self):
        """CheckboxGroup and FileUpload expose ``values``; the rest ``value``.

        The plural branch of the write helper targets ``_values``, and no
        other test reaches it. A discord.py rename on either private
        attribute surfaces here as the readback RuntimeError instead of
        in a consumer's suite.
        """
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        modal = Modal(
            title="All Types",
            inputs=[
                TextInput(label="T"),
                Checkbox(label="C"),
                CheckboxGroup(
                    label="G",
                    options=[{"label": "A", "value": "a"}, {"label": "B", "value": "b"}],
                ),
                RadioGroup(
                    label="R",
                    options=[{"label": "X", "value": "x"}, {"label": "Y", "value": "y"}],
                ),
                FileUpload(label="F"),
            ],
            callback=on_submitted,
        )

        accepted = await modal.submit(
            make_interaction(),
            {"T": "hi", "C": True, "G": ["b"], "R": "x", "F": ["upload.png"]},
        )

        assert accepted is True
        assert seen == [
            {
                "input_t": "hi",
                "input_c": True,
                "input_g": ["b"],
                "input_r": "x",
                "input_f": ["upload.png"],
            }
        ]
        # The plural write-back lands on the wrapper, as ``value`` does.
        assert modal.inputs["input_g"].values == ["b"]

    async def test_a_rejected_submit_leaves_values_by_input_a_dict(self):
        """The accept-signal sentinel must not leak to callers on rejection."""
        modal = self._modal([])

        await modal.submit(make_interaction(), {"Name": "ab"})

        assert modal.values_by_input == {}

    async def test_a_modal_with_no_callback_still_accepts(self):
        """``callback=`` is optional; ``submit`` reports the validator verdict."""
        modal = Modal(title="Quiet", inputs=[TextInput(label="A")])

        assert await modal.submit(make_interaction(), {"A": "x"}) is True
        assert modal.inputs["input_a"].value == "x"

    async def test_an_empty_mapping_submits_the_current_values(self):
        """``submit({})`` is a submission of whatever the fields hold.

        The required Name field still holds its default, which fails
        min_length(3) exactly as an untouched real submission would.
        """
        modal = self._modal([])

        assert await modal.submit(make_interaction(), {}) is False

    async def test_a_raising_validator_propagates_instead_of_reporting_false(self):
        """A validator that raises is a programmer error, not a rejection."""

        def boom(value, field_def, all_values):
            raise RuntimeError("validator exploded")

        modal = Modal(
            title="Boom",
            inputs=[TextInput(label="A", validators=[boom], required=True)],
        )

        with pytest.raises(RuntimeError, match="validator exploded"):
            await modal.submit(make_interaction(), {"A": "abc"})


class TestSubmissionToAClosedView:
    """A modal outlives the view that opened it; a submission after the view
    closed used to be acknowledged in silence, so the user saw nothing happen."""

    @staticmethod
    async def _opened(callback=None, validators=()):
        from cascadeui.views.view import StatefulView

        class _Panel(StatefulView):
            pass

        view = _Panel(interaction=make_interaction())
        await view.send()
        modal = Modal(
            title="Profile",
            inputs=[TextInput(label="Name", validators=list(validators), required=True)],
            callback=callback,
        )
        await view.open_modal(make_interaction(), modal)
        return view, modal

    @staticmethod
    def _sent(interaction):
        calls = (
            interaction.response.send_message.call_args_list
            + interaction.followup.send.call_args_list
        )
        return [c.args[0] if c.args else c.kwargs.get("content") for c in calls]

    async def test_the_user_is_told_and_the_callback_still_runs(self):
        seen = []

        async def on_submitted(interaction, values):
            seen.append(values)

        view, modal = await self._opened(on_submitted)
        await view.exit()
        submit = make_interaction()

        assert await modal.submit(submit, {"Name": "Kael"}) is True

        assert seen  # a callback doing its own work is not skipped
        assert self._sent(submit) == ["This session has ended."]

    async def test_a_callback_that_replied_gets_no_second_message(self):
        async def on_submitted(interaction, values):
            await interaction.response.send_message("Saved.")

        view, modal = await self._opened(on_submitted)
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert self._sent(submit) == ["Saved."]

    async def test_a_panel_sent_after_the_backstop_deferred_gets_no_notice(self):
        """A panel the callback sends once the backstop has deferred goes out
        as a followup, which the response type does not show, so the notice
        went out beside it."""
        from discord.ui import TextDisplay

        from cascadeui import StatefulLayoutView

        async def slow(interaction, values):
            await until(lambda: interaction.response.is_done())
            card = StatefulLayoutView(interaction=interaction, timeout=300)
            card.add_item(TextDisplay("Saved."))
            await card.send(ephemeral=True)

        view, modal = await self._opened(slow)
        modal.auto_defer_delay = 0.01
        await view.exit()
        submit = make_interaction()
        submit.followup.send = AsyncMock(return_value=MagicMock(id=777))

        await modal.submit(submit, {"Name": "Kael"})

        assert "This session has ended." not in self._sent(submit)
        assert submit.followup.send.await_count == 1

    async def test_a_callback_that_deferred_itself_is_left_to_reply(self):
        """A defer the callback makes is the prelude to its own followup, and
        a followup sent directly passes no library code that could see it."""

        async def on_submitted(interaction, values):
            await interaction.response.defer()
            await interaction.followup.send("Saved.")

        view, modal = await self._opened(on_submitted)
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert self._sent(submit) == ["Saved."]

    async def test_a_submission_the_backstop_deferred_is_still_told(self):
        """The backstop's defer answers Discord, not the user."""

        async def slow(interaction, values):
            await asyncio.sleep(0.05)

        view, modal = await self._opened(slow)
        modal.auto_defer_delay = 0.01
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.defer.assert_awaited_once()
        assert self._sent(submit) == ["This session has ended."]

    async def test_a_real_submission_the_backstop_deferred_is_still_told(self):
        """Through the dispatch, which arms its backstop before on_submit runs."""

        async def slow(interaction, values):
            await asyncio.sleep(0.05)

        view, modal = await self._opened(slow)
        modal.auto_defer_delay = 0.01
        await view.exit()
        submit = make_interaction()
        submit.type = discord.InteractionType.modal_submit

        await modal._scheduled_task(submit, [], {})

        submit.response.defer.assert_awaited_once()
        assert self._sent(submit) == ["This session has ended."]

    async def test_invalid_input_to_a_closed_view_gets_the_notice_not_the_errors(self):
        view, modal = await self._opened(validators=[min_length(3)])
        await view.exit()
        submit = make_interaction()

        assert await modal.submit(submit, {"Name": "ab"}) is False

        assert self._sent(submit) == ["This session has ended."]

    async def test_a_submission_answered_before_validation_gets_no_notice(self):
        """A modal whose ``on_submit`` replies and then calls up already carries
        a reply when validation finds the view closed; the notice went out as a
        second message beside it."""
        from cascadeui.views.view import StatefulView

        class _Checking(Modal):
            async def on_submit(self, interaction):
                await interaction.response.send_message("Checking...")
                await super().on_submit(interaction)

        view = StatefulView(interaction=make_interaction())
        await view.send()
        modal = _Checking(
            title="Profile", inputs=[TextInput(label="Name", validators=[min_length(3)])]
        )
        await view.open_modal(make_interaction(), modal)
        await view.exit()
        submit = make_interaction()

        assert await modal.submit(submit, {"Name": "ab"}) is False

        assert self._sent(submit) == ["Checking..."]

    async def test_the_notice_is_the_views_session_ended_message(self):
        view, modal = await self._opened(lambda interaction, values: None)
        view.set_class_attribute("session_ended_message", "Ce panneau est fermé.")
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert self._sent(submit) == ["Ce panneau est fermé."]

    async def test_on_session_ended_answers_the_submission(self):
        view, modal = await self._opened(lambda interaction, values: None)
        seen = []

        async def ended(interaction):
            seen.append(interaction)
            await view.respond(interaction, "Session over, run /panel again.", ephemeral=True)

        view.on_session_ended = ended
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert seen == [submit]
        assert self._sent(submit) == ["Session over, run /panel again."]

    async def test_an_on_session_ended_that_raises_still_acknowledges(self):
        view, modal = await self._opened(lambda interaction, values: None)

        def ended(interaction):
            raise RuntimeError("boom")

        view.on_session_ended = ended
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.defer.assert_awaited()

    async def test_a_session_ended_message_of_none_sends_nothing(self):
        view, modal = await self._opened(lambda interaction, values: None)
        view.set_class_attribute("session_ended_message", None)
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert self._sent(submit) == []
        submit.response.defer.assert_awaited()

    async def test_an_open_view_is_left_alone(self):
        view, modal = await self._opened(lambda interaction, values: None)
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert self._sent(submit) == []
        submit.response.defer.assert_awaited()

    async def test_a_callback_that_closes_the_view_itself_gets_no_notice(self):
        """The view was open when the submission arrived; a save-and-close
        callback closing it is not the view having closed on the user."""
        holder = {}

        async def save_and_close(interaction, values):
            await holder["view"].exit()

        view, modal = await self._opened(save_and_close)
        holder["view"] = view
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert view._closed()
        assert self._sent(submit) == []
        submit.response.defer.assert_awaited()

    async def test_no_notice_while_the_view_that_took_its_place_is_open(self):
        """The session goes on in the view the opener pushed to, so telling
        the user it ended is false; the submission is still acknowledged."""
        from cascadeui.views.view import StatefulView

        class _Detail(StatefulView):
            pass

        seen = []
        view, modal = await self._opened(lambda interaction, values: seen.append(values))
        detail = await view.push(_Detail, make_interaction(message=view._message))
        assert view._closed() and not detail._closed()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert seen
        assert self._sent(submit) == []
        submit.response.defer.assert_awaited()

    async def test_invalid_input_with_no_message_is_still_acknowledged(self):
        """The validation path returns before the modal's own trailing ack,
        so a silent notice left the submission unanswered."""
        view, modal = await self._opened(validators=[min_length(3)])
        view.set_class_attribute("session_ended_message", None)
        await view.exit()
        submit = make_interaction()

        assert await modal.submit(submit, {"Name": "ab"}) is False

        assert self._sent(submit) == []
        submit.response.defer.assert_awaited()

    async def test_a_reply_sent_as_a_followup_gets_no_second_message(self):
        """A reply made after the ack backstop fired travels as a followup and
        leaves the response type at the defer."""
        holder = {}

        async def slow_save(interaction, values):
            await asyncio.sleep(0.05)
            await holder["view"].respond(interaction, "Saved.")

        view, modal = await self._opened(slow_save)
        modal.auto_defer_delay = 0.01
        holder["view"] = view
        await view.exit()
        submit = make_interaction()

        await modal.submit(submit, {"Name": "Kael"})

        assert self._sent(submit) == ["Saved."]

    async def test_an_offline_submission_to_a_closed_view(self):
        """The testing stub's response slot reports what answered it, as
        discord.py's does; the notice read it once the backstop had deferred,
        and raised AttributeError."""
        from cascadeui.testing import stub_interaction

        async def slow(interaction, values):
            await asyncio.sleep(0.05)

        view, modal = await self._opened(slow)
        modal.auto_defer_delay = 0.01
        await view.exit()
        submit = stub_interaction()

        assert await modal.submit(submit, {"Name": "Kael"}) is True

        assert submit.deferred
        assert submit.replies == ["This session has ended."]


class TestModalRerenderAnswersTheSubmission:
    """A re-render of the view a modal came from answered the submission and
    then edited the message through the channel endpoint, which is not
    ordered with the next click's edit. It now answers with the edit, as a
    click does."""

    @staticmethod
    async def _opened(callback=None, *, subscribed=False):
        from cascadeui.views.view import StatefulView

        class _Panel(StatefulView):
            if subscribed:
                subscribed_actions = {"MODAL_SUBMITTED"}

            def build_ui(self):
                self.rendered = getattr(self, "rendered", 0) + 1
                self.clear_items()
                self.add_item(discord.ui.Button(label=f"render {self.rendered}", disabled=True))

        view = _Panel(interaction=make_interaction())
        view.build_ui()
        await view.send()
        modal = Modal(
            title="Profile",
            inputs=[TextInput(label="Name", required=True)],
            callback=callback,
            view_id=view.id if subscribed else None,
        )
        await view.open_modal(make_interaction(), modal)
        submit = make_interaction(message=view._message)
        submit.type = discord.InteractionType.modal_submit
        return view, modal, submit

    async def test_a_callback_rerender_answers_the_submission(self):
        async def on_submitted(interaction, values):
            await view.refresh(content=f"Hello {values['input_name']}")

        view, modal, submit = await self._opened(on_submitted)

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.edit_message.assert_awaited_once()
        assert submit.response.edit_message.call_args.kwargs["content"] == "Hello Kael"
        submit.response.defer.assert_not_awaited()

    async def test_an_unchanged_rerender_leaves_the_submission_to_a_reply(self):
        """A re-render whose tree matches the last one would take the response
        slot if it answered the submission, and the callback's own reply after
        it would raise."""

        async def on_submitted(interaction, values):
            await view.refresh()
            await interaction.response.send_message("Saved", ephemeral=True)

        view, modal, submit = await self._opened(on_submitted)

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.send_message.assert_awaited_once()
        submit.response.edit_message.assert_not_awaited()

    async def test_an_unchanged_rerender_answers_a_submission_left_unanswered(self):
        async def on_submitted(interaction, values):
            await view.refresh()

        view, modal, submit = await self._opened(on_submitted)

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.edit_message.assert_awaited_once()
        submit.response.defer.assert_not_awaited()

    async def test_a_submission_leaves_the_answer_while_a_click_holds_the_view(self):
        """A submission runs outside the view's interaction lock, so the click
        holding it may be mid-rebuild, and the answer would carry a half-built
        tree."""

        async def on_submitted(interaction, values):
            await view.refresh()

        view, modal, submit = await self._opened(on_submitted)

        # Bounded: an answer that waited for the lock would wait on this test.
        async with view._interaction_lock:
            await asyncio.wait_for(modal.submit(submit, {"Name": "Kael"}), timeout=5)

        submit.response.edit_message.assert_not_awaited()
        submit.response.defer.assert_awaited_once()

    async def test_a_stalled_answer_to_a_submission_is_sent_again(self):
        """An answer run after the block that collects stalled renders would
        drop a stalled one, and the screen it meant to correct would stay."""

        async def hang(*args, **kwargs):
            await asyncio.sleep(10)

        async def on_submitted(interaction, values):
            await view.refresh()

        view, modal, submit = await self._opened(on_submitted)
        # The one-request bound is max(0.5, auto_defer_delay - 1.0).
        view.auto_defer_delay = 0.6
        submit.response.edit_message = AsyncMock(side_effect=hang)
        view._message.edit = AsyncMock(return_value=view._message)

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.edit_message.assert_awaited_once()
        view._message.edit.assert_awaited_once()

    async def test_a_state_rerender_leaves_the_answer_to_the_callback(self):
        """The render MODAL_SUBMITTED drives runs before the callback. Answering
        with it made the callback's own first reply or defer raise
        InteractionResponded, ending the callback before anything after it ran."""

        async def on_submitted(interaction, values):
            await interaction.response.send_message("Saved!", ephemeral=True)

        view, modal, submit = await self._opened(on_submitted, subscribed=True)
        before = view.rendered

        await modal.submit(submit, {"Name": "Kael"})

        assert view.rendered == before + 1
        view._message.edit.assert_awaited_once()
        submit.response.edit_message.assert_not_awaited()
        submit.response.send_message.assert_awaited_once()
        assert submit.response.send_message.call_args.args[0] == "Saved!"

    async def test_a_closed_view_is_answered_with_the_notice_not_its_render(self):
        """Answering with a closed view's frozen render would leave the user
        no word that the view had closed."""

        async def on_submitted(interaction, values):
            await view.refresh(content="Saved")

        view, modal, submit = await self._opened(on_submitted)
        await view.exit()

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.edit_message.assert_not_awaited()
        submit.response.send_message.assert_awaited_once()
        assert submit.response.send_message.call_args.args[0] == "This session has ended."

    async def test_a_rerender_whose_answer_stalls_is_sent_once_the_submission_is_answered(self):
        async def on_submitted(interaction, values):
            await view.refresh(content=f"Hello {values['input_name']}")

        async def _stall_forever(*args, **kwargs):
            await asyncio.sleep(60)

        view, modal, submit = await self._opened(on_submitted)
        view.set_class_attribute("auto_defer_delay", 1.5)
        view._message.edit = AsyncMock()
        submit.response.edit_message = AsyncMock(side_effect=_stall_forever)

        await modal.submit(submit, {"Name": "Kael"})

        submit.response.defer.assert_awaited_once()
        view._message.edit.assert_awaited_once()
        assert view._message.edit.call_args.kwargs["content"] == "Hello Kael"

    async def test_a_stalled_rerender_is_sent_when_the_callback_raises_after_it(self):
        async def on_submitted(interaction, values):
            await view.refresh(content="Saved")
            raise RuntimeError("after the render")

        async def _stall_forever(*args, **kwargs):
            await asyncio.sleep(60)

        view, modal, submit = await self._opened(on_submitted)
        view.set_class_attribute("auto_defer_delay", 1.5)
        view._message.edit = AsyncMock()
        submit.response.edit_message = AsyncMock(side_effect=_stall_forever)

        with pytest.raises(RuntimeError, match="after the render"):
            await modal.submit(submit, {"Name": "Kael"})

        view._message.edit.assert_awaited_once()

    async def test_a_raising_callback_leaves_the_response_to_on_error(self):
        """The raise path answered the submission before the exception reached
        on_error, so an on_error answering through the response (the
        discord.py idiom) failed whenever Discord had been slow."""
        order = []

        async def on_submitted(interaction, values):
            await view.refresh(content="Saved")
            raise RuntimeError("after the render")

        async def _stall_forever(*args, **kwargs):
            await asyncio.sleep(60)

        view, modal, submit = await self._opened(on_submitted)
        view.set_class_attribute("auto_defer_delay", 1.5)
        view._message.edit = AsyncMock(side_effect=lambda **kwargs: order.append("edit"))
        submit.response.edit_message = AsyncMock(side_effect=_stall_forever)

        def _defer(*args, **kwargs):
            order.append("defer")
            submit.response.is_done.return_value = True

        submit.response.defer = AsyncMock(side_effect=_defer)

        with pytest.raises(RuntimeError, match="after the render"):
            await modal.submit(submit, {"Name": "Kael"})

        assert order == ["edit"]
        assert not submit.response.is_done()

    async def test_a_view_closed_during_the_dispatch_is_answered_with_the_notice(self):
        """Whether to answer with a render was decided before the
        MODAL_SUBMITTED dispatch, so a view a hook closed there answered with
        its frozen render and the user got no word."""

        async def on_submitted(interaction, values):
            await view.refresh(content="Saved")

        view, modal, submit = await self._opened(on_submitted)
        modal.view_id = view.id

        async def close_it(action, state):
            await view.exit()

        view.state_store.on("MODAL_SUBMITTED", close_it)
        try:
            await modal.submit(submit, {"Name": "Kael"})
        finally:
            view.state_store.off("MODAL_SUBMITTED", close_it)

        submit.response.edit_message.assert_not_awaited()
        submit.response.send_message.assert_awaited_once()
        assert submit.response.send_message.call_args.args[0] == "This session has ended."


class TestModalDuplicateInputs:
    """Modal refuses two inputs that share a label, and gives every other
    input an id of its own."""

    def test_same_label_raises(self):
        with pytest.raises(ValueError, match="two inputs share the label 'Name'"):
            Modal(title="T", inputs=[TextInput(label="Name"), TextInput(label="Name")])

    def test_cross_type_same_label_raises(self):
        # All five wrappers share the input_{label} namespace.
        with pytest.raises(ValueError, match="two inputs share the label 'Opt'"):
            Modal(title="T", inputs=[TextInput(label="Opt"), Checkbox(label="Opt")])

    def test_distinct_labels_pass(self):
        modal = Modal(title="T", inputs=[TextInput(label="Name"), TextInput(label="Email")])
        assert len(modal.inputs) == 2

    @pytest.mark.parametrize(
        "labels",
        [
            ("名前", "年齢", "住所"),
            ("Имя", "Город"),
            ("\N{VIDEO GAME}", "\N{TROPHY}"),
            ("Name", "Name!", "name"),
        ],
        ids=["japanese", "russian", "emoji", "punctuation-and-case"],
    )
    async def test_labels_sharing_no_ascii_letters_each_get_their_own_id(self, labels):
        # The id keeps only a label's ASCII letters and digits, so these
        # labels all derived one id, and the modal refused a set plain
        # discord.py accepts.
        fields = [TextInput(label=label) for label in labels]
        modal = Modal(title="T", inputs=fields)
        assert len({field.custom_id for field in fields}) == len(labels)

        typed = {label: f"typed into {label}" for label in labels}
        assert await modal.submit(stub_interaction(), typed) is True
        assert [field.value for field in fields] == [typed[label] for label in labels]

    def test_the_first_input_keeps_the_id_its_label_gives(self):
        first, second = TextInput(label="名前"), TextInput(label="年齢")
        Modal(title="T", inputs=[first, second])
        assert first.custom_id == "input_"
        assert second.custom_id.startswith("input_") and second.custom_id != "input_"

    def test_a_label_gives_the_same_id_on_every_build(self):
        def build():
            fields = [TextInput(label="名前"), TextInput(label="年齢")]
            Modal(title="T", inputs=fields)
            return [field.custom_id for field in fields]

        assert build() == build()

    def test_a_raw_item_taking_a_wrapped_inputs_id_is_refused(self):
        raw = discord.ui.TextInput(label="Other", custom_id="input_name")
        with pytest.raises(
            ValueError, match="custom_id 'input_name' \\(the first is labeled 'Name'\\)"
        ):
            Modal(title="T", inputs=[TextInput(label="Name"), raw])

    def test_a_wrapped_input_after_a_raw_item_holding_its_id_takes_its_own(self):
        raw = discord.ui.TextInput(label="Other", custom_id="input_name")
        field = TextInput(label="Name")
        Modal(title="T", inputs=[raw, field])
        assert field.custom_id not in ("input_name", "")


class TestModalTimeout:
    """discord.py times a modal on its timeout=, which it never checks: a
    string failed only when the modal opened, NaN left it never timing out,
    and a negative number ended it before the user could submit."""

    @pytest.mark.parametrize(
        "value, error",
        [("30", TypeError), (True, TypeError), (float("nan"), ValueError), (-5, ValueError)],
    )
    def test_a_timeout_no_timer_can_read_is_refused(self, value, error):
        with pytest.raises(error, match="Modal.timeout"):
            Modal(title="T", inputs=[TextInput(label="Name")], timeout=value)

    @pytest.mark.parametrize("value", [None, 0, 120, 30.5])
    def test_a_number_or_none_is_kept(self, value):
        modal = Modal(title="T", inputs=[TextInput(label="Name")], timeout=value)

        assert modal.timeout == value


class TestOpenModalEmptyGuard:
    """open_modal rejects a zero-component modal before send (Discord 400)."""

    async def test_empty_modal_raises(self):
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView

        view = StatefulLayoutView(interaction=make_interaction())
        with pytest.raises(ValueError, match="no components"):
            await view.open_modal(make_interaction(), Modal(title="Empty", inputs=[]))


class TestOpenModalChecksRawItems:
    """Raw discord.py items Discord would refuse are refused before the modal opens.

    discord.py stores them unchecked, and Discord answered the open with a
    400 in front of the person who clicked.
    """

    @staticmethod
    def _raw(*items, title="Report"):
        modal = discord.ui.Modal(title=title)
        for item in items:
            modal.add_item(item)
        return modal

    @staticmethod
    def _select(count=1, **kwargs):
        options = [discord.SelectOption(label=f"o{i}") for i in range(count)]
        return discord.ui.Select(options=options, **kwargs)

    CASES = {
        "label-text": (
            lambda s: s._raw(discord.ui.Label(text="x" * 46, component=discord.ui.TextInput())),
            "text is 46 characters",
        ),
        "label-text-empty": (
            lambda s: s._raw(discord.ui.Label(text="", component=discord.ui.TextInput())),
            "text is empty",
        ),
        "description": (
            lambda s: s._raw(
                discord.ui.Label(text="A", description="d" * 101, component=discord.ui.TextInput())
            ),
            "description is 101",
        ),
        "placeholder": (
            lambda s: s._raw(
                discord.ui.Label(text="A", component=discord.ui.TextInput(placeholder="p" * 101))
            ),
            "placeholder is 101",
        ),
        "value": (
            lambda s: s._raw(
                discord.ui.Label(text="A", component=discord.ui.TextInput(default="v" * 4001))
            ),
            "value is 4001",
        ),
        "custom_id": (
            lambda s: s._raw(
                discord.ui.Label(text="A", component=discord.ui.TextInput(custom_id="c" * 101))
            ),
            "custom_id is 101",
        ),
        "legacy-label": (lambda s: s._raw(discord.ui.TextInput(label="L" * 46)), "label is 46"),
        "26-options": (
            lambda s: s._raw(discord.ui.Label(text="A", component=s._select(26))),
            "has 26 options",
        ),
        "no-options": (
            lambda s: s._raw(discord.ui.Label(text="A", component=s._select(0))),
            "has 0 options",
        ),
        "option-text": (
            lambda s: s._raw(
                discord.ui.Label(
                    text="A",
                    component=discord.ui.Select(options=[discord.SelectOption(label="l" * 101)]),
                )
            ),
            "option 0: label is 101",
        ),
        "select-placeholder": (
            lambda s: s._raw(
                discord.ui.Label(text="A", component=s._select(placeholder="p" * 151))
            ),
            "placeholder is 151",
        ),
        "disabled-select": (
            lambda s: s._raw(discord.ui.Label(text="A", component=s._select(disabled=True))),
            "disabled select",
        ),
        "empty-text-display": (lambda s: s._raw(discord.ui.TextDisplay("")), "content is empty"),
        "title": (lambda s: s._raw(discord.ui.TextDisplay("hi"), title="T" * 46), "title is 46"),
    }

    @pytest.mark.parametrize("case", list(CASES))
    async def test_a_raw_item_discord_refuses_is_refused_before_the_open(self, case):
        from cascadeui.utils.responses import open_modal_safe

        build, message = self.CASES[case]
        interaction = make_interaction()
        with pytest.raises(ValueError, match=message):
            await open_modal_safe(interaction, build(self))
        interaction.response.send_modal.assert_not_awaited()

    async def test_raw_and_library_modals_within_the_rules_open(self):
        from cascadeui.utils.responses import open_modal_safe

        raw = self._raw(
            discord.ui.Label(text="Name", description="Yours", component=discord.ui.TextInput()),
            discord.ui.TextDisplay("Pick one"),
            discord.ui.Label(text="Size", component=self._select(25)),
        )
        library = Modal(title="Report", inputs=[TextInput(label="Name"), TextInput(label="Why")])
        for modal in (raw, library):
            interaction = make_interaction()
            assert await open_modal_safe(interaction, modal) is True
            interaction.response.send_modal.assert_awaited_once()


class TestAModalTakesOneSubmission:
    """discord.py stops a modal once a submission returns, a rejected one
    included, and never stores a finished modal again: opened a second time,
    the dialog showed and what the person sent was dropped."""

    @staticmethod
    async def _submitted(modal, value):
        from helpers import make_interaction

        interaction = make_interaction()
        interaction.type = discord.InteractionType.modal_submit
        payload = [
            {"type": 18, "component": {"type": 4, "custom_id": "input_name", "value": value}}
        ]
        await modal._scheduled_task(interaction, payload, {})

    @pytest.mark.parametrize("value", ["Ada", "A"], ids=["accepted", "rejected"])
    async def test_a_modal_that_took_a_submission_is_refused_when_opened_again(self, value):
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView, min_length

        view = StatefulLayoutView(interaction=make_interaction())
        modal = Modal(title="Rename", inputs=[TextInput("Name", validators=[min_length(2)])])
        assert await view.open_modal(make_interaction(), modal) is True
        await self._submitted(modal, value)
        assert modal.is_finished() is True

        reopen = make_interaction()
        with pytest.raises(RuntimeError, match="'Rename' has already taken a submission"):
            await view.open_modal(reopen, modal)
        reopen.response.send_modal.assert_not_awaited()

    async def test_a_modal_dismissed_without_a_submission_opens_again(self):
        from helpers import make_interaction

        from cascadeui import StatefulLayoutView

        view = StatefulLayoutView(interaction=make_interaction())
        modal = Modal(title="Rename", inputs=[TextInput("Name")])
        assert await view.open_modal(make_interaction(), modal) is True
        assert await view.open_modal(make_interaction(), modal) is True


class TestASubmissionFromSomeoneElse:
    """discord.py files a modal by its custom_id alone, so two modals opened
    with one ``custom_id=`` left the second in its store, and the first
    person's submission ran the second modal's callback with their values."""

    @staticmethod
    def _opened(user_id, received, custom_id="rename"):
        name = TextInput("Name")

        async def save(interaction, values):
            received.append((user_id, interaction.user.id, name.value))

        return Modal(title="Rename", inputs=[name], callback=save, custom_id=custom_id), name

    @staticmethod
    def _submission(user_id, value):
        from helpers import make_interaction

        interaction = make_interaction(user_id=user_id)
        interaction.type = discord.InteractionType.modal_submit
        payload = [
            {"type": 18, "component": {"type": 4, "custom_id": "input_name", "value": value}}
        ]
        return interaction, payload

    async def test_a_submission_reaching_a_modal_opened_for_another_is_refused(self, caplog):
        from helpers import make_interaction

        from cascadeui.utils.responses import open_modal_safe

        received = []
        first, _ = self._opened(1, received)
        second, second_name = self._opened(2, received)
        await open_modal_safe(make_interaction(user_id=1), first)
        await open_modal_safe(make_interaction(user_id=2), second)

        # discord.py routes the first person's submission to the second modal.
        interaction, payload = self._submission(1, "Ada")
        with caplog.at_level("WARNING", logger="cascadeui"):
            await second._scheduled_task(interaction, payload, {})
        assert received == []
        assert second_name.value is None
        assert second.is_finished() is False
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.call_args.args[0] == (
            Modal.stale_submission_message
        )
        assert "refused a submission from user 1" in caplog.text

        # The person it was opened for still submits.
        interaction, payload = self._submission(2, "Bo")
        await second._scheduled_task(interaction, payload, {})
        assert received == [(2, 2, "Bo")]

    async def test_a_modal_opened_for_two_people_takes_either(self):
        from helpers import make_interaction

        from cascadeui.utils.responses import open_modal_safe

        received = []
        modal, _ = self._opened(1, received, custom_id=None)
        await open_modal_safe(make_interaction(user_id=1), modal)
        await open_modal_safe(make_interaction(user_id=2), modal)
        interaction, payload = self._submission(1, "Ada")
        await modal._scheduled_task(interaction, payload, {})
        assert [entry[1:] for entry in received] == [(1, "Ada")]

    async def test_a_modal_no_library_helper_opened_takes_any_submission(self):
        received = []
        modal, _ = self._opened(1, received)
        interaction, payload = self._submission(7, "Ada")
        await modal._scheduled_task(interaction, payload, {})
        assert [entry[1:] for entry in received] == [(7, "Ada")]

    async def test_a_silent_refusal_still_acknowledges(self):
        from helpers import make_interaction

        from cascadeui.utils.responses import open_modal_safe

        class Quiet(Modal):
            stale_submission_message = None

        received = []
        name = TextInput("Name")
        modal = Quiet(title="Rename", inputs=[name], callback=lambda i, v: received.append(v))
        await open_modal_safe(make_interaction(user_id=2), modal)
        interaction, payload = self._submission(1, "Ada")
        await modal._scheduled_task(interaction, payload, {})
        assert received == []
        interaction.response.send_message.assert_not_awaited()
        assert interaction.response.is_done() is True


class TestAClosedModalLeavesTheStore:
    """Discord sends nothing when a dialog closes unsubmitted, and a modal's
    default timeout is None, so discord.py kept every dismissed modal, with
    its callback and the view that opened it, for the life of the process."""

    @pytest.fixture(autouse=True)
    def _fresh_record(self, monkeypatch):
        from cascadeui.utils import responses

        monkeypatch.setattr(responses, "_NEWEST_MODAL", {})

    @pytest.fixture
    def store(self):
        from discord.ui.view import ViewStore

        return ViewStore(MagicMock())

    @staticmethod
    def _opening(store, user_id):
        """An interaction whose send_modal files the modal as discord.py does."""
        interaction = make_interaction(user_id=user_id)
        answered = interaction.response.send_modal.side_effect

        def send_modal(modal):
            answered(modal)
            if not modal.is_finished():
                store.add_view(modal)

        interaction.response.send_modal.side_effect = send_modal
        return interaction

    @staticmethod
    def _modal(kind="library", custom_id=None):
        if kind == "raw":
            modal = discord.ui.Modal(
                title="Go to page", **({"custom_id": custom_id} if custom_id else {})
            )
            modal.add_item(discord.ui.TextInput(label="Page"))
            return modal
        return Modal(title="Rename", inputs=[TextInput("Name")], custom_id=custom_id)

    @pytest.mark.parametrize("kind", ["library", "raw"])
    async def test_opening_another_modal_releases_the_one_the_person_closed(self, store, kind):
        from cascadeui.utils.responses import open_modal_safe

        closed, opened = self._modal(kind), self._modal(kind)
        assert await open_modal_safe(self._opening(store, 1), closed) is True
        assert store._modals == {closed.custom_id: closed}

        assert await open_modal_safe(self._opening(store, 1), opened) is True
        assert store._modals == {opened.custom_id: opened}
        # Released, not stopped: plain discord.py opens a dismissed modal again.
        assert closed.is_finished() is False
        assert await open_modal_safe(self._opening(store, 1), closed) is True
        assert store._modals == {closed.custom_id: closed}

    async def test_another_persons_modal_stays(self, store):
        from cascadeui.utils.responses import open_modal_safe

        first, second = self._modal(), self._modal()
        await open_modal_safe(self._opening(store, 1), first)
        await open_modal_safe(self._opening(store, 2), second)
        await open_modal_safe(self._opening(store, 1), self._modal())
        assert store._modals.get(second.custom_id) is second
        assert first.custom_id not in store._modals

    async def test_a_modal_someone_else_still_has_open_stays(self, store):
        from cascadeui.utils.responses import open_modal_safe

        shared = self._modal(custom_id="rename")
        await open_modal_safe(self._opening(store, 1), shared)
        await open_modal_safe(self._opening(store, 2), shared)

        await open_modal_safe(self._opening(store, 1), self._modal())
        assert store._modals.get("rename") is shared
        await open_modal_safe(self._opening(store, 2), self._modal())
        assert "rename" not in store._modals

    async def test_a_newer_modal_with_the_same_custom_id_stays(self, store):
        from cascadeui.utils.responses import open_modal_safe

        older, newer = self._modal(custom_id="rename"), self._modal(custom_id="rename")
        await open_modal_safe(self._opening(store, 1), older)
        await open_modal_safe(self._opening(store, 2), newer)

        # discord.py's remove_view drops whatever holds the custom_id.
        await open_modal_safe(self._opening(store, 1), self._modal())
        assert store._modals.get("rename") is newer

    async def test_a_displaced_modal_closing_leaves_the_newer_one(self, store):
        """discord.py drops whatever modal holds a ``custom_id``, so the modal a
        newer one displaced removed the newer one when it stopped or timed out,
        and the second person's submission found nothing. The newer one is filed
        as a raw ``send_modal`` files it, so no modal the library tracks can
        take the entry back after a wrong removal."""
        from types import SimpleNamespace

        from cascadeui.utils.responses import _store_of, open_modal_safe

        get_store()._wrap_view_store(
            SimpleNamespace(_connection=SimpleNamespace(_view_store=store))
        )
        older, newer = self._modal(custom_id="rename"), self._modal(custom_id="rename")
        await open_modal_safe(self._opening(store, 1), older)
        store.add_view(newer)
        assert _store_of(newer) is store

        older.stop()
        assert store._modals.get("rename") is newer
        newer.stop()
        assert "rename" not in store._modals

    async def test_a_modal_leaving_gives_its_slot_to_the_one_it_displaced(self, store):
        """Once the newer modal was submitted or timed out, its entry was empty
        and the first person's submission found no modal."""
        from types import SimpleNamespace

        from cascadeui.utils.responses import open_modal_safe

        get_store()._wrap_view_store(
            SimpleNamespace(_connection=SimpleNamespace(_view_store=store))
        )
        older, newer = self._modal(custom_id="rename"), self._modal(custom_id="rename")
        await open_modal_safe(self._opening(store, 1), older)
        await open_modal_safe(self._opening(store, 2), newer)

        newer.stop()
        assert store._modals.get("rename") is older

    async def test_opening_a_modal_wraps_the_bots_store(self, store):
        """A modal filed before anything wrapped the store kept discord.py's
        removal, which drops whatever modal holds the ``custom_id``."""
        from types import SimpleNamespace

        from cascadeui.utils.responses import open_modal_safe

        def opening(user_id):
            interaction = self._opening(store, user_id)
            interaction.client = SimpleNamespace(_connection=SimpleNamespace(_view_store=store))
            return interaction

        older, newer = self._modal(custom_id="rename"), self._modal(custom_id="rename")
        await open_modal_safe(opening(1), older)
        await open_modal_safe(opening(2), newer)

        older.stop()
        assert store._modals.get("rename") is newer

    async def test_a_released_slot_goes_back_to_the_modal_it_displaced(self, store):
        """Opening ``newer`` displaced ``older`` from the store; releasing
        ``newer`` emptied the slot, and the first person's submission found no
        modal at all."""
        from cascadeui.utils.responses import open_modal_safe

        older, newer = self._modal(custom_id="rename"), self._modal(custom_id="rename")
        await open_modal_safe(self._opening(store, 1), older)
        await open_modal_safe(self._opening(store, 2), newer)

        await open_modal_safe(self._opening(store, 2), self._modal())
        assert store._modals.get("rename") is older
        await open_modal_safe(self._opening(store, 1), self._modal())
        assert "rename" not in store._modals

    async def test_the_same_modal_opened_again_stays(self, store):
        from cascadeui.utils.responses import open_modal_safe

        modal = self._modal()
        await open_modal_safe(self._opening(store, 1), modal)
        await open_modal_safe(self._opening(store, 1), modal)
        assert store._modals == {modal.custom_id: modal}

    async def test_a_modal_whose_open_fell_back_releases_nothing(self, store):
        from cascadeui.utils.responses import open_modal_safe

        kept = self._modal()
        await open_modal_safe(self._opening(store, 1), kept)
        answered = self._opening(store, 1)
        answered.response.is_done.return_value = True
        answered.response.type = discord.InteractionResponseType.deferred_message_update
        assert await open_modal_safe(answered, self._modal()) is False
        assert store._modals == {kept.custom_id: kept}

    async def test_the_record_goes_with_the_modal(self, store):
        import gc

        from cascadeui.utils import responses
        from cascadeui.utils.responses import open_modal_safe

        modal = self._modal()
        await open_modal_safe(self._opening(store, 1), modal)
        assert 1 in responses._NEWEST_MODAL
        modal.stop()
        del modal
        gc.collect()
        assert 1 not in responses._NEWEST_MODAL

    def test_discord_py_files_a_modal_where_the_release_reads_it(self, store):
        """Pins discord.py's private shape: a release that found no ``_modals``
        would keep every closed modal again, with nothing failing."""
        modal = self._modal()
        store.add_view(modal)
        assert store._modals == {modal.custom_id: modal}
        store.remove_view(modal)
        assert store._modals == {}


class TestModalRespond:
    """``Modal.respond()`` is is_done-aware for on_submit-override replies."""

    async def test_open_slot_uses_send_message(self):
        from helpers import make_interaction

        modal = Modal(title="T", inputs=[TextInput(label="X")])
        interaction = make_interaction(is_done=False)
        await modal.respond(interaction, "hi", ephemeral=True)
        interaction.response.send_message.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()

    async def test_acked_slot_uses_followup(self):
        from helpers import make_interaction

        modal = Modal(title="T", inputs=[TextInput(label="X")])
        interaction = make_interaction(is_done=True)
        await modal.respond(interaction, "hi", ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()


class TestModalTextCaps:
    """Discord caps a modal title and each input label at 45 characters.

    discord.py stores both unchecked, so a label built from a schema field
    or a record name fails only when the modal opens, far from where it
    was set, and only for the data that happens to be long.
    """

    def test_oversized_modal_title_rejected(self):
        with pytest.raises(ValueError, match="over Discord's 45-character cap"):
            Modal(title="T" * 46, inputs=[])

    def test_empty_modal_title_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            Modal(title="", inputs=[])

    def test_boundary_title_accepted(self):
        assert Modal(title="T" * 45, inputs=[]).title == "T" * 45

    def test_oversized_input_label_rejected(self):
        with pytest.raises(ValueError, match="over Discord's 45-character cap"):
            TextInput("L" * 46)

    def test_empty_input_label_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            TextInput("")

    def test_a_placeholder_past_100_characters_is_refused(self):
        with pytest.raises(ValueError, match="placeholder is 101 characters, over Discord's 100"):
            TextInput("Name", placeholder="x" * 101)
        assert TextInput("Name", placeholder="x" * 100).placeholder == "x" * 100

    def test_a_default_past_4000_characters_is_refused(self):
        with pytest.raises(ValueError, match="default is 4001 characters, over Discord's 4000"):
            TextInput("Bio", default="x" * 4001)
        assert len(TextInput("Bio", default="x" * 4000).default) == 4000

    @pytest.mark.parametrize(
        "make",
        [
            lambda d: TextInput("F", description=d),
            lambda d: Checkbox("F", description=d),
            lambda d: CheckboxGroup("F", options=[{"label": "a", "value": "a"}], description=d),
            lambda d: RadioGroup(
                "F",
                options=[{"label": "a", "value": "a"}, {"label": "b", "value": "b"}],
                description=d,
            ),
            lambda d: FileUpload("F", description=d),
        ],
        ids=["TextInput", "Checkbox", "CheckboxGroup", "RadioGroup", "FileUpload"],
    )
    def test_a_description_past_100_characters_is_refused(self, make):
        with pytest.raises(ValueError, match="description is 101 characters, over Discord's 100"):
            make("x" * 101)
        assert make("x" * 100).description == "x" * 100

    @pytest.mark.parametrize("field", ["placeholder", "default", "description"])
    def test_a_text_that_is_not_a_str_is_refused(self, field):
        with pytest.raises(TypeError, match=f"{field} must be a str or None, got int"):
            TextInput("Name", **{field: 5})

    @pytest.mark.parametrize("cls", [CheckboxGroup, RadioGroup])
    @pytest.mark.parametrize("field", ["label", "value", "description"])
    def test_an_option_text_past_100_characters_is_refused(self, cls, field):
        long = {"label": "a", "value": "a", field: "x" * 101}
        options = [long, {"label": "b", "value": "b"}]
        with pytest.raises(ValueError, match=f"options\\[0\\] {field} is 101 characters"):
            cls("F", options=options)

    @pytest.mark.parametrize("cls", [CheckboxGroup, RadioGroup])
    @pytest.mark.parametrize("field", ["label", "value", "description"])
    def test_an_option_text_that_is_not_a_str_is_refused(self, cls, field):
        """discord.py sends an int as a JSON number, which Discord refuses when
        the modal opens, in front of the person who clicked."""
        bad = {"label": "a", "value": "a", field: 1}
        options = [bad, {"label": "b", "value": "b"}]
        with pytest.raises(TypeError, match=f"options\\[0\\] {field} must be a str, got int"):
            cls("F", options=options)


class TestFormEditLabelFitsTheModalTitle:
    """The grouped edit label doubles as the modal title.

    A long field label would compose a title the caller never typed and
    cannot see, so the singular form degrades to the generic one rather
    than failing the modal open.
    """

    def test_short_label_uses_the_singular_form(self):
        from cascadeui.views.patterns.form import _resolve_modal_edit_label

        fields = [{"id": "n", "label": "Name", "type": "text"}]
        assert _resolve_modal_edit_label(None, fields) == "Edit Name"

    def test_long_label_falls_back_to_the_generic_form(self):
        from cascadeui.views.patterns.form import _resolve_modal_edit_label

        fields = [{"id": "n", "label": "A" * 60, "type": "text"}]
        result = _resolve_modal_edit_label(None, fields)
        assert result == "Edit Fields"
        assert len(result) <= 45

    def test_an_explicit_override_is_left_alone(self):
        from cascadeui.views.patterns.form import _resolve_modal_edit_label

        fields = [{"id": "n", "label": "A" * 60, "type": "text"}]
        assert _resolve_modal_edit_label("Custom", fields) == "Custom"


# // ========================================( Option keys )======================================== // #


class TestAnOptionKeyIsChecked:
    """A misspelled option key was read as absent: ``"valeu"`` sent the
    option's label as its value, so the submitted value never matched."""

    @pytest.mark.parametrize("cls, count", [(CheckboxGroup, 1), (RadioGroup, 2)])
    def test_a_misspelled_key_is_refused(self, cls, count):
        good = [{"label": f"L{i}", "value": f"v{i}"} for i in range(count)]
        with pytest.raises(TypeError, match=r"options\[0\] has the key 'valeu'"):
            cls(label="Pick", options=[{"label": "Red", "valeu": "r"}, *good])

    @pytest.mark.parametrize("cls", [CheckboxGroup, RadioGroup])
    def test_every_key_it_reads_is_taken(self, cls):
        options = [
            {"label": "Red", "value": "r", "description": "warm", "default": False},
            {"label": "Blue", "value": "b"},
        ]
        assert [o.value for o in cls(label="Pick", options=options).options] == ["r", "b"]


# // ========================================( Modal.wait() and the click turn )======================================== // #


class TestModalWaitGivesUpTheClickTurn:
    """A callback awaiting a library modal's ``wait()`` lets other clicks on its view run.

    Discord sends nothing when a person closes a dialog, so a dismissed
    modal's ``wait()`` never returns, and holding the view's click turn
    through it stopped every later click on the view, for everyone.
    """

    @staticmethod
    async def _waits(view, interaction):
        view.modal = Modal(title="Name", inputs=[TextInput(label="Name")])
        await view.open_modal(interaction, view.modal)
        await view.modal.wait()
        view.events.append(("edit done", view._interaction_lock.locked()))

    @staticmethod
    async def _waits_with_a_quiet_refresh(view, interaction):
        async def refresh_only(submission, values):
            await view.refresh()

        view.modal = Modal(title="Name", inputs=[TextInput(label="Name")], callback=refresh_only)
        await view.open_modal(interaction, view.modal)
        await view.modal.wait()
        view.events.append(("edit done", view._interaction_lock.locked()))

    @staticmethod
    async def _waits_in_a_task(view, interaction):
        view.modal = Modal(title="Name", inputs=[TextInput(label="Name")])
        await view.open_modal(interaction, view.modal)
        view.waiter = asyncio.ensure_future(view.modal.wait())
        await view.release.wait()
        view.events.append("edit done")

    async def _sent(self, edit, *, hold_count=False):
        class Panel(StatefulLayoutView):
            owner_only = False
            auto_defer_delay = 0.05

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.events, self.release, self.modal = [], asyncio.Event(), None
                self.add_item(TextDisplay("panel"))
                self.edit = StatefulButton(label="Edit", custom_id="edit", callback=self.on_edit)
                self.count = StatefulButton(
                    label="Count", custom_id="count", callback=self.on_count
                )
                self.add_item(ActionRow(self.edit, self.count))

            async def on_edit(self, interaction):
                await edit(self, interaction)

            async def on_count(self, interaction):
                self.events.append(("count", interaction.user.id))
                if hold_count:
                    await self.release.wait()

        view = Panel(interaction=make_interaction(user_id=1))
        await view.send()
        return view

    @staticmethod
    def _click(view, item, user):
        interaction = make_interaction(user_id=user, message=view._message)
        return interaction, asyncio.ensure_future(view._scheduled_task(item, interaction))

    @staticmethod
    async def _given_up(view, interaction):
        await until(
            lambda: interaction.response.send_modal.await_count == 1
            and not view._interaction_lock.locked()
        )

    async def test_release_turn_lets_another_click_run_and_takes_the_turn_back(self):
        async def edit(view, interaction):
            async with view.release_turn():
                await view.release.wait()
            view.events.append(("edit done", view._interaction_lock.locked()))

        view = await self._sent(edit)
        _, first = self._click(view, view.edit, 1)
        await until(lambda: not view._interaction_lock.locked() and view._paused_turns)
        _, second = self._click(view, view.count, 2)
        await until(lambda: ("count", 2) in view.events)

        assert not first.done()
        view.release.set()
        await asyncio.gather(first, second)
        assert view.events == [("count", 2), ("edit done", True)]
        assert not view._paused_turns and not view._interaction_lock.locked()

    async def test_release_turn_outside_a_click_does_nothing(self, caplog):
        """Code no click started (a command, a task of its own) neither releases
        a click's turn nor is warned about, as a task the click started is."""

        async def edit(view, interaction):
            await view.release.wait()

        view = await self._sent(edit)
        async with view.release_turn():
            locked_inside = view._interaction_lock.locked()

        _, first = self._click(view, view.edit, 1)
        await until(lambda: view._active_turn is not None)
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            async with view.release_turn():
                held_by_the_click = view._interaction_lock.locked()
        view.release.set()
        await first

        assert locked_inside is False and held_by_the_click is True
        assert [r for r in caplog.records if r.name.startswith("cascadeui")] == []

    async def test_a_nested_release_turn_does_nothing_inside(self):
        async def edit(view, interaction):
            async with view.release_turn():
                async with view.release_turn():
                    view.events.append(("inner", view._interaction_lock.locked()))
                view.events.append(("between", view._interaction_lock.locked()))
            view.events.append(("after", view._interaction_lock.locked()))

        view = await self._sent(edit)
        _, first = self._click(view, view.edit, 1)
        await first

        assert view.events == [("inner", False), ("between", False), ("after", True)]

    async def test_a_release_in_a_task_the_click_started_keeps_the_turn_and_warns(self, caplog):
        async def edit(view, interaction):
            async def helper():
                async with view.release_turn():
                    await view.release.wait()

            await asyncio.gather(helper())

        view = await self._sent(edit)
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            _, first = self._click(view, view.edit, 1)
            await until(lambda: view._active_turn is not None)
            _, second = self._click(view, view.count, 2)
            for _ in range(20):
                await asyncio.sleep(0)
            assert ("count", 2) not in view.events
            view.release.set()
            await asyncio.gather(first, second)

        kept = [r for r in caplog.records if "keeps its turn" in r.getMessage()]
        assert len(kept) == 1 and "release_turn()" in kept[0].getMessage()

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="before 3.12 wait_for runs its argument in a task of its own, which keeps the turn",
    )
    async def test_a_timeout_around_a_modal_wait_resumes_holding_the_turn(self):
        """A timeout around the modal's wait resumed the callback with the turn given up,
        beside any other click."""

        async def edit(view, interaction):
            view.modal = Modal(title="Name", inputs=[TextInput(label="Name")])
            await view.open_modal(interaction, view.modal)
            try:
                await asyncio.wait_for(view.modal.wait(), 0.1)
            except asyncio.TimeoutError:
                view.events.append(("timed out", view._interaction_lock.locked()))

        view = await self._sent(edit)
        _, first = self._click(view, view.edit, 1)
        await first

        assert view.events == [("timed out", True)]
        assert not view._paused_turns

    async def test_a_click_waiting_long_for_its_turn_names_the_click_holding_it(
        self, caplog, monkeypatch
    ):
        from cascadeui.views import _interaction

        monkeypatch.setattr(_interaction, "_TURN_WAIT_WARN_SECONDS", 0.05)
        monkeypatch.setattr(_interaction, "_TURN_WAIT_WARNED", set())

        async def edit(view, interaction):
            await view.release.wait()

        view = await self._sent(edit)
        with caplog.at_level(logging.WARNING, logger="cascadeui"):
            _, first = self._click(view, view.edit, 1)
            await until(lambda: view._active_turn is not None)
            _, second = self._click(view, view.count, 2)
            await until(lambda: any("waited" in r.getMessage() for r in caplog.records))
            view.release.set()
            await asyncio.gather(first, second)

        [record] = [r for r in caplog.records if "waited" in r.getMessage()]
        assert "'Edit'" in record.getMessage() and "release_turn()" in record.getMessage()

    async def test_a_click_that_gets_its_turn_in_time_logs_nothing(self, monkeypatch):
        """The warning for a click kept waiting is a timer armed while it waits;
        one left armed after the click got its turn would warn later about a
        wait that ended. Read on the timer itself, so no machine is too slow."""
        from cascadeui.views import _interaction

        loop = asyncio.get_running_loop()
        timers = []
        call_later = loop.call_later

        def recording(delay, callback, *args, **kwargs):
            handle = call_later(delay, callback, *args, **kwargs)
            if callback is _interaction._warn_turn_waited:
                timers.append(handle)
            return handle

        monkeypatch.setattr(loop, "call_later", recording)
        release = asyncio.Event()

        async def edit(view, interaction):
            await release.wait()

        view = await self._sent(edit)
        _, first = self._click(view, view.edit, 1)
        _, second = self._click(view, view.count, 2)
        await until(lambda: timers)
        release.set()
        await asyncio.gather(first, second)

        assert len(timers) == 1 and timers[0].cancelled()

    async def test_another_click_runs_while_a_callback_waits_on_a_modal(self):
        view = await self._sent(self._waits)
        opening, first = self._click(view, view.edit, 1)
        await until(lambda: opening.response.send_modal.await_count == 1)
        _, second = self._click(view, view.count, 2)

        await until(lambda: ("count", 2) in view.events)

        assert not first.done()
        view.modal.stop()
        await asyncio.gather(first, second)
        assert view.events == [("count", 2), ("edit done", True)]

    async def test_a_dismissed_dialog_stops_counting_as_paused_when_its_click_expires(self):
        """Past the opening click's fifteen minutes its code can answer nothing."""
        import datetime

        view = await self._sent(self._waits)
        opening = make_interaction(user_id=1, message=view._message)
        opening.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=899.8)
        first = asyncio.ensure_future(view._scheduled_task(view.edit, opening))
        await self._given_up(view, opening)
        assert len(view._paused_turns) == 1
        try:
            await until(lambda: not view._paused_turns, timeout=3)
            assert not first.done()
        finally:
            view.modal.stop()
            await first

    async def test_a_click_that_retimes_the_view_leaves_the_dialogs_expiry(self):
        """Each click re-timing a Continue cancels the view's timers; the expiry is not one."""
        import datetime

        view = await self._sent(self._waits)
        opening = make_interaction(user_id=1, message=view._message)
        opening.created_at = discord.utils.utcnow() - datetime.timedelta(seconds=899.8)
        first = asyncio.ensure_future(view._scheduled_task(view.edit, opening))
        await self._given_up(view, opening)
        view.task_manager._cancel_timers(view.id)
        try:
            await until(lambda: not view._paused_turns, timeout=3)
        finally:
            view.modal.stop()
            await first

    async def test_a_dialog_the_person_replaced_stops_counting_as_paused(self):
        """Opening another dialog closes the first, so its click no longer holds answers back."""
        from cascadeui.utils.responses import _note_modal_shown

        view = await self._sent(self._waits)
        opening, first = self._click(view, view.edit, 1)
        await self._given_up(view, opening)
        assert len(view._paused_turns) == 1

        _note_modal_shown(Modal(title="Other", inputs=[TextInput(label="Other")]), 1)

        try:
            assert view._paused_turns == set()
            assert not first.done()
        finally:
            view.modal.stop()
            await first

    async def test_the_code_after_wait_takes_its_turn_after_a_click_running(self):
        view = await self._sent(self._waits, hold_count=True)
        opening, first = self._click(view, view.edit, 1)
        await self._given_up(view, opening)
        _, second = self._click(view, view.count, 2)
        await until(lambda: ("count", 2) in view.events)

        view.modal.stop()
        for _ in range(20):
            await asyncio.sleep(0)
        assert view.events == [("count", 2)]
        view.release.set()
        await asyncio.gather(first, second)

        assert view.events == [("count", 2), ("edit done", True)]

    async def test_a_wait_cancelled_while_given_up_waits_for_the_turn_back(self):
        """A cancel takes the turn back, as asyncio.Condition.wait() does, so a
        timeout around the wait resumes the callback holding it. A second cancel
        ends that wait, and its exit releases nothing: the lock is the other click's."""
        view = await self._sent(self._waits, hold_count=True)
        opening, first = self._click(view, view.edit, 1)
        await self._given_up(view, opening)
        _, second = self._click(view, view.count, 2)
        await until(lambda: ("count", 2) in view.events)

        first.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        assert not first.done()

        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

        assert view._interaction_lock.locked()
        view.release.set()
        await second
        assert not view._interaction_lock.locked() and view._active_turn is None
        _, third = self._click(view, view.count, 3)
        await third
        assert ("count", 3) in view.events

    async def test_a_submission_sends_no_skipped_render_while_its_opener_waits(self):
        """The opener's callback is paused, not finished, so the render its
        submission skipped is not sent under it, as while it held the turn."""
        view = await self._sent(self._waits_with_a_quiet_refresh)
        opening, first = self._click(view, view.edit, 1)
        await self._given_up(view, opening)
        submit = make_interaction(user_id=1, message=view._message)
        submit.type = discord.InteractionType.modal_submit

        await view.modal.submit(submit, {"Name": "Ada"})
        view.modal.stop()
        await first

        submit.response.edit_message.assert_not_awaited()
        assert view.events == [("edit done", True)]

    async def test_a_wait_in_a_task_the_callback_started_keeps_the_turn(self):
        """The click's own code is still running, so its turn is not given up."""
        view = await self._sent(self._waits_in_a_task)
        _, first = self._click(view, view.edit, 1)
        await until(lambda: hasattr(view, "waiter"))
        _, second = self._click(view, view.count, 2)

        for _ in range(20):
            await asyncio.sleep(0)
        assert ("count", 2) not in view.events

        view.release.set()
        view.modal.stop()
        await asyncio.gather(first, second, view.waiter)
        assert view.events == ["edit done", ("count", 2)]


class TestADefaultOutsideItsLengthBounds:
    """Discord refused a modal whose text input's prefilled text was longer than max_length,
    or shorter than min_length, when it opened. An empty default is not sent at all."""

    def test_a_default_longer_than_max_length_is_refused(self):
        with pytest.raises(ValueError, match="8 characters, longer than max_length=5"):
            TextInput("Name", default="abcdefgh", max_length=5)

    def test_a_default_shorter_than_min_length_is_refused(self):
        with pytest.raises(ValueError, match="2 characters, shorter than min_length=5"):
            TextInput("Name", default="ab", min_length=5)

    def test_one_character_is_counted_in_the_singular(self):
        with pytest.raises(ValueError, match="default is 1 character, shorter than min_length=3"):
            TextInput("Name", default="a", min_length=3)

    def test_an_empty_default_passes(self):
        TextInput("Name", default="", min_length=5)

    def test_a_default_within_the_bounds_passes(self):
        TextInput("Name", default="abcde", min_length=5, max_length=5)

    async def test_a_raw_input_is_refused_before_the_modal_opens(self):
        from cascadeui.utils.responses import open_modal_safe

        modal = discord.ui.Modal(title="Raw")
        modal.add_item(discord.ui.TextInput(label="Name", max_length=5, default="abcdefgh"))
        interaction = stub_interaction()
        with pytest.raises(ValueError, match="longer than max_length=5"):
            await open_modal_safe(interaction, modal)
        assert interaction.modals == []


class TestARawModalSelectOptionEmoji:
    """A select in a modal sends its options' emoji as a message's select does."""

    async def test_a_word_emoji_is_refused_before_the_modal_opens(self):
        from cascadeui.utils.responses import open_modal_safe

        select = discord.ui.Select(
            options=[discord.SelectOption(label="Red", value="r", emoji="fire")]
        )
        modal = discord.ui.Modal(title="Raw")
        modal.add_item(discord.ui.Label(text="Pick", component=select))
        interaction = stub_interaction()
        with pytest.raises(ValueError, match="emoji 'fire' is a word"):
            await open_modal_safe(interaction, modal)
        assert interaction.modals == []


class TestARawModalWithANonStrCustomId:
    """discord.py files a modal under its custom_id and looks a submission up by Discord's
    string, so a modal given an int opened and its submission never arrived."""

    async def test_open_modal_refuses_it_before_it_opens(self):
        from cascadeui.utils.responses import open_modal_safe

        modal = discord.ui.Modal(title="Raw", custom_id=5)
        modal.add_item(discord.ui.TextInput(label="Name"))
        interaction = stub_interaction()
        with pytest.raises(TypeError, match="custom_id must be a str, got int"):
            await open_modal_safe(interaction, modal)
        assert interaction.modals == []


class TestAModalAnsweringAModal:
    """Discord accepts a modal opened in answer to a modal's submission (both open)."""

    async def test_open_modal_opens_one_from_a_submission_with_no_message(self):
        from cascadeui.utils.responses import open_modal_safe

        interaction = stub_interaction()
        assert interaction.type is discord.InteractionType.modal_submit
        assert interaction.message is None
        second = discord.ui.Modal(title="Second")
        second.add_item(discord.ui.TextInput(label="More"))
        assert await open_modal_safe(interaction, second) is True
        assert interaction.modals == [second]

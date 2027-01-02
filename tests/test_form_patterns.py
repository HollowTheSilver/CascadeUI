"""Tests for FormView and FormLayoutView native ``"text"`` field support.

FormView and FormLayoutView render ``"text"`` fields through a grouped
"Edit Text Fields" button that opens a
single :class:`cascadeui.Modal`. Tests here exercise the construction-time
5-text-field ceiling, the smart singular/plural label default, the modal
round-trip (values wiring through ``form.values``), and the rebuild path
on V2.
"""

import asyncio
import contextlib
import logging
import re
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import ActionRow
from helpers import make_interaction as _make_interaction
from helpers import until

from cascadeui.components.base import StatefulButton, StatefulSelect
from cascadeui.components.inputs import Modal as CascadeModal
from cascadeui.state.store import _CURRENT_INTERACTION
from cascadeui.testing import stub_interaction, visible_text
from cascadeui.validation import ValidationResult, min_length, regex
from cascadeui.views.patterns.form import (
    MAX_TEXT_FIELDS,
    FormLayoutView,
    FormView,
    _as_typed,
    _build_form_modal,
    _parse_field_value,
    _prefill_text,
    _resolve_modal_edit_label,
)


def _modal_text_inputs(modal):
    """Return the ``discord.ui.TextInput`` items inside a Modal.

    Walks the modal's children, unwrapping ``ui.Label`` to reach the
    inner input, and returns the TextInput instances in declaration
    order.
    """
    out = []
    for child in modal.children:
        inner = child.component if isinstance(child, discord.ui.Label) else child
        if isinstance(inner, discord.ui.TextInput):
            out.append(inner)
    return out


def _option_button(view, field_id, label):
    """The button a V2 form draws for one option of a select shown as buttons."""
    for item in view.walk_children():
        custom_id = getattr(item, "custom_id", None) or ""
        if (
            isinstance(item, discord.ui.Button)
            and custom_id.startswith(f"form:pick_{field_id}:")
            and item.label == label
        ):
            return item
    raise AssertionError(f"no {label!r} button for field {field_id!r}")


def _toggle(view, field_id):
    """A V2 form's one button for a boolean field, on a form too big for a Yes and a No."""
    for item in view.walk_children():
        if isinstance(item, discord.ui.Button) and item.custom_id == f"form:toggle:{field_id}":
            return item
    raise AssertionError(f"no toggle for field {field_id!r}")


def _is_edit_id(custom_id):
    """Whether ``custom_id`` is a form Edit button's: the published one, or a later group's."""
    return custom_id == "form_edit_text" or (custom_id or "").startswith("form:edit:")


def _card_texts(view):
    """Every TextDisplay's content in each top-level card, sections included."""
    from discord.ui import Container, TextDisplay

    return [
        [c.content for c in item.walk_children() if isinstance(c, TextDisplay)]
        for item in view.children
        if isinstance(item, Container)
    ]


# // ========================================( _resolve_modal_edit_label )======================================== // #


class TestResolveTextEditLabel:
    """Text edit button label resolves from override, single-field default, or generic fallback."""

    def test_override_wins(self):
        fields = [{"id": "u", "type": "text", "label": "Username"}]
        assert _resolve_modal_edit_label("Custom", fields) == "Custom"

    def test_singular_default_uses_field_label(self):
        fields = [{"id": "u", "type": "text", "label": "Username"}]
        assert _resolve_modal_edit_label(None, fields) == "Edit Username"

    def test_singular_falls_back_to_id(self):
        fields = [{"id": "email", "type": "text"}]
        assert _resolve_modal_edit_label(None, fields) == "Edit email"

    def test_plural_default(self):
        fields = [
            {"id": "u", "type": "text", "label": "Username"},
            {"id": "e", "type": "text", "label": "Email"},
        ]
        assert _resolve_modal_edit_label(None, fields) == "Edit Text Fields"


# // ========================================( 5-text-field ceiling )======================================== // #


class TestTextFieldCeiling:
    """FormView and FormLayoutView enforce the 5-text-field modal limit."""

    def _make_text_fields(self, n):
        return [{"id": f"f{i}", "type": "text", "label": f"F{i}"} for i in range(n)]

    def test_formview_allows_five_text_fields(self):
        interaction = _make_interaction()
        view = FormView(interaction=interaction, fields=self._make_text_fields(5))
        assert len(view.fields) == 5

    def test_formview_rejects_six_text_fields(self):
        interaction = _make_interaction()
        with pytest.raises(ValueError, match="FormView"):
            FormView(interaction=interaction, fields=self._make_text_fields(6))

    def test_formlayoutview_allows_five_text_fields(self):
        interaction = _make_interaction()
        view = FormLayoutView(interaction=interaction, fields=self._make_text_fields(5))
        assert len(view.fields) == 5

    def test_formlayoutview_rejects_six_text_fields(self):
        interaction = _make_interaction()
        with pytest.raises(ValueError, match="FormLayoutView"):
            FormLayoutView(interaction=interaction, fields=self._make_text_fields(6))

    def test_error_names_count_and_limit(self):
        interaction = _make_interaction()
        with pytest.raises(ValueError, match=str(MAX_TEXT_FIELDS)):
            FormView(interaction=interaction, fields=self._make_text_fields(7))

    def _two_groups(self, per_group, label=None):
        return [
            {"id": f"{g}{i}", "type": "text", "label": label or f"{g}{i}", "group": g}
            for g in ("A", "B")
            for i in range(per_group)
        ]

    async def test_formlayoutview_counts_five_per_group(self):
        """Each group's Edit opens only that group's fields, so six across two groups fit."""
        view = FormLayoutView(interaction=_make_interaction(), fields=self._two_groups(3))
        edits = [
            b
            for b in view.walk_children()
            if isinstance(b, discord.ui.Button) and b.label == "Edit"
        ]
        assert len(edits) == 2
        for edit in edits:
            interaction = _make_interaction(user_id=view.user_id)
            await edit.callback(interaction)
            modal = interaction.response.send_modal.call_args.args[0]
            assert len(_modal_text_inputs(modal)) == 3

    def test_formview_counts_every_typed_field(self):
        """A FormView opens one modal, so the same six fields raise there."""
        with pytest.raises(ValueError, match="6 typed fields"):
            FormView(interaction=_make_interaction(), fields=self._two_groups(3))

    def test_formlayoutview_refuses_six_in_one_group_naming_it(self):
        fields = self._two_groups(3) + [
            {"id": f"C{i}", "type": "text", "label": f"C{i}", "group": "C"} for i in range(6)
        ]
        with pytest.raises(ValueError, match="6 typed fields .* in group 'C'"):
            FormLayoutView(interaction=_make_interaction(), fields=fields)

    def test_one_label_in_two_groups_is_two_dialogs(self):
        """The one-label rule holds per modal: a label repeated in another group builds."""
        fields = [
            {"id": "a", "type": "text", "label": "Name", "group": "Player"},
            {"id": "b", "type": "text", "label": "Name", "group": "Coach"},
        ]
        FormLayoutView(interaction=_make_interaction(), fields=fields)
        with pytest.raises(ValueError, match="two modal fields with the label 'Name'"):
            FormView(interaction=_make_interaction(), fields=fields)

    def test_fields_in_modal_still_counts_the_whole_form(self):
        InModal = type("InModal", (FormLayoutView,), {"fields_in_modal": True})
        with pytest.raises(ValueError, match="fields_in_modal"):
            InModal(interaction=_make_interaction(), fields=self._two_groups(3))

    def test_v1_non_modal_fields_past_the_row_budget_raise(self):
        # Four selects plus two booleans need six action rows; a V1 form has
        # five. The overflow field used to vanish silently; it now raises.
        opts = [{"label": "A", "value": "a"}]
        fields = [
            {"id": f"s{i}", "type": "select", "label": f"S{i}", "options": opts} for i in range(4)
        ] + [
            {"id": "b1", "type": "boolean", "label": "B1"},
            {"id": "b2", "type": "boolean", "label": "B2"},
        ]
        with pytest.raises(ValueError, match="does not fit"):
            FormView(interaction=_make_interaction(), fields=fields)

    @pytest.mark.parametrize("text_first", [False, True], ids=["text_last", "text_first"])
    def test_v1_field_order_does_not_decide_whether_a_form_fits(self, text_first):
        # Five boolean rows leave room beside the last for the Edit and Submit
        # buttons. The budget was checked before each field, text ones
        # included, so listing the text field last refused a form that fit.
        booleans = [{"id": f"b{i}", "type": "boolean", "label": f"B{i}"} for i in range(5)]
        text = [{"id": "t", "type": "text", "label": "T"}]
        fields = text + booleans if text_first else booleans + text

        view = FormView(interaction=_make_interaction(), fields=fields)

        last_row = [c.custom_id for c in view.children if c.row == 4]
        assert last_row == ["form_b4_yes", "form_b4_no", "form_edit_text", "form_submit"]

    def test_v1_selects_filling_every_row_name_the_button_that_does_not_fit(self):
        # A select fills its row, so five of them leave Submit nowhere to go.
        # That surfaced as discord.py's "item would not fit at row 4".
        opts = [{"label": "A", "value": "a"}]
        fields = [
            {"id": f"s{i}", "type": "select", "label": f"S{i}", "options": opts} for i in range(5)
        ]
        with pytest.raises(ValueError, match="FormView's Submit button does not fit"):
            FormView(interaction=_make_interaction(), fields=fields)

    @pytest.mark.parametrize("form_cls", [FormView, FormLayoutView], ids=lambda c: c.__name__)
    def test_duplicate_modal_labels_rejected_at_construction(self, form_cls):
        # The edit modal refuses two inputs with one label at modal-open (the
        # Edit button's first click), so the form refuses them at
        # construction, naming both fields.
        with pytest.raises(ValueError, match="with the label 'Address': 'home' and 'work'"):
            form_cls(
                interaction=_make_interaction(),
                fields=[
                    {"id": "home", "type": "text", "label": "Address"},
                    {"id": "work", "type": "text", "label": "Address"},
                ],
            )

    @pytest.mark.parametrize("form_cls", [FormView, FormLayoutView], ids=lambda c: c.__name__)
    async def test_modal_fields_labelled_in_another_script_are_edited(self, form_cls):
        # Both labels keep no ASCII letters, so both derived the same input id
        # and the form refused them at construction.
        view = form_cls(
            interaction=_make_interaction(),
            fields=[
                {"id": "name", "type": "text", "label": "名前"},
                {"id": "age", "type": "integer", "label": "年齢"},
            ],
        )
        modal = _build_form_modal(view, "Edit")
        assert await modal.submit(_make_interaction(), {"名前": "Aiko", "年齢": "30"}) is True
        assert view.values == {"name": "Aiko", "age": 30}


# // ========================================( FormView text button rendering )======================================== // #


class TestFormViewTextButton:
    """V1 FormView text edit button presence and absence based on field types."""

    def _find_text_button(self, view):
        for item in view.children:
            if (
                isinstance(item, StatefulButton)
                and getattr(item, "custom_id", None) == "form_edit_text"
            ):
                return item
        return None

    def test_no_text_fields_no_button(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "x", "type": "boolean", "label": "X"}],
        )
        assert self._find_text_button(view) is None

    def test_text_field_emits_grouped_button(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        button = self._find_text_button(view)
        assert button is not None
        # Smart default: exactly one text field -> "Edit <label>"
        assert button.label == "Edit Username"

    def test_plural_label_for_multiple_text_fields(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "u", "type": "text", "label": "Username"},
                {"id": "e", "type": "text", "label": "Email"},
            ],
        )
        button = self._find_text_button(view)
        assert button.label == "Edit Text Fields"

    def test_class_attribute_override_wins(self):
        class Custom(FormView):
            text_edit_button_label = "Fill Form"
            text_edit_button_style = discord.ButtonStyle.primary

        view = Custom(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        button = self._find_text_button(view)
        assert button.label == "Fill Form"
        assert button.style == discord.ButtonStyle.primary

    def test_submit_button_still_present(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        custom_ids = [getattr(c, "custom_id", None) for c in view.children]
        assert "form_submit" in custom_ids
        assert "form_edit_text" in custom_ids


# // ========================================( FormLayoutView text button rendering )======================================== // #


class TestFormLayoutViewTextButton:
    """V2 FormLayoutView text edit button presence and absence based on field types."""

    def _find_text_button(self, view):
        for item in view.walk_children():
            if isinstance(item, StatefulButton) and _is_edit_id(getattr(item, "custom_id", None)):
                return item
        return None

    def test_text_field_emits_an_edit_button_beside_its_answers(self):
        from discord.ui import Section

        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        button = self._find_text_button(view)
        assert button is not None
        assert button.label == "Edit"
        # The button is the accessory of the section showing the answers.
        sections = [c for c in view.walk_children() if isinstance(c, Section)]
        assert any(s.accessory is button for s in sections)
        assert "**Username**\n> -# Not set" in _card_texts(view)[0]

    def test_no_text_fields_no_button(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "x", "type": "boolean", "label": "X"}],
        )
        assert self._find_text_button(view) is None


# // ========================================( _build_form_modal round-trip )======================================== // #


class TestBuildTextModal:
    """_build_form_modal generates a modal with one TextInput per text field."""

    def test_modal_contains_one_input_per_text_field(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "u", "type": "text", "label": "Username"},
                {"id": "e", "type": "text", "label": "Email"},
                {"id": "keep", "type": "boolean", "label": "Keep"},
            ],
        )
        modal = _build_form_modal(view, "Edit Text Fields")
        assert isinstance(modal, CascadeModal)
        # One discord TextInput per declared "text" field
        text_inputs = _modal_text_inputs(modal)
        assert len(text_inputs) == 2

    def test_modal_view_id_wired_to_form(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        modal = _build_form_modal(view, "Edit")
        assert modal.view_id == view.id

    def test_modal_preserves_current_values_as_defaults(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        view.values["u"] = "existing_user"
        modal = _build_form_modal(view, "Edit")
        text_inputs = _modal_text_inputs(modal)
        assert text_inputs[0].default == "existing_user"

    def test_modal_input_shows_the_field_default(self):
        """A field ``default`` is seeded into ``form.values`` at construction,
        and the modal renders it as the input's default.
        """
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "u",
                    "type": "text",
                    "label": "Username",
                    "default": "seeded_user",
                }
            ],
        )
        assert view.values["u"] == "seeded_user"  # seeded at construction
        modal = _build_form_modal(view, "Edit")
        text_inputs = _modal_text_inputs(modal)
        assert text_inputs[0].default == "seeded_user"

    def test_modal_default_is_none_when_neither_value_nor_default_set(self):
        """Both ``form.values[field_id]`` and ``field["default"]`` absent →
        the modal input's ``default`` is ``None`` (not the string ``"None"``).
        """
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        modal = _build_form_modal(view, "Edit")
        text_inputs = _modal_text_inputs(modal)
        assert text_inputs[0].default is None

    def test_modal_does_not_carry_validators(self):
        """Validators are handled by the callback, not the Modal layer.

        Submitted values are written to form.values before validation
        runs -- if the Modal rejected on failure, the callback would
        never fire and values would be lost.
        """
        v = min_length(3)
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "u",
                    "type": "text",
                    "label": "Username",
                    "validators": [v],
                }
            ],
        )
        modal = _build_form_modal(view, "Edit")
        # Modal.validators should be empty: validation lives in the callback.
        assert modal.validators == {}

    async def test_on_modal_submit_writes_values_back(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        modal = _build_form_modal(view, "Edit")

        # Stub the refresh path: unit test, no real discord message.
        async def _noop():
            pass

        view._update_form_display = _noop

        # The form callback now reads values directly off the TextInput
        # instances, which would normally be populated by Modal.on_submit.
        # Stamp the expected value onto the wrapped instance, then invoke.
        wrapped_input = next(iter(modal.inputs.values()))
        wrapped_input.value = "new_user"

        interaction = _make_interaction()
        await modal.user_callback(interaction, {})
        assert view.values["u"] == "new_user"

    async def test_values_preserved_on_validation_failure(self):
        """When a text field validator rejects, submitted values stay in form.values.

        This is the core regression test for the "text fields cleared on
        validation failure" bug. Previously, validators lived on the Modal
        layer -- failure caused an early return before the callback fired,
        so form.values was never updated and the next modal open reset all
        inputs. The inline-error flow surfaces the rejection
        on ``_field_errors`` instead of an ephemeral message.
        """
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "u",
                    "type": "text",
                    "label": "Username",
                    "validators": [min_length(10)],  # will fail for "abc"
                }
            ],
        )
        modal = _build_form_modal(view, "Edit")

        view._update_form_display = AsyncMock()

        # Simulate the user typing "abc" (too short for min_length(10))
        wrapped_input = next(iter(modal.inputs.values()))
        wrapped_input.value = "abc"

        interaction = _make_interaction()
        await modal.user_callback(interaction, {})

        # Value should be written to form.values even though validation failed
        assert view.values["u"] == "abc"
        # Validation errors live on the form, not on an ephemeral response.
        assert "u" in view._field_errors
        assert any("10" in msg or "length" in msg.lower() for msg in view._field_errors["u"])
        interaction.response.send_message.assert_not_called()

    @pytest.mark.parametrize("form_cls", [FormView, FormLayoutView], ids=lambda c: c.__name__)
    async def test_clearing_an_optional_select_does_not_crash(self, form_cls):
        """An optional select (min_values=0) delivers an empty list when
        cleared, and the callback indexed it, so clearing a choice raised
        IndexError and the user saw 'This interaction failed'."""
        view = form_cls(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "color",
                    "type": "select",
                    "label": "Color",
                    "required": False,
                    # A description keeps the dropdown on V2, which shows a few
                    # undescribed options as buttons.
                    "options": [{"label": "Red", "value": "red", "description": "Warm"}],
                }
            ],
        )
        view._update_form_display = AsyncMock()
        select = next(c for c in view.walk_children() if isinstance(c, StatefulSelect))

        select._values = ["red"]
        await select.callback(_make_interaction())
        select._values = []  # the deselect-all gesture Discord allows
        await select.callback(_make_interaction())

        assert view.values["color"] is None

    async def test_parse_and_validator_errors_surface_together(self):
        """One submit reveals every mistake, across parse and validator errors.

        A parse error on one field used to short-circuit the whole submit, so
        validator errors on other fields stayed hidden until the parse error
        was fixed and the form resubmitted. The user met their mistakes one
        round at a time.
        """
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "age", "type": "integer", "label": "Age", "min_value": 18},
                {
                    "id": "email",
                    "type": "text",
                    "label": "Email",
                    "validators": [regex(r"^[^@]+@[^@]+\.[^@]+$", "Must be a valid email")],
                },
                {
                    "id": "password",
                    "type": "text",
                    "label": "Password",
                    "validators": [min_length(8, "At least 8 characters")],
                },
            ],
        )
        modal = _build_form_modal(view, "Register")
        view._update_form_display = AsyncMock()

        typed = {"Age": "5", "Email": "nope", "Password": "x"}  # all three wrong
        for wrapped in modal.inputs.values():
            wrapped.value = typed[wrapped.label]

        await modal.user_callback(_make_interaction(), {})

        # The integer range error and both validator errors are all present.
        assert set(view._field_errors) == {"age", "email", "password"}

    async def test_validators_skip_a_field_that_failed_to_parse(self):
        """A field that failed to parse holds its raw string, so its own
        validators must not run against it and mask the parse error."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "age",
                    "type": "integer",
                    "label": "Age",
                    "min_value": 18,
                    "validators": [min_length(2)],  # would see the raw string if it ran
                },
            ],
        )
        modal = _build_form_modal(view, "Register")
        view._update_form_display = AsyncMock()

        next(iter(modal.inputs.values())).value = "notanumber"
        await modal.user_callback(_make_interaction(), {})

        # Exactly one error, and it is the parse error. If the min_length(2)
        # validator had run against the raw string, a second error would join
        # it, or worse the raw string would slip past validation.
        assert len(view._field_errors["age"]) == 1
        assert "whole number" in view._field_errors["age"][0]

    async def test_modal_submit_preserves_a_non_modal_field_error(self):
        """A modal edit clears only the modal fields' errors. A select or
        boolean error is on a field the modal never touched, so it stays on
        screen instead of being wiped when a text field is fixed."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "country",
                    "type": "select",
                    "label": "Country",
                    "options": [{"label": "US", "value": "us"}],
                },
                {"id": "age", "type": "integer", "label": "Age", "min_value": 18},
                {
                    "id": "email",
                    "type": "text",
                    "label": "Email",
                    "validators": [regex(r"^[^@]+@[^@]+\.[^@]+$", "Must be a valid email")],
                },
            ],
        )
        view._update_form_display = AsyncMock()
        # A prior submit left an error on the non-modal select and on a text field.
        view._field_errors = {
            "country": ["Pick a valid country"],
            "email": ["Must be a valid email"],
        }

        modal = _build_form_modal(view, "Register")
        typed = {"Age": "5", "Email": "valid@example.com"}  # age still bad, email now valid
        for wrapped in modal.inputs.values():
            wrapped.value = typed[wrapped.label]
        await modal.user_callback(_make_interaction(), {})

        assert "country" in view._field_errors  # non-modal error preserved
        assert "email" not in view._field_errors  # fixed via the modal
        assert "age" in view._field_errors  # still out of range


class TestTheEditDialogReopensOnWhatWasTyped:
    """A parse can change an answer's text ("0042" stores 42), and Discord refuses a modal
    prefilled with text outside the input's length bounds, so every later Edit click failed."""

    PIN = {"id": "pin", "label": "PIN", "type": "integer", "min_length": 4, "max_length": 4}

    @staticmethod
    def _prefill(view):
        return next(iter(_build_form_modal(view, "Edit").inputs.values())).default

    @pytest.mark.parametrize("form_cls", [FormView, FormLayoutView], ids=lambda c: c.__name__)
    async def test_the_dialog_reopens_on_the_text_typed(self, form_cls):
        view = form_cls(interaction=_make_interaction(), fields=[dict(self.PIN)])
        assert await _build_form_modal(view, "Edit").submit(_make_interaction(), {"PIN": "0042"})
        assert view.values["pin"] == 42
        assert self._prefill(view) == "0042"

    def test_a_stored_value_that_no_longer_fits_opens_the_box_empty(self):
        """A value set from code has no typed text; its own text "42" is under min_length."""
        view = FormLayoutView(interaction=_make_interaction(), fields=[dict(self.PIN)])
        view.values["pin"] = 42
        assert self._prefill(view) is None

    async def test_typed_text_is_dropped_once_the_value_changes_elsewhere(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=[dict(self.PIN)])
        assert await _build_form_modal(view, "Edit").submit(_make_interaction(), {"PIN": "0042"})
        view.values["pin"] = 1234
        assert self._prefill(view) == "1234"

    async def test_the_typed_text_travels_across_a_pop(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=[dict(self.PIN)])
        assert await _build_form_modal(view, "Edit").submit(_make_interaction(), {"PIN": "0042"})
        restored = FormLayoutView(interaction=_make_interaction(), fields=[dict(self.PIN)])
        restored.restore_nav_state(view.get_nav_state())
        assert self._prefill(restored) == "0042"

    def test_a_value_past_discords_cap_opens_the_box_empty(self):
        """A field with no max_length of its own still has Discord's 4,000 characters."""
        bio = {"id": "bio", "label": "Bio", "type": "text"}
        view = FormLayoutView(interaction=_make_interaction(), fields=[bio])
        view.values["bio"] = "x" * 4001
        assert self._prefill(view) is None

    def test_a_value_that_fits_reopens_as_its_own_text(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=[dict(self.PIN)])
        view.values["pin"] = 1234
        assert self._prefill(view) == "1234"


# // ========================================( _open_text_modal wiring )======================================== // #


class TestOpenTextModal:
    """_open_text_modal routes through open_modal for both V1 and V2 forms."""

    async def test_formview_open_text_modal_calls_send_modal(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        interaction = _make_interaction()
        await view._open_text_modal(interaction)
        interaction.response.send_modal.assert_awaited_once()
        sent = interaction.response.send_modal.await_args.args[0]
        assert isinstance(sent, CascadeModal)

    async def test_formlayoutview_open_text_modal_calls_send_modal(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        interaction = _make_interaction()
        await view._open_text_modal(interaction)
        interaction.response.send_modal.assert_awaited_once()


# // ========================================( on_field_changed hook )======================================== // #


class TestOnFieldChangedHook:
    """on_field_changed fires on value transitions across every field type."""

    async def _find_select_callback(self, view, field_id):
        for child in view.walk_children() if hasattr(view, "walk_children") else view.children:
            if getattr(child, "custom_id", None) == f"form_{field_id}":
                return child.callback
        raise AssertionError(f"no select callback for {field_id}")

    async def _find_bool_callback(self, view, label):
        source = view.walk_children() if hasattr(view, "walk_children") else view.children
        for child in source:
            if isinstance(child, StatefulButton) and child.label == label:
                return child.callback
        raise AssertionError(f"no bool button with label {label}")

    def test_a_wrong_arity_is_refused_naming_the_field_id(self):
        """The hook receives the field's id, the name ``FormField(id=...)`` and
        ``values`` use; the refusal named it ``field_name``."""
        with pytest.raises(TypeError, match=r"\(field_id, old, new\)"):

            class _Wrong(FormLayoutView):
                async def on_field_changed(self, only_one):
                    pass

    async def test_select_change_fires_hook_on_v2(self):
        changes = []

        class TrackedForm(FormLayoutView):
            async def on_field_changed(self, field_name, old, new):
                changes.append((field_name, old, new))

        view = TrackedForm(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "color",
                    "type": "select",
                    "label": "Color",
                    "options": [
                        {"label": "Red", "value": "red"},
                        {"label": "Blue", "value": "blue"},
                    ],
                }
            ],
        )
        view._update_form_display = AsyncMock()

        # The user picks "Blue" from the row of option buttons.
        await _option_button(view, "color", "Blue").callback(_make_interaction())

        assert changes == [("color", None, "blue")]

    async def test_select_no_change_does_not_fire(self):
        """Repeat selection of the current value short-circuits the hook."""
        changes = []

        class TrackedForm(FormLayoutView):
            async def on_field_changed(self, field_name, old, new):
                changes.append((field_name, old, new))

        view = TrackedForm(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "color",
                    "type": "select",
                    "label": "Color",
                    "required": True,
                    "options": [{"label": "Red", "value": "red"}],
                }
            ],
        )
        view.values["color"] = "red"
        view._rebuild_display()
        view._update_form_display = AsyncMock()

        await _option_button(view, "color", "Red").callback(_make_interaction())

        assert changes == []
        assert view.values["color"] == "red"

    async def test_picking_the_picked_option_again_clears_an_optional_select(self):
        """As in Discord's own dropdown, where an optional select's pick can be
        taken back; a required one keeps it (the test above)."""
        changes = []

        class TrackedForm(FormLayoutView):
            async def on_field_changed(self, field_name, old, new):
                changes.append((field_name, old, new))

        view = TrackedForm(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "color",
                    "type": "select",
                    "label": "Color",
                    "options": [{"label": "Red", "value": "red"}],
                }
            ],
        )
        view.values["color"] = "red"
        view._rebuild_display()
        view._update_form_display = AsyncMock()

        await _option_button(view, "color", "Red").callback(_make_interaction())

        assert changes == [("color", "red", None)]
        assert view.values["color"] is None

    async def test_boolean_change_fires_hook(self):
        changes = []

        class TrackedForm(FormLayoutView):
            async def on_field_changed(self, field_name, old, new):
                changes.append((field_name, old, new))

        view = TrackedForm(
            interaction=_make_interaction(),
            fields=[{"id": "subscribe", "type": "boolean", "label": "Subscribe?"}],
        )
        view._update_form_display = AsyncMock()

        for label in ("Yes", "No", "No", "Yes"):
            await _option_button(view, "subscribe", label).callback(_make_interaction())
            view._rebuild_display()

        # No clicked again confirms it: cleared, a form starting at No submitted no answer.
        assert changes == [
            ("subscribe", None, True),
            ("subscribe", True, False),
            ("subscribe", False, True),
        ]

    async def test_modal_text_submit_fires_hook_per_changed_field(self):
        """Modal submit collects changes and fires the hook once per changed field."""
        changes = []

        class TrackedForm(FormView):
            async def on_field_changed(self, field_name, old, new):
                changes.append((field_name, old, new))

        view = TrackedForm(
            interaction=_make_interaction(),
            fields=[
                {"id": "u", "type": "text", "label": "Username"},
                {"id": "e", "type": "text", "label": "Email"},
            ],
        )
        view._update_form_display = AsyncMock()
        view.values["u"] = "old_user"  # prime existing value

        modal = _build_form_modal(view, "Edit Text Fields")

        # Stamp the text inputs with user submissions. ``_parse_field_value``
        # collapses empty / whitespace-only input to ``None`` so an untouched
        # field does not flip from ``None`` to ``""``.
        wrapped = list(modal.inputs.values())
        wrapped[0].value = "new_user"  # changed
        wrapped[1].value = ""  # stays None -- not a change

        interaction = _make_interaction()
        await modal.user_callback(interaction, {})

        assert changes == [("u", "old_user", "new_user")]

    async def test_modal_text_submit_skips_unchanged_field(self):
        """Fields whose modal value equals the current value do not fire the hook."""
        changes = []

        class TrackedForm(FormView):
            async def on_field_changed(self, field_name, old, new):
                changes.append((field_name, old, new))

        view = TrackedForm(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        view._update_form_display = AsyncMock()
        view.values["u"] = "stable"

        modal = _build_form_modal(view, "Edit")
        wrapped = next(iter(modal.inputs.values()))
        wrapped.value = "stable"  # identical

        await modal.user_callback(_make_interaction(), {})

        assert changes == []


# // ========================================( Inline validation errors )======================================== // #


class TestInlineValidationErrors:
    """Validator failure surfaces on the form, not an ephemeral.

    The V1 and V2 submit callbacks both set ``_field_errors`` /
    ``_form_error`` from ``_validate_form`` and re-render, so the user sees
    the error inline on the form body. Required and validator errors surface
    together. Clearing happens on any field-change gesture so the UI stays in
    sync with the latest input.
    """

    async def _find_submit_callback(self, view):
        source = view.walk_children() if hasattr(view, "walk_children") else view.children
        for child in source:
            if (
                isinstance(child, StatefulButton)
                and getattr(child, "custom_id", None) == "form_submit"
            ):
                return child.callback
        raise AssertionError("no submit button found")

    async def test_v1_submit_missing_required_populates_form_error(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "name", "type": "text", "label": "Name", "required": True}],
        )
        view._update_form_display = AsyncMock()
        submit_cb = await self._find_submit_callback(view)

        interaction = _make_interaction()
        await submit_cb(interaction)

        assert view._form_error is not None
        assert "Name" in view._form_error
        assert view._field_errors == {}
        # No ephemeral fallback; error state lives on the form.
        interaction.response.send_message.assert_not_called()
        view._update_form_display.assert_awaited()

    async def test_missing_required_and_bad_value_surface_together(self):
        """A blank required field and a validator failure elsewhere both show
        on one submit. The required-check used to return early, hiding the
        validator error until the missing field was filled and resubmitted.
        """
        from cascadeui.validation import regex

        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "age", "type": "integer", "label": "Age", "required": True},
                {
                    "id": "email",
                    "type": "text",
                    "label": "Email",
                    "required": True,
                    "validators": [regex(r"^[^@]+@[^@]+\.[^@]+$", "Must be a valid email")],
                },
            ],
        )
        view._update_form_display = AsyncMock()
        view.values = {"email": "notanemail"}  # age missing, email bad
        submit_cb = await self._find_submit_callback(view)

        await submit_cb(_make_interaction())

        # The required summary names the missing field...
        assert "Age" in view._form_error
        # ...and the validator error on the other field is present too.
        assert "email" in view._field_errors

    async def test_drafted_field_shows_specific_parse_error_not_missing(self):
        """A field the user entered that failed to parse surfaces its specific
        parse message on submit, matching the modal path. A typed integer's
        range lives in the parse layer, not a validators list, so before the
        draft was consulted the Submit path reported the field only as a
        generic missing-required summary, inconsistent with the modal.
        """
        from cascadeui.validation import regex

        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "age",
                    "type": "integer",
                    "label": "Age",
                    "required": True,
                    "min_value": 13,
                },
                {
                    "id": "email",
                    "type": "text",
                    "label": "Email",
                    "required": True,
                    "validators": [regex(r"^[^@]+@[^@]+\.[^@]+$", "Must be a valid email")],
                },
            ],
        )
        view._update_form_display = AsyncMock()
        # Age entered out of range: the modal drafts the raw string because
        # _parse_field_value rejects it to None. Email holds a bad value.
        view.values = {"email": "notanemail"}
        view._raw_drafts = {"age": "5"}
        submit_cb = await self._find_submit_callback(view)

        await submit_cb(_make_interaction())

        # Age surfaces as a field error with its specific range message, not
        # as the generic required-field summary.
        assert "age" in view._field_errors
        assert any("at least 13" in msg for msg in view._field_errors["age"])
        assert view._form_error is None
        # The other field's error still surfaces in the same submit.
        assert "email" in view._field_errors

    async def test_v1_submit_validator_failure_populates_field_errors(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "name",
                    "type": "text",
                    "label": "Name",
                    "required": True,
                    "validators": [min_length(10)],
                }
            ],
        )
        view.values["name"] = "abc"
        view._update_form_display = AsyncMock()
        submit_cb = await self._find_submit_callback(view)

        await submit_cb(_make_interaction())

        assert "name" in view._field_errors
        assert view._form_error is None

    async def test_v2_submit_validator_failure_populates_field_errors(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "name",
                    "type": "text",
                    "label": "Name",
                    "required": True,
                    "validators": [min_length(10)],
                }
            ],
        )
        view.values["name"] = "abc"
        view._update_form_display = AsyncMock()
        submit_cb = await self._find_submit_callback(view)

        await submit_cb(_make_interaction())

        assert "name" in view._field_errors
        assert view._form_error is None

    async def test_select_change_clears_field_errors(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "color",
                    "type": "select",
                    "label": "Color",
                    "options": [{"label": "Red", "value": "red"}],
                }
            ],
        )
        view._field_errors = {"color": ["stale"]}
        view._form_error = "stale form error"
        view._update_form_display = AsyncMock()

        await _option_button(view, "color", "Red").callback(_make_interaction())

        assert view._field_errors == {}
        assert view._form_error is None

    async def test_field_change_preserves_unrelated_field_errors(self):
        """Changing one field clears only its own error. Selecting a country
        used to wipe the still-accurate age and email messages; now an
        unrelated field's error stays on screen until that field changes or
        the next submit re-checks it."""
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "country",
                    "type": "select",
                    "label": "Country",
                    "options": [{"label": "US", "value": "us"}],
                },
                {"id": "age", "type": "integer", "label": "Age"},
                {"id": "email", "type": "text", "label": "Email"},
            ],
        )
        view._field_errors = {
            "age": ["Must be at least 13"],
            "email": ["Must be a valid email address"],
        }
        view._update_form_display = AsyncMock()

        await _option_button(view, "country", "US").callback(_make_interaction())

        assert "age" in view._field_errors  # unrelated errors survive the country change
        assert "email" in view._field_errors
        assert "country" not in view._field_errors

    async def test_boolean_change_clears_field_errors(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "flag", "type": "boolean", "label": "Flag"}],
        )
        view._field_errors = {"flag": ["stale"]}
        view._update_form_display = AsyncMock()

        yes_btn = next(
            c
            for c in view.children
            if isinstance(c, StatefulButton) and c.custom_id == "form_flag_yes"
        )
        await yes_btn.callback(_make_interaction())

        assert view._field_errors == {}

    async def test_modal_submit_clears_prior_errors_on_change(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        view._field_errors = {"u": ["stale"]}
        view._form_error = "stale"
        view._update_form_display = AsyncMock()
        modal = _build_form_modal(view, "Edit")

        wrapped = next(iter(modal.inputs.values()))
        wrapped.value = "fresh"

        await modal.user_callback(_make_interaction(), {})

        assert view._field_errors == {}
        assert view._form_error is None

    def test_clear_errors_resets_both_fields(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        view._field_errors = {"u": ["something"]}
        view._form_error = "also something"
        view._clear_errors()
        assert view._field_errors == {}
        assert view._form_error is None


# // ========================================( Field groups )======================================== // #


class TestFieldGroups:
    """The ``group`` field key collects consecutive runs, no merging.

    ``_iter_field_groups`` yields ``(group_name_or_None, [fields])``
    in declaration order. Reordering fields reorders groups; interleaved
    same-name groups render as separate runs so declaration order is the
    UI contract.
    """

    def test_no_groups_yields_single_none_run(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "a", "type": "boolean", "label": "A"},
                {"id": "b", "type": "boolean", "label": "B"},
            ],
        )
        runs = view._iter_field_groups()
        assert len(runs) == 1
        assert runs[0][0] is None
        assert [f["id"] for f in runs[0][1]] == ["a", "b"]
        assert view._has_field_groups() is False

    def test_consecutive_same_group_collects_into_one_run(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "a", "type": "boolean", "label": "A", "group": "Contact"},
                {"id": "b", "type": "boolean", "label": "B", "group": "Contact"},
            ],
        )
        runs = view._iter_field_groups()
        assert runs == [("Contact", [view.fields[0], view.fields[1]])]
        assert view._has_field_groups() is True

    def test_interleaved_groups_do_not_merge(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "a", "type": "boolean", "label": "A", "group": "X"},
                {"id": "b", "type": "boolean", "label": "B", "group": "Y"},
                {"id": "c", "type": "boolean", "label": "C", "group": "X"},
            ],
        )
        runs = view._iter_field_groups()
        names = [name for name, _ in runs]
        assert names == ["X", "Y", "X"]

    def test_ungrouped_fields_mix_with_grouped(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "a", "type": "boolean", "label": "A"},
                {"id": "b", "type": "boolean", "label": "B", "group": "Prefs"},
                {"id": "c", "type": "boolean", "label": "C", "group": "Prefs"},
                {"id": "d", "type": "boolean", "label": "D"},
            ],
        )
        runs = view._iter_field_groups()
        names = [name for name, _ in runs]
        assert names == [None, "Prefs", None]

    def test_v2_rebuild_heads_each_group_run_in_one_card(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {"id": "a", "type": "boolean", "label": "A", "group": "Account"},
                {"id": "b", "type": "boolean", "label": "B", "group": "Account"},
                {"id": "c", "type": "boolean", "label": "C", "group": "Notifications"},
            ],
        )
        cards = _card_texts(view)
        assert len(cards) == 1
        headings = [text for text in cards[0] if text.startswith("### ")]
        assert headings == ["### Account", "### Notifications"]

    async def test_v1_display_renders_group_headings(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "a", "type": "boolean", "label": "A", "group": "Account"},
                {"id": "b", "type": "boolean", "label": "B", "group": "Account"},
            ],
        )
        captured = {}

        async def fake_refresh(**kwargs):
            captured["embed"] = kwargs.get("embed")

        view.refresh = fake_refresh
        await view._update_form_display()

        embed = captured["embed"]
        assert embed is not None
        # The group name surfaces as a bold field heading.
        headings = [f.name for f in embed.fields]
        assert any("Account" in h for h in headings)


# // ========================================( _parse_field_value per type )======================================== // #


class TestParseFieldValue:
    """Typed-field parsing: text passthrough, int/float parsing, range clamps, date ISO round-trip."""

    def test_text_passthrough(self):
        parsed, err = _parse_field_value({"id": "x", "type": "text"}, "hello")
        assert parsed == "hello"
        assert err is None

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_float_rejects_non_finite(self, raw):
        # float() accepts these, and a NaN slips past min/max bounds and
        # serializes to invalid JSON, so the parse rejects them outright.
        parsed, err = _parse_field_value({"id": "x", "type": "float"}, raw)
        assert parsed is None
        assert err is not None

    def test_none_input_returns_none(self):
        parsed, err = _parse_field_value({"id": "x", "type": "integer"}, None)
        assert parsed is None
        assert err is None

    def test_empty_string_collapses_to_none(self):
        parsed, err = _parse_field_value({"id": "x", "type": "text"}, "   ")
        assert parsed is None
        assert err is None

    def test_integer_parses_digits(self):
        parsed, err = _parse_field_value({"id": "x", "type": "integer"}, "42")
        assert parsed == 42
        assert err is None

    def test_integer_rejects_non_numeric(self):
        parsed, err = _parse_field_value({"id": "x", "type": "integer"}, "abc")
        assert parsed is None
        assert err is not None
        assert "whole number" in err

    def test_integer_rejects_float_string(self):
        parsed, err = _parse_field_value({"id": "x", "type": "integer"}, "3.14")
        assert parsed is None
        assert err is not None

    def test_integer_min_value_clamps(self):
        field = {"id": "x", "type": "integer", "min_value": 10}
        parsed, err = _parse_field_value(field, "5")
        assert parsed is None
        assert "at least 10" in err

    def test_integer_max_value_clamps(self):
        field = {"id": "x", "type": "integer", "max_value": 100}
        parsed, err = _parse_field_value(field, "150")
        assert parsed is None
        assert "at most 100" in err

    def test_integer_within_range_passes(self):
        field = {"id": "x", "type": "integer", "min_value": 0, "max_value": 100}
        parsed, err = _parse_field_value(field, "50")
        assert parsed == 50
        assert err is None

    def test_float_parses_decimal(self):
        parsed, err = _parse_field_value({"id": "x", "type": "float"}, "3.14")
        assert parsed == pytest.approx(3.14)
        assert err is None

    def test_float_rejects_non_numeric(self):
        parsed, err = _parse_field_value({"id": "x", "type": "float"}, "nope")
        assert parsed is None
        assert err is not None

    def test_float_range_clamps(self):
        field = {"id": "x", "type": "float", "min_value": 0.0, "max_value": 1.0}
        parsed, err = _parse_field_value(field, "1.5")
        assert parsed is None
        assert "at most 1.0" in err

    def test_date_parses_iso_format(self):
        parsed, err = _parse_field_value({"id": "x", "type": "date"}, "2026-04-18")
        assert parsed == "2026-04-18"
        assert err is None

    def test_date_rejects_non_iso(self):
        parsed, err = _parse_field_value({"id": "x", "type": "date"}, "04/18/2026")
        assert parsed is None
        assert err is not None
        assert "Must be a date like 2026-01-31" in err

    @pytest.mark.parametrize(
        "kind, typed",
        [
            ("integer", "1_000"),
            ("float", "1_0.5"),
            ("date", "20260131"),
            ("date", "2026-W05-6"),
        ],
    )
    def test_only_what_the_refusal_names_is_read(self, kind, typed):
        """Python's own readers took each, the dates from 3.11 on alone."""
        parsed, err = _parse_field_value({"id": "x", "type": kind}, typed)
        assert parsed is None and "Must be a" in err

    def test_date_rejects_invalid_calendar_date(self):
        parsed, err = _parse_field_value({"id": "x", "type": "date"}, "2026-02-30")
        assert parsed is None
        assert err is not None


# // ========================================( Modal parse-error inline surfacing )======================================== // #


class TestModalParseErrors:
    """Parse failures surface as inline field errors + preserve raw user input."""

    async def test_integer_parse_error_populates_field_errors(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "label": "Age"}],
        )
        view._update_form_display = AsyncMock()

        modal = _build_form_modal(view, "Edit")
        wrapped = next(iter(modal.inputs.values()))
        wrapped.value = "not a number"

        await modal.user_callback(_make_interaction(), {})

        assert "age" in view._field_errors
        assert any("whole number" in e for e in view._field_errors["age"])

    async def test_parse_error_drafts_the_raw_string(self):
        """On parse failure the raw text is held in ``_raw_drafts`` so the next
        modal open prefills what the user typed, while ``values`` keeps only
        parsed values rather than a string in a typed field."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "label": "Age"}],
        )
        view._update_form_display = AsyncMock()

        modal = _build_form_modal(view, "Edit")
        next(iter(modal.inputs.values())).value = "abc"

        await modal.user_callback(_make_interaction(), {})

        # The raw text is not laundered into values.
        assert "age" not in view.values
        assert view._raw_drafts["age"] == "abc"
        # The next modal open still shows what the user typed.
        modal2 = _build_form_modal(view, "Edit")
        assert next(iter(modal2.inputs.values())).default == "abc"

    async def test_parse_error_skips_field_validators(self):
        """A field that failed to parse keeps its last valid value, so its
        validators would judge a value the user did not just submit; the
        submit shows its parse error and skips them."""
        call_count = {"n": 0}

        def tracking_validator(value, field, all_values):
            call_count["n"] += 1
            return ValidationResult(True)

        # Required, since an optional field left empty skips its validators
        # anyway, so the count could not tell the short-circuit from that.
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "age",
                    "type": "integer",
                    "required": True,
                    "validators": [tracking_validator],
                }
            ],
        )
        view._update_form_display = AsyncMock()

        modal = _build_form_modal(view, "Edit")
        wrapped = next(iter(modal.inputs.values()))
        wrapped.value = "not-int"

        await modal.user_callback(_make_interaction(), {})

        assert call_count["n"] == 0
        assert "age" in view._field_errors

    async def test_successful_parse_writes_parsed_value(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "label": "Age"}],
        )
        view._update_form_display = AsyncMock()

        modal = _build_form_modal(view, "Edit")
        wrapped = next(iter(modal.inputs.values()))
        wrapped.value = "25"

        await modal.user_callback(_make_interaction(), {})

        assert view.values["age"] == 25
        assert view._field_errors == {}

    async def test_date_parse_writes_iso_string(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "d", "type": "date", "label": "Day"}],
        )
        view._update_form_display = AsyncMock()

        modal = _build_form_modal(view, "Edit")
        wrapped = next(iter(modal.inputs.values()))
        wrapped.value = "2026-04-18"

        await modal.user_callback(_make_interaction(), {})

        assert view.values["d"] == "2026-04-18"

    async def test_modal_placeholder_for_date_field(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "d", "type": "date", "label": "Day"}],
        )
        modal = _build_form_modal(view, "Edit")
        text_input = _modal_text_inputs(modal)[0]
        assert text_input.placeholder == "YYYY-MM-DD"

    async def test_modal_placeholder_for_integer_field(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "integer", "label": "Count"}],
        )
        modal = _build_form_modal(view, "Edit")
        text_input = _modal_text_inputs(modal)[0]
        assert text_input.placeholder == "0"

    @pytest.mark.parametrize("form_type", [FormLayoutView, FormView])
    @pytest.mark.parametrize(
        "bounds, hint",
        [
            ({"min_value": 13, "max_value": 120}, "13 to 120"),
            ({"min_value": 13}, "13 or more"),
            ({"max_value": 0.5}, "0.5 or less"),
            ({"min_value": 10**120}, "0"),
        ],
    )
    async def test_an_empty_number_box_names_the_range_it_takes(self, form_type, bounds, hint):
        """The box suggested 0 on a field that refuses 0. A range too long for
        Discord's hint falls back to it."""
        view = form_type(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "float", "label": "Count", **bounds}],
        )
        assert _modal_text_inputs(_build_form_modal(view, "Edit"))[0].placeholder == hint


# // ========================================( Typed fields ride the grouped modal )======================================== // #


class TestTypedModalAggregation:
    """integer/float/date fields share one modal with text fields, bounded by MAX_TEXT_FIELDS."""

    def test_mixed_typed_fields_in_one_modal(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "n", "type": "integer", "label": "Age"},
                {"id": "p", "type": "float", "label": "Price"},
                {"id": "d", "type": "date", "label": "Day"},
                {"id": "t", "type": "text", "label": "Name"},
            ],
        )
        modal = _build_form_modal(view, "Edit")
        text_inputs = _modal_text_inputs(modal)
        assert len(text_inputs) == 4

    def test_six_typed_fields_still_rejected(self):
        """Mixed typed fields count against MAX_TEXT_FIELDS the same as text."""
        fields = [
            {"id": "a", "type": "text"},
            {"id": "b", "type": "integer"},
            {"id": "c", "type": "float"},
            {"id": "d", "type": "date"},
            {"id": "e", "type": "text"},
            {"id": "f", "type": "integer"},
        ]
        with pytest.raises(ValueError, match="6"):
            FormView(interaction=_make_interaction(), fields=fields)

    def test_label_defaults_to_edit_fields_for_mixed_types(self):
        """When modal fields include non-text types, the plural label becomes
        ``"Edit Fields"`` rather than ``"Edit Text Fields"``."""
        fields = [
            {"id": "n", "type": "integer", "label": "Age"},
            {"id": "d", "type": "date", "label": "Day"},
        ]
        assert _resolve_modal_edit_label(None, fields) == "Edit Fields"

    def test_label_remains_edit_text_fields_for_all_text(self):
        fields = [
            {"id": "u", "type": "text", "label": "User"},
            {"id": "e", "type": "text", "label": "Email"},
        ]
        assert _resolve_modal_edit_label(None, fields) == "Edit Text Fields"


# // ========================================( Submit short-circuits on stale errors )======================================== // #


class TestSubmitAlwaysRevalidates:
    """Submit always re-validates, so every current error surfaces at once.

    An earlier short-circuit skipped validation whenever an error was
    already on screen, which could hide a non-modal error (a missing
    required select) until the visible one was fixed. Submit now recomputes
    the full error set every time; unparsed input lives in _raw_drafts, so
    validators never run against a raw string.
    """

    async def test_v1_submit_revalidates_when_field_errors_already_set(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "required": True}],
        )
        view._update_form_display = AsyncMock()
        view._field_errors = {"age": ["Must be a whole number, got 'x'"]}
        view._raw_drafts["age"] = "x"  # unparsed input lives in _raw_drafts, not values

        validate_spy = AsyncMock(
            return_value=(False, {"age": ["Must be a whole number, got 'x'"]}, None)
        )
        view._validate_form = validate_spy

        submit_btn = next(
            c
            for c in view.children
            if isinstance(c, StatefulButton) and c.custom_id == "form_submit"
        )

        await submit_btn.callback(_make_interaction())
        validate_spy.assert_called_once()  # re-validated instead of short-circuiting
        view._update_form_display.assert_called_once()

    async def test_v1_submit_runs_when_no_errors_set(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "name", "type": "text", "required": True}],
        )
        view._update_form_display = AsyncMock()
        view.values["name"] = "Alice"

        validate_spy = AsyncMock(return_value=(True, {}, None))
        view._validate_form = validate_spy
        view.on_submit = AsyncMock()
        view.exit = AsyncMock()

        submit_btn = next(
            c
            for c in view.children
            if isinstance(c, StatefulButton) and c.custom_id == "form_submit"
        )

        await submit_btn.callback(_make_interaction())
        validate_spy.assert_called_once()


def _on_a_message(view):
    """Give a form a message and a stubbed render, as a sent form has.

    ``clear_items()`` keeps an old item's view only once the view has a
    message; without one, a click on an item from before a rebuild reaches
    no view and runs through the wrapper's fallback, which logs an ERROR.
    """
    message = MagicMock(id=999)
    message.edit = AsyncMock(return_value=message)
    view._message = message
    view.refresh = AsyncMock()
    return view


class TestFormDoubleSubmit:
    """A second Submit sent while the first runs does not run ``on_submit`` again.

    A form that ``on_submit`` refuses stays open, so the second click re-ran
    the refusal, and anything ``on_submit`` did first. The view drops one
    user's double-click on its own, so the tests of the form's hold send the
    two clicks from two users.
    """

    @pytest.fixture(autouse=True)
    def _no_library_errors(self, caplog):
        # A click that reached its form through the no-view fallback logs one.
        yield
        assert not [
            r.getMessage()
            for r in caplog.get_records("call")
            if r.name.startswith("cascadeui") and r.levelno >= logging.ERROR
        ]

    @staticmethod
    def _form(cls, *, serialize=True, validators=None, owner_only=True):
        calls = []
        owner_only_ = owner_only

        class _Form(cls):
            serialize_interactions = serialize
            owner_only = owner_only_

            async def on_submit(self, interaction, values):
                calls.append(1)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                await self.set_form_error("That name is taken.")

        field = {"id": "n", "type": "text", "label": "Name"}
        if validators is not None:
            field["validators"] = validators
        view = _on_a_message(_Form(interaction=_make_interaction(), fields=[field]))
        view.values["n"] = "Kael"
        submit = next(
            c
            for c in view.walk_children()
            if isinstance(c, StatefulButton) and c.custom_id == "form_submit"
        )
        return view, submit, calls

    @pytest.mark.parametrize("cls", [FormLayoutView, FormView])
    async def test_two_submits_at_once_run_on_submit_once(self, cls, caplog):
        """Two users: the view drops only one user's double-click, so the
        form's own hold is what keeps the second Submit out."""
        caplog.set_level(logging.DEBUG, logger="cascadeui")
        view, submit, calls = self._form(cls, owner_only=False)

        await asyncio.gather(
            view._scheduled_task(submit, _make_interaction(user_id=100)),
            view._scheduled_task(submit, _make_interaction(user_id=101)),
        )

        assert len(calls) == 1
        assert any(
            "Dropped a click" in r.getMessage() and "a second Submit" in r.getMessage()
            for r in caplog.records
            if r.name.startswith("cascadeui")
        )

    async def test_the_dropped_submit_is_answered_without_auto_defer(self):
        # No callback of the user's ran for it, so nothing else could answer it.
        view, submit, calls = self._form(FormLayoutView, owner_only=False)
        view.auto_defer = False
        first, second = _make_interaction(user_id=100), _make_interaction(user_id=101)

        await asyncio.gather(
            view._scheduled_task(submit, first),
            view._scheduled_task(submit, second),
        )

        assert len(calls) == 1
        second.response.defer.assert_awaited()

    async def test_a_click_sent_after_the_refusal_runs_again(self):
        view, submit, calls = self._form(FormLayoutView)
        await view._scheduled_task(submit, _make_interaction())

        await view._scheduled_task(submit, _make_interaction())

        assert len(calls) == 2

    async def test_unserialized_clicks_with_an_async_validator_run_on_submit_once(self):
        """The mark was taken after validation's await, so a second Submit
        arriving while an async validator ran passed the guard."""

        async def slow_valid(value, field, values):
            await asyncio.sleep(0)
            return ValidationResult(True)

        view, submit, calls = self._form(
            FormLayoutView, serialize=False, validators=[slow_valid], owner_only=False
        )

        await asyncio.gather(
            view._scheduled_task(submit, _make_interaction(user_id=100)),
            view._scheduled_task(submit, _make_interaction(user_id=101)),
        )

        assert len(calls) == 1

    async def test_a_submit_queued_after_a_fixing_click_runs(self):
        """A refused Submit is not a result the next one repeats: the field was
        fixed while the first check ran, and the Submit after it was dropped
        as a double-click."""

        calls = []

        async def agreed(value, field, values):
            await asyncio.sleep(0)
            return ValidationResult(value is True, "Agree to continue.")

        class _Form(FormLayoutView):
            async def on_submit(self, interaction, values):
                calls.append(1)

        view = _on_a_message(
            _Form(
                interaction=_make_interaction(),
                fields=[{"id": "ok", "type": "boolean", "label": "Agree", "validators": [agreed]}],
            )
        )
        # A value, so the validator runs: an empty optional field skips it.
        view.values["ok"] = False
        view._rebuild_display()
        submit = self._button(view, "form_submit")
        # The form's own button, which every rebuild puts back under its id.
        fixer = _option_button(view, "ok", "Yes")

        await asyncio.gather(
            view._scheduled_task(submit, _make_interaction()),
            view._scheduled_task(fixer, _make_interaction()),
            view._scheduled_task(submit, _make_interaction()),
        )

        assert len(calls) == 1

    @staticmethod
    def _button(view, custom_id):
        return next(
            c
            for c in view.walk_children()
            if isinstance(c, StatefulButton) and c.custom_id == custom_id
        )

    async def test_a_submit_after_a_failed_validation_runs(self):
        answers = [ValidationResult(False, "Too short."), ValidationResult(True)]

        async def validator(value, field, values):
            return answers.pop(0)

        view, submit, calls = self._form(FormLayoutView, validators=[validator])
        await view._scheduled_task(submit, _make_interaction())

        await view._scheduled_task(submit, _make_interaction())

        assert len(calls) == 1

    async def test_two_invalid_submits_at_once_show_the_errors_once(self):
        async def long_enough(value, field, values):
            await asyncio.sleep(0)
            return ValidationResult(len(value or "") >= 4, "Too short.")

        view, submit, _ = self._form(FormLayoutView, validators=[long_enough], owner_only=False)
        view.values["n"] = "Kae"
        shown = []
        update = view._update_form_display

        async def counted():
            shown.append(1)
            await update()

        view._update_form_display = counted

        await asyncio.gather(
            view._scheduled_task(submit, _make_interaction(user_id=100)),
            view._scheduled_task(submit, _make_interaction(user_id=101)),
        )

        assert len(shown) == 1

    async def test_a_submit_queued_after_fixing_what_on_submit_refused_runs(self):
        """A refusal from on_submit is a refusal too: the Submit after the
        fixing click was dropped as a double-click."""
        calls = []

        class _Form(FormLayoutView):
            async def on_submit(self, interaction, values):
                calls.append(values["ok"])
                await asyncio.sleep(0)
                if not values["ok"]:
                    await self.set_form_error("Agree to continue.")

        view = _on_a_message(
            _Form(
                interaction=_make_interaction(),
                fields=[{"id": "ok", "type": "boolean", "label": "Agree"}],
            )
        )
        view.values["ok"] = False
        view._rebuild_display()
        submit = self._button(view, "form_submit")
        # The form's own button, which every rebuild puts back under its id.
        fixer = _option_button(view, "ok", "Yes")

        await asyncio.gather(
            view._scheduled_task(submit, _make_interaction()),
            view._scheduled_task(fixer, _make_interaction()),
            view._scheduled_task(submit, _make_interaction()),
        )

        assert calls == [False, True]

    async def test_a_refused_call_from_code_beside_a_click_leaves_submit_working(self):
        """Each put back the mark it found, and the call from code found the
        click's hold: every Submit after that was dropped for good."""

        async def long_enough(value, field, values):
            await asyncio.sleep(0.01)
            return ValidationResult(len(value or "") >= 4, "Too short.")

        view, submit, calls = self._form(FormLayoutView, validators=[long_enough])
        view.values["n"] = "Kae"
        await asyncio.gather(
            view._scheduled_task(submit, _make_interaction()),
            submit.callback(_make_interaction()),
        )
        view.values["n"] = "Kaelen"

        await view._scheduled_task(submit, _make_interaction())

        assert len(calls) == 1


# // ========================================( multi_select field type )======================================== // #


class TestMultiSelect:
    """multi_select renders a StatefulSelect with min=0 / max=len(options), callback writes a list."""

    def _find_select(self, view, custom_id):
        for item in view.walk_children() if hasattr(view, "walk_children") else view.children:
            if isinstance(item, StatefulSelect) and item.custom_id == custom_id:
                return item
        return None

    def test_v1_renders_multi_select(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "label": "Tags",
                    "options": [
                        {"label": "Red", "value": "r"},
                        {"label": "Blue", "value": "b"},
                        {"label": "Green", "value": "g"},
                    ],
                }
            ],
        )
        select = next(
            (
                c
                for c in view.children
                if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
            ),
            None,
        )
        assert select is not None
        assert select.max_values == 3

    def test_v2_renders_multi_select_in_action_row(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "label": "Tags",
                    "options": [
                        {"label": "Red", "value": "r"},
                        {"label": "Blue", "value": "b"},
                    ],
                }
            ],
        )
        select = next(
            (
                item
                for item in view.walk_children()
                if isinstance(item, StatefulSelect) and item.custom_id == "form_tags"
            ),
            None,
        )
        assert select is not None

    def test_required_multi_select_has_min_one(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "required": True,
                    "options": [
                        {"label": "A", "value": "a"},
                        {"label": "B", "value": "b"},
                    ],
                }
            ],
        )
        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        assert select.min_values == 1

    def test_optional_multi_select_has_min_zero(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "options": [{"label": "A", "value": "a"}],
                }
            ],
        )
        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        assert select.min_values == 0

    def test_max_values_override_honored(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "max_values": 2,
                    "options": [
                        {"label": "A", "value": "a"},
                        {"label": "B", "value": "b"},
                        {"label": "C", "value": "c"},
                    ],
                }
            ],
        )
        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        assert select.max_values == 2

    def test_default_preservation_marks_selected_options(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "options": [
                        {"label": "A", "value": "a"},
                        {"label": "B", "value": "b"},
                        {"label": "C", "value": "c"},
                    ],
                }
            ],
        )
        view.values["tags"] = ["a", "c"]
        # Rebuild to pick up the new selection
        view.clear_items()
        view._create_form_controls()

        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        defaulted = {opt.value for opt in select.options if opt.default}
        assert defaulted == {"a", "c"}

    def test_a_single_value_default_marks_its_option(self):
        """A default given as one value rather than a list was read letter by
        letter, so its option did not show as chosen."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "default": "red",
                    "options": [
                        {"label": "Red", "value": "red"},
                        {"label": "Blue", "value": "blue"},
                    ],
                }
            ],
        )

        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        assert [opt.value for opt in select.options if opt.default] == ["red"]

    def test_a_single_value_set_in_code_marks_its_option(self):
        """A default is made a list when the form is built, but code (an
        ``on_field_changed`` override) can set one value straight into
        ``values``; the redraw marks its option rather than reading it letter
        by letter."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "options": [
                        {"label": "Red", "value": "red"},
                        {"label": "Blue", "value": "blue"},
                    ],
                }
            ],
        )
        view.values["tags"] = "red"
        view.clear_items()
        view._create_form_controls()

        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        assert [opt.value for opt in select.options if opt.default] == ["red"]

    async def test_multi_select_callback_writes_list(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "options": [
                        {"label": "A", "value": "a"},
                        {"label": "B", "value": "b"},
                    ],
                }
            ],
        )
        view._update_form_display = AsyncMock()

        select = next(
            c for c in view.children if isinstance(c, StatefulSelect) and c.custom_id == "form_tags"
        )
        # Outside a click, discord.py's Select.values reads the instance's own
        # _values. Patching the property on the class instead gave every
        # StatefulSelect in the process this selection.
        select._values = ["a", "b"]

        await select.callback(_make_interaction())
        assert view.values["tags"] == ["a", "b"]

    def test_format_multi_select_display(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "options": [{"label": "A", "value": "a"}],
                }
            ],
        )
        rendered = view._format_field_value(view.fields[0], ["a", "b"])
        assert rendered == "A, b"

    def test_format_multi_select_empty(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "options": [{"label": "A", "value": "a"}],
                }
            ],
        )
        assert view._format_field_value(view.fields[0], []) == "Not set"

    def test_secret_field_masks_its_value(self):
        """A secret field renders masked in the display, at a fixed length so
        the value and its length are both hidden; a blank one is still 'Not
        set'."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "pw", "type": "text", "label": "Password", "secret": True}],
        )
        short = view._format_field_value(view.fields[0], "ab")
        long = view._format_field_value(view.fields[0], "a-much-longer-password")
        assert "ab" not in short and "password" not in long
        assert short == long  # fixed length: value length not revealed
        assert view._format_field_value(view.fields[0], None) == "Not set"

    def test_display_shows_raw_draft_for_parse_failed_field(self):
        """A field the user entered that failed to parse shows the typed text
        in the display, not "Not set", matching how a text field renders its
        value. The draft lives in _raw_drafts, not self.values, so the display
        reads the draft first; a field with neither still reads "Not set"."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "age", "type": "integer", "label": "Age", "min_value": 13},
                {"id": "email", "type": "text", "label": "Email"},
                {"id": "bio", "type": "text", "label": "Bio"},
            ],
        )
        view.values["email"] = "notanemail"  # text parses, lands in values
        view._raw_drafts["age"] = "5"  # out-of-range int, parsed to None, drafted

        age_line = view._format_field_lines(next(f for f in view.fields if f["id"] == "age"))[0]
        email_line = view._format_field_lines(next(f for f in view.fields if f["id"] == "email"))[0]
        bio_line = view._format_field_lines(next(f for f in view.fields if f["id"] == "bio"))[0]

        assert "5" in age_line and "Not set" not in age_line
        assert "notanemail" in email_line
        assert "Not set" in bio_line  # genuinely empty, no value and no draft

    def test_formfield_carries_secret_flag(self):
        from cascadeui import FormField

        view = FormView(
            interaction=_make_interaction(),
            fields=[FormField(id="pw", label="Password", type="text", secret=True)],
        )
        assert view.fields[0]["secret"] is True

    def test_required_multi_select_empty_list_blocks_submit(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "type": "multi_select",
                    "required": True,
                    "options": [{"label": "A", "value": "a"}],
                }
            ],
        )
        view.values["tags"] = []
        assert view._is_field_empty(view.fields[0]) is True


# // ========================================( FormField typed schema )======================================== // #


class TestFormFieldDataclass:
    """FormField construction validates required fields and type values."""

    @pytest.mark.parametrize("bad", [5, ["text"]], ids=["int", "list"])
    def test_a_type_that_is_not_a_string_raises_type_error(self, bad):
        from cascadeui import FormField

        with pytest.raises(TypeError, match=r"FormField\.type=.* is not a valid type"):
            FormField(id="name", label="Name", type=bad)

    @pytest.mark.parametrize(
        "field, error",
        [
            ({"id": 5}, TypeError),
            ({"label": "Name"}, TypeError),
            ({"id": ""}, ValueError),
            ({"id": "name", "label": 5}, TypeError),
            ({"id": "name", "type": ["text"]}, TypeError),
        ],
        ids=["int_id", "no_id", "empty_id", "int_label", "list_type"],
    )
    @pytest.mark.parametrize("cls", [FormView, FormLayoutView], ids=["v1", "v2"])
    def test_a_dict_field_takes_the_checks_a_form_field_does(self, field, error, cls):
        """The dict form skipped the id and label checks; two fields with no
        id both keyed their values under None, and one overwrote the other."""
        with pytest.raises(error, match=r"fields\[0\]"):
            cls(interaction=_make_interaction(), fields=[field])

    def test_a_dict_field_with_no_label_takes_its_id(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=[{"id": "name"}])

        shown = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
        assert "**name**\n> -# Not set" in shown

    @pytest.mark.parametrize(
        "options, match",
        [
            (["Red", "Blue"], r"options\[0\] must be a dict"),
            ([("Red", "red")], r"options\[0\] must be a dict"),
            ([{"label": "Red"}, None], r"options\[1\] must be a dict"),
            ("Red", r"options must be a list of dicts"),
            ({"Red": "red"}, r"options must be a list of dicts"),
        ],
        ids=["str-entries", "pairs", "none-entry", "str", "dict"],
    )
    @pytest.mark.parametrize("field_type", ["select", "multi_select"])
    @pytest.mark.parametrize("cls", [FormView, FormLayoutView], ids=["v1", "v2"])
    def test_select_options_of_the_wrong_shape_are_refused(self, options, match, field_type, cls):
        """The form reads each option with .get, so these raised AttributeError
        naming neither the field nor the option."""
        from cascadeui import FormField

        with pytest.raises(TypeError, match=rf"FormField\.{match}"):
            FormField(id="color", label="Color", type=field_type, options=options)
        field = {"id": "color", "label": "Color", "type": field_type, "options": options}
        with pytest.raises(TypeError, match=rf"fields\[0\]\.{match}"):
            cls(interaction=_make_interaction(), fields=[field])

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView], ids=["v1", "v2"])
    def test_a_select_given_options_none_builds(self, cls):
        """An explicit None reads as no options, as a FormField leaves them."""
        field = {"id": "color", "label": "Color", "type": "select", "options": None}

        assert cls(interaction=_make_interaction(), fields=[field]).fields[0]["id"] == "color"

    def test_minimal_construction(self):
        from cascadeui import FormField

        f = FormField(id="name", label="Your name")
        assert f.id == "name"
        assert f.label == "Your name"
        assert f.type == "text"
        assert f.required is False

    def test_empty_id_raises(self):
        from cascadeui import FormField

        with pytest.raises(ValueError, match="id must be a non-empty string"):
            FormField(id="", label="Label")

    def test_empty_label_raises(self):
        from cascadeui import FormField

        with pytest.raises(ValueError, match="label must be a non-empty string"):
            FormField(id="x", label="")

    def test_unknown_type_raises(self):
        from cascadeui import FormField

        with pytest.raises(ValueError, match="is not a valid type"):
            FormField(id="x", label="X", type="interger")

    def test_to_dict_strips_none(self):
        from cascadeui import FormField

        f = FormField(id="x", label="X")
        assert "min_value" not in f.to_dict()
        assert "validators" not in f.to_dict()

    def test_to_dict_keeps_explicit_false(self):
        from cascadeui import FormField

        f = FormField(id="x", label="X", required=False)
        assert f.to_dict()["required"] is False


class TestFormFieldPatternIntegration:
    """FormField instances pass through FormView / FormLayoutView cleanly."""

    def test_v1_accepts_formfield_list(self):
        from cascadeui import FormField

        view = FormView(
            interaction=_make_interaction(),
            fields=[
                FormField(id="name", label="Your name", required=True),
                FormField(id="bio", label="Bio"),
            ],
        )
        assert len(view.fields) == 2
        assert view.fields[0]["id"] == "name"
        assert view.fields[0]["required"] is True

    def test_v2_accepts_formfield_list(self):
        from cascadeui import FormField

        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                FormField(id="email", label="Email", type="text"),
            ],
        )
        assert view.fields[0]["id"] == "email"

    async def test_declared_default_seeds_values(self):
        """A field ``default`` used to reach only the modal prefill, so a
        required field with a default still displayed 'Not set' and blocked
        submission. Defaults now seed ``values`` at construction."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {"id": "age", "type": "integer", "label": "Age", "default": 18, "required": True},
                {"id": "bio", "type": "text", "label": "Bio"},  # no default
            ],
        )
        assert view.values["age"] == 18
        assert "bio" not in view.values  # absent, not seeded to None
        result = await view._validate_form()
        valid = result[0] if isinstance(result, tuple) else result
        assert valid  # the required field is satisfied by its default

    def test_dict_without_type_gets_a_text_control(self):
        """A raw dict with no ``type`` used to render no control at all, so a
        required field left the form permanently unsubmittable. It now fills
        to text, matching the FormField default."""
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "bio", "label": "Bio", "required": True}],
        )
        assert view.fields[0]["type"] == "text"
        # An edit control now exists for the field, not just the submit button.
        custom_ids = [c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)]
        assert any("edit" in cid.lower() for cid in custom_ids)

    def test_mixed_dict_and_formfield(self):
        from cascadeui import FormField

        view = FormView(
            interaction=_make_interaction(),
            fields=[
                FormField(id="a", label="A"),
                {"id": "b", "label": "B", "type": "text"},
            ],
        )
        assert [f["id"] for f in view.fields] == ["a", "b"]

    def test_invalid_entry_type_raises(self):
        with pytest.raises(TypeError, match="field entries must be FormField or dict"):
            FormView(interaction=_make_interaction(), fields=["not a field"])


class TestFormSchema:
    """FormSchema subclass hooks up via schema= kwarg."""

    def test_schema_subclass_feeds_fields(self):
        from cascadeui import FormField, FormSchema

        class ProfileSchema(FormSchema):
            def get_fields(self):
                return [
                    FormField(id="name", label="Your name", required=True),
                    FormField(id="age", label="Your age", type="integer", min_value=0),
                ]

        view = FormLayoutView(interaction=_make_interaction(), schema=ProfileSchema())
        assert [f["id"] for f in view.fields] == ["name", "age"]
        assert view.fields[1]["type"] == "integer"
        assert view.fields[1]["min_value"] == 0

    def test_base_class_get_fields_raises(self):
        from cascadeui import FormSchema

        with pytest.raises(NotImplementedError, match="must override get_fields"):
            FormSchema().get_fields()

    def test_schema_and_fields_together_raises(self):
        from cascadeui import FormField, FormSchema

        class S(FormSchema):
            def get_fields(self):
                return [FormField(id="a", label="A")]

        with pytest.raises(ValueError, match="either 'fields=' or 'schema='"):
            FormView(
                interaction=_make_interaction(),
                fields=[{"id": "b", "label": "B"}],
                schema=S(),
            )

    def test_non_formschema_raises(self):
        with pytest.raises(TypeError, match="expects a FormSchema instance"):
            FormView(interaction=_make_interaction(), schema="not a schema")

    def test_no_fields_and_no_schema_returns_empty(self):
        """Zero-config form (no fields, no schema) is a valid state, not an error.

        Locks in the documented zero-config contract so a future refactor
        that adds a guard for "neither supplied" fails loudly against this
        test rather than silently flipping the polarity.
        """
        view = FormLayoutView(interaction=_make_interaction())
        assert view.fields == []


class TestFormViewInitialRender:
    """V1 form content reaches the first message, not just the pop edit."""

    def test_a_label_with_a_colon_is_not_repeated_in_the_answer(self):
        """The answer was what followed the first colon: ``2): Not set``."""
        fields = [{"id": "r", "label": "Ratio (1:2)"}]
        (shown,) = (
            FormView(interaction=_make_interaction(), fields=fields)._build_form_embed().fields
        )
        assert (shown.name, shown.value) == ("Ratio (1:2)", "Not set")

    async def test_send_ships_the_form_embed(self):
        """The form embed is the V1 render; the controls alone are not.

        _build_form_embed is private, so before send() supplied it a V1 form
        had no public way to put its first frame on the message.
        """
        interaction = _make_interaction()
        view = FormView(
            interaction=interaction,
            title="Signup",
            fields=[{"id": "name", "label": "Name", "type": "text"}],
        )

        await view.send()

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed is not None
        assert "Signup" in (embed.title or "")

    async def test_explicit_embed_wins(self):
        """A caller-supplied embed is not replaced by the form's own."""
        interaction = _make_interaction()
        view = FormView(
            interaction=interaction,
            title="Signup",
            fields=[{"id": "name", "label": "Name", "type": "text"}],
        )

        await view.send(embed=discord.Embed(title="Caller"))

        embed = interaction.response.send_message.call_args.kwargs.get("embed")
        assert embed.title == "Caller"

    async def test_explicit_embeds_win(self):
        """The form's embed was added beside them, and discord.py refuses
        ``embed`` and ``embeds`` together."""
        interaction = _make_interaction()
        view = FormView(
            interaction=interaction,
            title="Signup",
            fields=[{"id": "name", "label": "Name", "type": "text"}],
        )
        mine = [discord.Embed(title="Caller")]

        await view.send(embeds=mine)

        sent = interaction.response.send_message.call_args.kwargs
        assert sent["embeds"] is mine
        assert "embed" not in sent


# // ========================================( Text-edit modal ack backstop )======================================== // #


class TestTextEditModalBackstop:
    """The internal text-edit modal takes its ack backstop from the form class."""

    def test_override_reaches_modal_v1(self):
        class SlowForm(FormView):
            text_edit_modal_auto_defer_delay = 2.8

        view = SlowForm(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        modal = _build_form_modal(view, "Edit")
        assert modal.auto_defer_delay == 2.8

    def test_override_reaches_modal_v2(self):
        class SlowLayoutForm(FormLayoutView):
            text_edit_modal_auto_defer_delay = 2.7

        view = SlowLayoutForm(
            interaction=_make_interaction(),
            fields=[{"id": "u", "type": "text", "label": "Username"}],
        )
        modal = _build_form_modal(view, "Edit")
        assert modal.auto_defer_delay == 2.7

    def test_non_positive_backstop_rejected_at_definition(self):
        with pytest.raises(ValueError, match="text_edit_modal_auto_defer_delay"):

            class BadForm(FormView):
                text_edit_modal_auto_defer_delay = 0

    def test_backstop_at_the_3s_deadline_rejected_at_definition(self):
        """The modal backstop is assigned onto the modal instance, bypassing
        Modal's own class check, so the form class is the only place a value
        that can never beat the deadline gets caught."""
        with pytest.raises(ValueError, match="text_edit_modal_auto_defer_delay"):

            class BadForm(FormView):
                text_edit_modal_auto_defer_delay = 3.0


# // ========================================( Inline error setters )======================================== // #


class TestFormErrorSetters:
    """set_form_error / set_field_error write the error state AND re-render it."""

    def _tree_text(self, view):
        from discord.ui import TextDisplay

        return " ".join(
            getattr(t, "content", "") for t in view.walk_children() if isinstance(t, TextDisplay)
        )

    async def test_set_form_error_renders_on_v2(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.refresh = AsyncMock()
        await view.set_form_error("start must precede end")
        assert view._form_error == "start must precede end"
        assert "start must precede end" in self._tree_text(view)
        view.refresh.assert_awaited()

    async def test_set_field_error_renders_on_v2(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.refresh = AsyncMock()
        await view.set_field_error("n", "too short")
        assert view._field_errors["n"] == ["too short"]
        assert "too short" in self._tree_text(view)

    async def test_set_form_error_renders_on_v1(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.refresh = AsyncMock()
        await view.set_form_error("start must precede end")
        assert view._form_error == "start must precede end"
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None
        assert "start must precede end" in (embed.description or "")

    async def test_set_form_error_none_clears_v2(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.refresh = AsyncMock()
        await view.set_form_error("boom")
        await view.set_form_error(None)
        assert view._form_error is None
        assert "boom" not in self._tree_text(view)


class TestUpdateField:
    """update_field() changes one field, checked as the constructor checks it; a
    form's fields used to be changed by writing into self.fields' dicts, which
    nothing checked and the caller's own dicts shared."""

    def test_an_answer_taken_back_stays_so(self):
        """It was dropped from ``values``, so Back built the form with the default again."""
        option = [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}]
        field = {"id": "s", "label": "S", "type": "select", "options": option, "default": "a"}
        view = FormLayoutView(interaction=_make_interaction(), fields=[field])
        view.values["s"] = None

        view.update_field("s", label="Side")
        assert view.values == {"s": None}
        view.update_field("s", default="b")
        assert view.values == {"s": "b"}

    @staticmethod
    def _fields():
        return [
            {"id": "name", "label": "Name", "type": "text", "placeholder": "Your name"},
            {
                "id": "plan",
                "label": "Plan",
                "type": "select",
                "options": [{"label": "Free", "value": "free"}, {"label": "Pro", "value": "pro"}],
            },
        ]

    @staticmethod
    def _shown(view):
        """What the plan control offers: a select's values, or a V2 form's buttons."""
        for item in view.walk_children():
            if isinstance(item, discord.ui.Select):
                return [o.value for o in item.options]
        return [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)]

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView])
    async def test_new_options_are_drawn_and_a_pick_they_drop_is_cleared(self, cls):
        from cascadeui.testing import stub_interaction

        given = self._fields()
        view = cls(interaction=stub_interaction(), fields=given)
        await view.send()
        view.values["plan"] = "pro"

        view.update_field(
            "plan", options=[{"label": "Free", "value": "free"}, {"label": "Team", "value": "team"}]
        )
        await view.redraw()

        shown = self._shown(view)
        assert ("team" in shown or "Team" in shown) and "pro" not in shown and "Pro" not in shown
        assert "plan" not in view.values
        assert given[1]["options"][1]["value"] == "pro"

    async def test_options_given_without_values_keep_the_pick(self):
        """Options without a value read their label, as every other reader of
        them does; reading value alone dropped every pick on any change."""
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {"id": "plan", "type": "select", "options": [{"label": "Free"}, {"label": "Pro"}]}
            ],
        )
        view.values["plan"] = "Pro"

        view.update_field("plan", label="Tier")

        assert view.values["plan"] == "Pro"

    @pytest.mark.parametrize(
        "field, held, changes, kept",
        [
            (
                {
                    "id": "f",
                    "type": "multi_select",
                    "options": [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}],
                },
                ["a", "b"],
                {"max_values": 1},
                ["a"],
            ),
            ({"id": "f", "type": "integer"}, 50, {"max_value": 10}, None),
            ({"id": "f", "type": "integer"}, 5, {"max_value": 10}, 5),
        ],
    )
    async def test_a_held_answer_the_new_settings_refuse_is_dropped(
        self, field, held, changes, kept
    ):
        from cascadeui.testing import stub_interaction

        view = FormLayoutView(interaction=stub_interaction(), fields=[field])
        await view.send()
        view.values["f"] = held

        view.update_field("f", **changes)

        assert view.values.get("f") == kept
        from cascadeui import RenderOutcome

        # Drawn, or skipped when the panel already shows the field so.
        assert await view.redraw() in (RenderOutcome.RENDERED, RenderOutcome.SKIPPED)

    async def test_a_new_default_fills_an_unanswered_field(self):
        view = FormLayoutView(
            interaction=_make_interaction(), fields=[{"id": "age", "type": "integer"}]
        )

        view.update_field("age", default="7")

        assert view.values["age"] == 7

    async def test_a_refused_change_leaves_the_field_as_it_was(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=self._fields())
        before = [dict(f) for f in view.fields]

        with pytest.raises(ValueError, match="placeholder is 101 characters"):
            view.update_field("name", placeholder="x" * 101)

        assert view.fields == before

    @pytest.mark.parametrize(
        "field_id, changes, error, match",
        [
            ("nope", {"label": "x"}, ValueError, "no field has the id 'nope'"),
            ("name", {"type": "boolean"}, ValueError, "cannot change type of 'name'"),
            ("name", {"placeholdr": "x"}, TypeError, r"update_field\('name'\) has the key"),
        ],
    )
    async def test_what_it_refuses(self, field_id, changes, error, match):
        view = FormLayoutView(interaction=_make_interaction(), fields=self._fields())

        with pytest.raises(error, match=match):
            view.update_field(field_id, **changes)

    @staticmethod
    def _cities(*values):
        return [{"label": value.title(), "value": value} for value in values]

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView])
    async def test_a_new_default_fills_the_answer_the_change_dropped(self, cls):
        """The new default was seeded only for a field that had no answer before
        the call, so the answer the change dropped left the field empty."""
        field = {"id": "city", "type": "select", "options": self._cities("paris", "lyon")}
        view = cls(interaction=_make_interaction(), fields=[{**field, "default": "paris"}])

        view.update_field("city", options=self._cities("london", "leeds"), default="london")

        assert view.values["city"] == "london"

    async def test_a_declared_default_the_new_options_refuse_is_dropped(self):
        """Changing the options alone raised the constructor's error for the old
        default, whose fix named nothing about the call that made it stale."""
        field = {"id": "city", "type": "select", "options": self._cities("paris", "lyon")}
        view = FormLayoutView(
            interaction=_make_interaction(), fields=[{**field, "default": "paris"}]
        )

        view.update_field("city", options=self._cities("london", "leeds"))

        assert view.fields[0].get("default") is None
        assert "city" not in view.values

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView])
    async def test_an_edit_dialog_opened_before_a_change_is_checked_against_it(self, cls):
        """The modal parsed its answers against the fields as they were when it
        opened, so it stored a number and a pick the form no longer allowed, and
        Submit passed them."""
        from cascadeui.testing import stub_interaction

        view = cls(
            interaction=_make_interaction(),
            fields=[{"id": "age", "label": "Age", "type": "integer", "max_value": 100}],
        )
        modal = _build_form_modal(view, "Edit")

        view.update_field("age", max_value=10)
        await modal.submit(stub_interaction(), {"Age": "50"})

        assert view.values.get("age") is None
        assert view._field_errors["age"] == ["Must be at most 10"]

    async def test_a_pick_from_the_panel_as_it_was_keeps_the_answer(self):
        """A dropdown drawn before the change still offered the old option, and
        picking it stored an answer the field no longer offers."""
        from cascadeui.testing import pick

        view = FormView(interaction=_make_interaction(), fields=self._fields())
        await view.send()
        view.values["plan"] = "free"
        drawn = next(i for i in view.children if isinstance(i, discord.ui.Select))

        view.update_field("plan", options=[{"label": "Free", "value": "free"}])
        await pick(view, drawn, ["pro"])

        assert view.values["plan"] == "free"

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView])
    async def test_a_pop_back_offers_what_the_form_offered(self, cls):
        """The rebuilt form had its constructor's options again while the pick
        of a changed option came back with it, so Submit passed a value the
        form never showed."""
        from cascadeui import StatefulLayoutView, StatefulView, card
        from cascadeui.testing import pushed, stub_interaction, stub_message

        class Help(StatefulLayoutView if cls is FormLayoutView else StatefulView):
            def build_ui(self):
                if self._is_layout():
                    self.clear_items()
                    self.add_item(card("help"))
                    return None
                return {"embed": discord.Embed(title="help")}

        view = cls(user_id=1, fields=self._fields())
        view.message = stub_message()
        view.update_field(
            "plan", options=[{"label": "Free", "value": "free"}, {"label": "Z", "value": "z"}]
        )
        view.values["plan"] = "z"

        child = await pushed(view, Help)
        back = await child.pop(
            stub_interaction(type=discord.InteractionType.component, message=view.message)
        )

        assert [o["value"] for o in back.fields[1]["options"]] == ["free", "z"]
        assert back.values["plan"] == "z"

    async def test_clearing_an_optional_multi_select_is_kept(self):
        """The check that held a pick to the field read an empty pick as nothing
        still offered, so deselecting every option left the old answer."""
        from cascadeui.testing import pick

        view = FormView(
            interaction=_make_interaction(),
            fields=[
                {
                    "id": "tags",
                    "label": "Tags",
                    "type": "multi_select",
                    "options": [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}],
                }
            ],
        )
        await view.send()
        view.values["tags"] = ["a"]
        select = next(i for i in view.children if isinstance(i, discord.ui.Select))

        await pick(view, select, [])

        assert view.values["tags"] == []

    async def test_a_restored_answer_the_fields_refuse_is_dropped(self):
        """restore_nav_state() kept any value whose field id the form still
        declared, so a form rebuilt with other options took a pick none of them
        offers, and Submit passed it."""
        view = FormLayoutView(interaction=_make_interaction(), fields=self._fields())

        view.restore_nav_state({"values": {"plan": "gone", "name": "Ada"}})

        assert "plan" not in view.values
        assert view.values["name"] == "Ada"


class TestOnReturnShowsWhatItSet:
    """A form's restored answers were drawn before on_return() ran, so an answer
    it set showed on neither version: V2 drew the field unanswered, V1 marked
    the old option beside the new answer in the embed."""

    @staticmethod
    def _fields():
        return [
            {
                "id": "city",
                "label": "City",
                "type": "select",
                "options": [
                    {"label": "Paris", "value": "paris"},
                    {"label": "Lyon", "value": "lyon"},
                ],
            }
        ]

    @pytest.mark.parametrize("layout", [False, True], ids=["v1", "v2"])
    async def test_an_answer_on_return_sets_is_shown(self, layout):
        from cascadeui import StatefulLayoutView, StatefulView, card
        from cascadeui.testing import pushed, stub_interaction, stub_message

        base = FormLayoutView if layout else FormView

        class Form(base):
            async def on_return(self, result):
                if result is not None:
                    self.values["city"] = result

        class Picker(StatefulLayoutView if layout else StatefulView):
            def build_ui(self):
                if self._is_layout():
                    self.clear_items()
                    self.add_item(card("pick a city"))
                    return None
                return {"embed": discord.Embed(title="pick a city")}

        view = Form(user_id=1, fields=self._fields())
        view.message = stub_message()
        child = await pushed(view, Picker)
        back = await child.pop(
            stub_interaction(type=discord.InteractionType.component, message=view.message),
            result="lyon",
        )

        if layout:
            # Two short options draw as a row of buttons, the picked one highlighted.
            styles = {
                item.label: item.style
                for item in back.walk_children()
                if isinstance(item, discord.ui.Button) and item.label in ("Paris", "Lyon")
            }
            assert styles["Lyon"] != styles["Paris"]
            assert styles["Lyon"] == discord.ButtonStyle.primary
        else:
            select = next(i for i in back.children if isinstance(i, discord.ui.Select))
            assert [o.value for o in select.options if o.default] == ["lyon"]


class TestOnSubmitCrossFieldReject:
    """on_submit rejects a cross-field rule via set_form_error / set_field_error
    and keeps the form open. The submit flow no longer auto-exits after on_submit
    when on_submit set an error -- the setter's documented contract.
    """

    @staticmethod
    def _submit_button(view):
        walker = getattr(view, "walk_children", None)
        items = list(walker()) if callable(walker) else list(view.children)
        for item in items:
            if isinstance(item, StatefulButton) and getattr(item, "custom_id", "") == "form_submit":
                return item
        raise AssertionError("no submit button found")

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_set_field_error_in_on_submit_keeps_form_open(self, view_cls):
        class _RejectingForm(view_cls):
            async def on_submit(self, interaction, values):
                await self.set_field_error("age", "too young")

        view = _RejectingForm(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "label": "Age", "default": 5}],
        )
        view.refresh = AsyncMock()
        view.exit = AsyncMock()

        await self._submit_button(view).original_callback(_make_interaction())

        view.exit.assert_not_called()  # rejection keeps the form open
        assert view._field_errors.get("age") == ["too young"]

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_an_empty_form_error_keeps_the_form_open_as_it_shows(self, view_cls):
        """The error drew for anything but None and kept the form open only
        when it was not empty, so the form closed behind its own warning."""

        class _EmptyError(view_cls):
            async def on_submit(self, interaction, values):
                await self.set_form_error("")

        view = _EmptyError(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "label": "Age", "default": 5}],
        )
        view.refresh = AsyncMock()
        view.exit = AsyncMock()

        await self._submit_button(view).original_callback(_make_interaction())

        view.exit.assert_not_called()

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_clean_on_submit_still_auto_exits(self, view_cls):
        class _CleanForm(view_cls):
            async def on_submit(self, interaction, values):
                pass  # no error, no explicit exit -> the flow auto-exits

        view = _CleanForm(
            interaction=_make_interaction(),
            fields=[{"id": "age", "type": "integer", "label": "Age", "default": 5}],
        )
        view.refresh = AsyncMock()
        view.exit = AsyncMock()

        await self._submit_button(view).original_callback(_make_interaction())

        view.exit.assert_awaited_once()  # unchanged: a clean submit still exits


class TestFormReload:
    """reload() re-renders the V1 form embed instead of shipping an empty edit."""

    async def test_v1_reload_ships_the_embed(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
        )
        view.refresh = AsyncMock()
        await view.reload()
        embed = view.refresh.call_args.kwargs.get("embed")
        assert embed is not None  # was the empty-kwargs no-op before the fix

    async def test_a_v1_reload_whose_load_outlasts_the_close_ships(self):
        """reload() decides a late render still ships once on_load() returns,
        so the form's reload draws through its render body; the public
        redraw() would find the view closed and send nothing, leaving the
        frozen panel, as the paginator, tab, and wizard tests of this name pin."""
        from helpers import snapshot_edits

        from cascadeui import RenderOutcome

        building, release = asyncio.Event(), asyncio.Event()

        class _Loading(FormView):
            gate = False

            async def on_load(self):
                await super().on_load()
                if self.gate:
                    building.set()
                    await release.wait()

        view = _Loading(
            interaction=_make_interaction(),
            fields=[{"id": "n", "type": "text", "label": "Name"}],
            title="Profile",
        )
        await view.send()
        view.gate = True
        reload = asyncio.create_task(view.reload())
        await asyncio.wait_for(building.wait(), 2)
        await view.exit(delete_message=False)
        shipped = snapshot_edits(view)
        release.set()

        assert await asyncio.wait_for(reload, 2) is RenderOutcome.RENDERED
        assert [edit["embed"].title for edit in shipped] == ["Profile"]


class TestStatefulCallbackWiring:
    """Form controls route through the stateful callback wrapper.

    Assigning ``.callback`` after construction overwrites the wrapper that
    ``StatefulButton`` / ``StatefulSelect`` install, which drops the
    COMPONENT_INTERACTION dispatch and leaves ``_CURRENT_INTERACTION`` unbound,
    so every form refresh misses the acting-view fast path.
    """

    @staticmethod
    def _find(view, custom_id):
        walker = getattr(view, "walk_children", None)
        items = list(walker()) if walker else list(view.children)
        for item in items:
            if getattr(item, "custom_id", None) == custom_id:
                return item
        raise AssertionError(f"no component with custom_id {custom_id!r}")

    @staticmethod
    def _probe(view_cls, fields):
        seen = {}

        class _ProbeForm(view_cls):
            async def on_field_changed(self, field_id, old_value, new_value):
                seen["interaction"] = _CURRENT_INTERACTION.get()

        view = _ProbeForm(interaction=_make_interaction(), fields=fields)
        view.refresh = AsyncMock()
        return view, seen

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_boolean_button_binds_the_interaction(self, view_cls):
        view, seen = self._probe(view_cls, [{"id": "ok", "type": "boolean", "label": "Ready"}])
        interaction = _make_interaction()
        custom_id = "form_ok_yes" if view_cls is FormView else "form:pick_ok:yes"

        await self._find(view, custom_id).callback(interaction)

        assert seen["interaction"] is interaction

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_select_receives_values_through_the_wrapper(self, view_cls, monkeypatch):
        view, _ = self._probe(
            view_cls,
            [
                {
                    "id": "color",
                    "type": "select",
                    "label": "Color",
                    # A description keeps the dropdown on V2.
                    "options": [{"label": "Red", "value": "red", "description": "Warm"}],
                }
            ],
        )
        select = self._find(view, "form_color")
        monkeypatch.setattr(type(select), "values", property(lambda s: ["red"]))

        # The inner callback takes (interaction, values); only the wrapper
        # supplies the second argument.
        await select.callback(_make_interaction())

        assert view.values["color"] == "red"


class TestFormExtraItems:
    """``build_extra_items()`` adds controls a form keeps. A form had no such
    hook, and a V2 form rebuilds its tree on every field change, so a control
    a subclass added in ``__init__`` was gone after the first one."""

    @staticmethod
    def _form(view_cls):
        class _WithHelp(view_cls):
            def build_extra_items(self):
                help_button = StatefulButton(label="Help", custom_id="help", callback=AsyncMock())
                self.add_item(ActionRow(help_button) if view_cls is FormLayoutView else help_button)

        view = _WithHelp(
            interaction=_make_interaction(),
            fields=[{"id": "ok", "type": "boolean", "label": "Ready"}],
        )
        view.refresh = AsyncMock()
        return view

    @staticmethod
    def _ids(view):
        walker = getattr(view, "walk_children", None)
        return [
            getattr(item, "custom_id", None) for item in (walker() if walker else view.children)
        ]

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_an_extra_control_stays_through_a_field_change(self, view_cls):
        view = self._form(view_cls)
        assert "help" in self._ids(view)
        answer = "form_ok_yes" if view_cls is FormView else "form:pick_ok:yes"

        await TestStatefulCallbackWiring._find(view, answer).callback(_make_interaction())

        assert view.values["ok"] is True
        assert "help" in self._ids(view)

    @pytest.mark.parametrize("view_cls", [FormView, FormLayoutView])
    async def test_an_extra_control_stays_through_a_controls_rebuild(self, view_cls):
        view = self._form(view_cls)

        view.set_class_attribute("text_edit_button_label", "Type it")
        await view._update_form_display()

        assert "help" in self._ids(view)


class TestV1SelectReflectsValues:
    """V1 ships an embed edit rather than rebuilding its controls, and Discord
    re-renders a select from whatever the edit payload carries. Without a sync
    the option marks stay at whatever construction seeded them."""

    FIELDS = [
        {
            "id": "color",
            "label": "Colour",
            "type": "select",
            "options": [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}],
        }
    ]

    @staticmethod
    def _marks(view):
        for child in view.walk_children():
            if isinstance(child, discord.ui.Select):
                return {opt.value: opt.default for opt in child.options}
        return {}

    async def test_select_marks_follow_a_pick(self):
        view = FormView(fields=self.FIELDS, interaction=_make_interaction())
        view.values["color"] = "b"
        await view._update_form_display()
        assert self._marks(view) == {"a": False, "b": True}

    async def test_select_marks_follow_a_switch(self):
        view = FormView(fields=self.FIELDS, interaction=_make_interaction())
        view.values["color"] = "b"
        await view._update_form_display()
        view.values["color"] = "a"
        await view._update_form_display()
        assert self._marks(view) == {"a": True, "b": False}

    async def test_select_marks_follow_a_pop_restore(self):
        """The controls are built before the restored values arrive."""
        view = FormView(fields=self.FIELDS, interaction=_make_interaction())
        view.restore_nav_state({"values": {"color": "b"}})
        assert self._marks(view) == {"a": False, "b": True}

    async def test_multi_select_marks_follow_the_list(self):
        fields = [
            {
                "id": "tags",
                "label": "Tags",
                "type": "multi_select",
                "options": [{"label": "X", "value": "x"}, {"label": "Y", "value": "y"}],
            }
        ]
        view = FormView(fields=fields, interaction=_make_interaction())
        view.values["tags"] = ["x", "y"]
        await view._update_form_display()
        assert self._marks(view) == {"x": True, "y": True}

        view.values["tags"] = []
        await view._update_form_display()
        assert self._marks(view) == {"x": False, "y": False}


class TestSelectOptionValues:
    """A form's select options read like Dropdown's: an option without a
    ``value`` takes its label, where the form sent it with no value at all."""

    @staticmethod
    def _fields(kind, options):
        return [{"id": "color", "label": "Colour", "type": kind, "options": options}]

    @staticmethod
    def _select(view):
        return next(c for c in view.walk_children() if isinstance(c, discord.ui.Select))

    # A description keeps a V2 select a dropdown; with none, a few options are buttons.

    @pytest.mark.parametrize("form", [FormView, FormLayoutView])
    @pytest.mark.parametrize("kind", ["select", "multi_select"])
    def test_an_option_without_a_value_takes_its_label(self, form, kind):
        options = [{"label": "Red", "description": "Warm"}, {"label": "Blue", "value": "b"}]
        view = form(fields=self._fields(kind, options), interaction=_make_interaction())

        assert [o.value for o in self._select(view).options] == ["Red", "b"]

    async def test_an_option_button_without_a_value_picks_its_label(self):
        view = FormLayoutView(
            fields=self._fields("select", [{"label": "Red"}, {"label": "Blue", "value": "b"}]),
            interaction=_make_interaction(),
        )
        view._update_form_display = AsyncMock()

        await _option_button(view, "color", "Red").callback(_make_interaction())

        assert view.values["color"] == "Red"

    @pytest.mark.parametrize("form", [FormView, FormLayoutView])
    async def test_the_current_value_marks_an_option_named_by_its_label(self, form):
        view = form(
            fields=self._fields(
                "select", [{"label": "Red", "description": "Warm"}, {"label": "Blue"}]
            ),
            interaction=_make_interaction(),
        )
        view.values["color"] = "Blue"
        await view._update_form_display()

        assert {o.value: o.default for o in self._select(view).options} == {
            "Red": False,
            "Blue": True,
        }

    def test_a_repeated_value_names_the_field(self):
        options = [{"label": "Red", "value": "r"}, {"label": "Rose", "value": "r"}]

        # Refused where the field is read, before any control is built: a V2
        # form shows a few options as buttons, which no select would check.
        with pytest.raises(
            ValueError,
            match=r"^FormLayoutView fields\[0\] options 'Red' and 'Rose' share the value 'r' "
            r"\(field id='color'\)",
        ):
            FormLayoutView(fields=self._fields("select", options), interaction=_make_interaction())


class TestAFormRefusesWhatItCannotShow:
    """A form refuses, where it is built, a field it would store, show, or
    open wrong: each of these constructed and failed later, quietly or in
    front of the person who clicked."""

    @staticmethod
    def _form(fields, form=FormLayoutView):
        return form(fields=fields, interaction=_make_interaction())

    @pytest.mark.parametrize(
        "second",
        [{"id": "name", "label": "Last"}, {"id": "name", "type": "boolean"}],
        ids=["text_field", "boolean_field"],
    )
    def test_two_fields_with_one_id_are_refused(self, second):
        """The second field's value overwrote the first's under the shared id."""
        with pytest.raises(ValueError, match=r"fields\[0\] and fields\[1\] share the id 'name'"):
            self._form([{"id": "name", "label": "First"}, second])

    def test_more_multi_select_defaults_than_max_values_are_refused(self):
        """Discord refuses a select with more options marked default than it takes."""
        options = [{"label": c, "value": c} for c in "abc"]
        field = {"id": "t", "type": "multi_select", "options": options, "max_values": 2}
        with pytest.raises(ValueError, match="3 default values and max_values=2"):
            self._form([{**field, "default": ["a", "b", "c"]}])
        self._form([{**field, "default": ["a", "b"]}])

    def test_a_default_given_twice_marks_its_option_once(self):
        """Discord counts the options marked default, and a value listed twice marks one."""
        options = [{"label": c, "value": c} for c in "ab"]
        field = {"id": "t", "type": "multi_select", "options": options, "max_values": 1}
        self._form([{**field, "default": ["a", "a"]}])

    def test_a_default_is_measured_as_the_dialog_shows_it(self):
        """The edit modal shows the parsed value, so "007" shows as "7" and fits
        max_length=2, while 5 shows as "5.0" and does not; the refusal names the
        field, not the modal's input."""
        self._form(
            [{"id": "n", "label": "N", "type": "integer", "default": "007", "max_length": 2}]
        )
        shown = r"field 'n' \(its default shows as '5\.0'\): default is 3 characters, longer"
        with pytest.raises(ValueError, match=shown):
            self._form([{"id": "n", "label": "N", "type": "float", "default": 5, "max_length": 2}])

    @pytest.mark.parametrize(
        "bounds, match",
        [({"max_length": 3}, "longer than max_length=3"), ({"min_length": 5}, "shorter")],
        ids=["over_max", "under_min"],
    )
    def test_a_text_default_outside_its_bounds_is_refused(self, bounds, match):
        """The edit modal shows the default as typed text, which Discord refuses there."""
        with pytest.raises(ValueError, match=f"field 'n'.*{match}"):
            self._form([{"id": "n", "label": "Name", "default": "abcd", **bounds}])

    def test_two_form_fields_with_one_id_are_refused(self):
        from cascadeui import FormField

        with pytest.raises(ValueError, match="share the id 'name'"):
            self._form([FormField(id="name", label="First"), FormField(id="name", label="Last")])

    @pytest.mark.parametrize(
        "option, error, shown",
        [
            ({"value": "x"}, TypeError, "label must be a non-empty string"),
            ({"label": ""}, ValueError, "label must be a non-empty string"),
            ({"label": "   "}, ValueError, "label must be a non-empty string"),
            ({"label": "Five", "value": 5}, TypeError, "value must be a non-empty string"),
        ],
        ids=["no_label", "empty_label", "label_of_spaces", "number_value"],
    )
    def test_an_option_without_a_text_label_or_value_is_refused(self, option, error, shown):
        """Discord refused a label-less option at send, and sends a pick back
        as text, so a number value never matched what the form compared."""
        field = {"id": "c", "label": "C", "type": "select", "options": [option]}
        with pytest.raises(error, match=rf"options\[0\] {shown}"):
            self._form([field])

    @pytest.mark.parametrize("key, meant", [("valeu", "value"), ("descripton", "description")])
    def test_an_option_key_a_letter_off_one_the_form_reads_is_refused(self, key, meant):
        """ "valeu" stored the label, which the value defaults to."""
        option = {"label": "Red", key: "r"}
        field = {"id": "c", "label": "C", "type": "select", "options": [option]}
        with pytest.raises(
            TypeError,
            match=rf"options\[0\] has the key '{key}', which is not read\. "
            rf"Did you mean '{meant}'\?",
        ):
            self._form([field])

    @pytest.mark.parametrize(
        "field, error, shown",
        [
            (
                {"type": "select", "default": "zz", "options": [{"label": "US", "value": "us"}]},
                ValueError,
                "'zz' is not the value of any of its options",
            ),
            (
                {"type": "multi_select", "default": ["a", "q"], "options": [{"label": "a"}]},
                ValueError,
                "'q' is not the value of any of its options",
            ),
            ({"type": "boolean", "default": "yes"}, TypeError, "must be True or False"),
            ({"type": "integer", "default": "abc"}, ValueError, "Must be a whole number"),
            ({"type": "integer", "default": 5, "min_value": 10}, ValueError, "at least 10"),
            ({"type": "date", "default": "tomorrow"}, ValueError, "Must be a date like"),
            ({"type": "float", "default": float("nan")}, ValueError, "finite number"),
        ],
        ids=[
            "select",
            "multi_select",
            "boolean",
            "integer_text",
            "integer_range",
            "date",
            "float_nan",
        ],
    )
    def test_a_default_the_field_cannot_hold_is_refused(self, field, error, shown):
        """Each showed as set, passed required, and reached on_submit."""
        with pytest.raises(error, match=shown):
            self._form([{"id": "f", "label": "F", **field}])

    def test_a_default_is_seeded_in_the_shape_input_gives(self):
        import datetime

        view = self._form(
            [
                {"id": "n", "label": "N", "type": "integer", "default": "7"},
                {"id": "d", "label": "D", "type": "date", "default": datetime.date(2026, 1, 2)},
                {"id": "t", "label": "T", "default": 5},
                {
                    "id": "one",
                    "label": "One",
                    "type": "multi_select",
                    "default": "b",
                    "options": [{"label": "a"}, {"label": "b"}],
                },
                {
                    "id": "set",
                    "label": "Set",
                    "type": "multi_select",
                    "default": {"b", "a"},
                    "options": [{"label": "a"}, {"label": "b"}],
                },
                {"id": "ok", "label": "Ok", "type": "boolean", "default": False},
            ]
        )

        assert view.values == {
            "n": 7,
            "d": "2026-01-02",
            "t": "5",
            "one": ["b"],
            "set": ["a", "b"],
            "ok": False,
        }

    @pytest.mark.parametrize(
        "extra, shown",
        [
            ({"placeholder": "p" * 150}, "placeholder is 150 characters"),
            ({"min_length": 10, "max_length": 5}, "min_length=10 is above max_length=5"),
            ({"default": "d" * 5000}, "default is 5000 characters"),
            ({"style": "long"}, "style must be a discord.TextStyle"),
        ],
        ids=["placeholder", "min_above_max", "long_default", "style"],
    )
    @pytest.mark.parametrize("form", [FormView, FormLayoutView])
    def test_an_input_the_edit_modal_refuses_is_refused_when_the_form_is_built(
        self, form, extra, shown
    ):
        """The modal is built when Edit is clicked, so these raised there and
        the person got the error reply instead of the modal."""
        with pytest.raises((TypeError, ValueError), match=shown):
            self._form([{"id": "n", "label": "N", **extra}], form=form)

    def test_an_edit_label_longer_than_a_modal_title_is_refused_with_the_class(self):
        with pytest.raises(
            ValueError, match="also the edit modal's title, which Discord caps at 45"
        ):

            class TooLong(FormLayoutView):
                text_edit_button_label = "Edit every one of the profile fields in one go!"

    def test_an_edit_label_set_on_one_form_is_checked_too(self):
        view = self._form([{"id": "n", "label": "N"}])

        with pytest.raises(ValueError, match="caps at 45"):
            view.set_class_attribute("text_edit_button_label", "x" * 46)
        view.set_class_attribute("text_edit_button_label", "x" * 45)

    def test_an_edit_label_past_any_button_label_names_the_modal_title(self):
        """The button cap (80) is checked after the title cap (45), so a long label
        is told the limit it actually has to meet."""
        with pytest.raises(ValueError, match="caps at 45"):
            type("_Long", (FormLayoutView,), {"text_edit_button_label": "x" * 81})

    def test_an_empty_edit_label_is_refused_with_the_class(self):
        """It reached the edit modal, which raised naming its own title."""
        with pytest.raises(ValueError, match=r"text_edit_button_label is empty"):
            type("_Blank", (FormLayoutView,), {"text_edit_button_label": ""})

    async def test_set_field_error_refuses_a_field_the_form_does_not_have(self):
        """The error showed nowhere and kept the form open after Submit."""
        view = self._form([{"id": "email", "label": "Email"}])

        with pytest.raises(ValueError, match=r"no field has the id 'emial'.*\['email'\]"):
            await view.set_field_error("emial", "Taken")
        assert view._field_errors == {}

    @pytest.mark.parametrize("message", [404, None])
    async def test_set_field_error_refuses_a_message_that_is_not_text(self, message):
        """It stored the message and raised from the render, naming neither the
        method nor the argument, and every later render of the form raised
        the same way until the error was cleared."""
        view = self._form([{"id": "email", "label": "Email"}])

        with pytest.raises(TypeError, match=r"set_field_error: each message must be a str"):
            await view.set_field_error("email", message)
        assert view._field_errors == {}
        await view.set_form_error("Fix the email")  # the form still renders

    @pytest.mark.parametrize("form_type", [FormLayoutView, FormView])
    @pytest.mark.parametrize("kind", ["integer", "float", "date"])
    async def test_a_secret_answer_that_does_not_read_is_not_shown(self, form_type, kind):
        """The line under a refused answer quoted what was typed, so a secret
        field's showed in the clear on a panel everyone reads."""
        from cascadeui.testing import click

        view = form_type(
            fields=[{"id": "pin", "label": "PIN", "type": kind, "secret": True}],
            interaction=_make_interaction(),
        )
        await view.send()
        edit = next(
            item
            for item in view.walk_children()
            if (getattr(item, "label", None) or "").startswith("Edit")
        )
        opened = await click(view, edit)
        await opened.modals[0].submit(_make_interaction(), {"PIN": "hunter2"})
        after_edit = str(view._field_errors)
        await click(view, "Submit")

        assert "Must be" in after_edit and "hunter2" not in after_edit
        assert "Must be" in str(view._field_errors) and "hunter2" not in str(view._field_errors)

    def test_a_secret_default_the_field_refuses_stays_out_of_the_error(self):
        with pytest.raises(ValueError, match="a default which the field refuses") as caught:
            FormLayoutView(
                fields=[
                    {
                        "id": "p",
                        "label": "P",
                        "type": "integer",
                        "secret": True,
                        "default": "hunter2",
                    }
                ],
                interaction=_make_interaction(),
            )
        assert "hunter2" not in str(caught.value)

    async def test_the_default_submit_reply_masks_a_secret_field(self):
        view = self._form(
            [{"id": "user", "label": "User"}, {"id": "pw", "label": "Pw", "secret": True}]
        )
        interaction = _make_interaction()

        await view.on_submit(interaction, {"user": "ada", "pw": "hunter2"})

        sent = interaction.response.send_message.call_args.args[0]
        assert "hunter2" not in sent and "ada" in sent and "\N{BULLET}" * 8 in sent


class TestWhatTheFormShows:
    """The form's lines and its default reply read as the person sees the
    form: a picked option by its label, the answers in the form's own lines,
    and a form-level message under the title."""

    _OPTIONS = [{"label": "Player", "value": "p1"}, {"label": "Coach", "value": "c1"}]

    _cards = staticmethod(_card_texts)

    def _fields(self):
        return [
            {"id": "role", "label": "Role", "type": "select", "options": self._OPTIONS},
            {"id": "tags", "label": "Tags", "type": "multi_select", "options": self._OPTIONS},
        ]

    def test_a_picked_option_shows_by_its_label_on_v2(self):
        """The line read 'Role: c1', the option's value, not what was picked."""

        class _InDialog(FormLayoutView):
            fields_in_modal = True

        view = _InDialog(interaction=_make_interaction(), title="Sign up", fields=self._fields())
        view.values.update(role="c1", tags=["p1", "c1"])
        view._rebuild_display()

        assert self._cards(view) == [
            ["## Sign up", "**Role**\n> Coach", "**Tags**\n> Player, Coach"]
        ]
        assert view.values == {"role": "c1", "tags": ["p1", "c1"]}

    _TYPED = [
        {"id": "email", "label": "Email"},
        {"id": "bio", "label": "Bio"},
        {"id": "pin", "label": "Pin", "secret": True},
    ]

    def test_a_typed_answer_shows_as_typed(self):
        """An email lost its asterisks, and a line starting "# " became a heading."""
        view = FormLayoutView(interaction=_make_interaction(), title="Join", fields=self._TYPED)
        view.values.update(email="a*b*c@x.com", bio="# Hi", pin="*1*")
        view._rebuild_display()

        shown = "\n".join(text for card in self._cards(view) for text in card)
        assert "**Email**\n> a\\*b\\*c@x.com" in shown and "**Bio**\n> \\# Hi" in shown
        assert "**Pin**\n> " + "\N{BULLET}" * 8 in shown
        assert view.values["email"] == "a*b*c@x.com"
        assert "Email: a\\*b\\*c@x.com" in view._summary_lines(view.values)

    def test_a_label_keeps_the_formatting_its_form_gave_it(self):
        option = [{"label": "**Gold** tier", "value": "gold"}]
        view = FormLayoutView(
            interaction=_make_interaction(),
            title="Join",
            fields=[{"id": "tier", "label": "Tier", "type": "select", "options": option}],
        )
        assert view._format_field_value(view.fields[0], "gold") == "**Gold** tier"

    def test_an_error_quotes_what_was_typed_as_typed(self):
        field = {"id": "age", "label": "Age", "type": "integer"}
        view = FormLayoutView(interaction=_make_interaction(), title="Join", fields=[field])
        _, error = _parse_field_value(field, "_12_")
        assert error == "Must be a whole number, got '\\_12\\_'"

    @pytest.mark.parametrize("own_rules", [False, True], ids=["default", "subclass"])
    async def test_a_typed_mention_notifies_nobody_unless_the_form_says_so(self, own_rules):
        """The card showed a typed @everyone under the bot's own rules, which notify."""
        rules = discord.AllowedMentions(users=True)

        class Signup(FormLayoutView):
            if own_rules:
                allowed_mentions = rules

        view = Signup(interaction=_make_interaction(), title="Join", fields=self._TYPED)
        view._message = MagicMock(id=999)
        view._message.edit = AsyncMock(return_value=view._message)
        view.values["email"] = "@everyone"
        view._rebuild_display()

        await view.refresh()

        sent = view._message.edit.call_args.kwargs["allowed_mentions"]
        expected = rules if own_rules else discord.AllowedMentions.none()
        assert sent.to_dict() == expected.to_dict()

    def test_a_refused_default_is_quoted_plainly_in_the_traceback(self):
        field = {"id": "age", "label": "Age", "type": "integer", "default": "a_b"}
        with pytest.raises(ValueError, match=r"got 'a_b'$"):
            FormLayoutView(interaction=_make_interaction(), title="Join", fields=[field])

    def test_an_answer_of_markdown_takes_no_more_room_than_any_other(self):
        """Escaping after the cut let 100 asterisks show as 200 characters."""
        shown = _as_typed("*" * 150)
        assert len(shown) <= 100 and shown.endswith("\N{HORIZONTAL ELLIPSIS}")
        assert shown.startswith("\\*" * 40)
        assert _as_typed("*" * 50) == "\\*" * 50
        assert _as_typed("a" * 100) == "a" * 100

    def test_a_picked_option_button_is_the_one_highlighted(self):
        view = FormLayoutView(
            interaction=_make_interaction(), title="Sign up", fields=self._fields()
        )
        view.values.update(role="c1", tags=["p1", "c1"])
        view._rebuild_display()

        styles = {label: _option_button(view, "role", label).style for label in ("Player", "Coach")}
        assert styles == {
            "Player": discord.ButtonStyle.secondary,
            "Coach": discord.ButtonStyle.primary,
        }
        tags = next(c for c in view.walk_children() if isinstance(c, StatefulSelect))
        assert {o.label: o.default for o in tags.options} == {"Player": True, "Coach": True}
        assert self._cards(view) == [["## Sign up", "**Role**", "**Tags**"]]

    def test_a_picked_option_shows_by_its_label_on_v1(self):
        view = FormView(
            interaction=_make_interaction(),
            fields=[{"id": "role", "label": "Role", "type": "select", "options": self._OPTIONS}],
        )
        view.values["role"] = "p1"

        embed = view._build_form_embed()

        assert [field.value for field in embed.fields] == ["Player"]

    async def test_the_default_reply_lists_the_answers_as_the_form_shows_them(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {"id": "name", "label": "Name"},
                {"id": "role", "label": "Role", "type": "select", "options": self._OPTIONS},
                {"id": "news", "label": "Newsletter", "type": "boolean"},
                {"id": "pw", "label": "Password", "secret": True},
                {"id": "bio", "label": "Bio"},
            ],
        )
        interaction = _make_interaction()

        await view.on_submit(
            interaction, {"name": "Ada", "role": "c1", "news": False, "pw": "hunter2", "bio": None}
        )

        call = interaction.response.send_message.call_args
        assert call.args[0] == (
            "Submitted.\n\nName: Ada\nRole: Coach\nNewsletter: No\n"
            f"Password: {chr(0x2022) * 8}\nBio: Not set"
        )
        assert call.kwargs["ephemeral"] is True

    async def test_the_default_reply_keeps_the_forms_groups(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "a", "label": "A", "group": "Identity"}, {"id": "b", "label": "B"}],
        )
        interaction = _make_interaction()

        await view.on_submit(interaction, {"a": "x", "b": None})

        sent = interaction.response.send_message.call_args.args[0]
        assert sent == "Submitted.\n\n**Identity**\nA: x\nB: Not set"

    async def test_the_default_reply_is_cut_to_discords_message_limit(self):
        """Thirty long answers made the reply one Discord refuses."""
        fields = [{"id": f"f{n}", "label": f"Field {n}", "group": f"G{n // 5}"} for n in range(30)]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        interaction = _make_interaction()

        await view.on_submit(interaction, {f"f{n}": "x" * 4000 for n in range(30)})

        sent = interaction.response.send_message.call_args.args[0]
        assert len(sent) == 2000 and sent.endswith("\N{HORIZONTAL ELLIPSIS}")

    @pytest.mark.parametrize("grouped", [False, True], ids=["ungrouped", "grouped"])
    async def test_a_form_message_sits_under_the_title(self, grouped):
        """An ungrouped form drew the message above its title."""
        field = {"id": "n", "label": "Name"}
        if grouped:
            field["group"] = "Identity"
        view = FormLayoutView(interaction=_make_interaction(), title="Sign up", fields=[field])
        view.refresh = AsyncMock()

        await view.set_form_error("Fix the dates.")

        (card,) = self._cards(view)
        title, message = card[0].split("\n")
        assert title == "## Sign up"
        assert message.endswith("Fix the dates.")
        assert card[-1] == "**Name**\n> -# Not set"

    async def test_a_form_without_a_message_shows_none(self):
        view = FormLayoutView(
            interaction=_make_interaction(), title="Sign up", fields=[{"id": "n", "label": "Name"}]
        )
        view.refresh = AsyncMock()
        await view.set_form_error("Fix the dates.")

        await view.set_form_error(None)

        assert self._cards(view) == [["## Sign up", "**Name**\n> -# Not set"]]


# // ========================================( Long answers )======================================== // #


class TestALongAnswerShowsCut:
    """A text input takes 4000 characters; the form shows each answer cut at
    100 and keeps it whole in ``values`` and the Edit modal. Shown whole, a
    V2 form's redraw after the modal's submit raised at Discord's text cap,
    and a V1 group passed an embed field's 1024."""

    _LONG = "Support main for six seasons on the late-night team. " * 80

    @staticmethod
    def _bound(view):
        message = MagicMock(id=999)
        message.edit = AsyncMock(return_value=message)
        view._message = message
        return message

    async def test_a_v2_form_redraws_after_a_4000_character_answer(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            title="Sign up",
            fields=[{"id": "name", "label": "Name"}, {"id": "bio", "label": "Bio"}],
            user_id=100,
        )
        message = self._bound(view)
        edit = next(
            b
            for b in view.walk_children()
            if isinstance(b, discord.ui.Button) and b.label == "Edit"
        )
        clicked = _make_interaction(user_id=100, message=message)
        await view._scheduled_task(edit, clicked)
        modal = clicked.response.send_modal.call_args.args[0]
        answer = self._LONG[:4000]

        assert await modal.submit(_make_interaction(user_id=100), {"Name": "Ada", "Bio": answer})

        assert message.edit.await_count == 1
        assert view.values["bio"] == answer
        (bio,) = [t for card in _card_texts(view) for t in card if "**Bio**" in t]
        shown = bio.split("**Bio**\n> ", 1)[1]
        assert len(shown) <= 100 and shown.endswith("\N{HORIZONTAL ELLIPSIS}")
        assert answer.startswith(shown[:-1])
        reopened = _build_form_modal(view, "Edit")
        assert {item.text: item.component.default for item in reopened.children}["Bio"] == answer

    def test_a_short_answer_shows_whole(self):
        view = FormLayoutView(
            interaction=_make_interaction(), fields=[{"id": "bio", "label": "Bio"}]
        )
        view.values["bio"] = "x" * 100
        view._rebuild_display()
        assert f"**Bio**\n> {'x' * 100}" in _card_texts(view)[0]

    def test_picks_and_a_draft_show_cut_too(self):
        options = [{"label": f"Option {'o' * 40} {k}", "value": str(k)} for k in range(5)]
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {"id": "tags", "label": "Tags", "type": "multi_select", "options": options},
                {"id": "age", "label": "Age", "type": "integer"},
            ],
        )
        tags = view._format_field_value(view.fields[0], [str(k) for k in range(5)])
        view._raw_drafts["age"] = "9" * 300
        (age,) = [
            line for line in view._format_field_lines(view.fields[1]) if line.startswith("Age")
        ]
        assert len(tags) <= 100 and tags.endswith("\N{HORIZONTAL ELLIPSIS}")
        assert len(age.split(": ", 1)[1]) == 100

    def test_the_default_reply_shows_each_answer_cut(self):
        view = FormLayoutView(
            interaction=_make_interaction(), fields=[{"id": "bio", "label": "Bio"}]
        )
        (line,) = view._summary_lines({"bio": self._LONG})
        assert line == "Bio: " + view._format_field_value(view.fields[0], self._LONG)
        assert len(line) <= len("Bio: ") + 100

    def test_a_v1_group_past_an_embed_field_goes_on_in_another(self):
        label = lambda k: f"{k}".ljust(45, "L")  # noqa: E731
        options = [{"label": "o" * 100, "value": "v"}]
        fields = [{"id": f"t{k}", "label": label(f"T{k}"), "group": "G"} for k in range(5)]
        fields += [
            {
                "id": f"s{k}",
                "label": label(f"S{k}"),
                "type": "select",
                "options": options,
                "group": "G",
            }
            for k in range(4)
        ]
        view = FormView(interaction=_make_interaction(), fields=fields)
        view.values.update({f"t{k}": self._LONG for k in range(5)})
        view.values.update({f"s{k}": "v" for k in range(4)})
        view._field_errors = {f"t{k}": ["Must be at most 120"] for k in range(5)}

        embed = view._build_form_embed()

        assert [f.name for f in embed.fields] == ["**G**", "​"]
        assert all(len(f.value) <= 1024 for f in embed.fields)
        shown = "\n".join(f.value for f in embed.fields)
        assert all(label(f"T{k}") in shown for k in range(5))
        assert all(label(f"S{k}") in shown for k in range(4))


# // ========================================( Misspelled field keys )======================================== // #


class TestAMisspelledFieldKeyIsRefused:
    """A field dict key one or two letters off a key the form reads is refused.

    A ``"requried"`` field was optional with nothing to show the key was
    ignored; ``FormField(requried=...)`` already raised.
    """

    @pytest.mark.parametrize(
        "key, meant",
        [
            ("requried", "required"),
            ("lable", "label"),
            ("placholder", "placeholder"),
            ("validate", "validators"),
        ],
    )
    def test_a_near_miss_names_the_key(self, key, meant):
        field = {"id": "name", "label": "Name", key: True}
        with pytest.raises(
            TypeError,
            match=rf"FormLayoutView fields\[0\] has the key '{key}', which is not read\. "
            rf"Did you mean '{meant}'\?",
        ):
            FormLayoutView(interaction=_make_interaction(), fields=[field])

    def test_a_key_of_your_own_is_kept(self):
        field = {"id": "name", "label": "Name", "help": "Your display name"}
        view = FormLayoutView(interaction=_make_interaction(), fields=[field])
        assert view.fields[0]["help"] == "Your display name"


# // ========================================( fields= read once )======================================== // #


class TestFieldsGivenAsAGenerator:
    """``fields=`` from a generator is kept as a list for the rebuild.

    The kwargs snapshot held the spent generator, so the form ``pop()`` or
    the Continue rebuilt had no fields.
    """

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView], ids=["V1", "V2"])
    def test_the_rebuild_reads_the_same_fields(self, cls):
        view = cls(
            interaction=_make_interaction(),
            fields=({"id": n, "type": "boolean", "label": n.upper()} for n in "ab"),
        )
        rebuilt = cls(interaction=_make_interaction(), **view._init_kwargs)
        assert [f["id"] for f in rebuilt.fields] == ["a", "b"]

    def test_a_list_is_kept_as_given(self):
        fields = [{"id": "a", "type": "boolean", "label": "A"}]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        assert view._init_kwargs["fields"] is fields


class TestTheFormDisplayReportsItsRender:
    """``FormLayoutView._update_form_display()`` returned ``None`` where the
    V1 form returns the render's outcome."""

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView], ids=["V1", "V2"])
    async def test_it_returns_the_outcome(self, cls):
        from cascadeui import RenderOutcome

        view = cls(
            interaction=_make_interaction(),
            fields=[{"id": "ok", "type": "boolean", "label": "Ready"}],
        )
        view.refresh = AsyncMock(return_value=RenderOutcome.RENDERED)

        assert await view._update_form_display() is RenderOutcome.RENDERED


# // ========================================( The V2 card )======================================== // #


class TestTheV2FormCard:
    """A V2 form is one card: the title, each group's answers beside an Edit
    button, each pick as buttons, a dropdown, or a toggle, then Submit."""

    @staticmethod
    def _choice(n, label="Option"):
        return {
            "id": f"pick{n}",
            "label": f"Pick {n}",
            "type": "select",
            "options": [{"label": f"{label} {i}", "value": f"v{i}"} for i in range(5)],
        }

    def test_selects_become_dropdowns_when_buttons_would_pass_the_component_cap(self):
        fields = [self._choice(n) for n in range(6)]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        selects = [c for c in view.walk_children() if isinstance(c, StatefulSelect)]
        assert [s.custom_id for s in selects] == [f"form_pick{n}" for n in range(6)]
        assert view.total_components <= 40

    def test_a_few_selects_stay_buttons(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=[self._choice(0)])

        assert not [c for c in view.walk_children() if isinstance(c, StatefulSelect)]
        assert _option_button(view, "pick0", "Option 3").label == "Option 3"

    def test_a_select_too_long_for_a_button_keeps_its_dropdown(self):
        field = {
            "id": "pick",
            "label": "Pick",
            "type": "select",
            "options": [{"label": "x" * 81, "value": "a"}, {"label": "B", "value": "b"}],
        }
        view = FormLayoutView(interaction=_make_interaction(), fields=[field])

        assert any(isinstance(c, StatefulSelect) for c in view.walk_children())

    def test_an_unanswered_boolean_highlights_neither_button(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "news", "label": "Newsletter", "type": "boolean"}],
        )

        def picked():
            return [
                label
                for label in ("Yes", "No")
                if _option_button(view, "news", label).style is discord.ButtonStyle.primary
            ]

        assert "**Newsletter**" in _card_texts(view)[0]
        assert picked() == []

        view.values["news"] = False
        view._rebuild_display()
        assert picked() == ["No"]

    @pytest.mark.parametrize(
        "answer, style, says",
        [
            (None, discord.ButtonStyle.secondary, "Not set"),
            (False, discord.ButtonStyle.danger, "Off"),
            (True, discord.ButtonStyle.success, "On"),
        ],
    )
    def test_a_big_form_shows_a_boolean_as_one_button(self, answer, style, says):
        """It was a red Off while unanswered too, as if someone had turned it off."""
        fields = [{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(10)]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        view.values["b0"] = answer
        view._rebuild_display()

        button = _toggle(view, "b0")
        assert (button.label, button.style) == (says, style)
        assert "**B0**" in _card_texts(view)[0]

    def test_typed_answers_are_quoted_a_line_at_a_time(self):
        """One that started a line with a heading's mark would be drawn as one."""
        fields = [{"id": f"t{n}", "label": f"T{n}"} for n in range(5)]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        view.values["t0"] = "one\n# two\n\n> three"
        view._rebuild_display()

        texts = _card_texts(view)[0]
        assert texts[1] == "**T0**\n> one\n> \\# two\n> \n> \\> three"
        # A Section takes three texts, and the rest follow it.
        (section,) = [c for c in view.walk_children() if isinstance(c, discord.ui.Section)]
        assert len(section.children) == 3
        assert texts[2:] == [f"**T{n}**\n> -# Not set" for n in range(1, 5)]

    async def test_a_second_persons_same_pick_does_not_take_it_back(self):
        """Two people picking one answer from one screen left the field empty."""
        option = [{"label": "Red", "value": "red"}, {"label": "Blue", "value": "blue"}]

        class Shared(FormLayoutView):
            owner_only = False

        fields = [{"id": "team", "label": "Team", "type": "select", "options": option}]
        view = _on_a_message(Shared(interaction=_make_interaction(), fields=fields))

        async def on_its_way(**kwargs):
            # The second click arrives while the first one's redraw is on its way.
            await until(lambda: view._clicks_received >= 2)

        view.refresh.side_effect = on_its_way
        red = _option_button(view, "team", "Red")
        await asyncio.gather(
            view._scheduled_task(red, _make_interaction(user_id=1)),
            view._scheduled_task(red, _make_interaction(user_id=7)),
        )
        assert view.values["team"] == "red"

        # Clicked once it is highlighted, it is taken back.
        await view._scheduled_task(
            _option_button(view, "team", "Red"), _make_interaction(user_id=7)
        )
        assert view.values["team"] is None

    @pytest.mark.parametrize("grouped", [True, False])
    def test_a_form_answered_in_the_modal_leaves_the_extras_their_room(self, grouped):
        """Extras that fit beside the card as it is drawn are not refused for a fuller one."""

        class Rules(FormLayoutView):
            fields_in_modal = True

            def build_extra_items(self):
                for n in range(32):
                    self.add_item(discord.ui.TextDisplay(f"Rule {n}"))

        fields = [{"id": f"t{n}", "label": f"T{n}"} for n in range(5)]
        if grouped:
            fields = [{**field, "group": field["id"]} for field in fields]
        view = Rules(interaction=_make_interaction(), fields=fields)
        assert view.total_components <= 40
        assert "**T0:** Not set" in _card_texts(view)[0][1]

    def test_a_form_too_big_for_the_full_card_keeps_its_option_buttons(self):
        """The answers and the yes/no fields give way first."""
        options = [{"label": f"O{n}", "value": str(n)} for n in range(4)]
        fields = [{"id": f"t{n}", "label": f"T{n}"} for n in range(4)]
        fields += [{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(4)]
        fields += [
            {"id": f"s{n}", "label": f"S{n}", "type": "select", "options": options}
            for n in range(2)
        ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        assert not [c for c in view.walk_children() if isinstance(c, StatefulSelect)]
        assert _toggle(view, "b0").label == "Not set"

    def test_a_list_after_a_blank_line_shows_as_typed(self):
        """A lone backslash stood on the blank line, and the dash still made a bullet."""
        view = FormLayoutView(interaction=_make_interaction(), fields=[{"id": "t", "label": "T"}])
        view.values["t"] = "One.\n\n- a list"
        view._rebuild_display()
        assert _card_texts(view)[0][1] == "**T**\n> One.\n> \n> \\- a list"

    def test_an_answer_of_many_lines_takes_no_more_room(self):
        """The cut counts the quote marks, two characters for each line."""
        view = FormLayoutView(interaction=_make_interaction(), fields=[{"id": "t", "label": "T"}])
        view.values["t"] = "a\n" * 200
        view._rebuild_display()
        assert len(_card_texts(view)[0][1].split("\n", 1)[1]) <= 102

    def test_an_options_mark_does_not_start_a_heading(self):
        """In the card that lists every answer, a label starts its line."""

        class Listed(FormLayoutView):
            fields_in_modal = True

        labels = ["# 1 Gold", "- none -", "**Gold** tier"]
        option = [{"label": label, "value": label} for label in labels]
        shown = []
        for label in labels:
            view = Listed(
                interaction=_make_interaction(),
                fields=[
                    {
                        "id": "r",
                        "label": "R",
                        "type": "select",
                        "options": option,
                        "default": label,
                    }
                ],
            )
            shown.append(_card_texts(view)[0][1].split("\n> ")[1])
        assert shown == ["\\# 1 Gold", "\\- none -", "**Gold** tier"]

    HELPED = [
        {"id": "name", "label": "Name", "description": "As on your card."},
        {
            "id": "role",
            "label": "Role",
            "type": "select",
            "options": [{"label": "Tank"}, {"label": "Healer"}],
            "description": "Once a week.",
        },
        {
            "id": "days",
            "label": "Days",
            "type": "multi_select",
            "options": [{"label": "Monday"}, {"label": "Friday"}],
            "description": "Every day\nyou can play.",
        },
        {"id": "alerts", "label": "Alerts", "type": "boolean", "description": "An hour before."},
    ]

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView])
    def test_a_description_shows_where_its_field_is_answered(self, cls):
        """The help of a pick was in neither the panel nor the Edit modal."""

        def shown(view):
            if cls is FormLayoutView:
                return "\n".join(text for texts in _card_texts(view) for text in texts)
            return "\n".join(field.value for field in view._build_form_embed().fields)

        view = cls(interaction=_make_interaction(), fields=self.HELPED)
        text = shown(view)
        for line in ("-# Once a week.", "-# Every day", "-# you can play.", "-# An hour before."):
            assert line in text.split("\n")
        # The Edit modal shows a typed field's.
        assert "As on your card." not in text

        whole = type("Whole", (cls,), {"fields_in_modal": True})
        text = shown(whole(interaction=_make_interaction(), fields=self.HELPED))
        assert "Once a week." not in text and "An hour before." not in text

    @pytest.mark.parametrize("labelled", [True, False])
    def test_the_dense_card_shows_every_description(self, labelled):
        view = FormLayoutView(interaction=_make_interaction(), fields=self.HELPED)
        card = view._dense_card(labelled=labelled)
        text = "\n".join(c.content for c in card.walk_children() if hasattr(c, "content"))

        for line in ("-# Once a week.", "-# Every day", "-# An hour before."):
            assert line in text.split("\n")

    async def test_a_typed_answer_is_refused_in_the_fields_own_words(self):
        age = {"id": "age", "label": "Age", "type": "integer", "invalid_message": "A whole number."}
        view = FormLayoutView(interaction=_make_interaction(), fields=[age])
        opened = []

        async def open_modal(interaction, modal):
            opened.append(modal)

        view.open_modal = open_modal
        (edit,) = [c for c in view.walk_children() if getattr(c, "label", None) == "Edit"]
        await edit.callback(_make_interaction())
        submission = stub_interaction()
        await opened[0].submit(submission, {opened[0].children[0].text: "abc"})

        said = visible_text(view) + "".join(str(sent.get("content")) for sent in submission.sends)
        assert "A whole number." in said

    def test_an_empty_pick_of_several_reads_as_unset(self):
        days = {
            "id": "days",
            "label": "Days",
            "type": "multi_select",
            "options": [{"label": "Mon"}],
        }
        cls = type("InModal", (FormLayoutView,), {"fields_in_modal": True})
        view = cls(interaction=_make_interaction(), fields=[days])
        view.values["days"] = []
        view._rebuild_display()
        assert "**Days**\n> -# Not set" in _card_texts(view)[0]

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView])
    def test_submit_is_green(self, cls):
        view = cls(interaction=_make_interaction(), fields=[{"id": "name", "label": "Name"}])
        (submit,) = [
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "form_submit"
        ]
        assert submit.style is discord.ButtonStyle.success

    async def test_each_group_edits_its_own_answers(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[
                {"id": "user", "label": "Username", "group": "Account"},
                {"id": "mail", "label": "Email", "group": "Account"},
                {"id": "bio", "label": "Bio", "group": "Profile"},
            ],
        )
        opened = []

        async def open_modal(interaction, modal):
            opened.append(modal)

        view.open_modal = open_modal
        buttons = {
            c.custom_id: c
            for c in view.walk_children()
            if isinstance(c, StatefulButton) and c.label == "Edit"
        }
        assert set(buttons) == {"form_edit_text", "form:edit:bio"}

        await buttons["form:edit:bio"].callback(_make_interaction())

        (modal,) = opened
        assert modal.title == "Profile"
        assert [child.text for child in modal.children] == ["Bio"]

    def test_a_groups_typed_answers_come_before_its_picks(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            title="Sign up",
            fields=[
                {"id": "news", "label": "Newsletter", "type": "boolean"},
                {"id": "name", "label": "Name", "required": True},
            ],
        )
        view.values["news"] = True
        view._rebuild_display()

        assert _card_texts(view) == [["## Sign up", "**Name \\***\n> -# Not set", "**Newsletter**"]]

    def test_an_edit_label_set_on_the_class_names_both_button_and_dialog(self):
        class _Form(FormLayoutView):
            text_edit_button_label = "Change"

        view = _Form(interaction=_make_interaction(), fields=[{"id": "n", "label": "Name"}])
        button = next(
            c for c in view.walk_children() if getattr(c, "custom_id", None) == "form_edit_text"
        )
        assert button.label == "Change"


# // ========================================( fields_in_modal )======================================== // #


class TestFieldsInModal:
    """``fields_in_modal`` answers every field in the Edit modal: the panel
    lists the answers with one Edit and one Submit button."""

    FIELDS = [
        {"id": "name", "label": "Name", "required": True},
        {"id": "age", "label": "Age", "type": "integer"},
        {
            "id": "role",
            "label": "Role",
            "type": "select",
            "required": True,
            "options": [{"label": "Player", "value": "p"}, {"label": "Coach", "value": "c"}],
        },
        {
            "id": "tags",
            "label": "Tags",
            "type": "multi_select",
            "options": [{"label": "Red", "value": "r"}, {"label": "Blue", "value": "b"}],
        },
        {"id": "news", "label": "Newsletter", "type": "boolean"},
    ]

    @staticmethod
    def _cls(base=FormLayoutView):
        class _InDialog(base):
            fields_in_modal = True

        return _InDialog

    def _dialog(self, view):
        return _build_form_modal(view, view._dialog_title(), view.fields)

    @pytest.mark.parametrize("base", [FormView, FormLayoutView], ids=["V1", "V2"])
    def test_the_panel_has_only_edit_and_submit(self, base):
        view = self._cls(base)(interaction=_make_interaction(), title="Sign up", fields=self.FIELDS)

        buttons = [c for c in view.walk_children() if isinstance(c, discord.ui.Button)]
        assert [(b.custom_id, b.label) for b in buttons] == [
            ("form_edit_text", "Edit"),
            ("form_submit", "Submit"),
        ]
        assert not [c for c in view.walk_children() if isinstance(c, discord.ui.Select)]

    def test_the_dialog_holds_an_input_per_field(self):
        from cascadeui.components.inputs import TextInput

        view = self._cls()(interaction=_make_interaction(), title="Sign up", fields=self.FIELDS)
        view.values.update(role="c", tags=["b"], news=True)
        modal = self._dialog(view)

        assert modal.title == "Sign up"
        kinds = [type(i).__name__ for i in modal.inputs.values()]
        assert kinds == ["TextInput", "TextInput", "RadioGroup", "CheckboxGroup", "RadioGroup"]
        _, _, role, tags, news = modal.inputs.values()
        assert [(o.value, o.default) for o in role.options] == [("p", False), ("c", True)]
        assert [(o.value, o.default) for o in tags.options] == [("r", False), ("b", True)]
        assert [(o.value, o.default) for o in news.options] == [("yes", True), ("no", False)]
        assert isinstance(next(iter(modal.inputs.values())), TextInput)

    async def test_a_submitted_dialog_writes_every_answer(self):
        changes = []

        class _Form(self._cls()):
            async def on_field_changed(self, field_id, old, new):
                changes.append((field_id, old, new))

        view = _Form(interaction=_make_interaction(), fields=self.FIELDS)
        view._update_form_display = AsyncMock()
        modal = self._dialog(view)
        name, age, role, tags, news = modal.inputs.values()
        name.value, age.value, role.value, tags.values, news.value = "Ada", "36", "c", ["r"], "yes"

        await modal.user_callback(_make_interaction(), {})

        assert view.values == {"name": "Ada", "age": 36, "role": "c", "tags": ["r"], "news": True}
        assert [c[0] for c in changes] == ["name", "age", "role", "tags", "news"]

    async def test_options_past_a_radio_group_go_in_a_dropdown(self):
        field = {
            "id": "pick",
            "label": "Pick",
            "type": "select",
            "options": [{"label": f"O{i}", "value": f"v{i}"} for i in range(12)],
        }
        view = self._cls()(interaction=_make_interaction(), fields=[field])
        view._update_form_display = AsyncMock()
        modal = self._dialog(view)
        (label,) = modal.children

        assert isinstance(label.component, discord.ui.Select)
        label.component._values = ["v11"]
        await modal.on_submit(_make_interaction())

        assert view.values["pick"] == "v11"

    def test_more_fields_than_the_dialog_holds_are_refused(self):
        fields = [{"id": f"f{n}", "label": f"F{n}", "type": "boolean"} for n in range(6)]

        with pytest.raises(ValueError, match=r"_InDialog\.fields_in_modal .* caps at 5 inputs"):
            self._cls()(interaction=_make_interaction(), fields=fields)

    def test_turning_it_on_for_one_form_checks_that_form(self):
        fields = [{"id": f"f{n}", "label": f"F{n}", "type": "boolean"} for n in range(6)]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        with pytest.raises(ValueError, match="caps at 5 inputs"):
            view.set_class_attribute("fields_in_modal", True)

        assert view.fields_in_modal is False

    def test_turning_it_on_for_one_form_rebuilds_its_panel(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=self.FIELDS)
        view.set_class_attribute("fields_in_modal", True)
        view._rebuild_display()

        labels = [c.label for c in view.walk_children() if isinstance(c, discord.ui.Button)]
        assert labels == ["Edit", "Submit"]

    async def test_a_v1_form_turned_on_rebuilds_its_controls_at_the_next_render(self):
        view = FormView(interaction=_make_interaction(), fields=self.FIELDS)
        view.refresh = AsyncMock()
        view.set_class_attribute("fields_in_modal", True)

        await view._update_form_display()

        labels = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
        assert labels == ["Edit", "Submit"]

    def test_a_select_with_no_options_is_refused(self):
        field = {"id": "pick", "label": "Pick", "type": "select", "options": []}

        with pytest.raises(ValueError, match="field 'pick' has no options"):
            self._cls()(interaction=_make_interaction(), fields=[field])

    def test_a_label_past_the_dialogs_cap_is_refused(self):
        field = {"id": "ok", "label": "x" * 46, "type": "boolean"}

        with pytest.raises(ValueError, match="field 'ok' label is 46 characters"):
            self._cls()(interaction=_make_interaction(), fields=[field])

    def test_a_long_form_title_leaves_the_dialog_a_short_one(self):
        view = self._cls()(interaction=_make_interaction(), title="T" * 50, fields=self.FIELDS)

        assert self._dialog(view).title == "Edit Fields"

    def test_the_type_is_checked_where_the_class_is_defined(self):
        with pytest.raises(TypeError, match="fields_in_modal"):

            class _Bad(FormLayoutView):
                fields_in_modal = 1

    def test_every_yes_no_is_a_choice_only_a_required_one_must_answer(self):
        """Discord's checkbox cannot require an answer, so a required yes/no
        field in the modal could be left unticked and was stored as No."""
        from cascadeui.components.inputs import RadioGroup

        fields = [
            {"id": "weekends", "label": "Weekends?", "type": "boolean", "required": True},
            {"id": "news", "label": "Newsletter", "type": "boolean"},
        ]
        view = self._cls()(interaction=_make_interaction(), fields=fields)
        view.values["weekends"] = False
        weekends, news = self._dialog(view).inputs.values()

        assert isinstance(weekends, RadioGroup) and weekends.required is True
        assert [(o.value, o.default) for o in weekends.options] == [("yes", False), ("no", True)]
        assert isinstance(news, RadioGroup) and news.required is False
        assert [(o.value, o.default) for o in news.options] == [("yes", False), ("no", False)]

    @pytest.mark.parametrize("base", [FormView, FormLayoutView], ids=["V1", "V2"])
    async def test_an_optional_yes_no_left_blank_stays_unanswered(self, base):
        """A checkbox has no blank: submitting the modal to fill in another
        field stored No for a question the person never touched, where the
        card without fields_in_modal keeps it unanswered."""
        fields = [
            {"id": "name", "label": "Name"},
            {"id": "news", "label": "Newsletter", "type": "boolean"},
        ]
        view = self._cls(base)(interaction=_make_interaction(), fields=fields)
        view._update_form_display = AsyncMock()
        modal = self._dialog(view)
        name, news = modal.inputs.values()
        name.value = "Ada"

        await modal.user_callback(_make_interaction(), {})

        assert view.values == {"name": "Ada", "news": None}

    @pytest.mark.parametrize("picked, stored", [("yes", True), ("no", False)])
    async def test_the_yes_no_choice_is_stored_as_true_or_false(self, picked, stored):
        fields = [{"id": "weekends", "label": "Weekends?", "type": "boolean", "required": True}]
        view = self._cls()(interaction=_make_interaction(), fields=fields)
        view._update_form_display = AsyncMock()
        modal = self._dialog(view)
        (choice,) = modal.inputs.values()
        choice.value = picked

        await modal.user_callback(_make_interaction(), {})

        assert view.values["weekends"] is stored

    def test_a_dropdown_past_discords_cap_is_refused_when_built(self):
        """It was built, then refused when the Edit button was clicked."""
        options = [{"label": f"O{i}", "value": f"v{i}"} for i in range(26)]
        field = {"id": "pick", "label": "Pick", "type": "select", "options": options}

        with pytest.raises(ValueError, match=r"field 'pick' has 26 options.* holds 25"):
            self._cls()(interaction=_make_interaction(), fields=[field])

    def test_two_fields_sharing_a_label_are_named_when_built(self):
        """Only the typed fields were checked, so a typed field and a yes/no
        field sharing a label raised the modal's own error, naming neither."""
        fields = [{"id": "a", "label": "Name"}, {"id": "b", "label": "Name", "type": "boolean"}]

        with pytest.raises(ValueError, match=r"label 'Name': 'a' and 'b'"):
            self._cls()(interaction=_make_interaction(), fields=fields)


def _components(view):
    from cascadeui.views.layout import count_components

    return sum(count_components(item) for item in view.children)


def _ids(view):
    return [c.custom_id for c in view.walk_children() if getattr(c, "custom_id", None)]


def _select_field(fid, count):
    options = [{"label": f"Option {n}", "value": f"{fid}_{n}"} for n in range(count)]
    return {"id": fid, "label": fid.title(), "type": "select", "options": options}


class TestAFormPastTheMessageLimit:
    """A V2 form whose labelled card would pass Discord's 40 components draws
    a denser card. Each field's label line made the card cost one component
    more per control, so forms of twelve yes/no fields or twelve selects
    raised when built."""

    @staticmethod
    def _setup_fields(booleans=9):
        return [
            {"id": "name", "label": "Server name", "required": True},
            _select_field("region", 6),
            _select_field("language", 6),
            *[{"id": f"b{n}", "label": f"Setting {n}", "type": "boolean"} for n in range(booleans)],
        ]

    @pytest.mark.parametrize(
        "fields",
        [
            [{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(12)],
            [_select_field(f"s{n}", 6) for n in range(12)],
            [_select_field(f"s{n}", 6) for n in range(18)],
            [{**_select_field(f"m{n}", 3), "type": "multi_select"} for n in range(18)],
        ],
        ids=["12_booleans", "12_selects", "18_selects", "18_multi_selects"],
    )
    def test_a_form_of_many_controls_is_drawn(self, fields):
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        assert _components(view) <= 40

    def test_the_dense_card_lists_answers_beside_one_button_per_yes_no(self):
        view = FormLayoutView(
            interaction=_make_interaction(), title="Server Setup", fields=self._setup_fields()
        )
        view.values.update(region="region_2", b0=True, b1=False)
        view._rebuild_display()

        (texts,) = _card_texts(view)
        assert texts[0] == "## Server Setup\n**Server name \\*:** Not set"
        assert texts[1:3] == ["**Region**", "**Language**"]
        assert [_toggle(view, f"b{n}").label for n in range(3)] == [
            "Setting 0: On",
            "Setting 1: Off",
            "Setting 2: Not set",
        ]
        assert _toggle(view, "b0").style is discord.ButtonStyle.success
        assert _toggle(view, "b1").style is discord.ButtonStyle.danger
        assert _toggle(view, "b2").style is discord.ButtonStyle.secondary
        assert {"form_region", "form_language"} <= set(_ids(view))
        edits = [
            c for c in view.walk_children() if isinstance(c, StatefulButton) and c.label == "Edit"
        ]
        assert [e.custom_id for e in edits] == ["form_edit_text"]
        assert _components(view) <= 40

    def test_each_dense_dropdown_sits_under_its_label_when_it_fits(self):
        """The dense card named a dropdown only in the answer lines above, so a
        picked dropdown showing "Option 2" was matched to its field by order."""
        from discord.ui import ActionRow, Container, TextDisplay

        view = FormLayoutView(interaction=_make_interaction(), fields=self._setup_fields())
        view.values["region"] = "region_2"
        view._rebuild_display()

        (body,) = [item for item in view.children if isinstance(item, Container)]
        parts = list(body.children)
        for index, part in enumerate(parts):
            if isinstance(part, ActionRow) and isinstance(part.children[0], discord.ui.Select):
                assert isinstance(parts[index - 1], TextDisplay)
        heading = next(p for p in parts if isinstance(p, TextDisplay) and p.content == "**Region**")
        picked = parts[parts.index(heading) + 1].children[0]
        assert [o.label for o in picked.options if o.default] == ["Option 2"]
        assert "**Region:**" not in _card_texts(view)[0][0]
        assert _components(view) <= 40

    def test_a_labelled_dense_group_with_no_answer_line_adds_no_text_block(self):
        from discord.ui import TextDisplay

        fields = [
            _select_field("region", 6),
            _select_field("language", 6),
            *[
                {"id": f"b{n}", "label": f"Setting {n}", "type": "boolean", "group": "Settings"}
                for n in range(12)
            ],
        ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        texts = [c.content for c in view.walk_children() if isinstance(c, TextDisplay)]
        assert texts == ["## Form", "**Region**", "**Language**", "### Settings"]
        assert _components(view) <= 40

    def test_the_dense_card_names_dropdowns_in_its_answers_when_labels_do_not_fit(self):
        view = FormLayoutView(
            interaction=_make_interaction(), fields=[_select_field(f"s{n}", 6) for n in range(13)]
        )
        view.values["s0"] = "s0_2"
        view._rebuild_display()

        (texts,) = _card_texts(view)
        assert len(texts) == 1
        assert texts[0].splitlines()[1:3] == ["**S0:** Option 2", "**S1:** Not set"]
        assert _components(view) <= 40

    def test_a_form_that_fits_keeps_its_labelled_card(self):
        view = FormLayoutView(
            interaction=_make_interaction(), fields=self._setup_fields(booleans=2)
        )

        sections = [c for c in view.walk_children() if isinstance(c, discord.ui.Section)]
        # The typed answers beside Edit; each yes/no field is a label over two buttons.
        assert len(sections) == 1
        assert _option_button(view, "b0", "Yes") and _option_button(view, "b1", "No")

    async def test_a_dense_toggle_flips_its_answer(self):
        view = FormLayoutView(interaction=_make_interaction(), fields=self._setup_fields())
        view.refresh = AsyncMock()

        await _toggle(view, "b0").callback(_make_interaction())

        assert view.values["b0"] is True
        assert _toggle(view, "b0").label == "Setting 0: On"

    def test_each_groups_edit_button_names_its_group_in_the_dense_card(self):
        fields = [
            {"id": "user", "label": "Username", "group": "Account"},
            {"id": "bio", "label": "Bio", "group": "Profile"},
            *[
                {"id": f"b{n}", "label": f"B{n}", "type": "boolean", "group": "Profile"}
                for n in range(14)
            ],
        ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        edits = {
            c.custom_id: c.label
            for c in view.walk_children()
            if isinstance(c, StatefulButton) and _is_edit_id(c.custom_id)
        }
        assert edits == {"form_edit_text": "Edit Account", "form:edit:bio": "Edit Profile"}

    def test_a_form_too_big_for_any_card_names_itself(self):
        class Survey(FormLayoutView):
            pass

        fields = [{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(31)]

        with pytest.raises(
            ValueError, match=r"(?s)Survey does not fit in one message.*WizardLayoutView"
        ):
            Survey(interaction=_make_interaction(), fields=fields)

    def test_extra_items_are_counted_before_the_card_is_chosen(self):
        """build_extra_items() ran after the card was laid out for a message
        holding nothing else, so extras that fit beside the dropdown card
        raised inside the hook."""

        class _WithExtras(FormLayoutView):
            def build_extra_items(self):
                buttons = [
                    StatefulButton(label=f"X{n}", custom_id=f"x{n}", callback=AsyncMock())
                    for n in range(5)
                ]
                self.add_item(ActionRow(*buttons))
                self.add_item(discord.ui.TextDisplay("Help"))

        fields = [_select_field(f"s{n}", 5) for n in range(4)]
        view = _WithExtras(interaction=_make_interaction(), fields=fields)

        assert "x0" in _ids(view) and _components(view) <= 40

    @pytest.mark.parametrize("booleans, back_shown", [(24, True), (26, False)])
    def test_a_form_with_no_room_for_back_leaves_it_off(self, booleans, back_shown):
        """A dense form pushed to at 39 or 40 components raised on every click,
        counting the Back button as part of the form."""

        class _Pushed(FormLayoutView):
            auto_back_button = True

        fields = [{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(booleans)]
        view = _Pushed(interaction=_make_interaction(), fields=fields)
        view._add_back_button()

        view._rebuild_display()

        assert any(item is view._auto_back_item for item in view.children) is back_shown
        assert _components(view) <= 40

    async def test_an_error_on_a_yes_no_field_keeps_the_card_it_was_built_with(self):
        """A yes/no field with no heading of its own gained a text block for its
        error, so a dense form built at 40 raised from the click that set it."""
        fields = [
            {"id": "t", "label": "T", "group": "A"},
            *[{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(25)],
        ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        view.refresh = AsyncMock()
        assert _components(view) == 40

        await view.set_field_error("b0", "Must accept")

        assert _components(view) == 40
        assert "Must accept" in _card_texts(view)[0][0]

    async def test_a_card_is_chosen_once_until_a_setting_changes(self):
        """A dense form built the labelled and compact cards on every change
        before settling on the dense one."""
        fields = [{"id": f"b{n}", "label": f"B{n}", "type": "boolean"} for n in range(20)]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        view.refresh = AsyncMock()
        built = []
        original = view._form_card
        view._form_card = lambda brief=0: built.append(brief) or original(brief)

        await view._change_field("b0", True)
        assert built == []

        view.set_class_attribute("text_edit_button_label", "Change")
        view._rebuild_display()
        assert built == [0, 1, 2]

    def test_each_edit_button_in_the_dense_card_reads_differently(self):
        """Groups with no name, or a name two groups share, all read "Edit"
        or "Edit Account"."""
        fields = []
        for n, group in enumerate([None, "Account", None, "Account", "G" * 78]):
            in_group = {"group": group} if group else {}
            fields.append({"id": f"t{n}", "label": f"T{n}", **in_group})
            fields += [
                {"id": f"b{n}_{k}", "label": f"B{n}{k}", "type": "boolean", **in_group}
                for k in range(3)
            ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        labels = [
            c.label
            for c in view.walk_children()
            if isinstance(c, StatefulButton) and _is_edit_id(c.custom_id)
        ]
        assert labels[:4] == ["Edit T0", "Edit T1", "Edit T2", "Edit T3"]
        assert labels[4].startswith("Edit GGG") and labels[4].endswith("\N{HORIZONTAL ELLIPSIS}")
        assert len(labels[4]) == 80 and len(set(labels)) == 5

    def test_a_build_form_of_a_subclass_s_own_is_the_first_tree(self):
        """The form drew its card again once build_extra_items() had run,
        over a tree the subclass had built itself."""

        class _Own(FormLayoutView):
            def _build_form(self):
                self.add_item(discord.ui.TextDisplay("Built by the subclass"))

        view = _Own(interaction=_make_interaction(), fields=[{"id": "n", "label": "Name"}])

        assert [type(item).__name__ for item in view.children] == ["TextDisplay"]


class TestFormControlIds:
    """A V2 form's option buttons, toggles, and group Edit buttons take ids
    no field id or option value can make two controls share, and an option
    button keeps its answer when the options are reordered. A select named
    ``role`` and a yes/no field named ``role_0`` drew one id."""

    @staticmethod
    def _role(values, fid="role"):
        options = [{"label": value.title(), "value": value} for value in values]
        return {"id": fid, "label": "Role", "type": "select", "options": options}

    @staticmethod
    def _option_ids(view):
        return {
            b.label: b.custom_id
            for b in view.walk_children()
            if isinstance(b, discord.ui.Button) and (b.custom_id or "").startswith("form:pick_")
        }

    def test_an_option_button_is_keyed_by_its_value(self):
        before = FormLayoutView(
            interaction=_make_interaction(), fields=[self._role(["player", "coach"])]
        )
        after = FormLayoutView(
            interaction=_make_interaction(), fields=[self._role(["coach", "player"])]
        )

        expected = {"Player": "form:pick_role:player", "Coach": "form:pick_role:coach"}
        assert self._option_ids(before) == self._option_ids(after) == expected

    def test_a_yes_no_field_cannot_take_a_select_buttons_id(self):
        fields = [self._role(["a", "b"]), {"id": "role_0", "label": "Ready", "type": "boolean"}]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        ids = _ids(view)
        assert len(ids) == len(set(ids))

    def test_a_yes_no_field_named_like_a_form_button_draws(self):
        """A yes/no button's id was ``form_`` and its field id, so a field
        named ``submit`` drew the Submit button's id."""
        fields = [
            {"id": "submit", "label": "Submit now", "type": "boolean"},
            {"id": "exit", "label": "Exit after", "type": "boolean"},
        ]

        class _Form(FormLayoutView):
            auto_exit_button = True

        ids = _ids(_Form(interaction=_make_interaction(), fields=fields))
        assert len(ids) == len(set(ids)) and "form:pick_submit:yes" in ids

    @pytest.mark.parametrize("value", ["v" * 60, "a:b", "#tag"])
    def test_a_value_that_cannot_stand_in_an_id_gets_a_short_code(self, value):
        fields = [self._role([value, "plain"], fid="pick")]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        ids = self._option_ids(view)
        assert ids["Plain"] == "form:pick_pick:plain"
        assert re.fullmatch(r"form:pick_pick:#[0-9a-f]{12}", ids[value.title()])

    @pytest.mark.parametrize("fid", ["submit", "exit"])
    def test_a_select_named_like_a_form_button_is_refused(self, fid):
        class _Form(FormLayoutView):
            auto_exit_button = True

        with pytest.raises(
            ValueError, match=rf"(?s)field '{fid}' and the \w+ button .* 'form_{fid}'.*the field"
        ):
            _Form(interaction=_make_interaction(), fields=[self._role(["a", "b"], fid=fid)])

    def test_a_v1_select_named_like_a_yes_no_button_is_refused(self):
        fields = [{"id": "x", "label": "X", "type": "boolean"}, self._role(["a", "b"], "x_yes")]

        with pytest.raises(
            ValueError, match=r"(?s)field 'x_yes' and field 'x' .* 'form_x_yes'.*one of the fields"
        ):
            FormView(interaction=_make_interaction(), fields=fields)

    def test_a_field_id_too_long_for_its_control_is_refused(self):
        fields = [self._role(["a", "b"], fid="s" * 96)]

        with pytest.raises(ValueError, match=r"101 characters, and Discord takes 100"):
            FormLayoutView(interaction=_make_interaction(), fields=fields)

    def test_the_first_typed_field_s_edit_button_keeps_its_published_id(self):
        """Every V2 Edit button took a new id, so a posted panel's Edit button
        reached no control."""
        fields = [
            {"id": "user", "label": "User", "group": "Account"},
            {"id": "bio", "label": "Bio", "group": "Profile"},
        ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)

        assert [i for i in _ids(view) if _is_edit_id(i)] == ["form_edit_text", "form:edit:bio"]

    def test_a_v2_select_named_like_the_edit_button_is_refused(self):
        fields = [{"id": "n", "label": "Name"}, self._role(["a", "b"], fid="edit_text")]

        with pytest.raises(ValueError, match=r"'form_edit_text'"):
            FormLayoutView(interaction=_make_interaction(), fields=fields)

    @pytest.mark.parametrize("cls", [FormLayoutView, FormView])
    def test_turning_exit_on_cannot_give_a_select_its_id(self, cls):
        """The override landed and two controls drew form_exit, refused only
        at the next render."""
        view = cls(interaction=_make_interaction(), fields=[self._role(["a", "b"], fid="exit")])

        with pytest.raises(ValueError, match=r"'form_exit'"):
            view.set_class_attribute("auto_exit_button", True)

        assert view.auto_exit_button is False and "auto_exit_button" not in view.__dict__

    @pytest.mark.parametrize("cls", [FormLayoutView, FormView])
    def test_turning_fields_in_modal_off_cannot_give_a_select_the_submit_id(self, cls):
        class _InModal(cls):
            fields_in_modal = True

        view = _InModal(interaction=_make_interaction(), fields=[self._role(["a", "b"], "submit")])

        with pytest.raises(ValueError, match=r"'form_submit'"):
            view.set_class_attribute("fields_in_modal", False)

        assert view.fields_in_modal is True

    @pytest.mark.parametrize("booleans, fits", [(12, True), (20, False)])
    def test_turning_exit_on_is_refused_when_the_form_would_pass_40(self, booleans, fits):
        fields = [{"id": f"t{g}", "label": f"T{g}", "group": f"G{g}"} for g in range(4)]
        fields += [
            {"id": f"b{n}", "label": f"B{n}", "type": "boolean", "group": "G3"}
            for n in range(booleans)
        ]
        view = FormLayoutView(interaction=_make_interaction(), fields=fields)
        built_for = view._controls_built_for

        if fits:
            view.set_class_attribute("auto_exit_button", True)
            view._rebuild_display()
            assert "form_exit" in _ids(view) and _components(view) <= 40
        else:
            with pytest.raises(ValueError, match=r"does not fit in one message"):
                view.set_class_attribute("auto_exit_button", True)
            assert view.auto_exit_button is False
            assert view._controls_built_for == built_for

    @pytest.mark.parametrize("setting", ["auto_exit_button", "fields_in_modal"])
    def test_a_dialog_form_is_sized_when_a_setting_changes(self, setting):
        # The modal form's one card went unsized, so the setting landed and
        # every later render raised.
        def make(extras):
            class Full(FormLayoutView):
                fields_in_modal = setting == "auto_exit_button"

                def build_extra_items(self):
                    for _ in range(extras):
                        self.add_item(discord.ui.TextDisplay("x"))

            return Full(title="T", fields=[{"id": "name", "label": "Name"}], user_id=1)

        # The modal card takes 8; a one-field form beside 35 extras draws its 5-component dense card.
        view = make(32 if setting == "auto_exit_button" else 35)
        assert view.total_components == 40
        with pytest.raises(ValueError, match=r"does not fit in one message"):
            view.set_class_attribute(setting, True)
        assert getattr(view, setting) is False

    @staticmethod
    def _selects(count):
        opts = [{"label": "A", "value": "a"}]
        return [
            {"id": f"s{n}", "type": "select", "label": f"S{n}", "options": opts}
            for n in range(count)
        ]

    @pytest.mark.parametrize("selects, fits", [(2, True), (5, False)])
    def test_turning_fields_in_modal_off_is_refused_when_the_v1_rows_cannot_hold_it(
        self, selects, fits
    ):
        """V1 accepted the setting and the next render, inside a click, raised
        that Submit did not fit."""

        class _InModal(FormView):
            fields_in_modal = True

        view = _InModal(interaction=_make_interaction(), fields=self._selects(selects))
        built_for = view._controls_built_for

        if fits:
            view.set_class_attribute("fields_in_modal", False)
            view._match_controls()
            assert "form_s0" in _ids(view)
        else:
            with pytest.raises(ValueError, match=r"_InModal's Submit button does not fit"):
                view.set_class_attribute("fields_in_modal", False)
            assert view.fields_in_modal is True
            assert view._controls_built_for == built_for

    @pytest.mark.parametrize(
        "count, row, refused",
        [(15, None, "'x13' (width 1) on any row"), (4, 1, "'x0' (width 1) on row 1")],
        ids=["first_free_row", "named_row"],
    )
    def test_turning_fields_in_modal_off_is_refused_when_the_extras_find_no_row(
        self, count, row, refused
    ):
        """Placed as discord.py places them: on the row an item names, else the
        first with room. Both fit beside the modal's buttons alone."""

        class _Crowded(FormView):
            fields_in_modal = True
            auto_exit_button = True

            def build_extra_items(self):
                for n in range(count):
                    self.add_item(StatefulButton(label=f"x{n}", custom_id=f"x{n}", row=row))

        view = _Crowded(interaction=_make_interaction(), fields=self._selects(2))

        with pytest.raises(ValueError) as caught:
            view.set_class_attribute("fields_in_modal", False)

        message = str(caught.value)
        assert message.startswith(
            "_Crowded has no room beside the form's own controls for the items from "
            f"build_extra_items(): StatefulButton {refused}"
        )
        # The form's Exit sits among its own buttons, not among the extras.
        assert "auto_exit_button" not in message
        assert view.fields_in_modal is True


class TestALongUnparsedAnswer:
    """A parse error quoted the whole answer, so a long one made the V2
    redraw pass Discord's 4000 characters for a text block."""

    def test_the_error_quotes_the_answer_cut(self):
        _, error = _parse_field_value({"type": "integer"}, "x" * 3900)

        assert len(error) < 150 and "\N{HORIZONTAL ELLIPSIS}" in error

    async def test_the_redraw_holds_a_long_unparsed_answer(self):
        view = FormLayoutView(
            interaction=_make_interaction(),
            fields=[{"id": "age", "label": "Age", "type": "integer"}],
        )
        view.refresh = AsyncMock()
        modal = _build_form_modal(view, "Edit", view.fields)
        (age,) = modal.inputs.values()
        age.value = "x" * 3900

        await modal.user_callback(_make_interaction(), {})

        assert "age" in view._field_errors
        assert max(len(text) for card_texts in _card_texts(view) for text in card_texts) <= 4000


class TestAnAnswerItsHookFailedOnIsPutBack:
    """``on_field_changed`` loads what another field offers, or saves the answer.

    When it raised, the answer stayed and only the log heard of it, so the
    form showed one country's cities under another.
    """

    CITIES = {"us": "Boston", "jp": "Osaka"}

    def _form(self, cls, **extra):
        cities = self.CITIES

        class Form(cls):
            down = False
            heard = ()

            async def on_field_changed(self, field_id, old, new):
                self.heard = (*self.heard, (field_id, old, new))
                if field_id == "country" and new is not None:
                    self.update_field("city", label=cities[new])
                if self.down and new in ("jp", "Mira", "B"):
                    raise ConnectionError("database down")

        fields = [
            {
                "id": "country",
                "type": "select",
                "label": "Country",
                "default": "us",
                "options": [{"label": "US", "value": "us"}, {"label": "Japan", "value": "jp"}],
            },
            {"id": "city", "type": "text", "label": "Boston"},
            {"id": "note", "type": "text", "label": "Note"},
        ]
        return Form(interaction=stub_interaction(), title="Trip", fields=fields, **extra)

    @pytest.mark.parametrize("cls", [FormView, FormLayoutView], ids=["v1", "v2"])
    async def test_a_pick(self, cls):
        """V1 draws the field as a dropdown, V2 as a button an option."""
        from cascadeui.testing import click, pick

        def shown():
            if cls is FormLayoutView:
                buttons = [c for c in form.walk_children() if isinstance(c, discord.ui.Button)]
                primary = discord.ButtonStyle.primary
                return [
                    b.label for b in buttons if b.label in ("US", "Japan") and b.style is primary
                ]
            select = next(c for c in form.walk_children() if isinstance(c, discord.ui.Select))
            return [opt.label for opt in select.options if opt.default]

        form = self._form(cls)
        await form.send()
        form.down = True
        assert shown() == ["US"]

        if cls is FormLayoutView:
            picked = await click(form, "Japan", raise_errors=False)
        else:
            select = next(c for c in form.walk_children() if isinstance(c, discord.ui.Select))
            picked = await pick(form, select, ["jp"], raise_errors=False)

        assert form.values["country"] == "us"
        assert form.heard == (("country", "us", "jp"), ("country", "jp", "us"))
        assert next(f for f in form.fields if f["id"] == "city")["label"] == "Boston"
        assert shown() == ["US"]
        assert picked.sends[-1]["embed"].description == form.error_message

    async def test_a_dialog_keeps_the_answers_whose_hooks_ran(self, caplog):
        """The first error is raised and the others are logged, once the form shows what was kept."""
        form = self._form(FormLayoutView)
        await form.send()
        form._typed["city"] = "Rome"
        form.values["city"] = "Rome"
        form.down = True
        modal = _build_form_modal(form, "Edit")
        submit = stub_interaction(message=form._message)

        with pytest.raises(ConnectionError):
            await modal.submit(submit, {"Boston": "Mira", "Note": "kept"})

        assert (form.values["city"], form.values["note"]) == ("Rome", "kept")
        assert (form._typed["city"], form._typed["note"]) == ("Rome", "kept")
        assert form._raw_drafts == {}

        with pytest.raises(ConnectionError):
            await _build_form_modal(form, "Edit").submit(
                stub_interaction(message=form._message), {"Boston": "Mira", "Note": "B"}
            )
        assert (form.values["city"], form.values["note"]) == ("Rome", "kept")
        assert "on_field_changed raised in Form" in caplog.text

    @pytest.mark.parametrize("fails", [True, False], ids=["fails", "saves late"])
    async def test_a_newer_answer_outlives_an_older_save(self, fails):
        """The older save ended last and put back, or wrote over, the answer already saved."""
        saved, late = {}, asyncio.Event()

        class Form(FormLayoutView):
            async def on_field_changed(self, field_id, old, new):
                if new == "a" and not late.is_set():
                    await late.wait()
                    if fails:
                        raise ConnectionError("database down")
                saved[field_id] = new

        options = [{"label": v.upper(), "value": v} for v in "abc"]
        fields = [{"id": "pick", "type": "select", "label": "Pick", "options": options}]
        form = Form(interaction=stub_interaction(), title="Order", fields=fields)
        await form.send()
        older = asyncio.create_task(form._change_field("pick", "a"))
        await asyncio.sleep(0)
        await form._change_field("pick", "b")
        late.set()
        [ended] = await asyncio.gather(older, return_exceptions=True)

        assert isinstance(ended, ConnectionError) is fails
        assert (form.values["pick"], saved["pick"]) == ("b", "b")

    async def test_an_answer_replaced_before_it_is_announced_is_not(self):
        """A modal stores every answer and then announces each; one can change in between."""
        heard = []

        class Form(FormLayoutView):
            async def on_field_changed(self, field_id, old, new):
                heard.append((field_id, new))
                if field_id == "name":
                    await self._change_field("note", "newer")

        fields = [{"id": i, "type": "text", "label": i.title()} for i in ("name", "note")]
        form = Form(interaction=stub_interaction(), title="Order", fields=fields)
        await form.send()
        await _build_form_modal(form, "Edit").submit(
            stub_interaction(message=form._message), {"Name": "Mira", "Note": "older"}
        )
        assert heard == [("name", "Mira"), ("note", "newer")]
        assert form.values["note"] == "newer"

    @pytest.mark.parametrize("first", ["a", "b"])
    async def test_two_answers_that_both_fail_leave_the_saved_one(self, first):
        """The second went back to the first, which nothing had saved."""
        saved, gates = {"pick": "c"}, {"a": asyncio.Event(), "b": asyncio.Event()}

        class Form(FormLayoutView):
            async def on_field_changed(self, field_id, old, new):
                if new in gates:
                    await gates[new].wait()
                    raise ConnectionError("database down")
                saved[field_id] = new

        options = [{"label": v.upper(), "value": v} for v in "abc"]
        fields = [
            {"id": "pick", "type": "select", "label": "Pick", "options": options, "default": "c"}
        ]
        form = Form(interaction=stub_interaction(), title="Order", fields=fields)
        await form.send()
        picks = [asyncio.create_task(form._change_field("pick", "a"))]
        await asyncio.sleep(0)
        picks.append(asyncio.create_task(form._change_field("pick", "b")))
        await asyncio.sleep(0)
        gates[first].set()
        for _ in range(5):
            await asyncio.sleep(0)
        for gate in gates.values():
            gate.set()
        await asyncio.gather(*picks, return_exceptions=True)
        assert (form.values["pick"], saved["pick"]) == ("c", "c")

    async def test_an_answer_another_hook_tidied_is_announced_as_it_stands(self):
        """The name's hook corrects the city the same modal sent, which was then never saved."""
        saved = {}

        class Form(FormLayoutView):
            async def on_field_changed(self, field_id, old, new):
                saved[field_id] = new
                if field_id == "name":
                    self.values["city"] = "Paris"

        fields = [{"id": i, "type": "text", "label": i.title()} for i in ("name", "city")]
        form = Form(interaction=stub_interaction(), title="Trip", fields=fields)
        await form.send()
        await _build_form_modal(form, "Edit").submit(
            stub_interaction(message=form._message), {"Name": "Mira", "City": "paris"}
        )
        assert saved == {"name": "Mira", "city": "Paris"} == form.values

    async def test_an_answer_its_own_hook_tidied_is_announced_once(self):
        heard = []

        class Form(FormLayoutView):
            async def on_field_changed(self, field_id, old, new):
                heard.append(new)
                self.values[field_id] = new.strip()

        fields = [{"id": "name", "type": "text", "label": "Name"}]
        form = Form(interaction=stub_interaction(), title="Trip", fields=fields)
        await form.send()
        await form._change_field("name", " Mira ")
        assert heard == [" Mira "]
        assert form.values["name"] == "Mira"


class TestADialogWhoseHookFailed:
    """The form's edit modal answers for its fields as a pick on the panel does."""

    @staticmethod
    def _form(**extra):
        class Form(FormLayoutView):
            down = False
            told = ()

            async def on_field_changed(self, field_id, old, new):
                if self.down:
                    raise ConnectionError("database down")

            async def on_error(self, interaction, error, item):
                self.told = (*self.told, (type(error).__name__, type(item).__name__))
                await self.respond(interaction, "Try again shortly.", ephemeral=True)

        fields = [
            {"id": "name", "type": "text", "label": "Name"},
            {"id": "age", "type": "integer", "label": "Age"},
        ]
        return Form(interaction=stub_interaction(), title="Trip", fields=fields, **extra)

    @staticmethod
    async def _save(form, **values):
        modal = _build_form_modal(form, "Edit")
        await form.open_modal(stub_interaction(message=form.message), modal)
        sent = stub_interaction(message=form.message)
        with contextlib.suppress(ConnectionError):
            await modal.submit(sent, values)
        return sent

    async def test_the_forms_own_on_error_hears_it(self):
        """The modal's default reply answered, past the words the form gives a pick."""
        form = self._form()
        await form.send()
        form.down = True

        sent = await self._save(form, Name="Mira", Age="")

        assert form.told == (("ConnectionError", "TextInput"),)
        assert [r.get("content") for r in sent.sends] == ["Try again shortly."]

    async def test_what_was_typed_opens_the_next_dialog_and_is_not_shown_as_the_answer(self):
        form = self._form()
        await form.send()
        form.down = True

        await self._save(form, Name="Mira", Age="")

        assert form.values.get("name") is None
        texts = " ".join(c.content for c in form.walk_children() if hasattr(c, "content"))
        assert "Mira" not in texts
        assert _prefill_text(form, form.fields[0]) == "Mira"

        form.down = False
        await self._save(form, Name="Mira Vale", Age="")
        assert (form.values["name"], form._unsaved) == ("Mira Vale", {})

    async def test_the_draft_and_errors_it_had_come_back(self):
        form = self._form()
        await form.send()
        await self._save(form, Name="Mira", Age="old")
        errors, draft = dict(form._field_errors), dict(form._raw_drafts)
        assert errors and draft
        await form.set_form_error("Fix the age.")
        form.down = True

        await self._save(form, Name="Mira", Age="41")

        assert (form._field_errors, form._raw_drafts) == (errors, draft)
        assert form._form_error == "Fix the age."


@pytest.mark.parametrize("cls", [FormView, FormLayoutView])
async def test_a_field_whose_hook_failed_twice_is_heard_before_submit(cls):
    """The hook loads what an answer allows; failing on the way back too left the other answer's."""
    from cascadeui.testing import click, stub_interaction

    class Trip(cls):
        cities, down = "us", 0

        async def on_field_changed(self, field_id, old, new):
            if new == "us" and self.down:
                self.down -= 1
                raise ConnectionError("database down")
            self.cities = new
            if new == "jp":
                raise ConnectionError("lost half way")

        async def on_submit(self, interaction, values):
            sent.append((values["country"], self.cities))

    sent = []
    options = [{"label": "US", "value": "us"}, {"label": "Japan", "value": "jp"}]
    form = Trip(
        fields=[
            {"id": "country", "type": "select", "label": "C", "options": options, "default": "us"}
        ],
        interaction=stub_interaction(),
    )
    await form.send()
    form.down = 1
    with pytest.raises(ConnectionError, match="half way"):
        await form._change_field("country", "jp")
    assert (form.values["country"], form.cities) == ("us", "jp")

    await click(form, "form_submit")
    if not sent:
        await click(form, "form_submit")
    assert sent == [("us", "us")]

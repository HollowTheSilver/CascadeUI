"""Tests for form validation system (validators, validate_field, validate_fields)."""

import pytest

from cascadeui.utils import is_emoji
from cascadeui.validation import (
    ValidationResult,
    choices,
    emoji,
    max_length,
    max_value,
    min_length,
    min_value,
    regex,
    validate_field,
    validate_fields,
)


class TestBuiltInValidators:
    """Built-in validator factories (min_length, max_length, regex, etc.) produce correct results."""

    def test_min_length_pass(self):
        v = min_length(3)
        result = v("hello", {}, {})
        assert result.valid

    def test_min_length_fail(self):
        v = min_length(3)
        result = v("ab", {}, {})
        assert not result.valid

    def test_min_length_none(self):
        v = min_length(1)
        result = v(None, {}, {})
        assert not result.valid

    def test_max_length_pass(self):
        v = max_length(5)
        result = v("hi", {}, {})
        assert result.valid

    def test_max_length_fail(self):
        v = max_length(3)
        result = v("toolong", {}, {})
        assert not result.valid

    def test_max_length_none_is_ok(self):
        v = max_length(5)
        result = v(None, {}, {})
        assert result.valid

    def test_regex_pass(self):
        v = regex(r"^[a-z]+$")
        result = v("hello", {}, {})
        assert result.valid

    def test_regex_fail(self):
        v = regex(r"^[a-z]+$", "lowercase only")
        result = v("Hello123", {}, {})
        assert not result.valid
        assert result.message == "lowercase only"

    def test_choices_pass(self):
        v = choices(["red", "green", "blue"])
        result = v("red", {}, {})
        assert result.valid

    def test_choices_fail(self):
        v = choices(["red", "green", "blue"])
        result = v("yellow", {}, {})
        assert not result.valid

    def test_min_value_pass(self):
        v = min_value(10)
        result = v(15, {}, {})
        assert result.valid

    def test_min_value_fail(self):
        v = min_value(10)
        result = v(5, {}, {})
        assert not result.valid

    def test_max_value_pass(self):
        v = max_value(100)
        result = v(50, {}, {})
        assert result.valid

    def test_max_value_fail(self):
        v = max_value(100)
        result = v(200, {}, {})
        assert not result.valid

    def test_min_value_non_numeric(self):
        v = min_value(5)
        result = v("abc", {}, {})
        assert not result.valid

    def test_numeric_bounds_reject_nan(self):
        # NaN compares False to every bound, so a naive ``< n`` check lets it
        # pass. Both bounds must reject it.
        nan = float("nan")
        assert not min_value(0)(nan, {}, {}).valid
        assert not max_value(100)(nan, {}, {}).valid

    @pytest.mark.parametrize(
        "value", ["12abc", "abc12", " 12"], ids=["trailing", "leading", "space"]
    )
    def test_regex_must_match_the_whole_value(self, value):
        """re.match accepted "12abc" for a digits-only pattern."""
        assert not regex(r"\d+")(value, {}, {}).valid
        assert regex(r"\d+")("12", {}, {}).valid

    def test_regex_with_text_allowed_after_it_says_so(self):
        assert regex(r"https?://.*")("https://example.com/a", {}, {}).valid

    def test_regex_refuses_a_bytes_pattern(self):
        with pytest.raises(TypeError, match="regex\\(\\) takes a str pattern"):
            regex(rb"\d+")


class TestValidatorsOnPicks:
    """A CheckboxGroup, a FileUpload, and a multi_select field submit a list."""

    def test_choices_accepts_picks_that_are_all_allowed(self):
        v = choices(["red", "blue"])
        assert v(["red"], {}, {}).valid
        assert v(["red", "blue"], {}, {}).valid
        assert v([], {}, {}).valid

    def test_choices_refuses_a_pick_that_is_not_allowed(self):
        result = choices(["red", "blue"])(["red", "green"], {}, {})
        assert (result.valid, result.message) == (False, "Must be one of: red, blue")

    def test_choices_still_checks_a_single_value(self):
        v = choices(["red", "blue"])
        assert v("red", {}, {}).valid
        assert not v("green", {}, {}).valid

    def test_length_bounds_count_picks(self):
        """They counted the characters of the list's text: "['a']" is five."""
        one, two = ["a"], ["a", "b"]
        assert (min_length(2)(one, {}, {}).valid, min_length(2)(one, {}, {}).message) == (
            False,
            "Pick at least 2",
        )
        assert min_length(2)(two, {}, {}).valid
        assert (max_length(1)(two, {}, {}).valid, max_length(1)(two, {}, {}).message) == (
            False,
            "Pick at most 1",
        )
        assert max_length(2)(two, {}, {}).valid

    def test_length_bounds_still_count_text(self):
        assert not min_length(3)("ab", {}, {}).valid
        assert min_length(3)("abc", {}, {}).valid
        assert not min_length(3)(12, {}, {}).valid

    async def test_an_empty_pick_on_an_optional_field_skips_its_validators(self):
        ran = []

        def spy(value, field, all_values):
            ran.append(value)
            return ValidationResult(False, "refused")

        assert await validate_field([], {"id": "colors", "validators": [spy]}, {}) == []
        assert ran == []

    async def test_an_empty_pick_on_a_required_field_runs_its_validators(self):
        errors = await validate_field(
            [], {"id": "colors", "required": True, "validators": [min_length(1)]}, {}
        )
        assert [e.message for e in errors] == ["Pick at least 1"]

    @staticmethod
    async def _submit_empty_group(validator):
        import discord
        from helpers import make_interaction

        from cascadeui import CheckboxGroup, Modal

        called = []

        async def callback(interaction, values):
            called.append(values)

        modal = Modal(
            title="Colors",
            inputs=[
                CheckboxGroup(
                    label="Colors",
                    options=[{"label": "Red", "value": "red"}, {"label": "Blue", "value": "blue"}],
                    required=False,
                    validators=[validator],
                )
            ],
            callback=callback,
        )
        interaction = make_interaction(user_id=1)
        interaction.type = discord.InteractionType.modal_submit
        return await modal.submit(interaction, {"Colors": []}), bool(called)

    async def test_an_optional_checkbox_group_left_empty_skips_its_validators(self):
        """An empty pick was not blank, so a validator ran on no answer."""

        def refuse(value, field, all_values):
            return ValidationResult(False, "refused")

        assert await self._submit_empty_group(refuse) == (True, True)

    async def test_an_optional_checkbox_group_left_empty_submits_with_choices(self):
        """choices() refused no pick, making the optional group secretly required."""
        assert await self._submit_empty_group(choices(["red", "blue"])) == (True, True)


class TestFactoryArguments:
    """A factory argument the validator could not use is refused when it is built."""

    @pytest.mark.parametrize("factory", [min_length, max_length], ids=["min", "max"])
    @pytest.mark.parametrize("n", ["3", 3.0, True, None], ids=["str", "float", "bool", "none"])
    def test_a_length_bound_must_be_an_int(self, factory, n):
        """min_length("3") raised TypeError from inside the submission."""
        with pytest.raises(TypeError, match=rf"{factory.__name__}\(n\) takes an int"):
            factory(n)

    @pytest.mark.parametrize("factory", [min_length, max_length], ids=["min", "max"])
    def test_a_length_bound_must_not_be_negative(self, factory):
        with pytest.raises(ValueError, match=rf"{factory.__name__}\(n\) must be 0 or more"):
            factory(-1)

    @pytest.mark.parametrize("factory", [min_value, max_value], ids=["min", "max"])
    @pytest.mark.parametrize("n", ["13", True, None, [1]], ids=["str", "bool", "none", "list"])
    def test_a_numeric_bound_must_be_a_number(self, factory, n):
        """min_value("13") refused every value with "Must be a number >= 13"."""
        with pytest.raises(TypeError, match=rf"{factory.__name__}\(n\) takes a number"):
            factory(n)

    @pytest.mark.parametrize("factory", [min_value, max_value], ids=["min", "max"])
    @pytest.mark.parametrize(
        "n", [float("nan"), float("inf"), -float("inf")], ids=["nan", "inf", "-inf"]
    )
    def test_a_numeric_bound_must_be_finite(self, factory, n):
        with pytest.raises(ValueError, match=rf"{factory.__name__}\(n\) must be a finite number"):
            factory(n)

    def test_numeric_bounds_take_every_number_type_they_compared_with(self):
        from decimal import Decimal
        from fractions import Fraction

        for bound in (13, 13.0, Decimal("13"), Fraction(13)):
            assert min_value(bound)("20", {}, {}).valid
            assert not min_value(bound)("10", {}, {}).valid

    def test_choices_refuses_text(self):
        """choices("abc") accepted "ab"."""
        with pytest.raises(TypeError, match=r"choices\(\) takes a collection of values; got str"):
            choices("abc")

    def test_choices_reads_a_generator_once(self):
        """A generator was spent by the first check and refused everything after."""
        v = choices(x for x in ["a", "b"])
        assert v("b", {}, {}).valid
        assert v("b", {}, {}).valid
        assert v("z", {}, {}).message == "Must be one of: a, b"

    def test_choices_refuses_what_is_not_a_collection(self):
        with pytest.raises(TypeError, match=r"choices\(\) takes a collection of values; got int"):
            choices(5)


class TestValidateField:
    """validate_field runs multiple validators against a single field value."""

    async def test_multiple_validators_on_one_field(self):
        field_def = {
            "id": "username",
            "validators": [min_length(3), max_length(10)],
        }
        errors = await validate_field("ab", field_def, {})
        assert len(errors) == 1  # Only min_length fails

    async def test_all_validators_pass(self):
        field_def = {
            "id": "name",
            "validators": [min_length(2), max_length(20)],
        }
        errors = await validate_field("Alice", field_def, {})
        assert len(errors) == 0

    async def test_multiple_failures(self):
        field_def = {
            "id": "code",
            "validators": [min_length(5), regex(r"^[A-Z]+$", "uppercase only")],
        }
        errors = await validate_field("ab", field_def, {})
        assert len(errors) == 2  # Both fail

    async def test_custom_async_validator(self):
        async def always_fail(value, field, all_values):
            return ValidationResult(False, "Custom async failure")

        field_def = {
            "id": "test",
            "validators": [always_fail],
        }
        errors = await validate_field("anything", field_def, {})
        assert len(errors) == 1
        assert errors[0].message == "Custom async failure"

    async def test_empty_optional_value_skips_validators(self):
        """A blank optional field passes without running its validators.

        Most validators reject blank, so running them on an untouched optional
        field made it secretly required. The required-check owns the blank
        case for required fields separately.
        """
        from cascadeui.validation import min_length

        fd = {"id": "email", "required": False, "validators": [min_length(5)]}
        assert await validate_field(None, fd, {}) == []
        assert await validate_field("   ", fd, {}) == []

    async def test_empty_required_value_still_runs_validators(self):
        from cascadeui.validation import min_length

        fd = {"id": "email", "required": True, "validators": [min_length(5)]}
        assert len(await validate_field(None, fd, {})) == 1

    async def test_zero_and_false_are_values_not_blanks(self):
        # 0 and False are legitimate values; the empty-skip must not treat
        # them as blank and pass a bound they actually violate.
        from cascadeui.validation import min_value

        fd = {"id": "n", "required": False, "validators": [min_value(1)]}
        assert len(await validate_field(0, fd, {})) == 1

    async def test_async_callable_object_is_awaited(self):
        """An object with an async ``__call__`` is the documented awaitable
        shape (a DB-backed uniqueness check), but ``iscoroutinefunction`` is
        False for it, so it was called and never awaited."""

        class AsyncUnique:
            async def __call__(self, value, field, all_values):
                return ValidationResult(False, "taken")

        errors = await validate_field("x", {"id": "u", "validators": [AsyncUnique()]}, {})
        assert [e.message for e in errors] == ["taken"]

    async def test_validator_returning_non_result_raises_directed_error(self):
        """A validator that forgets to return a ValidationResult crashed with
        a far-away AttributeError; it now raises naming the validator and field."""

        def forgot_return(value, field, all_values):
            pass

        with pytest.raises(TypeError, match="ValidationResult"):
            await validate_field("x", {"id": "email", "validators": [forgot_return]}, {})


class TestValidateFields:
    """validate_fields runs validators across multiple fields and collects all errors."""

    async def test_mixed_pass_and_fail(self):
        field_defs = [
            {"id": "name", "validators": [min_length(3)]},
            {"id": "age", "validators": [min_value(18)]},
        ]
        values = {"name": "Al", "age": 25}
        errors = await validate_fields(values, field_defs)

        assert "name" in errors
        assert "age" not in errors

    async def test_all_pass(self):
        field_defs = [
            {"id": "x", "validators": [min_length(1)]},
            {"id": "y", "validators": [min_value(0)]},
        ]
        values = {"x": "hello", "y": 10}
        errors = await validate_fields(values, field_defs)
        assert errors == {}

    async def test_no_validators(self):
        field_defs = [{"id": "plain"}]
        values = {"plain": "anything"}
        errors = await validate_fields(values, field_defs)
        assert errors == {}

    async def test_a_field_with_no_id_is_refused(self):
        """It was skipped, so a required field with a mistyped key went unchecked."""
        with pytest.raises(ValueError, match=r"field_defs\[1\] \(label 'Age'\) has no 'id'"):
            await validate_fields(
                {"name": "Al"},
                [
                    {"id": "name", "validators": [min_length(1)]},
                    {"label": "Age", "required": True, "validators": [min_value(13)]},
                ],
            )


class TestValidateFieldChecksItsValidators:
    """A field definition run by hand gets the check every input runs when declared."""

    async def test_a_validator_passed_bare_is_refused_naming_the_field(self):
        with pytest.raises(
            TypeError, match=r"validate_field: field 'name': validators must be a list of callables"
        ):
            await validate_field("ab", {"id": "name", "validators": min_length(3)}, {})

    async def test_a_validator_that_cannot_take_the_three_is_refused(self):
        with pytest.raises(TypeError, match=r"cannot be called with \(value, field, all_values\)"):
            await validate_field("ab", {"id": "name", "validators": [lambda v: None]}, {})

    async def test_the_check_runs_for_a_blank_optional_value_too(self):
        with pytest.raises(TypeError, match="validators must be a list of callables"):
            await validate_field("", {"id": "name", "validators": "min_length"}, {})


class TestValidatorsAreCheckedWhenDeclared:
    """A validator runs as ``validator(value, field, all_values)`` when the
    form or modal is submitted, so one passed bare instead of in a list, or
    one that cannot take those three, raised from inside the library on
    Submit, naming neither the field nor the validator."""

    @staticmethod
    def _declare(where, validators):
        from cascadeui import FormField, FormLayoutView
        from cascadeui.components.inputs import CheckboxGroup, TextInput

        if where == "FormField":
            return FormField(id="name", label="Name", validators=validators)
        if where == "dict field":
            return FormLayoutView(fields=[{"id": "name", "validators": validators}], user_id=1)
        if where == "TextInput":
            return TextInput(label="Name", validators=validators)
        return CheckboxGroup(
            label="Pick", options=[{"label": "A", "value": "a"}], validators=validators
        )

    @pytest.mark.parametrize("where", ["FormField", "dict field", "TextInput", "CheckboxGroup"])
    def test_a_validator_that_cannot_take_the_three_is_refused(self, where):
        def just_value(value):
            return ValidationResult(True)

        with pytest.raises(
            TypeError,
            match=r"validators\[0\] just_value\(value\) cannot be called with \(value, field, all_values\)",
        ):
            self._declare(where, [just_value])

    @pytest.mark.parametrize("where", ["FormField", "dict field", "TextInput", "CheckboxGroup"])
    @pytest.mark.parametrize("bare", [min_length(3), "min_length"], ids=["callable", "str"])
    def test_a_validator_passed_bare_is_refused(self, where, bare):
        """A str is iterable too, and was read one validator per character."""
        with pytest.raises(TypeError, match=r"validators must be a list of callables"):
            self._declare(where, bare)

    def test_the_shapes_a_submission_can_call_are_accepted(self):
        """The guard must not cost the shapes the contract allows: a built-in,
        an async validator, one with defaulted extras, and a tuple."""

        async def checked(value, field, all_values):
            return ValidationResult(True)

        def lenient(value, field=None, all_values=None, extra=None):
            return ValidationResult(True)

        built = min_length(1)
        field = self._declare("FormField", (built, checked, lenient))
        assert field.validators == [built, checked, lenient]


# // ========================================( Emoji )======================================== // #


class TestIsEmoji:
    """The is_emoji heuristic accepts emoji and custom tokens, rejects text."""

    def test_unicode_emoji(self):
        assert is_emoji("\U0001f3c6") is True  # trophy

    def test_symbol_range_emoji(self):
        assert is_emoji("⭐") is True  # star
        assert is_emoji("⚡") is True  # lightning

    def test_flag_sequence(self):
        assert is_emoji("\U0001f1fa\U0001f1f8") is True  # US flag

    def test_zwj_sequence(self):
        assert is_emoji("\U0001f468‍\U0001f469‍\U0001f467") is True  # family

    def test_custom_token(self):
        assert is_emoji("<:custom:1234567890123456789>") is True
        assert is_emoji("<a:spin:9876543210987654321>") is True

    def test_custom_token_with_a_short_id_rejected(self):
        """discord.py reads an id under 13 digits as no id, and Discord refuses the name."""
        assert is_emoji("<:custom:123456789>") is False
        assert is_emoji("<a:spin:987654321>") is False

    def test_shortcode_rejected(self):
        assert is_emoji(":trophy:") is False

    def test_plain_text_rejected(self):
        assert is_emoji("hello") is False
        assert is_emoji("cafe") is False

    def test_non_ascii_text_rejected(self):
        # Non-ASCII but carries ASCII letters -- not an emoji.
        assert is_emoji("café") is False

    def test_empty_and_whitespace_rejected(self):
        assert is_emoji("") is False
        assert is_emoji("   ") is False
        assert is_emoji(None) is False

    def test_digits_rejected(self):
        assert is_emoji("123") is False

    def test_malformed_token_rejected(self):
        assert is_emoji("<:bad>") is False

    @pytest.mark.parametrize("value", [5, b"\xf0\x9f\x8f\x86", ["x"]], ids=["int", "bytes", "list"])
    def test_a_value_that_is_not_text_raises(self, value):
        with pytest.raises(TypeError, match=r"^is_emoji\(\) takes a str, got "):
            is_emoji(value)


class TestSlugify:
    """slugify() keeps ASCII letters and digits, joined by single underscores."""

    def test_the_documented_examples(self):
        from cascadeui import slugify

        assert slugify("Color Roles") == "color_roles"
        assert slugify("He/Him") == "he_him"
        assert slugify("Tickets #1") == "tickets_1"

    def test_text_with_no_ascii_letter_or_digit_gives_nothing(self):
        from cascadeui import slugify

        assert slugify("日本語") == ""
        assert slugify("\U0001f389") == ""

    @pytest.mark.parametrize("value", [5, None, b"roles"], ids=["int", "none", "bytes"])
    def test_a_value_that_is_not_text_raises(self, value):
        from cascadeui import slugify

        with pytest.raises(TypeError, match=r"^slugify\(\) takes a str, got "):
            slugify(value)


class TestEmojiValidator:
    """The emoji() validator factory gates a field on is_emoji."""

    def test_emoji_passes(self):
        assert emoji()("\U0001f3c6", {}, {}).valid is True

    def test_custom_token_passes(self):
        assert emoji()("<:custom:1234567890123456789>", {}, {}).valid is True

    def test_custom_token_with_a_short_id_fails(self):
        """The answer becomes a button's emoji, which Discord refuses with a short id."""
        assert emoji()("<:custom:123>", {}, {}).valid is False

    def test_non_emoji_fails(self):
        result = emoji()("not an emoji", {}, {})
        assert result.valid is False
        assert result.message

    def test_empty_passes(self):
        # Empty is allowed; required=/min_length forbid blank, not this validator.
        assert emoji()("", {}, {}).valid is True
        assert emoji()(None, {}, {}).valid is True

    def test_custom_message(self):
        result = emoji(msg="Pick an emoji!")("nope", {}, {})
        assert result.message == "Pick an emoji!"

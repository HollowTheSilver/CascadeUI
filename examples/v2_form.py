"""
V2 Form -- CascadeUI V2 Form & Validation
==========================================

A registration form built entirely from a declarative ``fields=[...]``
list on ``FormLayoutView``. Each group's ``"text"`` and ``"integer"``
fields show their answers beside an Edit button that opens them in one
:class:`cascadeui.Modal` pre-populated from ``self.values``; four of the
builtin validator factories are demonstrated in one place, along with one
async validator.

Each entry is a :class:`cascadeui.FormField` dataclass. The typed
variant validates ``id``, ``label``, and ``type`` at construction --
a typo like ``type="interger"`` raises ``ValueError`` immediately
instead of surfacing as a render-time mystery. Patterns also accept
the raw ``{...}`` dict shape for one-line prototypes; ``FormField``
is the recommended form once a field list grows past a couple of
entries.

Fields collected:

    - Username     text    min_length + regex + async "already taken" check
    - Email        text    regex
    - Password     text    min_length + regex
    - Age          integer typed numeric range (min_value + max_value)
    - Bio          text    max_length
    - Country      select  choices validator

Each group's Edit button opens a modal of that group's text and integer
fields. A Discord modal holds five inputs, so ``FormLayoutView`` raises
``ValueError`` at construction for a sixth such field in one group (or six
with no group), before anyone clicks a button.

V2 features on display:

    - Native ``"text"`` field rendering beside each group's Edit button
    - Typed ``"integer"`` field with numeric ``min_value`` / ``max_value``
      kwargs -- the pattern parses the string to ``int`` before validation,
      so range checks are type-preserving rather than string-matching
    - Four builtin validator factories (``min_length``, ``max_length``,
      ``regex``, ``choices``) + one async validator (simulated username
      uniqueness check)
    - Cross-field rule in ``on_submit`` via ``set_field_error`` -- a
      constraint spanning two fields (age vs country) that a per-field
      validator cannot express; setting the error keeps the form open
    - Field grouping via the ``group`` kwarg -- fields next to each other
      with the same group label render under one heading in the form's card
    - ``on_field_changed`` hook -- selecting a country updates the
      email field's placeholder with a domain hint for the next modal
      open, keeping the suggestion out of the validated values
    - ``MODAL_SUBMITTED`` dispatch flows through the Redux pipeline, so
      text-edit hops show up in ``/cascadeui inspect`` History with the
      form's view id as source
    - One themed card with section dividers, option buttons, and an
      Edit button per group, from the default ``FormLayoutView``
      display (no override needed)
    - ``build_extra_items()`` adds a Cancel button the form keeps through
      every rebuild, so a user can close a form they abandoned

Commands:
    /v2form   Open the registration form

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import asyncio

import discord
from discord.ext import commands
from discord.ext.commands import Context

from cascadeui import (
    FormField,
    FormLayoutView,
    ValidationResult,
    choices,
    max_length,
    min_length,
    regex,
)

# Pretend this set lives in a database somewhere. The async validator
# below simulates a network round-trip before checking membership.
_TAKEN_USERNAMES = {"admin", "root", "cascadeui", "hollow"}


async def username_available(value, field, all_values):
    """Async validator: simulate a "username already taken" lookup.

    Real deployments would hit a database or HTTP API here; the
    ``asyncio.sleep`` keeps the demo honest about the I/O cost without
    dragging in any external dependencies.
    """
    await asyncio.sleep(0.2)
    if value and value.lower() in _TAKEN_USERNAMES:
        return ValidationResult(valid=False, message="Username is already taken")
    return ValidationResult(valid=True)


# // ========================================( View )======================================== // #


class RegistrationFormView(FormLayoutView):
    """Declarative V2 registration form.

    The entire form is defined by ``fields=[...]``. Text and integer
    fields show beside the Edit button ``FormLayoutView`` gives each group;
    the select field's five countries render as a row of buttons with the
    pick highlighted. On submit, ``on_submit`` receives the validated
    values and renders a confirmation embed. Cancel closes the form without
    submitting.
    """

    instance_limit = 1
    instance_scope = "user"  # one open form per user, across guilds
    instance_policy = "reject"  # block a second concurrent form for the same user
    instance_limit_message = "You already have a registration form open. Submit or cancel it first."
    exit_policy = "delete"
    # Filling in a modal takes a while; discord.py's default is 180 seconds.
    timeout = 600.0
    state_scope = None
    owner_only = True
    auto_defer = True

    def __init__(self, *args, **kwargs):
        # Each field is a ``FormField`` dataclass -- the typed construction
        # path catches typos (e.g. ``type="interger"``) at construction time
        # rather than at first render. Each one becomes a plain dict in
        # ``self.fields``, which ``on_field_changed`` below reads.
        fields = [
            # Fields carry a ``group`` label so the V2 form heads each group
            # in its card and gives each group's text answers an Edit button
            # of their own. The labels are free-form; fields sharing one form
            # a group when they sit together in this list (a group split by
            # another field shows twice).
            #
            # A field's min_length / max_length become its Edit dialog's own
            # input limits, so Discord's dialog keeps an answer in range; the
            # validators are the form's check of every answer at Submit.
            FormField(
                id="username",
                label="Username",
                type="text",
                required=True,
                placeholder="3-20 chars, alphanumeric + underscores",
                min_length=3,
                max_length=20,
                validators=[
                    min_length(3),
                    regex(r"[a-zA-Z0-9_]+", "Alphanumeric and underscores only"),
                    username_available,
                ],
                group="Account",
            ),
            FormField(
                id="email",
                label="Email",
                type="text",
                required=True,
                placeholder="you@example.com",
                max_length=100,
                validators=[
                    regex(r"[^@\s]+@[^@\s]+\.[^@\s]+", "Must be a valid email address"),
                ],
                group="Account",
            ),
            FormField(
                id="password",
                label="Password",
                type="text",
                required=True,
                # secret masks the value in the form display: the entered
                # password renders as dots, not plaintext. Discord modals
                # cannot mask the input itself, so this covers the
                # form's own display only.
                secret=True,
                placeholder="8+ chars, letters and digits",
                style=discord.TextStyle.short,
                min_length=8,
                max_length=64,
                validators=[
                    min_length(8),
                    regex(r"(?=.*[A-Za-z])(?=.*\d).+", "Must contain letters and digits"),
                ],
                group="Account",
            ),
            # The Age field uses the ``integer`` typed variant so the
            # pattern parses and range-checks the value automatically --
            # ``min_value`` / ``max_value`` become numeric constraints,
            # not string validators running after parse.
            FormField(
                id="age",
                label="Age",
                type="integer",
                required=True,
                placeholder="13-120",
                min_value=13,
                max_value=120,
                group="Profile",
            ),
            FormField(
                id="bio",
                label="Bio",
                type="text",
                required=False,
                placeholder="Tell us about yourself (optional)",
                style=discord.TextStyle.paragraph,
                max_length=500,
                validators=[max_length(500)],
                group="Profile",
            ),
            FormField(
                id="country",
                label="Country",
                type="select",
                required=True,
                # Shown only when the field draws as a dropdown: more than
                # five options, or one with a description or a long label.
                placeholder="Select your country...",
                options=[
                    {"label": "United States", "value": "us"},
                    {"label": "United Kingdom", "value": "uk"},
                    {"label": "Canada", "value": "ca"},
                    {"label": "Germany", "value": "de"},
                    {"label": "Japan", "value": "jp"},
                ],
                validators=[choices(["us", "uk", "ca", "de", "jp"])],
                group="Location",
            ),
        ]

        super().__init__(
            *args,
            title="Registration Form",
            fields=fields,
            **kwargs,
        )

    def build_extra_items(self):
        # Built once; the form puts it back after each field change rebuilds
        # the tree. With instance_limit = 1, an abandoned form would otherwise
        # hold the user's slot until the timeout.
        self.add_exit_button(label="Cancel")

    async def on_field_changed(self, field_id, old, new):
        """Fires after a field value changes (select, toggle, modal write-back).

        The country choice sets the email field's *placeholder* to a matching
        domain hint for the next modal open. It rides the placeholder rather
        than ``self.values``, because a hint is not an entered value and must
        never reach the data the form validates and submits. ``update_field()``
        checks the new placeholder as the constructor would, and the render
        that follows this hook shows it.
        """
        if field_id == "country" and new:
            default_domain = {
                "us": "example.com",
                "uk": "example.co.uk",
                "ca": "example.ca",
                "de": "example.de",
                "jp": "example.co.jp",
            }.get(new, "example.com")
            self.update_field("email", placeholder=f"you@{default_domain}")

    async def on_submit(self, interaction, values):
        """Confirm registration, or reject a cross-field rule and stay open."""
        # Cross-field rule: a per-field validator sees only its own field, so a
        # constraint that spans two fields belongs here, in on_submit. This
        # form asks age 20 or over for JP: set_field_error surfaces the failure inline
        # on the age field and re-renders; returning keeps the form open so the
        # user can fix it (set_form_error is the sibling for a banner above
        # every field, e.g. a whole-form business rule).
        if values["country"] == "jp" and values["age"] < 20:
            await self.set_field_error("age", "Must be 20 or older to register with country JP.")
            return

        embed = discord.Embed(
            title="\N{WHITE HEAVY CHECK MARK} Registration Complete",
            color=discord.Color.green(),
        )
        embed.add_field(name="Username", value=values["username"], inline=True)
        embed.add_field(name="Email", value=values["email"], inline=True)
        embed.add_field(name="Age", value=str(values["age"]), inline=True)
        embed.add_field(name="Country", value=values["country"].upper(), inline=True)
        if values.get("bio"):
            embed.add_field(name="Bio", value=values["bio"], inline=False)
        await self.respond(interaction, embed=embed, ephemeral=True)
        await self.exit()


# // ========================================( Cog )======================================== // #


class V2FormExample(commands.Cog, name="v2_form_example"):
    """V2 declarative registration form with native text-field support."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="v2form",
        description="Open a V2 registration form with declarative fields and full validation.",
    )
    async def v2form(self, context: Context) -> None:
        """Open the registration form.

        Click Edit beside Account to fill in username, email, and
        password, and beside Profile for age and bio. Pick a country
        from its buttons, then hit Submit. Four builtin validator factories,
        one typed integer field with numeric range, and one async
        uniqueness check run on submit; failures surface per-field
        inline on the form body, and a successful submit sends an
        ephemeral confirmation.
        """
        view = RegistrationFormView(context=context)
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(V2FormExample(bot=bot))

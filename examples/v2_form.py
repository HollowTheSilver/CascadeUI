"""
V2 Form -- A Sign-Up Form From a List of Fields
===============================================

A registration form written as a list. ``FormLayoutView`` draws it, opens the
modals, checks the answers, and shows each problem beside its field.

Three things to notice:
    - Each ``FormField`` says what it is and how it is checked. A misspelled
      type raises when the form is built, not when someone opens it.
    - Checks come at three levels: the modal's own limits, a field's
      ``validators`` (one of them async, as a database lookup would be), and
      ``on_submit()`` for a rule that needs two answers.
    - ``on_submit()`` runs only with answers that passed. That is where a bot
      saves them.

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

    A real bot would query a database or an HTTP API here; the
    ``asyncio.sleep`` stands in for the wait.
    """
    await asyncio.sleep(0.2)
    if value and value.lower() in _TAKEN_USERNAMES:
        return ValidationResult(valid=False, message="Username is already taken")
    return ValidationResult(valid=True)


# // ========================================( View )======================================== // #


class RegistrationFormView(FormLayoutView):
    """Six fields in three groups, each group with an Edit button of its own.

    A modal holds five inputs, so a sixth text or integer field in one group
    raises when the form is built.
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
            # A field's min_length / max_length become its Edit modal's own
            # input limits, so Discord keeps an answer in range; the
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
                id="invite",
                label="Invite Code",
                type="text",
                required=True,
                # secret shows the answer as dots on the form, which the whole
                # channel can read. Discord's modal shows what is typed, so a
                # bot never asks for a password.
                secret=True,
                placeholder="8+ letters and digits",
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
        # hold the user's one open form until the timeout.
        self.add_exit_button(label="Cancel", emoji=None)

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

        # Save the answers here: every check has passed, e.g.
        #     await db.create_account(interaction.user.id, **values)

        # Typed text is escaped, so a * or _ in it shows as typed.
        shown = discord.utils.escape_markdown
        embed = discord.Embed(
            title="\N{WHITE HEAVY CHECK MARK} Registration Complete",
            color=discord.Color.green(),
        )
        embed.add_field(name="Username", value=shown(values["username"]), inline=True)
        embed.add_field(name="Email", value=shown(values["email"]), inline=True)
        embed.add_field(name="Age", value=str(values["age"]), inline=True)
        embed.add_field(name="Country", value=values["country"].upper(), inline=True)
        if values.get("bio"):
            embed.add_field(name="Bio", value=shown(values["bio"]), inline=False)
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
        view = RegistrationFormView(context=context)
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(V2FormExample(bot=bot))

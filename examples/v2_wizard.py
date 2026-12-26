"""
V2 Wizard -- D&D Character Creator
==================================

A multi-step character creator that demonstrates ``WizardLayoutView``
with most of the wizard's features in one flow:

    - A live character-sheet preview card, shown on every step, that fills
      in as choices are made (portrait via ``image_section``, re-rollable)
    - Controls folded into titled cards (``action_section`` / ``choice_row`` /
      ``toggle_section``)
    - ``choice_row`` segmented controls that highlight the active option and
      auto-fold to a dropdown once the option set outgrows a button row
    - Cascading choices where later options depend on earlier ones
    - Structured modal inputs across all five wrapper types: the name
      modal pairs a ``TextInput`` with an optional ``FileUpload`` portrait
      (the upload replaces the generated preview image), and the
      background modal combines a paragraph ``TextInput`` with a
      ``RadioGroup``, a ``CheckboxGroup``, and a ``Checkbox`` in one form
    - Point-pool allocation with a live ``progress_bar``
    - Per-step validators that block progression with fail-loud errors
    - Navigation-button customization via the
      ``back/next/finish_button_{label,emoji,style}`` triples
    - Edit buttons on the review step that open one step with ``show_step()``
      and come straight back, unless the edit undid a later answer
    - ``on_finish`` as a method hook that posts the finished sheet
    - A Cancel button added once through ``build_extra_items``, kept on
      every step

Commands:
    /v2wizard   Start the character creator

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import logging
import uuid
from typing import Optional
from urllib.parse import quote

import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow, TextDisplay

from cascadeui import (
    Checkbox,
    CheckboxGroup,
    DisplayLayoutView,
    FileUpload,
    Modal,
    RadioGroup,
    StatefulSelect,
    TextInput,
    ValidationResult,
    WizardLayoutView,
    WizardStep,
    action_section,
    button_row,
    card,
    choice_row,
    divider,
    image_section,
    key_value,
    progress_bar,
    toggle_section,
)

# // ========================================( Character data )======================================== // #


logger = logging.getLogger(__name__)


RACES = ["Human", "Elf", "Dwarf", "Halfling"]

# Class availability is gated by race: Halflings cannot be Paladins,
# Dwarves cannot be Wizards, and so on. Picking a race narrows the class
# options on the next step.
CLASSES_BY_RACE = {
    "Human": ["Fighter", "Wizard", "Rogue", "Cleric"],
    "Elf": ["Wizard", "Ranger", "Rogue"],
    "Dwarf": ["Fighter", "Cleric", "Paladin"],
    "Halfling": ["Rogue", "Bard"],
}

SUBCLASSES_BY_CLASS = {
    "Fighter": ["Champion", "Battle Master"],
    "Wizard": ["Evoker", "Illusionist"],
    "Rogue": ["Thief", "Assassin"],
    "Cleric": ["Life Domain", "War Domain"],
    "Ranger": ["Hunter", "Gloom Stalker"],
    "Paladin": ["Devotion", "Vengeance"],
    "Bard": ["Lore", "Valor"],
}

ALIGNMENTS = [
    "Lawful Good",
    "Neutral Good",
    "Chaotic Good",
    "Lawful Neutral",
    "True Neutral",
    "Chaotic Neutral",
    "Lawful Evil",
    "Neutral Evil",
    "Chaotic Evil",
]

# Common is always known; racial languages are pre-selected when the
# race is chosen.
LANGUAGES = ["Common", "Elvish", "Dwarvish", "Halfling", "Draconic", "Infernal", "Celestial"]
RACIAL_LANGUAGES = {
    "Human": [],
    "Elf": ["Elvish"],
    "Dwarf": ["Dwarvish"],
    "Halfling": ["Halfling"],
}

# Origin and tool proficiencies are collected inside the background modal
# via RadioGroup and CheckboxGroup, so the step card stays compact while
# the modal carries the structured detail.
ORIGINS = ["Noble", "Commoner", "Outlander"]
TOOLS = ["Smith's tools", "Thieves' tools", "Herbalism kit", "Cartographer's tools"]

ABILITIES = ["STR", "DEX", "CON", "INT", "WIS", "CHA"]
ABILITY_NAMES = {
    "STR": "Strength",
    "DEX": "Dexterity",
    "CON": "Constitution",
    "INT": "Intelligence",
    "WIS": "Wisdom",
    "CHA": "Charisma",
}

# Every ability starts at 8 and the character has 6 points to spend.
# Each click of the ability-increment select adds 1 to the chosen score.
STARTING_SCORE = 8
POINT_POOL = 6
MAX_SCORE = 15


def image_only(attachments, field, all_values):
    """Refuse a portrait that is not an image, which would render as a broken one."""
    for attachment in attachments or ():
        if not (attachment.content_type or "").startswith("image/"):
            return ValidationResult(valid=False, message=f"{attachment.filename} is not an image.")
    return ValidationResult(valid=True)


# // ========================================( Wizard )======================================== // #


class CharacterCreatorView(WizardLayoutView):
    """Multi-step D&D character creator built on ``WizardLayoutView``.

    Step order:
        1. Identity     -- Name (modal) and race
        2. Class        -- Race-gated class and class-gated subclass
        3. Attributes   -- Point-pool allocation across six stats
        4. Background   -- Alignment, languages, destiny, and a backstory modal
        5. Destiny      -- Conditional flavor step (Heroic Destiny only)
        6. Review       -- Full character sheet summary
    """

    # // ----( Policies )---- // #
    owner_only = True
    auto_defer = True
    instance_limit = 1
    instance_scope = "user"  # One open creator per user, across guilds.
    # Reject rather than replace: a half-built character lives on instance
    # attributes, so replacing the view would discard six steps of input with
    # nothing to recover it from. Rejecting sends the message below instead,
    # which only the reject path ever reads.
    instance_policy = "reject"
    exit_policy = "delete"
    # Time spent typing in a modal counts against the timeout, since nothing
    # reaches the view until it is submitted, and a modal submitted after the
    # timeout reaches a closed wizard. The backstory takes up to 1500
    # characters, so the default 180s is too short.
    timeout = 900.0
    # state_scope = None because character sheet state lives on instance
    # attributes (_name, _race, etc.), not the Redux tree.
    state_scope = None
    instance_limit_message = (
        "You already have a character creator open. Finish it or press Cancel before "
        "starting another."
    )
    # A name or backstory modal submitted after the creator closed is answered
    # with this instead of the library's own words.
    session_ended_message = "This character creator has closed. Run /v2wizard to start again."
    # The sheet shows text the user typed, in a channel others read: a name
    # such as @everyone is drawn and pings nobody, on every redraw.
    allowed_mentions = discord.AllowedMentions.none()

    # // ----( Progress header )---- // #
    # ``show_progress_bar = True`` tells ``WizardLayoutView`` to render each
    # step's name and a proportional progress bar above it, so the step
    # cards below carry no title of their own. A step that returns one card
    # joins this header's card; these steps return two (the sheet and its
    # controls), so the header keeps a card of its own.
    show_progress_bar = True

    # // ----( Navigation-button customization )---- // #
    # Every navigation button on every wizard step is built from these
    # class attributes.
    back_button_label = "Previous"
    back_button_emoji = "\N{LEFTWARDS BLACK ARROW}\N{VARIATION SELECTOR-16}"
    back_button_style = discord.ButtonStyle.secondary
    next_button_label = "Continue"
    next_button_emoji = "\N{BLACK RIGHTWARDS ARROW}\N{VARIATION SELECTOR-16}"
    next_button_style = discord.ButtonStyle.primary
    finish_button_label = "Create Character"
    finish_button_emoji = "\N{GAME DIE}"
    finish_button_style = discord.ButtonStyle.success

    def __init__(self, *args, **kwargs):
        # Character sheet state. Every step reads from and writes to
        # these attributes; the preview and review compose them into cards.
        self._name: str = ""
        self._portrait: str = ""  # Uploaded portrait URL; falls back to DiceBear
        # The generated portrait's seed. Held rather than derived from the
        # name so editing a name does not silently redraw the face; the
        # re-roll button on the sheet is what changes it.
        self._portrait_seed: str = uuid.uuid4().hex[:8]
        self._race: str = ""
        self._class: str = ""
        self._subclass: str = ""
        self._scores: dict[str, int] = {a: STARTING_SCORE for a in ABILITIES}
        self._backstory: str = ""
        self._origin: str = ""
        self._tools: list[str] = []
        self._haunted: bool = False
        self._alignment: str = ""
        self._languages: list[str] = []
        self._heroic_destiny: bool = False

        # Builders are passed uncalled (``self.build_identity``): the wizard
        # calls one each time its step renders, so it reads the attributes
        # above as they stand then. Review has no validator: every field was
        # checked on an earlier step, and one here would gate Finish.
        steps = [
            WizardStep(
                name="\N{PERFORMING ARTS} Identity",
                builder=self.build_identity,
                validator=self.validate_identity,
            ),
            WizardStep(
                name="\N{CROSSED SWORDS}\N{VARIATION SELECTOR-16} Class",
                builder=self.build_class,
                validator=self.validate_class,
            ),
            WizardStep(
                name="\N{BAR CHART} Attributes",
                builder=self.build_attributes,
                validator=self.validate_attributes,
            ),
            WizardStep(
                name="\N{SCROLL} Background",
                builder=self.build_background,
                validator=self.validate_background,
            ),
            # The Destiny step is conditional: it renders only when the
            # Heroic Destiny toggle on the Background step is set. Conditions
            # are re-evaluated on every navigation, so toggling the flag off
            # hides the step immediately and the step indicator re-flows.
            WizardStep(
                name="\N{SPARKLES} Heroic Destiny",
                builder=self.build_destiny,
                condition=lambda v: v._heroic_destiny,
            ),
            WizardStep(name="\N{WHITE HEAVY CHECK MARK} Review", builder=self.build_review),
        ]
        # The review's Edit buttons are made from the steps themselves.
        self._creator_steps = steps
        # The step an Edit button opened, until Continue has brought the user back.
        self._editing: Optional[int] = None
        super().__init__(*args, steps=steps, **kwargs)

    # // ========================================( Lifecycle hooks )======================================== // #

    async def on_step_entered(self, step_index: int):
        """Fires when Next, Back, or ``show_step()`` moves to a step, before
        its builder runs.

        If this raises, the wizard stays on the step it was on and the user is told.
        """
        if self._editing is not None and step_index > self._editing:
            # Continue after an edit: straight back to the review, unless the
            # edit undid a later answer (another race can rule the class out),
            # whose step is then the one being edited.
            target = await self._first_unfinished_step()
            self._editing = target if target < self.step_count - 1 else None
            if target != step_index:
                # notify=False, or the jump would call this hook again.
                await self.show_step(target, notify=False)
                step_index = target
        logger.info(
            f"Wizard step entered: user={self.user_id} step={step_index + 1}/{self.step_count}"
        )

    async def on_validation_failed(self, step_index: int, error: str, interaction):
        """Fires when the current step's validator returns ``(False, error)``.

        The log line is an addition. The ``super()`` call is what preserves
        the built-in behavior: the base hook sends ``error`` to the user as
        an ephemeral response. An override that skips it silently hides why
        the wizard will not advance, so always call up unless you replace
        the feedback yourself with ``self.respond(interaction, ...)``.
        """
        logger.info(f"Wizard step refused: user={self.user_id} step={step_index + 1}: {error}")
        await super().on_validation_failed(step_index, error, interaction)

    def build_extra_items(self):
        # Built once; the wizard keeps it below the navigation row on every step.
        self.add_exit_button(label="Cancel")

    # // ========================================( Derived helpers )======================================== // #

    @property
    def _points_spent(self) -> int:
        return sum(self._scores.values()) - STARTING_SCORE * len(ABILITIES)

    @property
    def _points_remaining(self) -> int:
        return POINT_POOL - self._points_spent

    def _available_classes(self) -> list[str]:
        return CLASSES_BY_RACE.get(self._race, [])

    def _available_subclasses(self) -> list[str]:
        return SUBCLASSES_BY_CLASS.get(self._class, [])

    # // ========================================( Live character sheet )======================================== // #

    def _portrait_url(self) -> str:
        """The generated portrait, from a seed this view holds.

        Uses DiceBear's ``adventurer`` style. The seed is per-character
        rather than derived from any field, so the face stays put while
        the sheet fills in and changes only when the user asks for it.
        A ``Section`` accessory cannot be null, so a seed always exists.
        """
        return (
            f"https://api.dicebear.com/9.x/adventurer/png"
            f"?seed={quote(self._portrait_seed)}&size=256"
        )

    async def _reroll_portrait(self, interaction):
        """Draw a new face, then rebuild the step that is on screen.

        The whole pattern in one callback: mutate local state, re-run the
        builder, ship one edit. ``redraw()`` runs the wizard's own step
        render, so the sheet and the step's controls both re-render.
        """
        self._portrait_seed = uuid.uuid4().hex[:8]
        await self.redraw()

    def _build_sheet_preview(self):
        """The live character sheet, shown on top of every step.

        Only fields that have been filled render, so the card grows as the
        flow progresses.
        """
        # Escaped, a * or _ in the name shows as typed.
        name = discord.utils.escape_markdown(self._name) or "Unnamed Hero"
        lineage = f"{self._race} {self._class}".strip()
        subclass = f" \N{MIDDLE DOT} {self._subclass}" if self._subclass else ""
        summary = f"*{lineage}{subclass}*" if self._race else "*Pick a race to begin your legend.*"

        fields: dict[str, str] = {}
        if self._race:
            fields["Race"] = self._race
        if self._class:
            fields["Class"] = f"{self._class} ({self._subclass})" if self._subclass else self._class
        if self._points_remaining != POINT_POOL:
            fields["Attributes"] = " \N{MIDDLE DOT} ".join(
                f"{a} {self._scores[a]}" for a in ABILITIES
            )
        if self._alignment:
            fields["Alignment"] = self._alignment
        if self._origin or self._haunted:
            quirk = "haunted past" if self._haunted else ""
            fields["Origin"] = " \N{MIDDLE DOT} ".join(p for p in (self._origin, quirk) if p)
        if self._tools:
            fields["Tools"] = ", ".join(self._tools)
        if self._languages:
            fields["Languages"] = ", ".join(self._languages)
        if self._heroic_destiny:
            fields["Destiny"] = "Marked for greatness"

        # An uploaded portrait (from the name modal's FileUpload) replaces
        # the generated one the moment it lands.
        portrait = self._portrait or self._portrait_url()
        children: list = [image_section(f"### \N{PAGE FACING UP} {name}", summary, url=portrait)]
        # Only offered for the generated portrait: an uploaded one is the
        # user's own image and re-rolling would discard it.
        if not self._portrait:
            children.append(
                action_section(
                    "Not the face you pictured?",
                    label="Random",
                    emoji="\N{GAME DIE}",
                    custom_id="wiz_reroll_portrait",
                    callback=self._reroll_portrait,
                )
            )
        if fields:
            children.append(divider())
            children.append(key_value(fields))
        return card(*children, color=discord.Color.dark_teal())

    # // ========================================( Step 1 - Identity )======================================== // #

    async def build_identity(self):
        """Name (a modal, opened from an ``action_section``) + race as a choice_row."""
        shown = discord.utils.escape_markdown(self._name) or "_not set_"

        controls = card(
            TextDisplay(
                "Every adventurer starts with a name and a lineage. The "
                "classes available on the next step depend on the race chosen."
            ),
            divider(),
            action_section(
                f"**Name:** {shown}",
                label="Edit Name" if self._name else "Enter Name",
                callback=self._open_name_modal,
                style=discord.ButtonStyle.primary,
                emoji="\N{WRITING HAND}\N{VARIATION SELECTOR-16}",
            ),
            choice_row(
                {race: race for race in RACES},
                on_select=self._on_race_selected,
                selected=self._race or None,
            ),
            color=discord.Color.blurple(),
        )
        return [self._build_sheet_preview(), controls]

    def _build_name_modal(self) -> Modal:
        """Compose the identity modal: name text plus an optional portrait.

        The uploaded attachment's URL replaces the generated portrait in the
        sheet preview.
        """
        name_input = TextInput(
            label="Character Name",
            key="name",
            placeholder="e.g. Kael Ironbeard",
            default=self._name or None,
            required=True,
            min_length=1,
            max_length=40,
        )
        portrait_input = FileUpload(
            label="Portrait",
            key="portrait",
            description="Optional: upload an image to replace the generated portrait.",
            required=False,
            max_values=1,
            validators=[image_only],
        )

        async def on_submitted(modal_interaction, values):
            # Each answer under its input's key.
            self._name = values["name"].strip()
            if values["portrait"]:
                self._portrait = values["portrait"][0].url
            await self.redraw()

        return Modal(
            title="Name your character",
            inputs=[name_input, portrait_input],
            callback=on_submitted,
        )

    async def _open_name_modal(self, interaction):
        await self.open_modal(interaction, self._build_name_modal())

    async def _on_race_selected(self, interaction, value):
        if value != self._race:
            # The old race's languages go and the new one's come; any the user
            # picked besides them stay.
            chosen = set(self._languages) - set(RACIAL_LANGUAGES.get(self._race, ()))
            self._race = value
            self._languages = sorted({"Common"} | chosen | set(RACIAL_LANGUAGES[value]))
            # The class pool is gated by race: one the new race rules out is
            # cleared, and the step asks again.
            if self._class not in self._available_classes():
                self._class = self._subclass = ""
        await self.redraw()

    async def validate_identity(self):
        if not self._name:
            return False, "Enter a character name before continuing."
        if not self._race:
            return False, "Choose a race before continuing."
        return True, ""

    # // ========================================( Step 2 - Class )======================================== // #

    async def build_class(self):
        """Class + subclass as segmented choice_rows, gated by the race.

        The subclass row appears only once a class is chosen, so the
        dependency chain is obvious.
        """
        children: list = [
            TextDisplay(
                f"**{self._race}** characters can train as any of the classes below. "
                "A subclass appears once a class is chosen."
            ),
            divider(),
            choice_row(
                {c: c for c in self._available_classes()},
                on_select=self._on_class_selected,
                selected=self._class or None,
            ),
        ]
        if self._class:
            children.append(TextDisplay("**Subclass**"))
            children.append(
                choice_row(
                    {s: s for s in self._available_subclasses()},
                    on_select=self._on_subclass_selected,
                    selected=self._subclass or None,
                )
            )
        controls = card(*children, color=discord.Color.dark_red())
        return [self._build_sheet_preview(), controls]

    async def _on_class_selected(self, interaction, value):
        if value != self._class:
            # Subclass pool is gated by class, so changing class clears
            # any stale subclass choice.
            self._class = value
            self._subclass = ""
        await self.redraw()

    async def _on_subclass_selected(self, interaction, value):
        self._subclass = value
        await self.redraw()

    async def validate_class(self):
        if not self._class:
            return False, "Choose a class before continuing."
        if not self._subclass:
            return False, "Choose a subclass before continuing."
        return True, ""

    # // ========================================( Step 3 - Attributes )======================================== // #

    async def build_attributes(self):
        """Point-pool allocation across six attributes.

        The pool is shown as a live ``progress_bar``; the increment select
        keeps its dynamic labels (too long for buttons), and Reset is folded
        into the card via ``action_section``.
        """
        lines = "  \N{MIDDLE DOT}  ".join(f"{a} **{self._scores[a]}**" for a in ABILITIES)

        # Only abilities below the cap that the pool can still afford are
        # offered. An empty list yields a disabled placeholder automatically.
        eligible = [
            a for a in ABILITIES if self._scores[a] < MAX_SCORE and self._points_remaining > 0
        ]
        if eligible:
            placeholder = "Spend a point on..."
        elif self._points_remaining == 0:
            placeholder = "Pool empty - press Continue"
        else:
            placeholder = "Every score is at the cap - press Reset"

        increment_select = StatefulSelect(
            placeholder=placeholder,
            options=[
                discord.SelectOption(
                    label=f"+1 {ABILITY_NAMES[a]} (now {self._scores[a]} \N{RIGHTWARDS ARROW} {self._scores[a] + 1})",
                    value=a,
                )
                for a in eligible
            ],
            callback=self._on_point_spent,
        )

        controls = card(
            TextDisplay(
                f"Every attribute starts at {STARTING_SCORE}. Spend all {POINT_POOL} "
                f"points to continue; scores cap at {MAX_SCORE}."
            ),
            divider(),
            TextDisplay(lines),
            progress_bar(self._points_spent, POINT_POOL, width=12, show_percent=False),
            TextDisplay(f"-# {self._points_remaining} of {POINT_POOL} points remaining"),
            ActionRow(increment_select),
            action_section(
                "Start the allocation over.",
                label="Reset",
                callback=self._reset_scores,
                style=discord.ButtonStyle.secondary,
                emoji="\N{LEFTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16}",
            ),
            color=discord.Color.gold(),
        )
        return [self._build_sheet_preview(), controls]

    async def _on_point_spent(self, interaction, values):
        ability = values[0]
        if ability in self._scores and self._points_remaining > 0:
            if self._scores[ability] < MAX_SCORE:
                self._scores[ability] += 1
        await self.redraw()

    async def _reset_scores(self, interaction):
        self._scores = {a: STARTING_SCORE for a in ABILITIES}
        await self.redraw()

    async def validate_attributes(self):
        if self._points_remaining != 0:
            return (
                False,
                f"Allocate every point before continuing ({self._points_remaining} remaining).",
            )
        return True, ""

    # // ========================================( Step 4 - Background )======================================== // #

    async def build_background(self):
        """Alignment, languages, destiny, and a background modal, one card.

        Alignment and languages are ``choice_row``s past the button
        threshold, so both render as dropdowns.
        """
        backstory = self._backstory.strip()
        if backstory:
            preview = backstory[:200] + ("..." if len(backstory) > 200 else "")
            backstory_summary = f"**Backstory:** {preview}"
        else:
            backstory_summary = "**Backstory:** _not written yet_"

        controls = card(
            TextDisplay(
                "Choose an alignment, the languages this character knows, and "
                "write a backstory to bring them to life."
            ),
            divider(),
            action_section(
                backstory_summary,
                label="Edit Background" if self._backstory else "Write Background",
                callback=self._open_backstory_modal,
                style=discord.ButtonStyle.primary,
                emoji="\N{MEMO}",
            ),
            TextDisplay("**Alignment**"),
            choice_row(
                {a: a for a in ALIGNMENTS},
                on_select=self._on_alignment_selected,
                selected=self._alignment or None,
                placeholder="Choose an alignment...",
            ),
            TextDisplay("**Languages**"),
            choice_row(
                {lang: lang for lang in LANGUAGES},
                on_select=self._on_languages_selected,
                selected=set(self._languages),
                multi=True,
                placeholder="Select languages known...",
            ),
            toggle_section(
                "**Heroic Destiny** - fate has marked this character for greatness",
                active=self._heroic_destiny,
                on_toggle=self._on_destiny_toggled,
            ),
            color=discord.Color.dark_purple(),
        )
        return [self._build_sheet_preview(), controls]

    def _build_background_modal(self) -> Modal:
        """Compose the background modal: one form, four input types.

        Each input pre-fills from the current sheet, so re-opening the
        modal shows the character as already built.
        """
        backstory_input = TextInput(
            label="Backstory",
            key="backstory",
            placeholder="Where did your character come from? What drives them?",
            default=self._backstory or None,
            required=True,
            min_length=20,
            max_length=1500,
            style=discord.TextStyle.paragraph,
        )
        origin_input = RadioGroup(
            label="Origin",
            key="origin",
            required=False,
            options=[{"label": o, "value": o, "default": o == self._origin} for o in ORIGINS],
        )
        tools_input = CheckboxGroup(
            label="Tool Proficiencies",
            key="tools",
            description="Pick up to two.",
            required=False,
            max_values=2,
            options=[{"label": t, "value": t, "default": t in self._tools} for t in TOOLS],
        )
        haunted_input = Checkbox(
            label="Haunted Past",
            key="haunted",
            description="Something from long ago still follows this character.",
            default=self._haunted,
        )

        async def on_submitted(modal_interaction, values):
            # Kept as typed, so the Edit modal's prefill always fits its min_length.
            self._backstory = values["backstory"]
            self._origin = values["origin"] or ""
            self._tools = list(values["tools"] or [])
            self._haunted = bool(values["haunted"])
            await self.redraw()

        return Modal(
            title="Character Background",
            inputs=[backstory_input, origin_input, tools_input, haunted_input],
            callback=on_submitted,
        )

    async def _open_backstory_modal(self, interaction):
        await self.open_modal(interaction, self._build_background_modal())

    async def _on_alignment_selected(self, interaction, value):
        self._alignment = value
        await self.redraw()

    async def _on_languages_selected(self, interaction, values):
        self._languages = sorted(values)
        await self.redraw()

    async def _on_destiny_toggled(self, interaction, active):
        # toggle_section delivers the requested state when the callback
        # declares a second parameter, so no manual flip is needed.
        self._heroic_destiny = active
        await self.redraw()

    async def validate_background(self):
        if len(self._backstory.strip()) < 20:
            return False, "Write at least 20 characters of backstory before continuing."
        if not self._alignment:
            return False, "Choose an alignment before continuing."
        if not self._languages:
            return False, "Select at least one language before continuing."
        return True, ""

    # // ========================================( Step 5 - Destiny (conditional) )======================================== // #

    async def build_destiny(self):
        """Flavor card rendered only when Heroic Destiny is enabled.

        Reached via ``condition=lambda v: v._heroic_destiny`` on the step
        definition. No validator -- a user who flips Heroic Destiny off on an
        earlier back-nav no longer sees this step.
        """
        return [
            self._build_sheet_preview(),
            card(
                TextDisplay(
                    f"A prophecy has marked **{discord.utils.escape_markdown(self._name)}** "
                    "for greatness. "
                    "When the campaign begins, the DM will consult the "
                    "*Book of Fates* and assign a personal destiny arc "
                    "tied to the character's chosen alignment."
                ),
                color=discord.Color.gold(),
            ),
        ]

    # // ========================================( Step 6 - Review )======================================== // #

    async def build_review(self):
        """Final review: the live sheet plus the full backstory and a prompt.

        The preview already shows the assembled stats, so review adds the
        full backstory (which the preview truncates) and the finish prompt.
        """
        backstory = self._backstory.strip()
        if len(backstory) > 600:
            backstory = backstory[:597] + "..."

        detail = card(
            # >>> quotes every line that follows, and a backstory can hold several.
            TextDisplay(f"**Backstory**\n>>> {backstory}"),
            divider(),
            TextDisplay("-# Edit a step, or press **Create Character** to finish."),
            button_row(
                {
                    # The step's name without the emoji it starts with.
                    step.name.split(" ", 1)[1]: self._make_edit(step_index)
                    for step_index, step in enumerate(self._creator_steps)
                    if step.validator
                },
                emoji="\N{PENCIL}\N{VARIATION SELECTOR-16}",
            ),
            color=discord.Color.green(),
        )
        return [self._build_sheet_preview(), detail]

    def _make_edit(self, step_index: int):
        """Factory for an Edit callback bound to one step."""

        async def edit(interaction):
            self._editing = step_index
            await self.show_step(step_index)

        return edit

    async def _first_unfinished_step(self) -> int:
        """The first step whose answers no longer pass, or the review.

        ``show_step()`` runs no validator, so they are asked here.
        """
        for step_index, step in enumerate(self._creator_steps):
            if step.validator is None or (step.condition and not step.condition(self)):
                continue
            passed, _ = await step.validator()
            if not passed:
                return step_index
        return self.step_count - 1

    # // ========================================( Finish )======================================== // #

    async def on_finish(self, interaction):
        """Reply with the finished character sheet as an ephemeral card.

        Fires when the finish button is clicked on the last step. The
        override replaces the default, which only exits. The closing
        ``exit()`` deletes the wizard message under ``exit_policy``.
        """
        stats_line = " \N{MIDDLE DOT} ".join(f"{a} {self._scores[a]}" for a in ABILITIES)
        destiny_tag = " *(Hero of Destiny)*" if self._heroic_destiny else ""

        body = card(
            image_section(
                f"## \N{GAME DIE} {discord.utils.escape_markdown(self._name)}{destiny_tag}",
                f"*{self._race} {self._class} \N{MIDDLE DOT} {self._subclass}*",
                url=self._portrait or self._portrait_url(),
            ),
            divider(),
            key_value(
                {
                    "Attributes": stats_line,
                    "Alignment": self._alignment,
                    "Languages": ", ".join(self._languages),
                    **({"Origin": self._origin} if self._origin else {}),
                    **({"Tools": ", ".join(self._tools)} if self._tools else {}),
                }
            ),
            divider(),
            TextDisplay("-# Your character is ready."),
            color=discord.Color.green(),
        )
        # send() registers the summary with the inspector, instance limits, and
        # state cleanup; a raw view= kwarg bypasses all three.
        summary = DisplayLayoutView(container=body, interaction=interaction)
        await summary.send(ephemeral=True)
        await self.exit()


# // ========================================( Cog )======================================== // #


class V2WizardExample(commands.Cog, name="v2_wizard_example"):
    """D&D character creator showcasing the V2 multi-step wizard pattern."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="v2wizard",
        description="Start a multi-step D&D character creator.",
    )
    async def v2wizard(self, context: Context) -> None:
        """Open the character creator wizard.

        The steps lead from identity through class, attributes, and background
        to a final review card. A live character-sheet preview fills in as
        the flow progresses, and the finish button posts the completed sheet
        back to the invoking user.
        """
        view = CharacterCreatorView(context=context)
        await view.send()


async def setup(bot) -> None:
    await bot.add_cog(V2WizardExample(bot=bot))

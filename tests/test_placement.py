# // ========================================( Modules )======================================== // #


import pytest
from discord import Object, SelectOption, UnfurledMediaItem
from discord.ui import (
    ActionRow,
    Button,
    Checkbox,
    CheckboxGroup,
    Container,
    File,
    FileUpload,
    Label,
    LayoutView,
    MediaGallery,
    Modal,
    RadioGroup,
    Section,
    Select,
    Separator,
    TextDisplay,
    TextInput,
    Thumbnail,
    UserSelect,
    View,
)
from helpers import RenderableLayoutView, make_interaction

from cascadeui import (
    PersistentLayoutView,
    StatefulButton,
    StatefulLayoutView,
    StatefulSelect,
    StatefulView,
    action_section,
    alert,
    button_row,
    card,
    confirm_section,
    divider,
    file_attachment,
    gallery,
    gap,
    image_section,
    key_value,
    link_section,
    progress_bar,
    stats_card,
    tab_nav,
    toggle_section,
    validate_view,
)
from cascadeui.views._placement import (
    validate_button_faces,
    validate_placement,
    validate_select_bounds,
    validate_text_caps,
    validate_unique_custom_ids,
    validate_unique_ids,
    validate_unique_option_values,
)


async def _noop(interaction):
    pass


def _view_with(*items):
    """Build a bare LayoutView holding the given items at top level."""
    v = LayoutView()
    for item in items:
        v.add_item(item)
    return v


# // ========================================( Top-Level Rejections )======================================== // #


class TestTopLevelRejections:
    """LayoutView top-level children must be Container / Section / TextDisplay /
    MediaGallery / File / Separator / ActionRow."""

    def test_empty_top_level_view_rejected(self):
        # A components-v2 message needs >= 1 top-level component; the empty
        # tree is the one shape the per-child walk cannot reach.
        v = _view_with()
        with pytest.raises(ValueError, match="no top-level components"):
            validate_placement(v)

    def test_an_empty_persistent_panel_is_not_told_to_draw_in_on_load(self):
        """A restore runs no on_load(), so the fix names __init__ or build_ui()."""
        from cascadeui import PersistentLayoutView

        with pytest.raises(ValueError, match=r"__init__ or build_ui\(\): a restore") as held:
            validate_placement(PersistentLayoutView(persistence_key="empty:1"))
        assert "before every send" not in str(held.value)

    def test_standalone_button_at_top_level_rejected(self):
        v = _view_with(Button(custom_id="b", label="L"))
        with pytest.raises(ValueError, match="Button cannot be a child of LayoutView"):
            validate_placement(v)

    def test_a_dynamic_button_at_top_level_is_rejected(self):
        from discord.ui import DynamicItem

        class _Dyn(DynamicItem[Button], template=r"dt:(?P<x>\d+)"):
            def __init__(self, x: int):
                super().__init__(Button(custom_id=f"dt:{x}", label="L"))

        with pytest.raises(ValueError, match="Button cannot be a child of LayoutView"):
            validate_placement(_view_with(_Dyn(1)))

    def test_standalone_select_at_top_level_rejected(self):
        v = _view_with(Select(custom_id="s", placeholder="p"))
        with pytest.raises(ValueError, match="Select cannot be a child of LayoutView"):
            validate_placement(v)

    def test_standalone_user_select_at_top_level_rejected(self):
        v = _view_with(UserSelect(custom_id="us"))
        with pytest.raises(ValueError, match="UserSelect cannot be a child of LayoutView"):
            validate_placement(v)

    def test_standalone_thumbnail_at_top_level_rejected(self):
        v = _view_with(Thumbnail(media="https://e.com/a.png"))
        with pytest.raises(ValueError, match="Thumbnail cannot be a child of LayoutView"):
            validate_placement(v)


# // ========================================( Container Rejections )======================================== // #


class TestContainerRejections:
    """Container children must be ActionRow / TextDisplay / Section /
    MediaGallery / File / Separator. No nesting, no standalone interactive."""

    def test_container_nesting_rejected(self):
        outer = Container(Container(TextDisplay("inner")))
        v = _view_with(outer)
        with pytest.raises(ValueError, match="Container cannot be a child of Container"):
            validate_placement(v)

    def test_container_nesting_path_includes_indices(self):
        outer = Container(TextDisplay("first"), Container(TextDisplay("second")))
        v = _view_with(outer)
        with pytest.raises(ValueError, match=r"Container\[1\]"):
            validate_placement(v)

    def test_a_dynamic_button_in_a_container_is_rejected(self):
        from discord.ui import DynamicItem

        class _Dyn(DynamicItem[Button], template=r"dc:(?P<x>\d+)"):
            def __init__(self, x: int):
                super().__init__(Button(custom_id=f"dc:{x}", label="L"))

        with pytest.raises(ValueError, match="Button cannot be a child of Container"):
            validate_placement(_view_with(Container(_Dyn(1))))

    def test_button_in_container_rejected(self):
        v = _view_with(Container(Button(custom_id="b", label="L")))
        with pytest.raises(ValueError, match="Button cannot be a child of Container"):
            validate_placement(v)

    def test_select_in_container_rejected(self):
        v = _view_with(Container(Select(custom_id="s", placeholder="p")))
        with pytest.raises(ValueError, match="Select cannot be a child of Container"):
            validate_placement(v)

    def test_thumbnail_in_container_rejected(self):
        v = _view_with(Container(Thumbnail(media="https://e.com/a.png")))
        with pytest.raises(ValueError, match="Thumbnail cannot be a child of Container"):
            validate_placement(v)


# // ========================================( Section Rejections )======================================== // #


class TestSectionRejections:
    """Section children must all be TextDisplay; accessory must be Button or
    Thumbnail. Section nested inside Section is also rejected."""

    def test_section_select_accessory_rejected(self):
        s = Section(TextDisplay("hi"), accessory=Select(custom_id="s", placeholder="p"))
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="Select cannot be a child of Section.accessory"):
            validate_placement(v)

    def test_section_textdisplay_accessory_rejected(self):
        s = Section(TextDisplay("hi"), accessory=TextDisplay("right"))
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="TextDisplay cannot be a child of Section.accessory"):
            validate_placement(v)

    def test_section_container_accessory_rejected(self):
        s = Section(TextDisplay("hi"), accessory=Container(TextDisplay("inner")))
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="Container cannot be a child of Section.accessory"):
            validate_placement(v)

    def test_section_button_child_rejected(self):
        # Section's left column should only hold TextDisplay.
        s = Section(
            Button(custom_id="b", label="L"),
            accessory=Thumbnail(media="https://e.com/a.png"),
        )
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="Button cannot be a child of Section.children"):
            validate_placement(v)

    def test_section_at_top_level_with_bad_accessory_rejected(self):
        # The Container wrapper is not required for Section to surface.
        s = Section(TextDisplay("hi"), accessory=Select(custom_id="s", placeholder="p"))
        v = _view_with(s)
        with pytest.raises(ValueError, match="Section.accessory"):
            validate_placement(v)

    def test_section_in_section_rejected(self):
        # Section nested inside Section -- Discord rejects at HTTP send.
        inner = Section(TextDisplay("inner"), accessory=Button(custom_id="b1", label="L1"))
        outer = Section(inner, accessory=Thumbnail(media="https://e.com/a.png"))
        v = _view_with(Container(outer))
        with pytest.raises(ValueError, match="Section cannot be a child of Section"):
            validate_placement(v)


# // ========================================( Modal-Only Component Rejections )======================================== // #


class TestModalOnlyTypeRejections:
    """Label, TextInput, RadioGroup, CheckboxGroup, Checkbox, FileUpload belong
    inside a Modal. Adding them to a LayoutView or Container triggers Discord
    HTTP 400."""

    def test_label_at_top_level_rejected(self):
        v = _view_with(Label(text="Field", component=Checkbox(custom_id="cb")))
        with pytest.raises(ValueError, match="Label is a modal-only component"):
            validate_placement(v)

    def test_radiogroup_at_top_level_rejected(self):
        v = _view_with(RadioGroup(options=[]))
        with pytest.raises(ValueError, match="RadioGroup is a modal-only component"):
            validate_placement(v)

    def test_checkboxgroup_at_top_level_rejected(self):
        v = _view_with(CheckboxGroup(options=[]))
        with pytest.raises(ValueError, match="CheckboxGroup is a modal-only component"):
            validate_placement(v)

    def test_checkbox_at_top_level_rejected(self):
        v = _view_with(Checkbox(custom_id="cb"))
        with pytest.raises(ValueError, match="Checkbox is a modal-only component"):
            validate_placement(v)

    def test_fileupload_at_top_level_rejected(self):
        v = _view_with(FileUpload())
        with pytest.raises(ValueError, match="FileUpload is a modal-only component"):
            validate_placement(v)

    def test_textinput_at_top_level_rejected(self):
        v = _view_with(TextInput(label="Name"))
        with pytest.raises(ValueError, match="TextInput is a modal-only component"):
            validate_placement(v)

    def test_textinput_in_an_action_row_rejected(self):
        v = _view_with(ActionRow(TextInput(label="Name")))
        with pytest.raises(ValueError, match="TextInput"):
            validate_placement(v)

    def test_label_in_container_rejected(self):
        v = _view_with(Container(Label(text="Field", component=Checkbox(custom_id="cb2"))))
        with pytest.raises(ValueError, match="Label is a modal-only component"):
            validate_placement(v)

    def test_radiogroup_in_container_rejected(self):
        v = _view_with(Container(RadioGroup(options=[])))
        with pytest.raises(ValueError, match="RadioGroup is a modal-only component"):
            validate_placement(v)


# // ========================================( ActionRow Rejections )======================================== // #


class TestActionRowRejections:
    """ActionRow children must be Button or Select."""

    def test_textdisplay_in_actionrow_rejected(self):
        v = _view_with(ActionRow(TextDisplay("hi")))
        with pytest.raises(ValueError, match="TextDisplay cannot be a child of ActionRow"):
            validate_placement(v)

    def test_section_in_actionrow_rejected(self):
        s = Section(TextDisplay("hi"), accessory=Button(custom_id="b", label="L"))
        v = _view_with(ActionRow(s))
        with pytest.raises(ValueError, match="Section cannot be a child of ActionRow"):
            validate_placement(v)

    def test_thumbnail_in_actionrow_rejected(self):
        v = _view_with(ActionRow(Thumbnail(media="https://e.com/a.png")))
        with pytest.raises(ValueError, match="Thumbnail cannot be a child of ActionRow"):
            validate_placement(v)


# // ========================================( Negative Tests: Builders Pass Clean )======================================== // #


class TestTextDisplaySize:
    """TextDisplay content over Discord's 4000-char cap is caught pre-flight.

    discord.py stores content as a plain string with no length check, so an
    oversized body used to pass the validator and 400 at send. The validator
    already enforced the parallel MediaGallery cap but skipped this one.
    """

    def test_oversized_top_level_rejected(self):
        v = _view_with(TextDisplay("x" * 4001))
        with pytest.raises(ValueError, match="4000-character cap"):
            validate_placement(v)

    def test_oversized_container_child_rejected(self):
        v = _view_with(Container(TextDisplay("y" * 5000)))
        with pytest.raises(ValueError, match="TextDisplay content"):
            validate_placement(v)

    def test_oversized_section_child_rejected(self):
        v = _view_with(Container(Section(TextDisplay("z" * 4001), accessory=Thumbnail("u"))))
        with pytest.raises(ValueError, match="TextDisplay content"):
            validate_placement(v)

    def test_exactly_at_cap_passes(self):
        v = _view_with(TextDisplay("a" * 4000))
        validate_placement(v)


class TestButtonLabelSize:
    """Button label over Discord's 80-char cap is caught pre-flight.

    discord.py stores label as a plain string with no length check, so an
    oversized label used to pass the validator and 400 at send. Buttons are
    visited at two seams: ActionRow children and Section accessories.
    """

    def test_oversized_label_in_actionrow_rejected(self):
        v = _view_with(ActionRow(Button(custom_id="b", label="L" * 81)))
        with pytest.raises(ValueError, match="Button label is 81 characters"):
            validate_placement(v)

    def test_oversized_label_as_section_accessory_rejected(self):
        s = Section(TextDisplay("hi"), accessory=Button(custom_id="b", label="Z" * 90))
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="80-character cap"):
            validate_placement(v)

    def test_exactly_at_cap_passes(self):
        v = _view_with(ActionRow(Button(custom_id="b", label="L" * 80)))
        validate_placement(v)

    @staticmethod
    def _dynamic(label):
        from discord.ui import DynamicItem

        class _Dyn(DynamicItem[Button], template=r"dl:(?P<x>\d+)"):
            def __init__(self, x: int):
                super().__init__(Button(custom_id=f"dl:{x}", label=label))

        return _Dyn(1)

    def test_an_oversized_dynamic_button_label_is_rejected(self):
        """The check read only plain Buttons, so a DynamicItem (every role
        button among them) sent an 81-character label to be refused by Discord."""
        v = _view_with(ActionRow(self._dynamic("L" * 81)))
        with pytest.raises(ValueError, match="Button label is 81 characters"):
            validate_placement(v)

    def test_an_oversized_dynamic_accessory_label_is_rejected(self):
        s = Section(TextDisplay("hi"), accessory=self._dynamic("Z" * 90))
        with pytest.raises(ValueError, match="80-character cap"):
            validate_placement(_view_with(Container(s)))


class TestButtonUrlSize:
    """Link-button url over Discord's 512-char cap is caught pre-flight.

    discord.py stores ``url`` unchecked, same as the label, so an
    oversized link URL constructs cleanly and 400s at send.
    """

    def test_oversized_url_rejected(self):
        v = _view_with(ActionRow(Button(label="go", url="https://e.com/" + "x" * 500)))
        with pytest.raises(ValueError, match="Button url is 514 characters"):
            validate_placement(v)

    def test_oversized_url_as_section_accessory_rejected(self):
        s = Section(
            TextDisplay("hi"), accessory=Button(label="go", url="https://e.com/" + "x" * 500)
        )
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="512-character cap"):
            validate_placement(v)

    def test_exactly_at_cap_passes(self):
        base = "https://e.com/"
        v = _view_with(ActionRow(Button(label="go", url=base + "x" * (512 - len(base)))))
        validate_placement(v)


class TestEmptyButtonUrl:
    """An empty link-button url is rejected on the media-reference reasoning.

    A URL is machine-consumed, so a blank one cannot resolve and ships to
    be refused as a form error naming no component. Whitespace-only counts
    as empty, one notch stricter than the text checks.
    """

    def test_empty_url_rejected(self):
        v = _view_with(ActionRow(Button(label="go", url="")))
        with pytest.raises(ValueError, match="Button url is empty"):
            validate_placement(v)

    def test_whitespace_url_rejected_as_section_accessory(self):
        s = Section(TextDisplay("hi"), accessory=Button(label="go", url="   "))
        v = _view_with(s)
        with pytest.raises(ValueError, match="Button url is empty"):
            validate_placement(v)

    def test_urlless_button_passes(self):
        # An ordinary button stores url=None; only a present-but-blank
        # string is the mistake this check exists for.
        v = _view_with(ActionRow(Button(label="go", custom_id="ok")))
        validate_placement(v)


class TestCustomIdLengthCap:
    """An oversized custom_id is caught at both seams that read one.

    The per-node check rides the structural walk (V2 only); the
    uniqueness walk carries its own length check because it is the only
    walk that runs for V1 views and the only one that visits DynamicItem.
    """

    def test_pre_flight_walk_rejects_oversized_custom_id(self):
        v = _view_with(ActionRow(Button(label="go", custom_id="x" * 101)))
        with pytest.raises(ValueError, match="custom_id is 101 characters"):
            validate_placement(v)

    def test_uniqueness_walk_rejects_oversized_custom_id_on_v1(self):
        view = View()
        view.add_item(Button(label="go", custom_id="x" * 101))
        with pytest.raises(ValueError, match="over Discord's 100-character cap"):
            validate_unique_custom_ids(view)

    async def test_a_v2_view_names_the_path_to_an_oversized_custom_id(self):
        """The uniqueness walk ran first and refused the id without its path, so
        the structural walk's message could never be seen."""
        from cascadeui import StatefulLayoutView

        view = StatefulLayoutView(interaction=make_interaction())
        view.add_item(Container(ActionRow(Button(label="go", custom_id="x" * 101))))
        with pytest.raises(
            ValueError,
            match=r"(?s)custom_id is 101 characters.*Path: StatefulLayoutView -> Container\[0\]",
        ):
            view._check_placement()

    def test_exactly_at_cap_passes_both_walks(self):
        v = _view_with(ActionRow(Button(label="go", custom_id="x" * 100)))
        validate_placement(v)
        validate_unique_custom_ids(v)


class TestSelectPlaceholderSize:
    """Select placeholder over Discord's 150-char cap is caught pre-flight."""

    def test_oversized_placeholder_rejected(self):
        v = _view_with(ActionRow(Select(custom_id="s", placeholder="p" * 151)))
        with pytest.raises(ValueError, match="Select placeholder is 151 characters"):
            validate_placement(v)

    def test_exactly_at_cap_passes(self):
        v = _view_with(ActionRow(Select(custom_id="s", placeholder="p" * 150)))
        validate_placement(v)

    def test_auto_populated_select_without_options_passes(self):
        # UserSelect exposes no ``.options``; the option walk must not crash.
        v = _view_with(ActionRow(UserSelect(custom_id="us", placeholder="pick")))
        validate_placement(v)


class TestSelectOptionTextSize:
    """SelectOption label / value / description over Discord's 100-char cap are
    each caught pre-flight; discord.py stores all three unchecked."""

    def test_oversized_option_label_rejected(self):
        select = Select(custom_id="s", options=[SelectOption(label="A" * 101, value="v")])
        v = _view_with(ActionRow(select))
        with pytest.raises(ValueError, match="SelectOption label is 101 characters"):
            validate_placement(v)

    def test_oversized_option_value_rejected(self):
        select = Select(custom_id="s", options=[SelectOption(label="A", value="v" * 101)])
        v = _view_with(ActionRow(select))
        with pytest.raises(ValueError, match="SelectOption value is 101 characters"):
            validate_placement(v)

    def test_oversized_option_description_rejected(self):
        select = Select(
            custom_id="s",
            options=[SelectOption(label="A", value="v", description="d" * 101)],
        )
        v = _view_with(ActionRow(select))
        with pytest.raises(ValueError, match="SelectOption description is 101 characters"):
            validate_placement(v)

    def test_oversized_option_path_names_option_index(self):
        select = Select(
            custom_id="s",
            options=[
                SelectOption(label="ok", value="v0"),
                SelectOption(label="B" * 101, value="v1"),
            ],
        )
        v = _view_with(ActionRow(select))
        with pytest.raises(ValueError, match=r"options\[1\]"):
            validate_placement(v)

    def test_all_fields_exactly_at_cap_pass(self):
        select = Select(
            custom_id="s",
            options=[SelectOption(label="A" * 100, value="v" * 100, description="d" * 100)],
        )
        v = _view_with(ActionRow(select))
        validate_placement(v)


class TestBuildersPassClean:
    """Every cascadeui v2 builder produces a tree the validator accepts."""

    def test_card_with_strings(self):
        v = _view_with(card("## Title", "Body line"))
        validate_placement(v)

    def test_card_with_action_section(self):
        v = _view_with(card(action_section("Click", label="Go", callback=_noop)))
        validate_placement(v)

    def test_card_with_image_section(self):
        v = _view_with(card(image_section("Profile", url="https://e.com/a.png")))
        validate_placement(v)

    def test_card_with_link_section(self):
        v = _view_with(card(link_section("Docs", label="Open", url="https://e.com")))
        validate_placement(v)

    def test_card_with_toggle_section(self):
        v = _view_with(card(toggle_section("Module", active=True, on_toggle=_noop)))
        validate_placement(v)

    def test_card_with_confirm_section(self):
        v = _view_with(card(*confirm_section("Sure?", on_confirm=_noop, on_cancel=_noop)))
        validate_placement(v)

    def test_card_with_button_row(self):
        v = _view_with(card(button_row({"A": _noop, "B": _noop})))
        validate_placement(v)

    def test_card_with_tab_nav(self):
        v = _view_with(card(tab_nav({"One": _noop, "Two": _noop})))
        validate_placement(v)

    def test_card_with_gallery(self):
        v = _view_with(card(gallery("https://e.com/a.png", "https://e.com/b.png")))
        validate_placement(v)

    def test_card_with_file_attachment(self):
        v = _view_with(card(file_attachment("attachment://report.pdf")))
        validate_placement(v)

    def test_card_with_separators(self):
        v = _view_with(card(divider(), gap(), divider(large=True)))
        validate_placement(v)

    def test_card_with_key_value_and_progress(self):
        v = _view_with(card(key_value({"Score": 42}), progress_bar(7, 10)))
        validate_placement(v)

    def test_alert(self):
        v = _view_with(alert("Settings saved", level="success"))
        validate_placement(v)

    def test_stats_card(self):
        v = _view_with(stats_card("Server", {"Members": 42}))
        validate_placement(v)

    def test_stateful_button_in_actionrow(self):
        """StatefulButton is a Button subclass; the validator accepts it."""
        row = ActionRow(StatefulButton(label="Click", callback=_noop))
        v = _view_with(Container(row))
        validate_placement(v)


# // ========================================( Path String Format )======================================== // #


class TestPathStrings:
    """Error messages include a readable path through the tree."""

    def test_path_starts_at_view_class(self):
        v = _view_with(Container(Container(TextDisplay("inner"))))
        with pytest.raises(ValueError, match="LayoutView ->"):
            validate_placement(v)

    def test_path_includes_violation_class(self):
        v = _view_with(Container(Button(custom_id="b", label="L")))
        with pytest.raises(ValueError, match=r"Container\[0\] -> Button\[0\]"):
            validate_placement(v)

    def test_path_carries_fix_text(self):
        v = _view_with(Container(Container(TextDisplay("inner"))))
        with pytest.raises(ValueError, match="Containers cannot nest"):
            validate_placement(v)

    def test_error_mentions_discord_400(self):
        v = _view_with(Container(Button(custom_id="b", label="L")))
        with pytest.raises(ValueError, match="HTTP 400"):
            validate_placement(v)

    def test_path_uses_actual_top_level_index(self):
        """Top-level index reflects the offending child's position, not [0]."""
        # Two valid top-level items, then a violation at index 2.
        v = LayoutView()
        v.add_item(TextDisplay("first"))
        v.add_item(TextDisplay("second"))
        v.add_item(Button(custom_id="b", label="L"))
        with pytest.raises(ValueError, match=r"Button\[2\]"):
            validate_placement(v)

    def test_path_uses_actual_container_child_index(self):
        """Container child index reflects the offending child's position."""
        outer = Container(
            TextDisplay("first"),
            TextDisplay("second"),
            Container(TextDisplay("nested at index 2")),
        )
        v = _view_with(outer)
        with pytest.raises(ValueError, match=r"Container\[0\] -> Container\[2\]"):
            validate_placement(v)


# // ========================================( MediaGallery Size Cap )======================================== // #


class TestMediaGallerySizeCap:
    """MediaGallery rejects more than 10 items; discord.py does not enforce."""

    def _gallery_with(self, count: int) -> MediaGallery:
        from discord.components import MediaGalleryItem

        items = [MediaGalleryItem(media=f"https://e.com/{i}.png") for i in range(count)]
        return MediaGallery(*items)

    def test_ten_items_accepted(self):
        v = _view_with(self._gallery_with(10))
        validate_placement(v)

    def test_eleven_items_rejected_at_top_level(self):
        v = _view_with(self._gallery_with(11))
        with pytest.raises(ValueError, match="MediaGallery exceeds Discord's 10-item cap"):
            validate_placement(v)

    def test_eleven_items_rejected_in_container(self):
        v = _view_with(Container(self._gallery_with(11)))
        with pytest.raises(ValueError, match="MediaGallery exceeds Discord's 10-item cap"):
            validate_placement(v)

    def test_oversized_gallery_path_includes_index(self):
        v = _view_with(Container(TextDisplay("first"), self._gallery_with(15)))
        with pytest.raises(ValueError, match=r"MediaGallery\[1\]"):
            validate_placement(v)

    def test_count_in_error_matches_actual(self):
        v = _view_with(self._gallery_with(15))
        with pytest.raises(ValueError, match=r"got 15"):
            validate_placement(v)

    def test_zero_items_rejected_at_top_level(self):
        """Empty MediaGallery (1-10 floor violation) is caught by the validator."""
        v = _view_with(self._gallery_with(0))
        with pytest.raises(ValueError, match="MediaGallery has no items"):
            validate_placement(v)

    def test_zero_items_rejected_in_container(self):
        """Empty MediaGallery nested inside a Container is also caught."""
        v = _view_with(Container(self._gallery_with(0)))
        with pytest.raises(ValueError, match="MediaGallery has no items"):
            validate_placement(v)


class TestMediaDescriptionSize:
    """Thumbnail / MediaGalleryItem description over Discord's 1024-char cap.

    Discord's component reference documents ``description`` on both
    structures as alt text capped at 1024 characters; discord.py stores
    it unchecked, so oversized alt text constructs cleanly and 400s at
    send.
    """

    def test_oversized_thumbnail_description_rejected(self):
        s = Section(
            TextDisplay("hi"),
            accessory=Thumbnail("https://e.com/a.png", description="d" * 1025),
        )
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="Thumbnail description is 1025 characters"):
            validate_placement(v)

    def test_oversized_gallery_item_description_rejected(self):
        from discord.components import MediaGalleryItem

        g = MediaGallery(MediaGalleryItem("https://e.com/a.png", description="d" * 1025))
        v = _view_with(g)
        with pytest.raises(ValueError, match="MediaGalleryItem description is 1025 characters"):
            validate_placement(v)

    def test_exactly_at_cap_passes(self):
        from discord.components import MediaGalleryItem

        s = Section(
            TextDisplay("hi"),
            accessory=Thumbnail("https://e.com/a.png", description="d" * 1024),
        )
        g = MediaGallery(MediaGalleryItem("https://e.com/a.png", description="d" * 1024))
        validate_placement(_view_with(Container(s), g))

    def test_the_cap_is_public_as_the_number_the_check_refuses_past(self):
        """The cap was private, and discord.py's docstrings give 256, so a caller
        cutting descriptions to fit had no public number to cut to."""
        from discord.components import MediaGalleryItem

        import cascadeui
        from cascadeui.components import MAX_MEDIA_DESCRIPTION_CHARACTERS as from_components

        cap = cascadeui.MAX_MEDIA_DESCRIPTION_CHARACTERS
        assert cap == from_components
        validate_placement(
            _view_with(MediaGallery(MediaGalleryItem("https://e.com/a.png", description="d" * cap)))
        )
        over = MediaGallery(MediaGalleryItem("https://e.com/a.png", description="d" * (cap + 1)))
        with pytest.raises(ValueError, match=rf"over Discord's {cap}-character cap"):
            validate_placement(_view_with(over))


# // ========================================( Container Size Bounds )======================================== // #


class TestContainerSizeBounds:
    """Container must hold at least one child; Discord does not document
    a per-Container child cap (the only documented cap is the message-
    level 40-component recursive total). The library enforces ``min=1``
    conservatively because an empty Container has no content to render.
    """

    def test_empty_container_at_top_level_rejected(self):
        v = _view_with(Container())
        with pytest.raises(ValueError, match="Container has no children"):
            validate_placement(v)

    def test_container_with_one_child_accepted(self):
        v = _view_with(Container(TextDisplay("only")))
        validate_placement(v)

    def test_container_with_ten_children_accepted(self):
        children = [TextDisplay(f"item {i}") for i in range(10)]
        v = _view_with(Container(*children))
        validate_placement(v)

    def test_container_with_twenty_children_accepted(self):
        # Discord does not document a per-Container cap; a 20-child
        # Container ships cleanly as long as the recursive message-level
        # 40-component total is not exceeded (1 Container + 20 leaves = 21).
        children = [TextDisplay(f"item {i}") for i in range(20)]
        v = _view_with(Container(*children))
        validate_placement(v)


# // ========================================( Section Size Bounds )======================================== // #


class TestSectionSizeBounds:
    """Section must hold at least 1 child per Discord's documented contract.

    The ``components`` field is documented as "One to three child
    components". discord.py enforces the upper bound (max 3) at
    construction via ``Section.add_item``, so the validator only
    catches the lower-bound case discord.py allows but Discord
    rejects: a ``Section(accessory=...)`` with zero children.
    """

    def _section_with(self, count: int) -> Section:
        children = [TextDisplay(f"line {i}") for i in range(count)]
        return Section(*children, accessory=Thumbnail(media="https://e.com/x.png"))

    def test_section_with_one_child_accepted(self):
        v = _view_with(self._section_with(1))
        validate_placement(v)

    def test_section_with_three_children_accepted(self):
        v = _view_with(self._section_with(3))
        validate_placement(v)

    def test_empty_section_rejected(self):
        section = Section(accessory=Thumbnail(media="https://e.com/x.png"))
        v = _view_with(section)
        with pytest.raises(ValueError, match="Section has no children"):
            validate_placement(v)


# // ========================================( ActionRow Size Bounds )======================================== // #


class TestActionRowSizeBounds:
    """ActionRow must hold at least one child per Discord's documented contract."""

    def test_empty_actionrow_at_top_level_rejected(self):
        v = _view_with(ActionRow())
        with pytest.raises(ValueError, match="ActionRow has no children"):
            validate_placement(v)

    def test_empty_actionrow_in_container_rejected(self):
        # Wrap in Container so the Container size check passes; the ActionRow
        # size check is the failure under test.
        v = _view_with(Container(TextDisplay("filler"), ActionRow()))
        with pytest.raises(ValueError, match="ActionRow has no children"):
            validate_placement(v)

    def test_actionrow_with_one_button_accepted(self):
        row = ActionRow(Button(custom_id="b", label="L"))
        v = _view_with(Container(row))
        validate_placement(v)

    @pytest.mark.parametrize("buttons", [1, 4])
    def test_a_select_followed_by_buttons_is_rejected(self, buttons):
        """discord.py counts a select added first as one slot, so this row
        constructs; Discord allows a select only on a row of its own."""
        select = Select(custom_id="s", options=[SelectOption(label="a", value="a")])
        row = ActionRow(select, *[Button(custom_id=f"b{i}", label="L") for i in range(buttons)])
        v = _view_with(Container(TextDisplay("filler"), row))
        with pytest.raises(ValueError, match=f"ActionRow holds a Select beside {buttons} other"):
            validate_placement(v)

    def test_a_dynamic_item_select_followed_by_a_button_is_rejected(self):
        """A select wrapped in a DynamicItem is still a select to Discord."""
        from discord.ui import DynamicItem

        class _DynamicSelect(DynamicItem[Select], template=r"ds:(?P<x>\d+)"):
            def __init__(self, x: int):
                options = [SelectOption(label="a", value="a")]
                super().__init__(Select(custom_id=f"ds:{x}", options=options))

        row = ActionRow(_DynamicSelect(1), Button(custom_id="b", label="L"))
        v = _view_with(Container(TextDisplay("filler"), row))
        with pytest.raises(ValueError, match="ActionRow holds a Select beside 1 other"):
            validate_placement(v)

    def test_a_select_alone_is_accepted(self):
        select = Select(custom_id="s", options=[SelectOption(label="a", value="a")])
        validate_placement(_view_with(ActionRow(select)))

    def test_dynamic_item_in_actionrow_accepted(self):
        """DynamicItem-wrapped components serialize as Button/Select at send.

        DynamicItem is an Item subclass that is NOT a Button or Select
        subclass at the Python level, so the validator checks the component
        it carries; DynamicPersistentButton (CascadeUI's DynamicItem-based
        persistent button) and similar wrappers pass as the Button they hold.
        """
        from discord.ui import DynamicItem

        class _PassThroughDynamic(DynamicItem[Button], template=r"pt:(?P<x>\d+)"):
            def __init__(self, x: int):
                super().__init__(Button(custom_id=f"pt:{x}", label=f"L{x}"))

        row = ActionRow(_PassThroughDynamic(1))
        v = _view_with(Container(row))
        validate_placement(v)


# // ========================================( ClassVar Validation ) ======================================== // #


class TestValidatePlacementAttribute:
    """``validate_placement`` is validated through ``_BOOL_ATTRS`` at class
    definition time, so typos fail loud."""

    def test_non_bool_value_rejected_at_class_definition(self):
        from cascadeui import StatefulLayoutView

        with pytest.raises(TypeError, match="validate_placement must be a bool"):

            class _Bad(StatefulLayoutView):
                validate_placement = "yes"  # type: ignore[assignment]

    def test_bool_false_accepted_at_class_definition(self):
        from cascadeui import StatefulLayoutView

        class _OK(StatefulLayoutView):
            validate_placement = False

        assert _OK.validate_placement is False


# // ========================================( custom_id Uniqueness )======================================== // #


class TestUniqueCustomIds:
    """validate_unique_custom_ids rejects duplicate custom_ids in one tree."""

    def test_duplicate_buttons_raise(self):
        row = ActionRow()
        row.add_item(Button(label="a", custom_id="dup"))
        row.add_item(Button(label="b", custom_id="dup"))
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            validate_unique_custom_ids(_view_with(row))

    def test_error_names_the_repeated_id(self):
        row = ActionRow()
        row.add_item(Button(label="a", custom_id="choice"))
        row.add_item(Button(label="b", custom_id="choice"))
        with pytest.raises(ValueError, match="'choice'"):
            validate_unique_custom_ids(_view_with(row))

    def test_distinct_buttons_pass(self):
        row = ActionRow()
        row.add_item(Button(label="a", custom_id="x"))
        row.add_item(Button(label="b", custom_id="y"))
        validate_unique_custom_ids(_view_with(row))

    def test_duplicate_selects_across_rows_raise(self):
        row1 = ActionRow()
        row1.add_item(UserSelect(custom_id="s"))
        row2 = ActionRow()
        row2.add_item(UserSelect(custom_id="s"))
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            validate_unique_custom_ids(_view_with(row1, row2))

    def test_non_interactive_items_ignored(self):
        # Display items get an injected custom_id once attached, so the
        # detector discriminates by type: two of them never collide.
        validate_unique_custom_ids(_view_with(TextDisplay("a"), TextDisplay("b")))

    def test_v1_flat_view_duplicate_raises(self):
        # V1 View is a flat tree (no ActionRow nesting); walk_children still
        # yields the buttons, so one check covers both versions.
        v = View()
        v.add_item(Button(label="a", custom_id="dup"))
        v.add_item(Button(label="b", custom_id="dup"))
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            validate_unique_custom_ids(v)

    def test_dynamic_item_duplicate_raises(self):
        # DynamicItem wraps a Button but is not a Button subclass; the
        # detector includes it so two DynamicPersistentButton-style items
        # sharing an inner custom_id are caught, not just native buttons.
        from discord.ui import DynamicItem

        class _Dyn(DynamicItem[Button], template=r"dyn:(?P<x>\d+)"):
            def __init__(self, x: int):
                super().__init__(Button(custom_id=f"dyn:{x}", label=f"L{x}"))

        row1 = ActionRow()
        row1.add_item(_Dyn(1))
        row2 = ActionRow()
        row2.add_item(_Dyn(1))
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            validate_unique_custom_ids(_view_with(row1, row2))

    @pytest.mark.parametrize(
        "component",
        [
            lambda: Button(label="a", custom_id=""),
            lambda: Select(custom_id="", options=[SelectOption(label="a")]),
        ],
        ids=["button", "select"],
    )
    def test_an_empty_custom_id_raises(self, component):
        """discord.py keeps ``""`` (only ``None`` gets a generated id), leaves it
        out of a button's payload, and sends it on a select; Discord refuses both."""
        v = View()
        v.add_item(component())
        with pytest.raises(ValueError, match=r"custom_id is empty.*1 to 100 characters"):
            validate_unique_custom_ids(v)


class TestUniqueComponentIds:
    """validate_unique_ids rejects a duplicate or malformed component ``id``.

    ``id`` is a per-component integer distinct from ``custom_id``: every
    component carries one, not just interactive leaves, and discord.py
    stores whatever it is handed. The walk runs ungated from
    ``_check_placement`` for both V1 and V2 views.
    """

    def test_duplicate_int_id_raises(self):
        v = _view_with(TextDisplay("a", id=5), TextDisplay("b", id=5))
        with pytest.raises(ValueError, match="Duplicate component id: 5"):
            validate_unique_ids(v)

    def test_string_id_raises(self):
        # discord.py's setter stores the string as-is; it would reach
        # Discord unserializable and return an opaque 400.
        t = TextDisplay("a")
        v = _view_with(t)
        t.id = "x7"
        with pytest.raises(ValueError, match="Component id must be an int, got str"):
            validate_unique_ids(v)

    def test_bool_id_raises(self):
        # bool is an int subclass, so it passes a bare isinstance check
        # while serializing as true/false.
        t = TextDisplay("a")
        v = _view_with(t)
        t.id = True
        with pytest.raises(ValueError, match="Component id must be an int, got bool"):
            validate_unique_ids(v)

    def test_zero_id_raises(self):
        # Discord treats 0 as absent, so a caller-supplied 0 never sticks.
        v = _view_with(TextDisplay("a", id=0))
        with pytest.raises(ValueError, match="outside Discord's range"):
            validate_unique_ids(v)

    def test_over_range_id_raises(self):
        v = _view_with(TextDisplay("a", id=2**31))
        with pytest.raises(ValueError, match="outside Discord's range"):
            validate_unique_ids(v)

    def test_distinct_ids_and_unset_ids_pass(self):
        # A Separator with no id contributes nothing to the walk; distinct
        # ints on the rest pass.
        v = _view_with(TextDisplay("a", id=1), Separator(), TextDisplay("b", id=2))
        validate_unique_ids(v)


class TestUniqueOptionValues:
    """validate_unique_option_values rejects a select whose options repeat a value.

    Discord answers 50035 ("the specified option value is already used"), a
    rule its component reference does not state; discord.py builds the select
    either way. ``StatefulSelect`` refuses at construction, so these drive the
    shapes that bypass it.
    """

    @staticmethod
    def _select(*values, custom_id="pick"):
        options = [SelectOption(label=f"o{i}", value=v) for i, v in enumerate(values)]
        return Select(custom_id=custom_id, options=options)

    def test_a_raw_select_repeating_a_value_raises(self):
        v = _view_with(ActionRow(self._select("a", "b", "a")))
        with pytest.raises(ValueError, match="Duplicate select option value: 'a'"):
            validate_unique_option_values(v)

    def test_the_error_names_the_two_options_and_the_select(self):
        # A value built from data (a hash) is opaque; the labels name the records.
        v = _view_with(ActionRow(self._select("a", "a", custom_id="photos")))
        with pytest.raises(ValueError, match="options 'o0' and 'o1' in the select 'photos'"):
            validate_unique_option_values(v)

    def test_distinct_values_pass_and_two_selects_are_checked_apart(self):
        # Per select, as Discord's error points at one select's options.
        v = _view_with(
            ActionRow(self._select("a", "b", custom_id="one")),
            ActionRow(self._select("a", "b", custom_id="two")),
        )
        validate_unique_option_values(v)

    def test_a_v1_view_repeating_a_value_raises(self):
        v = View()
        v.add_item(self._select("a", "a"))
        with pytest.raises(ValueError, match="Duplicate select option value"):
            validate_unique_option_values(v)

    def test_an_option_added_after_construction_raises(self):
        sel = StatefulSelect(options=[SelectOption(label="A", value="a")], custom_id="later")
        sel.append_option(SelectOption(label="B", value="a"))
        with pytest.raises(ValueError, match="Duplicate select option value: 'a'"):
            validate_unique_option_values(_view_with(ActionRow(sel)))

    def test_a_select_inside_a_dynamic_item_is_checked(self):
        from discord.ui import DynamicItem

        class _DynSelect(DynamicItem[Select], template=r"dsel:(?P<x>\d+)"):
            def __init__(self, x: int):
                options = [SelectOption(label="A", value="v"), SelectOption(label="B", value="v")]
                super().__init__(Select(custom_id=f"dsel:{x}", options=options))

        with pytest.raises(ValueError, match="Duplicate select option value: 'v'"):
            validate_unique_option_values(_view_with(ActionRow(_DynSelect(1))))


class TestSelectBounds:
    """validate_select_bounds rejects a select no pick can satisfy.

    discord.py stores ``min_values`` and ``max_values`` unchecked, so a
    minimum above the maximum, or above the options a string select offers,
    constructs cleanly.
    """

    @staticmethod
    def _select(count, *, min_values=1, max_values=1, custom_id="pick"):
        options = [SelectOption(label=f"o{i}", value=f"v{i}") for i in range(count)]
        return Select(
            custom_id=custom_id, options=options, min_values=min_values, max_values=max_values
        )

    def test_a_minimum_above_the_maximum_raises(self):
        v = _view_with(ActionRow(self._select(4, min_values=3, max_values=2)))
        with pytest.raises(ValueError, match=r"min_values=3 above max_values=2"):
            validate_select_bounds(v)

    def test_a_minimum_above_the_option_count_raises(self):
        v = _view_with(ActionRow(self._select(2, min_values=3, max_values=3)))
        with pytest.raises(ValueError, match=r"min_values=3 and only 2 option"):
            validate_select_bounds(v)

    def test_an_entity_select_is_checked_for_its_bounds(self):
        # A user select has no options to count; only the pair is checked.
        v = _view_with(ActionRow(UserSelect(custom_id="who", min_values=3, max_values=2)))
        with pytest.raises(ValueError, match=r"the select 'who'.*min_values=3 above"):
            validate_select_bounds(v)

    def test_a_minimum_equal_to_the_maximum_and_the_options_passes(self):
        v = _view_with(
            ActionRow(self._select(3, min_values=3, max_values=3, custom_id="all")),
            ActionRow(self._select(2, min_values=0, max_values=2, custom_id="any")),
            ActionRow(UserSelect(custom_id="who", min_values=2, max_values=2)),
        )
        validate_select_bounds(v)

    def test_a_v1_view_is_checked(self):
        v = View()
        v.add_item(self._select(1, min_values=2, max_values=2))
        with pytest.raises(ValueError, match="no pick can reach the minimum"):
            validate_select_bounds(v)

    @pytest.mark.parametrize(
        "min_values, max_values, refusal",
        [
            (0, 26, r"max_values=26; Discord takes 1 to 25"),
            (0, 0, r"max_values=0; Discord takes 1 to 25"),
            (-1, 1, r"min_values=-1; Discord takes 0 to 25"),
        ],
    )
    def test_a_bound_outside_discords_range_raises(self, min_values, max_values, refusal):
        """A raw select's bounds reached Discord unchecked; the constructors
        that check them are CascadeUI's, so the walk covers the rest."""
        v = _view_with(ActionRow(self._select(4, min_values=min_values, max_values=max_values)))
        with pytest.raises(ValueError, match=refusal):
            validate_select_bounds(v)

    @pytest.mark.parametrize("bound", ["2", None, True])
    def test_a_bound_that_is_not_an_int_is_left_for_discord(self, bound):
        """The walk compared ``"2" > 3`` and raised its own TypeError from the
        send, naming no select."""
        v = _view_with(ActionRow(self._select(4, min_values=bound, max_values=3)))
        validate_select_bounds(v)

    def test_a_string_select_with_no_options_raises(self):
        v = _view_with(ActionRow(Select(custom_id="empty", options=[])))
        with pytest.raises(ValueError, match=r"the select 'empty'.*has no options"):
            validate_select_bounds(v)

    def test_a_raw_select_given_more_than_25_options_raises(self):
        """discord.py refuses a 26th option only through ``add_option()``; an
        ``options=`` list of 26 builds and reached Discord, which takes 25."""
        v = _view_with(ActionRow(self._select(26, custom_id="long")))
        with pytest.raises(ValueError, match=r"the select 'long'.*26 options.*at most 25"):
            validate_select_bounds(v)

    def test_a_v1_select_with_more_than_25_options_raises_at_validate(self):
        v = View()
        v.add_item(self._select(26, custom_id="long"))
        with pytest.raises(ValueError, match=r"26 options"):
            validate_select_bounds(v)

    def test_a_select_with_25_options_passes(self):
        validate_select_bounds(_view_with(ActionRow(self._select(25))))

    @pytest.mark.parametrize(
        "min_values, max_values, defaults, refusal",
        [
            (0, 1, 2, r"starts with 2 default value\(s\).*min_values=0 to max_values=1"),
            (2, 3, 1, r"starts with 1 default value\(s\).*min_values=2 to max_values=3"),
        ],
        ids=["above-the-maximum", "below-the-minimum"],
    )
    def test_default_values_outside_the_bounds_raise(
        self, min_values, max_values, defaults, refusal
    ):
        who = UserSelect(
            custom_id="who",
            min_values=min_values,
            max_values=max_values,
            default_values=[Object(id=i + 1) for i in range(defaults)],
        )
        with pytest.raises(ValueError, match=refusal):
            validate_select_bounds(_view_with(ActionRow(who)))

    def test_default_values_within_the_bounds_and_none_pass(self):
        v = _view_with(
            ActionRow(
                UserSelect(
                    custom_id="one",
                    min_values=0,
                    max_values=2,
                    default_values=[Object(id=1)],
                )
            ),
            ActionRow(UserSelect(custom_id="none", min_values=2, max_values=3)),
        )
        validate_select_bounds(v)


class TestButtonFaces:
    """validate_button_faces rejects a button that shows neither a label nor an emoji.

    Discord answers one with HTTP 400 ("label: This field is required", seen
    live); discord.py builds it without complaint and leaves out an empty label.
    """

    def test_a_button_with_neither_raises_naming_it(self):
        v = _view_with(ActionRow(Button(custom_id="blank")))
        with pytest.raises(ValueError, match=r"the button 'blank'.*neither a label nor an emoji"):
            validate_button_faces(v)

    def test_an_empty_label_counts_as_none(self):
        v = _view_with(ActionRow(Button(label="", custom_id="blank")))
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            validate_button_faces(v)

    def test_an_empty_emoji_counts_as_none(self):
        """discord.py turns emoji="" into a PartialEmoji with no name, which is
        truthy, so the walk passed what button_row refuses."""
        v = _view_with(ActionRow(Button(emoji="", custom_id="blank")))
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            validate_button_faces(v)
        ok = _view_with(ActionRow(Button(emoji="\N{THUMBS UP SIGN}", custom_id="thumb")))
        validate_button_faces(ok)

    def test_a_section_accessory_is_checked(self):
        v = _view_with(Section(TextDisplay("x"), accessory=Button(custom_id="acc")))
        with pytest.raises(ValueError, match="the button 'acc'"):
            validate_button_faces(v)

    def test_a_label_or_an_emoji_alone_passes(self):
        v = _view_with(
            ActionRow(
                Button(label="Go", custom_id="a"),
                Button(emoji="\N{BLACK STAR}", custom_id="b"),
            )
        )
        validate_button_faces(v)

    def test_premium_and_link_buttons_pass(self):
        v = _view_with(ActionRow(Button(sku_id=1234), Button(url="https://example.com")))
        validate_button_faces(v)


# // ========================================( custom_id Wiring )======================================== // #


class TestCheckPlacementUniqueIdsWiring:
    """_check_placement runs the uniqueness detector ungated, including V1."""

    async def test_v1_duplicate_blocked_by_check_placement(self):
        from cascadeui import StatefulView

        view = StatefulView(interaction=make_interaction())
        view.add_item(StatefulButton(label="a", custom_id="dup"))
        view.add_item(StatefulButton(label="b", custom_id="dup"))
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            view._check_placement()

    async def test_send_pipeline_raise_rolls_back_subscriber(self):
        # A dup-id raise at Stage 0b must undo the __init__ subscriber, so a
        # rejected send leaves no leaked subscription (the rollback contract).
        from cascadeui import StatefulView
        from cascadeui.state.singleton import get_store

        store = get_store()
        view = StatefulView(interaction=make_interaction())
        view.add_item(StatefulButton(label="a", custom_id="dup"))
        view.add_item(StatefulButton(label="b", custom_id="dup"))
        assert view.id in store.subscribers
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            await view.send()
        assert view.id not in store.subscribers

    async def test_v1_blank_button_blocked_by_check_placement(self):
        view = StatefulView(interaction=make_interaction())
        view.add_item(Button(custom_id="blank"))
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            view._check_placement()

    async def test_a_send_with_a_blank_button_posts_nothing(self):
        view = RenderableLayoutView(interaction=make_interaction())
        view.add_item(ActionRow(Button(custom_id="blank")))
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            await view.send()
        view.interaction.response.send_message.assert_not_called()

    async def test_v1_repeated_option_value_blocked_by_check_placement(self):
        view = StatefulView(interaction=make_interaction())
        sel = StatefulSelect(options=[SelectOption(label="A", value="a")], custom_id="s")
        sel.append_option(SelectOption(label="B", value="a"))
        view.add_item(sel)
        with pytest.raises(ValueError, match="Duplicate select option value"):
            view._check_placement()

    async def test_a_send_with_a_repeated_value_posts_nothing(self):
        interaction = make_interaction()
        view = RenderableLayoutView(interaction=interaction)
        options = [SelectOption(label="A", value="a"), SelectOption(label="B", value="a")]
        view.add_item(ActionRow(Select(custom_id="s", options=options)))
        with pytest.raises(ValueError, match="Duplicate select option value"):
            await view.send()
        interaction.response.send_message.assert_not_awaited()

    async def test_a_render_with_a_repeated_value_edits_nothing(self):
        """A reload rebuilt a screen with a repeated value, and Discord refused
        the edit after the click had already done its work. The refusal now
        comes before any request."""
        view = RenderableLayoutView(interaction=make_interaction())
        await view.send()
        edit = view._message.edit
        edit.reset_mock()
        options = [SelectOption(label="A", value="a"), SelectOption(label="B", value="a")]
        view.add_item(ActionRow(Select(custom_id="s", options=options)))
        with pytest.raises(ValueError, match="Duplicate select option value"):
            await view.refresh()
        edit.assert_not_awaited()

    def test_select_bounds_are_checked_with_placement_validation_off(self):
        class _Unchecked(RenderableLayoutView):
            validate_placement = False

        view = _Unchecked(interaction=make_interaction())
        options = [SelectOption(label="A", value="a"), SelectOption(label="B", value="b")]
        view.add_item(ActionRow(Select(custom_id="s", options=options, min_values=3, max_values=3)))
        with pytest.raises(ValueError, match="Invalid select bounds"):
            view._check_placement()

    async def test_a_v1_send_with_an_unsatisfiable_select_posts_nothing(self):
        # A raw Select: StatefulSelect refuses these bounds when it is built.
        interaction = make_interaction()
        view = StatefulView(interaction=interaction)
        options = [SelectOption(label="A", value="a"), SelectOption(label="B", value="b")]
        view.add_item(Select(options=options, custom_id="s", min_values=2, max_values=1))
        with pytest.raises(ValueError, match="Invalid select bounds"):
            await view.send()
        interaction.response.send_message.assert_not_awaited()

    async def test_an_empty_value_is_reported_as_empty_first(self):
        # The V2 walk's message names the real fault, so it runs first.
        view = RenderableLayoutView(interaction=make_interaction())
        options = [SelectOption(label="A", value=""), SelectOption(label="B", value="")]
        view.add_item(ActionRow(Select(custom_id="s", options=options)))
        with pytest.raises(ValueError, match="SelectOption value is empty"):
            view._check_placement()


class TestEmptyTextDisplay:
    """An empty TextDisplay fails the whole message, so it is caught pre-flight.

    Discord's text display requires non-empty ``content``. discord.py stores
    it unchecked, so a formatter hook returning ``""`` for one entry sends a
    tree that Discord rejects entirely, every component beside it included.
    """

    def test_empty_content_rejected(self):
        v = _view_with(Container(TextDisplay("")))
        with pytest.raises(ValueError, match="TextDisplay content is empty"):
            validate_placement(v)

    def test_whitespace_content_refused(self):
        """Discord refuses a text display of spaces alone as it does an empty one."""
        with pytest.raises(ValueError, match="empty or only whitespace"):
            validate_placement(_view_with(Container(TextDisplay("     "))))

    def test_a_zero_width_space_is_content(self):
        """U+200B is no whitespace to str.strip(), and a common spacer, so it passes."""
        validate_placement(_view_with(Container(TextDisplay("​"))))

    def test_error_names_the_path(self):
        v = _view_with(Container(TextDisplay("fine"), TextDisplay("")))
        with pytest.raises(ValueError, match="Path:"):
            validate_placement(v)


class TestEmptySelectOptionText:
    """SelectOption label and value are required and displayed.

    Same shape as the empty-TextDisplay case: an option built from a
    record whose name field happens to be blank fails the whole select.
    """

    def test_empty_label_rejected(self):
        v = _view_with(
            ActionRow(Select(custom_id="s", options=[SelectOption(label="", value="x")]))
        )
        with pytest.raises(ValueError, match="SelectOption label is empty"):
            validate_placement(v)

    def test_empty_value_rejected(self):
        v = _view_with(
            ActionRow(Select(custom_id="s", options=[SelectOption(label="L", value="")]))
        )
        with pytest.raises(ValueError, match="SelectOption value is empty"):
            validate_placement(v)

    def test_populated_option_passes(self):
        validate_placement(
            _view_with(
                ActionRow(Select(custom_id="s", options=[SelectOption(label="L", value="v")]))
            )
        )


class TestEmptyMediaUrl:
    """An empty media URL fails the whole message, so it is caught pre-flight.

    discord.py normalizes every media assignment to an ``UnfurledMediaItem``
    and stores its ``url`` unvalidated, so an empty reference constructs
    cleanly from a raw primitive or a post-construction mutation. The
    builders reject the same input at construction; the validator is what
    covers trees the builders never saw.
    """

    def test_empty_thumbnail_accessory_rejected(self):
        s = Section(TextDisplay("hi"), accessory=Thumbnail(""))
        v = _view_with(Container(s))
        with pytest.raises(ValueError, match="Thumbnail media URL is empty"):
            validate_placement(v)

    def test_whitespace_thumbnail_accessory_rejected(self):
        # Whitespace-only is rejected along with empty: a URL is
        # machine-consumed, unlike TextDisplay content, where whitespace
        # renders and is allowed.
        s = Section(TextDisplay("hi"), accessory=Thumbnail("   "))
        v = _view_with(s)
        with pytest.raises(ValueError, match="Thumbnail media URL is empty"):
            validate_placement(v)

    def test_thumbnail_error_names_accessory_path(self):
        s = Section(TextDisplay("hi"), accessory=Thumbnail(""))
        v = _view_with(s)
        with pytest.raises(ValueError, match=r"accessory\(Thumbnail\)"):
            validate_placement(v)

    def test_empty_gallery_item_rejected_naming_index(self):
        from discord.components import MediaGalleryItem

        g = MediaGallery(MediaGalleryItem("https://e.com/a.png"), MediaGalleryItem(""))
        v = _view_with(g)
        with pytest.raises(ValueError, match=r"MediaGalleryItem media URL is empty"):
            validate_placement(v)

    def test_empty_gallery_item_path_names_item_index(self):
        from discord.components import MediaGalleryItem

        g = MediaGallery(MediaGalleryItem("https://e.com/a.png"), MediaGalleryItem(""))
        v = _view_with(Container(g))
        with pytest.raises(ValueError, match=r"items\[1\]"):
            validate_placement(v)

    def test_empty_file_media_rejected_at_top_level(self):
        v = _view_with(File(media=""))
        with pytest.raises(ValueError, match="File media URL is empty"):
            validate_placement(v)

    def test_empty_file_media_rejected_in_container(self):
        v = _view_with(Container(TextDisplay("t"), File(media="")))
        with pytest.raises(ValueError, match="File media URL is empty"):
            validate_placement(v)

    def test_file_media_naming_a_web_address_rejected_at_top_level(self):
        """Discord's File component shows only a file uploaded with the message,
        and discord.py stored a web address unchecked until the send failed."""
        v = _view_with(File(media="https://example.com/report.pdf"))
        with pytest.raises(ValueError, match="File media URL is 'https://example.com/report.pdf'"):
            validate_placement(v)

    def test_file_media_naming_a_web_address_rejected_in_container(self):
        v = _view_with(Container(TextDisplay("t"), File(media="https://example.com/report.pdf")))
        with pytest.raises(ValueError, match=r"Container\[0\] -> File\[1\]"):
            validate_placement(v)

    def test_mutated_thumbnail_media_rejected(self):
        """A ``media = ""`` mutation lands past every builder guard.

        The setter re-normalizes the string to ``UnfurledMediaItem("")``,
        so a validly built section carries an empty reference by the time
        the ship-seam walk runs; the walk is the only check positioned to
        catch it.
        """
        section = image_section("text", url="https://example.com/img.png")
        section.accessory.media = ""
        v = _view_with(section)
        with pytest.raises(ValueError, match="Thumbnail media URL is empty"):
            validate_placement(v)

    def test_empty_text_child_reported_before_empty_accessory(self):
        # The accessory checks run after the children loop, so a Section
        # carrying both defects names the text first -- fixing violations
        # in reading order instead of ping-ponging.
        s = Section(TextDisplay(""), accessory=Thumbnail(""))
        v = _view_with(s)
        with pytest.raises(ValueError, match="TextDisplay content is empty"):
            validate_placement(v)

    def test_non_string_url_skipped(self):
        # The type is established before the value: a non-string url is not
        # this check's domain, and raising TypeError from a pre-flight check
        # would be worse than the 400 it prevents.
        s = Section(TextDisplay("hi"), accessory=Thumbnail(UnfurledMediaItem(None)))
        validate_placement(_view_with(s))

    def test_populated_media_passes(self):
        from discord.components import MediaGalleryItem

        s = Section(TextDisplay("hi"), accessory=Thumbnail("attachment://a.png"))
        g = MediaGallery(MediaGalleryItem("https://e.com/a.png"))
        validate_placement(_view_with(s, g, File(media="attachment://f.pdf")))


class TestValidationTableMroUnion:
    """Class-attribute tables resolve across the whole MRO.

    Each pattern mixin extends a table by naming ``_StatefulMixin``
    directly, and the mixin precedes the concrete V2 class in the MRO, so
    a plain attribute read returns the mixin's copy and silently drops
    whatever the concrete class added. ``validate_placement`` is declared
    on ``StatefulLayoutView``, which is exactly the position that loses.

    Asserting against ``StatefulLayoutView`` alone cannot see this: that
    class declares the entry itself, so it passes either way. These tests
    target the classes where the bug actually lived.
    """

    @pytest.mark.parametrize(
        "cls_name",
        [
            "LeaderboardLayoutView",
            "MenuLayoutView",
            "PaginatedLayoutView",
            "WizardLayoutView",
            "TabLayoutView",
        ],
    )
    def test_validate_placement_rejected_on_every_pattern_class(self, cls_name):
        import cascadeui

        cls = getattr(cascadeui, cls_name)
        with pytest.raises(TypeError, match="validate_placement must be a bool"):
            type("_Bad", (cls,), {"validate_placement": "yes"})

    def test_falsy_value_cannot_silently_disable_the_validator(self):
        """``validate_placement = 0`` is the shape that shipped: a bool-ish
        value that turns the pre-flight validator off with no error.
        """
        from cascadeui import LeaderboardLayoutView

        with pytest.raises(TypeError, match="validate_placement must be a bool"):
            type("_Off", (LeaderboardLayoutView,), {"validate_placement": 0})

    def test_effective_table_unions_tuple_declarations(self):
        from cascadeui import PaginatedLayoutView

        table = PaginatedLayoutView._effective_table("_BOOL_ATTRS")
        # Contributed by StatefulLayoutView, which the mixin's splat omits.
        assert "validate_placement" in table
        # Contributed by _StatefulMixin, reached through the mixin's splat.
        assert "owner_only" in table

    def test_effective_table_merges_dict_declarations(self):
        """``_ENUM_ATTRS`` maps name -> allowed values, so the merge has to
        carry the values through, not just the keys; otherwise membership
        succeeds and the lookup raises KeyError.
        """
        from cascadeui import LeaderboardLayoutView

        table = LeaderboardLayoutView._effective_table("_ENUM_ATTRS")
        assert table["instance_policy"] == {"reject", "replace"}
        assert "entry_layout" in table

    def test_non_splatting_mixin_still_gets_the_directed_error(self):
        """A mixin that declares its own table without splatting the base is
        the shape that turned a typo into a KeyError.
        """
        from cascadeui import StatefulLayoutView

        class _Mixin:
            _ENUM_ATTRS = {"conc_policy": {"a", "b"}}

        class _View(_Mixin, StatefulLayoutView):
            pass

        with pytest.raises(ValueError, match="instance_policy must be one of"):
            type("_Bad", (_View,), {"instance_policy": "rejct"})


# // ========================================( Class )======================================== // #


class TestPublicValidate:
    """``view.validate()`` is the public entry to the pre-flight checks.

    A consumer testing a view offline needs to build the tree, count it, and
    validate it without a Discord connection. Composing and counting were
    already public (``on_load`` / ``build_ui`` and ``walk_children``);
    validation was not, so a test had to reach ``_check_placement``.
    """

    @staticmethod
    def _cascade_view(*items):
        """A CascadeUI view: ``validate()`` lives on the mixin, not LayoutView."""
        v = StatefulLayoutView(user_id=1, guild_id=2)
        for item in items:
            v.add_item(item)
        return v

    async def test_validate_passes_a_composed_view(self):
        view = self._cascade_view(Container(TextDisplay("Ready")))
        view.validate()

    async def test_validate_rejects_an_empty_text_display(self):
        # Discriminating rather than inert: the same tree with one blank node.
        view = self._cascade_view(Container(TextDisplay("")))
        with pytest.raises(ValueError, match="content is empty"):
            view.validate()

    async def test_validate_covers_v1_uniqueness(self):
        # V1 views never run the structural walk, so this proves validate()
        # is not merely a validate_placement alias.
        async def _cb(interaction):
            pass

        view = StatefulView(user_id=1, guild_id=2)
        view.add_item(StatefulButton(label="A", custom_id="dup", callback=_cb))
        view.add_item(StatefulButton(label="B", custom_id="dup", callback=_cb))
        with pytest.raises(ValueError, match="Duplicate component custom_id"):
            view.validate()

    async def test_validate_delegates_to_check_placement(self):
        # The public entry must stay a thin wrapper; a divergent second
        # implementation is how the two would drift apart.
        calls = []
        view = self._cascade_view(Container(TextDisplay("Ready")))
        view._check_placement = lambda: calls.append(1)
        view.validate()
        assert calls == [1]


# // ========================================( Text caps on every tree )======================================== // #


class TestTextCapsOnEveryTree:
    """Button and select text over Discord's caps is refused on a V1 view too.

    Only the V2 placement walk checked these caps, so a V1 view, or a V2 view
    with ``validate_placement = False``, sent the text and Discord refused it
    with an HTTP 400 that named no component.
    """

    @staticmethod
    def _v1(*items):
        from cascadeui import StatefulView

        view = StatefulView(interaction=make_interaction())
        for item in items:
            view.add_item(item)
        return view

    async def test_a_v1_button_label_over_80_is_refused_at_send(self):
        import discord

        view = self._v1(discord.ui.Button(label="x" * 81, custom_id="long"))
        with pytest.raises(ValueError, match="Invalid component: Button label is 81 characters"):
            await view.send()

    async def test_a_v1_button_label_of_80_is_sent(self):
        import discord

        view = self._v1(discord.ui.Button(label="x" * 80, custom_id="long"))
        assert await view.send() is not None

    async def test_a_v1_select_placeholder_over_150_is_refused(self):
        import discord

        select = discord.ui.Select(
            placeholder="p" * 151, options=[SelectOption(label="a")], custom_id="s"
        )
        view = self._v1(select)
        with pytest.raises(ValueError, match="Select placeholder is 151 characters"):
            await view.send()

    async def test_a_v1_option_label_over_100_is_refused(self):
        import discord

        select = discord.ui.Select(options=[SelectOption(label="a" * 101)], custom_id="s")
        view = self._v1(select)
        with pytest.raises(ValueError, match="SelectOption label is 101 characters"):
            await view.send()

    async def test_a_v2_view_without_the_placement_walk_is_still_checked(self):
        class Unchecked(RenderableLayoutView):
            validate_placement = False

        view = Unchecked(interaction=make_interaction())
        view.add_item(ActionRow(Button(label="x" * 81, custom_id="long")))
        with pytest.raises(ValueError, match="Invalid component: Button label is 81 characters"):
            await view.send()

    async def test_a_v2_view_keeps_its_placement_message(self):
        view = RenderableLayoutView(interaction=make_interaction())
        view.add_item(ActionRow(Button(label="x" * 81, custom_id="long")))
        with pytest.raises(ValueError, match="Invalid V2 placement: Button label is 81"):
            await view.send()


_GEAR = "\N{GEAR}"
_FULL_ID = "<:fire:1234567890123456789>"


def _v1_with(*items):
    """Build a bare V1 View holding the given items."""
    v = View()
    for item in items:
        v.add_item(item)
    return v


class TestAnEmojiDiscordRefuses:
    """Discord answers 400 "emoji.name: Invalid emoji" for an empty emoji, a plain word, and a
    custom emoji whose id discord.py cannot read (under 13 digits, sent whole as a name). Each is
    refused where it was written; a real emoji, a well-formed custom id, and a symbol pass."""

    @pytest.mark.parametrize("emoji", ["fire", ":fire:", "<:fire:12345>", "", "   "])
    def test_a_library_button_refuses_it_when_built(self, emoji):
        with pytest.raises(ValueError, match="Discord refuses the component"):
            StatefulButton(label="Go", emoji=emoji, callback=_noop)

    @pytest.mark.parametrize("emoji", [_GEAR, _GEAR + "️", _FULL_ID, "↻", "1"])
    def test_a_library_button_takes_what_discord_may_accept(self, emoji):
        StatefulButton(label="Go", emoji=emoji, callback=_noop)

    def test_a_short_custom_id_is_named_as_written_wrong(self):
        """discord.py sends the whole string as a name; the message says why, not "a word"."""
        with pytest.raises(ValueError, match="custom emoji written wrong"):
            StatefulButton(label="Go", emoji="<:fire:12345>", callback=_noop)

    def test_the_message_shows_what_was_written(self):
        """discord.py prints an empty PartialEmoji as "_"; the message shows the empty text."""
        with pytest.raises(ValueError, match="emoji '' is empty"):
            StatefulButton(label="Go", emoji="", callback=_noop)

    def test_a_select_option_refuses_it_when_built(self):
        with pytest.raises(ValueError, match="option 'Red': emoji 'fire' is a word"):
            StatefulSelect(options=[SelectOption(label="Red", value="r", emoji="fire")])

    def test_button_row_names_the_entry(self):
        with pytest.raises(ValueError, match="button_row: the button at position 0: emoji 'fire'"):
            button_row([("Go", _noop)], emoji="fire")

    def test_link_button_refuses_it(self):
        from cascadeui import LinkButton

        with pytest.raises(ValueError, match="LinkButton 'Docs': emoji 'fire'"):
            LinkButton("Docs", "https://x.y", emoji="fire")

    def test_link_section_refuses_it(self):
        with pytest.raises(ValueError, match="link_section 'Docs': emoji 'fire'"):
            link_section("Read the docs", label="Docs", url="https://x.y", emoji="fire")

    def test_the_walk_refuses_it_on_a_raw_button(self):
        """A raw discord.py button is built nowhere the library sees, so the send walk refuses it."""
        view = _view_with(ActionRow(Button(label="Gear", emoji="", custom_id="g")))
        with pytest.raises(ValueError, match="the button 'g' of LayoutView: emoji '' is empty"):
            validate_button_faces(view)

    def test_the_walk_refuses_it_on_a_link_button(self):
        view = _v1_with(Button(label="Docs", emoji="fire", url="https://x.y"))
        with pytest.raises(ValueError, match="the button 'Docs' of View: emoji 'fire'"):
            validate_button_faces(view)

    def test_a_button_with_neither_face_keeps_its_message(self):
        """The faceless refusal runs first, so an empty emoji alone is named as no face."""
        view = _view_with(ActionRow(Button(emoji="", custom_id="g")))
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            validate_button_faces(view)

    def test_the_walk_refuses_it_on_a_raw_option(self):
        select = Select(custom_id="s", options=[SelectOption(label="Red", value="r", emoji="fire")])
        with pytest.raises(ValueError, match="emoji 'fire' is a word"):
            validate_text_caps(_v1_with(select))

    def test_the_walk_takes_a_raw_button_discord_may_accept(self):
        view = _view_with(ActionRow(Button(label="Go", emoji=_FULL_ID, custom_id="g")))
        validate_button_faces(view)

    def test_a_class_emoji_attribute_is_refused_at_definition(self):
        from cascadeui import PaginatedLayoutView

        with pytest.raises(ValueError, match="Bad.next_button_emoji: emoji 'fire'"):

            class Bad(PaginatedLayoutView):
                next_button_emoji = "fire"

    def test_collapsible_refuses_it_when_built(self):
        from cascadeui import Collapsible

        with pytest.raises(ValueError, match="expanded_emoji: emoji 'fire'"):
            Collapsible(label="More", reveal=lambda: "text", expanded_emoji="fire")

    def test_with_loading_state_refuses_it_when_wrapped(self):
        from cascadeui import with_loading_state

        button = StatefulButton(label="Save", callback=_noop)
        with pytest.raises(ValueError, match="loading_emoji: emoji 'fire'"):
            with_loading_state(button, loading_emoji="fire")


class TestTextOfSpacesAloneIsEmpty:
    """Discord refused a text display of spaces alone, a button label of spaces alone, and an
    option label of spaces alone, as it refuses empty text. A zero-width space is content."""

    @pytest.mark.parametrize("text", ["\t", "\n", " \r\n "], ids=["tab", "newline", "mixed"])
    def test_tabs_and_line_breaks_count_as_empty_too(self, text):
        """Every trim removes ASCII whitespace, so the one Discord refused spaces with does."""
        with pytest.raises(ValueError, match="empty or only whitespace"):
            card(text)
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            button_row({text: _noop})
        with pytest.raises(ValueError, match="emoji .* is empty"):
            StatefulButton(label="Go", emoji=text, callback=_noop)

    @pytest.mark.parametrize(
        "text", [" ", " ", "　", "​"], ids=["nbsp", "em", "ideographic", "zwsp"]
    )
    def test_wider_spaces_are_left_to_discord(self, text):
        """Trims disagree on the no-break, em, and ideographic spaces, so the library sends them
        and Discord decides, as plain discord.py does."""
        card(text)
        button_row({text: _noop})
        select = Select(custom_id="s", options=[SelectOption(label=text, value="v")])
        validate_placement(_view_with(ActionRow(select)))
        StatefulButton(label="Go", emoji=text, callback=_noop)

    def test_card_refuses_a_line_of_spaces(self):
        with pytest.raises(ValueError, match="empty or only whitespace"):
            card("   ")

    def test_a_raw_button_label_of_spaces_has_no_face(self):
        for view in (
            _view_with(ActionRow(Button(label="   ", custom_id="b"))),
            _v1_with(Button(label="   ", custom_id="b")),
        ):
            with pytest.raises(ValueError, match="neither a label nor an emoji"):
                validate_button_faces(view)

    def test_a_label_of_spaces_beside_an_emoji_passes(self):
        """The emoji is the button's face, so a blank label beside it is left to Discord."""
        validate_button_faces(_v1_with(Button(label="   ", emoji=_GEAR, custom_id="b")))

    def test_button_row_refuses_a_label_of_spaces(self):
        with pytest.raises(ValueError, match="neither a label nor an emoji"):
            button_row({"   ": _noop})

    @pytest.mark.parametrize("v2", [True, False])
    def test_an_option_label_of_spaces_is_refused(self, v2):
        select = Select(custom_id="s", options=[SelectOption(label="   ", value="v")])
        view = _view_with(ActionRow(select)) if v2 else _v1_with(select)
        check = validate_placement if v2 else validate_text_caps
        with pytest.raises(ValueError, match="label is empty or only whitespace"):
            check(view)


class TestAStringSelectsMarkedDefaults:
    """A string select marks its defaults on its options. Discord refused two marked defaults
    on a select of max_values 1, and took a select of min_values 3 with one."""

    @staticmethod
    def _select(marked, **bounds):
        options = [SelectOption(label=c, value=c, default=c in marked) for c in "ABCDE"]
        return Select(custom_id="s", options=options, **bounds)

    def test_more_defaults_than_max_values_is_refused(self):
        with pytest.raises(ValueError, match="2 options marked default and max_values=1"):
            validate_select_bounds(_v1_with(self._select("AB")))

    def test_defaults_up_to_max_values_pass(self):
        validate_select_bounds(_v1_with(self._select("AB", max_values=2)))

    def test_fewer_defaults_than_min_values_pass(self):
        validate_select_bounds(_v1_with(self._select("A", min_values=3, max_values=3)))


class TestValidateView:
    """``validate_view()`` runs the send checks on a view that gets none of its own."""

    @staticmethod
    def _plain(*items):
        view = LayoutView()
        for item in items:
            view.add_item(item)
        return view

    def test_a_plain_view_that_fits_passes(self):
        validate_view(self._plain(TextDisplay("a" * 2000), Container(TextDisplay("b" * 2000))))
        validate_view(_v1_with(Button(label="Go", custom_id="b")))

    @pytest.mark.parametrize(
        "items, message",
        [
            ((), "has no top-level components"),
            ((TextDisplay("a" * 2001), TextDisplay("b" * 2000)), "holds 4001 characters across 2"),
            ((TextDisplay("a" * 4001),), "TextDisplay content is 4001 characters"),
            ((Container(Container(TextDisplay("a"))),), "Containers cannot nest"),
        ],
        ids=["empty", "text total", "one text", "placement"],
    )
    def test_a_plain_layout_view_is_checked_as_a_library_one(self, items, message):
        with pytest.raises(ValueError, match=message):
            validate_view(self._plain(*items))

    def test_a_plain_v1_view_is_checked(self):
        with pytest.raises(ValueError, match="Button label is 81 characters"):
            validate_view(_v1_with(Button(label="a" * 81, custom_id="b")))

    def test_a_dialog_is_checked_as_its_opening_checks_it(self):
        dialog = Modal(title="Rules")
        dialog.add_item(TextDisplay("a" * 2200))
        dialog.add_item(TextDisplay("b" * 2200))
        with pytest.raises(ValueError, match="Modal 'Rules' holds 4400 .* 400 over .* one modal"):
            validate_view(dialog)
        dialog.children[1].content = "b" * 1800
        validate_view(dialog)

    def test_a_library_view_keeps_its_own_rules(self):
        """Its ``validate_placement = False`` holds, and a persistent panel's id rule runs."""

        class Off(StatefulLayoutView):
            validate_placement = False

        view = Off()
        view.add_item(Container(Container(TextDisplay("a"))))
        validate_view(view)

        class Panel(PersistentLayoutView):
            pass

        panel = Panel(persistence_key="validate-view")
        panel.add_item(ActionRow(StatefulButton(label="Go", callback=_noop)))
        with pytest.raises(ValueError, match="custom_id"):
            validate_view(panel)

    @pytest.mark.parametrize(
        "given, named", [(TextDisplay("a"), "TextDisplay"), (LayoutView, "the class LayoutView")]
    )
    def test_anything_but_a_built_view_is_refused(self, given, named):
        with pytest.raises(TypeError, match=f"expects a view or a modal, got {named}"):
            validate_view(given)

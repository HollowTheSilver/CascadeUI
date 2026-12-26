"""The record of what a view's message is known to show."""

import pytest

from cascadeui.views._screen import _Screen, _ScreenStatus


class TestTheScreenRecord:
    """A refresh compares against the record only while the message is known to
    show a tree, and the record keeps what a view has ever put on screen apart from
    what it shows now."""

    def test_a_new_record_shows_nothing(self):
        screen = _Screen()
        assert (screen.status, screen.confirmed, screen.rendered) == (
            _ScreenStatus.NONE,
            None,
            False,
        )
        assert not screen.shows(None)

    @pytest.mark.parametrize(
        "outcome",
        [_ScreenStatus.UNCONFIRMED, _ScreenStatus.MISSED, _ScreenStatus.NONE],
        ids=lambda status: status.value,
    )
    def test_only_a_landed_edit_shows_its_tree(self, outcome):
        screen = _Screen()
        screen.note(outcome, 3, digest=42)
        assert screen.digest is None
        assert not screen.shows(42)
        assert screen.confirmed is None

    def test_a_landed_edit_shows_its_tree_and_marks_the_view_rendered(self):
        screen = _Screen()
        screen.note(_ScreenStatus.LANDED, 3, digest=42, generation=5)
        assert screen.shows(42) and not screen.shows(43)
        assert (screen.confirmed, screen.number, screen.generation) == (42, 3, 5)
        assert screen.rendered

    def test_a_landed_tree_whose_digest_could_not_be_read_shows_nothing(self):
        screen = _Screen()
        screen.note(_ScreenStatus.LANDED, 3, digest=None)
        assert not screen.shows(None)
        assert screen.rendered

    def test_stale_forgets_the_tree_but_not_that_the_view_rendered(self):
        screen = _Screen()
        screen.note(_ScreenStatus.LANDED, 3, digest=42)
        screen.stale("a click came from an older screen")
        assert (screen.status, screen.confirmed) == (_ScreenStatus.STALE, None)
        assert not screen.shows(42)
        assert screen.rendered
        assert screen.reason == "a click came from an older screen"

    def test_an_edit_on_its_way_when_other_code_edited_the_message_shows_nothing(self):
        """Either may be what the message shows, so the next render ships."""
        screen = _Screen()
        screen.note(_ScreenStatus.LANDED, 1, digest=7, generation=1)
        screen.cover("another edit", 2)

        assert not screen.note(_ScreenStatus.LANDED, 2, digest=9, generation=2)
        assert screen.status is _ScreenStatus.STALE and not screen.shows(9)
        screen.note(_ScreenStatus.LANDED, 3, digest=9, generation=3)
        assert screen.shows(9)

    def test_confirm_shows_a_tree_without_marking_the_view_rendered(self):
        screen = _Screen()
        screen.confirm(42)
        assert screen.shows(42)
        assert not screen.rendered

    def test_a_restored_tree_counts_until_the_view_renders(self):
        screen = _Screen()
        screen.restore(7)
        assert screen.restored_unrendered
        screen.note(_ScreenStatus.LANDED, 1, digest=8)
        assert not screen.restored_unrendered
        assert screen.restored == 7

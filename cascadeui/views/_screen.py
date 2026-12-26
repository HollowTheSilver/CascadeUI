# // ========================================( Modules )======================================== // #


from enum import Enum
from typing import Any, Optional

# // ========================================( Classes )======================================== // #


class _ScreenStatus(Enum):
    """What a view knows about its message after its last edit."""

    # No tree of this view has gone to the message.
    NONE = "none"
    # The last edit of the view's tree returned.
    LANDED = "landed"
    # Sent with the outcome unknown: a stall, or an edit cut off on the wire.
    UNCONFIRMED = "unconfirmed"
    # The connection failed before Discord answered.
    MISSED = "missed"
    # Known or presumed not to show the tree last confirmed: a click came from an
    # older screen, a navigation was rolled back, or a redraw is owed whole.
    STALE = "stale"


class _Screen:
    """One record per view of what its message is known to show.

    ``digest`` is the tree digest taken in the step that serialized the last
    landed edit, and is ``None`` for every status but ``LANDED`` (and for a
    landed tree whose digest could not be read), so a refresh compares against
    it only while the message is known to show it. ``rendered`` says a tree of
    the view has landed at least once and is never reset. ``restored`` is the
    digest of the tree a persistence restore built, read until the view
    renders. ``content_key`` is a pattern's name for the content (text,
    embeds) the message shows, kept only while no edit since could have
    replaced it. Every change goes through the methods here.
    """

    __slots__ = (
        "status",
        "digest",
        "number",
        "generation",
        "rendered",
        "restored",
        "content_key",
        "covered",
        "reason",
    )

    def __init__(self) -> None:
        self.status = _ScreenStatus.NONE
        self.digest: Optional[int] = None
        # The render number of the edit the status describes.
        self.number = 0
        # How many trees the view had serialized when that edit went out.
        self.generation = 0
        self.rendered = False
        self.restored: Optional[int] = None
        # A pattern's name for the content the message shows, from label().
        self.content_key: Any = None
        # The trees serialized when other code last edited the message, which may
        # have covered any of them still on its way then.
        self.covered = -1
        # Why the record went STALE, for a reader in a debugger.
        self.reason: Optional[str] = None

    def __repr__(self) -> str:
        return f"<_Screen {self.status.value} digest={self.digest} number={self.number}>"

    def note(
        self,
        outcome: _ScreenStatus,
        number: int,
        *,
        digest: Optional[int] = None,
        generation: Optional[int] = None,
        keeps_content: bool = False,
    ) -> bool:
        """Record how an edit of the view's tree ended.

        Its content may have replaced what ``content_key`` names, so the key
        is forgotten unless ``keeps_content`` says the edit carried none.
        ``generation`` counts the trees the view had serialized when the edit
        went out. Two edits in flight can reach Discord in either order, so
        one older than the edit the record describes, answered after it, may
        be what the message shows: the record goes stale. So does one whose
        connection failed, since Discord may have applied it first. A
        ``generation`` of ``None`` is from a writer that cannot tell.
        Returns True when the answer came out of order and the message may
        show the older tree.
        """
        if generation is not None and generation < self.generation:
            self.stale("an edit sent earlier was answered later")
            return True
        if generation is not None and generation <= self.covered:
            self.rendered = self.rendered or outcome is _ScreenStatus.LANDED
            return False
        self.status = outcome
        self.digest = digest if outcome is _ScreenStatus.LANDED else None
        self.number = number
        if generation is not None:
            self.generation = generation
        self.reason = None
        if outcome is _ScreenStatus.LANDED:
            self.rendered = True
        if not keeps_content:
            self.content_key = None
        return False

    def stale(self, reason: str) -> None:
        """The message may not show the tree last confirmed, so the next render ships."""
        self.status = _ScreenStatus.STALE
        self.digest = None
        self.content_key = None
        self.reason = reason

    def cover(self, reason: str, generation: int) -> None:
        """Other code edited the message, over any of the view's ``generation`` trees on its way."""
        self.stale(reason)
        self.covered = generation

    def label(self, key: Any) -> None:
        """Name the content an edit that just landed put on the message."""
        self.content_key = key

    def confirm(self, digest: Optional[int]) -> None:
        """The message shows ``digest``, set by code that knows it without an edit result."""
        self.status = _ScreenStatus.LANDED
        self.digest = digest
        self.reason = None

    def restore(self, digest: Optional[int]) -> None:
        """Record the digest of the tree a persistence restore built."""
        self.restored = digest

    def shows(self, digest: Optional[int]) -> bool:
        """Whether the message is known to show the tree with ``digest``.

        Every method that changes the record keeps ``digest`` ``None`` unless the
        status is ``LANDED``, so a digest present here is a confirmed one.
        """
        return self.digest is not None and self.digest == digest

    @property
    def confirmed(self) -> Optional[int]:
        """The digest of the tree the message is known to show, or ``None``."""
        return self.digest

    @property
    def restored_unrendered(self) -> bool:
        """A restore built the view's tree and none of its own trees has landed since."""
        return not self.rendered and self.restored is not None

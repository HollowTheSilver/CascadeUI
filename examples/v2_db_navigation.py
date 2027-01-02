"""
V2 Tasks -- Screens That Load From a Database
=============================================

A shared task list: a paged list with a filter, a screen for one task, and a
modal that adds one for somebody. The rows live in the database, and a view
holds them only until its next load.

Three things to notice:
    - Each screen reads its rows in ``on_load()`` and draws them in
      ``build_ui()``. The library runs both before the first send and on every
      push and pop, so deleting a task and going back shows a list without it.
    - A load can fail. Choosing a filter goes through
      ``restore_on_dropped_render()``, so when the database does not answer, the
      list on screen, the choice, and the rows behind it still agree.
    - Everyone shares the list. A button says what it will do ("Mark Done")
      and does that, whatever someone else changed since it was drawn.

Commands:
    /tasks   Open the task list

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import asyncio
import functools

import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow

from cascadeui import (
    Modal,
    PaginatedRegion,
    SelectInput,
    StatefulButton,
    StatefulLayoutView,
    TextInput,
    action_section,
    card,
    choice_row,
    divider,
    key_value,
)

# Named escapes live out here rather than inline: a backslash inside the
# expression part of an f-string is a SyntaxError before Python 3.12, and this
# module has to import on every version the library supports.
_DONE_BOX = "\N{WHITE HEAVY CHECK MARK}"
_TODO_BOX = "\N{WHITE LARGE SQUARE}"

# // ========================================( Repository )======================================== // #


class _TaskRepo:
    """In-memory stand-in for a database.

    Every method is ``async`` with a no-op ``await`` where a real one would
    query. A real bot builds one from its connection pool when it starts and
    hands it to the views as ``db=``.
    """

    def __init__(self) -> None:
        self._tasks = {
            1: {"title": "Write the migration", "by": "Mira", "owner": "Kael", "done": True},
            2: {"title": "Review the open PR", "by": "Kael", "owner": "Mira", "done": False},
            3: {"title": "Ship the release", "by": "Mira", "owner": None, "done": False},
            4: {"title": "Draft the changelog", "by": "Tomas", "owner": "Tomas", "done": True},
            5: {"title": "Update the docs site", "by": "Kael", "owner": None, "done": False},
            6: {"title": "Triage the bug queue", "by": "Tomas", "owner": "Mira", "done": False},
            7: {"title": "Plan the next sprint", "by": "Mira", "owner": None, "done": False},
        }
        self._next_id = 8

    async def list_tasks(self, show="all"):
        await asyncio.sleep(0)  # where a real SELECT ... WHERE done = $1 awaits
        return [
            (task_id, dict(task))
            for task_id, task in sorted(self._tasks.items())
            if show == "all" or task["done"] == (show == "done")
        ]

    async def get_task(self, task_id):
        await asyncio.sleep(0)
        task = self._tasks.get(task_id)
        return dict(task) if task else None

    async def count_to_do(self):
        await asyncio.sleep(0)
        return sum(not task["done"] for task in self._tasks.values())

    async def add_task(self, title, by, owner=None):
        await asyncio.sleep(0)
        self._tasks[self._next_id] = {"title": title, "by": by, "owner": owner, "done": False}
        self._next_id += 1

    async def set_done(self, task_id, done):
        # Sets the value it is given. A "flip it" would undo the first of two
        # people who both click Mark Done.
        await asyncio.sleep(0)
        if task_id in self._tasks:
            self._tasks[task_id]["done"] = done

    async def delete_task(self, task_id):
        # Returns the row it removed, as DELETE ... RETURNING does, or None.
        await asyncio.sleep(0)
        return self._tasks.pop(task_id, None)


# // ========================================( Task List )======================================== // #


class TaskListView(StatefulLayoutView):
    """The list: a filter, four tasks a page, and New."""

    owner_only = True
    instance_limit = 1
    instance_scope = "user"
    instance_policy = "replace"
    replace_policy = "delete"
    exit_policy = "delete"
    timeout = 300.0
    # Anyone can add a task, so its title is anyone's text: a title of
    # @everyone notifies nobody.
    allowed_mentions = discord.AllowedMentions.none()

    def __init__(self, *args, db, **kwargs):
        # An ordinary keyword, so pop() rebuilds the view with it. The rows are
        # not passed around: on_load() reads them.
        self.db = db
        self.show = "all"
        self.rows = []
        self.to_do = 0
        # The title of a task just deleted on the detail screen, shown once.
        self.deleted_title = None
        self.pager = PaginatedRegion(per_page=4)
        super().__init__(*args, **kwargs)

    async def on_return(self, result) -> None:
        # The detail screen's delete hands the title back with pop(result=...).
        # Back passes no result, so this does not run for it.
        self.deleted_title = result

    async def on_load(self) -> None:
        rows, to_do = await self.db.list_tasks(self.show), await self.db.count_to_do()
        # Both together, once both reads have worked.
        self.rows, self.to_do = rows, to_do

    def build_ui(self) -> None:
        self.clear_items()
        self.pager.items = self.rows
        # Read once, so the next redraw draws the list alone.
        deleted, self.deleted_title = self.deleted_title, None

        # Typed text is escaped wherever it shows, so a * in a title is a *.
        shown = discord.utils.escape_markdown
        notice = [f'-# Deleted "{shown(deleted)}".'] if deleted else []
        rows = [
            action_section(
                f"{_DONE_BOX if task['done'] else _TODO_BOX} **{shown(task['title'])}**\n"
                f"-# For {shown(task['owner'] or 'anyone')}, added by {shown(task['by'])}",
                label="Open",
                style=discord.ButtonStyle.primary,
                # The id goes with the button, so it opens this task on any page.
                callback=functools.partial(self.open_task, task_id),
            )
            for task_id, task in self.pager.page_items
        ]
        empty = "Nothing here." if self.show != "all" else "No tasks yet."
        self.add_item(
            card(
                "## \N{CLIPBOARD} Tasks",
                "What the team is working on.",
                divider(),
                action_section(
                    f"**{self.to_do}** to do",
                    label="New",
                    emoji="\N{HEAVY PLUS SIGN}",
                    style=discord.ButtonStyle.success,
                    callback=self.new_task,
                    # New and the filter do the same on every page, so each has
                    # an id of its own and still answers as the page turns.
                    custom_id="new_task",
                ),
            )
        )
        self.add_item(
            card(
                choice_row(
                    {"All": "all", "To Do": "todo", "Done": "done"},
                    on_select=self.choose,
                    selected=self.show,
                    custom_id="filter",
                ),
                *notice,
                *(rows or [f"-# {empty}"]),
                *self.pager.controls(self),
            )
        )
        self.add_exit_button()

    # pop() builds a new list, so the filter and the page are carried back to it.
    def get_nav_state(self) -> dict:
        return {"show": self.show, "page": self.pager.page}

    def restore_nav_state(self, state: dict) -> None:
        self.show = state.get("show", "all")
        self.pager.set_page(state.get("page", 0))

    async def show_tasks(self, show, page=0) -> None:
        # The load can fail, and so can the edit after it. Either way the old
        # list is still on screen, so the choice and its rows go back to it.
        with self.restore_on_dropped_render("show", "rows", "to_do", rebuild=self.build_ui):
            self.show = show
            await self.load()
            await self.pager.show_page(page)

    async def choose(self, interaction, show):
        await self.show_tasks(show)

    async def open_task(self, task_id, interaction):
        # Only the id travels. The next screen reads the task itself, so it
        # shows what the task is now.
        await self.push(TaskDetailView, interaction, db=self.db, task_id=task_id)

    async def new_task(self, interaction):
        async def add(modal_interaction, values):
            # The member picked, or None for a dropdown left empty.
            owner = values["owner"]
            await self.db.add_task(
                values["title"],
                by=modal_interaction.user.display_name,
                owner=owner.display_name if owner else None,
            )
            # On the last page of All, where the new task is.
            await self.show_tasks("all", page=-1)

        # Each answer reaches add() under its key. A text box is required
        # unless told otherwise, so add() always gets a title.
        inputs = [
            TextInput("Task title", placeholder="What needs doing?", max_length=80, key="title"),
            SelectInput(
                "Who is it for?",
                select=discord.ui.UserSelect(placeholder="Anyone"),
                required=False,
                key="owner",
            ),
        ]
        await self.open_modal(interaction, Modal("New Task", inputs, callback=add))


# // ========================================( Task Detail )======================================== // #


class TaskDetailView(StatefulLayoutView):
    """One task, read by its id."""

    owner_only = True
    exit_policy = "delete"
    timeout = 300.0
    allowed_mentions = discord.AllowedMentions.none()
    # No instance_* settings: a pushed screen counts as the list that opened it.

    def __init__(self, *args, db, task_id, **kwargs):
        self.db = db
        self.task_id = task_id
        self.task = None
        super().__init__(*args, **kwargs)

    async def on_load(self) -> None:
        self.task = await self.db.get_task(self.task_id)

    def build_ui(self) -> None:
        self.clear_items()
        if self.task is None:
            self.add_item(card("## Task Removed", "*This task no longer exists.*"))
            self.add_item(self.make_nav_row())
            return

        done, shown = self.task["done"], discord.utils.escape_markdown
        self.add_item(
            card(
                f"## {_DONE_BOX if done else _TODO_BOX} {shown(self.task['title'])}",
                divider(),
                key_value(
                    {
                        "Status": "Done" if done else "To do",
                        "For": shown(self.task["owner"] or "Anyone"),
                        "Added by": shown(self.task["by"]),
                    }
                ),
                action_section(
                    "Not finished after all?" if done else "All finished?",
                    label="Mark To Do" if done else "Mark Done",
                    style=discord.ButtonStyle.secondary if done else discord.ButtonStyle.success,
                    # The answer goes with the button, as its label says it.
                    callback=functools.partial(self.set_done, not done),
                ),
            )
        )
        self.add_item(
            card(
                "### \N{WASTEBASKET}\N{VARIATION SELECTOR-16} Delete Task",
                action_section(
                    "Removes it for everyone.",
                    label="Delete",
                    style=discord.ButtonStyle.danger,
                    callback=self.delete,
                ),
            )
        )
        # Back and Exit. Going back runs the list's on_load(), so it needs no
        # telling what changed here.
        self.add_item(self.make_nav_row())

    async def set_done(self, done, interaction):
        await self.db.set_done(self.task_id, done)
        await self.reload()

    async def delete(self, interaction):
        # None when somebody else deleted it first.
        task = await self.db.delete_task(self.task_id)
        await self.pop(interaction, result=task["title"] if task else None)


# // ========================================( Cog )======================================== // #


class DatabaseNavigationExample(commands.Cog, name="db_navigation_example"):
    """A shared task list whose screens read a database."""

    def __init__(self, bot) -> None:
        self.bot = bot
        # One for the whole bot, shared by every view.
        self.db = _TaskRepo()

    @commands.hybrid_command(name="tasks", description="Open the task list.")
    async def tasks(self, context: Context) -> None:
        await TaskListView(context=context, db=self.db).send()


async def setup(bot) -> None:
    await bot.add_cog(DatabaseNavigationExample(bot=bot))

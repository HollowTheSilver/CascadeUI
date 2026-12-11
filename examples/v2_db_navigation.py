"""
V2 Database-Backed Navigation -- on_load + reload-on-render
===========================================================

A repo-backed task list: a root list view, a pushed detail view, and a
"new task" modal, all reading their rows from a repository instead of
carrying them in constructor kwargs. The source of truth is the repo;
the views never cache rows.

The pattern:
    - The repo is a stable, process-lifetime handle passed as a ``db=``
      constructor kwarg, so ``pop()`` can rebuild a view with it. No *rows*
      ride in kwargs, only the handle.
    - Each view loads its rows in ``async def on_load(self)`` and builds
      its tree there. CascadeUI calls ``on_load`` automatically before the
      first send and on every push/pop edit, so a view always renders
      against current data.
    - After a mutation, ``reload()`` (``on_load`` + ``refresh``) re-fetches
      and re-renders in one call.

Reload-on-render payoff:
    The detail view deletes a task and ``pop()``s. The root view's
    ``on_load`` runs on the way back, re-reads the repo, and shows the
    list without the deleted task, with no manual refresh of the root and
    no ``rebuild=`` on the navigation call. Compare ``navigation.py``
    (V1), where each destination names a ``nav_rebuild`` so the push has
    something to rebuild it with: a V1 view carries an embed the edit has
    to be handed. A V2 view is its own content, and ``on_load`` runs on
    the way back, so neither the call nor the class names a rebuild.

Handing a result back:
    The delete's ``pop(result=...)`` passes the task's title to the root's
    ``on_return()``, which runs before its ``on_load``, so the list shows
    which task went. Back hands back ``None``.

Also shown: a ``PaginatedRegion`` pages the row list inside the root view.
``on_load`` feeds it the current rows and renders one page's slice, so a
page turn re-slices against fresh repo data. ``get_nav_state`` carries the
page across a push, so Back returns to the page the user left.

And ``current_view``: the cog keeps the view ``/tasks`` sent, and
``/tasks_close`` closes the panel through ``current_view``, which is the
screen on the message now (the list, or a task the user opened from it).

Commands:
    /tasks         Open the task list
    /tasks_close   Close your task list, whichever screen it shows

Usage:
    Load this cog in your bot. Requires: pip install pycascadeui discord.py
"""

# // ========================================( Modules )======================================== // #


import asyncio

import discord
from discord.ext import commands
from discord.ext.commands import Context
from discord.ui import ActionRow

from cascadeui import (
    Modal,
    PaginatedRegion,
    StatefulButton,
    StatefulLayoutView,
    TextInput,
    action_section,
    card,
    key_value,
)

# Named escapes live out here rather than inline: a backslash inside the
# expression part of an f-string is a SyntaxError before Python 3.12, and this
# module has to import on every version the library supports.
_DONE_BOX = "\N{WHITE HEAVY CHECK MARK}"
_TODO_BOX = "\N{WHITE LARGE SQUARE}"

# // ========================================( Repository )======================================== // #


class _TaskRepo:
    """In-memory stand-in for an async database repository.

    Every method is ``async`` with a no-op ``await`` marking where real
    database I/O would happen (a Postgres query, an HTTP call). A real bot
    builds one of these from its connection pool once and hands it to the
    views via the ``db=`` kwarg.
    """

    def __init__(self) -> None:
        self._tasks = {
            1: {"title": "Write the migration", "done": True},
            2: {"title": "Review the open PR", "done": False},
            3: {"title": "Ship the release", "done": False},
            4: {"title": "Draft the changelog", "done": True},
            5: {"title": "Update the docs site", "done": False},
            6: {"title": "Triage the bug queue", "done": False},
            7: {"title": "Plan the next sprint", "done": False},
        }
        self._next_id = 8

    async def list_tasks(self):
        await asyncio.sleep(0)  # where a real SELECT awaits
        return [(tid, dict(task)) for tid, task in sorted(self._tasks.items())]

    async def get_task(self, task_id):
        await asyncio.sleep(0)
        task = self._tasks.get(task_id)
        return dict(task) if task else None

    async def add_task(self, title):
        await asyncio.sleep(0)
        task_id = self._next_id
        self._next_id += 1
        self._tasks[task_id] = {"title": title, "done": False}
        return task_id

    async def toggle_task(self, task_id):
        await asyncio.sleep(0)
        if task_id in self._tasks:
            self._tasks[task_id]["done"] = not self._tasks[task_id]["done"]

    async def delete_task(self, task_id):
        # Returns the row it removed, as DELETE ... RETURNING does, or None.
        await asyncio.sleep(0)
        return self._tasks.pop(task_id, None)


# // ========================================( Views )======================================== // #


class TaskListView(StatefulLayoutView):
    """Root list, rebuilt from the repo every time it is displayed.

    ``on_load`` reads the rows fresh on the first send and on every return
    via ``pop()``, so the list is never stale -- a child that deleted or
    added a task is reflected the moment navigation lands back here.
    """

    owner_only = True
    instance_limit = 1
    instance_scope = "user"
    instance_policy = "replace"
    replace_policy = "delete"
    exit_policy = "delete"
    # Rows live in the repo, not Redux -- no scoped state, no subscriptions.
    state_scope = None
    subscribed_actions = set()
    # The library acks each click, so no callback defers.
    auto_defer = True
    timeout = 300.0

    def __init__(self, *args, db, **kwargs):
        # ``db`` is an ordinary constructor argument, so pop() rebuilds the
        # view with it. The repo is a cheap, stable handle -- rows are NOT
        # carried here; on_load() fetches them.
        self.db = db
        # Pages the row list inside this view. on_load feeds it the current
        # rows; controls(self) returns the Prev/Next row (first/last + goto
        # appear automatically once the page count reaches jump_threshold).
        self.tasks_pager = PaginatedRegion(per_page=4)
        # The title of a task just deleted on the detail screen, shown once.
        self.deleted_title = None
        super().__init__(*args, **kwargs)

    async def on_return(self, result) -> None:
        # Runs on the rebuilt list before on_load(), only for a pop given
        # result=: the detail's delete passes the title (None when the task was
        # already gone). Back passes no result, so this does not run.
        self.deleted_title = result

    async def on_load(self) -> None:
        # Runs before the first send and on every navigation edit back to this
        # view; clear_items() resets the tree before each rebuild.
        tasks = await self.db.list_tasks()
        self.clear_items()
        # Read once, so a page turn after the return draws the list alone.
        deleted, self.deleted_title = self.deleted_title, None
        # Titles are typed by users, so each is escaped wherever it shows:
        # a * or _ in one cannot break the formatting around it.
        notice = [f'*Deleted "{discord.utils.escape_markdown(deleted)}".*'] if deleted else []

        # The pager owns the page index; a page turn re-runs on_load (via
        # reload()) and re-slices the list automatically.
        self.tasks_pager.items = tasks
        rows = [
            action_section(
                f"{_DONE_BOX if task['done'] else _TODO_BOX} "
                f"**{discord.utils.escape_markdown(task['title'])}**",
                label="Open",
                callback=self._make_open(task_id),
            )
            for task_id, task in self.tasks_pager.page_items
        ]
        # controls() runs even with no rows: it attaches the pager to this
        # view, which show_page() needs when the first task arrives. On a
        # single page it adds no buttons.
        self.add_item(
            card(
                "## Tasks",
                *notice,
                *(rows or ["*No tasks yet -- add one below.*"]),
                *self.tasks_pager.controls(self),
            )
        )

        # The footer carries New Task beside Exit, so it is built by hand
        # rather than with make_nav_row().
        self.add_item(
            ActionRow(
                StatefulButton(
                    label="New Task",
                    style=discord.ButtonStyle.success,
                    emoji="\N{HEAVY PLUS SIGN}",
                    callback=self._new_task,
                ),
                self.make_exit_button(),
            )
        )

    def get_nav_state(self) -> dict:
        # The pager is rebuilt with the view on pop(), so its page would reset
        # to the first. Carrying it returns the user to the page they left.
        return {"page": self.tasks_pager.page}

    def restore_nav_state(self, state: dict) -> None:
        self.tasks_pager.set_page(state.get("page", 0))

    def _make_open(self, task_id):
        # The task id is bound at build time so each row's button opens its
        # own detail view. Only the id and the repo travel, never the row --
        # the detail's on_load re-fetches by id, so it shows the latest state
        # even if another action changed the task after this build.
        async def _open(interaction):
            await self.push(TaskDetailView, interaction, db=self.db, task_id=task_id)

        return _open

    async def _new_task(self, interaction):
        # required=True refuses an empty box, and the Modal refuses one of only
        # spaces, so the callback always receives a title.
        title_input = TextInput(
            label="Task title",
            placeholder="What needs doing?",
            required=True,
            max_length=80,
        )

        async def on_submitted(modal_interaction, values):
            await self.db.add_task(title_input.value.strip())
            # The new row lands last, so move to the last page and re-render
            # in one call: one read, one edit.
            await self.tasks_pager.show_page(-1)

        await self.open_modal(
            interaction,
            Modal(title="New Task", inputs=[title_input], callback=on_submitted),
        )


class TaskDetailView(StatefulLayoutView):
    """Detail for one task, loaded by id from the repo.

    No row data is passed in -- only the ``task_id`` and the ``db`` handle.
    ``on_load`` fetches the row, so the detail reflects the latest state
    even if another view changed it. ``make_nav_row()`` supplies the
    Back + Exit footer; Back needs no ``rebuild=`` callback because the
    restored parent reloads through its own ``on_load``.
    """

    owner_only = True
    state_scope = None
    subscribed_actions = set()
    exit_policy = "delete"  # drop the detail message on exit, matching the root
    # Toggle reloads in place; the library acks each click.
    auto_defer = True
    timeout = 300.0
    # No instance_* policies: a pushed view counts against the root's
    # instance_limit, under the root's instance_scope.

    def __init__(self, *args, db, task_id, **kwargs):
        self.db = db
        self.task_id = task_id
        super().__init__(*args, **kwargs)

    async def on_load(self) -> None:
        task = await self.db.get_task(self.task_id)
        self.clear_items()

        if task is None:
            self.add_item(card("## Task removed", "*This task no longer exists.*"))
            self.add_item(self.make_nav_row())
            return

        status = (
            "\N{WHITE HEAVY CHECK MARK} Done" if task["done"] else "\N{WHITE LARGE SQUARE} Not done"
        )
        title = discord.utils.escape_markdown(task["title"])
        self.add_item(card(f"## {title}", key_value({"Status": status})))
        self.add_item(
            ActionRow(
                StatefulButton(
                    label="Toggle Done",
                    style=discord.ButtonStyle.primary,
                    callback=self._toggle,
                ),
                StatefulButton(
                    label="Delete",
                    style=discord.ButtonStyle.danger,
                    callback=self._delete,
                ),
            )
        )
        # make_nav_row() returns one ActionRow with Back + Exit. Back pops
        # the stack; the restored parent reloads via its own on_load.
        self.add_item(self.make_nav_row())

    async def _toggle(self, interaction):
        await self.db.toggle_task(self.task_id)
        await self.reload()  # re-fetch this task and re-render in place

    async def _delete(self, interaction):
        # None when another user deleted the task first: the repo is shared,
        # and this screen still showed it.
        task = await self.db.delete_task(self.task_id)
        # pop() runs the root's on_load on the way back, so the list reappears
        # without the deleted task. result= hands the title to its on_return().
        await self.pop(interaction, result=task["title"] if task else None)


# // ========================================( Cog )======================================== // #


class DatabaseNavigationExample(commands.Cog, name="db_navigation_example"):
    """Repo-backed navigation demo: on_load preload + reload-on-render."""

    def __init__(self, bot) -> None:
        self.bot = bot
        # One repo per process, built at cog load and shared by every view.
        self.repo = _TaskRepo()
        # The panel each user opened with /tasks, for /tasks_close.
        self.panels = {}

    @commands.hybrid_command(name="tasks", description="Open the repo-backed task list.")
    async def tasks(self, context: Context) -> None:
        view = TaskListView(context=context, db=self.repo)
        if await view.send():
            self.panels[context.author.id] = view

    @commands.hybrid_command(
        name="tasks_close", description="Close your task list, whichever screen it shows."
    )
    async def tasks_close(self, context: Context) -> None:
        panel = self.panels.pop(context.author.id, None)
        # Opening a task hands the message to the detail view, so the list
        # this cog kept no longer owns it and its exit() would close nothing.
        # current_view is the screen on the message now.
        screen = panel.current_view if panel is not None else None
        if screen is None or screen.is_finished():
            await context.send("You have no task list open.", ephemeral=True)
            return
        await screen.exit()
        await context.send("Closed your task list.", ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(DatabaseNavigationExample(bot=bot))

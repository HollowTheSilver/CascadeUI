"""Tests for button_grid(): ActionRow packing and Discord's per-row and per-message caps."""

import discord
import pytest

from cascadeui.components.base import StatefulButton
from cascadeui.components.patterns import button_grid


def _make_button(r, c):
    async def cb(interaction):
        pass

    return StatefulButton(label=f"{r},{c}", callback=cb)


# // ========================================( Shape )======================================== // #


def test_square_grid_shape():
    rows = button_grid(3, 3, _make_button)
    assert len(rows) == 3
    assert all(isinstance(row, discord.ui.ActionRow) for row in rows)
    assert all(len(row.children) == 3 for row in rows)


def test_rectangular_grid_3x5():
    rows = button_grid(3, 5, _make_button)
    assert len(rows) == 3
    assert all(len(row.children) == 5 for row in rows)


def test_square_5x5_accepted():
    rows = button_grid(5, 5, _make_button)
    assert len(rows) == 5
    assert sum(len(r.children) for r in rows) == 25


@pytest.mark.parametrize("rows, cols", [(6, 5), (8, 4), (20, 1)])
def test_largest_grid_for_each_width_fits_a_layout_view(rows, cols):
    """A LayoutView has no five-row limit; a grid runs to its 40-component cap.

    discord.py counts the cap itself at ``add_item``, so the grid is added to
    a real LayoutView rather than measured by the test's own arithmetic.
    """
    view = discord.ui.LayoutView()
    for row in button_grid(rows, cols, _make_button):
        view.add_item(row)
    assert view.total_children_count == rows * (cols + 1) <= 40


@pytest.mark.parametrize("rows, cols", [(7, 5), (9, 4), (21, 1)])
def test_grid_past_the_message_cap_is_refused(rows, cols):
    with pytest.raises(ValueError, match=r"^button_grid: rows must be an int from 1 to \d+"):
        button_grid(rows, cols, _make_button)


def test_factory_called_with_row_col_coordinates():
    """cell_factory(row, col) is the public contract, not a flat index."""
    seen = []

    def track(r, c):
        seen.append((r, c))
        return _make_button(r, c)

    button_grid(2, 3, track)
    assert seen == [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2)]


# // ========================================( Validation )======================================== // #


def test_more_than_5_cols_refused():
    with pytest.raises(ValueError, match=r"^button_grid: cols must be an int from 1 to 5"):
        button_grid(5, 6, _make_button)


@pytest.mark.parametrize("rows, cols", [(True, 3), (3, True), (3.0, 3), ("3", 3)])
def test_non_int_dimension_refused(rows, cols):
    """``True`` is an int to Python; read as 1 it built a one-row grid."""
    with pytest.raises(TypeError, match=r"^button_grid: (rows|cols) must be an int"):
        button_grid(rows, cols, _make_button)


def test_non_button_factory_return():
    with pytest.raises(TypeError, match=r"must return a discord\.ui\.Button"):
        button_grid(3, 3, lambda r, c: "not a button")


def test_a_factory_called_by_mistake_is_refused_naming_the_fix():
    """A called async factory failed inside the builder with Python's
    "'coroutine' object is not callable" and warned it was never awaited."""

    async def cell(r=0, c=0):
        return _make_button(r, c)

    with pytest.raises(
        TypeError,
        match=r"button_grid: cell_factory must be callable, got coroutine\n"
        r"  Fix: pass cell without the \(\)",
    ):
        button_grid(1, 1, cell())


@pytest.mark.parametrize("rows, cols", [(0, 3), (3, 0)])
def test_zero_dimension_rejected(rows, cols):
    with pytest.raises(ValueError, match=r"^button_grid: (rows|cols) must be an int from 1"):
        button_grid(rows, cols, _make_button)

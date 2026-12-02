"""Menu order: the Debug menu reads alphabetically.

Kept apart from ``editor/ui.py`` (which pulls in the whole engine) so the game
layer can sort the menu again after adding its own entries
(``game/integration.py``).
"""

from __future__ import annotations

import re


def menu_sort_key(action) -> str:
    """An action's name for sorting: without its "&", a trailing "…" or
    "...", or a shortcut hint in brackets ("Position (Ctrl+P)")."""
    text = action.text().replace("&", "")
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    return text.rstrip(".…").strip().casefold()


def sort_menu_alphabetically(menu) -> None:
    """Put *menu*'s entries in alphabetical order; its separators go, as
    they no longer mark groups.

    A leading group (the actions before the menu's first separator, when
    that separator is its second item -- Fio's Debug > PLAY) stays first,
    with its separator."""
    every = menu.actions()
    pinned = []
    if len(every) > 1 and every[1].isSeparator() and not every[0].isSeparator():
        pinned = every[:2]
    actions = [a for a in every if not a.isSeparator() and a not in pinned]
    for a in every:
        menu.removeAction(a)
    for a in pinned + sorted(actions, key=menu_sort_key):
        menu.addAction(a)

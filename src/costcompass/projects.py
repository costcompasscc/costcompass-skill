"""Which project a command reads (doc/design/spend-grouping.md, screen 9).

A project is a named set of whole cards. A card can be in several projects, or
in none. The default project, Total (found by its ``is_default`` flag, since
it can be renamed), is where every new card lands. A command reads either one
project's figures, or the list of projects with each one's own month-to-date;
nothing here adds the lines of that list together.

The project is looked up by name in ``GET /projects`` (ignoring case, the
same rule the server's unique index uses) and sent as its id on every
dashboard read. A server with no projects at all (it answers 404) is read the
way this CLI read it before projects existed: no project parameter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import api


class ProjectError(Exception):
    """A ``--project`` name this account has no project for, or one used
    against a server that has no projects."""


@dataclass(frozen=True)
class Scope:
    """What a command reads.

    ``listing`` is set when the account has two or more projects and none was
    picked: ``mtd`` shows the list, and every other command reads Total
    (``default_id``). Otherwise ``project_id`` is the one project every
    dashboard read names, and None only against a server with no projects.
    """

    project_id: str | None
    listing: list[dict[str, Any]] | None = None
    default_id: str | None = None


def cards_in(
    project_id: str | None, cards: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The ``/providers`` cards in one project, by its id in each card's
    ``project_ids``, or every card when there is none (a server without
    projects).

    A card whose ``project_ids`` is empty is in no project, so no project
    offers it. A card without the list fails loud as an incompatible response
    rather than quietly dropping out of every project.
    """
    if project_id is None:
        return cards
    picked = []
    for card in cards:
        ids = card.get("project_ids")
        if not isinstance(ids, list):
            raise _incompatible()
        if project_id in ids:
            picked.append(card)
    return picked


def _incompatible() -> api.ApiError:
    return api.ApiError(
        "Incompatible API response: the project list is missing or invalid. "
        "Update the CostCompass CLI/plugin and try again."
    )


def _validated(rows: Any) -> list[dict[str, Any]]:
    """The project rows, each with a string id and name and a money map.

    A malformed list fails loud as an incompatible response, the way a missing
    money map does, rather than printing a project worth $0.
    """
    if not isinstance(rows, list) or not rows:
        raise _incompatible()
    for row in rows:
        if not (
            isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and isinstance(row.get("name"), str)
        ):
            raise _incompatible()
        api.required_totals(row, "mtd")
    return rows


def names(rows: list[dict[str, Any]]) -> str:
    return ", ".join(row["name"] for row in rows)


def resolve(client: api.Client, name: str | None) -> Scope:
    """The scope for ``--project name`` (None when it was not given)."""
    rows = client.projects()
    if rows is None:
        if name is not None:
            raise ProjectError(
                "This CostCompass server has no projects yet, so --project "
                "can't be used."
            )
        return Scope(project_id=None)
    rows = _validated(rows)
    default_id = next(
        (row["id"] for row in rows if row.get("is_default") is True), None
    )
    if name is not None:
        key = name.strip().casefold()
        for row in rows:
            if row["name"].strip().casefold() == key:
                return Scope(project_id=row["id"], default_id=default_id)
        raise ProjectError(f"Unknown project '{name}'. Projects: {names(rows)}")
    if len(rows) == 1:
        return Scope(project_id=rows[0]["id"], default_id=default_id)
    return Scope(project_id=None, listing=rows, default_id=default_id)


def one(scope: Scope) -> str | None:
    """The one project a command that can't show a list reads: the picked
    one, or Total when there are several and none was picked.

    Total is a project like any other, so its figures are the account's
    default view, not a sum of the others. A list with no default fails loud
    as an incompatible response rather than picking a project by position.
    """
    if scope.listing is None:
        return scope.project_id
    if scope.default_id is None:
        raise _incompatible()
    return scope.default_id


def payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``--json`` shape for two or more projects: one entry per project,
    in the user's order, Total among them, and no sum of the entries."""
    return {
        "projects": [
            {
                "id": row["id"],
                "name": row["name"],
                "is_default": row.get("is_default") is True,
                "mtd": api.required_totals(row, "mtd"),
            }
            for row in rows
        ]
    }

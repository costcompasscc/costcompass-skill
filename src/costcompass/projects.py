"""Which project a command reads (doc/design/spend-grouping.md, screen 9).

A project is a named set of whole cards, and every total belongs to exactly
one. Nothing here adds projects together: a command reads either one
project's figures, or the list of projects with each one's own month-to-date.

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


class ProjectChoiceNeeded(ProjectError):
    """The account has two or more projects and the command needs one."""


@dataclass(frozen=True)
class Scope:
    """What a command reads.

    ``listing`` is set when the account has two or more projects and none was
    picked: the command shows the list, or refuses. Otherwise ``project_id``
    is the one project every dashboard read names, and None only against a
    server with no projects.
    """

    project_id: str | None
    listing: list[dict[str, Any]] | None = None
    default_id: str | None = None


def cards_in(scope: Scope, cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``/providers`` cards in the scope's one project, or every card when
    there is none (a server without projects).

    A card with no ``project_id`` belongs to the default project: the server
    reads a NULL project that way, so a card made before projects existed is
    still found under the default project's name.
    """
    if scope.project_id is None:
        return cards
    return [
        c
        for c in cards
        if (c.get("project_id") or scope.default_id) == scope.project_id
    ]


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


def require_one(scope: Scope) -> str | None:
    """The one project a command that can't show a list reads, or refuse.

    A breakdown or a service's figure across every project would add projects
    together, so with two or more and no ``--project`` the command asks for
    one instead of picking one silently.
    """
    if scope.listing is not None:
        raise ProjectChoiceNeeded(
            f"This account has {len(scope.listing)} projects. Pick one with "
            f"--project <name>: {names(scope.listing)}"
        )
    return scope.project_id


def payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``--json`` shape for two or more projects: one entry per project,
    in the user's order, and no total."""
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

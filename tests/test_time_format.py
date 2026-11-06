"""Printed times: in the saved zone, always naming the zone."""

from __future__ import annotations

import time

import pytest

from costcompass import render

# Nov 17 in UTC, already Nov 18 in Tokyo.
INSTANT = "2026-11-17T20:00:00Z"


@pytest.fixture
def machine_in_new_york(monkeypatch: pytest.MonkeyPatch):
    """So a saved zone can't pass by matching this machine's own zone."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.usefixtures("machine_in_new_york")
def test_a_saved_zone_wins_over_the_machines_and_is_named() -> None:
    assert render.format_moment(INSTANT, "Asia/Tokyo") == "Nov 18, 2026, 5:00 AM JST"


@pytest.mark.usefixtures("machine_in_new_york")
def test_utc_is_named_too() -> None:
    assert render.format_moment(INSTANT, "UTC") == "Nov 17, 2026, 8:00 PM UTC"


@pytest.mark.usefixtures("machine_in_new_york")
@pytest.mark.parametrize("saved", [None, "", "Not/AZone"])
def test_no_usable_zone_falls_back_to_the_machines(saved: str | None) -> None:
    assert render.format_moment(INSTANT, saved) == "Nov 17, 2026, 3:00 PM EST"


def test_something_that_is_not_a_time_prints_as_sent() -> None:
    assert render.format_moment("soon", "Asia/Tokyo") == "soon"

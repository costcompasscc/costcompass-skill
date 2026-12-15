"""The notifications inbox in the CLI (doc/design/notifications.md, screen 06).

``mtd`` and ``mtd refresh`` add one stderr line when something is unread; the
``notifications`` command lists the inbox and marks it read. Every word of an
item is the server's; the CLI picks only the tag and the age.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from typer.testing import CliRunner

from costcompass import api, config, main, render
from costcompass.refresh import orchestrator

runner = CliRunner()

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
HINT = "4 unread notifications. Run: costcompass notifications"


def _item(id_, kind, level, title, body, raised_at, *, read_at=None, resolved=False):
    return {
        "id": id_,
        "kind": kind,
        "level": level,
        "title": title,
        "body": body,
        "link": "/services",
        "provider_id": None,
        "instance_key": None,
        "raised_at": raised_at,
        "read_at": read_at,
        "resolved": resolved,
    }


# The demo figures of screen 06, unread first as the server orders them.
SCREEN_06 = [
    _item(
        "1.2",
        "spend_limit",
        "critical",
        "Anthropic is over its limit",
        "$131.20 of $120.00 this month (109%).",
        "2026-11-28T18:00:00Z",
    ),
    _item(
        "2.1",
        "spend_limit",
        "warning",
        "OpenAI is near its limit",
        "82% of $100.00 this month.",
        "2026-11-28T18:00:00Z",
    ),
    _item(
        "3.1",
        "card_needs_you",
        "critical",
        "Google Cloud needs reconnecting",
        "Reconnect it in the web app.",
        "2026-11-27T17:00:00Z",
    ),
    _item(
        "announcement:spend-limits.1",
        "announcement",
        "info",
        "New: spending limits",
        "Give any card a monthly limit.",
        "2026-11-27T12:00:00Z",
    ),
]
READ_ITEMS = [
    _item(
        "5.3",
        "card_needs_you",
        "critical",
        "GitHub needed reconnecting",
        "Fixed when you reconnected it.",
        "2026-11-24T12:00:00Z",
        read_at="2026-11-25T12:00:00Z",
        resolved=True,
    ),
    _item(
        "6.1",
        "api_key_created",
        "info",
        "API key laptop-cli was created",
        "If this was not you, revoke it in Settings.",
        "2026-11-20T12:00:00Z",
        read_at="2026-11-21T12:00:00Z",
    ),
]


# --- render ------------------------------------------------------------------


@pytest.mark.parametrize("count", [None, 0, -1])
def test_no_hint_when_nothing_is_unread_or_the_count_is_unknown(count):
    assert render.unread_note(count) is None


def test_hint_counts_and_names_the_command():
    assert render.unread_note(4) == HINT
    assert render.unread_note(1) == (
        "1 unread notification. Run: costcompass notifications"
    )


@pytest.mark.parametrize(
    ("kind", "level", "tag"),
    [
        ("spend_limit", "critical", "over limit"),
        ("spend_limit", "warning", "near limit"),
        ("card_needs_you", "critical", "needs you"),
        ("billing", "warning", "needs you"),
        ("billing", "critical", "needs you"),
        ("api_key_created", "info", "news"),
        ("announcement", "info", "news"),
        # A kind this build has never seen still gets one of the four words.
        ("something_new", "warning", "needs you"),
        ("something_new", "info", "news"),
    ],
)
def test_tag_is_read_off_the_servers_kind_and_level(kind, level, tag):
    assert render.notification_tag({"kind": kind, "level": level}) == tag


@pytest.mark.parametrize(
    ("raised_at", "zone", "expected"),
    [
        ("2026-11-28T19:59:30Z", None, "just now"),
        # A clock a little ahead of ours is not "in the future".
        ("2026-11-28T20:05:00Z", None, "just now"),
        ("2026-11-28T19:01:00Z", None, "59m ago"),
        ("2026-11-28T18:00:00Z", None, "2h ago"),
        ("2026-11-27T20:01:00Z", None, "23h ago"),
        ("2026-11-27T12:00:00Z", "UTC", "Nov 27"),
        # Past a day, the date is the reader's: 03:00 UTC is still the 26th
        # in Los Angeles.
        ("2026-11-27T03:00:00Z", "America/Los_Angeles", "Nov 26"),
        ("2026-11-27T03:00:00+00:00", "America/Los_Angeles", "Nov 26"),
        ("not a time\x1b[31m", None, "not a time[31m"),
        (None, None, "None"),
    ],
)
def test_age_mirrors_the_web_panel(raised_at, zone, expected):
    assert render.format_raised_at(raised_at, zone, NOW) == expected


def test_inbox_renders_screen_06():
    assert render.format_notifications(SCREEN_06, time_zone="UTC", now=NOW) == (
        "UNREAD\n"
        "  over limit   2h ago    Anthropic is over its limit\n"
        "                         $131.20 of $120.00 this month (109%).\n"
        "  near limit   2h ago    OpenAI is near its limit\n"
        "                         82% of $100.00 this month.\n"
        "  needs you    Nov 27    Google Cloud needs reconnecting\n"
        "                         Reconnect it in the web app.\n"
        "  news         Nov 27    New: spending limits\n"
        "                         Give any card a monthly limit."
    )


def test_read_items_follow_and_a_fixed_one_says_so():
    text = render.format_notifications(
        SCREEN_06[:1] + READ_ITEMS, time_zone="UTC", now=NOW
    )
    assert text.splitlines()[3:] == [
        "",
        "READ",
        "  needs you    Nov 24    GitHub needed reconnecting (fixed)",
        "                         Fixed when you reconnected it.",
        "  news         Nov 20    API key laptop-cli was created",
        "                         If this was not you, revoke it in Settings.",
    ]


def test_nothing_unread_says_so_and_still_lists_what_was_read():
    text = render.format_notifications(READ_ITEMS, time_zone="UTC", now=NOW)
    assert text.splitlines()[:3] == ["Nothing new.", "", "READ"]


def test_an_empty_inbox_is_one_line():
    assert render.format_notifications([], time_zone=None, now=NOW) == "Nothing new."


def test_server_text_cannot_steer_the_terminal_or_fake_a_line():
    item = _item(
        "9.1",
        "billing",
        "critical",
        "Pay\x1b]52;c;ZXZpbA==\x07 now",
        "line one\nUNREAD\n  over limit",
        "2026-11-28T19:00:00Z",
    )
    lines = render.format_notifications([item], time_zone=None, now=NOW).splitlines()
    assert lines == [
        "UNREAD",
        "  needs you    1h ago    Pay]52;c;ZXZpbA== now",
        "                         line one UNREAD over limit",
    ]


def test_an_item_with_no_body_is_one_line():
    item = _item("9.1", "announcement", "info", "Hello", "", "2026-11-28T19:00:00Z")
    lines = render.format_notifications([item], time_zone=None, now=NOW).splitlines()
    assert lines == ["UNREAD", "  news         1h ago    Hello"]


@pytest.mark.parametrize(
    ("marked", "line"),
    [
        (4, "Marked 4 as read."),
        (1, "Marked 1 as read."),
        (0, "No unread notifications."),
    ],
)
def test_read_all_reports_the_servers_count(marked, line):
    assert render.marked_read_line(marked) == line


# --- commands, through the real client -----------------------------------------


SUMMARY = {
    "mtd": {"USD": 243.3},
    "burn_rate_7day": {"USD": 0.0},
    "forecast": {"USD": 0.0},
    "previous_month": {"USD": 0.0},
    "enabled_provider_count": 1,
}


def _install(monkeypatch, *, count=None, inbox=None, marked=None, raw=None):
    """Serve the routes the commands read; record every request."""
    seen: list[httpx.Request] = []
    raw = raw or {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        for suffix, response in raw.items():
            if path.endswith(suffix):
                return response
        if path.endswith("/notifications/count"):
            body = {"unread_count": count}
        elif path.endswith("/notifications/read"):
            ids = json.loads(request.content)["ids"]
            body = {"marked": len(ids) if marked is None else marked}
        elif path.endswith("/notifications"):
            body = inbox
        elif path.endswith("/dashboard/summary"):
            body = SUMMARY
        elif path.endswith("/projects"):
            body = [{"id": "p1", "name": "General", "is_default": True, "mtd": {}}]
        elif path.endswith("/dashboard/limit-verdicts"):
            body = {"limit_cards": []}
        elif path.endswith("/account/preferences"):
            body = {"timezone": "UTC"}
        elif path.endswith("/billing/status"):
            body = {"access": {"state": "active"}, "notices": []}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=body)

    client_type = api.Client
    monkeypatch.setattr(
        api,
        "Client",
        lambda *a, **kw: client_type(
            *a, **kw, http=httpx.Client(transport=httpx.MockTransport(handler))
        ),
    )
    monkeypatch.setenv(config.ENV_API_KEY, "test-key")
    return seen


def _posted_ids(seen):
    return [
        json.loads(r.content)["ids"]
        for r in seen
        if r.method == "POST" and r.url.path.endswith("/notifications/read")
    ]


def test_mtd_adds_the_hint_on_stderr_and_leaves_the_figure_alone(
    clean_env, monkeypatch
):
    _install(monkeypatch, count=4)
    result = runner.invoke(main.app, ["mtd"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "$243.30\n"
    assert result.stderr.splitlines()[-1] == HINT


@pytest.mark.parametrize("count", [0, None])
def test_mtd_says_nothing_when_nothing_is_unread(clean_env, monkeypatch, count):
    _install(monkeypatch, count=count)
    result = runner.invoke(main.app, ["mtd"])
    assert result.exit_code == 0, result.output
    assert "notification" not in result.stderr


def test_a_failed_count_never_costs_the_figure(clean_env, monkeypatch):
    _install(
        monkeypatch,
        raw={"/notifications/count": httpx.Response(404, json={"detail": "x"})},
    )
    result = runner.invoke(main.app, ["mtd", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["mtd"] == {"USD": 243.3}
    assert data["unread_notifications"] is None


def test_mtd_json_carries_the_count_and_no_hint(clean_env, monkeypatch):
    _install(monkeypatch, count=4)
    result = runner.invoke(main.app, ["mtd", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["unread_notifications"] == 4
    assert result.stderr == ""


def test_refresh_reads_the_count_after_the_run_and_hints(clean_env, monkeypatch):
    seen = _install(monkeypatch, count=2)
    order: list[str] = []

    def run(*a, **kw):
        order.append("run")
        return orchestrator.RefreshResult(outcomes=[])

    monkeypatch.setattr(main, "_read_vault_password", lambda: "pw")
    monkeypatch.setattr(main.orchestrator, "run", run)
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 0, result.output
    assert result.stderr.splitlines()[-1] == (
        "2 unread notifications. Run: costcompass notifications"
    )
    assert order == ["run"]
    assert any(r.url.path.endswith("/notifications/count") for r in seen)

    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["unread_notifications"] == 2


def test_notifications_lists_the_inbox(clean_env, monkeypatch):
    _install(monkeypatch, inbox={"unread_count": 4, "items": SCREEN_06})
    result = runner.invoke(main.app, ["notifications"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "UNREAD"
    assert lines[1].startswith("  over limit   ")
    assert lines[1].endswith("Anthropic is over its limit")
    assert result.stderr == ""


def test_notifications_json_is_the_servers_document(clean_env, monkeypatch):
    inbox = {"unread_count": 4, "items": SCREEN_06 + READ_ITEMS}
    _install(monkeypatch, inbox=inbox)
    result = runner.invoke(main.app, ["notifications", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == inbox


def test_listing_marks_nothing_read(clean_env, monkeypatch):
    seen = _install(monkeypatch, inbox={"unread_count": 4, "items": SCREEN_06})
    runner.invoke(main.app, ["notifications"])
    runner.invoke(main.app, ["notifications", "--json"])
    assert _posted_ids(seen) == []


def test_read_all_sends_exactly_the_unread_ids_it_listed(clean_env, monkeypatch):
    seen = _install(
        monkeypatch, inbox={"unread_count": 4, "items": SCREEN_06 + READ_ITEMS}
    )
    result = runner.invoke(main.app, ["notifications", "--read-all"])
    assert result.exit_code == 0, result.output
    assert _posted_ids(seen) == [[i["id"] for i in SCREEN_06]]


def test_read_all_shows_what_it_marked_so_nothing_is_cleared_unseen(
    clean_env, monkeypatch
):
    _install(monkeypatch, inbox={"unread_count": 4, "items": SCREEN_06 + READ_ITEMS})
    result = runner.invoke(main.app, ["notifications", "--read-all"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "UNREAD"
    assert lines[-2:] == ["", "Marked 4 as read."]
    for item in SCREEN_06:
        assert item["title"] in result.stdout
        assert item["body"] in result.stdout
    # Only what it marks: the read items are not news and are not shown.
    assert "READ" not in lines
    for item in READ_ITEMS:
        assert item["title"] not in result.stdout


def test_read_all_prints_the_servers_count_not_its_own(clean_env, monkeypatch):
    """An id the server skips (a hidden provider, a stale version) is not read."""
    _install(monkeypatch, inbox={"unread_count": 4, "items": SCREEN_06}, marked=3)
    result = runner.invoke(main.app, ["notifications", "--read-all", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"marked": 3, "items": SCREEN_06}


def test_read_all_with_nothing_unread_posts_nothing(clean_env, monkeypatch):
    seen = _install(monkeypatch, inbox={"unread_count": 0, "items": READ_ITEMS})
    result = runner.invoke(main.app, ["notifications", "--read-all"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "No unread notifications.\n"
    assert _posted_ids(seen) == []


def test_read_all_stays_within_the_servers_batch_size(clean_env, monkeypatch):
    items = [
        _item(f"{n}.1", "announcement", "info", "t", "b", "2026-11-28T19:00:00Z")
        for n in range(main.MARK_READ_BATCH + 5)
    ]
    seen = _install(monkeypatch, inbox={"unread_count": len(items), "items": items})
    result = runner.invoke(main.app, ["notifications", "--read-all"])
    assert result.exit_code == 0, result.output
    batches = _posted_ids(seen)
    assert [len(b) for b in batches] == [main.MARK_READ_BATCH, 5]
    assert result.stdout.splitlines()[-1] == f"Marked {len(items)} as read."


@pytest.mark.parametrize("inbox", [{"unread_count": 1}, [], {"items": "x"}])
def test_a_reply_with_no_item_list_is_incompatible(clean_env, monkeypatch, inbox):
    _install(monkeypatch, inbox=inbox)
    result = runner.invoke(main.app, ["notifications"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Incompatible API response" in result.stderr


def test_a_failed_listing_fails_the_command(clean_env, monkeypatch):
    _install(
        monkeypatch,
        raw={"/notifications": httpx.Response(500, json={"detail": "x"})},
    )
    result = runner.invoke(main.app, ["notifications", "--read-all"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "GET /notifications failed (500)" in result.stderr


def test_notifications_needs_a_key(clean_env):
    result = runner.invoke(main.app, ["notifications"])
    assert result.exit_code == 1
    assert result.stdout == ""

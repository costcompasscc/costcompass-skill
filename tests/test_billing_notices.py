"""Billing notices in the CLI: every word comes from ``GET /billing/status``.

The figure stays alone on stdout, notices go to stderr, and under ``--json``
they ride inside the document. The status is advisory, so no failure reading it
may ever cost the user their figure.
"""

from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from costcompass import api, config, main, render
from costcompass.refresh import orchestrator

runner = CliRunner()

URL = "https://app.example.test/app/settings/billing"
TRIAL_MESSAGE = "Your free trial ends in 8 days. Set up payment to keep refreshing."
PAUSED_MESSAGE = (
    "Your free trial ended on Nov 17. Your data is safe. "
    "Set up payment to refresh again."
)
REFRESH_HINT = "costcompass mtd refresh --vault"


def _notice(code: str, message: str) -> dict:
    return {
        "code": code,
        "severity": "info",
        "params": {},
        "message": message,
        "message_parts": [{"text": message, "bold": False}],
        "short_message": "short form",
        "action": {"type": "set_up_payment", "label": "Set up payment", "url": URL},
    }


TRIALING = {
    "access": {"state": "trialing"},
    "notices": [_notice("trial_ending", TRIAL_MESSAGE)],
}
CLOSED = {
    "access": {"state": "closed"},
    "notices": [_notice("trial_expired", PAUSED_MESSAGE)],
}
QUIET = {"access": {"state": "active"}, "notices": []}


def _client_returning(status):
    """A fake client whose billing read answers ``status``, or raises it."""

    class Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def unread_notification_count(self):
            return {"unread_count": 0}

        def billing_status(self):
            if isinstance(status, Exception):
                raise status
            return status

        def preferences(self):
            return {}

        def limit_verdicts(self):
            return {"limit_cards": []}

        def projects(self):
            return [
                {"id": "p-general", "name": "General", "is_default": True, "mtd": {}}
            ]

        def summary(self, provider=None, project=None):
            return {
                "mtd": {"USD": 7.0},
                "burn_rate_7day": {"USD": 0.0},
                "forecast": {"USD": 0.0},
                "previous_month": {"USD": 0.0},
                "enabled_provider_count": 1,
                "stale_cards": [
                    {"display_name": "Claude", "days": 12, "blocked": False}
                ],
            }

        def providers(self):
            return [
                {
                    "id": "anthropic",
                    "short_name": "Claude",
                    "display_name": "Anthropic (Claude)",
                    "enabled": True,
                    "project_ids": ["p-general"],
                }
            ]

        def breakdown(self, project=None):
            return [
                {
                    "provider_id": "anthropic",
                    "display_name": "Anthropic",
                    "kind": "provider",
                    "totals": {"USD": 7.0},
                },
                {
                    "provider_id": "higgsfield",
                    "id": "higgsfield",
                    "display_name": "Higgsfield",
                    "kind": "subscription",
                    "totals": {"USD": 2.0},
                },
            ]

    return Client


SPEND_COMMANDS = [
    ["mtd"],
    ["mtd", "claude"],
    ["mtd", "claude", "details"],
    ["mtd", "breakdown"],
    ["mtd", "higgsfield"],
]


@pytest.fixture
def keyed(clean_env, monkeypatch):
    monkeypatch.setenv(config.ENV_API_KEY, "sk-x")
    monkeypatch.setenv(config.ENV_API_URL, "https://cc.example.test/api/v1")
    monkeypatch.setattr(main, "_read_vault_password", lambda: "pw")


# --- stderr, never stdout ---------------------------------------------------


@pytest.mark.parametrize("argv", SPEND_COMMANDS)
def test_every_spend_path_prints_the_notice_on_stderr(keyed, monkeypatch, argv):
    monkeypatch.setattr(main.api, "Client", _client_returning(TRIALING))
    result = runner.invoke(main.app, argv)
    assert result.exit_code == 0
    assert f"{TRIAL_MESSAGE} {URL}" in result.stderr
    assert TRIAL_MESSAGE not in result.stdout
    assert URL not in result.stdout


def test_stdout_is_byte_identical_with_and_without_a_notice(keyed, monkeypatch):
    """`costcompass mtd | pbcopy` yields just the figure either way."""
    monkeypatch.setattr(main.api, "Client", _client_returning(TRIALING))
    with_notice = runner.invoke(main.app, ["mtd"]).stdout
    monkeypatch.setattr(main.api, "Client", _client_returning(QUIET))
    without = runner.invoke(main.app, ["mtd"]).stdout
    assert with_notice == without == "$7.00\n"


def test_no_notice_adds_nothing_to_stderr(keyed, monkeypatch):
    monkeypatch.setattr(main.api, "Client", _client_returning(QUIET))
    result = runner.invoke(main.app, ["mtd", "higgsfield"])
    assert result.stderr == ""


HOSTILE_STATUS = {
    "access": {"state": "closed"},
    "notices": [
        {
            "code": "x",
            "message": "Paused\x1b[31m\x9b now.",
            "action": {"url": "https://x.test/\x1b]8;;evil\x07\x9bbilling"},
        }
    ],
}


def _assert_no_terminal_controls(text: str) -> None:
    assert "Paused[31m now. https://x.test/]8;;evilbilling" in text
    assert not any(ch in text for ch in "\x1b\x07\x9b")


def test_notice_text_and_link_are_stripped_of_terminal_controls(keyed, monkeypatch):
    monkeypatch.setattr(main.api, "Client", _client_returning(HOSTILE_STATUS))
    result = runner.invoke(main.app, ["mtd"])
    _assert_no_terminal_controls(result.stderr)


def test_402_reason_is_stripped_of_terminal_controls(keyed, monkeypatch):
    monkeypatch.setattr(main.orchestrator, "run", _refused)
    monkeypatch.setattr(main.api, "Client", _client_returning(HOSTILE_STATUS))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 3
    _assert_no_terminal_controls(result.stderr)


def test_a_line_break_in_a_message_becomes_a_space():
    status = {"notices": [_notice("x", "Line one\nLine\ttwo")]}
    assert render.billing_note(status) == f"Line one Line two {URL}"


# --- the stale note switches while closed -----------------------------------


@pytest.mark.parametrize(
    "argv",
    [["mtd"], ["mtd", "claude"], ["mtd", "claude", "details"], ["mtd", "breakdown"]],
)
def test_closed_replaces_the_refresh_hint_with_the_billing_message(
    keyed, monkeypatch, argv
):
    monkeypatch.setattr(main.api, "Client", _client_returning(CLOSED))
    result = runner.invoke(main.app, argv)
    assert result.exit_code == 0
    assert f"{PAUSED_MESSAGE} {URL}" in result.stderr
    assert "Not updated" not in result.stderr
    assert REFRESH_HINT not in result.stderr


def test_open_account_keeps_the_stale_note_beside_the_notice(keyed, monkeypatch):
    monkeypatch.setattr(main.api, "Client", _client_returning(TRIALING))
    result = runner.invoke(main.app, ["mtd"])
    assert TRIAL_MESSAGE in result.stderr
    assert "Not updated: Claude (12 days)" in result.stderr
    assert REFRESH_HINT in result.stderr


def test_every_notice_is_printed(keyed, monkeypatch):
    status = {
        "access": {"state": "grace_period"},
        "notices": [_notice("payment_failed", "First."), _notice("x", "Second.")],
    }
    monkeypatch.setattr(main.api, "Client", _client_returning(status))
    result = runner.invoke(main.app, ["mtd"])
    assert f"First. {URL}" in result.stderr
    assert f"Second. {URL}" in result.stderr


# --- --json -----------------------------------------------------------------


@pytest.mark.parametrize("argv", SPEND_COMMANDS)
def test_json_carries_notices_and_stderr_stays_empty(keyed, monkeypatch, argv):
    monkeypatch.setattr(main.api, "Client", _client_returning(TRIALING))
    result = runner.invoke(main.app, [*argv, "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["notices"] == TRIALING["notices"]
    assert result.stderr == ""


@pytest.mark.parametrize("argv", SPEND_COMMANDS)
def test_json_says_empty_when_there_are_no_notices(keyed, monkeypatch, argv):
    monkeypatch.setattr(main.api, "Client", _client_returning(QUIET))
    result = runner.invoke(main.app, [*argv, "--json"])
    assert json.loads(result.stdout)["notices"] == []


@pytest.mark.parametrize("argv", SPEND_COMMANDS)
def test_json_says_null_when_the_status_is_unknown(keyed, monkeypatch, argv):
    """A script can tell "none" from "could not ask"."""
    error = api.ApiError("GET /billing/status failed (500)", status=500)
    monkeypatch.setattr(main.api, "Client", _client_returning(error))
    result = runner.invoke(main.app, [*argv, "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["notices"] is None


def _fake_run(cfg, key, service, password, **kw):
    return orchestrator.RefreshResult(
        outcomes=[orchestrator.EntryOutcome("anthropic", "", "success")]
    )


def test_refresh_json_carries_notices(keyed, monkeypatch):
    monkeypatch.setattr(main.orchestrator, "run", _fake_run)
    monkeypatch.setattr(main.api, "Client", _client_returning(TRIALING))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["notices"] == TRIALING["notices"]
    assert result.stderr == ""


def test_successful_refresh_prints_the_notice_on_stderr(keyed, monkeypatch):
    monkeypatch.setattr(main.orchestrator, "run", _fake_run)
    monkeypatch.setattr(main.api, "Client", _client_returning(TRIALING))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 0
    assert TRIAL_MESSAGE in result.stderr
    assert TRIAL_MESSAGE not in result.stdout


# --- the status is advisory -------------------------------------------------


@pytest.mark.parametrize("status_code", [404, 429, 500])
def test_a_failed_status_read_never_costs_the_figure(keyed, monkeypatch, status_code):
    error = api.ApiError(
        f"GET /billing/status failed ({status_code})", status=status_code
    )
    monkeypatch.setattr(main.api, "Client", _client_returning(error))
    result = runner.invoke(main.app, ["mtd", "higgsfield"])
    assert result.exit_code == 0
    assert result.stdout == "$2.00\n"
    assert result.stderr == ""


def test_a_failed_status_read_keeps_the_stale_note(keyed, monkeypatch):
    """Unknown is not closed: the note about old data still stands."""
    error = api.ApiError("GET /billing/status failed (404)", status=404)
    monkeypatch.setattr(main.api, "Client", _client_returning(error))
    result = runner.invoke(main.app, ["mtd"])
    assert "Not updated: Claude (12 days)" in result.stderr


@pytest.mark.parametrize(
    "status",
    [
        [],
        "nope",
        {},
        {"notices": "nope"},
        {"notices": ["nope", {"message": 3}, {"action": "x"}]},
        {"access": "nope", "notices": []},
    ],
)
def test_a_malformed_status_never_costs_the_figure(keyed, monkeypatch, status):
    monkeypatch.setattr(main.api, "Client", _client_returning(status))
    result = runner.invoke(main.app, ["mtd"])
    assert result.exit_code == 0
    assert result.stdout == "$7.00\n"


def test_a_notice_without_a_link_still_prints_its_message():
    notice = {"message": "Only words."}
    status = {"access": {"state": "active"}, "notices": [notice]}
    assert render.billing_note(status) == "Only words."


# --- a refused refresh names its reason -------------------------------------


def _refused(cfg, key, service, password, **kw):
    raise api.BillingPaused(cfg.api_url)


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_402_prints_the_reason_from_the_status(keyed, monkeypatch, extra):
    monkeypatch.setattr(main.orchestrator, "run", _refused)
    monkeypatch.setattr(main.api, "Client", _client_returning(CLOSED))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", *extra])
    assert result.exit_code == 3
    assert result.stdout == ""
    assert result.stderr.strip() == f"{PAUSED_MESSAGE} {URL}"


def test_402_prints_each_notice_on_its_own_line(keyed, monkeypatch):
    status = {
        "access": {"state": "closed"},
        "notices": [_notice("a", "First."), _notice("b", "Second.")],
    }
    monkeypatch.setattr(main.orchestrator, "run", _refused)
    monkeypatch.setattr(main.api, "Client", _client_returning(status))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 3
    assert result.stderr.splitlines() == [f"First. {URL}", f"Second. {URL}"]


@pytest.mark.parametrize(
    "status",
    [
        api.ApiError("GET /billing/status failed (500)", status=500),
        # The server refused the run but this read says otherwise (the account
        # changed between the two): "trial ends in 8 days" would not explain
        # exit 3, so the fixed line does.
        TRIALING,
        {"access": {"state": "closed"}, "notices": []},
    ],
)
def test_402_falls_back_to_the_fixed_line(keyed, monkeypatch, status):
    monkeypatch.setattr(main.orchestrator, "run", _refused)
    monkeypatch.setattr(main.api, "Client", _client_returning(status))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 3
    assert result.stderr.strip() == (
        "Refresh is paused. Open billing settings: "
        "https://cc.example.test/app/settings/billing"
    )


# --- the wire ---------------------------------------------------------------


def test_client_reads_billing_status_and_never_echoes_an_error_body():
    body = {"detail": "SERVER-WORDING"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/billing/status"
        return httpx.Response(500, json=body, headers={api.SERVER_IDENTITY_HEADER: "x"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with api.Client("https://cc.example.test/api/v1", "sk-x", http=http) as client:
        with pytest.raises(api.ApiError) as caught:
            client.billing_status()
    assert "SERVER-WORDING" not in str(caught.value)


def test_the_status_read_gives_up_soon():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        raise httpx.ReadTimeout("stalled", request=request)

    http = httpx.Client(transport=httpx.MockTransport(handler), timeout=30.0)
    with api.Client("https://cc.example.test/api/v1", "sk-x", http=http) as client:
        assert main._billing_status(client) is None
    assert seen["read"] == api.ADVISORY_READ_TIMEOUT_SECONDS < 30.0

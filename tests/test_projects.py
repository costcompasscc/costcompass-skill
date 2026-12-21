"""Projects in the CLI (doc/design/spend-grouping.md, screen 9).

A card can be in several projects, or none. The default project, Total, is
the one a breakdown or a service reads when several exist and none was
picked. These
drive the real ``api.Client`` over an ``httpx.MockTransport`` so the query
string each command sends is what is asserted, not a fake's arguments.
"""

from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from costcompass import api, config, main, projects, render
from costcompass.refresh import orchestrator

runner = CliRunner()

TOTAL = {"id": "p-tot", "name": "Total", "is_default": True, "mtd": {"USD": 285.17}}
ATLAS = {"id": "p-atl", "name": "Atlas", "is_default": False, "mtd": {"USD": 146.1}}
BEACON = {"id": "p-bea", "name": "Beacon", "is_default": False, "mtd": {"USD": 71.93}}
THREE = [TOTAL, ATLAS, BEACON]

SUMMARY = {
    "mtd": {"USD": 146.1},
    "burn_rate_7day": {"USD": 10.44},
    "forecast": {"USD": 310.0},
    "previous_month": {"USD": 288.4},
    "days_remaining": 17,
    "limit_cards": [],
}
OVER = {
    "provider_id": "openai",
    "display_name": "OpenAI",
    "level": "critical",
    "percent": 109,
}


def _identity(response: httpx.Response) -> httpx.Response:
    response.headers[api.SERVER_IDENTITY_HEADER] = "1"
    return response


class Server:
    """The routes the commands read; records every request."""

    def __init__(self, project_list=None, *, routes=None):
        self.project_list = project_list
        self.routes = routes or {}
        self.seen: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path.removeprefix("/api/v1")
        if path in self.routes:
            reply = self.routes[path]
            return _identity(reply(request) if callable(reply) else reply)
        if path == "/projects":
            if self.project_list is None:
                return _identity(httpx.Response(404))
            return _identity(httpx.Response(200, json=self.project_list))
        body = {
            "/dashboard/summary": SUMMARY,
            "/dashboard/breakdown": [],
            "/dashboard/limit-verdicts": {"limit_cards": []},
            "/providers": [],
            "/account/preferences": {},
            "/billing/status": {"access": {"state": "active"}, "notices": []},
            "/notifications/count": {"unread_count": 0},
        }.get(path)
        if body is None:
            raise AssertionError(path)
        return _identity(httpx.Response(200, json=body))

    def params(self, path: str) -> list[dict[str, str]]:
        return [dict(r.url.params) for r in self.seen if r.url.path.endswith(path)]

    def paths(self) -> list[str]:
        return [r.url.path.removeprefix("/api/v1") for r in self.seen]


@pytest.fixture
def serve(clean_env, monkeypatch):
    monkeypatch.setenv(config.ENV_API_KEY, "sk-x")
    client_type = api.Client

    def install(server: Server) -> Server:
        monkeypatch.setattr(
            api,
            "Client",
            lambda *a, **kw: client_type(
                *a,
                **kw,
                http=httpx.Client(transport=httpx.MockTransport(server.handler)),
            ),
        )
        return server

    return install


def _client(server: Server) -> api.Client:
    return api.Client(
        "https://x/api/v1",
        "sk",
        http=httpx.Client(transport=httpx.MockTransport(server.handler)),
    )


# --- the 409 ----------------------------------------------------------------


def _conflict(body) -> Server:
    return Server(
        [TOTAL],
        routes={"/dashboard/summary": httpx.Response(409, json=body)},
    )


def test_project_required_is_recognised_by_its_code():
    body = {"detail": {"code": "project_required", "message": "SERVER WORDS"}}
    with pytest.raises(api.ProjectRequired) as exc:
        _client(_conflict(body)).summary()
    assert exc.value.status == 409
    assert "Update CostCompass to use projects" in str(exc.value)
    # Only the code is read; the server's own words never reach the user.
    assert "SERVER WORDS" not in str(exc.value)


@pytest.mark.parametrize(
    "body",
    [
        {"detail": {"code": "something_else"}},
        {"detail": "project_required"},
        {"code": "project_required"},
        ["project_required"],
    ],
)
def test_any_other_409_stays_a_plain_failure(body):
    with pytest.raises(api.ApiError) as exc:
        _client(_conflict(body)).summary()
    assert not isinstance(exc.value, api.ProjectRequired)
    assert exc.value.status == 409


def test_a_409_with_no_json_body_stays_a_plain_failure():
    server = Server(
        [TOTAL], routes={"/dashboard/summary": httpx.Response(409, text="nope")}
    )
    with pytest.raises(api.ApiError) as exc:
        _client(server).summary()
    assert not isinstance(exc.value, api.ProjectRequired)


def test_the_vault_conflict_is_unchanged():
    """``PUT /vault``'s 409 is the revision compare-and-set, not a project
    refusal, and keeps its own type."""
    server = Server(routes={"/vault": httpx.Response(409, json={"error": "x"})})
    with pytest.raises(api.VaultRevisionConflict):
        _client(server).put_vault("jwe", 1)


def test_dashboard_reads_send_the_project():
    server = Server([TOTAL])
    client = _client(server)
    client.summary(provider="openai", project="p-atl")
    client.breakdown(project="p-atl")
    client.summary()
    assert server.params("/dashboard/summary") == [
        {"provider": "openai", "project": "p-atl"},
        {},
    ]
    assert server.params("/dashboard/breakdown") == [{"project": "p-atl"}]


# --- resolving a name -----------------------------------------------------


def test_a_name_matches_ignoring_case():
    scope = projects.resolve(_client(Server(THREE)), "  atLAS ")
    assert scope == projects.Scope(project_id="p-atl", default_id="p-tot")


def test_an_unknown_name_lists_the_projects():
    with pytest.raises(projects.ProjectError, match="Total, Atlas, Beacon"):
        projects.resolve(_client(Server(THREE)), "gamma")


def test_one_project_is_sent_by_id():
    assert projects.resolve(_client(Server([TOTAL])), None) == projects.Scope(
        project_id="p-tot", default_id="p-tot"
    )


def test_several_projects_and_no_name_is_the_list():
    scope = projects.resolve(_client(Server(THREE)), None)
    assert scope.project_id is None
    assert scope.listing == THREE


def test_a_server_without_projects_reads_as_before():
    assert projects.resolve(_client(Server(None)), None) == projects.Scope(
        project_id=None
    )


def test_project_on_a_server_without_projects_is_refused():
    with pytest.raises(projects.ProjectError, match="no projects yet"):
        projects.resolve(_client(Server(None)), "atlas")


@pytest.mark.parametrize(
    "rows",
    [
        [],
        {"projects": []},
        [{"id": "p", "name": "A"}],
        [{"id": 1, "name": "A", "mtd": {}}],
    ],
)
def test_a_malformed_list_is_an_incompatible_response(rows):
    with pytest.raises(api.ApiError, match="Incompatible API response"):
        projects.resolve(_client(Server(rows)), None)


# --- mtd --------------------------------------------------------------------


def test_mtd_with_one_project_prints_exactly_what_it_did_before(serve):
    """With only the default project nothing looks different (rule 5): the
    same figure, byte for byte, as against a server with no projects."""
    serve(Server(None))
    legacy = runner.invoke(main.app, ["mtd"])
    serve(Server([TOTAL]))
    now = runner.invoke(main.app, ["mtd"])
    assert now.exit_code == legacy.exit_code == 0
    assert now.stdout == legacy.stdout == "$146.10\n"


def test_mtd_with_one_project_names_it_on_the_summary(serve):
    server = serve(Server([TOTAL]))
    runner.invoke(main.app, ["mtd"])
    assert server.params("/dashboard/summary") == [{"project": "p-tot"}]


def test_mtd_with_several_projects_prints_one_line_each_and_no_sum(serve):
    """Total is a project like the others: its line is its own figure, and
    nothing below adds the lines up."""
    server = serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd"])
    assert result.exit_code == 0, result.output
    assert result.stdout == ("  $285.17  Total\n  $146.10  Atlas\n   $71.93  Beacon\n")
    # One batched list; no summary per project and none across them.
    assert "/dashboard/summary" not in server.paths()


def test_mtd_json_with_several_projects_has_no_sum(serve):
    serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data == {
        "projects": [
            {
                "id": "p-tot",
                "name": "Total",
                "is_default": True,
                "mtd": {"USD": 285.17},
            },
            {
                "id": "p-atl",
                "name": "Atlas",
                "is_default": False,
                "mtd": {"USD": 146.1},
            },
            {
                "id": "p-bea",
                "name": "Beacon",
                "is_default": False,
                "mtd": {"USD": 71.93},
            },
        ],
        "limit_cards": [],
        "notices": [],
        "unread_notifications": 0,
    }
    assert "mtd" not in data


def test_the_project_list_warns_about_limits_in_any_project(serve):
    serve(
        Server(
            THREE,
            routes={
                "/dashboard/limit-verdicts": httpx.Response(
                    200, json={"limit_cards": [OVER]}
                )
            },
        )
    )
    result = runner.invoke(main.app, ["mtd"])
    assert "Spending limits: OpenAI over limit (109%)." in result.stderr


def test_mtd_project_scopes_the_summary_and_keeps_todays_json(serve):
    server = serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd", "--project", "ATLAS", "--json"])
    assert result.exit_code == 0, result.output
    assert server.params("/dashboard/summary") == [{"project": "p-atl"}]
    data = json.loads(result.stdout)
    assert data["mtd"] == {"USD": 146.1}
    assert "projects" not in data


def test_mtd_unknown_project_fails_and_names_the_projects(serve):
    serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd", "--project", "gamma"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Unknown project 'gamma'. Projects: Total, Atlas, Beacon" in result.stderr


@pytest.mark.parametrize("args", [["breakdown"], ["openai"], ["openai", "details"]])
def test_a_scoped_view_with_several_projects_reads_total(serve, args):
    """With several projects and none picked, a breakdown or a service's
    figure reads Total, the default project, not a refusal."""
    server = serve(Server(THREE, routes={"/providers": _cards}))
    result = runner.invoke(main.app, ["mtd", *args])
    assert result.exit_code == 0, result.output
    dashboard = [
        p
        for path in ("/dashboard/summary", "/dashboard/breakdown")
        for p in server.params(path)
    ]
    assert dashboard
    assert all(p["project"] == "p-tot" for p in dashboard)


def test_total_is_found_by_its_flag_not_its_name(serve):
    """Total can be renamed; the default is the row flagged is_default."""
    renamed = [{**ATLAS, "is_default": False}, {**TOTAL, "name": "Everything"}]
    server = serve(Server(renamed))
    result = runner.invoke(main.app, ["mtd", "breakdown"])
    assert result.exit_code == 0, result.output
    assert server.params("/dashboard/breakdown") == [{"project": "p-tot"}]


def test_several_projects_and_no_default_is_an_incompatible_response(serve):
    serve(Server([ATLAS, BEACON]))
    result = runner.invoke(main.app, ["mtd", "breakdown"])
    assert result.exit_code == 1
    assert "Incompatible API response" in result.stderr


def test_breakdown_with_a_project_reads_only_that_project(serve):
    server = serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd", "breakdown", "--project", "beacon"])
    assert result.exit_code == 0, result.output
    assert server.params("/dashboard/breakdown") == [{"project": "p-bea"}]
    assert server.params("/dashboard/summary") == [{"project": "p-bea"}]


def _cards(request):
    return httpx.Response(
        200,
        json=[
            {
                "id": "openai",
                "display_name": "OpenAI",
                "enabled": True,
                "project_ids": ["p-tot", "p-atl"],
            },
            {
                "id": "anthropic",
                "short_name": "Claude",
                "display_name": "Anthropic",
                "enabled": True,
                "project_ids": ["p-tot"],
            },
        ],
    )


def test_a_service_resolves_among_the_projects_cards(serve):
    server = serve(Server(THREE, routes={"/providers": _cards}))
    result = runner.invoke(main.app, ["mtd", "openai", "--project", "atlas"])
    assert result.exit_code == 0, result.output
    assert server.params("/dashboard/summary") == [
        {"provider": "openai", "project": "p-atl"}
    ]


def test_a_card_in_several_projects_is_found_in_each(serve):
    server = serve(Server(THREE, routes={"/providers": _cards}))
    for name in ("total", "atlas"):
        result = runner.invoke(main.app, ["mtd", "openai", "--project", name])
        assert result.exit_code == 0, result.output
    assert server.params("/dashboard/summary") == [
        {"provider": "openai", "project": "p-tot"},
        {"provider": "openai", "project": "p-atl"},
    ]


def test_a_card_in_no_project_is_in_none_of_them(serve):
    """A card in no project counts nowhere, so no project offers it; it is not
    read as the default project's."""

    def cards(request):
        return httpx.Response(
            200,
            json=[{"id": "openai", "display_name": "OpenAI", "project_ids": []}],
        )

    serve(Server(THREE, routes={"/providers": cards}))
    for args in (["openai"], ["openai", "--project", "total"]):
        result = runner.invoke(main.app, ["mtd", *args])
        assert result.exit_code == 1
        assert "Unknown service 'openai'" in result.stderr


@pytest.mark.parametrize("card", [{}, {"project_ids": None}, {"project_ids": "p-tot"}])
def test_a_card_without_a_project_list_is_an_incompatible_response(serve, card):
    def cards(request):
        return httpx.Response(
            200, json=[{"id": "openai", "display_name": "OpenAI", **card}]
        )

    serve(Server(THREE, routes={"/providers": cards}))
    result = runner.invoke(main.app, ["mtd", "openai"])
    assert result.exit_code == 1
    assert "Incompatible API response" in result.stderr


def test_a_service_in_another_project_is_unknown_here(serve):
    serve(Server(THREE, routes={"/providers": _cards}))
    result = runner.invoke(main.app, ["mtd", "claude", "--project", "atlas"])
    assert result.exit_code == 1
    assert "Unknown service 'claude'" in result.stderr
    assert "anthropic" not in result.stderr  # only Atlas's cards are offered


# --- refresh ------------------------------------------------------------------


@pytest.fixture
def refresh(serve, monkeypatch):
    monkeypatch.setattr(main, "_read_vault_password", lambda: "pw")
    runs = []

    def fake_run(cfg, key, service, password, **kw):
        runs.append(service)
        return orchestrator.RefreshResult(
            outcomes=[orchestrator.EntryOutcome("openai", "", "success")],
            scoped_provider="openai" if service else None,
        )

    monkeypatch.setattr(main.orchestrator, "run", fake_run)
    return runs


def test_refresh_ends_on_one_line_per_project(serve, refresh):
    serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 0, result.output
    assert result.stdout.endswith(
        "Month-to-date:\n  $285.17  Total\n  $146.10  Atlas\n   $71.93  Beacon\n"
    )


def test_refresh_json_with_several_projects(serve, refresh):
    serve(Server(THREE))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", "--json"])
    data = json.loads(result.stdout)
    assert [p["name"] for p in data["projects"]] == ["Total", "Atlas", "Beacon"]
    assert "mtd" not in data


def test_a_service_refresh_with_several_projects_ends_on_total(serve, refresh):
    server = serve(Server(THREE, routes={"/providers": _cards}))
    result = runner.invoke(main.app, ["mtd", "openai", "refresh", "--vault"])
    assert result.exit_code == 0, result.output
    assert server.params("/dashboard/summary") == [
        {"provider": "openai", "project": "p-tot"}
    ]
    assert result.stdout.endswith("\nMonth-to-date: $146.10\n")


def test_a_service_refresh_outside_total_is_refused_before_it_runs(serve, refresh):
    def cards(request):
        return httpx.Response(
            200,
            json=[{"id": "openai", "display_name": "OpenAI", "project_ids": ["p-atl"]}],
        )

    serve(Server(THREE, routes={"/providers": cards}))
    result = runner.invoke(main.app, ["mtd", "openai", "refresh", "--vault"])
    assert result.exit_code == 1
    assert "Unknown service 'openai'" in result.stderr
    assert refresh == []


def test_refresh_with_a_project_ends_on_that_project(serve, refresh):
    server = serve(Server(THREE, routes={"/providers": _cards}))
    result = runner.invoke(
        main.app, ["mtd", "openai", "refresh", "--vault", "--project", "atlas"]
    )
    assert result.exit_code == 0, result.output
    assert server.params("/dashboard/summary") == [
        {"provider": "openai", "project": "p-atl"}
    ]
    assert result.stdout.endswith("\nMonth-to-date: $146.10\n")


def test_refresh_with_one_project_ends_as_it_did_before(serve, refresh):
    server = serve(Server([TOTAL]))
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", "--json"])
    assert server.params("/dashboard/summary") == [{"project": "p-tot"}]
    assert json.loads(result.stdout)["mtd"] == {"USD": 146.1}


def test_an_unknown_project_is_refused_before_the_refresh_runs(serve, refresh):
    serve(Server(THREE))
    result = runner.invoke(
        main.app, ["mtd", "refresh", "--vault", "--project", "gamma"]
    )
    assert result.exit_code == 1
    assert refresh == []  # nothing was refreshed


def test_a_service_refresh_outside_the_project_is_refused_before_it_runs(
    serve, refresh
):
    serve(Server(THREE, routes={"/providers": _cards}))
    result = runner.invoke(
        main.app, ["mtd", "claude", "refresh", "--vault", "--project", "atlas"]
    )
    assert result.exit_code == 1
    assert "Unknown service 'claude'" in result.stderr
    assert "anthropic" not in result.stderr  # only Atlas's cards are offered
    assert refresh == []  # nothing was refreshed


@pytest.mark.parametrize("as_json", [False, True])
def test_a_failed_closing_read_does_not_fail_the_refresh(serve, refresh, as_json):
    """The refresh saved its data; only the figures after it failed. The
    refresh decides the outcome, so it exits 0 and says the figures are
    missing rather than reporting a failed run."""
    serve(
        Server(
            [TOTAL],
            routes={"/dashboard/summary": httpx.Response(500, json={})},
        )
    )
    result = runner.invoke(
        main.app, ["mtd", "refresh", "--vault", *(["--json"] if as_json else [])]
    )
    assert result.exit_code == 0, result.output
    if as_json:
        data = json.loads(result.stdout)
        assert data["mtd"] is None
        assert "(500)" in data["mtd_error"]
        assert data["providers"][0]["state"] == "success"
    else:
        assert "Month-to-date" not in result.stdout
        assert "couldn't be loaded" in result.stderr
        assert "Run: costcompass mtd" in result.stderr


def test_a_project_refusal_after_the_refresh_is_a_note_too(serve, refresh):
    serve(
        Server(
            [TOTAL],
            routes={
                "/dashboard/summary": httpx.Response(
                    409, json={"detail": {"code": "project_required"}}
                )
            },
        )
    )
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault"])
    assert result.exit_code == 0
    assert "Update CostCompass to use projects" in result.stderr


def test_refresh_reads_limits_from_the_account_wide_route(serve, refresh):
    server = serve(
        Server(
            THREE,
            routes={
                "/dashboard/limit-verdicts": httpx.Response(
                    200, json={"limit_cards": [OVER]}
                )
            },
        )
    )
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", "--json"])
    assert json.loads(result.stdout)["limit_cards"] == [OVER]
    # No unscoped summary: with several projects it would be refused.
    assert server.params("/dashboard/summary") == []


def test_refresh_limits_fall_back_to_the_summary_on_an_older_server(serve, refresh):
    serve(
        Server(
            None,
            routes={
                "/dashboard/limit-verdicts": httpx.Response(404),
                "/dashboard/summary": httpx.Response(
                    200, json={**SUMMARY, "limit_cards": [OVER]}
                ),
            },
        )
    )
    result = runner.invoke(main.app, ["mtd", "refresh", "--vault", "--json"])
    assert json.loads(result.stdout)["limit_cards"] == [OVER]


# --- render -----------------------------------------------------------------


def test_format_projects_aligns_and_keeps_currencies_apart():
    text = render.format_projects(
        [
            {"name": "Total", "mtd": {"USD": 5.0, "EUR": 2.0}},
            {"name": "Atlas", "mtd": {}},
        ],
        primary_currency="USD",
    )
    lines = text.split("\n")
    assert lines[0] == "  $5.00 + €2.00  Total"
    assert lines[1] == "          $0.00  Atlas"


def test_format_projects_cleans_project_names():
    text = render.format_projects([{"name": "Evil\x1b[31m", "mtd": {"USD": 1.0}}])
    assert "\x1b" not in text

"""Typer entry point: `costcompass mtd ...`, `costcompass notifications` and
`costcompass auth ...`."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import typer

from . import DISTRIBUTION, api, build_id, config, render, secrets, services
from . import currency_totals as ct
from . import projects as projects_mod
from . import vault as vault_mod
from .refresh import orchestrator

REFRESH = "refresh"
DETAILS = "details"
BREAKDOWN = "breakdown"

# `no_args_is_help` is deliberately absent: it is incompatible with the root
# callback that carries --version. Click treats a group that has a callback and
# no subcommand as a usage error, so the pair turns a bare `costcompass` into
# exit 2 — help on stdout either way, but a failure to anything reading the
# status. `root` below reproduces the same behaviour with exit 0.
app = typer.Typer(
    help="CostCompass — month-to-date spend from your terminal.",
    epilog=(
        "Exit codes: 0 success; 1 any failure; 2 usage error; "
        "3 refresh paused for billing (stderr names the billing settings page)."
    ),
    add_completion=False,
)
auth_app = typer.Typer(help="Manage the stored API key and server URL.")
app.add_typer(auth_app, name="auth")


def _version_line() -> str:
    return f"{DISTRIBUTION} {build_id()}"


def _print_version(value: bool) -> None:
    """Eager --version callback: print and exit before any command runs."""
    if value:
        typer.echo(_version_line())
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_print_version,
        is_eager=True,
        help="Show the version and the commit it was built from, then exit.",
    ),
) -> None:
    """CostCompass — month-to-date spend from your terminal."""
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit()


@dataclass
class Action:
    kind: str  # "total" | "service" | "details" | "refresh"
    service: str | None  # raw service name (None = portfolio / refresh-all)


def plan_action(service: str | None, action: str | None, vault: bool) -> Action:
    """Pure arg interpretation; raises ValueError on misuse."""
    is_refresh = (service == REFRESH and action is None) or (action == REFRESH)
    is_breakdown = service == BREAKDOWN and action is None
    if action is not None and action not in (DETAILS, REFRESH):
        raise ValueError(f"Unknown action '{action}'. Use 'details' or 'refresh'.")
    if service == REFRESH and action is not None:
        raise ValueError("Usage: costcompass mtd refresh  (no extra argument).")
    if service == BREAKDOWN and action is not None:
        raise ValueError("Usage: costcompass mtd breakdown  (no extra argument).")
    if is_refresh and not vault:
        raise ValueError("refresh requires --vault to unlock provider credentials.")
    if vault and not is_refresh:
        raise ValueError("--vault is only valid with a refresh action.")
    if is_refresh:
        return Action("refresh", None if service == REFRESH else service)
    if is_breakdown:
        return Action("breakdown", None)
    if service is None:
        return Action("total", None)
    if action == DETAILS:
        return Action("details", service)
    return Action("service", service)


#: Exit code for a refresh the App Server refused for billing (HTTP 402).
#: 1 is every other failure and 2 is a usage error; 3 is the lowest free code.
EXIT_BILLING_PAUSED = 3


def _fail(message: str | list[str], code: int = 1) -> None:
    # Single error-output sink: exception messages can embed server- or
    # provider-sourced text, so strip terminal control sequences before they
    # reach the user's terminal. Cleaning also deletes line breaks, so text that
    # needs several lines comes as a list.
    for line in [message] if isinstance(message, str) else message:
        typer.echo(render.safe_text(line), err=True)
    raise typer.Exit(code)


def _fail_with(exc: Exception) -> None:
    """``_fail`` for a caught exception, with the exit code it maps to."""
    _fail(str(exc), EXIT_BILLING_PAUSED if isinstance(exc, api.BillingPaused) else 1)


def _stdin_isatty() -> bool:
    """Seam for tests; CliRunner's fake stdin is never a TTY."""
    return sys.stdin.isatty()


def _prompt_secret(label: str) -> str:
    """Hidden prompt for a secret that is about to be *stored*.

    Refuses outright without a TTY: click's hidden prompt falls back to
    ``getpass``, which on a pipe reads stdin with echo (plus a warning) rather
    than aborting — and a secret-storing command must never take its input
    where it could be echoed or logged. The refresh path is different on
    purpose: ``_read_vault_password`` accepts piped stdin because it only
    *uses* the password, and piping is how a script supplies it.
    """
    if not _stdin_isatty():
        _fail(
            f"{label} must be typed at a hidden interactive prompt — run this "
            "command in a real terminal window. (To go env-var instead, see "
            "`costcompass auth status`.)"
        )
    return typer.prompt(label, hide_input=True)


def _read_vault_password() -> str:
    """Obtain the vault password without ever reading it from argv.

    Credential store, then the environment, then the config file (see
    ``config.resolve_vault_password``); an interactive terminal is asked last.
    """
    resolved = config.resolve_vault_password()
    if resolved.value:
        return resolved.value
    if not sys.stdin.isatty():
        line = sys.stdin.readline()
        if not line:
            _fail("No vault password supplied on stdin.")
        return line.rstrip("\n")
    return typer.prompt("Vault password", hide_input=True)


def _models_for(
    breakdown: list[dict[str, Any]], provider_id: str
) -> list[dict[str, Any]]:
    """Merge per-model rows across every instance of a provider."""
    models: list[dict[str, Any]] = []
    for entry in breakdown:
        if entry.get("provider_id") == provider_id:
            models.extend(entry.get("model_breakdown") or [])
    return models


def _json_text(data: Any) -> str:
    """*data* as strict JSON — the one encoder every JSON output uses.

    ``json.dumps`` defaults to ``allow_nan=True``, which writes the bare
    ``NaN``/``Infinity``/``-Infinity`` literals. Those are not JSON, and this
    CLI is the one place that can notice: it *accepts* them off the wire
    (``json.loads`` is lenient where ``JSON.parse`` is not) and passes whole
    server documents through under ``--json``, so without this it could hand a
    caller a document no strict parser will read. ``httpx`` encodes its own
    replies with ``allow_nan=False``, which is why a synthetic reply in a test
    has to be raw bytes to reproduce this.

    A document that cannot be encoded is an incompatible response rather than a
    traceback, so the failure leaves as the ``ApiError`` the command layer
    already prints and exits 1 on.
    """
    try:
        return json.dumps(data, indent=2, allow_nan=False)
    except ValueError as error:
        raise api.ApiError(
            "Incompatible API response: it carries a number JSON cannot "
            "represent (NaN or infinity). Update the CostCompass CLI/plugin "
            "and try again."
        ) from error


def _with_notices(
    data: dict[str, Any], status: Any, unread: int | None
) -> dict[str, Any]:
    """*data* plus the billing notices and unread count a script would
    otherwise never see. ``unread_notifications`` is None when the count
    could not be read, so a script can tell "none" from "could not ask"."""
    return {
        **data,
        "notices": render.billing_notices(status),
        "unread_notifications": unread,
    }


def _emit(
    as_json: bool,
    data: dict[str, Any],
    text: str,
    status: Any,
    note: str | None,
    unread: int | None,
) -> None:
    """Print machine JSON or the human text, depending on ``--json``.

    ``note`` is an advisory line that goes to stderr, so ``costcompass mtd |
    pbcopy`` still yields just the figure; the unread-notifications hint
    follows it there. Suppressed under ``--json``: a hint on either stream
    would contaminate output something is parsing. Billing notices and the
    unread count reach a parser inside the document instead.
    """
    typer.echo(_json_text(_with_notices(data, status, unread)) if as_json else text)
    notes = "\n".join(n for n in (note, render.unread_note(unread)) if n)
    if notes and not as_json:
        typer.echo(notes, err=True)


def _subscription_cards(breakdown: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Standalone (non-provider) cards from the breakdown, normalized so the
    resolver can match them — it keys on ``id``, breakdown rows carry
    ``provider_id``."""
    return [
        {**c, "id": c.get("provider_id")}
        for c in breakdown
        if (c.get("kind") or "provider") != "provider"
    ]


def _card_payload(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider_id": card.get("provider_id"),
        "display_name": card.get("display_name"),
        "kind": card.get("kind") or "provider",
        "instance_key": card.get("instance_key", ""),
        # Per currency, never a scalar: one card can hold money in two (§7.2).
        # Validated, so a malformed row fails loud rather than printing $0.
        "totals": api.required_totals(card, "totals"),
        # What the card used in native units ("25 credits"); None when the
        # server could not name one usage for it.
        "usage_display": card.get("usage_display"),
    }


def _breakdown_payload(
    cards: list[dict[str, Any]], primary_currency: str | None = None
) -> dict[str, Any]:
    validated = [api.required_totals(card, "totals") for card in cards]
    total: ct.CurrencyTotals = {}
    for totals in validated:
        total = ct.merge(total, totals)
    # Sort the CARDS by their per-currency totals — `compare` reads a totals
    # map, so handing it the card dict would compare display names.
    totals_key = ct.comparator(primary_currency)
    ordered = sorted(
        cards, key=lambda card: totals_key(api.required_totals(card, "totals"))
    )
    return {
        "totals": {code: round(value, 4) for code, value in total.items()},
        "cards": [_card_payload(c) for c in ordered],
    }


def _reader_preferences(client: api.Client) -> dict[str, Any]:
    """``display_locale`` / ``primary_currency`` / ``timezone``, or empty on any failure.

    Display policy only: a CLI that cannot read them must still print the
    figures, so this degrades to the product defaults rather than failing the
    command.
    """
    try:
        return client.preferences()
    except api.ApiError:
        return {}


def _billing_status(client: api.Client) -> Any:
    """``GET /billing/status``, or None on any failure.

    Advisory, like the preferences above: a CLI that cannot read it, including
    against a server with no such route, must still print the figures.
    """
    try:
        return client.billing_status()
    except api.ApiError:
        return None


def _unread_count(client: api.Client) -> int | None:
    """``GET /notifications/count``, or None on any failure.

    Advisory like the billing status: ``mtd`` must still print the figures
    when the count cannot be read, including against a server with no inbox.
    """
    try:
        reply = client.unread_notification_count()
    except api.ApiError:
        return None
    count = reply.get("unread_count") if isinstance(reply, dict) else None
    return count if type(count) is int else None


def _fresh_billing_status(cfg: config.Config, key: str) -> Any:
    """``_billing_status`` for the refresh path, which holds no open client."""
    with api.Client(cfg.api_url, key) as client:
        return _billing_status(client)


def _limit_cards(client: api.Client) -> list[Any] | None:
    """Every card near or over its limit, whatever its project, or None.

    Advisory like the billing status: a figure must not fail because this read
    did. Read from ``GET /dashboard/limit-verdicts``, which is account-wide
    and carries no totals, so it can't add projects together. A server older
    than that route has no projects either, so its one summary covers the
    account.
    """
    try:
        reply = client.limit_verdicts()
        if reply is None:
            reply = client.summary()
    except api.ApiError:
        return None
    cards = reply.get("limit_cards") if isinstance(reply, dict) else None
    return cards if isinstance(cards, list) else None


@dataclass
class Closing:
    """A refresh's closing figures: the ``--json`` fields, the human text,
    and, when they couldn't be read, the stderr note saying so (then the text
    is empty and ``mtd`` is null)."""

    data: dict[str, Any]
    text: str
    note: str | None = None


def _closing_unavailable(exc: Exception) -> Closing:
    """A refresh that saved its data and only failed to read its closing
    figures. The refresh decides the outcome, so this is a note and exit 0,
    not a failed run. The reason is this client's own message (an
    incompatible response, a status), never a reply body."""
    return Closing(
        # The reason rides in the document too: a script reads only stdout,
        # and the stderr note is withheld under --json.
        {"mtd": None, "mtd_error": str(exc)},
        "",
        f"Refresh done, but its month-to-date figures couldn't be loaded: {exc} "
        "Run: costcompass mtd",
    )


def _closing_figures(
    client: api.Client,
    project: str | None,
    scoped_provider: str | None,
    preferences: dict[str, Any],
) -> Closing:
    """The figures a refresh ends on, the same way ``mtd`` shows them: one
    line per project, or one project (with ``--project``, or when the account
    has only one).

    A refresh of one service ends on that service's figure within the project,
    which is Total when there are several and none was picked, as
    ``mtd <service>`` reads it.
    """
    locale = render.locale_of(preferences)
    primary = render.primary_currency_of(preferences)
    try:
        scope = projects_mod.resolve(client, project)
        if scope.listing is not None and scoped_provider is None:
            return Closing(
                projects_mod.payload(scope.listing),
                "\nMonth-to-date:\n"
                + render.format_projects(
                    scope.listing, locale=locale, primary_currency=primary
                ),
            )
        summary = client.summary(
            provider=scoped_provider, project=projects_mod.one(scope)
        )
        mtd = api.required_totals(summary, "mtd")
    except (api.ApiError, projects_mod.ProjectError) as exc:
        return _closing_unavailable(exc)
    return Closing(
        {"mtd": mtd},
        "\nMonth-to-date: "
        + render.format_amount({"mtd": mtd}, locale=locale, primary_currency=primary),
    )


def _after_refresh(
    cfg: config.Config, key: str, project: str | None, scoped_provider: str | None
) -> tuple[Closing, Any, list[Any] | None, int | None]:
    """Closing figures, billing status, limit cards and unread count for the
    refresh path, in one client. Read after the run, because a refresh is what
    moves the figures and raises a limit or a needs-you item."""
    with api.Client(cfg.api_url, key) as client:
        preferences = _reader_preferences(client)
        return (
            _closing_figures(client, project, scoped_provider, preferences),
            _billing_status(client),
            _limit_cards(client),
            _unread_count(client),
        )


def _check_project(
    cfg: config.Config, key: str, project: str | None, service: str | None
) -> None:
    """Refuse an unknown ``--project``, or a service that has no card in the
    project its figures come from, before a refresh starts, not after.

    The run itself still refreshes the service's cards in every project (a
    refresh always brings every card up to date); the project (``--project``,
    else Total) picks the figures it ends on, so a service that isn't in it
    would end on a quiet $0 for it instead of the "Unknown service" ``mtd``
    gives."""
    if project is None and service is None:
        return
    with api.Client(cfg.api_url, key) as client:
        scope = projects_mod.resolve(client, project)
        if service is not None:
            services.resolve(
                service,
                projects_mod.cards_in(projects_mod.one(scope), client.providers()),
            )


def _paused_lines(exc: api.BillingPaused, status: Any) -> list[str]:
    """Why the server refused the run, from the status (never the 402's body).

    Falls back to the fixed line when the status cannot explain the refusal: it
    failed, or it no longer says closed.
    """
    lines = render.billing_lines(status) if render.refresh_paused(status) else []
    return lines or [str(exc)]


def _refresh_payload(
    result: orchestrator.RefreshResult, closing: Closing
) -> dict[str, Any]:
    """JSON shape for a refresh: the closing figures plus a per-card outcome
    list. The figures follow ``mtd --json``: ``mtd`` for one project,
    ``projects`` for several. ``mtd`` is null when they couldn't be read."""
    return {
        **closing.data,
        "providers": [
            {
                "provider_id": o.provider_id,
                "instance_key": o.instance_key,
                "instance_label": o.instance_label,
                "state": o.state,
                "events_ingested": o.events_ingested,
                "error_message": o.error_message,
            }
            for o in result.outcomes
        ],
    }


@app.command()
def mtd(
    service: Optional[str] = typer.Argument(
        None, help="Service name (e.g. claude) or 'refresh' to refresh all."
    ),
    action: Optional[str] = typer.Argument(
        None, help="'details' or 'refresh' for the given service."
    ),
    vault: bool = typer.Option(
        False,
        "--vault",
        help="Unlock the vault for a refresh (prompts; never pass the password on the command line).",
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        help="Suppress the in-progress '.' ticker during a refresh.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON (implies --quiet).",
    ),
    project: Optional[str] = typer.Option(
        None,
        "--project",
        help="Show one project, by name (any case). Without it, an account with "
        "several projects shows one line per project, and a breakdown or a "
        "service reads Total.",
    ),
) -> None:
    """Show month-to-date spend, or refresh provider usage."""
    try:
        act = plan_action(service, action, vault)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    # JSON output must stay clean machine-readable, so it forces --quiet.
    quiet = quiet or as_json

    cfg = config.load()
    try:
        key = cfg.require_key()
    except config.ConfigError as exc:
        _fail_with(exc)

    if act.kind == "refresh":
        password = _read_vault_password()
        # Only tick on an interactive terminal — dots would pollute a pipe/file.
        progress = not quiet and sys.stdout.isatty()
        try:
            _check_project(cfg, key, project, act.service)
            result = orchestrator.run(
                cfg,
                key,
                act.service,
                password,
                echo=(lambda *_: None) if as_json else typer.echo,
                progress=progress,
            )
            closing, status, limit_cards, unread = _after_refresh(
                cfg, key, project, result.scoped_provider
            )
            # Inside the same handler as the run itself: `_json_text` refuses a
            # document it cannot encode with an ApiError, and that belongs on
            # the same err/no-stdout path as a failed run.
            if as_json:
                payload = _refresh_payload(result, closing)
                if limit_cards is not None:
                    payload["limit_cards"] = limit_cards
                typer.echo(_json_text(_with_notices(payload, status, unread)))
            else:
                if closing.text:
                    typer.echo(closing.text)
                limits = render.limit_note({"limit_cards": limit_cards or []})
                note = "\n".join(
                    n
                    for n in (
                        closing.note,
                        render.billing_note(status),
                        limits,
                        render.unread_note(unread),
                    )
                    if n
                )
                if note:
                    typer.echo(note, err=True)
        except api.BillingPaused as exc:
            _fail(
                _paused_lines(exc, _fresh_billing_status(cfg, key)), EXIT_BILLING_PAUSED
            )
        except (
            api.ApiError,
            services.ResolveError,
            projects_mod.ProjectError,
            orchestrator.RefreshError,
        ) as exc:
            _fail_with(exc)
        return

    try:
        with api.Client(cfg.api_url, key) as client:
            preferences = _reader_preferences(client)
            status = _billing_status(client)
            unread = _unread_count(client)
            locale = render.locale_of(preferences)
            primary = render.primary_currency_of(preferences)
            scope = projects_mod.resolve(client, project)
            if scope.listing is not None and act.kind == "total":
                # Two or more projects and none picked: each project's own
                # figure, Total among them, and no sum of the lines. Freshness is a fact about
                # one project's cards, so there is no staleness line here;
                # limits come from the account-wide read.
                limit_cards = _limit_cards(client)
                listing = projects_mod.payload(scope.listing)
                if limit_cards is not None:
                    listing["limit_cards"] = limit_cards
                _emit(
                    as_json,
                    listing,
                    render.format_projects(
                        scope.listing, locale=locale, primary_currency=primary
                    ),
                    status,
                    "\n".join(
                        n
                        for n in (
                            render.billing_note(status),
                            render.limit_note({"limit_cards": limit_cards or []}),
                        )
                        if n
                    )
                    or None,
                    unread,
                )
                return
            project_id = projects_mod.one(scope)
            if act.kind == "breakdown":
                cards = client.breakdown(project=project_id)
                # The breakdown payload is a bare list with nowhere to carry
                # scope-level facts, so the freshness of these figures comes
                # from the summary. Human output only — the emitted JSON stays
                # the card list it has always been.
                note = (
                    None
                    if as_json
                    else render.spend_note(client.summary(project=project_id), status)
                )
                _emit(
                    as_json,
                    _breakdown_payload(cards, primary),
                    render.format_breakdown(
                        cards, locale=locale, primary_currency=primary
                    ),
                    status,
                    note,
                    unread,
                )
                return
            if act.kind == "total":
                summary = client.summary(project=project_id)
                _emit(
                    as_json,
                    summary,
                    render.format_amount(
                        summary, locale=locale, primary_currency=primary
                    ),
                    status,
                    render.spend_note(summary, status),
                    unread,
                )
                return

            providers = projects_mod.cards_in(project_id, client.providers())
            prov = services.match(act.service, providers)
            if prov is not None:
                provider_id = prov["id"]
                summary = client.summary(provider=provider_id, project=project_id)
                if act.kind == "service":
                    _emit(
                        as_json,
                        summary,
                        render.format_amount(
                            summary, locale=locale, primary_currency=primary
                        ),
                        status,
                        render.spend_note(summary, status),
                        unread,
                    )
                else:
                    models = _models_for(
                        client.breakdown(project=project_id), provider_id
                    )
                    label = prov.get("display_name") or provider_id
                    payload = {
                        "provider_id": provider_id,
                        "display_name": label,
                        "summary": summary,
                        "models": models,
                    }
                    _emit(
                        as_json,
                        payload,
                        render.format_details(
                            label,
                            summary,
                            models,
                            locale=locale,
                            primary_currency=primary,
                            time_zone=preferences.get("timezone"),
                        ),
                        status,
                        render.spend_note(summary, status),
                        unread,
                    )
                return

            # Not a metered provider — fall back to a standalone subscription
            # card (e.g. Higgsfield), which lives only in the breakdown.
            subs = _subscription_cards(client.breakdown(project=project_id))
            sub = services.match(act.service, subs)
            if sub is None:
                raise services.ResolveError(
                    f"Unknown service '{act.service}'. "
                    f"Available: {services.available_names(providers, subs)}"
                )
            totals = api.required_totals(sub, "totals")
            label = sub.get("display_name") or act.service
            text = (
                render.format_amount(
                    {"mtd": totals}, locale=locale, primary_currency=primary
                )
                if act.kind == "service"
                else render.format_subscription(
                    label, totals, locale=locale, primary_currency=primary
                )
            )
            # No freshness note: a standalone subscription is a declared plan,
            # not a fetched card, so nothing about it goes stale. The dashboard
            # withholds the notice on a selected subscription for the same
            # reason.
            _emit(
                as_json,
                _card_payload(sub),
                text,
                status,
                render.billing_note(status),
                unread,
            )
    except (api.ApiError, services.ResolveError, projects_mod.ProjectError) as exc:
        _fail_with(exc)


#: ``POST /notifications/read`` takes at most this many ids per call
#: (``MarkReadIn`` in the server's schemas/notifications.py).
MARK_READ_BATCH = 200


def _inbox_items(inbox: Any) -> list[dict[str, Any]]:
    """The items of a ``GET /notifications`` reply; a reply with no item list
    is an incompatible response rather than an empty inbox."""
    items = inbox.get("items") if isinstance(inbox, dict) else None
    if not isinstance(items, list):
        raise api.ApiError(
            "Incompatible API response: the notifications reply has no item "
            "list. Update the CostCompass CLI/plugin and try again."
        )
    return [item for item in items if isinstance(item, dict)]


def _mark_all_read(client: api.Client, unread: list[dict[str, Any]]) -> int:
    """Mark read every unread item listed, by its id, and return how many the
    server marked.

    Sends exactly the ids just listed, never a blanket "everything": an id
    names the version of the item it was listed at, so an item raised after
    this listing stays unread (doc/design/notifications.md §5.3).
    """
    ids = [item["id"] for item in unread if isinstance(item.get("id"), str)]
    marked = 0
    for start in range(0, len(ids), MARK_READ_BATCH):
        reply = client.mark_notifications_read(ids[start : start + MARK_READ_BATCH])
        count = reply.get("marked") if isinstance(reply, dict) else None
        marked += count if type(count) is int else 0
    return marked


def _format_inbox(client: api.Client, items: list[dict[str, Any]]) -> str:
    """*items* as the inbox text, ages in the reader's saved zone."""
    preferences = _reader_preferences(client)
    return render.format_notifications(
        items, time_zone=preferences.get("timezone"), now=datetime.now(timezone.utc)
    )


@app.command()
def notifications(
    read_all: bool = typer.Option(
        False, "--read-all", help="Mark every unread notification read."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """List your notifications, unread first, or mark them all read."""
    cfg = config.load()
    try:
        key = cfg.require_key()
    except config.ConfigError as exc:
        _fail_with(exc)
    try:
        with api.Client(cfg.api_url, key) as client:
            inbox = client.notifications()
            items = _inbox_items(inbox)
            if read_all:
                # The web marks only what is on screen; a terminal has no
                # screen until this prints, so the items marked are printed
                # with the count and nothing is marked read unseen.
                unread = [i for i in items if i.get("read_at") is None]
                marked = _mark_all_read(client, unread)
                if as_json:
                    typer.echo(_json_text({"marked": marked, "items": unread}))
                    return
                if unread:
                    typer.echo(_format_inbox(client, unread))
                    typer.echo("")
                typer.echo(render.marked_read_line(marked))
                return
            if as_json:
                typer.echo(_json_text(inbox))
                return
            typer.echo(_format_inbox(client, items))
    except api.ApiError as exc:
        _fail_with(exc)


def _verify_key(api_url: str, key: str) -> dict:
    """Check a key against the server, returning its identity payload.

    Exits with the server's rejection message if the key is not accepted.
    """
    try:
        with api.Client(api_url, key) as client:
            return client.me()
    except api.ApiError as exc:
        _fail_with(exc)
        raise  # unreachable; _fail raises. Keeps the return type honest.


def _identity(me: dict) -> str:
    return str(me.get("email") or me.get("id") or "(unknown)")


def _store_secret(item: secrets.SecretItem, value: str) -> None:
    """Put a *already verified* secret into the OS credential store."""
    store = secrets.store()
    if not store.available:
        _fail(
            "No OS credential store is available on this machine. Set "
            f"{config.ENV_API_KEY} / {config.ENV_VAULT_PASSWORD} instead — see "
            "`costcompass auth status`."
        )
    try:
        store.write(item, value)
    except secrets.SecretsUnavailable as exc:
        _fail_with(exc)


@auth_app.command("login")
def auth_login(
    url: Optional[str] = typer.Option(
        None, "--url", help="Server base URL (defaults to the built-in/production URL)."
    ),
) -> None:
    """Verify an API key and store it in the OS credential store."""
    key = _prompt_secret("API key")
    # Verify BEFORE storing, against the server the key will actually be used
    # against. A secret that does not work is a secret that was mistyped, and
    # storing it only hides the mistake until later.
    me = _verify_key(url or config.resolve_api_url(), key)
    _store_secret(secrets.SecretItem.API_KEY, key)
    if url:
        config.save_api_url(url)
    typer.echo(
        f"Stored the API key for {render.safe_text(_identity(me))} "
        "in your OS credential store."
    )


@auth_app.command("vault")
def auth_vault() -> None:
    """Verify the vault password and store it in the OS credential store."""
    cfg = config.load()
    try:
        key = cfg.require_key()
    except config.ConfigError as exc:
        _fail_with(exc)
    password = _prompt_secret("Vault password")
    # Prove it actually decrypts the vault before storing it. This is the check
    # whose absence let a mistyped secret be persisted and reported as success.
    try:
        with api.Client(cfg.api_url, key) as client:
            vault_mod.fetch_and_decrypt(client, password)
    except (api.ApiError, vault_mod.VaultError) as exc:
        _fail_with(exc)
    _store_secret(secrets.SecretItem.VAULT_PASSWORD, password)
    typer.echo("Stored the vault password in your OS credential store.")


def _auth_report() -> dict[str, Any]:
    """What is configured, where it came from, and whether it actually works."""
    cfg = config.load()
    report: dict[str, Any] = {
        "server": cfg.api_url,
        "api_key": {"source": cfg.api_key_source, "valid": False},
        "vault": {"source": None, "unlocks": None},
        "identity": None,
    }
    if cfg.api_key:
        try:
            with api.Client(cfg.api_url, cfg.api_key) as client:
                report["identity"] = _identity(client.me())
            report["api_key"]["valid"] = True
        except api.ApiError:
            pass

    pw = config.resolve_vault_password()
    report["vault"]["source"] = pw.source
    # Only meaningful with a working key — the vault blob is fetched with it.
    if report["api_key"]["valid"] and pw.value:
        try:
            with api.Client(cfg.api_url, cfg.api_key) as client:
                vault_mod.fetch_and_decrypt(client, pw.value)
            report["vault"]["unlocks"] = True
        except (api.ApiError, vault_mod.VaultError):
            report["vault"]["unlocks"] = False

    # Derived here, once, so callers (notably the skill) never re-derive
    # "am I able to do this?" from the parts and drift.
    report["ready"] = {
        "spend": report["api_key"]["valid"],
        "refresh": report["api_key"]["valid"] and report["vault"]["unlocks"] is True,
    }
    return report


def _source_label(source: str | None) -> str:
    return {
        config.SOURCE_STORE: "OS credential store",
        config.SOURCE_ENV: "environment variable",
        config.SOURCE_FILE: "config file (plaintext)",
    }.get(source or "", "not configured")


@auth_app.command("status")
def auth_status(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Report whether the API key and vault password are usable."""
    report = _auth_report()
    if as_json:
        try:
            typer.echo(_json_text(report))
        except api.ApiError as exc:
            _fail_with(exc)
        raise typer.Exit(0 if report["ready"]["spend"] else 1)

    typer.echo(f"Server: {report['server']}")
    key = report["api_key"]
    if key["valid"]:
        typer.echo(
            f"API key: {_source_label(key['source'])} — "
            f"authenticated as {render.safe_text(str(report['identity']))}"
        )
    elif key["source"]:
        typer.echo(f"API key: {_source_label(key['source'])} — rejected by the server")
    else:
        typer.echo("API key: not configured")

    vault = report["vault"]
    if vault["unlocks"] is True:
        typer.echo(
            f"Vault password: {_source_label(vault['source'])} — unlocks the vault"
        )
    elif vault["unlocks"] is False:
        typer.echo(
            f"Vault password: {_source_label(vault['source'])} — does NOT unlock the vault"
        )
    elif vault["source"]:
        typer.echo(
            f"Vault password: {_source_label(vault['source'])} — unchecked (needs a valid API key)"
        )
    else:
        typer.echo("Vault password: not configured")

    raise typer.Exit(0 if report["ready"]["spend"] else 1)


@app.command()
def version() -> None:
    """Show the version and the commit this build was made from."""
    typer.echo(_version_line())


def main() -> None:
    app()


if __name__ == "__main__":
    main()

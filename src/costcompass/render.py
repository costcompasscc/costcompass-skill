"""Plain-text rendering for the CLI (no rich dependency).

Functions return strings so they are trivially unit-testable; the
command layer is responsible for printing them.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from . import currency_totals as ct
from .api import ApiError, required_totals
from .currency_format import MoneyValueError, format_money, known_locales

#: The rendering a reader gets before they have chosen a locale (design §6.2).
#: The page, the PDF and the macOS app all resolve the same way.
DEFAULT_LOCALE = "en-US"

# C0 + C1 control characters (includes ESC 0x1b, which starts every ANSI/CSI/OSC
# sequence). Field values rendered here are single-line, so we drop control
# characters outright. Provider/model/display strings originate from upstream API
# responses — without this an attacker-controlled name could smuggle an escape
# sequence that manipulates the user's terminal (cursor, title, OSC 8 hyperlinks,
# OSC 52 clipboard). ``--json`` output is unaffected (JSON-encoded).
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def safe_text(value: Any) -> str:
    """Strip terminal control sequences from externally-sourced text."""
    return _CONTROL_CHARS.sub("", str(value))


# Mirror of ../costcompass/backend/app/plugins/_base/surfaces.py
# (label, order). The
# /dashboard/breakdown payload carries the surface KEY but not its label or
# order, so this small table is synced by hand — keep it in step with the
# canonical SURFACES map there. Unknown surfaces sort last.
_SURFACES: dict[str, tuple[str, int]] = {
    "ai_usage": ("Models", 10),
    "ai_subscription": ("Subscription", 20),
    "service_usage": ("Products", 30),
    "subscription": ("Plan", 40),
    "cloud_infra": ("Services", 50),
}
_UNKNOWN_SURFACE_ORDER = 999

# Refresh is a MODE of `mtd`, not its own command, and --vault is mandatory
# there — naming anything else would print an instruction that errors out.
_REFRESH_COMMAND = "costcompass mtd refresh --vault"


def money(value: float, currency: str = "USD", locale: str = DEFAULT_LOCALE) -> str:
    """Money for display, spelled the way the web page and the PDF spell it.

    One of four renderers of a single rule — the web page
    (``frontend/src/lib/format.ts``), the server-rendered PDF
    (``backend/app/core/currency_format.py``), the macOS menu bar
    (``Formatters.moneyDisplay``) and this. A user running ``costcompass mtd``
    beside the dashboard is looking at two renderings of one number, so any
    disagreement reads as a bug in the data.

    This is not a second implementation of the rule: it reads the same probed
    ICU table the PDF reads (``currency_format_data.json``, copied from
    ``backend/app/core/``) and is asserted against the same shared corpus
    (``test-vectors/currency-format/cases.json``). Rounding, the currency's own
    minor unit, digit shapes, separators, the currency space and the sign
    placement all arrive as data, so there is nothing here to drift.

    A positive amount that rounds to nothing reads ``< <minor unit>`` rather
    than ``$0.00`` — printing a charge as no charge is the reading this exists
    to prevent, and the sub-cent per-model rows on a metered card are exactly
    where it bites. The default locale keeps the historical USD/en-US output
    byte-identical.

    The locale is resolved here, the one choke point every money figure passes
    through: a locale the vendored table does not carry falls back to the
    default rather than raising. The CLI ships on its own cadence, so a server
    can add a supported locale before this build is re-vendored, and an
    uncaught `ValueError` there reaches the user as a traceback.

    This is likewise the one choke point where a figure the renderer refuses
    becomes an `ApiError`: a non-finite amount is an incompatible response, and
    the command layer already prints an `ApiError` and exits 1. Nothing else in
    this module has to know how a refusal is reported.
    """
    if locale not in known_locales():
        locale = DEFAULT_LOCALE
    try:
        return format_money(value, currency, locale)
    except MoneyValueError as error:
        # The message names the currency but never the amount: this figure came
        # off the wire, and an incompatible response may carry sensitive
        # material (the same rule `required_totals` follows).
        raise ApiError(
            f"Incompatible API response: money value for {currency} is not a "
            "finite number. Update the CostCompass CLI/plugin and try again."
        ) from error


def locale_of(preferences: dict[str, Any] | None) -> str:
    """The reader's display locale, or the product default when unset — the
    same resolution the web page, the PDF and the macOS app use. An
    unsupported locale resolves to the default (`money` also guards, since it
    is the choke point every figure passes through).
    """
    locale = (preferences or {}).get("display_locale") or DEFAULT_LOCALE
    return locale if locale in known_locales() else DEFAULT_LOCALE


def primary_currency_of(preferences: dict[str, Any] | None) -> str | None:
    """The currency that leads (§4.2), or None when the user never set one."""
    return (preferences or {}).get("primary_currency")


def incomplete_window_note(summary: dict[str, Any]) -> str | None:
    """Caveat for a total that is a floor rather than a final figure, or None.

    A card can fetch successfully and still miss part of the month — one
    sub-request fails at the broker while its siblings ingest. The server counts
    those cards per scope; without this the CLI would print an under-reported
    number as if it were settled.

    Deliberately no count of missing days: the server's per-card verdict is
    exact, but a day whose response never arrived leaves no record at all, so
    any day count would be a lower bound printed as a fact. It also has to read
    sensibly for providers with no per-day notion at all.
    """
    count = summary.get("incomplete_card_count") or 0
    if count <= 0:
        return None
    subject = "1 service hasn't" if count == 1 else f"{count} services haven't"
    return f"({subject} finished loading this month's data yet — this total may be low)"


def staleness_note(summary: dict[str, Any]) -> str | None:
    """Which services are missing from these figures, or None when none are.

    Same shape and purpose as ``incomplete_window_note`` above: a caveat string
    or nothing. This one answers "which service is out of date", which the CLI
    cannot otherwise tell a user — nothing here refreshes on its own, so a
    figure can be months stale and still print as if it were today's.

    Every judgement is the server's: which cards are behind, how far, and
    whether Refresh can even fix them (``stale_cards`` on the MTD summary). The
    threshold arithmetic that used to live here is gone with it — the dashboard
    and this renderer each stated the same three days, and a rule written twice
    in two languages only stays honest for as long as someone keeps mirroring
    the tests.

    **Every card is listed, never truncated.** The dashboard trims to three
    names because it renders beside a figure in a fixed row; this output is read
    by a person or by the skill's model, either of which can take the whole list
    and neither of which is served by a hidden remainder. What this must NOT do
    is re-decide *whether* a card is a problem — that judgement is the server's,
    or the two surfaces drift apart again.
    """
    if (summary.get("enabled_provider_count") or 0) <= 0:
        # No enabled card in scope, or a server too old to say. Nothing here
        # refreshes, so a nudge to run refresh would be a lie.
        return None
    cards = summary.get("stale_cards") or []
    if not cards:
        # Every card current, or a server predating the field — both silent.
        return None
    listed = ", ".join(_stale_card_label(card) for card in cards)
    # Blocked is resolved BEFORE never-fetched, because the two overlap: a card
    # whose very first fetch failed on a bad credential has no age AND cannot be
    # collected, so the first-refresh nudge below would contradict the server
    # that just said refreshing cannot succeed. Only when EVERY card is blocked
    # is refreshing the wrong advice — with one collectable card the command
    # still helps, and the blocked card is already marked in the list.
    if all(card.get("blocked") for card in cards):
        return f"Not updated: {listed}. These can't connect — check their credentials."
    if all(card.get("days") is None for card in cards):
        return f"No usage fetched yet. Run '{_REFRESH_COMMAND}' to pull your data."
    return f"Not updated: {listed}. Run '{_REFRESH_COMMAND}' for the latest numbers."


def billing_notices(status: Any) -> list[Any] | None:
    """The server's notices as sent, or None when the status is unknown.

    None and ``[]`` differ on purpose: ``--json`` passes this through, and a
    script must be able to tell "no notices" from "could not ask".
    """
    notices = status.get("notices") if isinstance(status, dict) else None
    return notices if isinstance(notices, list) else None


def billing_lines(status: Any) -> list[str]:
    """Each notice's full message and link, cleaned, one line per notice.

    The wording is all the server's. The status is advisory, so a notice this
    build cannot read is skipped rather than allowed to cost the user a figure.
    """
    lines = []
    for notice in billing_notices(status) or []:
        message = notice.get("message") if isinstance(notice, dict) else None
        if not isinstance(message, str):
            continue
        action = notice.get("action")
        url = action.get("url") if isinstance(action, dict) else None
        line = f"{message} {url}" if isinstance(url, str) else message
        # Whitespace first: ``safe_text`` deletes a line break, gluing two words.
        lines.append(safe_text(" ".join(line.split())))
    return lines


def billing_note(status: Any) -> str | None:
    """``billing_lines`` as one block of text, or None when there are none."""
    return "\n".join(billing_lines(status)) or None


def refresh_paused(status: Any) -> bool:
    """The server's own rule, the same one the web asks. Unknown is not paused."""
    access = status.get("access") if isinstance(status, dict) else None
    return isinstance(access, dict) and access.get("state") == "closed"


def spend_note(summary: dict[str, Any], status: Any) -> str | None:
    """Everything stderr says beside a figure, or None.

    While refresh is paused the billing message replaces the staleness note,
    which would send the user to a command the server is going to refuse. The
    limit line stays: it is a fact about the figures shown, true whether or
    not refresh is paused, and it asks the user to run nothing.
    """
    billing = billing_note(status)
    limits = limit_note(summary)
    if refresh_paused(status):
        return "\n".join(note for note in (billing, limits) if note) or None
    stale = staleness_note(summary)
    return "\n".join(note for note in (billing, stale, limits) if note) or None


def limit_note(summary: dict[str, Any]) -> str | None:
    """The cards near or over their spending limit, or None.

    ``Spending limits: Anthropic over limit (109%), OpenAI near limit (82%).``

    Every judgement is the server's (``limit_cards`` on the MTD summary, worst
    first): which cards, which level, what percent. Nothing here compares a
    figure to a limit. Every card is listed, never truncated, for the same
    reason ``staleness_note`` lists every stale card. A card with no limit, or
    one well under it, is absent, so a user without limits sees no new line.
    """
    cards = summary.get("limit_cards") or []
    labels = [_limit_card_label(card) for card in cards if isinstance(card, dict)]
    labels = [label for label in labels if label]
    if not labels:
        return None
    return f"Spending limits: {', '.join(labels)}."


def _limit_card_label(card: dict[str, Any]) -> str | None:
    """``Anthropic over limit (109%)``, or None for a level this build lacks."""
    word = {"critical": "over", "warning": "near"}.get(card.get("level"))
    percent = card.get("percent")
    if word is None or type(percent) is not int:
        return None
    name = safe_text(card.get("display_name") or card.get("provider_id") or "")
    return f"{name} {word} limit ({percent}%)"


def _stale_card_label(card: dict[str, Any]) -> str:
    """``Anthropic (40 days)``, or ``AWS (never fetched, can't connect)``.

    Spelled out rather than abbreviated: this line is read in a terminal or by a
    model, neither of which is short of room, and "40d" invites a misread.
    ``days`` of None means the card has never fetched — distinct from 0, which
    would claim it fetched today.
    """
    days = card.get("days")
    facts = ["never fetched" if days is None else f"{days} days"]
    if card.get("blocked"):
        facts.append("can't connect")
    name = safe_text(card.get("display_name") or card.get("provider_id") or "")
    return f"{name} ({', '.join(facts)})"


#: The one command that shows the inbox; the ``mtd`` hint names it.
_NOTIFICATIONS_COMMAND = "costcompass notifications"


def unread_note(count: int | None) -> str | None:
    """``4 unread notifications. Run: costcompass notifications``, or None.

    None at zero and when the count could not be read: a user with nothing new
    sees no new line, and a failed advisory read is not news either.
    """
    if count is None or count <= 0:
        return None
    noun = "notification" if count == 1 else "notifications"
    return f"{count} unread {noun}. Run: {_NOTIFICATIONS_COMMAND}"


def notification_tag(item: dict[str, Any]) -> str:
    """The plain word a terminal shows where the web shows a coloured dot.

    A spending-limit item says which side of its limit the card is on; any
    other item is news when it is only information and asks something of the
    user otherwise. Read off the server's ``level``, never re-judged here, and
    a kind this build has never seen still lands on one of the four words.
    """
    level = item.get("level")
    if item.get("kind") == "spend_limit":
        return "over limit" if level == "critical" else "near limit"
    return "news" if level == "info" else "needs you"


_TAG_WIDTH = max(len(t) for t in ("over limit", "near limit", "needs you", "news"))
#: Widest time ``format_raised_at`` produces: "just now", "59m ago", "Nov 27".
_WHEN_WIDTH = len("just now")
_BODY_INDENT = " " * (2 + _TAG_WIDTH + 3 + _WHEN_WIDTH + 2)


def format_raised_at(iso: Any, time_zone: str | None, now: datetime) -> str:
    """ "2h ago" inside a day, then a short date ("Nov 27") in the reader's zone.

    Mirrors the web panel's ``formatRaisedAt`` (frontend/src/lib/notifications.ts)
    so the two surfaces word one item's age the same way. A value that is not
    a timestamp prints as sent, cleaned.
    """
    try:
        when = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return safe_text(iso)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    minutes = math.floor((now - when).total_seconds() / 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 24 * 60:
        return f"{minutes // 60}h ago"
    local = when.astimezone(_reader_zone(time_zone))
    return f"{local:%b} {local.day}"


def _one_line(value: Any) -> str:
    """Server text on one line: whitespace collapsed first, because
    ``safe_text`` deletes a line break and would glue two words."""
    return safe_text(" ".join(str(value or "").split()))


def _notification_lines(
    item: dict[str, Any], time_zone: str | None, now: datetime
) -> list[str]:
    tag = notification_tag(item)
    when = format_raised_at(item.get("raised_at"), time_zone, now)
    title = _one_line(item.get("title"))
    if item.get("resolved") is True:
        title = f"{title} (fixed)"
    lines = [f"  {tag:<{_TAG_WIDTH}}   {when:<{_WHEN_WIDTH}}  {title}"]
    body = _one_line(item.get("body"))
    if body:
        lines.append(f"{_BODY_INDENT}{body}")
    return lines


def format_notifications(
    items: list[dict[str, Any]], *, time_zone: str | None, now: datetime
) -> str:
    """The inbox: UNREAD, then READ, each in the server's order (newest first).

    Plain words and no colour, like every other line this CLI prints. Title and
    body are the server's words as sent; nothing here builds a sentence.
    """
    unread = [i for i in items if i.get("read_at") is None]
    read = [i for i in items if i.get("read_at") is not None]
    lines: list[str] = []
    if unread:
        lines.append("UNREAD")
        for item in unread:
            lines += _notification_lines(item, time_zone, now)
    else:
        lines.append("Nothing new.")
    if read:
        lines += ["", "READ"]
        for item in read:
            lines += _notification_lines(item, time_zone, now)
    return "\n".join(lines)


def marked_read_line(marked: int) -> str:
    """What ``--read-all`` did, counted by the server."""
    if marked <= 0:
        return "No unread notifications."
    return f"Marked {marked} as read."


def format_amount(
    summary: dict[str, Any],
    *,
    locale: str = DEFAULT_LOCALE,
    primary_currency: str | None = None,
) -> str:
    """The headline 'big number' for the portfolio or one service.

    One line per currency, in §4.2 order, and never a figure summed across them
    (design §4.4). A single-currency account reads exactly as it always did.

    Carries the incomplete-window caveat on a second line when there is one:
    this is the whole output of ``costcompass mtd``, so a figure printed bare
    reads as settled even when the server knows part of the month is missing.
    """
    totals = required_totals(summary, "mtd")
    codes = ct.ordered(totals, primary_currency) or [primary_currency or "USD"]
    body = "\n".join(money(ct.amount(totals, code), code, locale) for code in codes)
    note = incomplete_window_note(summary)
    return f"{body}\n{note}" if note else body


def format_projects(
    projects: list[dict[str, Any]],
    *,
    locale: str = DEFAULT_LOCALE,
    primary_currency: str | None = None,
) -> str:
    """One line per project: its month-to-date, then its name. No sum line.

    Each project's figure is its own. Total is one of the lines, and a card
    can sit in several projects, so adding the lines would count it more than
    once. A project holding two currencies shows both, joined, never folded
    into one.
    """
    figures = []
    for project in projects:
        totals = required_totals(project, "mtd")
        codes = ct.ordered(totals, primary_currency) or [primary_currency or "USD"]
        figures.append(
            " + ".join(money(ct.amount(totals, code), code, locale) for code in codes)
        )
    width = max((len(f) for f in figures), default=0)
    return "\n".join(
        f"  {figure:>{width}}  {safe_text(project.get('name') or '')}"
        for figure, project in zip(figures, projects)
    )


def format_subscription(
    display_name: str,
    totals: dict[str, Any],
    *,
    locale: str = DEFAULT_LOCALE,
    primary_currency: str | None = None,
) -> str:
    """A standalone subscription card has no metered usage — just a flat fee,
    so there is no burn/forecast/per-model detail to show. One line per
    currency; a plan billed in LKR must not print as a dollar figure."""
    codes = ct.ordered(totals, primary_currency) or [primary_currency or "USD"]
    figures = " + ".join(money(ct.amount(totals, code), code, locale) for code in codes)
    return (
        f"{safe_text(display_name)} — {figures} month-to-date\n"
        f"  (subscription — flat fee, no metered usage)"
    )


def format_breakdown(
    cards: list[dict[str, Any]],
    *,
    locale: str = DEFAULT_LOCALE,
    primary_currency: str | None = None,
) -> str:
    """Every card (metered providers AND standalone subscriptions) ranked by
    cost, with a reconciling total.

    ``cards`` is the /dashboard/breakdown payload, whose rows carry ``totals`` —
    a map, because one card can hold money in two currencies (§7.2). One block
    per currency in §4.2 order: the amounts in a block are all one denominator,
    so the column and its total are the same-currency sums they always were. A
    single-currency account gets one unlabelled block, byte-identical to the
    output before this change.
    """
    currencies = ct.ordered_union(
        [c.get("totals") for c in cards], primary_currency
    ) or [primary_currency or "USD"]
    blocks = [
        _breakdown_block(cards, currency, locale, labelled=len(currencies) > 1)
        for currency in currencies
    ]
    return "\n\n".join(blocks)


def _breakdown_block(
    cards: list[dict[str, Any]], currency: str, locale: str, *, labelled: bool
) -> str:
    # Validate every card's map even for a currency it has none of: a malformed
    # row is an incompatible response, not a card worth $0.
    totals = [required_totals(c, "totals") for c in cards]
    rows = sorted(zip(cards, totals), key=lambda pair: -ct.amount(pair[1], currency))
    total = sum(ct.amount(t, currency) for t in totals)
    width = max(
        [len(money(ct.amount(t, currency), currency, locale)) for _, t in rows]
        + [len(money(total, currency, locale))]
        or [0]
    )
    lines: list[str] = []
    if labelled:
        lines.append(f"{currency}:")
    for c, card_totals in rows:
        amount = money(ct.amount(card_totals, currency), currency, locale)
        name = safe_text(c.get("display_name") or c.get("provider_id") or "")
        kind = c.get("kind") or "provider"
        tag = "" if kind == "provider" else f"  ({safe_text(kind)})"
        usage = _usage_display(c)
        used = f"  {usage}" if usage else ""
        lines.append(f"  {amount:>{width}}  {name}{tag}{used}")
    lines.append(f"  {'-' * width}")
    lines.append(f"  {money(total, currency, locale):>{width}}  Total")
    return "\n".join(lines)


def _served_by_note(row: dict[str, Any]) -> str | None:
    """Who actually served a model line ("via Amazon Bedrock, Anthropic").

    The server decides when there is one and words it; printed verbatim on
    its own line under the model, never beside the money. Server text, so it
    goes through ``safe_text``.
    """
    value = row.get("served_by_note")
    if not isinstance(value, str) or not value:
        return None
    return safe_text(value)


def _usage_display(row: dict[str, Any]) -> str | None:
    """What a card or line used in native units ("25 credits"), or None.

    Shown beside the money, never instead of it: a $0.00 line that used
    something reads as free-tier usage rather than as a broken integration.
    Server text, so it goes through ``safe_text`` like every other name.
    """
    value = row.get("usage_display")
    if not isinstance(value, str) or not value:
        return None
    return safe_text(value)


def _row_amount(row: dict[str, Any]) -> float:
    """A row's amount for SORTING only; validation happens in `_model_value`.

    Returns 0.0 for anything that is not a finite number rather than raising.
    This runs inside a sort key, where `float(10**400)` raised `OverflowError`
    and escaped as a traceback before the row it belongs to had been validated
    at all. Nothing is hidden by the 0.0: `_model_value` still refuses the row
    when its line is built, so a garbage row is a typed failure rather than a
    row that sorts as a real zero and prints.
    """
    value = row.get("amount")
    if type(value) not in (int, float):
        return 0.0
    try:
        amount = float(value)
    except OverflowError:
        return 0.0
    return amount if math.isfinite(amount) else 0.0


def _missing_model_field(field: str) -> ApiError:
    return ApiError(
        f"Incompatible API response: required money field '{field}' is missing "
        "or invalid. Update the CostCompass CLI/plugin and try again."
    )


def _model_currency(row: dict[str, Any]) -> str:
    """A model row's denomination, required — one row is one currency (§5).

    ``ModelBreakdownOut`` is ``amount`` + ``currency``, so a row that names no
    currency is an incompatible response rather than a dollar figure. It fails
    the way a missing ``amount`` does: an ``ApiError`` the command layer prints.
    Defaulting to USD instead would relabel foreign spend as dollars, which is
    the failure this migration exists to prevent — and it is what the grouping
    and filtering below used to do before this guard rejected the row.
    """
    currency = row.get("currency")
    if not isinstance(currency, str) or not currency:
        raise _missing_model_field("currency")
    return currency


def _model_value(row: dict[str, Any], locale: str, currency: str) -> str:
    """Cost for a model row in *currency*, or its display_value when unpriced.

    A row that names another currency is a rendering bug, not a zero: the caller
    groups through ``_model_currency``, so ``_model_lines`` only ever passes
    matching rows.
    """
    if row.get("currency") != currency:
        raise ValueError(
            f"model row for {row.get('currency')!r} rendered as {currency!r}"
        )
    value = row.get("amount")
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise _missing_model_field("amount")
    cost = float(value)
    if cost == 0 and row.get("display_value"):
        return safe_text(row["display_value"])
    return money(cost, currency, locale)


def _surface_sort_key(surface: str | None) -> int:
    entry = _SURFACES.get(surface or "")
    return entry[1] if entry else _UNKNOWN_SURFACE_ORDER


def format_details(
    display_name: str,
    summary: dict[str, Any],
    models: list[dict[str, Any]],
    *,
    locale: str = DEFAULT_LOCALE,
    primary_currency: str | None = None,
    time_zone: str | None = None,
) -> str:
    """Headline metrics + per-model breakout grouped by currency, then surface.

    Every money metric is a map in the new contract, so a card holding money in
    two currencies reports both rather than folding one into the other (§4.4).
    Rows carry their own denomination and are grouped by it (§7.3): the amounts
    inside a group share a currency, so ordering and summing them is meaningful.
    """
    validated = {
        field: required_totals(summary, field)
        for field in ("mtd", "burn_rate_7day", "forecast", "previous_month")
    }
    summary_currencies = ct.ordered_union(
        [
            validated["mtd"],
            validated["burn_rate_7day"],
            validated["forecast"],
            validated["previous_month"],
        ],
        primary_currency,
    ) or [primary_currency or "USD"]

    lines: list[str] = []
    for index, currency in enumerate(summary_currencies):
        if index:
            lines.append("")
        lines.extend(
            _details_headline(
                display_name, summary, validated, currency, locale, time_zone
            )
        )

    model_currencies = ct.ordered_union(
        [{_model_currency(row): row.get("amount")} for row in models],
        primary_currency,
    )
    if not models:
        lines.append("")
        lines.append("  (no per-model breakdown)")
        return "\n".join(lines)

    for index, currency in enumerate(model_currencies):
        if index or summary_currencies:
            lines.append("")
        if len(model_currencies) > 1:
            lines.append(f"  {currency}:")
        lines.extend(_model_lines(models, currency, locale, indent_extra="  "))
    return "\n".join(lines)


def _reader_zone(name: str | None) -> tzinfo | None:
    """The saved zone, or None for this machine's: no zone saved, or one this
    machine has no data for (Windows ships none)."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
        return None


def format_moment(iso: str, time_zone: str | None) -> str:
    """ "Nov 5, 2026, 11:30 AM PST": the date, the time and always the zone. A
    value that is not a timestamp prints as sent, cleaned."""
    try:
        when = datetime.fromisoformat(iso).astimezone(_reader_zone(time_zone))
    except (TypeError, ValueError):
        return safe_text(iso)
    hour = when.hour % 12 or 12
    return safe_text(
        f"{when:%b} {when.day}, {when.year}, {hour}:{when.minute:02d} "
        f"{'AM' if when.hour < 12 else 'PM'} {when.tzname()}"
    )


def _details_headline(
    display_name: str,
    summary: dict[str, Any],
    metrics: dict[str, dict[str, float]],
    currency: str,
    locale: str,
    time_zone: str | None,
) -> list[str]:
    lines = [
        f"{safe_text(display_name)} — "
        f"{money(ct.amount(metrics['mtd'], currency), currency, locale)} month-to-date",
    ]
    # Already off month-to-date; burn and forecast are before credits.
    credits = _credit_amount(summary, "credits", currency)
    if credits > 0:
        lines.append(f"  credits applied  : {money(credits, currency, locale)}")
    lines += [
        f"  7-day daily burn : "
        f"{money(ct.amount(metrics['burn_rate_7day'], currency), currency, locale)}",
        f"  forecast (next)  : "
        f"{money(ct.amount(metrics['forecast'], currency), currency, locale)}",
        f"  days remaining   : {summary.get('days_remaining', 0)}",
        f"  previous month   : "
        f"{money(ct.amount(metrics['previous_month'], currency), currency, locale)}"
        + _after_credits(
            _credit_amount(summary, "previous_month_credits", currency),
            currency,
            locale,
        ),
    ]
    if summary.get("newest_fetched_at"):
        lines.append(
            f"  data as of       : {format_moment(summary['newest_fetched_at'], time_zone)}"
        )
    note = incomplete_window_note(summary)
    if note:
        lines.append(f"  {note}")
    return lines


def _credit_amount(summary: dict[str, Any], field: str, currency: str) -> float:
    """A summary's credit map in one currency; absent (an older server) is none."""
    return (
        ct.amount(required_totals(summary, field), currency)
        if field in summary
        else 0.0
    )


def _after_credits(credits: float, currency: str, locale: str) -> str:
    """ " (after $X in credits)" beside a figure credits already came off, so it
    reads against the forecast, which is before credits."""
    if credits <= 0:
        return ""
    return f" (after {money(credits, currency, locale)} in credits)"


def _model_lines(
    models: list[dict[str, Any]], currency: str, locale: str, *, indent_extra: str = ""
) -> list[str]:
    ordered = sorted(
        (row for row in models if _model_currency(row) == currency),
        key=lambda r: (
            _surface_sort_key(r.get("surface")),
            -_row_amount(r),
        ),
    )
    lines: list[str] = []
    current_surface: str | None = "__unset__"
    for row in ordered:
        surface = row.get("surface")
        if surface != current_surface:
            current_surface = surface
            if surface:
                label = _SURFACES.get(surface, (surface, 0))[0]
                lines.append(f"{indent_extra}{safe_text(label)}:")
        indent = f"  {indent_extra}" if current_surface else indent_extra
        name = safe_text(row.get("display_name") or row.get("model", ""))
        value = _model_value(row, locale, currency)
        usage = _usage_display(row)
        if usage:
            value = f"{usage} · {value}"
        lines.append(f"{indent}{name:<32} {value}")
        served_by = _served_by_note(row)
        if served_by:
            lines.append(f"{indent}  {served_by}")
    return lines

from __future__ import annotations

import pytest

from costcompass import api, render


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_money_reports_a_non_finite_amount_as_a_typed_failure(value):
    """The one choke point turns the renderer's refusal into the failure the
    command layer already prints and exits 1 on — not the bare ``ValueError``
    (a traceback on stderr) it used to be. The message names the currency and
    never the amount, which came off the wire."""
    with pytest.raises(api.ApiError, match="not a finite number") as exc:
        render.money(value, "EUR")
    assert "Incompatible API response" in str(exc.value)
    assert "EUR" in str(exc.value)
    assert "nan" not in str(exc.value).lower()


def test_row_amount_never_raises_from_a_sort_key():
    """Sorting is not validation. ``float(10**400)`` raised ``OverflowError``
    inside the key, so a bad row aborted the command before the row was ever
    validated — and with a traceback rather than the typed failure. The key
    now returns 0.0 and ``_model_value`` still refuses the row when its line is
    built."""
    assert render._row_amount({"amount": 10**400}) == 0.0
    assert render._row_amount({"amount": "12.0"}) == 0.0
    assert render._row_amount({"amount": float("nan")}) == 0.0
    assert render._row_amount({"amount": float("inf")}) == 0.0
    assert render._row_amount({}) == 0.0
    assert render._row_amount({"amount": -1.5}) == -1.5
    assert render._row_amount({"amount": 12}) == 12.0


# The cross-implementation table. Its home is
# `frontend/src/lib/money-display-cases.ts` in the main repo, where the web
# suite and the server's `test_report_money_parity.py` both read it directly.
# This CLI ships from its own repo on its own cadence, so the list is carried
# over by hand rather than read — the same call the macOS app makes, and for
# the same reason: a mechanical guard would fail this suite for a drift no
# change here can fix.
#
# The point of the table is that `costcompass mtd` and the dashboard are two
# renderings of one number. Every case below was a real disagreement between
# some pair of the four surfaces.
MONEY_DISPLAY_CASES = [
    (0, "$0.00"),
    # Sub-cent stays visible. The old `f"{v:,.2f}"` printed "$0.00" here,
    # which reads as no charge at all — and per-model rows on a metered card
    # are exactly where sub-cent amounts live.
    (0.004, "< $0.01"),
    (0.0049, "< $0.01"),
    (0.005, "$0.01"),
    (0.01, "$0.01"),
    # Exact-looking halves. Each is a hair below the half as a float, yet all
    # three round UP, because the rule is applied to the decimal
    # representation and not to the binary value. These are the cases that
    # fail if this goes back to a bare format spec, which rounds half-to-even
    # on the binary double: it gives $0.01 / $1.00 / $2.67 for these three.
    (0.015, "$0.02"),
    (1.005, "$1.01"),
    (2.675, "$2.68"),
    (0.0553, "$0.06"),
    # Floats sitting a hair below the exact cent — the truncation bug that
    # made the PDF print $0.28 for $0.29.
    (0.29, "$0.29"),
    (0.57, "$0.57"),
    (1.15, "$1.15"),
    (1.999, "$2.00"),
    (8.61, "$8.61"),
    (57.86, "$57.86"),
    (1234.5, "$1,234.50"),
    (1234567.891, "$1,234,567.89"),
    # Sign outside the "$", and a negative that rounds to nothing loses the
    # sign rather than printing the "$-0.00" the old format spec produced.
    (-1.5, "-$1.50"),
    (-0.001, "$0.00"),
]


@pytest.mark.parametrize(("value", "expected"), MONEY_DISPLAY_CASES)
def test_money_matches_the_other_surfaces(value, expected):
    assert render.money(value) == expected


def test_no_positive_amount_ever_prints_as_zero():
    """Any positive amount renders either a real figure or "< $0.01".

    There is no third outcome. Walking the sub-cent boundary catches a gap
    reopening between the rounding and whatever decides the "< $0.01" case —
    the failure the macOS copy actually had, where a hand-written threshold
    and the rounding disagreed at exactly one value.
    """
    for step in range(1, 201):
        value = step * 0.0001
        assert render.money(value) != "$0.00", f"{value} rendered as no spend"


def test_breakdown_column_widens_for_a_sub_cent_row():
    """A sub-cent token is 7 characters where "$0.00" is 5, and the column is
    sized from the formatted strings — so the alignment must follow it rather
    than letting the token overflow its field and skew the table."""
    out = render.format_breakdown(
        [
            {"display_name": "Anthropic", "totals": {"USD": 12.5}},
            {"display_name": "Atlas Cloud", "totals": {"USD": 0.004}},
        ]
    )
    assert "< $0.01" in out
    lines = out.split("\n")
    # The amount field is right-justified, so leading padding differs per row
    # by design. What must hold is that the field is ONE width for everyone —
    # so every name starts at the same column, and the rule spans that width.
    name_columns = {
        line.index(name) for line, name in zip(lines, ["Anthropic", "Atlas Cloud"])
    }
    assert len(name_columns) == 1, out
    rule = next(line for line in lines if set(line.strip()) == {"-"})
    assert len(rule.strip()) == len("< $0.01"), out


def test_format_details_headline_and_models():
    summary = {
        "mtd": {"USD": 100.0},
        "burn_rate_7day": {"USD": 3.0},
        "forecast": {"USD": 90.0},
        "days_remaining": 5,
        "previous_month": {"USD": 80.0},
    }
    models = [
        {
            "model": "m1",
            "display_name": "Sonnet",
            "amount": 70.0,
            "currency": "USD",
            "surface": "ai_usage",
        },
        {
            "model": "m2",
            "display_name": "Opus",
            "amount": 30.0,
            "currency": "USD",
            "surface": "ai_usage",
        },
    ]
    out = render.format_details("Anthropic", summary, models)
    assert "Anthropic — $100.00 month-to-date" in out
    assert "Models:" in out
    # higher cost sorts first
    assert out.index("Sonnet") < out.index("Opus")
    assert "$70.00" in out


def test_format_details_display_value_for_unpriced():
    summary = {
        "mtd": {"USD": 0.0},
        "burn_rate_7day": {"USD": 0.0},
        "forecast": {"USD": 0.0},
        "previous_month": {"USD": 0.0},
    }
    models = [
        {
            "model": "q",
            "display_name": "Free tier",
            "amount": 0.0,
            "currency": "USD",
            "display_value": "4.2K / 10K",
        },
    ]
    out = render.format_details("X", summary, models)
    assert "4.2K / 10K" in out
    assert "$0.00" not in out.split("\n")[-1]


def test_format_details_shows_usage_beside_money():
    summary = {
        "mtd": {"USD": 4.1},
        "burn_rate_7day": {"USD": 0.0},
        "forecast": {"USD": 0.0},
        "previous_month": {"USD": 0.0},
    }
    models = [
        {
            "model": "paid",
            "display_name": "Paid",
            "amount": 4.1,
            "currency": "USD",
            "usage_display": "1.2M tokens",
        },
        {
            "model": "free",
            "display_name": "Free",
            "amount": 0.0,
            "currency": "USD",
            "usage_display": "25 credits",
        },
        {
            "model": "plain",
            "display_name": "Plain",
            "amount": 1.0,
            "currency": "USD",
            "usage_display": None,
        },
    ]
    lines = [
        line.strip()
        for line in render.format_details("X", summary, models).splitlines()
    ]
    assert f"{'Paid':<32} 1.2M tokens · $4.10" in lines
    assert f"{'Free':<32} 25 credits · $0.00" in lines
    # No usage: the line is exactly what it was before usage existed.
    assert f"{'Plain':<32} $1.00" in lines


def test_format_details_puts_served_by_note_under_its_model():
    summary = {
        "mtd": {"USD": 3.0},
        "burn_rate_7day": {"USD": 0.0},
        "forecast": {"USD": 0.0},
        "previous_month": {"USD": 0.0},
    }
    models = [
        {
            "model": "routed",
            "display_name": "Routed",
            "amount": 2.0,
            "currency": "USD",
            "served_by_note": "via Amazon Bedrock, Anthropic",
        },
        {
            "model": "plain",
            "display_name": "Plain",
            "amount": 1.0,
            "currency": "USD",
            "served_by_note": None,
        },
    ]
    lines = render.format_details("X", summary, models).splitlines()
    routed = next(
        i for i, line in enumerate(lines) if line.strip().startswith("Routed")
    )
    # Its own line, indented under the model name.
    assert lines[routed + 1] == lines[routed][: lines[routed].index("Routed")] + (
        "  via Amazon Bedrock, Anthropic"
    )
    # No note: nothing extra, and the same output as a row without the key.
    assert not any("via" in line for line in lines[routed + 2 :])
    without_key = [
        models[0],
        {k: v for k, v in models[1].items() if k != "served_by_note"},
    ]
    assert render.format_details("X", summary, models) == render.format_details(
        "X", summary, without_key
    )


def test_served_by_note_is_neutralized():
    summary = {
        "mtd": {"USD": 1.0},
        "burn_rate_7day": {"USD": 0.0},
        "forecast": {"USD": 0.0},
        "previous_month": {"USD": 0.0},
    }
    models = [
        {
            "model": "m",
            "display_name": "M",
            "amount": 1.0,
            "currency": "USD",
            "served_by_note": "\x1b[31mvia X",
        }
    ]
    out = render.format_details("X", summary, models)
    assert "\x1b" not in out
    assert "via X" in out


def test_usage_display_is_neutralized():
    cards = [
        {
            "provider_id": "x",
            "display_name": "X",
            "totals": {"USD": 0.0},
            "usage_display": "\x1b[31m9 credits",
        }
    ]
    out = render.format_breakdown(cards)
    assert "\x1b" not in out
    assert "9 credits" in out


def test_format_breakdown_without_usage_is_unchanged():
    cards = [{"provider_id": "a", "display_name": "A", "totals": {"USD": 2.0}}]
    with_null = [{**cards[0], "usage_display": None}]
    assert render.format_breakdown(cards) == render.format_breakdown(with_null)
    assert render.format_breakdown(cards).splitlines()[0] == "  $2.00  A"


def test_format_details_surface_ordering():
    summary = {
        "mtd": {"USD": 10.0},
        "burn_rate_7day": {"USD": 0.0},
        "forecast": {"USD": 0.0},
        "previous_month": {"USD": 0.0},
    }
    models = [
        {
            "model": "c",
            "display_name": "Compute",
            "amount": 5.0,
            "currency": "USD",
            "surface": "cloud_infra",
        },
        {
            "model": "a",
            "display_name": "Tokens",
            "amount": 5.0,
            "currency": "USD",
            "surface": "ai_usage",
        },
    ]
    out = render.format_details("G", summary, models)
    assert out.index("Models") < out.index("Services")


def test_format_subscription():
    out = render.format_subscription("Higgsfield", {"USD": 14.5})
    assert "Higgsfield — $14.50 month-to-date" in out
    assert "subscription" in out


def test_format_breakdown_ranks_and_totals():
    cards = [
        {
            "provider_id": "anthropic",
            "display_name": "Anthropic",
            "kind": "provider",
            "totals": {"USD": 96.71},
        },
        {
            "provider_id": "u1",
            "display_name": "Higgsfield",
            "kind": "subscription",
            "totals": {"USD": 14.5},
        },
        {
            "provider_id": "openai",
            "display_name": "OpenAI",
            "kind": "provider",
            "totals": {"USD": 19.39},
        },
    ]
    out = render.format_breakdown(cards)
    # ranked by cost desc
    assert out.index("Anthropic") < out.index("OpenAI") < out.index("Higgsfield")
    # subscription tagged, providers not
    assert "Higgsfield  (subscription)" in out
    assert "Anthropic  (subscription)" not in out
    # reconciling total
    assert "$130.60" in out  # 96.71 + 19.39 + 14.50
    assert "Total" in out


def test_safe_text_strips_terminal_control_sequences():
    # A provider-supplied name carrying an ANSI/OSC escape must not survive into
    # terminal output — the ESC and other C0/C1 controls are dropped.
    assert render.safe_text("\x1b[31mEVIL\x1b[0m") == "[31mEVIL[0m"
    assert render.safe_text("\x1b]0;hijack\x07name") == "]0;hijackname"
    assert "\x1b" not in render.safe_text("a\x1bb\x9cc")
    # Legitimate Unicode (accents, emoji) is preserved.
    assert render.safe_text("Café 🚀") == "Café 🚀"


def test_format_breakdown_neutralizes_malicious_card_name():
    cards = [
        {
            "provider_id": "x",
            "display_name": "\x1b]0;pwned\x07Acme",
            "kind": "provider",
            "totals": {"USD": 1.0},
        }
    ]
    out = render.format_breakdown(cards)
    assert "\x1b" not in out
    assert "Acme" in out


def test_mtd_total_discloses_an_incomplete_window():
    """A bare figure reads as settled. When the server knows part of the month
    never arrived, the number is a floor and must say so."""
    out = render.format_amount({"mtd": {"USD": 12.5}, "incomplete_card_count": 1})
    assert out.startswith("$12.50\n")
    assert "hasn't finished loading" in out
    assert "may be low" in out


def test_mtd_total_stays_bare_when_every_window_is_whole():
    assert (
        render.format_amount({"mtd": {"USD": 12.5}, "incomplete_card_count": 0})
        == "$12.50"
    )
    # An older server omits the field entirely — no caveat, unchanged output.
    assert render.format_amount({"mtd": {"USD": 12.5}}) == "$12.50"


def test_incomplete_note_agrees_in_number():
    assert "1 service hasn't" in (
        render.incomplete_window_note({"incomplete_card_count": 1}) or ""
    )
    assert "3 services haven't" in (
        render.incomplete_window_note({"incomplete_card_count": 3}) or ""
    )


# ---------- Stale-data reminder ----------
#
# Every judgement below is the server's: which cards are behind, how far, and
# whether refreshing can fix them. The threshold and the day arithmetic live in
# `UserProviderRepo.stale_cards`, and its boundary tests are the only ones in
# the system — these cover this renderer's phrasing and nothing else. If you
# came here to change when a card counts as stale, you are in the wrong repo.


def _card(**overrides) -> dict:
    return {
        "provider_id": "anthropic",
        "instance_key": "",
        "display_name": "Anthropic",
        "days": 40,
        "blocked": False,
        **overrides,
    }


def _summary(*cards, enabled=None) -> dict:
    return {
        "enabled_provider_count": len(cards) if enabled is None else enabled,
        "stale_cards": list(cards),
    }


def test_staleness_names_the_service_and_its_age():
    """A name is the answer a wrong-looking total actually needs — "your data is
    old" sends the user hunting through every card."""
    assert render.staleness_note(_summary(_card())) == (
        "Not updated: Anthropic (40 days). "
        "Run 'costcompass mtd refresh --vault' for the latest numbers."
    )


def test_staleness_lists_every_card_without_truncating():
    """The dashboard trims to three names because it renders beside a figure in
    a fixed row. This output is read by a person or by the skill's model, and a
    hidden remainder serves neither."""
    cards = [_card(display_name=f"P{i}", days=40 - i) for i in range(5)]
    note = render.staleness_note(_summary(*cards)) or ""
    for i in range(5):
        assert f"P{i} ({40 - i} days)" in note
    assert "more" not in note


def test_staleness_marks_a_blocked_card_in_the_list():
    """Refresh fans out to every enabled card, so a card weeks behind has
    usually already been tried and failed."""
    note = render.staleness_note(_summary(_card(blocked=True))) or ""
    assert "Anthropic (40 days, can't connect)" in note


def test_staleness_changes_the_advice_when_every_card_is_blocked():
    assert render.staleness_note(_summary(_card(blocked=True))) == (
        "Not updated: Anthropic (40 days, can't connect). "
        "These can't connect — check their credentials."
    )


def test_staleness_still_suggests_refresh_when_one_card_is_collectable():
    """One fixable card means the command still helps; the blocked one is
    already marked in the list."""
    note = render.staleness_note(
        _summary(_card(display_name="Broken", blocked=True), _card(display_name="Old"))
    )
    assert note is not None and note.endswith(
        "Run 'costcompass mtd refresh --vault' for the latest numbers."
    )


def test_staleness_says_cant_connect_when_the_first_fetch_is_what_failed():
    """A mistyped key leaves a card with no age AND no way to get one. The
    first-refresh nudge would contradict the server, which already said
    refreshing cannot succeed."""
    note = render.staleness_note(_summary(_card(days=None, blocked=True)))
    assert note is not None
    assert "can't connect" in note
    assert "to pull your data" not in note


def test_staleness_reports_never_fetched_when_no_card_has_an_age():
    note = render.staleness_note(_summary(_card(days=None), _card(days=None)))
    assert note == (
        "No usage fetched yet. Run 'costcompass mtd refresh --vault' to pull your data."
    )


def test_staleness_spells_out_never_fetched_rather_than_zero_days():
    """`None` days is not `0` — zero would claim the card fetched today."""
    note = render.staleness_note(_summary(_card(days=None), _card(days=12))) or ""
    assert "Anthropic (never fetched)" in note


def test_staleness_falls_back_to_the_provider_id_without_a_display_name():
    """A retired plugin still has ingested spend; an id beats a blank."""
    note = render.staleness_note(_summary(_card(display_name=None))) or ""
    assert "anthropic (40 days)" in note


def test_staleness_strips_control_sequences_from_the_card_name():
    """display_name is server-returned, not hardcoded — same untrusted-origin
    text every other render.py call site runs through ``safe_text`` before
    printing, so a malicious or corrupted catalog entry can't smuggle a
    terminal escape sequence (cursor moves, title changes, OSC 8/52) into this
    line."""
    note = (
        render.staleness_note(_summary(_card(display_name="\x1b[31mEvil\x1b[0m"))) or ""
    )
    assert "\x1b" not in note
    assert "[31mEvil[0m (40 days)" in note


def test_staleness_is_silent_with_no_enabled_cards():
    """Nothing in the CLI refreshes on its own, so telling a user with no cards
    to run refresh would not help them."""
    assert render.staleness_note(_summary(_card(), enabled=0)) is None


def test_staleness_is_silent_against_an_older_server():
    """A server predating the field omits it — unchanged, silent output."""
    assert render.staleness_note({"mtd": {"USD": 12.5}}) is None


# ---------- Per-currency rendering ----------
#
# The wire carries money as a map keyed by ISO code, so a card can hold two
# denominations in one month. Two rules matter here and nowhere else: the order
# is §4.2 (primary first, then alphabetical), and nothing is ever summed across
# unlike currencies (design §4.4).


def test_format_amount_prints_one_line_per_currency_in_section_4_2_order():
    summary = {"mtd": {"USD": 5.32, "LKR": 2900.0}}
    # primary_currency governs, NOT the larger amount.
    out = render.format_amount(summary, primary_currency="USD")
    assert out.splitlines()[:2] == ["$5.32", "LKR\u00a02,900.00"]
    # No primary set -> alphabetical.
    assert render.format_amount(summary).splitlines()[0] == "LKR\u00a02,900.00"


def test_format_amount_never_prints_a_cross_currency_total():
    summary = {"mtd": {"USD": 5.32, "LKR": 2900.0}}
    out = render.format_amount(summary, primary_currency="USD")
    assert "2,905.32" not in out
    assert "$5.32" in out and "LKR\u00a02,900.00" in out


def test_format_amount_honours_display_locale():
    out = render.format_amount({"mtd": {"EUR": 1234.5}}, locale="de-DE")
    assert out == "1.234,50\u00a0€"


def test_format_breakdown_groups_by_currency_with_its_own_total():
    cards = [
        {"provider_id": "lkr", "display_name": "LKR card", "totals": {"LKR": 2900.0}},
        {"provider_id": "usd", "display_name": "USD card", "totals": {"USD": 5.32}},
    ]
    out = render.format_breakdown(cards, primary_currency="USD")
    # Two labelled blocks, in §4.2 order, each total in its own denomination.
    assert out.index("USD:") < out.index("LKR:")
    usd_block = out.split("LKR:")[0]
    lkr_block = out.split("LKR:")[1]
    assert "Total" in usd_block and "$5.32" in usd_block
    assert "2,900.00" in lkr_block
    # The two totals are never added.
    assert "2,905.32" not in out


def test_format_breakdown_ranks_cards_by_the_primary_currency():
    cards = [
        {"provider_id": "usd-big", "display_name": "USD big", "totals": {"USD": 500.0}},
        {
            "provider_id": "lkr-small",
            "display_name": "LKR small",
            "totals": {"LKR": 10.0},
        },
    ]
    out = render.format_breakdown(cards, primary_currency="LKR")
    # The LKR card leads because it holds the primary currency, whatever its size.
    assert out.index("LKR small") < out.index("USD big")


def test_format_details_reports_each_currency_separately():
    summary = {
        "mtd": {"USD": 5.0, "LKR": 2900.0},
        "burn_rate_7day": {"USD": 1.0, "LKR": 100.0},
        "forecast": {"USD": 9.0, "LKR": 3000.0},
        "previous_month": {"USD": 4.0, "LKR": 2000.0},
        "days_remaining": 5,
    }
    models = [
        {"model": "a", "display_name": "A", "amount": 1.0, "currency": "USD"},
        {"model": "b", "display_name": "B", "amount": 100.0, "currency": "LKR"},
    ]
    out = render.format_details("Example", summary, models, primary_currency="LKR")
    assert out.count("month-to-date") == 2
    assert "LKR\u00a02,900.00 month-to-date" in out
    assert "$5.00 month-to-date" in out
    # Models are grouped by denomination, not added.
    assert out.index("  LKR:") < out.index("  USD:")


def test_format_subscription_keeps_a_foreign_fee_in_its_own_currency():
    out = render.format_subscription("Design tool", {"LKR": 2900.0})
    assert "LKR\u00a02,900.00 month-to-date" in out
    assert "$" not in out


def test_limit_note_lists_near_and_over_cards_in_the_servers_order():
    summary = {
        "limit_cards": [
            {
                "provider_id": "anthropic",
                "instance_key": "",
                "display_name": "Anthropic",
                "level": "critical",
                "percent": 109,
            },
            {
                "provider_id": "openai",
                "instance_key": "",
                "display_name": "OpenAI",
                "level": "warning",
                "percent": 82,
            },
        ]
    }
    assert render.limit_note(summary) == (
        "Spending limits: Anthropic over limit (109%), OpenAI near limit (82%)."
    )


def test_limit_note_is_silent_without_limits_or_on_an_older_server():
    assert render.limit_note({"limit_cards": []}) is None
    assert render.limit_note({}) is None
    assert (
        render.limit_note({"limit_cards": [{"level": "someday", "percent": 1}]}) is None
    )


def test_spend_note_carries_the_limit_line_beside_the_figure():
    summary = {
        "enabled_provider_count": 1,
        "limit_cards": [
            {
                "provider_id": "openai",
                "display_name": "OpenAI",
                "level": "warning",
                "percent": 80,
            }
        ],
    }
    assert (
        render.spend_note(summary, None) == "Spending limits: OpenAI near limit (80%)."
    )


def test_limit_note_cleans_names_and_falls_back_to_the_provider_id():
    note = render.limit_note(
        {
            "limit_cards": [
                {"display_name": "Evil\x1b[31m", "level": "critical", "percent": 109},
                {"provider_id": "openai", "level": "warning", "percent": 82},
            ]
        }
    )
    assert note is not None
    assert "\x1b" not in note
    assert "openai near limit (82%)" in note


def test_limit_note_skips_a_percent_that_is_not_a_whole_number():
    for percent in (True, 82.0, "82"):
        card = {"display_name": "OpenAI", "level": "warning", "percent": percent}
        assert render.limit_note({"limit_cards": [card]}) is None


def test_a_paused_account_still_sees_its_limit_line():
    status = {
        "access": {"state": "closed"},
        "notices": [{"message": "Refresh is paused.", "action": {"url": "https://x"}}],
    }
    summary = {
        "enabled_provider_count": 1,
        "stale_cards": [{"display_name": "AWS", "days": 9}],
        "limit_cards": [
            {"display_name": "OpenAI", "level": "critical", "percent": 101}
        ],
    }
    note = render.spend_note(summary, status)
    assert (
        note
        == "Refresh is paused. https://x\nSpending limits: OpenAI over limit (101%)."
    )

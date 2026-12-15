# LOCKSTEP: one of three relay implementations (browser is the reference) —
# semantic changes to HTTP error mapping here must land in
# frontend/src/lib/api.ts and client/macos/.../API/APIClient.swift.
"""HTTP client for the CostCompass App Server (`/api/v1`).

The underlying ``httpx.Client`` is injectable so tests can supply an
``httpx.MockTransport`` and assert on requests without a network.
"""

from __future__ import annotations

import math
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import user_agent

#: Gap before the single finalize replay, in seconds.
FINALIZE_RETRY_DELAY_S = 1.0

#: The header the App Server stamps on every reply it emits; no hop in front
#: of it adds it. Presence is the whole signal — see
#: backend/app/core/server_identity.py and client/macos/CLAUDE.md ("Every
#: /api/v1 reply must prove it came from the App Server").
SERVER_IDENTITY_HEADER = "X-CC-Server"


class ApiError(Exception):
    """User-facing API failure (auth, connectivity, or a 4xx/5xx body).

    ``status`` is the upstream HTTP status when there was one, else ``None``
    (connectivity failures, malformed bodies). Callers that need to branch on
    a specific status — the vault's revision conflict below — read it rather
    than matching on the message text.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


#: The web app's billing settings page, relative to the app origin. The SPA is
#: mounted at ``/app`` (its router basename), so the path carries it.
BILLING_SETTINGS_PATH = "/app/settings/billing"


def billing_settings_url(base_url: str) -> str:
    """The billing settings page on the same origin as the API base URL."""
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}{BILLING_SETTINGS_PATH}"


class BillingPaused(ApiError):
    """The App Server refused a paid operation (402 ``billing_access_closed``).

    Fixed text, never the body: the reason (trial ended, payment failed)
    comes from ``GET /billing/status``, not from an error body this client
    never reads.
    """

    def __init__(self, base_url: str) -> None:
        self.url = billing_settings_url(base_url)
        super().__init__(
            f"Refresh is paused. Open billing settings: {self.url}", status=402
        )


def required_totals(payload: dict[str, Any], field: str) -> dict[str, float]:
    """Read a required per-currency money map without inventing zero spend.

    The replacement for the scalar ``required_money`` the currency migration
    shipped as a stopgap: the wire no longer carries a bare ``mtd_usd``, and a
    reader that quietly treated a missing map as ``0`` would print a settled
    ``$0.00`` for an account it simply could not understand. Field names are
    caller-owned constants; never include response values in the error, since an
    incompatible response may contain sensitive material.
    """
    value = payload.get(field)
    if not isinstance(value, dict):
        raise ApiError(_missing_money_message(field))
    totals: dict[str, float] = {}
    for code, amount in value.items():
        if not isinstance(code, str) or type(amount) not in (int, float):
            raise ApiError(_missing_money_message(field))
        try:
            if not math.isfinite(amount):
                raise ApiError(_missing_money_message(field))
        except OverflowError as exc:
            raise ApiError(_missing_money_message(field)) from exc
        totals[code] = float(amount)
    return totals


def _missing_money_message(field: str) -> str:
    return (
        f"Incompatible API response: required money map '{field}' is missing "
        "or invalid. Update the CostCompass CLI/plugin and try again."
    )


def is_ambiguous_failure(exc: ApiError) -> bool:
    """Whether a failed mutation could still have committed server-side.

    The CLI's port of the browser's ``isAmbiguousMutationFailure``
    (``frontend/src/lib/idempotency.ts``). Ambiguous means the server may
    have acted: no response at all, or a status it could return after the
    commit. Definite means it answered before mutating, or never saw the
    request.

    ``status is None`` covers the connectivity failures ``_request`` maps
    from ``httpx.RequestError`` — a request that never got a status line
    cannot rule the commit out.

    Public (it lost its leading underscore) because the rotation write-back
    in ``refresh/oauth.py`` is a second caller in another module: an
    ambiguous vault write reconciles against the server's document instead
    of abandoning the grant. The status table is pinned equal across all
    three relays by ``test-vectors/relay/ambiguous-failure.json``; the
    non-status arms are language-specific and stay in each relay's own
    tests.

    Takes an ``ApiError`` by type, and that is the definite/ambiguous split
    doing its own bookkeeping rather than a missing case: a ``VaultError``
    is raised before anything is sent, so it can never be a candidate.
    """
    if exc.status is None:
        return True
    if exc.status in (408, 502, 503, 504):
        return True
    # The rate limiter answers before the handler runs, so nothing was
    # written; retrying would only burn another token.
    if exc.status == 429:
        return False
    return exc.status >= 500


#: The typed code the App Server puts in a 409's body when a dashboard read
#: names no project and the account has two or more
#: (backend/app/services/projects.py, PROJECT_REQUIRED_CODE).
PROJECT_REQUIRED_CODE = "project_required"


class ProjectRequired(ApiError):
    """A dashboard read named no project and the account has two or more.

    This build sends a project on every dashboard read, so reaching this means
    a read slipped through without one. Fixed text, never the body's message:
    the body is read only for its ``code``, to tell this 409 from any other.
    """

    def __init__(self) -> None:
        super().__init__(
            "This account has more than one project. Update CostCompass to use "
            "projects.",
            status=409,
        )


def _is_project_required(resp: httpx.Response) -> bool:
    """Whether a 409 is the typed ``project_required`` refusal.

    Reads exactly one field, ``detail.code``, and compares it to a constant.
    Nothing from the body is kept or printed, so the never-echo-an-error-body
    rule still holds: the 402 needs no body because ``/billing/status`` words
    it, but no other read says why a dashboard call was refused.
    """
    try:
        body = resp.json()
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("code") == PROJECT_REQUIRED_CODE


class VaultRevisionConflict(ApiError):
    """``PUT /vault`` lost the server's compare-and-set on the revision.

    Another writer (another relay, or this one in a different process)
    committed a vault revision after the document we hold was read. The
    caller must re-read the server's current document and re-apply its
    change on top of it — never re-upload the copy it already holds.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, status=409)


def _scope_params(provider: str | None, project: str | None) -> dict[str, str] | None:
    params = {
        name: value
        for name, value in (("provider", provider), ("project", project))
        if value
    }
    return params or None


# Advisory: a figure waits on these reads (billing status, the unread count), and
# nothing is lost by giving up on them.
ADVISORY_READ_TIMEOUT_SECONDS = 5.0


class Client:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        http: httpx.Client | None = None,
    ) -> None:
        # base_url already includes the /api/v1 prefix.
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._http = http or httpx.Client(timeout=30.0)
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": user_agent(),
        }

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        none_on_404: bool = False,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response | None:
        url = f"{self.base_url}{path}"
        try:
            resp = self._http.request(
                method,
                url,
                headers=self._headers,
                params=params,
                json=json,
                timeout=timeout,
            )
        except httpx.RequestError as exc:
            raise ApiError(f"Could not reach {self.base_url}: {exc}") from exc
        if SERVER_IDENTITY_HEADER not in resp.headers:
            raise ApiError(
                f"Could not reach {self.base_url}: response was not from the App Server"
            )
        if none_on_404 and resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise ApiError("Invalid or expired API key.", status=resp.status_code)
        if resp.status_code == 402:
            raise BillingPaused(self.base_url)
        if resp.status_code == 409 and _is_project_required(resp):
            raise ProjectRequired()
        if resp.status_code >= 400:
            # Never echo the response body: these endpoints (notably the
            # vault PUT) sit next to secret material, and an upstream error
            # body could carry sensitive content. The status + endpoint is
            # enough for the user to act on.
            raise ApiError(
                f"{method} {path} failed ({resp.status_code})",
                status=resp.status_code,
            )
        if 300 <= resp.status_code < 400:
            # httpx does not follow redirects; a 3xx here means the configured
            # URL is not the API base (e.g. an http→https or trailing-path
            # redirect). Say so instead of choking on the empty body.
            raise ApiError(
                f"{method} {path} was redirected ({resp.status_code}) — "
                "check that the server URL points at the API base "
                "(e.g. https://host/api/v1)."
            )
        return resp

    def _json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        timeout: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> Any:
        resp = self._request(method, path, params=params, json=json, timeout=timeout)
        assert resp is not None  # none_on_404 not used on this path
        try:
            return resp.json()
        except ValueError as exc:
            # Body stays unechoed for the same reason as error bodies above.
            raise ApiError(f"{method} {path} returned a non-JSON response") from exc

    # --- read endpoints -------------------------------------------------

    def me(self) -> dict[str, Any]:
        return self._json("GET", "/me")

    def preferences(self) -> dict[str, Any]:
        """``GET /account/preferences`` — the reader's ``display_locale`` and
        ``primary_currency`` (design §6.2 / §4.2). Fetched per command so a
        change made on another surface is picked up here."""
        return self._json("GET", "/account/preferences")

    def billing_status(self) -> Any:
        """``GET /billing/status``: notices and access, worded by the server."""
        return self._json(
            "GET", "/billing/status", timeout=ADVISORY_READ_TIMEOUT_SECONDS
        )

    def notifications(self) -> Any:
        """``GET /notifications``: ``{unread_count, items}``, unread first, every
        word written by the server."""
        return self._json("GET", "/notifications")

    def unread_notification_count(self) -> Any:
        """``GET /notifications/count``: ``{unread_count}``, the cheap read ``mtd``
        makes for its one-line hint."""
        return self._json(
            "GET", "/notifications/count", timeout=ADVISORY_READ_TIMEOUT_SECONDS
        )

    def mark_notifications_read(self, ids: list[str]) -> Any:
        """``POST /notifications/read``: ``{marked}``. Marks exactly *ids*; each
        names the version of the item it was listed at, so an item raised again
        since stays unread."""
        return self._json("POST", "/notifications/read", json={"ids": ids})

    def summary(
        self, provider: str | None = None, project: str | None = None
    ) -> dict[str, Any]:
        """``GET /dashboard/summary`` for one project (by id). ``project`` is
        None only against a server that has no projects."""
        return self._json(
            "GET", "/dashboard/summary", params=_scope_params(provider, project)
        )

    def breakdown(self, project: str | None = None) -> list[dict[str, Any]]:
        return self._json(
            "GET", "/dashboard/breakdown", params=_scope_params(None, project)
        )

    def projects(self) -> list[dict[str, Any]] | None:
        """``GET /projects``: every project in the user's order, each with its
        month-to-date. None from a server that has no projects (404)."""
        resp = self._request("GET", "/projects", none_on_404=True)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError as exc:
            raise ApiError("GET /projects returned a non-JSON response") from exc

    def limit_verdicts(self) -> dict[str, Any] | None:
        """``GET /dashboard/limit-verdicts``: ``{limit_cards}`` for every card
        near or over its limit, whatever its project, and no totals. None from
        a server that has no such route (404)."""
        resp = self._request("GET", "/dashboard/limit-verdicts", none_on_404=True)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError as exc:
            raise ApiError(
                "GET /dashboard/limit-verdicts returned a non-JSON response"
            ) from exc

    def providers(self) -> list[dict[str, Any]]:
        return self._json("GET", "/providers")

    # --- vault ----------------------------------------------------------

    def get_vault(self) -> dict[str, Any] | None:
        """Return {jwe, revision, updated_at}, or None if no vault exists."""
        resp = self._request("GET", "/vault", none_on_404=True)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError as exc:
            raise ApiError("GET /vault returned a non-JSON response") from exc

    def put_vault(self, jwe: str, expected_revision: int) -> dict[str, Any]:
        try:
            return self._json(
                "PUT",
                "/vault",
                json={"jwe": jwe, "expected_revision": expected_revision},
            )
        except ApiError as exc:
            # 409 is the server's revision compare-and-set failing, which is
            # recoverable by re-reading and re-applying. Give it its own type
            # so callers can't confuse it with a 500.
            if exc.status == 409:
                raise VaultRevisionConflict(
                    "vault was updated elsewhere (revision conflict)"
                ) from exc
            raise

    # --- credential grants ----------------------------------------------

    def post_for_opaque_json(self, path: str, body: dict[str, Any]) -> Any:
        """POST to a SERVER-AUTHORED path and return the reply's raw JSON.

        The one caller today is the first leg of an
        ``oauth_installation_grant`` (``OAuthResolver.installation_token``),
        whose reply is a signed envelope this client must forward to the
        oauth-broker unchanged. Returning the parsed JSON as-is is the point:
        the envelope's shape belongs to the App Server and the broker, and
        reshaping it here could only invalidate the signature computed over
        it. It is also what keeps the caller free of provider knowledge, since
        nothing about the payload is read.

        ``path`` comes from the run's credential routing and is never
        assembled locally; the API key authenticates it exactly as it does
        every other call here.
        """
        return self._json("POST", path, json=body)

    # --- fetch runs -----------------------------------------------------

    def create_fetch_run(
        self,
        providers: list[str] | None,
        instance_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"providers": providers}
        if instance_key is not None:
            body["instance_key"] = instance_key
        return self._json("POST", "/fetch-runs", json=body)

    def submit_responses(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._json("POST", f"/fetch-runs/{run_id}/responses", json=payload)

    def get_fetch_run(self, run_id: str) -> dict[str, Any]:
        """A run's current status, in the finalize shape. How a relay follows
        a broker-owned entry it cannot report itself."""
        return self._json("GET", f"/fetch-runs/{run_id}")

    def finalize_run(self, run_id: str, cancelled: bool = False) -> dict[str, Any]:
        """Close the run, retrying once when the outcome is unknown.

        Re-finalizing is idempotent server-side: an already-terminal run
        returns its recorded outcome rather than 409, and a flipped
        ``cancelled`` cannot rewrite it. That is what makes the retry
        safe — but safe is not the same as done. A relay that never
        retries still reports a lost response as a failed run, so the
        retry is the half that reaches the user.

        Bounded at one replay, on an ambiguous failure only: no response
        at all, or a status the server could have returned after the
        commit. A definite 4xx still fails — a 404 means this relay is
        finalizing an id the server does not have, which is a defect
        worth surfacing rather than repeating.

        Ported from the browser's
        ``frontend/src/lib/refresh/fetch-runs-api.ts::finalizeFetchRun``;
        the third relay is
        ``client/macos/…/API/APIClient.swift::finalizeRun``. Deliberately
        not a ``LOCKSTEP:`` file header — that marker claims the whole
        file has ports, and these three are siblings only here.
        """
        path = f"/fetch-runs/{run_id}/finalize"
        try:
            return self._json("POST", path, json={"cancelled": cancelled})
        except ApiError as exc:
            if not is_ambiguous_failure(exc):
                raise
            time.sleep(FINALIZE_RETRY_DELAY_S)
            return self._json("POST", path, json={"cancelled": cancelled})

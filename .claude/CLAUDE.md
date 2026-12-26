# CostCompass — CLI + Claude Code plugin

This repo is **both** things at once, and that is the point:

- the standalone `costcompass` Python CLI (`src/costcompass/`), and
- the `costcompass` Claude Code plugin that ships it (`.claude-plugin/`,
  `skills/`, `commands/`, `scripts/costcompass`).

They share one root because a plugin is installed by copying its root into a
versioned cache — so the plugin cannot reach a CLI living anywhere else and
must carry its own copy. Making the plugin root _be_ the CLI root means there
is exactly one copy instead of a vendored duplicate to keep in sync.

This repo is public. The CostCompass monorepo is private and is assumed to be
checked out **alongside** this one as `../costcompass`; it symlinks this repo
back in at `client/plugin`. Cross-repo paths in this tree are written relative to
that layout.

## Stack

- Python 3.11+, **uv** package manager, **Typer** CLI, **httpx** client,
  **cryptography** for the vault JWE. `jwcrypto` is a dev-only dependency used
  purely for the cross-implementation vault vector test.

## Layout

```
.claude/         this file; a CLAUDE.md at the root fails the strict plugin check
.claude-plugin/  plugin.json + marketplace.json (this repo is its own marketplace)
skills/spend/    the /costcompass:spend skill
commands/        thin shims: mtd, refresh, auth-status — they delegate to the skill
scripts/         costcompass — bootstraps an isolated venv, then runs the CLI (see below);
                 gen-build-files.sh — regenerates requirements.txt + VERSION
tools/           package.json + lockfile for prettier only (see Formatting)
src/costcompass/
  main.py        Typer app (mtd + auth); arg parsing in pure plan_action()
  config.py      secret + URL resolution (see "Where secrets live"), 0600 file
  secrets.py     OS credential store (keyring): Keychain / Cred Manager / Secret Service
  api.py         httpx client for /api/v1 (injectable for tests)
  services.py    dynamic service-name -> provider-id resolution
  render.py      plain-text output (no rich)
  vault/
    __init__.py      GET the blob + write-back; re-exports the two below
    crypto.py        JWE decrypt/encrypt (PBES2-HS256+A128KW / A256GCM)
    entries.py       (provider, instance_key) -> entry lookup
  refresh/
    orchestrator.py  fetch run end to end (flat + program paths)
    broker.py        POST /broker/v1/forward client (API-key auth, forward cap)
    program.py       generic FetchProgram interpreter (bindings, poll loop)
    signers.py       qc_hmac_v1 and the auth-header overlay
    oauth.py         short-lived access_token mint via the oauth-broker
tests/           pytest; HTTP mocked via injected httpx.MockTransport (no live stack)
```

**`requirements.txt`, `VERSION` and `src/costcompass/githash.py` are generated —
never hand-edit them.** The first two derive from `pyproject.toml` + `uv.lock`;
`scripts/costcompass` needs a flat hash-pinned list because there is no uv and no
lock resolution at install time.

```bash
scripts/gen-build-files.sh          # regenerate
scripts/gen-build-files.sh --check  # fails if stale; runs in ./run-tests.sh
```

`githash.py` carries the commit `costcompass --version` reports. It is a stamped
file because the sha cannot be recovered at runtime: the plugin installs by
copying this repo into a versioned cache holding no `.git`, and the CLI then
installs into a venv, so the imported package cannot reach a checkout either.
`--check` deliberately does **not** compare it against `HEAD` — a file recording
HEAD cannot live inside the commit HEAD names, so that equality is false the
moment the commit lands. It checks shape only; accuracy comes from `release.sh`
regenerating on a clean tree immediately before committing. Consequence worth
knowing: in a working checkout the sha names the last `gen-build-files.sh` run,
not your uncommitted edits.

## Releasing

This repo is its own marketplace, so **pushing to `main` publishes**. What
decides whether an _already-installed_ plugin updates is
`.claude-plugin/plugin.json`'s version — it names the install cache directory.
Merge code without moving that number and existing users keep running what they
already have, silently.

```bash
scripts/release.sh 1.1.0   # bump, relock, regenerate, test, then confirm before publishing
```

That is the only supported way to change the version — **never hand-edit
`pyproject.toml`'s `version`**. The script authors it there, reruns `uv lock`
and `gen-build-files.sh` so the derived files follow, runs the full suite, and
only then commits, tags `v<version>`, and pushes. It refuses a dirty tree, a
non-`main` branch, or a version that is unchanged or already tagged.

Which number: any change to shipped behavior is a minor bump; a release that is
only fixes is a patch bump.

## Conventions

- **Mirror the browser, don't reinvent.** The wire shapes (`FetchPlan`,
  `FetchProgram`, `RawResponse`) come from
  `../costcompass/backend/app/schemas/fetch.py`; the relay/interpreter logic
  comes from `../costcompass/frontend/src/lib/refresh/`. This is one of
  **three** lockstep relay implementations (browser reference, this CLI, and
  the macOS app in `../costcompass/client/macos/`) — the canonical
  file-correspondence table lives in that repo's root CLAUDE.md under "Three
  relay implementations (lockstep)", and each file carries a `LOCKSTEP:`
  header naming its siblings. A semantic change here must land in the other
  two. Because the set now spans two repos, a bare `git grep LOCKSTEP` no
  longer sees all of it — run `make lockstep` from `../costcompass`, which
  greps both.
- **No plugin-id branching, and no provider tables.** Like
  `../costcompass/frontend/src/lib/`, this code branches on plan/credential
  _shape_ (flat vs `program`, direct vault entry vs minted), never on a
  provider id literal. **Credential routing is server-authored**: each
  fetch-run entry carries a `credential` object
  (`{kind: "vault_key" | "oauth_mint" | "oauth_installation_grant" | "broker_queued",
sentinel_key?, mint_path?, grant_path?}`) the App Server builds from the
  plugin's `credential_routing()`. The CLI executes every kind above except
  `broker_queued` (direct vault entry first, then `oauth_mint`, then the
  two-leg `oauth_installation_grant`). A `broker_queued` entry is run by the
  provider's broker, not here: the CLI submits nothing for it and, after
  finalizing, polls `GET /fetch-runs/{id}` until it ends. It skips any kind it
  does not know with an
  `unsupported_credential_kind` synthetic — decided by the kind alone, never
  by the `subscription_only` marker, which answers a question about
  `vault_key` cards only. Adding an OAuth provider — or a new credential
  variant — never touches this tree, and a mechanism that ships on the server
  before this independently-versioned client learns it costs the user a quiet
  skip rather than a false "no credential configured" failure.

  `oauth_installation_grant` is the case that shows what "shape only" buys.
  It needs an extra App-Server round trip before the broker will mint, which
  reads as provider-specific until you notice the relay never looks inside the
  envelope it carries. Expressed as two paths the server authors (`grant_path`,
  then `mint_path`) it is just another shape, and this tree runs it with no
  idea GitHub is on the other end. A kind that seems to need a provider branch
  here is the signal to go looking for its routing-data form, not to add the
  branch.

- **Security.** Never log the vault password, decrypted keys, minted tokens,
  or the API key. The decrypted vault stays in process memory only — never
  written to disk. Neither secret is ever accepted as an argv value.
- **Every App Server reply must prove it's from the App Server.** A request
  crosses Cloudflare, a tunnel, and nginx, any of which can answer instead of
  the origin with any status. `Client._request` refuses a reply missing
  `X-CC-Server` before reading its status — see
  `../costcompass/client/macos/CLAUDE.md` for the full rationale (this is the
  CLI port of `APIClient.execute`).
- **Never store an unverified secret.** `auth login` proves the key against
  the server and `auth vault` proves the password actually decrypts the vault,
  each _before_ writing anything. This is not politeness: the earlier
  `auth login` prompted, wrote, and printed "Saved credentials" without
  checking, so a vault password typed at the API-key prompt was persisted in
  plaintext, silently destroyed the real key (`O_TRUNC`), and reported
  success. Any new secret-accepting command verifies first.

## Where secrets live

Resolution is **most-hardened first**, and every resolver returns the source
alongside the value so `auth status` can report which one won:

| Value          | 1st                   | 2nd                          | 3rd                          |
| -------------- | --------------------- | ---------------------------- | ---------------------------- |
| API key        | credential store      | `COSTCOMPASS_API_KEY`        | — never the file             |
| Vault password | credential store      | `COSTCOMPASS_VAULT_PASSWORD` | `vault_password` in the file |
| Base URL       | `COSTCOMPASS_API_URL` | `api_url` in the file        | built-in default             |

Consequence to keep in mind: because the store wins, an exported
`COSTCOMPASS_API_KEY` does **not** override a stored key. That is intended;
`auth status` exists so it is discoverable rather than mysterious.

`secrets.py` mirrors the macOS app's `SecretsStore` protocol but uses its own
service (`cc.costcompass.cli`, not `cc.costcompass.menubar`) so the two
clients never disturb each other's credentials. No usable backend is a
_fallback_, not an error — `store()` returns a `NullStore` and resolution
continues to env/file. Linux's many backends plug in through `keyring`'s entry
points; don't hand-roll per-OS code here.

`vault_password` in the config file is a deliberate last resort for machines
with no credential store. It is plaintext at rest — say so whenever
documenting it, and never present it as the default.

**Tests must never touch the real credential store or `~/.config`.**
`tests/conftest.py` has autouse fixtures that redirect both. They are autouse
because a test that forgets writes the developer's own secrets into their
login keychain — which has already happened once.

- **Testability.** `api.Client` and `BrokerClient` take an injectable
  `httpx.Client`; tests use `httpx.MockTransport`. Arg parsing lives in the
  pure `plan_action()` so it is unit-tested without a network.

## Intentional scope limits

- **No `prefetch` / auto-discovery.** The browser runs a best-effort
  per-plugin `prefetch` before each fetch (e.g. Google billing-table
  auto-discovery). The CLI skips it and relies on already-configured cards — a
  google card set up in the app refreshes fine; a brand-new project the CLI has
  never seen won't be auto-discovered.

GitHub Organization-App (installation) rows were listed here as unsupported.
They are not, and no credential kind is web-only any more — see the
`oauth_installation_grant` note under "No plugin-id branching" above. All
three GitHub row shapes refresh: PAT (direct vault entry), User App
(`oauth_mint`), and Organization App (the two-leg grant).

## Tests

```bash
./run-tests.sh      # pytest + the generated-file staleness check
uv run pytest       # tests only
```

The vault decrypt is cross-checked against `jwcrypto` (an independent JOSE
implementation) so the JWE format stays portable. The monorepo's
`./run-tests.sh` calls this script through its `client/plugin` symlink as its
**client** phase (`--client-only` / `--no-client`), skipping it when this repo isn't
checked out — so there is one list of test commands, not two.

## Formatting

Run `make` with no arguments for the list of targets; the list is generated from
the `Makefile` itself, so it cannot drift. `make fmt-check` is the gate to run
before a commit, `make fmt` rewrites in place.

Two formatters, split by language: ruff owns Python, prettier owns Markdown and
JSON. Both are pinned — ruff exactly in `pyproject.toml`'s dev group (tracking
the monorepo's `backend/requirements-dev.txt`), prettier in `tools/package-lock.json`
— because both tools change their output between releases, and an unpinned one
makes the gate answer differently per machine.

This tree formats itself. The monorepo's `.prettierignore` excludes
`client/plugin/` (this repo, symlinked) precisely so that it does not, which is
why these targets exist here rather than there.

Prettier's `package.json` and lockfile stay in `tools/`, not at the root. The root is
the plugin folder, and Claude Code installs a root lockfile's packages on every user's
machine; the plugin directory also holds such a plugin for manual review.

## The `scripts/costcompass` wrapper

It lives in `scripts/` because claude.ai and Cowork refuse a plugin that has a top-level
`bin/` directory. Do not move it back. It takes the directory above its own as the
plugin root, so it has to stay exactly one level below the root.

`scripts/costcompass` runs the CLI from an isolated virtualenv under
`~/.local/share/costcompass-plugin/`, **content-addressed**: the venv is named
for a digest of the code installed into it (`src/**.py` + `requirements.txt` +
`pyproject.toml`). Do not "simplify" this to key on `VERSION` — that is a
shadow state, since the CLI's version need not change when its code does, and a
shipped fix would then leave every existing venv silently running the old code.
It ignores any `costcompass` on PATH by design, and deliberately does **not**
trust `CLAUDE_PLUGIN_DATA`: in a Bash-tool process that variable carries
whatever plugin context the harness holds, which has been observed pointing at
an unrelated plugin's directory.

Bootstrapping needs **uv, or a Python 3.11+ on PATH** — uv is preferred because
it supplies its own interpreter; the fallback uses the newest `python3.x` it
finds, since a stock macOS `python3` is 3.9 and the locked dependencies don't
resolve for it. Neither present → a clear error, not a pip stack trace.

Three constraints the wrapper holds; break one and the failure is subtle, so
re-check them by hand if you touch it (they have no automated test):

- Bootstrap output goes to **stderr** — callers parse stdout as JSON, and a
  stray pip notice on the first run would corrupt it.
- A `mkdir` lock serializes concurrent first-runs; the skill may issue several
  CLI calls in one turn, and two cold bootstraps would otherwise clobber each
  other's venv.
- The venv's own `bin/costcompass` is created last (deps install first), so an interrupted
  build is retried rather than mistaken for a complete one.

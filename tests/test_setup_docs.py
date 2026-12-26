"""The setup the plugin tells people to do, and the older setup it still honors.

Anthropic's plugin directory objects to a plugin that has people put a
credential in an environment variable, documentation examples included. The
docs therefore lead to the OS credential store only. The CLI still reads the
two variables, so a machine set up that way before keeps working.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest

from costcompass import config, main, secrets

ROOT = Path(__file__).resolve().parents[1]
DOCS = [
    ROOT / "README.md",
    *sorted((ROOT / "commands").glob("*.md")),
    *sorted((ROOT / "skills").rglob("*.md")),
]

_CREDENTIAL = f"(?:{config.ENV_API_KEY}|{config.ENV_VAULT_PASSWORD})"
# Setting one of the variables (`export X`, `X=…`, `read X`) or expanding it.
_SETS_OR_EXPANDS = re.compile(
    rf"(?:export|read[^\n`]*)\s+{_CREDENTIAL}|{_CREDENTIAL}=|\$\{{?{_CREDENTIAL}"
)


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_docs_never_show_a_credential_in_an_environment_variable(doc: Path):
    assert _SETS_OR_EXPANDS.findall(doc.read_text()) == []


@pytest.mark.parametrize("command", ["auth login", "auth vault"])
def test_setup_guide_leads_to_the_credential_store(command: str):
    guide = (ROOT / "skills/spend/reference.md").read_text()
    assert f"> ${{CLAUDE_PLUGIN_ROOT}}/scripts/costcompass {command}" in guide


def test_a_machine_set_up_with_environment_variables_still_works(monkeypatch):
    monkeypatch.setenv(config.ENV_API_KEY, "key-from-env")
    monkeypatch.setenv(config.ENV_VAULT_PASSWORD, "password-from-env")
    store = secrets.NullStore()

    key = config.resolve_api_key(store)
    password = config.resolve_vault_password(store)

    assert (key.value, key.source) == ("key-from-env", config.SOURCE_ENV)
    assert (password.value, password.source) == (
        "password-from-env",
        config.SOURCE_ENV,
    )


def test_a_piped_vault_password_needs_no_configuration(monkeypatch):
    monkeypatch.delenv(config.ENV_VAULT_PASSWORD, raising=False)
    monkeypatch.setattr(secrets, "store", secrets.NullStore)
    monkeypatch.setattr("sys.stdin", io.StringIO("piped password\n"))

    assert main._read_vault_password() == "piped password"

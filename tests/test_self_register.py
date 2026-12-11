"""POST /api/register — lazy Entry-tier self-registration (see
docs/google-oauth-runbook.md, src.dashboard.self_register)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.dashboard import self_register


@pytest.fixture(autouse=True)
def _no_invite_link(monkeypatch):
    """#249: registration first checks for an invite link (sub#…) — none here, and no AWS call."""
    import src.dashboard.tenant_config as tc

    class _Empty:
        def get_item(self, **kw):
            return {}
    monkeypatch.setattr(tc, "_federated_table", lambda table=None: _Empty())


def _ev(claims, body=None):
    ev = {"requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
    if body is not None:
        ev["body"] = json.dumps(body)
    return ev


def test_rejects_without_identity():
    r = self_register.lambda_handler({}, None)
    assert r["statusCode"] == 401


def test_rejects_already_provisioned_identity():
    ev = _ev({"sub": "u", "custom:tenant": "acme"}, {"industries": ["crypto"]})
    r = self_register.lambda_handler(ev, None)
    assert r["statusCode"] == 409


@pytest.mark.parametrize("body", [None, {"industries": ["betting"]}, {"industries": ["nope"]}, {}])
def test_public_self_registration_is_withdrawn(monkeypatch, body):
    """#398 (owner 2026-12-11): no public self-serve. Without an invite every caller gets 403 and
    no tenant is ever created, whatever industries it asks for."""
    from src.dashboard import tenant_config as tc

    def _boom(*a, **k):
        raise AssertionError("self_register_entry_tenant must not be reachable")

    monkeypatch.setattr(tc, "self_register_entry_tenant", _boom)
    ev = _ev({"sub": "u", "email": "ops@example.com", "identities": "[{\"providerName\":\"Google\"}]"}, body)
    r = self_register.lambda_handler(ev, None)
    assert r["statusCode"] == 403
    assert json.loads(r["body"])["reason"] == "self-serve-withdrawn"


def test_password_account_cannot_self_register_an_email():
    """#262: once email is mutable, a password user could set any address; only a Google/Apple
    identity may map an email to a new tenant."""
    r = self_register.lambda_handler(
        _ev({"sub": "u", "email": "ops@example.com"}, {"industries": ["crypto"]}), None)
    assert r["statusCode"] == 403


def test_self_changed_unverified_email_cannot_self_register():
    r = self_register.lambda_handler(
        _ev({"sub": "u", "email": "ops@example.com", "identities": "[{}]", "email_verified": "false"},
            {"industries": ["crypto"]}), None)
    assert r["statusCode"] == 403

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import main  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "refresh_google_token", ROOT / "scripts" / "refresh_google_token.py"
)
refresh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(refresh)


def test_scopes_match_pipeline():
    assert refresh.SCOPES == main.GOOGLE_SCOPES


def test_client_config_from_old_token(tmp_path):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({
        "client_id": "id.apps.googleusercontent.com",
        "client_secret": "s3cret",
        "refresh_token": "expired",
        "token_uri": "https://oauth2.googleapis.com/token",
    }))
    config = refresh.client_config_from_token(token)["installed"]
    assert config["client_id"] == "id.apps.googleusercontent.com"
    assert config["client_secret"] == "s3cret"
    assert config["token_uri"] == "https://oauth2.googleapis.com/token"


def test_client_config_requires_client_credentials(tmp_path):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"refresh_token": "x"}))
    with pytest.raises(SystemExit):
        refresh.client_config_from_token(token)


def test_invalid_grant_gives_renewal_instructions(monkeypatch):
    from google.auth.exceptions import RefreshError

    monkeypatch.setenv("GOOGLE_OAUTH_TOKEN", json.dumps({
        "client_id": "id",
        "client_secret": "secret",
        "refresh_token": "expired",
        "token": "old",
        "expiry": "2000-01-01T00:00:00Z",
    }))

    def fail(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(main.Credentials, "refresh", fail)
    with pytest.raises(RuntimeError, match="refresh_google_token.py"):
        main.get_google_credentials()

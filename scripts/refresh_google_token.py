#!/usr/bin/env python3
"""Renew the Google OAuth token used by the pipeline (run on your own computer).

The workflow authenticates as you with a refresh token stored in the
``GOOGLE_OAUTH_TOKEN`` repository secret. When Google rejects it
(``invalid_grant: Token has been expired or revoked``) the only fix is a new
browser consent, which no CI job can do for you. This script makes that a
single command:

    pip install google-auth-oauthlib
    python scripts/refresh_google_token.py --upload --run

1. Opens the Google consent page in your browser (sign in with the account
   that owns the Drive folder and the spreadsheet).
2. Writes the new ``token.json`` (git-ignored, mode 600).
3. ``--upload``: stores it in the ``GOOGLE_OAUTH_TOKEN`` secret via ``gh``.
4. ``--run``: starts the "Daily arXiv Physics Review to Drive" workflow.

OAuth client: ``--client-secrets credentials.json`` (the Desktop-app client
JSON downloaded from Google Cloud Console). Without it, the script uses
``credentials.json`` in the current directory, or else the client ID/secret
stored in an existing ``token.json`` (which is what an expired token still
contains).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Must match main.GOOGLE_SCOPES (checked by tests/test_refresh_google_token.py).
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]
SECRET_NAME = "GOOGLE_OAUTH_TOKEN"
WORKFLOW_FILE = "arxiv_daily.yml"


def client_config_from_token(token_path: Path) -> dict:
    """Build an installed-app client config from an existing token.json."""
    data = json.loads(token_path.read_text())
    client_id = data.get("client_id")
    client_secret = data.get("client_secret")
    if not client_id or not client_secret:
        raise SystemExit(
            f"{token_path} has no client_id/client_secret; pass --client-secrets "
            "with the OAuth client JSON from Google Cloud Console."
        )
    return {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": data.get("token_uri") or "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }


def resolve_client_config(client_secrets: str | None, from_token: str | None) -> dict:
    if client_secrets:
        return json.loads(Path(client_secrets).read_text())
    if from_token:
        return client_config_from_token(Path(from_token))
    if Path("credentials.json").is_file():
        return json.loads(Path("credentials.json").read_text())
    if Path("token.json").is_file():
        return client_config_from_token(Path("token.json"))
    raise SystemExit(
        "No OAuth client found. Pass --client-secrets PATH (Desktop-app client "
        "JSON from Google Cloud Console) or --from-token PATH (an old token.json)."
    )


def run_gh(args: list[str], *, stdin: str | None = None) -> None:
    if not shutil.which("gh"):
        raise SystemExit("GitHub CLI `gh` not found; install it and run `gh auth login`.")
    subprocess.run(["gh", *args], input=stdin, text=True, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--client-secrets", help="OAuth client JSON (Desktop app)")
    parser.add_argument("--from-token", help="reuse the client ID/secret in this token.json")
    parser.add_argument("--output", default="token.json", help="where to write the new token")
    parser.add_argument("--upload", action="store_true", help=f"store it in the {SECRET_NAME} secret")
    parser.add_argument("--run", action="store_true", help="start the workflow afterwards")
    parser.add_argument("--repo", help="OWNER/REPO for gh (default: this clone's remote)")
    args = parser.parse_args(argv)

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise SystemExit("Missing dependency: pip install google-auth-oauthlib")

    config = resolve_client_config(args.client_secrets, args.from_token)
    flow = InstalledAppFlow.from_client_config(config, SCOPES)
    # prompt=consent forces Google to issue a new refresh token.
    credentials = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not credentials.refresh_token:
        raise SystemExit("Google returned no refresh token; nothing was saved.")

    token_json = credentials.to_json()
    output = Path(args.output)
    output.write_text(token_json)
    os.chmod(output, 0o600)
    print(f"Saved new token to {output}")

    repo_args = ["--repo", args.repo] if args.repo else []
    if args.upload:
        run_gh(["secret", "set", SECRET_NAME, *repo_args], stdin=token_json)
        print(f"Updated repository secret {SECRET_NAME}")
    if args.run:
        run_gh(["workflow", "run", WORKFLOW_FILE, "--ref", "main", *repo_args])
        print("Started the workflow; check the Actions tab.")

    print(
        "Note: if the OAuth consent screen is in 'Testing' status, this token "
        "expires again in 7 days. Publish the app ('In production') to avoid that."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

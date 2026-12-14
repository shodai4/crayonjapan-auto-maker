"""Re-issue the Drive token (``drive_token.json``) with one browser sign-in.

Run it from the repository root, in the folder that holds ``client_secret.json``::

    run_local.bat --auth          # first: the YouTube token (token.json)
    .venv\\Scripts\\python.exe scripts\\auth_drive.py

Why this exists: ``load_drive_credentials(force_authorize=True)`` is only called
from the tests, so a PC that already holds an old ``drive_token.json`` has no
way to replace it without deleting the file by hand. This script always asks
Google for a new one, keeps it in the same file the workflow expects, and then
proves it works by listing ``01_RAW_VIDEO``.

It never prints a token. The whole content of ``drive_token.json`` is what goes
into the ``GDRIVE_TOKEN_JSON`` repository secret.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import drive_sync  # noqa: E402  (after the path fix above)


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv()

    if not os.path.exists(drive_sync.CLIENT_SECRET_PATH):
        print(
            f"{drive_sync.CLIENT_SECRET_PATH} is not here. Run this from the repository "
            "root, next to the OAuth client JSON.",
            file=sys.stderr,
        )
        return 2

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(
        drive_sync.CLIENT_SECRET_PATH, list(drive_sync.DRIVE_SCOPES)
    )
    # prompt="consent" is what guarantees a refresh_token even when this Google
    # account already granted the scopes once; without it Google may answer with
    # an access token only, which the CI run cannot use.
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        print(
            "Google returned no refresh_token, so this file would not keep a CI run "
            "alive. Run it again.",
            file=sys.stderr,
        )
        return 1

    with open(drive_sync.DRIVE_TOKEN_PATH, "w", encoding="utf-8") as token_file:
        token_file.write(creds.to_json())
    print(f"{drive_sync.DRIVE_TOKEN_PATH} saved (scope: {', '.join(drive_sync.DRIVE_SCOPES)})")

    try:
        service = drive_sync.build_drive_service(credentials=creds)
        folders = drive_sync.load_drive_folders()
        items = drive_sync.list_pending_raw_items(service, folders.raw)
    except drive_sync.MissingFolderIdError as exc:
        print(f"Token saved, but the folder check was skipped: {exc}", file=sys.stderr)
        return 0
    except Exception as exc:  # noqa: BLE001 - the message is the whole point
        print(f"Token saved, but Drive refused it: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"Drive OK: {len(items)} item(s) waiting in 01_RAW_VIDEO")
    print(
        "Next: put the whole content of drive_token.json into the GDRIVE_TOKEN_JSON "
        "repository secret, together with a fresh YOUTUBE_TOKEN_JSON."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

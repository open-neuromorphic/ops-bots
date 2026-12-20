import os
from typing import List

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

import config


def get_credentials(token_file: str, scopes: List[str], allow_interactive: bool = True) -> Credentials:
    """Gets valid user credentials from storage or runs interactive OAuth if permitted."""
    creds = None
    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, scopes)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif allow_interactive:
            flow = InstalledAppFlow.from_client_secrets_file(config.CREDENTIALS_FILE, scopes)
            creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
        else:
            raise RuntimeError(
                f"Google credentials missing or expired at '{token_file}'. "
                "Run 'python interactive_setup.py' interactively to re-authenticate."
            )

        with open(token_file, "w") as token:
            token.write(creds.to_json())

    return creds

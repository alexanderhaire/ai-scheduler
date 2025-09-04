
from __future__ import annotations
import os, pathlib, sys
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request

SCOPES = ["https://www.googleapis.com/auth/calendar"]
CRED = pathlib.Path("credentials.json")
TOK = pathlib.Path("token.json")

def main():
    if not CRED.exists():
        print("Put credentials.json in this folder first.")
        sys.exit(1)
    creds = None
    if TOK.exists():
        creds = Credentials.from_authorized_user_file(str(TOK), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(CRED), SCOPES)
            creds = flow.run_local_server(port=0)
        TOK.write_text(creds.to_json())
        print("token.json written.")
if __name__ == "__main__":
    main()

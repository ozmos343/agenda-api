#!/usr/bin/env python3
"""Open a one-shot google oauth provisioning window for agenda-api.

Run on the ec2 box (where the .env with GOOGLE_CLIENT_ID/SECRET
lives):  cd /home/ubuntu/agenda && set -a; . ./.env; set +a;
python3 provision.py

Writes a random state file (mode 600, valid 30 minutes) and prints
the consent URL for oz to tap. Google redirects to
/agenda/oauth/callback, which validates state, exchanges the code,
and stores the refresh token mode 600. The window closes itself:
callback is inert once a refresh token exists or state expires.
"""

import os
import secrets
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import REDIRECT_URI, SCOPE, client_configured, refresh_token, state_file


def main():
    if not client_configured():
        print("GOOGLE_CLIENT_ID/SECRET not in env — add the dedicated "
              "oauth client to .env first (see README).", file=sys.stderr)
        return 1
    if refresh_token():
        print("already provisioned; delete the token file to redo.",
              file=sys.stderr)
        return 1
    state = secrets.token_urlsafe(32)
    os.makedirs(os.path.dirname(state_file()), exist_ok=True)
    fd = os.open(state_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(state + "\n")
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })
    print("oz taps this within 30 minutes (choose the kybalious account):")
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

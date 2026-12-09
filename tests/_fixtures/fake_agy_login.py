#!/usr/bin/env python3
"""Stand-in for `agy acp --login --gemini-dir <dir>`: prints a Google
authorize link, reads the pasted code from stdin, and on success writes the
token file where agy keeps it. FAKE_AGY_LOGIN_MODE picks the path:

  ok (default)  accept any code, write the token, "Logged in as …", exit 0
  bad_code      reject the code: print agy's complaint, exit 1
  no_token      exit 0 without writing the token (a login that did not land)
  no_url        print nothing useful and wait (no link to scrape)
  hang          print the link, then never read the code
"""
import os
import sys
import time

argv = sys.argv[1:]
gemini = argv[argv.index("--gemini-dir") + 1]
mode = os.environ.get("FAKE_AGY_LOGIN_MODE", "ok")
assert os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", "auto-update must be off"

if mode == "no_url":
    print("starting…", flush=True)
    time.sleep(3600)

print("\x1b[1mOpen this link in a browser to sign in:\x1b[0m", flush=True)
print(
    "https://accounts.google.com/o/oauth2/v2/auth?client_id=fake&code_challenge=SECRETCHALLENGE&state=s",
    flush=True,
)
print("Then paste the code here:", flush=True)
if mode == "hang":
    time.sleep(3600)

code = sys.stdin.readline().strip()
if mode == "bad_code" or not code:
    print("error: oauth2: \"invalid_grant\" \"Malformed auth code.\"", flush=True)
    sys.exit(1)
if mode != "no_token":
    os.makedirs(os.path.join(gemini, "antigravity-cli"), exist_ok=True)
    with open(os.path.join(gemini, "antigravity-cli", "antigravity-oauth-token"), "w") as f:
        f.write('{"token":"fake"}')
print("Logged in as person@example.com.", flush=True)
sys.exit(0)

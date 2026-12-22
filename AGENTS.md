# Notes for the next session

- `megaup.py` is the whole tool (standard library only, must run on macOS's
  Python 3.9). `test_megaup.py` covers it without network or browser.
- Usage is in `README.md`.

## Why it is not fully unattended (checked 2026-12-22)

- `megaup.net` pages answer plain HTTP clients. `download.megaup.net`, which
  serves the files, returns 403 with `cf-mitigated: challenge`.
- Decision: do not defeat that check (no stealth browsers, solver services or
  reused clearance cookies). The user passes it in their own browser.
- <https://megaup.net/api> documents an API with `/api/v2/file/download`, which
  would allow unattended downloads. All `/api/v2/` paths tried returned 404
  without keys, so it looks switched off, and the docs describe it as covering
  files "in the currently authorised account". If MegaUp support confirms it
  works, add it as a second mode, with keys read from the environment.

## Not yet verified

- A real download through a real browser. The end-to-end run used a stand-in
  for `open`. File matching assumes links look like `/<id>/<file name>`; when
  the saved name differs, the script asks.

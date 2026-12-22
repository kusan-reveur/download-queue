# Notes for the next session

- `download_queue.py` is the whole tool (standard library only, must run on macOS's
  Python 3.9). `test_download_queue.py` covers it without network or browser, and
  writes its own small RAR files because macOS has no RAR creator.
- It started as a MegaUp tool (`megaup.py`) but accepts links from any site. The
  record of finished links, `.download-queue.json` in the output folder, was
  called `.megaup-done.json`; `load_state()` renames an old one.
- Usage is in `README.md`. `urls.txt` is the user's link list and is ignored by
  git, like `downloads/`.

## Recognising downloads

- `Queue.decide()` has the rules. Time is the basis because it works in every
  browser; name and source site confirm it or raise a doubt. Ask when in doubt.
- People often have other downloads running. Never touch what was in the folder
  or in progress at the start, unless they say yes in `adopt()`.
- `Queue.look()` follows a download through the browser's rename by inode, with
  its final name as a fallback. That keeps the real start time.
- Partial files: Chrome and Brave `name.crdownload` or `Unconfirmed 123.crdownload`,
  Firefox `name.random.zip.part`, Safari a `name.download` folder.
- Seen with Safari 27.2 on macOS: the `.download` folder already carries the
  `kMDItemWhereFroms` attribute, `[file address, page's site]`. For a MegaUp file
  the page's site is `download.megaup.net` and the file is on another domain.
  Brave records one entry, a site without a path.
- `is_gone()` only contacts MegaUp. On other sites a request could use up a
  one-time link.

## RAR extraction: do not trust unar's exit code alone

Archives are deleted after extraction, so these unar 1.10.7 behaviours matter.
Both lose data silently if ignored, and both have tests:

- If the last part is missing and the split falls between two files, unar
  reports success. `is_last_volume()` reads the end marker in the RAR file to
  see whether another part follows.
- With unpadded names, unar only finds `part1` to `part9`. `extract()` gives it
  a temporary folder of links with padded names.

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

## Windows

Not supported; the script says so and stops. It would need:

- `read_commands()`: `select` cannot wait for the keyboard on Windows.
- `extract()`: symbolic links need special rights there, and `unar` is hard to
  get, so probably 7-Zip or UnRAR. Check again how those treat missing parts.

## Not yet verified

- Linux.

- A real download through a real browser. The end-to-end run used a stand-in
  for `open` that imitates Safari's files and attributes.
- Compressed RAR files. The generated test files are uncompressed.

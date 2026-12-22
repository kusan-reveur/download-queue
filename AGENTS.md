# Notes for the next session

- `download_queue.py` is the whole tool (standard library only, must run on macOS's
  Python 3.9). `test_download_queue.py` covers it without network or browser, and
  writes its own small RAR files because macOS has no RAR creator.
- It started as a MegaUp tool (`megaup.py`) but accepts links from any site. The
  record of finished links, `.download-queue.json` in the output folder, was
  called `.megaup-done.json`; `load_state()` renames an old one.
- Usage is in `README.md`. `urls.txt` is in the repository but must stay empty
  there: it is where people put their own links. The author's copy has
  `git update-index --skip-worktree urls.txt` set, so edits do not show up.
- GitHub runs the tests on Windows, Linux and macOS (`.github/workflows`). With
  `CI` set, a test checks that an extractor was found, so none is skipped unseen.

## Releases

The README links to `download-queue.zip` in the latest release, so every release
needs a file with that name. Build it from the tag with `git archive`, never from
the folder: that keeps the author's own `urls.txt` out and the launcher
executable. Push `main` and let GitHub's tests pass first.

```bash
git tag v1.1 && git push origin v1.1
git archive --format=zip --prefix=download-queue/ -o /tmp/download-queue.zip v1.1 README.md LICENSE download_queue.py start-mac.command start-windows.bat urls.txt
gh release create v1.1 /tmp/download-queue.zip --verify-tag --title "Download queue 1.1" --notes "What changed"
```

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

## Progress line and warnings

- In `Queue`, print with `self.say()`, never `print()`, or the message mixes with
  the live line. The line is only shown in a real terminal, and not while a
  question is open.
- The full size comes from `DownloadEntryProgressTotalToLoad` in the `Info.plist`
  of Safari's `.download` folder. If it is missing, only size and speed appear.
- A gap in the measurements (sleep, a long extraction) restarts the 2 minutes, so
  it causes no false warning.
- One download at a time is deliberate: most sites allow only one, so the next
  link opens when the last one has finished. `--tabs` is there for other sites.

## RAR extraction: do not trust the exit code alone

Archives are deleted after extraction, so silent failures lose data. The archive
tests run with every extractor that is installed.

- unar 1.10.7 reports success if the last part is missing and the split falls
  between two files. `is_last_volume()` reads the end marker in the RAR file to
  see whether another part follows. 7-Zip reports the missing part itself.
- With unpadded names, unar only finds `part1` to `part9`. `link_parts()` gives
  it links with padded names.
- Homebrew's `p7zip` and `sevenzip` both leave out the RAR decoder. They open RAR
  files but cannot unpack compressed ones. `find_extractors()` checks for the
  decoder in the output of `7z i`.
- The order is 7-Zip, Keka, unrar, unar. The author wants Keka before unar.
- Keka (`Keka --cli unrar`) is sandboxed and refuses every folder that is not in
  its File Access settings, with exit code 2 and "no file access". Then
  `extract()` goes on to the next program. Do not work around the sandbox. The
  links to the parts are inside the output folder so that Keka can read them.
- To run the archive tests with Keka, use a temporary folder it may use:
  `TMPDIR=~/some-folder python3 -m unittest`. Elsewhere they are skipped. All
  passed with Keka 1.6.8. GitHub tests the same commands with plain unrar on
  Linux, because Keka cannot be given access there.

## Windows

- `Keyboard` reads in a thread, because `select` cannot wait for the keyboard.
- Symbolic links need special rights, so `link_parts()` falls back to hard links,
  then to the original names.
- Virus scanners and browsers can hold a finished file for a moment:
  `patiently()` retries, and `finish()` tries again on the next round.
- The source site is in the `Zone.Identifier` stream of a file.
- `start-windows.bat` needs CRLF line endings; `.gitattributes` keeps them.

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

- Real browsers on Windows and Linux. The tests imitate their files.
- Recognising a real download by time or source. An earlier version, which went
  by name only, has finished real downloads on macOS.
- The percentage with a real Safari download. The key name comes from other
  tools that read Safari's files, and the tests imitate the folder.
- Double-clicking the launchers. The tests run them directly.
- Compressed RAR files. The generated test files are uncompressed.

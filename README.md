# MegaUp download queue

Works through a text file of MegaUp links and collects the files in one folder.
You do the part MegaUp reserves for a person (the Cloudflare check and the
download button); the script does the rest.

```bash
python3 megaup.py urls.txt downloads
```

`urls.txt` has one link per line. Blank lines and lines starting with `#` are
ignored. It needs Python 3.9 or newer on macOS or Linux, and `unar` to extract
RAR files (`brew install unar`).

For each link the script:

1. skips it if it is already done, or if MegaUp says the file was deleted
2. opens it in your default browser and shows a notification (macOS)
3. waits for the finished file in `~/Downloads`
4. moves it to the output folder, never overwriting, and opens the next link
5. extracts RAR files and deletes the archives

A file whose name does not match the link is never moved without asking you.
While it runs, type `s` to skip, `r` to reopen the page or `q` to quit. Run the
same command again to continue where you stopped.

## RAR files

- A single `.rar` is extracted as soon as it is downloaded. For
  `name.part1.rar`, `name.part2.rar`, ... (or `name.rar`, `name.r00`, ...) the
  script waits until every part is there.
- One file or folder inside goes straight to the output folder. Several get a
  folder named after the archive.
- Archives are deleted for good, not moved to the Trash, and only when all parts
  are there and extraction had no errors. Otherwise they are kept, and the
  summary at the end says why.
- Password-protected archives are kept. Extract them with
  `unar -p PASSWORD name.part1.rar`.
- Only files the script downloaded are touched, not other archives in the folder.

## Options

| Option | Meaning |
| --- | --- |
| `--tabs 3` | Keep three links open at once, so you can start several in one go |
| `--browser "Brave Browser"` | Use another browser than the default |
| `--watch DIR` | Folder your browser saves to, if it is not `~/Downloads` |
| `--no-check` | Open links even if MegaUp reports them as deleted |

If macOS denies access to `~/Downloads`, allow your terminal under System
Settings > Privacy & Security > Files and Folders.

Tests: `python3 -m unittest -q`

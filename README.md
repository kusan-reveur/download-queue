# Download queue

Works through a list of download links and collects the files in one folder.

It is for sites where a person has to start each download, for example because
of a button, a waiting time or a "are you human?" check. You do that part in your
own browser. The script opens the links one after another, recognises each
download, waits for it, moves it, and extracts RAR files. It does not get past
such checks for you.

Works on macOS, Windows and Linux with Python 3.9 or newer.

## Install

1. Download
   [download-queue.zip](https://github.com/kusan-reveur/download-queue/releases/latest/download/download-queue.zip)
   and unzip it.
2. If you do not have Python, install it from
   [python.org](https://www.python.org/downloads/).
3. To extract RAR files, install one more program. See [RAR files](#rar-files).

## Use

Put your links in `urls.txt`, one per line. Then double-click `start-mac.command`
or `start-windows.bat`, or run this in a terminal:

```bash
python3 download_queue.py
```

In a Windows terminal, use `py download_queue.py`.

Your system may block the double-click the first time. On macOS, allow it under
System Settings > Privacy & Security > Open Anyway. On Windows, choose More info >
Run anyway.

The files end up in a `downloads` folder. To use other names:
`python3 download_queue.py my-links.txt my-folder`. Blank lines and lines
starting with `#` are ignored.

For each link the script:

1. skips it if it is already done, or if MegaUp says the file was deleted
2. opens it in your default browser and notifies you
3. recognises the download you start and waits until it is finished
4. moves it to the output folder, never overwriting, and opens the next link
5. extracts RAR files and deletes the archives (or keeps them, with `--keep`)

The last line shows the size, the speed and how many links are done. In Safari it
also shows the percentage and the time left; other browsers do not tell the full
size. If a download has not grown for 2 minutes, or disappears because it was
cancelled, the script notifies you.

While it runs, type `s` to skip, `r` to reopen the page or `q` to quit. Run the
same command again to continue where you stopped.

## How it recognises a download

- **Time:** it started within 10 minutes of opening the link.
- **Name:** it fits the file name in the link, if the link has one.
- **Site:** it comes from the link's site. Browsers on macOS and Windows usually
  record this.

If these leave doubt, the script asks which link the file is for. Type the
number, `y` or `n`. Other downloads carry on meanwhile, and the file stays where
it is until you answer.

Files and downloads that were there before you started the script are left alone.
The exception is one whose name fits a link, for example after a restart: the
script then asks at the start whether to use it.

## RAR files

Extracting needs one more program. Without it, archives are simply kept.

| System | Install |
| --- | --- |
| Windows | [7-Zip](https://www.7-zip.org), or `winget install 7zip.7zip` |
| macOS | `brew install unar`, or the app [Keka](https://www.keka.io) |
| Linux | `unar` or `unrar`, for example `sudo apt install unar` |

If you have several, the order is 7-Zip, Keka, `unrar`, `unar`. Homebrew's 7-Zip
cannot unpack RAR files, so the script passes over it.

Keka may only use folders you allow. Add your download folder once in Keka >
Settings > File Access. Until then the script uses the next program.

- A single `.rar` is extracted as soon as it is downloaded. For
  `name.part1.rar`, `name.part2.rar`, ... (or `name.rar`, `name.r00`, ...) the
  script waits until every part is there.
- One file or folder inside goes straight to the output folder. Several get a
  folder named after the archive.
- Archives are deleted for good, not moved to the Trash. Use `--keep` to keep
  them.
- They are only deleted when all parts are there and extraction had no errors.
  Otherwise they are kept, and the summary at the end says why.
- Password-protected archives are kept. Extract them yourself, for example with
  `unar -p PASSWORD name.part1.rar`.
- Only files the script downloaded are touched, not other archives in the folder.

## Options

| Option | Meaning |
| --- | --- |
| `--tabs 3` | Keep three links open at once, so you can start several in one go |
| `--browser "Brave Browser"` | Use another browser. Outside macOS, give its program file |
| `--watch DIR` | Folder your browser saves to, if it is not `Downloads` in your home folder |
| `--keep` | Keep RAR files after extracting them |
| `--no-check` | Open MegaUp links even if MegaUp reports them as deleted |

## Tips

- In Safari, turn off Settings > General > Open "safe" files after downloading,
  or it may unpack ZIP files before the script sees them.
- If macOS denies access to `~/Downloads`, allow your terminal under System
  Settings > Privacy & Security > Files and Folders.
- If you commit to your own copy of this repository, first run
  `git update-index --skip-worktree urls.txt`, so your links stay out of it.

Tests: `python3 -m unittest`. Licence: [MIT](LICENSE).

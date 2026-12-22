# Download queue

Works through a text file of download links and collects the files in one folder.
You start each download in your own browser, including any check the site has for
people (such as MegaUp's Cloudflare check). The script does the rest.

Put your links in `urls.txt`, one per line, and run:

```bash
python3 download_queue.py
```

The files end up in a `downloads` folder next to it. To use other names:
`python3 download_queue.py my-links.txt my-folder`. Links can be from any
website. Blank lines and lines starting with `#` are ignored.

It needs Python 3.9 or newer, and `unar` to extract RAR files
(`brew install unar`). It is tested on macOS. Linux should work but is untested,
and Windows is not supported yet.

For each link the script:

1. skips it if it is already done, or if MegaUp says the file was deleted
2. opens it in your default browser and shows a notification (macOS)
3. recognises the download you start and waits until it is finished
4. moves it to the output folder, never overwriting, and opens the next link
5. extracts RAR files and deletes the archives

While it runs, type `s` to skip, `r` to reopen the page or `q` to quit. Run the
same command again to continue where you stopped.

## How it recognises a download

- **Time:** it started within 10 minutes of opening the link.
- **Name:** it fits the file name in the link, if the link has one.
- **Site:** it comes from the link's site. macOS browsers record this.

If these leave doubt, the script asks which link the file is for. Type the
number, `y` or `n`. Other downloads carry on meanwhile, and the file stays where
it is until you answer.

Files and downloads that were there before you started the script are left alone.
The exception is one whose name fits a link, for example after a restart: the
script then asks at the start whether to use it.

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
| `--no-check` | Open MegaUp links even if MegaUp reports them as deleted |

In Safari, turn off Settings > General > Open "safe" files after downloading, or
it may unpack ZIP files before the script sees them.

If macOS denies access to `~/Downloads`, allow your terminal under System
Settings > Privacy & Security > Files and Folders.

Tests: `python3 -m unittest -q`

#!/usr/bin/env python3
"""Work through a list of MegaUp links using your own browser.

MegaUp's download host shows a Cloudflare check that is meant for a person, so
this script does not try to get past it. It opens each link in your normal
browser, you pass the check and press download, and the script does the rest:
it waits for the file, moves it to the output folder, records it and opens the
next link. RAR files are extracted once every part is there, then deleted.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

POLL_SECONDS = 1.0
PARTIAL_SUFFIXES = (".crdownload", ".part", ".download")
STATE_NAME = ".megaup-done.json"
HELP = "Commands: s = skip, r = reopen (add a number for a specific link), q = quit"


# --- Links -----------------------------------------------------------------

def parse_links(text: str) -> tuple[list[str], list[str]]:
    """Return (unique MegaUp links in order, lines that are not MegaUp links)."""
    links: list[str] = []
    bad: list[str] = []
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parts = urlsplit(line)
            host = parts.hostname or ""
        except ValueError:
            bad.append(line)
            continue
        is_megaup = host == "megaup.net" or host.endswith(".megaup.net")
        if parts.scheme not in ("http", "https") or not is_megaup or not parts.path.strip("/"):
            bad.append(line)
        elif line not in links:
            links.append(line)
    return links, bad


def expected_name(url: str) -> str | None:
    """MegaUp links look like /<id>/<file name>; the name part is optional."""
    segments = [s for s in urlsplit(url).path.split("/") if s]
    return unquote_plus(segments[1]) if len(segments) > 1 else None


def normalise(name: str) -> str:
    """Ignore case, punctuation and the ' (1)' browsers add to duplicates."""
    stem, ext = os.path.splitext(name)
    stem = re.sub(r"\s*\(\d+\)$", "", stem)
    return re.sub(r"[\W_]+", "", stem + ext).casefold()


def is_gone(url: str) -> bool:
    """True if MegaUp's public file page says the file no longer exists."""
    request = urllib.request.Request(url, headers={"User-Agent": "megaup-queue/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20):
            return False
    except urllib.error.HTTPError as error:
        return error.code in (404, 410)
    except OSError:
        return False  # Unclear: let the browser show what is going on.


# --- Files -----------------------------------------------------------------

def finished_files(folder: Path) -> dict[str, tuple[int, int]]:
    """Map file name -> (size, mtime) for files no browser is still writing."""
    names = set(os.listdir(folder))
    found = {}
    for name in names:
        if name.startswith(".") or name.lower().endswith(PARTIAL_SUFFIXES):
            continue
        if any(name + suffix in names for suffix in PARTIAL_SUFFIXES):
            continue
        path = folder / name
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if path.is_file() and info.st_size:
            found[name] = (info.st_size, info.st_mtime_ns)
    return found


def move_without_overwriting(source: Path, folder: Path) -> Path:
    if source.parent.resolve() == folder.resolve():
        return source
    target = folder / source.name
    number = 1
    while target.exists():
        target = folder / f"{source.stem} ({number}){source.suffix}"
        number += 1
    shutil.move(str(source), str(target))
    return target


def load_state(path: Path) -> dict[str, str]:
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def save_state(path: Path, done: dict[str, str]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(done, indent=2, ensure_ascii=False), "utf-8")
    temporary.replace(path)


# --- RAR archives ----------------------------------------------------------

def archive_sets(names) -> dict[str, dict[int, str]]:
    """Group RAR volumes: {set name: {part number: file name}}.

    Covers name.rar, name.part1.rar + name.part2.rar, and name.rar + name.r00,
    also when a browser saved a part as "name.part1 (1).rar".
    """
    sets: dict[str, dict[int, str]] = {}
    for name in names:
        modern = re.fullmatch(r"(.+)\.part(\d+)(?: ?\(\d+\))?\.rar", name, re.IGNORECASE)
        classic = re.fullmatch(r"(.+)\.(?:rar|r(\d\d))", name, re.IGNORECASE)
        if modern:
            sets.setdefault(modern[1] + ".part*.rar", {})[int(modern[2])] = name
        elif classic:
            sets.setdefault(classic[1] + ".rar", {})[int(classic[2]) + 2 if classic[2] else 1] = name
    return sets


def is_last_volume(path: Path) -> bool | None:
    """Read the RAR end marker: True if no part follows, None if unreadable.

    This matters because unar reports success when the last part is missing and
    the split happens to fall between two files.
    """
    def number(data: bytes, at: int) -> tuple[int, int]:  # RAR 5 variable-length integer
        value = shift = 0
        while True:
            value |= (data[at] & 127) << shift
            at, shift = at + 1, shift + 7
            if data[at - 1] < 128:
                return value, at

    try:
        with path.open("rb") as file:
            signature = file.read(7)
            if signature == b"Rar!\x1a\x07\x00":  # RAR 1.5 to 4
                while True:
                    head = file.read(7)
                    kind, flags = head[2], int.from_bytes(head[3:5], "little")
                    size = int.from_bytes(head[5:7], "little")
                    if kind == 0x7B:
                        return not flags & 1
                    if size < 7 or (kind == 0x73 and flags & 0x80):  # Damaged or encrypted
                        return None
                    rest = file.read(size - 7)
                    data = int.from_bytes(rest[:4], "little") if flags & 0x8000 else 0
                    if kind == 0x74 and flags & 0x100:  # File over 4 GB
                        data += int.from_bytes(rest[25:29], "little") << 32
                    file.seek(data, os.SEEK_CUR)
            if signature + file.read(1) != b"Rar!\x1a\x07\x01\x00":
                return None
            while True:  # RAR 5
                head = file.read(7)
                size, at = number(head, 4)
                file.seek(at - len(head), os.SEEK_CUR)
                block = file.read(size)
                kind, at = number(block, 0)
                flags, at = number(block, at)
                if kind == 4:  # Encrypted
                    return None
                if flags & 1:
                    at = number(block, at)[1]
                data = 0
                if flags & 2:
                    data, at = number(block, at)
                if kind == 5:
                    return not number(block, at)[0] & 1
                file.seek(data, os.SEEK_CUR)
    except IndexError:  # The file ended early.
        return None


def extract(title: str, parts: dict[int, str], output: Path) -> tuple[Path | None, str]:
    """Extract a complete set. Return (what was created, "") or (None, reason)."""
    folder_name = re.sub(r"(\.part\*)?\.rar$", "", title)
    temporary = Path(tempfile.mkdtemp(prefix=".extracting-", dir=output))
    links = Path(tempfile.mkdtemp(prefix="megaup-"))
    try:
        # unar only finds parts whose numbers have equally many digits: from
        # part1.rar it stops at part9.rar, sometimes without an error. So give
        # it links with padded names instead of the files themselves.
        width = len(str(max(parts)))
        for number, name in parts.items():
            if title.endswith(".part*.rar"):
                link = f"archive.part{number:0{width}}.rar"
            else:
                link = "archive.rar" if number == 1 else f"archive.r{number - 2:02}"
            (links / link).symlink_to(output / name)
        first = min(links.iterdir(), key=lambda link: (link.suffix != ".rar", link.name))
        content = temporary / folder_name
        content.mkdir()
        result = subprocess.run(
            ["unar", "-no-directory", "-no-recursion", "-force-rename", "-output-directory", str(content), str(first)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        if "requires a password" in result.stdout:
            return None, "it needs a password"
        entries = list(content.iterdir())
        if result.returncode or not entries:
            lines = result.stdout.replace(str(first), parts[1]).strip().splitlines() or ["no output"]
            return None, f"unar failed: {next((line for line in lines if 'ailed' in line), lines[-1]).strip()}"
        # One file or folder goes straight to the output; more get a folder.
        return move_without_overwriting(entries[0] if len(entries) == 1 else content, output), ""
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
        shutil.rmtree(links, ignore_errors=True)  # Removes the links, not the files.


# --- Desktop ---------------------------------------------------------------

def open_in_browser(url: str, app: str | None = None) -> None:
    if sys.platform == "darwin":
        command = ["open"] + (["-a", app] if app else []) + [url]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode:
            raise SystemExit(f"Could not open the browser: {result.stderr.strip()}")
    elif not webbrowser.get(app).open(url):
        raise SystemExit("Could not open a browser.")


def notify(message: str) -> None:
    if sys.platform != "darwin":
        return
    script = ["on run argv", 'display notification (item 1 of argv) with title "MegaUp queue"', "end run"]
    arguments = [part for line in script for part in ("-e", line)]
    subprocess.run(["osascript", *arguments, message], capture_output=True)


def ask(question: str) -> str:
    try:
        return input(question).strip().lower()
    except EOFError:
        return ""


# --- Queue -----------------------------------------------------------------

class Queue:
    def __init__(self, links, watch, output, tabs=1, check=True,
                 opener=open_in_browser, gone=is_gone, notifier=notify, asker=ask):
        self.watch, self.output = Path(watch), Path(output)
        self.tabs, self.check = tabs, check
        self.opener, self.gone_check, self.notifier, self.asker = opener, gone, notifier, asker
        self.state_path = self.output / STATE_NAME
        self.done = load_state(self.state_path)
        self.total = len(links)
        self.numbers = {url: i for i, url in enumerate(links, 1)}
        self.waiting = [url for url in links if url not in self.done]
        self.active: list[str] = []
        self.skipped: list[str] = []
        self.gone: list[str] = []
        self.known = finished_files(self.watch)  # Already there; not ours.
        self.last_scan: dict[str, tuple[int, int]] = {}
        self.can_extract = shutil.which("unar") is not None
        self.archives_changed = True
        self.failures: dict[frozenset[str], str] = {}  # Not retried within a run.
        self.kept: dict[str, str] = {}  # Archive set -> why it was not extracted.
        self.quit = False
        self.stdin_open = True

    def label(self, url: str) -> str:
        return f"[{self.numbers[url]}/{self.total}] {expected_name(url) or url}"

    def fill(self) -> None:
        while self.waiting and len(self.active) < self.tabs:
            url = self.waiting.pop(0)
            if self.use_existing(url):
                continue
            if self.check and self.gone_check(url):
                print(f"{self.label(url)}: MegaUp says this file no longer exists")
                self.gone.append(url)
                continue
            self.opener(url)
            self.active.append(url)
            print(f"{self.label(url)}: opened, start the download in your browser")
            self.notifier(f"Ready for you: {self.label(url)}")

    def use_existing(self, url: str) -> bool:
        """Offer a file that finished while the script was not running."""
        wanted = expected_name(url)
        for name in list(self.known):
            if wanted and normalise(name) == normalise(wanted) and (self.watch / name).exists():
                if self.asker(f"{self.label(url)}: {name} is already in {self.watch}. Use it? [y/N] ") == "y":
                    self.finish(url, name)
                    return True
        return False

    def collect(self) -> None:
        scan = finished_files(self.watch)
        for name, signature in scan.items():
            if self.known.get(name) == signature or self.last_scan.get(name) != signature:
                continue  # Not new, or may still be growing.
            url = self.match(name)
            if url:
                self.finish(url, name)
            else:
                self.known[name] = signature
        self.last_scan = scan

    def match(self, name: str) -> str | None:
        same = [u for u in self.active if normalise(expected_name(u) or "") == normalise(name)]
        if len(same) == 1:
            return same[0]
        candidates = same or self.active
        if not candidates:
            return None
        print(f"\nNew file: {name}. Its name does not clearly match a link. Which one is it?")
        for url in candidates:
            print(f"  {self.numbers[url]} = {self.label(url)}")
        self.notifier(f"Which link is {name}?")
        answer = self.asker("Number, or Enter to leave the file alone: ")
        return next((u for u in candidates if str(self.numbers[u]) == answer), None)

    def finish(self, url: str, name: str) -> None:
        target = move_without_overwriting(self.watch / name, self.output)
        self.known.pop(name, None)
        self.remember(target)
        self.done[url] = target.name
        save_state(self.state_path, self.done)
        self.archives_changed = True
        if url in self.active:
            self.active.remove(url)
        print(f"{self.label(url)}: saved as {target}")

    def remember(self, target: Path) -> None:
        """Do not mistake our own output for a new download."""
        if self.watch == self.output:
            signature = finished_files(self.watch).get(target.name)
            if signature:
                self.known[target.name] = signature

    def extract_archives(self, final: bool = False) -> None:
        """Extract complete sets and delete their archives.

        Only looks at files this script downloaded. Archives are deleted only if
        every part is there, the last one says so, and unar reported no error.
        """
        self.archives_changed = False
        self.kept = {}
        present = [name for name in self.done.values() if (self.output / name).is_file()]
        for title, parts in archive_sets(present).items():
            names = frozenset(parts.values())
            missing = sorted(set(range(1, max(parts) + 1)) - set(parts))
            complete = is_last_volume(self.output / parts[max(parts)])
            if missing:
                self.kept[title] = f"missing part {', '.join(map(str, missing))}"
            elif complete is False:
                self.kept[title] = f"missing the parts after part {max(parts)}"
            elif not self.can_extract:
                self.kept[title] = "unar is not installed"
            elif complete is None and not final:
                self.kept[title] = "could not confirm that all parts are there"
            elif names not in self.failures:
                print(f"{title}: extracting")
                self.kept[title] = "extraction was interrupted"  # Stands if you press Ctrl-C.
                target, reason = extract(title, parts, self.output)
                if target:
                    self.record_extracted(names, target)
                    print(f"{title}: extracted to {target}")
                    if complete:
                        self.delete_archives(names)
                        del self.kept[title]
                        continue
                    reason = "extracted, but could not confirm that all parts were there"
                print(f"{title}: archive kept, {reason}")
                self.failures[names] = reason
            if names in self.failures:
                self.kept[title] = self.failures[names]

    def record_extracted(self, names: frozenset[str], target: Path) -> None:
        self.remember(target)
        for url, name in self.done.items():
            if name in names:
                self.done[url] = f"extracted to {target.name}"
        save_state(self.state_path, self.done)

    def delete_archives(self, names: frozenset[str]) -> None:
        for name in names:
            (self.output / name).unlink()
            self.known.pop(name, None)
        print(f"Deleted {len(names)} archive file{'s' if len(names) > 1 else ''}")

    def command(self, line: str) -> None:
        words = line.lower().split()
        if not words:
            return
        if words[0] == "q":
            self.quit = True
            return
        chosen = [u for u in self.active if len(words) < 2 or str(self.numbers[u]) == words[1]]
        if words[0] not in ("s", "r") or len(chosen) != 1:
            print(HELP)
        elif words[0] == "r":
            self.opener(chosen[0])
        else:
            self.active.remove(chosen[0])
            self.skipped.append(chosen[0])
            print(f"{self.label(chosen[0])}: skipped")

    def read_commands(self) -> None:
        if not self.stdin_open:
            select.select([], [], [], POLL_SECONDS)
        elif select.select([sys.stdin], [], [], POLL_SECONDS)[0]:
            line = sys.stdin.readline()
            if line:
                self.command(line)
            else:
                self.stdin_open = False

    def run(self) -> bool:
        """Return True if every link was downloaded and every RAR extracted."""
        already = self.total - len(self.waiting)
        print(f"{self.total} links, {already} already done. Watching {self.watch}")
        print(HELP)
        if not self.can_extract:
            print("unar is not installed, so RAR files will not be extracted (macOS: brew install unar)")
        try:
            while not self.quit:
                self.fill()  # First, so you can start the next download meanwhile.
                if self.archives_changed:
                    self.extract_archives()
                if not self.active:
                    self.extract_archives(final=True)
                    break
                self.read_commands()
                self.collect()
        except KeyboardInterrupt:
            print()
        return self.summary()

    def summary(self) -> bool:
        left = self.active + self.waiting
        saved = self.total - len(left) - len(self.skipped) - len(self.gone)
        print(f"\n{saved} of {self.total} downloaded to {self.output}")
        for title, urls in (("Skipped", self.skipped), ("No longer on MegaUp", self.gone), ("Not done", left)):
            if urls:
                print(f"{title}:", *urls, sep="\n  ")
        if self.kept:
            print("RAR files kept:", *(f"{title}: {reason}" for title, reason in self.kept.items()), sep="\n  ")
        if saved < self.total or self.kept:
            print("Run the same command again to retry.")
        self.notifier(f"Finished: {saved} of {self.total} downloaded")
        return saved == self.total and not self.kept


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("links", type=Path, help="text file with one MegaUp link per line")
    parser.add_argument("output", type=Path, nargs="?", default=Path("downloads"), help="default: ./downloads")
    parser.add_argument("--watch", type=Path, default=Path.home() / "Downloads",
                        help="folder your browser saves to (default: ~/Downloads)")
    parser.add_argument("--browser", help='browser to use, e.g. "Brave Browser" (default: your default browser)')
    parser.add_argument("--tabs", type=int, default=1, help="links to have open at once (default: 1)")
    parser.add_argument("--no-check", action="store_true", help="open links even if MegaUp reports them as deleted")
    options = parser.parse_args()
    if options.tabs < 1:
        parser.error("--tabs must be at least 1")

    try:
        links, bad = parse_links(options.links.read_text("utf-8"))
        os.listdir(options.watch)
        options.output.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        parser.error(str(error))
    for line in bad:
        print(f"Ignoring, not a MegaUp link: {line}")
    if not links:
        parser.error(f"no MegaUp links in {options.links}")

    queue = Queue(links, options.watch.resolve(), options.output.resolve(), options.tabs, not options.no_check,
                  opener=lambda url: open_in_browser(url, options.browser))
    return 0 if queue.run() else 1


if __name__ == "__main__":
    sys.exit(main())

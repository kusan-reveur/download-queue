#!/usr/bin/env python3
"""Work through a list of download links using your own browser.

It opens each link in your normal browser and you start the download, including
any check the site has for people. The script does the rest: it recognises the
download, waits for it, moves it to the output folder, records it and opens the
next link. RAR files are extracted once every part is there, then deleted
(unless you use --keep).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, unquote_plus, urlsplit

POLL_SECONDS = 1.0
START_WINDOW = 10 * 60  # A download starting this soon after its link opened needs no other proof.
RENAME_SECONDS = 60  # How long to remember a partial file that disappears while it is being renamed.
STALL_SECONDS = 2 * 60  # Report a download that has not grown for this long.
SPEED_SECONDS = 10  # Measure the speed over this time.
PARTIAL_SUFFIXES = (".crdownload", ".part", ".download", ".opdownload")  # Chrome and Edge, Firefox, Safari, Opera
PAGE_SUFFIXES = (".html", ".htm", ".php", ".asp", ".aspx", ".jsp")
STATE_NAME = ".download-queue.json"
OLD_STATE_NAME = ".megaup-done.json"  # Used until the script was renamed.
if sys.platform == "darwin":
    INSTALL_HINT = "Install unar (brew install unar) or Keka (https://www.keka.io)"
elif os.name == "nt":
    INSTALL_HINT = "Install 7-Zip: https://www.7-zip.org or winget install 7zip.7zip"
else:
    INSTALL_HINT = "Install unar, for example: sudo apt install unar"
HELP = "Commands: s = skip, r = reopen (add a number for a specific link), q = quit"


# --- Links -----------------------------------------------------------------

def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def is_megaup(url: str) -> bool:
    return ("." + host_of(url)).endswith(".megaup.net")


def same_site(first: str, second: str) -> bool:
    """Compare sites, so that files.example.com matches www.example.com."""
    def site(url):
        labels = host_of(url).split(".")
        if labels[-1].isdigit():  # IP address
            return labels
        country = len(labels) > 2 and len(labels[-1]) == 2 and len(labels[-2]) <= 3  # like co.uk
        return labels[-3:] if country else labels[-2:]
    return site(first) == site(second) != [""]


def parse_links(text: str) -> tuple[list[str], list[str]]:
    """Return (unique web links in order, lines that are not web links)."""
    links: list[str] = []
    bad: list[str] = []
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.match(r"https?://", line, re.IGNORECASE) or not host_of(line) or re.search(r"\s", line):
            bad.append(line)
        elif line not in links:
            links.append(line)
    return links, bad


def expected_name(url: str) -> str | None:
    """The file name a link mentions, if any."""
    parts = urlsplit(url)
    segments = [unquote_plus(s) for s in parts.path.split("/") if s]
    if is_megaup(url) and len(segments) > 1:  # /<id>/<file name>
        return segments[1]
    for text in segments[::-1] + [value for _, value in parse_qsl(parts.query)]:
        stem, ext = os.path.splitext(text)
        if ext.lower() in PAGE_SUFFIXES:  # Such as /file/123/name.zip.html
            text, ext = stem, os.path.splitext(stem)[1]
        if re.fullmatch(r"\.(?=\d*[a-z])[a-z0-9]{1,8}", ext, re.IGNORECASE) and "/" not in text:
            return text
    return None


def name_fit(url: str, name: str) -> str:
    """How a file name fits a link: "same", "similar", "different" or "unknown"."""
    def pieces(text):
        stem, ext = os.path.splitext(text)
        stem = re.sub(r"\s*\(\d+\)$", "", stem)  # Chrome and Firefox add " (1)" to duplicates.
        plain = re.sub(r"[\W_]+", "", stem).casefold()
        part = re.search(r"\.part(\d+)(?:-\d+)?$", stem, re.IGNORECASE)
        base = stem[:part.start()] if part else re.sub(r"-\d+$", "", stem)  # Safari adds "-2".
        return plain, ext.lower(), part and int(part[1]), re.sub(r"[\W_]+", "", base).casefold()

    wanted = expected_name(url)
    if not wanted:
        return "unknown"
    plain, ext, part, base = pieces(name)
    wanted_plain, wanted_ext, wanted_part, wanted_base = pieces(wanted)
    if (plain, ext) == (wanted_plain, wanted_ext):
        return "same"
    if part == wanted_part and wanted_ext in ("", ext):
        # Similar: one name is the other plus something, such as a site's tag.
        # The digit checks keep "episode1" and "episode10" apart.
        short, long = sorted((base, wanted_base), key=len)
        before = r"(?<!\d)" if short[:1].isdigit() else ""
        after = r"(?!\d)" if short[-1:].isdigit() else ""
        if short == long or (len(short) >= 4 and re.search(before + re.escape(short) + after, long)):
            return "similar"
    return "different"


def is_gone(url: str) -> bool:
    """True if MegaUp's public file page says the file no longer exists.

    Other sites are not asked: a request could use up a one-time link.
    """
    if not is_megaup(url):
        return False
    request = urllib.request.Request(url, headers={"User-Agent": "download-queue/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20):
            return False
    except urllib.error.HTTPError as error:
        return error.code in (404, 410)
    except OSError:
        return False  # Unclear: let the browser show what is going on.


# --- Files -----------------------------------------------------------------

@dataclass
class Item:
    """A finished or partial download in the browser's folder."""
    path: Path
    name: str | None  # Final name, or None if the browser does not show it yet.
    partial: bool
    inode: int  # Stays the same when the browser renames the partial file.
    signature: tuple[int, int]  # Size and time of the last change.
    total: int | None = None  # Full size, if the browser tells.


@dataclass(eq=False)
class Download:
    """What we know about an item, remembered from one look to the next."""
    started: float  # When we first saw it.
    last_seen: float = 0.0
    ignored: bool = False
    url: str | None = None
    looks: int = 0
    signature: tuple[int, int] | None = None
    sources: list[str] = field(default_factory=list)
    asked: bool = False
    shown: bool = False
    name: str | None = None
    partial: bool = False
    total: int | None = None
    sizes: list[tuple[float, int]] = field(default_factory=list)  # Recent (time, size).
    grown: float = 0.0  # When it last changed.
    warned: bool = False  # Reported as stopped, and not changed since.


def full_size(folder: Path) -> int | None:
    """The full size of a download, which Safari writes in its .download folder."""
    try:
        with (folder / "Info.plist").open("rb") as file:
            total = plistlib.load(file)["DownloadEntryProgressTotalToLoad"]
        return total if isinstance(total, int) and total > 0 else None
    except Exception:  # Missing, or being written right now. It is only for show.
        return None


def scan(folder: Path) -> list[Item]:
    entries = set(os.listdir(folder))
    items = []
    for entry in sorted(entries):
        path = folder / entry
        stem, suffix = os.path.splitext(entry)
        partial = suffix.lower() in PARTIAL_SUFFIXES
        if entry.startswith(".") or (not partial and any(entry + s in entries for s in PARTIAL_SUFFIXES)):
            continue
        name: str | None = entry
        data, total = path, None
        if partial:
            # Chrome starts with "Unconfirmed 123"; Firefox adds random letters.
            hidden = suffix.lower() == ".part" or re.fullmatch(r"\D+ \d+", stem)
            name = None if hidden else stem
            if (path / stem).is_file():  # Safari uses a folder.
                data, total = path / stem, full_size(path)
        try:
            info = data.stat()
        except FileNotFoundError:
            continue
        if partial or (path.is_file() and info.st_size):
            items.append(Item(path, name, partial, info.st_ino, (info.st_size, info.st_mtime_ns), total))
    return items


def recorded_sources(path: Path) -> list[str]:
    """Web addresses the browser recorded on a download: the file's and the page's."""
    values: object = []
    try:
        if sys.platform == "darwin":
            result = subprocess.run(["xattr", "-px", "com.apple.metadata:kMDItemWhereFroms", str(path)],
                                    capture_output=True, text=True)
            if result.returncode == 0:
                values = plistlib.loads(bytes.fromhex("".join(result.stdout.split())))
        elif os.name == "nt":
            with open(f"{path}:Zone.Identifier", encoding="utf-8", errors="replace") as file:
                fields = dict(line.strip().partition("=")[::2] for line in file)
            values = [fields.get("HostUrl"), fields.get("ReferrerUrl")]
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    return [v for v in values if isinstance(v, str) and host_of(v)] if isinstance(values, list) else []


def patiently(action, *arguments):
    """On Windows, wait for a virus scanner or browser to let go of a file."""
    for _ in range(10 if os.name == "nt" else 0):
        try:
            return action(*arguments)
        except PermissionError:
            time.sleep(0.5)
    return action(*arguments)


def move_without_overwriting(source: Path, folder: Path) -> Path:
    if source.parent.resolve() == folder.resolve():
        return source
    target = folder / source.name
    number = 1
    while target.exists():
        target = folder / f"{source.stem} ({number}){source.suffix}"
        number += 1
    try:
        patiently(shutil.move, str(source), str(target))
    except OSError:
        if source.is_file() and target.is_file():
            target.unlink()  # Copied to another drive, but the original is still in use.
        raise
    return target


def load_state(path: Path) -> dict[str, str]:
    old = path.with_name(OLD_STATE_NAME)
    if old.exists() and not path.exists():
        old.rename(path)
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def save_state(path: Path, done: dict[str, str]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(done, indent=2, ensure_ascii=False), "utf-8")
    patiently(temporary.replace, path)


# --- RAR archives ----------------------------------------------------------

def archive_sets(names) -> dict[str, dict[int, str]]:
    """Group RAR volumes: {set name: {part number: file name}}.

    Covers name.rar, name.part1.rar + name.part2.rar, and name.rar + name.r00,
    also when a browser saved a part as "name.part1 (1).rar" or "name.part1-2.rar".
    """
    sets: dict[str, dict[int, str]] = {}
    for name in names:
        modern = re.fullmatch(r"(.+)\.part(\d+)(?: ?\(\d+\)|-\d+)?\.rar", name, re.IGNORECASE)
        classic = re.fullmatch(r"(.+)\.(?:rar|r(\d\d))", name, re.IGNORECASE)
        if modern:
            sets.setdefault(modern[1] + ".part*.rar", {})[int(modern[2])] = name
        elif classic:
            sets.setdefault(classic[1] + ".rar", {})[int(classic[2]) + 2 if classic[2] else 1] = name
    return sets


def is_last_volume(path: Path) -> bool | None:
    """Read the RAR end marker: True if no part follows, None if unreadable.

    This matters because unar reports success when the last part is missing and
    the split happens to fall between two files. (7-Zip does notice.)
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


def find_extractors() -> list[list[str]]:
    """Return the commands that can unpack RAR files, best first.

    Homebrew and some Linux systems leave the RAR decoder out of 7-Zip. Such a
    version opens RAR files but fails on compressed contents, so it is left out.
    """
    found = []
    folders = [None] + [os.path.join(os.environ[name], "7-Zip")
                        for name in ("ProgramFiles", "ProgramW6432") if name in os.environ]
    for folder in folders:  # None means the usual search path.
        for name in ("7zz", "7z"):
            tool = shutil.which(name, path=folder)
            if tool and [tool] not in found:
                result = subprocess.run([tool, "i"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                        errors="replace")
                if re.search(r"\b4030\d\s+Rar\d", result.stdout):  # The decoder's entry in the list
                    found.append([tool])
    if sys.platform == "darwin":
        for folder in (Path("/Applications"), Path.home() / "Applications"):
            keka = folder / "Keka.app/Contents/MacOS/Keka"
            if keka.is_file():
                found.append([str(keka), "--cli", "unrar"])
    return found + [[tool] for tool in (shutil.which("unrar"), shutil.which("unar")) if tool]


def link_parts(title: str, parts: dict[int, str], output: Path, inside: Path, outside: Path) -> Path:
    """Give the parts regular names in a temporary folder. Return the first one.

    unar only finds parts whose numbers have equally many digits: from part1.rar
    it stops at part9.rar, sometimes without an error. And no tool finds
    "name.part1 (1).rar".
    """
    width = len(str(max(parts)))
    names = {}
    for number in parts:
        if title.endswith(".part*.rar"):
            names[number] = f"archive.part{number:0{width}}.rar"
        else:
            names[number] = "archive.rar" if number == 1 else f"archive.r{number - 2:02}"
    # Inside the output folder first, because Keka may only be allowed there.
    # Some drives have no symbolic links, so then outside. Windows usually
    # forbids them, but allows hard links on the same drive.
    for folder, link in ((inside, os.symlink), (outside, os.symlink), (inside, os.link)):
        try:
            for number, name in parts.items():
                link(output / name, folder / names[number])
            return folder / names[1]
        except OSError:
            continue
    return output / parts[1]


def extract(title: str, parts: dict[int, str], output: Path, tools: list[list[str]]) -> tuple[Path | None, str]:
    """Extract a complete set. Return (what was created, "") or (None, reason)."""
    temporary = Path(tempfile.mkdtemp(prefix=".extracting-", dir=output))
    outside = Path(tempfile.mkdtemp(prefix="download-queue-"))
    try:
        content = temporary / "content" / re.sub(r"(\.part\*)?\.rar$", "", title)
        content.mkdir(parents=True)
        inside = temporary / "parts"
        inside.mkdir()
        first = link_parts(title, parts, output, inside, outside)
        reason = "nothing installed to extract it"
        for tool in tools:
            name = Path(tool[-1]).stem
            if name == "unar":
                options = ["-no-directory", "-no-recursion", "-force-rename",
                           "-output-directory", str(content), str(first)]
            elif name == "unrar":  # -p- stops it from asking for a password.
                options = ["x", "-y", "-or", "-p-", "-idc", str(first), str(content) + os.sep]
            else:  # 7-Zip; here an empty -p does that.
                options = ["x", "-y", "-p", "-sccUTF-8", f"-o{content}", str(first)]
            result = subprocess.run([*tool, *options], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
            if result.returncode and "no file access" in result.stdout:  # Keka, and it has done nothing.
                reason = f"Keka may not use {output}. Add it in Keka > Settings > File Access"
                continue
            entries = list(content.iterdir())
            if result.returncode or not entries:
                if re.search(r"requires a password|(wrong|incorrect) password|password is incorrect", result.stdout,
                             re.IGNORECASE):
                    return None, "it needs a password"
                lines = result.stdout.replace(str(first), parts[1]).strip().splitlines() or ["no output"]
                line = next((x for x in lines if re.search("ailed|ERROR|Cannot|error", x)), lines[-1]).strip()
                return None, f"{name} failed: {line}"
            # One file or folder goes straight to the output; more get a folder.
            return move_without_overwriting(entries[0] if len(entries) == 1 else content, output), ""
        return None, reason
    except OSError as error:
        return None, str(error)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)  # Removes the links, not the files.
        shutil.rmtree(outside, ignore_errors=True)


# --- Desktop ---------------------------------------------------------------

def open_in_browser(url: str, app: str | None = None) -> None:
    try:
        if sys.platform == "darwin":
            command = ["open"] + (["-a", app] if app else []) + [url]
            subprocess.run(command, capture_output=True, text=True, check=True)
        elif app:
            # On its own, so that it does not lock this folder on Windows or close with Ctrl-C on Linux.
            subprocess.Popen([app, url], cwd=Path.home(), start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif not webbrowser.open(url):
            raise SystemExit("Could not open a browser.")
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Could not open the browser: {getattr(error, 'stderr', None) or error}")


def notify(message: str) -> None:
    if sys.platform != "darwin":
        print("\a", end="", flush=True)  # A sound, or a flashing taskbar button
        return
    script = ["on run argv", 'display notification (item 1 of argv) with title "Download queue"', "end run"]
    arguments = [part for line in script for part in ("-e", line)]
    subprocess.run(["osascript", *arguments, message], capture_output=True)


def size_text(size: float) -> str:
    for unit in ("KB", "MB"):
        size /= 1000
        if size < 999.5:
            return f"{size:.0f} {unit}"
    return f"{size / 1000:.1f} GB"


def progress_text(download: Download) -> str:
    """Such as "1.2 GB of 4.0 GB (30%), 14 MB/s, 4 min left", as far as known."""
    (first, before), (last, size) = download.sizes[0], download.sizes[-1]
    total = download.total if download.total and download.total >= size else None
    text = size_text(size)
    if total:
        text += f" of {size_text(total)} ({100 * size // total}%)"
    if download.warned:
        return text + ", stopped"
    if size > before:
        speed = (size - before) / (last - first)
        text += f", {size_text(speed)}/s"
        if total:
            minutes = int((total - size) / speed / 60) + 1
            text += f", {f'{minutes // 60} h ' if minutes >= 60 else ''}{minutes % 60} min left"
    return text


def columns(text: str) -> int:
    """The width of a text on screen. Chinese characters, for example, take two columns."""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def shorten(text: str, width: int) -> str:
    """Cut from the middle, because the end of a file name has the part number."""
    if columns(text) <= width:
        return text
    keep = len(text)
    while keep and columns(text[:keep // 2] + "..." + text[len(text) - (keep + 1) // 2:]) > width:
        keep -= 1
    return text[:keep // 2] + "..." + text[len(text) - (keep + 1) // 2:]


class Screen:
    """Prints messages, with one line below them that is rewritten in place."""

    def __init__(self):
        self.live = sys.stdout.isatty()  # Not when the output goes to a file.
        self.used = 0

    def say(self, *values, **options) -> None:
        if self.used:
            print("\r" + " " * self.used, end="\r")
            self.used = 0
        print(*values, **options)

    def show(self, text: str) -> None:
        if self.live:
            print("\r" + text + " " * (self.used - columns(text)), end="", flush=True)
            self.used = columns(text)


class Keyboard:
    """Read typed lines without blocking, also on Windows."""

    def __init__(self):
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.closed = False
        threading.Thread(target=self.read, daemon=True).start()

    def read(self) -> None:
        # Not sys.stdin: Python can crash at exit while a thread is reading it.
        rest = b""
        try:
            while True:
                data = os.read(0, 1024)
                if not data:
                    break
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    self.lines.put(line.decode(errors="replace").strip())
        except OSError:
            pass
        self.lines.put(None)

    def line(self, seconds: float) -> str | None:
        """Return the next line, or None if there is none in that time."""
        if self.closed:
            time.sleep(seconds)
            return None
        try:
            line = self.lines.get(timeout=seconds)
        except queue.Empty:
            return None
        self.closed = line is None
        return line

    def ask(self, question: str) -> str:
        print(question, end="", flush=True)
        answer = None
        while answer is None and not self.closed:
            answer = self.line(POLL_SECONDS)
        return (answer or "").lower()


# --- Queue -----------------------------------------------------------------

class Queue:
    def __init__(self, links, watch, output, tabs=1, check=True, keep=False, opener=open_in_browser, gone=is_gone,
                 notifier=notify, keyboard=None, sources=recorded_sources, clock=time.monotonic):
        self.watch, self.output = Path(watch), Path(output)
        self.tabs, self.check, self.keep = tabs, check, keep
        self.opener, self.gone_check, self.notifier = opener, gone, notifier
        self.keyboard = keyboard or Keyboard()
        self.sources, self.clock = sources, clock
        self.screen = Screen()
        self.say = self.screen.say
        self.state_path = self.output / STATE_NAME
        self.done = load_state(self.state_path)
        self.total = len(links)
        self.numbers = {url: i for i, url in enumerate(links, 1)}
        self.waiting = [url for url in links if url not in self.done]
        self.active: dict[str, float] = {}  # Open links -> when they were opened.
        self.skipped: list[str] = []
        self.gone: list[str] = []
        self.downloads: dict[int, Download] = {}  # By inode.
        self.vanished: dict[str, Download] = {}  # Partial files that were just there, by final name.
        self.questions: list[tuple[Download, list[str]]] = []  # With the links it could be for.
        for item, download in self.look():
            download.ignored = True  # Already there, finished or not: not ours.
        self.extractors = find_extractors()
        self.archives_changed = True
        self.failures: dict[frozenset[str], str] = {}  # Not retried within a run.
        self.kept: dict[str, str] = {}  # Archive set -> why it was not extracted.
        self.in_use: set[str] = set()  # Links whose file could not be moved yet.
        self.quit = False

    def label(self, url: str) -> str:
        return f"[{self.numbers[url]}/{self.total}] {expected_name(url) or url}"

    # Links

    def fill(self) -> None:
        while self.waiting and len(self.active) < self.tabs:
            url = self.waiting.pop(0)
            if self.check and self.gone_check(url):
                self.say(f"{self.label(url)}: MegaUp says this file no longer exists")
                self.gone.append(url)
                continue
            self.open(url)
            self.say(f"{self.label(url)}: opened, start the download in your browser")
            self.notifier(f"Ready for you: {self.label(url)}")

    def open(self, url: str) -> None:
        self.active[url] = self.clock()
        self.opener(url)

    def adopt(self) -> None:
        """At the start, offer downloads from an earlier run that fit a link."""
        for item, download in self.look():
            for url in list(self.waiting):
                if item.name and name_fit(url, item.name) in ("same", "similar"):
                    state = "is downloading now" if item.partial else f"is already in {self.watch}"
                    if self.keyboard.ask(f"{self.label(url)}: {item.name} {state}. Use it? [y/N] ") != "y":
                        continue
                    self.waiting.remove(url)
                    download.ignored, download.url = False, url
                    self.active[url] = self.clock()
                    if not item.partial:
                        self.finish(url, item)
                    break

    # Downloads

    def look(self) -> list[tuple[Item, Download]]:
        """Scan the folder and connect each item to what we know about it."""
        now = self.clock()
        previous, self.downloads = self.downloads, {}
        for download in previous.values():
            if download.partial and download.name:
                self.vanished[download.name] = download
        result = []
        for item in scan(self.watch):
            download = previous.get(item.inode) or self.vanished.get(item.name or "") or Download(started=now)
            download.name, download.partial, download.last_seen = item.name, item.partial, now
            download.total = item.total
            self.downloads[item.inode] = download
            result.append((item, download))
        for name, download in list(self.vanished.items()):
            if not download.partial:
                del self.vanished[name]  # Finished.
            elif now - download.last_seen > RENAME_SECONDS:
                del self.vanished[name]
                if download.url in self.active and not self.latest(download.url):
                    self.report(download, "is no longer in the folder. Was it cancelled?")
        return result

    def latest(self, url: str) -> Download | None:
        """The download for a link. If there are several, the one that changed last."""
        return max((d for d in self.downloads.values() if d.url == url), key=lambda d: d.grown, default=None)

    def report(self, download: Download, problem: str) -> None:
        self.say(f"{self.label(download.url)}: {download.name} {problem}")
        self.say(f'  Continue in your browser, or type "r {self.numbers[download.url]}" to reopen the page.')
        self.notifier(f"Needs you: {download.name} {problem}")

    def collect(self) -> None:
        now = self.clock()
        for item, download in self.look():
            steady = download.signature == item.signature
            download.sizes = [(at, size) for at, size in download.sizes if now - at <= SPEED_SECONDS]
            if not steady or not download.sizes:  # No recent sizes: this script or the computer was busy or asleep.
                download.grown = now
            download.warned = download.warned and steady
            download.sizes.append((now, item.signature[0]))
            download.signature = item.signature
            download.looks += 1
            if download.ignored or download.looks < 2:
                continue
            if download.url and download.url not in self.active:
                download.ignored = True  # A second copy, or its link was skipped.
                continue
            if not download.url and not download.asked and item.name and (item.partial or steady):
                self.identify(item, download)
            if download.url and not item.partial and steady:
                self.finish(download.url, item)
        for download in filter(None, map(self.latest, self.active)):
            if download.partial and not download.warned and now - download.grown >= STALL_SECONDS:
                download.warned = True
                self.report(download, f"has not grown for {STALL_SECONDS // 60} minutes.")
        self.show_question()

    def identify(self, item: Item, download: Download) -> None:
        """Find the link a download belongs to, or ask if that is not clear."""
        if not any(opened <= download.started for opened in self.active.values()):
            download.ignored = True  # It started before any of the open links.
            return
        if not download.sources and (not item.partial or download.looks <= 10):
            download.sources = self.sources(item.path)
        url, candidates = self.decide(item.name, download)
        if url and (download.sources or not item.partial or name_fit(url, item.name) == "same"):
            download.url = url
            if item.partial:
                self.say(f"{self.label(url)}: downloading {item.name}")
        elif not url and candidates and (download.sources or not item.partial):
            download.asked = True
            self.questions.append((download, candidates))
        # Otherwise wait: some browsers record the source only at the end.

    def decide(self, name: str, download: Download) -> tuple[str | None, list[str]]:
        """Return (link, []) if it is clear, else (None, links it could be)."""
        started = download.started
        links = [u for u, opened in self.active.items() if opened <= started]
        on_site = [u for u in links if not download.sources or any(same_site(u, s) for s in download.sources)]
        soon = [u for u in on_site if started - self.active[u] <= START_WINDOW]
        fits = {u: name_fit(u, name) for u in links}

        same = [u for u in links if fits[u] == "same"]
        if len(same) > 1:
            same = [u for u in same if u in on_site] or same
        if same:
            return (same[0], []) if len(same) == 1 else (None, same)
        similar = [u for u in soon if fits[u] == "similar"]
        if len(similar) == 1:
            return similar[0], []
        # No name to go by: clear if it is the only link it could have come from.
        if len(on_site) == 1 and on_site == soon and fits[on_site[0]] == "unknown":
            return on_site[0], []
        return None, similar or on_site or links

    def show_question(self) -> None:
        """Show one open question at a time, without blocking the queue."""
        while self.questions:
            download, candidates = self.questions[0]
            still_open = [u for u in candidates if u in self.active]
            if download in self.downloads.values() and still_open:
                if not download.shown:
                    download.shown = True
                    source = f" from {host_of(download.sources[-1])}" if download.sources else ""
                    self.say(f"\n? Not sure about this download{source}: {download.name}")
                    if len(still_open) == 1:
                        self.say(f"  Is it for {self.label(still_open[0])}? Type y or n.")
                    else:
                        self.say("  Which link is it for? Type the number, or n for none of them.")
                        for url in still_open:
                            self.say(f"  {self.numbers[url]} = {self.label(url)}")
                    self.notifier(f"Which link is {download.name} for?")
                return
            self.questions.pop(0)

    def answer(self, word: str) -> bool:
        """Handle the reply to the open question. Return False if it is not one."""
        if not self.questions:
            return False
        download, candidates = self.questions[0]
        still_open = [u for u in candidates if u in self.active]
        chosen = [u for u in still_open if word == str(self.numbers[u]) or (word == "y" and len(still_open) == 1)]
        if not chosen and word != "n":
            return False
        self.questions.pop(0)
        if chosen:
            download.url = chosen[0]
        else:
            download.ignored = True
        return True

    def finish(self, url: str, item: Item) -> None:
        try:
            target = move_without_overwriting(item.path, self.output)
        except PermissionError as error:
            if url not in self.in_use:  # Say so once, and try again every second.
                self.in_use.add(url)
                self.say(f"{self.label(url)}: finished, but it cannot be moved yet ({error.strerror})")
            return
        self.remember(target)
        self.done[url] = target.name
        save_state(self.state_path, self.done)
        self.archives_changed = True
        self.active.pop(url, None)
        self.say(f"{self.label(url)}: saved as {target}")

    def remember(self, target: Path) -> None:
        """Do not mistake our own output for a new download."""
        if self.watch == self.output:
            self.downloads[target.stat().st_ino] = Download(started=self.clock(), ignored=True)

    def progress(self, width: int) -> str:
        """What is going on now, in one line."""
        running = [d for d in map(self.latest, self.active) if d]
        to_start = len(self.active) - len(running)
        unclear = [d for d in self.downloads.values() if d.partial and not d.url and not d.ignored]
        end = f"{self.saved()} of {self.total} done"
        if to_start > len(unclear):
            end = f"waiting for you to start {to_start - len(unclear)} | " + end
        states = [(d.name or "download", progress_text(d)) for d in running + unclear]
        room = width - columns(end) - sum(columns(text) + len(":  | ") for _, text in states)
        names = [shorten(name, max(room // len(states), 12)) for name, _ in states]
        line = " | ".join([f"{name}: {text}" for name, (_, text) in zip(names, states)] + [end])
        return shorten(line[0].upper() + line[1:] if not states else line, width)

    # Archives

    def extract_archives(self, final: bool = False) -> None:
        """Extract complete sets and delete their archives, unless they are to be kept.

        Only looks at files this script downloaded. Archives are deleted only if
        every part is there, the last one says so, and extraction had no errors.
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
            elif not self.extractors:
                self.kept[title] = "nothing installed to extract it"
            elif complete is None and not final:
                self.kept[title] = "could not confirm that all parts are there"
            elif names not in self.failures:
                self.say(f"{title}: extracting")
                self.kept[title] = "extraction was interrupted"  # Stands if you press Ctrl-C.
                target, reason = extract(title, parts, self.output, self.extractors)
                if target:
                    self.record_extracted(names, target)
                    self.say(f"{title}: extracted to {target}")
                    if complete:
                        if not self.keep:
                            self.delete_archives(names)
                        del self.kept[title]
                        continue
                    reason = "extracted, but could not confirm that all parts were there"
                self.say(f"{title}: archive kept, {reason}")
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
        deleted = 0
        for name in sorted(names):
            try:
                patiently((self.output / name).unlink)
                deleted += 1
            except PermissionError as error:
                self.say(f"Could not delete {name}: {error.strerror}")
        self.say(f"Deleted {deleted} archive file{'' if deleted == 1 else 's'}")

    # Main loop

    def command(self, line: str) -> None:
        words = line.lower().split()
        if not words or self.answer(words[0]):
            return
        if words[0] == "q":
            self.quit = True
            return
        chosen = [u for u in self.active if len(words) < 2 or str(self.numbers[u]) == words[1]]
        if words[0] not in ("s", "r") or len(chosen) != 1:
            self.say(HELP)
        elif words[0] == "r":
            opened = self.active[chosen[0]]
            self.open(chosen[0])
            if self.clock() - opened <= START_WINDOW:
                self.active[chosen[0]] = opened  # Its download may have started before this.
        else:
            del self.active[chosen[0]]
            self.skipped.append(chosen[0])
            self.say(f"{self.label(chosen[0])}: skipped")

    def run(self) -> bool:
        """Return True if every link was downloaded and every RAR extracted."""
        already = self.total - len(self.waiting)
        self.say(f"{self.total} links, {already} already done. Watching {self.watch}")
        self.say(HELP)
        if not self.extractors:
            self.say(f"RAR files will not be extracted: nothing installed that can. {INSTALL_HINT}")
        try:
            self.adopt()
            while not self.quit:
                self.fill()  # First, so you can start the next download meanwhile.
                if self.archives_changed:
                    self.extract_archives()
                if not self.active:
                    self.extract_archives(final=True)
                    break
                self.command(self.keyboard.line(POLL_SECONDS) or "")
                self.collect()
                if not self.questions:  # Leave the question as the last thing on screen.
                    self.screen.show(self.progress(shutil.get_terminal_size().columns - 1))
        except KeyboardInterrupt:
            self.say()
        return self.summary()

    def saved(self) -> int:
        return self.total - len(self.active) - len(self.waiting) - len(self.skipped) - len(self.gone)

    def summary(self) -> bool:
        left = [*self.active, *self.waiting]
        saved = self.saved()
        self.say(f"\n{saved} of {self.total} downloaded to {self.output}")
        for title, urls in (("Skipped", self.skipped), ("No longer on MegaUp", self.gone), ("Not done", left)):
            if urls:
                self.say(f"{title}:", *urls, sep="\n  ")
        if self.kept:
            self.say("RAR files kept:", *(f"{title}: {reason}" for title, reason in self.kept.items()), sep="\n  ")
        if saved < self.total or self.kept:
            self.say("Run the same command again to retry.")
        self.notifier(f"Finished: {saved} of {self.total} downloaded")
        return saved == self.total and not self.kept


def main() -> int:
    sys.stdout.reconfigure(errors="replace")  # Not every terminal can show every file name.
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("links", type=Path, nargs="?", default=Path("urls.txt"),
                        help="text file with one link per line (default: urls.txt)")
    parser.add_argument("output", type=Path, nargs="?", default=Path("downloads"),
                        help="folder for the finished files (default: downloads)")
    parser.add_argument("--watch", type=Path, default=Path.home() / "Downloads",
                        help="folder your browser saves to (default: ~/Downloads)")
    parser.add_argument("--browser", help='browser to use instead of your default one: its name on macOS, '
                                          'like "Brave Browser", or its program file elsewhere')
    parser.add_argument("--tabs", type=int, default=1, help="links to have open at once (default: 1)")
    parser.add_argument("--no-check", action="store_true", help="open links even if MegaUp reports them as deleted")
    parser.add_argument("--keep", action="store_true", help="keep RAR files after extracting them")
    options = parser.parse_args()
    if options.tabs < 1:
        parser.error("--tabs must be at least 1")
    if not options.links.exists():
        parser.error(f"{options.links} not found. Create it with one link per line.")

    try:
        links, bad = parse_links(options.links.read_text("utf-8", errors="replace"))
        for line in bad:
            print(f"Ignoring, not a web link: {line}")
        if not links:
            parser.error(f"no links in {options.links}. Add one per line.")
        os.listdir(options.watch)
        options.output.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        parser.error(str(error))

    queue = Queue(links, options.watch.resolve(), options.output.resolve(), options.tabs, not options.no_check,
                  options.keep,
                  opener=lambda url: open_in_browser(url, options.browser))
    return 0 if queue.run() else 1


if __name__ == "__main__":
    sys.exit(main())

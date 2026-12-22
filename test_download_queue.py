import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

import download_queue

A = "https://megaup.net/abc123/My_File.part1.rar"
B = "https://megaup.net/def456/Other+File.zip"
NO_NAME = "https://megaup.net/ghi789"


# --- Minimal RAR writers (uncompressed), since macOS has no RAR creator ------

def crc(data):
    return zlib.crc32(data).to_bytes(4, "little")


def split(files, volumes):
    """Cut the files into volumes: [[(name, whole, chunk, before, after)]]."""
    size = -(-sum(len(c) for _, c in files) // volumes)
    result, room = [[]], size
    for name, whole in files:
        at = 0
        while at < len(whole):
            if not room:
                result.append([])
                room = size
            chunk = whole[at:at + room]
            result[-1].append((name.encode(), whole, chunk, at > 0, at + len(chunk) < len(whole)))
            at, room = at + len(chunk), room - len(chunk)
    return result


def rar5(files, volumes=1):
    def number(n):
        out = b""
        while n > 127:
            out, n = out + bytes([n & 127 | 128]), n >> 7
        return out + bytes([n])

    def block(kind, flags, fields, data=b""):
        body = number(kind) + number(flags | 2 * bool(data)) + (number(len(data)) if data else b"") + fields
        body = number(len(body)) + body
        return crc(body) + body + data

    parts, result = split(files, volumes), []
    for i, entries in enumerate(parts):
        out = b"Rar!\x1a\x07\x01\x00" + block(1, 0, number((volumes > 1) + 2 * (i > 0)) + (number(i) if i else b""))
        for name, whole, chunk, before, after in entries:
            fields = number(4) + number(len(whole)) + number(0o100644) + crc(chunk if after else whole)
            out += block(2, 8 * before + 16 * after, fields + b"\0\1" + number(len(name)) + name, chunk)
        result.append(out + block(5, 0, number(i < len(parts) - 1)))
    return result


def rar4(files, volumes=1, new_names=True):
    def block(kind, flags, fields, data=b""):
        body = bytes([kind]) + flags.to_bytes(2, "little") + (len(fields) + 7).to_bytes(2, "little") + fields
        return crc(body)[:2] + body + data

    parts, result = split(files, volumes), []
    for i, entries in enumerate(parts):
        flags = (volumes > 1) * (1 + 0x10 * new_names + 0x100 * (i == 0))
        out = b"Rar!\x1a\x07\x00" + block(0x73, flags, bytes(6))
        for name, whole, chunk, before, after in entries:
            fields = (len(chunk).to_bytes(4, "little") + len(whole).to_bytes(4, "little") + b"\3"
                      + crc(chunk if after else whole) + bytes(4) + b"\x1d\x30"
                      + len(name).to_bytes(2, "little") + (0o100644).to_bytes(4, "little") + name)
            out += block(0x74, 0x8000 + before + 2 * after, fields, chunk)
        result.append(out + block(0x7B, 0x4000 + (i < len(parts) - 1), b""))
    return result


MOVIE = bytes(i * 7 % 251 for i in range(30000))
# Split exactly between the two files: unar alone does not notice a missing part 2.
EVEN = [("one.txt", b"first file"), ("two.txt", b"other file")]


class LinkTests(unittest.TestCase):
    def test_parse_links(self):
        text = (f"\ufeff{A}\n\n# note\n {B} \r\n{A}\nHTTP://example.com\n"
                "file:///etc/passwd\n-a\nhttps://\nhttps://a.com/x https://b.com/y\n")
        links, bad = download_queue.parse_links(text)
        self.assertEqual(links, [A, B, "HTTP://example.com"])
        self.assertEqual(bad, ["file:///etc/passwd", "-a", "https://", "https://a.com/x https://b.com/y"])

    def test_expected_name(self):
        for url, name in {
            B: "Other File.zip",
            NO_NAME: None,
            "https://host.com/file/123/My%20File.rar.html": "My File.rar",
            "https://host.com/projects/tool/files/tool-1.2.dmg/download": "tool-1.2.dmg",
            "https://host.com/get.php?id=5&file=Report.pdf": "Report.pdf",
            "https://host.com/release/v1.2/": None,
            "https://host.com/index.html": None,
            "https://host.com": None,
        }.items():
            self.assertEqual(download_queue.expected_name(url), name, url)

    def test_name_fit(self):
        def fit(wanted, name):
            return download_queue.name_fit("https://host.com/" + wanted, name)
        for wanted, name, result in [
            ("My_File.part1.rar", "my file.part1 (2).rar", "same"),
            ("Movie.zip", "Movie-2.zip", "similar"),  # Safari's duplicate
            ("x.part1.rar", "x.part1-2.rar", "similar"),
            ("Some_Movie.rar", "Some Movie [site.com].rar", "similar"),
            ("x.part1.rar", "x.part2.rar", "different"),
            ("Show_E01.mkv", "Show E010.mkv", "different"),
            ("Movie.zip", "Movie.dmg", "different"),
            ("abc.zip", "abcdef.zip", "different"),  # Too short to mean much
            ("download", "anything.zip", "unknown"),
        ]:
            self.assertEqual(fit(wanted, name), result, (wanted, name))

    def test_same_site(self):
        self.assertTrue(download_queue.same_site("https://megaup.net/x", "https://download.megaup.net/"))
        self.assertFalse(download_queue.same_site("https://megaup.net/x", "https://evilmegaup.net/"))
        self.assertFalse(download_queue.same_site("https://a.co.uk/", "https://b.co.uk/"))
        self.assertFalse(download_queue.same_site("https://10.0.0.1/", "https://9.9.0.1/"))

    def test_only_megaup_is_asked_about_deleted_files(self):
        with mock.patch.object(download_queue.urllib.request, "urlopen", side_effect=AssertionError):
            self.assertFalse(download_queue.is_gone("https://example.com/one-time-link"))


class CommandLineTests(unittest.TestCase):
    def environment(self, folder):
        """Stand-ins for the macOS commands, so that nothing really opens."""
        environment = dict(os.environ, PYTHONIOENCODING="utf-8")
        if sys.platform == "darwin":
            tools = Path(folder, "tools")
            tools.mkdir(exist_ok=True)
            for name in ("open", "osascript"):
                (tools / name).write_text("#!/bin/sh\n")
                (tools / name).chmod(0o755)
            environment["PATH"] = f"{tools}:/usr/bin:/bin"
        return environment

    def run_in(self, folder, *arguments):
        script = Path(download_queue.__file__).resolve()
        return subprocess.run([sys.executable, str(script), "--watch", str(folder), *arguments], cwd=folder,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
                              env=self.environment(folder))

    def test_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            result = self.run_in(folder)
            self.assertEqual(result.returncode, 2)
            self.assertIn("urls.txt not found", result.stderr)

            Path(folder, "urls.txt").touch()
            self.assertIn("no links in urls.txt", self.run_in(folder).stderr)
            self.assertFalse(Path(folder, "downloads").exists())

            Path(folder, "urls.txt").write_text(A)
            Path(folder, "downloads").mkdir()
            download_queue.save_state(Path(folder, "downloads", download_queue.STATE_NAME), {A: "done.zip"})
            result = self.run_in(folder)
            self.assertIn("1 of 1 downloaded", result.stdout, result.stderr)

    def test_full_run(self):
        with tempfile.TemporaryDirectory() as folder:
            watch = Path(folder, "watch")
            watch.mkdir()
            Path(folder, "urls.txt").write_text("https://one.com/First.zip\nhttps://two.com/page\nhttps://three.com/x\n")
            script = Path(download_queue.__file__).resolve()
            process = subprocess.Popen(
                [sys.executable, "-u", str(script), "--watch", str(watch), "--browser", sys.executable],
                cwd=folder, env=self.environment(folder), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8")
            timer = threading.Timer(60, process.kill)
            timer.start()
            seen = []

            def wait_for(text):
                for line in process.stdout:
                    seen.append(line)
                    if text in line:
                        return
                self.fail(f"never printed {text!r}: {''.join(seen)}")

            def type_line(text):
                process.stdin.write(text + "\n")
                process.stdin.flush()

            try:
                wait_for("First.zip: opened")
                (watch / "First.zip").write_text("1")
                wait_for("First.zip: saved")
                wait_for("two.com/page: opened")
                (watch / "Second.zip.crdownload").write_text("2")
                time.sleep(1.5)
                (watch / "Second.zip.crdownload").rename(watch / "Second.zip")
                wait_for("two.com/page: saved")
                wait_for("three.com/x: opened")
                type_line("s")
                wait_for("skipped")
                process.stdout.read()
                self.assertEqual(process.wait(), 1)
            finally:
                timer.cancel()
                process.kill()
                process.communicate()
            names = sorted(p.name for p in Path(folder, "downloads").iterdir())
            self.assertEqual(names, [download_queue.STATE_NAME, "First.zip", "Second.zip"])

    def test_quit_while_waiting_ends_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "First.zip").write_text("already there")  # Asks at the start
            Path(folder, "urls.txt").write_text("https://one.com/First.zip")
            result = subprocess.run(
                [sys.executable, str(Path(download_queue.__file__).resolve()), "--watch", folder],
                cwd=folder, input="y\nq\n", capture_output=True, text=True, timeout=30,
                env=self.environment(folder))
            self.assertIn("1 of 1 downloaded", result.stdout, result.stderr)
            self.assertEqual((result.returncode, result.stderr), (0, ""))


    def test_launchers(self):
        with tempfile.TemporaryDirectory(prefix="with space ") as folder:
            name = "start-windows.bat" if os.name == "nt" else "start-mac.command"
            source = Path(download_queue.__file__).resolve().parent
            for file in ("download_queue.py", name):
                shutil.copy(source / file, folder)
            Path(folder, "urls.txt").write_text(A)
            Path(folder, "downloads").mkdir()
            download_queue.save_state(Path(folder, "downloads", download_queue.STATE_NAME), {A: "done.zip"})
            result = subprocess.run([str(Path(folder, name)), "--watch", folder], cwd=Path.home(),
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                                    env=self.environment(folder))
            self.assertIn("1 of 1 downloaded", result.stdout, result.stderr)
            self.assertNotIn("Python is missing", result.stdout)

    @unittest.skipIf(os.name == "nt", "needs a Unix terminal")
    def test_live_line_in_a_terminal(self):
        import fcntl
        import pty
        import struct
        import termios
        with tempfile.TemporaryDirectory() as folder:
            watch = Path(folder, "watch")
            watch.mkdir()
            Path(folder, "urls.txt").write_text("https://one.com/First.zip\n")
            ours, theirs = pty.openpty()
            fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            process = subprocess.Popen(
                [sys.executable, str(Path(download_queue.__file__).resolve()), "--watch", str(watch),
                 "--browser", sys.executable],
                cwd=folder, env=self.environment(folder), stdin=theirs, stdout=theirs, stderr=theirs)
            os.close(theirs)
            timer = threading.Timer(30, process.kill)
            timer.start()
            seen = ""

            def wait_for(text):
                nonlocal seen
                while text not in seen:
                    try:
                        data = os.read(ours, 4096)
                    except OSError:  # Linux, when the program has ended.
                        data = b""
                    self.assertTrue(data, f"never printed {text!r}: {seen!r}")
                    seen += data.decode()

            try:
                wait_for("\rWaiting for you to start 1 | 0 of 1 done")
                partial = watch / "First.zip.crdownload"
                partial.write_bytes(bytes(2_000_000))
                wait_for("First.zip: 2 MB | 0 of 1 done")
                partial.write_bytes(bytes(5_000_000))
                wait_for("First.zip: 5 MB, ")
                partial.rename(watch / "First.zip")
                wait_for("1 of 1 downloaded")
            finally:
                timer.cancel()
                process.kill()
                process.wait()
                os.close(ours)
            # Replay what the terminal showed: no message may be mixed with the live line.
            lines = []
            for line in seen.replace("\r\n", "\n").split("\n"):
                shown = ""
                for text in line.split("\r"):
                    shown = text + shown[len(text):]
                lines.append(shown.rstrip())
            self.assertIn("[1/1] First.zip: downloading First.zip", lines)
            self.assertTrue(any(line.startswith("[1/1] First.zip: saved as ") for line in lines), lines)
            self.assertFalse([line for line in lines if "done" in line and "already done" not in line], lines)


class QueueCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.watch = Path(temporary.name, "watch")
        self.output = Path(temporary.name, "output")
        self.watch.mkdir()
        self.output.mkdir()
        self.opened, self.questions, self.answers = [], [], []
        self.sources, self.now = {}, 0.0

    def ask(self, question):
        self.questions.append(question)
        return self.answers.pop(0) if self.answers else ""

    def line(self, seconds):
        return None

    def queue(self, links, **options):
        options.setdefault("gone", lambda url: False)
        return download_queue.Queue(links, self.watch, self.output, opener=self.opened.append,
                            notifier=lambda message: None, keyboard=self, clock=lambda: self.now,
                            sources=lambda path: self.sources.get(path.name, []), **options)

    def drop(self, name, text="data"):
        (self.watch / name).write_text(text)

    def scan(self, queue):
        queue.collect()
        queue.collect()

    def asked(self, queue):
        return [(download.name, links) for download, links in queue.questions]


class QueueTests(QueueCase):
    def test_matching_file_is_moved_and_next_link_opens(self):
        queue = self.queue([A, B])
        queue.fill()
        self.assertEqual(self.opened, [A])
        self.drop("My_File.part1.rar")
        queue.collect()
        self.assertEqual(list(queue.active), [A])  # Size not yet known to be stable.
        queue.collect()
        self.assertTrue((self.output / "My_File.part1.rar").exists())
        self.assertFalse((self.watch / "My_File.part1.rar").exists())
        queue.fill()
        self.assertEqual(self.opened, [A, B])

    def test_partial_downloads_are_not_moved(self):
        queue = self.queue([A])
        queue.fill()
        self.drop("Unconfirmed 1.crdownload")
        self.drop("My_File.part1.rar")
        self.drop("My_File.part1.rar.part")
        self.scan(queue)
        self.assertEqual(list(queue.active), [A])

    def test_growing_file_is_not_moved(self):
        queue = self.queue([A])
        queue.fill()
        for size in (1, 2, 3):
            self.drop("My_File.part1.rar", "x" * size)
            queue.collect()
        self.assertEqual(list(queue.active), [A])

    def test_recognised_download_is_not_moved_while_still_being_written(self):
        queue = self.queue([A])
        queue.fill()
        self.drop("My_File.part1.rar.crdownload")
        self.scan(queue)
        self.assertEqual([d.url for d in queue.downloads.values()], [A])
        (self.watch / "My_File.part1.rar.crdownload").unlink()
        for size in (1, 2, 3):
            self.drop("My_File.part1.rar", "x" * size)
            queue.collect()
            self.assertEqual(queue.done, {})
        queue.collect()
        self.assertEqual((self.output / "My_File.part1.rar").read_text(), "xxx")

    def test_existing_output_is_not_overwritten(self):
        (self.output / "My_File.part1.rar").write_text("old")
        queue = self.queue([A])
        queue.fill()
        self.drop("My_File.part1.rar", "new")
        self.scan(queue)
        self.assertEqual((self.output / "My_File.part1.rar").read_text(), "old")
        self.assertEqual((self.output / "My_File.part1 (1).rar").read_text(), "new")

    def test_rerun_skips_finished_links(self):
        download_queue.save_state(self.output / download_queue.STATE_NAME, {A: "My_File.part1.rar"})
        queue = self.queue([A, B])
        queue.fill()
        self.assertEqual(self.opened, [B])

    def test_record_from_before_the_rename_is_kept(self):
        old = self.output / ".megaup-done.json"
        old.write_text('{"%s": "My_File.part1.rar"}' % A)
        queue = self.queue([A, B])
        queue.fill()
        self.assertEqual(self.opened, [B])
        self.assertEqual(self.queue([A, B]).done, {A: "My_File.part1.rar"})
        self.assertFalse(old.exists())

    def test_deleted_links_are_reported_not_opened(self):
        queue = self.queue([A, B], gone=lambda url: url == A)
        queue.fill()
        self.assertEqual((queue.gone, self.opened), ([A], [B]))

    def test_skip_and_reopen(self):
        queue = self.queue([A, B], tabs=2)
        queue.fill()
        queue.command("s")  # Ambiguous with two open.
        self.assertEqual(list(queue.active), [A, B])
        queue.command("s 1")
        queue.command("r")
        self.assertEqual((queue.skipped, list(queue.active), self.opened[-1]), ([A], [B], B))

    def test_browser_can_save_straight_to_output(self):
        self.output = self.watch
        queue = self.queue([A])
        queue.fill()
        self.drop("My_File.part1.rar")
        self.scan(queue)
        self.scan(queue)
        self.assertEqual(queue.done, {A: "My_File.part1.rar"})
        self.assertEqual(queue.questions, [])


class ProgressTests(QueueCase):
    def setUp(self):
        super().setUp()
        self.messages = []

    def start(self, links=(A,), tabs=1):
        queue = self.queue(list(links), tabs=tabs)
        queue.notifier = self.messages.append
        queue.fill()
        self.messages.clear()
        return queue

    def wait(self, queue, seconds, grow=None):
        for _ in range(0, seconds, 5):
            self.now += 5
            if grow:
                with grow.open("ab") as file:
                    file.write(bytes(1000))
            queue.collect()

    def safari(self, name, size, total):
        folder = self.watch / f"{name}.download"
        folder.mkdir()
        (folder / name).write_bytes(bytes(size))
        with (folder / "Info.plist").open("wb") as file:
            plistlib.dump({"DownloadEntryProgressTotalToLoad": total}, file)
        return folder

    def test_line_with_and_without_a_full_size(self):
        queue = self.start()
        self.assertEqual(queue.progress(99), "Waiting for you to start 1 | 0 of 1 done")
        folder = self.safari("My_File.part1.rar", 1_000_000, 10_000_000)
        queue.collect()
        self.now += 5
        (folder / "My_File.part1.rar").write_bytes(bytes(2_000_000))
        queue.collect()
        self.assertEqual(queue.progress(99),
                         "My_File.part1.rar: 2 MB of 10 MB (20%), 200 KB/s, 1 min left | 0 of 1 done")
        (folder / "Info.plist").write_text("half writ")
        queue.collect()
        self.assertEqual(queue.progress(99), "My_File.part1.rar: 2 MB, 200 KB/s | 0 of 1 done")

    def test_line_fits_the_window(self):
        queue = self.start()
        self.drop("My_File.part1.rar.crdownload")
        self.scan(queue)
        self.assertEqual(queue.progress(35), "My_Fil...t1.rar: 0 KB | 0 of 1 done")
        self.assertLessEqual(len(queue.progress(20)), 20)
        self.assertEqual(download_queue.shorten("漢字漢字漢字.rar", 11), "漢字...rar")

    def test_download_without_a_name_or_link_is_shown(self):
        queue = self.start([A, B], tabs=2)
        self.drop("Unconfirmed 1.crdownload")
        self.scan(queue)
        self.assertEqual(queue.progress(99), "download: 0 KB | waiting for you to start 1 | 0 of 2 done")

    def test_downloads_that_are_not_ours_are_not_shown(self):
        self.drop("Other.zip.crdownload")
        queue = self.start()
        self.wait(queue, 300)
        self.assertEqual(queue.progress(99), "Waiting for you to start 1 | 0 of 1 done")
        self.assertEqual(self.messages, [])

    def test_stopped_download_is_reported_once(self):
        queue = self.start()
        partial = self.watch / "My_File.part1.rar.crdownload"
        self.wait(queue, 300, grow=partial)
        self.assertEqual(self.messages, [])
        self.wait(queue, 115)
        self.assertEqual(self.messages, [])
        self.wait(queue, 300)
        self.assertEqual(self.messages, ["Needs you: My_File.part1.rar has not grown for 2 minutes."])
        self.assertIn(", stopped | ", queue.progress(99))
        self.wait(queue, 5, grow=partial)
        self.assertNotIn("stopped", queue.progress(99))
        self.wait(queue, 200)
        self.assertEqual(len(self.messages), 2)

    def test_no_false_alarm_after_sleep_or_a_long_extraction(self):
        queue = self.start()
        self.drop("My_File.part1.rar.crdownload")
        self.wait(queue, 60)
        self.now += 3600
        queue.collect()
        self.wait(queue, 100)
        self.assertEqual(self.messages, [])

    def test_cancelled_download_is_reported(self):
        queue = self.start()
        self.drop("My_File.part1.rar.crdownload")
        self.wait(queue, 20)
        (self.watch / "My_File.part1.rar.crdownload").unlink()
        self.wait(queue, 200)
        self.assertEqual(self.messages,
                         ["Needs you: My_File.part1.rar is no longer in the folder. Was it cancelled?"])
        self.assertEqual(queue.progress(99), "Waiting for you to start 1 | 0 of 1 done")
        self.drop("My_File.part1.rar")  # And starting it again still works.
        self.scan(queue)
        self.assertIn(A, queue.done)

    def test_finished_or_restarted_download_is_not_reported_as_cancelled(self):
        queue = self.start([A, B], tabs=2)
        self.drop("My_File.part1.rar.crdownload")
        self.drop("Other File.zip.crdownload")
        self.wait(queue, 20)
        (self.watch / "My_File.part1.rar.crdownload").rename(self.watch / "My_File.part1.rar")
        (self.watch / "Other File.zip.crdownload").unlink()
        self.wait(queue, 10)
        self.drop("Other File (1).zip.crdownload", "again")
        self.wait(queue, 100)
        self.assertEqual((list(queue.done), self.messages), ([A], []))

    def test_restart_replaces_a_stopped_download(self):
        queue = self.start()
        self.drop("My_File.part1.rar.crdownload")
        self.wait(queue, 200)
        self.assertEqual(len(self.messages), 1)
        queue.command("r 1")
        self.wait(queue, 200, grow=self.watch / "My_File.part1 (1).rar.crdownload")
        self.assertIn("My_File.part1 (1).rar: ", queue.progress(99))
        self.assertEqual(len(self.messages), 1)


class IdentifyTests(QueueCase):
    """Which link does a download belong to?"""
    X, Y = "https://one.com/page/1", "https://two.com/page/2"  # No file names

    def start(self, links, tabs=None):
        queue = self.queue(links, tabs=tabs or len(links))
        queue.fill()
        self.now += 60
        return queue

    def test_soon_after_the_only_open_link(self):
        queue = self.start([self.X])
        self.drop("whatever.zip")
        self.scan(queue)
        self.assertEqual(queue.done, {self.X: "whatever.zip"})

    def test_long_after_opening_asks(self):
        queue = self.start([self.X])
        self.now += download_queue.START_WINDOW
        self.drop("whatever.zip")
        self.scan(queue)
        self.assertEqual(self.asked(queue), [("whatever.zip", [self.X])])

    def test_start_time_counts_not_finish_time(self):
        for partial in ("Unconfirmed 42.crdownload", "whatever.zip.crdownload", "whatever.xYz12AbC.zip.part"):
            with self.subTest(partial):
                self.setUp()
                queue = self.start([self.X])
                self.drop(partial)
                self.scan(queue)
                self.now += 5 * 3600
                self.scan(queue)
                (self.watch / partial).rename(self.watch / "whatever.zip")
                self.scan(queue)
                self.assertEqual(queue.done, {self.X: "whatever.zip"})

    def test_running_before_the_script_is_never_touched(self):
        for partial in ("mine.zip.download", "Unconfirmed 42.crdownload", "mine.aB12.zip.part"):
            with self.subTest(partial):
                self.setUp()
                self.drop(partial)
                queue = self.start([self.X])
                self.sources = {"mine.zip": [self.X]}  # Even if it comes from the same page.
                self.scan(queue)
                (self.watch / partial).rename(self.watch / "mine.zip")
                self.scan(queue)
                self.assertTrue((self.watch / "mine.zip").exists())
                self.assertEqual((queue.done, queue.questions), ({}, []))

    def test_safari_folder_running_before_the_script(self):
        bundle = self.watch / "mine.zip.download"
        bundle.mkdir()
        (bundle / "mine.zip").write_text("half")
        queue = self.start([self.X])
        self.scan(queue)
        (self.watch / "mine.zip").write_text("copied, so a new inode")
        shutil.rmtree(bundle)
        self.scan(queue)
        self.assertEqual((queue.done, queue.questions), ({}, []))

    def test_safari_folder_is_recognised_while_downloading(self):
        queue = self.start([self.X, self.Y])
        bundle = self.watch / "movie.zip.download"
        bundle.mkdir()
        (bundle / "movie.zip").write_text("half")
        self.sources = {"movie.zip.download": ["https://cdn.net/f?token=1", "https://dl.two.com/"]}
        self.scan(queue)
        self.assertEqual([d.url for d in queue.downloads.values()], [self.Y])
        self.assertEqual(queue.done, {})
        (bundle / "movie.zip").rename(self.watch / "movie.zip")
        bundle.rmdir()
        self.scan(queue)
        self.assertEqual(queue.done, {self.Y: "movie.zip"})

    def test_names_decide_between_links_on_one_site(self):
        queue = self.start([A, B])
        self.sources = {"Other File [megaup].zip": ["https://cdn.net/x", "https://download.megaup.net/"]}
        self.drop("Other File [megaup].zip")
        self.scan(queue)
        self.assertEqual(queue.done, {B: "Other File [megaup].zip"})
        self.assertEqual(queue.questions, [])

    def test_download_from_another_site_asks_and_does_not_block(self):
        queue = self.start([A, B])
        self.sources = {"invoice.pdf": ["https://mail.example.com/"]}
        self.drop("invoice.pdf")
        self.scan(queue)
        self.scan(queue)
        self.assertEqual(self.asked(queue), [("invoice.pdf", [A, B])])  # Once, not every second.
        self.drop("Other File.zip")
        self.scan(queue)
        self.assertEqual(list(queue.done), [B])
        queue.command("n")
        self.scan(queue)
        self.assertTrue((self.watch / "invoice.pdf").exists())
        self.assertEqual(queue.questions, [])

    def test_answering_with_a_number_or_yes(self):
        first, second = "https://one.com/1", "https://one.com/2"
        queue = self.start([first, second])
        self.drop("b.zip")
        self.drop("c.zip")
        self.scan(queue)
        self.assertEqual(len(queue.questions), 2)
        queue.command("7")
        queue.command("y")  # Two links possible, so "yes" means nothing.
        self.assertEqual(len(queue.questions), 2)
        queue.command("2")
        queue.collect()
        self.assertEqual(queue.done, {second: "b.zip"})
        queue.command("y")
        queue.collect()
        self.assertEqual(queue.done, {second: "b.zip", first: "c.zip"})

    def test_commands_still_work_while_a_question_is_open(self):
        queue = self.start([A, B])
        self.drop("invoice.pdf")
        self.scan(queue)
        queue.command("s 1")
        self.assertEqual(queue.skipped, [A])

    def test_question_survives_the_end_of_the_download(self):
        queue = self.start([A, B])
        self.sources = {"odd.zip.download": ["https://download.megaup.net/"]}
        self.drop("odd.zip.download")
        self.scan(queue)
        self.assertEqual(len(queue.questions), 1)
        (self.watch / "odd.zip").write_text("copied, so a new inode")
        (self.watch / "odd.zip.download").unlink()
        self.scan(queue)
        queue.command("1")
        self.scan(queue)
        self.assertEqual(queue.done, {A: "odd.zip"})

    def test_second_copy_is_not_given_to_another_link(self):
        queue = self.start([A, self.X])
        self.drop("My_File.part1.rar.crdownload")
        self.drop("My_File.part1 (1).rar.crdownload")
        self.scan(queue)
        for name in ("My_File.part1.rar", "My_File.part1 (1).rar"):
            (self.watch / (name + ".crdownload")).rename(self.watch / name)
            self.scan(queue)
        self.assertEqual(list(queue.done), [A])
        self.assertEqual(queue.questions, [])

    def test_after_a_restart(self):
        for running in (False, True):
            with self.subTest(running=running):
                self.setUp()
                name = "My_File.part1.rar"
                self.drop(name + ".download" * running)
                self.answers = ["y"]
                queue = self.queue([A, B])
                queue.adopt()
                if running:
                    self.assertEqual(queue.done, {})
                    queue.fill()
                    self.assertEqual(self.opened, [])  # Its page is not opened again.
                    (self.watch / (name + ".download")).rename(self.watch / name)
                    self.scan(queue)
                self.assertEqual(queue.done, {A: name})

    def test_after_a_restart_no_means_no(self):
        self.drop("My_File.part1.rar")
        queue = self.queue([A])
        queue.adopt()
        queue.fill()
        self.scan(queue)
        self.assertEqual((len(self.questions), self.opened, queue.done), (1, [A], {}))

    @unittest.skipUnless(os.name == "nt", "Windows records it this way")
    def test_reading_recorded_sources_on_windows(self):
        self.drop("a.zip")
        self.assertEqual(download_queue.recorded_sources(self.watch / "a.zip"), [])
        self.drop("a.zip:Zone.Identifier", "[ZoneTransfer]\nZoneId=3\nReferrerUrl=https://download.megaup.net/\n"
                                           "HostUrl=https://cdn.net/f?token=1\n")
        self.assertEqual(download_queue.recorded_sources(self.watch / "a.zip"),
                         ["https://cdn.net/f?token=1", "https://download.megaup.net/"])

    def test_file_still_in_use_is_moved_later(self):
        queue = self.start([A])
        self.drop("My_File.part1.rar")
        with mock.patch.object(download_queue, "move_without_overwriting", side_effect=PermissionError(13, "in use")):
            self.scan(queue)
            queue.collect()
        self.assertEqual((queue.done, list(queue.active)), ({}, [A]))
        queue.collect()
        self.assertEqual(queue.done, {A: "My_File.part1.rar"})

    @unittest.skipUnless(sys.platform == "darwin", "macOS records it this way")
    def test_reading_recorded_sources_on_macos(self):
        urls = ["https://cdn.net/f?token=1", "https://download.megaup.net/"]
        self.drop("a.zip")
        self.assertEqual(download_queue.recorded_sources(self.watch / "a.zip"), [])
        for value, expected in ((plistlib.dumps(urls, fmt=plistlib.FMT_BINARY), urls), (b"junk", [])):
            subprocess.run(["xattr", "-wx", "com.apple.metadata:kMDItemWhereFroms", value.hex(),
                            str(self.watch / "a.zip")], check=True)
            self.assertEqual(download_queue.recorded_sources(self.watch / "a.zip"), expected)


class ExtractorTests(unittest.TestCase):
    def find(self, tools, keka=False):
        """tools: name -> what "name i" prints. Returns the names found."""
        def which(name, path=None):
            return name if name in tools and not path else None

        def run(command, **options):
            return mock.Mock(stdout=tools[command[0]])

        with mock.patch.object(download_queue.shutil, "which", side_effect=which), \
             mock.patch.object(download_queue.subprocess, "run", side_effect=run), \
             mock.patch.object(download_queue.sys, "platform", "darwin" if keka else "linux"), \
             mock.patch.object(download_queue.Path, "is_file", lambda path: "Applications" in str(path)
                               and Path.home() not in path.parents):
            return ["Keka" if "--cli" in command else command[-1] for command in download_queue.find_extractors()]

    def test_order(self):
        opens_only = " 0     F         Rar5     rar r00       R a r ! 1A 07 01 00\n"
        full = opens_only + " 0  D     40305 Rar5\n"
        self.assertEqual(self.find({"7z": full, "unar": ""}, keka=True), ["7z", "Keka", "unar"])
        self.assertEqual(self.find({"7z": opens_only, "unar": ""}, keka=True), ["Keka", "unar"])
        self.assertEqual(self.find({"7z": opens_only, "unrar": "", "unar": ""}), ["unrar", "unar"])
        self.assertEqual(self.find({"7z": opens_only}), [])

    @unittest.skipUnless(os.environ.get("CI"), "only where an extractor must be installed")
    def test_an_extractor_is_found(self):
        self.assertTrue(download_queue.find_extractors())


KEKA = [command for command in download_queue.find_extractors() if "--cli" in command]


class ArchiveTests(QueueCase):
    tools = [[shutil.which("unar")]]

    def setUp(self):
        super().setUp()
        if not self.tools or not self.tools[0][0]:
            self.skipTest("extractor not installed")
        patch = mock.patch.object(download_queue, "find_extractors", return_value=self.tools)
        patch.start()
        self.addCleanup(patch.stop)

    def download(self, files, listed=None, final=True, **options):
        """Finish a download of each file, then extract. Returns the queue."""
        names = listed or list(files)
        queue = self.queue([f"https://megaup.net/id{i}/{n}" for i, n in enumerate(names)], tabs=len(names), **options)
        queue.fill()
        for name, data in files.items():
            (self.watch / name).write_bytes(data)
            self.scan(queue)
            queue.extract_archives()
        if final:
            queue.extract_archives(final=True)
        return queue

    def left(self):
        return sorted(p.name for p in self.output.iterdir() if p.name != download_queue.STATE_NAME)

    def parts(self, contents, pattern="m.part{}.rar"):
        return {pattern.format(i): data for i, data in enumerate(contents, 1)}

    def test_single_rar(self):
        for make in (rar4, rar5):
            with self.subTest(make.__name__):
                queue = self.download({f"{make.__name__}.rar": make([(f"{make.__name__}.bin", MOVIE)])[0]})
                self.assertEqual((self.output / f"{make.__name__}.bin").read_bytes(), MOVIE)
                self.assertEqual(queue.kept, {})
        self.assertEqual(self.left(), ["rar4.bin", "rar5.bin"])

    def test_several_files_get_a_folder(self):
        self.download({"Stuff.rar": rar5(EVEN)[0]})
        self.assertEqual(self.left(), ["Stuff"])
        self.assertEqual((self.output / "Stuff" / "two.txt").read_bytes(), b"other file")

    def test_parts_wait_for_each_other_then_go(self):
        for make in (rar4, rar5):
            with self.subTest(make.__name__):
                files = self.parts(make([(f"{make.__name__}.bin", MOVIE)], 11), make.__name__ + ".part{}.rar")
                backwards = dict(reversed(list(files.items())))
                with mock.patch.object(download_queue, "extract", wraps=download_queue.extract) as extract:
                    queue = self.download(backwards)
                self.assertEqual(extract.call_count, 1)
                self.assertEqual((self.output / f"{make.__name__}.bin").read_bytes(), MOVIE)
                self.assertEqual(queue.kept, {})
        self.assertEqual(self.left(), ["rar4.bin", "rar5.bin"])

    def test_ten_or_more_parts_with_a_file_in_each(self):
        # From part1.rar, unar itself stops after part9.rar and reports success.
        files = [(f"{i:02}.txt", b"0123456789") for i in range(1, 13)]
        for make in (rar4, rar5):
            for pattern in ("{}", "{:02}"):
                with self.subTest(make=make.__name__, pattern=pattern):
                    self.setUp()
                    self.download(self.parts(make(files, 12), f"m.part{pattern}.rar"))
                    self.assertEqual(self.left(), ["m"])
                    self.assertEqual(sorted(p.name for p in (self.output / "m").iterdir()), [n for n, _ in files])

    def test_keep(self):
        files = self.parts(rar5([("movie.bin", MOVIE)], 3))
        queue = self.download(files, keep=True)
        self.assertEqual(self.left(), [*sorted(files), "movie.bin"])
        self.assertEqual(queue.kept, {})  # Nothing went wrong, so nothing to report.
        again = self.queue([f"https://megaup.net/id{i}/{name}" for i, name in enumerate(files)])
        again.extract_archives(final=True)  # Not extracted a second time, nor deleted without --keep.
        self.assertEqual(self.left(), [*sorted(files), "movie.bin"])

    def test_old_style_volume_names(self):
        contents = rar4([("movie.bin", MOVIE)], 3, new_names=False)
        self.download(dict(zip(["m.rar", "m.r00", "m.r01"], contents)))
        self.assertEqual(self.left(), ["movie.bin"])
        self.assertEqual((self.output / "movie.bin").read_bytes(), MOVIE)

    def test_nothing_is_deleted_when_a_part_is_missing(self):
        for make in (rar4, rar5):
            for title, files in (("cut", [("movie.bin", MOVIE)]), ("even", EVEN)):
                for lost in (1, 2):
                    with self.subTest(make=make.__name__, files=title, lost=lost):
                        self.setUp()
                        files_left = self.parts(make(files, 2))
                        del files_left[f"m.part{lost}.rar"]
                        queue = self.download(files_left)
                        self.assertEqual(self.left(), sorted(files_left))
                        self.assertIn("missing", queue.kept["m.part*.rar"])

    def test_nothing_is_deleted_when_damaged(self):
        good = rar5([("movie.bin", MOVIE)], 3)
        flipped = bytearray(good[1])
        flipped[5000] ^= 255
        cases = {
            "flipped": self.parts([good[0], bytes(flipped), good[2]]),
            "cut off": self.parts([good[0], good[1], good[2][:4000]]),
            "web page": {"m.rar": b"<html>error</html>"},
        }
        for title, files in cases.items():
            with self.subTest(title):
                self.setUp()
                queue = self.download(files)
                self.assertEqual(self.left(), sorted(files))
                self.assertIn(" failed: ", "".join(queue.kept.values()))

    def test_no_end_marker_is_extracted_once_but_kept(self):
        old = rar4([("movie.bin", MOVIE)])[0][:-7]
        queue = self.download({"m.rar": old})
        self.assertIn("could not confirm", queue.kept["m.rar"])
        self.assertEqual(self.left(), ["m.rar", "movie.bin"])
        again = self.queue(["https://megaup.net/id0/m.rar"])
        again.extract_archives(final=True)
        self.assertEqual(self.left(), ["m.rar", "movie.bin"])

    def test_browser_renamed_part(self):
        contents = rar5([("movie.bin", MOVIE)], 2)
        self.download({"m.part1 (1).rar": contents[0], "m.part2.rar": contents[1]},
                      listed=["m.part1.rar", "m.part2.rar"])
        self.assertEqual(self.left(), ["movie.bin"])

    def test_your_own_archives_and_files_are_left_alone(self):
        (self.output / "mine.rar").write_bytes(rar5(EVEN)[0])
        (self.output / "movie.bin").write_text("mine")
        self.download({"m.rar": rar5([("movie.bin", MOVIE)])[0]})
        self.assertEqual(self.left(), ["mine.rar", "movie (1).bin", "movie.bin"])
        self.assertEqual((self.output / "movie.bin").read_text(), "mine")

    def test_archive_cannot_write_outside_the_output(self):
        self.download({"m.rar": rar5([("../../escaped.txt", b"x")])[0]})
        self.assertEqual(sorted(p.name for p in self.output.parent.iterdir()), ["output", "watch"])

    def test_interrupted_extraction_keeps_the_archive(self):
        with mock.patch.object(download_queue, "extract", side_effect=KeyboardInterrupt):
            queue = self.queue(["https://megaup.net/id0/m.rar"])
            queue.fill()
            (self.watch / "m.rar").write_bytes(rar5(EVEN)[0])
            self.scan(queue)
            self.assertFalse(queue.run())
        self.assertEqual(self.left(), ["m.rar"])
        self.assertIn("interrupted", queue.kept["m.rar"])

    def test_parts_without_links(self):
        # Such as on a USB drive under Windows
        with mock.patch.object(download_queue.os, "symlink", side_effect=OSError), \
             mock.patch.object(download_queue.os, "link", side_effect=OSError):
            self.download(self.parts(rar5([("movie.bin", MOVIE)], 3)))
        self.assertEqual(self.left(), ["movie.bin"])

    def test_parts_with_hard_links(self):
        with mock.patch.object(download_queue.os, "symlink", side_effect=OSError):
            self.download(self.parts(rar5([("movie.bin", MOVIE)], 11)))
        self.assertEqual(self.left(), ["movie.bin"])

    def test_password(self):
        with mock.patch.object(download_queue.subprocess, "run", return_value=mock.Mock(
                returncode=2, stdout="ERROR: Data Error in encrypted file. Wrong password? : a.txt")):
            queue = self.download({"m.rar": rar5(EVEN)[0]})
        self.assertEqual((self.left(), queue.kept), (["m.rar"], {"m.rar": "it needs a password"}))

    def test_without_an_extractor(self):
        with mock.patch.object(download_queue, "find_extractors", return_value=[]):
            queue = self.download({"m.rar": rar5(EVEN)[0]})
        self.assertEqual(self.left(), ["m.rar"])
        self.assertIn("nothing installed", queue.kept["m.rar"])

    def test_browser_saving_straight_to_output(self):
        self.output = self.watch
        queue = self.download({"m.rar": rar5([("movie.bin", MOVIE)])[0]})
        queue.active = {A: 0}  # The extracted file must not be offered as a download.
        self.scan(queue)
        self.assertEqual(queue.questions, [])
        self.assertEqual(self.left(), ["movie.bin"])


class SevenZipArchiveTests(ArchiveTests):
    """The same with 7-Zip. These files are not compressed, so any version will do."""
    tools = [[shutil.which("7zz") or shutil.which("7z")]]


class UnrarArchiveTests(ArchiveTests):
    """The same with unrar, which is also what Keka uses."""
    tools = [[shutil.which("unrar")]]


class KekaArchiveTests(ArchiveTests):
    """The same with Keka. It must be allowed to use the temporary folder, so for example:
    TMPDIR=~/some-folder python3 -m unittest"""
    tools = KEKA

    def setUp(self):
        super().setUp()
        (self.output / "test.rar").write_bytes(rar5(EVEN)[0])
        target, reason = download_queue.extract("test.rar", {1: "test.rar"}, self.output, KEKA)
        shutil.rmtree(self.output)
        self.output.mkdir()
        if "File Access" in reason:
            self.skipTest("Keka is not allowed to use this folder")
        self.assertIsNotNone(target, reason)


@unittest.skipUnless(KEKA and shutil.which("unar"), "needs Keka and unar")
class KekaWithoutAccessTests(QueueCase):
    def test_the_next_extractor_takes_over(self):
        refusal = [sys.executable, "-c", "print('* Keka has no file access to x'); raise SystemExit(2)"]
        for keka in (KEKA[0], refusal):
            with self.subTest(keka[0]):
                self.setUp()
                (self.output / "m.rar").write_bytes(rar5([("movie.bin", MOVIE)])[0])
                target, reason = download_queue.extract("m.rar", {1: "m.rar"}, self.output,
                                                        [keka, [shutil.which("unar")]])
                self.assertEqual((target and target.read_bytes(), reason), (MOVIE, ""))
        target, reason = download_queue.extract("m.rar", {1: "m.rar"}, self.output, [refusal])
        self.assertIsNone(target)
        self.assertIn("File Access", reason)


if __name__ == "__main__":
    unittest.main()

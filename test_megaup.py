import shutil
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

import megaup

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
        text = f"\ufeff{A}\n\n# note\n {B} \r\n{A}\nhttps://evilmegaup.net/x\nfile:///etc/passwd\n-a\nhttps://megaup.net/\n"
        links, bad = megaup.parse_links(text)
        self.assertEqual(links, [A, B])
        self.assertEqual(bad, ["https://evilmegaup.net/x", "file:///etc/passwd", "-a", "https://megaup.net/"])

    def test_names(self):
        self.assertEqual(megaup.expected_name(B), "Other File.zip")
        self.assertIsNone(megaup.expected_name(NO_NAME))
        self.assertEqual(megaup.normalise("My_File.part1.rar"), megaup.normalise("my file.part1 (2).rar"))
        self.assertNotEqual(megaup.normalise("x.part1.rar"), megaup.normalise("x.part2.rar"))


class QueueCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.watch = Path(temporary.name, "watch")
        self.output = Path(temporary.name, "output")
        self.watch.mkdir()
        self.output.mkdir()
        self.opened, self.questions, self.answers = [], [], []

    def queue(self, links, **options):
        def asker(question):
            self.questions.append(question)
            return self.answers.pop(0) if self.answers else ""
        options.setdefault("gone", lambda url: False)
        return megaup.Queue(links, self.watch, self.output, opener=self.opened.append,
                            notifier=lambda message: None, asker=asker, **options)

    def drop(self, name, text="data"):
        (self.watch / name).write_text(text)

    def scan(self, queue):
        queue.collect()
        queue.collect()


class QueueTests(QueueCase):

    def test_matching_file_is_moved_and_next_link_opens(self):
        queue = self.queue([A, B])
        queue.fill()
        self.assertEqual(self.opened, [A])
        self.drop("My_File.part1.rar")
        queue.collect()
        self.assertEqual(queue.active, [A])  # Size not yet known to be stable.
        queue.collect()
        self.assertTrue((self.output / "My_File.part1.rar").exists())
        self.assertFalse((self.watch / "My_File.part1.rar").exists())
        queue.fill()
        self.assertEqual(self.opened, [A, B])
        self.assertEqual(self.questions, [])

    def test_partial_downloads_are_ignored(self):
        queue = self.queue([A])
        queue.fill()
        self.drop("Unconfirmed 1.crdownload")
        self.drop("My_File.part1.rar")
        self.drop("My_File.part1.rar.part")
        self.scan(queue)
        self.assertEqual(queue.active, [A])

    def test_growing_file_is_not_moved(self):
        queue = self.queue([A])
        queue.fill()
        for size in (1, 2, 3):
            self.drop("My_File.part1.rar", "x" * size)
            queue.collect()
        self.assertEqual(queue.active, [A])

    def test_unrelated_file_stays_unless_confirmed(self):
        queue = self.queue([A])
        queue.fill()
        self.drop("invoice.pdf")
        self.scan(queue)
        self.scan(queue)
        self.assertTrue((self.watch / "invoice.pdf").exists())
        self.assertEqual(len(self.questions), 1)  # Asked once, not every second.

    def test_link_without_name_asks(self):
        self.answers = ["1"]
        queue = self.queue([NO_NAME])
        queue.fill()
        self.drop("whatever.zip")
        self.scan(queue)
        self.assertEqual(queue.done, {NO_NAME: "whatever.zip"})

    def test_two_tabs_finish_out_of_order(self):
        queue = self.queue([A, B], tabs=2)
        queue.fill()
        self.drop("Other File.zip")
        self.scan(queue)
        self.assertEqual(queue.active, [A])
        self.assertEqual(self.questions, [])

    def test_existing_output_is_not_overwritten(self):
        (self.output / "My_File.part1.rar").write_text("old")
        queue = self.queue([A])
        queue.fill()
        self.drop("My_File.part1.rar", "new")
        self.scan(queue)
        self.assertEqual((self.output / "My_File.part1.rar").read_text(), "old")
        self.assertEqual((self.output / "My_File.part1 (1).rar").read_text(), "new")

    def test_rerun_skips_finished_links(self):
        megaup.save_state(self.output / megaup.STATE_NAME, {A: "My_File.part1.rar"})
        queue = self.queue([A, B])
        queue.fill()
        self.assertEqual(self.opened, [B])

    def test_file_from_before_the_run_needs_a_yes(self):
        self.drop("My_File.part1.rar")
        self.answers = ["", "y"]
        queue = self.queue([A])
        queue.fill()
        self.scan(queue)
        self.assertEqual(self.opened, [A])
        self.assertTrue((self.watch / "My_File.part1.rar").exists())
        again = self.queue([A])
        again.fill()
        self.assertTrue((self.output / "My_File.part1.rar").exists())

    def test_deleted_links_are_reported_not_opened(self):
        queue = self.queue([A, B], gone=lambda url: url == A)
        queue.fill()
        self.assertEqual((queue.gone, self.opened), ([A], [B]))

    def test_skip_and_reopen(self):
        queue = self.queue([A, B], tabs=2)
        queue.fill()
        queue.command("s")  # Ambiguous with two open.
        self.assertEqual(queue.active, [A, B])
        queue.command("s 1")
        queue.command("r")
        self.assertEqual((queue.skipped, queue.active, self.opened[-1]), ([A], [B], B))

    def test_browser_can_save_straight_to_output(self):
        self.output = self.watch
        queue = self.queue([A])
        queue.fill()
        self.drop("My_File.part1.rar")
        self.scan(queue)
        self.scan(queue)
        self.assertEqual(queue.done, {A: "My_File.part1.rar"})
        self.assertEqual(self.questions, [])


@unittest.skipUnless(shutil.which("unar"), "needs unar")
class ArchiveTests(QueueCase):
    def download(self, files, listed=None, final=True):
        """Finish a download of each file, then extract. Returns the queue."""
        names = listed or list(files)
        queue = self.queue([f"https://megaup.net/id{i}/{n}" for i, n in enumerate(names)], tabs=len(names))
        queue.fill()
        for name, data in files.items():
            (self.watch / name).write_bytes(data)
            self.scan(queue)
            queue.extract_archives()
        if final:
            queue.extract_archives(final=True)
        return queue

    def left(self):
        return sorted(p.name for p in self.output.iterdir() if p.name != megaup.STATE_NAME)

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
                with mock.patch.object(megaup, "extract", wraps=megaup.extract) as extract:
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
                self.assertIn("unar failed", "".join(queue.kept.values()))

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
        with mock.patch.object(megaup, "extract", side_effect=KeyboardInterrupt):
            queue = self.queue(["https://megaup.net/id0/m.rar"])
            queue.fill()
            (self.watch / "m.rar").write_bytes(rar5(EVEN)[0])
            self.scan(queue)
            self.assertFalse(queue.run())
        self.assertEqual(self.left(), ["m.rar"])
        self.assertIn("interrupted", queue.kept["m.rar"])

    def test_without_unar(self):
        with mock.patch.object(megaup.shutil, "which", return_value=None):
            queue = self.download({"m.rar": rar5(EVEN)[0]})
        self.assertEqual(self.left(), ["m.rar"])
        self.assertIn("not installed", queue.kept["m.rar"])

    def test_browser_saving_straight_to_output(self):
        self.output = self.watch
        queue = self.download({"m.rar": rar5([("movie.bin", MOVIE)])[0]})
        queue.active = [A]  # The extracted file must not be offered as a download.
        self.scan(queue)
        self.assertEqual(self.questions, [])
        self.assertEqual(self.left(), ["movie.bin"])


if __name__ == "__main__":
    unittest.main()

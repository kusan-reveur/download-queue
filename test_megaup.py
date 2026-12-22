import tempfile
import unittest
from pathlib import Path

import megaup

A = "https://megaup.net/abc123/My_File.part1.rar"
B = "https://megaup.net/def456/Other+File.zip"
NO_NAME = "https://megaup.net/ghi789"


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


class QueueTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

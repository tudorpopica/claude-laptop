"""The phone's Send on a Jira draft: every CSV in the ticket's folder goes up with the comment, or none do.

Run: /usr/bin/python3 -I ~/.claude/watchers/laptop-app/tests/test_send_jira.py
jira_comment.py and draft_to_adf.py are faked; the test checks the argv Send builds and what it does with the files.
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("laptop_server", HERE / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

URL = "https://example.atlassian.net/browse/ABC-1"


class SendJira(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "tmp").mkdir()
        self.csv = self.tmp / "csv"
        self.calls, self.pings = [], []
        self.jira_code = 0
        self.saved = server.BASE, server.run, server.set_ping
        server.BASE = self.tmp

        def fake_run(argv, timeout=120, cwd=None):
            argv = [str(a) for a in argv]
            self.calls.append(argv)
            if argv[1].endswith("draft_to_adf.py"):
                Path(argv[3]).write_text("{}")
                return 0, ""
            return self.jira_code, "jira says no" if self.jira_code else "posted"

        server.run = fake_run
        server.set_ping = lambda job, pid, **f: self.pings.append((pid, f))
        self.job = {"id": "work", "csv": str(self.csv)}

    def tearDown(self):
        server.BASE, server.run, server.set_ping = self.saved

    def files(self, *names, key="ABC-1"):
        folder = self.csv / key
        folder.mkdir(parents=True, exist_ok=True)
        for n in names:
            (folder / n).write_text("a,b\n1,2\n")

    def send(self, text, url=URL):
        return server.send_jira(self.job, {"id": "d1", "channelUrl": url, "text": text})

    def jira_argv(self):
        return next(c for c in self.calls if c[1].endswith("jira_comment.py"))

    def attached(self):
        argv = self.jira_argv()
        return sorted(Path(argv[i + 1]).name for i, a in enumerate(argv) if a == "--attach")

    def test_every_csv_in_the_folder_is_attached(self):
        self.files("a.csv", "b.csv", "notes.txt")
        r = self.send("Here are the ports, see the attached CSV")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.attached(), ["a.csv", "b.csv"])
        self.assertIn("a.csv", r["message"])
        self.assertIn("b.csv", r["message"])

    def test_sent_files_move_to_the_archive(self):
        self.files("a.csv", "b.csv")
        self.send("CSV attached")
        self.assertEqual(sorted(f.name for f in (self.csv / "ABC-1").glob("*.csv")), [])
        self.assertEqual(sorted(f.name for f in (self.csv / "_archive" / "ABC-1").glob("*.csv")), ["a.csv", "b.csv"])
        self.assertEqual(self.pings[0][0], "d1")

    def test_archive_keeps_an_older_file_with_the_same_name(self):
        self.files("a.csv")
        (self.csv / "_archive" / "ABC-1").mkdir(parents=True)
        (self.csv / "_archive" / "ABC-1" / "a.csv").write_text("old")
        self.send("file attached")
        archived = sorted(f.name for f in (self.csv / "_archive" / "ABC-1").glob("a*.csv"))
        self.assertEqual(len(archived), 2)
        self.assertEqual((self.csv / "_archive" / "ABC-1" / "a.csv").read_text(), "old")

    def test_no_file_mention_means_no_attachment(self):
        self.files("a.csv")
        r = self.send("Thanks, merged")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.attached(), [])
        self.assertTrue((self.csv / "ABC-1" / "a.csv").exists())

    def test_failed_post_keeps_files_and_the_draft(self):
        self.files("a.csv")
        self.jira_code = 1
        r = self.send("CSV attached")
        self.assertFalse(r["ok"])
        self.assertTrue((self.csv / "ABC-1" / "a.csv").exists())
        self.assertEqual(self.pings, [])

    def test_only_this_tickets_folder(self):
        self.files("other.csv", key="ABC-2")
        self.files("mine.csv")
        self.send("CSV attached")
        self.assertEqual(self.attached(), ["mine.csv"])

    def test_reply_goes_under_the_linked_comment(self):
        self.send("ok", url=URL + "?focusedCommentId=4242")
        argv = self.jira_argv()
        self.assertEqual(argv[argv.index("--reply-to") + 1], "4242")

    def test_board_warns_when_csvs_are_not_mentioned(self):
        self.files("a.csv")
        files, mentioned = server.csv_for(self.job, "ABC-1", "Thanks, merged")
        self.assertEqual([f.name for f in files], ["a.csv"])
        self.assertFalse(mentioned)


if __name__ == "__main__":
    unittest.main(verbosity=2)

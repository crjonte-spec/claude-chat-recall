"""Runs chats.py as Claude does, against made-up exports in a temporary folder."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "chats.py"

# Stands in for a browser: notes the link, then saves a zip a moment later, as a real one would.
FAKE_BROWSER = """
import json, pathlib, subprocess, sys, time, zipfile
root, url = pathlib.Path(__file__).parent, sys.argv[1]
if len(sys.argv) == 2:
    with open(root / "opened.txt", "a") as f:
        f.write(url + "\\n")
    if not (root / "signed_out").exists():
        quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.Popen([sys.executable, __file__, url, "save"], **quiet)
else:
    time.sleep(1.5)
    name = url.rsplit("/", 1)[1]
    chat = {"uuid": name, "name": "Chat " + name, "created_at": "2026-01-01", "chat_messages": []}
    with zipfile.ZipFile(root / "saving", "w") as z:
        z.writestr("conversations.json", json.dumps([chat]))
    (root / "saving").rename(root / "downloads" / (name + ".zip"))
"""


def message(sender, text, **more):
    return {"sender": sender, "created_at": "2026-03-01T10:00:00Z", "text": text, **more}


def chat(chat_id, title, *messages, updated="2026-03-02T10:00:00Z"):
    messages = [message("human", m) if isinstance(m, str) else m for m in messages]
    return {
        "uuid": chat_id, "name": title, "created_at": "2026-03-01T10:00:00Z", "updated_at": updated,
        "chat_messages": messages,
    }


class ChatsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        browser = self.root / "browser.py"
        browser.write_text(FAKE_BROWSER)
        self.env = dict(
            os.environ,
            CLAUDE_CHAT_ARCHIVE=str(self.root / "archive"),
            CLAUDE_CHAT_DOWNLOADS=str(self.downloads),
            BROWSER=f'"{Path(sys.executable).as_posix()}" "{browser.as_posix()}" %s',
        )

    def run_chats(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env, encoding="utf-8",
        )
        self.assertNotIn("Traceback", result.stdout)
        self.assertEqual(result.returncode == 0, ok, result.stdout)
        return result.stdout

    def export(self, name, *chats, saved, inside="conversations.json"):
        with zipfile.ZipFile(self.downloads / name, "w") as z:
            z.writestr(inside, json.dumps(chats))
        os.utime(self.downloads / name, (saved, saved))

    def manifest(self, name, *links, saved):
        files = [{"category": "projects", "filename": "projects-000.zip", "export_url": "https://claude.ai/projects"}]
        files += [
            {"category": "conversations", "filename": f"conversations-{i:03}.zip", "export_url": link}
            for i, link in enumerate(links)
        ]
        (self.downloads / name).write_text(json.dumps({"data_files": files}))
        os.utime(self.downloads / name, (saved, saved))

    def opened(self):
        log = self.root / "opened.txt"
        return log.read_text().split() if log.exists() else []

    # Importing

    def test_first_search_imports_every_export_and_ignores_other_files(self):
        self.assertIn("no claude.ai export", self.run_chats("search", "drip", ok=False))
        self.export("data.zip", chat("a", "Garden", "drip timer"), saved=1000)
        self.export("newer.zip", chat("n", "Kitchen", "saffron"), saved=1005, inside="chats/part.json")
        self.export("other-app.zip", {"id": "z", "title": "Other", "mapping": {}}, saved=5000)
        (self.downloads / "broken.zip").write_bytes(b"PK nope")
        (self.downloads / "manifest.json").write_text('{"name": "a browser extension"}')
        out = self.run_chats("search", "drip")
        self.assertIn("2 new", out)
        self.assertIn("Garden", out)
        self.assertNotIn("other-app", out)
        self.assertNotIn("Imported", self.run_chats("search", "saffron"))

    def test_keeps_the_newest_version_of_each_chat(self):
        self.export("1.zip", chat("a", "Garden", "drip"), chat("b", "Boat", "varnish"), saved=1000)
        self.run_chats("stats")
        self.export("2.zip", chat("a", "Garden", "drip", "compost", updated="2026-04-01T00:00:00.5Z"), saved=2000)
        self.assertIn("0 new and 1 updated", self.run_chats("search", "compost"))
        self.assertIn("Boat", self.run_chats("search", "varnish"))
        # An old export downloaded again must not win, nor a time that only looks later.
        self.export("1 (1).zip", chat("a", "Garden", "drip"), saved=9000)
        self.export("zone.zip", chat("a", "Garden", "WRONG", updated="2026-04-01T01:00:00+05:00"), saved=9001)
        self.assertIn("0 new and 0 updated", self.run_chats("search", "compost"))
        self.assertIn("No matching", self.run_chats("search", "WRONG"))

    def test_damaged_export_leaves_the_archive_alone(self):
        self.export("1.zip", chat("a", "Boat", "varnish"), saved=1000)
        self.run_chats("stats")
        with zipfile.ZipFile(self.downloads / "bad.zip", "w") as z:
            z.writestr("conversations.json", '[{"chat_messages": [')
        out = self.run_chats("search", "varnish")
        self.assertIn("Warning", out)
        self.assertIn("Boat", out)
        self.assertEqual([f.name for f in (self.root / "archive").iterdir()], ["chats.db"])

    def test_fresh_import_forgets_everything_else(self):
        self.export("1.zip", chat("a", "Garden", "drip"), saved=1000)
        self.run_chats("stats")
        only = self.root / "only.json"
        only.write_text(json.dumps([chat("b", "Boat", "varnish")]))
        self.assertIn("holds 1 chats", self.run_chats("import", "--fresh", str(only)))
        self.assertIn("No matching", self.run_chats("search", "drip"))
        self.run_chats("import", "--fresh", ok=False)

    # Manifests

    def test_download_opens_only_chat_links_and_waits_for_each(self):
        self.manifest("manifest-1.json", "https://claude.ai/one", "https://claude.ai/two", saved=time.time() - 60)
        self.assertIn("run: download", self.run_chats("stats", ok=False))
        self.assertIn("2 new", self.run_chats("download"))
        self.assertEqual(self.opened(), ["https://claude.ai/one", "https://claude.ai/two"])
        self.assertIn("No manifest", self.run_chats("download"))
        self.assertNotIn("Note", self.run_chats("stats"))

    def test_download_refuses_links_to_other_sites(self):
        for link in ("https://claude.ai.evil.example/a", "http://claude.ai/a", "https://claude.ai@evil.example/a", "file:///a"):
            self.manifest("manifest-1.json", link, saved=1000)
            self.assertIn("not opened", self.run_chats("download", ok=False))
        self.assertEqual(self.opened(), [])

    def test_download_explains_when_nothing_arrives(self):
        (self.root / "signed_out").touch()
        self.manifest("manifest-1.json", "https://claude.ai/one", saved=1000)
        self.assertIn("did not reach", self.run_chats("download", "--wait", "1", ok=False))

    # Searching and reading

    def test_search_ranks_filters_and_survives_odd_queries(self):
        self.export(
            "1.zip",
            chat("a", "Garden", "We decided on a drip timer"),
            chat("b", "App", "a timer in C++", updated="2025-01-01T00:00:00Z"),
            saved=1000,
        )
        out = self.run_chats("search", "what did I decide about drip timers")
        self.assertLess(out.index("Garden"), out.index("App"))
        self.assertNotIn("App", self.run_chats("search", "timer", "--since", "2026-01-01"))
        self.assertIn("No matching", self.run_chats("search", '"timer drip"'))
        for query in ("C++ don't", 'a "b AND (', "x* NEAR/2 -y:z", "the"):
            self.run_chats("search", query)

    def test_related_words_count_as_one_idea(self):
        self.export(
            "a.zip",
            chat("car", "Honda", "The vehicle needs a mechanic"),
            chat("long", "Notes", "car automobile truck", "van", "car again"),
            saved=1000,
        )
        self.assertNotIn("Honda", self.run_chats("search", "car"))
        for query in ("car|vehicle|automobile|truck|van repair|mechanic", "car | vehicle  repair | mechanic"):
            out = self.run_chats("search", query)
            self.assertLess(out.index("Honda"), out.index("Notes"))
            self.assertIn("2/2 terms", out)
        for query in ('"needs a"|"no such phrase"', "needs-a|no-such-phrase"):
            out = self.run_chats("search", query)
            self.assertIn("Honda", out)
            self.assertNotIn("Notes", out)
        self.assertIn("vehicle", self.run_chats("show", "car", "--find", "automobile|vehicle"))
        for query in ("|car", "car||", '|"car', "the|car", 'a|"b|c"|', "the|of"):
            self.run_chats("search", query)
        self.run_chats("search", "|", ok=False)

    def test_show_prints_written_text_and_attachments_only(self):
        blocks = [{"type": "thinking", "thinking": "HIDDEN"}, {"type": "text", "text": "caf\u00e9 \U0001F345"}, {"type": "tool_use"}]
        attachment = {"file_name": "beds.txt", "extracted_content": "cedar"}
        self.export(
            "1.zip", chat("a", "Garden", message("assistant", "", content=blocks), message("human", "", attachments=[attachment])),
            saved=1000,
        )
        out = self.run_chats("show", "a")
        for expected in ("caf\u00e9 \U0001F345", "beds.txt", "cedar"):
            self.assertIn(expected, out)
        self.assertNotIn("HIDDEN", out)

    def test_show_find_reads_the_right_part_of_a_long_message(self):
        filler = "The bridge report covers steel and paint. " * 300
        fact = "Inspectors counted 482 cracked rivets on the bridge."
        self.export("a.zip", chat("b", "Bridge", filler + fact + filler), saved=1000)
        out = self.run_chats("show", "b", "--find", "bridge cracked|broken rivets")
        self.assertIn(fact, out)
        self.assertIn("[Trimmed: this message has", out)
        self.assertLess(len(out), 2500)
        # Matches at the very start and end are not cut off or repeated.
        self.export("b.zip", chat("e", "Ends", "Alpha 11. " + filler + "Omega 99."), saved=2000)
        out = self.run_chats("show", "e", "--find", "alpha omega")
        self.assertEqual((out.count("Alpha 11."), out.count("Omega 99.")), (1, 1))

    def test_show_find_stays_small_in_a_long_chat(self):
        messages = [f"MSG{i} " + "ordinary words " * 100 for i in range(120)]
        messages[90] = "MSG90 " + "x y z " * 5000 + "the zucchini budget is 40 dollars" + " q r s" * 5000
        self.export("1.zip", chat("a", "Garden", *messages), saved=1000)
        self.run_chats("stats")
        out = self.run_chats("show", "a", "--find", "zucchini budgets")
        for expected in ("budget is 40 dollars", "MSG89", "MSG91", "[89 messages skipped]", "Trimmed"):
            self.assertIn(expected, out)
        self.assertNotIn("MSG50", out)
        self.assertLess(len(out), 4000)
        self.assertIn("--offset 8000", self.run_chats("show", "a"))


if __name__ == "__main__":
    unittest.main()

"""Search a local archive of claude.ai chats, built from claude.ai's data export.

Usage:
  python chats.py import [zip|folder|json ...]   (default: new exports in Downloads)
  python chats.py download [--browser chrome]    (get the chats a manifest links to)
  python chats.py import --fresh <zip> [...]     (forget everything not in these)
  python chats.py search "query" [--limit 5] [--since YYYY-MM-DD]
  python chats.py show <id or id prefix> --find "query" [--context 1]
  python chats.py show <id or id prefix> [--max-chars 8000] [--offset N]
  python chats.py list [--recent 20]
  python chats.py stats

Every command first imports any claude.ai export added to the Downloads folder since
the last one. Imports merge: the archive keeps the newest version of each chat, going
by the dates inside the export. Standard library only, Python 3.8 or later.

Environment variables: CLAUDE_CHAT_ARCHIVE sets the archive folder (default
~/claude-chat-archive); CLAUDE_CHAT_DOWNLOADS sets the folder to look in for exports.
"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import webbrowser
import zipfile
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

PASSAGES, PASSAGE = 3, 500  # how many passages show --find prints of a long message, and their length
ARCHIVE = Path(os.environ.get("CLAUDE_CHAT_ARCHIVE") or Path.home() / "claude-chat-archive")
DB = ARCHIVE / "chats.db"

SCHEMA = """
CREATE TABLE conversations (
    id TEXT PRIMARY KEY, title TEXT, created_at TEXT, updated_at TEXT, messages INTEGER
);
-- One row per message, plus one row with role 'title' per conversation.
CREATE TABLE items (
    id INTEGER PRIMARY KEY, conv_id TEXT, seq INTEGER, role TEXT, created_at TEXT, text TEXT
);
CREATE INDEX items_conv ON items (conv_id, seq);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE VIRTUAL TABLE fts USING fts5(
    text, content='items', content_rowid='id', tokenize='porter unicode61'
);
"""

# Ignored in searches unless the query contains nothing else.
STOPWORDS = set(
    "a about an and are as at be but by can did do does for from had has have how i in is it "
    "me my of on or our should so that the their them then there this to us was we were what "
    "when where which who why will with would you your".split()
)


def fail(message):
    sys.exit(f"error: {message}")


# ---------- import ----------

# Only claude.ai exports use this field; other apps' exports can also hold a conversations.json.
EXPORT_FIELD = b'"chat_messages"'
READ_ERRORS = (OSError, RuntimeError, NotImplementedError, EOFError, ValueError, zipfile.BadZipFile, zlib.error)


class UnreadableExport(Exception):
    pass


def downloads_folder():
    if os.environ.get("CLAUDE_CHAT_DOWNLOADS"):
        return Path(os.environ["CLAUDE_CHAT_DOWNLOADS"])
    if os.name == "nt":
        # Windows lets people move Downloads; the registry holds where it really is.
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
            return Path(os.path.expandvars(value))
        except OSError:
            pass
    return Path.home() / "Downloads"


@contextmanager
def json_files(path):
    """Functions that open each JSON file in a zip (read in place), a folder, or a lone file."""
    def order(name):  # look at the likeliest file first
        return (not Path(name).name.lower().startswith("conversations"), name)

    if path.is_dir():
        files = sorted(path.glob("*.json"), key=lambda f: order(f.name))
        yield [partial(f.open, "rb") for f in files]
    elif path.suffix.lower() == ".json":
        yield [partial(path.open, "rb")]
    else:
        with zipfile.ZipFile(path) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".json")]
            yield [partial(archive.open, n) for n in sorted(names, key=order)]


def holds_chats(open_file):
    with open_file() as f:
        return EXPORT_FIELD in f.read(1 << 20)


def is_claude_export(path):
    try:
        with json_files(path) as files:
            return any(holds_chats(open_file) for open_file in files[:50])
    except READ_ERRORS:
        return False  # not a zip, encrypted, or still downloading


def find_exports(newer_than=0):
    """The claude.ai exports in Downloads saved after a given time.

    There can be several: claude.ai may put newer chats in a separate zip.
    """
    found = []
    try:
        paths = list(downloads_folder().iterdir())
    except OSError:
        return []
    for path in paths:
        try:
            wanted = (path.suffix.lower() == ".zip" or path.is_dir()) and path.stat().st_mtime > newer_than
        except OSError:
            continue
        if wanted and is_claude_export(path):
            found.append(path)
    return found


def newest_manifest(newer_than=0):
    """The newest export manifest saved after a given time, as (file name, [(zip name, link)]).

    claude.ai may send this small file instead of the export. It links to the real files.
    """
    newest = None
    try:
        paths = list(downloads_folder().glob("manifest*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            modified = path.stat().st_mtime
            if modified <= newer_than or (newest and modified <= newest[0]):
                continue
            files = json.loads(path.read_text(encoding="utf-8-sig"))["data_files"]
            links = [(f["filename"], f["export_url"]) for f in files if "conversation" in f["category"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue  # some other program's manifest
        if links:
            newest = (modified, path.name, links)
    return newest and newest[1:]


def waiting_manifest(newer_than=0):
    manifest = newest_manifest(newer_than)
    if not manifest:
        return ""
    name, links = manifest
    return (
        f"{name} in Downloads only links to the export. The chats are in {', '.join(f for f, _ in links)}. "
        "To get them through the user's browser, run: download"
    )


BROWSERS = {  # name: (Windows program, macOS app, Linux command)
    "chrome": ("chrome", "Google Chrome", "google-chrome"),
    "edge": ("msedge", "Microsoft Edge", "microsoft-edge"),
    "firefox": ("firefox", "Firefox", "firefox"),
    "brave": ("brave", "Brave Browser", "brave-browser"),
    "safari": (None, "Safari", None),
}


def open_link(link, browser):
    """Open a link in the default browser or a named one. Returns False if it could not."""
    if not browser:
        return webbrowser.open(link)
    windows, mac, linux = BROWSERS[browser]
    try:
        if sys.platform == "darwin":
            return subprocess.run(["open", "-a", mac, link]).returncode == 0
        if os.name == "nt" and windows:
            import winreg

            # Windows lists where each installed browser's program is.
            key = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{windows}.exe"
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    program = winreg.QueryValue(hive, key).strip('"')
                except OSError:
                    continue
                subprocess.Popen([program, link])
                return True
        elif os.name != "nt" and linux:
            subprocess.Popen([linux, link], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except OSError:
        pass
    return False


def cmd_download(args):
    """Open a manifest's chat links in the user's own browser, then import what it saves."""
    import_downloads()
    manifest = newest_manifest(checked_until())
    if not manifest:
        print("No manifest is waiting in Downloads.")
        return
    for filename, link in manifest[1]:
        address = urlsplit(link)
        if address.scheme != "https" or address.netloc != "claude.ai":
            fail(f"the link for {filename} does not go to claude.ai, so it was not opened")
        since = checked_until()
        already_there = set(find_exports(since))
        print(f"Opening the link for {filename} in {args.browser or 'the default browser'}...", flush=True)
        if not open_link(link, args.browser):
            fail(f"could not open {args.browser or 'a browser'}")
        deadline = time.time() + args.wait
        while not set(find_exports(since)) - already_there:
            if time.time() > deadline:
                fail(
                    f"{filename} did not reach {downloads_folder()} within {args.wait} seconds. If the browser is "
                    "still downloading, wait and try again. If it asked to sign in, sign in to claude.ai there and "
                    "run download again. If the link has expired or was already used, export again"
                )
            time.sleep(1)
    import_downloads()


def conversations_in(data):
    if isinstance(data, dict):
        if "chat_messages" in data:
            return [data]
        data = data.get("conversations")
    if not isinstance(data, list):
        return []
    return [c for c in data if isinstance(c, dict) and "chat_messages" in c]


def read_export(path):
    conversations = []
    try:
        with json_files(path) as files:
            for open_file in files:
                if holds_chats(open_file):
                    with open_file() as f:
                        conversations += conversations_in(json.loads(f.read().decode("utf-8-sig")))
    except READ_ERRORS as error:
        raise UnreadableExport(f"{path.name} could not be read ({error}); try downloading it again")
    if not conversations:
        raise UnreadableExport(f"{path.name} holds no claude.ai chats")
    return conversations


def utc(timestamp):
    """Rewrite a timestamp in one fixed form, so that comparing the text compares the times."""
    if not isinstance(timestamp, str):
        return ""
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\d)(?:[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?)?\s*(Z|[+-]\d\d:\d\d)?", timestamp.strip()
    )
    if not match:
        return timestamp
    day, clock, fraction, zone = match.groups()
    zone = "+00:00" if zone in (None, "Z") else zone
    text = f"{day}T{clock or '00:00:00'}.{(fraction or '')[:6]:0<6}{zone}"
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return timestamp


def message_text(message):
    """Join a message's written text with its attachments. Tool calls and thinking are skipped."""
    blocks = message.get("content")
    parts = []
    if isinstance(blocks, str):
        parts.append(blocks)
    elif isinstance(blocks, list):
        parts += [
            b["text"] for b in blocks
            if isinstance(b, dict) and b.get("type", "text") == "text" and isinstance(b.get("text"), str)
        ]
    if not any(p.strip() for p in parts):
        parts = [message["text"]] if isinstance(message.get("text"), str) else []

    for attachment in message.get("attachments") or []:
        if isinstance(attachment, dict):
            name = attachment.get("file_name") or "unnamed"
            parts.append(f"[Attachment: {name}]\n{attachment.get('extracted_content') or ''}")
    for file in message.get("files") or []:
        if isinstance(file, dict) and file.get("file_name"):
            parts.append(f"[File: {file['file_name']}]")
    return "\n\n".join(p.strip() for p in parts if p.strip())


def parse_chat(conv):
    messages = []
    for message in conv["chat_messages"] or []:
        if isinstance(message, dict):
            text = message_text(message)
            if text:  # messages that are only tool calls have none
                role = message.get("sender") or message.get("role") or "unknown"
                messages.append((role, utc(message.get("created_at")), text))
    created = utc(conv.get("created_at"))
    updated = utc(conv.get("updated_at")) or max([created] + [m[1] for m in messages])
    title = (conv.get("name") or conv.get("title") or "").strip() or "(untitled)"
    return {"title": title, "created": created, "updated": updated, "messages": messages}


def version(chat):
    """Decides which copy of a chat is newest: last activity, then the fuller copy."""
    return (chat["updated"], len(chat["messages"]))


def load_archive():
    if not DB.exists():
        return {}
    db = connect_readonly()
    chats = {
        c["id"]: {"title": c["title"], "created": c["created_at"], "updated": c["updated_at"], "messages": []}
        for c in db.execute("SELECT * FROM conversations")
    }
    for m in db.execute("SELECT * FROM items WHERE seq >= 0 ORDER BY conv_id, seq"):
        chats[m["conv_id"]]["messages"].append((m["role"], m["created_at"], m["text"]))
    db.close()
    return chats


def write_archive(chats, meta):
    # Build beside the old database and swap at the end, so a failed import loses nothing.
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    building = ARCHIVE / f"chats.{os.getpid()}.building"
    building.unlink(missing_ok=True)
    db = sqlite3.connect(building)
    try:
        db.executescript(SCHEMA)
        for chat_id, chat in chats.items():
            db.execute(
                "INSERT INTO conversations VALUES (?, ?, ?, ?, ?)",
                (chat_id, chat["title"], chat["created"], chat["updated"], len(chat["messages"])),
            )
            rows = [("title", chat["created"], chat["title"])] + chat["messages"]
            db.executemany(
                "INSERT INTO items (conv_id, seq, role, created_at, text) VALUES (?, ?, ?, ?, ?)",
                [(chat_id, seq, *row) for seq, row in enumerate(rows, start=-1)],
            )
        db.execute("INSERT INTO fts (fts) VALUES ('rebuild')")
        db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
        db.commit()
        db.close()
        os.replace(building, DB)
    except PermissionError:
        fail("the archive is in use by another session; try again in a moment")
    finally:
        db.close()
        building.unlink(missing_ok=True)


def import_exports(paths, checked_until, fresh=False):
    """Merge exports into the archive, keeping the newest version of each chat."""
    before = {} if fresh else load_archive()
    chats, used = dict(before), []
    for path in paths:
        try:
            for conv in read_export(path):
                chat_id = conv.get("uuid") or conv.get("id")
                if chat_id:
                    chat = parse_chat(conv)
                    if chat_id not in chats or version(chat) > version(chats[chat_id]):
                        chats[chat_id] = chat
            used.append(path.name)
        except UnreadableExport as error:
            print(f"Warning: skipped an export. {error}")
    if not used:
        return False

    names = ", ".join(sorted(used))
    write_archive(chats, {
        "source": names,
        "checked_until": repr(checked_until),
        "imported_at": datetime.now().isoformat(timespec="seconds"),
    })
    changed = [i for i in before if version(chats[i]) != version(before[i])]
    shorter = [i for i in changed if len(chats[i]["messages"]) < len(before[i]["messages"])]
    print(
        f"Imported {len(chats) - len(before)} new and {len(changed)} updated chats from {names}. "
        f"The archive now holds {len(chats)} chats."
    )
    if shorter:
        print(f"Note: {len(shorter)} updated chats have fewer messages than before, such as {chats[shorter[0]]['title']}")
    return True


def import_downloads():
    """Import whatever has been downloaded since the last look. Returns False if nothing was."""
    since = checked_until()
    paths = find_exports(since)
    return bool(paths) and import_exports(paths, max([since] + [p.stat().st_mtime for p in paths]))


def cmd_import(args):
    if args.fresh and not args.source:
        fail("--fresh needs the path of each export to keep")
    if args.source:
        paths = [Path(source).expanduser() for source in args.source]
        for path in paths:
            if not path.exists():
                fail(f"not found: {path}")
        # Files given by path do not count as a look through Downloads, except with --fresh,
        # where older exports in Downloads must not come back.
        if not import_exports(paths, time.time() if args.fresh else checked_until(), args.fresh):
            fail("nothing was imported; the archive was left as it was")
    elif not import_downloads():
        if not DB.exists():
            fail_without_export()
        print("No new export in Downloads since the last import.")
        note_manifest()


# ---------- reading ----------

NO_EXPORT = (
    "no claude.ai export found in {}. Export your data from claude.ai's settings, download every zip, "
    "then try again (or run: import <path to the zip>)"
)


def fail_without_export():
    fail(waiting_manifest() or NO_EXPORT.format(downloads_folder()))


def note_manifest():
    waiting = waiting_manifest(checked_until())
    if waiting:
        print(f"Note: a newer export has not been downloaded yet. {waiting}\n")


def connect_readonly():
    db = sqlite3.connect(f"{DB.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def checked_until():
    if not DB.exists():
        return 0.0
    db = connect_readonly()
    (value,) = db.execute("SELECT value FROM meta WHERE key = 'checked_until'").fetchone()
    db.close()
    return float(value)


def open_db():
    if import_downloads():
        print()
    if not DB.exists():
        fail_without_export()
    note_manifest()
    return connect_readonly()


def query_terms(query):
    """Split a query into FTS5 terms, quoted so no character in it acts as an operator.

    Words joined by | become one term that any of them satisfies. Ranking counts terms, so
    alternatives for one idea do not favour long chats that happen to use several of them.
    """
    terms, useful = [], []
    for term in re.findall(r'(?:"[^"]+"|[^\s"])+', re.sub(r"\s*\|\s*", "|", query)):
        options = [" ".join(re.findall(r"\w+", o)) for o in re.findall(r'(?:"[^"]+"|[^|"])+', term)]
        options = list(dict.fromkeys(o for o in options if o))
        for kept, into in (options, terms), ([o for o in options if o.lower() not in STOPWORDS], useful):
            if kept:
                into.append("(" + " OR ".join(f'"{o}"' for o in kept) + ")")
    return list(dict.fromkeys(useful or terms))


def cmd_search(args):
    terms = query_terms(args.query)
    if not terms:
        fail("the query has no searchable words")
    if args.since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        fail("--since must look like YYYY-MM-DD")
    db = open_db()
    any_term = " OR ".join(terms)

    # Rank conversations by how many different terms they contain, then by best match.
    matched, hits = {}, {}
    for term in terms:
        for (conv_id,) in db.execute(
            "SELECT DISTINCT i.conv_id FROM fts JOIN items i ON i.id = fts.rowid WHERE fts MATCH ?", (term,)
        ):
            matched[conv_id] = matched.get(conv_id, 0) + 1
    for row in db.execute(
        "SELECT i.id, i.conv_id, i.role FROM fts JOIN items i ON i.id = fts.rowid "
        "JOIN conversations c ON c.id = i.conv_id "
        "WHERE fts MATCH ? AND c.updated_at >= ? ORDER BY bm25(fts)",
        (any_term, args.since or ""),
    ):
        hits.setdefault(row["conv_id"], []).append(row)
    # hits is already in best-match order, and sorted() keeps that order for ties.
    ranked = sorted(hits, key=lambda c: -matched[c])

    if not ranked:
        print("No matching chats.")
        return
    print(f"{len(ranked)} matching chats, showing {min(args.limit, len(ranked))}\n")
    for conv_id in ranked[: args.limit]:
        conv = db.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        print(f"{conv['title']}")
        print(
            f"  id {conv_id} | {conv['created_at'][:10]} to {conv['updated_at'][:10]} | "
            f"{conv['messages']} messages | {matched[conv_id]}/{len(terms)} terms"
        )
        for hit in [h for h in hits[conv_id] if h["role"] != "title"][:2]:
            (snippet,) = db.execute(
                "SELECT snippet(fts, 0, '**', '**', '...', 30) FROM fts WHERE fts MATCH ? AND rowid = ?",
                (any_term, hit["id"]),
            ).fetchone()
            print(f"  [{hit['role']}] {' '.join(snippet.split())[:300]}")
        print()


def heading(message):
    return f"--- {message['role']} ({message['created_at'][:16].replace('T', ' ')}) ---"


def excerpts(text, starts):
    """The passages of text beginning at starts, saying what was left out."""
    if len(text) <= PASSAGE * max(PASSAGES, len(starts)):
        return text
    passages = []
    for start in sorted(starts):
        start = max(0, min(start, len(text) - PASSAGE))
        before, after = "..." if start else "", "..." if start + PASSAGE < len(text) else ""
        passages.append(f"{before}{text[start : start + PASSAGE]}{after}")
    return "\n".join(passages) + f"\n[Trimmed: this message has {len(text)} characters]"


def best_passages(db, item_id, terms):
    """Where to start reading a message: the passages holding the most different terms.

    Terms that are rarer in the message count for more, and closer together breaks ties.
    """
    hits = []
    for term in terms:
        # highlight() marks each match, so the lengths between marks give the positions.
        for (marked,) in db.execute(
            "SELECT highlight(fts, 0, char(2), '') FROM fts WHERE fts MATCH ? AND rowid = ?", (term, item_id)
        ):
            position, pieces = 0, marked.split("\x02")[:-1]
            for piece in pieces:
                position += len(piece)
                hits.append((position, term, 1 + 1 / len(pieces)))
    hits.sort()

    scored = []
    for first, (start, _, _) in enumerate(hits):
        weights, last = {}, start
        for position, term, weight in hits[first:]:
            if position - start > PASSAGE - 200:  # leaves room to read around the matches
                break
            if term not in weights:
                weights[term], last = weight, position
        scored.append((-sum(weights.values()), last - start, start))

    chosen = []
    for _, span, start in sorted(scored):
        start = max(0, start - (PASSAGE - span) // 2)
        if all(abs(start - other) >= PASSAGE for other in chosen):
            chosen.append(start)
        if len(chosen) == PASSAGES:
            break
    return chosen


def matching_part(db, conv_id, messages, query, context):
    """The chat's three best-matching messages, with their neighbours, long messages trimmed."""
    terms = query_terms(query)
    if not terms:
        fail("--find has no searchable words")
    matches = {
        row["id"]: best_passages(db, row["id"], terms)
        for row in db.execute(
            "SELECT i.id FROM fts JOIN items i ON i.id = fts.rowid "
            "WHERE fts MATCH ? AND i.conv_id = ? AND i.seq >= 0 ORDER BY bm25(fts) LIMIT 3",
            (" OR ".join(terms), conv_id),
        ).fetchall()
    }
    if not matches:
        return "[No message in this chat matches. Run show without --find to read it from the start]"
    wanted = set()
    for position, message in enumerate(messages):
        if message["id"] in matches:
            wanted.update(range(max(0, position - context), min(len(messages), position + context + 1)))

    parts, following = [], 0
    for position in sorted(wanted):
        if position > following:
            parts.append(f"[{position - following} messages skipped]")
        message = messages[position]
        text = message["text"]
        if message["id"] in matches:
            text = excerpts(text, matches[message["id"]])
        elif len(text) > PASSAGE:
            text = f"{text[:PASSAGE]}...\n[Trimmed: this message has {len(text)} characters]"
        parts.append(f"{heading(message)}\n{text}")
        following = position + 1
    if following < len(messages):
        parts.append(f"[{len(messages) - following} messages skipped]")
    return "\n\n".join(parts)


def cmd_show(args):
    db = open_db()
    found = db.execute(
        "SELECT * FROM conversations WHERE substr(id, 1, length(?1)) = ?1 LIMIT 2", (args.id,)
    ).fetchall()
    if not found:
        fail(f"no chat with id {args.id}")
    if len(found) > 1:
        fail(f"id {args.id} matches more than one chat; use more of it")
    conv = found[0]
    messages = db.execute(
        "SELECT * FROM items WHERE conv_id = ? AND seq >= 0 ORDER BY seq", (conv["id"],)
    ).fetchall()
    if args.find:
        body = matching_part(db, conv["id"], messages, args.find, args.context)
    else:
        body = "\n\n".join(f"{heading(m)}\n{m['text']}" for m in messages)
    end = args.offset + args.max_chars
    print(f"{conv['title']}\nid {conv['id']} | {conv['created_at'][:10]} to {conv['updated_at'][:10]}\n")
    print(body[args.offset : end])
    if end < len(body):
        print(f"\n[Truncated: {len(body) - end} more characters. Continue with --offset {end}]")


def cmd_list(args):
    for conv in open_db().execute(
        "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?", (args.recent,)
    ):
        print(f"{conv['updated_at'][:10]}  {conv['id']}  {conv['title']} ({conv['messages']} messages)")


def cmd_stats(_args):
    db = open_db()
    count, messages, oldest, newest = db.execute(
        "SELECT count(*), sum(messages), min(created_at), max(updated_at) FROM conversations"
    ).fetchone()
    meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
    print(f"Conversations: {count}\nMessages:      {messages}")
    print(f"Oldest chat:   {oldest[:10]}\nNewest chat:   {newest[:10]}")
    print(f"Imported:      {meta['imported_at']} from {meta['source']}")


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def not_negative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Search a local archive of claude.ai chats.")
    sub = parser.add_subparsers(required=True, metavar="command")

    p = sub.add_parser("import", help="add claude.ai exports to the archive")
    p.add_argument("source", nargs="*", help="zip, folder or json (default: new exports in Downloads)")
    p.add_argument("--fresh", action="store_true", help="start over, keeping only chats in these exports")
    p.set_defaults(run=cmd_import)

    p = sub.add_parser("download", help="get the chats that a downloaded manifest links to")
    p.add_argument("--browser", choices=sorted(BROWSERS), help="the one signed in to claude.ai (default: the system's)")
    p.add_argument("--wait", type=positive, default=90, help="seconds to wait for each file")
    p.set_defaults(run=cmd_download)

    p = sub.add_parser("search", help="find chats by words or \"quoted phrases\"")
    p.add_argument("query", help="join words for the same idea with |, as in \"car|vehicle repair|fix\"")
    p.add_argument("--limit", type=positive, default=5)
    p.add_argument("--since", help="only chats active on or after YYYY-MM-DD")
    p.set_defaults(run=cmd_search)

    p = sub.add_parser("show", help="print one chat")
    p.add_argument("id")
    p.add_argument("--find", metavar="QUERY", help="only the messages that best match, and those around them")
    p.add_argument("--context", type=not_negative, default=1, help="messages to keep each side of a match")
    p.add_argument("--max-chars", type=positive, default=8000)
    p.add_argument("--offset", type=not_negative, default=0)
    p.set_defaults(run=cmd_show)

    p = sub.add_parser("list", help="list the most recent chats")
    p.add_argument("--recent", type=positive, default=20)
    p.set_defaults(run=cmd_list)

    p = sub.add_parser("stats", help="show the archive's size and age")
    p.set_defaults(run=cmd_stats)

    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()

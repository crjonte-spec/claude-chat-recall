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

Every command first imports any claude.ai export in the Downloads folder that it has not
seen before, if it comes from the same claude.ai account. Imports merge: the archive keeps
the newest version of each chat, going by the dates inside the export. In what is printed,
lines starting with ">" are quoted from a chat. Standard library only, Python 3.8 or later.

Environment variables: CLAUDE_CHAT_ARCHIVE sets the archive folder (default
~/claude-chat-archive); CLAUDE_CHAT_DOWNLOADS sets the folder to look in for exports.
"""

import argparse
import hashlib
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

try:
    from lzma import LZMAError
except ImportError:  # some Python builds leave lzma out
    LZMAError = OSError

PASSAGES, PASSAGE = 3, 500  # how many passages show --find prints of a long message, and their length
ARCHIVE = Path(os.environ.get("CLAUDE_CHAT_ARCHIVE") or Path.home() / "claude-chat-archive")
DB = ARCHIVE / "chats.db"
MAX_EXPORT = 2 << 30  # bytes of JSON; more than this would not fit in most computers' memory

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


def clean(value):
    """Text that is safe to store: no halves of split emoji, and no control characters."""
    if not isinstance(value, str):
        return "" if value is None or isinstance(value, (dict, list)) else str(value)
    value = value.encode("utf-8", "replace").decode("utf-8").replace("\r\n", "\n")
    return re.sub(r"[\x00-\x08\x0e-\x1b\x1f\x7f-\x84\x86-\x9f]", " ", value)


def one_line(value, limit=200):
    """A title or id on a single short line, so it cannot pass for other output."""
    text = " ".join(clean(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def file_label(name):
    """A file name with anything unusual replaced, since anyone can name a file."""
    return one_line(re.sub(r"[^\w .()-]", "_", clean(name)), 80)


def quote(text):
    """Mark every line as chat text, so a chat cannot imitate this script's own lines."""
    return "\n".join("> " + line for line in text.splitlines())


def local(timestamp, size=10):
    """A stored UTC time as the user's own date, or date and time with size=16."""
    try:
        return datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M")[:size]
    except (ValueError, OverflowError, OSError):
        return "unknown date"


# ---------- import ----------

# Only claude.ai exports use this field; other apps' exports can also hold a conversations.json.
EXPORT_FIELD = b'"chat_messages"'
READ_ERRORS = (
    OSError, RuntimeError, NotImplementedError, EOFError, ValueError, MemoryError,
    zipfile.BadZipFile, zlib.error, LZMAError,
)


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
    """(open function, too big to read) for each JSON file in a zip, a folder, or a lone file."""
    def order(name):  # look at the likeliest file first
        return (not Path(name).name.lower().startswith("conversations"), name)

    if path.is_dir() or path.suffix.lower() == ".json":
        files = sorted(path.glob("*.json"), key=lambda f: order(f.name)) if path.is_dir() else [path]
        yield [(partial(f.open, "rb"), f.stat().st_size > MAX_EXPORT) for f in files]
    else:
        with zipfile.ZipFile(path) as archive:
            found = [i for i in archive.infolist() if i.filename.lower().endswith(".json")]
            yield [(partial(archive.open, i), too_big(i)) for i in sorted(found, key=lambda i: order(i.filename))]


def too_big(info):
    """Chats shrink about 5 times in a zip. Far more than that is a file made to fill the memory."""
    return info.file_size > MAX_EXPORT or info.file_size > max(50 << 20, 100 * info.compress_size)


def holds_chats(open_file):
    with open_file() as f:
        return EXPORT_FIELD in f.read(1 << 20)


def is_claude_export(path):
    try:
        with json_files(path) as files:
            return any(holds_chats(open_file) for open_file, _ in files[:50])
    except READ_ERRORS:
        return False  # not a zip, encrypted, or still downloading


def file_key(path):
    """Identifies a downloaded file, so that each is imported once however old it is."""
    info = path.stat()
    return f"{path.name}|{0 if path.is_dir() else info.st_size}|{int(info.st_mtime)}"


def known_files(meta):
    """{file key: "imported" or "other account"} for every export already dealt with."""
    if "files" in meta:
        return json.loads(meta["files"])
    # Archives made by earlier versions only noted a time.
    until = float(meta.get("checked_until", 0))
    return {k: "imported" for k in map(file_key, find_exports({})) if int(k.rsplit("|", 1)[1]) <= until}


def find_exports(known):
    """The claude.ai exports in Downloads that are not in known.

    There can be several: claude.ai may put newer chats in a separate zip.
    """
    found = []
    try:
        paths = list(downloads_folder().iterdir())
    except OSError:
        return []
    for path in paths:
        try:
            wanted = (
                path.suffix.lower() == ".zip" or path.is_dir()
                or re.fullmatch(r"conversations.*\.json", path.name.lower())  # Safari unzips downloads
            ) and file_key(path) not in known
        except OSError:
            continue
        if wanted and is_claude_export(path):
            found.append(path)
    return found


def newest_manifest():
    """The newest export manifest, as (time saved, file name, [(zip name, link)]).

    claude.ai may send this small file instead of the export. It links to the real files.
    """
    newest = None
    try:
        paths = list(downloads_folder().glob("manifest*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            info = path.stat()
            if info.st_size > 5 << 20 or (newest and info.st_mtime <= newest[0]):
                continue
            files = json.loads(path.read_text(encoding="utf-8-sig"))["data_files"]
            links = [(f["filename"], f["export_url"]) for f in files if "conversation" in f["category"]]
            if links and all(re.fullmatch(r"[\w.-]{1,80}", name) and urlsplit(link) for name, link in links):
                newest = (info.st_mtime, path.name, links)
        except Exception:
            continue  # some other program's manifest, in any shape
    return newest


def link_id(link):
    return hashlib.sha256(link.encode("utf-8", "replace")).hexdigest()


def missing_links(meta):
    """(manifest name, [(zip name, link)]) for the newest manifest's files that have not arrived."""
    manifest = newest_manifest()
    if not manifest or manifest[0] <= float(meta.get("checked_until", 0)):
        return "", []
    saved, name, links = manifest
    arrived = []
    for key in known_files(meta):
        file_name, _, modified = key.rsplit("|", 2)
        if int(modified) > saved + 2 * 86400:
            return "", []  # links last a day, so this file is from a later export
        if int(modified) >= int(saved):
            arrived.append(file_name)
    opened = json.loads(meta.get("links", "[]"))
    missing = [
        (zip_name, link) for zip_name, link in links
        if link_id(link) not in opened
        # Browsers add " (1)" and the like when the name is taken.
        and not any(re.fullmatch(re.escape(Path(zip_name).stem) + r"\W*\d{0,3}\W*\.\w+", a) for a in arrived)
    ]
    # A file saved under a name of its own stands for one of the missing ones.
    renamed = [a for a in arrived if not re.match(r"conversations-\d", a)] if not opened else []
    return file_label(name), missing[len(renamed):]


def waiting_manifest(meta):
    name, links = missing_links(meta)
    if not links:
        return ""
    return (
        f"{name} in Downloads only links to the export. Still missing: {', '.join(f for f, _ in links)}. "
        "To get the chats through the user's browser, run: download. The links stop working after a day; "
        "if they have, the user needs to export again"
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
    """Open a manifest's chat links in the user's own browser, and import what it saves."""
    import_downloads()
    links = missing_links(read_meta())[1]
    if not links:
        print("No manifest is waiting in Downloads.")
        return
    for filename, link in links:
        address = urlsplit(link)
        if address.scheme != "https" or address.netloc != "claude.ai" or not address.path.startswith("/export/"):
            fail(f"the link for {filename} is not a claude.ai export link, so nothing was opened")
    for filename, link in links:
        already_there = set(find_exports({}))
        print(f"Opening the link for {filename} in {args.browser or 'the default browser'}...", flush=True)
        if not open_link(link, args.browser):
            fail(f"could not open {args.browser or 'a browser'}")
        deadline = time.time() + args.wait
        while not set(find_exports({})) - already_there:
            if time.time() > deadline:
                fail(
                    f"{filename} did not reach {downloads_folder()} within {args.wait} seconds. If the browser is "
                    "still downloading, wait and try again. If it asked to sign in, sign in to claude.ai there and "
                    "run download again. If the link has expired or was already used, export again"
                )
            time.sleep(1)
        # Import each file as it comes, so that one that fails later does not hide it.
        if import_downloads():
            with import_lock():
                update_meta(links=json.dumps(json.loads(read_meta().get("links", "[]")) + [link_id(link)]))
    print_notes()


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
            for open_file, oversized in files:
                if holds_chats(open_file):
                    if oversized:
                        raise ValueError("it is too large to read safely")
                    with open_file() as f:
                        conversations += conversations_in(json.loads(f.read().decode("utf-8-sig")))
    except READ_ERRORS as error:
        raise UnreadableExport(f"{file_label(path.name)} could not be read ({one_line(error)}); try downloading it again")
    if not conversations:
        raise UnreadableExport(f"{file_label(path.name)} holds no claude.ai chats")
    return conversations


def utc(timestamp):
    """Rewrite a timestamp in one fixed form, so that comparing the text compares the times."""
    if not isinstance(timestamp, str):
        return ""
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\d)(?:[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?)?\s*(Z|[+-]\d\d:?\d\d)?", timestamp.strip()
    )
    if not match:
        return ""
    day, clock, fraction, zone = match.groups()
    zone = "+00:00" if zone in (None, "Z") else f"{zone[:3]}:{zone[-2:]}"
    text = f"{day}T{clock or '00:00:00'}.{(fraction or '')[:6]:0<6}{zone}"
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return ""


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

    def dicts(value):
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    for attachment in dicts(message.get("attachments")):
        name = one_line(attachment.get("file_name")) or "unnamed"
        parts.append(f"[Attachment: {name}]\n{clean(attachment.get('extracted_content'))}")
    for file in dicts(message.get("files")):
        if file.get("file_name"):
            parts.append(f"[File: {one_line(file['file_name'])}]")
    return "\n\n".join(clean(p).strip() for p in parts if p.strip())


def parse_chat(conv):
    messages = []
    for message in conv["chat_messages"] or []:
        if isinstance(message, dict):
            text = message_text(message)
            if text:  # messages that are only tool calls have none
                role = one_line(message.get("sender") or message.get("role"), 20) or "unknown"
                messages.append((role, utc(message.get("created_at")), text))
    created = utc(conv.get("created_at"))
    updated = utc(conv.get("updated_at")) or max([created] + [m[1] for m in messages])
    title = one_line(conv.get("name") or conv.get("title")) or "(untitled)"
    return {"title": title, "created": created, "updated": updated, "messages": messages}


def version(chat):
    """Decides which copy of a chat is newest: last activity, then the fuller copy."""
    return (chat["updated"], len(chat["messages"]))


def load_archive():
    if not DB.exists():
        return {}
    read_meta()  # stops here if the archive is damaged
    db = connect_readonly()
    chats = {
        c["id"]: {"title": c["title"], "created": c["created_at"], "updated": c["updated_at"], "messages": []}
        for c in db.execute("SELECT * FROM conversations")
    }
    for m in db.execute("SELECT * FROM items WHERE seq >= 0 ORDER BY conv_id, seq"):
        chats[m["conv_id"]]["messages"].append((m["role"], m["created_at"], m["text"]))
    db.close()
    return chats


@contextmanager
def import_lock():
    """Let one session import at a time. SQLite's own lock is let go even if a session is killed."""
    ARCHIVE.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = sqlite3.connect(ARCHIVE / "import.lock", timeout=60, isolation_level=None)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        yield
    except sqlite3.OperationalError as error:
        if "locked" not in str(error):
            raise
        fail("another session is importing chats; try again in a moment")
    finally:
        lock.close()


def write_archive(chats, meta):
    # Build beside the old database and swap at the end, so a failed import loses nothing.
    for leftover in ARCHIVE.glob("chats.*.building*"):  # from an import that was killed
        leftover.unlink()
    building = ARCHIVE / f"chats.{os.getpid()}.building"
    building.touch(mode=0o600)  # readable only by this user, where the system supports that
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
        if building.exists():
            building.unlink()


def update_meta(**values):
    db = sqlite3.connect(DB, timeout=60)
    with db:
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", values.items())
    db.close()


def accounts_in(conversations):
    """The claude.ai accounts an export belongs to. "" stands for chats that do not say."""
    accounts = [c.get("account") for c in conversations]
    return {one_line(a.get("uuid")) if isinstance(a, dict) else "" for a in accounts}


def chat_id_of(conv):
    return one_line(conv.get("uuid") or conv.get("id"))


def split_by_account(exports, known, before):
    """Separate the user's own exports from ones that another account's chats are in.

    A website or another person can put a file in Downloads, so a new one is only
    trusted if it is from the account that the archive was started with.
    """
    if not known and before:  # an archive from before accounts were noted
        for _, conversations in exports:
            if any(chat_id_of(c) in before for c in conversations):
                known = known | accounts_in(conversations)
    elif not known:
        known = set().union(*(accounts_in(conversations) for _, conversations in exports))
        if len(known) > 1:
            names = ", ".join(file_label(path.name) for path, _ in exports)
            fail(
                f"the exports in Downloads are from different claude.ai accounts ({names}), so none was imported. "
                "Ask the user which are theirs, then run import with the path of each"
            )
    own = [e for e in exports if accounts_in(e[1]) <= known]
    return own, [e for e in exports if e not in own], known


def import_exports(paths, fresh=False, chosen=False):
    """Merge exports into the archive, keeping the newest version of each chat.

    chosen means the user picked these files, so they may be from any account.
    """
    with import_lock():
        meta = {} if fresh else read_meta()
        before = {} if fresh else load_archive()
        # After --fresh, older exports still in Downloads must not come back.
        files = {file_key(path): "imported" for path in find_exports({})} if fresh else known_files(meta)
        exports = []
        for path in paths:
            if not chosen and file_key(path) in files:
                continue  # another session imported it a moment ago
            try:
                exports.append((path, read_export(path)))
            except UnreadableExport as error:
                if fresh:
                    fail(f"{error}. Nothing was changed")
                print(f"Warning: skipped an export. {error}")
        if not exports:
            return False

        accounts, others = set(json.loads(meta.get("accounts", "[]"))), []
        if chosen:
            accounts = accounts.union(*(accounts_in(conversations) for _, conversations in exports))
        else:
            exports, others, accounts = split_by_account(exports, accounts, before)
        files.update((file_key(path), "other account") for path, _ in others)
        files.update((file_key(path), "imported") for path, _ in exports)
        meta.update(files=json.dumps(files), accounts=json.dumps(sorted(accounts)))
        if not exports:
            update_meta(files=meta["files"], accounts=meta["accounts"])
            return False

        chats, unreadable = dict(before), 0
        for _, conversations in exports:
            for conv in conversations:
                try:
                    chat_id, chat = chat_id_of(conv), parse_chat(conv)
                except Exception:  # whatever is wrong with one chat, keep the others
                    chat_id = ""
                if not chat_id:
                    unreadable += 1
                elif chat_id not in chats or version(chat) > version(chats[chat_id]):
                    chats[chat_id] = chat
        names = ", ".join(sorted(file_label(path.name) for path, _ in exports))
        meta.update(source=names, imported_at=datetime.now().isoformat(timespec="seconds"))
        write_archive(chats, meta)

    changed = [i for i in before if version(chats[i]) != version(before[i])]
    shorter = [i for i in changed if len(chats[i]["messages"]) < len(before[i]["messages"])]
    print(
        f"Imported {len(chats) - len(before)} new and {len(changed)} updated chats from {names}. "
        f"The archive now holds {len(chats)} chats."
    )
    if unreadable:
        print(f"Warning: {unreadable} chats in {names} could not be read and were left out.")
    if shorter:
        print(f"Note: {len(shorter)} updated chats have fewer messages than before, such as {chats[shorter[0]]['title']}")
    return True


def import_downloads():
    """Import the exports in Downloads that are new. Returns False if there were none."""
    meta = read_meta()
    known = known_files(meta)
    if meta and "files" not in meta:  # note them once, as working them out opens every zip in Downloads
        with import_lock():
            update_meta(files=json.dumps(known))
    paths = find_exports(known)
    return bool(paths) and import_exports(paths)


def cmd_import(args):
    if args.fresh and not args.source:
        fail("--fresh needs the path of each export to keep")
    if args.source:
        paths = [Path(source).expanduser() for source in args.source]
        for path in paths:
            if not path.exists():
                fail(f"not found: {path}")
        if not import_exports(paths, args.fresh, chosen=True):
            fail("nothing was imported; the archive was left as it was")
    elif not import_downloads():
        if not DB.exists():
            fail_without_export()
        print("No new export in Downloads since the last import.")
        print_notes()


# ---------- reading ----------

NO_EXPORT = (
    "no claude.ai export found in {}. Export your data from claude.ai's settings, download every zip, "
    "then try again (or run: import <path to the zip>)"
)


def fail_without_export():
    try:
        os.listdir(downloads_folder())
    except PermissionError:
        fail(f"this program is not allowed to read {downloads_folder()}. On a Mac, allow it in System Settings > "
             "Privacy & Security > Files and Folders, or run: import <path to the zip>")
    except OSError:
        pass
    fail(waiting_manifest({}) or NO_EXPORT.format(downloads_folder()))


def print_notes():
    meta = read_meta()
    waiting = waiting_manifest(meta)
    if waiting:
        print(f"Note: part of an export has not been downloaded. {waiting}.\n")
    for key, status in known_files(meta).items():
        name = key.rsplit("|", 2)[0]
        if status == "other account" and (downloads_folder() / name).exists():
            print(
                f"Note: {file_label(name)} in Downloads has chats from a different claude.ai account, so it was not "
                "imported. Ask the user if it is theirs; if so, run import with its path.\n"
            )


def connect_readonly():
    db = sqlite3.connect(f"{DB.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def read_meta():
    """What the archive notes about itself, or {} if there is no archive yet."""
    if not DB.exists():
        return {}
    try:
        db = connect_readonly()
        meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
        db.close()
        return meta
    except sqlite3.DatabaseError:
        fail(f"{DB} is damaged. To rebuild it, run import --fresh with every zip of the user's latest export")


def open_db():
    if import_downloads():
        print()
    if not DB.exists():
        fail_without_export()
    print_notes()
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
    since = ""
    if args.since:
        try:
            since = datetime.strptime(args.since, "%Y-%m-%d").astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (ValueError, OverflowError, OSError):
            fail("--since must be a date like 2026-01-31")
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
        (any_term, since),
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
            f"  id {conv_id} | {local(conv['created_at'])} to {local(conv['updated_at'])} | "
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
    return f"--- {message['role']} ({local(message['created_at'], 16)}) ---"


def excerpts(text, starts):
    """The passages of text beginning at starts, saying what was left out."""
    if len(text) <= PASSAGE * max(PASSAGES, len(starts)):
        return quote(text)
    passages = []
    for start in sorted(starts):
        start = max(0, min(start, len(text) - PASSAGE))
        before, after = "..." if start else "", "..." if start + PASSAGE < len(text) else ""
        passages.append(f"{before}{text[start : start + PASSAGE]}{after}")
    return quote("\n".join(passages)) + f"\n[Trimmed: this message has {len(text)} characters]"


def best_passages(text, terms):
    """Where to start reading a long message: the passages holding the most different terms.

    Terms that are rarer in the message count for more, and more matches break ties.
    """
    step = PASSAGE // 5
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE passages USING fts5(text, tokenize='porter unicode61')")
    db.executemany(
        "INSERT INTO passages (rowid, text) VALUES (?, ?)",
        ((n, text[n * step : n * step + PASSAGE]) for n in range(max(1, (len(text) - PASSAGE) // step + 2))),
    )
    scores = {}
    for term in terms:
        rows = db.execute("SELECT rowid FROM passages WHERE passages MATCH ?", (term,)).fetchall()
        for (n,) in rows:
            scores[n] = scores.get(n, 0) + 1 + 1 / len(rows)
    best_first = db.execute(
        "SELECT rowid FROM passages WHERE passages MATCH ? ORDER BY rank", (" OR ".join(terms),)
    ).fetchall()
    db.close()

    chosen = []
    for (n,) in sorted(best_first, key=lambda row: -scores.get(row[0], 0)):
        if all(abs(n - other) * step >= PASSAGE for other in chosen):
            # Of the overlapping passages that are as good, the middle one has the matches at its centre.
            equal = [m for m in range(n - 4, n + 5) if scores.get(m) == scores.get(n)]
            chosen.append(equal[len(equal) // 2])
        if len(chosen) == PASSAGES:
            break
    return [n * step for n in chosen]


def matching_part(db, conv_id, messages, query, context):
    """The chat's three best-matching messages, with their neighbours, long messages trimmed."""
    terms = query_terms(query)
    if not terms:
        fail("--find has no searchable words")
    matches = {
        row["id"]: best_passages(row["text"], terms)
        for row in db.execute(
            "SELECT i.id, i.text FROM fts JOIN items i ON i.id = fts.rowid "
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
            text = quote(f"{text[:PASSAGE]}...") + f"\n[Trimmed: this message has {len(text)} characters]"
        else:
            text = quote(text)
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
        body = "\n\n".join(f"{heading(m)}\n{quote(m['text'])}" for m in messages)
    end = args.offset + args.max_chars
    print(f"{conv['title']}\nid {conv['id']} | {local(conv['created_at'])} to {local(conv['updated_at'])}\n")
    if args.offset and body[args.offset - 1 : args.offset] != "\n":
        print("> ...", end="")  # part of the way through a line of the chat
    print(body[args.offset : end])
    if end < len(body):
        print(f"\n[Truncated: {len(body) - end} more characters. Continue with --offset {end}]")


def cmd_list(args):
    for conv in open_db().execute(
        "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?", (args.recent,)
    ):
        print(f"{local(conv['updated_at'])}  {conv['id']}  {conv['title']} ({conv['messages']} messages)")


def cmd_stats(_args):
    db = open_db()
    count, messages, oldest, newest = db.execute(
        "SELECT count(*), sum(messages), min(created_at), max(updated_at) FROM conversations"
    ).fetchone()
    meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
    print(f"Conversations: {count}\nMessages:      {messages or 0}")
    print(f"Oldest chat:   {local(oldest or '')}\nNewest chat:   {local(newest or '')}")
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

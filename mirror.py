"""Headless AnkiWeb mirror.

Keeps a read-only copy of an AnkiWeb collection (cards + media), makes Anki backups of it,
and publishes review statistics as JSON for the website.

    python mirror.py login   # once, interactive: stores an AnkiWeb sync key (never the password)
    python mirror.py sync    # one sync + backup + stats export, then exit
    python mirror.py run     # service: sync every SYNC_INTERVAL_HOURS, serve /stats.json and /health

Safety rule: this program never uploads to AnkiWeb. When AnkiWeb asks for a full sync it
always downloads; if AnkiWeb asks for an upload it refuses and logs an error.
"""

from __future__ import annotations

import fcntl
import getpass
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from anki.collection import Collection
from anki.sync import SyncAuth, SyncOutput

DATA = Path(os.environ.get("DATA_DIR", "/data"))
COLLECTION = DATA / "collection.anki2"
BACKUPS = DATA / "backups"
AUTH = DATA / "auth.json"
STATE = DATA / "state.json"
STATS = DATA / "stats.json"
LOCK = DATA / ".lock"

INTERVAL = timedelta(hours=float(os.environ.get("SYNC_INTERVAL_HOURS", "12")))
RETRY = timedelta(hours=float(os.environ.get("RETRY_HOURS", "1")))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Oslo"))
PORT = int(os.environ.get("PORT", "8080"))
# Empty means AnkiWeb. Set it to a self-hosted sync server URL (before `login`) to mirror that instead.
ENDPOINT = os.environ.get("SYNC_ENDPOINT") or None
MATURE_IVL = 21  # days; Anki's definition of a mature card
CARD_STATES = ("new", "learning", "young", "mature", "suspended")

log = logging.getLogger("anki-mirror")


# --- small file helpers ----------------------------------------------------------------


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def write_json(path: Path, data: dict, mode: int = 0o644) -> None:
    """Write atomically, so readers never see a half-written file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@contextmanager
def exclusive():
    """Only one process may have the collection open (the service and a manual `sync`)."""
    with open(LOCK, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


# --- login -----------------------------------------------------------------------------


def login() -> None:
    where = ENDPOINT or "AnkiWeb"
    username = input(f"{where} username/email: ").strip()
    password = getpass.getpass(f"{where} password: ")
    # sync_login needs a backend; use a throwaway collection so the real one stays untouched
    with tempfile.TemporaryDirectory() as tmp:
        col = Collection(os.path.join(tmp, "login.anki2"))
        try:
            auth = col.sync_login(username, password, ENDPOINT)
        finally:
            col.close()
    write_json(AUTH, {"username": username, "hkey": auth.hkey, "endpoint": auth.endpoint or ENDPOINT,
                      "created": now().isoformat()}, mode=0o600)
    print(f"Logged in. Sync key saved to {AUTH}; the password was not stored.")


def load_auth() -> SyncAuth | None:
    data = read_json(AUTH)
    if not data.get("hkey"):
        return None
    auth = SyncAuth(hkey=data["hkey"])
    if data.get("endpoint"):
        auth.endpoint = data["endpoint"]
    return auth


def save_endpoint(endpoint: str) -> None:
    data = read_json(AUTH)
    data["endpoint"] = endpoint
    write_json(AUTH, data, mode=0o600)


# --- sync ------------------------------------------------------------------------------


def wait_for_media(col: Collection) -> None:
    """Media syncs in a background thread of the backend; wait for it. Raises if it failed."""
    while col.media_sync_status().active:
        time.sleep(1)


def backup(col: Collection) -> None:
    BACKUPS.mkdir(exist_ok=True)
    # Anki thins out old backups itself (the daily/weekly/monthly limits from the preferences)
    if col.create_backup(backup_folder=str(BACKUPS), force=True, wait_for_completion=True):
        log.info("backup written to %s", BACKUPS)


def sync_once() -> bool:
    """Sync, back up, export stats. Returns True on success."""
    auth = load_auth()
    if auth is None:
        log.warning("not logged in yet: run `python mirror.py login`")
        return False
    with exclusive():
        col = Collection(str(COLLECTION))
        try:
            out = col.sync_collection(auth, True)
            if out.new_endpoint:
                auth.endpoint = out.new_endpoint
                save_endpoint(out.new_endpoint)
            if out.server_message:
                log.info("AnkiWeb says: %s", out.server_message)

            if out.required in (SyncOutput.FULL_SYNC, SyncOutput.FULL_DOWNLOAD):
                log.info("full sync required: downloading the collection from the server")
                if col.card_count() > 0:
                    backup(col)  # keep what we had before it is replaced
                col.close_for_full_sync()
                try:
                    col.full_upload_or_download(auth=auth, server_usn=out.server_media_usn, upload=False)
                finally:
                    col.reopen(after_full_sync=True)
            elif out.required == SyncOutput.FULL_UPLOAD:
                # AnkiWeb has nothing or wants our copy: never overwrite AnkiWeb from the mirror
                raise RuntimeError("the server asked for a full UPLOAD; refusing (this mirror never uploads)")

            # Media: let a sync that the backend started finish, then run one more to be sure
            # it covers what the collection sync just brought in.
            wait_for_media(col)
            col.sync_media(auth)  # returns once the backend has started its media thread
            time.sleep(2)
            wait_for_media(col)

            backup(col)
            write_json(STATS, export_stats(col))
            log.info("sync done: %d cards, %d reviews", col.card_count(),
                     col.db.scalar("select count() from revlog"))
        finally:
            col.close()
    return True


# --- stats -----------------------------------------------------------------------------


class Group:
    """Review and card stats for a set of cards: the whole collection or one top-level deck."""

    def __init__(self) -> None:
        self.reviews: Counter[date] = Counter()
        self.seconds: Counter[date] = Counter()
        self.passed = {"young": 0, "mature": 0}
        self.answered = {"young": 0, "mature": 0}
        self.cards = dict.fromkeys(CARD_STATES, 0)

    def to_json(self, today: date) -> dict:
        days = sorted(self.reviews)
        longest = run = 0
        for i, day in enumerate(days):
            run = run + 1 if i and days[i - 1] == day - timedelta(days=1) else 1
            longest = max(longest, run)
        # the current streak survives until the end of today, even if today has no reviews yet
        current, day = 0, today if self.reviews[today] else today - timedelta(days=1)
        while self.reviews[day]:
            current, day = current + 1, day - timedelta(days=1)
        return {
            "reviews": sum(self.reviews.values()),
            "hours": round(sum(self.seconds.values()) / 3600, 1),
            "daysStudied": len(days),
            "streak": {"current": current, "longest": longest},
            "cards": {**self.cards, "total": sum(self.cards.values())},
            "retention30d": {g: round(self.passed[g] / n, 4) if (n := self.answered[g]) else None
                             for g in self.answered},
            # one row per day with reviews: [date, reviews, minutes]
            "daily": [[d.isoformat(), self.reviews[d], round(self.seconds[d] / 60, 1)] for d in days],
        }


def card_state(queue: int, ctype: int, ivl: int) -> str:
    if queue == -1:
        return "suspended"
    if ctype == 0:
        return "new"
    if ctype in (1, 3):
        return "learning"
    return "mature" if ivl >= MATURE_IVL else "young"


def export_stats(col: Collection) -> dict:
    rollover = col.get_preferences().scheduling.rollover  # Anki's day starts at this hour

    def anki_day(ms: int) -> date:
        return (datetime.fromtimestamp(ms / 1000, TZ) - timedelta(hours=rollover)).date()

    today = anki_day(int(time.time() * 1000))
    month_ago_ms = int((time.time() - 30 * 86400) * 1000)

    # Each card counts towards its top-level deck ("Korean::Grammar::..." -> "Korean");
    # cards in a filtered deck count towards their home deck.
    top_level = {d.id: d.name.split("::")[0] for d in col.decks.all_names_and_ids()}
    collection = Group()
    decks: dict[str, Group] = {}
    card_deck: dict[int, Group] = {}
    for cid, did, queue, ctype, ivl in col.db.execute(
        "select id, case when odid != 0 then odid else did end, queue, type, ivl from cards"
    ):
        deck = decks.setdefault(top_level.get(did, "?"), Group())
        card_deck[cid] = deck
        state = card_state(queue, ctype, ivl)
        collection.cards[state] += 1
        deck.cards[state] += 1

    # ease 0 marks entries that are not real answers (manual rescheduling, set due date, ...).
    # Reviews of deleted cards count towards the collection only.
    for cid, rid, ease, kind, ms, last_ivl in col.db.execute(
        "select cid, id, ease, type, time, lastIvl from revlog where ease > 0"
    ):
        day = anki_day(rid)
        for group in (collection, card_deck.get(cid)):
            if group is None:
                continue
            group.reviews[day] += 1
            group.seconds[day] += ms / 1000
            if kind == 1 and rid >= month_ago_ms:  # review of a graduated card in the last 30 days
                age = "mature" if last_ivl >= MATURE_IVL else "young"
                group.answered[age] += 1
                group.passed[age] += ease > 1

    return {
        "syncedAt": now().isoformat(),
        "timezone": str(TZ),
        "rolloverHour": rollover,
        "today": today.isoformat(),
        "notes": col.note_count(),
        "collection": collection.to_json(today),
        "decks": {name: group.to_json(today) for name, group in sorted(decks.items())},
    }


# --- service ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/stats.json":
            try:
                body, status = STATS.read_bytes(), 200
            except FileNotFoundError:
                body, status = b'{"error": "no stats yet"}', 503
        elif path == "/health":
            ok, info = health()
            body, status = json.dumps(info).encode(), 200 if ok else 503
        else:
            body, status = b'{"error": "not found"}', 404
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # keep the log for syncs
        pass


def health() -> tuple[bool, dict]:
    """Unhealthy when logged in but no successful sync for two intervals (plus an hour)."""
    state = read_json(STATE)
    info = {"loggedIn": AUTH.exists(), "lastSuccess": state.get("lastSuccess"),
            "lastError": state.get("lastError"), "nextSync": state.get("nextSync")}
    if not info["loggedIn"]:
        return True, {**info, "status": "waiting for login"}
    since = parse_time(state.get("lastSuccess")) or parse_time(read_json(AUTH).get("created")) or now()
    ok = now() - since < 2 * INTERVAL + timedelta(hours=1)
    return ok, {**info, "status": "ok" if ok else "sync overdue"}


def run() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("serving /stats.json and /health on port %d; syncing every %s", PORT, INTERVAL)

    while True:
        state = read_json(STATE)
        last = parse_time(state.get("lastAttempt"))
        failed = state.get("lastError") is not None
        due = last + (RETRY if failed else INTERVAL) if last else now()
        if not AUTH.exists():
            time.sleep(30)  # waiting for `login`
            continue
        if now() < due:
            time.sleep(min(60, (due - now()).total_seconds()))
            continue

        attempt()


def attempt() -> bool:
    """One sync, recorded in state.json (which drives the schedule and /health)."""
    if not AUTH.exists():
        log.warning("not logged in yet: run `python mirror.py login`")
        return False
    state = read_json(STATE)
    state["lastAttempt"] = now().isoformat()
    try:
        ok = sync_once()
        if ok:
            state["lastSuccess"], state["lastError"] = now().isoformat(), None
    except Exception as e:
        log.exception("sync failed; retrying in %s", RETRY)
        state["lastError"], ok = f"{type(e).__name__}: {e}", False
    state["nextSync"] = (now() + (RETRY if state.get("lastError") else INTERVAL)).isoformat()
    write_json(STATE, state)
    return ok


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    DATA.mkdir(parents=True, exist_ok=True)
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "login":
        login()
    elif command == "sync":
        sys.exit(0 if attempt() else 1)
    elif command == "run":
        run()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()

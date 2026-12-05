# anki-mirror

A headless Anki client that keeps a copy of my AnkiWeb collection on the server and
publishes review stats for the website.

Every 12 hours it:

1. syncs from AnkiWeb (cards and media), like any other device would
2. makes an Anki backup (`data/backups/*.colpkg`; Anki thins old ones out by the
   daily/weekly/monthly limits in the preferences)
3. writes `data/stats.json`

It **never uploads**. When AnkiWeb asks for a full sync it always downloads (after a backup);
if AnkiWeb asks for an upload it refuses and reports an error. A normal sync sends nothing,
because nothing changes the mirror's collection.

## Endpoints (internal only)

No port is published. The container joins the `website_default` network, so only the website
reaches it:

- `http://anki-mirror:8080/stats.json`: stats for the whole collection (`collection`) and
  for each top-level deck (`decks`, keyed by deck name): reviews, hours, streaks, card states,
  30-day retention and every day with reviews as `[date, reviews, minutes]`. Days follow Anki's
  rollover hour. No card content. The website decides which decks it shows.
- `http://anki-mirror:8080/health`: 503 when logged in but no successful sync for
  25 hours. The Docker health check uses this, so `health-check.sh` reports it.

## Setup (bertil)

```sh
cd ~/documents/anki-mirror
mkdir -p data                      # must exist and be owned by uid 1000 before the first start
docker compose up -d --build
docker compose exec anki-mirror python mirror.py login   # AnkiWeb email + password, once
```

The login stores only the sync key in `data/auth.json` (mode 600), never the password. The
first sync starts within 30 seconds and downloads the whole collection and media, which can take
a while. Follow it with `docker compose logs -f`.

## Commands

```sh
docker compose exec anki-mirror python mirror.py sync    # sync now (also resets the 12 h timer)
docker compose exec anki-mirror python mirror.py login   # log in again (e.g. after a password change)
docker compose logs -f
```

Settings (compose `environment`): `SYNC_INTERVAL_HOURS` (12), `RETRY_HOURS` (1, after a
failure), `TZ` (Europe/Oslo, for per-day stats), `SYNC_ENDPOINT` (empty = AnkiWeb).

## Updating Anki

Keep `ANKI_VERSION` in the `Dockerfile` in step with the desktop version, then
`docker compose up -d --build`.

## Restoring

- From the mirror: copy a `data/backups/*.colpkg` to the desktop and open it
  (File → Import), or use `data/collection.anki2` + `data/collection.media/` directly.
- `~/documents` is in the borgmatic backup, so `data/` is backed up offsite as well.
  The collection is only open during a sync, so the file copy is consistent.

## Moving off AnkiWeb

Run `anki-sync-server`, do one full upload to it from the desktop, and point the devices
at it. To keep mirroring, set `SYNC_ENDPOINT` to the server's URL and `login` again.

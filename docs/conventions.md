# Conventions

The rules the code follows that are not visible from the type signatures. `CLAUDE.md` is the
map (commands, architecture, invariants); this file is the detail it points at. `docs/plan.md`
is the design and its decision log. When a review finding changes a rule, record it here and
add a regression test in `tests/integration/test_review_fixes.py`.

## Concurrency and safety (from the 2026-09-07 reviews; keep these true)

- Commit before every external call. SQLAlchemy sessions are sync inside async code, so a
  write transaction held across an `await` blocks every other coroutine on the SQLite busy
  timeout. Pattern: `session.commit()` right before `await client.something()`.
- After an `await`, re-check `acq.state` (`session.refresh`) before transitioning if another
  actor (tick, click) could have moved it. A scheduled job that lists rows and then waits on
  the network must `session.refresh()` each row before acting on it: `transition()` writes
  unconditionally. `discovery._research` is the pattern.
- Never interpolate `{exc}` for an httpx error whose URL carries a secret (Prowlarr download
  URLs, Navidrome calls). The clients re-raise sanitised errors; keep it that way.
- Any code path that ends in `submit()` must be gated by `dry_run` and `approval.timid`
  (`decide`, `approve`, and the observer fallback are the three today).
- Never delete a `Candidate` a `GrabAttempt` references; supersede it (`rank=None`).
- A submit can die between the client's add and the attempt commit: `submit()` first looks
  for a torrent at the acquisition's own download path and adopts it (`_adopt_existing`).
  That path is per acquisition under `torrents.layout: per_acquisition`, which is what makes
  a torrent attributable without a file; under `flat` the directory is shared, adoption
  is skipped, and the recovery is the client reporting the torrent as already added on the
  re-add (Deluge's "already in session", qBittorrent's 409), which both clients adopt.
- The torrent client sits behind `integrations/torrents.py`. Services see a `TorrentStatus`
  (a `Phase`, `complete`, byte counts, where the files are now), never a client's state
  names; a new client maps its states in its own module and runs the parametrised
  submit/observer suite (`tests/integration/test_acquire.py`, one run per fake in
  `tests/fakes.TORRENT_CLIENT_FAKES`). Facts from probing qBittorrent 5.3 that the code
  relies on: `save_path` is the final directory from the moment of the add (where the files
  are now is `content_path`'s directory); it adds asynchronously and answers 200 to
  `addTags` for a hash it does not hold yet, so the tag goes on with the add; every add sets
  `autoTMM=false`, `contentLayout=Original` and the download path, whatever the client's
  defaults. A configured category goes on with the add too; an add naming a category the
  client lacks creates it with no save path (`createCategory` answers 409 both for an
  existing name and an invalid one), so Hermes never creates or edits a category: changing
  a category's path moves every automatically managed torrent in it.
- The inbox (`services/inbox.py`) relies on more of 5.3's behaviour, probed 2026-12-12: a
  torrent's row has `has_metadata` (false for a magnet still fetching its file list, whose
  `torrents/files` is empty) and `root_path`, empty when its files have no root folder (then
  `content_path` is the save path itself, so the importer would hand beets the whole pool:
  such a torrent is turned away). An add naming only a category stays in manual mode when
  the client's default mode is manual and lands in the default save path, not the
  category's. `setCategory` moves an automatically managed torrent to the new category's
  save path (and, while downloading, its download path), and leaves a manual one where it
  is; a missing category answers 409. An empty category save path resolves to
  `<default save path>/<category>`. The row also carries `tracker` and `magnet_uri`, both
  with the passkey: `InboxTorrent` copies named fields only, and nothing else of a row is
  kept.
- The API key (`QBITTORRENT_API_KEY`), probed on 5.3.1 on 2026-12-13: `POST
  app/rotateAPIKey` makes one (`qbt_` plus 28 characters; also `web_ui_api_key` in
  `app/preferences`). `Authorization: Bearer <key>` works on every route Hermes uses, reads
  and writes, and the scheme is not case-sensitive. A wrong, malformed or rotated key is
  403 "Forbidden", the same answer as no credentials, and 403 on `auth/login` and
  `auth/logout` too. Repeated wrong keys do not ban the address (the right key and a
  password login still worked after eight). The key can rotate itself, so any tool holding
  it can lock the others out; Hermes never calls that route. Separately, qBittorrent
  refuses a login (401) when the `Host` port is not its Web UI port: a probe container
  mapped to another host port needs `WEBUI_PORT` set to that port.
- Check-then-insert across processes takes SQLite's write lock before the check
  (`db.engine.begin_write`, `BEGIN IMMEDIATE`): pysqlite otherwise begins only at the
  first write, after the read. The inbox take-over is the user.
- Copy mode is not enough to keep beets out of the download folder: a plugin can write to
  the import source on its own. fetchart did (2026-12-11, acquisition 89): converting a
  PNG cover within `maxwidth` to `cover_format: JPEG` wrote the JPEG beside it and deleted
  the PNG, and the torrent went to missingFiles. The image carries a backport
  (`beetsplug/_hermes_backports.py`, convert a temporary copy) pinned to its beets release;
  a beets update fails `tests/test_backports.py` until the backport is re-checked against
  the new code, or deleted once beets is fixed. Before enabling another plugin that touches
  files at import, check what it does to the source path.
- beets adds the album to its library before copying files: an import is only done when the
  agent job exited 0 with no error and the album path is under `beets.library_root`.
- Discovery never marks a track failed for a dependency being down: `_process` raises
  `UpstreamUnavailable`, the playlist stays `partial`, the next tick resumes at the pending
  track. Only a verdict (no such recording, nothing acquirable) is final.
- One non-terminal acquisition per target is a partial unique index
  (`uq_acquisition_active_target`); check for an active one first, and expect an
  IntegrityError to mean another process won the race.
- Migrations that add a NOT NULL JSON column need `server_default='{}'` or the upgrade fails
  on existing rows.

## Ranking and the quality policy

- Weights live in `ranking.py` and fall in two groups. **Quality**, what the release is:
  match 2, media preference 2, encoding preference 1.5, indexer preference 1, CD log+cue
  0.25, and edition penalties from `quality.edition_penalties` (deluxe, anniversary and
  expanded 1.0; remaster 0.1; other reissue labels 0.8; an unknown edition flag counts as a
  reissue). **Tie-breakers**, what the release costs and how fast it arrives: seeders at
  most 0.02 (capped at ten seeders), freeleech 0.01, smaller size at most 0.004.
- **A tie-breaker must never decide between releases of different quality.** The three
  together reach 0.034, under half the smallest quality difference the ranking can express
  (the remaster penalty, 0.1). `test_ranking.py::test_tiebreaks_cannot_outweigh_quality`
  fails if any weight moves far enough to break that, in either direction. Seeders were
  worth up to 0.2 until 2026-09-15 and decided two of the twenty captured scenarios, both
  times in favour of the more heavily reissued release. `quality.min_seeders` is what keeps
  a dead swarm out, not the ranking -- no seeder count can make up a quality difference, so
  that filter is the whole seeder policy.
- A preference list spends its weight across its entries, so the gap between neighbours is
  the weight over the length of the list: `media_preference` with five entries steps by 0.4,
  `encoding_preference` with two by 0.75. Shortening a list widens its gaps -- an entry that
  is not on the list scores zero, so `encoding_preference: [lossless24]` is worth the full
  1.5 over everything else rather than 0.75.
- The log/cue bonus must stay below the media preference step or a logged CD outranks a
  preferred WEB release. The deluxe-class penalties must stay above that step, so a plain CD
  rip beats a deluxe WEB release but not a plain one.
- `quality.encoding_preference` is 24-bit first and `quality.max_sample_rate_khz` (96) keeps
  192 kHz out; these two go together. All three knobs are the user's taste, in config.
- Sample rate is inferred, not read. `ranking.estimate_rate` divides size by the target's
  MusicBrainz playing time (`AlbumTarget.track_lengths`, cached only when the list is
  complete) at search time, with a 10% margin, and is trusted for the plain album only
  (editions use file count times mean track length). `ranking.torrent_rate_verdict` checks
  the per-file median from the fetched torrent at submit time and skips the candidate.
  Bands: up to 1900 kbps is 48 kHz, up to 3700 is 96, up to 7500 is 192, above is more.
- `tests/integration/test_ranking_scenarios.py` ranks twenty captured tracker A searches
  (`tests/fixtures/prowlarr/gazelle/`, download links redacted). Add a case there whenever a
  real result set ranks wrongly rather than adjusting a weight by hand.

## MusicBrainz budget

- Every call goes through the one client and its limiter (1 req/s). The limiter's lock is
  held only while waiting for the interval, not during the request, so callers queue for
  at most a second or two each; there is no priority scheme and none is needed.
- Interactive calls (the request form's suggestions, `services/suggest.py`) pass
  `retries=0` and a five-second `timeout` to the client, run one at a time behind a
  process-wide slot that answers empty when busy, and are cached (five minutes per typed
  text, an hour per artist). A suggestion route must never answer anything but a list:
  an error is an empty list. Various Artists is excluded by MBID.
- Artist suggestions send the typed text as bare terms (`lucene_terms`, casefolded):
  MusicBrainz's artist index has an n-gram field (3 to 10 characters) with a popularity
  boost, so no wildcard or fuzzy term is needed and nothing needs escaping. Album lists
  are a search with `status:official`, not a browse (measured 2026-09-23: Radiohead has
  415 album or EP release groups by browse, 39 with an official release).

## Matching

- The Prowlarr query is `text.search_form("<artist> <title>")`: all punctuation to spaces, the noise words a/an/the/and/or/of dropped, accents kept. Measured on a Gazelle tracker (2026-09-19): "Deserter s Songs" found every edition and "Deserter's"/"Deserter’s"/"Deserters" none; "Belle Sebastian" found the albums and "Belle and Sebastian" none (the tracker spells `&`, which Prowlarr strips); the accented "Sigur Rós" found 26 and the stripped spelling 0. Every query word is required by the index, so dropping a word only widens. Prowlarr's own sanitiser already folds U+2019 to `'`, so folding alone changes nothing. An empty answer is checked against Prowlarr's indexer status before anything else, then retried with the artist and the title's head when the title has a subtitle or tail (`matching.title_head`; "CAN Anthology" for *Anthology: 25 Years*, measured 2026-09-24), then with the artist alone; before blaming a query by hand, confirm the indexer answers a broader one. The artist-only search is one page of groups on a Gazelle indexer whatever the limit, so for a prolific artist it is the newest uploads, not the catalogue. The dev Prowlarr can carry the real tracker's indexer, so tracker search behaviour is measured with a handful of queries rather than guessed.

- `matching.title_similarity` splits tails (soundtrack, alternate title, subtitle) off both
  titles. A subtitle only the tracker title carries caps the title similarity at 0.8; when
  both carry one the result is the lower of the head and tail similarities; a target's
  subtitle may match the listing alone ("Music for Airports"). Numbers are compared
  exactly wherever two titles are compared, with Roman numerals and number words up to
  ten read as digits: "Album II" is not "Album", "Pt. 2" is not "Pt. 1", "Volume II" is
  "Volume 2".
- The match score is bounded by the title similarity: `min(title, (artist + title) / 2)`.
  The artist can lower a score, never lift a weak title over the threshold.
- `artist_variants` accepts "performed by" and "feat." tails so a credited guest does not
  fail the artist check.
- A Various Artists ("VA") listing counts as 0.9 artist for a single-artist target only
  with an agreeing year and either the artist named in its title or a Compilation/Soundtrack
  target with a non-generic title (`matching._various_stands_in`). 0.9 keeps acceptance to
  the title and ranks it behind the artist's own credit, by less than one quality step.
- Add odd real titles to the corpus (`tests/fixtures/titles/`) rather than special-casing
  them in the parser. `uv run hermes parse-title "<title>"` shows how a title is read.
- A matching miss or a wrong accept becomes a row in `tests/fixtures/matching/pairs.yaml`
  before it becomes a fix: the target as MusicBrainz names it, the listing as the tracker
  titles it, the verdict, and the query sequence where it matters. Real rows carry the
  acquisition number; invented ones use "Artist"/"Album". A verdict the matcher cannot
  reach yet stays in the corpus with `gap:` (a strict expected failure), so the gap is on
  record and a fix has to remove the mark.

## Discovery

- `tick()` lists the user's generated playlists plus `listenbrainz.extra_playlists`;
  `ingest_playlist()` records a `Playlist` row and one `Signal` per track, resolves each
  recording with one MusicBrainz call (`resolution.resolve_recording`: Album > EP > Single,
  earliest first, the artist credit must match) and either attaches to the acquisition in
  flight or creates one and runs `requests.continue_with_target`.
- Ignored playlists fetch no tracks. Unacquirable recordings are `ignored` on the Signal,
  never `NEEDS_REVIEW`: automated signals get no review page.
- `research_tick()` re-searches `NO_MATCH` rows after `search.retry_days`, gives up
  (`REJECTED`) at `search.max_retries`, finishes `RESOLVED` rows through the library check,
  and retries transiently `FAILED` rows that have no download. Both ticks share one lock.

## Importer

- Success is verified by asking the library for albums carrying `hermes_acquisition=<id>`,
  never by the exit code.
- The `--search-id` release comes from `choose_release_for` (docs/matching-plan.md 4.3):
  sort keys over the group's browsed releases, none removing one. The hard fit (official,
  track count, disc layout, discs numbered 1..n) against `GrabAttempt.download_shape`; the
  medium (named, or a CD from a log that 24-bit files rule out; 24-bit files put the CD
  family last); the edition evidence from `services/edition.py`, the listing's or
  torrent name's edition text ahead of the files' tags, a tag counting only when every
  file carrying it agrees; then, among the best four that verify by beets' count and are
  equal through the evidence, the files' lengths (beets' 10 s grace first, then the
  smallest total); then the original year, country, a plain release, release date, id.
  The listing is parsed again at import, never read from the parse stored at search.
- After `IMPORTED` the importer calls the agent's `POST /history` so a later manual
  `beet import -I` on the downloads directory skips the folder; a failure there is a
  warning event, not a state change.
- Never ask Navidrome to scan while an import may be writing, and never start an import
  while Navidrome is scanning. beets writes each copied file several times and a scan
  that meets a file mid-scrub records it with no tags, permanently: with the source
  mtimes preserved a quick scan never re-reads it (decision 2026-09-22). The scan debt
  lives on `Context.navidrome_scan_owed` and is paid at the end of the tick, after the
  tick's own starts, only when nothing is `IMPORTING`; `importer.tick` holds a lock so
  "nothing is importing" means something. A ready row waits with one note while
  `getScanStatus` says scanning; Navidrome being unreachable never holds an import.

## UI

- A row has two lines under the title at most, on any width: what the album is (the
  genres, plain muted text, never pills: pills are the state, chips are the filters) and
  where it stands (the state pill on mobile, a library status other than `missing`, the
  playlist). A pill's text is `STATE_LABELS` in `ui/routes.py` (the `label` filter), one
  short human phrase per state used everywhere a state is shown to a person; its class
  and the API keep the raw name. Every phrase on those lines is a no-wrap `unit`, so a line wraps between
  phrases, never inside one. No timestamp on the phone row. Two genres on a row, three on
  the detail page, through the `genres` filter (`services/genres.display`); playlist names
  through the `playlist` filter, which keeps the series and the day.
- Jinja2 pages (request form at `/`, queue at `/queue`, history at `/history`, acquisition
  detail, error page) using plain forms and POST-redirect-GET; the redirect carries a
  one-line `?notice=` that the base template shows. The page design is `docs/ui-plan.md`.
- No JavaScript beyond `confirm()` on Reject/Cancel and the one inline submit handler in
  `base.html` that disables the button and says "Working…" (and leaves it alone when a
  confirm() was cancelled: `e.defaultPrevented`).
- Mobile is CSS only: below 640px the nav becomes a tab row, columns marked `opt` are
  hidden (the stacked album cell repeats what they held), and the detail page repeats its
  primary action in a `position: fixed` bottom bar. Tests check the classes and the rule.
- The queue's order is one SQL expression (`QUEUE_ORDER` in `ui/routes.py`: attention
  states first, then in-flight states in pipeline order, oldest `updated_at` first within
  a state, then id). The detail page's prev/next use it with bounded queries, never by
  loading the table.
- The queue's state filters are groups by who has the ball (`GROUPS` in `ui/routes.py`:
  `attention`, `inflight`; plus `NO_MATCH` as "not found"), not one chip per state. An
  exact state is still accepted in the query string but has no chip; the per-state counts
  are a text line. `FAILED` is in `ATTENTION`: only a person can move it.
- A detail page opened from the queue carries `walk=1` plus the queue filter (`state=`,
  `origin=`) on its links and form actions. An action then advances to the next item only
  when it left this one no longer needing a human (out of the `ATTENTION` states, or out
  of the filter) and not in `FAILED` (`_finish`), so a
  dry-run approval and a failed submit stay on the page that explains them; the next item
  is computed at POST time from the acted row's sort key. Inline queue actions carry
  `back=queue` and return to the queue. Without either, actions redirect to the same page.
- The header's Queue link carries the needs-you count on every page with a session; the
  error page has none and shows no badge.
- Choosing a candidate is a separate step before Approve, never a one-tap grab:
  `approval.prefer` renumbers ranks so the chosen row is what `next_candidate` returns,
  writes a "preferred X over Y" event, and the page redirects to itself so the target card
  (built from the same `_approval_preview`) shows the new choice with its routing check.
  `approval.preferable` decides which rows get the button: ranked rows and rows cut only
  for `keep_candidates` ("Use anyway"); never a torrent already in `attempted_guids`
  (`next_candidate` skips those, so Approve would grab something else) and never a
  quality, match or type rejection (`submit()` re-checks the sample rate on the torrent
  itself; the others are a different album). A later search re-ranks from scratch.
- Button availability is derived from `can_transition`, never hard-coded.
- `HTTPException`s on non-API paths render `error.html` (see `create_app`); API paths stay
  JSON. Times render via the `dt` filter with a UTC label.
- An acquisition links to its originating `Signal`, which is how unresolved requests are
  named on the page (`requested_label` in `api/schemas.py`).
- `NEEDS_REVIEW` pages show the resolution candidates from the event data with a "Use this"
  form that calls `services.requests.resolve_manually` ("Use anyway" on rows the resolution
  policy rejects: a human pick overrides the policy for that request).
- Every page, error pages included, carries the mode badges from `_mode()` (dry run or live,
  timid or auto-approve).
- The approval page states what Approve fetches and where the torrent client puts it
  (`_approval_preview`, built from `submit.next_candidate` and `policy.torrents.instance_for`)
  and shows a routing miss before the click; a dry-run approval stays visible afterwards
  (`approved_by`, "Approve again").
- Failed requests: "Retry request" only when the FAILED event carried `retryable: true`
  (`services.requests.can_retry_request`); a "no such album" verdict gets an MBID form
  instead. A retried or superseded acquisition is closed as `CANCELLED` with `continued_as`
  in the event data, rendered as "Continued as #N". Repeat requests redirect with "Already
  requested as #N" (`ui_request` compares the acquisition's `signal_id` with the newest
  signal before the call).

## Album art

- Cosmetic and out of band: `services/art.py` runs on the scheduler (five minutes, plus a
  kick after a manual request), never inline in a request or a pipeline stage. The Cover
  Art Archive redirects to archive.org, which is slow and sometimes down.
- Stored as served (`front-500`, JPEG or PNG, under 1 MB) at `<data dir>/art/<release group
  mbid>.jpg`; no image library. The preferred release is tried first, then the group.
- `AlbumTarget.art_status` is `pending` (the migration backfills existing rows), `fetched`,
  `missing` (404; retried after thirty days) or `failed` (retried after an hour, then daily,
  counted in `art_failures`). Twenty targets per tick, rows with an active acquisition first.
- The session is committed before each fetch and the row re-read before the write.
- `GET /art/{mbid}.jpg` serves the file with a one-year immutable cache header and checks
  the MBID's shape; templates render `<img>` only when the status is `fetched` (the `art`
  macro in `_art.html`), otherwise the initial box, so there is never a broken image.
- `coverart.health()` always reports ok and is not part of `/healthz`: a missing archive
  must not turn the pod unhealthy.
- `art.enabled: false` builds no client and schedules no job.

## Test fixtures

- `tests/fixtures/` holds captured real responses: MusicBrainz searches, lookups and
  recordings, the "busy" error, a 404, ListenBrainz listings and a playlist anonymised to
  `lbuser`, a PandaCD search, twenty tracker A searches with download links redacted, and a
  public-domain LibriVox torrent with web seeds under `torrents/`. Prefer adding a captured
  payload over hand-writing one.
- `tests/fixtures/titles/` is the title-parser corpus: `gazelle.txt` (captured, 804 titles)
  is the reference for the Gazelle family, `gazelle-handwritten.txt` is a hand-written set in
  the Gazelle definition's format, `pandacd.txt` is captured. `tests/fixtures/matching/pairs.yaml`
  is the matching corpus (target, listing, verdict, queries), real rows taken from
  acquisitions a human approved or imported.
- A fixture captured from a private tracker carries no site URL and nothing tied to an
  account: download links are redacted, torrent-page links point at `tracker.example`, and
  the indexer is named "Gazelle". Tracker names in prose are "tracker A" and "tracker B".
- Tests never read `.env`: fixtures pass `_env_file=None`. Tests call
  `observer.tick()` / `importer.tick()` / `discovery.tick()` directly and build apps with
  `scheduler=False`.

## Working on Windows and Docker Desktop

- On Windows/Git Bash, SQLite URLs must be relative or use a `C:/...` path, never `/c/...`.
- When passing container paths to `docker run -e` from Git Bash, prefix the command with
  `MSYS_NO_PATHCONV=1` or `/app/...` gets rewritten to a `C:/Program Files/Git/...` path.
- Never publish the torrent client's UDP port in compose, and expect UDP tracker announces
  from the client's container to be flaky under Docker Desktop's userspace network stack (every torrent
  shows "tracker status: timed out" while the same announce from a plain socket in the
  container succeeds). Switching Docker Desktop to kernel networking for UDP (Settings >
  Resources > Network) is the fix; a torrent that did get one good announce still downloads.
  Prefer web-seeded fixtures for anything that must be reliable.
- The Windows console is cp1252: write non-ASCII output to a file rather than printing it.

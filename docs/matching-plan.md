# Matching plan: the right album, and the right edition of it

Status: planned 2026-12-13; step 0 built in 0.15.2, step 1 in 0.15.3, step 2 in 0.16.0
(0.16.1 fixed label and media tag spellings), step 3 in 0.16.2. Decisions
recorded below were taken with the user on that day; the decision log in `docs/plan.md`
points here. Build order is section 6.

## 1. Motivation

Hermes is becoming the main way albums get into the library: requests, recommendations and
now browser adds all end in a Hermes import. A manual `beet import` had a human at the
prompt who looked at the candidates, saw "93.4%, ≠ album, media, country", and picked the
edition in their hand. Hermes runs beets in quiet mode with nobody there, so whatever that
human contributed has to come from Hermes, or it does not happen. Today it mostly does
not:

- **Skips that need a human.** Quiet mode applies only a strong match (distance under 0.04,
  shown as 96%, and no missing or unmatched track, which caps the recommendation at any
  score) and skips the rest. A correct download that falls short goes to import
  review and waits for someone to run beets by hand. Each overlay change so far was found
  this way, after the fact: *Anthology: 25 Years* at 90.6% (acquisition 74), *Talkie
  Walkie* at 82.1% (35), *Silent Alarm*'s pregap track (69), and *Head Hunters* at 93.4%
  (93, 2026-12-13), which ran unpinned because the album was not identified, then scored
  low on album title, media and country.
- **The wrong edition's tags.** When Hermes pins a release it chooses by the files' shape
  (track count, disc layout, a CD rip's log) and then by the original year and a preferred
  country. The tracks are right, but the release-level tags beets writes (date, label,
  catalogue number, barcode, country, media, disambiguation) and the cover beets fetches
  often describe a sibling release. *Head Hunters* is the 2016 Analogue Productions hybrid
  SACD (CAPJ 084 SA). MusicBrainz lists it, and Hermes could not have chosen it:
  - it never saw it. The group lookup returns 25 of a group's releases and this group
    has 34 (checked 2026-12-13: the lookup against the browse); the 2016 release is one
    of the nine left out;
  - it ranked by 1973, the original year. The ranking does use the listing's remaster
    year when the parser finds one, but the parser only reads a year at the end of an
    edition group: "2016 AP" is kept as a remaster title with no year (and before 0.15.1
    the `{…}` group was not parsed at all);
  - it never read "(2016 AP)" from the album tag;
  - the release counts 12 tracks, because MusicBrainz lists a hybrid SACD as three
    4-track media, so the 4-file rip "did not fit".
- **No measurement.** Hermes records neither the distance beets applied nor which edition
  evidence decided the release. How often an import lands on a sibling, or how close
  imports come to the 96% line, is unknown. The reason for a quiet skip is only in beets'
  interactive output, which a human has to reproduce in the pod.
- **What depends on it later.** Upgrades (v1.5, §12 Q9 in `docs/plan.md`) need to know which
  edition and resolution is owned. A pinned release id is also what lets a wrong-edition
  tag be fixed later with one `beet import -L`.

The goal: every import gets Hermes's best effort, first at the right album, then at the
edition the files actually are, using all the evidence already at hand. Where that edition
is not in MusicBrainz, Hermes still imports and says so. And every import records why it
landed where it did.

## 2. What the import does today

- **The album** comes from the request or recommendation (Hermes grabs), or from
  identification at import (browser adds, `services/identify.py`): the files'
  release-group tags, then their album tags resolved by name, then the torrent name, else
  unpinned.
- **The release** within the album is `importer.rank_releases` plus
  `choose_search_id`. Every key orders the releases; none removes one. First: official,
  the download's track count (verified as beets counts it, pregap tracks included, on up
  to 4 candidates), disc layout, and the medium when the title names one or a log or cue
  sheet says CD. Then year (the listing's remaster year when the parser found one, else
  the listing's year, else the album's first release year; in practice usually the
  original year), country (`XW`, `US`, `GB`), and a plain release over a disambiguated
  one.
- **beets** runs `import -q` with `--search-id <release>`. The pinned overlay zeroes the
  weights of the fields that describe the uploader's tagging rather than the audio:
  `album`, `mediums`, `year`, `label`, `catalognum`, `country`, `media`,
  `albumdisambig`, `album_id`; `medium` and `track_id` are at 0.01. The artist and each
  track's title, length and position decide; `quiet_fallback: skip`. An unpinned import
  gets the safety block alone, with full weights.
- **Never read:** the files' release id, barcode, catalogue number, label, date, media and
  country tags (the agent reads only `mb_releasegroupid`, for the refusal guard, and album
  and artist for browser identification); the files' lengths, bit depth and sample rate;
  the listing's remaster title (parsed, but not used to choose the release; only a year
  at the end of the edition group becomes the remaster year, so "2016 AP" or "2014
  Remaster" gives none).

## 3. Decisions (2026-12-13)

1. **Edition not in MusicBrainz: import as the closest release and say so on the row.** The
   audio still has to match the release's tracks; only release-level details describe a
   sibling. Review would mean manual work for every such album, and adding releases is the
   user's own Harmony step (decision log 2026-12-12), not a gate. The event names the
   evidence no release has and the release used (decision 5 says when), so a later
   `beet import -L` can re-tag the library copy once the edition exists. When no
   candidate's lengths come close, beets would refuse anyway, and the row goes to review
   as it does now.
2. **SACD layers: ignored in Hermes's imports by the agent overlay, and the same line drafted
   for the user's beets config** (in `deploy/beets/config.yaml`, for the user to port), so
   a manual import behaves the same way. Hermes's own track counting mirrors the list.
3. **The full release list and SACD layers first, then measurement, then evidence and
   ranking, then the album-tag retry** (section 6). Both first changes stand alone and
   fix what is wrong today. The release list: for a group of more than 25 releases the
   one that fits the files' track count or disc layout may be among those the lookup
   leaves out, so Hermes pins one that does not fit and beets skips it, for Hermes's own
   grabs as much as for browser adds. The SACD change frees a row that is stuck today:
   acquisition 93 cannot be imported as its own release by a retry (a 4-track sibling
   would be pinned) or from the review box (12 tracks against 4 files).
   Measurement does not gate the evidence step: that is built straight after, and the
   measurements tune it.
4. **The listing's edition text ranks above the files' tags.** A tagger writes the release
   id, barcode, catalogue number, label and country in one pass from one release, so the
   files' tags are one claim, not five; and when the files had no identifiers to go on,
   that release was the tagger's pick among siblings by date and its user's country and
   format preferences, which nobody verified (*Talkie Walkie*, acquisition 35, carried a
   sibling's id). The listing's edition text is coarser but describes the upload itself.
   The tags decide among what the listing leaves, and wherever it is silent. A
   disagreement is recorded on the event, so the order can be revisited from data.
5. **Evidence is matched, contradicted or unknown** (as Picard scores identifiers). A
   release that lacks a field contradicts nothing: MusicBrainz often has no barcode or
   catalogue number on the right release. The "not in MusicBrainz" note is judged against
   the release chosen (4.3).
6. **With no edition year, the original year stays the fallback,** after all edition
   evidence, as today's preference for the original pressing.
7. **A hybrid SACD's disc total is accepted as beets writes it** (disc 1 of 3): it is what
   MusicBrainz says about the disc, and correcting it would be a second backport to carry
   across beets releases for a cosmetic tag.
8. **The hard fit comes before any edition evidence.** Evidence is weighed among the
   releases that fit the files; a release the evidence names but the files do not fit (a
   rip without the bonus disc, say) is not chosen, and the event says so in those words.
   The fit is official status, track count and disc layout, and nothing else. The medium
   is not part of it: named by the listing or the torrent's title it orders the fitting
   releases ahead of the edition evidence, as today; the files' `media` tag is one of
   the files' tags (decision 4); and a CD inferred only from a log or cue sheet is
   dropped when the files are 24-bit, a measured fact against an inference. For the
   same reason 24-bit files rank CD releases last right after the medium, ahead of
   the edition text and the tags (4.3 step 2): a tagger's CD release id on a 24-bit
   download is a claim the audio contradicts. A medium the listing or the torrent's
   title names stands, CD included: an HDCD decoded to 24 bits is listed as CD, and
   MusicBrainz enters most HDCD discs as plain CD. The conflict is recorded.
9. **Albums already imported as a sibling are out of scope.** This plan changes future
   imports. Re-tagging library copies (`beet import -L` per album) is considered once the
   measurements show how many there are.
10. **Track lengths rank ahead of the fallbacks.** They are measured from the audio; the
    original year and the preferred country are guesses. After the country order the
    check would almost never run.
11. **An edition year is trusted by where it stands.** A year that ends the edition group
    (the structured form a Gazelle listing has) ranks above the files' tags, and counts
    whatever else the group holds: in `[OKNOTOK 1997 2017 2017]` the last number is the
    remaster year and the others are its title. A year found elsewhere in free text may be
    the mastering's, not the release's ("2009 Remaster" on a 2012 reissue): it ranks below
    the tags' release id, barcode and catalogue number and above their date, and counts
    only when the group holds no other such number. Either is a year only between 1900
    and the current year (`[MFSL UDSACD 2078]` holds none), and never when its digits
    are part of a catalogue number found in the group (4.3 step 3.1.1): a number such
    as `UDCD 1975` is not a year. A catalogue number MusicBrainz does not list can still
    be read as a year (`[MFSL 1975]`), which is accepted: a shape rule such as "digits
    after capitals" would drop 47 real years in the corpus (`[OKNOTOK 2017]`, `[MFSL
    Hybrid SACD 2015]`, `[US 1979]`), and a wrong year only orders the fitting
    releases, here toward the original pressings the fallback would favour anyway.
12. **Edition evidence is parsed at import,** from the candidate's title or the torrent's
    name, not read from the parse stored at search or take-over, so a parser fix reaches
    the rows already waiting (acquisition 93's stored parse predates 0.15.1).
13. **A tag is evidence only when every file that carries it agrees,** as the
    release-group guard already requires. Files without the tag do not count against it;
    a disagreement makes that evidence unknown and is recorded.

## 4. Design

### 4.1 Measurement: why each import landed where it did

- The hermes plugin is loaded in every `beet` process that lists it, including the agent's
  `beet import` subprocesses (as the fetchart backport relies on). A listener on beets'
  `import_task_choice` event writes, for the agent's job (identified by an environment
  variable the agent sets), one entry per import task (a folder can hold several):
  - the task's paths, the choice (apply, as-is or skip) and beets' recommendation: a
    match short one track is capped at "medium" and skipped at 97% as surely as at 90%,
    and the page has to say which it was;
  - the applied match's release id and distance, with the penalised fields;
  - on a skip, the best candidate's release id, distance and penalties, or "no
    candidates";
  - the raw penalties as well as the weighted ones. The pinned overlay zeroes the edition
    fields and beets' `Distance.items()` leaves a zero-weighted field out, so the weighted
    list alone cannot show that the files' tags describe a sibling (album, media,
    country, catalogue number, album id). The raw ones are in the private
    `Distance._penalties`, so the listener is pinned to the image's beets release and a
    fingerprint, as the backports are.

  The file is `<job_id>.match.json` beside the job's logs in the agent's jobs directory;
  `GET /jobs/<id>` returns it as `match`, a list. A Hermes newer than the agent finds no
  `match` and shows what it shows today.
- The listener never costs an import: it catches its own errors (an exception in a
  handler would end beets' pipeline) and writes what it has. When the fingerprint does
  not match the image's beets, it records the weighted penalties alone and says the raw
  ones are unavailable; unlike the fetchart backport, a mismatch refuses nothing.
- The event fires before beets resolves duplicates, so an "apply" can still end as a
  duplicate skip. Hermes reads `match` together with the job's outcome and the import
  log, and never reports an applied match for an import that added nothing.
- Hermes stores it on the IMPORTED and IMPORT_NEEDS_REVIEW events. The page shows "beets:
  97.8% against <release>", "skipped: best 93.4% (album, media, country) against
  <release>" or "skipped: 97.2% but 1 track missing". With several tasks the page shows
  each, skips first. The skip lines replace "quiet mode probably skipped it", and are
  the interactive re-run nobody has to do.
- The release choice records its evidence on the IMPORTING event: each piece with its
  source and whether it matched, was contradicted or was unknown; the deciding step
  ("pinned <release> by catalogue number CAPJ 084 SA", "by shape only"); how many
  releases were still tied when the evidence ran out; any disagreement between the
  listing and the files' tags, or between the audio and either ("files are 24-bit;
  the tags name a CD release", "listed as CD; files are 24-bit"); and the "not in
  MusicBrainz" note. A query over events gives the measurements in section 7.
- Step 1 records what today's choice knows (`ReleaseChoice`): the release, how it was
  chosen (`named`, `verified` by beets' count, `ranked` with no count to verify,
  `unverified` when no candidate's count was the files'), the group's release count and
  how many releases were tied with it on every key but date and id. The evidence, the
  deciding step and the disagreements join it in step 2.
- Verified when building (beets 2.14.1): `import_task_choice` is sent from the
  `user_query` stage after `task.choose_match`, quiet mode included (a test runs a real
  quiet `beet import` with the plugin loaded); `task.candidates` is sorted best first and
  `task.rec` is the recommendation after `max_rec`; `Distance._penalties` holds each
  key's unweighted penalties and `Distance.tracks` the per-track distances. The listener
  lives in `beetsplug/_hermes_match.py`, pinned by `RAW_WRITTEN_FOR` and a fingerprint of
  the `Distance` class (`tests/test_match_log.py` fails the image build on another beets).
  The agent passes the file to write in `HERMES_MATCH_LOG`; a job beets never chose for
  (refused, crashed, older) returns `match: []`. beets' import log names a duplicate
  skip `duplicate-skip <path>`, which is how Hermes tells an "apply" that ended as a
  duplicate.

### 4.2 Evidence

- **The files**, from the agent's `POST /inspect`, called for every import (today browser
  adds only):
  - the tags counted as they are now, plus `mb_albumid`, `barcode`, `catalognum`,
    `label`, `date`/`year`, `media`, `country` and `albumdisambig`;
  - per file: length, bit depth, sample rate, format, disc and track number.

  A tag is evidence only when every file that carries it agrees (decision 13).

  These are read with beets' own walk, so its `ignore` patterns apply. Nothing is written.
  When the call fails, the import waits a tick, as a browser add's does today: the same
  agent has to run the import anyway.
- **The listing** (Hermes grabs) or the torrent name (browser adds), parsed again at import
  (decision 12): `title_parser`'s remaster title and year, medium, format, encoding and
  log/cue, and the raw edition group, which the catalogue and label checks read before a
  year is taken off it. Two parser changes:
  - a year is a number between 1900 and the current year (today `[MFSL UDSACD 2078]`
    reads as the year 2078); one that ends the group counts whatever the group's title
    holds, as today (`[OKNOTOK 1997 2017 2017]` stays 2017);
  - a year elsewhere than the end of the group is kept as a weaker edition year, only
    when the group holds no other (decision 11): "2016 AP" gives 2016, "1997 Remaster
    2009 Mix" gives none.

  Gazelle listing titles carry an edition group in 550 of the 803 corpus titles, every
  one ending in a year, e.g. "Remastered 2014" or "Reprise Records 45RPM 2011": usually
  a remaster title and year, sometimes a label, rarely a catalogue number. The weaker
  year is for free-form names and album tags.
- **The download shape** recorded at submit or take-over: audio files, layout, `cd_rip`.
- **MusicBrainz:**
  - the group's releases with labels, catalogue numbers, barcodes, formats and track
    counts, browsed (`/release?release-group=<id>&inc=labels+media&limit=100`, paged by
    `offset` up to the answer's `release-count`) in place of the group lookup's release
    list. Most groups fit one request. The lookup's list stops at 25 releases (section
    1), so the browse is what lets the ranking see every release, not an optimisation;
    it is built first, with the SACD layers (section 6, step 0). A large group costs a
    request per 100 releases on the shared 1 req/s limiter, so a famous album with
    several hundred releases holds other MusicBrainz work back a few seconds; that is
    accepted, as the alternative is ranking a partial list.
  - track lengths for the few releases that reach verification, from the `recordings`
    lookup `release_beets_track_count` already makes.

### 4.3 Choosing the release

A release a human chose (`preferred_release_mbid`: named in a request, or from import
review) is used as it is, ahead of everything below. The event says so.

Every step orders the candidates and none removes one, as today: when the first choice
turns out not to fit as beets counts it, the next stands ready. The steps are sort keys
in the order given: a later step only orders releases that every earlier step left
equal, so it never overturns an earlier one.

1. **Hard fit:** official, the listed track count, disc layout (decision 8), with
   SACD-layer media left out of the count (4.4). A release whose every medium is left
   out counts no tracks and does not fit. The releases that share the best fit are the
   candidates for the steps below; the rest follow them.
2. **The medium,** from what the download says and what the audio measures:
   - When the listing or the torrent's title names it, or a log or cue sheet says CD:
     releases of that medium first, as today. A CD inferred from a log or cue sheet
     alone is dropped when the files are 24-bit.
   - 24-bit files at any sample rate are not a CD: releases in the CD family rank last.
     The family is MusicBrainz's CD formats (CD, Enhanced CD, Copy Control CD, CD-R,
     8cm CD, SHM-CD, Blu-spec CD, HQCD and the rest), taken from MusicBrainz's format
     list when building. Not HDCD, which decodes to more than 16 bits, and not an SACD
     or a hybrid counted as its CD layer, since an SACD rip is 24-bit or DSD. The rule
     applies only when no medium was named: a named medium has already decided, vinyl
     (where a 24-bit rip is usual) and CD alike (a decoded HDCD, which MusicBrainz
     mostly enters as plain CD), and a named CD against 24-bit files is recorded.
     This rule is measured, so it stands ahead of the edition text and the files' tags
     (decision 8), and it is the part that decides most often.
3. **Edition evidence, strongest first.** Against each release a piece of evidence is
   matched, contradicted (the release has the field and it differs) or unknown (the
   release lacks it; MusicBrainz's literal `[none]` catalogue number counts as lacking).
   A step puts the releases that match first; when none does, it changes nothing and is
   recorded.
   1. **The edition text a person wrote:** the listing's edition group, the torrent
      name's, or the group 4.5 removed.
      1. A catalogue number in it (rare). The text is not parsed for one: each
         candidate release's catalogue numbers are looked for in the raw group,
         compared as in 3.2.3.
      2. A label in it, together with the year. Likewise not parsed: each candidate
         release's label names are looked for in it (normalised as titles are, whole
         words), so no label is invented from "45RPM" or "Remaster". Only labels of
         this group's releases are looked for, which keeps the risk small; MusicBrainz's
         special labels (`[no label]` and the like) are never looked for. A label whose
         name is also an edition word matches as a label: "Legacy Edition 2008" puts
         releases on Legacy first, which is usually right, as Legacy Edition is that
         label's reissue line.
      3. A year that ends the group, against the release date: the same year matches, a
         release with no date is unknown. Digits that are part of a catalogue number
         found in 3.1.1 are not a year (decision 11).
   2. **The files' tags,** among what the text left. They are one claim (decision 4);
      the order is by how exactly each names a release.
      1. `mb_albumid`, when it is a release in this group. A release outside the group
         stays ignored, as the 0.10.10 overlay ignores it.
      2. Barcode, digits only, leading zeros dropped (UPC and EAN compared alike).
      3. Catalogue number, compared case-insensitively without spaces, hyphens, dots or
         slashes; exact after that, no near misses (siblings differ by a character). A
         differing label tag does not undo a catalogue match.
      4. A year found elsewhere in the edition text (decision 11). It stands here, not
         among the tags' own evidence, because this is how far it is trusted.
      5. The label tag together with the year.
      6. The date tag when it differs from the original year: the full date ahead of the
         year alone.
      7. The `media` tag, against the release's formats by MusicBrainz's own names,
         which taggers write.
      8. The country tag.

      When the tags name a release the edition text ruled out, the text is followed and
      the event records both.
   3. **Resolution,** from the audio itself (24-bit against CD is decided in step 2):
      - 24-bit files at 88.2 kHz or more rank a release whose disambiguation or format
        names that resolution first (e.g. "96kHz/24bit" on a digital release).
        MusicBrainz seldom records it, so this usually leaves the candidates as they
        were.
      - DSD files (DSF or DFF, by the format the agent reports) rank SACD releases
        first. A PCM conversion of one is not recognised as such and falls under the
        24-bit rule.
4. **Verification and lengths.** The up to `VERIFY_RELEASES` (4) best candidates, ordered
   through step 5 so the lookups go to the likeliest, are looked up as today.
   - A candidate whose count as beets makes it (pregap tracks in, SACD layers out) is
     not the files' goes behind the others. This is step 1's track count, checked late
     because it costs a lookup, not a later key overturning an earlier one: a release
     that fails it never fitted.
   - Among those that are equal on steps 2 and 3, the files' lengths order them, track
     by track against the release's, ahead of the fallbacks (decision 10).
   - Files map to tracks by their disc and track tags when those give each track of the
     release exactly one file; else by path order within the download's layout; when
     neither gives the release's count per disc, the lengths are not compared and the
     event says so.
   - A track MusicBrainz has no length for is not compared; a release with lengths for
     fewer than half its tracks is unknown and keeps its place.
   - The smallest total difference ranks first, and a candidate with any track outside
     beets' `track_length_grace` (10 s, where its penalty begins) ranks behind every
     candidate within it. Nothing is dropped: masterings differ by seconds, so the order
     does the work, and beets still refuses what does not fit.
5. **Fallbacks, as today:** the original year (the listing's, else the album's first
   release year), the preferred-country order, a plain release over a disambiguated
   one. Then the earlier release date, a release with no date last (an undated entry
   is usually an incomplete one), and the release id, so that the order MusicBrainz
   happens to list releases in never decides.
6. **Result:** one release id, as now. The IMPORTING event carries what 4.1 lists; the
   number of releases still tied is counted before the fallbacks. The "not in
   MusicBrainz" note is judged against the release chosen: it is written when a piece
   of evidence matched no fitting release and the chosen release contradicts it (its
   catalogue number is X, the files say Y). It reads "no release has catalogue number
   Y; imported as <release>", and links the group's MusicBrainz page for the Harmony
   step. Evidence the chosen release cannot confirm (a field it lacks) is listed as
   unknown and raises no note. When a release does carry the evidence but does not fit
   the files, the note reads "the release with catalogue number Y does not fit the
   files (12 tracks, 4 files); imported as <release>" instead.

The cost per import is the browse (one request for most groups) plus the up to four
lookups made today, at 1 req/s, so a few seconds.

- Built in 0.16.0 (step 2). The importer browses the group's releases with
  `inc=labels+media` for every import (`MusicBrainzClient.group_releases`, one request for
  most groups) and looks the few best up with `release_tracks` (beets' count and the
  lengths in one request). The CD family is MusicBrainz's own format list
  (`po/attributes.pot` in musicbrainz-server, read 2026-12-14; `musicbrainz.CD_FAMILY`),
  which also showed "SHM-SACD (multichannel)", added to `IGNORED_MEDIA` with the other
  SACD layers. `/inspect` failing waits a tick; a path the agent cannot see goes to review
  as the import's 404 does. The IMPORTING event's `release_choice` carries the evidence
  with its result against the chosen release, `decided_by` (the step that put it ahead
  of the runner-up, "track lengths", or "the track count as beets makes it" when those
  ranked ahead did not fit), `tied` (equal through the evidence), the length comparison,
  the conflicts and disagreements; each "not in MusicBrainz" note is its own event with
  the group's page. A release a human named records only that.

### 4.4 SACD layers

MusicBrainz lists a hybrid SACD as separate media: "Hybrid SACD (CD layer)", "Hybrid SACD
(SACD layer, 2 channels)" and "Hybrid SACD (SACD layer, multichannel)", each with the full
track list. An older entry may have one undivided "Hybrid SACD (SACD layer)" medium
holding both mixes (the 2004 Columbia *Head Hunters*: a 4-track CD layer and an 8-track
SACD layer). A pure SACD may carry "SACD (2 channels)" beside "SACD (multichannel)". A
rip holds one of them.

- **Overlay:** both overlays (pinned and safety) set `match.ignored_media` to the SACD-layer
  formats, the undivided one included, and the pure multichannel format. beets compares
  the format names exactly, so the list is spelled as MusicBrainz spells them (checked
  2026-12-13: the hybrid names against the *Head Hunters* group, "SACD (2 channels)"
  and "SACD (multichannel)" by a search for releases carrying each). A hybrid then
  counts as its CD layer, a pure SACD as its stereo layer, and the 4-file rip fits its
  4-track release. The tracks are the same on every layer, so tagging against one layer
  is correct whichever was ripped.
- **The disc total is not fixed by this, and is accepted** (decision 7). beets 2.14.1
  takes `mediums` from the release's full media list, before the filter, so the import
  is tagged disc 1 of 3, and an unpinned import (safety overlay, full weights) still
  pays the `mediums` penalty. The pinned overlay already zeroes that weight. The plugin
  test asserts the tag as written; how Navidrome shows a lone disc 1 of 3 is to check on
  the first such import.
- **Hermes:** track counting and layout use the same list, so ranking and beets agree. The
  medium mappings for CD and for SACD (today both name `"SACD"` and `"Hybrid SACD"`
  exactly) match the layer names by prefix, so a logged rip of the CD layer still
  matches "Hybrid SACD (CD layer)".
- **A release with every medium ignored** (entered as an SACD layer alone, say) has no
  tracks to beets, which finds no candidate and skips. Hermes counts it as zero, so it
  never fits (4.3), and the review box refuses it with that reason.
- **Disc numbers are not renumbered either.** beets numbers a disc by its medium's
  position, so a two-disc hybrid set entered layer by layer comes out as discs 1 and 3
  of 4. Checked when building step 0 (2026-12-13): 4 of 8 multi-disc hybrids sampled
  from MusicBrainz interleave their layers that way. Such a release (any counted medium
  not at positions 1..n, a single disc behind its SACD layer included) ranks behind a
  sibling that fits and is numbered 1..n, and when it is still the one chosen, the
  import goes to review naming the disc numbers beets would write. Before step 0 it
  never fitted and beets skipped it, so nothing that imported before stops importing.
- **The overlay's list replaces the user's,** as any list given with `beet -c` does. The
  config draft has none today; if the user adds entries of their own, Hermes's imports
  would not see them, so the draft says to tell Hermes's list too.
- **Images:** a Hermes with the new counting against an agent without the overlay pins a
  hybrid that beets still counts in full; beets skips it to review, so the order of the
  roll does not matter for safety, but the beets image goes first.
- **beets config:** the same `ignored_media` list drafted in `deploy/beets/config.yaml` for
  the user to port, for manual imports.
- **Similar cases to check when building:** DualDisc (CD and DVD sides) and CD+DVD sets
  whose video disc carries the album again.

### 4.5 Identification: the album-tag retry

Identification today tries the album tag as written, then the torrent's name as parsed.
After both have failed, and in this order:

1. the album tag with one trailing `(…)`, `[…]` or `{…}` group removed: `Head Hunters
   (2016 AP)` becomes `Head Hunters`;
2. the name's parsed album with one trailing `(…)` group removed. The parser peels
   `[…]` and `{…}` groups from a name already (0.15.1 added braces), but of
   parentheses only a bare year, so `Artist - Head Hunters (2016 AP) [FLAC]` keeps
   "(2016 AP)" in its album today.

Groups that name a different recording, per the existing `matching._VARIANT` words
(live, instrumentals, a cappella, karaoke, remix, demo), are never removed; nor is a
group that numbers a volume or part ("Vol. 2", "Part II"), which `_VARIANT` does not
cover. The removed text is then edition text for 4.3 (here "2016 AP": the year 2016, as
a year found elsewhere than the end; "AP" names no label MusicBrainz knows by that
string, and is not needed).

Built in 0.16.2 (`identify.peel_group`): a group that is only a number ("(II)", "(2)")
is kept too, as the album's own name; a bare year is removed. The removed text is used
only when the name's parse has no edition group of its own, and the event names where it
came from ("a year in the album tag").

### 4.6 Not planned

- **Several `--search-id`s for beets to choose among.** With the edition weights at zero,
  beets would choose by lengths alone and break ties arbitrarily, so Hermes's choice is the
  better one. Revisit only if measurement shows length-only ties going wrong.
- **Restoring edition weights for a pinned import.** They only ever cost a pinned release;
  the evidence now chooses the release instead.
- **A weighted score over the evidence,** as Picard computes one. Picard chooses the album
  and the edition together from a text search; Hermes knows the group and has a hard
  fit, and an ordered choice can say which evidence decided, which the measurement needs.
- **Reading the tracker's listing page** (`info_url`) for its edition fields. That is
  tracker-specific scraping, and the title already carries most of it.
- **Re-tagging albums already in the library** (decision 9).
- **Writing to MusicBrainz.** Adding a missing edition stays the user's Harmony step.

## 5. Safety

- **Nothing in 4.3 relaxes what beets checks.** Every import still has to match artist,
  titles, lengths and positions as a strong match, with no track missing or left over.
  Only the choice of which release beets is shown changes.
- **The release-group guard (0.11.0) is unchanged:** files whose group tags all name
  another album are refused before beets runs.
- **The album-tag retry does not strip a variant group or a volume or part number,** so
  "Album (Live)" does not resolve to the studio album by that route. The word list is
  not complete; what it misses meets beets' check of every track's title and length
  against the pinned release, which skips a different album to review.
- **The agent's new reads are reads.** The listener only writes a file in the agent's jobs
  directory, never to the library or the download, and cannot fail an import (4.1).

## 6. Build order

0. **The full release list and SACD layers** (4.2's browse, 4.4): the group's releases
   browsed and paged in place of the lookup's 25, used by today's ranking with one key
   added at the end (release date, then id: the browse lists releases in another order
   than the lookup, and ties fell to list order);
   `ignored_media` in both overlays, the same list in Hermes's track counting (ranking,
   the verified count and the review box's check) and in the beets config draft. No
   agent route, config key or migration, so a patch version; both images roll, beets
   first. Then acquisition 93 is imported from the review box as
   `4908b149`: the box looks a release up by id, so the 25-release list does not matter
   to it. **The row must not be retried, before step 0 or after it:** since 0.15.1 a
   plain retry identifies the album from the torrent's name, pins a sibling and takes
   the box away. Step 0 does not change that: the row's stored parse has no edition
   year, so the ranking falls back to 1973 and an original pressing. A retry chooses
   the 2016 release only from step 2 (parse at import, the edition year).
1. **Measurement** (4.1): agent listener and job field, Hermes events and page. A new job
   response field an older Hermes ignores and a newer one does without, so no `AGENT_API`
   change, and no route, config key or migration: a patch version. Both images roll.
2. **Evidence and choice** (4.2–4.3), built straight after step 1: `/inspect` extended
   and called for every import, the parse at import and the two parser
   changes, edition ranking, length check and the "not in MusicBrainz" note.
   `AGENT_API` 4, since Hermes then requires the new `/inspect` fields; a minor version,
   as the last `AGENT_API` change was (0.11.0). Both images roll.
3. **Album-tag retry** (4.5). Patch version.

## 7. Tests and acceptance

- **Cases rebuilt as fixtures** from public MusicBrainz data and the agent's answers:
  - *Head Hunters*: picks `4908b149` (Analogue Productions, CAPJ 084 SA, 2016) from
    "{2016 AP}" in the name, "(2016 AP)" in the album tag and "(2016 AP)" in the name,
    and fits 4 files with the SACD layers ignored. The year alone decides: the group
    has one 2016 release. The fixture carries all 34 releases, and a row whose stored
    parse is empty (as acquisition 93's is) still gets there.
  - *Anthology: 25 Years* and *Talkie Walkie*: unchanged outcomes.
  - *Silent Alarm*: pregap still counted.
  - A WEB 24/96 rip: picks the 96kHz/24bit digital release.
  - A catalogue-number match among same-year siblings.
  - An edition year no release has: closest release and the note.
  - A catalogue number tag where the right release has none in MusicBrainz: no note.
  - Files tagged with a sibling's release id under a listing that names another year:
    the listing is followed and the disagreement recorded.
  - A 24-bit/44.1 kHz WEB rip among CD and digital siblings: a digital release, also
    when the files carry a CD release's id or catalogue number (the tags lose to the
    audio, and the disagreement is recorded); an SHM-CD or Blu-spec CD sibling ranks
    last like a CD.
  - A catalogue number tag naming the 2-disc edition under a 1-disc download: a release
    that fits, and the "does not fit the files" note.
  - A label found in edition text by a release's label name, and none found in
    "Remastered 2014"; "Legacy Edition 2008" ranks Legacy releases first; a release
    on `[no label]` matches no edition text.
  - The medium: a 24-bit rip with a cue sheet is not ranked as a CD; a `media` tag
    naming a sibling's format does not outrank the listing's year; a listing that says
    CD over 24-bit files (a decoded HDCD) keeps CD releases first and records it.
  - Ties: an undated release ranks after a dated one; two releases equal on every
    key come out in the same order whichever way the release list is ordered.
  - The year: `[MFSL UDSACD 2078]` gives no year and its catalogue number is found;
    `[OKNOTOK 1997 2017 2017]` still gives 2017; a group with two years and neither at
    the end gives none; "2009 Remaster" does not outrank a barcode tag, and "Remastered
    2009" does; a group ending in a release's catalogue number `UDCD 1975` gives no
    year; `[MFSL Hybrid SACD 2015]` and `[US 1979]` still give their years.
  - The tags: barcode with and without leading zeros; label tag with year; the full date
    ahead of the year; country; two files naming different barcodes is unknown and
    recorded; a `[none]` catalogue number contradicts nothing.
  - Lengths: two masterings a few seconds apart, the closer chosen ahead of the
    preferred country; files mapped by tags, by path order, and neither (not
    compared); a release with lengths for under half its tracks keeps its place.
  - The first choice failing the count as beets makes it: the next candidate is pinned.
  - The release list (step 0): a group of more than 25 releases whose only fitting
    release is past the 25th is pinned to it; a group of more than 100 is paged.
  - DSD files rank the SACD release first; HDCD is not ranked last for 24-bit files.
  - A pure SACD entered as stereo and multichannel media counts as the stereo one; a
    release with every medium ignored does not fit, and the review box says why.
  - The review box accepts `4908b149` for 4 files once the layers are ignored.
  - The retry (4.5): a variant group and a volume group are not removed; the tag and
    the name as written are tried before either stripped form.
  - An applied match that ended as a duplicate skip is not reported as applied; an
    agent answer with no `match` shows today's page.
  - Every earlier fixture lands on the same album as before the change (the release
    may differ among ties, which step 0's last key now orders).
- **beets plugin tests, against real beets scoring:**
  - `ignored_media` turns a 12-track hybrid SACD into a strong 4-track match, and the
    4+8 undivided form likewise; the disc total written is the one decided in 4.4.
  - The listener reports the distance and penalties of an applied and of a skipped
    match, the raw penalty of a zero-weighted field, one entry per task, and a skip
    made by a missing track at a strong distance.
  - A listener that raises does not fail the import; with a foreign fingerprint it
    writes the weighted penalties alone.
  - A logged rip of a hybrid's CD layer matches "Hybrid SACD (CD layer)".
- **Acceptance, from the measurement (step 1) over the imports in production that
  follow, without holding step 2 back:**
  - No quiet skip without a recorded best distance and penalties.
  - The share of pinned imports decided by edition evidence rather than shape alone, how
    many releases were tied when it ran out, each disagreement between listing and tags,
    and each "not in MusicBrainz" note, visible from events.
  - How often the raw penalties show tags describing a sibling of the release applied.
  - *Head Hunters* (acquisition 93) imported as the 2016 Analogue Productions release:
    from the review box after step 0, and chosen unaided by the fixture after step 2.

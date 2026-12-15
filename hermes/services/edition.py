"""Which edition the files are: the evidence and the ranking keys it adds (pure).

docs/matching-plan.md 4.2-4.3. The importer ranks a group's releases by sort keys: the
hard fit (official, track count, disc layout), then the medium (`medium_keys`), then the
edition evidence (`evidence_keys`), then the files' lengths (checked on the few best,
in the importer), then the fallbacks (original year, country, plain, date, id). Every key
only orders the releases; none removes one. A piece of evidence is matched, contradicted
(the release has the field and it differs) or unknown (the release lacks it) against each
release, and a step puts the releases that match it first: when none does, it changes
nothing and is recorded.

Sources, strongest first:

- the edition text a person wrote: the listing's edition group, or the torrent name's
  (catalogue numbers and labels are looked for in it, never parsed out of it; the year that
  ends it);
- the files' tags, one claim (decision 4), each field evidence only when every file that
  carries it agrees (decision 13): release id, barcode, catalogue number, then a year
  found elsewhere in the edition text, then label with year, date, media and country;
- the audio: 24-bit files are not a CD (`medium_keys`); 24-bit files at 88.2 kHz or more
  favour a release that names the resolution; DSD files favour an SACD release.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from hermes.integrations.beets import FileTags
from hermes.integrations.musicbrainz import CD_FAMILY, ReleaseRef
from hermes.services.text import normalize
from hermes.services.title_parser import (
    ParsedTitle,
    edition_years,
    is_year,
    stated_sample_rate,
)

MATCHED, CONTRADICTED, UNKNOWN = "matched", "contradicted", "unknown"

# The edition keys in the order they rank, each with what the event calls it. The medium
# keys come first (step 2 of the plan), then the edition evidence (step 3).
MEDIUM_STEPS = (
    ("medium", "the medium the {source} names"),
    ("not_cd", "24-bit files (CD releases last)"),
)
EVIDENCE_STEPS = (
    ("text_catalognum", "catalogue number in the {source}"),
    ("text_label", "label in the {source}"),
    ("text_year", "edition year in the {source}"),
    ("tag_release", "the files' release id"),
    ("tag_barcode", "the files' barcode"),
    ("tag_catalognum", "the files' catalogue number"),
    ("loose_year", "a year in the {source}"),
    ("tag_label", "the files' label"),
    ("tag_date", "the files' date"),
    ("tag_media", "the files' media"),
    ("tag_country", "the files' country"),
    ("resolution", "the files' resolution"),
    ("dsd", "DSD files"),
)
_DSD_FORMATS = {"DSF", "DFF", "DSD"}
_SACD_PREFIXES = ("SACD", "Hybrid SACD", "SHM-SACD")
_CATALOGUE_CHARS = re.compile(r"[\s\-./]")


def catalogue_form(value: str) -> str:
    """Compared case-insensitively, without spaces, hyphens, dots or slashes."""
    return _CATALOGUE_CHARS.sub("", value).casefold()


def barcode_form(value: str) -> str:
    """Digits only, leading zeros dropped: a UPC and its EAN compare alike."""
    return re.sub(r"\D", "", value).lstrip("0")


# The title parser's media names against MusicBrainz medium formats. A format matches a
# name exactly or as that name with a parenthesised layer: "Hybrid SACD (CD layer)" is a
# "Hybrid SACD", "SACD (2 channels)" an "SACD" (the other layers are not counted; see
# musicbrainz.IGNORED_MEDIA).
MEDIA_FORMATS = {
    "CD": (*sorted(CD_FAMILY), "HDCD", "SACD", "Hybrid SACD", "SHM-SACD"),
    "WEB": ("Digital Media",),
    "Vinyl": ('12" Vinyl', '7" Vinyl', '10" Vinyl', "Vinyl"),
    "SACD": ("SACD", "Hybrid SACD", "SHM-SACD"),
    "DVD": ("DVD", "DVD-Audio", "DVD-Video"),
    "Blu-Ray": ("Blu-ray",),
}
# A media tag in the parser's words ("WEB", "Vinyl"; any case, also "Digital") stands for
# the formats above; any other value is a MusicBrainz format name itself.
_MEDIA_ALIASES = {"DIGITAL": "WEB", "DIGITAL MEDIA": "WEB"}


def media_tag_formats(value: str) -> tuple[str, ...]:
    """The MusicBrainz formats a media tag names."""
    key = value.strip().upper()
    key = _MEDIA_ALIASES.get(key, key)
    for name, formats in MEDIA_FORMATS.items():
        if name.upper() == key:
            return formats
    return (value.strip(),)


# Words a label's name carries on some releases and not others ("Higher Hell Records" and
# "HigherHell"): dropped at the end, before comparing without spaces.
_LABEL_SUFFIX = re.compile(r"(?: (?:records|recordings|ltd|inc|llc|gmbh))+$")


def label_form(value: str) -> str:
    """A label compared without case, punctuation, spaces or a "Records" ending."""
    return _LABEL_SUFFIX.sub("", normalize(value)).replace(" ", "")


def format_is(fmt: str, names: Sequence[str]) -> bool:
    """A format named exactly, or as that name with a parenthesised layer ("Hybrid SACD
    (CD layer)" is a "Hybrid SACD")."""
    return any(fmt == name or fmt.startswith(f"{name} (") for name in names)


def _year(date: str | None) -> int | None:
    return int(date[:4]) if date and date[:4].isdigit() else None


@dataclass
class Audio:
    """What the files measure, from the agent's ``/inspect``."""

    files: int = 0
    bitdepth: int | None = None  # when every file says the same
    samplerate: int | None = None  # Hz, when every file says the same
    formats: set[str] = field(default_factory=set)

    @property
    def is_24bit(self) -> bool:
        return bool(self.bitdepth and self.bitdepth >= 24)

    @property
    def is_dsd(self) -> bool:
        return bool(self.formats) and self.formats <= _DSD_FORMATS

    @classmethod
    def of(cls, tags: FileTags | None) -> Audio:
        if tags is None or not tags.audio:
            return cls(files=tags.files if tags else 0)
        depths = {a.bitdepth for a in tags.audio if a.bitdepth}
        rates = {a.samplerate for a in tags.audio if a.samplerate}
        return cls(
            files=len(tags.audio),
            bitdepth=depths.pop() if len(depths) == 1 else None,
            samplerate=rates.pop() if len(rates) == 1 else None,
            formats={a.format for a in tags.audio if a.format},
        )


@dataclass
class Evidence:
    """Everything known about the files' edition when the import starts."""

    source: str = "listing"  # "listing" (a Hermes grab) or "torrent name" (a browser add)
    group: str | None = None  # the edition group as written
    group_source: str | None = None  # where the group came from, when not ``source``
    text_year: int | None = None  # the year that ends the group
    loose_year: int | None = None  # a year elsewhere in it, the only one
    named_media: str | None = None  # the listing's or title's medium ("CD", "WEB", ...)
    cd_rip: bool = False  # a log or cue sheet came with the files
    tags: dict[str, str] = field(default_factory=dict)  # the agreed edition tags
    disagreeing: dict[str, list[str]] = field(default_factory=dict)  # tags the files dispute
    audio: Audio = field(default_factory=Audio)
    files: list[Any] = field(default_factory=list)  # FileAudio, for the length check
    original_year: int | None = None  # the album's first year: the fallback

    @classmethod
    def gather(
        cls,
        parsed: ParsedTitle | None,
        tags: FileTags | None,
        *,
        source: str,
        cd_rip: bool,
        original_year: int | None,
    ) -> Evidence:
        agreed: dict[str, str] = {}
        disagreeing: dict[str, list[str]] = {}
        for name, counts in (tags.tags if tags else {}).items():
            values = [v for v in counts if v]
            if len(values) == 1:
                agreed[name] = values[0]
            elif values:
                disagreeing[name] = sorted(values)
        return cls(
            source=source,
            group=parsed.edition_group if parsed else None,
            text_year=parsed.remaster_year if parsed else None,
            loose_year=parsed.edition_year_loose if parsed else None,
            named_media=parsed.media if parsed else None,
            cd_rip=cd_rip,
            tags=agreed,
            disagreeing=disagreeing,
            audio=Audio.of(tags),
            files=list(tags.audio) if tags else [],
            original_year=original_year,
        )

    def with_edition(self, text: str, source: str) -> Evidence:
        """The edition text the album-tag retry removed (plan 4.5), for evidence with none
        of its own: "2016 AP" from "Head Hunters (2016 AP)"."""
        if self.group:
            return self
        _, year, loose = edition_years(text)
        self.group, self.group_source = text, source
        self.text_year, self.loose_year = year, loose
        return self

    def label(self, step: str) -> str:
        """What the event calls a step: the edition text's own source for its steps."""
        text_step = step.startswith("text_") or step == "loose_year"
        return step_label(step, (self.group_source or self.source) if text_step else self.source)

    # -- the medium (step 2) -------------------------------------------------------------
    @property
    def medium(self) -> str | None:
        """The medium releases are ordered by: named by the listing or title, else a CD
        from a log or cue sheet, which 24-bit files rule out."""
        if self.named_media:
            return self.named_media
        if self.cd_rip and not self.audio.is_24bit:
            return "CD"
        return None

    @property
    def cd_last(self) -> bool:
        """24-bit files and no medium named: CD releases rank last."""
        return self.audio.is_24bit and not self.named_media

    def conflicts(self) -> list[str]:
        """What the audio says against the listing or the tags (recorded, not ranked)."""
        said = []
        if self.audio.is_24bit and self.named_media == "CD":
            said.append(f"listed as CD; files are {self.audio.bitdepth}-bit")
        elif self.audio.is_24bit and self.cd_rip and not self.named_media:
            said.append(f"a log or cue sheet says CD; files are {self.audio.bitdepth}-bit")
        if self.audio.is_24bit and self.tags.get("media") in CD_FAMILY:
            said.append(
                f"files are {self.audio.bitdepth}-bit; the tags name a {self.tags['media']}"
            )
        for name, values in sorted(self.disagreeing.items()):
            said.append(f"the files disagree on {name} ({', '.join(values[:3])})")
        return said

    # -- the edition text (step 3.1) -----------------------------------------------------
    def text_catalognums(self, releases: Sequence[ReleaseRef]) -> set[str]:
        """The group's catalogue numbers found in the edition text (compared as forms)."""
        if not self.group:
            return set()
        text = catalogue_form(self.group)
        found = set()
        for r in releases:
            for c in r.catalognums:
                form = catalogue_form(c)
                if len(form) >= 3 and any(ch.isdigit() for ch in form) and form in text:
                    found.add(form)
        return found

    def years(self, releases: Sequence[ReleaseRef]) -> tuple[int | None, int | None]:
        """(the year ending the text, a loose year), less any whose digits belong to a
        catalogue number found in the text ("UDCD 1975" is not a year)."""
        found = self.text_catalognums(releases)

        def keep(year: int | None) -> int | None:
            if year is None or not is_year(year):
                return None
            return None if any(str(year) in form for form in found) else year

        return keep(self.text_year), keep(self.loose_year)


def _labels_in(text: str, release: ReleaseRef) -> bool:
    words = f" {normalize(text)} "
    return any((name := normalize(label)) and f" {name} " in words for label in release.labels)


def _year_against(year: int | None, release: ReleaseRef) -> str:
    if year is None:
        return UNKNOWN
    released = _year(release.date)
    if released is None:
        return UNKNOWN
    return MATCHED if released == year else CONTRADICTED


def results(ev: Evidence, release: ReleaseRef, releases: Sequence[ReleaseRef]) -> dict[str, str]:
    """Each edition step against one release: matched, contradicted or unknown. A step with
    nothing to go on is left out."""
    out: dict[str, str] = {}
    text_year, loose_year = ev.years(releases)
    if ev.group:
        found = ev.text_catalognums(releases)
        if found:
            forms = {catalogue_form(c) for c in release.catalognums}
            out["text_catalognum"] = (
                MATCHED if forms & found else CONTRADICTED if forms else UNKNOWN
            )
        labelled = [r for r in releases if _labels_in(ev.group, r)]
        if labelled:
            if not release.labels:
                out["text_label"] = UNKNOWN
            elif release in labelled and _year_against(text_year, release) != CONTRADICTED:
                out["text_label"] = MATCHED
            else:
                out["text_label"] = CONTRADICTED
        if text_year is not None:
            out["text_year"] = _year_against(text_year, release)
    tags = ev.tags
    ids = {str(r.id) for r in releases}
    if tags.get("mb_albumid") in ids:
        out["tag_release"] = MATCHED if tags["mb_albumid"] == str(release.id) else CONTRADICTED
    if tags.get("barcode") and barcode_form(tags["barcode"]):
        if not release.barcode or not barcode_form(release.barcode):
            out["tag_barcode"] = UNKNOWN
        else:
            same = barcode_form(release.barcode) == barcode_form(tags["barcode"])
            out["tag_barcode"] = MATCHED if same else CONTRADICTED
    if tags.get("catalognum") and catalogue_form(tags["catalognum"]):
        forms = {catalogue_form(c) for c in release.catalognums}
        if not forms:
            out["tag_catalognum"] = UNKNOWN
        else:
            same = catalogue_form(tags["catalognum"]) in forms
            out["tag_catalognum"] = MATCHED if same else CONTRADICTED
    if loose_year is not None:
        out["loose_year"] = _year_against(loose_year, release)
    tag_year = int(tags["year"]) if tags.get("year", "").isdigit() else None
    if tags.get("label"):
        if not release.labels:
            out["tag_label"] = UNKNOWN
        else:
            named = label_form(tags["label"]) in {label_form(x) for x in release.labels}
            year_ok = _year_against(tag_year, release) != CONTRADICTED
            out["tag_label"] = MATCHED if named and year_ok else CONTRADICTED
    original = tags.get("original_year")
    if tag_year is not None and str(tag_year) != original and tag_year != ev.original_year:
        out["tag_date"] = _year_against(tag_year, release)
    if tags.get("media"):
        if not release.formats:
            out["tag_media"] = UNKNOWN
        else:
            wanted = media_tag_formats(tags["media"])
            same = any(format_is(f, wanted) for f in release.formats)
            out["tag_media"] = MATCHED if same else CONTRADICTED
    if tags.get("country"):
        if not release.country:
            out["tag_country"] = UNKNOWN
        else:
            out["tag_country"] = MATCHED if release.country == tags["country"] else CONTRADICTED
    audio = ev.audio
    if audio.is_24bit and audio.samplerate and audio.samplerate >= 88200:
        stated = stated_sample_rate(release.disambiguation)
        khz = audio.samplerate // 1000
        out["resolution"] = (
            UNKNOWN if stated is None else MATCHED if stated == khz else CONTRADICTED
        )
    if audio.is_dsd:
        if not release.formats:
            out["dsd"] = UNKNOWN
        else:
            sacd = any(format_is(f, _SACD_PREFIXES) for f in release.formats)
            out["dsd"] = MATCHED if sacd else CONTRADICTED
    return out


def tag_date_detail(ev: Evidence, release: ReleaseRef) -> int:
    """The date tag ranks the full date ahead of the year alone: 0 full, 1 year, 2 other."""
    tags = ev.tags
    year = tags.get("year", "")
    if not year.isdigit() or not release.date:
        return 2
    month, day = tags.get("month", ""), tags.get("day", "")
    full = f"{int(year):04d}-{int(month):02d}-{int(day):02d}" if month and day else None
    if full and release.date == full:
        return 0
    return 1 if release.date[:4] == f"{int(year):04d}" else 2


def medium_keys(
    ev: Evidence, release: ReleaseRef, wanted_formats: Sequence[str]
) -> tuple[int, int]:
    """Step 2: releases of the named (or log-inferred) medium first; with 24-bit files and
    no medium named, CD releases last."""
    formats = release.formats
    medium_ok = (
        0
        if not wanted_formats or not formats or any(format_is(f, wanted_formats) for f in formats)
        else 1
    )
    cd_last = 1 if ev.cd_last and formats and all(f in CD_FAMILY for f in formats) else 0
    return medium_ok, cd_last


def evidence_keys(
    ev: Evidence, release: ReleaseRef, releases: Sequence[ReleaseRef]
) -> tuple[int, ...]:
    """Step 3: one key per edition step, 0 when the release matches it."""
    said = results(ev, release, releases)
    keys = []
    for name, _ in EVIDENCE_STEPS:
        if name == "tag_date" and said.get(name) == MATCHED:
            keys.append(tag_date_detail(ev, release))
        elif name == "tag_date":
            keys.append(2)
        else:
            keys.append(0 if said.get(name) == MATCHED else 1)
    return tuple(keys)


def step_label(name: str, source: str) -> str:
    for step, label in (*MEDIUM_STEPS, *EVIDENCE_STEPS):
        if step == name:
            return label.format(source=source)
    return name.replace("_", " ")


# What a step's evidence is, for the event and the note: (field as said, value).
def evidence_values(ev: Evidence, releases: Sequence[ReleaseRef]) -> dict[str, tuple[str, str]]:
    text_year, loose_year = ev.years(releases)
    out: dict[str, tuple[str, str]] = {}
    if ev.group:
        found = ev.text_catalognums(releases)
        if found:
            out["text_catalognum"] = ("catalogue number", ev.group)
        if any(_labels_in(ev.group, r) for r in releases):
            out["text_label"] = ("label", ev.group)
    if text_year is not None:
        out["text_year"] = ("year", str(text_year))
    if loose_year is not None:
        out["loose_year"] = ("year", str(loose_year))
    for name, key in (
        ("tag_release", "mb_albumid"),
        ("tag_barcode", "barcode"),
        ("tag_catalognum", "catalognum"),
        ("tag_label", "label"),
        ("tag_media", "media"),
        ("tag_country", "country"),
    ):
        if ev.tags.get(key):
            out[name] = (
                {
                    "mb_albumid": "release id",
                    "catalognum": "catalogue number",
                }.get(key, key),
                ev.tags[key],
            )
    if ev.tags.get("year"):
        out["tag_date"] = ("date", ev.tags["year"])
    audio = ev.audio
    if audio.is_24bit and audio.samplerate and audio.samplerate >= 88200:
        out["resolution"] = ("resolution", f"{audio.bitdepth}/{audio.samplerate // 1000}")
    return out


def describe_evidence(
    ev: Evidence, chosen: ReleaseRef, releases: Sequence[ReleaseRef]
) -> list[dict[str, Any]]:
    """Each piece of evidence with its source, value and result against the chosen release."""
    said = results(ev, chosen, releases)
    values = evidence_values(ev, releases)
    return [
        {
            "step": name,
            "evidence": ev.label(name),
            "value": values.get(name, ("", ""))[1] or None,
            "result": result,
        }
        for name, result in said.items()
    ]


def notes(
    ev: Evidence,
    chosen: ReleaseRef,
    releases: Sequence[ReleaseRef],
    fitting: Sequence[ReleaseRef],
    files: int | None,
    label: str,
) -> list[str]:
    """The "not in MusicBrainz" notes, judged against the release chosen: evidence no
    fitting release matched that the chosen one contradicts, or that only a release the
    files do not fit carries. Evidence the chosen release cannot confirm raises none."""
    out = []
    values = evidence_values(ev, releases)
    against_chosen = results(ev, chosen, releases)
    for name, (what, value) in values.items():
        if name in ("text_catalognum", "text_label", "tag_release"):
            continue  # looked up among the group's own values: there is nothing missing
        if any(results(ev, r, releases).get(name) == MATCHED for r in fitting):
            continue
        carrier = next((r for r in releases if results(ev, r, releases).get(name) == MATCHED), None)
        if carrier is not None:
            tracks = carrier.track_count
            out.append(
                f"the release with {what} {value} ({carrier.id}) does not fit the files "
                f"({tracks} tracks, {files} files); imported as {label}"
            )
        elif against_chosen.get(name) == CONTRADICTED:
            out.append(f"no release has {what} {value}; imported as {label}")
    return out


def disagreements(
    ev: Evidence, chosen: ReleaseRef, releases: Sequence[ReleaseRef], fitting: Sequence[ReleaseRef]
) -> list[str]:
    """The files' tags naming a fitting release the edition text ruled out."""
    out: list[str] = []
    said = results(ev, chosen, releases)
    text_decided = any(
        said.get(s) == MATCHED for s in ("text_catalognum", "text_label", "text_year")
    )
    if not text_decided:
        return out
    for name in ("tag_release", "tag_barcode", "tag_catalognum"):
        if said.get(name) != CONTRADICTED:
            continue
        other = next((r for r in fitting if results(ev, r, releases).get(name) == MATCHED), None)
        if other is not None:
            out.append(
                f"{ev.label(name)} names {other.id}; the {ev.group_source or ev.source}'s edition "
                f"text names {chosen.id}, which was followed"
            )
    return out


# beets' `track_length_grace`: where its length penalty begins.
LENGTH_GRACE = 10.0


@dataclass(frozen=True)
class LengthFit:
    """How the files' lengths compare with a release's, track by track."""

    within_grace: bool
    total: float  # seconds, summed over the tracks compared
    compared: int
    mapped_by: str  # "tags" or "path order"


def map_files(
    files: Sequence[Any], media: Sequence[Sequence[int | None]]
) -> tuple[list[Any], str] | None:
    """The files in the release's track order, or None when they cannot be mapped: by
    their disc and track tags when those give each track exactly one file; else by path
    order within the download's layout (one directory per disc, or one for all)."""
    if not files or not media:
        return None
    total = sum(len(m) for m in media)
    if len(files) != total:
        return None
    by_tag: dict[tuple[int, int], list[Any]] = {}
    for f in files:
        disc = f.disc or 1
        if f.track:
            by_tag.setdefault((disc, f.track), []).append(f)
    wanted = [(d, n) for d, m in enumerate(media, start=1) for n in range(1, len(m) + 1)]
    if all(len(by_tag.get(k, [])) == 1 for k in wanted):
        return [by_tag[k][0] for k in wanted], "tags"
    groups: dict[str, list[Any]] = {}
    for f in files:
        groups.setdefault(f.directory, []).append(f)
    ordered = [sorted(g, key=lambda f: f.path) for g in groups.values()]
    if [len(g) for g in ordered] == [len(m) for m in media]:
        return [f for g in ordered for f in g], "path order"
    if len(ordered) == 1:
        return ordered[0], "path order"
    return None


def length_fit(files: Sequence[Any], media: Sequence[Sequence[int | None]]) -> LengthFit | None:
    """None when the files cannot be mapped or MusicBrainz has lengths for fewer than half
    the tracks: the release keeps its place."""
    mapped = map_files(files, media)
    if mapped is None:
        return None
    ordered, how = mapped
    lengths = [length for m in media for length in m]
    diffs = [
        abs(float(f.length) - ms / 1000)
        for f, ms in zip(ordered, lengths, strict=True)
        if ms and f.length
    ]
    if len(diffs) * 2 < len(lengths):
        return None
    return LengthFit(
        within_grace=all(d <= LENGTH_GRACE for d in diffs),
        total=round(sum(diffs), 1),
        compared=len(diffs),
        mapped_by=how,
    )

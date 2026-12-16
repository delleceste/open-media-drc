"""Qobuz album search, filtered by label, release date and known awards.

Qobuz's own apps cannot answer the questions a classical listener asks first:
"this symphony, on Pentatone or Decca, released in the last two years", newest
first.  Its search is a relevance-ranked full-text match with no label or date
facets.  So this module asks Qobuz the plain question, reads the metadata that
every album in the answer already carries (label, release date, composer,
cover), and applies the filters itself.

A match can only be found as deep as the answer is read, so reading goes on
the way scrolling does in Qobuz's app: `scan` albums per query first, then,
while fewer than `want` pass the filters, twice as deep again, up to
`auto_scan`; past that the response says `more` and the caller asks again with
a deeper `scan` (pages already read come from cache).  Each ticked label also
gets a query of its own, "<text> <label>", merged with the plain one, which
reaches into that label sooner; the `queries` list in every response says how
many albums each query brought in, so it is visible whether that helped.

Credentials are not this module's business: the caller hands in a function
returning (app_id, user_auth_token) -- in the panel, the ones upmpdcli's Qobuz
plugin already holds.  Qobuz answers 401 to a search without a user token.

Everything is read-only and cached: a search for `cache_ttl`, an album's
details (which do not change) for `album_cache_ttl`.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import datetime as dt
import html
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE_URL = "https://www.qobuz.com/api.json/0.2"

# Albums per catalog/search request.  upmpdcli's plugin asks for 50 albums at
# a time; stay with what is known to work.
PAGE_SIZE = 50
# Pages one Discover request reads at most while a filter lets too few through.
DISCOVER_PAGES = 10
# Search pages read to find a label's id from its exact name.
LABEL_ID_PAGES = 4
# The label cloud.  Where labels recur enough for one, and what its sizes weigh:
# Qobuz publishes no search or play counts, so an album in these lists of a genre
# stands in for them.  Not the new releases (that is how much a label puts out)
# nor the editors' and "ideal" lists (the majors' back catalogue).
CLOUD_GENRES = ("10",)
CLOUD_LISTS = (("most-streamed", 2), ("best-sellers", 2), ("press-awards", 1), ("qobuzissims", 1))
CLOUD_PAGES = 10
CLOUD_TTL = 7 * 86400.0
CLOUD_MIN_ALBUMS = 3             # fewer: mostly an artist's own label
CLOUD_MAX_LABELS = 60
CLOUD_SIZES = 5

# One line per label group: "Name" or "Name: pattern, pattern".  Qobuz spells
# one label many ways ("Decca Music Group Ltd.", "Decca (UMO)", "Decca
# Classics"), so a group matches any label name containing one of its
# patterns, case-insensitively; with no patterns, the name itself is the one.
DEFAULT_LABELS = """\
Pentatone
Decca
Deutsche Grammophon: deutsche grammophon
Harmonia Mundi: harmonia mundi
Alpha: alpha classics
BIS: bis records, bis
Hyperion: hyperion
Chandos: chandos
Channel Classics: channel classics
ECM: ecm
Sony Classical: sony classical
Warner Classics: warner classics, erato
Naxos: naxos
cpo: cpo
"""


@dataclass(frozen=True)
class LabelGroup:
    name: str
    patterns: tuple[str, ...]
    # The whole label name, not a word in it: a label added by hand ("Linn"
    # must not also match "Linn Records" or "Linnaeus Classics").
    exact: bool = False

    def matches(self, label: str) -> bool:
        text = _fold(label)
        if self.exact:
            return text in self.patterns
        return any(_pattern_in(p, text) for p in self.patterns)


@dataclass
class Settings:
    enabled: bool = True
    base_url: str = DEFAULT_BASE_URL
    # Empty: take the one upmpdcli's plugin uses (see discover_app_id).
    app_id: str = ""
    # A search is made while someone is watching the phone.
    timeout: float = 10.0
    cache_ttl: float = 900.0
    album_cache_ttl: float = 86400.0
    # Albums read per query before the first answer, most relevant first.
    # Filtering happens after, so this is how deep into Qobuz's ranking a
    # match is looked for...
    scan: int = 250
    # ...unless fewer than `want` albums pass the filters: then the search
    # keeps reading, doubling the depth, up to `auto_scan` albums per query.
    # Past that the answer says `more` and the page offers "Load more", which
    # asks again with a deeper `scan` (pages already read come from cache).
    want: int = 20
    auto_scan: int = 1000
    # Albums whose details (performers) are fetched for the result cards.
    max_enrich: int = 30
    workers: int = 4
    max_response_bytes: int = 8 * 1024 * 1024
    labels: list[LabelGroup] = field(default_factory=lambda: parse_labels(DEFAULT_LABELS))
    # upmpdcli's description.xml.  Empty: found by SSDP on this machine.
    renderer: str = ""
    # Albums the played list remembers.
    played_limit: int = 1000
    # Artist -> label pairs learned from plays beyond the shipped list: a ring,
    # the oldest forgotten.  0: nothing is learned.
    artist_ring: int = 200
    # Uploaded magazine issues and what was read from them (qobuz_magazines).
    # Empty: <state dir>/magazines.  Each issue is a PDF of 50-200 MB.
    magazine_dir: str = ""


# A search reporting its progress (the kiosk's preview) does so at most this often, seconds.
PROGRESS_INTERVAL = 0.25

# Deepest scan a request may ask for, whatever the page asks: "Load more"
# pressed many times must not turn one tap into hundreds of requests.
MAX_SCAN = 10000


def settings_from_section(sec, current: Settings) -> Settings:
    """Settings from commands.conf's [qobuz_search], `current` for what it
    leaves out."""
    labels = sec.get("labels", fallback="").strip()
    return Settings(
        enabled=sec.getboolean("enabled", fallback=current.enabled),
        base_url=sec.get("base_url", fallback=current.base_url).strip().rstrip("/"),
        app_id=sec.get("app_id", fallback=current.app_id).strip(),
        timeout=sec.getfloat("timeout", fallback=current.timeout),
        cache_ttl=sec.getfloat("cache_ttl", fallback=current.cache_ttl),
        scan=max(PAGE_SIZE, sec.getint("scan", fallback=current.scan)),
        want=max(1, sec.getint("want", fallback=current.want)),
        auto_scan=min(MAX_SCAN, max(PAGE_SIZE, sec.getint("auto_scan", fallback=current.auto_scan))),
        max_enrich=max(0, sec.getint("max_enrich", fallback=current.max_enrich)),
        labels=parse_labels(labels) if labels else current.labels,
        renderer=sec.get("renderer", fallback=current.renderer).strip(),
        played_limit=max(0, sec.getint("played_limit", fallback=current.played_limit)),
        artist_ring=min(1000, max(0, sec.getint("artist_ring", fallback=current.artist_ring))),
        magazine_dir=sec.get("magazine_dir", fallback=current.magazine_dir).strip(),
    )


class QobuzError(RuntimeError):
    """A search that could not be answered: network, HTTP or credentials."""


class QobuzAuthError(QobuzError):
    """Qobuz refused the app id or the user token (HTTP 401)."""


# ── labels ──────────────────────────────────────────────────────────────────

def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").casefold()).strip()


def _pattern_in(pattern: str, text: str) -> bool:
    """Substring match, but on word boundaries: "bis" must not match
    "Brisbane", nor "ecm" "Thecmusic"."""
    return re.search(r"(?<!\w)" + re.escape(pattern) + r"(?!\w)", text) is not None


def parse_labels(text: str) -> list[LabelGroup]:
    groups = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, rest = line.partition(":")
        name = name.strip()
        patterns = tuple(_fold(p) for p in rest.split(",") if p.strip()) or (_fold(name),)
        if name:
            groups.append(LabelGroup(name, patterns))
    return groups


# ── album metadata ──────────────────────────────────────────────────────────

def album_date(item: dict) -> str:
    """The album's release date as YYYY-MM-DD, or "".  Qobuz's
    release_date_original is the date of *this* release (a reissue has its
    own), which is what "released in the last two years" means here."""
    value = item.get("release_date_original") or ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    ts = item.get("released_at")
    if isinstance(ts, (int, float)) and ts > 0:
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
    return ""


def _name(obj) -> str:
    return (obj or {}).get("name", "") if isinstance(obj, dict) else ""


_COVER_SKIP = {"the", "a", "an", "and", "of", "in", "on", "for", "de", "la", "le", "les", "des", "der",
               "die", "das", "und", "et", "cd", "disc", "vol", "remastered", "remaster", "edition",
               "deluxe", "version", "hd", "hi", "res", "24", "bit", "flac"}


def _cover_words(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c)).casefold()
    return {w for w in re.findall(r"[a-z0-9]+", plain) if w not in _COVER_SKIP}


def cover_match(title: set[str], names: set[str], card: dict) -> float:
    """How well a Qobuz card stands for a local album (0: not at all).  Most of
    the local title's words in the card's title, and, with an artist known, one
    of the artist's names among the card's artist, composer and title."""
    shown = _cover_words(f"{card.get('title', '')} {card.get('version', '')}")
    share = len(title & shown) / len(title)
    if share < (0.6 if names else 1.0):
        return 0.0
    if names:
        people = _cover_words(f"{card.get('artist', '')} {card.get('composer', '')} {card.get('title', '')}")
        hits = len(names & people)
        if not hits:
            return 0.0
        return share * 10 + min(hits, 3)
    return share * 10


def album_card(item: dict) -> dict:
    """What a result row shows, from one album object of a search or album/get."""
    image = item.get("image") or {}
    date = album_date(item)
    return {
        "id": str(item.get("id", "")),
        "title": (item.get("title") or "").strip(),
        "version": (item.get("version") or "").strip(),
        "artist": _name(item.get("artist")),
        "composer": _name(item.get("composer")),
        "label": _name(item.get("label")),
        "label_id": str((item.get("label") or {}).get("id") or "") if isinstance(item.get("label"), dict) else "",
        "genre": _name(item.get("genre")),
        "date": date,
        "year": int(date[:4]) if date else None,
        "image": image.get("small") or image.get("thumbnail") or "",
        "image_large": image.get("large") or "",
        "tracks": item.get("tracks_count"),
        "duration": item.get("duration"),
        "bits": item.get("maximum_bit_depth"),
        "rate": item.get("maximum_sampling_rate"),
        "url": f"https://open.qobuz.com/album/{item.get('id', '')}",
    }


def is_short_single(card: dict) -> bool:
    """Lower only known single-track releases shorter than ten minutes."""
    duration = card.get("duration")
    return (card.get("tracks") == 1 and isinstance(duration, (int, float))
            and 0 < duration < 600)


def is_advance_single(card: dict) -> bool:
    """One track under twenty minutes in a label's catalogue: nearly always a
    track sent ahead of its album (an aria, one movement), not an album."""
    duration = card.get("duration")
    return (card.get("tracks") == 1 and isinstance(duration, (int, float))
            and duration < 1200)


def is_cd_quality(card: dict) -> bool:
    """Qobuz reports sampling rates in kHz; tolerate Hz in imported cards."""
    try:
        return float(card.get("bits") or 0) == 16 and float(card.get("rate") or 0) in (44.1, 44100)
    except (TypeError, ValueError):
        return False


# Roles that name who made the recording, not who plays on it.
_TECHNICAL_ROLES = {
    "producer", "co-producer", "executive producer", "associate producer",
    "engineer", "recording engineer", "sound engineer", "balance engineer",
    "mixing engineer", "mastering engineer", "assistant engineer", "mixer",
    "mastering", "mixing", "recording", "editor", "editing", "tonmeister",
    "artistic director", "recording producer", "label", "publisher",
    "music publisher", "composer", "lyricist", "composerlyricist", "author",
    "writer", "librettist", "arranger", "orchestrator", "transcriber",
    "liner notes", "photography", "design", "a&r", "programming",
}
# Roles that only say "is a performer"; shown as nothing more specific.
_GENERIC_ROLES = {"mainartist", "main artist", "performer", "featuredartist",
                  "featured artist", "artist", "associatedperformer",
                  "associated performer"}


def parse_performers(text: str) -> list[tuple[str, list[str]]]:
    """Qobuz's per-track credit string, "Name, Role, Role - Name, Role", as
    [(name, roles)], keeping only people who perform."""
    out = []
    for entry in (text or "").split(" - "):
        parts = [p.strip() for p in entry.split(",") if p.strip()]
        if not parts:
            continue
        name, roles = parts[0], parts[1:]
        folded = [r.casefold() for r in roles]
        if roles and all(r in _TECHNICAL_ROLES for r in folded):
            continue
        out.append((name, [r for r, f in zip(roles, folded)
                           if f not in _GENERIC_ROLES and f not in _TECHNICAL_ROLES]))
    return out


def album_performers(tracks: list[dict], limit: int = 6) -> list[dict]:
    """The album's performers, most present first: [{"name", "roles"}]."""
    seen: dict[str, dict] = {}
    for position, track in enumerate(tracks):
        for name, roles in parse_performers(track.get("performers", "")):
            entry = seen.setdefault(name, {"name": name, "roles": [], "count": 0,
                                           "first": position})
            entry["count"] += 1
            for role in roles:
                if role not in entry["roles"]:
                    entry["roles"].append(role)
    ranked = sorted(seen.values(), key=lambda e: (-e["count"], e["first"]))
    return [{"name": e["name"], "roles": e["roles"]} for e in ranked[:limit]]


def album_awards(raw: dict) -> list[dict]:
    """The prizes Qobuz lists for an album (album/get only: a search's albums
    carry none) -- Gramophone Editor's Choice, Diapason d'Or, BBC Music
    Magazine, Qobuz's own ... -- as [{"name", "publication", "date"}]."""
    return [{
        "name": (a.get("name") or "").strip(),
        "publication": (a.get("publication_name") or "").strip(),
        "date": (dt.datetime.fromtimestamp(a["awarded_at"], dt.timezone.utc).strftime("%Y-%m-%d")
                 if isinstance(a.get("awarded_at"), (int, float)) and a["awarded_at"] > 0 else ""),
    } for a in raw.get("awards") or [] if isinstance(a, dict) and (a.get("name") or "").strip()]


def _plain_text(markup: str) -> str:
    text = re.sub(r"<br\s*/?>|</p>", "\n", markup or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ── date window ─────────────────────────────────────────────────────────────

def date_window(last_years: float | None = None, from_year: int | None = None,
                to_year: int | None = None,
                today: dt.date | None = None) -> tuple[str, str]:
    """(lo, hi) as inclusive YYYY-MM-DD bounds, "" for open.  `last_years`
    counts back from today (rolling, so "last 1 year" in January is not just
    January); from/to are whole calendar years."""
    today = today or dt.date.today()
    lo = hi = ""
    if last_years:
        days = round(float(last_years) * 365.25)
        lo = (today - dt.timedelta(days=days)).isoformat()
    if from_year:
        lo = max(lo, f"{int(from_year):04d}-01-01")
    if to_year:
        hi = f"{int(to_year):04d}-12-31"
    return lo, hi


# ── app id ──────────────────────────────────────────────────────────────────

_DISCOVER = ("import sys; sys.path.insert(0, sys.argv[1]); import bundle; "
             "print(bundle.Bundle().get_app_id())")


def discover_app_id(plugin_dir: str, python: str | None = None,
                    timeout: float = 45.0) -> str:
    """The app id upmpdcli's Qobuz plugin would use, read the way it reads it:
    its own bundle.py parses Qobuz's web player.  Run in a child process so
    the plugin's code (and its `requests` import) stays out of the panel."""
    api_dir = os.path.join(plugin_dir, "api")
    if not os.path.isfile(os.path.join(api_dir, "bundle.py")):
        raise QobuzError(f"upmpdcli's Qobuz plugin not found in {plugin_dir}")
    try:
        r = subprocess.run([python or sys.executable, "-c", _DISCOVER, api_dir],
                           capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise QobuzError(f"cannot read the Qobuz app id: {error}") from error
    app_id = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if r.returncode or not app_id.isdigit():
        detail = (r.stderr.strip().splitlines() or ["no output"])[-1]
        raise QobuzError(f"cannot read the Qobuz app id: {detail}")
    return app_id


# ── albums played ───────────────────────────────────────────────────────────

# What of an album/get answer the played list keeps: enough to rebuild a
# result card and to filter it like a fresh search result.
_KEEP = ("id", "title", "version", "artist", "composer", "label", "genre",
         "release_date_original", "released_at", "image", "tracks_count",
         "duration", "maximum_bit_depth", "maximum_sampling_rate", "streamable",
         "awards")


# what a played local album keeps (mpd_library.search's card)
_KEEP_LOCAL = ("id", "title", "artist", "year", "image", "tracks")


def _local(entry: dict) -> bool:
    return entry["item"].get("source") == "local"


def _local_card(item: dict) -> dict:
    tracks = item.get("tracks") or []
    return {"id": str(item.get("id", "")), "source": "local", "title": item.get("title") or "",
            "artist": item.get("artist") or "", "year": item.get("year"), "label": "",
            "image": item.get("image") or "", "image_large": item.get("image") or "",
            "streamable": True, "tracks": tracks, "track_count": len(tracks)}


class PlayedAlbums:
    """The albums played from the search, newest first, kept in a JSON file.

    They serve twice: as a "recently played" list, and as search candidates
    of their own -- an album once played is found again by any search whose
    words it contains, however deep Qobuz ranks it."""

    def __init__(self, path: str, limit: int = 1000) -> None:
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        self._entries: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._entries is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._entries = [e for e in data.get("albums", [])
                                 if isinstance(e, dict) and isinstance(e.get("item"), dict)]
            except (OSError, ValueError, AttributeError):
                self._entries = []
        return self._entries

    def record(self, raw: dict, performers: list[dict], when: str | None = None) -> bool:
        """Put an album (an album/get answer) at the head of the list.  False
        when the file cannot be written: remembering is never worth failing
        the play for."""
        album_id = str(raw.get("id", ""))
        if not album_id or not self.limit:
            return False
        with self._lock:
            entries = self._load()
            old = next((e for e in entries if str(e["item"].get("id")) == album_id), None)
            entry = {
                "item": {k: raw[k] for k in _KEEP if k in raw},
                "performers": [p["name"] for p in performers],
                "count": (old or {}).get("count", 0) + 1,
                "last": when or dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            # (played again, a hidden album is back in the list: the entry is new)
            entries[:] = [entry] + [e for e in entries if e is not old][:self.limit - 1]
            return self._save(entries)

    def record_local(self, card: dict, when: str | None = None) -> bool:
        """Put an album of the local collection at the head of the list: its
        card as the local search gave it (id "local:...", title, artist, year,
        image, tracks), enough to show it and to play it again."""
        album_id = str(card.get("id", ""))
        if not album_id.startswith("local:") or not card.get("tracks") or not self.limit:
            return False
        item = {k: card[k] for k in _KEEP_LOCAL if k in card}
        item["source"] = "local"
        with self._lock:
            entries = self._load()
            old = next((e for e in entries if str(e["item"].get("id")) == album_id), None)
            entry = {"item": item, "performers": [],
                     "count": (old or {}).get("count", 0) + 1,
                     "last": when or dt.datetime.now().astimezone().isoformat(timespec="seconds")}
            entries[:] = [entry] + [e for e in entries if e is not old][:self.limit - 1]
            return self._save(entries)

    def _save(self, entries: list[dict]) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"albums": entries}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            return False
        return True

    def hide(self, album_id: str, hidden: bool = True) -> bool:
        """Take an album out of the "recently played" list (or put it back).  It
        stays played: its count and its place among the search candidates are
        kept.  False when it is not in the list or the file cannot be written."""
        album_id = str(album_id)
        with self._lock:
            entries = self._load()
            entry = next((e for e in entries if str(e["item"].get("id")) == album_id), None)
            if entry is None:
                return False
            if hidden:
                entry["hidden"] = True
            else:
                entry.pop("hidden", None)
            return self._save(entries)

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {str(e["item"].get("id")): e.get("count", 1) for e in self._load()}

    def labels(self, genre: str) -> list[dict]:
        """The labels of the albums played in a genre or below it."""
        with self._lock:
            items = [e["item"] for e in self._load()]
        return [item["label"] for item in items
                if isinstance(item.get("label"), dict)
                and genre in {str(g) for g in (item.get("genre") or {}).get("path") or []}]

    @staticmethod
    def _has(entry: dict, words: list[str]) -> bool:
        """Every word in the album's title, artist, composer, label or performers."""
        if _local(entry):
            item = entry["item"]
            haystack = _fold(f"{item.get('title') or ''} {item.get('artist') or ''}")
            return all(word in haystack for word in words)
        card = album_card(entry["item"])
        haystack = _fold(" ".join([card["title"], card["version"], card["artist"],
                                   card["composer"], card["label"]]
                                  + entry.get("performers", [])))
        return all(word in haystack for word in words)

    def matching(self, text: str) -> list[dict]:
        """The played albums containing every word of `text` in their title,
        artist, composer, label or performers (all of them for no text)."""
        words = _fold(text).split()
        with self._lock:
            entries = list(self._load())
        # (a local album is no Qobuz search candidate: the local search finds it)
        return [entry["item"] for entry in entries if not _local(entry) and self._has(entry, words)]

    def recent(self, limit: int = 50, text: str = "") -> list[dict]:
        """The albums of the "played recently" list, newest first; with `text`,
        only the ones holding all its words (see matching)."""
        words = _fold(text).split()
        with self._lock:
            entries = [e for e in self._load()
                       if not e.get("hidden") and self._has(e, words)][:limit]
        out = []
        for entry in entries:
            if _local(entry):
                card = _local_card(entry["item"])
                card.update(played=entry.get("count", 1), last_played=entry.get("last", ""), performers=[])
                out.append(card)
                continue
            card = album_card(entry["item"])
            if "awards" in entry["item"]:        # entries from before awards were kept: the kiosk asks
                card["awards"] = album_awards(entry["item"])
            card.update(played=entry.get("count", 1), last_played=entry.get("last", ""),
                        performers=[{"name": n, "roles": []} for n in entry.get("performers", [])])
            out.append(card)
        return out


# ── search-field completions ────────────────────────────────────────────────

def read_word_list(path: str) -> list[str]:
    """The completion list (qobuz_words.txt): one entry per line, "#"
    comments, the first spelling of a repeated entry kept.  A missing file is
    an empty list: completion is a convenience, never a failure."""
    words, seen = [], set()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    for line in lines:
        entry = re.sub(r"\s+", " ", line.split("#", 1)[0]).strip()
        if entry and _fold(entry) not in seen:
            seen.add(_fold(entry))
            words.append(entry)
    return words


class SearchWords:
    """Completions learned from what is played: the search text that found an
    album, and the album's artist and composer ("Pink Floyd" is offered
    once a Pink Floyd album has been played from a search).  A JSON file,
    each entry {"text", "count", "last"}, newest first."""

    def __init__(self, path: str, limit: int = 500) -> None:
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        self._entries: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._entries is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._entries = [e for e in data.get("words", [])
                                 if isinstance(e, dict) and isinstance(e.get("text"), str)]
            except (OSError, ValueError, AttributeError):
                self._entries = []
        return self._entries

    def record(self, texts: list[str], when: str | None = None) -> bool:
        """Put each text at the head of the list (counted again if known,
        under its latest spelling).  False when the file cannot be written."""
        texts = [re.sub(r"\s+", " ", t or "").strip() for t in texts]
        texts = [t for t in texts if 1 < len(t) <= 120]
        if not texts or not self.limit:
            return False
        when = when or dt.datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock:
            entries = self._load()
            for text in dict.fromkeys(reversed(texts)):   # the first ends up on top
                old = next((e for e in entries if _fold(e["text"]) == _fold(text)), None)
                entries[:] = [{"text": text, "count": (old or {}).get("count", 0) + 1,
                               "last": when}] + [e for e in entries if e is not old]
            del entries[self.limit:]
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                tmp = f"{self.path}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"words": entries}, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            except OSError:
                return False
        return True

    def recent(self) -> list[dict]:
        with self._lock:
            return [{"text": e["text"], "count": e.get("count", 1)} for e in self._load()]


def read_artist_labels(path: str) -> list[tuple[str, list[str]]]:
    """The shipped artists and their labels (qobuz_artists.txt): "Artist:
    Label, Label" per line, "#" comments, the first line of a repeated artist
    kept.  A missing file is an empty list."""
    out, seen = [], set()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    for line in lines:
        artist, sep, rest = line.split("#", 1)[0].partition(":")
        artist = re.sub(r"\s+", " ", artist).strip()
        labels = [re.sub(r"\s+", " ", x).strip() for x in rest.split(",")]
        labels = [x for x in dict.fromkeys(labels) if x]
        if sep and artist and labels and _fold(artist) not in seen:
            seen.add(_fold(artist))
            out.append((artist, labels))
    return out


class ArtistLabels:
    """Artist -> label pairs met in what is played, beyond the shipped list.

    A ring: `limit` pairs, newest first, the oldest dropped as new ones come.
    A pair the shipped list already has is not kept (it lives there for good),
    and a pair kept is not counted: one-off listening is meant to be forgotten.
    A JSON file, {"pairs": [{"artist", "label"}]}."""

    def __init__(self, path: str, limit: int = 200, shipped=None) -> None:
        self.path = path
        self.limit = limit
        self._shipped = shipped or (lambda: [])     # -> [(artist, [labels])]
        self._lock = threading.Lock()
        self._entries: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._entries is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._entries = [e for e in data.get("pairs", []) if isinstance(e, dict)
                                 and isinstance(e.get("artist"), str) and isinstance(e.get("label"), str)]
            except (OSError, ValueError, AttributeError):
                self._entries = []
        return self._entries

    def _known(self, artist: str, label: str) -> bool:
        for name, labels in self._shipped():
            if _fold(name) == _fold(artist):
                return any(_fold(x) == _fold(label) for x in labels)
        return False

    def record(self, artist: str, label: str) -> bool:
        """Put the pair at the head.  False when it is not kept (nothing to
        learn, already shipped, a ring of 0, or the file cannot be written)."""
        artist = re.sub(r"\s+", " ", artist or "").strip()
        label = re.sub(r"\s+", " ", label or "").strip()
        if not artist or not label or len(artist) > 80 or len(label) > 80 or self.limit <= 0:
            return False
        if _fold(artist) in ("various artists", "various") or self._known(artist, label):
            return False
        with self._lock:
            entries = self._load()
            key = (_fold(artist), _fold(label))
            entries[:] = [{"artist": artist, "label": label}] + [
                e for e in entries if (_fold(e["artist"]), _fold(e["label"])) != key]
            del entries[self.limit:]
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                tmp = f"{self.path}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"pairs": entries}, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            except OSError:
                return False
        return True

    def pairs(self) -> list[list[str]]:
        with self._lock:
            entries = self._load()
            del entries[max(0, self.limit):]
            return [[e["artist"], e["label"]] for e in entries]


class LoweredList:
    """What the user does not want to see first: an album, or every album of
    a label or by an artist (a conductor, an orchestra...).  Search results
    it matches are not dropped but moved to the end of the list, marked.
    A JSON file, each entry {"kind": album|label|artist, "key", "name",
    "when"}, newest first; the page lists it to restore or clear.

    `key` is the album id for an album, else the folded name.  A label
    matches as a label group does (whole words: "Decca" lowers "Decca Music
    Group Ltd."); an artist matches the album's artist or one of its
    performers by the whole name."""

    KINDS = ("album", "label", "artist")

    def __init__(self, path: str, limit: int = 1000) -> None:
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        self._entries: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._entries is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._entries = [e for e in data.get("lowered", [])
                                 if isinstance(e, dict) and e.get("kind") in self.KINDS
                                 and isinstance(e.get("key"), str) and e["key"]]
            except (OSError, ValueError, AttributeError):
                self._entries = []
        return self._entries

    def _save(self) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"lowered": self._entries}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            return False
        return True

    @staticmethod
    def key_for(kind: str, key: str) -> str:
        return str(key).strip() if kind == "album" else _fold(key)

    def add(self, kind: str, key: str, name: str = "", when: str | None = None) -> dict:
        if kind not in self.KINDS:
            raise QobuzError(f"unknown kind '{kind}'")
        key = self.key_for(kind, key)
        if not key:
            raise QobuzError("nothing to lower")
        entry = {"kind": kind, "key": key, "name": (name or key).strip()[:200],
                 "when": when or dt.datetime.now().astimezone().isoformat(timespec="seconds")}
        with self._lock:
            entries = self._load()
            entries[:] = [entry] + [e for e in entries
                                    if (e["kind"], e["key"]) != (kind, key)][:self.limit - 1]
            if not self._save():
                raise QobuzError("could not save the lowered list")
        return entry

    def remove(self, kind: str, key: str) -> bool:
        key = self.key_for(kind, key)
        with self._lock:
            entries = self._load()
            kept = [e for e in entries if (e["kind"], e["key"]) != (kind, key)]
            if len(kept) == len(entries):
                return False
            entries[:] = kept
            return self._save()

    def clear(self) -> bool:
        with self._lock:
            self._load()[:] = []
            return self._save()

    def entries(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._load()]

    def reason(self, card: dict) -> dict | None:
        """The entry that lowers this album card, or None."""
        label = _fold(card.get("label", ""))
        people = {_fold(card.get("artist", ""))} | {
            _fold(p.get("name", "")) for p in card.get("performers") or []}
        with self._lock:
            for e in self._load():
                if ((e["kind"] == "album" and e["key"] == card.get("id"))
                        or (e["kind"] == "label" and label and _pattern_in(e["key"], label))
                        or (e["kind"] == "artist" and e["key"] in people)):
                    return {"kind": e["kind"], "key": e["key"], "name": e["name"]}
        return None


# ── client ──────────────────────────────────────────────────────────────────

# ── awarded albums ──────────────────────────────────────────────────────────

AWARD_PRESETS = ("Gramophone", "Diapason", "BBC Music Magazine", "Stereophile", "Hi-Fi News")


class AwardedAlbums:
    """Albums with a prize: the ones met with a Qobuz award (remembered as they
    are met, to be looked at together later), the ones the user marked
    awarded -- Qobuz lists few of the magazines' choices -- and the user's own
    rating of the recording, 1 to 3 (there is no bad mark: 1 is already a very
    good recording; 0 is not rated).  A JSON file of {"id", "card", "qobuz":
    [award], "mine": [award], "rating", "changed"}, newest first.

    An award is {"name", "publication", "date"}; the user's carry "mine": true
    once merged (see merged), and are shown wherever the album is, as Qobuz's
    are."""

    CARD_KEYS = ("id", "title", "version", "artist", "composer", "label", "label_id", "year",
                 "image", "image_large", "bits", "rate", "streamable")

    def __init__(self, path: str, limit: int = 5000) -> None:
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        self._entries: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._entries is None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._entries = [e for e in data.get("albums", [])
                                 if isinstance(e, dict) and e.get("id") and isinstance(e.get("card"), dict)]
            except (OSError, ValueError, AttributeError):
                self._entries = []
        return self._entries

    def _save(self) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"albums": self._entries}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            return False
        return True

    def _put(self, card: dict, **change) -> dict:
        """The album's entry, updated and moved to the head (caller holds the lock)."""
        entries = self._load()
        album_id = str(card.get("id", ""))
        old = next((e for e in entries if e["id"] == album_id), None)
        entry = old or {"id": album_id, "qobuz": [], "mine": []}
        entry["card"] = {k: card[k] for k in self.CARD_KEYS if k in card} or entry.get("card", {})
        entry.update(change)
        entry["changed"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        entries[:] = [entry] + [e for e in entries if e is not old][:self.limit - 1]
        return entry

    def seen(self, card: dict, qobuz: list[dict]) -> None:
        """Qobuz's awards for an album, as just read.  Written only when they
        are new or changed: this runs for every album a search enriches."""
        album_id = str(card.get("id", ""))
        if not album_id:
            return
        with self._lock:
            old = next((e for e in self._load() if e["id"] == album_id), None)
            if (old is None and not qobuz) or (old is not None and old.get("qobuz") == qobuz):
                return
            self._put(card, qobuz=list(qobuz))
            self._save()

    def mark(self, card: dict, name: str, publication: str = "", date: str = "") -> list[dict]:
        """The user's own award for the album; its awards, merged."""
        name, publication = (name or "").strip()[:120], (publication or "").strip()[:80]
        if not (name or publication) or not card.get("id"):
            raise QobuzError("an award needs a name")
        award = {"name": name or publication, "publication": publication or name, "date": (date or "")[:10]}
        with self._lock:
            old = next((e for e in self._load() if e["id"] == str(card["id"])), None)
            mine = [a for a in (old or {}).get("mine", []) if a["name"].casefold() != award["name"].casefold()]
            entry = self._put(card, mine=mine + [award])
            if not self._save():
                raise QobuzError("the awarded list cannot be saved")
            return self._merge(entry.get("qobuz", []), entry["mine"])

    def unmark(self, album_id: str, name: str) -> list[dict]:
        with self._lock:
            entry = next((e for e in self._load() if e["id"] == str(album_id)), None)
            if entry is None:
                return []
            entry["mine"] = [a for a in entry.get("mine", []) if a["name"].casefold() != (name or "").casefold()]
            if not entry["mine"] and not entry.get("qobuz") and not entry.get("rating"):
                self._entries.remove(entry)
            if not self._save():
                raise QobuzError("the awarded list cannot be saved")
            return self._merge(entry.get("qobuz", []), entry.get("mine", []))

    def rate(self, card: dict, rating: int) -> int:
        """The user's rating of the recording, 1 to 3; 0 takes it away."""
        rating = max(0, min(3, int(rating)))
        if not card.get("id"):
            raise QobuzError("unknown album")
        with self._lock:
            old = next((e for e in self._load() if e["id"] == str(card["id"])), None)
            if old is None and not rating:
                return 0
            entry = self._put(card, rating=rating)
            if not rating and not entry.get("mine") and not entry.get("qobuz"):
                self._entries.remove(entry)
            if not self._save():
                raise QobuzError("the awarded list cannot be saved")
            return rating

    def rating(self, album_id: str) -> int:
        with self._lock:
            entry = next((e for e in self._load() if e["id"] == str(album_id)), None)
        return int(entry.get("rating") or 0) if entry else 0

    def awarded_ids(self) -> set[str]:
        """Albums with a known Qobuz award, a user award, or a rating."""
        with self._lock:
            return {str(e["id"]) for e in self._load()
                    if e.get("qobuz") or e.get("mine") or e.get("rating")}

    @staticmethod
    def _merge(qobuz: list[dict], mine: list[dict]) -> list[dict]:
        names = {a["name"].casefold() for a in qobuz}
        return list(qobuz) + [{**a, "mine": True} for a in mine if a["name"].casefold() not in names]

    def merged(self, album_id: str, qobuz: list[dict]) -> list[dict]:
        """Qobuz's awards for the album, and the user's after them."""
        with self._lock:
            entry = next((e for e in self._load() if e["id"] == str(album_id)), None)
        return self._merge(qobuz, entry.get("mine", []) if entry else [])

    def albums(self, text: str = "") -> list[dict]:
        """Every awarded album, most recently met or marked first, as cards
        with their awards merged; with `text`, only the ones holding all its
        words in the title, artist, composer, label or an award's name."""
        words = _fold(text).split()
        with self._lock:
            entries = list(self._load())
        out = []
        for e in entries:
            awards = self._merge(e.get("qobuz", []), e.get("mine", []))
            if words:
                card = e["card"]
                haystack = _fold(" ".join(
                    [str(card.get(k) or "") for k in ("title", "version", "artist", "composer", "label")]
                    + [f"{a.get('name', '')} {a.get('publication', '')}" for a in awards]))
                if not all(word in haystack for word in words):
                    continue
            out.append({**e["card"], "id": e["id"], "awards": awards,
                        "rating": int(e.get("rating") or 0), "awarded_changed": e.get("changed", "")})
        return out



MAX_AWARD_IDS = 30      # albums per /qobuz/awards request


class QobuzCatalog:
    """Label- and date-filtered album search over Qobuz's catalog API."""

    def __init__(self, settings: Settings | None = None, credentials=None,
                 fetch=None, today=None, played: PlayedAlbums | None = None,
                 lowered: LoweredList | None = None,
                 awarded: AwardedAlbums | None = None) -> None:
        self.settings = settings or Settings()
        self.played = played
        self.lowered = lowered
        self.awarded = awarded
        # () -> (app_id, user_auth_token); raises QobuzError when unavailable.
        self._credentials = credentials or (lambda: (self.settings.app_id, ""))
        self._fetch_override = fetch          # tests: (endpoint, params) -> dict
        self._today = today or dt.date.today
        self._cache: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    # -- transport --

    def _cached(self, key: str, ttl: float, make):
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        value = make()
        with self._lock:
            self._cache[key] = (time.monotonic(), value)
        return value

    def _call(self, endpoint: str, params: dict) -> dict:
        if self._fetch_override is not None:
            return self._fetch_override(endpoint, dict(params))
        app_id, token = self._credentials()
        if not app_id:
            raise QobuzError("no Qobuz app id")
        query = urllib.parse.urlencode({**params, "app_id": app_id})
        headers = {"X-App-Id": app_id, "Accept": "application/json",
                   "User-Agent": "open-media-drc panel (album search)"}
        if token:
            headers["X-User-Auth-Token"] = token
        request = urllib.request.Request(
            f"{self.settings.base_url.rstrip('/')}/{endpoint}?{query}", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                raw = response.read(self.settings.max_response_bytes)
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise QobuzAuthError(
                    "Qobuz refused the credentials (HTTP 401): sign in to Qobuz "
                    "again from the panel" if token else
                    "Qobuz wants a signed-in user (HTTP 401): upmpdcli's Qobuz "
                    "plugin has no token yet") from error
            raise QobuzError(f"Qobuz answered HTTP {error.code} to {endpoint}") from error
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise QobuzError(f"cannot reach Qobuz: {reason}") from error
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as error:
            raise QobuzError(f"Qobuz sent no JSON for {endpoint}") from error
        if isinstance(data, dict) and data.get("status") == "error":
            raise QobuzError(f"Qobuz: {data.get('message') or 'error'}")
        return data

    # -- queries --

    def genres(self) -> list[dict]:
        """Qobuz's complete genre selector, rather than a local shortlist."""
        def make():
            data = self._call("genre/list", {"limit": 500, "offset": 0})
            return [{"id": str(g["id"]), "name": g["name"]}
                    for g in (data.get("genres") or {}).get("items", [])
                    if g.get("id") is not None and g.get("name")]
        return self._cached("genres", self.settings.cache_ttl, make)

    def discover(self, genre: str = "", offset: int = 0,
                 labels: list[str] | None = None, awarded_only: bool = False,
                 exclude_cd: bool = False) -> dict:
        # One or several comma-separated numeric genre ids; new releases across
        # any of them.  A single id keeps the exact "<id>:" form as before.
        ids = [g for g in genre.split(",") if g]
        if any(not g.isdigit() for g in ids):
            raise QobuzError("genre must be a numeric Qobuz genre id")
        if offset < 0:
            raise QobuzError("offset must be non-negative")
        groups = self.label_groups(labels or [])
        awarded_ids = (self.awarded.awarded_ids() if self.awarded else set()) if awarded_only else None
        today = self._today().isoformat()

        def keep(item: dict) -> dict | None:
            if item.get("streamable") is False:
                return None
            card = album_card(item)
            if groups and not any(group.matches(card["label"]) for group in groups):
                return None
            if awarded_ids is not None and card["id"] not in awarded_ids:
                return None
            if exclude_cd and is_cd_quality(card):
                return None
            return card

        # Qobuz's new releases stop a few hundred albums back, which holds only
        # a handful of one label's: a label's own catalogue, newest first, goes
        # back to its first release.  A label Qobuz's search cannot place is
        # still looked for in the new releases.
        label_ids = [i for group in groups for i in self.label_ids(group)]
        if label_ids:
            wanted = set(ids)

            def window(start: int) -> tuple[list[dict], int, bool]:
                items, more = self._label_releases(label_ids, start + PAGE_SIZE)
                items = [item for item in items[start:]
                         # announced, not out yet: nothing to play
                         if album_date(item) <= today
                         and (not wanted or wanted & {str(g) for g in
                                                      (item.get("genre") or {}).get("path") or []})]
                return items, start + PAGE_SIZE, more
        else:
            def window(start: int) -> tuple[list[dict], int, bool]:
                page = self._featured(genre, ids, start)
                return page["items"], page["next_offset"], page["more"]

        # A filter can empty whole pages: read on until a screenful passes, so
        # the list keeps growing as it is scrolled, within a bound per request.
        cards, more, next_offset = [], True, offset
        for _ in range(DISCOVER_PAGES):
            items, next_offset, more = window(next_offset)
            cards += [card for card in map(keep, items) if card]
            if len(cards) >= self.settings.want or not more:
                break
        return {"albums": cards, "next_offset": next_offset, "more": more}

    def _featured(self, genre: str, ids: list[str], offset: int) -> dict:
        """One page of Qobuz's new releases, in one genre or several."""
        def make():
            params = {"type": "new-releases", "limit": PAGE_SIZE, "offset": offset}
            if ids:
                params["genre_ids"] = ",".join(g + ":" for g in ids)
            block = self._call("album/getFeatured", params).get("albums") or {}
            items = block.get("items") or []
            total = block.get("total")
            next_offset = offset + len(items)
            return {"items": items, "next_offset": next_offset,
                    "more": bool(items) and (next_offset < total if isinstance(total, int)
                                             else len(items) == PAGE_SIZE)}
        return self._cached(f"discover:{genre}:{offset}", self.settings.cache_ttl, make)

    def _cloud_albums(self, genre: str) -> list[tuple[int, str, str]]:
        """(weight, label name, label id) of each album in the genre's lists."""
        def make():
            albums = []
            for kind, weight in CLOUD_LISTS:
                seen = set()
                for offset in range(0, CLOUD_PAGES * PAGE_SIZE, PAGE_SIZE):
                    block = self._call("album/getFeatured", {
                        "type": kind, "genre_id": genre, "limit": PAGE_SIZE, "offset": offset}).get("albums") or {}
                    items = block.get("items") or []
                    for item in items:
                        album_id, label = str(item.get("id", "")), item.get("label") or {}
                        if album_id not in seen and _name(label):
                            seen.add(album_id)
                            albums.append((weight, _name(label), str(label.get("id") or "")))
                    if len(items) < PAGE_SIZE:
                        break
            if not albums:               # not worth keeping for a week
                raise QobuzError("Qobuz lists no albums for this genre")
            return albums
        return self._cached(f"cloud:{genre}", CLOUD_TTL, make)

    def label_cloud(self, genre: str) -> list[dict]:
        """The labels that matter in a genre, A to Z: `size` (1 to CLOUD_SIZES)
        says how much they appear in Qobuz's lists, `mine` that the user has them
        configured or played from them, shown however little they appear.  The
        spellings of a label count as one: a configured group's by its patterns,
        others when they differ only in case and accents."""
        if genre not in CLOUD_GENRES:
            raise QobuzError("no label cloud for this genre")
        groups = self.settings.labels
        entries: dict[str, dict] = {}

        def entry(name: str, label_id: str = "") -> dict:
            group = next((g for g in groups if g.matches(name)), None)
            e = entries.setdefault(group.name.casefold() if group else _fold(name), {
                "name": group.name if group else name, "ids": {}, "albums": 0, "score": 0, "mine": False})
            if label_id:
                e["ids"][label_id] = None
            return e

        for weight, name, label_id in self._cloud_albums(genre):
            e = entry(name, label_id)
            e["albums"] += 1
            e["score"] += weight
        ranked = sorted((e for e in entries.values() if e["albums"] >= CLOUD_MIN_ALBUMS),
                        key=lambda e: (-e["score"], _fold(e["name"])))[:CLOUD_MAX_LABELS]
        for group in groups:
            entries.setdefault(group.name.casefold(), {
                "name": group.name, "ids": {}, "albums": 0, "score": 0, "mine": False})["mine"] = True
        for label in self.played.labels(genre) if self.played else []:
            if _name(label):
                entry(_name(label), str(label.get("id") or ""))["mine"] = True
        # by the logarithm: Deutsche Grammophon would otherwise leave all the
        # others the same small size
        low, high = (math.log(ranked[-1]["score"]), math.log(ranked[0]["score"])) if ranked else (0.0, 0.0)
        sizes = {id(e): 1 + min(CLOUD_SIZES - 1, int(CLOUD_SIZES * (math.log(e["score"]) - low) / (high - low)))
                 if high > low else 1 for e in ranked}
        shown = {id(e): e for e in ranked} | {id(e): e for e in entries.values() if e["mine"]}
        return [{"name": e["name"], "ids": list(e["ids"]), "albums": e["albums"],
                 "size": sizes.get(id(e), 1), "mine": e["mine"]}
                for e in sorted(shown.values(), key=lambda e: _fold(e["name"]))]

    def label_ids(self, group: LabelGroup) -> list[str]:
        """Qobuz's ids of the labels a group names, read off the labels of the
        albums a search for each pattern finds: Qobuz has no label search, and
        one name is often several labels ("Decca Music Group Ltd.", "Decca
        Classics")."""
        def make():
            found: dict[str, None] = {}
            queries = list(group.patterns)
            if group.exact:
                # Qobuz's search hardly reads label names: "linn records"
                # finds other labels' albums, "linn" Linn's own
                queries += [w for p in group.patterns if " " in p
                            for w in p.split()[:1] if len(w) >= 3 and w not in queries]
            for pattern in queries:
                if found:
                    break
                # an exact name ranks under artists that share a word with
                # it: look a little deeper for it
                for offset in range(0, (LABEL_ID_PAGES if group.exact else 1) * PAGE_SIZE, PAGE_SIZE):
                    items, total = self._page(pattern, offset)
                    for item in items:
                        label = item.get("label") or {}
                        if label.get("id") is not None and group.matches(_name(label)):
                            found.setdefault(str(label["id"]), None)
                    if found or len(items) < PAGE_SIZE or (isinstance(total, int) and offset + PAGE_SIZE >= total):
                        break
            return list(found)
        return self._cached(f"labelids:{group.name}:{'=' if group.exact else '~'}:{'|'.join(group.patterns)}",
                            self.settings.album_cache_ttl, make)

    def label_albums(self, label_id: str = "", name: str = "", offset: int = 0,
                     singles: bool = False, exclude_cd: bool = False) -> dict:
        """One label's catalogue, newest first: the label view, opened from a
        label printed on an album.  `label_id` is Qobuz's, from that album, or
        several comma-separated for the spellings of one label (the label
        cloud); without it the label is looked up by name: a configured group,
        else the exact name.

        Qobuz lists what is not an album yet: a pre-order (dated ahead, a
        track or two already streaming) and the tracks sent ahead of it, as
        releases of their own.  The first are left out, the second unless
        `singles`; `hidden` counts both in the pages read."""
        if offset < 0:
            raise QobuzError("offset must be non-negative")
        label_id = str(label_id or "").strip()
        ids = [i.strip() for i in label_id.split(",") if i.strip()]
        if any(not i.isdigit() for i in ids):
            raise QobuzError("label id must be numeric")
        if not ids:
            if not (name or "").strip():
                raise QobuzError("no label given")
            ids = self.label_ids(self.label_groups([name])[0])
            if not ids:
                return {"albums": [], "next_offset": 0, "more": False,
                        "label": {"id": "", "name": name.strip()},
                        "hidden": {"upcoming": 0, "singles": 0}}
        today = self._today().isoformat()
        cards, hidden, more, next_offset = [], {"upcoming": 0, "singles": 0}, True, offset
        for _ in range(DISCOVER_PAGES):
            items, more = self._label_releases(ids, next_offset + PAGE_SIZE)
            for item in items[next_offset:]:
                if item.get("streamable") is False:
                    continue
                card = album_card(item)
                if (card["date"] or "0000") > today or (item.get("release_date_stream") or "") > today:
                    hidden["upcoming"] += 1
                elif not singles and is_advance_single(card):
                    hidden["singles"] += 1
                elif not (exclude_cd and is_cd_quality(card)):
                    cards.append(card)
            next_offset += PAGE_SIZE
            if len(cards) >= self.settings.want or not more:
                break
        shown = next((c["label"] for c in cards if c["label"]), "") or (name or "").strip()
        return {"albums": cards, "next_offset": next_offset, "more": more,
                "label": {"id": label_id, "name": shown}, "hidden": hidden}

    def _label_page(self, label_id: str, offset: int) -> tuple[list[dict], int | None]:
        """One page of a label's albums, newest first, and the total Qobuz reports."""
        def make():
            data = self._call("label/get", {"label_id": label_id, "extra": "albums",
                                            "limit": PAGE_SIZE, "offset": offset})
            block = data.get("albums") or {}
            return block.get("items") or [], block.get("total")
        return self._cached(f"label:{label_id}:{offset}", self.settings.cache_ttl, make)

    def _label_releases(self, label_ids: list[str], end: int) -> tuple[list[dict], bool]:
        """The first `end` albums of several labels together, newest first, and
        whether any are left.  Each label's list is newest first already: they
        merge by always taking the newest head, reading a label's next page
        only when its head is used up (pages are cached, so a deeper call
        re-reads nothing)."""
        lists = {i: {"items": [], "at": 0, "done": False} for i in dict.fromkeys(label_ids)}

        def head(label_id: str) -> dict | None:
            s = lists[label_id]
            if s["at"] >= len(s["items"]) and not s["done"]:
                items, total = self._label_page(label_id, len(s["items"]))
                s["items"] += items
                s["done"] = not items or (len(s["items"]) >= total if isinstance(total, int)
                                          else len(items) < PAGE_SIZE)
            return s["items"][s["at"]] if s["at"] < len(s["items"]) else None

        merged, seen = [], set()
        while len(merged) < end:
            heads = [(album_date(item), label_id) for label_id in lists
                     if (item := head(label_id)) is not None]
            if not heads:
                return merged, False
            label_id = max(heads)[1]
            s = lists[label_id]
            item = s["items"][s["at"]]
            s["at"] += 1
            if str(item.get("id", "")) not in seen:
                seen.add(str(item.get("id", "")))
                merged.append(item)
        return merged, any(head(label_id) is not None for label_id in lists)

    def _page(self, query: str, offset: int) -> tuple[list[dict], int | None]:
        """One page of one query's albums, and the total Qobuz reports."""
        def make():
            data = self._call("catalog/search", {
                "query": query, "type": "albums", "limit": PAGE_SIZE, "offset": offset})
            block = data.get("albums") or {}
            return block.get("items") or [], block.get("total")
        return self._cached(f"page:{_fold(query)}:{offset}", self.settings.cache_ttl, make)

    def _read(self, pool, scans: list[dict], end: int, on_page=None) -> None:
        """Extend each query's album list to `end` albums, or to its last one.

        A query's first page comes first, alone: it gives the total, so no
        page past the end is ever asked for.  The rest go in parallel.  A
        first page that fails fails the search (it is the credentials, or the
        network); a later one only ends that query, with the error noted.
        `on_page()`, if given, is called (in this thread) as pages come in.
        A label's catalogue (a scan with "label_ids") is read in its own
        order, newest first, without what is not an album yet: pre-orders and
        the single tracks sent ahead of an album (see label_albums)."""
        today = self._today().isoformat()
        for scan in scans:
            if "label_ids" in scan and not scan["done"]:
                try:
                    items, more = self._label_releases(scan["label_ids"], end)
                except QobuzError as error:
                    scan["done"], scan["error"] = True, str(error)
                    continue
                scan["fetched"] = len(items)
                scan["items"] = [item for item in items
                                 if (album_date(item) or "0000") <= today
                                 and (item.get("release_date_stream") or "") <= today
                                 and not is_advance_single(album_card(item))]
                scan["done"] = not more
                scan["total"] = len(items) if not more else None
                if on_page:
                    on_page()
        scans = [s for s in scans if "label_ids" not in s]
        fresh = [s for s in scans if s["total"] is None and not s["done"]]
        for scan, (items, total) in zip(fresh, pool.map(
                lambda s: self._page(s["query"], 0), fresh)):
            scan["items"] = list(items)
            scan["total"] = total if total is not None else len(items)
            scan["done"] = len(items) < PAGE_SIZE or len(items) >= scan["total"]
        if fresh and on_page:
            on_page()

        jobs = [(scan, offset) for scan in scans if not scan["done"]
                for offset in range(len(scan["items"]), min(end, scan["total"]), PAGE_SIZE)]

        def fetch(job):
            scan, offset = job
            try:
                return self._page(scan["query"], offset)[0], ""
            except QobuzError as error:
                return None, str(error)

        for (scan, offset), (items, error) in zip(jobs, pool.map(fetch, jobs)):
            if scan["done"] or offset != len(scan["items"]):
                continue                      # an earlier page of it ended it
            if items is None:
                scan["done"], scan["error"] = True, error
                continue
            scan["items"].extend(items)
            if len(items) < PAGE_SIZE or len(scan["items"]) >= scan["total"]:
                scan["done"] = True
            if on_page:
                on_page()

    def record_played(self, album_id: str) -> bool:
        """Remember an album as played (see PlayedAlbums)."""
        if not self.played:
            return False
        raw = self._album_raw(str(album_id))
        return self.played.record(
            raw, album_performers((raw.get("tracks") or {}).get("items") or []))

    def track(self, track_id: str) -> dict:
        """One track and its album's card: what the player shows for the
        track playing (the cover, above all), whoever queued it."""
        track_id = str(track_id).strip()
        if not track_id.isdigit():
            raise QobuzError("bad track id")
        raw = self._cached("track:" + track_id, self.settings.album_cache_ttl,
                           lambda: self._call("track/get", {"track_id": track_id}))
        return {
            "id": track_id,
            "title": (raw.get("title") or "").strip(),
            "version": (raw.get("version") or "").strip(),
            "work": (raw.get("work") or "").strip(),
            "duration": raw.get("duration"),
            "composer": _name(raw.get("composer")),
            "performer": _name(raw.get("performer")),
            "album": album_card(raw.get("album") or {}),
        }

    def _album_raw(self, album_id: str) -> dict:
        return self._cached("album:" + album_id, self.settings.album_cache_ttl,
                            lambda: self._call("album/get", {"album_id": album_id}))

    def label_groups(self, names: list[str]) -> list[LabelGroup]:
        """The configured groups named in `names`; an unknown name is taken as
        a group of its own matching that one label name exactly, case aside
        (a label added by hand, or one seen in the results)."""
        known = {g.name.casefold(): g for g in self.settings.labels}
        groups = []
        for name in names:
            name = name.strip()
            if name:
                groups.append(known.get(name.casefold()) or LabelGroup(name, (_fold(name),), exact=True))
        return groups

    def _filter(self, scans: list[dict], groups: list[LabelGroup], lo: str, hi: str,
                awarded_ids: set[str] | None = None, exclude_cd: bool = False):
        """Merge the queries' albums, keeping each one's best position (the
        plain query's order is Qobuz's relevance; a label query's hits
        interleave by their own position), and apply the filters."""
        found: dict[str, tuple[int, dict]] = {}
        played = self.played.counts() if self.played else {}
        for scan in scans:
            for position, item in enumerate(scan["items"]):
                album_id = str(item.get("id", ""))
                if album_id and (album_id not in found or position < found[album_id][0]):
                    found[album_id] = (position, item)

        results, labels_seen, unstreamable = [], {}, 0
        for position, item in found.values():
            card = album_card(item)
            if exclude_cd and is_cd_quality(card):
                continue
            if awarded_ids is not None and card["id"] not in awarded_ids:
                continue
            # Kept, as Qobuz's own list keeps them, but marked: nothing to play.
            card["streamable"] = item.get("streamable") is not False
            if not card["streamable"]:
                unstreamable += 1
            if (lo or hi) and not card["date"]:
                continue
            if (lo and card["date"] < lo) or (hi and card["date"] > hi):
                continue
            if card["label"]:
                labels_seen[card["label"]] = labels_seen.get(card["label"], 0) + 1
            card["groups"] = [g.name for g in self.settings.labels if g.matches(card["label"])]
            if groups and not any(g.matches(card["label"]) for g in groups):
                continue
            card["rank"] = position
            if card["id"] in played:
                card["played"] = played[card["id"]]
            results.append(card)
        return results, labels_seen, unstreamable, len(found)

    def search(self, text: str = "", labels: list[str] | None = None,
               last_years: float | None = None, from_year: int | None = None,
               to_year: int | None = None, sort: str = "relevance",
               enrich: bool = True, scan: int | None = None, progress=None,
               awarded_only: bool = False, exclude_cd: bool = False) -> dict:
        """The search.  `progress(partial)`, if given, is handed the results as
        they come in, a few times a second, in their final order but without
        performers: {"partial": True, "results", "count", "considered", "sort"}."""
        text = (text or "").strip()
        groups = self.label_groups(labels or [])
        if not text and not groups:
            raise QobuzError("nothing to search for: type something or tick a label")
        if sort not in ("date", "relevance"):
            raise QobuzError(f"unknown sort '{sort}'")
        lo, hi = date_window(last_years, from_year, to_year, today=self._today())
        awarded_ids = (self.awarded.awarded_ids() if self.awarded else set()) if awarded_only else None

        # No words: a ticked label's own catalogue, all of it newest first,
        # rather than a text search for its name, which Qobuz's search hardly
        # matches (found 278 of Linn Records' 564 albums, then hit its 1000
        # cap).  A label whose id cannot be found is still searched by name.
        catalogues = {}
        if not text:
            for g in groups:
                ids = self.label_ids(g)
                if ids:
                    catalogues[g.name] = ids
        queries = ([text] if text else []) + [
            f"{text} {g.name}".strip() for g in groups if g.name not in catalogues]
        scans = [{"query": q, "items": [], "total": None, "done": False, "error": ""}
                 for q in queries] + [
            {"query": f"(label {name})", "label_ids": ids, "items": [], "total": None,
             "done": False, "error": ""} for name, ids in catalogues.items()]
        # With no filter, read Qobuz's list a page at a time. Short single-track
        # releases are ranked after other albums within the fetched results.
        # "Load more" reads the next page, like scrolling
        # in Qobuz's app).  The filters then work on that list, read deeper
        # at once since they thin it out.
        filtered = bool(groups or lo or hi or awarded_only or exclude_cd)
        if self.played and filtered:
            # Albums played before and matching the words: in the running
            # whatever depth Qobuz ranks them at.
            mine = self.played.matching(text)
            scans.append({"query": "(played before)", "items": mine, "total": len(mine),
                          "done": True, "error": ""})
        first = self.settings.scan if filtered else PAGE_SIZE
        depth = min(MAX_SCAN, max(PAGE_SIZE, int(scan or first)))

        def order(results):
            if sort == "date":
                results.sort(key=lambda c: (c["date"] or "0000", -c["rank"]), reverse=True)
            else:
                results.sort(key=lambda c: c["rank"])

        reported = [0.0]

        def report():
            now = time.monotonic()
            if now - reported[0] < PROGRESS_INTERVAL:
                return
            reported[0] = now
            partial, _, _, considered = self._filter(scans, groups, lo, hi, awarded_ids, exclude_cd)
            order(partial)
            self._mark_lowered(partial)
            partial.sort(key=lambda c: ("lowered" in c, is_short_single(c)))
            progress({"partial": True, "results": partial, "count": len(partial),
                      "considered": considered, "sort": sort})

        with ThreadPoolExecutor(max_workers=max(1, self.settings.workers)) as pool:
            while True:
                self._read(pool, scans, depth, report if progress else None)
                results, labels_seen, unstreamable, considered = self._filter(
                    scans, groups, lo, hi, awarded_ids, exclude_cd)
                if (not filtered or len(results) >= self.settings.want
                        or all(s["done"] for s in scans)
                        or depth >= max(self.settings.auto_scan, scan or 0)):
                    break
                depth = min(depth * 2, self.settings.auto_scan)

        order(results)

        # Lowered albums go to the end, in their order.  Marked once before
        # the performers are fetched (none are fetched for them) and again
        # after, when a lowered conductor may show up among them.
        self._mark_lowered(results)
        results.sort(key=lambda c: ("lowered" in c, is_short_single(c)))
        enriched = 0
        if enrich and results:
            head = [c for c in results if "lowered" not in c][:self.settings.max_enrich]
            with ThreadPoolExecutor(max_workers=max(1, self.settings.workers)) as pool:
                details = list(pool.map(self._details_quietly, [c["id"] for c in head]))
            for card, found in zip(head, details):
                if found is not None:
                    card["performers"] = found[0]
                    card["awards"] = self._awards_of(card, found[1])
                    card["rating"] = self.awarded.rating(card["id"]) if self.awarded else 0
                    enriched += 1
        order(results)
        self._mark_lowered(results)
        results.sort(key=lambda c: ("lowered" in c, is_short_single(c)))  # stable

        return {
            "query": text,
            "labels": [g.name for g in groups],
            "window": {"from": lo, "to": hi},
            "sort": sort,
            "awarded_only": awarded_only,
            "exclude_cd": exclude_cd,
            "results": results,
            "count": len(results),
            "considered": considered,
            "unstreamable": unstreamable,
            "lowered": sum(1 for c in results if "lowered" in c),
            "enriched": enriched,
            # How deep each query was read.  `more`: some query has albums
            # left; ask again with scan=next_scan to read them.
            "scan": depth,
            "more": not all(s["done"] for s in scans) and depth < MAX_SCAN,
            "next_scan": min(MAX_SCAN, depth * 2),
            "queries": [{"query": s["query"], "fetched": len(s["items"]),
                         "total": s["total"], "done": s["done"], "error": s["error"]}
                        for s in scans],
            # Label names in the date window, most frequent first: what can be
            # ticked or saved as a favourite, spelled the way Qobuz spells it.
            "labels_seen": [
                {"name": name, "count": count,
                 "groups": [g.name for g in self.settings.labels if g.matches(name)]}
                for name, count in sorted(labels_seen.items(), key=lambda kv: (-kv[1], kv[0]))],
        }

    def _mark_lowered(self, cards: list[dict]) -> None:
        if not self.lowered:
            return
        for card in cards:
            if "lowered" not in card:
                why = self.lowered.reason(card)
                if why:
                    card["lowered"] = why

    def _details_quietly(self, album_id: str) -> tuple[list[dict], list[dict]] | None:
        """A card's performers and awards, or None: one album failing to load
        must not cost the whole result list."""
        try:
            raw = self._album_raw(album_id)
        except QobuzError:
            return None
        return album_performers((raw.get("tracks") or {}).get("items") or []), album_awards(raw)

    def ratings(self, album_ids: list[str]) -> dict[str, int]:
        """The user's rating of each of these albums that has one."""
        if not self.awarded:
            return {}
        return {i: r for i in album_ids if (r := self.awarded.rating(i))}

    def awards(self, album_ids: list[str]) -> dict[str, list[dict]]:
        """The awards of each album (see album_awards), for the ones a search did
        not enrich: {id: [...]}.  An album that cannot be loaded is left out."""
        ids = list(dict.fromkeys(str(i).strip() for i in album_ids
                                 if re.fullmatch(r"[0-9A-Za-z]+", str(i).strip())))[:MAX_AWARD_IDS]
        with ThreadPoolExecutor(max_workers=max(1, self.settings.workers)) as pool:
            found = list(pool.map(self._details_quietly, ids))
        return {i: self._awards_of(album_card(self._album_raw(i)), f[1])
                for i, f in zip(ids, found) if f is not None}

    def _awards_of(self, card: dict, qobuz: list[dict]) -> list[dict]:
        """Qobuz's awards for a card, noted in the awarded list, with the
        user's own added."""
        if not self.awarded:
            return qobuz
        self.awarded.seen(card, qobuz)
        return self.awarded.merged(card["id"], qobuz)

    def cover_for(self, artist: str, album: str) -> str:
        """A cover for a local album that has none: the image of the Qobuz album
        whose title holds most of this one's words, by the same artist ("" when
        nothing is close enough).  Artist and title together first, then the
        title alone (Qobuz wants every word of a query; tags spell names their own way)."""
        title = _cover_words(album)
        if not title:
            return ""
        various = not artist.strip() or re.match(r"(?i)\s*(various|va\b)", artist)
        names = set() if various else {w for w in _cover_words(artist) if len(w) >= 3}
        # a long credit ("Le Concert des Nations, Direction: Jordi Savall") hides the album
        # from a query wanting all its words: the first name's surname alone next
        lead = "" if various else (re.split(r"[,;/&]", artist)[0].split() or [""])[-1]
        queries = [f"{'' if various else artist} {album}".strip()[:180],
                   f"{lead} {album}".strip()[:180], album.strip()[:180]]
        for query in dict.fromkeys(q for q in queries if q):
            items, _total = self._page(query, 0)
            best, best_score = None, 0.0
            for item in items[:30]:
                card = album_card(item)
                image = card.get("image_large") or card.get("image")
                if not image:
                    continue
                score = cover_match(title, names, card)
                if score > best_score:
                    best, best_score = image, score
            if best:
                return best
        return ""

    def album(self, album_id: str) -> dict:
        """One album with its tracks, performers and description."""
        album_id = str(album_id).strip()
        if not re.fullmatch(r"[0-9A-Za-z]+", album_id):
            raise QobuzError("bad album id")
        raw = self._album_raw(album_id)
        tracks = (raw.get("tracks") or {}).get("items") or []
        card = album_card(raw)
        card["groups"] = [g.name for g in self.settings.labels if g.matches(card["label"])]
        card["performers"] = album_performers(tracks, limit=12)
        card["description"] = _plain_text(raw.get("description") or "")
        card["copyright"] = raw.get("copyright") or ""
        card["streamable"] = raw.get("streamable") is not False
        # the digital booklet(s) and whatever else Qobuz attaches: plain links
        card["booklets"] = [{
            "name": (g.get("name") or "").strip() or "Booklet",
            "description": (g.get("description") or "").strip(),
            "url": g["url"],
        } for g in raw.get("goodies") or []
            if isinstance(g, dict) and str(g.get("url") or "").startswith("https://")]
        card["awards"] = self._awards_of(card, album_awards(raw))
        card["rating"] = self.awarded.rating(album_id) if self.awarded else 0
        card["upc"] = raw.get("upc") or ""
        card["release_type"] = raw.get("release_type") or raw.get("product_type") or ""
        card["media_count"] = raw.get("media_count")
        card["genres"] = [g for g in raw.get("genres_list") or [] if isinstance(g, str)]
        card["technical"] = raw.get("maximum_technical_specifications") or ""
        card["recording"] = _plain_text(raw.get("recording_information") or "")
        card["catchline"] = _plain_text(raw.get("catchline") or "")
        card["released_stream"] = raw.get("release_date_stream") or ""
        card["track_list"] = [{
            "id": str(t.get("id", "")),
            "title": (t.get("title") or "").strip(),
            "version": (t.get("version") or "").strip(),
            "work": (t.get("work") or "").strip(),
            "number": t.get("track_number"),
            "disc": t.get("media_number"),
            "duration": t.get("duration"),
            "composer": _name(t.get("composer")),
            "performer": _name(t.get("performer")),
            "streamable": t.get("streamable") is not False,
        } for t in tracks]
        return card

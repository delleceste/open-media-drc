"""Music magazines' recommendations, read from uploaded issues by the configured AI.

Issues (Gramophone, Diapason, BBC Music Magazine, ...) are uploaded as PDFs.  A
background job reads each one: the AI recognises the magazine and its cover month,
then reads the review pages for the recordings the magazine recommends (editors'
choices, awards, enthusiastic reviews; mixed and bad reviews are left out) and
writes, in English, a short artistic and a short sound summary of each.  Each
recommendation is looked up on Qobuz so it can be played.  Recommendations of the
same recording in different magazines are cross-referenced, and the month's
document (digest.md) puts the ones they agree on first.

    <root>/inbox/<upload>.pdf          uploaded, not read yet (or reading failed)
    <root>/<YYYY>/<MM>/<issue>.pdf     the issue, filed under its cover month
    <root>/<YYYY>/<MM>/<issue>.json    what was read from it
    <root>/<YYYY>/<MM>/digest.json     the shared verdicts of the agreed picks
    <root>/<YYYY>/<MM>/digest.md       the month's document

Magazines review the same release a month or two apart, so agreement is counted
over the issues of the two months either side as well; a month lists the
recordings reviewed in its own issues.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import qobuz_ai
from qobuz_ai import AIError
from qobuz_search import QobuzError, is_advance_single

MAX_UPLOAD = 400 * 1024 * 1024
FREE_MARGIN = 1024 * 1024 * 1024        # never fill the disk the archive is on
MAX_TEXT = 300_000                       # review pages sent per issue, characters
CHUNK = 55_000                           # per AI call
WINDOW = 2                               # months either side counted as agreement
MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December")
_MONTH_WORDS = {
    1: "january janvier januar gennaio enero jan janv", 2: "february fevrier februar febbraio febrero feb fevr",
    3: "march mars marz marzo mar", 4: "april avril aprile abril apr avr",
    5: "may mai maggio mayo", 6: "june juin juni giugno junio jun",
    7: "july juillet juli luglio julio jul juil", 8: "august aout agosto aug",
    9: "september septembre settembre septiembre sep sept", 10: "october octobre oktober ottobre octubre oct okt",
    11: "november novembre noviembre nov", 12: "december decembre dezember dicembre diciembre dec dez"}
# A page naming one of these is read whatever else it holds: it lists the month's choices.
AWARD = re.compile(
    r"editor[’'`]?s[’'`]?\s+choice|recording\s+of\s+the\s+month|disc\s+of\s+the\s+month|diapason\s*d[’'`]\s*or"
    r"|\bchocs?\b|disques?\s+du\s+mois|stern\s+des\s+monats|cinq\s+diapasons|gramophone\s+choice"
    r"|\bclef\s+resmusica|★\s*★\s*★\s*★\s*★", re.I)
# What a review page is full of, in the magazines' languages.
REVIEW = re.compile(
    r"\b(?:record(?:ing|ed)|sound|engineer|balance|acoustic|enregistr\w*|prise\s+de\s+son|aufnahme|klang"
    r"|registrazione|orchestr\w*|symphon\w*|sinfoni\w*|concerto|konzert|sonat\w*|quartet\w*|quatuor"
    r"|piano|violin\w*|violon\w*|cello|violoncelle|soprano|mezzo|baritone?|tenor|conduct\w*|chef"
    r"|dirig\w*|opera|op[ée]ra|lieder|songs?|m[ée]lodies|cantat\w*|motets?|messe|mass|requiem"
    r"|hyperion|chandos|bis|harmonia\s+mundi|alpha|pentatone|decca|deutsche\s+grammophon|erato|warner"
    r"|sony|naxos|ecm|linn|channel|ondine|signum|onyx|orfeo|cpo|ricercar|apart[ée]|mirare|evidence"
    r"|la\s+dolce\s+volta|outhere|glossa|arcana|accent|challenge|capriccio|chateau|ramée|aparte|naive|naïve)\b",
    re.I)
CATALOGUE = re.compile(r"\b[A-Z]{2,6}[ -]?\d{3,7}\b")
# A magazine's top distinction for the month (or the year): the Diapason d'or, a
# Recording of the Month, a Choc, an annual award.  Its editors' many choices are not;
# nor is an archive or reissue section's own pick of the month.
TOP_AWARD = re.compile(
    r"diapason\s*d\W?\s*or\b|\b(?:recording|disc|record|album|cd|choice)\s+of\s+the\s+(?:month|year)\b"
    r"|\baward\b|\bchoc\b|\bstern\s+des\s+monats\b|\bdu\s+mois\b|\bdel\s+mes[e]?\b|\bsupersonic\b"
    r"|\bjoya\b|\bpreis\s+der\s+deutschen\s+schallplattenkritik\b", re.I)
NOT_TOP = re.compile(r"\b(?:archive|reissue|historic(?:al)?|r[ée][ée]dition|nomin\w*|shortlist\w*)\b", re.I)

PICK_FIELDS = ("composer", "works", "performers", "label", "catalogue", "album_title", "award",
               "rating", "artistic", "sound", "reviewer")
PICKS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"picks": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "properties": {**{key: {"type": "string"} for key in PICK_FIELDS},
                       "artistic_score": {"type": "integer"}, "sound_score": {"type": "integer"},
                       "sound_exceptional": {"type": "boolean"}, "page": {"type": "integer"}},
        "required": [*PICK_FIELDS, "artistic_score", "sound_score", "sound_exceptional", "page"]}}},
    "required": ["picks"]}
ISSUE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"magazine": {"type": "string"}, "language": {"type": "string"},
                   "year": {"type": "integer"}, "month": {"type": "integer"}, "issue": {"type": "string"},
                   "months_covered": {"type": "integer"}},
    "required": ["magazine", "language", "year", "month", "issue", "months_covered"]}
CONSENSUS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "properties": {"key": {"type": "string"}, "artistic": {"type": "string"}, "sound": {"type": "string"}},
        "required": ["key", "artistic", "sound"]}}},
    "required": ["verdicts"]}
# The card fields kept for a recommendation found on Qobuz (qobuz_search.album_card).
CARD_FIELDS = ("id", "title", "version", "artist", "composer", "label", "label_id", "genre", "date",
               "year", "image", "image_large", "tracks", "duration", "bits", "rate", "url", "streamable")

_lock = threading.Lock()
_job = {"running": False, "items": [], "detail": "", "error": "", "finished": 0}
_cancel = threading.Event()
# A recommendation not on Qobuz yet, or only as a one-track advance single, is looked
# up again when its month is shown, at most once a day: the album often follows.
REMATCH_AFTER = 24 * 3600
_refreshing: dict[str, int] = {}          # month -> recommendations being looked up again


class MagazineError(QobuzError):
    pass


# ── where ────────────────────────────────────────────────────────────────────

def root_dir(configured: str, state_dir: str) -> Path:
    return Path(configured).expanduser() if configured else Path(state_dir) / "magazines"


# Where the library was last read, kept in the state dir (on /home, not on the library's
# own disk): when the folder goes away (a USB disk unplugged, reset or not mounted) the
# view says where it was and what is wrong, instead of showing an empty library.
SEEN_FILE = "magazines-seen.json"


def _mounts() -> list[tuple[str, str]]:
    """(mount point, device) of every mounted file system, longest mount point first."""
    out = []
    try:
        with open("/proc/self/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    out.append((parts[1].replace("\\040", " "), parts[0]))
    except OSError:                              # FreeBSD: no /proc; mount -p lists them
        try:
            text = subprocess.run(["mount", "-p"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            text = ""
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                out.append((parts[1], parts[0]))
    return sorted(out, key=lambda m: len(m[0]), reverse=True)


def _mount_of(path: Path, mounts: list[tuple[str, str]]) -> tuple[str, str]:
    text = str(path)
    for point, device in mounts:
        if point == "/" or text == point or text.startswith(point.rstrip("/") + "/"):
            return point, device
    return "/", ""


def _issue_count(root: Path) -> int:
    return sum(1 for p in root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.json") if p.name != "digest.json")


def _when(stamp) -> str:
    try:
        return time.strftime("%d %b %Y %H:%M", time.localtime(float(stamp)))
    except (TypeError, ValueError, OverflowError):
        return "an unknown time"


def availability(root: Path, state_dir: str) -> dict:
    """{"ok": True} when the library folder can be read (and then where it is is remembered);
    else {"ok": False, "error": what is wrong, where the library was and where it is expected}.
    A folder never seen before that does not exist yet is fine: the first upload makes it."""
    seen_path = Path(state_dir) / SEEN_FILE
    try:
        seen = json.loads(seen_path.read_text())
        if not isinstance(seen, dict) or not seen.get("root"):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    mounts = _mounts()
    problem = ""
    try:
        os.listdir(root)
    except FileNotFoundError:
        problem = "missing"
    except OSError as error:
        problem = error.strerror or str(error)
    if not problem:
        count = _issue_count(root)
        if count or not seen:
            point, device = _mount_of(root, mounts)
            record = {"root": str(root), "issues": count, "mount": point, "device": device}
            if {k: seen.get(k) for k in record} != record or time.time() - float(seen.get("at") or 0) > 3600:
                try:
                    qobuz_ai._write_json(seen_path, {**record, "at": time.time()})
                except OSError:
                    pass
        if not count and seen and seen.get("issues") and seen["root"] != str(root):
            return {"ok": True, "notice": (
                f"The magazine library was in {seen['root']} ({seen['issues']} issues, last read on "
                f"{_when(seen.get('at'))}); the app now looks in {root}, which holds none. "
                "Check magazine_dir in [qobuz_search].")}
        return {"ok": True}
    if problem == "missing" and not seen:
        return {"ok": True}
    was = seen.get("root") or str(root)
    if was == str(root):
        where = f"It is expected in {root}"
    else:
        where = f"It was in {was}; the app now expects it in {root}"
    if seen.get("issues"):
        where += f" (last read on {_when(seen.get('at'))}, {seen['issues']} issues)"
    point, device = seen.get("mount") or "", seen.get("device") or ""
    current = dict((p, d) for p, d in mounts)
    if point and point != "/" and point not in current:
        cause = f"nothing is mounted at {point}: is the disk connected and mounted?"
    elif point and point != "/" and device.startswith("/dev/") and not os.path.exists(device):
        cause = (f"the disk mounted at {point} ({device}) has disappeared: it was disconnected or reset. "
                 f"Mount it again at {point}.")
    elif point and point != "/" and current.get(point) not in (None, device):
        cause = (f"{point} is now {current[point]}, not {device} as before: the disk reconnected under "
                 "another name; mount it again.")
    elif problem == "missing":
        cause = "that folder does not exist."
    else:
        cause = f"the folder cannot be read ({problem})."
        if point and point != "/":
            cause += f" The disk mounted at {point} is not responding."
    return {"ok": False, "folder": str(root), "was": was,
            "error": f"The magazine library is not available. {where}, but {cause}"}


def require(root: Path, state_dir: str) -> None:
    """Refuse to write into a library that is not there (an upload would land on the bare
    mount point, on the system disk)."""
    state = availability(root, state_dir)
    if not state["ok"]:
        raise MagazineError(state["error"])


def _month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _month_dir(root: Path, key: str) -> Path:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", key or ""):
        raise MagazineError("Invalid month.")
    return root / key[:4] / key[5:]


def month_label(key: str) -> str:
    return f"{MONTH_NAMES[int(key[5:]) - 1]} {key[:4]}"


def _shift(key: str, months: int) -> str:
    n = int(key[:4]) * 12 + int(key[5:]) - 1 + months
    return _month_key(n // 12, n % 12 + 1)


# ── shared with the other boxes ─────────────────────────────────────────────
# What was read from the issues -- never the PDFs -- rides along with the DR log's
# git sync (dr_sync.GitSync extras): this box writes magazines/<box>.jsonl in the
# shared clone, one row per issue and one per month's shared verdicts, and reads
# the other boxes' files from it.  Their issues join this box's months; an issue
# read on two boxes counts once (this box's own copy, else the newest).
_share = {"dir": "", "box": "", "trigger": None, "cache": {}}


def set_share(folder: str, box: str, trigger=None) -> None:
    """`folder`: the shared clone's magazines/; `trigger()` asks for a sync soon."""
    _share.update(dir=folder or "", box=box or "", trigger=trigger, cache={})


def _shared_changed() -> None:
    if _share["trigger"]:
        try:
            _share["trigger"]()
        except Exception:                # noqa: BLE001 - shared at the next round anyway
            pass


def export_rows(root: Path) -> list[dict]:
    """This box's own issues and verdicts, as the sync writes them."""
    rows = []
    for key in months(root, shared=False):
        for issue in issues(root, key, shared=False):
            row = {k: v for k, v in issue.items() if k not in ("month_key", "box", "remote")}
            rows.append({**row, "kind": "issue", "month": key})   # the key, not the issue's own month number
        verdicts = (_digest(root, key, shared=False).get("verdicts") or {})
        if verdicts:
            rows.append({"kind": "verdicts", "month": key, "verdicts": verdicts})
    return rows


def _remote() -> dict:
    """The other boxes' rows: {"issues": {month: [issue]}, "verdicts": {month: {...}}}."""
    folder = _share["dir"]
    found = {"issues": {}, "verdicts": {}}
    if not folder or not os.path.isdir(folder):
        return found
    for name in sorted(os.listdir(folder)):
        box, ext = os.path.splitext(name)
        if ext != ".jsonl" or box == _share["box"] or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", box):
            continue
        path = os.path.join(folder, name)
        try:
            stamp = os.stat(path).st_mtime_ns
            cached = _share["cache"].get(box)
            if not cached or cached[0] != stamp:
                rows = []
                with open(path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(row.get("month"))):
                            rows.append(row)
                _share["cache"][box] = cached = (stamp, rows)
        except OSError:
            continue
        for row in cached[1]:
            if row.get("kind") == "issue" and isinstance(row.get("picks"), list) and re.fullmatch(
                    r"[a-z0-9-]{1,90}", str(row.get("slug"))):
                issue = {k: v for k, v in row.items() if k not in ("kind", "month")}
                found["issues"].setdefault(row["month"], []).append({**issue, "box": box, "remote": True})
            elif row.get("kind") == "verdicts" and isinstance(row.get("verdicts"), dict):
                found["verdicts"].setdefault(row["month"], {}).update(row["verdicts"])
    return found


# Issues dated by a season or by two months ("Été 2026", "July/August", "Sommer"): such an
# issue is filed under its first month and shown in each month it covers.
_SPAN_WORDS = re.compile(r"\b(?:ete|summer|sommer|estate|verano|hiver|winter|inverno|invierno)\b")


def months_covered(issue: dict) -> int:
    """How many months an issue covers: as recognised when it was read, else told from
    how it is named ("Été 2026", "Juillet-Août", "July/August"); 1 to 3."""
    given = issue.get("covers")
    if type(given) is int and 1 <= given <= 3:
        return given
    text = _fold(f"{issue.get('issue', '')} {issue.get('uploaded', '')}").replace("_", " ")
    named = [n for n, words in _MONTH_WORDS.items() for w in words.split() if re.search(rf"\b{w}\b", text)]
    if len(set(named)) >= 2:
        first, last = min(named), max(named)
        return max(1, min(3, last - first + 1 if last - first < 6 else 12 - last + first + 1))
    return 2 if _SPAN_WORDS.search(text) else 1


def span_label(key: str, count: int) -> str:
    """"Jul–Aug" for a two-month issue filed under July; "" for a single month."""
    if count <= 1:
        return ""
    short = lambda k: MONTH_NAMES[int(k[5:]) - 1][:3]  # noqa: E731
    return f"{short(key)}–{short(_shift(key, count - 1))}"


def months(root: Path, shared: bool = True) -> list[str]:
    """The months holding read issues (this box's and, `shared`, the others'), each month a
    multi-month issue covers included, newest first."""
    filed = set(_remote()["issues"]) if shared else set()
    for path in root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.json"):
        if path.name != "digest.json":
            filed.add(f"{path.parent.parent.name}-{path.parent.name}")
    filed = {m for m in filed if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m)}
    found = set(filed)
    if shared:
        for key in filed:
            for issue in issues(root, key, shared=True):
                found.update(_shift(key, n) for n in range(months_covered(issue)))
    return sorted(found, reverse=True)


def month_issues(root: Path, key: str) -> list[dict]:
    """The issues shown in a month: the ones filed under it, and a two- or three-month
    issue filed under one of the months before that also covers this one."""
    out = issues(root, key, shared=True)
    for back in (1, 2):
        earlier = _shift(key, -back)
        out += [i for i in issues(root, earlier, shared=True) if months_covered(i) > back]
    return out


def issues(root: Path, key: str, shared: bool = False) -> list[dict]:
    """This month's issues read on this box; `shared`: with the other boxes' too."""
    folder = _month_dir(root, key)
    out = []
    for path in sorted(folder.glob("*.json")):
        if path.name == "digest.json":
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("picks"), list):
            data["month_key"] = key
            out.append(data)
    if shared:
        own = {i.get("slug") for i in out}
        newest: dict[str, dict] = {}
        for issue in _remote()["issues"].get(key, []):
            if issue["slug"] in own:
                continue
            if issue["slug"] not in newest or (issue.get("read_at") or 0) > (newest[issue["slug"]].get("read_at") or 0):
                newest[issue["slug"]] = issue
        out += [{**i, "month_key": key} for _, i in sorted(newest.items())]
    return out


def inbox(root: Path) -> list[Path]:
    return sorted((root / "inbox").glob("*.pdf"))


# The magazines' own names, whatever the AI or a file name calls them ("BBC Music",
# "Gramophone Magazine UK", "DIAPASON N° 745"): one name per magazine, so its
# issues file alike and two spellings never count as two magazines agreeing.
KNOWN_MAGAZINES = (
    (r"\bgramophone\b", "Gramophone"), (r"\bdiapason\b", "Diapason"),
    (r"\bbbc\b", "BBC Music Magazine"), (r"\bclassica\b", "Classica"),
    (r"\bfono\s*forum\b", "Fono Forum"), (r"\bfanfare\b", "Fanfare"),
    (r"\bamerican\s+record\s+guide\b", "American Record Guide"), (r"\bpizzicato\b", "Pizzicato"),
    (r"\bopernwelt\b", "Opernwelt"), (r"\bcrescendo\b", "Crescendo"), (r"\bamadeus\b", "Amadeus"),
    (r"\bmusica\b", "Musica"), (r"\bscherzo\b", "Scherzo"), (r"\britmo\b", "Ritmo"),
    (r"\blimelight\b", "Limelight"), (r"\bstereophile\b", "Stereophile"),
    (r"\babsolute\s+sound\b", "The Absolute Sound"), (r"\bhi\W?fi\s+news\b", "Hi-Fi News"),
    (r"\bresmusica\b", "ResMusica"), (r"\bopera\s+magazine\b|^opera$", "Opera"))


# The mark a magazine leaves on a recommendation's cover.
MAGAZINE_MARKS = {"Gramophone": "G", "Diapason": "D", "BBC Music Magazine": "BBC", "Classica": "C",
                  "Fono Forum": "FF", "Fanfare": "F", "American Record Guide": "ARG", "Pizzicato": "P",
                  "Opernwelt": "OW", "Crescendo": "Cr", "Amadeus": "A", "Musica": "M", "Scherzo": "S",
                  "Ritmo": "R", "Limelight": "L", "Stereophile": "SP", "The Absolute Sound": "TAS",
                  "Hi-Fi News": "HFN", "ResMusica": "RM", "Opera": "O"}


def top_award(award: str) -> bool:
    """Whether a review's award is its magazine's top one of the month (Diapason d'or,
    Recording of the Month, ...), not one of its many editors' choices."""
    return bool(award) and bool(TOP_AWARD.search(award)) and not NOT_TOP.search(award)


def magazine_mark(name: str) -> str:
    """"G" for Gramophone, "BBC" for BBC Music Magazine; another one's initials."""
    canonical = canonical_magazine(name)
    if canonical in MAGAZINE_MARKS:
        return MAGAZINE_MARKS[canonical]
    words = [w for w in re.findall(r"[^\W\d_]+", canonical) if w.lower() not in ("the", "le", "la", "der", "die", "il")]
    return "".join(w[0].upper() for w in words)[:3] or "?"


def canonical_magazine(name: str) -> str:
    """One name per magazine; an unknown one is cleaned of issue numbers, dates and
    "magazine", and capitalised as it was written (or title-cased if all one case)."""
    folded = _fold(name).replace("_", " ")
    for pattern, canonical in KNOWN_MAGAZINES:
        if re.search(pattern, folded.strip()):
            return canonical
    months = "|".join(w for words in _MONTH_WORDS.values() for w in words.split())
    text = re.sub(r"\b(?:n[°o]\.?|no\.?|nr\.?|issue|num[eé]ro)\s*\d+\b|\b(?:19|20)\d\d\b|\b\d+\b", " ", name or "", flags=re.I)
    text = re.sub(rf"\b(?:{months})\b\.?", " ", text, flags=re.I)
    text = re.sub(r"\b(?:magazine|uk|edition|pdf)\b", " ", text, flags=re.I)
    text = re.sub(r"[_\s\-–—·|/,.]+", " ", text).strip(" -")
    if not text:
        return "Magazine"
    return text.title() if text.isupper() or text.islower() else text


def issue_slug(magazine: str, key: str) -> str:
    """The issue's file name: <magazine>-<YYYY>-<MM>, lower case ASCII and hyphens."""
    return f"{_safe(canonical_magazine(magazine), 50)}-{key}"


def _safe(text: str, limit: int = 60) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit] or "issue"


# ── upload ───────────────────────────────────────────────────────────────────

def check_space(root: Path, size: int | None) -> None:
    if size is not None and size > MAX_UPLOAD * 20:
        raise MagazineError("Upload fewer issues at once (at most 20, 400 MB each).")
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        raise MagazineError(f"The magazine folder {root} cannot be reached.") from None
    if free - (size or 0) < FREE_MARGIN:
        raise MagazineError(f"Not enough free space for the issues in {root} "
                            f"({free // (1024 * 1024)} MB free); set magazine_dir in [qobuz_search].")


def save_upload(root: Path, stream, filename: str) -> Path:
    """Write one uploaded PDF into the inbox; `stream` is a file-like object."""
    folder = root / "inbox"
    folder.mkdir(parents=True, exist_ok=True)
    stem = _safe(Path(filename or "issue").stem)
    target = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}-{stem}.pdf"
    fd, name = tempfile.mkstemp(prefix=".upload-", dir=folder)
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            head = stream.read(5)
            if head != b"%PDF-":
                raise MagazineError(f"{filename or 'The file'} is not a PDF.")
            out.write(head)
            size = len(head)
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                size += len(block)
                if size > MAX_UPLOAD:
                    raise MagazineError(f"{filename} is larger than 400 MB.")
                out.write(block)
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return target


def remove_upload(root: Path, name: str) -> bool:
    if not re.fullmatch(r"[0-9A-Za-z._-]{1,120}\.pdf", name or ""):
        raise MagazineError("Invalid file.")
    with _lock:
        if _job["running"] and any(i["file"] == name and i["state"] == "reading" for i in _job["items"]):
            raise MagazineError("That issue is being read; stop first.")
    path = root / "inbox" / name
    if not path.is_file():
        return False
    path.unlink()
    _ocr_cache(path).unlink(missing_ok=True)
    with _lock:
        _job["items"] = [i for i in _job["items"] if i["file"] != name]
    return True


def remove_issue(root: Path, key: str, slug: str) -> bool:
    if not re.fullmatch(r"[a-z0-9-]{1,90}", slug or ""):
        raise MagazineError("Invalid issue.")
    folder = _month_dir(root, key)
    found = False
    for path in (folder / f"{slug}.json", folder / f"{slug}.pdf"):
        if path.is_file():
            path.unlink()
            found = True
    if found:
        for near in range(-WINDOW, WINDOW + 1):
            near_key = _shift(key, near)
            if _month_dir(root, near_key).is_dir():
                write_document(root, near_key)
        _shared_changed()
        if not any(p.name != "digest.json" for p in folder.glob("*.json")):
            for leftover in ("digest.json", "digest.md"):
                (folder / leftover).unlink(missing_ok=True)
            for empty in (folder, folder.parent):
                try:
                    empty.rmdir()
                except OSError:
                    break
    return found


def pdf_path(root: Path, key: str, slug: str) -> Path:
    if not re.fullmatch(r"[a-z0-9-]{1,90}", slug or ""):
        raise MagazineError("Invalid issue.")
    path = _month_dir(root, key) / f"{slug}.pdf"
    if not path.is_file():
        raise MagazineError("That issue's PDF is not on the box.")
    return path


# ── reading an issue ─────────────────────────────────────────────────────────

# Scanned issues (pages as images, as digital editions often are) are read by OCR:
# one page at a time at the lowest priority on one thread, so the audio chain is never
# short of CPU.  About 9 s a page: a 130-page issue takes some 20 minutes.
OCR_DPI = 150
OCR_MAX_PAGES = 300
OCR_LANGUAGES = {"fra": r"\b(?:les|des|une|est|pour|dans|avec|sur|qui|par|du)\b",
                 "deu": r"\b(?:der|die|und|das|ist|mit|nicht|von|ein|eine|auf)\b",
                 "ita": r"\b(?:il|della|che|di|per|una|con|sono|gli|nel|del)\b",
                 "eng": r"\b(?:the|and|of|with|for|this|is|by|his|their|which)\b"}


def _ocr_cache(path: Path) -> Path:
    return path.with_name(path.name + ".ocr.json")


def _page_count(path: Path) -> int:
    try:
        out = subprocess.run(["pdfinfo", str(path)], capture_output=True, timeout=30).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return 0
    match = re.search(r"^Pages:\s+(\d+)", out, re.M)
    return int(match[1]) if match else 0


def _ocr_page(pdf: Path, number: int, languages: str, folder: str) -> str:
    image = Path(folder) / "page"
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    subprocess.run(["nice", "-n", "19", "pdftoppm", "-f", str(number), "-l", str(number), "-singlefile",
                    "-r", str(OCR_DPI), "-gray", str(pdf), str(image)], capture_output=True, timeout=120, check=True)
    result = subprocess.run(["nice", "-n", "19", "tesseract", str(image) + ".pgm", "stdout", "-l", languages],
                            capture_output=True, timeout=300, check=True, env=env)
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"\n{3,}", "\n\n", result.stdout.decode("utf-8", "replace"))).strip()


def ocr_pages(path: Path, cancel=None, progress=None) -> list[str]:
    """The text of a scanned PDF, page by page; pages read before a stop are kept
    beside the upload, so reading again goes on where it stopped."""
    try:
        installed = set(subprocess.run(["tesseract", "--list-langs"], capture_output=True, timeout=20,
                                       check=True).stdout.decode().split())
    except (OSError, subprocess.SubprocessError):
        raise MagazineError("This PDF is scanned (no text layer) and tesseract (OCR) is not installed.") from None
    usable = [lang for lang in OCR_LANGUAGES if lang in installed]
    if not usable:
        raise MagazineError("This PDF is scanned (no text layer): install tesseract's French or English data.")
    count = min(_page_count(path), OCR_MAX_PAGES)
    if not count:
        raise MagazineError("Could not read the PDF's pages.")
    cache = _ocr_cache(path)
    try:
        saved = json.loads(cache.read_text())
        pages = saved["pages"] if saved.get("count") == count else [None] * count
        languages = saved.get("languages") or ""
    except (OSError, ValueError, KeyError, AttributeError):
        pages, languages = [None] * count, ""
    with tempfile.TemporaryDirectory(prefix="omdrc-ocr-") as folder:
        for index in range(count):
            if pages[index] is not None:
                continue
            if cancel is not None and cancel.is_set():
                raise AIError("Reading stopped.")
            if progress:
                progress(f"Scanned issue: reading page {index + 1} of {count} (OCR)")
            try:
                if not languages:
                    # the cover and first page tell the language; English is always added
                    sample = " ".join(_ocr_page(path, n, "+".join(usable), folder).lower()
                                      for n in range(1, min(count, 2) + 1))
                    best = max(usable, key=lambda lang: len(re.findall(OCR_LANGUAGES[lang], sample)))
                    languages = "+".join(dict.fromkeys([best] + (["eng"] if "eng" in usable else [])))
                pages[index] = _ocr_page(path, index + 1, languages, folder)
            except (OSError, subprocess.SubprocessError):
                pages[index] = ""
            qobuz_ai._write_json(cache, {"count": count, "languages": languages, "pages": pages})
    return pages


def pdf_pages(path: Path) -> list[str]:
    """The text of each page, in reading order (a magazine's columns stay apart)."""
    try:
        result = subprocess.run(["nice", "-n", "19", "pdftotext", "-enc", "UTF-8", str(path), "-"],
                                capture_output=True, timeout=300, check=True)
    except FileNotFoundError:
        raise MagazineError("pdftotext (poppler) is not installed on the box.") from None
    except (OSError, subprocess.SubprocessError):
        raise MagazineError("Could not read the PDF's text.") from None
    text = result.stdout.decode("utf-8", errors="replace").replace("\x00", "")
    return [re.sub(r"[ \t]{2,}", " ", re.sub(r"\n{3,}", "\n\n", page)).strip() for page in text.split("\f")]


def _pdf_info(path: Path) -> str:
    try:
        out = subprocess.run(["pdfinfo", str(path)], capture_output=True, timeout=20).stdout
        return "\n".join(line for line in out.decode("utf-8", "replace").splitlines()
                         if line.split(":", 1)[0] in ("Title", "Subject", "Author", "CreationDate"))[:600]
    except (OSError, subprocess.SubprocessError):
        return ""


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def guess_issue(filename: str, pages: list[str]) -> dict:
    """The month and year from the file name or the cover's text, without the AI."""
    for source in (filename, "\n".join(pages[:3])[:6000]):
        text = _fold(source).replace("_", " ")
        for match in re.finditer(r"\b([a-z]{3,10})\.?[\s_./-]*(20\d\d)\b", text):
            month = next((n for n, words in _MONTH_WORDS.items() if match[1] in words.split()), 0)
            if not month and match[1] in ("ete", "summer", "sommer", "estate", "verano"):
                month = 7                   # a summer issue: July and August
            if month:
                return {"year": int(match[2]), "month": month}
        match = re.search(r"\b(20\d\d)[-_.](0[1-9]|1[0-2])\b", text)
        if match:
            return {"year": int(match[1]), "month": int(match[2])}
    return {"year": 0, "month": 0}


def select_pages(pages: list[str], budget: int = MAX_TEXT) -> list[tuple[int, str]]:
    """The review pages, by their likeness to reviews, within `budget` characters:
    every page naming an award first, then the densest review pages."""
    scored = []
    for number, text in enumerate(pages, 1):
        if len(text) < 400:
            continue
        award = bool(AWARD.search(text))
        density = (len(REVIEW.findall(text)) + 2 * len(CATALOGUE.findall(text))) * 1000 / len(text)
        if award or density >= 4:
            scored.append((award, density, number, text))
    scored.sort(key=lambda s: (not s[0], -s[1]))
    chosen, used = [], 0
    for award, _density, number, text in scored:
        if used + len(text) > budget:
            continue
        chosen.append((number, text))
        used += len(text)
    return sorted(chosen)


def chunks(selected: list[tuple[int, str]], size: int = CHUNK) -> list[str]:
    parts, current = [], ""
    for number, text in selected:
        block = f"[Page {number}]\n{text[:size - 20]}\n\n"
        if current and len(current) + len(block) > size:
            parts.append(current)
            current = ""
        current += block
    if current:
        parts.append(current)
    return parts


def _structured(cfg, prompt, name, schema, cancel, post=None, max_tokens=12000, timeout=300):
    if cancel is not None and cancel.is_set():
        raise AIError("Reading stopped.")
    if post is not None:
        transport = post
    elif cfg["provider"] == "claude_account":
        transport = lambda config, body, limit: qobuz_ai._claude_post(config, body, limit, cancel=cancel)  # noqa: E731
    else:
        transport = qobuz_ai._post
    if cfg["provider"] == "openai":
        result = transport(cfg, {"model": cfg["model"], "store": False, "max_output_tokens": max_tokens,
                                 "input": prompt, "tools": [{"type": "function", "name": name, "strict": True,
                                                             "parameters": schema}],
                                 "tool_choice": {"type": "function", "name": name}}, timeout)
        calls = [x for x in result.get("output", []) if x.get("type") == "function_call" and x.get("name") == name]
        answer = qobuz_ai._json(calls[0].get("arguments", "")) if calls else {}
    else:
        result = transport(cfg, {"model": cfg["model"], "max_tokens": max_tokens,
                                 "messages": [{"role": "user", "content": prompt}],
                                 "tools": [{"name": name, "input_schema": schema}],
                                 "tool_choice": {"type": "tool", "name": name}}, timeout)
        calls = [x for x in result.get("content", []) if x.get("type") == "tool_use" and x.get("name") == name]
        answer = calls[0].get("input", {}) if calls else {}
    if cancel is not None and cancel.is_set():
        raise AIError("Reading stopped.")
    return answer if isinstance(answer, dict) else {}


def _ready(cfg):
    if cfg["provider"] == "claude_account" and not qobuz_ai.account_ready():
        raise AIError("Sign in to Claude Code on this server as the web service user first.")
    if cfg["provider"] != "claude_account" and not cfg["key"]:
        raise AIError("Add your API key in AI settings first.")


def identify(cfg, path: Path, original: str, pages: list[str], cancel=None, post=None) -> dict:
    guess = guess_issue(original, pages)
    first = "\n\n".join(f"[Page {n}]\n{p[:3000]}" for n, p in enumerate(pages[:4], 1))
    prompt = qobuz_ai._prompt(cfg["state_dir"], "magazine-identify",
                              file=f"File name: {original}\n{_pdf_info(path)}", pages=first)
    try:
        answer = _structured(cfg, prompt, "magazine_issue", ISSUE_SCHEMA, cancel, post, max_tokens=1000, timeout=180)
    except AIError as error:
        if "stopped" in str(error):
            raise
        answer = {}
    year, month = answer.get("year"), answer.get("month")
    if not (type(year) is int and 1950 <= year <= 2100 and type(month) is int and 1 <= month <= 12):
        year, month = guess["year"], guess["month"]
    magazine = canonical_magazine(str(answer.get("magazine") or "").strip()[:80] or Path(original).stem[:80])
    language = str(answer.get("language") or "").strip().lower()[:2]
    found = {"magazine": magazine, "language": language, "year": year, "month": month,
             "issue": str(answer.get("issue") or "").strip()[:120], "uploaded": original}
    given = answer.get("months_covered")
    found["covers"] = given if type(given) is int and 1 <= given <= 3 else months_covered(found)
    if found["covers"] == 1 and months_covered({**found, "covers": None}) > 1:
        found["covers"] = months_covered({**found, "covers": None})   # "Été" on the cover says more
    return found


def _clean_pick(raw: dict, pages: int) -> dict | None:
    if not isinstance(raw, dict):
        return None
    pick = {key: str(raw.get(key) or "").strip()[:2000 if key in ("artistic", "sound") else 400]
            for key in PICK_FIELDS}
    if not (pick["works"] or pick["album_title"]) or not (pick["performers"] or pick["composer"]):
        return None
    clamp = lambda v, lo: v if type(v) is int and lo <= v <= 10 else lo  # noqa: E731
    pick["artistic_score"] = clamp(raw.get("artistic_score"), 1)
    pick["sound_score"] = clamp(raw.get("sound_score"), 0)
    pick["sound_exceptional"] = raw.get("sound_exceptional") is True
    page = raw.get("page")
    pick["page"] = page if type(page) is int and 1 <= page <= pages else 0
    # Bad reviews never come through, whatever slipped into the answer.
    if pick["artistic_score"] < 6 and not pick["award"]:
        return None
    return pick


def extract(cfg, issue: dict, pages: list[str], cancel=None, post=None, progress=None) -> list[dict]:
    parts = chunks(select_pages(pages))
    if not parts:
        raise MagazineError("No review pages were found in this PDF (is it a scan without text?).")
    name = f"{issue['magazine']} ({issue['language'] or 'unknown language'}), " + (
        issue["issue"] or (month_label(_month_key(issue["year"], issue["month"])) if issue["month"] else ""))
    picks = []
    for n, part in enumerate(parts, 1):
        if progress:
            progress(f"Reading the recommendations, part {n} of {len(parts)}")
        prompt = qobuz_ai._prompt(cfg["state_dir"], "magazine-picks", magazine=name, pages=part)
        answer = _structured(cfg, prompt, "magazine_picks", PICKS_SCHEMA, cancel, post)
        for raw in answer.get("picks") if isinstance(answer.get("picks"), list) else []:
            pick = _clean_pick(raw, len(pages))
            if pick:
                picks.append(pick)
    # The same recording from a summary page and its review: keep the fuller one.
    kept: list[dict] = []
    for pick in picks:
        twin = next((k for k in kept if same_recording(k, pick)), None)
        if twin is None:
            kept.append(pick)
        else:
            richer = pick if len(pick["artistic"]) + len(pick["sound"]) > len(twin["artistic"]) + len(twin["sound"]) else twin
            merged = {**richer, "award": twin["award"] or pick["award"], "rating": twin["rating"] or pick["rating"],
                      "artistic_score": max(twin["artistic_score"], pick["artistic_score"]),
                      "sound_score": max(twin["sound_score"], pick["sound_score"]),
                      "sound_exceptional": twin["sound_exceptional"] or pick["sound_exceptional"]}
            kept[kept.index(twin)] = merged
    return kept


# ── the same recording in two reviews ────────────────────────────────────────

_GENERIC = set("""orchestra orchestre orchester orchestre orquesta orchestra philharmonic philharmonie philharmoniker
symphony symphonique sinfonie sinfonieorchester chamber chambre kammer choir chorus choeur chor coro ensemble
quartet quatuor quartett trio consort players soloists singers band baroque barocca baroque academy academie
akademie national nationale radio de du des la le les the of and et und di del della von van der
piano violin cello soprano tenor baritone bass mezzo conductor direction dir various artists""".split())
_WORK_STOP = set("""no nr nos nrs op bwv kv k hob d rv in major minor dur moll majeur mineur and et und the de la le les des
du of for pour fur a an complete integrale works oeuvres werke vol volume sonata sonatas symphony symphonies
concerto concertos quartet quartets string piano music musique""".split())


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _fold(text))


# The roles magazines print after a name ("Pavel Kolesnikov pf", "Cyrille Dubois ten",
# "Bruno de Sá counterten"): never part of a name, never searched for.
ROLES = re.compile(
    r"(?<![\w-])(?:pf|pno|vn|vns|va|vas|vc|vcs|db|dbs|fl|fls|ob|obs|cl|cls|bn|bns|hn|hns|tpt|tpts|tbn|tba|perc"
    r"|hp|hpd|hpds|org|gtr|kbd|cond|sop|sops|mez|mezzo|contr|alt|ten|tens|bar|bass-bar|bbar|bass|counterten|ct"
    r"|narr|spkr|treb|voc|viols?|rec|recs|sax|acc|cimb|theorbo?|lute|dir|chbr|ens|pianos?|violins?|violas?|cellos?"
    r"|soprano|tenor|baritone|countertenor|conductor|piano|violon|violoncelle|chef|direction)(?![\w-])\.?")


def _people(performers: str) -> str:
    return re.sub(r"\s+", " ", ROLES.sub(" ", re.sub(r"\([^)]*\)", " ", performers or ""))).strip()


def _surnames(names: str) -> set[str]:
    text = _people(names)
    out = set()
    for part in re.split(r"[,;/&+]|\band\b|\bet\b|\bund\b|\bwith\b", text, flags=re.I):
        words = [w for w in _words(part) if len(w) >= 2 and w not in _GENERIC]
        if words:
            out.add(words[-1])
    return out


def _work_words(pick: dict) -> set[str]:
    return {w for w in _words(pick.get("works", "") + " " + pick.get("album_title", ""))
            if w not in _WORK_STOP and (len(w) >= 3 or w.isdigit())}


def _catalogue(pick: dict) -> str:
    value = re.sub(r"[^a-z0-9]", "", _fold(pick.get("catalogue", "")))
    return value if len(value) >= 5 and re.search(r"\d{3}", value) else ""


def same_recording(a: dict, b: dict) -> bool:
    qa, qb = (a.get("qobuz") or {}).get("id"), (b.get("qobuz") or {}).get("id")
    if qa and qb:
        return qa == qb
    ca, cb = _catalogue(a), _catalogue(b)
    if ca and cb and ca == cb:
        return True
    performers = _surnames(a.get("performers", "")) & _surnames(b.get("performers", ""))
    if not performers:
        return False
    composers_a, composers_b = _surnames(a.get("composer", "")), _surnames(b.get("composer", ""))
    if composers_a and composers_b and not composers_a & composers_b:
        return False
    wa, wb = _work_words(a), _work_words(b)
    if not wa or not wb:
        return bool(composers_a & composers_b)
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.3


# ── Qobuz ────────────────────────────────────────────────────────────────────

def _query(pick: dict) -> str:
    performers = _people(pick["performers"])
    names = [n.strip() for n in re.split(r"[,;/&]|\band\b|\bet\b|\bwith\b", performers) if n.strip()]
    # an orchestra and its conductor, a singer and the pianist: both are how Qobuz names the album
    lead = " ".join(names[:1] + [n.split()[-1] for n in names[1:2]])
    composer = re.split(r"[,;/&]", pick["composer"])[0].strip()
    composer = composer.split()[-1] if composer else ""
    title = pick["album_title"] or pick["works"]
    title = " ".join(w for w in re.sub(r"[^\w\s'-]", " ", title).split()[:5])
    return " ".join(x for x in (lead, composer, title if not composer or len(title) < 40 else "") if x)[:180]


def _card_score(card: dict, pick: dict, year: int) -> int:
    hay = _fold(" ".join(str(card.get(k) or "") for k in ("title", "version", "artist", "composer")))
    words = set(re.findall(r"[a-z0-9]+", hay))
    performers = _surnames(pick["performers"]) & words
    if not performers:
        return 0
    score = 3 * min(2, len(performers))
    if _surnames(pick["composer"]) & words:
        score += 2
    label_words = {w for w in _words(pick["label"]) if len(w) >= 3 and w not in ("records", "classics", "music")}
    if label_words & set(_words(card.get("label", ""))):
        score += 2
    works = _work_words(pick)
    stem = lambda w: w[:-1] if len(w) > 4 and w.endswith("s") else w  # noqa: E731 - Nocturne(s), Sonata(s)
    title = {stem(w) for w in _words(f"{card.get('title', '')} {card.get('version', '')}")}
    shared = {w for w in works if stem(w) in title}
    # the same artists in another of their albums (Bernstein's Nielsen symphonies for his
    # Nielsen clarinet concerto) is not the recording reviewed
    distinctive = {w for w in works if not w.isdigit()}
    score += min(4, len(shared)) if shared or not distinctive else -5
    card_year = card.get("year")
    if year and isinstance(card_year, int):
        score += 1 if card_year >= year - 2 else -2 if card_year < year - 6 else 0
    return score


def _queries(pick: dict) -> list[str]:
    """From the most precise to the broadest: Qobuz wants every word of a query, so a
    work's printed title ("Symphonies Nos 1-7") can hide the album a name finds."""
    composer = re.split(r"[,;/&]", pick["composer"])[0].strip()
    composer = composer.split()[-1] if composer else ""
    names = [n.strip() for n in re.split(r"[,;/&]|\band\b|\bet\b|\bwith\b", _people(pick["performers"]))
             if n.strip()]
    found = [_query(pick)] + [f"{n.split()[-1]} {composer}".strip() for n in reversed(names[:3])]
    if pick["album_title"]:
        found.append(f"{pick['album_title'][:80]} {names[0].split()[-1] if names else ''}".strip())
    return [q for i, q in enumerate(found) if q and q not in found[:i]][:4]


def find_on_qobuz(catalog, pick: dict, year: int) -> dict | None:
    """The album reviewed, as a result card.  When Qobuz has only a one-track advance
    single of it so far, that single, marked "partial": shown as incomplete, and looked
    up again a day later (refresh_matches) until the whole album comes."""
    single, single_score = None, 4
    for query in _queries(pick):
        try:
            answer = catalog.search(text=query, enrich=False, scan=50)
        except QobuzError:
            continue
        best, best_score = None, 4
        for card in answer.get("results", [])[:30]:
            if card.get("source") == "local" or card.get("streamable") is False or not card.get("id"):
                continue
            score = _card_score(card, pick, year)
            if is_advance_single(card):
                if score > single_score:
                    single, single_score = card, score
            elif score > best_score:
                best, best_score = card, score
        if best:
            return {k: best.get(k) for k in CARD_FIELDS}
    return {**{k: single.get(k) for k in CARD_FIELDS}, "partial": True} if single else None


def rematch(root: Path, key: str, catalog) -> int:
    """Look this month's recommendations up on Qobuz again (after the matching changed);
    no AI is asked.  Returns how many are found."""
    found = 0
    for issue in issues(root, key):
        for pick in issue["picks"]:
            if isinstance(pick, dict):
                pick["query"] = _query(pick)
                pick["qobuz"] = find_on_qobuz(catalog, pick, int(key[:4]))
                pick["matched_at"] = int(time.time())
                found += bool(pick["qobuz"])
        issue.pop("month_key", None)
        qobuz_ai._write_json(_month_dir(root, key) / f"{issue['slug']}.json", issue)
    write_document(root, key)
    _shared_changed()
    return found


def _incomplete(pick: dict, now: float) -> bool:
    card = pick.get("qobuz") or {}
    missing = not card.get("id") or card.get("partial") or card.get("tracks") == 1 or not card.get("image")
    return missing and now - (pick.get("matched_at") or 0) >= REMATCH_AFTER


def refresh_matches(root: Path, key: str, catalog_fn) -> int:
    """Look up again, in the background, this month's recommendations Qobuz did not
    have whole a day or more ago.  Returns how many are being looked up (0: none)."""
    now = time.time()
    with _lock:
        if key in _refreshing:
            return _refreshing[key]
        if _job["running"]:
            return 0                     # the reading job writes these files meanwhile
        pending = sum(_incomplete(p, now) for i in issues(root, key) for p in i["picks"] if isinstance(p, dict))
        if not pending:
            return 0
        _refreshing[key] = pending
    threading.Thread(target=_refresh, args=(root, key, catalog_fn), name="magazines-rematch", daemon=True).start()
    return pending


def _refresh(root: Path, key: str, catalog_fn):
    try:
        catalog, changed = catalog_fn(), False
        for issue in issues(root, key):
            found = {}
            for index, pick in enumerate(issue["picks"]):
                if isinstance(pick, dict) and _incomplete(pick, time.time()):
                    found[index] = find_on_qobuz(catalog, pick, int(key[:4]))
            if not found:
                continue
            path = _month_dir(root, key) / f"{issue['slug']}.json"
            with _lock:
                try:
                    current = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                if current.get("read_at") != issue.get("read_at"):
                    continue             # read again meanwhile: its own lookups are newer
                for index, card in found.items():
                    pick = current["picks"][index]
                    old = pick.get("qobuz") or {}
                    # a whole album found earlier is never traded for a single or for nothing
                    if card and not (card.get("partial") and old.get("id") and not old.get("partial")) \
                            or not old.get("id"):
                        pick["qobuz"] = card
                    changed |= (card or {}).get("id") != old.get("id")
                    pick["matched_at"] = int(time.time())
                qobuz_ai._write_json(path, current)
        if changed:
            write_document(root, key)
            _shared_changed()
            _log(f"{key}: Qobuz lookups refreshed")
    except Exception as error:           # noqa: BLE001 - a lookup is retried the next day
        _log(f"{key}: Qobuz lookups failed: {error!r}")
    finally:
        with _lock:
            _refreshing.pop(key, None)


# ── the job ──────────────────────────────────────────────────────────────────

def status(root: Path) -> dict:
    waiting = {p.name for p in inbox(root)} if root else set()
    with _lock:
        items = [dict(i) for i in _job["items"] if i["file"] in waiting or i["state"] in ("done", "error")]
        known = {i["file"] for i in items}
        items += [{"file": name, "name": _display(name), "state": "waiting", "detail": ""}
                  for name in sorted(waiting - known)]
        return {"running": _job["running"], "detail": _job["detail"], "error": _job["error"],
                "items": items, "finished": _job["finished"]}


def _display(name: str) -> str:
    return re.sub(r"^\d{8}-\d{6}-[0-9a-f]{6}-", "", name)


def _set(**values):
    with _lock:
        _job.update(values)


def _item(name: str, **values):
    with _lock:
        for item in _job["items"]:
            if item["file"] == name:
                item.update(values)


def start(root: Path, state_dir: str, catalog_fn, post=None) -> dict:
    """Read every PDF waiting in the inbox, one after another, in the background.
    Issues uploaded while a job runs join its queue."""
    files = inbox(root)
    if not files:
        raise MagazineError("No uploaded issue is waiting to be read.")
    cfg = qobuz_ai.configuration(state_dir)
    _ready(cfg)
    with _lock:
        running = _job["running"]
        if not running:
            _cancel.clear()
            _job.update(running=True, detail="Starting", error="", items=[])
        pending = {i["file"] for i in _job["items"] if i["state"] in ("queued", "reading")}
        _job["items"] = [i for i in _job["items"] if i["file"] not in {p.name for p in files} or i["file"] in pending]
        _job["items"] += [{"file": p.name, "name": _display(p.name), "state": "queued", "detail": ""}
                          for p in files if p.name not in pending]
    if not running:
        threading.Thread(target=_run, args=(root, cfg, catalog_fn, post), name="magazines", daemon=True).start()
    return {"started": True, "queued": running}


def stop() -> None:
    _cancel.set()


def _log(text: str) -> None:
    print(f"magazines: {text}", file=sys.stderr, flush=True)


def _next() -> str | None:
    with _lock:
        for item in _job["items"]:
            if item["state"] == "queued":
                item.update(state="reading", detail="Reading the PDF")
                return item["file"]
    return None


def _run(root: Path, cfg, catalog_fn, post):
    touched = set()
    try:
        while True:
            while not _cancel.is_set() and (name := _next()):
                path = root / "inbox" / name
                if not path.is_file():
                    _item(name, state="error", detail="The upload is no longer on the box.")
                    continue
                _log(f"reading {name}")
                try:
                    issue = read_issue(root, cfg, path, catalog_fn, cancel=_cancel, post=post,
                                       progress=lambda text, n=name: (_item(n, detail=text), _set(detail=text)))
                    touched.add(issue["month_key"])
                    _item(name, state="done", detail=f"{issue['magazine']}, {month_label(issue['month_key'])}: "
                          f"{len(issue['picks'])} recommendations", month=issue["month_key"])
                    _log(f"{name}: {issue.get('slug', issue['month_key'])}, {len(issue['picks'])} recommendations")
                except (QobuzError, OSError) as error:
                    stopped = _cancel.is_set()
                    _item(name, state="waiting" if stopped else "error",
                          detail="Stopped" if stopped else str(error)[:300])
                    _log(f"{name}: {'stopped' if stopped else error}")
            for key in sorted(touched):
                for near in range(-WINDOW, WINDOW + 1):
                    near_key = _shift(key, near)
                    if not _month_dir(root, near_key).is_dir() or _cancel.is_set():
                        continue
                    _set(detail=f"Cross-referencing {month_label(near_key)}")
                    try:
                        consensus(root, cfg, near_key, cancel=_cancel, post=post)
                    except (QobuzError, OSError) as error:
                        _set(error=f"Shared verdicts for {month_label(near_key)}: {str(error)[:200]}")
                        _log(f"shared verdicts {near_key}: {error}")
                    write_document(root, near_key)
            if touched:
                _shared_changed()
            touched.clear()
            with _lock:
                # an upload made meanwhile was queued: read it too, else this job ends here
                if _cancel.is_set() or not any(i["state"] == "queued" for i in _job["items"]):
                    for item in _job["items"]:
                        if item["state"] == "queued":
                            item.update(state="waiting", detail="Stopped")
                    _job.update(running=False, detail="Stopped" if _cancel.is_set() else "",
                                finished=int(time.time()))
                    return
    except Exception as error:      # noqa: BLE001 - never leave the job marked running
        _log(f"job failed: {error!r}")
        raise
    finally:
        with _lock:
            if _job["running"]:
                _job.update(running=False, detail="", finished=int(time.time()))


def read_issue(root: Path, cfg, path: Path, catalog_fn, cancel=None, post=None, progress=None,
               pages: list[str] | None = None) -> dict:
    """Read one uploaded PDF, file it under its month, and return what was read."""
    say = progress or (lambda text: None)
    original = _display(path.name)
    pages = pdf_pages(path) if pages is None else pages
    if not any(len(p) >= 400 for p in pages):
        pages = ocr_pages(path, cancel, say)
    if not any(len(p) >= 400 for p in pages):
        raise MagazineError("No readable text in this PDF, even by OCR.")
    say("Recognising the magazine and its month")
    issue = identify(cfg, path, original, pages, cancel, post)
    picks = extract(cfg, issue, pages, cancel, post, say)
    catalog = catalog_fn()
    for n, pick in enumerate(picks, 1):
        if cancel is not None and cancel.is_set():
            raise AIError("Reading stopped.")
        say(f"Finding the recordings on Qobuz, {n} of {len(picks)}")
        pick["query"] = _query(pick)
        pick["qobuz"] = find_on_qobuz(catalog, pick, issue["year"])
        pick["matched_at"] = int(time.time())
    if issue["month"]:
        key = _month_key(issue["year"], issue["month"])
        folder = _month_dir(root, key)
    else:
        key, folder = "", root / "undated"
    slug = issue_slug(issue["magazine"], key) if key else issue_slug(issue["magazine"], "undated-" + path.stem[16:22])
    folder.mkdir(parents=True, exist_ok=True)
    data = {**issue, "slug": slug, "uploaded": original, "pages": len(pages), "read_at": int(time.time()),
            "provider": cfg["provider"], "model": cfg["model"], "picks": picks}
    qobuz_ai._write_json(folder / f"{slug}.json", data)
    shutil.move(str(path), str(folder / f"{slug}.pdf"))
    _ocr_cache(path).unlink(missing_ok=True)
    if not key:
        raise MagazineError(f"Read {issue['magazine']}, but its month could not be recognised: "
                            f"filed under {folder}.")
    return {**data, "month_key": key}


# ── a month: the recommendations, cross-referenced ───────────────────────────

def _review(issue: dict, index: int, pick: dict) -> dict:
    return {"id": f"{issue['slug']}#{index}", "magazine": issue.get("magazine", ""), "month": issue["month_key"],
            "issue": issue.get("issue") or month_label(issue["month_key"]), "slug": issue["slug"],
            "box": issue.get("box", ""), "remote": bool(issue.get("remote")),
            "months": [_shift(issue["month_key"], n) for n in range(months_covered(issue))],
            **{k: pick.get(k) for k in ("award", "rating", "artistic", "sound", "reviewer", "page",
                                         "artistic_score", "sound_score", "sound_exceptional",
                                         "composer", "works", "performers", "label", "catalogue",
                                         "album_title", "query")},
            "qobuz": pick.get("qobuz")}


def clusters(root: Path, key: str) -> list[list[dict]]:
    """The recordings reviewed in this month's issues, each with every review of it
    within WINDOW months either side."""
    reviews = []
    for near in range(-WINDOW, WINDOW + 1):
        near_key = _shift(key, near)
        for issue in issues(root, near_key, shared=True):
            reviews += [_review(issue, i, p) for i, p in enumerate(issue["picks"]) if isinstance(p, dict)]
    groups: list[list[dict]] = []
    for review in reviews:
        hits = [g for g in groups if any(same_recording(r, review) for r in g)]
        if not hits:
            groups.append([review])
            continue
        merged = [review] + [r for g in hits for r in g]
        groups = [g for g in groups if g not in hits] + [merged]
    return [g for g in groups if any(key in r["months"] for r in g)]


def _signature(group: list[dict]) -> str:
    return hashlib.sha1("|".join(sorted(r["id"] for r in group)).encode()).hexdigest()[:16]


def _digest(root: Path, key: str, shared: bool = True) -> dict:
    """The month's shared verdicts made here; `shared`: and on the other boxes (ours first)."""
    try:
        data = json.loads((_month_dir(root, key) / "digest.json").read_text())
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    if shared:
        own = data.get("verdicts") if isinstance(data.get("verdicts"), dict) else {}
        data = {**data, "verdicts": {**_remote()["verdicts"].get(key, {}), **own}}
    return data


def entry(group: list[dict], key: str, verdicts: dict) -> dict:
    group = sorted(group, key=lambda r: (key not in r["months"], -(r["artistic_score"] or 0)))
    magazines = []
    for r in group:
        if r["magazine"] not in magazines:
            magazines.append(r["magazine"])
    sounds = [r["sound_score"] for r in group if r.get("sound_score")]
    quality = round(sum(sounds) / len(sounds), 1) if sounds else None
    lead = max(group, key=lambda r: (bool(r.get("qobuz")), key in r["months"], r["artistic_score"] or 0))
    card = dict(lead["qobuz"]) if lead.get("qobuz") else {
        "id": "", "title": lead.get("album_title") or lead.get("works") or "", "version": "",
        "artist": lead.get("performers", ""), "composer": lead.get("composer", ""), "label": lead.get("label", ""),
        "year": None, "image": "", "streamable": False}
    verdict = verdicts.get(_signature(group)) if len(magazines) > 1 else None
    best = max(group, key=lambda r: (r["artistic_score"] or 0, len(r["artistic"] or "")))
    sound_best = max(group, key=lambda r: (r["sound_score"] or 0, len(r["sound"] or "")))
    card["mag"] = {
        "key": _signature(group), "agreement": len(magazines), "magazines": magazines,
        "marks": [magazine_mark(name) for name in magazines],
        "awards": [f"{r['magazine']}: {r['award']}" for r in group if r.get("award")],
        # the magazines' top distinctions (Diapason d'or, Recording of the Month): first after the agreed
        "top": [f"{r['magazine']}: {r['award']}" for r in group if top_award(r.get("award") or "")],
        "top_marks": list(dict.fromkeys(magazine_mark(r["magazine"]) for r in group
                                        if top_award(r.get("award") or ""))),
        "quality": quality, "q": any(r.get("sound_exceptional") for r in group) or (quality or 0) >= 9,
        # the circle's colour: the sound as rated when a review describes it, else the performance
        "rating": quality if quality is not None else round(
            sum(r["artistic_score"] or 0 for r in group) / len(group), 1),
        "rating_basis": "sound" if quality is not None else "performance",
        "artistic": (verdict or {}).get("artistic") or best["artistic"],
        "sound": (verdict or {}).get("sound") or sound_best["sound"],
        "shared": bool(verdict), "query": lead.get("query") or "",
        "works": lead.get("works", ""), "performers": lead.get("performers", ""), "composer": lead.get("composer", ""),
        "reviews": [{k: r.get(k) for k in ("magazine", "issue", "month", "slug", "award", "rating", "artistic",
                                           "sound", "reviewer", "page", "artistic_score", "sound_score",
                                           "sound_exceptional", "catalogue", "box", "remote")} for r in group]}
    return card


def _rank(card: dict):
    """Agreement first; then a magazine's top distinction (Diapason d'or, Recording of the
    Month), the more of them the higher; then the circle's rating, so the colours run green
    to yellow (a Q first among equals); then awards and the performance's rating; a
    recording not on Qobuz after the ones that play."""
    m = card["mag"]
    scores = [r["artistic_score"] or 0 for r in m["reviews"]]
    return (-m["agreement"], -len(m["top_marks"]), -m["rating"], not m["q"], -len(m["awards"]), -sum(scores) / len(scores),
            not card.get("id"))


def month_view(root: Path, key: str) -> dict:
    verdicts = _digest(root, key).get("verdicts") or {}
    cards = sorted((entry(g, key, verdicts) for g in clusters(root, key)), key=_rank)
    shown = [{k: i.get(k) for k in ("slug", "magazine", "issue", "language", "uploaded", "pages", "read_at", "box")}
             | {"picks": len(i["picks"]), "remote": bool(i.get("remote")), "filed": i["month_key"],
                "span": span_label(i["month_key"], months_covered(i))} for i in month_issues(root, key)]
    return {"month": key, "label": month_label(key), "issues": shown, "entries": cards,
            "agreed": sum(1 for c in cards if c["mag"]["agreement"] > 1),
            "top": sum(1 for c in cards if c["mag"]["agreement"] == 1 and c["mag"]["top_marks"])}


# Every album a magazine recommends, by its Qobuz id: the badges the other lists show
# (search, chronology, discover).  Kept until an issue, a verdict or a shared row changes.
_badges_cache: dict = {"sig": None, "index": {}}
BADGE_FIELDS = ("agreement", "magazines", "marks", "awards", "top", "top_marks", "rating",
                "rating_basis", "quality", "q")


def _badges_signature(root: Path) -> tuple:
    files = []
    for path in root.glob("[0-9][0-9][0-9][0-9]/[0-1][0-9]/*.json"):
        try:
            files.append((str(path), path.stat().st_mtime_ns))
        except OSError:
            continue
    shared = []
    folder = _share["dir"]
    if folder and os.path.isdir(folder):
        for name in os.listdir(folder):
            try:
                shared.append((name, os.stat(os.path.join(folder, name)).st_mtime_ns))
            except OSError:
                continue
    return tuple(sorted(files)), tuple(sorted(shared))


def badges(root: Path) -> dict:
    """{qobuz album id: the magazines' badge}: where several months show the same album,
    the one most magazines agree on (then the one with a top award, then the latest)."""
    sig = _badges_signature(root)
    if sig == _badges_cache["sig"]:
        return _badges_cache["index"]
    index: dict = {}
    for key in months(root):
        for group in clusters(root, key):
            card = entry(group, key, {})
            if not card.get("id"):
                continue
            m = card["mag"]
            badge = {k: m[k] for k in BADGE_FIELDS} | {"month": key}
            old = index.get(str(card["id"]))
            if not old or (badge["agreement"], len(badge["top_marks"])) > (old["agreement"], len(old["top_marks"])):
                index[str(card["id"])] = badge
    _badges_cache.update(sig=sig, index=index)
    return index


def consensus(root: Path, cfg, key: str, cancel=None, post=None) -> None:
    """A shared English verdict for each recording more than one magazine recommends;
    kept by the set of reviews it was made from, so it is asked for once."""
    digest = _digest(root, key, shared=False)
    verdicts = digest.get("verdicts") if isinstance(digest.get("verdicts"), dict) else {}
    known = _digest(root, key)["verdicts"]          # another box may have written it already
    wanted = {}
    for group in clusters(root, key):
        if len({r["magazine"] for r in group}) < 2:
            continue
        sig = _signature(group)
        if sig in known:
            continue
        wanted[sig] = {"key": sig, "recording": {k: group[0].get(k) for k in ("composer", "works", "performers")},
                       "reviews": [{k: r.get(k) for k in ("magazine", "issue", "award", "rating", "artistic", "sound")}
                                   for r in group]}
    live = {_signature(g) for g in clusters(root, key)}
    verdicts = {k: v for k, v in verdicts.items() if k in live}
    if wanted:
        prompt = qobuz_ai._prompt(cfg["state_dir"], "magazine-consensus",
                                  data=json.dumps(list(wanted.values()), ensure_ascii=False)[:60000])
        answer = _structured(cfg, prompt, "magazine_consensus", CONSENSUS_SCHEMA, cancel, post)
        for v in answer.get("verdicts") if isinstance(answer.get("verdicts"), list) else []:
            if isinstance(v, dict) and v.get("key") in wanted and isinstance(v.get("artistic"), str):
                verdicts[v["key"]] = {"artistic": v["artistic"].strip()[:2000],
                                      "sound": str(v.get("sound") or "").strip()[:1500]}
    folder = _month_dir(root, key)
    folder.mkdir(parents=True, exist_ok=True)
    qobuz_ai._write_json(folder / "digest.json", {"verdicts": verdicts, "made_at": int(time.time())})


def document(root: Path, key: str) -> str:
    """The month's recommendations as a Markdown document, in English."""
    view = month_view(root, key)
    lines = [f"# Magazine recommendations — {view['label']}", ""]
    lines += ["Issues read: " + "; ".join(f"{i['magazine']} ({i['issue'] or view['label']}"
                                           + (f", {i['span']})" if i["span"] else ")")
                                           for i in view["issues"]), ""]
    lines += [f"Recordings recommended by more than one magazine come first. Agreement also counts the issues of "
              f"the {WINDOW} months before and after. Sound quality is the reviews' rating of the recording "
              "(depth, detail, soundstage, warmth), or the performance's when the review does not describe the "
              "sound, 10 being the best; Q marks a recording singled out for its sound.", ""]
    agreed = [c for c in view["entries"] if c["mag"]["agreement"] > 1]
    top = [c for c in view["entries"] if c["mag"]["agreement"] == 1 and c["mag"]["top_marks"]]
    single = [c for c in view["entries"] if c["mag"]["agreement"] == 1 and not c["mag"]["top_marks"]]
    for title, cards in (("Recommended by several magazines", agreed),
                         ("A magazine's top award: Diapason d'or, Recording of the Month", top),
                         ("Recommended by one magazine", single)):
        if not cards:
            continue
        lines += [f"## {title}", ""]
        for card in cards:
            m = card["mag"]
            head = " — ".join(x for x in (m["composer"], m["works"] or card.get("title"), m["performers"]) if x)
            lines.append(f"### {head}")
            facts = [", ".join(m["magazines"])]
            facts.append(f"{m['rating_basis']} {m['rating']}/10" + (" (Q: recording singled out)" if m["q"] else ""))
            if card.get("id"):
                facts.append(f"[Qobuz: {card.get('title')} — {card.get('artist')}]({card.get('url')})")
            else:
                facts.append("not found on Qobuz")
            lines += ["*" + " · ".join(facts) + "*", ""]
            if m["awards"]:
                lines += ["**Awards:** " + "; ".join(m["awards"]), ""]
            if m["shared"]:
                lines += [f"**Shared verdict:** {m['artistic']}", ""]
                if m["sound"]:
                    lines += [f"**Sound:** {m['sound']}", ""]
            for r in m["reviews"]:
                where = f"{r['magazine']}, {r['issue']}" + (f", p. {r['page']}" if r.get("page") else "")
                extra = " · ".join(x for x in (r.get("award"), r.get("rating"), r.get("reviewer")) if x)
                lines.append(f"- **{where}**" + (f" ({extra})" if extra else "") + f": {r.get('artistic') or ''}"
                             + (f" *Sound:* {r['sound']}" if r.get("sound") else ""))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_document(root: Path, key: str) -> str:
    text = document(root, key)
    folder = _month_dir(root, key)
    if folder.is_dir():
        fd, name = tempfile.mkstemp(prefix=".digest-", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(text)
            os.replace(name, folder / "digest.md")
        finally:
            if os.path.exists(name):
                os.unlink(name)
    return text

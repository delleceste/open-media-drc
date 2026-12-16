# omdrcctrl

## Configuration page

`/configuration` installs and removes audited room-correction designs and pins
physical audio cards by USB identity. The browser uploads one REW `.txts`
directory and its matching `.mdat`; the existing `new_filter_design.py` audit
remains authoritative and its combined output is streamed into the page. Live
installs archive the complete `.mdat` and required TXT/WAV inputs. Installation
never activates a design, and a running or saved design must be switched away
before removal.

Select the common parent of one `.txts`/`.mdat` pair to have the session field
filled automatically. A browser cannot inspect `../` after access was granted
only to the `.txts` directory, so selecting the export directory itself leaves
one explicit `.mdat` choice; both browser and server require its basename to
match exactly. This live installer is the normal operator workflow and must not
be followed by the command-line publication procedure. The page invokes that
same engine itself.

Every web publication first enters the persistent `[configuration] design_root`.
The page displays this server-configured authority above the upload form. If it
is already a Git work tree, it must be clean before publication and the
deployment commit is required before runtime installation; `--allow-uncommitted`
is not used. Otherwise it is an ordinary managed folder and the explicit
uncommitted/no-history mode is used. The privileged helper then verifies the bundle ID and
every named hash, renders runnable configs from the bound templates, writes the
manifest last, and the unprivileged verifier checks the installed copy again.
`site_root` is therefore derived runtime state rather than a second authority.

The web process runs as the audio user. Root-owned live sites and hardware
configuration need the fixed-purpose helper installed with the panel:

```sudoers
<AUDIO_USER> ALL=(root) NOPASSWD: /usr/local/libexec/omdrc/omdrc-config-helper *
```

The helper validates USB identities, selectors, canonical bundle IDs, hashes,
config derivation, and destination roots. On FreeBSD Apply updates the two `omdrc_audio_*` role keys,
reconciles the service, and verifies `/dev/dspX`. On Linux it resolves the
saved identity to the current ALSA card before every hotplug restore. Linux
capture selection remains disabled until the CD bridge has an ALSA backend.

There is no new login layer: mutations use same-origin and CSRF checks but keep
the control panel's trusted-LAN model. Never expose port 9090 to an untrusted
network.

## Bit-perfect check page

`/bitperfect` runs the USB wire tap from the browser and shows the bytes it
compared. It drives the same `scripts/bitperfect-*` tools a person would run by
hand, so it cannot produce a verdict the command line would not.

Five playback paths, because proving the host is not the same as proving the
box: `aplay` (delegated to `bitperfect-tap-{linux,freebsd}.sh` unchanged),
`mpd`, `mpd-http` (MPD's curl input plugin — structurally the Qobuz stream
path), `upnp` (upmpdcli discovered by SSDP and told to play the file itself),
and `live` (taps a real qobuzconnect2mpd stream and compares against the buffer
the renderer wrote — the page starts no playback of its own there, it arms the
tap and asks you to start the track in Qobuz). The renderer-driven modes also report whether the renderer
changed MPD's volume or replaygain, which breaks bit-perfection without
altering a byte of the source. Test material is either the generated per-rate
counter asset or any WAV/FLAC you load.

Results carry a colour map of the whole stream plus a side-by-side hex view of
the reference against the tapped wire, locked to one offset slider. A
**Before the stream** panel underneath shows the untrimmed capture ahead of the
anchor — the attach noise and priming samples alignment discarded, which the
verdict covers nothing of — and is the one view that still works after an
`ALIGNMENT FAILED` run, when there is no aligned pair to show.

Two things the page enforces rather than assumes: runs are blocked while
brutefir is convolving (the DRC path is not bit-perfect *by design*), and the
tap's `sudo -n` availability is probed up front instead of failing mid-capture.
Because the tap needs root, the panel's user needs a password-less rule for
`usbmon` (Linux) or `usbdump` (FreeBSD).

The `[bitperfect]` section configures it. Artifacts are large — a 30 s 44.1 kHz
run keeps the reference, the aligned payload and the untrimmed wire stream — so
`results_root` and `assets_root` default under `/var/tmp`, not the site tree.
Verifying a track by *path* is confined to `music_root`; leave it empty to
allow uploads only. One route, the asset MPD and upmpdcli fetch by URL, is
necessarily token-free: it resolves basenames inside the asset cache and
nothing else.

The bit-perfect page and the configuration page share one operation lock: a
filter publication and a tap run must never overlap on a single-DAC box.

## DR versions page

The Dynamic range card's **Compare ↗** button opens `/dr-alternatives`: every master of
the record now playing that the community database at
[dr.loudness-war.info](https://dr.loudness-war.info) knows about, sorted by
album DR — the most dynamic pressing first, the loudness-war casualty last.
Each row carries the album DR as the database's own coloured badge plus a
0–20 thermometer, the minimum and maximum track DR, year, codec and source
(CD, Vinyl, Download…), and an **Info** button that expands the album's own
page inline: label, catalog number, bar code, country, the uploader's comment,
every track's DR, and the DR-meter log the entry was submitted with.

The numbers are measurements of *other people's copies*, not of the stream
this box is playing. Nothing is analysed here; the page is a lookup.

The search is seeded from the now-playing line. When the renderer tags
MusicPD's queue (upmpdcli does) that is artist + album and the result is the
handful of versions of one record. qobuzconnect2mpd in `direct` mode queues a
bare redirect token with no tags at all, so only "Artist - Title" from its
status file is available: the search then covers the artist's whole shelf, and
**Find the album with "…"** reads candidate album pages in DR order until it
finds the ones whose uploaded log names the playing track, highlighting them.
Both fields are editable, so a wrong or missing tag is one correction away
from a useful answer.

Lookups happen only when the button is pressed, are cached for `cache_ttl`,
and are paced so that leaning on the button cannot turn the panel into a
scraper. Set `enabled = no` in [`[drdb]`](#reserved-section-drdb) on a box
that must not talk to the internet — the button and the page then disappear.

## Qobuz album search

Qobuz's own apps cannot filter a search by **label** or **release date**, the
two questions a classical listener asks first ("this symphony, on Pentatone or
Decca, released in the last two years"). The panel asks Qobuz the plain
question, reads the label and date every album in the answer already carries,
and filters and sorts (newest first) itself. The albums found are played
through **upmpdcli**, whose Qobuz plugin streams them straight from Qobuz, so
the search is only offered while upmpdcli is the running renderer.

- **Credentials:** none of its own. It uses the token of upmpdcli's Qobuz plugin
  (the panel's Qobuz sign-in) and the plugin's app id.
- **Labels:** Qobuz spells one label many ways ("Decca Music Group Ltd.",
  "Decca (UMO)", "Decca Classics"), so a label check box is a *group* that
  matches every label containing its keyword as whole words. The groups are
  set in [`[qobuz_search]`](#reserved-section-qobuz_search); a search also
  reports every label name it met (`labels_seen`), spelled as Qobuz spells
  it, and any name can be ticked (`label=`) before it is made a group.
- **Depth:** a match is only found as deep as Qobuz's answer is read. The
  search reads `scan` albums per query, and while fewer than `want` pass the
  filters it reads twice as deep, up to `auto_scan`. Past that it answers with
  `more: true`, and asking again with `scan=<next_scan>` reads on, like
  scrolling on in Qobuz's app; pages already read come from cache. Each ticked
  label also gets a query of its own, "`<text> <label>`", which reaches into
  that label sooner.
- **Dates** are Qobuz's release date of *that* album, so a reissue carries
  the reissue's date.
- **Playing:** ▶ replaces upmpdcli's playlist with the album and plays it
  (optionally from one of its tracks); **+** appends it. Both go through
  upmpdcli's OpenHome playlist, as a control point browsing the box's own
  Qobuz library would: the queued URLs are the plugin's, so the box fetches
  the music from Qobuz itself, and every track carries its metadata, from
  which the patched upmpdcli sets MPD's `Date` and `Label` (see
  [the upmpdcli patch](../upmpdcli/patches/README.md)). BubbleUPnP and other
  control points see the same playlist. The renderer is found by SSDP and
  must be on this machine.
- **No filter, Qobuz's list:** with no label ticked and no dates, the answer
  is exactly Qobuz's releases for the text, in Qobuz's order ("Qobuz order",
  the default; "Newest first" is a choice), a page of 50 at a time; the end
  of the list reads the next page, as scrolling does in Qobuz's app. Albums
  Qobuz lists but cannot stream are shown greyed, without ▶. The filters only
  ever work on that list.
- **Lowered:** − on a result moves the album to the end of every list, folded
  under "N lowered results"; the bar that follows can undo it or lower the
  album's whole label ("Decca" lowers every Decca spelling) or artist (the
  album artist or any of its performers, so a conductor) instead. The Lowered
  list, by the filters, restores entries or clears them all
  (`qobuz-lowered.json` in the state directory).
- **Played albums** are remembered (`qobuz-played.json` in the state
  directory). A search always includes the ones whose title, artist,
  composer, label or performers contain all its words, however deep Qobuz
  ranks them -- when a filter is on; unfiltered, the list stays Qobuz's --
  and marks every result played before with `played: <count>`.

| endpoint | answers |
|---|---|
| `GET /qobuz/status` | `enabled`, `renderer` (upmpdcli running), `token` (plugin signed in) |
| `GET /qobuz/labels` | the configured label groups |
| `GET /qobuz/search` | `q`, `label` (repeatable or comma-separated), `last` (years back from today) or `from`/`to` (calendar years), `sort=date\|relevance`, `scan`, `enrich=0` (skip performers) |
| `GET /qobuz/album/<id>` | one album: tracks, performers, description |
| `POST /qobuz/play` | `{"album_id", "mode": "replace"\|"append", "start": "<track id>"}`: queue it on upmpdcli |
| `GET /qobuz/played` | the albums played from here, newest first |
| `GET /qobuz/words` | search-field completions: `words` (the shipped list) and `learned` |
| `GET /qobuz/track/<id>` | one track and its album card (the player's cover) |
| `GET`/`POST /qobuz/lowered` | the lowered list; `{"action": "add", "kind": "album"\|"label"\|"artist", "key", "name"}`, `{"action": "remove", "kind", "key"}`, `{"action": "clear"}` |

Search and play answer 409 while upmpdcli is not running.

### Qobuz Library folders

The kiosk and Android app show **Favorites** as the heart view beside Qobuz's
Results, Recent, Discover and Awarded views. Favorites has folder and album
tiles, plus a hierarchical list that opens folders inline. The list is the
default on narrow screens; the view button switches between the two layouts
and remembers the choice on that device. In the list, Up and Down buttons
reorder folders and albums within their parent folder without dragging. The
folder action button opens Rename and Remove.
Discover keeps Qobuz's new release order and has its own collapsible filters
beside Genre: favourite labels, Awarded and Hi-Res. The active filters appear
beside New releases. Date and search-order filters apply only to Search.
Both Search and Discover label filters have a **+** button for entering a
label outside the configured favourites; added labels are available in both
lists and selected independently in each view.
The label chips scroll vertically once they exceed four rows; the **+** button
stays visible beside them.
Owned Qobuz playlists supply the folders: their names are slash-separated
paths such as `Blow Up/2026/June`. Each track in a playlist points to its
album; several tracks from one album appear as one album tile. Existing
playlists are read without changing their tracks. Album favorites with no
owned-playlist membership appear under **Qobuz**. The Library is refreshed
from Qobuz when opened (its playlist membership index is reused for at most
five minutes if playlist modification times have not changed).

The heart on any Qobuz result, recent album, Discover album or awarded album
saves it under an existing or new path. The Now page and the Qobuz player have
the same action. A tiled picker lets you browse folders, see albums already
there, or create one folder at the current level before saving. Saving adds
the album's first playable track to the matching playlist and adds a Qobuz
album favorite. Removing an album
from a folder removes its playlist entries and deletes the Qobuz playlist if
it has no tracks left. The album remains a Qobuz favorite,
which then appears under **Qobuz** if it has no other folder. Removing it from
**Qobuz** removes its album heart. Playlist names are reversible in Qobuz's
own Library; legacy Blow Up and Gramophone names are also understood until
renamed. Folder tiles show one to three covers from the albums they contain.
Drag a tile by its handle in tile view to reorder it; the service stores the order per
folder in `qobuz-library-order-<user_id>.json` in its state directory, shared
by every browser and Android device using that service. Hold a dragged folder
over another folder until **Release to move inside** appears, then release to
move the entire playlist subtree there. The Library refreshes from Qobuz after
the move attempt and opens the destination folder after a successful move.
Holding a folder tile
opens Rename and Remove actions; these apply to every Qobuz playlist below
that path, while existing Qobuz album favorites remain.

`GET /qobuz/favorites` returns folder paths and uncategorized album cards;
`GET /qobuz/favorites/playlist/<id>` returns an owned playlist grouped by
album. `POST /qobuz/favorites` accepts `{"action":"add","album_id","path"}`,
`{"action":"favorite","album_id"}` (the generic Qobuz tile),
`{"action":"remove","album_id","playlist_id"}`, or
`{"action":"unfavorite","album_id"}`. `POST /qobuz/favorites/order`
stores `{ "parent": "Classical", "keys": ["f:Classical/BIS", "a:album-id"] }`.
`POST /qobuz/favorites/folder` accepts `{ "action": "rename", "path":
"Classical/BIS", "name": "BIS Records" }` or `{ "action": "delete", "path":
"Classical/BIS" }` for a folder subtree. To nest a folder, send `{ "action":
"move", "path": "Classical/BIS", "target": "Classical/Labels" }`.
Folder reading and edits need a
Qobuz sign-in, but only playing requires upmpdcli to be running.

The kiosk (`/k/`, and so the Android app) has a **Qobuz** page for it: the
text field, the favourite labels as check boxes (plus any label met in the
results), "last N years" or a from–to span (each year a spinner: drag it up
or down, faster the further you go, or tap it for a year picker), newest
first or best match,
result rows with ▶ and **+**, the track list on a tap, "Load more", and a
player strip (previous, play/pause, stop, next, seek) on MPD. The strip
opens into a full-screen player, as in Qobuz's app: the cover as large as the
screen allows, the track, work, album, label and year, the transport, and the
queue (a tap plays from there). The page is greyed out while upmpdcli is not
running, with a hint to switch the renderer. Before the first search it lists
the albums played recently.

The search field **completes** as you type, from `qobuz_words.txt` (about
2,600 composers, forms, named works, instruments and voices, conductors,
soloists, singers, orchestras and ensembles; edit it freely, it is re-read
when it changes) and from what you played after a search: ▶ or **+** on a
result teaches the search text and the album's artist and composer, so after
playing a Pink Floyd album "pi" offers Pink Floyd. Learned entries come
first, most played first, and are kept in `qobuz-words.json` in the state
directory. Accents and case don't matter ("dvor" finds Dvořák).

**Labels of the artist.** Qobuz cannot search by label (a label name typed as
text finds titles and artists that share the words), so a label is reached
through the artist: `qobuz_artists.txt` lists about 450 jazz, rock and pop
artists that matter in history with their labels (`Miles Davis: Columbia,
Prestige, Blue Note`). The names complete like the rest, and once one is typed
its labels appear above the label check boxes as chips; a tap adds the label
to the filter. Plays teach the panel more pairs (`qobuz-artist-labels.json`),
but only as a ring of `artist_ring` (200) pairs: the oldest is forgotten, a
pair the shipped list has is not kept, classical albums (their labels have
check boxes already) are not learned. The shipped file never grows by itself.

A lightweight web-based remote control panel for a Linux or FreeBSD desktop.
Commands are defined in a plain-text INI config file; the server renders a
mobile-friendly interface that can be opened in any browser on the local
network — phone, tablet, or another computer.

Originally a replacement for KDE Connect's "Run command" plugin, which
provides no feedback. Every command here either shows its output directly
(READ) or gives a clear visual confirmation on the button (WRITE).

---

## Measuring the DR of what is playing

**Estimate** on the Dynamic range card samples the MPD output already used by
the Spectrum and Levels displays. Its toggle opens the panel and starts the
analysis; turning it off closes both, and it is always off after a page load, so
nothing is computed that is not on screen. While it is on, it shows a
red/yellow/green gauge with the DR of the selected rolling window, computed
with the standard algorithm on 3-second blocks (top-20 % RMS against the
second-highest peak). A slider selects the window from 1 to 90 minutes. The
bar below the gauge always spans the full panel width and shows the whole
window: the audio collected so far is divided among as many segments as fit,
so a wider panel (landscape) shows the same history in finer segments and a
narrow one in coarser ones. All segments are recalculated whenever a new block
arrives or the panel is resized.
Each segment is colored by its DR and prints the rounded value at its base;
its colored height is proportional to its mean RMS level (full height 0 dB,
empty −40 dB). Hover a segment, or tap it on a touch screen, to read its time
range, exact DR and level. The left label under the bar is the time the bar
covers.

A complete 3-second block below −80 dBFS peak is silence. Pausing or stopping
MPD adds **one** empty segment, drawn narrow and hatched, however long it
lasts; the history before it stays, and the gauge restarts with the next
audio. **Detect song change** starts a new view of the window on each MPD
track; switching it off follows a longer slice across tracks. Seeking
preserves the completed blocks. The window, song-change setting, panel
visibility and active state are saved in this browser and restored on reload.
The first number appears after six seconds. The panel refreshes at most every
`dr_refresh_seconds` (default 5) while the blocks stay 3 seconds long. Only up
to 90 minutes of block peak and RMS statistics are kept, with no download or
saved audio. The tap is MPD's FIFO output at 44.1 kHz, so this is an
indication of the passage you heard, not a full-track or album DR
measurement. Switching to System or Spectrum keeps an active DR estimate
running; hiding or closing the browser tab releases its listener. MPD's
secondary FIFO output is disabled when
DR estimate, Spectrum and Levels all have no listeners.

The DR versions page reports what *other people's* copies of a record measure.
The Dynamic range card's **Meas.** button measures the copy on the wire.

It fetches the record's tracks a second time — the tracks in the queue around
the one playing that carry *exactly* its album tag, so a deluxe edition queued
after the original is never averaged in with it — then decodes and measures
each one and deletes it before fetching the next. At most one track is on disk
at a time, in `/var/tmp/omdrc-dr-*`, and the directory goes when the job ends,
fails or is cancelled; a directory a crashed panel left behind is removed when
the next job starts. The card shows a progress bar while it works, then the
album value (and one per disc of a set) with every track's DR as a badge;
hovering a badge gives its exact value, peak and RMS.

The meter (`drmeter.py`) is the TT Dynamic Range algorithm the database's logs
use, and was checked sample-for-sample against dr14_tmeter on a Qobuz track:
DR 9, peak −0.13 dB, RMS −10.89 dB from both, including the reference's
quirks (44 160-sample blocks at 44.1 kHz, a partial last block measured over
its own length, round-half-to-even). Decoding is ffmpeg's at the native rate,
one 3-second block at a time, in a subprocess under `nice -n 19` so it never
takes a cycle from the DRC convolution.

Things to know: the second download shares the line with the stream MusicPD
is playing (MusicPD's buffer covers a brief squeeze, a slow link may not
cover a hi-res album); only streamed tracks can be fetched again; and it
needs 1 GB free in `/var/tmp` to start.

## Bass depth: tracking sessions

The **Bass depth** card (Listen tab, folded until **Show**; the kiosk's *Bass
depth* page) studies how far back a recording places the double basses,
together with the listener. Its score is experimental: the corrected
[Aalto validation](../doc/BASS-DEPTH-AALTO-VALIDATION.md) did not establish
reliable depth ordering. Contexts are detector hypotheses and balance measures
selected frequency bins, not guaranteed instrument identity. The
[Aalto chapter](../doc/BASS-DEPTH-DETECTOR.md#aalto-validation-what-it-is-and-how-it-shapes-the-tool)
explains the recordings, controlled tests and calibration requirements.
Nothing runs until **Start tracking session**,
which takes an optional name ("Altinoglu, Shostakovich 8"); **Stop session**
ends it. During a session:

- Every track played is analysed in the background by `bass_depth.py`
  (`tools/`, installed next to `app.py`), at the lowest CPU priority, one track
  at a time: a few seconds for a 15-minute track. Tracks over 45 minutes and
  sources that cannot be read again (CD input, cue-sheet tracks) are skipped.
- The track is kept on the music drive, in `[bass_depth] save_dir`
  (`/media/USBHD2/musica/bass-analysis` by default), as
  `<artist>/<album (year)>/<NN - title>.<ext>`: a streamed track is fetched
  again into it, the way **Meas.** does (so each streamed track crosses the
  network twice); a local track is copied unless it is already on the same
  drive. A track kept by an earlier session is reused. The drive can then travel to another box with
  the same recordings on it. The folder is never created: when it is missing
  or not on a mounted drive (an unmounted drive's empty mount point lies on
  the system disk) tracks are analysed from a work directory and not kept,
  and the card says why.
- Detector 1.7 adds **Low notes · 29–63 Hz** above the score. Positive R−L
  means more fundamental energy on the right. Balance needs 20 selected
  frames and decay needs three retained attacks. These whole-track cues
  cannot establish perceived depth. See the [installation and listening
  instructions](../doc/BASS-RELATIVE.md#install-on-the-hi-fi-machine).
- The card shows the analysis as a timeline: one lane per context (basses
  alone, with other sections, under a tutti, pizzicato), each passage coloured
  by its experimental 0–10 score (green/yellow/red heuristic depth labels;
  grey for unscored passages), the playhead, and the track's score. Click the timeline to read
  a passage's cues.
- **Forward / In between / Back** record your verdict at the moment heard
  (MPD's position minus the DRC chain's delay), with the passage under it and
  an optional note. A detector update re-analyses a track the next time it
  plays in a session.

Sessions, taps and analyses are stored in `<state dir>/bass-depth.sqlite` and
shared through the DR log's repository (`[dr_sync]`), in `bass/<box>.jsonl`,
next to `boxes/`. **Analysed tracks** on the card lists them, this box's and
those the other boxes share (read from the sync's own clone, so they appear
after the next sync), searchable; picking one draws its timeline, table and
taps without playing it, and **Back to now playing** returns to the live
view. Taps are only taken on the track playing. `tools/bass_depth_calibrate.py <clone>` compares the taps
with the detector there. The method, its sources and its calibration are in
`doc/BASS-DEPTH-DETECTOR.md`.

## Features

- **READ widgets** — run a shell command and display its output next to a
  label; optional auto-refresh on a configurable interval.
- **WRITE widgets** — a labelled button that fires a command; button turns
  green on success, red on failure, with an optional confirmation dialog for
  destructive actions.
- **Dynamic details** — a READ widget can expose a **Details** button that
  appears automatically when a Markdown file is found under
  `{details_root}/{output}/README.md` (or `INDEX.md`). The file and any
  relative images are served on demand, so each configuration value can have
  its own documentation page without any static wiring.
- **Static details** — a WRITE widget can link to a fixed Markdown file;
  the Details button appears when a nominated systemctl unit is active.
- **Dark, touch-friendly UI** — works well on a phone home screen without
  installing any app.
- **Audio health monitoring** — purpose-built for a *headless* music server:
  the MPD panel reports the full chain (MPD → BruteFIR → ALSA/virtual_oss →
  DAC), the exact stream the DAC is being fed (ALSA `hw_params`: format, rate,
  channels, period/buffer), a sample-rate match check, and a plain-language
  **bit-perfect / no-resampling verdict** so you can confirm everything is
  correct without a screen attached.
- **Audio chain diagram** — a block diagram of the chain as the *operating
  system* sees it, with a conditional capture LED, an output LED on the DAC,
  and compact LEDs beside `dsp.play` and `dsp.loop` in the virtual audio block. The blocks
  are the programs actually holding the sound devices right
  now, found with `fstat(1)` (FreeBSD) / `fuser(1)` (Linux) rather than from
  anything this project writes down, so a process from **outside** the chain
  squatting a device — a stray PulseAudio, a leftover `mpv`, a second BruteFIR
  from a half-finished restart — shows up the moment it happens, named and in
  red. See [`[chain]`](#reserved-section-chain).
- **Filter-set switching** — the DRC card title carries a picker listing every
  filter set installed under `configs/`. Choosing one switches to it: BruteFIR
  is restarted on that set's config (it loads its coefficients once, at start,
  so a reload is the only way), at the same sample rate, and the picker stays
  busy until the new set is actually running. See
  [`POST /drc/geometry`](#post-drcgeometry).
- **DRC filter analysis** — a **Filter response** page renders magnitude and
  phase for the hash-bound REW exports: the measured room, the FIR filters and
  the corrected result, each drawn exactly as REW wrote it, with display-only
  smoothing. See [DRC filter response](#drc-filter-response).
- **Live BruteFIR configuration** — a **Configuration ↗** button opens the
  exact running command line and config, identifies the loaded geometry/design
  and lists every coefficient file. Configured attenuation is shown beside a
  clipping-safe value recalculated from the current RAW bytes on every refresh.
- **Live spectrum analyzer** — optional MPD FIFO tap (Linux and FreeBSD) with
  left/right FFT graphs and VU bars/needles. Separate and Paired buttons switch
  between side by side plots and color coded channel bars. The card is
  collapsible (revealed on Start), the Floor slider drives graphs and meters
  together, and because the tap is pre-DRC the display is automatically delayed
  to stay in sync with the audible, post-BruteFIR sound. It starts only while
  the browser stream is visible, shares one capture across clients, and stops
  when the page is hidden or closed. See [Live Spectrum Analyzer](SPECTRUM_ANALYZER.md).
- **Log viewer and log alerts** — a **Logs** card shows any log listed in
  `[logs]` (MPD, the two upmpdcli logs, qobuzconnect2mpd and BruteFIR by
  default), and
  `[alert:*]` rules watch those same logs for things nothing else in the UI
  would surface. A match raises a dismissible banner at the top of the page —
  Qobuz losing its OAuth token being the case shipped by default — while `ok`
  rules report the good outcome as a quiet line under the renderer buttons. See
  [Reserved section: `[logs]`](#reserved-section-logs).
- **Qobuz OAuth sign-in from the panel** — when OAuth is invalid, the warning
  and its *sign in* action appear at the top of the page and the renderer card
  reveals a **Qobuz sign-in** button. They drive that renderer's own flow, so a
  headless server needs no keyboard. For upmpdcli the panel runs
  `qobuz-init-oauth.py` and offers a restart after the token arrives. For
  qobuzconnect2mpd it keeps `-L` alive to receive the remote-browser redirect,
  then starts and remembers the authenticated renderer automatically. See
  [Reserved section: `[qobuz_oauth]`](#reserved-section-qobuz_oauth) and
  [Reserved section: `[qconnect_oauth]`](#reserved-section-qconnect_oauth).
- **No hard-coded commands** — everything lives in `commands.conf`; restart
  the service to pick up changes.
- **CMake install** — single `cmake --install` copies all files and installs
  the matching service integration: systemd on Linux, rc.d on FreeBSD.

---

## Requirements

| Dependency | Notes |
|---|---|
| Python ≥ 3.9 | `list[dict]` type hints |
| Flask ≥ 2.3 | `pip install flask` |
| Markdown ≥ 3.5 | `pip install markdown` — renders details pages |
| NumPy ≥ 1.21 | `pip install numpy` — FFT for live filter headroom, the filter-response page and optional spectrum analyzer. *Optional:* if absent, every other feature works and FFT pages report that NumPy is required. |
| CMake ≥ 3.16 | build / install only |
| systemd or rc.d | service management: systemd on Linux, rc.d on FreeBSD |

---

## Project layout

```
omdrcctrl/
├── CMakeLists.txt
├── README.md
├── SPECTRUM_ANALYZER.md
├── requirements.txt
├── src/
│   ├── app.py               # Flask application
│   ├── drdb.py              # dr.loudness-war.info lookups (DR versions page)
│   ├── qobuz_search.py      # label/date-filtered Qobuz album search
│   ├── qobuz_web.py         # its /qobuz/ endpoints
│   ├── openhome.py          # OpenHome playlist client (queues on upmpdcli)
│   ├── commands.conf.in     # command definitions template
│   ├── omdrcctrl.sh.in       # launcher script template
│   ├── templates/
│   │   ├── index.html            # Jinja2 + vanilla-JS control panel
│   │   ├── details.html          # markdown details page
│   │   ├── brutefir_config.html  # live config and filter headroom page
│   │   ├── dr_alternatives.html  # DR versions of the record playing
│   │   └── filter_response.html  # DRC filter-response charts page
│   └── static/
│       └── chart.umd.min.js # vendored Chart.js (filter-response charts)
├── rc.d/
│   └── omdrcctrl.in          # FreeBSD rc.d script template
└── systemd/
    └── omdrcctrl.service.in       # Linux system service template
```

---

## Build and install

```bash
# 1. install Python dependencies
pip install flask markdown

# 2. from the open-media-drc repository root, create and edit the host config
cp host.cmake.sample host.cmake
$EDITOR host.cmake

# 3. configure, build, and install the complete system
cmake -S . -B build -C host.cmake
cmake --build build
sudo cmake --install build
```

`omdrc-ctrl` deliberately has no standalone CMake installation. Configuring
this directory by itself stops with an error and points back to the commands
above. The top-level build is the sole owner of the installation prefix, audio
user, site data, state paths, core wrappers, and panel, preventing a system
service from accidentally depending on a source checkout.

On Linux, CMake installs a systemd system unit. On FreeBSD, it installs an rc.d
script. The installed `commands.conf` is generated from `src/commands.conf.in`
with the same prefix and host configuration as the core.

### Linux system install paths (prefix `/usr/local`)

| Path | Contents |
|---|---|
| `/usr/local/bin/omdrcctrl` | launcher shell script |
| `/usr/local/lib/omdrcctrl/app.py` | Flask application |
| `/usr/local/lib/omdrcctrl/README.md` | this file (served at `/readme`) |
| `/usr/local/lib/omdrcctrl/SPECTRUM_ANALYZER.md` | live spectrum analyzer documentation |
| `/usr/local/lib/omdrcctrl/templates/` | HTML templates |
| `/usr/local/lib/omdrcctrl/static/` | vendored Chart.js |
| `/usr/local/etc/omdrcctrl/commands.conf` | command definitions |
| `/usr/local/lib/systemd/system/omdrcctrl.service` | systemd system unit |

### FreeBSD system install paths (prefix `/usr/local`)

| Path | Contents |
|---|---|
| `/usr/local/bin/omdrcctrl` | launcher shell script |
| `/usr/local/lib/omdrcctrl/app.py` | Flask application |
| `/usr/local/lib/omdrcctrl/README.md` | this file (served at `/readme`) |
| `/usr/local/lib/omdrcctrl/SPECTRUM_ANALYZER.md` | live spectrum analyzer documentation |
| `/usr/local/lib/omdrcctrl/templates/` | HTML templates |
| `/usr/local/lib/omdrcctrl/static/` | vendored Chart.js |
| `/usr/local/etc/omdrcctrl/commands.conf` | command definitions |
| `/usr/local/etc/rc.d/omdrcctrl` | FreeBSD rc.d service script |

---

## Running as a service

### Linux systemd system service

The service runs as the top-level `AUDIO_USER`. Set it in `host.cmake` before
configuring the build:

```cmake
set(AUDIO_USER "myuser" CACHE STRING "Login user that owns the services and brutefir")
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now omdrcctrl
sudo systemctl status omdrcctrl
```

Renderer switching drives the `qobuzconnect2mpd` / `upmpdcli` systemd SYSTEM
services (`User=AUDIO_USER`, not `systemctl --user`). `AUDIO_USER` needs
passwordless sudo for exactly those two units' start/stop — see the sudoers
snippet under [Renderer switching](#renderer-switching).

omdrcvideo (the video web remote) is the one piece that stays `systemctl
--user`, since it drives the desktop session's own idle mpv over that
session's socket. If `AUDIO_USER` is not always logged in, enable lingering
once so its runtime dir survives logout:

```bash
sudo loginctl enable-linger myuser
```

### Restarting after config changes

```bash
sudo systemctl restart omdrcctrl
```

### FreeBSD rc.d service

The rc.d script uses `daemon(8)` and is installed to
`/usr/local/etc/rc.d/omdrcctrl`.

```bash
sudo sysrc omdrcctrl_enable=YES
sudo service omdrcctrl start
sudo service omdrcctrl status
```

The service user defaults to `OMDRCCTRL_SERVICE_USER`, which is set when CMake is
configured. The following rc.conf variables can be overridden with `sysrc`:

| Variable | Default | Purpose |
| --- | --- | --- |
| `omdrcctrl_user` | `OMDRCCTRL_SERVICE_USER` (set at CMake time) | User the daemon runs as. rc.subr drops privileges to this user via `su(1)` when started as root. |
| `omdrcctrl_env` | `PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin DISPLAY=:0` | Environment applied via `env(1)`. Includes `/usr/local/{s,}bin` on `PATH` (rc starts with a minimal `PATH`) and `DISPLAY` for X11 access. |
| `omdrcctrl_pidfile` | `/var/run/omdrcctrl/omdrcctrl.pid` | Canonical supervisor pidfile for boot, status, and manual service operations. |
| `omdrcctrl_logfile` | `/var/run/omdrcctrl/omdrcctrl.log` | Captures the app's stdout/stderr (`daemon -o`); check here if the service starts but no process runs. |

```bash
sudo sysrc omdrcctrl_user=myuser
sudo sysrc omdrcctrl_env='PATH=/usr/local/bin:/usr/bin:/bin DISPLAY=:0'
sudo sysrc omdrcctrl_pidfile=/var/run/omdrcctrl/omdrcctrl.pid
```

> **Privilege dropping:** `omdrcctrl_user` and `omdrcctrl_env` are the standard
> rc.subr `${name}_user` / `${name}_env` variables — rc.subr drops privileges
> with `su(1)` and applies the environment with `env(1)`. The script does **not**
> pass `daemon -u`; combining `${name}_user` with `daemon -u` runs
> `setusercontext()` a second time as the already-dropped user and fails with
> *"daemon: failed to set user environment"*.

> **Why the pidfile lives in a subdirectory:** the daemon writes its `-p`
> pidfile (and `-o` logfile) *after* rc.subr drops to `omdrcctrl_user`, so their
> directory must be writable by that user. `/var/run` itself is root-only, which
> is why a plain `/var/run/omdrcctrl.pid` fails with *permission denied* even
> under `sudo`. The script's `start_precmd` (which runs as root) creates
> `/var/run/omdrcctrl` owned by `omdrcctrl_user` so the unprivileged daemon can
> write there.

#### Status and manual startup

The pidfile path never changes with the UID invoking `service(8)`. Therefore a
non-root status probe by the configured service user sees the same boot
instance, and `onestart` cannot evade duplicate detection through a private
`/tmp` pidfile:

```bash
service omdrcctrl status
sudo service omdrcctrl onestart
```

FreeBSD rc.d is the system-service interface; use `sudo` for lifecycle
operations. For an independent development instance, run the application
wrapper directly on a different port instead of giving the same rc service a
second identity.

Restart after config changes:

```bash
sudo service omdrcctrl restart
```

---

## Running manually (development)

```bash
cd build/omdrc-ctrl
python3 ../../omdrc-ctrl/src/app.py --config commands.conf        # port 9090
python3 ../../omdrc-ctrl/src/app.py --config commands.conf --port 8080
python3 ../../omdrc-ctrl/src/app.py --config /path/to/commands.conf
```

The top-level configure step generates this development `commands.conf` with
the same installed paths used by the service; development does not introduce a
second checkout-backed runtime layout.

Open `http://<hostname>:9090` in a browser.

---

## Configuring commands

All commands are defined in the installed `commands.conf` (INI format, parsed
by Python's `configparser`). The default file is generated from
`src/commands.conf.in` at CMake configure time. Lines starting with `#` are
comments.

Each `[section]` is one command. The section name is the internal id and must
be unique and contain no spaces.

### Reserved section: `[qconnect]`

`[qconnect]` is not a command — it configures the Qobuz Connect integration.
Both keys are optional; the defaults match the qobuzconnect2mpd defaults.

```ini
[qconnect]
status_file = /tmp/qconnect2mpd-status.txt
log_file    = /tmp/qconnect2mpd.log
```

These paths are consumed by the `/qconnect/status` and `/qconnect/log` API
endpoints.  Change them only if you set non-default paths in qobuzconnect2mpd's
config (`qconnectstatusfile` / `qconnectlogfile`).

### Reserved section: `[logs]`

`[logs]` lists the logs the **Logs** card can show, one `<id> = <path>` per
line, in display order. `<id>.label` renames a source in the picker;
`tail_bytes`, `scan_bytes` and `alert_interval` are reserved key names rather
than sources:

```ini
[logs]
mpd                      = @AUDIO_HOME@/.local/share/mpd/mpd.log
mpd.label                = MPD
upmpdcli               = /tmp/upmpdcli.log
upmpdcli-console       = /run/open-media-drc/upmpdcli-console.log
upmpdcli-console.label = upmpdcli (plugins)
qobuzconnect2mpd       = /tmp/qconnect2mpd.log
brutefir               = /tmp/brutefir.out
brutefir.label         = BruteFIR
omdrc-cdin             = /tmp/omdrc-cdin.log
omdrc-cdin.label       = CD input
tail_bytes     = 200000   ; most a single log view reads back
scan_bytes     = 65536    ; tail of each source the alert rules see
alert_interval = 20       ; seconds between browser alert polls
```

Omit the section entirely and these same sources are used. Only files
readable by the service user can be shown; a missing file is reported as "not
written yet" rather than as an error.

**upmpdcli writes two logs.** Its own goes to `logfilename` in `upmpdcli.conf`;
its cdplugin subprocesses (Qobuz among them) log to the stderr they inherit,
which is where the Qobuz login verdict appears. The upmpdcli service scripts
installed by the superproject redirect that stderr to
`/run/open-media-drc/upmpdcli-console.log` on Linux (in a systemd-managed
runtime directory), or `/tmp/upmpdcli-console.log` on FreeBSD with `daemon -o`
(override with `upmpdcli_logfile` in `/etc/rc.conf.d/upmpdcli`). Without that
redirection the plugin output goes to `/dev/null` and the Qobuz rules below
have nothing to match.

### Reserved sections: `[alert:<id>]`

Each `[alert:<id>]` section watches the logs for one condition and reports it in
the web UI: `error` / `warn` / `info` as a dismissible banner at the top of the
page, `ok` as a status line under the renderer buttons.

| Key | Required | Description |
|---|---|---|
| `pattern` | yes | Python regex; a matching line raises the alert |
| `clears` | no | Regex whose match *newer* than the pattern's cancels it |
| `message` | no | What the UI shows (defaults to the rule id) |
| `hint` | no | Second line: what to do about it |
| `severity` | no | `error`, `warn`, `info` or `ok` (default `warn`) |
| `sources` | no | Comma-separated source ids (default: all of them) |
| `service` | no | The program the rule speaks for; while it is stopped the alert drops to `info` and `ok` rules stay silent |
| `clears_file` | no | Path whose contents can settle the rule; `@qobuz_token@` = the Qobuz token file |
| `clears_file_pattern` | no | Regex the `clears_file` must match for the rule to stay down |
| `action` | no | UI action button: `qobuz-oauth` for upmpdcli or `qconnect-oauth` for qobuzconnect2mpd |

A rule is active when the last line matching `pattern` is newer than the last
line matching `clears`, so a failure a later restart fixed stops being reported
without the app storing any state. Keep a rule and its `clears` on one source —
"newer than" is only meaningful within a single log. A literal `%` must be
written `%%` (configparser interpolation).

**`service` keeps a stopped renderer quiet.** A log outlives the program that
wrote it, so without this the panel warns about a renderer that is not running —
demanding a renderer switch to fix a login you were not using. Naming the service
makes a stale failure informational (`info`) instead of a warning, annotates it in
the UI with *"… is not running, so this is what its log last said"*, and silences
its `ok` rules: nothing is connected while nothing is running.

`clears_file` is a state check, not an ordering one: while the file matches, the
rule is not raised at all. Use it only where the file *is* the subject of the log
line — a stored Qobuz token settles "OAuth initialisation not done" even if a
stale tail still ends on it, but it does **not** settle a token Qobuz refused,
which is why those are two rules.

**Match a failure sense, not a topic.** A completed sign-in logs `session:
init_oauth: auth_code …`, `Qobuz: trackuri: OAuth initialisation` and `OAuth: got
auth_code …` — every one names both "qobuz" and "oauth" while meaning the
opposite of the failure. A pattern like `qobuz.*oauth` therefore reports a
*working* login as broken, and keeps reporting it, quoting the line that proves
it works.

The three rules shipped by default are each other's inverse, because upmpdcli's
Qobuz plugin has no success line to match: `qobuz-app.py` logs `Qobuz running`
and then logs in silently, printing `oauth initialisation not done` (no token)
or `/user/login returns …` (token refused) only on failure. So a startup or a
completed sign-in with no failure after it is reported as connected:

```ini
[alert:qobuz_oauth]
severity = warn
service  = upmpdcli
sources  = upmpdcli-console
action   = qobuz-oauth
pattern  = (?i)(oauth\s+initiali\w*\s+not\s+done|oauth.*\bnot\s+done\b|\bnot\s+done\b.*oauth|oauth\s+initiali\w*\s+missing|(qobuz|oauth).*\bno\s+token\b)
clears   = (?i)(qobuz.*running|got\s+auth_code|init_oauth:\s*auth_code|trackuri.*oauth\s+initiali)
clears_file         = @qobuz_token@
clears_file_pattern = user_auth_token\s*=\s*\S
message  = upmpdcli: Qobuz OAuth initialisation not done
hint     = Press Qobuz sign-in: the panel runs the OAuth script and shows the URL to open in this browser.  upmpdcli must be running to receive the redirect.

# A token exists but Qobuz would not take it — deliberately no clears_file:
# this is exactly the case a stored token does not settle.
[alert:qobuz_login]
severity = warn
service  = upmpdcli
sources  = upmpdcli-console
action   = qobuz-oauth
pattern  = (?i)(/user/login\s+returns|tried login but failed|qobuz.*login.*fail)
clears   = (?i)(qobuz.*running|got\s+auth_code|init_oauth:\s*auth_code|trackuri.*oauth\s+initiali)
message  = upmpdcli: Qobuz refused the stored login
hint     = The token is there but was not accepted — sign in again.

[alert:qobuz_ok]
severity = ok
service  = upmpdcli
sources  = upmpdcli-console
pattern  = (?i)(qobuz.*running|got\s+auth_code|init_oauth:\s*auth_code|trackuri.*oauth\s+initiali)
clears   = (?i)((oauth\s+initiali\w*\s+not\s+done|oauth.*\bnot\s+done\b|\bnot\s+done\b.*oauth|oauth\s+initiali\w*\s+missing|(qobuz|oauth).*\bno\s+token\b)|(/user/login\s+returns|tried login but failed|qobuz.*login.*fail))
message  = upmpdcli: Qobuz plugin connected
hint     = Started or signed in, and reported no login failure afterwards.

[alert:upmpdcli_mpd_ok]
severity = ok
service  = upmpdcli
sources  = upmpdcli
pattern  = (?i)mpdcli::openconn:\s*mpd connected ok
clears   = (?i)(mpd connection failed|mpdcli::openconn:.*failed|mpdcli::eventloop:\s*could not open connection)
message  = upmpdcli: MPD connected
hint     = The renderer established its local MPD control connection.

# qobuzconnect2mpd is a different program with a different login and its own
# OAuth flow. Its action runs `-L` as AUDIO_USER and starts the normal renderer
# after the token is cached. No clears_file: its separate startup proves auth.
[alert:qconnect_auth]
severity = warn
service  = qobuzconnect2mpd
sources  = qobuzconnect2mpd
action   = qconnect-oauth
pattern  = (?i)(not authenticated|no auth token|cannot stream until it is authenticated|waiting for .*oauth login|login not completed within the timeout|oauth (code exchange|token exchange|callback) failed|token could not be persisted)
clears   = (?i)qobuzconnect2mpd:\s*qobuz plugin connected
message  = qobuzconnect2mpd is not signed in to Qobuz
hint     = Press sign in: the panel starts qobuzconnect2mpd's own OAuth bootstrap and opens its remote-browser redirect flow.

[alert:qconnect_mpd_ok]
severity = ok
service  = qobuzconnect2mpd
sources  = qobuzconnect2mpd
pattern  = (?i)qconnect2mpd:\s*mpd connected ok
clears   = (?i)qconnect2mpd:\s*mpd connect failed
message  = qobuzconnect2mpd: MPD connected
hint     = The renderer established its local MPD control connection.

[alert:qconnect_ok]
severity = ok
service  = qobuzconnect2mpd
sources  = qobuzconnect2mpd
pattern  = (?i)qobuzconnect2mpd:\s*qobuz plugin connected
clears   = (?i)(not authenticated|no auth token|cannot stream until it is authenticated|waiting for .*oauth login|login not completed within the timeout|oauth (code exchange|token exchange|callback) failed|token could not be persisted)
message  = qobuzconnect2mpd: Qobuz plugin connected
hint     = Qobuz accepted its OAuth-backed cloud session.
```

The patterns match the sense rather than the exact upmpdcli 1.9 wording, so a
reworded message in a later release still trips them. Dismissing a banner hides
that exact line and repeat count; a fresh occurrence raises it again.

### Reserved section: `[drdb]`

Dynamic Range database lookups behind the Dynamic range card's **Compare ↗** button
(see [DR versions page](#dr-versions-page)). Read-only, on demand, and off the
audio path entirely.

```ini
[drdb]
enabled            = yes
base_url           = https://dr.loudness-war.info
timeout            = 12
cache_ttl          = 900
max_pages          = 3
max_detail_lookups = 24
```

| key | meaning |
|---|---|
| `enabled` | `no` removes the button, the page and the endpoints (404). |
| `base_url` | Where the database lives. Configurable only so a mirror or a local copy can be used without a code change. |
| `timeout` | Seconds to wait for one page. Someone is watching: a lookup should fail visibly rather than hang a request thread. |
| `cache_ttl` | Seconds a fetched page stays usable. Re-pressing the button on the same record, or reopening an album's details, then costs no request. |
| `max_pages` | Listing pages to walk, 25 albums each. They are requested already sorted by album DR descending, so a search cut short here still holds the best masters. |
| `max_detail_lookups` | Upper bound on the album pages one **Find the album** sweep may read. |

---

### Reserved section: `[qobuz_search]`

The [Qobuz album search](#qobuz-album-search). Read-only, on demand, and only
while upmpdcli runs.

The search filters include **Hi-Res**. Enabling it excludes exactly
16-bit/44.1 kHz releases, including during streamed results and deeper scans.
Other formats and releases with unknown specifications remain eligible.
Disabling it restores all formats. The choice is remembered on each device.

**AI search** uses the same search field and results page. Open
**Configuration → AI settings**, select **Claude account (server login)** (the
initial default) to use Claude Code's existing Claude login, or select
**Claude API** or **OpenAI API** and save your provider API key.
Using AI search before configuration opens the settings dialog.
The model is picked from a list (see below): `sonnet` (the newest Sonnet) in
account mode, `claude-sonnet-5-5` or `gpt-5.4` with an API key; **Other…**
takes any model supporting web search and tool use. Claude web search
must be enabled for your API account. API/model and web-search usage are billed
by the provider. Standard API billing is separate from a chat subscription.
The request and candidate album metadata are sent to the selected provider.

**Claude account** needs Claude Code installed and signed in as the same user
that runs omdrcctrl (`claude auth login`). It uses that account's applicable
usage limits or Agent SDK credits; availability and billing depend on the
account's plan. See [Claude's programmatic usage documentation](https://code.claude.com/docs/en/headless)
and [account usage rules](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan).
No API key is required. The backend starts isolated, non-persistent Claude Code
requests in safe mode, with only WebSearch and WebFetch allowed during research and no tools
during structured selection. Shell, file, MCP, hook and plugin access are
disabled. Account mode does not fall back to an API key. Claude's own login
stores the account credentials; omdrcctrl neither copies nor returns them.
Both research tools are approved when the CLI starts. Claude Code runs in
noninteractive print mode, so it cannot forward an interactive permission
dialog to the kiosk; other tool requests are denied. Website permissions in
Claude's browser interface are separate from this CLI session.

An existing Claude installation is reused the same way on Linux and FreeBSD:
the service runs Claude as its own Unix user, with that user's `HOME`. On
FreeBSD, `omdrcctrl_user` selects that user and the rc.d script sets its home
directory. This must be the user whose Claude account is already signed in.
Claude manages its existing configuration and credentials itself; there is no
second omdrcctrl account-secret file. A `CLAUDE_CONFIG_DIR` supplied in the
service environment is preserved for installations using a custom profile.

Executable discovery checks the service `PATH`, then `~/.local/bin/claude`
and `/usr/local/bin/claude` (including FreeBSD's usual package location). For
a nonstandard location, set `OMDRC_CLAUDE_BIN` to the absolute executable path
in the service environment and restart omdrcctrl. An invalid override is
reported rather than silently selecting another executable. Custom FreeBSD
`omdrcctrl_env` settings should retain the service user's correct `HOME` and
the usual `/usr/local/bin` on `PATH`. Run `claude auth status` as that user to
check the existing login. The app's `/qobuz/ai/settings` reports
`account_ready: true` when that login is detected.

When that login is missing or has expired, **Sign in to Claude…** in AI
settings renews it from the phone or browser, with no shell on the box.
omdrcctrl runs `claude auth login --claudeai` as its own user in a
pseudo-terminal (`POST /qobuz/ai/login/start`), and the dialog shows the
claude.ai sign-in URL it printed. That page cannot reach the CLI's localhost
callback from another device, so after signing in claude.ai shows a code.
Pasted into the dialog, the code is typed into the waiting login
(`POST /qobuz/ai/login/code`). `GET /qobuz/ai/login` reports the phase
(`starting`, `waiting`, `verifying`, `done`, `error`, `cancelled`), and
`POST /qobuz/ai/login/cancel` stops it. One sign-in runs at a time, for at most
10 minutes. The code is used once and is never stored or returned. Claude Code
stores the resulting credentials itself, as with a login from the shell.
Signing in again with another account replaces the server's account, and the
dialog asks for confirmation first.

For example, enter “Suggest three Beethoven Symphony No. 5 recordings,
prioritizing sound engineering,” enable **AI** and press the magnifier.
Enabling AI clears the filters; active filters make the Filters label red.
The toggle shows the configured provider’s icon, or “AI” before configuration.
The AI uses the number
requested in your query, or chooses a suitable number if none is specified
(up to 20 results per request).
The backend researches reviews, searches Qobuz, and selects only album IDs
returned by the catalog. It verifies the selected releases' availability and
format again before returning ordinary playable cards, with reasons and review
links. Label, release-date, Awarded and Hi-Res filters also apply. The results
keep AI recommendation order. Fewer results may be returned when matches or
evidence are insufficient; an absent supporting link is explicitly flagged.
Hi-Res specifications do not establish engineering quality, and a review of
one mastering may not apply to another edition.

The Results view starts the **AI chat** panel collapsed, with your request
and the system prompt inside it. When results are ready, the panel follows the
album list; both docked strips leave enough room to scroll it fully into view.
The collapsed header shows Claude's five-hour usage and its local reset time alongside
the seven-day percentage, for example `AI usage: 80% → 14:00 [7d 55%]`, refreshed after each search. Its colour follows
the higher percentage: green below 50%, orange below 80%, red from 80%. An estimated
progress bar advances and restarts in the collapsed header while research runs.
The panel includes each rendered prompt,
reply, Claude tool activity and token counts when provided. If a stage times
out, available partial Claude output stays visible. The AI settings dialog shows account
sign-in status, Claude Code's last reported five-hour and seven-day usage
percentages after a request, and a link to the provider's usage page. The
local CLI does not expose the account's monetary balance. The panel also
shows the effective system prompt for every provider; a file in
`<state_dir>/prompts/` takes precedence over the installed default.

The **Research music** chip on Now and the AI icon in the full Qobuz player
open a shared listening guide using the configured provider. It researches the
album once, with an overview, composition tabs and selectable details for every
track or movement. The current composition follows playback, including when
the guide is swiped down to its bottom strip. Swipe up to reopen it; **Close**
stops following playback and cancels the active research. When Qobuz supplies a
track list, the guide maps sections to that list. Other sources use the current
track and album metadata and research again on each track change.
When Qobuz provides a digital PDF booklet for the album, the service downloads
and reads its text for the guide. The overview summarizes the booklet author's
notes, recording circumstances and performers, highlighting the studio or venue,
techniques and equipment where documented. Track-specific details go in the
corresponding track notes. The booklet appears among the guide's sources.
For scanned booklets, the service attempts OCR on up to four opening and
closing pages. Booklets it still cannot read do not interrupt the guide.
This uses `pdftotext`, `pdfinfo`, `pdftoppm` (Poppler) and `tesseract` on the
service host.
For classical albums, Qobuz's work metadata groups movements even if the AI
divides them differently. Jazz records and live anthologies show separate song
sections; concept albums retain a whole-album section. If web research times
out, the guide labels its fallback to model knowledge and album metadata.

The prompts sent to the AI are plain text files in `src/prompts/` (installed
to `lib/omdrcctrl/prompts/`). To customize one on a box, copy it to
`<state_dir>/prompts/` under the same name and edit it; the copy is read on
every request, so no restart is needed. Delete it to return to the default.
Each file starts with `#` comment lines saying where it is used and what its
placeholders hold; leading `#` lines are never sent to the AI. `${name}`
placeholders are filled in by the service and must stay in the prompt text:

| File | Stage | Required placeholders |
|------|-------|-----------------------|
| `system.txt` | system prompt: the standing brief sent with every call, for all providers | — |
| `listening-research.txt` | listening guide web research | `${metadata}` (album and track list JSON) |
| `listening-guide.txt` | listening guide JSON structuring | `${metadata}`, `${research}` |
| `recommend-research.txt` | recommendation web research | `${quantity}` (how many recordings), `${request}` (user's text) |
| `recommend-queries.txt` | Qobuz search planning | `${research}` |
| `recommend-select.txt` | album selection | `${quantity}`, `${data}` (request, research, sources and candidates JSON) |

A custom file missing a required placeholder is rejected with an error naming
it. Any other `$` text is sent as written. The JSON output schemas stay in
`qobuz_ai.py`, so a prompt can change tone, language or emphasis but not the
fields the app reads. The kiosk keeps the last listening guide in browser
storage; reopen a different album to see a changed prompt's effect.

AI settings (Configuration → **AI settings**, or opened automatically by Ask AI
or the listening guide while no provider is configured) choose the model from a
list. In Claude account mode the entries are Claude Code aliases (`sonnet`,
`opus`, `fable`, `haiku`), which resolve to the newest model of that tier on
every call, so the list never needs refreshing; **Other…** accepts an exact
model name to pin one. The model a call actually ran on is recorded in
`<state_dir>/qobuz-ai-models.json`; when it changes, the next AI result shows a
one-time notice (above the AI results, or as a toast in the listening guide).

Keys are stored only on the server in `<state_dir>/qobuz-ai.json`, atomically
written with mode `0600`, and never returned by the settings API or saved in
browser storage. A blank key preserves the selected provider's saved key.
Alternatively, supply `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in the service
environment. Each explicit AI request has three stages (research, query planning
and selection), at most four Qobuz queries, and a time limit. API mode limits web
searches to four; account mode requests at most four searches and may use multiple
model turns within a stage. Only one AI request runs at a time. Changing
filters or restoring/lowering a result never automatically makes a paid AI call;
press the magnifier again in AI mode to obtain recommendations for changed filters.

The new endpoints are `GET/POST /qobuz/ai/settings` (public settings only on
read) and `POST /qobuz/ai/recommend?hires=1&...` with JSON
`{"prompt": "...", "count": 3}`. Mutations require JSON, the
`X-Qobuz-AI: 1` header, and a same-origin request when an Origin is supplied.
Regular `/qobuz/search` and `/qobuz/search/stream` accept `hires=1` too.

```ini
[qobuz_search]
enabled    = yes
app_id     =
timeout    = 10
cache_ttl  = 900
scan       = 250
want       = 20
auto_scan  = 1000
max_enrich = 30
renderer   =
played_limit = 1000
labels =
    Pentatone
    Decca
    Warner Classics: warner classics, erato
```

| key | meaning |
|---|---|
| `enabled` | `no` removes the endpoints (404). |
| `app_id` | Qobuz app id. Empty: upmpdcli.conf's `qobuzappid`, else the one the plugin reads from Qobuz's web player (the `app_id=` in the Location of any plugin track URL). |
| `timeout` | Seconds to wait for one Qobuz answer. |
| `cache_ttl` | Seconds a page of search results stays cached. Album details are kept a day. |
| `scan` | Albums read per query before answering. |
| `want` | Fewer results than this: read deeper, doubling, up to `auto_scan`. |
| `auto_scan` | How deep one search reads by itself; beyond it the answer offers `more`. |
| `max_enrich` | Result cards whose performers are fetched (one album request each, cached). |
| `renderer` | upmpdcli's `description.xml` URL for playing. Empty: found by SSDP on this machine (never on another host), picked by upmpdcli.conf's `friendlyname` when several run here. |
| `played_limit` | Albums remembered as played; `0` remembers none. |
| `labels` | Label groups, one per line: `Name` or `Name: keyword, keyword`. A group matches any label containing one of its keywords as whole words, ignoring case; with none, the name is the keyword. Empty: the built-in list. |

---

### Reserved section: `[qobuz_oauth]`

`[qobuz_oauth]` configures the conditional **Qobuz sign-in** button. It is
hidden unless an OAuth alert is active. All keys are optional:

```ini
[qobuz_oauth]
script = /usr/local/share/upmpdcli/cdplugins/qobuz/qobuz-init-oauth.py
upmpdcli_config =   ; empty: search ${PREFIX}/etc/open-media-drc, ${PREFIX}/etc, /etc
cache_config =      ; empty: <cachedir>/qobuz/config, cachedir from upmpdcli.conf
timeout = 45        ; the script fetches the Qobuz app id over the network
```

**How the flow works.** upmpdcli's `qobuz-init-oauth.py` does not serve
anything: it prints two sign-in URLs and exits. Signing in at qobuz.com
redirects the browser to `http://<host>:<plgmicrohttpport>/qobuz/oauth/?code=…`,
which is **upmpdcli's own media-server port**; its Qobuz plugin exchanges the
code and writes `user_auth_token` / `user_id` into `<cachedir>/qobuz/config`.

Two consequences the panel surfaces for you:

- **upmpdcli must be running** to catch the redirect — its port, on its own
  HTTP server. qobuzconnect2mpd is an unrelated program and cannot receive it;
  the reason a switch is needed at all is only that the panel treats the two
  renderers as mutually exclusive (both drive MPD). Rather than telling you to go
  and do it, the panel offers a **Switch to upmpdcli and sign in** button and
  re-runs the script once the port is listening. Switching back afterwards costs
  nothing: the token is on disk, and it is upmpdcli's alone.

- **the redirect host must be reachable from the browser.** The script can only
  guess it from the box's default route, so the panel also offers the address
  this page was reached on — which is provably reachable — and puts it first.
  The `localhost` variant is kept for a browser running on the box itself.

The panel then polls [`GET /qobuz/oauth/status`](#get-qobuzoauthstatus) and, when
the token file changes, offers the upmpdcli restart that makes the plugin pick it
up. Nothing is stored by omdrcctrl itself: the token file is written by upmpdcli,
and the panel only reads whether it is there.

### Reserved section: `[qconnect_oauth]`

`[qconnect_oauth]` configures qobuzconnect2mpd's separate sign-in action:

```ini
[qconnect_oauth]
binary = qobuzconnect2mpd
config =             ; empty: ~/.config/qobuzconnect2mpd, ${PREFIX}/etc, /etc
run_user =           ; empty: same AUDIO_USER as omdrcctrl, on both OSes
url_timeout = 45     ; app-id discovery / URL only; callback lives for 5 minutes
```

Here `-L` is both URL producer and callback receiver. The panel stops the normal
qobuzconnect2mpd service so the bootstrap can bind `qconnectport`, starts
`<binary> -c <config> -L`, captures its stdout URL (including its percent-encoded
redirect), and substitutes the hostname this browser used. The process remains
alive while the browser signs in. A zero exit means the mode-0600 token was
persisted; omdrcctrl then performs a normal renderer switch to
qobuzconnect2mpd, records it for the next boot, and shows
**qobuzconnect2mpd: Qobuz plugin connected**.

The same green statuses appear when the remembered renderer is restored at
boot. They deliberately report two independent facts:

- `qconnect2mpd: MPD connected OK` proves the local MPD control connection.
- `qobuzconnect2mpd: Qobuz plugin connected` is emitted only after Qobuz
  accepts the OAuth-backed cloud session, rather than merely finding a cached
  token.

Both are always written to the configured qobuzconnect2mpd log without
requiring optional info logging.

`run_user` is empty by default on both OSes because omdrcctrl, upmpdcli and
qobuzconnect2mpd all run as `AUDIO_USER`. The OAuth child therefore writes the
token with exactly the identity the normal renderer uses, with no impersonation
or extra sudo rule. A non-empty override remains available for non-standard
installations and uses non-interactive `sudo -u` when it differs from the
controller's user.

> **The two renderers do not share Qobuz credentials.** upmpdcli's token lives
> in `<cachedir>/qobuz/config` as `user_auth_token` / `user_id`.
> qobuzconnect2mpd keeps its own token under `qconnectstatedir` (normally
> `/var/db/qobuzconnect2mpd/user_token`). Each alert action selects the matching
> flow; signing into one renderer does not alter the other's credential.

### Reserved section: `[cdin]`

`[cdin]` points the **CD input** card at the S/PDIF capture bridge. It
configures nothing about the bridge itself — that is configured in
`/etc/rc.conf` (FreeBSD) or in the systemd unit (Linux) — only where to read it
from.

The card is one parser serving two implementations, because both emit the same
log grammar: `omdrc-cdin` (the OSS daemon, `cdin/`) on FreeBSD, and
`scripts/omdrc-cdin-alsaloop` supervising `alsaloop(1)` on Linux. See
`doc/CDIN-LINUX.md` for the implementation differences. The control policy is
the same on both: CD input is an exclusive source. START remembers and disables
MPD's audible output; STOP restores that exact output. The Spectrum FIFO is not
part of this gate and remains tied only to Spectrum-card visibility.

```ini
[cdin]
enabled = yes
# Must match the bridge's log: omdrc_cdin_logfile in /etc/rc.conf (FreeBSD) or
# OMDRC_CDIN_LOG_FILE in the unit (Linux).  This file IS the card.
log_file = /tmp/omdrc-cdin.log
# Checked with pgrep -x, to tell "stopped" from "broken".  Name the process
# that HOLDS the device — on Linux that is alsaloop, not the supervisor around
# it, because a live supervisor with a dead loop is silence under a green light.
# Unset takes the OS default: omdrc-cdin (FreeBSD) / alsaloop (Linux).
# process = omdrc-cdin
# The service name.  Shown in the UI, and what the card's Start/Stop button
# runs: `service omdrc_cdin onestart|onestop` (FreeBSD) or
# `systemctl --user start|stop omdrc-cdin` (Linux).  Unset takes the OS
# default: omdrc_cdin / omdrc-cdin.
# service = omdrc_cdin
# Whether that button exists at all.  Watching needs no privilege; on FreeBSD
# starting and stopping needs the rc.d grant in sudoers (below), while the
# Linux --user unit needs none.
control = yes
refresh = 5
# Past failures the card keeps.  Errors accumulate and stay; the healthy status
# line is replaced, so a quiet week does not push last night's dropout out.
max_events = 20
```

`control = no` keeps the card and removes the Start/Stop button — the right
setting on a box without the sudoers grant, where the button could only ever
fail. `enabled = no` removes the card entirely. `process` is what separates a
daemon that is *stopped* from one that is *failing*: a log file outlives the program
that wrote it, and without the process check a box whose CD bridge was switched
off last month would show a red light for whatever that log happened to end on.

### Reserved section: `[chain]`

`[chain]` configures the **Audio chain** card: the block diagram of who is
holding the sound devices and the LEDs on its external and virtual endpoints.

```ini
[chain]
enabled = yes
refresh = 4
# Re-ask through `sudo -n` when omdrcctrl is not root (see below).
privileged = yes
# The four roles, in flow order.  Omit a key to take the platform default;
# set it empty to drop that role, and its LED, from the diagram.
capture = /dev/dsp.capture
bridge  = /dev/dsp.play
loop    = /dev/dsp.loop
dac     = /dev/dsp.dac
```

Defaults per platform:

| role      | FreeBSD             | Linux     | what it is                                  |
|-----------|---------------------|-----------|---------------------------------------------|
| `capture` | `/dev/dsp.capture`  | *(from the configured role)* | the CD / S-PDIF input card, read by the bridge |
| `bridge`  | `/dev/dsp.play`     | `hw:1,0`  | what the players write into                 |
| `loop`    | `/dev/dsp.loop`     | `hw:1,1`  | the other side of that bridge, read by BruteFIR |
| `dac`     | `/dev/dsp.dac`      | `hw:0,0`  | the DAC everything ends up at               |

On FreeBSD these are the role symlinks
[`omdrc_audio`](../etc/rc.d/omdrc_audio) keeps pointed at the right cards,
plus the two cuse nodes `virtual_oss` creates. On Linux the capture role has no
conventional number, so rather than make every box name one here it follows the
capture interface selected on `/configuration`, read back from
`/run/omdrc/audio.roles` on every poll — an explicit `capture =` still wins. On Linux they are ALSA specs
written the way BruteFIR writes them (`hw:1,1`, `plughw:0,0`, `hw:Loopback,1`)
and translated to the `/dev/snd/pcmC<card>D<device>{p,c}` node `fuser` is asked
about. `capture` has no conventional number on Linux, so it stays off until you
name yours. A role left empty is not drawn: a box with no CD input sets
`capture =` and the input block disappears rather than sitting there
permanently grey.

The capture input and `omdrc-cdin` are one optional lane: neither its LED nor
either block is drawn unless the capture interface is attached **and**
`omdrc-cdin` is running. The virtual audio block shows a smaller LED directly
beside each of `dsp.play` and `dsp.loop` (or their configured Linux equivalents).
Hovering either LED names the device and its current holder. The compact button
under the diagram hides or restores the LED legend and remembers that choice.

**What the LEDs mean.** Brightness is one axis only — how open the device is:

| LED                | meaning                                                    |
|--------------------|------------------------------------------------------------|
| grey               | the device is not there (card unplugged, `virtual_oss` down) |
| dim red / green    | the device exists and **nobody has it open** — free to acquire |
| lit                | a process is holding it                                     |
| lit and breathing  | audio is actually going through it                          |

The last two are deliberately separate. BruteFIR opens the DAC the moment it
starts and holds it until it exits, and MPD keeps its output open while paused,
so a light driven by the descriptor alone would be green all day and would tell
you nothing. Whether audio is *flowing* comes from the source instead — MPD over
its own protocol, `omdrc-cdin` from the state line in its log. A holder we
cannot ask (an `mpv`, a squatter) counts as producing: we cannot prove it
silent, and it is the one to go and kill either way.

**Role assignment.** On FreeBSD the card also reads
`/var/run/omdrc_audio.roles`, which
[`omdrc_audio`](../etc/rc.d/omdrc_audio) writes on every scan. That is the
only way the panel can tell you the DAC role was a **guess** — two
playback-capable cards and no `omdrc_audio_dac` in `rc.conf`. A wrong guess
is invisible otherwise: the chain comes up, the DAC lights green, and every
byte goes to the wrong card. The card reports it as a warning; `service
omdrc_audio status` prints the candidates with the line to paste.

**Privilege.** `fstat` and `fuser` can only report descriptors of processes the
caller is allowed to debug. omdrcctrl runs as `AUDIO_USER`, which covers the
whole chain — BruteFIR, MPD and `omdrc-cdin` all run as that user — but *not* a
root process holding a device, which is half the point of the card. With
`privileged = yes` and a sudoers grant, one escalated call per poll closes that
hole:

```
<AUDIO_USER> ALL=(root) NOPASSWD: /usr/bin/fstat        # FreeBSD
<AUDIO_USER> ALL=(root) NOPASSWD: /usr/bin/fuser        # Linux
```

Without a grant the first `sudo -n` fails, is never retried (it would only fill
the auth log), and the card adds a line saying the listing is incomplete rather
than quietly showing a half-truth.

### Reserved section: `[spectrum]`

`[spectrum]` configures the optional live analyzer card. It is disabled by
default and uses an MPD FIFO output as a passive stream copy:

```ini
[spectrum]
enabled = no
mpd_output_name = OMDRC Spectrum
fifo_path = /tmp/omdrc-spectrum.fifo
sample_rate = 44100
bits = 32
channels = 2
refresh_hz = 25
fft_size = 16384
precision_fft_size = 65536
bands = 24
min_frequency = 31.5
floor_db = -40
fall_db_per_s = 30
vu_mode = bars
drc_delay_margin_ms = 150
```

See [Live Spectrum Analyzer](SPECTRUM_ANALYZER.md) for the matching MPD output
block, lifecycle, CPU cost, and limitations.

`sample_rate` must match the MPD FIFO output's `format` rate. The FIFO is raw
PCM, so the analyzer cannot discover the rate from the stream itself.

`refresh_hz` and `fall_db_per_s` are the two responsiveness knobs: how often a
frame is analysed, and how fast a bar falls back afterwards. There is no attack
setting — each band is peak-held across the whole frame interval, so a transient
lands on the bar whenever inside the frame it arrived. See
[Live Spectrum Analyzer → Responsiveness](SPECTRUM_ANALYZER.md#responsiveness).

`drc_delay_margin_ms` (default `150`) is how much less than the measured chain
the box holds the frames back, so they always reach a screen early; each screen
waits out the rest with its own delay. Raise it if a calibration reports the
meters arriving after the sound; see
[Live Spectrum Analyzer → Meter timing](SPECTRUM_ANALYZER.md#meter-timing).

### Keys common to all commands

| Key | Required | Description |
|---|---|---|
| `what` | yes | Label text shown in the UI |
| `group` | yes | Card/section name (`drc`, `apps`, `system`, or any custom name) |
| `type` | yes | `READ`, `WRITE`, or `LINK` |
| `cmd` | READ / WRITE | Shell command to execute |

### WRITE-only keys

| Key | Required | Description |
|---|---|---|
| `button` | yes | Text on the action button |
| `confirm` | no | `yes` — show a confirmation dialog before running (default: `no`) |

### READ-only keys

| Key | Required | Description |
|---|---|---|
| `refresh` | no | Auto-refresh interval in seconds; `0` or omitted = manual only |
| `details_root` | no | Root directory for dynamic details lookup (see below) |

### LINK-only keys

| Key | Required | Description |
|---|---|---|
| `url` | yes | URL opened in a new tab when the user taps **Open ↗** |

### Optional detail/status keys (READ or WRITE)

Any command can expose a **Details** button. Three mutually exclusive approaches:

| Key | Description |
|---|---|
| `process` | Process name checked with `pgrep -x`; Details button appears when the process is running. Prefer over `unit` for portable configs and to avoid systemd side-effects. |
| `unit` | Linux/systemd unit name; Details button appears when `systemctl is-active <unit>` exits 0. |
| `details_link` | External URL for a Details button that is *always* visible (not conditional on process/unit). |
| `details` | Absolute path to a `.md` file rendered on the details page (required with `process` or `unit`). |

`/status` is polled every 5 seconds for all commands that carry `process` or
`unit` together with `details`.

### Dynamic details (READ commands)

A READ command with `details_root` gets a **Details** button that appears
whenever the command's current output matches a directory containing
`README.md` or `INDEX.md` inside the root:

```
{details_root}/{output}/README.md   ← checked first
{details_root}/{output}/INDEX.md    ← fallback
```

Every time `/read/<id>` is called, the server checks whether the file exists
and includes `details_url` in the JSON response if it does. The frontend shows
or hides the button accordingly.

Example — DRC active-config status widget:

```ini
[drc_status]
what         = Active config
group        = drc
type         = READ
refresh      = 5
cmd          = ps -C brutefir -o args= 2>/dev/null \
               | sed -n 's|.*brutefir-\([^ ]*\)\.conf.*|\1|p' \
               | grep . || echo off
details_root = /path/to/filter-docs
```

When brutefir is running with `brutefir-120.blue+0dB.conf` the command
outputs `120.blue+0dB`. The server then looks for
`/path/to/filter-docs/120.blue+0dB/README.md`. If found, the Details button
appears and opens that file rendered as HTML.

Markdown files may use **relative paths** for images and links; they are served
from the same directory as the `.md` file via
`/details-dyn-asset/<id>/<config>/<path>`. Example layout:

```
/path/to/filter-docs/
├── 120.blue+0dB/
│   ├── README.md
│   └── img/
│       └── freq_response.png
└── 120.blue@rscreen-20260812/
    ├── README.md
    └── img/
        └── freq_response.png
```

### Widget behaviour

**WRITE** — clicking the button fires the command via `POST /run/<id>`.
The server uses `Popen` and waits up to 5 seconds for the process to exit.
If it exits within that window the button turns green (success) or red
(failure, stderr shown in a toast). If it does not exit within 5 seconds
(e.g. a GUI app that keeps running) it is assumed to have launched
successfully and the button turns green.

Set `os = FreeBSD` (or another value returned by Python's
`platform.system()`) to expose a command only on that operating system. Several
may be listed, comma-separated (`os = Linux, FreeBSD`). Commands for other
operating systems are omitted from both the page and the `/run/<id>` API.

**READ** — on page load the UI calls `GET /read/<id>`, runs the command
synchronously (10-second timeout), and displays the combined stdout+stderr
next to the label. The `↻` button triggers a manual re-fetch. With
`refresh = N` the output is also polled automatically every N seconds.

### Group ordering

The groups `drc`, `apps`, and `system` always appear in that order.
Any additional group names appear after them in the order they are first
encountered in the config file.

### Example: adding a READ status widget

```ini
[cpu_temp]
what    = CPU temperature
group   = system
type    = READ
refresh = 10
cmd     = sensors | awk '/Core 0/{print $3}'
```

### Example: a custom app launcher

```ini
[vlc]
what   = VLC media player
group  = apps
type   = WRITE
button = Launch
cmd    = vlc
```

### Example: a destructive action with confirmation

```ini
[stop_jack]
what    = Stop JACK audio server
group   = system
type    = WRITE
button  = Stop
confirm = yes
cmd     = systemctl --user stop jack
```

---

## HTTP API

All responses are JSON unless noted.

### `GET /`

Returns the rendered HTML control panel.

---

### `POST /run/<id>`

Execute a WRITE command.

```json
{ "ok": true }
{ "ok": false, "error": "stderr output or description" }
```

---

### `GET /read/<id>`

Execute a READ command and return its output. When the command has
`details_root` set and a matching Markdown file is found, `details_url` is
included.

```json
{ "ok": true,  "output": "120.blue+0dB", "details_url": "/details-dyn/drc_status/120.blue+0dB" }
{ "ok": true,  "output": "off" }
{ "ok": false, "output": "command not found: sensors" }
```

---

### `GET /status`

Server health check and status query. For every command that has both
`process` and `details` configured the server checks `pgrep -x <process>`.
For Linux/systemd commands that have both `unit` and `details` configured, the
server runs `systemctl is-active --quiet <unit>`. The browser polls this every
5 seconds.

```json
{ "ok": true, "units": { "drc_flat": "active", "drc_2db": "inactive" } }
```

---

### `GET /details/<id>`

Renders the static `details` Markdown file for command `<id>` as HTML.
Returns `404` if the command has no `details` key or the file is missing.

---

### `GET /details-asset/<id>/<path>`

Serves files relative to the static `details` Markdown file directory.

---

### `GET /details-dyn/<id>/<config>`

Renders `{details_root}/{config}/README.md` (or `INDEX.md`) as HTML for
a READ command with `details_root`. Returns `404` if no file is found.

---

### `GET /details-dyn-asset/<id>/<config>/<path>`

Serves files relative to the dynamic Markdown file directory (images, etc.).

---

### `GET /readme`

Renders this README as an HTML page.

---

### `GET /qconnect/status`

Reads the qobuzconnect2mpd status file and returns its display lines plus the
renderer's activity: `state` is the current phase (`NEW PLAYLIST RECEIVED`,
`RESOLVING STREAM`, `LOADING SEGMENT`, `BUFFERING`, `PLAYING`, `ERROR`, or
empty when nothing is in progress) and `events` is the daemon's activity ring,
oldest first — what it is doing while nothing is audible yet, or the error that
stopped it.  `line3` is kept as the newest ring entry for older readers.

`line1` is empty when the status file carries only a playback-state tag: the
controller has replaced or cleared the queue and there is no track to name.

```json
{ "ok": true, "line1": "[playing] Artist - Title  [1:23 / 4:56]", "line2": "FLAC 16 bit 44.1 kHz",
  "state": "LOADING SEGMENT",
  "events": ["11:24:03 queue received: 14 tracks, starting at item 0",
             "11:24:04 resolving stream URL 1/14 (7%)",
             "11:24:07 segment 7/52 (13%)"],
  "line3": "11:24:07 segment 7/52 (13%)" }
{ "ok": false, "line1": "", "line2": "", "state": "", "events": [], "line3": "" }
```

A daemon too old to report activity simply returns an empty `state` and no
`events`, and the card looks exactly as it did before.

---

### `GET /qconnect/log`

Returns the full content of the **active renderer's** log as a string, with the
source it came from.  `?renderer=qobuzconnect2mpd|upmpdcli` picks one
explicitly; anything else falls back to the renderer that is running, or the one
the boot service would start.

For upmpdcli the console log (`upmpdcli-console`) is preferred over its own log
file: a renderer that dies during startup reports why on the stderr its service
script captures, not in a log file it never got as far as writing.

```json
{ "ok": true, "content": "2026-05-15 14:32:01 [OUT] ...",
  "renderer": "upmpdcli", "source": "upmpdcli-console",
  "label": "upmpdcli (plugins)", "path": "/run/open-media-drc/upmpdcli-console.log" }
```

---

### `GET /logs/sources`

Lists the logs configured in `[logs]`, with the state of each file.

```json
{ "ok": true, "sources": [
  { "id": "upmpdcli-console", "label": "upmpdcli (plugins)",
    "path": "/run/open-media-drc/upmpdcli-console.log", "exists": true,
    "size": 4213, "mtime": 1787035072 } ] }
```

---

### `GET /logs/tail`

Tail of one configured log. `source` is a source id from `[logs]` (an unknown
id is a 404 — arbitrary paths cannot be read). `bytes` overrides how much is
read, clamped to `[4096, tail_bytes]`.

`truncated` says the tail starts mid-file (the partial first line is dropped);
`matches` holds the indices of the returned lines that trip a non-`ok` alert
rule, which the viewer marks.

```
GET /logs/tail?source=upmpdcli-console&bytes=65536
```

```json
{ "ok": true, "id": "upmpdcli-console", "label": "upmpdcli (plugins)",
  "path": "/run/open-media-drc/upmpdcli-console.log", "content": "…", "truncated": false,
  "matches": [2], "exists": true, "size": 4213, "mtime": 1787035072 }
```

---

### `GET /logs/alerts`

Evaluates every `[alert:<id>]` rule against the tail of each source it applies
to and returns what is currently true, most severe first. Polled by the web UI
every `alert_interval` seconds. `key` changes whenever the matched line or its
repeat count does, so a dismissed alert reappears on a fresh occurrence.

```json
{ "ok": true,
  "alerts": [ { "id": "qobuz_oauth", "severity": "warn",
                "message": "Qobuz login: OAuth initialisation not done",
                "hint": "Run …/qobuz-init-oauth.py as the audio user, …",
                "source": "upmpdcli-console", "source_label": "upmpdcli (plugins)",
                "line": "0$qobuz$: Qobuz login: oauth initialisation not done",
                "count": 1, "at": 1787035072, "key": "8f1c2ad0b3e4f567" } ],
  "sources": [ { "id": "upmpdcli-console", "…": "as in /logs/sources" } ],
  "status_sources": [ { "id": "upmpdcli-console", "…": "watched by ok rules" } ] }
```

`status_sources` is the subset of `sources` that `ok` rules read. With no `ok`
alert active, the UI uses it to say whether the connection status is merely
quiet or the log it would come from has not been written yet.

---

### `GET /cdin/status`

What the CD input card paints: the reduction of `omdrc-cdin`'s log to a verdict,
two device states, the latest stats line and the event list.

```json
{ "ok": true, "enabled": true, "running": true,
  "process": "omdrc-cdin", "service": "omdrc_cdin",
  "log": { "path": "/tmp/omdrc-cdin.log", "exists": true,
           "size": 48213, "mtime": 1787035072 },
  "led": "green", "summary": "idle — waiting for audio, output released",
  "state": "idle", "state_why": "digital silence long enough to release the output",
  "capture": { "kind": "capture", "label": "capture", "path": "/dev/dsp.capture",
               "available": true, "error": "", "held": false,
               "at": "2026-08-20 08:01:44" },
  "output":  { "kind": "playback", "label": "output", "path": "/dev/dsp.play",
               "available": true, "error": "", "held": false,
               "at": "2026-08-20 08:59:31" },
  "stats": "lead 1962 ms (min 1955, max 1972)  drift +1.2 ppm …  starves 0 …",
  "stats_at": "2026-08-20 08:12:12",
  "stats_fields": { "lead_ms": 1962, "lead_min_ms": 1955, "drift_ppm": 1.2,
                    "horizon_h": 46, "drops_bytes": 0, "starves": 0,
                    "silence": "0%", "up_s": 125 },
  "metrics": [ { "key": "lead", "label": "buffer", "value": "1962 ms (min 1955)",
                 "level": "ok" },
               { "key": "starves", "label": "underruns", "value": "0", "level": "ok" } ],
  "problems": [],
  "last_error": { "at": "2026-08-20 08:00:01", "severity": "error",
                  "text": "playback /dev/dsp.play: unavailable — …" },
  "active": true, "control": true,
  "events": [ { "at": "2026-08-20 08:00:01", "severity": "error",
                "text": "playback /dev/dsp.play: unavailable — No such file or directory (retrying every 2 s)" },
              { "at": "2026-08-20 08:59:31", "severity": "ok",
                "text": "state idle: digital silence long enough to release the output" } ],
  "truncated": false }
```

`led` is one of `green`, `red`, `idle` and follows device **availability**
only — never whether the output happens to be `held` at this instant, which
swings back and forth all day in normal operation.

`active` is narrower than `running`: it is true only while a disc is playing
*through* the bridge, and it is what decides the card's size. `metrics` and
`problems` are the `[stats]` line reduced — a chip is a measurement, a problem
is a measurement that has already cost something audible (an underrun is a
dropout that happened, and nothing else in the UI would ever mention it again).
`stats_fields` carries the same numbers unformatted; a field the line does not
carry is **absent rather than zero**, because a capture-only run has no lead at
all and `lead 0` would read as a fault. `last_error` is the newest failure in
the window, kept after the condition clears.

`available` is `true`, `false`, or `null` for "not known yet": a daemon that has
just started, or whose log was rotated out from under it, has said nothing about
that end, and that is not the same answer as "broken". Only `false` is a red
light.

`events` keeps every `error`/`warn` in the scanned window (newest
`max_events`, with `truncated` set when older ones were dropped) plus the single
most recent healthy line, in log order. `running` is false whenever the process
is absent, and `led` is then `idle` regardless of what the log says.

---

### `POST /cdin/control`

```json
{ "action": "start" }        // or "stop"
```

Runs `service omdrc_cdin onestart|onestop` and answers with a fresh
`/cdin/status` under `status`, so the card repaints from the truth instead of
from the poll that was already in flight.

**The rc verb's exit status is not the answer.** `onestart` forks a `daemon(8)`
and returns immediately, so it can report success while the daemon dies a
moment later on a device that is not there; `onestop` returns before the
process has finished closing its devices. So the process itself is polled
(`pgrep -x`) until it agrees, for up to `CDIN_SETTLE_SECONDS`, and that is what
`ok` reports. A failure whose output mentions sudo gets the missing-grant hint
appended. Returns 403 when `control = no`, 404 when the card is disabled.

---

### `GET /qobuz/oauth/status`

Whether the Qobuz plugin holds a token, plus the two preconditions for a sign-in
to succeed. `token` is true only when both `user_auth_token` and `user_id` are
present; `token_mtime` is what the UI watches to detect the redirect landing.

```json
{ "ok": true, "token": false, "user_id": "", "token_mtime": 1786979798,
  "cache_config": "/home/giacomo/.cache/upmpdcli/qobuz/config",
  "upmpdcli_running": true, "script_present": true,
  "script": "/usr/local/share/upmpdcli/cdplugins/qobuz/qobuz-init-oauth.py",
  "upmpdcli_config": "/usr/local/etc/open-media-drc/upmpdcli.conf" }
```

---

### `POST /qobuz/oauth/start`

Runs `qobuz-init-oauth.py` (a few seconds — it fetches the Qobuz app id) and
returns the sign-in URLs it printed. The script exits immediately; the redirect
is caught by upmpdcli, so there is no session to keep alive here.

`urls` is ordered best-first, with exactly one `primary`: the address this
request arrived on when it differs from the script's guess, otherwise the
script's network URL. `local` marks the `localhost` variant, which is never
primary while a network URL exists.

```json
{ "ok": true, "upmpdcli_running": true, "token": false,
  "urls": [ { "url": "https://www.qobuz.com/signin/oauth?ext_app_id=…&redirect_url=http://192.168.1.9:49149/qobuz/oauth/",
              "host": "192.168.1.9", "port": 49149, "local": false, "primary": true,
              "label": "the address you are using now (192.168.1.9)" } ],
  "output": "This script must run on the same machine as upmpdcli\n…" }
{ "ok": false, "error": "upmpdcli.conf not found; set upmpdcli_config in [qobuz_oauth]" }
```

---

### `GET /qconnect/oauth/status`

Returns the tracked qobuzconnect2mpd bootstrap session. `phase` is `idle`,
`starting`, `waiting`, `activating`, `connected`, or `error`; a page reload can
therefore restore a sign-in that is still waiting for its redirect.

```json
{ "ok": true, "phase": "waiting", "running": true, "connected": false,
  "binary": "/usr/local/bin/qobuzconnect2mpd",
  "config": "/usr/local/etc/qobuzconnect2mpd.conf",
  "run_user": "",
  "urls": [ { "url": "https://www.qobuz.com/signin/oauth?ext_app_id=…&redirect_url=http%3A%2F%2F192.168.1.9%3A9093%2Foauth%2Fcallback%2F…",
              "host": "192.168.1.9", "port": 9093, "primary": true } ] }
```

---

### `POST /qconnect/oauth/start`

Stops the normal qobuzconnect2mpd service, starts its configured `-L` bootstrap
as `AUDIO_USER`, and waits up to `url_timeout` for the URL. The callback
process continues in the background. When it exits successfully the endpoint's
worker switches to qobuzconnect2mpd and records that renderer for boot; poll the
status endpoint for `phase: connected`.

Calling start while the same bootstrap is active returns its existing session
instead of starting a second callback receiver.

```json
{ "ok": true, "phase": "waiting", "running": true,
  "urls": [ { "url": "https://www.qobuz.com/signin/oauth?…",
              "primary": true } ] }
{ "ok": true, "phase": "connected", "running": false, "connected": true,
  "qobuzconnect2mpd_running": true }
{ "ok": false, "phase": "error",
  "error": "qobuzconnect2mpd.conf not found; set config in [qconnect_oauth]" }
```

---

### `POST /renderer/restart`

Restarts one renderer in place, without switching to the other. Body:
`{"target": "upmpdcli"|"qobuzconnect2mpd"}`; anything else is a 400. Used by the
OAuth panel so upmpdcli picks up a freshly stored token.

```json
{ "ok": true, "running": true }
{ "ok": false, "error": "could not stop upmpdcli" }
```

---

### `POST /qconnect/restart`

Restarts qobuzconnect2mpd: on Linux via `sudo systemctl stop`+`start`, on
FreeBSD via `sudo service qobuzconnect2mpd onestop`+`onestart`. Enabled in the
web UI only while qobuzconnect2mpd is the active renderer.

```json
{ "ok": true }
{ "ok": false, "error": "..." }
```

---

### `GET /qconnect/services`

Returns the running state of the two mutually-exclusive renderers, polled by the
web UI to keep the toggle in sync with reality (Linux: `systemctl
is-active <name>`, unprivileged; FreeBSD: `service <name> onestatus`).

`remembered` is the renderer recorded by the last successful switch — the one
the boot service restores after a reboot (see `POST /qconnect/switch`). It is
`null` until the toggle has been used at least once.

```json
{ "ok": true, "qobuzconnect2mpd": true, "upmpdcli": false,
  "remembered": "qobuzconnect2mpd" }
```

---

### `GET /drdb/now`

Artist, album and title for the track the renderer card is showing, as the DR
versions page seeds its search. MusicPD's queue tags are preferred;
qobuzconnect2mpd's status line is the fallback, and `album` is then empty
because that renderer publishes none.

```json
{ "ok": true, "artist": "Dinosaur Jr.", "album": "", "title": "No Friends",
  "state": "play" }
```

---

### `GET /drdb/search`

Versions of one record in the Dynamic Range database, best master first.
`artist` and `album` default to whatever `GET /drdb/now` reports; either may
be empty, but not both. `truncated` says the listing hit `max_pages`.

```json
{ "ok": true, "artist": "Dinosaur Jr.", "album": "Green Mind",
  "truncated": false,
  "rows": [ { "id": 60311, "artist": "Dinosaur Jr.", "album": "Green Mind",
              "year": "1991", "dr": 12, "dr_min": 11, "dr_max": 14,
              "codec": "Lossless", "source": "Vinyl",
              "url": "https://dr.loudness-war.info/album/view/60311" } ] }
```

A database that cannot be reached answers `502` with `{"ok": false, "error": ...}`.

---

### `GET /drdb/album/<id>`

One version's detail page: its fields, its per-track DR, and the DR-meter log
it was uploaded with, parsed into `tracks` (the only place track *names*
appear, which is what lets the page tell whether a version contains the song
now playing).

```json
{ "ok": true, "album": {
    "id": 186383, "artist": "Dinosaur Jr.", "album": "Sweep It Into Space",
    "year": "2021", "dr": 8, "dr_min": 7, "dr_max": 9,
    "track_dr": [7, 8, 9, 8, 8, 8, 8, 8, 8, 8, 8, 8],
    "codec": "Lossless", "source": "Download", "label": "Jagjaguwar",
    "comment": "…", "log": "foobar2000 1.5.5 / Dynamic Range Meter 1.1.1…",
    "tracks": [ { "dr": 7, "peak": "0.00 dB", "rms": "-8.34 dB",
                  "duration": "4:12", "title": "01-I Ain't" } ] } }
```

---

### `POST /dr/measure` · `GET /dr/measure` · `POST /dr/measure/cancel`

Start measuring the playing record, read the job, or stop it. One job at a
time (`409` while one runs). The state never carries a track URL:

```json
{ "ok": true, "job": {
    "status": "running", "album": "Get Yer Ya-Ya's Out!", "fraction": 0.34,
    "current": 3, "message": "Carol: downloading 42%",
    "album_dr": 8, "discs": {},
    "tracks": [ { "title": "Jumpin' Jack Flash", "track": 1, "disc": null,
                  "status": "done", "dr": 8, "dr_exact": 7.71,
                  "peak_db": 0.0, "rms_db": -9.29, "error": "" } ] } }
```

---

### `POST /qconnect/switch`

Switches the active renderer. qobuzconnect2mpd and upmpdcli must never run at the
same time, so the currently-running service is stopped first, MPD playback is
stopped and its queue cleared (`mpc stop` / `mpc clear`), then the target is
started. On Linux this is done with `sudo systemctl start|stop` (both
renderers are systemd system services with `User=AUDIO_USER`, needing the
sudoers grant above); on FreeBSD with `sudo service <name> onestart|onestop`.

```json
// request
{ "target": "upmpdcli" }
// response
{ "ok": true, "active": "upmpdcli" }
{ "ok": false, "error": "upmpdcli exited immediately after starting",
  "renderer": "upmpdcli",
  "detail": "ld-elf.so.1: Shared object \"libnpupnp.so.13\" not found ...",
  "log_source": "upmpdcli-console", "log_label": "upmpdcli (plugins)",
  "log_path": "/run/open-media-drc/upmpdcli-console.log" }
```

A zero exit from the service script is not proof of a running renderer: both are
launched through `daemon(8)`, which forks and returns before the binary has done
anything.  The switch therefore waits (up to `RENDERER_START_TIMEOUT`, 5 s) for
the target to actually appear, and reports a renderer that died on startup as a
failure — with the tail of its own log in `detail`, which the card shows in
place rather than in a toast.  A failed switch is not remembered for the next
boot.

**Linux:** both `qobuzconnect2mpd` and `upmpdcli` are systemd SYSTEM services
with `User=AUDIO_USER` (like `mpd.service`'s own `/etc` drop-in and
`omdrcctrl.service` itself) — deliberately not `systemd --user`. A `--user`
unit's `After=network-online.target` is silently a no-op (that target does not
exist for `systemctl --user`), which let the renderer start before DHCP/DNS
were up; for `qobuzconnect2mpd` that is not cosmetic, since it fetches its
Qobuz app credentials and joins its mDNS multicast group exactly once at
startup with no retry, so a race there left the phone unable to discover the
endpoint and every Qobuz login failing for the rest of that boot.

Because they are system units, `AUDIO_USER` (the identity omdrcctrl and
`omdrc-renderer` both run as) needs passwordless sudo for exactly their
start/stop, mirroring the FreeBSD rc.d grant below rather than the old
`XDG_RUNTIME_DIR`/`DBUS_SESSION_BUS_ADDRESS` user-bus reach-around. The same
grant covers `mpd.service`, for the Restart button on the MPD panel: MPD can
wedge without crashing (observed once under memory pressure — its accept()
loop starved while the process itself stayed up, so `Restart=on-failure`
never triggered), and the only recovery is a manual restart:

```
AUDIO_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start qobuzconnect2mpd.service, \
    /usr/bin/systemctl stop qobuzconnect2mpd.service, \
    /usr/bin/systemctl start upmpdcli.service, /usr/bin/systemctl stop upmpdcli.service, \
    /usr/bin/systemctl start mpd.service, /usr/bin/systemctl stop mpd.service
```

No entry is needed for `is-active` or `status`: those are unprivileged reads
against a system unit on every mainstream distro. Keep
`qconnectstatedir = AUDIO_HOME/.local/state/qobuzconnect2mpd` explicit in
`qobuzconnect2mpd.conf` — the same explicit-path discipline FreeBSD already
uses for `/var/db/qobuzconnect2mpd` below — rather than relying on the
binary's own `$HOME`-derived fallback to keep agreeing with
`prepare-renderer-runtime.sh`'s chown target across every future build.

**FreeBSD:** the service user must be able to run, password-free, the relevant
commands. First align qobuzconnect2mpd with the same `AUDIO_USER` used by
upmpdcli and omdrcctrl:

```sh
sudo sysrc qobuzconnect2mpd_user=AUDIO_USER
sudo sysrc qobuzconnect2mpd_group=AUDIO_USER_PRIMARY_GROUP
sudo sysrc qobuzconnect2mpd_homedir=/var/db/qobuzconnect2mpd
```

Keep `qconnectstatedir = /var/db/qobuzconnect2mpd` in
`/usr/local/etc/qobuzconnect2mpd.conf`. When migrating an existing installation,
stop that renderer and transfer its private state once before restarting it:

```sh
sudo service qobuzconnect2mpd onestop
sudo chown -R AUDIO_USER:AUDIO_USER_PRIMARY_GROUP /var/db/qobuzconnect2mpd
```

The dedicated `qobuzconnect2mpd` account can remain present but is no longer
used. Renderer start/stop still needs the following rc.d grant in `sudoers`:

```
omdrcctrl ALL=(root) NOPASSWD: /usr/sbin/service qobuzconnect2mpd onestart, \
    /usr/sbin/service qobuzconnect2mpd onestop, \
    /usr/sbin/service upmpdcli onestart, /usr/sbin/service upmpdcli onestop
```

The **CD input** card's Start/Stop button needs the same shape of grant for its
own service; without it, set `control = no` in `[cdin]` rather than leaving a
button that can only fail:

```
omdrcctrl ALL=(root) NOPASSWD: /usr/sbin/service omdrc_cdin onestart, \
    /usr/sbin/service omdrc_cdin onestop
```

The qobuzconnect2mpd **sign in** action needs no additional grant: its OAuth
bootstrap runs directly as the same `AUDIO_USER` as omdrcctrl and both
renderers.

No entry is needed for `onestatus`. omdrcctrl also retains its unprivileged
process check as a compatibility fallback for older rc scripts whose pidfiles
were not traversable.

**Remembered across reboots.** A successful switch writes the target name to
`last_renderer` in the shared state directory (beside `drc.sh`'s `last_arg` —
`/var/db/omdrc` for root or `${XDG_STATE_HOME:-~/.local/state}/omdrc` for the installed service user). At boot `scripts/omdrc-renderer start`
reads it and brings that renderer up, so the box returns to the renderer it was
left on:

| | boot service | enable |
|---|---|---|
| FreeBSD | `etc/rc.d/omdrc_renderer` | `sysrc omdrc_renderer_enable=YES` |
| Linux | `etc/systemd/system/omdrc-renderer.service` | `sudo systemctl enable --now omdrc-renderer.service` |

Both renderers must then be left **disabled** in `rc.conf` / at the systemd
system level — one enabled there would start at boot behind the restore
service, leaving two front-ends driving MPD at once. Switching uses the `one`
verbs (`service upmpdcli onestart`), which ignore the rcvar, so disabling costs
nothing.

If omdrcctrl and the boot service resolve *different* state directories — an
installed setup where the panel runs as an unprivileged service user
(`~/.local/state/omdrc`) and the rc script runs as root (`/var/db/omdrc`) — pin
`OMDRC_STATE_DIR` in `omdrc.conf` so both read the same file. Run-from-repo
needs nothing: both land on the checkout.

The helper is also usable by hand:

```bash
scripts/omdrc-renderer status          # remembered + what is running
scripts/omdrc-renderer show            # just the remembered name
scripts/omdrc-renderer set upmpdcli    # record without starting anything
scripts/omdrc-renderer start           # start the remembered one
```

---

### `GET /brutefir/cpu`

Returns per-process CPU usage for all running `brutefir` instances, plus the
sum. Uses a BSD/Linux-compatible `ps axo pid,pcpu,args` parser and matches the
process by its **`argv[0]` basename** (`brutefir`), so it works even on Linux
where brutefir renames its `comm` to an internal thread name; editors/greps that
merely mention a brutefir path are excluded.

```json
{
  "ok": true,
  "procs": [
    { "pid": "12345", "cpu": 24.5 },
    { "pid": "12346", "cpu": 23.8 }
  ],
  "total": 48.3
}
```

`procs` is empty (not an error) when brutefir is not running.

---

### `GET /mpd/info`

Full audio-chain snapshot used by the MPD panel. Locates the MPD/musicpd
daemon (`pgrep -x`), reads its config to find the control port, queries it for
the playing stream, and inspects the downstream stages.

```json
{
  "ok": true,
  "running": true,
  "cpu": 3.1,
  "conf": "/etc/mpd.conf",
  "port": "6600",
  "client": "mpc",
  "state": "playing",
  "song": "Artist - Title",
  "audio": "192000:24:2",
  "sample_rate": 192000,
  "bit_depth": 24,
  "channels": 2,
  "is_linux": true,
  "virtual_oss_rate": null,
  "alsa_rate": 192000,
  "alsa": { "card": 0, "device": 0, "format": "S32_LE", "rate": 192000,
            "channels": 2, "period_size": 8192, "buffer_size": 32768 },
  "brutefir_rate": 192000,
  "rate_status": { "kind": "match", "text": "SAMPLE RATE MATCH" },
  "path_status": { "kind": "drc", "text": "Full-resolution DRC · no resampling",
                   "detail": "BruteFIR applies room correction at the native rate …" }
}
```

- **`audio` / `sample_rate` / `bit_depth` / `channels`** — the stream MPD
  reports. When modern `mpc` omits the `audio:` line, the value is read
  directly over the MPD protocol (`status` command on the control port).
- **`alsa`** (Linux) — parsed from `/proc/asound/card*/pcm*p/sub*/hw_params`;
  this is exactly what the DAC is being fed *right now*. `null` when no stream
  is open. On FreeBSD `virtual_oss_rate` is reported instead.
- **`rate_status`** — `kind` is `match` / `mismatch` / `unknown`; compares MPD
  against virtual_oss + BruteFIR.
- **`path_status`** — plain-language verdict for the bit-perfect hint:
  - `match` → **Bit-perfect passthrough** (DRC off, all rates equal)
  - `drc` → **Full-resolution DRC · no resampling** (BruteFIR engaged at native rate, 64-bit float)
  - `mismatch` → **Resampling active**
  - `unknown` → not enough information (e.g. nothing playing)

---

### `GET /filter-response`

Renders the verified **DRC response** page: one selectable magnitude/phase
chart, checksum verdict, curve checkboxes, and provenance details. Linked from
the DRC card on the main page.

---

### `GET /brutefir-config`

Renders the live **BruteFIR configuration** page, opened in a new tab by the
DRC card's **Configuration ↗** button. Its browser and visible page titles name
the geometry and filter design actually loaded.

### `GET /drc/brutefir-config`

Finds the real running BruteFIR process by `argv[0]`, reports its complete
command line, follows the `.conf` argument, and lists the coefficient filenames,
formats and `attenuation:` values declared there. Every readable `.raw` is
decoded in its declared format and FFT-analysed on demand. The safe attenuation
is the worst filter peak gain plus a 1 dB margin, rounded upward to 0.1 dB; it is
not read from a stored manifest.

```json
{
  "ok": true, "running": true,
  "geometry": "120.blue", "design_id": "rscreen.v2",
  "command_line": "brutefir /.../brutefir-192000@rscreen.v2.conf -daemon",
  "config_path": "/.../brutefir-192000@rscreen.v2.conf",
  "configured_attenuation_db": 3.0,
  "safe_attenuation_db": 2.7,
  "headroom_safe": true,
  "filters": [
    {"channel": "Left", "filename": "/.../L.raw", "format": "FLOAT64_LE",
     "peak_gain_db": 1.62, "configured_attenuation_db": 3.0,
     "safe_attenuation_db": 2.7, "safe": true}
  ]
}
```

When BruteFIR is stopped, `running` is false and no saved or guessed config is
substituted. Built-in coefficients such as `dirac pulse`, missing files and
non-RAW filenames remain visible but are explicitly marked as not analysable.

---

### `GET /drc/geometry`

Returns the active filter set (geometry) and every set installed under
`configs/`, as reported by `drc-status.sh --geometry` and `drc.sh geometry
--list`. Feeds the picker in the DRC card title. The active set is always
included in `available`, even if it is no longer on disk, so the UI can always
show what is running.

```json
{ "ok": true, "geometry": "120.blue", "available": ["120.blue", "185", "flat"] }
{ "ok": false, "error": "drc_status not configured" }
```

---

### `POST /drc/geometry`

Switches the active filter set: `{"geometry": "<name>"}`. The name must be one
that `drc.sh geometry --list` reported — the request body never becomes an
argument of its own — and the command is run as an argument vector, not through
a shell.

BruteFIR loads its coefficients from the `.conf` it was started with, so this is
**not** a live operation: `drc.sh geometry <name>` records the choice and
re-applies the current state, which stops BruteFIR and brings the chain back up
on the new set's config. The sample rate does not change, so the DAC keeps its
clock lock. The request therefore blocks until the new set is actually up (or
has failed) — up to 120 s, since the restart includes the DAC warm-up and its
verify retries — and `output` carries `drc.sh`'s report, including notes about
any degradation (a set without the current variant falls back to its plain
filter; a set without the current rate falls back to that set's highest rate).
When DRC is off only the choice is recorded; it applies when DRC is next turned
on.

```json
{ "ok": true,  "geometry": "185", "output": "filter set 185 has no 44100 Hz config — switching to 192k\n…" }
{ "ok": false, "error": "unknown filter set: bogus" }
```

---

### `GET /drc/filter-response`

Returns the FFT analysis of the FIR filters loaded by the **running** BruteFIR
and, only after provenance verification, measured and predicted room curves.
The active `.conf` is located from BruteFIR's command line; it carries the
absolute paths to its coeff (`.raw`) files, their sample format, and the
sampling rate — so no extra configuration is required. When BruteFIR is not
running there is no active filter and the endpoint says so.

```json
{
  "ok": true, "running": true,
  "geometry": "120.blue", "rate": 192000, "conf": "brutefir-192000.conf",
  "verification": {"status": "verified", "bundle_id": "6e84c487…"},
  "channels": [
    { "name": "Left", "color": "#388bfd", "file": "L.raw", "format": "FLOAT64_LE",
      "attenuation": 3.0, "taps": 524288,
      "delay_ms": 500.01,
      "freqs": [10.0, …], "mag": [-1.2, …], "phase": [-43.1, …], "gd": [12.4, …] }
  ]
}
{ "ok": false, "running": false, "error": "BruteFIR is not running — no active filter loaded." }
```

Each channel's impulse response is read with NumPy, transformed with `rfft`,
and reduced to ~700 log-spaced points in the audio correction band. `mag` is
the magnitude in dB (the raw filter transfer function, including its
`attenuation`), `phase` is the wrapped phase after removing the estimated bulk
FIR delay, and `gd` is residual group delay in milliseconds. **The filter files
are never modified** — they are generated externally with REW + SoX and only
read here.

The endpoint hashes the exact active L/R files and matches path, SHA-256,
format, rate and attenuation against a manifest. It then verifies the manifest
bundle ID, analysis SHA-256, and every analysis input hash. A match adds
`frequencies_hz`, selectable `traces`, and `details`. On any mismatch, those
stored measurement/prediction fields are withheld and `channels` remains only
as a live diagnostic.

---

### `GET /spectrum/settings`

Returns the configured analyzer settings and the latest server-side frame
state. The feature may be present but disabled:

```json
{
  "ok": true,
  "enabled": false,
  "output_name": "OMDRC Spectrum",
  "fifo": "/tmp/omdrc-spectrum.fifo",
  "sample_rate": 44100,
  "refresh_hz": 5,
  "frame": { "ok": false, "state": "idle", "error": "not started" }
}
```

### `GET /spectrum/stream`

Server-Sent Events stream used by the Spectrum card. Opening this endpoint
starts the FIFO reader and enables the matching MPD output; closing it disables
the MPD output again when no clients remain. The optional `mode` query parameter
(`music` | `precision`) selects the FFT window. Multiple clients share one
capture thread.

Each event carries one JSON frame. While running it also reports `mode`,
`fft_size`, and `drc_delay` — the DRC sync delay in seconds currently applied to
keep the display aligned with the audible (post-BruteFIR) signal (`0` when DRC
is bypassed). A frame identical to the one before it is not sent at all, so a
paused source produces no traffic and a fault message does not flicker against
live frames:

```json
{
  "ok": true,
  "state": "running",
  "rate": 44100,
  "mode": "music",
  "fft_size": 16384,
  "drc_delay": 0.671,
  "bands": [
    { "freq": 31.5, "label": "31.5", "lo": 28.1, "hi": 35.5 }
  ],
  "left": [-62.4],
  "right": [-60.8],
  "vu": {
    "left_rms": -21.2,
    "right_rms": -20.7,
    "left_peak": -7.4,
    "right_peak": -7.1
  }
}
```

---

### `GET /system/advanced`

FreeBSD-only diagnostic endpoint. Returns the outputs of:

```sh
sysctl dev.pcm.0
sysctl hw.usb.uaudio
```

```json
{
  "ok": true,
  "sections": [
    { "title": "sysctl dev.pcm.0", "ok": true, "output": "..." },
    { "title": "sysctl hw.usb.uaudio", "ok": true, "output": "..." }
  ]
}
```

---

## Built-in monitoring panels

In addition to the configurable command cards, fixed monitoring panels always
appear on the page. The order is by how often a panel is worth a look, not by
kind: **Digital Room Correction** first, then **Renderer**, **CD input**,
**Spectrum** and **MPD**, then the remaining command groups (**Applications**, plus any custom
group), the diagnostic panels below them (Brutefir CPU, RAM, Audio devices,
Advanced, Top CPU), and finally **System** and the **Logs** card.

Auto-refreshing panels show a client-side countdown such as `refresh: 5s`.
The circular arrow button in each panel header refreshes that panel immediately
and resets the countdown.

### CD input

Reports `omdrc-cdin`, the S/PDIF capture bridge that feeds a CD transport into
the DRC chain. The panel **watches** it rather than driving it: the daemon runs
continuously from boot (`omdrc_cdin_enable="YES"`) and manages its own devices,
holding `/dev/dsp.play` only while audio is actually on the wire and releasing
it after a run of digital silence. Nothing needs pressing for a disc to play.

**The card is the size of its news.** A bridge with no disc in the player has
one line's worth, and it takes one line:

| | the card | why |
|---|---|---|
| **playing** | full size, opened by itself | the only state with anything to watch |
| **idle** / no carrier | the status line and a `▸` | still polling, so a disc opens it again |
| **stopped** | the status line and **Start** | nothing to report and one thing to do |

Expanding or collapsing by hand sticks until the daemon's own state changes —
what the bridge started doing is more interesting than the click before it.
Polling continues while collapsed, which is what lets the card open itself.

Everything shown is parsed from the daemon's log (`log_file` in `[cdin]`, which
must match `omdrc_cdin_logfile` in `rc.conf`):

- an **LED** and a one-line summary, green while the bridge is doing its job —
  `playing — audio on the wire`, `idle — waiting for audio, output released` —
  and red when an end cannot be opened: `capture unavailable — No such file or
  directory`;
- under it, in red, the **last failure**, kept there after the condition
  clears, because that is the thing a live status line can never say — with a
  **dismiss** button, since the only one who can know when that line has
  outlived its usefulness is the person reading it. Dismissing writes a
  watermark (`cdin_error_ack` in the state directory), so it is a note about
  the reader, not about the daemon: failures *newer* than the dismissed one
  still appear, the event list below keeps the history, and nothing is deleted.
  Clearing the log would be the obvious alternative and is the wrong one — the
  card reads the daemon's current state, device rows and stats out of those
  same lines, so it would go blind to hide one sentence;
- both **device paths** with their state: `capture /dev/dsp.capture free`,
  `output /dev/dsp.play held`;
- the `[stats]` line as **chips** — `buffer 1962 ms (min 1955)`,
  `underruns 0`, `dropped 0 B`, `drift +1.2 ppm, fills in 46 h`, `silence`,
  `up` — with anything that already cost something audible spelled out in a
  sentence below them (`3 underruns — the output ran dry, which is an audible
  dropout`). The raw line is kept underneath, as the daemon wrote it;
- a scrolling **event list**.

Three buttons: **↻** refreshes now, **Log** opens the whole `omdrc-cdin` log in
the Logs card, and **Stop** / **Start** performs the source hand-off around the
rc service. START first remembers the enabled MPD output and disables
`OKTO-DAC`, `DRC-native`, and `DRC-resamp`; if that gate fails, CD-in is not
started. STOP waits for CD-in to release its output, then restores the remembered
MPD output. The `OMDRC Spectrum` FIFO is deliberately untouched. `control = no`
in `[cdin]` removes the hand-off button.

Two rules decide what goes where, and they are the whole design of the card:

- **The LED follows device availability only.** Red means an end could not be
  opened, i.e. no disc could play right now. A *released* output device is the
  daemon working correctly and never colours anything — a light that went amber
  every time the music stopped would be a light nobody reads.
- **Failures are kept; health is replaced.** Every error stays in the list, in
  red, in chronological order, even after the condition clears. The healthy
  status line is replaced rather than accumulated, so it is normally the last
  line — but not when something has gone wrong since. A live status line can
  never say "the output was missing for ten minutes this morning", and that is
  exactly the thing worth saying.

A daemon that is **not running** is reported as idle, not broken, however
alarming the tail of its log is — the same rule the `[alert:*]` rules apply to a
stopped renderer. Its log outlives it, and nothing is unavailable when nothing
is trying to open it. If the daemon has never run *and* left no log, the card
hides itself: on a box with no CD player there is nothing to report.

The raw log is also available in the **Logs** card as `CD input`.

### Qobuz Connect

Shows the track currently playing via qobuzconnect2mpd, updated every second:

- Line 1: playback state + artist/title + position/duration
  (`[playing] Artist - Title  [1:23 / 4:56]`) — **or**, while the renderer is
  working, the phase it is in, in the same large type: `[ NEW PLAYLIST
  RECEIVED ]`, `[ RESOLVING STREAM ]`, `[ LOADING SEGMENT ]`, `[ BUFFERING ]`,
  `[ ERROR ]` (red).  The track name is not kept there during the wait on
  purpose: once the controller replaces the queue the old `[paused] …` line is
  stale, and a stale track name is exactly what made a busy renderer look like
  a stalled one.
- Line 2: audio format (`FLAC 24 bit, stereo, 96.0 kHz`)
- Below them the **activity lines**, shown with a pulsing dot only while there
  is something to report.  Pressing play on the phone starts a sequence (Qobuz
  URL resolution, then segment-by-segment reconstruction of the track, then
  MusicPD opening its output) that can take tens of seconds — occasionally
  minutes — and used to give no sign of life at all.  Entries are timestamped
  and read e.g. `11:24:03 queue received: 14 tracks, starting at item 0`,
  `11:24:07 segment 7/52 (13%)`, `11:24:22 queue handed to MusicPD, waiting
  for it to start`, and turn red for `download failed: …`.  Only the track
  playback is waiting on narrates itself: prefetch of upcoming tracks stays
  quiet.  See the status-file section of the qobuzconnect2mpd README for the
  full vocabulary.

A renderer that refuses to start is reported in place, under the toggle: the
failure, the tail of that renderer's own log, and which log it came from.  It
stays until dismissed or until a switch succeeds — a toast is gone before it
can be read, and a button silently flipping back is not an explanation.

The panel has a collapsed **Renderer tools** box for the less frequently used
controls. Opening it reveals:
- **Restart renderer** — is enabled for either active renderer and calls
  `POST /renderer/restart` with that renderer as `target`; shows a toast on
  success/failure
- **Renderer log** — toggles a scrollable log viewer (auto-refreshed every 5 s while
  open) with colour-coded lines: red for `[ERR]`, green for `[OUT]`.  It shows
  the log of the renderer the card is about, named above the text, and after a
  failed switch it stays on the renderer that would not start. Closing the
  tools box also closes the log and stops its refresh.

The panel header retains:
- **☰ / —** — how much activity to show: the last three entries (☰) or only
  the current one (—).  Three is the default; the choice is remembered in
  `localStorage` under `omdrcctrl.qc.activityLines`
- **Qobuz sign-in** — appears only while an OAuth-invalid message is active and
  opens the matching renderer's flow

File paths are configured via the `[qconnect]` section in `commands.conf`.

### MPD

The central audio-health panel for a headless server. Backed by
[`GET /mpd/info`](#get-mpdinfo), it shows:

- Daemon state and the portable client used (`musicpc` on FreeBSD, `mpc` on Linux)
- Playback state and current song
- The stream MPD reports — sample rate, bit depth, channels
- **DAC feed** — what the DAC is actually receiving *now*: ALSA `hw_params`
  format/channels and the period/buffer sizes (Linux), or the `virtual_oss`
  rate (FreeBSD). This is read straight from `/proc/asound` and reflects the
  real hardware stream, not just what was requested.
- BruteFIR rate, and a **SAMPLE RATE MATCH** (green) / **RESAMPLING** (red)
  comparison across MPD, `virtual_oss`/ALSA, and BruteFIR
- A highlighted **path verdict** giving a plain-language bit-perfect assessment
  (`Bit-perfect passthrough`, `Full-resolution DRC · no resampling`, or
  `Resampling active`) plus a one-line explanation
- A static **signal path** reminder (`MPD → BruteFIR → ALSA/virtual_oss → DAC`)

A small **DRC status** sub-section (refreshed manually) lists the BruteFIR
`drc.sh status` rows beneath the panel.

### Live BruteFIR configuration

The DRC card header's **Configuration ↗** button opens a separate tab tied only
to the running process. The title reports **Geometry** and **Filter design**;
the page then shows the full command line, the configuration path it points to,
and the exact coefficient filenames (expected `.raw`) found in that file.

Two large values deliberately distinguish the `attenuation:` configured in
BruteFIR from the safe attenuation calculated at refresh time. For each active
RAW filter the server measures the worst FFT gain of its current bytes, adds a
1 dB clipping margin, and rounds upward to 0.1 dB. The table exposes the
per-filter peak, configured/safe values and pass/fail result, while the headline
safe value is the worst requirement across all loaded filters.

### DRC filter response

The DRC card header carries a **Filter response ↗** button that opens a
dedicated page ([`GET /filter-response`](#get-filter-response)). A single
log-frequency Chart.js plot toggles between magnitude and phase. Its checkbox
legend offers the eight stored exports: measured L/R, the measured aggregate,
FLX/FRX, corrected L/R and the corrected aggregate. The two aggregates are
selected by default. Every curve is one REW text export plotted as exported —
nothing between REW and the browser averages, sums, convolves, interpolates or
subtracts the runtime attenuation.

A smoothing dropdown offers **Unsmoothed**, **Variable**, **Psychoacoustic**,
**1/3 octave** and **1/6 octave** views and defaults to unsmoothed, so what
loads is what REW exported. Smoothing is calculated in the browser on a copy,
for viewing only; it neither rewrites the verified response arrays nor changes
any provenance hash, and it is always named under the graph. It is also the only
smoothing in the system: a bundle whose exports carried REW smoothing, or whose
measurements reached past 24 kHz (a measurement above 48 kHz), cannot be
deployed at all, so the arrays behind the selector are always unsmoothed
in-band data.

The green **Verified** badge means the current coefficient bytes match the
hash-bound bundle. A mismatch produces a red badge, withholds stored room data
instead of guessing from a geometry name, and draws no graph at all. An
expandable panel reports the bundle, active hashes, the export directory, the
source project and commit, the REW `.mdat` behind the measurements, the
aggregate convention, every plotted export with its hash, measurement headers
and REW smoothing, validation and headroom. Chart.js is vendored locally, so the
page works offline.

### Spectrum

The optional Spectrum card shows interactive Chart.js band equalizers from the
MPD FIFO analyzer. Left and Right are rendered as separate plots. In portrait
they are stacked; in landscape or on a wide screen they move side by side. Each
plot has a low-to-high color gradient, clean labels starting at 31.5 Hz, and
tooltips showing the band range and dBFS value. The Music/Precision toggle
switches between `fft_size` for lively music display and `precision_fft_size`
for narrow test-tone display.

**Collapsible.** At rest the card shows only its title and the Start button; the
graphs, VU meters and floor slider are revealed when Start is pressed and
collapse again on Stop.

**Floor.** `[spectrum] floor_db` controls visual sensitivity and is also
adjustable from the card's Floor slider. It sets the **bottom** of the scale;
the top is always pinned at 0 dBFS, and the same floor drives the band graphs
*and* both VU styles, so they share one dynamic range. The default `-40` hides
very quiet band residue. When the music stops, every display drops to its
bottom (effectively −∞) regardless of the floor.

**VU.** A Bars/Needles toggle sits below the equalizer (`[spectrum] vu_mode`
only chooses the startup default). RMS/peak are measured over a short ~50 ms
trailing window so the meters keep pace with the music rather than lagging by
the FFT length. The needle dials scale with the Floor slider and use a tall,
wide arc for plenty of travel.

**DRC sync.** The FIFO tap is *pre-DRC*, so while BruteFIR is running the
analyzer holds its window back by the measured path delay to match the audible
sound; the active value is shown in the `base` / `delta` / `total` readout under
the sliders. With the chain down every term is zero, which is why MPD straight
to the DAC already looks in sync. The **Sync** slider closes the residual the
model under-estimates, and a move now applies on the next frame — it used to
freeze the plot for as long as the increase, which made the control look inert.
See [Live Spectrum Analyzer → Meter timing](SPECTRUM_ANALYZER.md#meter-timing).

The Start button opens `/spectrum/stream`; Stop closes it. The browser also
closes the stream automatically when the page is hidden or unloaded, which
stops FIFO reading, FFT work, and the MPD analyzer output. Multiple browsers
share one capture over SSE; the FIFO output is enabled while at least one client
is streaming and disabled when the last disconnects.

The card is disabled until `[spectrum] enabled = yes` is set and MPD has the
matching `OMDRC Spectrum` FIFO output (Linux and FreeBSD). The **Details**
button opens the dedicated analyzer documentation installed with the app.

### Brutefir CPU

Shows per-process CPU usage for every running `brutefir` process, refreshed
every `brutefir_interval` seconds from the `[monitor]` section of
`commands.conf`. When more than one process is detected a highlighted **Total**
line is appended. Displays "not running" when brutefir is not active.

brutefir processes are matched by their **`argv[0]` binary name**, not by the
`comm` column: on Linux brutefir renames its main process `comm` to an internal
thread name (e.g. `input`), so a `comm`/`pgrep -x` match would find nothing
while it is clearly running. Matching the command line fixes Linux and stays
correct on FreeBSD; an editor or grep that merely references a brutefir config
path is excluded because only `argv[0]` is checked.

This card, RAM, Audio devices, Advanced, and Top CPU are collapsible. Their
collapsed state is remembered in the browser. Automatic refresh is paused
while a card is collapsed and resumes with an immediate refresh when expanded.

### Audio Devices

Shows `/dev/sndstat` on FreeBSD and decodes `fmt 0x...` bitfields to
`AFMT_*` / `PCM_CAP_*` labels. Refreshed every `sndstat_interval` seconds from
the `[monitor]` section of `commands.conf`.

Click the title (the chevron toggles `▾`/`▸`) to hide or restore the body.

### Advanced

FreeBSD-only diagnostic panel that gathers `sysctl dev.pcm.0` and
`sysctl hw.usb.uaudio`. It is refreshed manually with the panel button and
when a collapsed card is expanded.

### Top CPU

Shows processes above `topcpu_threshold`, refreshed every `topcpu_interval`
seconds from the `[monitor]` section of `commands.conf`. The server caches this
result for the same interval so multiple browser clients do not run extra `ps`
commands.

---

## Security note

The server executes arbitrary shell commands from `commands.conf` as the
service user. It should only be exposed on a trusted local network.
Do not bind it to a public interface or use it without a firewall.
The `--host` argument defaults to `0.0.0.0` (all interfaces); pass
`--host 127.0.0.1` if you want to restrict it to localhost and proxy
through nginx or similar.

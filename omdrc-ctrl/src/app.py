#!/usr/bin/env python3
import collections
import glob
import hashlib
import json
import math
import os
import platform
import pwd
import queue
import re
import select
import shutil
import shlex
import socket
import subprocess
import configparser
import threading
import time
import tempfile
from pathlib import Path
import sys
import urllib.request
from urllib.parse import quote, unquote, urlencode, urlsplit
import markdown as md_lib
from flask import Flask, Response, render_template, jsonify, redirect, request, send_from_directory
if os.path.dirname(__file__) not in sys.path:
    sys.path.insert(0, os.path.dirname(__file__))
from configuration import ConfigurationManager, Settings as ConfigurationSettings
from bitperfect import BitPerfectManager, Settings as BitPerfectSettings
from audio_diagnostics import AudioDiagnosticsMonitor
from drmeter import AlbumMeasurement, RollingEstimate, SubBlocks
import dr_store
import dr_volumes
from dr_store import DrStore, TrackWatch
from dr_sync import GitSync, SyncError
import bass_live
from drdb import DrDb, DrDbError, Settings as DrDbSettings
from drdb import identify as drdb_identify_version
from drdb import release_year as drdb_release_year
from drdb import ALGORITHM as DRDB_ALGORITHM, NOT_SCORED as DRDB_NOT_SCORED, W as DRDB_WEIGHTS
from qobuz_search import Settings as QobuzSearchSettings, settings_from_section as qobuz_search_settings

_HERE = os.path.dirname(os.path.abspath(__file__))

# Service control differs by OS: Linux drives systemd system units (User=
# @AUDIO_USER@, via a scoped sudoers grant), FreeBSD the rc(8) services.  See
# _service_running / _service_action / _unit_active.
_IS_LINUX = platform.system() == "Linux"

# The live spectrum analyzer taps an MPD `fifo` output.  That path is POSIX
# (os.mkfifo + non-blocking read) and works the same on Linux and FreeBSD; only
# Windows (no os.mkfifo) is excluded.
_SPECTRUM_OS_OK = platform.system() in ("Linux", "FreeBSD")

# ── FreeBSD /dev/sndstat fmt bitmask (sys/soundcard.h) ───────────────────────
_AFMT_BITS: list[tuple[int, str]] = [
    (0x00100000, "PCM_CAP_ANALOGOUT"),
    (0x00200000, "PCM_CAP_ANALOGIN"),
    (0x00400000, "PCM_CAP_DIGITALOUT"),
    (0x00800000, "PCM_CAP_DIGITALIN"),
    (0x00000008, "AFMT_U8"),
    (0x00000010, "AFMT_S16_LE"),
    (0x00000020, "AFMT_S16_BE"),
    (0x00000040, "AFMT_S8"),
    (0x00001000, "AFMT_S32_LE"),
    (0x00002000, "AFMT_S32_BE"),
    (0x00004000, "AFMT_U32_LE"),
]

def _decode_afmt(val: int) -> str:
    names, rest = [], val
    for bit, name in _AFMT_BITS:
        if val & bit:
            names.append(name)
            rest &= ~bit
    if rest:
        names.append(hex(rest))
    return "|".join(names) if names else hex(val)


def _decode_sndstat_fmt(line: str) -> str:
    def repl(match: re.Match) -> str:
        raw = match.group(1)
        return f"fmt: {_decode_afmt(int(raw, 16))}"

    return re.sub(r'\bfmt\s+(0x[0-9a-fA-F]+)', repl, line)

app = Flask(__name__, template_folder=os.path.join(_HERE, "templates"))

# Paths to qconnect2mpd output files.
# Set by [qconnect] section in commands.conf; env vars are the fallback.
QCONNECT_STATUS_FILE = os.environ.get("QCONNECT_STATUS_FILE", "/tmp/qconnect2mpd-status.txt")
QCONNECT_LOG_FILE    = os.environ.get("QCONNECT_LOG_FILE",    "/tmp/qconnect2mpd.log")
QCONNECT_STATUS_RESYNC_S = 3   # seconds between browser polls of /qconnect/status

# qobuzconnect2mpd and upmpdcli are mutually exclusive renderers driving MPD;
# only one may run at a time.  On Linux they are systemd system services with
# User=@AUDIO_USER@ (switched with `sudo systemctl start|stop`, needing the
# scoped sudoers grant in omdrc-ctrl/README.md; polled with `is-active`, which
# needs no privilege); on FreeBSD they are rc services (`sudo service <name>
# onestart|onestop`, polled with `service <name> onestatus`).  See
# _service_running / _service_action.
QCONNECT_SERVICE   = "qobuzconnect2mpd"
UPMPDCLI_SERVICE   = "upmpdcli"
SWITCHABLE_SERVICES = (QCONNECT_SERVICE, UPMPDCLI_SERVICE)

# Which renderer the boot service starts when the toggle has never recorded a
# choice (first boot after an install, or a wiped state dir).  Mirrors
# scripts/omdrc-renderer's DEFAULT_RENDERER / $OMDRC_RENDERER_DEFAULT, which is
# what actually decides it — keep the two in step so the panel does not promise
# a different renderer than the one that comes up.
_renderer_default   = os.environ.get("OMDRC_RENDERER_DEFAULT", UPMPDCLI_SERVICE)
RENDERER_BOOT_DEFAULT = (_renderer_default if _renderer_default in SWITCHABLE_SERVICES
                         else UPMPDCLI_SERVICE)

# ── log viewer and log alerts ────────────────────────────────────────────────
# The Logs card shows any log file the box writes; the alert rules watch those
# same files for lines that mean something is wrong but that nothing else in the
# UI would surface — the Qobuz OAuth token going missing being the case that
# prompted this (upmpdcli keeps serving, it just cannot log in).
#
# Sources come from [logs] in commands.conf, rules from [alert:<id>] sections.
# Both fall back to the defaults below so an install whose commands.conf predates
# this still gets the renderer logs and the Qobuz warning.
LOG_TAIL_BYTES = 200_000     # ceiling on what one /logs/tail read returns
LOG_SCAN_BYTES = 65_536      # tail of each source the alert scan looks at
LOG_ALERT_INTERVAL = 20      # seconds between browser /logs/alerts polls
_LOG_SETTING_KEYS = frozenset({"tail_bytes", "scan_bytes", "alert_interval"})
_ALERT_PREFIX = "alert:"
_SEVERITIES = ("error", "warn", "info", "ok")

# A rule fires when its `pattern` matches a line that is *newer* than the last
# line matching `clears`, so only the last outcome in the log is reported.
#
# All three read the plugin console log, because upmpdcli's Qobuz plugin writes
# every line quoted here to the stderr it inherits from upmpdcli (upmplgutils.uplog
# / cmdtalkplugin.log), not to upmpdcli's own logfilename.  Keeping a rule and its
# `clears` on one stream is what makes "newer than" meaningful.
#
# The patterns match a failure *sense* — "not done", "returns", "failed" — rather
# than the mere co-occurrence of "qobuz" and "oauth".  A successful sign-in logs
# `session: init_oauth: auth_code ...` and `Qobuz: trackuri: OAuth initialisation`,
# both of which name Qobuz and OAuth while meaning the opposite, and a looser
# pattern reports a working login as broken.
#
# There is no explicit success line to look for: qobuz-app.py logs "Qobuz
# running" and then calls session.login(), which is silent when it works and
# prints "Qobuz login: oauth initialisation not done" (no token) or
# "/user/login returns ..." (token refused) when it does not.  So a connection is
# reported as good when a startup or a completed sign-in is followed by no
# failure line — the strongest statement the log actually supports.
# Written without the (?i) flag so they can be composed; the rules add it.
_QOBUZ_NO_TOKEN = (r"(oauth\s+initiali\w*\s+not\s+done|oauth.*\bnot\s+done\b"
                   r"|\bnot\s+done\b.*oauth|oauth\s+initiali\w*\s+missing"
                   r"|(qobuz|oauth).*\bno\s+token\b)")
_QOBUZ_REFUSED = r"(/user/login\s+returns|tried login but failed|qobuz.*login.*fail)"
# Lines that mean the opposite: the plugin came up, or a sign-in completed.
_QOBUZ_GOOD = (r"(qobuz.*running|got\s+auth_code|init_oauth:\s*auth_code"
               r"|trackuri.*oauth\s+initiali)")
_UPMPDCLI_MPD_GOOD = r"mpdcli::openconn:\s*mpd connected ok"
_UPMPDCLI_MPD_BAD = (r"(mpd connection failed|mpdcli::openconn:.*failed"
                      r"|mpdcli::eventloop:\s*could not open connection)")

# qobuzconnect2mpd's own signals.  It is a different program with a different
# login: its own OAuth flow (`-L`) and its own token under qconnectstatedir.  It
# shares AUDIO_USER with the controller on both OSes, but not a token format or
# path with upmpdcli, so its post-authentication startup log remains the clean
# source of truth instead of teaching the generic alert scanner another file.
_QCONNECT_BAD = (r"(not authenticated|no auth token"
                 r"|cannot stream until it is authenticated"
                 r"|waiting for .*oauth login|login not completed within the timeout"
                 r"|oauth (code exchange|token exchange|callback) failed"
                 r"|token could not be persisted)")
_QCONNECT_GOOD = r"qobuzconnect2mpd:\s*qobuz plugin connected"
_QCONNECT_MPD_GOOD = r"qconnect2mpd:\s*mpd connected ok"
_QCONNECT_MPD_BAD = r"qconnect2mpd:\s*mpd connect failed"

DEFAULT_LOG_ALERTS: list[dict] = [
    {
        "id":       "qobuz_oauth",
        "pattern":  f"(?i){_QOBUZ_NO_TOKEN}",
        "clears":   f"(?i){_QOBUZ_GOOD}",
        # The token file is what the log line is *about*, so a stored token
        # settles it whatever a stale tail still says.
        "clears_file":         "@qobuz_token@",
        "clears_file_pattern": r"user_auth_token\s*=\s*\S",
        "message":  "upmpdcli: Qobuz OAuth initialisation not done",
        "hint":     "Press Qobuz sign-in: the panel runs the OAuth script and "
                    "shows the URL to open in this browser.  upmpdcli must be "
                    "running to receive the redirect.",
        "severity": "warn",
        "sources":  ["upmpdcli-console"],
        "service":  "upmpdcli",
        "action":   "qobuz-oauth",
    },
    {
        # A token exists but Qobuz would not take it, so no file check here:
        # this is precisely the case a stored token does not settle.
        "id":       "qobuz_login",
        "pattern":  f"(?i){_QOBUZ_REFUSED}",
        "clears":   f"(?i){_QOBUZ_GOOD}",
        "message":  "upmpdcli: Qobuz refused the stored login",
        "hint":     "The token is there but was not accepted — sign in again.",
        "severity": "warn",
        "sources":  ["upmpdcli-console"],
        "service":  "upmpdcli",
        "action":   "qobuz-oauth",
    },
    {
        "id":       "qobuz_ok",
        "pattern":  f"(?i){_QOBUZ_GOOD}",
        "clears":   f"(?i)({_QOBUZ_NO_TOKEN}|{_QOBUZ_REFUSED})",
        "message":  "upmpdcli: Qobuz plugin connected",
        "hint":     "Started or signed in, and reported no login failure afterwards.",
        "severity": "ok",
        "sources":  ["upmpdcli-console"],
        "service":  "upmpdcli",
    },
    {
        "id":       "upmpdcli_mpd_ok",
        "pattern":  f"(?i){_UPMPDCLI_MPD_GOOD}",
        "clears":   f"(?i){_UPMPDCLI_MPD_BAD}",
        "message":  "upmpdcli: MPD connected",
        "hint":     "The renderer established its local MPD control connection.",
        "severity": "ok",
        "sources":  ["upmpdcli"],
        "service":  "upmpdcli",
    },
    {
        "id":       "qconnect_auth",
        "pattern":  f"(?i){_QCONNECT_BAD}",
        "clears":   f"(?i){_QCONNECT_GOOD}",
        "message":  "qobuzconnect2mpd is not signed in to Qobuz",
        "hint":     "Press sign in: the panel starts qobuzconnect2mpd's own "
                    "OAuth bootstrap and opens its remote-browser redirect flow.",
        "severity": "warn",
        "sources":  ["qobuzconnect2mpd"],
        "service":  "qobuzconnect2mpd",
        "action":   "qconnect-oauth",
    },
    {
        "id":       "qconnect_mpd_ok",
        "pattern":  f"(?i){_QCONNECT_MPD_GOOD}",
        "clears":   f"(?i){_QCONNECT_MPD_BAD}",
        "message":  "qobuzconnect2mpd: MPD connected",
        "hint":     "The renderer established its local MPD control connection.",
        "severity": "ok",
        "sources":  ["qobuzconnect2mpd"],
        "service":  "qobuzconnect2mpd",
    },
    {
        "id":       "qconnect_ok",
        "pattern":  f"(?i){_QCONNECT_GOOD}",
        "clears":   f"(?i){_QCONNECT_BAD}",
        "message":  "qobuzconnect2mpd: Qobuz plugin connected",
        "hint":     "Qobuz accepted its OAuth-backed cloud session.",
        "severity": "ok",
        "sources":  ["qobuzconnect2mpd"],
        "service":  "qobuzconnect2mpd",
    },
]

# ── Qobuz OAuth initialisation ───────────────────────────────────────────────
# The token upmpdcli's Qobuz plugin needs is obtained by signing in at qobuz.com
# and letting it redirect back to upmpdcli's own media-server HTTP port, which
# hands the code to the plugin (qobuz-app.py `trackuri`, path /qobuz/oauth/).
# upmpdcli's qobuz-init-oauth.py does not serve anything itself: it only prints
# the two sign-in URLs and exits, which is why this can be driven from a phone —
# the panel runs the script, shows the URL, and watches the token file.
#
# Consequences worth knowing: upmpdcli must be RUNNING to catch the redirect
# (its port, not qobuzconnect2mpd's — the two renderers are unrelated programs),
# and the browser must be able to reach the host in the redirect URL.
QOBUZ_OAUTH_SCRIPT = "/usr/local/share/upmpdcli/cdplugins/qobuz/qobuz-init-oauth.py"
QOBUZ_UPMPDCLI_CONF = ""      # empty: search the usual locations
QOBUZ_CACHE_CONFIG = ""       # empty: derive from upmpdcli.conf's cachedir
QOBUZ_OAUTH_TIMEOUT = 45      # the script fetches the Qobuz app id over the net
# `clears_file = @qobuz_token@` in an alert rule means the token file above,
# wherever it turns out to live, so a rule stays host-independent.
_QOBUZ_TOKEN_PLACEHOLDER = "@qobuz_token@"

# qobuzconnect2mpd has a separate OAuth token and a different bootstrap.  Its
# `-L` process prints one sign-in URL, keeps its HTTP callback alive for up to
# five minutes, writes the token, and exits.  The panel tracks that process in
# the background, then starts the normal service so the renderer is immediately
# usable (and its normal startup log can report the green connected state).
QCONNECT_OAUTH_BINARY = "qobuzconnect2mpd"
QCONNECT_OAUTH_CONFIG = ""       # empty: search the service's standard paths
QCONNECT_OAUTH_USER = ""        # same AUDIO_USER as omdrcctrl on both OSes
QCONNECT_OAUTH_URL_TIMEOUT = 45   # time allowed for app-id lookup / URL output

_QCONNECT_OAUTH_LOCK = threading.Condition()
_QCONNECT_OAUTH_PROCESS: subprocess.Popen | None = None
_QCONNECT_OAUTH_SESSION: dict = {
    "phase": "idle", "output": "", "error": "", "returncode": None,
    "started_at": None,
}

# Set to the defaults just below the parsers, then replaced by load_config().
LOG_SOURCES: list[dict] = []
LOG_ALERTS:  list[dict] = []

# [monitor] section defaults
TOPCPU_THRESHOLD = 4.0   # minimum %CPU to include in the top-processes list
MONITOR_INTERVAL = 5     # seconds between MPD refreshes
TOPCPU_INTERVAL = 3      # seconds between top-CPU refreshes
SNDSTAT_INTERVAL = 5     # seconds between audio-device refreshes
BRUTEFIR_INTERVAL = 5    # seconds between brutefir CPU refreshes
# BruteFIR RTI/Peak gauge poll ladder (seconds) -- see loadDspGauge() in
# index.html.  Steps to the next value once a reading has held unchanged for
# DSP_GAUGE_SETTLE_COUNT consecutive polls, resets to the first on any change.
DSP_GAUGE_POLL_STEPS = [1, 5, 8]
DSP_GAUGE_SETTLE_COUNT = 10
_TOPCPU_CACHE: dict | None = None
_TOPCPU_CACHE_AT = 0.0

# [spectrum] section defaults.  The source is an MPD FIFO output, disabled by
# default in mpd.conf and enabled only while a browser is actively streaming.
SPECTRUM_ENABLED = False
SPECTRUM_OUTPUT_NAME = "OMDRC Spectrum"
SPECTRUM_FIFO = "/tmp/omdrc-spectrum.fifo"
SPECTRUM_RATE = 48000
DR_PUBLISH_SECONDS = 5.0    # display refresh for the live DR panel
# After the last DR listener leaves, keep its history (and the analyzer) this long, so a
# page reload, a network blip or a phone screen that went off briefly finds it intact.
DR_HOLD_SECONDS = 60.0
# [dr_sync]: the DR log shared with other boxes through a git repository
# (dr_sync.py).  No repository, no sharing.
DR_SYNC_REPO = ""
DR_SYNC_BOX = ""
DR_SYNC_INTERVAL_MINUTES = 10.0
# [bass_depth] save_dir: where a tracking session's tracks are kept (bass_live.py)
BASS_SAVE_DIR = "/media/USBHD2/musica/bass-analysis"
SPECTRUM_BITS = 32
SPECTRUM_CHANNELS = 2
SPECTRUM_REFRESH_HZ = 25.0
SPECTRUM_FFT_SIZE = 16384
SPECTRUM_PRECISION_FFT_SIZE = 65536
SPECTRUM_BANDS = 24
SPECTRUM_VU_MODE = "bars"
SPECTRUM_FLOOR_DB = -40.0
SPECTRUM_MIN_FREQ = 31.5
# The box holds the level/spectrum frames back by the stages it can MEASURE
# (the filter's group delay, BruteFIR's partition, the DAC buffer with DRC off),
# minus this margin, so the frames always reach a screen a little early.  Each
# screen then waits out the rest - network, drawing, the buffers nothing reports -
# with its own calibrated delay (the kiosk's Config -> Meter timing).  A screen
# can only wait, never anticipate, so the margin must cover the slowest network
# and screen in use.  The config value is the starting point: a calibration that
# finds the meters reaching a screen late raises it (POST /spectrum/margin), and
# that value is kept in the state dir.
SPECTRUM_DRC_DELAY_MARGIN_MS = 150.0
SPECTRUM_DRC_DELAY_MARGIN_MAX_MS = 5000.0
# History the analyzer keeps beyond the hold-back in force, so an increase (DRC
# switched on, a longer filter) shows on the next frame instead of stalling.
_DELAY_RESERVE_S = 2.0

# How the bars fall back once a band goes quiet, in dB per second.  Analysis is
# peak-holding within each display frame (see `_spectrum_multi_bins`), so the
# rise is always instantaneous and only the release is shaped; the browser
# animates between frames at the same rate.  30 dB/s crosses a 40 dB plot in
# 1.3 s — fast enough for hi-hats, slow enough to read.
SPECTRUM_FALL_DB_PER_S = 30.0

# ── where the analyzer gets its PCM ──────────────────────────────────────────
# The analyzer is a FIFO reader: it FFTs whatever raw S32_LE stereo arrives and
# knows nothing about who produced it.  That is what lets the CD / S-PDIF input
# reuse it unchanged, because CD audio never passes through MPD — the bridge
# feeds the loopback directly (see doc/CDIN-LINUX.md and the chain diagram), so
# the MPD FIFO output stays empty for the whole disc.
#
# `source` picks the producer:
#   mpd    the MPD `fifo` output, enabled for the duration of the stream
#   cdin   the CD / S-PDIF bridge (details below, and they differ per OS)
#   auto   cdin while a disc is actually playing through the bridge, else mpd
#
# The rate travels WITH the source rather than being one global: CD is 44.1 kHz
# and the MPD FIFO is configured at 48 kHz, and a source read at the wrong rate
# mislabels every frequency bin without failing in any visible way.
SPECTRUM_SOURCE = "auto"
SPECTRUM_CDIN_FIFO = "/tmp/omdrc-cdin-spectrum.fifo"
SPECTRUM_CDIN_RATE = 44100
# Linux only.  alsaloop(1) is a third-party binary and the supervisor never sees
# a sample, so there is nothing in-process to tee; instead omdrcctrl runs its own
# reader of the SAME capture device and writes the FIFO itself.  That needs a
# shareable capture PCM — an ALSA `dsnoop` — because a second `hw:` opener gets
# EBUSY.  Empty disables the CD source on Linux rather than guessing a PCM name.
# On FreeBSD this stays empty: omdrc-cdin is ours and tees the FIFO itself.
SPECTRUM_CDIN_CAPTURE_PCM = ""

GROUP_ORDER  = ["drc", "apps", "system"]
# ── the CD / S-PDIF input bridge (omdrc-cdin) ────────────────────────────────
# omdrc-cdin is a daemon, not a command.  It is meant to run continuously —
# whether or not the CD player is on, whether or not the interface is plugged
# in — because it holds the output device only while audio is actually on the
# wire and releases it after a run of digital silence.  So the panel REPORTS it
# rather than driving it, and everything reported comes out of the daemon's own
# log, whose lines are a contract for this purpose (cdin/src/main.c).
#
# Two axes, kept deliberately apart:
#
#   availability  can each end be opened at all?  This is what the LED shows,
#                 because when either end is unreachable no disc can play.
#   holding       is the output device open at this instant?  Normal operation
#                 swings that back and forth all day and it is never a fault —
#                 showing it as one would train the eye to ignore the LED.
CDIN_ENABLED = True
CDIN_LOG_FILE = "/tmp/omdrc-cdin.log"
# The bridge is one program on FreeBSD (the omdrc-cdin daemon) and two on Linux
# (scripts/omdrc-cdin-alsaloop supervising alsaloop).  `process` must name the
# one that actually holds the audio device, because that is the question the
# card is asking — on Linux the supervisor can be alive with the loop dead, and
# reporting that as "running" would be a green light over silence.
CDIN_PROCESS = "alsaloop" if _IS_LINUX else "omdrc-cdin"
CDIN_SERVICE = "omdrc-cdin" if _IS_LINUX else "omdrc_cdin"
# MPD's service.  FreeBSD: ours, not the package's musicpd script, which
# ignores our config (etc/rc.d/omdrc_musicpd.in).  kiosk.mpd_start_command
# names the same service for a person to type.
MPD_SERVICE = "mpd" if _IS_LINUX else "omdrc_musicpd"
CDIN_INTERVAL = 5        # seconds between browser /cdin/status polls
CDIN_MAX_EVENTS = 20     # past error/warn events the card keeps
CDIN_SCAN_BYTES = 65_536 # tail of the log the card reads
# Whether the card may start and stop the daemon.  Watching it is the normal
# mode and needs no privilege; the two buttons need the rc.d grant in sudoers,
# so a box without it turns this off rather than offering a button that can
# only fail.  Stopping is a real thing to want: the bridge holds
# /dev/dsp.play while a disc plays, and that is the handle to give back by
# hand when something downstream needs the chain to itself.
CDIN_CONTROL = True
# ...and whether STARTING it is one of them.  The asymmetry is deliberate and
# it is Linux's: stopping only ever RELEASES a device, so the worst a stray
# press can do is end audio you wanted — visible, recoverable, and it never
# leaves a device wedged.  Starting ACQUIRES one, and acquiring correctly means
# knowing the rate and the state of the chain: alsaloop opened at 44.1 kHz
# against a loopback BruteFIR is reading at 192 kHz is an EBUSY, and a bridge
# started behind drc.sh's back leaves last_source saying "music", so the next
# reconcile, rate action or boot stops it again and the bridge looks like it
# died on its own.  Only `drc.sh cdin` knows enough to start it — it also
# settles which input of the capture card the bridge opens — and that is what
# the "CD input" button already is.
#
# FreeBSD keeps both: virtual_oss mixes, the daemon is a persistent service
# that picks its own output, and a raw start really is just "put it back in the
# chain".  Stop stays on Linux precisely because it does NOT go through
# drc.sh — when drc.sh is the thing that is stuck (its lock held by a wedged
# run, or MPD refusing connections so every rate action aborts), this is the
# one control left that can hand the device back.
CDIN_CONTROL_START = not _IS_LINUX
# How long to wait for the process to appear (or go) after the rc verb returns.
# `service ... onestart` forks a daemon(8) and answers immediately, so the
# answer is not yet evidence of anything.
CDIN_SETTLE_SECONDS = 6.0

_CDIN_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \[(?P<lvl>ERR|WRN|INF|DBG)\] (?P<msg>.*)$")
# "capture /dev/dsp.capture: available" / "playback /dev/dsp.play: unavailable — ..."
_CDIN_DEVICE = re.compile(
    r"^(?P<dev>capture|playback) (?P<path>\S+): "
    r"(?P<what>available|unavailable|acquired|released)\b[ ,—-]*(?P<rest>.*)$")
_CDIN_STATE = re.compile(r"^state (?P<state>[a-z-]+): (?P<why>.*)$")
_CDIN_STATS = re.compile(r"^\[stats\] (?P<body>.*)$")
# The input path may be a directory of WAVs (the test rig), so it can contain
# spaces; the output is always a device node.  The rate is captured because the
# bridge is the only thing that knows it: the capture sources run at different
# rates (a CD is 44.1 kHz, an analog input is whatever its converter does), and
# the spectrum analyzer reading the wrong one mislabels every frequency bin
# without failing at anything.
_CDIN_START = re.compile(
    r"^omdrc-cdin \S+ starting: in=(?P<inpath>.+?) out=(?P<outpath>\S+) "
    r"(?P<rate>\d+) Hz")

# "source cdin: capturing 'iec958' from hw:3,0" — which of the box's inputs the
# bridge was started for.  Only the caller that chose knows: the device path
# does not say it, because the same card's digital input is a second PCM device
# on one box and an item of the same mixer selector on the next.  A bridge
# started by hand logs no such line, and then the panel names no input rather
# than guessing one.
_CDIN_SOURCE = re.compile(r"^source (?P<source>[a-z][a-z0-9_-]*):")

# What the panel calls each of them.  Unknown tokens are shown as they came,
# so a source added to drc.sh appears here as itself rather than vanishing.
CDIN_SOURCE_LABELS = {"cdin": "CD input"}

_CDIN_DEVICE_LABEL = {"capture": "capture", "playback": "output"}

# ── the audio chain card: who is holding the sound devices ───────────────────
# Everything else in this panel reports what open-media-drc *believes*: drc.sh's
# saved state, the cdin daemon's log, MPD's own status.  That is exactly the
# wrong instrument for the failure this card exists for — a process OUTSIDE the
# chain sitting on a device node.  A stray PulseAudio on /dev/dsp.dac, an mpv
# left running, a second brutefir from a half-finished restart: none of them
# appear in any log this project owns, and every one of them makes the chain
# fail to open with a bare EBUSY.  So the question is put to the OS instead —
# fstat(1) on FreeBSD, fuser(1) on Linux — which answer for every process on the
# box whether or not it belongs to us.
#
# Four roles, in flow order.  On FreeBSD they are the role symlinks
# omdrc_audio keeps pointed at the right cards (etc/rc.d/omdrc_audio) plus
# the two cuse nodes virtual_oss creates; on Linux they are ALSA nodes under
# /dev/snd, named here the way brutefir names them ("hw:1,1") and translated to
# the node that fuser can be asked about.
#
#   capture   the CD / S-PDIF input card                   omdrc-cdin reads it
#   bridge    what the players write into                  MPD, omdrc-cdin, mpv
#   loop      the other side of that bridge                brutefir reads it
#   dac       the DAC everything ends up at                brutefir writes it
#
# Leave a role empty to drop it from the diagram: a box with no capture card
# sets `capture =` and the input block disappears rather than sitting there
# permanently grey.
CHAIN_ENABLED = True
CHAIN_INTERVAL = 4       # seconds between browser /audio/chain polls
# Whether to re-ask through `sudo -n` when the plain tool runs as an
# unprivileged user.  fstat(1) and fuser(1) can only report file descriptors of
# processes the caller may debug, so omdrcctrl running as AUDIO_USER sees its
# own chain (brutefir, MPD, omdrc-cdin all run as that user) but NOT a root
# process squatting a device — which is half the point of the card.  With the
# usual sudoers grant one escalated call per poll closes that hole; without one
# the `sudo -n` fails immediately, is never retried, and the card says so.
CHAIN_PRIVILEGED = True
# Per-role device overrides from [chain]; empty string means "use the default
# for this OS", and a role missing from the defaults is simply not drawn.
CHAIN_DEVICES: dict[str, str] = {}

_CHAIN_ROLES = ("capture", "bridge", "loop", "dac")
_CHAIN_DEFAULT_DEVICES = {
    "FreeBSD": {"capture": "/dev/dsp.capture", "bridge": "/dev/dsp.play",
                "loop": "/dev/dsp.loop", "dac": "/dev/dsp.dac"},
    # snd-aloop is card 1 by convention here: MPD plays into hw:1,0 and brutefir
    # reads hw:1,1 (brutefir_defaults.linux.conf).  The capture card has no
    # conventional number, so it stays off until [chain] names it.
    # snd-aloop is pinned to card 1 by etc/modprobe.d/omdrc-snd-aloop.conf, so
    # the two loopback roles are constants.  Neither USB card is: both are
    # resolved per poll from the roles file the config helper publishes.
    "Linux":   {"capture": "", "bridge": "hw:1,0",
                "loop": "hw:1,1", "dac": ""},
}
# Where omdrc-config-helper publishes the resolved card numbers on Linux.  The
# capture card genuinely has no conventional number, so rather than make every
# box name one in [chain], the card reads back the role the /configuration page
# already selected.  An explicit [chain] capture= still wins.
_AUDIO_ROLES_FILE = os.environ.get("OMDRC_AUDIO_ROLES", "/run/omdrc/audio.roles")


def _linux_role_device(key: str) -> str:
    """`hw:<card>,0` for a role the config helper published, or "" when none.

    Both the capture card and the DAC have to come from here.  A USB card's
    ALSA index is whatever the kernel handed out this boot — swap the DAC, or
    just replug in a different order, and every number moves: on this box the
    capture interface went from card 2 to card 0 across one reboot.  A
    hardcoded default therefore names the wrong card the moment the hardware
    changes, and the chain diagram then reports the DAC as free while the
    convolver is plainly writing to it."""
    try:
        with open(_AUDIO_ROLES_FILE, errors="replace") as stream:
            text = stream.read()
    except OSError:
        return ""
    for line in text.splitlines():
        name, _, value = line.partition("=")
        if name.strip() == key and value.strip():
            return f"hw:{value.strip()},0"
    return ""


def _linux_capture_role() -> str:
    return _linux_role_device("capture_unit")


def _linux_dac_role() -> str:
    return _linux_role_device("dac_unit")
# Which side of an ALSA pcm each role is: the bridge and the DAC are written to,
# the capture card and the loopback's far side are read from.
_CHAIN_ALSA_SIDE = {"capture": "c", "bridge": "p", "loop": "c", "dac": "p"}
_CHAIN_ROLE_TITLE = {"capture": "Capture in", "bridge": "Bridge",
                     "loop": "Bridge", "dac": "DAC out"}

# What a process holding one of these devices is, said in the diagram.  The
# point of the list is not the friendly names — it is that anything NOT in it is
# drawn as a warning: an unexpected holder is the failure this card is for.
_CHAIN_APPS = {
    "brutefir":         "DRC convolver",
    "omdrc-cdin":       "CD / S-PDIF bridge",
    # Linux runs the same role as a supervised alsaloop(1), and it is alsaloop
    # itself that holds the capture card and the loopback — the supervisor
    # around it opens no device.  Without this the card draws the bridge it is
    # watching on the other panel as an unknown process squatting the input.
    "alsaloop":         "CD / S-PDIF bridge",
    "mpd":              "music player daemon",
    "musicpd":          "music player daemon",
    "virtual_oss":      "OSS bridge",
    "omdrc-pcm-bridge": "PCM bridge",
    "mpv":              "video player",
    "kodi":             "media centre",
    "kodi.bin":         "media centre",
    "qobuzconnect2mpd": "Qobuz Connect renderer",
    "upmpdcli":         "UPnP renderer",
}
# Processes that are a problem by their mere presence, with the reason.  These
# still get drawn — loudly — because seeing them is the whole point.
_CHAIN_INTRUDERS = {
    "pulseaudio":  "PulseAudio must not run on this box — it breaks bit-perfect",
    "pipewire":    "PipeWire must not run on this box — it breaks bit-perfect",
    "pipewire-pulse": "PipeWire must not run on this box — it breaks bit-perfect",
    "jackd":       "JACK is holding an audio device",
    "sndiod":      "sndiod is holding an audio device",
}


GROUP_LABELS = {
    "drc":    "Digital Room Correction",
    "apps":   "Applications",
    "system": "System",
}

COMMANDS: list[dict] = []
CMD_MAP:  dict[str, dict] = {}
CONFIGURATION = ConfigurationSettings()
_CONFIGURATION_MANAGER: ConfigurationManager | None = None
_CONFIGURATION_CSRF = os.urandom(24).hex()

BITPERFECT = BitPerfectSettings()
_BITPERFECT_MANAGER: BitPerfectManager | None = None

# Dynamic Range database lookups for the renderer card's "DR versions" button.
DRDB = DrDbSettings()
_DRDB_CLIENT: DrDb | None = None

# Label- and date-filtered Qobuz album search (the search page).
QOBUZ_SEARCH = QobuzSearchSettings()


def _default_log_sources() -> list[dict]:
    """Logs worth showing on a stock install.  upmpdcli writes its own log to
    logfilename; its cdplugin subprocesses (Qobuz among them) write to the
    inherited stderr instead, which the service scripts capture separately."""
    return [
        {"id": "mpd",               "label": "MPD",                  "path": os.path.expanduser("~/.local/share/mpd/mpd.log")},
        {"id": "upmpdcli",         "label": "upmpdcli",           "path": "/tmp/upmpdcli.log"},
        {"id": "upmpdcli-console", "label": "upmpdcli (plugins)", "path": "/run/open-media-drc/upmpdcli-console.log" if _IS_LINUX else "/tmp/upmpdcli-console.log"},
        {"id": "qobuzconnect2mpd", "label": "qobuzconnect2mpd",   "path": QCONNECT_LOG_FILE},
        {"id": "brutefir",         "label": "BruteFIR",           "path": "/tmp/brutefir.out"},
        {"id": "omdrc-cdin",       "label": "CD input",           "path": CDIN_LOG_FILE},
    ]


def _parse_log_sources(cfg: configparser.ConfigParser) -> list[dict]:
    """[logs] maps a source id to a path; `<id>.label` renames it in the UI."""
    if not cfg.has_section("logs"):
        return _default_log_sources()
    labels, sources = {}, []
    for key, value in cfg.items("logs"):
        if key in _LOG_SETTING_KEYS:
            continue
        if key.endswith(".label"):
            labels[key[:-len(".label")]] = value.strip()
            continue
        path = value.strip()
        if path:
            sources.append({"id": key, "label": key, "path": path})
    for src in sources:
        src["label"] = labels.get(src["id"], src["label"])
    return sources


def _compile_alert(rule: dict) -> dict:
    """Attach the compiled `pattern` / `clears` / `clears_file_pattern` regexes."""
    clears = rule.get("clears", "")
    file_pattern = rule.get("clears_file_pattern", "")
    return dict(rule,
                regex=re.compile(rule["pattern"]),
                clears_regex=re.compile(clears) if clears else None,
                clears_file_regex=re.compile(file_pattern) if file_pattern else None)


def _parse_log_alerts(cfg: configparser.ConfigParser) -> list[dict]:
    """Each [alert:<id>] section is one rule: a regex, an optional regex that
    cancels it again, and what to tell the listener while it is matched."""
    rules = []
    for sid in cfg.sections():
        if not sid.lower().startswith(_ALERT_PREFIX):
            continue
        sec = cfg[sid]
        rid = sid[len(_ALERT_PREFIX):].strip() or sid
        pattern = sec.get("pattern", "").strip()
        if not pattern:
            raise ValueError(f"[{sid}] missing required key: 'pattern'")
        severity = sec.get("severity", "warn").strip().lower()
        if severity not in _SEVERITIES:
            severity = "warn"
        rule = {
            "id":       rid,
            "pattern":  pattern,
            "clears":   sec.get("clears", "").strip(),
            "message":  sec.get("message", "").strip() or rid,
            "hint":     sec.get("hint", "").strip(),
            "severity": severity,
            "sources":  [s.strip() for s in sec.get("sources", "").split(",") if s.strip()],
            "action":   sec.get("action", "").strip(),
            "service":  sec.get("service", "").strip(),
            "clears_file":         sec.get("clears_file", "").strip(),
            "clears_file_pattern": sec.get("clears_file_pattern", "").strip(),
        }
        try:
            rules.append(_compile_alert(rule))
        except re.error as e:
            raise ValueError(f"[{sid}] invalid pattern: {e}") from None
    if rules:
        return rules
    return [_compile_alert(r) for r in DEFAULT_LOG_ALERTS]


LOG_SOURCES = _default_log_sources()
LOG_ALERTS = [_compile_alert(r) for r in DEFAULT_LOG_ALERTS]


def load_config(path: str) -> None:
    global COMMANDS, CMD_MAP, QCONNECT_STATUS_FILE, QCONNECT_LOG_FILE
    global LOG_SOURCES, LOG_ALERTS, LOG_TAIL_BYTES, LOG_SCAN_BYTES, LOG_ALERT_INTERVAL
    global QOBUZ_OAUTH_SCRIPT, QOBUZ_UPMPDCLI_CONF, QOBUZ_CACHE_CONFIG, QOBUZ_OAUTH_TIMEOUT
    global QCONNECT_OAUTH_BINARY, QCONNECT_OAUTH_CONFIG, QCONNECT_OAUTH_USER
    global QCONNECT_OAUTH_URL_TIMEOUT
    global TOPCPU_THRESHOLD, MONITOR_INTERVAL, TOPCPU_INTERVAL
    global SNDSTAT_INTERVAL, BRUTEFIR_INTERVAL, DSP_GAUGE_POLL_STEPS, DSP_GAUGE_SETTLE_COUNT
    global QCONNECT_STATUS_RESYNC_S
    global DR_SYNC_REPO, DR_SYNC_BOX, DR_SYNC_INTERVAL_MINUTES, BASS_SAVE_DIR
    global SPECTRUM_ENABLED, SPECTRUM_OUTPUT_NAME, SPECTRUM_FIFO
    global SPECTRUM_RATE, SPECTRUM_BITS, SPECTRUM_CHANNELS
    global DR_PUBLISH_SECONDS, DR_HOLD_SECONDS, SPECTRUM_REFRESH_HZ, SPECTRUM_FFT_SIZE, SPECTRUM_PRECISION_FFT_SIZE, SPECTRUM_BANDS
    global SPECTRUM_VU_MODE, SPECTRUM_FLOOR_DB, SPECTRUM_MIN_FREQ
    global SPECTRUM_FALL_DB_PER_S
    global SPECTRUM_DRC_DELAY_MARGIN_MS
    global SPECTRUM_SOURCE, SPECTRUM_CDIN_FIFO, SPECTRUM_CDIN_RATE
    global SPECTRUM_CDIN_CAPTURE_PCM
    global CDIN_ENABLED, CDIN_LOG_FILE, CDIN_PROCESS, CDIN_SERVICE
    global CDIN_INTERVAL, CDIN_MAX_EVENTS, CDIN_CONTROL, CDIN_CONTROL_START
    global CHAIN_ENABLED, CHAIN_INTERVAL, CHAIN_PRIVILEGED, CHAIN_DEVICES
    global CONFIGURATION, _CONFIGURATION_MANAGER
    global BITPERFECT, _BITPERFECT_MANAGER
    global DRDB, _DRDB_CLIENT
    global QOBUZ_SEARCH
    cfg = configparser.ConfigParser()
    if not cfg.read(path):
        raise FileNotFoundError(f"Config file not found: {path}")

    # [qconnect] is a settings section, not a command — read and skip it.
    if cfg.has_section("qconnect"):
        QCONNECT_STATUS_FILE = cfg.get("qconnect", "status_file", fallback=QCONNECT_STATUS_FILE)
        QCONNECT_LOG_FILE    = cfg.get("qconnect", "log_file",    fallback=QCONNECT_LOG_FILE)
        QCONNECT_STATUS_RESYNC_S = max(1, cfg.getint(
            "qconnect", "status_resync_seconds", fallback=QCONNECT_STATUS_RESYNC_S))

    # [monitor] is a settings section — read and skip it.
    if cfg.has_section("monitor"):
        TOPCPU_THRESHOLD = cfg.getfloat("monitor", "topcpu_threshold", fallback=TOPCPU_THRESHOLD)
        MONITOR_INTERVAL = max(1, cfg.getint("monitor", "monitor_interval", fallback=MONITOR_INTERVAL))
        TOPCPU_INTERVAL = max(1, cfg.getint("monitor", "topcpu_interval", fallback=TOPCPU_INTERVAL))
        SNDSTAT_INTERVAL = max(1, cfg.getint("monitor", "sndstat_interval", fallback=SNDSTAT_INTERVAL))
        BRUTEFIR_INTERVAL = max(1, cfg.getint("monitor", "brutefir_interval", fallback=BRUTEFIR_INTERVAL))
        raw_steps = cfg.get("monitor", "dsp_gauge_poll_steps", fallback="")
        if raw_steps.strip():
            try:
                steps = sorted({max(1, int(s.strip())) for s in raw_steps.split(",") if s.strip()})
            except ValueError:
                steps = []
            if steps:
                DSP_GAUGE_POLL_STEPS = steps
        DSP_GAUGE_SETTLE_COUNT = max(1, cfg.getint(
            "monitor", "dsp_gauge_settle_count", fallback=DSP_GAUGE_SETTLE_COUNT))

    if cfg.has_section("spectrum"):
        SPECTRUM_ENABLED = cfg.getboolean("spectrum", "enabled", fallback=SPECTRUM_ENABLED)
        SPECTRUM_OUTPUT_NAME = cfg.get("spectrum", "mpd_output_name", fallback=SPECTRUM_OUTPUT_NAME)
        SPECTRUM_FIFO = cfg.get("spectrum", "fifo_path", fallback=SPECTRUM_FIFO)
        SPECTRUM_RATE = max(8000, cfg.getint("spectrum", "sample_rate", fallback=SPECTRUM_RATE))
        SPECTRUM_BITS = cfg.getint("spectrum", "bits", fallback=SPECTRUM_BITS)
        SPECTRUM_CHANNELS = max(1, cfg.getint("spectrum", "channels", fallback=SPECTRUM_CHANNELS))
        SPECTRUM_REFRESH_HZ = max(1.0, cfg.getfloat("spectrum", "refresh_hz", fallback=SPECTRUM_REFRESH_HZ))
        DR_PUBLISH_SECONDS = max(3.0, cfg.getfloat("spectrum", "dr_refresh_seconds", fallback=DR_PUBLISH_SECONDS))
        DR_HOLD_SECONDS = max(0.0, cfg.getfloat("spectrum", "dr_hold_seconds", fallback=DR_HOLD_SECONDS))
        SPECTRUM_FFT_SIZE = max(4096, cfg.getint("spectrum", "fft_size", fallback=SPECTRUM_FFT_SIZE))
        SPECTRUM_PRECISION_FFT_SIZE = max(
            SPECTRUM_FFT_SIZE,
            cfg.getint("spectrum", "precision_fft_size", fallback=SPECTRUM_PRECISION_FFT_SIZE),
        )
        SPECTRUM_BANDS = max(6, min(32, cfg.getint("spectrum", "bands", fallback=SPECTRUM_BANDS)))
        SPECTRUM_VU_MODE = cfg.get("spectrum", "vu_mode", fallback=SPECTRUM_VU_MODE).strip().lower()
        if SPECTRUM_VU_MODE not in ("bars", "needles"):
            SPECTRUM_VU_MODE = "bars"
        SPECTRUM_FLOOR_DB = max(-90.0, min(-24.0, cfg.getfloat("spectrum", "floor_db", fallback=SPECTRUM_FLOOR_DB)))
        SPECTRUM_MIN_FREQ = max(5.0, min(200.0, cfg.getfloat("spectrum", "min_frequency", fallback=SPECTRUM_MIN_FREQ)))
        SPECTRUM_FALL_DB_PER_S = max(3.0, min(240.0, cfg.getfloat(
            "spectrum", "fall_db_per_s", fallback=SPECTRUM_FALL_DB_PER_S)))
        SPECTRUM_DRC_DELAY_MARGIN_MS = max(0.0, cfg.getfloat(
            "spectrum", "drc_delay_margin_ms", fallback=SPECTRUM_DRC_DELAY_MARGIN_MS))
        SPECTRUM_SOURCE = cfg.get("spectrum", "source",
                                  fallback=SPECTRUM_SOURCE).strip().lower()
        if SPECTRUM_SOURCE not in ("auto", "mpd", "cdin"):
            SPECTRUM_SOURCE = "auto"
        SPECTRUM_CDIN_FIFO = cfg.get("spectrum", "cdin_fifo_path",
                                     fallback=SPECTRUM_CDIN_FIFO)
        SPECTRUM_CDIN_RATE = max(8000, cfg.getint("spectrum", "cdin_sample_rate",
                                                  fallback=SPECTRUM_CDIN_RATE))
        SPECTRUM_CDIN_CAPTURE_PCM = cfg.get(
            "spectrum", "cdin_capture_pcm",
            fallback=SPECTRUM_CDIN_CAPTURE_PCM).strip()

    # The floor slider is a runtime setting, not a config value: restore the last
    # one the listener dialled in.
    saved_floor = _read_state_float(_FLOOR_STATE_FILE)
    if saved_floor is not None:
        SPECTRUM_FLOOR_DB = max(-90.0, min(-24.0, saved_floor))
    # Likewise the margin a calibration settled on.
    saved_margin = _read_state_float(_MARGIN_STATE_FILE)
    if saved_margin is not None:
        SPECTRUM_DRC_DELAY_MARGIN_MS = max(0.0, min(SPECTRUM_DRC_DELAY_MARGIN_MAX_MS, saved_margin))

    # [logs] and [alert:<id>] are settings sections — read them here, and skip
    # them (like the other reserved ones) when collecting commands below.
    if cfg.has_section("logs"):
        LOG_TAIL_BYTES = max(4096, cfg.getint("logs", "tail_bytes", fallback=LOG_TAIL_BYTES))
        LOG_SCAN_BYTES = max(1024, cfg.getint("logs", "scan_bytes", fallback=LOG_SCAN_BYTES))
        LOG_ALERT_INTERVAL = max(5, cfg.getint("logs", "alert_interval", fallback=LOG_ALERT_INTERVAL))
    LOG_SOURCES = _parse_log_sources(cfg)
    LOG_ALERTS = _parse_log_alerts(cfg)

    # [cdin] is a settings section — the CD bridge is a daemon the panel
    # watches, not a command it runs, so it has no [section] of the command
    # kind.  Its log path must match omdrc_cdin_logfile in rc.conf.
    if cfg.has_section("cdin"):
        CDIN_ENABLED = cfg.getboolean("cdin", "enabled", fallback=CDIN_ENABLED)
        CDIN_LOG_FILE = cfg.get("cdin", "log_file", fallback=CDIN_LOG_FILE).strip()
        CDIN_PROCESS = cfg.get("cdin", "process", fallback=CDIN_PROCESS).strip()
        CDIN_SERVICE = cfg.get("cdin", "service", fallback=CDIN_SERVICE).strip()
        CDIN_INTERVAL = max(1, cfg.getint("cdin", "refresh", fallback=CDIN_INTERVAL))
        CDIN_MAX_EVENTS = max(1, cfg.getint("cdin", "max_events", fallback=CDIN_MAX_EVENTS))
        CDIN_CONTROL = cfg.getboolean("cdin", "control", fallback=CDIN_CONTROL)
        CDIN_CONTROL_START = cfg.getboolean("cdin", "control_start",
                                            fallback=CDIN_CONTROL_START)

    # [chain] is a settings section — the audio-chain diagram names the four
    # device roles it asks the OS about.  Leave a key out to take the default
    # for this platform, set it empty to drop that role from the diagram.
    if cfg.has_section("chain"):
        CHAIN_ENABLED = cfg.getboolean("chain", "enabled", fallback=CHAIN_ENABLED)
        CHAIN_INTERVAL = max(1, cfg.getint("chain", "refresh", fallback=CHAIN_INTERVAL))
        CHAIN_PRIVILEGED = cfg.getboolean("chain", "privileged", fallback=CHAIN_PRIVILEGED)
        CHAIN_DEVICES = {role: cfg.get("chain", role)
                         for role in _CHAIN_ROLES if cfg.has_option("chain", role)}

    if cfg.has_section("configuration"):
        sec = cfg["configuration"]
        design_root_value = sec.get("design_root", fallback="").strip()
        CONFIGURATION = ConfigurationSettings(
            enabled=sec.getboolean("enabled", fallback=True),
            site_root=Path(sec.get("site_root", fallback=str(CONFIGURATION.site_root))).expanduser(),
            design_root=(Path(design_root_value).expanduser()
                         if design_root_value else None),
            state_root=Path(sec.get("state_root", fallback=str(CONFIGURATION.state_root))).expanduser(),
            tools_root=Path(sec.get("tools_root", fallback=str(CONFIGURATION.tools_root))).expanduser(),
            helper=sec.get("helper", fallback=CONFIGURATION.helper).strip(),
            max_file_bytes=sec.getint("max_file_bytes", fallback=CONFIGURATION.max_file_bytes),
            max_upload_bytes=sec.getint("max_upload_bytes", fallback=CONFIGURATION.max_upload_bytes),
            apply_timeout=sec.getint("apply_timeout", fallback=CONFIGURATION.apply_timeout),
            retain_jobs=sec.getint("retain_jobs", fallback=CONFIGURATION.retain_jobs),
        )
        _CONFIGURATION_MANAGER = None

    if cfg.has_section("bitperfect"):
        sec = cfg["bitperfect"]
        music_value = sec.get("music_root", fallback="").strip()
        BITPERFECT = BitPerfectSettings(
            enabled=sec.getboolean("enabled", fallback=True),
            tools_root=Path(sec.get("tools_root", fallback=str(BITPERFECT.tools_root))).expanduser(),
            generator=Path(sec.get("generator", fallback=str(BITPERFECT.generator))).expanduser(),
            results_root=Path(sec.get("results_root", fallback=str(BITPERFECT.results_root))).expanduser(),
            assets_root=Path(sec.get("assets_root", fallback=str(BITPERFECT.assets_root))).expanduser(),
            state_root=Path(sec.get("state_root", fallback=str(BITPERFECT.state_root))).expanduser(),
            site_root=Path(sec.get("site_root", fallback=str(CONFIGURATION.site_root))).expanduser(),
            music_root=(Path(music_value).expanduser() if music_value else None),
            max_upload_bytes=sec.getint("max_upload_bytes", fallback=BITPERFECT.max_upload_bytes),
            run_timeout=sec.getint("run_timeout", fallback=BITPERFECT.run_timeout),
        )
        _BITPERFECT_MANAGER = None

    if cfg.has_section("bass_depth"):
        BASS_SAVE_DIR = cfg["bass_depth"].get("save_dir", fallback=BASS_SAVE_DIR).strip()
        _BASS.save_dir = BASS_SAVE_DIR
    if cfg.has_section("dr_sync"):
        sec = cfg["dr_sync"]
        DR_SYNC_REPO = sec.get("repo", fallback=DR_SYNC_REPO).strip()
        DR_SYNC_BOX = sec.get("box", fallback=DR_SYNC_BOX).strip()
        DR_SYNC_INTERVAL_MINUTES = max(1.0, sec.getfloat(
            "interval_minutes", fallback=DR_SYNC_INTERVAL_MINUTES))

    if cfg.has_section("drdb"):
        sec = cfg["drdb"]
        DRDB = DrDbSettings(
            enabled=sec.getboolean("enabled", fallback=DRDB.enabled),
            base_url=sec.get("base_url", fallback=DRDB.base_url).strip().rstrip("/"),
            timeout=sec.getfloat("timeout", fallback=DRDB.timeout),
            cache_ttl=sec.getfloat("cache_ttl", fallback=DRDB.cache_ttl),
            max_pages=max(1, sec.getint("max_pages", fallback=DRDB.max_pages)),
            max_detail_lookups=max(1, sec.getint(
                "max_detail_lookups", fallback=DRDB.max_detail_lookups)),
        )
        _DRDB_CLIENT = None

    if cfg.has_section("qobuz_search"):
        QOBUZ_SEARCH = qobuz_search_settings(cfg["qobuz_search"], QOBUZ_SEARCH)

    if cfg.has_section("qobuz_oauth"):
        QOBUZ_OAUTH_SCRIPT = cfg.get("qobuz_oauth", "script", fallback=QOBUZ_OAUTH_SCRIPT)
        QOBUZ_UPMPDCLI_CONF = cfg.get("qobuz_oauth", "upmpdcli_config", fallback=QOBUZ_UPMPDCLI_CONF)
        QOBUZ_CACHE_CONFIG = cfg.get("qobuz_oauth", "cache_config", fallback=QOBUZ_CACHE_CONFIG)
        QOBUZ_OAUTH_TIMEOUT = max(5, cfg.getint("qobuz_oauth", "timeout", fallback=QOBUZ_OAUTH_TIMEOUT))

    if cfg.has_section("qconnect_oauth"):
        QCONNECT_OAUTH_BINARY = cfg.get(
            "qconnect_oauth", "binary", fallback=QCONNECT_OAUTH_BINARY).strip()
        QCONNECT_OAUTH_CONFIG = cfg.get(
            "qconnect_oauth", "config", fallback=QCONNECT_OAUTH_CONFIG).strip()
        QCONNECT_OAUTH_USER = cfg.get(
            "qconnect_oauth", "run_user", fallback=QCONNECT_OAUTH_USER).strip()
        QCONNECT_OAUTH_URL_TIMEOUT = max(
            5, cfg.getint("qconnect_oauth", "url_timeout",
                          fallback=QCONNECT_OAUTH_URL_TIMEOUT))

    _RESERVED = {"qconnect", "monitor", "spectrum", "logs", "qobuz_oauth",
                 "qconnect_oauth", "cdin", "chain", "configuration",
                 "bitperfect", "drdb", "dr_sync", "bass_depth", "qobuz_search"}
    COMMANDS = []
    for sid in cfg.sections():
        if sid in _RESERVED or sid.lower().startswith(_ALERT_PREFIX):
            continue
        c = dict(cfg[sid])
        if not _command_os_matches(c):
            continue
        c["id"] = sid
        for key in ("what", "group", "type"):
            if key not in c:
                raise ValueError(f"[{sid}] missing required key: '{key}'")
        if c["type"] not in ("READ", "WRITE", "LINK"):
            raise ValueError(f"[{sid}] type must be READ, WRITE or LINK, got: '{c['type']}'")
        if c["type"] in ("READ", "WRITE") and "cmd" not in c:
            raise ValueError(f"[{sid}] missing required key: 'cmd'")
        if c["type"] == "WRITE" and "button" not in c:
            raise ValueError(f"[{sid}] WRITE command missing 'button' key")
        if c["type"] == "LINK" and "url" not in c:
            raise ValueError(f"[{sid}] LINK command missing 'url' key")
        COMMANDS.append(c)
    CMD_MAP = {c["id"]: c for c in COMMANDS}


def _command_os_matches(cmd: dict) -> bool:
    raw = cmd.get("os", "").strip()
    if not raw:
        return True
    allowed = {item.strip().lower() for item in raw.split(",") if item.strip()}
    return platform.system().lower() in allowed


def _groups() -> list[tuple]:
    d: dict[str, list] = {}
    for c in COMMANDS:
        d.setdefault(c["group"], []).append(c)
    order = GROUP_ORDER + [g for g in d if g not in GROUP_ORDER]
    return [
        (g, GROUP_LABELS.get(g, g.replace("_", " ").title()), d[g])
        for g in order if g in d
    ]


def _dac_unit() -> str:
    """pcm unit of the DAC, resolved from the /dev/dsp.dac role symlink.

    FreeBSD hands out pcm unit numbers in attach order, so dev.pcm.0.* is the
    DAC only by luck on a box with more than one card.  The omdrc_audio
    service keeps /dev/dsp.dac on the right one; a symlink cannot cover a sysctl
    OID, so the unit is read back from the link ("dsp1" -> "1").  Falls back to
    unit 0, which is what a single-card box has.
    """
    try:
        target = os.path.basename(os.readlink("/dev/dsp.dac"))
    except OSError:
        return "0"
    if target.startswith("dsp") and target[3:].isdigit():
        return target[3:]
    return "0"


def _env() -> dict:
    e = dict(os.environ)
    if not e.get("HOME") or e["HOME"] == "/":
        e["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    e.setdefault("XDG_CONFIG_HOME", os.path.join(e["HOME"], ".config"))
    e.setdefault("DISPLAY", ":0")
    # `systemctl --user` (omdrcvideo, omdrc-cdin — the renderers moved to system
    # scope, see _service_action) needs the user session bus.  omdrcctrl runs as
    # a system-scope service (User=<user>), which inherits neither
    # XDG_RUNTIME_DIR nor DBUS_SESSION_BUS_ADDRESS, so systemctl cannot find the
    # bus ("$DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined").
    # Derive them from the uid when the runtime dir exists.
    if _IS_LINUX:
        run_dir = e.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if os.path.isdir(run_dir):
            e["XDG_RUNTIME_DIR"] = run_dir
            e.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={run_dir}/bus")
    # Services start with a minimal PATH.  Include system-local tools and the
    # run user's script directories so custom commands.conf helpers resolve the
    # same way they do in an interactive session.
    path_dirs = e.get("PATH", "").split(":")
    for d in (os.path.join(e["HOME"], "bin"),
              os.path.join(e["HOME"], ".local", "bin"),
              "/usr/local/sbin", "/usr/local/bin"):
        if d not in path_dirs:
            path_dirs.insert(0, d)
    e["PATH"] = ":".join(path_dirs)
    return e


def _find_dyn_details(cmd: dict, config_name: str) -> str | None:
    root = cmd.get("details_root")
    if not root:
        return None
    for fname in ("README.md", "INDEX.md"):
        path = os.path.join(root, config_name, fname)
        if os.path.isfile(path):
            return path
    return None


def _unit_active(unit: str) -> bool:
    """True if a systemd unit is active.  Checks the --user scope first (still
    home to omdrcvideo and omdrc-cdin) then the system scope (the renderers and
    omdrcctrl itself); on FreeBSD systemctl is absent, so both fail and this is
    False."""
    for scope in (["--user"], []):
        try:
            r = subprocess.run(
                ["systemctl", *scope, "is-active", "--quiet", unit],
                timeout=3, capture_output=True, env=_env(),
            )
            if r.returncode == 0:
                return True
        except Exception:
            pass
    return False


# Process-table snapshots, kept for _PROCESS_SNAPSHOT_TTL seconds.  The
# status endpoints ask about brutefir, virtual_oss, the CD bridge and the
# renderers on every request, and an open page polls them once a second.
# Each answer is a `ps` or `pgrep`, and forking this multi-GB server that
# often was most of its idle CPU.  Code that starts or stops a process
# calls _forget_process_snapshots() so its next check is live.
_PROCESS_SNAPSHOT_TTL = 1.0
_PGREP_CACHE: dict[str, tuple[float, bool]] = {}
_PS_ARGS_CACHE: list = [0.0, None]       # [when, lines]


def _forget_process_snapshots() -> None:
    _PGREP_CACHE.clear()
    _PS_ARGS_CACHE[:] = [0.0, None]


def _process_running(process: str) -> bool:
    cached = _PGREP_CACHE.get(process)
    if cached and time.monotonic() - cached[0] < _PROCESS_SNAPSHOT_TTL:
        return cached[1]
    try:
        r = subprocess.run(
            ["pgrep", "-x", process],
            timeout=3, capture_output=True,
        )
        running = r.returncode == 0
    except Exception:
        return False
    _PGREP_CACHE[process] = (time.monotonic(), running)
    return running


def _process_name(command: str) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    return os.path.basename(parts[0]) if parts else ""


def _hide_from_topcpu(row: dict) -> bool:
    name = _process_name(row["name"]).lower()
    if row["pid"] == "0":
        return True
    if name in {"idle", "kernel", "ps", "pgrep"}:
        return True
    return name.startswith("[") and name.endswith("]")


def _ps_processes() -> list[dict]:
    candidates = [
        ["ps", "axo", "user,pid,pcpu,comm"],
        ["ps", "ax", "-o", "user", "-o", "pid", "-o", "pcpu", "-o", "comm"],
        ["ps", "ax", "-o", "user=,pid=,pcpu=,comm="],
    ]
    errors = []
    for cmd in candidates:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            errors.append((r.stderr or r.stdout).strip())
            continue
        rows = []
        for line in r.stdout.splitlines():
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            if parts[1].upper() == "PID" or parts[2].upper() in ("%CPU", "PCPU"):
                continue
            try:
                rows.append({
                    "user": parts[0],
                    "pid": parts[1],
                    "cpu": float(parts[2]),
                    "name": parts[3].strip(),
                })
            except ValueError:
                continue
        if rows:
            return rows
    raise RuntimeError("; ".join(e for e in errors if e) or "could not parse ps output")


def _tail_file(path: str, limit: int = 4000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit), os.SEEK_SET)
            return f.read().decode(errors="replace").strip()
    except OSError:
        return ""


def _tail_text(path: str, limit: int) -> tuple[str, bool]:
    """Last `limit` bytes of a file, plus whether the read started mid-file.  A
    byte-bounded read can land inside a line, so the leading fragment is dropped
    — the log viewer and the alert scanner both work line by line."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        start = max(0, f.tell() - limit)
        f.seek(start, os.SEEK_SET)
        data = f.read().decode("utf-8", errors="replace")
    if start > 0:
        _, sep, rest = data.partition("\n")
        data = rest if sep else ""
    return data, start > 0


def _read_text_quietly(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _command_failure_output(cmd: dict, log_path: str) -> str:
    parts = []
    out = _tail_file(log_path)
    if out:
        parts.append(out)

    if "drc.sh" in cmd.get("cmd", ""):
        brutefir_out = _tail_file("/tmp/brutefir.out")
        if brutefir_out:
            parts.append("--- /tmp/brutefir.out ---\n" + brutefir_out)

    return "\n".join(parts).strip()


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _wait_and_cleanup(proc: subprocess.Popen, path: str) -> None:
    proc.wait()
    _unlink_quietly(path)


# ── MPD helpers ───────────────────────────────────────────────────────────────

def _mpd_conf_from_cmdline(cmdline: str) -> str | None:
    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        tokens = cmdline.split()
    i = 1  # skip argv[0] (binary path)
    while i < len(tokens):
        t = tokens[i]
        if t in ("--config", "-c") and i + 1 < len(tokens):
            return tokens[i + 1]
        if t.startswith("--config="):
            return t.split("=", 1)[1]
        if not t.startswith("-"):
            return t   # first non-flag positional = config file
        i += 1
    return None


def _mpd_port_from_conf(conf_path: str) -> str | None:
    try:
        with open(conf_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if s.startswith("#"):
                    continue
                m = re.match(r'^port\s+"(\d+)"', s)
                if m:
                    return m.group(1)
                m = re.match(r'^bind_to_address\s+"[^"]*:(\d+)"', s)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


def _mpc_client() -> list[str] | None:
    preferred = ("musicpc", "mpc") if platform.system() == "FreeBSD" else ("mpc", "musicpc")
    path = _env().get("PATH")
    for name in preferred:
        exe = shutil.which(name, path=path)
        if exe:
            return [exe]
    return None


def _parse_mpc_audio(audio: str) -> dict:
    parsed = {"sample_rate": None, "bit_depth": None, "channels": None}
    m = re.search(r'(\d+(?:\.\d+)?)\s*kHz\b', audio, re.I)
    if m:
        parsed["sample_rate"] = int(round(float(m.group(1)) * 1000))
    else:
        m = re.search(r'(\d+)\s*Hz\b', audio, re.I)
        if m:
            parsed["sample_rate"] = int(m.group(1))

    m = re.search(r'(\d+)\s*bits?\b', audio, re.I)
    if m:
        parsed["bit_depth"] = int(m.group(1))

    m = re.search(r'(\d+)\s*channels?\b', audio, re.I)
    if m:
        parsed["channels"] = int(m.group(1))
    elif re.search(r'\bstereo\b', audio, re.I):
        parsed["channels"] = 2
    elif re.search(r'\bmono\b', audio, re.I):
        parsed["channels"] = 1

    if parsed["sample_rate"] is None:
        m = re.search(r'\b(\d{4,6})\s*:\s*(\d+)\s*:\s*(\d+)\b', audio)
        if m:
            parsed["sample_rate"] = int(m.group(1))
            parsed["bit_depth"] = int(m.group(2))
            parsed["channels"] = int(m.group(3))
    return parsed


def _mpd_audio_via_protocol(port: str | None) -> str:
    """Query MPD directly for the audio field.

    Modern mpc (0.35+) dropped the 'audio:' line from its default status
    output on Linux.  The MPD protocol always includes it when playing.
    """
    import socket
    try:
        p = int(port) if port else 6600
        with socket.create_connection(("localhost", p), timeout=3) as sock:
            with sock.makefile("r", encoding="utf-8", errors="replace") as f:
                if not f.readline().startswith("OK"):
                    return ""
                sock.sendall(b"status\n")
                for line in f:
                    line = line.rstrip("\n")
                    if line == "OK" or line.startswith("ACK"):
                        break
                    if line.lower().startswith("audio:"):
                        return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return ""


def _mpd_now_playing_via_protocol(port: str | None) -> dict:
    """currentsong + status read from MPD in one round trip: title, artist,
    playback state, position/duration and the decoded audio format.  Used to
    build the renderer card for a renderer -- upmpdcli -- that keeps no
    status file of its own to read instead, unlike qobuzconnect2mpd."""
    import socket
    info = {"title": "", "album": "", "artist": "", "album_artist": "",
            "state": "", "elapsed": None,
            "duration": None, "audio": "", "date": "", "label": "",
            "songid": "",
            "track_no": None, "file": ""}
    try:
        p = int(port) if port else 6600
        with socket.create_connection(("localhost", p), timeout=3) as sock:
            with sock.makefile("r", encoding="utf-8", errors="replace") as f:
                if not f.readline().startswith("OK"):
                    return info
                sock.sendall(b"command_list_begin\ncurrentsong\nstatus\n"
                             b"command_list_end\n")
                for line in f:
                    line = line.rstrip("\n")
                    if line == "OK" or line.startswith("ACK"):
                        break
                    key, sep, value = line.partition(":")
                    if not sep:
                        continue
                    key, value = key.strip().lower(), value.strip()
                    if key == "file":
                        info["file"] = value
                    elif key == "title":
                        info["title"] = value
                    elif key == "album":
                        info["album"] = value
                    elif key == "artist":
                        info["artist"] = value
                    elif key == "albumartist":
                        info["album_artist"] = value
                    elif key == "state":
                        info["state"] = value
                    elif key == "songid":
                        info["songid"] = value
                    elif key == "elapsed":
                        info["elapsed"] = float(value)
                    elif key == "duration":
                        info["duration"] = float(value)
                    elif key == "track":
                        number = value.split("/")[0]
                        info["track_no"] = int(number) if number.isdigit() else None
                    elif key == "audio":
                        info["audio"] = value
                    # Date and Label name an edition where the rest only
                    # describes the audio.  MusicPD carries both (addtagid
                    # Date / Label); whether they arrive is up to the
                    # renderer -- see _drdb_fingerprint.
                    elif key == "originaldate":
                        info["date"] = value
                    elif key == "date" and not info["date"]:
                        info["date"] = value
                    elif key == "label":
                        info["label"] = value
    except ConnectionRefusedError:
        info["mpd_down"] = True       # nothing on the port: MPD is not running
    except Exception:
        pass
    return info


def _mpc_status(port: str | None = None) -> dict:
    cmd = _mpc_client()
    if not cmd:
        return {"client": None, "state": "unknown", "error": "mpc/musicpc not found"}
    if port:
        cmd = cmd + ["-p", str(port)]
    cmd.append("status")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=5, env=_env())
    text = (r.stdout + r.stderr).strip()
    info = {
        "client": os.path.basename(cmd[0]),
        "state": "stopped",
        "song": "",
        "title": "",
        "album": "",
        "audio": "",
        "sample_rate": None,
        "bit_depth": None,
        "channels": None,
        "error": "",
    }
    if r.returncode != 0:
        info["state"] = "unknown"
        info["error"] = text or f"exit {r.returncode}"
        return info

    lines = text.splitlines()
    state_line = next((line for line in lines if re.search(r'\[(playing|paused|stopped)\]', line)), "")
    if state_line:
        m = re.search(r'\[(playing|paused|stopped)\]', state_line)
        if m:
            info["state"] = m.group(1)
        state_idx = lines.index(state_line)
        if state_idx > 0:
            info["song"] = lines[state_idx - 1].strip()

    for line in lines:
        if re.search(r'^(audio|format)\s*:', line, re.I):
            _, _, audio = line.partition(":")
            info["audio"] = audio.strip()
            info.update(_parse_mpc_audio(info["audio"]))
            break

    if not info["audio"] and info["state"] in ("playing", "paused"):
        now_playing = _mpd_now_playing_via_protocol(port)
        info["title"] = now_playing["title"]
        info["album"] = now_playing["album"]
        audio = now_playing["audio"] or _mpd_audio_via_protocol(port)
        if audio:
            info["audio"] = audio
            info.update(_parse_mpc_audio(audio))
    elif info["state"] in ("playing", "paused"):
        now_playing = _mpd_now_playing_via_protocol(port)
        info["title"] = now_playing["title"]
        info["album"] = now_playing["album"]

    return info


# ── Live spectrum analyzer ───────────────────────────────────────────────────

def _mpd_output_id(name: str, port: str | None = None) -> str | None:
    return next((item["id"] for item in _mpd_outputs(port)
                 if item["name"] == name), None)


def _mpd_outputs(port: str | None = None) -> list[dict]:
    """MPD outputs as name/id/enabled records, parsed from one `mpc outputs`."""
    cmd = _mpc_client()
    if not cmd:
        return []
    if port:
        cmd = cmd + ["-p", str(port)]
    try:
        r = subprocess.run(cmd + ["outputs"], capture_output=True, text=True,
                           timeout=5, env=_env())
    except Exception:
        return []
    if r.returncode != 0:
        return []
    outputs = []
    for line in r.stdout.splitlines():
        m = re.match(r'Output\s+(\d+)\s+\((.*)\)\s+is\s+(enabled|disabled)', line)
        if m:
            outputs.append({"id": m.group(1), "name": m.group(2),
                            "enabled": m.group(3) == "enabled"})
    return outputs


_MPD_PLAYING_CACHE: tuple[float, bool] = (0.0, False)
_MPD_PLAYING_TTL = 2.0


def _mpd_is_playing() -> bool:
    """Is MPD feeding its outputs right now?  Cached like the CD-active probe."""
    global _MPD_PLAYING_CACHE

    at, value = _MPD_PLAYING_CACHE
    now = time.monotonic()
    if now - at < _MPD_PLAYING_TTL:
        return value
    cmd = _mpc_client()
    value = False
    if cmd:
        port = _resolve_mpd_port()
        if port:
            cmd = cmd + ["-p", str(port)]
        try:
            r = subprocess.run(cmd + ["status"], capture_output=True, text=True,
                               timeout=5, env=_env())
            value = r.returncode == 0 and "[playing]" in r.stdout
        except Exception:
            value = False
    _MPD_PLAYING_CACHE = (now, value)
    return value


def _mpd_output_action(name: str, action: str) -> tuple[bool, str]:
    """Enable or disable an MPD output by name."""
    port = _resolve_mpd_port()
    out_id = _mpd_output_id(name, port)
    if out_id is None:
        return False, f'MPD output "{name}" not found'
    cmd = _mpc_client()
    if not cmd:
        return False, "mpc/musicpc not found"
    if port:
        cmd = cmd + ["-p", str(port)]
    try:
        r = subprocess.run(cmd + [action, out_id], capture_output=True, text=True,
                           timeout=5, env=_env())
        if r.returncode == 0:
            return True, ""
        return False, (r.stderr or r.stdout).strip() or f"mpc {action} failed"
    except subprocess.TimeoutExpired:
        return False, "mpc timeout"
    except OSError as e:
        return False, str(e)


def _spectrum_band_label(freq: float) -> str:
    if freq >= 1000:
        v = freq / 1000.0
        return f"{v:.1f}k" if v < 10 and abs(v - round(v)) > 0.05 else f"{v:.0f}k"
    return f"{freq:.1f}".rstrip("0").rstrip(".")


def _spectrum_band_defs(bands: int, nyquist: float, min_freq: float | None = None) -> list[dict]:
    import numpy as np
    preferred = [
        10.0, 12.5, 16.0, 20.0, 25.0, 31.5, 40.0, 50.0,
        63.0, 80.0, 100.0, 125.0, 160.0, 250.0, 400.0, 630.0,
        1000.0, 1600.0, 2500.0, 4000.0, 6300.0, 10000.0,
        16000.0, 20000.0,
    ]
    low = SPECTRUM_MIN_FREQ if min_freq is None else min_freq
    centers = [f for f in preferred if low <= f < nyquist]
    if not centers:
        centers = [min(10.0, nyquist)]
    if bands < len(centers):
        idx = np.unique(np.round(np.linspace(0, len(centers) - 1, bands)).astype(int))
        centers = [centers[int(i)] for i in idx]

    edges = []
    for i, center in enumerate(centers):
        if i == 0:
            lo = max(1.0, center / math.sqrt(centers[i + 1] / center)) if len(centers) > 1 else center / math.sqrt(2.0)
        else:
            lo = math.sqrt(centers[i - 1] * center)
        if i == len(centers) - 1:
            hi = min(nyquist, center * math.sqrt(center / centers[i - 1])) if i > 0 else min(nyquist, center * math.sqrt(2.0))
        else:
            hi = math.sqrt(center * centers[i + 1])
        edges.append({
            "freq": center,
            "label": _spectrum_band_label(center),
            "lo": max(0.0, lo),
            "hi": min(float(nyquist), hi),
        })
    return edges


def _spectrum_tiers(fft_size: int, rate: int, multi: bool) -> list[dict]:
    """Analysis tiers for the multi-resolution band display.

    Low frequencies use the full window (fine bin spacing needed for bass);
    high frequencies use progressively shorter windows (fast transient response
    for cymbals/drums).  Tier 0 is always the full window (longest).  A single
    tier is returned when `multi` is False (precision/measurement mode) or the
    window is already short."""
    import numpy as np
    lengths = [fft_size]
    if multi:
        for L in (max(2048, fft_size // 4), max(1024, fft_size // 8)):
            if L < lengths[-1]:
                lengths.append(L)
    tiers = []
    for L in lengths:
        w = np.hanning(L).astype(np.float32)
        tiers.append({
            "n": L,
            "window": w,
            "freqs": np.fft.rfftfreq(L, 1.0 / rate),
            "scale": max(float(w.sum()) / 2.0, 1.0),
        })
    return tiers


def _assign_band_tiers(band_defs: list[dict], tiers: list[dict], rate: int,
                       min_bins: float = 3.0) -> list[int]:
    """Pick, per display band, the shortest tier that still lands >= min_bins FFT
    bins inside the band — the fastest window that keeps enough resolution.  Very
    narrow low bands fall back to tier 0 (the full window)."""
    short_to_long = sorted(range(len(tiers)), key=lambda i: tiers[i]["n"])
    assign = []
    for band in band_defs:
        width = max(1e-6, band["hi"] - band["lo"])
        chosen = 0
        for i in short_to_long:
            if width * tiers[i]["n"] / rate >= min_bins:
                chosen = i
                break
        assign.append(chosen)
    return assign


# How many hops one short tier may take across the new audio in a single display
# frame.  A bound, not a target: the hop count follows the frame interval, and
# this only stops a stalled frame from turning into a long FFT sweep.
_SPECTRUM_MAX_HOPS = 6


def _spectrum_multi_bins(chan, band_defs: list[dict], band_tier: list[int],
                         tiers: list[dict], span: int = 0) -> list[float]:
    """Per-band magnitudes (dBFS) using each band's assigned resolution tier,
    peak-held over the `span` newest samples.

    All tiers end at the newest sample the buffer holds, so a band is never
    drawn from older audio than its neighbours.  What differs is how much of
    the frame interval each one can see: a 16384-sample bass window covers 341
    ms and takes in the whole interval outright, while a 2048-sample treble
    window spans only ~43 ms.  Once the interval is longer than that — a low
    `refresh_hz`, or a frame that ran late — a hi-hat can land in the gap and
    never be analysed at all, which is what made fast percussion vanish from
    the bars.  A tier shorter than the span therefore steps back across the new
    audio in half-window hops and keeps the loudest result per band.  A window
    that already covers the span runs once, so at a healthy frame rate this
    costs nothing.
    """
    import numpy as np
    mags = []
    for i, t in enumerate(tiers):
        n = t["n"]
        if len(chan) < n:
            mags.append(None)
            continue
        # One window suffices whenever it already reaches back over the whole
        # interval — which is the normal case for the long bass tier, and for
        # every tier once the frame rate is high enough.  Only a window shorter
        # than the interval leaves audio unanalysed, and only it hops.
        hop = max(1, n // 2)
        hops = 1 if span <= n else min(_SPECTRUM_MAX_HOPS,
                                       1 + -(-(span - n) // hop))
        best = None
        for k in range(hops):
            end = len(chan) - k * hop
            if end - n < 0:
                break
            seg = chan[end - n:end]
            m = np.abs(np.fft.rfft(seg * t["window"])) / t["scale"]
            best = m if best is None else np.maximum(best, m)
        mags.append(best)
    out = []
    for b, band in enumerate(band_defs):
        ti = band_tier[b]
        freqs, mag = tiers[ti]["freqs"], mags[ti]
        if mag is None:
            out.append(-180.0)
            continue
        mask = (freqs >= band["lo"]) & (freqs < band["hi"])
        if mask.any():
            m = float(np.sqrt(np.sum(np.square(mag[mask]))))
        else:
            m = float(mag[int(np.argmin(np.abs(freqs - band["freq"])))])
        out.append(20.0 * math.log10(max(min(m, 1.0), 1e-9)))
    return out


class SpectrumSource:
    """One producer of raw S32_LE stereo PCM on a FIFO the analyzer reads.

    The analyzer itself is source-agnostic — it opens a FIFO and FFTs bytes —
    so everything that differs between "MPD is playing" and "a CD is playing"
    lives here: which FIFO, at which sample rate, and what has to be told to
    start writing.  `start()` must be idempotent-safe to pair with `stop()`
    exactly once, and both are called from the analyzer thread.
    """
    name = "none"
    label = "none"
    # Who creates and deletes the special file.  False (the default) means the
    # analyzer does, and the producer only ever opens what it finds — which is
    # how omdrc-cdin works.  True means the producer owns it and the analyzer
    # must never mkfifo behind its back; see `MpdSpectrumSource`.
    owns_fifo = False

    def __init__(self, fifo: str, rate: int) -> None:
        self.fifo = fifo
        self.rate = rate

    def start(self) -> tuple[bool, str]:
        return True, ""

    def stop(self) -> None:
        pass

    def expects_data(self) -> bool:
        """Should PCM be arriving right now?

        Silence on the FIFO is perfectly normal when the producer is paused, so
        the analyzer may only call an empty FIFO a fault when the producer says
        it is playing.  FreeBSD makes this check necessary rather than merely
        nice: a FIFO opened O_RDONLY|O_NONBLOCK does not report EOF until a
        writer has attached and gone, so "nobody has ever written this" is
        indistinguishable from "the writer has nothing to say" at the read.
        """
        return False

    def no_writer_hint(self) -> str:
        """What to tell the listener when the FIFO exists but nobody writes it."""
        return f"nothing is writing {self.fifo}"

    def detached(self) -> bool:
        """Has the producer stopped feeding us without anything else showing
        it?  Checked every few seconds; true makes the analyzer attach again."""
        return False


class MpdSpectrumSource(SpectrumSource):
    """MPD's secondary `fifo` output, enabled only while a browser streams.

    MPD's `fifo` plugin owns the special file, and that ownership is the whole
    reason this class does not just mkfifo and read.  The plugin creates the
    FIFO when it enables the output, opens a write *and* a read end on it, and
    **unlinks** it again when the output is disabled.  Put our own FIFO at that
    path and the two sides drift apart silently: MPD goes on writing into the
    inode it opened, which no longer has a name, while the analyzer reads a
    different inode nobody writes.  Nothing reports an error — MPD says the
    output is enabled, the FIFO is there, and the display simply stays empty for
    ever, because MPD does not reopen an output it still believes is fine.

    So the FIFO is enabled FIRST and only opened once MPD has put it there, and
    the analyzer keeps checking that what it holds is still what the path names.
    """
    name = "mpd"
    label = "MPD"
    owns_fifo = True

    def start(self) -> tuple[bool, str]:
        return _mpd_output_action(SPECTRUM_OUTPUT_NAME, "enable")

    def stop(self) -> None:
        try:
            _mpd_output_action(SPECTRUM_OUTPUT_NAME, "disable")
        except Exception:
            pass

    def expects_data(self) -> bool:
        return _mpd_is_playing()

    def detached(self) -> bool:
        """MPD restarted (or someone disabled the output) under a running
        analyzer.  On FreeBSD the FIFO keeps its name and inode across that,
        so the identity check never fires: only MPD's own output list shows
        it, and the DR log, which listens for days, must not go deaf there.
        An empty list (MPD down, no mpc) proves nothing and is not acted on."""
        outputs = _mpd_outputs(_resolve_mpd_port())
        mine = [o for o in outputs if o["name"] == SPECTRUM_OUTPUT_NAME]
        return bool(mine) and not any(o["enabled"] for o in mine)

    def no_writer_hint(self) -> str:
        return (f'MPD is playing with output "{SPECTRUM_OUTPUT_NAME}" enabled '
                f"but nothing is arriving on {self.fifo}: MPD is still holding "
                f"the FIFO it created earlier, which has since been replaced at "
                f"this path.  Restart MPD to reattach it.")


class CdinSpectrumSource(SpectrumSource):
    """The CD / S-PDIF bridge, which never passes through MPD.

    Two very different mechanisms behind one name, because the two bridges are
    not the same kind of thing:

    FreeBSD — `omdrc-cdin` is ours, and `playback_thread` already holds the PCM
    it is about to write.  It tees that buffer to the FIFO itself, opening it
    O_WRONLY|O_NONBLOCK (which fails with ENXIO until a reader appears) and
    dropping on EAGAIN.  So there is nothing to start here: opening the FIFO
    for reading IS the start signal, and closing it is the stop.  No IPC, and
    no way for a stalled analyzer to block the audio bridge.

    Linux — `alsaloop(1)` is a third-party binary and the supervisor never sees
    a sample, so we read the capture device a SECOND time instead of teeing the
    first.  That needs a shareable PCM (`dsnoop`); a second `hw:` opener gets
    EBUSY.  Reading independently is the point: if this reader stalls it misses
    samples and alsaloop is untouched, whereas a tee in alsaloop's output would
    put omdrcctrl's scheduling in the CD's audio path.
    """
    name = "cdin"
    label = "CD input"

    def expects_data(self) -> bool:
        return _cdin_source_active()

    def __init__(self, fifo: str, rate: int) -> None:
        super().__init__(fifo, rate)
        self.proc: subprocess.Popen | None = None

    def start(self) -> tuple[bool, str]:
        if not SPECTRUM_CDIN_CAPTURE_PCM:
            # FreeBSD, or a Linux box that has not configured a dsnoop PCM.  On
            # FreeBSD this is correct and complete; on Linux the FIFO simply
            # stays empty and the analyzer reports "waiting", which is why the
            # readiness text names the missing setting.
            return True, ""
        argv = ["arecord", "-D", SPECTRUM_CDIN_CAPTURE_PCM,
                "-f", "S32_LE", "-c", str(SPECTRUM_CHANNELS),
                "-r", str(self.rate), "-t", "raw", "--quiet", self.fifo]
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE,
                                         start_new_session=True)
        except OSError as e:
            return False, f"cannot start arecord on {SPECTRUM_CDIN_CAPTURE_PCM}: {e}"
        # A wrong PCM name fails immediately; report that rather than leaving
        # the page on "waiting" forever with no clue why.
        time.sleep(0.3)
        if self.proc.poll() is not None:
            err = ""
            if self.proc.stderr is not None:
                err = (self.proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            self.proc = None
            return False, (f"arecord on {SPECTRUM_CDIN_CAPTURE_PCM} exited "
                           f"immediately: {err[:300] or 'no error output'}")
        return True, ""

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        except Exception:
            pass


def _spectrum_resolve_source() -> SpectrumSource:
    """Pick the producer for a stream that is starting now.

    `auto` prefers the CD bridge while a disc is actually playing through it.
    On Linux that is unambiguous — the CD input is an exclusive source and
    `drc.sh` stops it before enabling any MPD output, so at most one of the two
    is ever live.  On FreeBSD virtual_oss mixes and both could be, and CD wins
    because it is the one MPD's FIFO cannot see.
    """
    want = SPECTRUM_SOURCE
    if want == "auto":
        want = "cdin" if _cdin_source_active() else "mpd"
    if want == "cdin":
        # The bridge's own rate wins over the configured one: the analyzer
        # must FFT at the rate the samples were captured at.  The setting is
        # the fallback for a bridge that has not logged a start yet.
        return CdinSpectrumSource(SPECTRUM_CDIN_FIFO,
                                  _cdin_live()[1] or SPECTRUM_CDIN_RATE)
    return MpdSpectrumSource(SPECTRUM_FIFO, SPECTRUM_RATE)


# `_cdin_status()` tails the daemon's log, and `_spectrum_resolve_source()` is
# reached from `settings()` — which every page render calls.  A disc does not
# start and stop within two seconds, so cache the answer for that long rather
# than re-reading the log for each caller.
_CDIN_ACTIVE_CACHE: tuple[float, bool, int, str] = (0.0, False, 0, "")
_CDIN_ACTIVE_TTL = 2.0


def _cdin_live() -> tuple[bool, int, str]:
    """(playing right now, the rate it plays at, the input that is engaged).

    `_cdin_status()` already answers all three for the CD card, so the callers
    here ask the same question rather than inventing a second, subtly different
    notion of "the input is on".

    The third is "engaged", which is broader than the first: a bridge holding
    the loopback with the transport switched off is still the selected input,
    and MPD still has no output.  So it is gated on the bridge RUNNING rather
    than on audio flowing.
    """
    global _CDIN_ACTIVE_CACHE

    if not CDIN_ENABLED:
        return False, 0, ""
    at, active, rate, engaged = _CDIN_ACTIVE_CACHE
    now = time.monotonic()
    if now - at < _CDIN_ACTIVE_TTL:
        return active, rate, engaged
    try:
        status = _cdin_status()
        active, rate = bool(status.get("active")), int(status.get("rate") or 0)
        engaged = str(status.get("source") or "") if status.get("running") else ""
    except Exception:
        # The log can be missing or malformed; that is "nothing playing", not a
        # reason to take the spectrum card down with it.
        active, rate, engaged = False, 0, ""
    _CDIN_ACTIVE_CACHE = (now, active, rate, engaged)
    return active, rate, engaged


def _cdin_source_active() -> bool:
    """Is a capture source playing through the bridge right now?"""
    return _cdin_live()[0]


def _engaged_capture_input() -> dict:
    """The input holding the chain right now, as {source, label}, or {}.

    Empty is the ordinary case — music through MPD — and also the honest answer
    for a chain that was built for a capture source whose bridge then died: the
    rate would still be the CD input's, and saying "CD input" on a line that
    reports what is RUNNING would be a claim nothing had checked.
    """
    engaged = _cdin_live()[2]
    if not engaged:
        return {}
    return {"source": engaged,
            "label": CDIN_SOURCE_LABELS.get(engaged, engaged)}


def _spectrum_level_db(samples) -> tuple[float, float]:
    import numpy as np
    if samples.size == 0:
        return -120.0, -120.0
    s = samples.astype(np.float64, copy=False)
    rms = float(np.sqrt(np.mean(np.square(s))))
    peak = float(np.max(np.abs(samples)))
    rms_db = 20.0 * math.log10(max(rms, 1e-9))
    peak_db = 20.0 * math.log10(max(peak, 1e-9))
    return max(-120.0, min(0.0, rms_db)), max(-120.0, min(0.0, peak_db))


def _spectrum_flat_top(samples) -> bool:
    """Find near-ceiling plateaus with abrupt shoulders in signed S32 PCM.

    Repeated equal peak pairs alone do not prove clipping: a clean periodic
    tone sampled symmetrically about each crest produces them too. Require at
    least three nearly equal samples with a sharp slope on both sides.
    """
    import numpy as np
    if samples.size < 4:
        return False
    s = samples.astype(np.int64, copy=False)
    near = np.abs(s) >= int(2147483648 * 10 ** (-1 / 20))
    # The narrow tolerance allows a few quantization steps, but excludes the
    # rounded crest of a normal audible-frequency sine wave.
    flat = near[1:] & near[:-1] & (np.abs(np.diff(s)) <= 512)
    if not np.any(flat[:-1] & flat[1:]):
        return False
    edges = np.diff(np.r_[False, flat, False].astype(np.int8))
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1)
    valid = (ends - starts >= 2) & (starts > 0) & (ends + 1 < s.size)
    starts, ends = starts[valid], ends[valid]
    if not starts.size:
        return False
    return bool(np.any((np.abs(s[starts] - s[starts - 1]) > 4096) &
                       (np.abs(s[ends + 1] - s[ends]) > 4096)))


def _spectrum_clip_if_suspect(samples, peak_db: float,
                              meters_active: bool) -> bool:
    """Skip the PCM scan unless a visible meter has a near-ceiling peak."""
    if not meters_active or peak_db < -1.0:
        return False
    return _spectrum_flat_top(samples)


def _dr_track_changed(previous_file: str, previous_id: str,
                      current_file: str, current_id: str) -> bool:
    """MPD queue identity changes are track changes; elapsed jumps are not."""
    return bool(previous_file and current_file and
                (previous_file != current_file or
                 (previous_id and current_id and previous_id != current_id)))


class SpectrumAnalyzer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.clients = 0
        self.band_clients = 0   # subset of `clients` that actually want FFT bands
        self.dr_clients = 0     # rolling DR shares this reader, without FFTs
        self.clip_clients = 0   # Now meters opted into near-ceiling PCM checks
        self.dr_epoch = 0       # reset the excerpt when its first client joins
        self.dr_state = {"state": "collecting", "dr": None, "seconds": 0,
                         "track_age_blocks": 0}
        self.dr_history: list = []
        self.dr_revision = 0
        # The history only grows at its end (and loses blocks off its start, a
        # bounded window) until it is started afresh: a new `dr_history_gen`.
        # `dr_history_end` numbers the block after its last, so a compact
        # stream can send each client just the blocks it has not had yet.
        # Unique to this run (ms at start, then counting up): a client that kept
        # a history across a restart of the box must not find its number again.
        self.dr_history_gen = int(time.time() * 1000)
        self.dr_history_end = 0
        self._dr_json = (-1, "[]")     # history serialized once per revision
        # The DR log's own listener (see _dr_log_apply): one of `dr_clients`,
        # held for as long as the log is switched on, page or no page.
        self.dr_log = False
        # Frames by which MPD's elapsed clock runs ahead of the PCM read, as
        # measured on tracks that started after silence (see start_track).
        self.dr_latency: collections.deque = collections.deque(maxlen=15)
        self.seq = 0
        self.frame = {
            "ok": False,
            "state": "idle",
            "error": "not started",
            "left": [],
            "right": [],
            "bands": [],
            "vu": {},
        }
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.mode = "music"
        # Which producer the running stream resolved to, for the settings the
        # page reads before any frame has arrived.
        self.source_name = ""

    def settings(self) -> dict:
        terms = _drc_display_delay_breakdown()
        return {
            "enabled": SPECTRUM_ENABLED,
            "output_name": SPECTRUM_OUTPUT_NAME,
            "fifo": SPECTRUM_FIFO,
            "sample_rate": SPECTRUM_RATE,
            # Configured preference, what a stream starting now would pick, and
            # what the running stream actually picked — three different things
            # while `auto` is in play, and the card shows the last two.
            "source": SPECTRUM_SOURCE,
            "source_now": _spectrum_resolve_source().name,
            "source_active": self.source_name,
            "cdin_fifo": SPECTRUM_CDIN_FIFO,
            "cdin_sample_rate": SPECTRUM_CDIN_RATE,
            "bits": SPECTRUM_BITS,
            "channels": SPECTRUM_CHANNELS,
            "refresh_hz": SPECTRUM_REFRESH_HZ,
            "fft_size": SPECTRUM_FFT_SIZE,
            "precision_fft_size": SPECTRUM_PRECISION_FFT_SIZE,
            "bands": SPECTRUM_BANDS,
            "vu_mode": SPECTRUM_VU_MODE,
            "floor_db": SPECTRUM_FLOOR_DB,
            "min_frequency": SPECTRUM_MIN_FREQ,
            "mode": self.mode,
            "fall_db_per_s": SPECTRUM_FALL_DB_PER_S,
            # What the frames are held back by (ms), stage by stage; each screen
            # adds its own calibrated delay on top.
            "drc_delay_base_ms": round(terms.get("total", 0.0) * 1000.0, 1),
            "drc_delay_terms_ms": _drc_delay_terms_ms(terms),
            "drc_delay_margin_ms": round(SPECTRUM_DRC_DELAY_MARGIN_MS, 1),
            "timing_configuration": _meter_timing_configuration(),
        }

    def _start_thread_locked(self, mode: str, wants_clip: bool = False) -> None:
        # caller holds self.lock
        self.clients += 1
        if wants_clip:
            self.clip_clients += 1
        if mode == "dr":
            self.dr_clients += 1
            self.dr_epoch += 1
            self.dr_state = {"state": "collecting", "dr": None, "seconds": 0,
                             "track_age_blocks": 0}
            self._clear_dr_history_locked()
        elif mode != "vu":
            self.band_clients += 1
        self.mode = mode
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def acquire(self, mode: str = "music", wants_clip: bool = False) -> None:
        # "vu" is a level-meters-only client: it never needs the FFT band
        # analysis, only the RMS/peak numbers `_run_source` derives from a raw
        # PCM slice regardless of mode.  `band_clients` counts how many
        # attached clients DO want bands, so a lone VU listener can share the
        # very same thread/FIFO tap the Spectrum tab uses without paying for
        # a single rfft() — see the `self.band_clients > 0` gate in
        # `_run_source`.  A "vu" join never overwrites `self.mode`: it must
        # not silently turn off precision mode (or misreport it) for a bands
        # client already attached.
        mode = mode if mode in ("precision", "vu", "dr") else "music"
        # If a previous analyzer thread is still unwinding (its finally-block is
        # about to `mpc disable` the FIFO output), wait for it to finish before
        # starting a fresh one.  This serialises the output enable/disable so a
        # quick Stop→Start (e.g. a Music/Precision switch) can never leave the
        # output enabled with no consumer, nor race an old thread's disable
        # against a new thread's enable.  Additional clients on a healthy thread
        # just join the existing SSE broadcast.
        for _ in range(50):
            old = None
            with self.lock:
                if self.thread is not None and not self.thread.is_alive():
                    self.thread = None
                if self.thread is not None and self.stop_event.is_set():
                    old = self.thread          # shutting down — wait outside lock
                elif self.thread is not None:
                    self.clients += 1          # healthy thread — share it
                    if wants_clip:
                        self.clip_clients += 1
                    if mode == "dr":
                        if self.dr_clients == 0:
                            self.dr_epoch += 1
                            self.dr_state = {"state": "collecting", "dr": None,
                                             "seconds": 0, "track_age_blocks": 0}
                            self._clear_dr_history_locked()
                        self.dr_clients += 1
                    elif mode != "vu":
                        self.band_clients += 1
                        self.mode = mode
                    return
                else:
                    self._start_thread_locked(mode, wants_clip)
                    return
            old.join(timeout=0.1)
        # Fallback: the previous thread is wedged.  Start fresh so the UI gets a
        # stream rather than hanging; the stale thread is a daemon and will exit.
        with self.lock:
            self._start_thread_locked(mode, wants_clip)

    def release(self, wants_bands: bool = True, wants_dr: bool = False,
                wants_clip: bool = False) -> None:
        with self.lock:
            self.clients = max(0, self.clients - 1)
            if wants_bands:
                self.band_clients = max(0, self.band_clients - 1)
            if wants_dr:
                self.dr_clients = max(0, self.dr_clients - 1)
            if wants_clip:
                self.clip_clients = max(0, self.clip_clients - 1)
            if self.clients == 0:
                self.stop_event.set()
                self.cond.notify_all()

    def ensure_disabled(self) -> None:
        """Best-effort: force the MPD FIFO output off at startup so a crash
        that left it enabled is recovered.  It stays disabled until Start."""
        if not SPECTRUM_ENABLED or not _SPECTRUM_OS_OK:
            return
        try:
            _mpd_output_action(SPECTRUM_OUTPUT_NAME, "disable")
        except Exception:
            pass

    def snapshot(self) -> tuple[int, dict]:
        with self.lock:
            return self.seq, dict(self.frame)

    def _clear_dr_history_locked(self) -> None:
        # caller holds self.lock
        self.dr_history = []
        self.dr_history_gen += 1
        self.dr_history_end = 0
        self.dr_revision += 1

    def dr_history_since(self, gen: int, end: int) -> tuple[int, int, int, int, bool, str]:
        """(revision, gen, end, length, whole, blocks as JSON): the blocks after
        block `end` of history `gen`; or, when that is not this history or some
        of the blocks in between are no longer in it, the whole of it (whole)."""
        with self.lock:
            history, cur_end = self.dr_history, self.dr_history_end
            start = cur_end - len(history)
            if gen == self.dr_history_gen and start <= end <= cur_end:
                whole, blocks = False, json.dumps(history[end - start:], separators=(",", ":"))
            else:
                if self._dr_json[0] != self.dr_revision:
                    self._dr_json = (self.dr_revision, json.dumps(
                        history, separators=(",", ":")))
                whole, blocks = True, self._dr_json[1]
            return (self.dr_revision, self.dr_history_gen, cur_end, len(history),
                    whole, blocks)

    def dr_history_json(self) -> tuple[int, str]:
        """The history as JSON, built once per revision and shared by clients."""
        with self.lock:
            if self._dr_json[0] != self.dr_revision:
                self._dr_json = (self.dr_revision, json.dumps(
                    self.dr_history, separators=(",", ":")))
            return self._dr_json

    def wait_next(self, last_seq: int, timeout: float = 5.0) -> tuple[int, dict]:
        with self.cond:
            self.cond.wait_for(lambda: self.seq != last_seq or self.stop_event.is_set(),
                               timeout=timeout)
            return self.seq, dict(self.frame)

    def _publish(self, frame: dict) -> None:
        """Broadcast a frame, unless it says exactly what the last one said.

        Re-sending an unchanged frame is not merely wasteful, it was visible:
        the loop alternated a fault frame with a live one twice a second and the
        browser rendered that as an unreadable flashing red banner over bars it
        kept clearing.  A status that has not changed is not news, and a silent
        FIFO publishes the same -120 dB frame for as long as the pause lasts.
        """
        with self.cond:
            if self.dr_clients:
                frame = {**frame, "dr": dict(self.dr_state)}
            previous = {k: v for k, v in self.frame.items() if k != "published"}
            if frame == previous:
                return
            self.seq += 1
            # Preserve production time when an SSE thread sends late or a new
            # listener receives an old snapshot. Sending time alone hides that age.
            self.frame = {**frame, "published": int(time.time() * 1000)}
            self.cond.notify_all()

    def _ensure_fifo(self, path: str, create: bool = True) -> tuple[bool, str]:
        """Make sure `path` is a FIFO we can read.

        `create=False` for a producer that owns the special file itself — see
        `MpdSpectrumSource`.  Creating one there does active harm: MPD's `fifo`
        plugin unlinks the FIFO it made when the output is disabled, and if we
        put a fresh one at the same path MPD keeps writing into the old, now
        nameless inode.  Both sides then look healthy and no PCM ever arrives.
        """
        parent = os.path.dirname(path) or "."
        try:
            os.makedirs(parent, exist_ok=True)
            if os.path.exists(path):
                if not stat_is_fifo(path):
                    return False, f"{path} exists and is not a FIFO"
            elif create:
                os.mkfifo(path, 0o600)
            else:
                return False, f"{path} does not exist"
            return True, ""
        except OSError as e:
            return False, str(e)

    def _run(self) -> None:
        """Run one source at a time, following `source = auto` transitions.

        A card can remain open while playback moves CD -> MPD or MPD -> CD.
        The FIFO selected when the SSE first connected is therefore not a
        lifetime choice: unwind that producer cleanly and attach the newly
        active one without making the browser reconnect.

        Attaching can also simply fail for a while, and that must not end the
        card.  Switching DRC mode restarts MPD underneath an open analyzer:
        the FIFO it owns is unlinked and only re-created a second or two later,
        so an attachment landing in that window finds no FIFO to open.  Ending
        the thread there left the browser holding a live SSE connection that
        would never carry another frame — the display froze until the listener
        pressed Stop and Start.  Retry with a backoff instead; only a fault
        nothing can recover from (no numpy, a bad config) ends the thread.
        """
        backoff = 0.0
        while not self.stop_event.is_set():
            again, retryable = self._run_source()
            if again:
                backoff = 0.0
                continue
            if not retryable:
                break
            backoff = min(5.0, backoff * 2 if backoff else 0.5)
            if self.stop_event.wait(backoff):
                break

    def _run_source(self) -> tuple[bool, bool]:
        """Run the currently resolved producer.

        Returns (resolve again now, worth retrying after a pause).  The first is
        a clean hand-over between sources; the second says whether a failure is
        transient — a producer that is restarting — or permanent.
        """
        if not SPECTRUM_ENABLED:
            self._publish({"ok": False, "state": "disabled",
                           "error": "spectrum analyzer disabled in commands.conf",
                           "left": [], "right": [], "bands": [], "vu": {}})
            return False, False
        if not _SPECTRUM_OS_OK:
            self._publish({"ok": False, "state": "unsupported",
                           "error": "MPD FIFO spectrum analyzer needs Linux or FreeBSD",
                           "left": [], "right": [], "bands": [], "vu": {}})
            return False, False
        if SPECTRUM_BITS != 32 or SPECTRUM_CHANNELS < 2:
            self._publish({"ok": False, "state": "bad-config",
                           "error": "only stereo S32_LE FIFO capture is implemented",
                           "left": [], "right": [], "bands": [], "vu": {}})
            return False, False
        try:
            import numpy as np
        except ImportError:
            self._publish({"ok": False, "state": "missing-numpy",
                           "error": "numpy is required for live spectrum analysis",
                           "left": [], "right": [], "bands": [], "vu": {}})
            return False, False

        # Resolved once for this producer attachment. In `auto` mode `_run()`
        # starts another attachment when playback moves between CD and MPD.
        # `rate` travels with the source — CD is 44.1 kHz where MPD's FIFO is
        # 48 kHz, and analysing at the wrong rate mislabels every bin silently.
        source = _spectrum_resolve_source()
        rate = source.rate
        with self.lock:
            self.source_name = source.name

        fd = None
        source_started = False
        terminal_error = False
        switch_source = False
        finish_track = settle_due = None   # the DR log's, once the loop below has them
        # Whether the failure just published is worth another attempt shortly.
        # A producer that is restarting (MPD around a DRC-mode switch) fails to
        # attach for a second or two and then works again.
        retryable = False
        reader_stop: threading.Event | None = None
        reader_thread: threading.Thread | None = None
        try:
            # Order matters, and it is the opposite for the two kinds of
            # producer.  Ours (omdrc-cdin) treats a reader on the FIFO as the
            # signal to start teeing, so the FIFO has to exist and be open
            # before it is told anything.  MPD instead creates the FIFO itself
            # as part of enabling the output, so there it must go first and the
            # analyzer opens whatever MPD put there.
            if not source.owns_fifo:
                ok, err = self._ensure_fifo(source.fifo)
                if not ok:
                    terminal_error = True
                    retryable = True
                    self._publish({"ok": False, "state": "fifo-error", "error": err,
                                   "left": [], "right": [], "bands": [], "vu": {}})
                    return False, retryable
                fd = os.open(source.fifo, os.O_RDONLY | os.O_NONBLOCK)

            ok, err = source.start()
            if not ok:
                terminal_error = True
                retryable = True
                self._publish({"ok": False, "state": "source-error", "error": err,
                               "source": source.name,
                               "left": [], "right": [], "bands": [], "vu": {}})
                return False, retryable
            source_started = True

            if fd is None:
                # Give the producer a moment to create it, then take whatever
                # is there — including a path it has not (re)created, which the
                # identity check in the loop below is what catches.
                deadline = time.monotonic() + 2.0
                while (not stat_is_fifo(source.fifo)
                       and time.monotonic() < deadline
                       and not self.stop_event.is_set()):
                    time.sleep(0.05)
                ok, err = self._ensure_fifo(source.fifo, create=False)
                if not ok:
                    terminal_error = True
                    retryable = True
                    self._publish({"ok": False, "state": "fifo-error",
                                   "error": f"{err} — {source.no_writer_hint()}",
                                   "source": source.name, "source_label": source.label,
                                   "left": [], "right": [], "bands": [], "vu": {}})
                    return False, retryable
                fd = os.open(source.fifo, os.O_RDONLY | os.O_NONBLOCK)

            self._publish({"ok": True, "state": "waiting",
                           "error": "", "left": [], "right": [], "bands": [], "vu": {},
                           "rate": rate, "source": source.name,
                           "source_label": source.label, "mode": self.mode})

            bytes_per_sample = 4
            frame_bytes = bytes_per_sample * SPECTRUM_CHANNELS
            fft_size = SPECTRUM_PRECISION_FFT_SIZE if self.mode == "precision" else SPECTRUM_FFT_SIZE
            need_bytes = fft_size * frame_bytes
            chunk_bytes = max(4096, int(rate / SPECTRUM_REFRESH_HZ) * frame_bytes)
            buf = bytearray()
            interval = 1.0 / SPECTRUM_REFRESH_HZ
            next_at = time.monotonic()
            attached_at = next_at
            last_data_at = 0.0
            # Multi-resolution band analysis: bass keeps the full window for fine
            # frequency resolution, treble uses short windows for snappy transient
            # response (cymbals/drums).  Disabled in precision mode, which wants
            # maximum resolution everywhere for test tones.
            multi_res = self.mode != "precision" and fft_size >= 2048
            tiers = _spectrum_tiers(fft_size, rate, multi_res)
            band_defs = _spectrum_band_defs(SPECTRUM_BANDS, rate / 2.0, SPECTRUM_MIN_FREQ)
            band_tier = _assign_band_tiers(band_defs, tiers, rate)
            # RMS follows conventional VU timing: a 300-ms trailing measurement.
            # Peak remains a fast 50-ms detector and also spans at least one UI
            # frame below so a transient cannot fall between publications.
            rms_window = max(256, int(rate * 0.300))
            peak_window = max(256, int(rate * 0.050))
            history_bytes = max(need_bytes, rms_window * frame_bytes)
            silence_bands = band_defs

            # FIFO ingestion must not wait for numpy/JSON/chart-frame work.  CD
            # input writes this tap O_NONBLOCK by design, so leaving the pipe
            # undrained for even a couple of periods discards PCM from the
            # visualization.  A card-scoped reader thread continuously drains
            # it into a small bounded queue; it is stopped in this method's
            # finally block, so no capture survives a collapsed/closed card.
            pcm_queue: queue.Queue[bytes] = queue.Queue(maxsize=64)
            reader_errors: list[OSError] = []
            reader_drops = [0]
            reader_stop = threading.Event()
            # A non-blocking read on a FIFO says which of two very different
            # things is happening, and the analyzer used to conflate them:
            # EAGAIN means a writer is attached and simply has nothing for us
            # right now (a pause, a gap between tracks), while a zero-length
            # read means there is no writer at all.  The second is a fault —
            # the producer is not connected to this FIFO — and it is worth
            # saying so rather than showing an empty display for ever.
            no_writer_since = 0.0
            # Set on every chunk queued, so the loop below can sleep until PCM
            # arrives instead of polling an empty queue.
            pcm_ready = threading.Event()

            def read_fifo() -> None:
                nonlocal no_writer_since
                while not reader_stop.is_set() and not self.stop_event.is_set():
                    # Sleep in select() until the writer has something.  The old
                    # 2-ms EAGAIN poll cost 500 wake-ups a second for as long as a
                    # card was open, and a paused MPD keeps its write end open, so
                    # that went on through every pause and stop.  The read is
                    # still tried after a timeout: its EAGAIN is what says a
                    # silent writer is attached.
                    try:
                        readable, _, _ = select.select([fd], [], [], 0.25)
                    except (OSError, ValueError) as exc:
                        reader_errors.append(exc if isinstance(exc, OSError)
                                             else OSError(str(exc)))
                        return
                    try:
                        data = os.read(fd, chunk_bytes)
                    except BlockingIOError:
                        no_writer_since = 0.0
                        if readable:
                            # readable yet nothing to read: never spin on it
                            reader_stop.wait(0.01)
                        continue
                    except OSError as exc:
                        reader_errors.append(exc)
                        return
                    if not data:
                        if not no_writer_since:
                            no_writer_since = time.monotonic()
                        reader_stop.wait(0.05)
                        continue
                    no_writer_since = 0.0
                    try:
                        pcm_queue.put_nowait(data)
                    except queue.Full:
                        reader_drops[0] += 1
                        # Keep wall-clock freshness if analysis is ever stalled
                        # for several seconds; normal operation never reaches
                        # this 6+ second cushion.
                        try:
                            pcm_queue.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            pcm_queue.put_nowait(data)
                        except queue.Full:
                            pass
                    pcm_ready.set()

            reader_thread = threading.Thread(
                target=read_fifo, name="spectrum-fifo-reader", daemon=True)
            reader_thread.start()

            # DRC sync: the tap is upstream of the whole chain, so the display
            # is held back by everything between it and the speaker.  With the
            # chain down the model yields zero and nothing is held back, which
            # is why MPD straight to the DAC already looks in sync.
            delay_bytes = 0
            base_delay_s = 0.0
            next_delay_check = 0.0
            # PCM arrives a chunk at a time, so "no data for a moment" is normal
            # and must not be mistaken for the source having stopped.  Only
            # quiet beyond a couple of chunk periods starts draining the display
            # forward; see the read-point calculation below.
            drain_grace_s = 2.0 * chunk_bytes / frame_bytes / rate
            # Peak-hold span: every sample that arrived since the previous frame
            # must reach the bars, or a hi-hat that landed between two frames is
            # never drawn at all.  Tracked here and passed to the band analysis.
            last_frame_at = 0.0
            # A reported fault stands until PCM comes back.  Without this the
            # loop went on publishing display frames underneath the fault,
            # alternating a red banner with live bars twice a second — the
            # flashing, unreadable message a listener sees after switching DRC
            # mode.  One state at a time, and the newer one wins.
            faulted = False
            # Declare silence quickly once the FIFO stops delivering, so the bars
            # and VU meters drop the moment playback stops instead of holding the
            # last window for half a second.  PCM flows continuously
            # during playback and only a real stop/pause halts the writes, so this
            # FFT processing itself can take longer than one display interval.
            # A 150-ms timeout therefore produced false -120 dB frames between
            # valid CD-in periods even though playback was continuous.  Half a
            # second still clears promptly on a real stop without flashing the
            # plots during ordinary processing jitter.
            silence_timeout = 0.5
            # `source = auto` must follow transport hand-offs while the card is
            # already open.  Source activity itself is cached for two seconds,
            # so checking twice a second is cheap and bounds hand-over latency.
            next_source_check = time.monotonic() + 0.5
            next_detach_check = time.monotonic() + 5.0
            dr_epoch_seen = -1
            dr_estimate: RollingEstimate | None = None
            dr_tail = bytearray()
            dr_drops_seen = 0
            dr_song_file = ""
            dr_song_id = ""
            dr_playback_state = ""
            dr_track_start_total = 0
            dr_gap_next_at = 0.0
            dr_gap_marked = False
            dr_published_at = 0.0
            next_dr_song_check = 0.0
            # The track playing (TrackWatch) and the tracks the window spans,
            # for the bar's dividers: {"start", "end", "title", "dr",
            # "complete", "seeks"} in absolute block numbers.
            dr_watch: TrackWatch | None = None
            dr_segments: collections.deque = collections.deque(maxlen=200)
            # A track's own DR is worked out from sub-blocks, in 3-second
            # blocks counted from its first sample (drmeter.SubBlocks).  A
            # track that ran into the next is finished a few seconds later,
            # once the next one's start -- its end -- has settled:
            # [(watch, segment, next watch or None, end frame, when)].
            dr_subs: SubBlocks | None = None
            dr_pending: list = []
            # Where the PCM came back after a gap, in frames, and when: a
            # track starting there starts exactly there.
            dr_resumed = (-1, 0.0)

            def dr_latency() -> int:
                """Frames between MPD's elapsed clock and what has been read,
                calibrated on every track that started after silence."""
                samples = sorted(self.dr_latency)
                return samples[len(samples) // 2] if samples else 0

            def settle(watch: TrackWatch, segment: dict, end: int) -> None:
                """Work out one ended track over [its start, end) and keep it."""
                start = watch.start(dr_latency())
                if start is None:
                    start = dr_subs.subs[0][0] if dr_subs.subs else 0
                exact, seconds = dr_subs.dr_between(
                    start, end, dr_subs.block_for(watch.source_rate))
                result = watch.result(exact, seconds)
                sample = watch.latency_sample()
                if sample is not None:
                    self.dr_latency.append(sample)
                segment.update(dr=round(exact, 2) if exact is not None else None,
                               complete=bool(result and result["complete"]),
                               kept=result is not None)
                if result is not None:
                    _dr_store_track(watch.song, result, method="live")

            def settle_due(force: bool = False) -> None:
                """Finish the pending tracks whose end has had time to settle."""
                if dr_subs is None:
                    return
                now_t = time.monotonic()
                settled = False
                for item in list(dr_pending):
                    watch, segment, after, end, due = item
                    if not force and now_t < due:
                        continue
                    if after is not None and after.start(dr_latency()) is not None:
                        end = after.start(dr_latency())
                    settle(watch, segment, end)
                    dr_pending.remove(item)
                    settled = True
                # what is still needed: the pending tracks, the one playing,
                # and a little before (a start estimate can move back)
                starts = [w.start(dr_latency()) for w, *_ in dr_pending]
                if dr_watch is not None:
                    starts.append(dr_watch.start(dr_latency()))
                known = [f for f in starts if f is not None]
                # never more than three hours (a radio stream's long "track")
                keep = dr_subs.frames - 3 * 3600 * rate
                if known and len(known) == len(starts):
                    keep = max(keep, min(known) - 10 * rate)
                dr_subs.trim(keep)
                if settled:
                    publish_dr()

            def finish_track(after: TrackWatch | None = None, now_end: bool = False) -> None:
                """The track playing has ended: another one started (`after`),
                or the player stopped (`now_end`: it ended where the stream is)."""
                nonlocal dr_watch
                if dr_estimate is None or dr_watch is None:
                    return
                segment = dr_segments[-1] if dr_segments and dr_segments[-1]["end"] is None else {}
                segment["end"] = dr_estimate.total_blocks
                dr_pending.append((dr_watch, segment, after, dr_subs.frames,
                                   time.monotonic() + (0.0 if now_end else 10.0)))
                dr_watch = None
                if now_end:
                    settle_due()

            def start_track(song: dict, now_t: float) -> TrackWatch:
                nonlocal dr_watch
                # Began right after silence (play after stop, or another track
                # picked while paused): its first sample is the first frame
                # that came back, and that calibrates the elapsed clock too.
                exact = None
                frame, at = dr_resumed
                elapsed = song.get("elapsed")
                if (frame >= 0 and now_t - at < 3.0 and isinstance(elapsed, (int, float))
                        and elapsed <= now_t - at + 1.0):
                    exact = frame
                dr_watch = TrackWatch(song, now_t, dr_estimate.total_blocks, start_frame=exact)
                dr_watch.created_frames = dr_subs.frames
                dr_segments.append({
                    "start": dr_estimate.total_blocks, "end": None,
                    "title": song.get("title") or os.path.basename(song.get("file", "")),
                    "dr": None, "complete": None, "kept": None, "seeks": [],
                    "anchor": "exact" if exact is not None else "estimated"})
                return dr_watch

            def reset_dr() -> None:
                nonlocal dr_estimate, dr_track_start_total, dr_gap_next_at, dr_gap_marked
                nonlocal dr_watch, dr_subs, dr_resumed
                if dr_subs is not None:
                    finish_track(now_end=True)
                    settle_due(force=True)
                dr_estimate = RollingEstimate(rate, SPECTRUM_CHANNELS, 5400)
                dr_subs = SubBlocks(rate, SPECTRUM_CHANNELS)
                dr_pending.clear()
                dr_resumed = (-1, 0.0)
                dr_track_start_total = 0
                dr_gap_next_at = 0.0
                dr_gap_marked = False
                dr_watch = None
                dr_segments.clear()
                dr_tail.clear()
                with self.lock:
                    self.dr_state = {"state": "collecting", "dr": None,
                                     "seconds": 0, "track_age_blocks": 0}
                    self._clear_dr_history_locked()

            def publish_dr(throttle: bool = False) -> None:
                # Blocks stay 3 s long (the DR standard); only the display
                # refresh is limited, and a later publish carries every block.
                nonlocal dr_published_at
                if dr_estimate is None:
                    return
                now_dr = time.monotonic()
                if throttle and now_dr - dr_published_at < DR_PUBLISH_SECONDS:
                    return
                dr_published_at = now_dr
                result = dr_estimate.result()
                age = max(0, dr_estimate.total_blocks - dr_track_start_total)
                # The tracks inside the window, the one playing with its DR
                # so far: the bar draws a divider at each start, a dashed one
                # at each seek, and names the track a tapped segment is in.
                oldest = dr_estimate.total_blocks - len(dr_estimate.blocks)
                tracks = [dict(s) for s in dr_segments
                          if s["end"] is None or s["end"] > oldest]
                if tracks and tracks[-1]["end"] is None and dr_watch is not None:
                    start = dr_watch.start(dr_latency())
                    exact, _ = dr_subs.dr_between(
                        start if start is not None else dr_subs.frames - 3600 * rate,
                        dr_subs.frames + 1, dr_subs.block_for(dr_watch.source_rate))
                    tracks[-1]["dr"] = round(exact, 2) if exact is not None else None
                marks = {"total_blocks": dr_estimate.total_blocks, "tracks": tracks,
                         "log": self.dr_log,
                         # MPD's elapsed clock against the PCM read, calibrated
                         "latency_ms": round(dr_latency() * 1000 / rate),
                         "latency_samples": len(self.dr_latency),
                         "frames": dr_subs.frames if dr_subs else 0,
                         "resumed_frame": dr_resumed[0]}
                with self.lock:
                    self.dr_state = ({"state": "ready", **result,
                                      "track_age_blocks": age,
                                      "playback_state": dr_playback_state, **marks} if result else
                                     {"state": "collecting", "dr": None,
                                      "seconds": 0, "track_age_blocks": age,
                                      "playback_state": dr_playback_state, **marks})
                    self.dr_history = dr_estimate.history()
                    self.dr_history_end = dr_estimate.total_blocks
                    self.dr_revision += 1

            def keep_bytes() -> int:
                """History to retain: the FFT window, the hold-back plus a
                reserve, and room for the peak-hold hops.

                The trim runs before the frame section that recomputes the
                delay, so an increase (DRC switched on, a longer filter) finds
                the buffer cut to the old length: the plot waits for as long as
                the increase.  The reserve covers the usual steps, so they take
                effect on the very next frame; a few hundred KB.
                """
                reach = base_delay_s + _DELAY_RESERVE_S
                return (history_bytes + int(reach * rate) * frame_bytes
                        + chunk_bytes * 3)

            def publish_silence() -> None:
                # Emit a level well below any reachable UI floor so the bars,
                # VU bars and needles all bottom out (effectively -inf) when the
                # music stops, independent of where the floor slider sits.
                silent_db = -120.0
                vals = [silent_db] * len(silence_bands)
                self._publish({
                    "ok": True,
                    "state": "running",
                    "error": "",
                    "rate": rate,
                    "source": source.name,
                    "source_label": source.label,
                    "mode": self.mode,
                    "fft_size": fft_size,
                    "drc_delay": round(delay_bytes / frame_bytes / rate, 3),
                    "drc_delay_base": round(base_delay_s, 3),
                    "bands": [
                        {
                            "freq": round(b["freq"], 1),
                            "label": b["label"],
                            "lo": round(b["lo"], 1),
                            "hi": round(b["hi"], 1),
                        }
                        for b in silence_bands
                    ],
                    "left": vals,
                    "right": vals,
                    "vu": {
                        "left_rms": silent_db,
                        "right_rms": silent_db,
                        "left_peak": silent_db,
                        "right_peak": silent_db,
                    },
                })

            while not self.stop_event.is_set():
                dr_on = self.dr_clients > 0 and source.name == "mpd"
                dr_only = dr_on and self.clients == self.dr_clients
                if self.dr_clients and source.name != "mpd":
                    with self.lock:
                        self.dr_state = {"state": "unavailable", "dr": None,
                                         "seconds": 0, "track_age_blocks": 0}
                        if self.dr_history:
                            self._clear_dr_history_locked()
                if dr_on and self.dr_epoch != dr_epoch_seen:
                    dr_epoch_seen = self.dr_epoch
                    dr_song_file = ""
                    dr_song_id = ""
                    next_dr_song_check = 0.0
                    reset_dr()
                # Transfer everything the dedicated reader has drained before
                # computing the next display frame.
                read_any = False
                # Cleared before draining: a chunk queued after the drain sets
                # it again, so the wait below can never sleep through one.
                pcm_ready.clear()
                if reader_errors:
                    terminal_error = True
                    retryable = True
                    self._publish({"ok": False, "state": "read-error",
                                   "error": str(reader_errors[0]),
                                   "left": [], "right": [], "bands": [], "vu": {}})
                    break
                while True:
                    try:
                        data = pcm_queue.get_nowait()
                    except queue.Empty:
                        break
                    at = time.monotonic()
                    gap_since_last_pcm = bool(last_data_at and
                                              at - last_data_at > silence_timeout)
                    first_pcm = not last_data_at
                    if gap_since_last_pcm:
                        # Resuming after a real gap, so the retained history is
                        # the tail of whatever played BEFORE it — and the
                        # hold-back reads exactly that far back.  Without this
                        # the bars come alive the instant Play is pressed,
                        # showing the end of the previous track while the new
                        # one is still working its way down the chain: the
                        # display looks early by the whole delay when in fact it
                        # is late by a whole track.  Drop it.  The correct
                        # display now is silence until real audio has been in
                        # flight for the length of the hold-back, which is also
                        # exactly when the first of it reaches the speakers.
                        buf.clear()
                    read_any = True
                    faulted = False
                    last_data_at = at
                    if not dr_only:
                        buf.extend(data)
                    if dr_on and dr_estimate is not None:
                        if gap_since_last_pcm or first_pcm:
                            # audio (re)starts here: after silence, or the
                            # first this attachment has heard
                            dr_resumed = (dr_subs.frames, at)
                            # MPD says "playing" before the first PCM arrives
                            # (a stream buffers for seconds): a track seen at
                            # its very beginning that has had no audio at all
                            # yet starts here -- not one paused half-way
                            if (dr_watch is not None and dr_watch.exact_start is None
                                    and not dr_watch.seeks
                                    and dr_watch.created_frames == dr_subs.frames
                                    and (dr_watch.first_elapsed or 0.0) < 3.0):
                                dr_watch.exact_start = dr_subs.frames
                                if dr_segments:
                                    dr_segments[-1]["anchor"] = "exact"
                        if gap_since_last_pcm and not dr_gap_marked:
                            dr_estimate.add_gap()
                            dr_tail.clear()
                            publish_dr()
                        dr_gap_marked = False
                        if reader_drops[0] != dr_drops_seen:
                            # Lost PCM invalidates only the unfinished block;
                            # completed history stays across playback gaps.
                            dr_estimate.discard_partial()
                            dr_tail.clear()
                        dr_drops_seen = reader_drops[0]
                        dr_tail.extend(data)
                        usable = len(dr_tail) // frame_bytes * frame_bytes
                        if usable:
                            pcm = np.frombuffer(bytes(dr_tail[:usable]), dtype="<i4")
                            pcm = pcm.reshape(-1, SPECTRUM_CHANNELS)
                            pcm = pcm.astype(np.float32) / 2147483648.0
                            dr_subs.feed(pcm)
                            if dr_estimate.feed(pcm):
                                publish_dr(throttle=True)
                            del dr_tail[:usable]
                if dr_only:
                    buf.clear()
                else:
                    max_keep = keep_bytes()
                    if len(buf) > max_keep:
                        del buf[:len(buf) - max_keep]
                if not read_any:
                    # Wake on the next chunk.  While audio flows the cap keeps
                    # the 25-Hz display cadence.  Once the silence frame is out
                    # (or before any PCM at all) there is nothing to draw, and
                    # a 100-Hz loop through a pause or stop only burned CPU:
                    # check the source, MPD and faults four times a second.
                    quiet = (not last_data_at or time.monotonic() - last_data_at
                             > max(silence_timeout, base_delay_s) + 2 * interval)
                    pcm_ready.wait(0.25 if quiet else 0.03 if dr_only else 0.01)

                now = time.monotonic()
                if dr_on and now >= next_dr_song_check:
                    next_dr_song_check = now + 0.5
                    song = _mpd_now_playing_via_protocol(_resolve_mpd_port())
                    song_file = song.get("file", "")
                    song_id = song.get("songid", "")
                    dr_playback_state = song.get("state", "")
                    if _dr_track_changed(dr_song_file, dr_song_id,
                                         song_file, song_id):
                        # Keep the shared ring intact; each browser decides
                        # whether to start its window at this boundary.
                        ended = dr_watch is not None
                        if ended:
                            finish_track()
                        dr_track_start_total = dr_estimate.mark_track_start()
                        dr_tail.clear()
                        if song_file and dr_playback_state != "stop":
                            following = start_track(song, now)
                            if ended:
                                # the track that ended ends where this one starts
                                dr_pending[-1] = dr_pending[-1][:2] + (following,) + dr_pending[-1][3:]
                        publish_dr()
                    if dr_playback_state == "stop":
                        # The end of the queue, or Stop: the last track is
                        # over even though no other one followed it.
                        if dr_watch is not None:
                            finish_track(now_end=True)
                    elif song_file and dr_watch is None:
                        start_track(song, now)
                    elif dr_watch is not None and dr_watch.observe(
                            song, now, dr_estimate.total_blocks):
                        # A seek inside the track: its DR still counts as an
                        # estimate, but it can no longer be a whole hearing.
                        dr_segments[-1]["seeks"].append(dr_estimate.total_blocks)
                        publish_dr()
                    if dr_watch is not None and dr_playback_state == "play":
                        dr_watch.estimate_start(dr_subs.frames, song.get("elapsed"), rate)
                    if dr_pending:
                        settle_due()
                    if song_file:
                        dr_song_file = song_file
                        dr_song_id = song_id
                    if dr_playback_state in ("pause", "stop"):
                        # One empty slot per pause or stop, not one per 3 s:
                        # a long stop must not push the history out of the window.
                        if not dr_gap_next_at:
                            dr_gap_next_at = now
                            dr_estimate.add_gap()
                            dr_tail.clear()
                            publish_dr()
                            dr_gap_marked = True
                    else:
                        dr_gap_next_at = 0.0
                if now >= next_source_check:
                    next_source_check = now + 0.5
                    if (SPECTRUM_SOURCE == "auto"
                            and _spectrum_resolve_source().name != source.name):
                        switch_source = True
                        break
                    # The FIFO can be replaced under an open descriptor: MPD's
                    # `fifo` plugin unlinks and re-creates it around a disable /
                    # enable cycle, and once the path points at a new inode the
                    # one we hold is written by nobody.  Nothing ever reports
                    # that — the reads just stop — so compare identities and
                    # re-attach rather than sit on "waiting" for ever.
                    if not _same_file(fd, source.fifo):
                        switch_source = True
                        break
                    if now >= next_detach_check:
                        next_detach_check = now + 5.0
                        if source.detached():
                            switch_source = True
                            break
                    # Nothing has arrived while the producer says it is playing,
                    # for long enough that it is not a hand-over or a gap
                    # between tracks.  Nothing downstream can fix that, so say
                    # what is wrong instead of leaving the card on "waiting".
                    # `stalled_for` gates both tests, including the one the
                    # reader thread raises.  A FIFO can report "no writer" in
                    # the gaps between periods while PCM is plainly arriving —
                    # omdrc-cdin opens its write end only when it has audio to
                    # tee — and calling that a fault while the bars are moving
                    # is how the red banner came to flash over live music.
                    stalled_for = now - max(last_data_at, attached_at)
                    if stalled_for > 3.0 and source.expects_data() and (
                            (no_writer_since and now - no_writer_since > 3.0)
                            or stalled_for > 5.0):
                        faulted = True
                        self._publish({
                            "ok": False, "state": "no-writer",
                            "error": source.no_writer_hint(),
                            "rate": rate, "source": source.name,
                            "source_label": source.label, "mode": self.mode,
                            "left": [], "right": [], "bands": [], "vu": {}})
                        continue
                if dr_only:
                    # No Spectrum or Levels listener: keep only the rolling
                    # block statistics. Do no FFT, VU windowing, delay model,
                    # or 25-Hz visualization frames for the DR toggle alone.
                    self._publish({"ok": True, "state": "running", "error": "",
                                   "rate": rate, "source": source.name,
                                   "source_label": source.label,
                                   "left": [], "right": [], "bands": [], "vu": {}})
                    continue
                if now < next_at:
                    continue
                next_at = now + interval
                if faulted:
                    last_frame_at = now
                    continue
                # The chain under an open card is not fixed: virtual_oss restarts
                # at every rate change and a preset switch reloads BruteFIR with a
                # different filter.  The heavy part (reading the FIR to find its
                # peak) is cached, so re-deriving on a slow cadence costs nothing.
                if now >= next_delay_check:
                    base_delay_s = _drc_display_delay_seconds()
                    next_delay_check = now + 2.0
                delay_bytes = int(round(base_delay_s * rate)) * frame_bytes
                # Audio to account for since the previous frame.  Clamped to two
                # intervals so a scheduling hiccup cannot turn one frame into a
                # long FFT sweep; the hop count is bounded again in the analysis.
                span_frames = (int(min(now - last_frame_at, 2.0 * interval) * rate)
                               if last_frame_at else 0)
                last_frame_at = now
                # Anchor the read point to the CLOCK, not to the end of the
                # buffer.  Holding back a fixed byte count only tracks the
                # audible signal while PCM keeps arriving; once the source stops
                # the buffer stops growing, so a byte-anchored window freezes and
                # the plots outlive the sound by the whole delay.  The chain
                # downstream keeps playing out in real time, and so must the
                # display: let the read point drain forward at one second per
                # second until the buffered tail is genuinely finished.
                quiet_s = max(0.0, (now - last_data_at) - drain_grace_s) if last_data_at else 0.0
                drain_bytes = min(delay_bytes, int(quiet_s * rate) * frame_bytes)
                if last_data_at and now - last_data_at > max(silence_timeout, base_delay_s):
                    publish_silence()
                    continue
                end = len(buf) - delay_bytes + drain_bytes
                if end < need_bytes:
                    # Not enough audio behind the read point yet.  Once PCM has
                    # been seen this is the hold-back filling after a start or a
                    # resume, and the honest display is silence — the music has
                    # not reached the speakers either.  Only a source that has
                    # never delivered anything is "waiting".
                    if last_data_at:
                        publish_silence()
                    else:
                        self._publish({"ok": True, "state": "waiting",
                                       "error": "", "left": [], "right": [], "bands": [], "vu": {},
                                       "rate": rate, "source": source.name,
                                       "source_label": source.label,
                                       "mode": self.mode, "fft_size": fft_size})
                    continue

                # The window ENDS on the sample that is audible now, so the
                # peak-hold hops step back from the audible instant rather than
                # from the newest byte the tap has handed over.
                raw = bytes(buf[end - need_bytes:end])
                pcm = np.frombuffer(raw, dtype="<i4").reshape(-1, SPECTRUM_CHANNELS)
                left = pcm[:, 0].astype(np.float32) / 2147483648.0
                right = pcm[:, 1].astype(np.float32) / 2147483648.0
                # Skip the FFT entirely while nobody actually wants bands — a
                # VU-only listener (the Levels meters) needs only the RMS/peak
                # slice below, computed straight off the raw PCM with no
                # rfft() at all.  `band_clients` is read unlocked: it is a
                # soft real-time UI toggle like `self.mode` above, and being
                # one frame (40ms) late to notice a join/leave is harmless.
                if self.band_clients > 0:
                    bands = band_defs
                    l_bins = _spectrum_multi_bins(
                        left, band_defs, band_tier, tiers, span_frames)
                    r_bins = _spectrum_multi_bins(
                        right, band_defs, band_tier, tiers, span_frames)
                else:
                    bands = []
                    l_bins = []
                    r_bins = []
                # RMS gets its own 300-ms history even when the FFT is shorter
                # (notably 192 kHz music mode).  During the first 300 ms after a
                # start it uses all history available rather than delaying the
                # display merely to fill the averaging window.
                rms_bytes = rms_window * frame_bytes
                rms_raw = bytes(buf[max(0, end - rms_bytes):end])
                rms_pcm = np.frombuffer(rms_raw, dtype="<i4").reshape(
                    -1, SPECTRUM_CHANNELS)
                l_rms, _ = _spectrum_level_db(
                    rms_pcm[:, 0].astype(np.float32) / 2147483648.0)
                r_rms, _ = _spectrum_level_db(
                    rms_pcm[:, 1].astype(np.float32) / 2147483648.0)

                # Peak covers the frame interval too, for the same reason the
                # bands hop: a transient inside it must not fall between two
                # meter updates.
                peak_frames = min(len(left), max(peak_window, span_frames))
                _, l_peak = _spectrum_level_db(left[-peak_frames:])
                _, r_peak = _spectrum_level_db(right[-peak_frames:])
                # Only the Now page's meter stream opts into clipping checks.
                # A balance-only, DR-only, or unrelated spectrum listener does
                # not scan PCM, even though they share this analyzer thread.
                meters_active = self.clip_clients > 0
                l_clip = _spectrum_clip_if_suspect(
                    pcm[-peak_frames:, 0], l_peak, meters_active)
                r_clip = _spectrum_clip_if_suspect(
                    pcm[-peak_frames:, 1], r_peak, meters_active)
                self._publish({
                    "ok": True,
                    "state": "running",
                    "error": "",
                    "rate": rate,
                    "source": source.name,
                    "source_label": source.label,
                    "mode": self.mode,
                    "fft_size": fft_size,
                    "drc_delay": round(delay_bytes / frame_bytes / rate, 3),
                    "drc_delay_base": round(base_delay_s, 3),
                    "bands": [
                        {
                            "freq": round(b["freq"], 1),
                            "label": b["label"],
                            "lo": round(b["lo"], 1),
                            "hi": round(b["hi"], 1),
                        }
                        for b in bands
                    ],
                    "left": [round(v, 1) for v in l_bins],
                    "right": [round(v, 1) for v in r_bins],
                    "vu": {
                        "left_rms": round(l_rms, 1),
                        "right_rms": round(r_rms, 1),
                        "left_peak": round(l_peak, 1),
                        "right_peak": round(r_peak, 1),
                        "left_clip": l_clip,
                        "right_clip": r_clip,
                    },
                })
        finally:
            if finish_track is not None:
                # Whatever ends the attachment, a track heard long enough is
                # still worth its row.
                try:
                    finish_track(now_end=True)
                    settle_due(force=True)
                except Exception:                       # noqa: BLE001
                    pass
            if reader_stop is not None:
                reader_stop.set()
            if reader_thread is not None:
                reader_thread.join(timeout=1.0)
            if source_started:
                source.stop()
            # Closing the read end is itself the stop signal for a bridge that
            # tees on reader presence: its next write gets EPIPE and it goes
            # back to waiting.  Order matters — stop() first, so a source with
            # an explicit writer is not left writing into a closing FIFO.
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if not terminal_error and not switch_source:
                self._publish({"ok": False, "state": "idle", "error": "not streaming",
                               "left": [], "right": [], "bands": [], "vu": {}})
        if self.stop_event.is_set():
            return False, False
        return switch_source, retryable


def stat_is_fifo(path: str) -> bool:
    import stat
    try:
        return stat.S_ISFIFO(os.stat(path).st_mode)
    except OSError:
        return False


def _same_file(fd: int, path: str) -> bool:
    """Is the open descriptor still the file this path names?

    False once the path has been unlinked and re-created — the descriptor stays
    perfectly valid and perfectly useless, because the new writers open the new
    inode.  Errors count as "still the same": a transient stat failure is not a
    reason to tear an attachment down.
    """
    try:
        held, named = os.fstat(fd), os.stat(path)
    except OSError:
        return True
    return (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)


_SPECTRUM = SpectrumAnalyzer()


def _ps_arg_lines() -> list[str]:
    """Every process's command line, from a snapshot at most
    _PROCESS_SNAPSHOT_TTL old (see _process_running)."""
    at, lines = _PS_ARGS_CACHE
    if lines is not None and time.monotonic() - at < _PROCESS_SNAPSHOT_TTL:
        return list(lines)
    for cmd in (["ps", "axo", "args"], ["ps", "ax", "-o", "args="]):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            lines = [
                line.strip() for line in r.stdout.splitlines()
                if line.strip() and line.strip().lower() != "args"
            ]
            _PS_ARGS_CACHE[:] = [time.monotonic(), lines]
            return list(lines)
    return []


def _virtual_oss_args() -> list[str] | None:
    """argv of the running virtual_oss, or None when it is not up.

    drc.sh starts it under `sudo -n`, so the command line appears twice — once
    wrapped and once bare.  Strip the wrapper (and any of its own options) so
    either line yields the same argv.
    """
    for line in _ps_arg_lines():
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        while parts and os.path.basename(parts[0]) == "sudo":
            parts = parts[1:]
            while parts and parts[0].startswith("-"):
                parts = parts[1:]
        if parts and os.path.basename(parts[0]) == "virtual_oss":
            return parts
    return None


def _pcm_bridge_args() -> list[str] | None:
    """argv of the experimental FreeBSD bridge, if it is running."""
    for line in _ps_arg_lines():
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        while parts and os.path.basename(parts[0]) == "sudo":
            parts = parts[1:]
            while parts and parts[0].startswith("-"):
                parts = parts[1:]
        if parts and os.path.basename(parts[0]) == "omdrc-pcm-bridge":
            return parts
    return None


def _argv_option(args: list[str], flag: str) -> str | None:
    """The value following `flag` in an argv list, or None."""
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
    return None


def _virtual_oss_rate() -> int | None:
    args = _virtual_oss_args()
    if not args:
        return None
    value = _argv_option(args, "-r")
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _pcm_bridge_rate() -> int | None:
    args = _pcm_bridge_args()
    if not args:
        return None
    value = _argv_option(args, "--rate")
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _alsa_hw_params() -> dict | None:
    """hw_params of the first active ALSA playback stream (Linux only).

    Reflects exactly what the DAC is being fed right now: format (bit depth),
    rate, channels, and the period/buffer sizes.  Returns None when no stream
    is open.
    """
    for path in sorted(glob.glob("/proc/asound/card*/pcm*p/sub*/hw_params")):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        if content.strip() in ("", "closed"):
            continue
        fields: dict[str, str] = {}
        for line in content.splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                fields[k.strip()] = v.strip()
        rate = None
        m = re.match(r'(\d+)', fields.get("rate", ""))
        if m:
            rate = int(m.group(1))
        # card/device id from the path: /proc/asound/card0/pcm0p/sub0/hw_params
        cm = re.search(r'card(\d+)/pcm(\d+)', path)
        return {
            "card": int(cm.group(1)) if cm else None,
            "device": int(cm.group(2)) if cm else None,
            "format": fields.get("format"),
            "rate": rate,
            "channels": int(fields["channels"]) if fields.get("channels", "").isdigit() else None,
            "period_size": int(fields["period_size"]) if fields.get("period_size", "").isdigit() else None,
            "buffer_size": int(fields["buffer_size"]) if fields.get("buffer_size", "").isdigit() else None,
        }
    return None


def _alsa_rate() -> int | None:
    """Rate of the first active ALSA playback stream (Linux only)."""
    hw = _alsa_hw_params()
    return hw["rate"] if hw else None


def _brutefir_rate() -> int | None:
    for line in _ps_arg_lines():
        if "brutefir" not in line:
            continue
        m = re.search(r'brutefir-(\d+)[^ /]*\.conf', line)
        if m:
            return int(m.group(1))
    return None


def _rate_status(mpd_rate: int | None, virtual_rate: int | None, brutefir_rate: int | None) -> dict:
    rates = [r for r in (virtual_rate, brutefir_rate) if r]
    if not mpd_rate or not rates:
        return {"kind": "unknown", "text": "sample-rate comparison unavailable"}
    if all(mpd_rate == r for r in rates):
        return {"kind": "match", "text": "SAMPLE RATE MATCH"}
    return {"kind": "mismatch", "text": "RESAMPLING"}


def _path_status(rate_status: dict, brutefir_running: bool) -> dict:
    """Plain-language verdict on the audio path, for the bit-perfect hint.

    Honest framing: only the DRC-off + rates-matched case is truly
    bit-transparent.  With DRC engaged the signal is intentionally modified,
    but still at native rate in 64-bit float with no resampling stage.
    """
    kind = rate_status.get("kind")
    if kind == "mismatch":
        return {
            "kind": "mismatch",
            "text": "Resampling active",
            "detail": "Sample-rate conversion is in the chain — the stream is not bit-transparent.",
        }
    if kind == "match":
        if brutefir_running:
            return {
                "kind": "drc",
                "text": "Full-resolution DRC · no resampling",
                "detail": "BruteFIR applies room correction at the native rate in 64-bit float. "
                          "No sample-rate conversion and no lossy stage between MPD and the DAC.",
            }
        return {
            "kind": "match",
            "text": "Bit-perfect passthrough",
            "detail": "DRC is off and every stage runs at the same rate — samples reach the DAC unaltered.",
        }
    return {"kind": "unknown", "text": "Path status unavailable", "detail": ""}


def _pcm_bridge_path_status(source_rate: int | None, bridge_rate: int,
                            brutefir_rate: int | None) -> tuple[dict, dict]:
    """Distinguish MPD's fixed-rate conversion from a broken bridge chain."""
    if brutefir_rate != bridge_rate:
        return ({"kind": "mismatch", "text": "Bridge/BruteFIR rate mismatch"},
                {"kind": "mismatch", "text": "Audio chain rate mismatch",
                 "detail": "The bridge and BruteFIR must use the same sample rate."})
    if source_rate and source_rate != bridge_rate:
        return ({"kind": "resampled", "text": f"MPD converts {source_rate} → {bridge_rate} Hz"},
                {"kind": "resampled", "text": f"MPD resampling to {bridge_rate / 1000:g} kHz",
                 "detail": "MPD converts the source before the S32 PCM bridge. "
                           "The source stream is not bit-transparent."})
    return ({"kind": "match", "text": f"{bridge_rate / 1000:g} kHz chain rate match"},
            {"kind": "unknown", "text": f"{bridge_rate / 1000:g} kHz PCM bridge path",
             "detail": "The bridge does not change PCM samples. BruteFIR gain, "
                       "format conversion and DAC output still determine end-to-end transparency."})


# ── BruteFIR filter (FIR coefficient) inspection ───────────────────────────────

# numpy dtype for each BruteFIR coeff `format:` string.
_RAW_DTYPES: dict[str, str] = {
    "FLOAT64_LE": "<f8", "FLOAT64_BE": ">f8",
    "FLOAT_LE":   "<f4", "FLOAT_BE":   ">f4",
    "FLOAT32_LE": "<f4", "FLOAT32_BE": ">f4",
    "S32_LE": "<i4", "S32_BE": ">i4",
    "S16_LE": "<i2", "S16_BE": ">i2",
}

# Match scripts/headroom_calc.py and the publication audit: the live page adds
# one dB above the worst-case gain found across the three bounds below, then
# rounds the required BruteFIR attenuation upward to one decimal place.
_HEADROOM_SAFETY_MARGIN_DB = 1.0

# The fabricated stress master headroom_calc.py convolves against each filter
# (see scripts/gen-stress-master-wav.py's docstring for what it is and why a
# real, full-scale, low-crest program signal is the only thing that bounds a
# filter's excess-phase overshoot on real music -- magnitude-only tests miss
# it entirely). Same production location core-drc.cmake installs
# headroom_calc.py itself to; falls back to the dev checkout's scripts/.
_STRESS_WAV_NAME = "stress-master-48000-mono.wav"
_STRESS_WAV_PATH = Path(os.environ.get("PREFIX", "/usr/local")) / "libexec/omdrc/scripts" / _STRESS_WAV_NAME
if not _STRESS_WAV_PATH.is_file():
    _STRESS_WAV_PATH = Path(__file__).resolve().parents[2] / "scripts" / _STRESS_WAV_NAME

_stress_wav_cache: dict | None = None
_stress_resample_cache: dict[int, "object"] = {}


def _load_stress_wav_native():
    """Load the fabricated stress master once as (float64 samples, rate)."""
    global _stress_wav_cache
    if _stress_wav_cache is None:
        import wave as wave_lib
        import numpy as np
        if not _STRESS_WAV_PATH.is_file():
            _stress_wav_cache = False
        else:
            with wave_lib.open(str(_STRESS_WAV_PATH), "rb") as w:
                rate = w.getframerate()
                width = w.getsampwidth()
                raw = w.readframes(w.getnframes())
            if width == 3:
                b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
                padded = np.zeros((b.shape[0], 4), dtype=np.uint8)
                padded[:, :3] = b
                padded[:, 3] = np.where(b[:, 2] >= 0x80, 0xFF, 0x00)
                samples = padded.view("<i4").astype(np.float64).ravel() / (2 ** 23)
            elif width == 2:
                samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / (2 ** 15)
            else:
                samples = np.frombuffer(raw, dtype="<i4").astype(np.float64) / (2 ** 31)
            _stress_wav_cache = (samples, rate)
    return _stress_wav_cache or None


def _stress_wav_at_rate(rate: int):
    """The stress master resampled (band-limited FFT resample) to `rate`,
    cached across requests -- see headroom_calc.py's resample_fft."""
    import numpy as np
    if rate not in _stress_resample_cache:
        native = _load_stress_wav_native()
        if native is None:
            _stress_resample_cache[rate] = None
        else:
            samples, native_rate = native
            if native_rate == rate:
                _stress_resample_cache[rate] = samples
            else:
                new_len = int(round(len(samples) * rate / native_rate))
                spec = np.fft.rfft(samples)
                new_bins = new_len // 2 + 1
                if new_bins <= spec.size:
                    new_spec = spec[:new_bins]
                else:
                    new_spec = np.zeros(new_bins, dtype=complex)
                    new_spec[:spec.size] = spec
                resampled = np.fft.irfft(new_spec, new_len) * (new_len / len(samples))
                _stress_resample_cache[rate] = resampled
    return _stress_resample_cache[rate]


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _canonical_hash(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _bundle_identity(manifest: dict) -> dict:
    """Reconstruct the content identity used by scripts/deploy_filter.py."""
    if manifest.get("schema") != 2:
        raise ValueError(f"unsupported bundle schema {manifest.get('schema')!r}")
    return {
        "schema": manifest["schema"],
        "geometry": manifest["geometry"],
        "variant": manifest["variant"],
        "design_id": manifest.get("design_id", manifest["variant"]),
        "description": manifest["description"],
        "source_provenance_sha256": _canonical_hash(manifest["source"]),
        "source_artifacts": {
            role: item["sha256"]
            for role, item in manifest["source"]["artifacts"].items()
        },
        "runtime": {
            rate: {
                "config": item["config"],
                "config_sha256": item["config_sha256"],
                "format": item["format"],
                "attenuation_db": item["attenuation_db"],
                "channels": {
                    channel: data["sha256"]
                    for channel, data in item["channels"].items()
                },
            }
            for rate, item in manifest["runtime"]["rates"].items()
        },
        "analysis_sha256": manifest["analysis"]["sha256"],
    }


def _bundle_roots(coeffs: list[dict]) -> list[str]:
    """Candidate geometry roots, derived only from the active coeff paths."""
    paths = [os.path.realpath(item["filename"]) for item in coeffs]
    if not paths:
        return []
    try:
        current = os.path.commonpath(paths)
    except ValueError:
        return []
    if not os.path.isdir(current):
        current = os.path.dirname(current)
    roots = []
    for _ in range(5):
        if os.path.isdir(os.path.join(current, "provenance")):
            roots.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return roots


def _safe_bundle_path(root: str, relative: str) -> str:
    if os.path.isabs(relative):
        raise ValueError(f"bundle path is absolute: {relative}")
    root_real = os.path.realpath(root)
    result = os.path.realpath(os.path.join(root_real, relative))
    if os.path.commonpath((root_real, result)) != root_real:
        raise ValueError(f"bundle path escapes geometry root: {relative}")
    return result


def _verified_filter_bundle(parsed: dict) -> tuple[dict | None, dict]:
    """Match audited graph data to the exact coefficient bytes in use.

    Room measurements are returned only when a single manifest matches the
    active L/R paths, hashes, formats, rate and attenuations.
    """
    coeffs = parsed.get("coeffs") or []
    rate = parsed.get("rate")
    active: dict[str, dict] = {}
    for coeff in coeffs:
        name = _coeff_channel(coeff).lower()
        channel = "left" if name == "left" else "right" if name == "right" else ""
        if not channel or channel in active:
            continue
        active[channel] = {
            "path": os.path.realpath(coeff["filename"]),
            "sha256": _sha256_file(coeff["filename"]),
            "format": coeff["format"].upper(),
            "attenuation_db": float(coeff["attenuation"]),
        }
    if set(active) != {"left", "right"}:
        return None, {"status": "mismatch", "message": "active config has no unique L/R coefficient pair"}

    failures: list[str] = []
    matches: list[tuple[dict, dict, str]] = []
    for root in _bundle_roots(coeffs):
        for manifest_path in sorted(glob.glob(os.path.join(root, "provenance", "*.json"))):
            if manifest_path.endswith(".source.json"):
                continue
            try:
                with open(manifest_path, encoding="utf-8") as stream:
                    manifest = json.load(stream)
                if not manifest.get("bundle_id") or manifest.get("schema") != 2:
                    continue
                if manifest.get("verification", {}).get("status") != "verified":
                    raise ValueError("manifest status is not verified")
                if _canonical_hash(_bundle_identity(manifest)) != manifest["bundle_id"]:
                    raise ValueError("bundle ID does not match manifest content")
                runtime = manifest["runtime"]["rates"][str(rate)]
                for channel in ("left", "right"):
                    expected = runtime["channels"][channel]
                    relative = os.path.relpath(active[channel]["path"], os.path.realpath(root))
                    if relative != expected["path"]:
                        raise ValueError(f"{channel} active path differs")
                    if active[channel]["sha256"] != expected["sha256"]:
                        raise ValueError(f"{channel} active SHA-256 differs")
                    if active[channel]["format"] != runtime["format"].upper():
                        raise ValueError(f"{channel} active format differs")
                    if abs(active[channel]["attenuation_db"] - float(runtime["attenuation_db"])) > 1e-9:
                        raise ValueError(f"{channel} active attenuation differs")
                analysis_path = _safe_bundle_path(root, manifest["analysis"]["path"])
                if _sha256_file(analysis_path) != manifest["analysis"]["sha256"]:
                    raise ValueError("analysis SHA-256 differs")
                with open(analysis_path, encoding="utf-8") as stream:
                    analysis = json.load(stream)
                if analysis.get("schema") != 2:
                    raise ValueError(f"unsupported analysis schema {analysis.get('schema')!r}")
                if (analysis.get("geometry") != manifest["geometry"] or
                        analysis.get("variant") != manifest["variant"] or
                        analysis.get("design_id", analysis.get("variant")) !=
                        manifest.get("design_id", manifest["variant"])):
                    raise ValueError("analysis identity differs")
                if ("description" in manifest and
                        analysis.get("description") != manifest["description"]):
                    raise ValueError("analysis description differs")
                inputs = analysis.get("inputs", {})
                for role, expected in manifest["source"]["artifacts"].items():
                    if inputs.get(role) != expected["sha256"]:
                        raise ValueError(f"analysis input hash differs for {role}")
                matches.append((manifest, analysis, manifest_path))
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
                failures.append(f"{os.path.basename(manifest_path)}: {error}")

    if len(matches) != 1:
        if len(matches) > 1:
            message = "more than one provenance manifest matches the active coefficient pair"
        elif failures:
            message = "; ".join(failures[:3])
        else:
            message = "no provenance manifest matches the active coefficient hashes"
        return None, {
            "status": "mismatch",
            "message": message,
            "active_hashes": {channel: item["sha256"] for channel, item in active.items()},
        }

    manifest, analysis, manifest_path = matches[0]
    # The stored traces are released exactly as deployed.  Nothing is scaled,
    # offset or resampled on the way to the browser: the numbers the page draws
    # are the ones REW exported.
    return {
        "manifest": manifest,
        "analysis": analysis,
        "manifest_file": os.path.basename(manifest_path),
        "active": active,
    }, {
        "status": manifest["verification"]["status"],
        "message": (
            ("Active L/R bytes and config match the WAV-only manifest; "
             if not manifest.get("response_available", True) else
             "Active L/R bytes, config and graph dependencies match the manifest; ")
            + f"bundle {manifest['bundle_id'][:16]}"),
        "bundle_id": manifest["bundle_id"],
        "active_hashes": {channel: item["sha256"] for channel, item in active.items()},
    }


def _active_brutefir_process() -> dict | None:
    """Command line and config path of the running BruteFIR process.

    Match the real brutefir process by argv[0] (handling a sudo prefix) rather
    than any command line that merely mentions "brutefir" — otherwise an editor
    open on a brutefir*.conf, or a grep, would be mistaken for the engine."""
    for line in _ps_arg_lines():
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        if not parts:
            continue
        if os.path.basename(parts[0]) == "sudo" and len(parts) > 1:
            parts = parts[1:]
        if os.path.basename(parts[0]) != "brutefir":
            continue
        for p in parts[1:]:
            if p.endswith(".conf"):
                return {"command_line": line, "argv": parts, "config": p}
    return None


def _active_brutefir_conf() -> str | None:
    """Path of the .conf the running BruteFIR was started with."""
    process = _active_brutefir_process()
    return process["config"] if process else None


def _design_selector_from_conf(path: str) -> tuple[int | None, str]:
    """Return the rate and selector encoded by a BruteFIR config basename."""
    match = re.fullmatch(r"brutefir-(\d+)(.*)\.conf", os.path.basename(path))
    if not match:
        return None, "unknown"
    return int(match.group(1)), match.group(2) or "default"


def _parse_brutefir_conf(path: str) -> dict:
    """Extract sampling_rate and coeff (filename/format/attenuation) blocks."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    m = re.search(r'sampling_rate:\s*(\d+)', text)
    rate = int(m.group(1)) if m else None
    coeffs = []
    for cm in re.finditer(r'coeff\s+"([^"]+)"\s*\{([^}]*)\}', text):
        label, body = cm.group(1), cm.group(2)
        fn  = re.search(r'filename:\s*"([^"]+)"', body)
        fmt = re.search(r'format:\s*"([^"]+)"', body)
        att = re.search(r'attenuation:\s*([-\d.]+)', body)
        if not fn:
            continue
        coeffs.append({
            "label":       label,
            "filename":    fn.group(1),
            "format":      fmt.group(1) if fmt else "FLOAT64_LE",
            "attenuation": float(att.group(1)) if att else 0.0,
        })
    return {"rate": rate, "coeffs": coeffs}


def _raw_filter_headroom(filename: str, fmt: str, rate: int | None = None,
                         margin_db: float = _HEADROOM_SAFETY_MARGIN_DB) -> dict:
    """Calculate clipping-safe attenuation directly from one active RAW FIR.

    The calculation deliberately does not trust provenance metadata: it reads
    the bytes named by the running config and finds three bounds on its gain
    (see scripts/headroom_calc.py's module docstring for why all three exist):

    * peak_gain_db -- steady-state FFT peak |H(f)|, tight only for a sine;
    * step_peak_db -- |cumsum(h)|max, a transient bound magnitude tests miss;
    * music_conv_db -- real convolution against the fabricated stress master,
      the only bound that has been shown (2026-09-15 incident) to catch the
      filter's excess-phase overshoot on real program material.

    "safe_attenuation_db" is the worst of the three plus the safety margin,
    rounded upward to the one-decimal precision used by our configs.
    l1_max_db (sum|h[n]|) is reported alongside for comparison only -- the
    theoretical ceiling for ANY bounded input, never folded into the target
    (needlessly conservative -- see headroom_calc.py).
    """
    import numpy as np

    dtype_name = _RAW_DTYPES.get(fmt.upper())
    if not dtype_name:
        raise ValueError(f"unsupported BruteFIR coefficient format: {fmt}")
    samples = np.fromfile(filename, dtype=dtype_name)
    if samples.size == 0:
        raise ValueError(f"empty filter: {filename}")
    dtype = np.dtype(dtype_name)
    if np.issubdtype(dtype, np.integer):
        samples = samples.astype(np.float64) / (2 ** (dtype.itemsize * 8 - 1))
    else:
        samples = samples.astype(np.float64)
    if not np.all(np.isfinite(samples)):
        raise ValueError(f"filter contains non-finite coefficients: {filename}")

    fft_size = 1 << (max(1, int(samples.size)) - 1).bit_length()
    peak_linear = float(np.max(np.abs(np.fft.rfft(samples, n=fft_size))))
    peak_db = 20.0 * math.log10(peak_linear) if peak_linear > 0.0 else None

    step_linear = float(np.max(np.abs(np.cumsum(samples))))
    step_db = 20.0 * math.log10(step_linear) if step_linear > 0.0 else None

    l1_linear = float(np.sum(np.abs(samples)))
    l1_db = 20.0 * math.log10(l1_linear) if l1_linear > 0.0 else None

    music_db = None
    if rate is not None:
        stress = _stress_wav_at_rate(int(rate))
        if stress is not None:
            n_fft = 1 << (int(samples.size) + len(stress) - 1 - 1).bit_length()
            out = np.fft.irfft(np.fft.rfft(samples, n=n_fft) *
                                np.fft.rfft(stress, n=n_fft), n=n_fft)
            music_linear = float(np.max(np.abs(out)))
            music_db = 20.0 * math.log10(music_linear) if music_linear > 0.0 else None

    worst_db = max((v for v in (peak_db, step_db, music_db) if v is not None), default=None)
    required = 0.0 if worst_db is None else max(
        0.0, math.ceil((worst_db + margin_db) * 10.0) / 10.0)
    return {
        "taps": int(samples.size),
        "peak_gain_db": round(peak_db, 6) if peak_db is not None else None,
        "step_peak_db": round(step_db, 6) if step_db is not None else None,
        "music_conv_db": round(music_db, 6) if music_db is not None else None,
        "l1_max_db": round(l1_db, 6) if l1_db is not None else None,
        "safety_margin_db": float(margin_db),
        "safe_attenuation_db": round(required, 1),
    }


# How far back to search /tmp/brutefir.out for the last "peak: ..." line.
# BruteFIR only emits one when the running per-output peak-hold (bfrun.c's
# icomm->overflow[n].largest) sets a new session-high -- it never resets on
# its own, so the line can be old.  Between records, `show_progress: true`
# (see brutefir_defaults*.conf) fills the same file with one "rti: ..." line
# per second, so a plain tail of the last few KB can miss the peak line for
# hours.  2 MB covers roughly a day of that filler without reading a log that
# may have been growing since the box last rebooted.
_BRUTEFIR_PEAK_TAIL_BYTES = 2 * 1024 * 1024
_BRUTEFIR_PEAK_ENTRY = re.compile(r'(\d+)/(\d+)/(-Inf|[+-]?\d+\.\d+)')
_BRUTEFIR_PEAK_RESET_MARK: tuple[int, int, int] | None = None


def _brutefir_last_peak_line(path: str = "/tmp/brutefir.out") -> str | None:
    """The most recent "peak: ..." line BruteFIR has ever printed to `path`
    since it last started, or None if it has not printed one yet."""
    try:
        stat = os.stat(path)
        size = stat.st_size
    except OSError:
        return None
    start = max(0, size - _BRUTEFIR_PEAK_TAIL_BYTES)
    if path == "/tmp/brutefir.out" and _BRUTEFIR_PEAK_RESET_MARK:
        device, inode, offset = _BRUTEFIR_PEAK_RESET_MARK
        if (device, inode) == (stat.st_dev, stat.st_ino) and offset <= size:
            start = max(start, offset)
    try:
        with open(path, "rb") as stream:
            stream.seek(start)
            chunk = stream.read().decode(errors="replace")
    except OSError:
        return None
    for line in reversed(chunk.splitlines()):
        if line.startswith("peak: "):
            return line
    return None


def _brutefir_peak_status(path: str = "/tmp/brutefir.out") -> dict:
    """Parse BruteFIR's own peak-hold line: one entry per output channel of
    `channel/overflow_count/peak_dB`, `peak_dB` being the loudest sample seen
    so far relative to full scale (0 dBFS), or "-Inf" before any sample has
    registered.  `overflow_count` only increases once a sample actually
    exceeded full scale, at which point `peak_dB` turns positive.

    This is a running peak-hold BruteFIR itself never resets, not an
    instantaneous meter: silence right now does not move this number back
    down, and a value here is only ever as fresh as the last new record.
    """
    line = _brutefir_last_peak_line(path)
    if line is None:
        return {"available": False}
    channels = []
    worst_db = None
    for channel_text, overflow_text, peak_text in _BRUTEFIR_PEAK_ENTRY.findall(line):
        peak_db = None if peak_text == "-Inf" else float(peak_text)
        overflow_count = int(overflow_text)
        channels.append({
            "channel": int(channel_text),
            "overflow_count": overflow_count,
            "peak_db": peak_db,
        })
        if peak_db is not None and (worst_db is None or peak_db > worst_db):
            worst_db = peak_db
    return {
        "available": True,
        "peak_db": worst_db,
        "clipped": any(c["overflow_count"] > 0 for c in channels),
        "channels": channels,
    }


# `show_progress: true` (brutefir_defaults*.conf) makes brutefir print a
# fresh "rti: ..." line once a second for as long as it is processing full
# blocks, so unlike the peak-hold above the last one is always recent — a
# small tail is enough.
_BRUTEFIR_RTI_TAIL_BYTES = 4096
_BRUTEFIR_RTI_LINE = re.compile(r'^rti:\s*([\d.]+)\s*$')


def _brutefir_rti_status(path: str = "/tmp/brutefir.out") -> dict:
    """BruteFIR's own real-time index: measured filter-block period divided
    by the longest period it can take before missing its deadline.  0 means
    comfortable headroom before a dropout, 1 means it is right at the edge.

    This is scheduling/CPU headroom, not audio level -- see
    `_brutefir_peak_status` for the peak-hold dBFS meter.
    """
    chunk = _tail_file(path, _BRUTEFIR_RTI_TAIL_BYTES)
    if not chunk:
        return {"available": False}
    for line in reversed(chunk.splitlines()):
        line = line.strip()
        match = _BRUTEFIR_RTI_LINE.match(line)
        if match:
            return {"available": True, "rti": float(match.group(1)), "full_processing": True}
        if line == "rti: not full processing - no rti update":
            return {"available": True, "rti": None, "full_processing": False}
    return {"available": False}


def _active_brutefir_configuration() -> dict:
    """Inspect the exact config and RAW filters loaded by BruteFIR right now."""
    process = _active_brutefir_process()
    if not process:
        return {
            "ok": False, "running": False,
            "error": "BruteFIR is not running — no active configuration loaded.",
        }

    conf_path = process["config"]
    parsed = _parse_brutefir_conf(conf_path)
    rate_from_name, selector = _design_selector_from_conf(conf_path)
    rate = parsed.get("rate") or rate_from_name
    geometry = os.path.basename(os.path.dirname(conf_path))
    design_id = selector[1:] if selector.startswith("@") else selector
    description = design_id
    verification = None

    # A verified manifest supplies the human-readable design name, but the
    # page remains useful for legacy/unpublished configs and never relies on a
    # manifest for its live headroom figures.
    if parsed["coeffs"] and all(os.path.isfile(c["filename"]) for c in parsed["coeffs"]):
        try:
            bundle, verification = _verified_filter_bundle(parsed)
            if bundle:
                manifest = bundle["manifest"]
                design_id = manifest.get("design_id", manifest["variant"])
                description = manifest.get("description", design_id)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass

    filters = []
    for coeff in parsed["coeffs"]:
        filename = coeff["filename"]
        item = {
            "label": coeff["label"],
            "channel": _coeff_channel(coeff),
            "filename": filename,
            "file": os.path.basename(filename),
            "format": coeff["format"],
            "is_raw": filename.lower().endswith(".raw"),
            "exists": os.path.isfile(filename),
            "configured_attenuation_db": float(coeff["attenuation"]),
        }
        if not item["is_raw"]:
            item["analysis_error"] = "coefficient is not a .raw filter file"
        elif not item["exists"]:
            item["analysis_error"] = "filter file does not exist or is not readable"
        else:
            try:
                headroom = _raw_filter_headroom(filename, coeff["format"], rate)
                item.update(headroom)
            except (OSError, ValueError) as error:
                item["analysis_error"] = str(error)
        filters.append(item)

    analysed = [item for item in filters if "safe_attenuation_db" in item]
    headroom_complete = bool(analysed) and len(analysed) == len(filters)
    safe_attenuation = (
        max(item["safe_attenuation_db"] for item in analysed)
        if headroom_complete else None)
    configured_values = sorted({item["configured_attenuation_db"] for item in filters})
    configured_attenuation = (
        configured_values[0] if len(configured_values) == 1 else None)
    saved_attenuation = _saved_brutefir_attenuation_db()
    effective_attenuation = (saved_attenuation if saved_attenuation is not None
                             else configured_attenuation)
    effective_source = "saved" if saved_attenuation is not None else "configuration"
    for item in analysed:
        item["safe"] = (
            effective_attenuation is not None and
            effective_attenuation + 1e-9 >= item["safe_attenuation_db"])
    headroom_safe = headroom_complete and all(item.get("safe") for item in analysed)

    result = {
        "ok": True,
        "running": True,
        "command_line": process["command_line"],
        "config_path": conf_path,
        "config": os.path.basename(conf_path),
        "geometry": geometry,
        "rate": rate,
        "design": selector,
        "design_id": design_id,
        "description": description,
        "safety_margin_db": _HEADROOM_SAFETY_MARGIN_DB,
        "configured_attenuation_db": configured_attenuation,
        "configured_attenuations_db": configured_values,
        "effective_attenuation_db": effective_attenuation,
        "effective_attenuation_source": effective_source,
        "safe_attenuation_db": safe_attenuation,
        "headroom_safe": headroom_safe,
        "filters": filters,
    }
    if verification:
        result["verification"] = verification
    return result


def _resolve_state_dir() -> str:
    """Runtime state directory, mirroring drc.sh's resolution so the whole stack
    shares one location (see doc/FREEBSD-PORT-PLAN.md 1.4):

        $OMDRC_STATE_DIR            explicit override — services pin this
        root                        /var/db/omdrc
        otherwise                   ${XDG_STATE_HOME:-~/.local/state}/omdrc

    A packaged install must never write inside its own installed files: pkg
    check -s flags any modified packaged file.  Note the omdrcctrl rc.d script
    drops privileges to a service user, so the root branch will not be taken
    under service(8) — pin OMDRC_STATE_DIR (rc.conf/omdrc.conf) to share state
    with drc.sh in that case."""
    env_dir = os.environ.get("OMDRC_STATE_DIR")
    if env_dir:
        return env_dir
    if os.geteuid() == 0:
        return "/var/db/omdrc"
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(xdg, "omdrc")


_STATE_DIR = _resolve_state_dir()
_FLOOR_STATE_FILE = os.path.join(_STATE_DIR, "spectrum-floor-db")
_MARGIN_STATE_FILE = os.path.join(_STATE_DIR, "spectrum-drc-delay-margin-ms")
_BRUTEFIR_ATTENUATION_FILE = os.path.join(_STATE_DIR, "brutefir-attenuation-db")
_BRUTEFIR_ATTENUATION_MIN_DB = 2.0
_BRUTEFIR_ATTENUATION_MAX_DB = 12.0
# Which renderer the toggle last selected.  Unlike the two sliders above this is
# not read back by the panel to restore itself — the boot service reads it (see
# scripts/omdrc-renderer, driven by etc/rc.d/omdrc_renderer or the systemd
# omdrc-renderer.service, User=@AUDIO_USER@) so the box comes back on the
# renderer it was left on.  Name and format follow drc.sh's last_arg /
# last_power: one value, one line, same state dir.
_RENDERER_STATE_FILE = os.path.join(_STATE_DIR, "last_renderer")
# The timestamp of the newest cdin failure the user has waved away.  A
# watermark rather than a flag: failures NEWER than it still show, so
# dismissing can never blind the card to something that happens next.
_CDIN_ACK_FILE = os.path.join(_STATE_DIR, "cdin_error_ack")
_CDIN_MPD_OUTPUT_FILE = os.path.join(_STATE_DIR, "cdin-mpd-output")
_CDIN_AUDIBLE_MPD_OUTPUTS = ("OKTO-DAC", "DRC-native", "DRC-resamp", "DRC-bridge")
_AUDIO_DIAGNOSTICS_MONITOR: AudioDiagnosticsMonitor | None = None


def _audio_diagnostics() -> AudioDiagnosticsMonitor:
    global _AUDIO_DIAGNOSTICS_MONITOR
    if _AUDIO_DIAGNOSTICS_MONITOR is None:
        _AUDIO_DIAGNOSTICS_MONITOR = AudioDiagnosticsMonitor(
            Path(_STATE_DIR), _dac_unit,
        )
    return _AUDIO_DIAGNOSTICS_MONITOR


def _read_state_float(path: str) -> float | None:
    """A single float saved by a previous run, or None if unset/unreadable."""
    try:
        with open(path) as fh:
            return float(fh.read().strip())
    except (OSError, ValueError):
        return None


def _write_state_float(path: str, val: float) -> None:
    """Persist a single float atomically; best-effort (never raises)."""
    _write_state_str(path, f"{val:.1f}")


def _read_state_str(path: str) -> str | None:
    """A single string saved by a previous run, or None if unset/unreadable."""
    try:
        with open(path) as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _write_state_str(path: str, val: str) -> None:
    """Persist a single line atomically; best-effort (never raises)."""
    try:
        os.makedirs(_STATE_DIR, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as fh:
            fh.write(f"{val}\n")
        os.replace(tmp, path)
    except OSError:
        pass


def _saved_brutefir_attenuation_db() -> float | None:
    """A user-selected total attenuation, or None before the first change."""
    value = _read_state_float(_BRUTEFIR_ATTENUATION_FILE)
    if value is None or not math.isfinite(value):
        return None
    # Migrate the short-lived UI version which stored gain as negative dB.
    value = abs(value)
    return max(_BRUTEFIR_ATTENUATION_MIN_DB,
               min(_BRUTEFIR_ATTENUATION_MAX_DB, value))


def _selected_brutefir_conf() -> str | None:
    """Running config, or the immutable config selected for the next restore."""
    active = _active_brutefir_conf()
    if active:
        return active
    script = _drc_script()
    if not script:
        return None
    try:
        session = _drc_saved_session(script)
        geometry = str(session["geometry"])
        rate = int(session["rate"])
        design = str(session["design"])
    except (OSError, RuntimeError, KeyError, TypeError, ValueError,
            subprocess.SubprocessError):
        return None
    selector = "" if design == "default" else design
    config_root = (CONFIGURATION.site_root / "configs").resolve()
    candidate = (config_root / geometry /
                 f"brutefir-{rate}{selector}.conf").resolve()
    try:
        candidate.relative_to(config_root)
    except ValueError:
        return None
    return str(candidate) if candidate.is_file() else None


def _configured_brutefir_attenuation_db(conf_path: str | None = None) -> float | None:
    """Coefficient attenuation from the selected immutable config file."""
    conf_path = conf_path or _selected_brutefir_conf()
    if not conf_path:
        return None
    try:
        values = [float(item["attenuation"])
                  for item in _parse_brutefir_conf(conf_path)["coeffs"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not values:
        return None
    # Stereo configs normally match; maximum is the conservative display if a
    # deliberately asymmetric config is installed.
    return max(values)


def _configured_brutefir_safety_limit_db(conf_path: str | None = None) -> float | None:
    """Output safety ceiling effective for the active BruteFIR configuration.

    Generated graph configs deliberately omit global defaults; BruteFIR reads
    those from ~/.config/BruteFIR/brutefir_defaults.conf.
    """
    conf_path = conf_path or _active_brutefir_conf() or _selected_brutefir_conf()
    paths = ([Path(conf_path)] if conf_path else []) + [
        Path.home() / ".config/BruteFIR/brutefir_defaults.conf",
    ]
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r"(?m)^\s*safety_limit\s*:\s*([-+0-9.]+)\s*;", text)
        if not match:
            continue
        try:
            value = float(match.group(1))
        except ValueError:
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def _effective_brutefir_attenuation_db() -> tuple[float | None, str | None]:
    """Total attenuation currently applied, or selected for the next start."""
    saved = _saved_brutefir_attenuation_db()
    if saved is not None:
        return saved, "saved"
    configured = _configured_brutefir_attenuation_db()
    return configured, "configuration" if configured is not None else None


def _brutefir_cli(command: str) -> None:
    """Run one BruteFIR CLI line and surface its textual errors."""
    with socket.create_connection(("127.0.0.1", 3000), timeout=1.0) as cli:
        cli.settimeout(1.0)
        line = command.rstrip("\n; ") + "; quit"
        cli.sendall((line + "\n").encode("ascii"))
        chunks = []
        try:
            while chunk := cli.recv(4096):
                chunks.append(chunk)
        except socket.timeout:
            pass
    response = b"".join(chunks).decode("utf-8", "replace")
    if re.search(r"(?i)\b(error|invalid|unknown|failed)\b", response):
        raise RuntimeError(response.strip())


def _set_brutefir_attenuation(db: float) -> None:
    """Set both stereo filter-to-output gains through BruteFIR's CLI."""
    configured = _configured_brutefir_attenuation_db(_active_brutefir_conf())
    if configured is None:
        raise RuntimeError("cannot read attenuation from the active BruteFIR configuration")
    output_attenuation = db - configured
    # BruteFIR accepts unquoted numeric indices here, but symbolic filter and
    # output names must be quoted or it reports "Invalid number" for each.
    command = (f'cfoa "drc_l" "left_out" {output_attenuation:.1f}; '
               f'cfoa "drc_r" "right_out" {output_attenuation:.1f}')
    _brutefir_cli(command)


# ── DRC display-sync delay ────────────────────────────────────────────────────
# The analyzer's tap is upstream of the whole playback chain — MPD's second FIFO
# output, or omdrc-cdin teeing the period it is about to hand to /dev/dsp.play —
# so what is drawn must be held back by everything between that tap and the
# speaker.  The box holds back only what it can MEASURE:
#
#   filter group   argmax(|h|) / rate    the impulse-response peak.  BruteFIR's
#                                        built-in `dirac pulse` — the shipped
#                                        flat default — peaks at index 0.
# + convolver      filter_length / rate  one partition, from `filter_length`
# + direct         kernel buffer fill    DRC off: what MPD has queued in the DAC:
#                                        ALSA `delay` (Linux), sndctl (FreeBSD)
# - margin         drc_delay_margin_ms   so the frames always arrive early
#
# Everything else — virtual_oss and BruteFIR's I/O buffers, the DAC and USB with
# DRC on, the network, the screen — is left to each screen's own calibrated delay
# (kiosk Config -> Meter timing), which measures it instead of modelling it.  A
# screen can only wait, never anticipate: hence the margin, and hence no stage
# that is merely estimated, since an over-estimate would put the frames behind
# the sound where no screen can fix them.  The analyzer re-derives this every
# 2 s while a stream is open, so a DRC switch, a filter or a rate change is
# followed without a reconnect; with no stream open nothing is computed.
#
# The expensive part is reading the FIR to find its peak; that stays keyed on
# the filter's mtime.  The rest is a `ps` read and a couple of /proc reads
# behind a short TTL.

_BRUTEFIR_DEFAULTS = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "BruteFIR", "brutefir_defaults.conf",
)

_drc_delay_cache: dict = {"key": None, "seconds": 0.0}
_drc_delay_lock = threading.Lock()

def _brutefir_partition_size(conf_text: str) -> int | None:
    """partition_size from `filter_length: P[,n];`.  Lives in the runtime
    defaults (~/.config/BruteFIR/brutefir_defaults.conf), but honour a per-conf
    override if one is ever added."""
    for text in (conf_text, _read_text_quietly(_BRUTEFIR_DEFAULTS)):
        if not text:
            continue
        m = re.search(r'filter_length:\s*(\d+)', text)
        if m:
            return int(m.group(1))
    return None


def _is_builtin_dirac(filename: str) -> bool:
    """Whether a coefficient names BruteFIR's built-in identity impulse."""
    return filename.strip().lower() == "dirac pulse"


def _fir_peak_delay_seconds(filename: str, fmt: str, rate: int) -> float:
    """Bulk (group) delay of a FIR = impulse-response peak index / rate.

    BruteFIR's special ``dirac pulse`` coefficient is an in-memory unit impulse,
    not a pathname.  Its group delay is zero, but the convolver still has its
    partition latency, so callers must not fail the whole estimate trying to
    stat or read it as a RAW file.
    """
    import numpy as np
    if not rate:
        return 0.0
    if _is_builtin_dirac(filename):
        return 0.0
    dtype = _RAW_DTYPES.get(fmt.upper(), "<f8")
    data = np.fromfile(filename, dtype=dtype)
    if data.size == 0:
        return 0.0
    return int(np.argmax(np.abs(data))) / float(rate)


def _fir_group_delay_cached(fn: str, fmt: str, rate: int) -> float:
    """`_fir_peak_delay_seconds()` behind an mtime cache.

    Reading a half-million-tap filter to find its peak is the only expensive
    part of the estimate, and it changes only when the filter file does.
    """
    fn_mtime = 0.0 if _is_builtin_dirac(fn) else os.stat(fn).st_mtime
    key = (fn, fn_mtime, rate, fmt)
    with _drc_delay_lock:
        if _drc_delay_cache["key"] == key:
            return _drc_delay_cache["seconds"]
    group = _fir_peak_delay_seconds(fn, fmt, rate)
    with _drc_delay_lock:
        _drc_delay_cache["key"] = key
        _drc_delay_cache["seconds"] = group
    return group


def _meter_timing_configuration() -> dict:
    """Stable profile identity; playback buffer fill is deliberately excluded."""
    conf = _active_brutefir_conf()
    if not conf:
        return {"drc": False, "source": _spectrum_resolve_source().name}
    parsed = _parse_brutefir_conf(conf)
    filters = []
    for coeff in parsed.get("coeffs") or []:
        filename = coeff["filename"]
        try:
            stamp = os.stat(filename).st_mtime_ns
        except OSError:
            stamp = None
        filters.append([filename, coeff.get("format"), stamp])
    return {"drc": True, "source": _spectrum_resolve_source().name,
            "config": conf, "rate": parsed.get("rate"), "filters": filters,
            "partition": _brutefir_partition_size(_read_text_quietly(conf))}


def _drc_display_delay_terms() -> dict:
    """The measured stages between the analyzer's tap and the speaker, in seconds,
    and `total` = their sum minus the margin (never below zero): what the frames
    are held back by.  Term by term, so the panel can show where it comes from."""
    terms = {"group": 0.0, "convolver": 0.0, "direct": 0.0, "margin": 0.0, "total": 0.0}
    try:
        conf = _active_brutefir_conf()
        if conf:
            parsed = _parse_brutefir_conf(conf)
            coeffs = parsed.get("coeffs") or []
            rate = parsed.get("rate")
            if coeffs and rate:
                coeff = coeffs[0]
                terms["group"] = _fir_group_delay_cached(
                    coeff["filename"], coeff["format"], rate)
                part = _brutefir_partition_size(_read_text_quietly(conf))
                if part:
                    terms["convolver"] = part / rate

        # DRC off: MPD writes straight to the DAC, and what it has queued there is
        # still ahead of the listener - half a second with a 0.5 s ALSA buffer.
        if not (terms["convolver"] or terms["group"]):
            terms["direct"] = _direct_output_delay_seconds()
    except (OSError, ValueError, KeyError):
        return terms

    measured = terms["group"] + terms["convolver"] + terms["direct"]
    terms["margin"] = min(measured, SPECTRUM_DRC_DELAY_MARGIN_MS / 1000.0)
    terms["total"] = measured - terms["margin"]
    return terms


def _direct_output_delay_seconds() -> float:
    """Current output delay of the running playback stream on a real card: what
    has been written to the DAC but not played yet, in seconds.  0 when nothing
    is playing or the OS offers no figure."""
    system = platform.system()
    if system == "Linux":
        return _direct_output_delay_alsa()
    if system == "FreeBSD":
        return _direct_output_delay_oss()
    return 0.0


def _direct_output_delay_alsa() -> float:
    """/proc/asound/cardN/pcmNp/subN/status reports `delay` - frames written but not
    yet played - for a RUNNING stream; with the rate from hw_params next to it
    that is the time until what was just written is heard.  Loopback cards belong
    to the DRC chain and are skipped."""
    for status in sorted(glob.glob("/proc/asound/card*/pcm*p/sub*/status")):
        card_dir = status.split("/pcm")[0]
        if _read_text_quietly(os.path.join(card_dir, "id")).strip() == "Loopback":
            continue
        text = _read_text_quietly(status)
        if "RUNNING" not in text:
            continue
        m = re.search(r"^delay\s*:\s*(-?\d+)", text, re.M)
        r = re.search(r"^rate:\s*(\d+)", _read_text_quietly(os.path.join(os.path.dirname(status), "hw_params")), re.M)
        if m and r and int(r.group(1)) > 0:
            return max(0.0, int(m.group(1)) / int(r.group(1)))
    return 0.0


def _oss_frame_bytes(fmt: str) -> int:
    """Bytes per frame of a sound(4) format string such as ``s32le:2.0``
    (sample format, then channels.LFE channels)."""
    sample, _, chans = fmt.partition(":")
    bits = re.search(r"(\d+)", sample)
    width = int(bits.group(1)) // 8 if bits else 1          # mu-law / a-law
    main, _, lfe = chans.partition(".")
    try:
        channels = int(main or 0) + int(lfe or 0)
    except ValueError:
        channels = 0
    return max(1, width) * max(1, channels)


def _oss_channel_delay_seconds(chan: dict) -> float:
    """Queued audio of one sound(4) play channel: the software buffer (the
    application's format and rate) plus the hardware buffer the driver is
    draining."""
    total = 0.0
    for buf in ("swbuf", "hwbuf"):
        rate = int(chan.get(f"{buf}.rate") or 0)
        ready = int(chan.get(f"{buf}.ready") or 0)
        if rate > 0 and ready > 0:
            total += ready / _oss_frame_bytes(str(chan.get(f"{buf}.format", ""))) / rate
    return total


def _direct_output_delay_oss() -> float:
    """FreeBSD: sndctl(8) (15.0+) reports each open channel's buffer fill -
    `swbuf.ready` and `hwbuf.ready`, the bytes written and not yet played, the
    counterpart of ALSA's `delay`.  Only hardware pcm devices count: userland
    ones (virtual_oss) belong to the DRC chain.  The first open play channel
    with anything queued is MPD's."""
    sndctl = shutil.which("sndctl") or ("/usr/sbin/sndctl" if os.path.exists("/usr/sbin/sndctl") else None)
    if not sndctl:
        return 0.0
    units = re.findall(r"^pcm(\d+):", _read_text_quietly("/dev/sndstat"), re.M)
    for unit in units:
        try:
            r = subprocess.run([sndctl, "--libxo", "json", "-f", f"/dev/dsp{unit}", "-v"],
                               capture_output=True, text=True, timeout=2)
            devices = json.loads(r.stdout)["sndctl"]["devices"]
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            continue
        for dev in devices:
            if dev.get("from_user"):
                continue
            for chan in dev.get("channels") or []:
                if ".play." not in str(chan.get("name", "")) or int(chan.get("pid", -1)) <= 0:
                    continue
                delay = _oss_channel_delay_seconds(chan)
                if delay > 0:
                    return delay
    return 0.0


_DRC_TERMS_CACHE: tuple[float, tuple, dict] = (0.0, (), {})
_DRC_TERMS_TTL = 2.0


def _drc_display_delay_breakdown() -> dict:
    """`_drc_display_delay_terms()` behind a short TTL.

    `settings()` runs on every page render and the analyzer re-derives on each
    source attachment; two `ps` scans per call is more than either needs.  The
    TTL covers only what has to be *discovered* (which processes are up, with
    which arguments).  The margin, which a config reload can change, is part of
    the key, so a new value never appears not to have taken for a couple of
    seconds.
    """
    global _DRC_TERMS_CACHE

    key = (SPECTRUM_DRC_DELAY_MARGIN_MS,)
    at, cached_key, cached = _DRC_TERMS_CACHE
    now = time.monotonic()
    if cached and cached_key == key and now - at < _DRC_TERMS_TTL:
        return cached
    terms = _drc_display_delay_terms()
    _DRC_TERMS_CACHE = (now, key, terms)
    return terms


def _drc_display_delay_seconds() -> float:
    """Seconds to hold the tap-derived display back: the measured chain minus
    the margin, so it still reaches every screen a little ahead of the sound."""
    return _drc_display_delay_breakdown().get("total", 0.0)


# The order the panel lists the stages in, which is the order the audio meets them.
_DRC_DELAY_TERM_ORDER = ("group", "convolver", "direct", "margin", "total")


def _drc_delay_terms_ms(terms: dict) -> dict:
    """The breakdown in milliseconds, for the panel."""
    return {k: round(float(terms.get(k, 0.0)) * 1000.0, 1)
            for k in _DRC_DELAY_TERM_ORDER}


def _coeff_channel(coeff: dict) -> str:
    """Human channel name from coeff label / filename (Left / Right / fallback)."""
    blob = (coeff["label"] + " " + os.path.basename(coeff["filename"])).lower()
    if re.search(r'\b(l|left|fl)\b', blob) or blob.startswith("l") or "/l." in blob or "l.raw" in blob:
        return "Left"
    if re.search(r'\b(r|right|fr)\b', blob) or blob.startswith("r") or "r.raw" in blob:
        return "Right"
    return coeff["label"]


def _fir_taps(filename: str, fmt: str) -> int:
    """Coefficient count of a raw FIR, from its size alone.

    No transform is taken here.  The response page plots REW's own exports, so
    the only thing the live coefficients still have to report is how many taps
    BruteFIR loaded.
    """
    width = {"FLOAT64_LE": 8, "FLOAT32_LE": 4, "S32_LE": 4, "S16_LE": 2}.get(
        fmt.upper(), 8)
    try:
        return os.path.getsize(filename) // width
    except OSError:
        return 0


def _format_read_output(cmd_id: str, output: str) -> str:
    if cmd_id == "drc_status" and _IS_LINUX:
        state = _routed_drc({}, _active_brutefir_conf())
        if state.get("route_message"):
            return state["route_message"]
    if cmd_id == "drc_status" and output:
        parts = output.split()
        if not parts:
            return output
        if parts[-1].lower() == "off":
            return "Off"
        if output.lower().startswith("cd input"):
            return output
        if len(parts) > 1:
            return " ".join(parts[1:])
    return output


def _os_label() -> str:
    """Short OS + version label for the header, e.g. 'FreeBSD 15.1'.

    -RELEASE is dropped as noise; -CURRENT/-STABLE/etc are left alone since
    they're the point of the label on a non-release box.
    """
    try:
        r = subprocess.run(
            ["uname", "-sr"], capture_output=True, text=True, timeout=3,
        )
        label = r.stdout.strip()
        if r.returncode == 0 and label:
            return re.sub(r"-RELEASE$", "", label)
    except Exception:
        pass
    return platform.system() or "System"


# ── page routes ───────────────────────────────────────────────────────────────

@app.route("/")
def index():
    if request.args.get("view") == "mini":      # small touch screen: see kiosk/
        return redirect("/k/")
    os_label = _os_label()
    # No chain on this box: drop the DRC command group (its rate/OFF/CD-input
    # buttons) and every DRC-only block of the page.  The CD input goes with it
    # — the capture bridge feeds the chain, so it cannot play without it.
    drc_missing = _drc_chain_missing()
    drc_enabled = not drc_missing
    groups = [g for g in _groups() if drc_enabled or g[0] != "drc"]
    import kiosk
    return render_template(
        "index.html",
        # the kiosk scripts this page shares, fetched afresh after a deploy
        asset_version=kiosk._asset_version(),
        control_title=f"Open Media DRC — {os_label}",
        os_label=os_label,
        os_name=platform.system(),
        groups=groups,
        drc_enabled=drc_enabled,
        drc_missing=", ".join(drc_missing),
        topcpu_threshold=TOPCPU_THRESHOLD,
        monitor_interval=MONITOR_INTERVAL,
        topcpu_interval=TOPCPU_INTERVAL,
        sndstat_interval=SNDSTAT_INTERVAL,
        brutefir_interval=BRUTEFIR_INTERVAL,
        dsp_gauge_poll_steps=DSP_GAUGE_POLL_STEPS,
        dsp_gauge_settle_count=DSP_GAUGE_SETTLE_COUNT,
        qconnect_status_resync=QCONNECT_STATUS_RESYNC_S,
        spectrum=_SPECTRUM.settings(),
        log_sources=[{"id": s["id"], "label": s["label"]} for s in LOG_SOURCES],
        log_alert_interval=LOG_ALERT_INTERVAL,
        cdin_enabled=CDIN_ENABLED and drc_enabled,
        cdin_interval=CDIN_INTERVAL,
        cdin_control=CDIN_CONTROL,
        cdin_control_start=CDIN_CONTROL_START,
        cdin_log_id=_cdin_log_source_id(),
        chain_enabled=CHAIN_ENABLED and drc_enabled,
        chain_interval=CHAIN_INTERVAL,
        drdb_enabled=DRDB.enabled,
        csrf=_CONFIGURATION_CSRF,
    )


@app.route("/details/<cmd_id>")
def details_page(cmd_id):
    if cmd_id not in CMD_MAP:
        return "Unknown command", 404
    cmd = CMD_MAP[cmd_id]
    if "details" not in cmd:
        return "No details file configured for this command", 404

    path = cmd["details"]
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return f"Details file not found: {path}", 404
    except OSError as e:
        return f"Cannot read details file: {e}", 500

    html = md_lib.markdown(
        text,
        extensions=["tables", "fenced_code", "extra"],
    )
    # rewrite relative asset paths (src="..." href="...") so the browser can
    # fetch images and local links through /details-asset/<cmd_id>/...
    html = re.sub(
        r'(src|href)="(?!https?://|/)([^"]+)"',
        lambda m: f'{m.group(1)}="/details-asset/{cmd_id}/{m.group(2)}"',
        html,
    )
    return render_template("details.html", title=cmd["what"], content=html)


@app.route("/details-asset/<cmd_id>/<path:filename>")
def details_asset(cmd_id, filename):
    """Serve images and other files relative to the details .md file."""
    if cmd_id not in CMD_MAP:
        return "Not found", 404
    cmd = CMD_MAP[cmd_id]
    if "details" not in cmd:
        return "Not found", 404
    base_dir = os.path.dirname(os.path.abspath(cmd["details"]))
    return send_from_directory(base_dir, filename)


@app.route("/details-dyn/<cmd_id>/<config_name>")
def details_dyn_page(cmd_id, config_name):
    if cmd_id not in CMD_MAP:
        return "Unknown command", 404
    cmd = CMD_MAP[cmd_id]
    path = _find_dyn_details(cmd, config_name)
    if not path:
        return f"No README.md or INDEX.md found for: {config_name}", 404
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return f"Cannot read file: {e}", 500
    html = md_lib.markdown(text, extensions=["tables", "fenced_code", "extra"])
    html = re.sub(
        r'(src|href)="(?!https?://|/)([^"]+)"',
        lambda m: f'{m.group(1)}="/details-dyn-asset/{cmd_id}/{config_name}/{m.group(2)}"',
        html,
    )
    return render_template("details.html", title=config_name, content=html)


@app.route("/details-dyn-asset/<cmd_id>/<config_name>/<path:filename>")
def details_dyn_asset(cmd_id, config_name, filename):
    if cmd_id not in CMD_MAP:
        return "Not found", 404
    cmd = CMD_MAP[cmd_id]
    path = _find_dyn_details(cmd, config_name)
    if not path:
        return "Not found", 404
    return send_from_directory(os.path.dirname(path), filename)


@app.route("/readme")
def readme_page():
    # Installed layout keeps README.md next to app.py; the source tree keeps it
    # one level up (repo root).  Try both so the link works either way.
    text = None
    for path in (os.path.join(_HERE, "README.md"),
                 os.path.join(_HERE, os.pardir, "README.md")):
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
            break
        except FileNotFoundError:
            continue
    if text is None:
        return "README not found", 404
    html = md_lib.markdown(text, extensions=["tables", "fenced_code", "extra"])
    return render_template("details.html", title="omdrcctrl — README", content=html)


@app.route("/manual")
def manual_page():
    # Installed: <prefix>/lib/omdrcctrl → <prefix>/share/doc/open-media-drc.
    # Source tree: omdrc-ctrl/src → doc/ at the repo root.
    for base in (os.path.join(_HERE, os.pardir, os.pardir, "share", "doc", "open-media-drc"),
                 os.path.join(_HERE, os.pardir, os.pardir, "doc")):
        if os.path.isfile(os.path.join(base, "open-media-drc-manual.pdf")):
            return send_from_directory(os.path.abspath(base), "open-media-drc-manual.pdf",
                                       mimetype="application/pdf", conditional=True)
    return "Manual not found", 404


@app.route("/details-spectrum")
def spectrum_details_page():
    text = None
    for path in (os.path.join(_HERE, "SPECTRUM_ANALYZER.md"),
                 os.path.join(_HERE, os.pardir, "SPECTRUM_ANALYZER.md")):
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
            break
        except FileNotFoundError:
            continue
    if text is None:
        return "Spectrum analyzer documentation not found", 404
    html = md_lib.markdown(text, extensions=["tables", "fenced_code", "extra"])
    return render_template("details.html", title="Live spectrum analyzer", content=html)


# ── API routes ────────────────────────────────────────────────────────────────

@app.route("/run/<cmd_id>", methods=["POST"])
def run_command(cmd_id):
    if cmd_id not in CMD_MAP:
        return jsonify({"ok": False, "error": "Unknown command"}), 404
    cmd = CMD_MAP[cmd_id]
    if cmd["type"] != "WRITE":
        return jsonify({"ok": False, "error": "Not a WRITE command"}), 400

    log = tempfile.NamedTemporaryFile(
        mode="w+b",
        prefix=f"omdrcctrl-{cmd_id}-",
        suffix=".log",
        delete=False,
    )
    log_path = log.name
    proc = subprocess.Popen(
        cmd["cmd"], shell=True, env=_env(),
        stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log.close()
    try:
        rc = proc.wait(timeout=5)
        if rc != 0:
            err = _command_failure_output(cmd, log_path)
            _unlink_quietly(log_path)
            return jsonify({
                "ok": False,
                "error": err or f"exit code {rc}",
                "output": err,
            })
        _unlink_quietly(log_path)
        return jsonify({"ok": True})
    except subprocess.TimeoutExpired:
        # Keep waiting in the background so the child is reaped, but leave its
        # stdio detached from the HTTP request.
        threading.Thread(target=_wait_and_cleanup, args=(proc, log_path), daemon=True).start()
        return jsonify({"ok": True})  # still running → launched successfully


@app.route("/read/<cmd_id>")
def read_command(cmd_id):
    if cmd_id not in CMD_MAP:
        return jsonify({"ok": False, "error": "Unknown command"}), 404
    cmd = CMD_MAP[cmd_id]
    if cmd["type"] != "READ":
        return jsonify({"ok": False, "error": "Not a READ command"}), 400

    try:
        result = subprocess.run(
            cmd["cmd"], shell=True, env=_env(),
            capture_output=True, text=True, timeout=10,
        )
        ok     = result.returncode == 0
        output = (result.stdout + result.stderr).strip()
        if ok:
            output = _format_read_output(cmd_id, output)
        resp   = {"ok": ok, "output": output or (None if ok else f"exit {result.returncode}")}
        if ok and output and "details_root" in cmd and _find_dyn_details(cmd, output):
            resp["details_url"] = f"/details-dyn/{cmd_id}/{output}"
        return jsonify(resp)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "output": "timeout"})


# A status-file line that is nothing but the playback state tag: the renderer
# has no track any more (the controller replaced or cleared the queue).  Naming
# the previous track there would make a busy renderer look like a stalled one.
_QC_BARE_STATE = re.compile(r"^\[(?:playing|paused|stopped)\]$", re.I)
# The same leading tag on a line that DOES carry a track -- read, not stripped:
# it stays part of the visible line1 text.
_QC_LEAD_STATE = re.compile(r"^\[(playing|paused|stopped)\]", re.I)
# Both renderer status builders append a trailing "  [M:SS / M:SS]" position
# to line1 (qobuzconnect2mpd's own qcmgr.cxx:writeStatusFile, and
# _upmpdcli_qconnect_status below matching it).  Lifting it back out into its
# own fields lets the browser tick the displayed position forward itself and
# only resync it periodically (QCONNECT_STATUS_RESYNC_S) instead of polling
# every second just to watch a clock advance.
_QC_POS_SUFFIX = re.compile(r"  \[(\d+):(\d{2}) / (\d+):(\d{2})\]$")
_QC_STATE_MAP = {"playing": "play", "paused": "pause", "stopped": "stop"}


def _qc_playback_state(line1: str) -> str:
    """"play"/"pause"/"stop"/"" from a status line's leading state tag -- the
    same vocabulary MPD's own `state` field uses (see
    _mpd_now_playing_via_protocol), so the client ticks both renderers'
    status alike regardless of which one is active."""
    m = _QC_LEAD_STATE.match(line1)
    return _QC_STATE_MAP.get(m.group(1).lower(), "") if m else ""


def _qc_track_timing(line1: str) -> tuple[str, float | None, float | None]:
    """(line1-without-suffix, elapsed_s, duration_s).  No suffix -- an older
    daemon build, or no track playing -- yields (line1, None, None)."""
    m = _QC_POS_SUFFIX.search(line1)
    if not m:
        return line1, None, None
    em, es, dm, ds = m.groups()
    return line1[:m.start()], float(int(em) * 60 + int(es)), float(int(dm) * 60 + int(ds))


def _parse_qconnect_status(lines: list[str]) -> dict:
    """Split the status file into now-playing, decoded format, activity phase
    and the activity ring.

    Lines 1 and 2 are positional (track, format).  Everything below is tagged:
    `state=<phase>` is the phase, any other non-empty line is a ring entry
    ("HH:MM:SS what happened", oldest first).  Tagging rather than indexing
    keeps a daemon that writes more (or fewer) lines from shifting the meaning
    of the ones the panel already understands — older builds wrote no third
    line at all, and those simply report no activity."""
    line1 = lines[0].strip() if len(lines) > 0 else ""
    if _QC_BARE_STATE.match(line1):
        line1 = ""
    playback_state = _qc_playback_state(line1)
    line1, elapsed, duration = _qc_track_timing(line1)
    line2  = None
    state  = ""
    events = []
    art_url = ""
    for raw in lines[1:]:
        entry = raw.strip()
        if entry.startswith("state="):
            state = entry[len("state="):].strip()
            continue
        # The cover URL, tagged so it is never taken for text: left untagged
        # it would land in the activity ring and be printed on the card.
        if entry.startswith("art="):
            art_url = entry[len("art="):].strip()
            continue
        if line2 is None:           # first untagged line below the track
            line2 = entry
            continue
        if entry:
            events.append(entry)
    return {
        "line1":  line1,
        "line2":  line2 or "",
        "state":  state,
        "events": events,
        # Legacy single activity line: the newest ring entry.
        "line3":  events[-1] if events else "",
        "elapsed": elapsed,
        "duration": duration,
        "playback_state": playback_state,
        # Filled by the route: the edition from MusicPD's tags, the cover as a
        # path on this panel. The URL itself stays server-side in art_url,
        # which the route removes before anything reaches a browser.
        "art": "",
        "edition": "",
        "art_url": art_url,
    }


_QC_STATUS_EMPTY = {"line1": "", "line2": "", "state": "", "events": [],
                    "line3": "", "elapsed": None, "duration": None,
                    "playback_state": "", "art": "", "edition": ""}

_COVER_STATE_FILE = os.path.join(_STATE_DIR, "loaded-album-cover.json")
_COVER_IMAGE_FILE = os.path.join(_STATE_DIR, "loaded-album-cover.img")
_COVER_LOCK = threading.RLock()


def _cover_state() -> dict:
    try:
        with open(_COVER_STATE_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _write_cover_file(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".cover-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _clear_cover_state() -> None:
    for path in (_COVER_STATE_FILE, _COVER_IMAGE_FILE):
        try:
            os.unlink(path)
        except OSError:
            pass


def _loaded_album_art(np: dict, url: str = "") -> str:
    """Keep art only while MPD's selected queue entry belongs to its album."""
    file = np.get("file", "")
    if not file:
        if np.get("state") == "stop":
            with _COVER_LOCK:
                _clear_cover_state()
        return ""
    with _COVER_LOCK:
        saved = _cover_state()
        if url and urlsplit(url).scheme in ("http", "https"):
            current = {"file": file, "album": np.get("album", ""),
                       "album_artist": np.get("album_artist", ""), "url": url}
            if saved.get("url") == url and saved.get("content_type"):
                current["content_type"] = saved["content_type"]
            if all(saved.get(k) == v for k, v in current.items()):
                return url
            try:
                _write_cover_file(_COVER_STATE_FILE, json.dumps(current).encode())
            except OSError:
                pass
            return url
        if not saved.get("url"):
            return ""
        if np.get("album") and saved.get("album") and np["album"] != saved["album"]:
            _clear_cover_state()
            return ""
        if saved.get("file") == file:
            return saved["url"]
        album = np.get("album", "")
        artist = np.get("album_artist", "")
        if album and album == saved.get("album") and (
                not artist or not saved.get("album_artist") or artist == saved["album_artist"]):
            return saved["url"]
        _clear_cover_state()
        return ""


def _headline_artist(np: dict) -> str:
    """One artist for the card: the album artist, else the Artist tag up to its
    first comma -- UPnP services stuff every contributor and role into that tag
    (see _upmpdcli_qconnect_status), the lead artist comes first."""
    artist = (np.get("album_artist") or "").strip()
    if artist:
        return artist
    return (np.get("artist") or "").split(", ")[0].strip()


def _local_file_art(np: dict) -> str:
    """The cover of a local library file MPD is playing (not a renderer's
    stream): the folder's or the file's art, else the album's on Qobuz -- the
    same /qobuz/local/art the local search results use.  Without it a local
    album showed no cover, and stopped, no seek row either (kiosk .now.idle)."""
    file = np.get("file", "")
    if (not file or "://" in file or file.startswith("/")
            or "qobuz_web" not in sys.modules):
        return ""
    return "/qobuz/local/art?" + urlencode({
        "file": file, "artist": np.get("album_artist") or np.get("artist", ""),
        "album": np.get("album", "")})


def _upmpdcli_qconnect_status() -> dict:
    """The {line1, line2, state, events} shape /qconnect/status serves for
    qobuzconnect2mpd's own status file, built instead from a direct MPD
    query -- upmpdcli has no equivalent daemon-side status file, but MPD's
    queue already carries the same title/album/format tags either renderer
    puts there (see mpdctl.cxx's addtagid use in qobuzconnect2mpd, and the
    matching tags upmpdcli writes for its own queue entries).  elapsed/
    duration/playback_state travel as their own fields rather than baked
    into line1 -- see _qc_track_timing's docstring."""
    np = _mpd_now_playing_via_protocol(_resolve_mpd_port())
    state_tag = {"play": "[playing]", "pause": "[paused]"}.get(np["state"], "[stopped]")
    # UPnP services sometimes stuff every contributor and role (performer,
    # producer, lyricist, ...) into MPD's Artist tag.  That is valid metadata,
    # but unusable as a now-playing headline.  Deliberately show only the two
    # concise, structured fields requested by the UI: track and album.
    track_album = " · ".join(part for part in (np["title"], np["album"]) if part)
    line1 = f"{state_tag} {track_album}" if track_album else ""

    line2 = ""
    if np["state"] != "stop" and np["audio"]:
        parsed = _parse_mpc_audio(np["audio"])
        bits, rate, ch = parsed["bit_depth"], parsed["sample_rate"], parsed["channels"]
        if rate:
            parts = [f"{bits} bit"] if bits else []
            parts.append(f"{rate / 1000:g} kHz")
            chan = {1: "mono", 2: "stereo"}.get(ch, f"{ch}ch" if ch else "")
            if chan:
                parts.append(chan)
            line2 = " / ".join(parts)

    # The cover and the edition come from two different places for the same
    # track: art exists only in the DIDL upmpdcli cached, label and year reach
    # MusicPD's queue as tags when the renderer publishes them (see
    # upmpdcli/patches/).  Either may be missing; the card just shows less.
    meta = _upmpdcli_didl_meta(np.get("file", ""))
    art_url = _loaded_album_art(np, meta.get("art", ""))
    return {"line1": line1, "line2": line2, "state": "", "events": [],
            "artist": _headline_artist(np) if line1 else "",
            "elapsed": np["elapsed"], "duration": np["duration"],
            "playback_state": np["state"],
            # Served by this panel rather than linked: see _fetch_art. The
            # token changes with the cover, so the browser refetches on a new
            # album and caches within one.
            "art": ("/qconnect/art?v=" +
                    hashlib.sha1(art_url.encode()).hexdigest()[:10]
                    if art_url else _local_file_art(np)),
            "edition": _edition_line(
                np.get("label") or meta.get("label", ""),
                np.get("date") or meta.get("year", "")),
            "qobuz_album": _qobuz_album_of(art_url)}


@app.route("/qconnect/status")
def qconnect_status():
    """Now playing, plus what qobuzconnect2mpd is doing between the phone's
    play command and the first sound — resolving stream URLs, reconstructing
    segments, waiting on MPD — or the error that stopped it.  upmpdcli keeps
    no such status file, so its card is built from a direct MPD query
    instead (see _upmpdcli_qconnect_status)."""
    if _current_renderer() == UPMPDCLI_SERVICE:
        return jsonify({"ok": True, **_upmpdcli_qconnect_status()})
    try:
        with open(QCONNECT_STATUS_FILE, encoding="utf-8") as f:
            lines = f.read().splitlines()
        status = _parse_qconnect_status(lines)
        art_url = status.pop("art_url", "")
        np = _mpd_now_playing_via_protocol(_resolve_mpd_port())
        if not status["line1"] or (np.get("album") and np["album"] not in status["line1"]):
            art_url = ""
        art_url = _loaded_album_art(np, art_url)
        if not status["line1"] and np.get("state") == "stop" and art_url:
            track_album = " · ".join(part for part in (np.get("title", ""), np.get("album", "")) if part)
            status["line1"] = f"[stopped] {track_album}" if track_album else ""
            status["playback_state"] = "stop"
            status["artist"] = _headline_artist(np)
        status["qobuz_album"] = _qobuz_album_of(art_url)
        if art_url:
            status["art"] = "/qconnect/art?v=" + hashlib.sha1(art_url.encode()).hexdigest()[:10]
        elif status["line1"] and np.get("album") and np["album"] in status["line1"]:
            status["art"] = _local_file_art(np)
        # qobuzconnect2mpd's status file names the track and the format; the
        # edition reaches MusicPD's queue as tags instead (Label, Date), so
        # read them from there while something is playing.
        if status["playback_state"] in ("play", "pause"):
            status["edition"] = _edition_line(np.get("label", ""),
                                              np.get("date", ""))
        return jsonify({"ok": True, **status})
    except FileNotFoundError:
        np = _mpd_now_playing_via_protocol(_resolve_mpd_port())
        art_url = _loaded_album_art(np)
        if np.get("state") == "stop" and art_url:
            track_album = " · ".join(part for part in (np.get("title", ""), np.get("album", "")) if part)
            return jsonify({"ok": True, **_QC_STATUS_EMPTY,
                            "line1": f"[stopped] {track_album}" if track_album else "",
                            "artist": _headline_artist(np),
                            "playback_state": "stop",
                            "art": "/qconnect/art?v=" + hashlib.sha1(art_url.encode()).hexdigest()[:10],
                            "qobuz_album": _qobuz_album_of(art_url)})
        return jsonify({"ok": False, **_QC_STATUS_EMPTY})
    except OSError as e:
        return jsonify({"ok": False, **_QC_STATUS_EMPTY, "error": str(e)})


# ── Now playing, for the phone ──────────────────────────────────────────────
#
# One answer with what a phone's notification and widget show: the music (or
# the film the video remote is playing), the cover, the DRC in use.  A client
# names the token of the state it has and how long it will wait: the answer
# then comes as soon as anything changes, or at the end of the wait - one idle
# connection instead of polling.

VIDEO_REMOTE_URL = "http://127.0.0.1:9080"
NOW_MAX_WAIT_S = 300   # a phone waits up to 5 min per request: few wake-ups
_NOW_DRC = {}                   # BruteFIR .conf path -> its summary
_NOW_CACHE = {"at": 0.0, "state": None}
_NOW_LOCK = threading.Lock()
_NOW_DR = {"file": None, "at": 0.0, "dr": None}   # the stored DR of the track playing
NOW_DR_REFRESH_S = 60.0


def _pcm_owner(role: str) -> list[str]:
    """Read the process that owns this exact ALSA substream, not a log entry."""
    spec = _chain_device_spec(role)
    node = _alsa_node(spec, _CHAIN_ALSA_SIDE[role])
    match = re.fullmatch(r"/dev/snd/pcmC(\d+)D(\d+[pc])", node)
    if not match:
        return []
    card, pcm = match.groups()
    path = Path("/proc/asound") / ("card" + card) / ("pcm" + pcm) / "sub0"
    try:
        status = (path / "status").read_text()
        pid = re.search(r"^owner_pid\s*:\s*(\d+)", status, re.M)
        if not pid or not re.search(r"^state:\s*RUNNING\b", status, re.M):
            return []
        argv = (Path("/proc") / pid[1] / "cmdline").read_bytes().split(b"\0")
        return [os.path.basename(os.fsdecode(argv[0])), *map(os.fsdecode, argv[1:])]
    except OSError:
        return []


def _capture_route(conf: str | None, *, selected=False) -> str:
    """Only credit the loaded engine when it owns both ends of this route."""
    if not _IS_LINUX:
        return ""
    if not selected:
        source = _read_state_str(os.path.join(_STATE_DIR, "last_source"))
        if source not in ("cdin", "linein") and not _process_running(CDIN_PROCESS):
            return ""
    dac = _pcm_owner("dac")
    if dac[:1] == ["alsaloop"]:
        return "direct"
    if conf and dac[:1] == ["brutefir"] and conf in dac[1:]:
        reader = _pcm_owner("loop")
        if (reader[:1] == ["brutefir"] and conf in reader[1:]
                and _pcm_owner("bridge")[:1] == ["alsaloop"]):
            return "drc"
    return "unknown"


def _routed_drc(state: dict, conf: str | None) -> dict:
    # Never cache the route with the filter analysis. The engine can outlive
    # a bridge restart, and a saved design says nothing about PCM ownership.
    route = _capture_route(conf)
    if not route:
        return state
    engine = bool(state.get("running"))
    result = dict(state, engine_running=engine, route=route,
                  running=engine and route == "drc")
    if route != "drc":
        result["route_message"] = ("DRC bypassed · direct DAC playback" if route == "direct"
                                   else "DRC unverified · cannot confirm the input route")
    return result


def _now_drc() -> dict:
    """The DRC in use. The full inspection reads and analyses the filters,
    so it runs once per loaded configuration. Process and route checks
    run on every sample."""
    process = _active_brutefir_process()
    if not process:
        return _routed_drc({"running": False}, None)
    conf = process["config"]
    summary = _NOW_DRC.get(conf)
    if summary is None:
        summary = {"running": True,
                   "geometry": os.path.basename(os.path.dirname(conf))}
        try:
            full = _active_brutefir_configuration()
            summary.update({key: full.get(key) for key in (
                "geometry", "rate", "design_id", "description",
                "effective_attenuation_db", "headroom_safe")})
        except Exception:
            pass
        _NOW_DRC.clear()
        _NOW_DRC[conf] = summary
    return _routed_drc(summary, conf)


def _now_dr(song: dict) -> dict | None:
    """The DR log's figures for the track playing and its album:
    {"track": int | None, "track_exact": bool, "album": int | None,
    "album_kind": "exact" | "estimate" | None}, None when it has neither.

    The track's figure is its stored one - exact once measured or heard to
    the end, partial otherwise - else its row in the album's dr14.txt, which
    is exact.  Looked up again only for a new track, or once a minute: a
    track heard while it plays gets its figure when it ends."""
    file = song.get("file") or ""
    if not file:
        return None
    if _NOW_DR["file"] == file and time.monotonic() - _NOW_DR["at"] < NOW_DR_REFRESH_S:
        return _NOW_DR["dr"]
    dr = None
    try:
        album = _dr_album_for(song)
        stored = _DR_STORE.album(album["key"]) if album else None
        if stored:
            row = next((t for t in dr_store.best_tracks(stored.get("tracks", []))
                        if t.get("track_key") == album.get("track_key")), None)
            track, exact = (row["dr"], bool(row["complete"])) if row else (None, False)
            if track is None and stored.get("report_dr") is not None:
                track = _dr_report_track(stored, song)
                exact = track is not None
            figure = stored.get("dr") or {}
            if track is not None or figure.get("dr") is not None:
                dr = {"track": track, "track_exact": exact,
                      "album": figure.get("dr"), "album_kind": figure.get("kind")}
    except Exception:                                   # noqa: BLE001
        dr = None       # no store, a tag it cannot read: no figure, never an error
    _NOW_DR.update(file=file, at=time.monotonic(), dr=dr)
    return dr


def _dr_report_track(album: dict, song: dict) -> int | None:
    """The song's figure in its album's dr14.txt: the row with its title,
    else the row at its track number."""
    rows = _dr_report_rows(album)
    if not rows:
        return None
    plain = lambda text: re.sub(r"[^0-9a-z]+", "", (text or "").lower())   # noqa: E731
    title = plain(song.get("title"))
    match = next((r for r in rows if title and plain(r["title"]) == title), None)
    number = song.get("track_no")
    if match is None and isinstance(number, int):
        number %= 1000          # disc * 1000 + track, as a UPnP server numbers it
        match = next((r for r in rows if r["number"] == number), None)
    return match["dr"] if match else None


def _now_video() -> dict | None:
    """The film the video remote's mpv is playing, None when none is."""
    try:
        with urllib.request.urlopen(VIDEO_REMOTE_URL + "/api/now", timeout=0.5) as response:
            now = json.load(response)
    except (OSError, ValueError):
        return None
    if not now.get("playing"):
        return None
    video = {key: now.get(key, "") for key in
             ("title", "year", "director", "runtime", "genre", "rating")}
    video["paused"] = bool(now.get("paused"))
    art = now.get("art", "")
    video["art"] = "/now/video-art?" + art.partition("?")[2] if art else ""
    return video


def _now_state() -> dict:
    """The current state and its token; built at most once a second, however
    many phones are waiting on it."""
    with _NOW_LOCK:
        if _NOW_CACHE["state"] and time.monotonic() - _NOW_CACHE["at"] < 1.0:
            return _NOW_CACHE["state"]
        card = qconnect_status().get_json() or {}
        np = _mpd_now_playing_via_protocol(_resolve_mpd_port())
        fmt = (np.get("audio") or "").split(":")
        music = {
            "state": np.get("state") or "stop",
            "title": np.get("title", ""),
            "artist": np.get("artist") or np.get("album_artist", ""),
            "album": np.get("album", ""),
            "line1": card.get("line1", ""),
            "edition": card.get("edition", ""),
            "art": card.get("art", ""),
            "rate": int(fmt[0]) if fmt[0].isdigit() else None,
            "bits": int(fmt[1]) if len(fmt) > 1 and fmt[1].isdigit() else None,
            "format": np.get("audio", ""),
            "renderer": _current_renderer(),
            "duration": np.get("duration"),
            "dr": _now_dr(np),
        }
        if np.get("mpd_down"):
            import kiosk
            music["mpd_down"] = True
            music["mpd_start"] = kiosk.mpd_start_command()
        state = {"ok": True, "music": music, "drc": _now_drc(), "video": _now_video()}
        # The position moves every second, so it stays out of the token: a
        # phone extrapolates it, and gets it afresh with any other change.
        state["token"] = hashlib.sha1(
            json.dumps(state, sort_keys=True).encode()).hexdigest()[:16]
        music["elapsed"] = np.get("elapsed")
        _NOW_CACHE.update(at=time.monotonic(), state=state)
        return state


@app.route("/now")
def now_playing():
    """?since=<token>&wait=<s>: hold the answer while the state still has
    that token, for up to `wait` seconds (at most NOW_MAX_WAIT_S)."""
    since = request.args.get("since", "")
    try:
        wait = min(max(float(request.args.get("wait", 0)), 0.0), NOW_MAX_WAIT_S)
    except ValueError:
        wait = 0.0
    deadline = time.monotonic() + wait
    state = _now_state()
    while since and state["token"] == since and time.monotonic() < deadline:
        time.sleep(1.0)
        state = _now_state()
    return jsonify(state)


@app.route("/now/video-art")
def now_video_art():
    """The playing film's poster or thumbnail, from the video remote."""
    try:
        with urllib.request.urlopen(VIDEO_REMOTE_URL + "/api/now/art", timeout=8) as response:
            content_type = response.headers.get("Content-Type", "image/jpeg")
            data = response.read(8 * 1024 * 1024)
    except OSError:
        return "", 404
    return Response(data, mimetype=content_type,
                    headers={"Cache-Control": "public, max-age=3600"})


# ── Dynamic Range database ──────────────────────────────────────────────────
#
# What is playing is one master of a record among several, and the community
# database at dr.loudness-war.info knows what the others measure.  The
# renderer card's button opens /dr-alternatives, which asks these endpoints
# what the database holds for the artist and album on the now-playing line.
#
# Nothing here computes a DR value: the numbers are the ones the database was
# given, by whoever measured that pressing.

def _drdb() -> DrDb:
    global _DRDB_CLIENT
    if _DRDB_CLIENT is None:
        _DRDB_CLIENT = DrDb(DRDB)
    return _DRDB_CLIENT


def _drdb_guard():
    """None when the request may proceed, else a ready (response, status)."""
    if not DRDB.enabled:
        return jsonify({"ok": False, "error": "DR database lookups disabled"}), 404
    return None


# Where upmpdcli keeps the DIDL a control point sent it, one "<uri>=<didl>"
# line per track.  It is the only place the cover art lives: art is not an MPD
# tag, so nothing the renderer stores in the queue can carry it, and MPD's own
# albumart command reads files in its library -- which a stream is not.
UPMPDCLI_METACACHE = os.environ.get(
    "UPMPDCLI_METACACHE",
    os.path.join(os.path.expanduser("~"), ".cache/upmpdcli/metacache"))

_DIDL_FIELDS = {"art": "upnp:albumArtURI", "label": "dc:publisher",
                "year": "dc:date", "album": "upnp:album",
                "album_artist": "upnp:albumArtist", "creator": "dc:creator"}
# The card polls every few seconds and the file is small but not free to
# re-read: remember the last answer against the URI and the file's mtime.
_METACACHE_SEEN: dict = {"uri": None, "mtime": None, "meta": {}}


def _upmpdcli_didl_meta(uri: str) -> dict:
    """Cover art and catalogue metadata for a queue entry in upmpdcli's cache."""
    if not uri:
        return {}
    try:
        mtime = os.path.getmtime(UPMPDCLI_METACACHE)
    except OSError:
        return {}
    if _METACACHE_SEEN["uri"] == uri and _METACACHE_SEEN["mtime"] == mtime:
        return _METACACHE_SEEN["meta"]

    meta: dict = {}
    try:
        with open(UPMPDCLI_METACACHE, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                key, sep, value = line.partition("=")
                if not sep or key.strip() != uri:
                    continue
                didl = unquote(value)
                for name, tag in _DIDL_FIELDS.items():
                    found = re.search(rf"<{tag}>([^<]*)</{tag}>", didl)
                    if found and found.group(1).strip():
                        meta[name] = found.group(1).strip()
                break
    except OSError:
        return {}
    _METACACHE_SEEN.update(uri=uri, mtime=mtime, meta=meta)
    return meta


# Covers are fetched by the panel, not by the browser. The box is on the
# internet by definition -- it is streaming -- while whatever is looking at
# the panel may be on a phone, a guest network or behind a DNS blocker, and an
# <img> pointed at a service's CDN simply fails there. Fetching here also
# means one request per album instead of one per viewer.
_ART_CACHE: dict = {}
_ART_CACHE_MAX = 4
_ART_MAX_BYTES = 4 * 1024 * 1024
_ART_TIMEOUT = 8


def _fetch_art(url: str) -> tuple | None:
    """(content_type, bytes) for a cover URL, or None.

    The URL is never taken from the request: it comes from the DIDL upmpdcli
    cached, and the scheme is checked anyway. A panel that fetched whatever a
    caller named would be an open proxy into whatever the box can reach."""
    if url in _ART_CACHE:
        return _ART_CACHE[url]
    with _COVER_LOCK:
        saved = _cover_state()
        if saved.get("url") == url and saved.get("content_type"):
            try:
                with open(_COVER_IMAGE_FILE, "rb") as handle:
                    data = handle.read(_ART_MAX_BYTES + 1)
                if data and len(data) <= _ART_MAX_BYTES:
                    return saved["content_type"], data
            except OSError:
                pass
    if urlsplit(url).scheme not in ("http", "https"):
        return None
    import urllib.request
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "omdrcctrl"})
        with urllib.request.urlopen(request, timeout=_ART_TIMEOUT) as response:
            content_type = (response.headers.get("Content-Type") or "").split(";")[0]
            if not content_type.startswith("image/"):
                return None
            data = response.read(_ART_MAX_BYTES + 1)
    except Exception:
        return None
    if not data or len(data) > _ART_MAX_BYTES:
        return None
    while len(_ART_CACHE) >= _ART_CACHE_MAX:
        _ART_CACHE.pop(next(iter(_ART_CACHE)))
    _ART_CACHE[url] = (content_type, data)
    with _COVER_LOCK:
        saved = _cover_state()
        if saved.get("url") == url:
            try:
                _write_cover_file(_COVER_IMAGE_FILE, data)
                saved["content_type"] = content_type
                _write_cover_file(_COVER_STATE_FILE, json.dumps(saved).encode())
            except OSError:
                pass
    return _ART_CACHE[url]


@app.route("/qconnect/art")
def qconnect_art():
    """The cover of whatever is playing. Takes no parameters -- the `v` the
    card appends is only there so a new track busts the browser's cache."""
    if _current_renderer() == UPMPDCLI_SERVICE:
        np = _mpd_now_playing_via_protocol(_resolve_mpd_port())
        url = _loaded_album_art(np, _upmpdcli_didl_meta(np.get("file", "")).get("art", ""))
    else:
        # qobuzconnect2mpd writes the cover of the playing track into its
        # status file as an art= line.
        try:
            with open(QCONNECT_STATUS_FILE, encoding="utf-8") as handle:
                status = _parse_qconnect_status(handle.read().splitlines())
                url = status["art_url"]
        except OSError:
            status = {}
            url = ""
        np = _mpd_now_playing_via_protocol(_resolve_mpd_port())
        if not status.get("line1") or (np.get("album") and np["album"] not in status["line1"]):
            url = ""
        url = _loaded_album_art(np, url)
    if not url:
        return "", 404
    got = _fetch_art(url)
    if not got:
        return "", 502
    content_type, data = got
    return Response(data, mimetype=content_type,
                    headers={"Cache-Control": "public, max-age=3600"})


# Qobuz names a cover after its album: .../images/covers/ab/cd/<album id>_600.jpg.
# Either renderer knows the cover URL of what it plays, so that is where the
# kiosk's "Album details" learns which album to ask /qobuz/album/<id> about.
_QOBUZ_COVER = re.compile(r"^https?://static\.qobuz\.com/images/covers/\w+/\w+/([0-9A-Za-z]+)_\w+\.jpg")


def _qobuz_album_of(art_url: str) -> str:
    found = _QOBUZ_COVER.match(art_url or "")
    return found.group(1) if found else ""


def _edition_line(label: str, date: str) -> str:
    """"Columbia · 1988" for the right of the now-playing line.  The year
    alone, not the release date: the card has one line's worth of room and
    the day a record came out is not what anyone is reading it for."""
    year = drdb_release_year(date)
    return " \u00b7 ".join(part for part in (label.strip(), str(year or ""))
                            if part)


# "[playing] Artist - Title": qobuzconnect2mpd's status line.  The state tag
# is already stripped by _parse_qconnect_status; what is left is the only
# metadata that renderer publishes.
_QC_ARTIST_TITLE = re.compile(r"^(?P<artist>.+?)\s+-\s+(?P<title>.+)$")
# A UPnP server may put every credited person and their role in one Artist
# tag -- upmpdcli's Qobuz plugin does, and a live Alice In Chains track
# arrives as "Alice In Chains, M. Inez (Composer), Alex Coletti, Producer  -
# Alice In Chains, Performer  - ...  - Toby Wright, Recording Engineer
# (Performer)", 29 credits of it.  That is honest metadata and hopeless as a
# search term: the database is indexed by the name on the sleeve.  The credits
# are "Name, Role" joined by " - ", so the performer can be read back out of
# them.
_CREDIT_SEP      = re.compile(r"\s+-\s+")
_TRAILING_PAREN  = re.compile(r"\s*\([^()]*\)\s*$")
_MAIN_ROLES      = {"performer", "main artist", "mainartist", "artist",
                    "main performer", "featured artist", "featuredartist"}
# Version annotations a streaming catalogue appends to a title or an album:
# "(Album Version)", "(Live at the Majestic Theatre, Brooklyn, NY - April
# 1996)", "[Remastered 2011]".  The database indexes records, not editions,
# and matches on substrings, so these only ever cost a match.
_TRAILING_ANNOTATION = re.compile(r"\s*[(\[][^()\[\]]*[)\]]\s*$")


def _drdb_main_artist(artist: str) -> str:
    """The name on the sleeve, out of whatever the renderer put in the tag.

    An ordinary Artist tag is returned untouched -- including one holding
    commas ("Crosby, Stills, Nash & Young") or a dash ("Belle & Sebastian -
    live"), since a credits dump is recognised by having both: several
    " - "-joined parts, at least one of them carrying a role after a comma."""
    text = (artist or "").strip()
    if not text:
        return ""
    # The role upmpdcli labels the whole field with, in trailing parentheses.
    body = _TRAILING_PAREN.sub("", text).strip() or text
    parts = [part.strip() for part in _CREDIT_SEP.split(body) if part.strip()]
    if len(parts) < 2 or not any("," in part for part in parts):
        return text

    credits = []
    for part in parts:
        name, sep, role = part.rpartition(",")
        credits.append((name.strip(), role.strip().lower()) if sep
                       else (part, ""))
    for name, role in credits:
        if role in _MAIN_ROLES and name:
            return name
    # Nobody is credited as the performer: the first name of the first credit
    # is the best guess left, and in practice it is the sleeve name.
    first = credits[0][0].split(",")[0].strip()
    return first or text


def _drdb_plain(name: str) -> str:
    """A title or album with its trailing edition annotations removed.  Only
    trailing ones: "(Don't Fear) The Reaper" is a name, not an annotation."""
    text = (name or "").strip()
    while True:
        shorter = _TRAILING_ANNOTATION.sub("", text).strip()
        if not shorter or shorter == text:
            return text
        text = shorter


# ...and the album qobuzconnect2mpd appends to it: "Artist - Title · Album"
# (qcmgr.cxx, the metadata backfill).  Greedy on the title so a track whose
# own name holds a middle dot keeps it — the album is what was appended last.
# Older daemon builds wrote no album, so its absence is not an error.
_QC_TITLE_ALBUM = re.compile(r"^(?P<title>.+)\s+\u00b7\s+(?P<album>.+)$")


def _drdb_now_playing() -> dict:
    """Artist / album / title for the track the renderer card is showing.

    MusicPD's queue is the better source and is tried first: upmpdcli tags its
    entries, so artist, album and title all arrive.  qobuzconnect2mpd in
    `direct` mode queues a bare redirect token with no tags at all (see
    httphandler.cxx, GET /qobuz-direct/<token>), and its status file's
    "Artist - Title" line is then everything there is — which is why an album
    lookup has to tolerate an empty album and fall back to the artist's whole
    shelf."""
    port = _resolve_mpd_port()
    info = _mpd_now_playing_via_protocol(port)
    artist, album, title = info["artist"], info["album"], info["title"]
    state = info["state"]

    if not (artist and title):
        try:
            with open(QCONNECT_STATUS_FILE, encoding="utf-8") as handle:
                status = _parse_qconnect_status(handle.read().splitlines())
        except OSError:
            status = dict(_QC_STATUS_EMPTY)
        line1 = _QC_LEAD_STATE.sub("", status["line1"]).strip()
        appended = _QC_TITLE_ALBUM.match(line1)
        if appended:
            line1 = appended.group("title").strip()
            album = album or appended.group("album").strip()
        match = _QC_ARTIST_TITLE.match(line1)
        if match:
            artist = artist or match.group("artist").strip()
            title  = title  or match.group("title").strip()
        elif line1:
            title = title or line1
        state = state or status["playback_state"]

    # MPD's Artist may be a concatenation of every Qobuz credit, including
    # composers. AlbumArtist is the intended record artist when present. For
    # upmpdcli's Qobuz tracks, the cached DIDL has the clean dc:creator even
    # when MPD has no AlbumArtist; a cache hit requires this exact track URI.
    didl = (_upmpdcli_didl_meta(info.get("file", ""))
            if not info.get("album_artist") else {})
    record_artist = (info.get("album_artist") or didl.get("album_artist")
                     or didl.get("creator") or artist)
    clean_album = _drdb_plain(album)
    return {"artist": _drdb_main_artist(record_artist),
            "album":  clean_album,
            "title":  _drdb_plain(title),
            "state":  state,
            **_drdb_fingerprint(info)}


def _drdb_fingerprint(info: dict) -> dict:
    """What the track on the wire says about which pressing it is.

    Only the track playing -- or paused, or the last one played, whichever
    MusicPD still calls current. The rest of the queue is a listener's doing,
    not a pressing's, and counting it would judge a version by what was
    queued after it. One track is enough: its length at its place in the
    running order is where two masters of a record differ, and label and year
    name an edition outright when the renderer publishes them."""
    fmt = _parse_mpc_audio(info["audio"]) if info.get("audio") else {}
    # A UPnP server numbers a multi-disc record disc*1000 + track: upmpdcli's
    # Qobuz plugin queues Delicate Sound of Thunder as 1001..1005, 2001...
    # Split back apart, or track 1005 matches nothing and the disc -- which is
    # what tells a DR13 "Disc 1" entry from a DR14 "Disc 2" -- is lost.
    track_no, disc = info.get("track_no"), None
    if isinstance(track_no, int) and track_no >= 1000:
        disc, track_no = track_no // 1000, track_no % 1000
    return {
        "year":     info.get("date", ""),
        "label":    info.get("label", ""),
        "disc":     disc,
        "track_no": track_no,
        "duration": info.get("duration"),
        "rate":     fmt.get("sample_rate"),
        "bits":     fmt.get("bit_depth"),
        "channels": fmt.get("channels"),
    }


@app.route("/dr-alternatives")
def dr_alternatives_page():
    if not DRDB.enabled:
        return "DR database lookups disabled", 404
    return render_template("dr_alternatives.html",
                           base_url=DRDB.base_url,
                           max_detail_lookups=DRDB.max_detail_lookups,
                           algorithm=DRDB_ALGORITHM, weights=DRDB_WEIGHTS,
                           not_scored=DRDB_NOT_SCORED)


@app.route("/drdb/now")
def drdb_now():
    guard = _drdb_guard()
    if guard:
        return guard
    return jsonify({"ok": True, **_drdb_now_playing()})


@app.route("/drdb/search")
def drdb_search():
    guard = _drdb_guard()
    if guard:
        return guard
    artist = request.args.get("artist", "").strip()
    album  = request.args.get("album", "").strip()
    if not artist and not album:
        playing = _drdb_now_playing()
        artist, album = playing["artist"], playing["album"]
    try:
        return jsonify({"ok": True, **_drdb().search(artist, album)})
    except DrDbError as error:
        return jsonify({"ok": False, "error": str(error)}), 502


# ── The DR log: album DR remembered across listening ───────────────────────
#
# Every track the live meter hears for long enough is kept (dr_store.py), with
# whether it was heard whole; the albums those tracks belong to are ranked on
# the DR page and badged in search.  The live meter normally runs only while a
# page shows DR; the log is the switch that keeps it running regardless, as a
# listener of its own on the analyzer, persisted across restarts.  The audio
# chain draws it as a consumer of MPD's FIFO output of its own ("DR log"), so
# that output being on with no page open is never a mystery.

_DR_STORE = DrStore(os.path.join(_STATE_DIR, dr_store.DB_FILE))
_DR_LOG_FILE = os.path.join(_STATE_DIR, "dr-log")
_DR_LOG_LOCK = threading.Lock()
_DR_STORE_QUEUE: queue.Queue = queue.Queue(maxsize=500)
_DR_STORE_WORKER: threading.Thread | None = None
_DR_QOBUZ_TRACK = re.compile(r"/qobuz/track/(?:version/\d+/trackId/)?(\d+)")
_DR_IMPORT = {"running": False, "at": 0.0, "result": None, "error": ""}
_DR_IMPORT_LOCK = threading.Lock()


def _dr_log_enabled() -> bool:
    return _read_state_str(_DR_LOG_FILE) == "on"


def _dr_log_apply() -> bool:
    """Hold or let go of the log's analyzer listener to match the switch.
    Returns whether the log is listening now."""
    want = SPECTRUM_ENABLED and _dr_log_enabled()
    with _DR_LOG_LOCK:
        if want and not _SPECTRUM.dr_log:
            _SPECTRUM.dr_log = True
            _SPECTRUM.acquire("dr")
        elif not want and _SPECTRUM.dr_log:
            _SPECTRUM.dr_log = False
            _SPECTRUM.release(wants_bands=False, wants_dr=True)
        return _SPECTRUM.dr_log


def _dr_album_for(song: dict) -> dict | None:
    """Which album a played track belongs to, as the store keys it:
    {"key", "source", "ref", "meta", "track_key", "number"}, or None for a
    track that belongs to no album that can be named."""
    file = song.get("file") or ""
    number = song.get("track_no") if isinstance(song.get("track_no"), int) else None
    title = song.get("album") or ""
    artist = song.get("album_artist") or song.get("artist") or ""
    year = drdb_release_year(song.get("date")) if song.get("date") else None
    match = _DR_QOBUZ_TRACK.search(file) if "://" in file else None
    if match:
        try:
            import qobuz_web
            track = qobuz_web.catalog().track(match.group(1))
            card = track["album"]
            if card.get("id"):
                return {"key": "qobuz:" + card["id"], "source": "qobuz", "ref": card["id"],
                        # the version names the edition: "(2011 Remaster)", "(Mono)"
                        "meta": {"title": " ".join(filter(None, (
                                     card.get("title"),
                                     f"({card['version']})" if card.get("version") else ""))),
                                 "artist": card.get("artist"),
                                 "year": card.get("year"), "label": card.get("label"),
                                 "genre": card.get("genre"),
                                 "image": card.get("image_large") or card.get("image"),
                                 "track_count": card.get("tracks")},
                        "track_key": match.group(1), "number": number}
        except Exception:                               # noqa: BLE001
            pass        # no sign-in, no network: the tags still name it
    elif file and "://" not in file and not file.startswith("/"):
        import mpd_library
        folder = mpd_library.album_folder(file)
        root = _resolve_mpd_music_directory()
        # one image and a cue sheet: the files do not say how many tracks
        count = (dr_store.audio_files(os.path.join(root, folder))
                 if root and not mpd_library.is_cue_track(file) else 0)
        parts = [p for p in folder.split("/") if p]
        return {"key": dr_volumes.album_key(root, folder), "source": "local", "ref": folder,
                "meta": {"title": title or (parts[-1] if parts else ""),
                         "artist": artist, "year": year, "track_count": count or None},
                "track_key": os.path.basename(file), "number": number}
    if not title:
        return None
    return {"key": dr_store.tags_key(artist, title), "source": "stream", "ref": "",
            "meta": {"title": title, "artist": artist, "year": year},
            "track_key": file or f"{number}:{song.get('title', '')}", "number": number}


def _dr_store_worker() -> None:
    while True:
        item = _DR_STORE_QUEUE.get()
        try:
            album = _dr_album_for(item["song"])
            if album is None:
                continue
            _DR_STORE.upsert_album(album["key"], album["source"], album["ref"], **album["meta"])
            result = item["result"]
            _DR_STORE.record_track(
                album["key"], album["track_key"], dr=result["dr"],
                dr_exact=result["dr_exact"], seconds=result["seconds"],
                duration=result.get("duration"), complete=result["complete"],
                method=item["method"], number=album["number"],
                title=item["song"].get("title") or "")
        except Exception as error:                      # noqa: BLE001
            print(f"DR log: could not store a track: {error}", file=sys.stderr)


def _dr_store_track(song: dict, result: dict, method: str) -> None:
    """Hand one track's DR to the writer; resolving its album may need Qobuz,
    which the analyzer loop must never wait for."""
    global _DR_STORE_WORKER
    if _DR_STORE_WORKER is None or not _DR_STORE_WORKER.is_alive():
        _DR_STORE_WORKER = threading.Thread(target=_dr_store_worker, name="dr-store",
                                            daemon=True)
        _DR_STORE_WORKER.start()
    try:
        _DR_STORE_QUEUE.put_nowait({"song": dict(song), "result": dict(result),
                                    "method": method})
    except queue.Full:
        pass


def _dr_describe_folder(rel: str) -> dict:
    """The album's names and track count from the tags MPD indexed for the
    tracks in this folder -- including the tracks of a cue sheet, which MPD
    expands from one image file -- not from the folder's name."""
    import mpd_library
    sock = mpd_library._connect()
    try:
        rows = mpd_library._command(sock, "find base " + mpd_library._quote(rel))
    finally:
        sock.close()
    # `find base` is recursive: a CD1/CD2 subfolder is an album of its own
    rows = [r for r in rows if mpd_library.album_folder(r.get("file", "")) == rel]
    if not rows:
        return {}
    tagged = [{k.casefold(): v for k, v in r.items()} for r in rows]
    tags = next((t for t in tagged if t.get("album")), tagged[0])
    return {"title": tags.get("album"),
            "artist": tags.get("albumartist") or tags.get("artist"),
            "year": drdb_release_year(tags.get("date")) if tags.get("date") else None,
            "genre": tags.get("genre"), "label": tags.get("label"),
            "track_count": len(rows)}


def _dr_import_run() -> None:
    try:
        root = _resolve_mpd_music_directory()
        if not root or not os.path.isdir(root):
            raise RuntimeError("MPD's music_directory is not available")
        result = _DR_STORE.import_reports(root, describe=_dr_describe_folder)
        with _DR_IMPORT_LOCK:
            _DR_IMPORT.update(result=result, error="")
        _dr_recheck(result["recheck"])
    except Exception as error:                          # noqa: BLE001
        with _DR_IMPORT_LOCK:
            _DR_IMPORT["error"] = str(error)
    finally:
        with _DR_IMPORT_LOCK:
            _DR_IMPORT.update(running=False, at=time.time())


def _dr_import_start() -> bool:
    """Bring the collection's dr14.txt reports in, in the background."""
    with _DR_IMPORT_LOCK:
        if _DR_IMPORT["running"]:
            return False
        _DR_IMPORT["running"] = True
    threading.Thread(target=_dr_import_run, name="dr-import", daemon=True).start()
    return True


class _ScanReports:
    """The folders a DR14 scan lists in local-scan.reports (omdrc-mpd-update-
    dr14.sh): each one found with a dr14.txt -- a folder copied in with its
    report -- and each one the scan has just written.  Only the lines added
    since the last look are returned; a new scan starts the file over."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.offset = 0
        self.inode = None

    def new(self) -> list[str]:
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if st.st_ino != self.inode or st.st_size < self.offset:
            self.inode, self.offset = st.st_ino, 0
        if st.st_size == self.offset:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        whole = data.rfind(b"\n") + 1      # a line still being written waits
        self.offset += whole
        return [line for line in data[:whole].decode("utf-8", "replace").splitlines() if line]


# A dr14.txt whose value differs from the one the log holds is measured again
# by the next DR14 scan (local-scan.recheck), once per version of the file: a
# folder the meter cannot measure is not sent back on every look.
_DR_RECHECKED: dict[str, float] = {}
_DR_RECHECK_LOCK = threading.Lock()


def _dr_recheck(folders: list[str]) -> None:
    """Ask the DR14 scan to measure these folders again, starting a scan
    unless one is running (it measures them when it next runs)."""
    import local_db
    root = _resolve_mpd_music_directory()
    queued = []
    with _DR_RECHECK_LOCK:
        for rel in folders:
            try:
                mtime = os.stat(os.path.join(root, rel, dr_store.REPORT)).st_mtime
            except OSError:
                continue
            if _DR_RECHECKED.get(rel) != mtime:
                _DR_RECHECKED[rel] = mtime
                queued.append(rel)
        if queued:
            with open(os.path.join(_STATE_DIR, local_db.SCAN_RECHECK_FILE), "a",
                      encoding="utf-8") as f:
                f.write("".join(rel + "\n" for rel in queued))
    if queued:
        print(f"DR log: {len(queued)} dr14.txt disagree with the log; measuring again: "
              + ", ".join(queued[:5]), file=sys.stderr)
        # a search may have found it: never keep the answer waiting on MPD
        threading.Thread(target=_dr_recheck_start, name="dr-recheck", daemon=True).start()


def _dr_recheck_start() -> None:
    """Start a DR14 scan for the folders waiting to be measured again."""
    import local_db
    path = os.path.join(_STATE_DIR, local_db.SCAN_RECHECK_FILE)
    try:
        if not os.path.getsize(path):
            return
    except OSError:
        return
    import qobuz_web
    started, message = qobuz_web.start_scan()
    if started is None:
        print(f"DR log: could not start the DR14 scan: {message}", file=sys.stderr)


def _dr_import_folders(folders: list[str], measured: bool = False) -> None:
    root = _resolve_mpd_music_directory()
    if not folders or not root or not os.path.isdir(root):
        return
    try:
        result = _DR_STORE.import_folders(root, folders, describe=_dr_describe_folder,
                                          measured=measured)
    except Exception as error:                          # noqa: BLE001
        print(f"DR log: could not read the scan's reports: {error}", file=sys.stderr)
        return
    _dr_recheck(result["recheck"])


def _dr_take_reports(lines: list[str]) -> None:
    """`found<TAB>folder` and `measured<TAB>folder` lines from the scan."""
    found, measured = [], []
    for line in lines:
        kind, sep, folder = line.partition("\t")
        (measured if sep and kind == "measured" else found).append(folder if sep else line)
    _dr_import_folders(found)
    _dr_import_folders(measured, measured=True)


def _dr_import_watch() -> None:
    """Import once after startup; read each report a DR14 scan lists as soon
    as it lists it (a folder copied in with its dr14.txt, or one just
    measured); and walk the whole collection again when a scan finishes (a
    report may have gone) or a drive comes or goes in the music directory
    (its reports travel with it)."""
    import local_db
    reports = _ScanReports(os.path.join(_STATE_DIR, local_db.SCAN_REPORTS_FILE))
    time.sleep(20)
    mounted = dr_volumes.signature(_resolve_mpd_music_directory())
    reports.new()           # what an earlier scan listed is in the first import
    _dr_import_start()
    tick = 0
    while True:
        time.sleep(5)
        _dr_take_reports(reports.new())
        tick += 1
        if tick % 12:
            continue
        scan = local_db.scan_status(_STATE_DIR)
        now = dr_volumes.signature(_resolve_mpd_music_directory())
        if (scan.get("state") == "done" and scan.get("at", 0) > _DR_IMPORT["at"]) or now != mounted:
            if _dr_import_start():
                mounted = now
        elif scan.get("state") != "running":
            _dr_recheck_start()     # what came in while the last scan was running


@app.route("/dr/log", methods=["GET", "POST"])
def dr_log():
    """The DR log switch: GET its state, POST {"enabled": bool}."""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get("enabled"), bool):
            return jsonify({"ok": False, "error": "enabled must be true or false"}), 400
        if body["enabled"] and not SPECTRUM_ENABLED:
            return jsonify({"ok": False, "error":
                            "the analyzer is disabled in commands.conf ([spectrum])"}), 409
        _write_state_str(_DR_LOG_FILE, "on" if body["enabled"] else "off")
    listening = _dr_log_apply()
    with _SPECTRUM.lock:
        source = _SPECTRUM.source_name
    return jsonify({"ok": True, "enabled": _dr_log_enabled(), "listening": listening,
                    "source": source, "available": SPECTRUM_ENABLED,
                    "store": _DR_STORE.stats(), "sync": _dr_sync_status()})


@app.route("/dr/library")
def dr_library():
    """?source=qobuz|local|stream &exact=1 &q=text &limit= &offset="""
    try:
        limit = max(1, min(500, int(request.args.get("limit", 200))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        return jsonify({"ok": False, "error": "bad limit or offset"}), 400
    exact = request.args.get("exact", "0").lower() in ("1", "true", "yes")
    answer = _DR_STORE.ranking(source=request.args.get("source", ""), exact_only=exact,
                               text=request.args.get("q", "")[:200], limit=limit,
                               offset=offset)
    with _DR_IMPORT_LOCK:
        imported = dict(_DR_IMPORT)
    return jsonify({"ok": True, **answer, "import": imported})


def _dr_local_album_folder(album: dict | None) -> Path | None:
    """Find a local album beneath MPD's library, including linked disks."""
    if album and album["source"] == "local" and dr_volumes.parse(album.get("key", "")):
        folder = dr_volumes.VOLUMES.folder(album["key"])
        return Path(folder).resolve() if folder else None
    root_name = _resolve_mpd_music_directory()
    if not album or album["source"] != "local" or album["origin"] or not album["ref"] or not root_name:
        return None
    relative = Path(album["ref"])
    if relative.is_absolute() or ".." in relative.parts:
        return None
    folder = (Path(root_name).resolve() / relative).resolve()
    return folder if folder.is_dir() else None


@app.route("/dr/library/album")
def dr_library_album():
    album = _DR_STORE.album(request.args.get("key", ""))
    if album is None:
        return jsonify({"ok": False, "error": "unknown album"}), 404
    album["report_track_rows"] = []
    album["single_flac_cue"] = False
    if album["report_dr"] is not None:
        folder = _dr_local_album_folder(album)
        if folder:
            try:
                files = [p for p in folder.iterdir()
                         if p.is_file() and p.resolve().is_relative_to(folder)]
                album["single_flac_cue"] = (
                    sum(p.suffix.lower() == ".flac" for p in files) == 1
                    and sum(p.suffix.lower() == ".cue" for p in files) == 1
                    and sum(p.suffix.lower() in dr_store.AUDIO_SUFFIXES for p in files) == 1)
            except OSError:
                pass
            album["report_track_rows"] = _dr_report_rows(album, folder)
    return jsonify({"ok": True, "album": album})


def _dr_report_rows(album: dict, folder: Path | None = None) -> list[dict]:
    """The per-song rows of a local album's dr14.txt, [] without one."""
    folder = folder or _dr_local_album_folder(album)
    if not folder:
        return []
    path = folder / dr_store.REPORT
    try:
        if path.resolve().is_relative_to(folder) and path.is_file():
            with open(path, encoding="utf-8", errors="replace") as report:
                return dr_store.parse_report_track_rows(report.read(1_000_000))
    except OSError:
        pass
    return []


@app.route("/dr/library/recent")
def dr_library_recent():
    """Recently saved local track measurements, up to one week back."""
    try:
        hours = int(request.args.get("hours", 24))
        limit = int(request.args.get("limit", 20))
    except ValueError:
        return jsonify({"ok": False, "error": "bad hours or limit"}), 400
    if not 1 <= hours <= 168 or not 1 <= limit <= 500:
        return jsonify({"ok": False, "error": "hours must be 1–168 and limit 1–500"}), 400
    return jsonify({"ok": True, **_DR_STORE.recent_tracks(time.time() - hours * 3600, limit)})


@app.route("/dr/library/art")
def dr_library_art():
    """A local album's cover, restricted to its MPD music folder."""
    key = request.args.get("key", "")
    album = _DR_STORE.album(key) if key.startswith(("local:", dr_volumes.PREFIX)) else None
    folder = _dr_local_album_folder(album)
    if not folder:
        return "", 404
    for directory in (folder, folder / "Covers"):
        if not directory.resolve().is_relative_to(folder) or not directory.is_dir():
            continue
        try:
            images = [p for p in directory.iterdir()
                      if p.is_file() and p.resolve().is_relative_to(folder)
                      and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")]
        except OSError:
            continue
        images.sort(key=lambda p: (next((i for i, name in enumerate(("cover", "folder", "front", "album", "1"))
                                        if p.stem.lower() == name), 5), p.name.lower()))
        if images:
            return send_from_directory(str(directory), images[0].name, max_age=86400)
    return "", 404


@app.route("/dr/library/current")
def dr_library_current():
    """The stored figure of the album playing now, if it has one."""
    song = _mpd_now_playing_via_protocol(_resolve_mpd_port())
    album = _dr_album_for(song) if song.get("file") else None
    stored = _DR_STORE.album(album["key"]) if album else None
    return jsonify({"ok": True, "key": album["key"] if album else None,
                    "album": stored})


@app.route("/dr/library/import", methods=["POST"])
def dr_library_import():
    started = _dr_import_start()
    return jsonify({"ok": True, "started": started})


_DR_SYNC: GitSync | None = None
_DR_SYNC_ERROR = ""


def _dr_sync_start() -> None:
    """Share the log through [dr_sync] repo, if one is configured."""
    global _DR_SYNC, _DR_SYNC_ERROR
    if not DR_SYNC_REPO:
        return
    box = DR_SYNC_BOX or socket.gethostname().split(".")[0]
    # the bass depth card shows what the other boxes share, from the same clone
    _BASS.shared_dir = os.path.join(_STATE_DIR, "dr-sync", "bass")
    _BASS.box = box
    try:
        extras = {"bass": _BASS_STORE.export_rows}
        # what was read from music magazine issues (never the PDFs): magazines/<box>.jsonl
        if "qobuz_web" in sys.modules:
            extras["magazines"] = sys.modules["qobuz_web"].magazine_rows
        _DR_SYNC = GitSync(_DR_STORE, DR_SYNC_REPO, box, os.path.join(_STATE_DIR, "dr-sync"),
                           interval=DR_SYNC_INTERVAL_MINUTES * 60.0, extras=extras)
    except SyncError as error:
        _DR_SYNC_ERROR = str(error)
        return
    if "magazines" in extras:
        sys.modules["qobuz_web"].set_magazine_share(os.path.join(_STATE_DIR, "dr-sync", "magazines"),
                                                    box, _DR_SYNC.trigger)
    _DR_SYNC.start()


def _dr_sync_status() -> dict:
    if _DR_SYNC is None:
        return {"configured": False, "error": _DR_SYNC_ERROR}
    return _DR_SYNC.status()


@app.route("/dr/sync", methods=["GET", "POST"])
def dr_sync():
    """GET how sharing went; POST to share now (answers when it is done)."""
    if request.method == "POST" and _DR_SYNC is not None:
        return jsonify({"ok": True, "sync": _DR_SYNC.run_once()})
    return jsonify({"ok": True, "sync": _dr_sync_status()})


# ── Measuring the DR of what is playing ─────────────────────────────────────
#
# The DR versions page reports what other people's copies measure; this
# measures the copy on the wire. The record's tracks are fetched a second time
# -- the stream MusicPD is playing is not tapped -- decoded, measured, and
# deleted one at a time (see drmeter.py). One job at a time; the last one's
# result stays on the card until the next.

DRMETER_WORKDIR = os.environ.get("OMDRC_DRMETER_WORKDIR", "/var/tmp")
# A queue can hold hundreds of tracks; a record rarely holds more than this.
DRMETER_MAX_TRACKS = 60
# Refuse to start with less free space than this: one 24/192 track can be
# a few hundred MB, and a full /var/tmp breaks more than this feature.
DRMETER_MIN_FREE = 1024 * 1024 * 1024
_DRMETER_READ = 256 * 1024

_DR_JOB: AlbumMeasurement | None = None
_DR_JOB_LOCK = threading.Lock()


def _mpd_queue_entries(port: str | None) -> tuple[list[dict], int | None]:
    """The queue as file/title/album/track dicts, and the current position."""
    import socket
    entries: list[dict] = []
    current: dict | None = None
    song = None
    try:
        p = int(port) if port else 6600
        with socket.create_connection(("localhost", p), timeout=5) as sock:
            with sock.makefile("r", encoding="utf-8", errors="replace") as f:
                if not f.readline().startswith("OK"):
                    return [], None
                sock.sendall(b"command_list_begin\nstatus\nplaylistinfo\n"
                             b"command_list_end\n")
                for line in f:
                    line = line.rstrip("\n")
                    if line == "OK" or line.startswith("ACK"):
                        break
                    key, sep, value = line.partition(":")
                    if not sep:
                        continue
                    key, value = key.strip().lower(), value.strip()
                    if key == "song" and current is None:
                        song = int(value) if value.isdigit() else None
                    elif key == "file":
                        current = {"file": value, "title": "", "album": "",
                                   "track": None}
                        entries.append(current)
                    elif current is not None and key in ("title", "album"):
                        current[key] = value
                    elif current is not None and key == "track":
                        number = value.split("/")[0]
                        current["track"] = int(number) if number.isdigit() else None
    except Exception:
        return [], None
    return entries, song


def _drmeter_tracks(entries: list[dict], song: int | None) -> list[dict]:
    """The record the playing track belongs to: the unbroken run of queue
    entries around it carrying exactly its album tag.

    Exactly: "Get Yer Ya-Ya's Out!" and "Get Yer Ya-Ya's Out! (40th
    Anniversary Deluxe Edition)" are different masters, and measuring both as
    one would average them into a number neither of them has."""
    if song is None or not (0 <= song < len(entries)):
        return []
    album = entries[song]["album"].strip()
    if not album:
        run = [entries[song]]
    else:
        first = last = song
        while first > 0 and entries[first - 1]["album"].strip() == album:
            first -= 1
        while last + 1 < len(entries) and entries[last + 1]["album"].strip() == album:
            last += 1
        run = entries[first:last + 1][:DRMETER_MAX_TRACKS]
    tracks = []
    for entry in run:
        number, disc = entry["track"], None
        if isinstance(number, int) and number >= 1000:
            disc, number = number // 1000, number % 1000
        # the title as the record names it: "(Live)", "(Case Study House No. 8)"
        # are part of it here, only a database lookup wants them off
        tracks.append({"url": entry["file"], "title": entry["title"].strip(),
                       "track": number, "disc": disc})
    return tracks


DRMETER_ATTEMPTS = 4


def _drmeter_download(url: str, dest: str, progress, cancelled) -> None:
    """Fetch one track to `dest`, reporting progress by bytes.

    A CDN connection that stalls for the read timeout is retried, resuming
    from the bytes already on disk with a Range request rather than starting
    over -- the first live run lost its last track to one such stall, and a
    slow line is exactly where re-fetching a whole track hurts most."""
    if urlsplit(url).scheme not in ("http", "https"):
        raise RuntimeError("not a streamed track")
    import urllib.request
    done, total, last_error = 0, 0, None
    with open(dest, "wb") as out:
        for attempt in range(DRMETER_ATTEMPTS):
            if cancelled():
                return
            headers = {"User-Agent": "omdrcctrl"}
            if done:
                headers["Range"] = f"bytes={done}-"
            try:
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(request, timeout=30) as response:
                    if done and response.status != 206:
                        # The server ignored the range: start this track over.
                        out.seek(0)
                        out.truncate()
                        done = 0
                    length = int(response.headers.get("Content-Length") or 0)
                    if not total and length:
                        total = done + length
                    while not cancelled():
                        chunk = response.read(_DRMETER_READ)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if total:
                            progress(done / total)
                if cancelled() or not total or done >= total:
                    return
                last_error = f"connection closed at {done} of {total} bytes"
            except Exception as error:                  # noqa: BLE001
                last_error = str(error)
            time.sleep(min(2 ** attempt, 10))
    raise RuntimeError(f"{last_error} (after {DRMETER_ATTEMPTS} attempts)")


def _drmeter_measure(path: str) -> dict:
    """drmeter.py on one file, in a subprocess at the lowest CPU priority: it
    shares the box with the DRC convolution, which must never lose a cycle."""
    script = os.path.join(_HERE, "drmeter.py")
    result = subprocess.run(["nice", "-n", "19", sys.executable, script, path],
                            capture_output=True, text=True, timeout=900,
                            env=_env())
    try:
        data = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError((result.stderr or "no output").strip()[:200])
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


def _drmeter_sweep_stale() -> None:
    """Remove work directories a crashed or killed panel left behind."""
    for stale in glob.glob(os.path.join(DRMETER_WORKDIR, "omdrc-dr-*")):
        shutil.rmtree(stale, ignore_errors=True)


@app.route("/dr/measure", methods=["GET"])
def dr_measure_state():
    job = _DR_JOB
    return jsonify({"ok": True, "job": job.state() if job else None})


@app.route("/dr/measure", methods=["POST"])
def dr_measure_start():
    global _DR_JOB
    with _DR_JOB_LOCK:
        if _DR_JOB and _DR_JOB.state()["status"] in ("queued", "running"):
            return jsonify({"ok": False, "error": "a measurement is already running"}), 409
        entries, song = _mpd_queue_entries(_resolve_mpd_port())
        tracks = _drmeter_tracks(entries, song)
        if not tracks:
            return jsonify({"ok": False, "error": "nothing is playing"}), 409
        if not all(urlsplit(t["url"]).scheme in ("http", "https") for t in tracks):
            return jsonify({"ok": False,
                            "error": "only streamed tracks can be fetched again"}), 409
        try:
            free = shutil.disk_usage(DRMETER_WORKDIR).free
        except OSError as error:
            return jsonify({"ok": False, "error": str(error)}), 500
        if free < DRMETER_MIN_FREE:
            return jsonify({"ok": False, "error":
                            f"only {free // (1024 * 1024)} MB free in {DRMETER_WORKDIR}"}), 507
        _drmeter_sweep_stale()
        playing = entries[song]
        _DR_JOB = AlbumMeasurement(
            album=playing["album"].strip(),
            artist="", tracks=tracks, download=_drmeter_download,
            measure=_drmeter_measure, workdir_parent=DRMETER_WORKDIR)
        job = _DR_JOB

        def run_and_keep() -> None:
            job.run()
            # Every file measured whole: the album becomes exact in the log
            # once all of its tracks are in.
            for track, measured in zip(tracks, job.state()["tracks"]):
                if measured["status"] != "done" or measured["dr"] is None:
                    continue
                _dr_store_track(
                    {"file": track["url"], "title": measured["title"],
                     "album": playing["album"], "track_no": track["track"]},
                    {"dr": measured["dr"], "dr_exact": measured["dr_exact"],
                     "seconds": float(measured.get("seconds") or 0.0),
                     "duration": None, "complete": True}, method="measured")

        threading.Thread(target=run_and_keep, name="drmeter", daemon=True).start()
        return jsonify({"ok": True, "job": _DR_JOB.state()})


@app.route("/dr/measure/cancel", methods=["POST"])
def dr_measure_cancel():
    job = _DR_JOB
    if not job:
        return jsonify({"ok": False, "error": "no measurement"}), 404
    job.cancel()
    return jsonify({"ok": True})


# ── Bass depth while listening ──────────────────────────────────────────────
#
# In a tracking session the listener starts, every track played is analysed
# in the background by tools/bass_depth.py (installed next to this file) and
# kept on the music drive, and the listener's feedback is kept against the
# moment heard; bass_live.py has the details.  Shared with the DR log.

def _bass_script() -> str:
    here = os.path.join(_HERE, "bass_depth.py")
    return here if os.path.isfile(here) else os.path.join(_HERE, "..", "..", "tools", "bass_depth.py")


def _bass_version(script: str) -> str:
    try:
        with open(script, encoding="utf-8") as f:
            found = re.search(r'^VERSION = "([^"]+)"', f.read(), re.M)
        return found.group(1) if found else ""
    except OSError:
        return ""


def _bass_local_path(file: str) -> str | None:
    if file.startswith("/"):
        return file
    root = _resolve_mpd_music_directory()
    return os.path.join(root, file) if root else None


_BASS_STORE = bass_live.BassStore(os.path.join(_STATE_DIR, bass_live.DB_FILE))
_BASS = bass_live.BassLive(
    _BASS_STORE, _bass_script(),
    now=lambda: _mpd_now_playing_via_protocol(_resolve_mpd_port()),
    identify=lambda song: _dr_album_for(song), local_path=_bass_local_path,
    delay=lambda: _drc_display_delay_seconds(),
    download=lambda *a: _drmeter_download(*a), workdir=DRMETER_WORKDIR,
    version=_bass_version(_bass_script()), save_dir=BASS_SAVE_DIR, min_free=DRMETER_MIN_FREE)


@app.route("/bass")
def bass_now():
    """The track playing, its analysis (unless the page holds it: ?have=) and
    the taps on it."""
    return jsonify({"ok": True, **_BASS.now_view(request.args.get("have", ""))})


@app.route("/bass/session", methods=["POST"])
def bass_session():
    """{"action": "start", "name": "..."} or {"action": "stop"}: only during a
    session are the tracks played fetched, kept and analysed."""
    body = request.get_json(silent=True) or {}
    if body.get("action") == "start":
        return jsonify({"ok": True, "session": _BASS.start_session(str(body.get("name") or "").strip())})
    if body.get("action") == "stop":
        return jsonify({"ok": True, "stopped": _BASS.stop_session()})
    return jsonify({"ok": False, "error": "action must be start or stop"}), 400


@app.route("/bass/tap", methods=["POST"])
def bass_tap():
    """{"verdict": "forward" | "between" | "back", "note": ""}, at the
    position heard now."""
    body = request.get_json(silent=True) or {}
    try:
        tap = _BASS.tap(str(body.get("verdict", "")), str(body.get("note") or ""))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    except LookupError as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    return jsonify({"ok": True, "tap": tap})


@app.route("/bass/tap/<int:tap_id>", methods=["POST"])
def bass_tap_note(tap_id):
    body = request.get_json(silent=True) or {}
    if not _BASS_STORE.set_note(tap_id, str(body.get("note") or "")):
        return jsonify({"ok": False, "error": "no such tap"}), 404
    return jsonify({"ok": True})


@app.route("/bass/tap/<int:tap_id>/delete", methods=["POST"])
def bass_tap_delete(tap_id):
    if not _BASS_STORE.delete_tap(tap_id):
        return jsonify({"ok": False, "error": "no such tap"}), 404
    return jsonify({"ok": True})


@app.route("/bass/reanalyse", methods=["POST"])
def bass_reanalyse():
    view = _BASS.now_view()
    if not view["track"]:
        return jsonify({"ok": False, "error": "nothing identifiable is playing"}), 409
    _BASS.reanalyse(view["track"]["id"])
    return jsonify({"ok": True})


@app.route("/bass/tracks")
def bass_tracks():
    """Analysed tracks to look at again: this box's and the other boxes'."""
    return jsonify({"ok": True, "tracks": _BASS.catalog(request.args.get("q", "")[:200])})


@app.route("/bass/track")
def bass_track():
    """One analysed track, as the card draws it: ?id=<track id>&origin=<box>."""
    view = _BASS.track_view(request.args.get("id", ""), request.args.get("origin", ""))
    if view is None:
        return jsonify({"ok": False, "error": "no such analysis"}), 404
    return jsonify({"ok": True, **view})


@app.route("/bass/track/reanalyse", methods=["POST"])
def bass_track_reanalyse():
    """{"id": <track id>}: this box's analysis of a track, done again by the
    current detector from the copy kept on the drive."""
    body = request.get_json(silent=True) or {}
    try:
        _BASS.reanalyse_kept(str(body.get("id", "")))
    except LookupError as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    return jsonify({"ok": True})


@app.route("/bass/recent")
def bass_recent():
    return jsonify({"ok": True, "analyses": _BASS_STORE.recent_analyses(),
                    "taps": _BASS_STORE.taps(limit=50), "sync": _dr_sync_status()})


@app.route("/drdb/identify", methods=["POST"])
def drdb_identify():
    """One version, scored against what is on the wire.

    The fingerprint is posted by the page rather than re-read here: a sweep
    walks the list one version at a time, and the track that was playing when
    it started is the one every version must be judged against."""
    guard = _drdb_guard()
    if guard:
        return guard
    body = request.get_json(silent=True) or {}
    try:
        album_id = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "no album id"}), 400
    playing = body.get("playing") or {}
    if not isinstance(playing, dict):
        return jsonify({"ok": False, "error": "bad fingerprint"}), 400
    # A page can post anything; nothing here is trusted for its size.
    fingerprint = {
        "title":    str(playing.get("title", ""))[:300],
        "album":    str(playing.get("album", ""))[:300],
        "year":     str(playing.get("year", ""))[:32],
        "label":    str(playing.get("label", ""))[:200],
        "disc":     playing.get("disc") if isinstance(playing.get("disc"), int) else None,
        "track_no": playing.get("track_no") if isinstance(playing.get("track_no"), int) else None,
        "duration": playing.get("duration") if isinstance(playing.get("duration"), (int, float)) else None,
        "rate":     playing.get("rate") if isinstance(playing.get("rate"), int) else None,
        "bits":     playing.get("bits") if isinstance(playing.get("bits"), int) else None,
        "channels": playing.get("channels") if isinstance(playing.get("channels"), int) else None,
    }
    try:
        album = _drdb().album(album_id)
    except DrDbError as error:
        return jsonify({"ok": False, "error": str(error)}), 502
    return jsonify({"ok": True, "album": album,
                    "match": drdb_identify_version(fingerprint, album)})


@app.route("/drdb/album/<int:album_id>")
def drdb_album(album_id):
    guard = _drdb_guard()
    if guard:
        return guard
    try:
        return jsonify({"ok": True, "album": _drdb().album(album_id)})
    except DrDbError as error:
        return jsonify({"ok": False, "error": str(error)}), 502


# name -> (when checked, running).  See _service_running.
_SERVICE_RUNNING_CACHE: dict[str, tuple[float, bool]] = {}
_SERVICE_RUNNING_TTL = 2.0


def _service_running(name: str) -> bool:
    """True if renderer service `name` is currently running.

    Remembered for _SERVICE_RUNNING_TTL seconds.  On FreeBSD one check forks
    `service onestatus` (about ten processes through the rc framework) and
    often `ps` as well, and the status endpoints ask on every request: the
    TUI every 3 s, a waiting /now every second, each one about both
    renderers.  That kept the server at about a quarter of a core with
    nothing playing.  _service_action forgets the service it acts on, so a
    check after a start or stop is always live; _service_running_now is one
    for callers that watch a service come up."""
    now = time.monotonic()
    cached = _SERVICE_RUNNING_CACHE.get(name)
    if cached and now - cached[0] < _SERVICE_RUNNING_TTL:
        return cached[1]
    running = _service_running_uncached(name)
    _SERVICE_RUNNING_CACHE[name] = (time.monotonic(), running)
    return running


def _service_running_now(name: str) -> bool:
    """_service_running, checked afresh rather than remembered."""
    _SERVICE_RUNNING_CACHE.pop(name, None)
    _forget_process_snapshots()
    return _service_running(name)


def _service_running_uncached(name: str) -> bool:
    """True if renderer service `name` is currently running.  Linux: systemd
    --user is-active.  FreeBSD: rc `onestatus` (works whether or not the service
    is enabled in rc.conf), falling back to a process check.

    `service <name> onestatus` was unreliable with older qobuzconnect2mpd rc
    scripts: their pidfile lived below a dedicated account's 0700 state dir and
    the panel could not traverse it.  Current installs run every renderer as
    AUDIO_USER and keep qobuzconnect2mpd's pidfiles under /var/run, but retain
    the process fallback so an upgrade cannot briefly mis-detect the old layout
    and let both mutually-exclusive renderers drive MPD at once.

    Process visibility is not privileged, so fall back to matching the running
    binary — both renderers install as <prefix>/bin/<service-name>, the same
    argv[0] their rc scripts use as `procname`.  Matching argv[0] rather than
    the whole line keeps daemon(8) wrappers and greps from counting as hits.
    """
    if _IS_LINUX:
        cmd = ["systemctl", "is-active", "--quiet", name]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                               env=_env())
            return r.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False
    try:
        r = subprocess.run(["service", name, "onestatus"],
                           capture_output=True, text=True, timeout=10,
                           env=_env())
        if r.returncode == 0:
            return True
    except (subprocess.TimeoutExpired, OSError):
        pass
    return _proc_running(name)


def _proc_running(binname: str) -> bool:
    """True if a process whose argv[0] basename is `binname` is running.
    Unprivileged and config-free — see _service_running for why the rc status
    check alone is not trustworthy."""
    for line in _ps_arg_lines():
        try:
            argv = shlex.split(line)
        except ValueError:
            argv = line.split()
        if argv and os.path.basename(argv[0]) == binname:
            return True
    return False


def _service_action(name: str, action: str):
    """Start or stop renderer service `name`.  `action` is the FreeBSD verb
    (onestart / onestop); on Linux it maps to `sudo systemctl start|stop`
    (a system unit with User=@AUDIO_USER@, not user scope — needs the scoped
    sudoers grant documented in omdrc-ctrl/README.md, the same shape FreeBSD
    already needs for `service <name> onestart|onestop`)."""
    if _IS_LINUX:
        verb = "start" if action == "onestart" else "stop"
        # The sudoers grant (etc/sudoers.d/omdrcctrl-renderer.in) names the
        # units as "<name>.service", and sudo matches arguments verbatim.
        unit = name if "." in name else name + ".service"
        cmd = ["sudo", "systemctl", verb, unit]
    else:
        cmd = ["sudo", "service", name, action]
    _SERVICE_RUNNING_CACHE.pop(name, None)
    _forget_process_snapshots()
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                              env=_env())
    finally:
        # A check that ran while the action did may already be out of date.
        _SERVICE_RUNNING_CACHE.pop(name, None)
        _forget_process_snapshots()


def _resolve_mpd_port() -> str | None:
    """Best-effort MPD port from the common default config locations (Linux and
    FreeBSD).  Returns None to let mpc fall back to its own default."""
    for p in ("/usr/local/etc/open-media-drc/musicpd.conf",
              "/usr/local/etc/musicpd.conf",
              "/usr/local/etc/mpd.conf",
              "/etc/mpd.conf",
              os.path.expanduser("~/.config/mpd/mpd.conf"),
              os.path.expanduser("~/.mpdconf")):
        if os.path.isfile(p):
            return _mpd_port_from_conf(p)
    return None


def _mpd_music_config() -> tuple[str | None, str | None]:
    """(music root, the MPD configuration file that names it) for the local collection."""
    for p in ("/usr/local/etc/open-media-drc/musicpd.conf",
              "/usr/local/etc/musicpd.conf", "/usr/local/etc/mpd.conf",
              "/etc/mpd.conf", os.path.expanduser("~/.config/mpd/mpd.conf"),
              os.path.expanduser("~/.mpdconf")):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    match = re.match(r'^\s*music_directory\s+(?:"([^"]+)"|(\S+))', line)
                    if match:
                        return os.path.expanduser(match.group(1) or match.group(2)), p
        except OSError:
            continue
    return None, None


def _resolve_mpd_music_directory() -> str | None:
    """Return MPD's configured music root for local collection metadata."""
    return _mpd_music_config()[0]


def _mpc_quiesce():
    """Stop playback and clear the queue so the incoming renderer starts from a
    clean MPD state.  Best-effort: failures are ignored (MPD may be down)."""
    cmd = _mpc_client()
    if not cmd:
        return
    port = _resolve_mpd_port()
    base = cmd + (["-p", str(port)] if port else [])
    for action in ("stop", "clear"):
        try:
            subprocess.run(base + [action],
                           capture_output=True, text=True, timeout=5, env=_env())
        except (subprocess.TimeoutExpired, OSError):
            pass


@app.route("/qconnect/services")
def qconnect_services():
    """Running state of the two mutually-exclusive renderers — used to keep the
    web UI toggle in sync with reality.

    `remembered` is what the toggle last recorded (None until it is first used);
    `boot` is the renderer the boot service would actually bring up on the NEXT
    reboot, which is the remembered one or, when nothing is recorded yet, the
    default the helper falls back to — `boot_is_default` says which of the two
    it is.  Neither field says anything about what the *last* boot started: the
    panel must word it as a statement about the next one."""
    remembered = _read_state_str(_RENDERER_STATE_FILE)
    if remembered not in SWITCHABLE_SERVICES:
        remembered = None       # unset, or a stale name the helper would ignore
    # The temporary `-L` callback receiver has the same argv[0] as the normal
    # daemon, so the process fallback in _service_running() can see it.  It is
    # not an active renderer and must not light the qobuzconnect2mpd toggle.
    qconnect_running = (_service_running(QCONNECT_SERVICE) and
                        not _qconnect_oauth_active())
    return jsonify({
        "ok":               True,
        "qobuzconnect2mpd": qconnect_running,
        "upmpdcli":         _service_running(UPMPDCLI_SERVICE),
        "remembered":       remembered,
        "boot":             remembered or RENDERER_BOOT_DEFAULT,
        "boot_is_default":  remembered is None,
    })


@app.route("/qconnect/switch", methods=["POST"])
def qconnect_switch():
    """Switch the active renderer: stop the other service, then start the
    target.  Body: {"target": "qobuzconnect2mpd"|"upmpdcli"}."""
    data   = request.get_json(silent=True) or {}
    target = data.get("target")
    if target not in SWITCHABLE_SERVICES:
        return jsonify({"ok": False, "error": "invalid target"}), 400
    if target == QCONNECT_SERVICE and _qconnect_oauth_active():
        return jsonify({"ok": False,
                        "error": "qobuzconnect2mpd sign-in is still in progress"}), 409
    ok, error = _activate_renderer(target)
    if ok:
        return jsonify({"ok": True, "active": target})
    # A toast is gone in three seconds and cannot hold a linker error.  Send the
    # evidence with the failure so the card can show what actually went wrong,
    # and name its source so the reader can go and read the rest of it.
    source = _renderer_log_source(target)
    detail, log_label, log_path = _renderer_failure_detail(target, source)
    return jsonify({"ok": False, "error": error, "renderer": target,
                    "detail": detail, "log_source": source["id"],
                    "log_label": log_label, "log_path": log_path})


def _renderer_failure_detail(target: str, source: dict) -> tuple[str, str, str]:
    """Evidence for a renderer that would not start, as (detail, label, path).

    The renderer's own log is the right place to look once its binary is
    running, but a start that fails before that says so only to the service
    manager — and an unchanged log tail from the previous run reads as if it
    were about this attempt.  When both have something to say, show both under
    headings and leave label/path empty: the card's footer names a single
    source, and it would be naming the wrong one for half of the text."""
    report = _service_failure_report(target)
    tail   = _renderer_log_tail(target)
    if report and tail:
        return (f"── systemd {target} ──\n{report}\n\n"
                f"── {source['path']} ──\n{tail}"), "", ""
    if report:
        return report, "", ""
    return tail, source["label"], source["path"]


# How long a renderer gets to show up in the process table after its service
# script returns.  Both are launched via daemon(8), so "started" and "running"
# are not the same event; a second or two covers the gap without making a
# genuine failure feel like a hang.
RENDERER_START_TIMEOUT = 5.0

# How long it then has to stay there.  A renderer that dies at exec — a unit
# naming a binary that moved, a missing shared library — is *running* for the
# few milliseconds before the service manager reaps it, and a Restart= rule
# then flips it between up and down for as long as you care to watch.  A single
# sample lands inside one of those windows often enough that dead renderers
# were reported as successful switches, so the switch has to see it still up
# after this long as well.
#
# The value is set by how late a renderer can still fail, not by how quickly it
# starts: both of these connect to MPD and then to their cloud service before
# they know whether they can run at all.  qobuzconnect2mpd reaches its
# authentication verdict — and exits — about four seconds in, which a shorter
# window walked straight past.  It also has to clear a systemd RestartSec so a
# restart loop always shows itself as a gap.  Every switch pays it, but only on
# the way to success: a failure ends the wait as soon as the service drops.
RENDERER_SETTLE = 6.0


def _await_service(name: str, timeout: float, settle: float = 0.0) -> bool:
    """True once `name` is running and has stayed running for `settle` seconds.
    False if it never turns up within `timeout`, or if it turns up and falls
    over again while settling."""
    deadline = time.monotonic() + timeout
    while not _service_running_now(name):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    settled_at = time.monotonic() + settle
    while time.monotonic() < settled_at:
        time.sleep(0.25)
        if not _service_running_now(name):
            return False
    return True


def _service_failure_report(name: str) -> str:
    """What systemd says about a renderer that would not stay up.  A start that
    fails before the binary runs — an ExecStart naming a binary that is not
    there, a unit that will not load — writes nothing to the renderer's own
    log, and systemd's status carries both the exit status and the journal
    lines that name the cause.

    Linux only: FreeBSD's `service onestatus` answers "is not running", which
    is what the caller already knows, so there it is the log that has to speak
    and this stays empty."""
    if not _IS_LINUX:
        return ""
    try:
        r = subprocess.run(
            ["systemctl", "status", "--no-pager", "--lines=20", name],
            capture_output=True, text=True, timeout=10, env=_env())
    except (subprocess.TimeoutExpired, OSError) as e:
        return str(e)
    return (r.stdout or r.stderr).strip()


def _activate_renderer(target: str) -> tuple[bool, str]:
    """Stop the other renderer, start `target`, and remember it for boot.

    Shared by the ordinary renderer toggle and qobuzconnect2mpd's OAuth worker:
    after `-L` caches the token, the background worker completes the same safe
    switch the listener would otherwise have to perform by hand.
    """
    other = UPMPDCLI_SERVICE if target == QCONNECT_SERVICE else QCONNECT_SERVICE
    try:
        # Stop the active one before starting the next.  The stop is issued
        # unconditionally rather than gated on _service_running(): a status
        # check that wrongly reports "not running" would otherwise skip it and
        # leave both renderers driving MPD.  onestop on an already-stopped
        # service exits non-zero, so what counts is the state afterwards.
        _service_action(other, "onestop")
        if _service_running(other):
            return False, f"could not stop {other}"
        # Leave MPD in a clean state for the incoming renderer.
        _mpc_quiesce()
        started = None
        if not _service_running(target):
            started = _service_action(target, "onestart")
            if started.returncode != 0:
                return False, (f"starting {target}: "
                               f"{(started.stderr or started.stdout).strip()}")
        # A zero exit only means the service script ran.  Both renderers are
        # started through daemon(8), which forks and reports success before the
        # binary has done anything — a renderer that dies immediately (a missing
        # shared library, an ExecStart naming a binary that moved) looked
        # exactly like a successful switch.  Confirm it is there and stays
        # there, and if it does not, say so with the evidence.
        #
        # Checked even when the start above was skipped: "already running" is
        # exactly what a renderer in a restart loop looks like from a single
        # sample, and skipping the check turned that into a switch that
        # reported success without having done anything at all.
        if not _await_service(target, RENDERER_START_TIMEOUT, RENDERER_SETTLE):
            detail = ((started.stderr or started.stdout).strip()
                      if started else "")
            return False, (f"{target} would not stay running"
                           + (f": {detail}" if detail else ""))
        # Remember the choice for the next boot.  Written only once the switch
        # has actually succeeded, so a failed switch does not arm the boot
        # service with a renderer that would not start.
        _write_state_str(_RENDERER_STATE_FILE, target)
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except OSError as e:
        return False, str(e)


@app.route("/qconnect/restart", methods=["POST"])
def qconnect_restart():
    try:
        r = _service_action(QCONNECT_SERVICE, "onestop")
        if r.returncode != 0:
            return jsonify({"ok": False, "error": (r.stderr or r.stdout).strip()})
        r = _service_action(QCONNECT_SERVICE, "onestart")
        if r.returncode != 0:
            return jsonify({"ok": False, "error": (r.stderr or r.stdout).strip()})
        return jsonify({"ok": True})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)})


# Which log the Renderer card shows, per renderer.  Ids refer to LOG_SOURCES,
# so a [logs] section that moves a path is followed here too; the first id that
# resolves wins.  upmpdcli's own log records what it did once it was up, but a
# renderer that dies on startup says why on the inherited stderr its service
# script captures — the console log — so that one comes first.
RENDERER_LOG_SOURCES = {
    QCONNECT_SERVICE: ("qobuzconnect2mpd",),
    UPMPDCLI_SERVICE: ("upmpdcli-console", "upmpdcli"),
}


def _renderer_log_source(renderer: str) -> dict:
    """Log source for `renderer`: {id, label, path}.  Falls back to
    qobuzconnect2mpd's log, which is what this route always used to serve."""
    for source_id in RENDERER_LOG_SOURCES.get(renderer, ()):
        source = _log_source(source_id)
        if source:
            return source
    return {"id": QCONNECT_SERVICE, "label": QCONNECT_SERVICE,
            "path": QCONNECT_LOG_FILE}


def _current_renderer() -> str:
    """The renderer the card is about: the one running, else the one the boot
    service would start.  Used when the caller does not name one."""
    for name in SWITCHABLE_SERVICES:
        if _service_running(name):
            return name
    return _read_state_str(_RENDERER_STATE_FILE) or RENDERER_BOOT_DEFAULT


def _renderer_log_tail(renderer: str, limit: int = 4000) -> str:
    """Last few KB of `renderer`'s log — the evidence for why it would not
    start.  Empty when there is no log to read."""
    try:
        text, _ = _tail_text(_renderer_log_source(renderer)["path"], limit)
    except OSError:
        return ""
    return text.strip()


@app.route("/qconnect/log")
def qconnect_log():
    """The active renderer's log.  `?renderer=` picks one explicitly — the card
    asks for the renderer it is displaying, so a failed switch can show the log
    that explains it rather than the other renderer's."""
    renderer = request.args.get("renderer", "")
    if renderer not in SWITCHABLE_SERVICES:
        renderer = _current_renderer()
    source = _renderer_log_source(renderer)
    meta = {"renderer": renderer, "source": source["id"],
            "label": source["label"], "path": source["path"]}
    try:
        with open(source["path"], encoding="utf-8", errors="replace") as f:
            content = f.read()
        return jsonify({"ok": True, "content": content, **meta})
    except FileNotFoundError:
        return jsonify({"ok": True, "content": "(log file not found)", **meta})
    except OSError as e:
        return jsonify({"ok": False, "content": str(e), **meta})


# ── log viewer + log alerts ──────────────────────────────────────────────────

def _log_source(source_id: str) -> dict | None:
    return next((s for s in LOG_SOURCES if s["id"] == source_id), None)


def _log_stat(path: str) -> dict:
    try:
        st = os.stat(path)
        return {"exists": True, "size": st.st_size, "mtime": int(st.st_mtime)}
    except OSError:
        return {"exists": False, "size": 0, "mtime": None}


def _source_lines(source: dict, cache: dict[str, list[str]]) -> list[str]:
    if source["id"] not in cache:
        try:
            text, _ = _tail_text(source["path"], LOG_SCAN_BYTES)
        except OSError:
            text = ""
        cache[source["id"]] = text.splitlines()
    return cache[source["id"]]


def _rule_applies(rule: dict, source_id: str) -> bool:
    return not rule["sources"] or source_id in rule["sources"]


def _rule_settled_by_file(rule: dict) -> bool:
    """True when a file on disk contradicts the rule outright.

    Ordering in a log is a proxy; some conditions have a fact behind them.  A
    rule that names `clears_file` is not raised while that file matches
    `clears_file_pattern`, whatever a stale tail still says — which is how a
    stored Qobuz token silences "OAuth initialisation not done" without waiting
    for the log to be rewritten.  Use it only where the file *is* the subject of
    the log line: a token Qobuz refuses is a different condition, and the rule
    for that one deliberately has no file check."""
    if rule.get("clears_file_regex") is None:
        return False
    path = rule.get("clears_file", "")
    if path == _QOBUZ_TOKEN_PLACEHOLDER:
        path = _qobuz_cache_config()
    return bool(path) and bool(rule["clears_file_regex"].search(_read_text_quietly(path)))


def _scan_log_alerts() -> list[dict]:
    """Evaluate every rule against every source it applies to.

    A rule is active when the last line matching `pattern` is newer than the
    last line matching `clears` — so a failure that a later restart fixed (and a
    success that a later failure undid) both stop being reported, without the
    app having to keep any state of its own."""
    cache: dict[str, list[str]] = {}
    running: dict[str, bool] = {}
    active = []
    for rule in LOG_ALERTS:
        if _rule_settled_by_file(rule):
            continue
        # A rule that names a `service` is speaking for that program, and its
        # log outlives it.  With the service stopped the log is last week's
        # news: worth showing, not worth demanding anything about — so a
        # failure is reported as info, and a success is not reported at all
        # (nothing is connected while nothing is running).
        service = rule.get("service", "")
        if service and service not in running:
            running[service] = _service_running(service)
            if service == QCONNECT_SERVICE and _qconnect_oauth_active():
                running[service] = False
        idle = bool(service) and not running[service]
        if idle and rule["severity"] == "ok":
            continue
        severity = "info" if idle else rule["severity"]
        for source in LOG_SOURCES:
            if not _rule_applies(rule, source["id"]):
                continue
            lines = _source_lines(source, cache)
            hits = [i for i, line in enumerate(lines) if rule["regex"].search(line)]
            if not hits:
                continue
            if rule["clears_regex"] is not None:
                cleared = [i for i, line in enumerate(lines)
                           if rule["clears_regex"].search(line)]
                if cleared and cleared[-1] > hits[-1]:
                    continue
            line = lines[hits[-1]].strip()
            stat = _log_stat(source["path"])
            active.append({
                "id":           rule["id"],
                "severity":     severity,
                "service":      service,
                "service_running": running.get(service, True) if service else True,
                "message":      rule["message"],
                "hint":         rule["hint"],
                "source":       source["id"],
                "source_label": source["label"],
                "line":         line[:400],
                "action":       rule.get("action", ""),
                "count":        len(hits),
                "at":           stat["mtime"],
                # Changes whenever the matched line or its repeat count does, so
                # the browser can re-raise a dismissed alert on a fresh hit.
                "key": hashlib.sha1(
                    f"{rule['id']}|{source['id']}|{line}|{len(hits)}".encode()
                ).hexdigest()[:16],
            })
    order = {s: i for i, s in enumerate(("error", "warn", "info", "ok"))}
    active.sort(key=lambda a: (order.get(a["severity"], 9), a["id"], a["source"]))
    return active


def _log_source_summary() -> list[dict]:
    return [dict(s, **_log_stat(s["path"])) for s in LOG_SOURCES]


@app.route("/logs/sources")
def logs_sources():
    return jsonify({"ok": True, "sources": _log_source_summary()})


@app.route("/logs/tail")
def logs_tail():
    """Tail of one configured log, with the indices of the lines that trip an
    alert rule so the viewer can mark them."""
    source = _log_source(request.args.get("source", ""))
    if source is None:
        return jsonify({"ok": False, "error": "unknown log source"}), 404
    try:
        limit = int(request.args.get("bytes", LOG_TAIL_BYTES))
    except ValueError:
        limit = LOG_TAIL_BYTES
    limit = max(4096, min(LOG_TAIL_BYTES, limit))
    stat = _log_stat(source["path"])
    try:
        content, truncated = _tail_text(source["path"], limit)
    except FileNotFoundError:
        return jsonify({"ok": True, "id": source["id"], "path": source["path"],
                        "content": "", "truncated": False, "matches": [], **stat})
    except OSError as e:
        return jsonify({"ok": False, "error": str(e), "id": source["id"],
                        "path": source["path"]})
    rules = [r for r in LOG_ALERTS
             if _rule_applies(r, source["id"]) and r["severity"] != "ok"]
    matches = [i for i, line in enumerate(content.splitlines())
               if any(r["regex"].search(line) for r in rules)]
    return jsonify({"ok": True, "id": source["id"], "label": source["label"],
                    "path": source["path"], "content": content,
                    "truncated": truncated, "matches": matches, **stat})


@app.route("/logs/alerts")
def logs_alerts():
    # status_sources are the logs the `ok` rules read: when none of them has
    # matched, the UI needs those to say whether the status is simply quiet or
    # the log it would come from has not been written yet.
    watched = {s for r in LOG_ALERTS if r["severity"] == "ok" for s in r["sources"]}

    summary = _log_source_summary()
    return jsonify({
        "ok": True,
        "alerts": _scan_log_alerts(),
        "sources": summary,
        "status_sources": [s for s in summary if not watched or s["id"] in watched],
    })




def _cdin_stats_fields(body: str) -> dict:
    """The numbers out of one `[stats]` line (cdin/src/main.c formats it).

    The line is ~200 characters of which two decide whether anything is wrong:
    how much margin is left (`lead`) and how much of it has already run out
    (`starves`).  The rest is context.  Anything the line does not carry is
    absent from the result rather than zero — a capture-only run has no lead at
    all, and reporting that as `lead 0` would read as a fault."""
    f: dict = {}
    if "capture-only" in body:
        f["measure_only"] = True

    m = re.search(r"\blead (\d+) ms"
                  r"(?: \(min (\d+), max (\d+)(?:, target (\d+))?\))?", body)
    if m:
        f["lead_ms"] = int(m.group(1))
        if m.group(2):
            f["lead_min_ms"] = int(m.group(2))
            f["lead_max_ms"] = int(m.group(3))
        # The lead the bridge was configured to hold, when it publishes one.
        # Absent from the FreeBSD daemon, which is why it is optional here.
        if m.group(4):
            f["lead_target_ms"] = int(m.group(4))

    # The drift field is prose with a number in it, and it has more states than
    # "a number": it settles, it is anchored, and it is thrown away whenever the
    # lead moves for a reason that is not the clocks.
    m = re.search(r"\bdrift ([+-][\d.]+) ppm", body)
    if m:
        f["drift_ppm"] = float(m.group(1))
    elif re.search(r"\bdrift ~0 ppm", body):
        f["drift_ppm"] = 0.0
    elif re.search(r"\bdrift settling", body):
        f["drift_settling"] = True
    elif re.search(r"\bdrift ref (?:set|dropped)", body):
        f["drift_settling"] = True
    m = re.search(r"\b(lead drains|ring fills) in (\d+) h", body)
    if m:
        f["horizon_what"] = m.group(1)
        f["horizon_h"] = int(m.group(2))

    # Which way the disc is going: through the convolver, or straight to the
    # DAC because the chain was down when the bridge started.  Absent from the
    # FreeBSD daemon's line, and absent means "not said" rather than "direct".
    m = re.search(r"\bpath (drc|direct)\b", body)
    if m:
        f["path"] = m.group(1)

    for key, pattern in (("drops_bytes", r"\bdrops (\d+) B"),
                         ("starves",     r"\bstarves (\d+)"),
                         ("dropouts",    r"\bdropouts (\d+)"),
                         ("rig_stalls",  r"\brig stalls (\d+)"),
                         ("rig_slips",   r"\bslips (\d+)"),
                         ("up_s",        r"\bup (\d+) s")):
        m = re.search(pattern, body)
        if m:
            f[key] = int(m.group(1))
    for key, pattern in (("in_hz", r"\bin ([\d.]+) Hz"),
                         ("out_hz", r"\bout ([\d.]+) Hz")):
        m = re.search(pattern, body)
        if m:
            f[key] = float(m.group(1))
    m = re.search(r"\bsilence (\d+%|n/a)", body)
    if m:
        f["silence"] = m.group(1)
    # The spectrum tap appears only while the analyzer is actually reading the
    # FIFO (cdin/src/main.c), so its presence is the signal: absent means the
    # tap is idle or not configured, which is the normal case and not a fault.
    m = re.search(r"\bspectrum (\d+) B dropped (\d+) B", body)
    if m:
        f["spectrum_attached"] = True
        f["spectrum_bytes"] = int(m.group(1))
        f["spectrum_dropped_bytes"] = int(m.group(2))
    return f


def _cdin_uptime(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds // 3600} h {seconds % 3600 // 60:02d} m"
    if seconds >= 60:
        return f"{seconds // 60} m {seconds % 60:02d} s"
    return f"{seconds} s"


def _cdin_plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _cdin_readout(status: dict) -> tuple[list, list]:
    """The chips and the problem list the card shows instead of the raw line.

    A chip is a measurement; a problem is a measurement that has already cost
    something audible.  They are separate because `starves 0` is worth a glance
    and `starves 3` is worth a sentence: three dropouts happened, they are in
    the past, and no live status line would ever mention them again."""
    f = status.get("stats_fields") or {}
    metrics: list[dict] = []
    problems: list[dict] = []

    def chip(key, label, value, level="ok"):
        metrics.append({"key": key, "label": label, "value": value, "level": level})

    if "lead_ms" in f:
        lead = f["lead_ms"]
        # "Low" only means anything against the lead the bridge is holding on
        # purpose.  The FreeBSD daemon keeps a seconds-scale ring and publishes
        # no target, so its absolute floor stays: a 2 s lead down to 250 ms has
        # been eaten and a seek will starve.  The Linux bridge corrects drift
        # continuously and asks for ~200 ms by design, so that same floor
        # condemned every healthy run — a warning that is always on is one
        # nobody reads when it finally means something.
        target = f.get("lead_target_ms")
        low = lead < target // 2 if target else lead < 250
        value = f"{lead} ms"
        if target:
            value += f" of {target}"
        if "lead_min_ms" in f:
            value += f" (min {f['lead_min_ms']})"
        chip("lead", "buffer", value, "warn" if low else "ok")
        if low:
            text = f"lead down to {lead} ms"
            text += (f" of the {target} ms it holds" if target else "")
            problems.append({"level": "warn", "text":
                text + " — nothing left to absorb a transport seek"})

    if f.get("path") == "unknown":
        chip("path", "path", "DRC unverified", "warn")
    elif f.get("path"):
        # Not an alarm: bridging straight to the DAC is a legitimate mode, and
        # the bridge already logged a warning when it chose it.  It is a chip
        # so the answer is on the card at a glance instead of inferred from an
        # ALSA device name in the ends row.
        drc = f["path"] == "drc"
        chip("path", "path", "through DRC" if drc else "direct to DAC",
             "ok" if drc else "warn")

    if "drift_ppm" in f:
        value = f"{f['drift_ppm']:+.1f} ppm"
        if "horizon_h" in f:
            what = "drains" if f.get("horizon_what") == "lead drains" else "fills"
            value += f", {what} in {f['horizon_h']} h"
        chip("drift", "drift", value)
    elif f.get("drift_settling"):
        chip("drift", "drift", "settling", "muted")

    starves = f.get("starves")
    if starves is not None:
        chip("starves", "underruns", str(starves), "warn" if starves else "ok")
        if starves:
            problems.append({"level": "warn", "text":
                f"{_cdin_plural(starves, 'underrun')} — possible dropout "
                "while an audio signal is present"})

    drops = f.get("drops_bytes")
    if drops is not None:
        chip("drops", "dropped", f"{drops} B", "error" if drops else "ok")
        if drops:
            problems.append({"level": "error", "text":
                f"{drops} B discarded — the ring filled up, one discontinuity per drop"})

    if f.get("silence"):
        chip("silence", "silence", f["silence"], "muted")
    if "up_s" in f:
        chip("up", "up", _cdin_uptime(f["up_s"]), "muted")

    if f.get("dropouts"):
        # Scripted carrier drops (the test rig).  Deliberate, and the lead they
        # cost is the measurement — never a fault.
        problems.append({"level": "info", "text":
            f"{_cdin_plural(f['dropouts'], 'carrier dropout')} absorbed by the lead"})
    if f.get("rig_stalls") or f.get("rig_slips"):
        problems.append({"level": "warn", "text":
            f"the source medium could not keep up (stalls {f.get('rig_stalls', 0)}, "
            f"slips {f.get('rig_slips', 0)}) — a property of the test rig, not the bridge"})

    for end in (status["capture"], status["output"]):
        if end["available"] is False:
            problems.append({"level": "error", "text":
                f"{end['label']} {end['path']} cannot be opened"
                + (f" — {end['error']}" if end["error"] else "")})

    return metrics, problems


def _cdin_log_source_id() -> str:
    """The [logs] id that points at the daemon's log, so the card's Log button
    can open the whole thing in the Logs card instead of duplicating a viewer.
    Empty when the log is not listed there — then there is nothing to open."""
    target = os.path.abspath(CDIN_LOG_FILE)
    for src in LOG_SOURCES:
        if os.path.abspath(src["path"]) == target:
            return src["id"]
    return ""


def _cdin_blank_end(kind: str) -> dict:
    """An end of the bridge before the log has said anything about it.

    `available` is None rather than False on purpose: "not known yet" and
    "known to be broken" are different answers, and only the second one is a
    red light.  A daemon that has just started, or one whose log was rotated
    out from under it, is in the first."""
    return {"kind": kind, "label": _CDIN_DEVICE_LABEL[kind], "path": "",
            "available": None, "error": "", "held": False, "at": ""}


def _cdin_status() -> dict:
    """Read the daemon's log and reduce it to what the card shows.

    Errors and the current status are treated differently on purpose.  A
    failure is an EVENT — it happened, it is worth keeping, and it stays in the
    list in red even after the condition clears, because "the output was
    missing for ten minutes this morning" is exactly the thing a live status
    line cannot tell you.  Everything healthy is a STATE, so only its most
    recent line is kept: a hundred identical "state playing" lines say no more
    than one, and would push the failures off the top."""
    running = _process_running(CDIN_PROCESS)
    stat = _log_stat(CDIN_LOG_FILE)
    status = {
        "ok": True,
        "enabled": CDIN_ENABLED,
        "running": running,
        "process": CDIN_PROCESS,
        "service": CDIN_SERVICE,
        "log": dict(stat, path=CDIN_LOG_FILE),
        "state": "",
        "state_why": "",
        "capture": _cdin_blank_end("capture"),
        "output": _cdin_blank_end("playback"),
        "stats": "",
        "stats_at": "",
        "stats_fields": {},
        "metrics": [],
        "problems": [],
        "events": [],
        "last_error": None,
        "truncated": False,
        "led": "idle",
        "summary": "",
        # `active` is the card's own question, and it is narrower than
        # `running`: is a disc playing THROUGH the bridge right now?  That is
        # what decides whether the card is worth the screen space it takes.
        "active": False,
        # The rate of the bridge's most recent start, 0 until it has logged
        # one.  Read by the spectrum analyzer, which must FFT at the rate the
        # samples were captured at rather than at a configured constant.
        "rate": 0,
        # Which input that start was for ("cdin"), "" for a bridge nobody
        # selected.  Read by the DRC card to name the engaged input.
        "source": "",
        "source_label": "",
        "control": CDIN_CONTROL,
        "control_start": CDIN_CONTROL_START,
    }

    try:
        text, _ = _tail_text(CDIN_LOG_FILE, CDIN_SCAN_BYTES)
    except OSError:
        text = ""
    if not text:
        status["summary"] = ("no log yet at " + CDIN_LOG_FILE) if running \
            else "not running"
        return status

    ends = {"capture": status["capture"], "playback": status["output"]}
    errors: list[dict] = []       # kept: every failure in the window
    current: dict | None = None   # replaced: the newest healthy line
    dropped = 0

    for index, raw in enumerate(text.splitlines()):
        m = _CDIN_LINE.match(raw)
        if m is None:
            continue
        ts, level, msg = m.group("ts"), m.group("lvl"), m.group("msg")
        if level == "DBG":
            continue

        start = _CDIN_START.match(msg)
        if start is not None:
            # A restart: the ends are whatever the new run finds them to be,
            # not what the old one left behind.
            for kind, key in (("capture", "inpath"), ("playback", "outpath")):
                ends[kind].update(_cdin_blank_end(kind))
                ends[kind]["path"] = start.group(key)
            try:
                status["rate"] = int(start.group("rate"))
            except (TypeError, ValueError):
                status["rate"] = 0
            # A restart re-declares its source on the line below, or does not
            # declare one; either way the previous run's answer is stale.
            status["source"] = status["source_label"] = ""

        source = _CDIN_SOURCE.match(msg)
        if source is not None:
            status["source"] = source.group("source")
            status["source_label"] = CDIN_SOURCE_LABELS.get(
                status["source"], status["source"])

        stats = _CDIN_STATS.match(msg)
        if stats is not None:
            status["stats"] = stats.group("body")
            status["stats_at"] = ts
            continue

        event = {"at": ts, "text": msg, "severity": "info", "index": index}

        device = _CDIN_DEVICE.match(msg)
        state = _CDIN_STATE.match(msg)
        if device is not None:
            end = ends[device.group("dev")]
            what = device.group("what")
            end["path"] = device.group("path")
            end["at"] = ts
            if what == "unavailable":
                end["available"] = False
                end["error"] = device.group("rest").strip()
            elif what == "available":
                end["available"] = True
                end["error"] = ""
            elif what == "acquired":
                end["held"] = True
                end["available"] = True
            else:                       # released
                end["held"] = False
        elif state is not None:
            status["state"] = state.group("state")
            status["state_why"] = state.group("why")

        if level == "ERR":
            event["severity"] = "error"
        elif level == "WRN":
            event["severity"] = "warn"
        elif device is not None or state is not None:
            event["severity"] = "ok"

        if event["severity"] in ("error", "warn"):
            errors.append(event)
            if len(errors) > CDIN_MAX_EVENTS:
                errors.pop(0)
                dropped += 1
        elif event["severity"] == "ok":
            current = event

    # Chronological, with the healthy line wherever it actually belongs: it is
    # last when nothing has gone wrong since, and not last when something has.
    events = errors + ([current] if current is not None else [])
    events.sort(key=lambda e: e["index"])
    for e in events:
        e.pop("index", None)
    status["events"] = events
    status["truncated"] = dropped > 0
    # The newest failure, kept apart from the list so the card can put it on one
    # red line without the reader having to scan for it.  It survives the
    # condition clearing, which is the whole point of keeping failures at all —
    # so the only thing that takes it down is the reader saying they have read
    # it.  That is a watermark, not a flag: anything newer than the dismissed
    # timestamp still shows, and the events list below keeps the history either
    # way.  Dismissing is a note about the READER, not about the daemon.
    newest = errors[-1] if errors else None
    acked = _read_state_str(_CDIN_ACK_FILE)
    status["last_error"] = None if (
        newest is not None and acked is not None
        and newest["at"] <= acked) else newest

    if status["stats"]:
        status["stats_fields"] = _cdin_stats_fields(status["stats"])
    if _IS_LINUX:
        # A previous stats line can survive an output change or a stopped unit.
        status["stats_fields"]["path"] = (_capture_route(_active_brutefir_conf(), selected=True)
                                          if running else "")
    status["led"], status["summary"] = _cdin_verdict(status)
    status["active"] = bool(running and status["state"] == "playing")
    status["metrics"], status["problems"] = _cdin_readout(status)
    return status


def _cdin_verdict(status: dict) -> tuple[str, str]:
    """The LED and the one line beside it.

    The daemon's log outlives the daemon, so a stopped bridge is reported as
    idle rather than broken however alarming its last lines are — the same rule
    the [alert:*] rules apply to a stopped renderer.  Nothing is unavailable
    when nothing is trying to open it."""
    if not status["running"]:
        return "idle", "not running"

    down = [end for end in (status["capture"], status["output"])
            if end["available"] is False]
    if down:
        which = " and ".join(e["label"] for e in down)
        why = next((e["error"] for e in down if e["error"]), "")
        # "(retrying every 2 s)" is true of every one of these and says nothing
        # about this one; the full line is still in the event list below.
        why = re.sub(r"\s*\([^()]*\)\s*$", "", why)
        return "red", f"{which} unavailable" + (f" — {why}" if why else "")

    if status["state"] == "playing":
        # Which path the disc is taking belongs here rather than only in the
        # chips: "playing" alone reads the same whether the room correction is
        # in the path or not, and that is the one difference a listener can
        # hear without being able to see it.
        path = (status.get("stats_fields") or {}).get("path")
        if path == "unknown":
            return "yellow", "playing — DRC route unverified"
        if path == "drc":
            return "green", "playing through DRC — audio on the wire"
        if path == "direct":
            return "green", "playing straight to the DAC — no room correction"
        return "green", "playing — audio on the wire"
    if status["state"] == "idle":
        return "green", "idle — waiting for audio, output released"
    if status["state"] == "no-carrier":
        # Not red.  A CD player that is switched off drops the S/PDIF carrier,
        # and the daemon parking in no-carrier is it working correctly — the
        # output is released and MPD has the chain.  A carrier loss that IS a
        # fault (the interface gone, the device refusing to open) shows up as
        # `available is False` and was already caught above, in red.
        return "idle", "no carrier — " + (status["state_why"] or "nothing on the wire")
    if any(end["available"] is None for end in (status["capture"], status["output"])):
        return "idle", "starting up"
    return "green", "running"


@app.route("/cdin/status")
def cdin_status():
    if not CDIN_ENABLED:
        return jsonify({"ok": True, "enabled": False})
    return jsonify(_cdin_status())


_CDIN_AT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


@app.route("/cdin/dismiss", methods=["POST"])
def cdin_dismiss():
    """Take the standing red line down, without touching the log.

    Clearing the log itself would be the obvious way and is the wrong one: the
    card reads the daemon's CURRENT state out of those same lines, so
    truncating the file to hide an old failure would also blank the state, the
    device rows and the stats — the card would go blind to hide one sentence.
    Nothing is deleted here.  We record which failure the reader has seen, and
    anything newer than it still comes through.

    The client sends the timestamp it is actually looking at, so a failure that
    arrives between the render and the click is not swept up with it; falling
    back to the newest known failure only covers a client that sends nothing.
    """
    if not CDIN_ENABLED:
        return jsonify({"ok": False, "error": "the CD input card is disabled"})

    at = (request.get_json(silent=True) or {}).get("at")
    if at is not None and not _CDIN_AT.match(str(at).strip()):
        return jsonify({"ok": False, "error": "not a log timestamp"}), 400
    if at is None:
        newest = _cdin_status().get("last_error")
        if newest is None:
            return jsonify({"ok": True, **_cdin_status()})
        at = newest["at"]

    _write_state_str(_CDIN_ACK_FILE, str(at).strip())
    return jsonify({"ok": True, **_cdin_status()})


def _cdin_disable_mpd_outputs() -> tuple[bool, str]:
    """Gate MPD before CD-in starts, remembering the audible output to restore.

    The spectrum FIFO is deliberately absent from this list: its enable state
    belongs exclusively to the visible Spectrum card.
    """
    outputs = _mpd_outputs(_resolve_mpd_port())
    if not outputs:
        return False, "cannot read MPD outputs"
    enabled = [item["name"] for item in outputs
               if item["enabled"] and item["name"] in _CDIN_AUDIBLE_MPD_OUTPUTS]
    previous = enabled[0] if enabled else _read_state_str(_CDIN_MPD_OUTPUT_FILE)
    changed = []
    for name in _CDIN_AUDIBLE_MPD_OUTPUTS:
        ok, error = _mpd_output_action(name, "disable")
        if not ok:
            for old in changed:
                if old in enabled:
                    _mpd_output_action(old, "enable")
            return False, f"disabling MPD output {name}: {error}"
        changed.append(name)
    if previous in _CDIN_AUDIBLE_MPD_OUTPUTS:
        _write_state_str(_CDIN_MPD_OUTPUT_FILE, previous)
    return True, ""


def _cdin_restore_mpd_output() -> tuple[bool, str]:
    """Restore the output gated by START after CD-in has fully stopped."""
    target = _read_state_str(_CDIN_MPD_OUTPUT_FILE)
    if target not in _CDIN_AUDIBLE_MPD_OUTPUTS:
        target = "DRC-native" if _active_brutefir_conf() else "OKTO-DAC"
    # Preserve the one-audible-output invariant even if MPD state was changed
    # externally while CD-in owned the source.
    for name in _CDIN_AUDIBLE_MPD_OUTPUTS:
        if name == target:
            continue
        ok, error = _mpd_output_action(name, "disable")
        if not ok:
            return False, f"disabling MPD output {name}: {error}"
    ok, error = _mpd_output_action(target, "enable")
    if not ok:
        return False, f"restoring MPD output {target}: {error}"
    return True, ""


@app.route("/cdin/control", methods=["POST"])
def cdin_control():
    """Start or stop the bridge by hand.

    The daemon is designed to be left running, so this is not the normal way to
    use it — but "not normal" is not "never": the bridge is the only thing
    besides MPD and mpv that opens /dev/dsp.play, and being able to take it out
    of the chain without an ssh session is worth two buttons.

    The rc verb's exit status is not the answer.  `service ... onestart` forks
    a daemon(8) and returns at once, so it can succeed while the daemon dies a
    moment later on a device that is not there; and `onestop` returns before
    the process has finished closing its devices.  So the process itself is
    polled until it agrees, and that is what gets reported."""
    if not CDIN_ENABLED:
        return jsonify({"ok": False, "error": "the CD input card is disabled"}), 404
    if not CDIN_CONTROL:
        return jsonify({"ok": False,
                        "error": "manual control is off (control = no in [cdin])"}), 403

    action = ((request.get_json(silent=True) or {}).get("action") or "").strip()
    verb = {"start": "onestart", "stop": "onestop"}.get(action)
    if verb is None:
        return jsonify({"ok": False, "error": "invalid action"}), 400
    if action == "start" and not CDIN_CONTROL_START:
        # Closed at the API too, not just hidden in the page: a bridge started
        # from outside drc.sh is a rate and a source the rest of the system
        # does not agree with.
        return jsonify({"ok": False, "error":
                        "starting the bridge here is disabled — select "
                        "\"CD input (44.1 kHz)\", which sets the rate and the "
                        "source the bridge needs"}), 403

    if action == "start":
        ok, error = _cdin_disable_mpd_outputs()
        if not ok:
            return jsonify({"ok": False, "action": action, "error": error,
                            "status": _cdin_status()}), 502

    try:
        r = _service_action(CDIN_SERVICE, verb)
    except subprocess.TimeoutExpired:
        if action == "start":
            _cdin_restore_mpd_output()
        return jsonify({"ok": False, "error": f"`service {CDIN_SERVICE} {verb}` timed out",
                        "status": _cdin_status()})
    except OSError as e:
        if action == "start":
            _cdin_restore_mpd_output()
        return jsonify({"ok": False, "error": str(e), "status": _cdin_status()})

    want = (action == "start")
    deadline = time.monotonic() + CDIN_SETTLE_SECONDS
    _forget_process_snapshots()
    running = _process_running(CDIN_PROCESS)
    while running != want and time.monotonic() < deadline:
        time.sleep(0.25)
        _forget_process_snapshots()
        running = _process_running(CDIN_PROCESS)

    status = _cdin_status()
    if running == want:
        if action == "stop":
            ok, error = _cdin_restore_mpd_output()
            if not ok:
                return jsonify({"ok": False, "action": action,
                                "error": f"CD input stopped, but {error}",
                                "status": status}), 502
        return jsonify({"ok": True, "action": action, "status": status})

    detail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
    error = detail[-1] if detail else ""
    if not error:
        error = (f"{CDIN_SERVICE} did not start — see the log"
                 if want else f"{CDIN_SERVICE} is still running")
    if action == "start":
        restore_ok, restore_error = _cdin_restore_mpd_output()
        if not restore_ok:
            error += f"; MPD restore also failed: {restore_error}"
    # The one failure worth naming, because it is the one a fresh install hits.
    if "password" in error.lower() or "sudo" in error.lower():
        error += (f" (the panel needs a NOPASSWD grant for "
                  f"`service {CDIN_SERVICE} {verb}`)")
    return jsonify({"ok": False, "action": action, "error": error, "status": status})


# ── Qobuz OAuth initialisation ───────────────────────────────────────────────

# ── the audio chain: device holders, and the diagram built out of them ───────

_CHAIN_SUDO_OK: bool | None = None   # None = not tried yet, False = no grant


def _chain_tool_command(argv: list[str]) -> list[str]:
    """`argv`, escalated once through `sudo -n` when that is worth trying.

    Running as root, or with escalation turned off, or after a `sudo -n` has
    already been refused, the command is used as it is — a grant that is not
    there will not appear on the next poll, and retrying it every four seconds
    would only fill the auth log."""
    if os.geteuid() == 0 or not CHAIN_PRIVILEGED or _CHAIN_SUDO_OK is False:
        return argv
    return ["sudo", "-n", *argv]


# What sudo(8) says when it will not run the command: no grant, or a password
# it is forbidden from asking for.  This has to be told apart from the TOOL
# failing, because `fuser -v` on a device nobody holds also exits non-zero with
# nothing to say — reading that as a refusal would permanently downgrade the
# card on a perfectly healthy idle box.
_SUDO_REFUSAL = re.compile(
    r"^sudo:|a (?:password|terminal) is required|not allowed to execute",
    re.MULTILINE)


def _chain_run_tool(argv: list[str],
                    timeout: float = 5.0) -> tuple[str, bool, bool]:
    """Run a holder-listing tool, downgrading out of sudo on the first refusal.

    Returns (combined output, privileged, ok).  `privileged` is what the answer
    was actually produced with, not what was asked for, so the card can say
    "only this user's processes are listed" when it matters.

    `ok` says whether the tool actually answered.  It exists because the
    failure return here is an empty string, and empty parses to zero holders —
    which is also exactly what a genuinely idle chain looks like.  A fuser that
    times out (it blocks on the very wedged process the card is there to show)
    would otherwise be drawn as a healthy idle box.  The caller needs to be
    able to say "could not tell" instead of asserting "nothing is holding
    anything".

    The two streams are merged into ONE pipe rather than captured apart and
    concatenated.  `fuser -v` prints its table to stderr and the bare PIDs to
    stdout, and the PID column of that table is the stdout half landing in the
    middle of the stderr half — captured separately, every row loses its PID,
    nothing parses, and the card reports an idle chain while brutefir and the
    bridge are plainly holding their devices."""
    global _CHAIN_SUDO_OK
    command = _chain_tool_command(argv)
    escalated = command[0] == "sudo"
    try:
        r = subprocess.run(command, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True,
                           timeout=timeout, env=_env())
    except subprocess.TimeoutExpired:
        # Deliberately NOT a sudo verdict: the grant is fine, the tool hung.
        # Clearing _CHAIN_SUDO_OK here would drop the card to unprivileged
        # listings for the rest of the process over a transient stall.
        return "", escalated or os.geteuid() == 0, False
    except Exception:
        if escalated:
            _CHAIN_SUDO_OK = False      # no sudo on this box at all
        return "", os.geteuid() == 0, False
    output = r.stdout
    if escalated and _SUDO_REFUSAL.search(output):
        # Remember it: a grant that is not there will not appear on the next
        # poll, and retrying every few seconds would only fill the auth log.
        _CHAIN_SUDO_OK = False
        try:
            r = subprocess.run(argv, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True,
                               timeout=timeout, env=_env())
        except Exception:
            return "", False, False
        return r.stdout, False, True
    if escalated:
        _CHAIN_SUDO_OK = True
    return output, escalated or os.geteuid() == 0, True


def _merge_mode(old: str, new: str) -> str:
    return "".join(c for c in "rw" if c in old or c in new) or old or new


def _add_holder(into: dict, key, pid: str, cmd: str, user: str, mode: str) -> None:
    """One row per process per device, with the modes of all its descriptors on
    that device merged: a program that opened the DAC twice is one block in the
    diagram, and one that opened it O_RDWR is both a reader and a writer."""
    holders = into.setdefault(key, {})
    row = holders.get(pid)
    if row is None:
        holders[pid] = {"pid": pid, "cmd": cmd, "user": user, "mode": mode}
    else:
        row["mode"] = _merge_mode(row["mode"], mode)


def _holders_fstat(paths: list[str]) -> tuple[dict[str, list[dict]], bool, bool]:
    """FreeBSD: fstat(1), one call for every device, matched back by inode.

    Matching on the NAME column would be wrong: fstat resolves symlinks and
    prints one row per open file, so asking about /dev/dsp.dac (a symlink
    omdrc_audio points at the real card) and /dev/dsp0 in the same call yields
    rows that name only one of them.  The inode is the identity that survives
    that, and stat(2) gives us the same number the INUM column carries."""
    inodes: dict[int, list[str]] = {}
    for path in paths:
        try:
            inodes.setdefault(os.stat(path).st_ino, []).append(path)
        except OSError:
            continue
    if not inodes:
        return {}, os.geteuid() == 0, True

    # One path per inode is enough to ask about; the answer is recorded against
    # every name that resolves to it, so a card configured with both
    # /dev/dsp.dac and /dev/dsp0 does not lose one of them to the de-duplication.
    out, privileged, ok = _chain_run_tool(
        ["fstat", *sorted(names[0] for names in inodes.values())])
    found: dict[str, dict] = {}
    for line in out.splitlines():
        parts = line.split()
        # USER CMD PID FD MOUNT INUM MODE SZ|DV R/W [NAME]
        if len(parts) < 9 or parts[0] == "USER":
            continue
        try:
            inode = int(parts[5])
        except ValueError:
            continue
        mode = "".join(c for c in parts[8].lower() if c in "rw")
        for path in inodes.get(inode, ()):
            _add_holder(found, path, parts[2], parts[1], parts[0], mode)
    return {p: list(v.values()) for p, v in found.items()}, privileged, ok


_FUSER_ROW = re.compile(r"^(?P<user>\S+)\s+(?P<pid>\d+)\s+(?P<access>\S+)\s+(?P<cmd>.+)$")


def _proc_command(pid: str, fallback: str) -> str:
    """Linux: the program's own name, which is not what it calls its threads.

    BruteFIR renames its main thread to "input" the moment it starts
    convolving ("filter-0", "output" beside it), and that name is what both
    fuser's COMMAND column and /proc/<pid>/comm report.  The card would then
    draw the convolver as an unknown process squatting the DAC and the
    loopback — the exact alarm it exists to raise, raised at the one program
    that is supposed to be there.  argv[0] does not move."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as stream:
            argv0 = stream.read().split(b"\0", 1)[0]
    except OSError:
        return fallback
    return os.path.basename(argv0.decode(errors="replace")) or fallback


def _holders_fuser(paths: list[str]) -> tuple[dict[str, list[dict]], bool, bool]:
    """Linux: fuser(1) -v, whose table names the file it is talking about.

    The ACCESS column is a fixed set of letters; only the two that mean "has
    this open" are of interest here — `F` for a descriptor opened for writing
    and `f` for one that is not.  A device opened O_RDWR reports as `F`, so a
    read-write holder is recorded as a writer, which is the side that matters
    for every device in this chain."""
    live = [p for p in paths if os.path.exists(p)]
    if not live:
        return {}, os.geteuid() == 0, True
    out, privileged, ok = _chain_run_tool(["fuser", "-v", *live])
    found: dict[str, dict] = {}
    current = ""
    for line in out.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            # "/dev/snd/pcmC0D0p:   giacomo   1234 F.... brutefir"
            name, sep, rest = line.partition(":")
            if not sep:
                continue
            current = name.strip()
            line = rest
        if current not in live:
            continue
        m = _FUSER_ROW.match(line.strip())
        if m is None:
            continue
        access = m.group("access")
        mode = "w" if "F" in access else ("r" if "f" in access else "")
        if not mode:
            continue
        _add_holder(found, current, m.group("pid"),
                    _proc_command(m.group("pid"), m.group("cmd").strip()),
                    m.group("user"), mode)
    return {p: list(v.values()) for p, v in found.items()}, privileged, ok


def _holders_proc(paths: list[str]) -> tuple[dict[str, list[dict]], bool, bool]:
    """Linux fallback when fuser is not installed: walk /proc ourselves.

    Slower and noisier than fuser, but it reads the open flags out of
    /proc/<pid>/fdinfo, so unlike fuser's ACCESS letters it can tell O_RDONLY
    from O_RDWR exactly."""
    wanted: dict[tuple[int, int], str] = {}
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        wanted[(st.st_dev, st.st_ino)] = path
    if not wanted:
        return {}, os.geteuid() == 0, True
    found: dict[str, dict] = {}
    complete = True
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            fds = os.listdir(fd_dir)
        except PermissionError:
            complete = False
            continue
        except OSError:
            continue
        for fd in fds:
            try:
                st = os.stat(f"{fd_dir}/{fd}")
            except OSError:
                continue
            path = wanted.get((st.st_dev, st.st_ino))
            if path is None:
                continue
            mode = "rw"
            try:
                with open(f"/proc/{entry}/fdinfo/{fd}") as f:
                    flags = next((int(l.split(":")[1].strip(), 8)
                                  for l in f if l.startswith("flags:")), 0)
                accmode = flags & 3
                mode = {0: "r", 1: "w"}.get(accmode, "rw")
            except (OSError, ValueError, StopIteration):
                pass
            try:
                with open(f"/proc/{entry}/comm") as f:
                    comm = f.read().strip()
            except OSError:
                comm = "?"
            comm = _proc_command(entry, comm)
            try:
                user = pwd.getpwuid(os.stat(f"/proc/{entry}").st_uid).pw_name
            except (OSError, KeyError):
                user = "?"
            _add_holder(found, path, entry, comm, user, mode)
    return {p: list(v.values()) for p, v in found.items()}, complete, True


def _device_holders(paths: list[str]) -> tuple[dict[str, list[dict]], bool, bool]:
    """{device path: [holder, ...]}, whether every process was visible, and
    whether the listing tool answered at all."""
    if not paths:
        return {}, True, True
    if _IS_LINUX:
        if shutil.which("fuser"):
            return _holders_fuser(paths)
        return _holders_proc(paths)
    return _holders_fstat(paths)


_SNDSTAT_CARD = re.compile(r"^pcm(?P<unit>\d+):\s*<(?P<desc>[^>]*)>")
_ALSA_SPEC = re.compile(r"^(?:plug)?(?:hw|default):?(?P<card>[^,:]+)(?:[,:](?P<dev>\d+))?$")
_ALSA_CARD_DESC = re.compile(r"^\s*(?P<unit>\d+)\s+\[[^]]+\]:\s+.*?\s+-\s+(?P<desc>.+)$")


def _sndstat_cards() -> dict[str, str]:
    """{pcm unit: card description} from /dev/sndstat, so a device node can be
    labelled with the card behind it rather than with its number."""
    cards: dict[str, str] = {}
    try:
        with open("/dev/sndstat", errors="replace") as f:
            for line in f:
                m = _SNDSTAT_CARD.match(line.strip())
                if m:
                    cards[m.group("unit")] = m.group("desc").strip()
    except OSError:
        pass
    return cards


def _alsa_card_name(card: str) -> str:
    """The card's readable description, with its short ALSA ID as fallback."""
    try:
        with open("/proc/asound/cards", errors="replace") as f:
            for line in f:
                match = _ALSA_CARD_DESC.match(line)
                if match and match.group("unit") == card:
                    return match.group("desc").strip()
    except OSError:
        pass
    try:
        with open(f"/proc/asound/card{card}/id", errors="replace") as f:
            return f.read().strip()
    except OSError:
        pass
    return ""


def _alsa_node(spec: str, side: str) -> str:
    """"hw:1,0" -> "/dev/snd/pcmC1D0p".  A card given by name (hw:CARD=Loopback,
    or plain "Loopback") is resolved through /proc/asound, which is a symlink
    farm from card ids to cardN."""
    m = _ALSA_SPEC.match(spec.strip())
    if m is None:
        return ""
    card, dev = m.group("card"), m.group("dev") or "0"
    if card.startswith("CARD="):
        card = card[5:]
    if not card.isdigit():
        target = os.path.realpath(os.path.join("/proc/asound", card))
        base = os.path.basename(target)
        if not base.startswith("card") or not base[4:].isdigit():
            return ""
        card = base[4:]
    return f"/dev/snd/pcmC{card}D{dev}{side}"


def _chain_device_spec(role: str) -> str:
    configured = CHAIN_DEVICES.get(role)
    if configured is not None:
        return configured.strip()
    default = _CHAIN_DEFAULT_DEVICES.get(platform.system(), {}).get(role, "")
    if not default and _IS_LINUX:
        # Re-read every poll rather than cache: either card can be selected on
        # the /configuration page while this page is open, and a cached "" would
        # keep that block hidden (or stale) until a restart.
        if role == "capture":
            return _linux_capture_role()
        if role == "dac":
            return _linux_dac_role()
    return default


def _chain_resolve_devices() -> dict[str, dict]:
    """The four roles resolved to real device nodes, with the card behind each.

    A role whose spec is empty is dropped entirely (that box has no capture
    card, and a permanently grey block teaches nothing).  A role whose node is
    simply not there is kept and reported absent — the DAC being unplugged is
    exactly the thing the diagram should show."""
    cards = {} if _IS_LINUX else _sndstat_cards()
    devices: dict[str, dict] = {}
    for role in _CHAIN_ROLES:
        spec = _chain_device_spec(role)
        if not spec:
            continue
        if _IS_LINUX and not spec.startswith("/"):
            path = _alsa_node(spec, _CHAIN_ALSA_SIDE[role])
        else:
            path = spec
        entry = {"role": role, "spec": spec, "path": path, "target": "",
                 "label": "", "present": bool(path) and os.path.exists(path),
                 "holders": [], "readers": [], "writers": []}
        if entry["present"] and not _IS_LINUX:
            try:
                entry["target"] = os.path.basename(os.readlink(entry["path"]))
            except OSError:
                entry["target"] = os.path.basename(entry["path"])
            unit = entry["target"][3:] if entry["target"].startswith("dsp") else ""
            entry["label"] = cards.get(unit, "")
        elif entry["present"]:
            m = re.search(r"pcmC(\d+)D", entry["path"])
            entry["label"] = _alsa_card_name(m.group(1)) if m else ""
        devices[role] = entry
    return devices


# Where omdrc_audio publishes the role assignment it just made.  Reading it
# is one open per poll and needs no privilege, which is the point: the panel can
# report a DAC that the service GUESSED without shelling out to `service
# omdrc_audio status` every few seconds.
AUDIO_ROLES_FILE = "/var/run/omdrc/audio.roles"


def _audio_roles() -> dict[str, str]:
    """The role assignment omdrc_audio last made, or {} when the service is
    not installed, not enabled, or too old to publish it."""
    try:
        with open(AUDIO_ROLES_FILE, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {}
    roles = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            roles[key.strip()] = value.strip()
    return roles


def _chain_bridge_name() -> str:
    """What is standing between the players and brutefir, named as the thing to
    go and look at when the middle of the chain is broken."""
    if _IS_LINUX:
        return "snd-aloop"
    return "omdrc-pcm-bridge" if _pcm_bridge_args() else "virtual_oss"


def _chain_app_note(cmd: str) -> tuple[str, bool]:
    """(what this program is, is it expected here)."""
    name = os.path.basename(cmd)
    if name in _CHAIN_INTRUDERS:
        return _CHAIN_INTRUDERS[name], False
    if name in _CHAIN_APPS:
        return _CHAIN_APPS[name], True
    return "not part of the DRC chain", False


_CHAIN_ACTIVITY_TTL = 2.5      # seconds; the card polls every CHAIN_INTERVAL
_CHAIN_ACTIVITY_AT = 0.0
_CHAIN_ACTIVITY: dict[str, bool | None] = {}


def _chain_activity() -> dict[str, bool | None]:
    """Is each source we understand actually producing audio right now?

    Holding a device and putting samples through it are different questions, and
    only the first one fstat can answer: brutefir opens the DAC when it starts
    and keeps it open all day, MPD keeps its output open while paused.  So the
    two programs that can be asked are asked — MPD over its own protocol, the CD
    bridge through the state line in its log — and everything else stays None,
    meaning "it has the device open and we cannot say more than that".

    Cached briefly: `mpc status` is a subprocess and a socket round-trip, and
    two cards polling at four seconds should not pay for it twice."""
    global _CHAIN_ACTIVITY_AT, _CHAIN_ACTIVITY
    now = time.time()
    if now - _CHAIN_ACTIVITY_AT < _CHAIN_ACTIVITY_TTL:
        return _CHAIN_ACTIVITY
    activity: dict[str, bool | None] = {}
    try:
        activity["mpd"] = _mpc_status(_resolve_mpd_port())["state"] == "playing"
    except Exception:
        activity["mpd"] = None
    if CDIN_ENABLED:
        try:
            activity["omdrc-cdin"] = _cdin_status()["active"]
        except Exception:
            activity["omdrc-cdin"] = None
    _CHAIN_ACTIVITY, _CHAIN_ACTIVITY_AT = activity, now
    return activity


def _chain_app_activity(cmd: str, activity: dict) -> bool | None:
    name = os.path.basename(cmd)
    if name in ("mpd", "musicpd"):
        return activity.get("mpd")
    if name == os.path.basename(CDIN_PROCESS):
        return activity.get("omdrc-cdin")
    return activity.get(name)


def _chain_producing(node: dict) -> bool:
    """Is this source putting samples on the wire?

    True and False come from the program itself where it can be asked.  None
    means it has a device open and we have no way to ask — a squatter, an mpv,
    a second brutefir — and that is treated as producing: we cannot prove it
    silent, and a holder that turns out to be quiet is still the one to go and
    kill.  A program that is merely running, holding nothing, is not."""
    return bool(node["active"]) or (node["active"] is None and not node.get("idle"))


def _chain_app_node(pid: str, cmd: str, user: str, roles: dict[str, str],
                    activity: dict) -> dict:
    note, expected = _chain_app_note(cmd)
    return {
        "id": f"app:{pid}" if pid else f"app:{cmd}",
        "kind": "app",
        "title": os.path.basename(cmd),
        "sub": note,
        "pid": pid,
        "user": user,
        "roles": roles,          # role -> "r" / "w" / "rw" it holds it with
        "expected": expected,
        "running": True,
        "active": _chain_app_activity(cmd, activity),
    }


def _chain_phantom(name: str, activity: dict) -> dict:
    """A chain program that is running but holds nothing.

    MPD closes its output when playback stops and omdrc-cdin releases the
    bridge after a run of digital silence, so "no descriptor" is the NORMAL
    resting state for both.  Dropping them from the diagram would make a healthy
    idle box look like a broken one, so they are drawn, greyed, in the place
    they occupy when they wake up."""
    node = _chain_app_node("", name, "", {}, activity)
    node["idle"] = True
    return node


def _chain_status() -> dict:
    devices = _chain_resolve_devices()
    activity = _chain_activity()

    # Capture and omdrc-cdin are one optional lane in the drawing.  A configured
    # role is not evidence that the interface is attached, and an attached card
    # by itself does not mean the bridge is in use.  Keep both blocks out unless
    # the two facts that make the lane real are true at this instant.
    capture_dev = devices.get("capture")
    cdin_available = bool(CDIN_ENABLED and capture_dev
                          and capture_dev["present"]
                          and _process_running(CDIN_PROCESS))

    paths = [d["path"] for d in devices.values() if d["present"]]
    holders, privileged, holders_ok = _device_holders(paths)
    for role, dev in devices.items():
        rows = sorted(holders.get(dev["path"], []), key=lambda h: int(h["pid"]))
        dev["holders"] = rows
        if _IS_LINUX:
            # An ALSA pcm node has exactly one direction: a "...c" node can
            # only be read from and a "...p" node only written to.  fuser's
            # F/f letters describe the OPEN FLAGS instead, and alsa-lib opens
            # even a capture pcm O_RDWR so it can mmap it — so every reader of
            # the capture card and of the loopback's far side reports as a
            # writer, the card finds no reader on either, and the input block
            # sits red and "free" while the bridge is plainly capturing.
            #
            # FreeBSD's OSS nodes really are bidirectional — a virtual_oss
            # client reads and writes the same /dev/dsp.play — so the flags
            # are the only evidence there and this correction is Linux's alone.
            reading = _CHAIN_ALSA_SIDE.get(role) == "c"
            dev["readers"] = rows if reading else []
            dev["writers"] = [] if reading else rows
        else:
            dev["readers"] = [h for h in rows if "r" in h["mode"]]
            dev["writers"] = [h for h in rows if "w" in h["mode"]]

    def held(role: str, direction: str) -> dict[str, dict]:
        dev = devices.get(role)
        if dev is None:
            return {}
        key = "readers" if direction == "r" else "writers"
        return {h["pid"]: h for h in dev[key]}

    capture_readers = held("capture", "r")
    bridge_writers  = held("bridge", "w")
    loop_readers    = held("loop", "r")
    dac_writers     = held("dac", "w")

    # Selecting CD input starts the bridge, which takes the capture endpoint.
    # That held endpoint is the kernel-level evidence that the optional input
    # lane is applied.  Audio activity is deliberately a separate question:
    # held is a fixed LED, while samples on the wire make it active/blinking.
    cdin_name = os.path.basename(CDIN_PROCESS)
    cdin_holds_capture = bool(capture_readers)
    # Linux uses the capture descriptor as the applied-CD discriminator.
    # FreeBSD's omdrc-cdin can release its descriptors while remaining the
    # selected, running input, so retain its established process-based rule.
    cdin_visible = bool(cdin_available and
                        (cdin_holds_capture if _IS_LINUX else True))

    # Which lane a holder belongs in.  A process reading the loopback is a
    # filter (brutefir); everything else that has a hand on the chain is a
    # source, including a player writing the DAC straight (the bypass case) and
    # including anything we did not expect to find there at all.
    filter_pids = dict(loop_readers)
    source_pids: dict[str, dict] = {}
    for group in (capture_readers, bridge_writers, dac_writers):
        for pid, h in group.items():
            if pid not in filter_pids:
                source_pids.setdefault(pid, h)

    def roles_of(pid: str) -> dict[str, str]:
        out = {}
        for role, dev in devices.items():
            for h in dev["holders"]:
                if h["pid"] == pid:
                    out[role] = (("r" if _CHAIN_ALSA_SIDE.get(role) == "c" else "w")
                                 if _IS_LINUX else h["mode"])
        return out

    sources = [_chain_app_node(pid, h["cmd"], h["user"], roles_of(pid), activity)
               for pid, h in sorted(source_pids.items(), key=lambda kv: int(kv[0]))]
    filters = [_chain_app_node(pid, h["cmd"], h["user"], roles_of(pid), activity)
               for pid, h in sorted(filter_pids.items(), key=lambda kv: int(kv[0]))]

    # A stale descriptor row during process teardown must not keep the optional
    # CD lane on screen after pgrep says the daemon is gone.  The raw descriptor
    # remains available in the expanded device list for diagnosis.
    if not cdin_visible:
        sources = [n for n in sources if n["title"] != cdin_name]

    # The resting state of a healthy box: running, holding nothing.
    named = {n["title"] for n in sources + filters}
    for name in ("musicpd", "mpd"):
        if name not in named and _process_running(name):
            sources.append(_chain_phantom(name, activity))
            break
    if cdin_visible and os.path.basename(CDIN_PROCESS) not in named:
        sources.append(_chain_phantom(CDIN_PROCESS, activity))
    if "brutefir" not in named and _process_running("brutefir"):
        filters.append(_chain_phantom("brutefir", activity))

    # A renderer feeding MPD over its own protocol holds no audio device, so it
    # can only come from the service state — but it is the block the listener
    # actually recognises ("qobuzconnect2mpd -> mpd -> brutefir"), so it is
    # drawn whenever there is an MPD for it to be feeding.
    feeders = []
    mpd_node = next((n for n in sources if n["title"] in ("mpd", "musicpd")), None)
    if mpd_node is not None:
        for service in SWITCHABLE_SERVICES:
            # The temporary `-L` OAuth receiver has the same argv[0] as the
            # real daemon; it is not a renderer and must not be drawn as one.
            if service == QCONNECT_SERVICE and _qconnect_oauth_active():
                continue
            if _service_running(service):
                note, _ = _chain_app_note(service)
                feeders.append({
                    "id": f"app:{service}", "kind": "app", "title": service,
                    "sub": note, "pid": "", "user": "", "roles": {},
                    "expected": True, "running": True,
                    "active": mpd_node["active"], "feeder": True,
                })

    fifo_node = None
    fifo_consumers = []
    if mpd_node is not None and any(
            output["name"] == SPECTRUM_OUTPUT_NAME and output["enabled"]
            for output in _mpd_outputs(_resolve_mpd_port())):
        with _SPECTRUM.lock:
            listeners = _SPECTRUM.clients
            spectrum_listeners = _SPECTRUM.band_clients
            dr_listeners = _SPECTRUM.dr_clients
            dr_log = _SPECTRUM.dr_log
        level_listeners = max(0, listeners - spectrum_listeners - dr_listeners)
        # The log is one of the DR listeners, but not a page: it is drawn on
        # its own, so the FIFO output on with no screen open is explained.
        page_dr_listeners = dr_listeners - (1 if dr_log else 0)
        fifo_node = {
            "id": "spectrum:fifo", "kind": "fifo", "title": "FIFO",
            "sub": SPECTRUM_OUTPUT_NAME,
            "listeners": listeners, "active": bool(mpd_node["active"]),
        }
        for name, count in (("SPECTRUM", spectrum_listeners),
                            ("LEVEL", level_listeners),
                            ("DR calc", page_dr_listeners)):
            if count > 0:
                fifo_consumers.append({
                    "id": f"spectrum:{name.lower().replace(' ', '-')}",
                    "kind": "fifo-consumer", "title": name,
                    "listeners": count,
                    "sub": f"{count} listener{'s' if count != 1 else ''}",
                    "active": bool(mpd_node["active"]),
                })
        if dr_log:
            fifo_consumers.append({
                "id": "spectrum:dr-log", "kind": "fifo-consumer", "title": "DR log",
                "listeners": 1, "log": True,
                "sub": "always on · keeps the FIFO output enabled",
                "active": bool(mpd_node["active"]),
            })

    # Anything downstream is carrying audio exactly when some source is.  An
    # unexpected holder counts as producing: we cannot ask it, and a squatter
    # that turns out to be silent is still the thing to go and kill.
    flowing = any(_chain_producing(n) for n in sources)

    # snd-aloop remains loaded between sessions, and both MPD and BruteFIR may
    # retain one of its endpoints.  The CD capture endpoint above is the
    # discriminant for this optional lane; its activity controls only the LED.
    # FreeBSD keeps virtual_oss while its daemon is up.
    #
    # The CD lane is not the only thing that routes through the loopback: the
    # ordinary Linux playback chain is MPD -> snd-aloop -> BruteFIR -> DAC, and
    # a writer on hw:1,0 together with a reader on hw:1,1 is exactly that route
    # standing up.  Keying the bridge off the CD lane alone dropped the box
    # while music was playing, and with it the two arcs either side of it: MPD
    # floated with nothing leaving it and the summary read "incomplete chain".
    # One endpoint on its own stays out, which is what the idle cases need --
    # BruteFIR sits on hw:1,1 from the moment it starts and MPD keeps hw:1,0
    # open while paused, so a single held endpoint proves no more than presence
    # does.
    loopback_routed = bool(bridge_writers and loop_readers)
    bridge_used = bool((cdin_visible or loopback_routed) if _IS_LINUX
                       else filters)
    bridge_dev = devices.get("bridge")
    loop_dev = devices.get("loop")
    bridge_node = None
    # "present" is only a proxy for "up" on FreeBSD: virtual_oss creates
    # /dev/dsp.play itself and removes it on teardown, so the node's very
    # existence means the bridge is running, in use or not — worth drawing the
    # same way the DAC box is always drawn.  On Linux the bridge is snd-aloop, a
    # kernel module whose /dev/snd/pcm nodes are loaded at boot by
    # etc/modprobe.d/omdrc-snd-aloop.conf and never go away — DRC off, no CD
    # input, nothing routed through it, the node is still "present".  Falling
    # back to it there draws a floating, unconnected "snd-aloop" box on every
    # idle box, which is the bug: switch to no-DRC and the phantom bridge stays
    # in the diagram with nothing feeding it and nothing coming out of it.
    if (bridge_dev or loop_dev) and (bridge_used or
                                     (not _IS_LINUX and bridge_dev
                                      and bridge_dev["present"])):
        present = bool((bridge_dev and bridge_dev["present"]) or
                       (loop_dev and loop_dev["present"]))
        bridge_node = {
            "id": "bridge", "kind": "bridge",
            "title": _chain_bridge_name(),
            "sub": " → ".join(d["path"] for d in (bridge_dev, loop_dev) if d),
            "present": present,
            "running": _process_running(_chain_bridge_name()) if not _IS_LINUX else present,
            "active": flowing,
        }

    def device_state(dev: dict, direction: str, traffic: bool) -> str:
        if not dev["present"]:
            return "absent"
        key = "readers" if direction == "r" else "writers"
        holders_here = dev[key]
        if holders_here and traffic:
            return "active"
        return "held" if holders_here else "free"

    def dev_node(role: str, colour: str) -> dict | None:
        dev = devices.get(role)
        if dev is None:
            return None
        if role == "capture":
            direction = "r"
            traffic = any(_chain_app_activity(h["cmd"], activity) is not False
                          for h in dev["readers"])
        else:
            direction = "w"
            traffic = flowing
        return {
            "id": f"dev:{role}", "kind": "device", "role": role,
            "title": (dev["label"] or (os.path.basename(dev["path"])
                                       if dev["present"] else "")
                      or _CHAIN_ROLE_TITLE.get(role, role)),
            "sub": dev["path"] or dev["spec"],
            "target": dev["target"], "present": dev["present"],
            "state": device_state(dev, direction, traffic), "colour": colour,
            "holders": dev["holders"],
        }

    capture_node = dev_node("capture", "red") if cdin_visible else None
    dac_node = dev_node("dac", "green")

    # dsp.play and dsp.loop are deliberately too small to deserve two more
    # blocks in the graph.  Expose their already-collected open/traffic state
    # as labelled ports on the virtual audio bridge: these LEDs describe the
    # two virtual devices, not BruteFIR itself.
    bridge_flowing = any(
        _chain_producing(n) and "w" in n["roles"].get("bridge", "")
        for n in sources)

    def port_led(role: str, direction: str, traffic: bool) -> dict | None:
        dev = devices.get(role)
        if dev is None:
            return None
        return {
            "role": role,
            "label": os.path.basename(dev["spec"] or dev["path"]),
            "sub": dev["path"] or dev["spec"],
            "present": dev["present"],
            "state": device_state(dev, direction, traffic),
            "colour": "green",
            "direction": direction,
            "holders": dev["holders"],
        }

    bridge_ports = [p for p in (
        port_led("bridge", "w", bridge_flowing),
        port_led("loop", "r", bridge_flowing),
    ) if p is not None]
    if bridge_node:
        bridge_node["ports"] = bridge_ports

    rows: list[list[dict]] = [
        [n for n in ([capture_node] if capture_node else []) + feeders],
        sources,
        [bridge_node] if bridge_node else [],
        filters,
        [dac_node] if dac_node else [],
    ]
    for index, row in enumerate([r for r in rows if r]):
        for node in row:
            node["row"] = index
    # The FIFO is a second MPD output, not a stage on the DAC route.  Its
    # nodes travel in the graph data but are drawn as a side branch of MPD.
    if fifo_node:
        fifo_node["row"] = mpd_node["row"]
        for consumer in fifo_consumers:
            consumer["row"] = mpd_node["row"]
    nodes = [n for row in rows for n in row] + ([fifo_node] if fifo_node else []) + fifo_consumers
    by_id = {n["id"]: n for n in nodes}

    edges = []

    def link(src: dict | None, dst: dict | None, label: str = "",
             active: bool | None = None, warn: str = "") -> None:
        if src is None or dst is None:
            return
        edges.append({"from": src["id"], "to": dst["id"], "label": label,
                      "active": bool(active), "warn": warn})

    for feeder in feeders:
        link(feeder, mpd_node, "mpd protocol", feeder["active"])
    if fifo_node:
        link(mpd_node, fifo_node, "", fifo_node["active"])
        for consumer in fifo_consumers:
            link(fifo_node, consumer, "", consumer["active"])
    for node in sources:
        if capture_node and "capture" in node["roles"]:
            link(capture_node, node, "", capture_node["state"] == "active")

    for node in sources:
        writes = node["roles"]
        drawn = False
        if bridge_node is not None and "w" in writes.get("bridge", ""):
            link(node, bridge_node, "", _chain_producing(node))
            drawn = True
        if "w" in writes.get("dac", ""):
            # A player on the DAC with no convolver in front of it is the
            # bypass path, and it is worth naming: it is a legitimate mode
            # (drc.sh off) and a symptom (brutefir died) with the same shape.
            link(node, dac_node, "direct — DRC bypassed", _chain_producing(node))
            drawn = True
        # Nothing drawn, and nothing invented.  An arc in this diagram means
        # one thing only: a descriptor is open, right now, between those two
        # blocks.  A program that is running and holding nothing has no arc —
        # it floats, labelled as holding nothing, which is exactly its state.
        # The alternative is guessing the route it WOULD take, and a guessed
        # line is indistinguishable from a real one to the eye reading it.
    for f in filters:
        if bridge_node is not None and "r" in f["roles"].get("loop", ""):
            link(bridge_node, f, "", flowing)
        if "w" in f["roles"].get("dac", ""):
            link(f, dac_node, "", flowing)

    status = {
        "ok": True,
        "enabled": True,
        "interval": CHAIN_INTERVAL,
        "os": platform.system(),
        "privileged": privileged,
        "holders_ok": holders_ok,
        "flowing": flowing,
        "nodes": nodes,
        "edges": edges,
        "devices": [devices[r] for r in _CHAIN_ROLES if r in devices],
        "input": capture_node,
        "output": dac_node,
        # Shown in every case, not only when the FIFO branch is drawn: a log
        # that is on but cannot hear anything has to say so.
        "dr_log": {"enabled": _dr_log_enabled(), "listening": _SPECTRUM.dr_log,
                   "source": _SPECTRUM.source_name,
                   "drawn": any(c.get("log") for c in fifo_consumers)},
    }
    status["problems"] = _chain_problems(status, bridge_node, filters, sources)
    log = status["dr_log"]
    if log["enabled"] and not log["drawn"]:
        why = ("the analyzer is disabled in commands.conf" if not SPECTRUM_ENABLED
               else "the analyzer is on the CD input, where DR is not measured"
               if log["source"] == "cdin"
               else "MPD's FIFO output is not enabled yet" if mpd_node is not None
               else "MPD is not running")
        status["problems"].append({"severity": "info",
                                   "text": f"DR log is on but not measuring: {why}"})
    status["summary"] = _chain_summary(status, sources, filters)
    return status


def _chain_problems(status: dict, bridge_node: dict | None,
                    filters: list[dict], sources: list[dict]) -> list[dict]:
    """The short list of things that are actually wrong, worst first.  Anything
    that is merely idle belongs in the diagram, not here."""
    problems = []
    devices = {d["role"]: d for d in status["devices"]}
    if (devices.get("bridge", {}).get("writers") and
            not devices.get("loop", {}).get("readers")):
        problems.append({
            "severity": "error",
            "text": f"audio is routed into {_chain_bridge_name()}, but no filter "
                    "is reading it — BruteFIR is not connected",
        })
    for node in sources + filters:
        if not node["expected"]:
            problems.append({
                "severity": "error",
                "text": f"{node['title']}"
                        + (f" (pid {node['pid']})" if node["pid"] else "")
                        + f" — {node['sub']}",
            })
    for dev in status["devices"]:
        if dev["present"]:
            continue
        role = dev["role"]
        if role == "dac":
            problems.append({"severity": "error",
                             "text": f"no DAC at {dev['path'] or dev['spec']}"})
        elif role == "capture":
            problems.append({"severity": "info",
                             "text": f"capture interface not attached "
                                     f"({dev['path'] or dev['spec']})"})
        elif filters or bridge_node:
            problems.append({"severity": "warn",
                             "text": f"{dev['path'] or dev['spec']} is missing — "
                                     f"{_chain_bridge_name()} is not up"})
    # A DAC the service had to guess between two candidates is the failure that
    # is invisible everywhere else: the chain comes up, the DAC lights, and
    # every byte goes to the wrong card.  omdrc_audio knows it guessed; this
    # is the only place a listener would ever be told.
    roles = _audio_roles()
    if roles.get("dac_guessed") == "1":
        problems.append({
            "severity": "warn",
            "text": f"the DAC was guessed: pcm{roles.get('dac_unit', '?')} "
                    f"{roles.get('dac_desc', '')} — more than one playback card "
                    f"and no omdrc_audio_dac in rc.conf "
                    f"(see `service omdrc_audio status`)",
        })
    if roles.get("dac_ambiguous") == "1":
        problems.append({
            "severity": "warn",
            "text": "several known DACs are attached and the selected one is "
                    "not — no DAC was chosen; pick one on /configuration "
                    "and Apply",
        })
    # Info, not a warning: every capture card ever applied is remembered, so
    # one that is simply elsewhere today is expected, not a fault.
    if roles.get("capture_wanted") and not roles.get("capture_unit"):
        problems.append({
            "severity": "info",
            "text": f"no card matches omdrc_audio_capture="
                    f"\"{roles['capture_wanted']}\" — the capture link is missing",
        })

    if not status.get("holders_ok", True):
        problems.append({
            "severity": "error",
            "text": "could not read which processes hold the audio devices — "
                    "the listing tool timed out, so the chain below is a guess "
                    "and may show idle devices that are actually in use",
        })
    if not status["privileged"]:
        problems.append({
            "severity": "warn",
            "text": "only this user's processes are listed — no sudo grant for "
                    "fstat/fuser, so a root process holding a device is invisible",
        })
    order = {"error": 0, "warn": 1, "info": 2}
    problems.sort(key=lambda p: order.get(p["severity"], 3))
    return problems


def _chain_summary(status: dict, sources: list[dict], filters: list[dict]) -> str:
    """The one line beside the LEDs.

    An arrow in this line means "feeds": it may only ever join stages that are
    really connected.  Two players sitting side by side are alternatives, not a
    pipeline, so they are never strung together with arrows — and when nothing
    is playing there is no path to draw at all, so the line says what the
    output device is doing instead of inventing one."""
    out = status["output"]
    if out is not None and not out["present"]:
        return "no DAC"
    # No holder listing means no descriptors, and every line below reads
    # absent descriptors as "idle".  Say we cannot tell rather than report a
    # free DAC we never actually looked at.
    if not status.get("holders_ok", True):
        return "cannot read device holders"
    if not status["flowing"]:
        if out is None:
            return "idle"
        held = out["holders"]
        if held:
            who = ", ".join(sorted({h["cmd"] for h in held}))
            return f"idle — {out['title']} held by {who}"
        return f"idle — {out['title']} free"
    # Follow descriptor-backed edges to the DAC. A source holding only the
    # loopback must not be reported as feeding a free DAC.
    connected = {out["id"]} if out else set()
    while True:
        upstream = {e["from"] for e in status["edges"] if e["to"] in connected}
        if upstream <= connected:
            break
        connected.update(upstream)
    live = [n["title"] for n in sources
            if _chain_producing(n) and n["id"] in connected]
    if not live:
        return "incomplete chain — no source connected to the DAC"
    head = " + ".join(live[:2]) + (f" +{len(live) - 2}" if len(live) > 2 else "")
    stages = [head] + [f["title"] for f in filters if f["id"] in connected] + [out["title"] if out else "?"]
    return " → ".join(s for s in stages if s)


@app.route("/audio/chain")
def audio_chain():
    if not CHAIN_ENABLED:
        return jsonify({"ok": True, "enabled": False})
    try:
        return jsonify(_chain_status())
    except Exception as e:
        return jsonify({"ok": False, "enabled": True, "error": str(e)})


def _upmpdcli_conf_path() -> str | None:
    """The upmpdcli.conf the OAuth script must be pointed at: it reads the
    media-server host/port from it, and they have to be the ones the running
    upmpdcli is listening on."""
    if QOBUZ_UPMPDCLI_CONF:
        return QOBUZ_UPMPDCLI_CONF if os.path.isfile(QOBUZ_UPMPDCLI_CONF) else None
    prefix = os.environ.get("PREFIX", "/usr/local")
    for path in (os.path.join(prefix, "etc", "open-media-drc", "upmpdcli.conf"),
                 os.path.join(prefix, "etc", "upmpdcli.conf"),
                 "/etc/upmpdcli.conf"):
        if os.path.isfile(path):
            return path
    return None


def _upmpdcli_options(path: str) -> dict[str, str]:
    """upmpdcli.conf is flat `key = value` with # comments."""
    out = {}
    for line in _read_text_quietly(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def _qobuz_cache_config() -> str:
    """Where the plugin stores the token it gets from the OAuth redirect."""
    if QOBUZ_CACHE_CONFIG:
        return QOBUZ_CACHE_CONFIG
    conf = _upmpdcli_conf_path()
    cachedir = _upmpdcli_options(conf).get("cachedir", "") if conf else ""
    if not cachedir:
        cachedir = os.path.join(_env()["HOME"], ".cache", "upmpdcli")
    return os.path.join(cachedir, "qobuz", "config")


def _qobuz_token_state() -> dict:
    """Whether the plugin currently holds a usable Qobuz token.  This is the
    authoritative answer — the log only says what happened at the last login."""
    path = _qobuz_cache_config()
    values = _upmpdcli_options(path)
    user_id = values.get("user_id", "")
    return {
        "cache_config": path,
        "token":        bool(values.get("user_auth_token") and user_id),
        "user_id":      user_id,
        "token_mtime":  _log_stat(path)["mtime"],
    }


def _oauth_redirect(url: str) -> tuple[str, int | None, str, tuple[int, int]]:
    """Return host, port and decoded redirect URL plus its value span.

    upmpdcli currently prints `redirect_url=http://...`, while
    qobuzconnect2mpd percent-encodes that value.  Treat both forms alike so the
    remote-browser address can be substituted without changing either daemon.
    """
    match = re.search(r"(?:[?&])redirect_url=([^&\s]+)", url)
    if not match:
        return "", None, "", (0, 0)
    redirect = unquote(match.group(1))
    try:
        parsed = urlsplit(redirect)
        return (parsed.hostname or "", parsed.port, redirect, match.span(1))
    except ValueError:
        return "", None, redirect, match.span(1)


def _rewrite_oauth_redirect(url: str, request_host: str) -> str:
    host, port, redirect, span = _oauth_redirect(url)
    if not host or not request_host or not redirect:
        return url
    parsed = urlsplit(redirect)
    shown_host = f"[{request_host}]" if ":" in request_host else request_host
    netloc = shown_host + (f":{port}" if port is not None else "")
    replacement = parsed._replace(netloc=netloc).geturl()
    old_value = url[span[0]:span[1]]
    # Preserve the style the producer used: upmpdcli leaves the URL readable;
    # qobuzconnect2mpd percent-encodes it.
    encoded = quote(replacement, safe="" if "%" in old_value else ":/")
    return url[:span[0]] + encoded + url[span[1]:]


def _oauth_candidates(output: str, request_host: str) -> list[dict]:
    """The sign-in URLs the script printed, plus — when the browser reached this
    panel on some other address — the same URL rewritten to that address.

    The redirect host must be reachable *from the browser*, and the script can
    only guess it from the box's default route.  The host this request arrived
    on is known-reachable, so it is offered first when it differs."""
    urls, seen = [], set()
    url_pattern = r"https://(?:www\.)?qobuz\.com/signin/oauth[^\s\x1b\"'<>]*"
    for url in re.findall(url_pattern, output):
        host, port, _, _ = _oauth_redirect(url)
        if host in seen:
            continue
        seen.add(host)
        local = host in ("localhost", "127.0.0.1", "::1")
        urls.append({
            "url":   url,
            "host":  host,
            "port":  port,
            "label": "browser running on this host" if local
                     else f"browser on another device ({host})",
            "local": local,
        })
    network = next((u for u in urls if not u["local"]), None)
    if network and request_host and request_host not in seen:
        rewritten = _rewrite_oauth_redirect(network["url"], request_host)
        urls.insert(0, {
            "url":   rewritten,
            "host":  request_host,
            "port":  network["port"],
            "label": f"the address you are using now ({request_host})",
            "local": False,
        })
    for url in urls:
        url["primary"] = False
    primary = next((u for u in urls if not u["local"]), urls[0] if urls else None)
    if primary:
        primary["primary"] = True
    return urls


def _browser_request_host() -> str:
    """Hostname (without the panel port) that this browser used."""
    try:
        return urlsplit(f"//{request.host}").hostname or ""
    except ValueError:
        return request.host.split(":", 1)[0]


# ── qobuzconnect2mpd OAuth bootstrap ────────────────────────────────────────

def _qconnect_oauth_binary_path() -> str | None:
    if os.path.isabs(QCONNECT_OAUTH_BINARY):
        return QCONNECT_OAUTH_BINARY if os.path.isfile(QCONNECT_OAUTH_BINARY) else None
    return shutil.which(QCONNECT_OAUTH_BINARY)


def _qconnect_oauth_config_path() -> str | None:
    if QCONNECT_OAUTH_CONFIG:
        return QCONNECT_OAUTH_CONFIG if os.path.isfile(QCONNECT_OAUTH_CONFIG) else None
    prefix = os.environ.get("PREFIX", "/usr/local")
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    for path in (os.path.join(config_home, "qobuzconnect2mpd", "qobuzconnect2mpd.conf"),
                 os.path.join(prefix, "etc", "qobuzconnect2mpd.conf"),
                 "/etc/qobuzconnect2mpd.conf"):
        if os.path.isfile(path):
            return path
    return None


def _qconnect_oauth_command(binary: str, config: str) -> list[str]:
    command = [binary, "-c", config, "-L"]
    try:
        current_user = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        current_user = ""
    if QCONNECT_OAUTH_USER and QCONNECT_OAUTH_USER != current_user:
        # -n makes a missing sudoers grant fail immediately instead of leaving a
        # password prompt attached to a web request that nobody can answer.
        command = ["sudo", "-n", "-u", QCONNECT_OAUTH_USER, *command]
    return command


def _qconnect_oauth_active() -> bool:
    with _QCONNECT_OAUTH_LOCK:
        return (_QCONNECT_OAUTH_SESSION.get("phase") == "starting" or
                (_QCONNECT_OAUTH_PROCESS is not None and
                 _QCONNECT_OAUTH_PROCESS.poll() is None))


def _qconnect_oauth_snapshot(request_host: str) -> dict:
    with _QCONNECT_OAUTH_LOCK:
        state = dict(_QCONNECT_OAUTH_SESSION)
        process = _QCONNECT_OAUTH_PROCESS
    urls = _oauth_candidates(state.get("output", ""), request_host)
    phase = state.get("phase", "idle")
    oauth_running = process is not None and process.poll() is None
    config = _qconnect_oauth_config_path()
    options = _upmpdcli_options(config) if config else {}
    state_dir = options.get("qconnectstatedir", "")
    token_path = options.get("qconnecttokenfile") or (
        os.path.join(state_dir, "user_token") if state_dir else "")
    token_present = bool(token_path)
    try:
        token_present = token_present and os.path.getsize(token_path) > 0
    except OSError:
        token_present = False
    return {
        "ok": phase != "error",
        "phase": phase,
        "running": oauth_running,
        "connected": phase == "connected",
        "urls": urls,
        "error": state.get("error", ""),
        "output": state.get("output", ""),
        "returncode": state.get("returncode"),
        "started_at": state.get("started_at"),
        "binary": _qconnect_oauth_binary_path(),
        "config": config,
        "token_path": token_path if config else "",
        "token_present": token_present,
        "run_user": QCONNECT_OAUTH_USER,
        "qobuzconnect2mpd_running": (
            not oauth_running and _service_running(QCONNECT_SERVICE)),
    }


def _qconnect_oauth_worker(process: subprocess.Popen) -> None:
    """Collect bootstrap output, then activate the renderer on OAuth success."""
    read_error = ""
    try:
        if process.stdout is not None:
            for line in process.stdout:
                with _QCONNECT_OAUTH_LOCK:
                    output = (_QCONNECT_OAUTH_SESSION.get("output", "") + line)
                    _QCONNECT_OAUTH_SESSION["output"] = output[-65_536:]
                    if _oauth_candidates(output, ""):
                        _QCONNECT_OAUTH_SESSION["phase"] = "waiting"
                    _QCONNECT_OAUTH_LOCK.notify_all()
    except (OSError, ValueError) as error:
        read_error = str(error)

    returncode = process.wait()
    with _QCONNECT_OAUTH_LOCK:
        output = _QCONNECT_OAUTH_SESSION.get("output", "")
        _QCONNECT_OAUTH_SESSION["returncode"] = returncode
        if returncode == 0:
            _QCONNECT_OAUTH_SESSION["phase"] = "activating"
        else:
            _QCONNECT_OAUTH_SESSION["phase"] = "error"
            detail = read_error or next(
                (line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
            if not _QCONNECT_OAUTH_SESSION.get("error"):
                _QCONNECT_OAUTH_SESSION["error"] = (
                    detail or f"qobuzconnect2mpd login exited with status {returncode}")
        _QCONNECT_OAUTH_LOCK.notify_all()

    if returncode != 0:
        return
    ok, error = _activate_renderer(QCONNECT_SERVICE)
    with _QCONNECT_OAUTH_LOCK:
        _QCONNECT_OAUTH_SESSION["phase"] = "connected" if ok else "error"
        _QCONNECT_OAUTH_SESSION["error"] = "" if ok else error
        _QCONNECT_OAUTH_LOCK.notify_all()


@app.route("/qconnect/oauth/status")
def qconnect_oauth_status():
    return jsonify(_qconnect_oauth_snapshot(_browser_request_host()))


@app.route("/qconnect/oauth/start", methods=["POST"])
def qconnect_oauth_start():
    """Run qobuzconnect2mpd's long-lived `-L` browser OAuth bootstrap.

    Unlike upmpdcli's URL-printing helper, this process is itself the callback
    receiver, so it stays in a background thread until the browser redirects
    back.  A successful exit means the token was persisted; the worker then
    switches to the normal renderer service automatically.
    """
    global _QCONNECT_OAUTH_PROCESS, _QCONNECT_OAUTH_SESSION

    binary = _qconnect_oauth_binary_path()
    if not binary:
        return jsonify({"ok": False, "phase": "error",
                        "error": f"OAuth program not found: {QCONNECT_OAUTH_BINARY}"})
    config = _qconnect_oauth_config_path()
    if not config:
        return jsonify({"ok": False, "phase": "error",
                        "error": "qobuzconnect2mpd.conf not found; set config in "
                                 "[qconnect_oauth]"})

    # Reserve the one callback receiver before service control/Popen. Flask may
    # serve two browsers concurrently, and both processes would bind the same
    # qconnectport if the check and spawn were not one atomic decision.
    with _QCONNECT_OAUTH_LOCK:
        if (_QCONNECT_OAUTH_SESSION.get("phase") == "starting" or
                (_QCONNECT_OAUTH_PROCESS is not None and
                 _QCONNECT_OAUTH_PROCESS.poll() is None)):
            already_running = True
        else:
            already_running = False
            _QCONNECT_OAUTH_PROCESS = None
            _QCONNECT_OAUTH_SESSION = {
                "phase": "starting", "output": "", "error": "",
                "returncode": None, "started_at": int(time.time()),
            }
    if already_running:
        return jsonify(_qconnect_oauth_snapshot(_browser_request_host()))

    try:
        # The normal daemon and -L callback receiver bind the same qconnectport.
        # Stop unconditionally: a failed authentication may be in a supervised
        # restart loop even when a point-in-time status check misses its child.
        _service_action(QCONNECT_SERVICE, "onestop")
        if _service_running(QCONNECT_SERVICE):
            raise OSError("could not stop qobuzconnect2mpd before sign-in")
        process = subprocess.Popen(
            _qconnect_oauth_command(binary, config),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=_env())
    except (OSError, subprocess.SubprocessError) as error:
        with _QCONNECT_OAUTH_LOCK:
            _QCONNECT_OAUTH_SESSION["phase"] = "error"
            _QCONNECT_OAUTH_SESSION["error"] = str(error)
            _QCONNECT_OAUTH_LOCK.notify_all()
        return jsonify(_qconnect_oauth_snapshot(_browser_request_host()))

    with _QCONNECT_OAUTH_LOCK:
        _QCONNECT_OAUTH_PROCESS = process
    threading.Thread(target=_qconnect_oauth_worker, args=(process,),
                     name="qconnect-oauth", daemon=True).start()

    # App-id discovery normally takes only a moment.  Wait here, just as the
    # upmpdcli endpoint waits for its helper, so the button can return a usable
    # URL directly; status polling still restores/finishes the long callback.
    deadline = time.monotonic() + QCONNECT_OAUTH_URL_TIMEOUT
    with _QCONNECT_OAUTH_LOCK:
        while (_QCONNECT_OAUTH_SESSION["phase"] == "starting" and
               time.monotonic() < deadline):
            remaining = max(0.0, deadline - time.monotonic())
            _QCONNECT_OAUTH_LOCK.wait(timeout=min(0.5, remaining))
        timed_out = _QCONNECT_OAUTH_SESSION["phase"] == "starting"
        if timed_out:
            _QCONNECT_OAUTH_SESSION["phase"] = "error"
            _QCONNECT_OAUTH_SESSION["error"] = (
                f"qobuzconnect2mpd produced no sign-in URL within "
                f"{QCONNECT_OAUTH_URL_TIMEOUT}s")
    if timed_out and process.poll() is None:
        process.terminate()
    return jsonify(_qconnect_oauth_snapshot(_browser_request_host()))


@app.route("/qobuz/oauth/status")
def qobuz_oauth_status():
    """Token state plus the two preconditions for the redirect to be caught."""
    conf = _upmpdcli_conf_path()
    options = _upmpdcli_options(conf) if conf else {}
    plugin_path = os.path.join(
        options.get("pkgdatadir") or "/usr/local/share/upmpdcli",
        "cdplugins", "qobuz", "qobuz-app.py")
    try:
        plugin_running = subprocess.run(
            ["pgrep", "-f", "/qobuz-app.py"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=2).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        plugin_running = False
    return jsonify({
        "ok":               True,
        "upmpdcli_running": _service_running(UPMPDCLI_SERVICE),
        "script":           QOBUZ_OAUTH_SCRIPT,
        "script_present":   os.path.isfile(QOBUZ_OAUTH_SCRIPT),
        "upmpdcli_config":  conf,
        "plugin_path":      plugin_path,
        "plugin_present":   os.path.isfile(plugin_path),
        "plugin_enabled":   bool(options.get("qobuzuser")),
        "plugin_running":   plugin_running,
        **_qobuz_token_state(),
    })


@app.route("/qobuz/oauth/start", methods=["POST"])
def qobuz_oauth_start():
    """Run upmpdcli's qobuz-init-oauth.py and hand back the sign-in URLs.

    The script only prints them and exits, so there is nothing to keep alive
    here: the redirect is caught by upmpdcli itself, and the browser doing the
    signing in can be anywhere — which is the point of driving this from the
    panel on a headless box."""
    if not os.path.isfile(QOBUZ_OAUTH_SCRIPT):
        return jsonify({"ok": False,
                        "error": f"OAuth script not found: {QOBUZ_OAUTH_SCRIPT}"})
    conf = _upmpdcli_conf_path()
    if not conf:
        return jsonify({"ok": False, "error": "upmpdcli.conf not found; set "
                                              "upmpdcli_config in [qobuz_oauth]"})
    try:
        r = subprocess.run(["python3", QOBUZ_OAUTH_SCRIPT, "-c", conf],
                           capture_output=True, text=True,
                           timeout=QOBUZ_OAUTH_TIMEOUT, env=_env())
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": f"{os.path.basename(QOBUZ_OAUTH_SCRIPT)} "
                                              f"timed out after {QOBUZ_OAUTH_TIMEOUT}s"})
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)})

    output = (r.stdout or "") + (r.stderr or "")
    urls = _oauth_candidates(output, _browser_request_host())
    if not urls:
        return jsonify({"ok": False, "error": output.strip() or "no sign-in URL in output"})
    return jsonify({
        "ok":               True,
        "urls":             urls,
        "output":           output.strip(),
        "upmpdcli_running": _service_running(UPMPDCLI_SERVICE),
        **_qobuz_token_state(),
    })


@app.route("/renderer/restart", methods=["POST"])
def renderer_restart():
    """Restart one renderer in place, without switching to the other.  Used
    after an OAuth sign-in so upmpdcli picks the new token up."""
    target = (request.get_json(silent=True) or {}).get("target")
    if target not in SWITCHABLE_SERVICES:
        return jsonify({"ok": False, "error": "invalid target"}), 400
    try:
        _service_action(target, "onestop")
        if _service_running(target):
            return jsonify({"ok": False, "error": f"could not stop {target}"})
        r = _service_action(target, "onestart")
        if r.returncode != 0 and not _service_running(target):
            return jsonify({"ok": False,
                            "error": f"starting {target}: {(r.stderr or r.stdout).strip()}"})
        return jsonify({"ok": True, "running": _service_running(target)})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/mpd/restart", methods=["POST"])
def mpd_restart():
    """Restart MPD itself.  Its own Restart=on-failure only fires on a crash;
    a wedge that leaves the process up but its accept() loop starved (see
    etc/sudoers.d/omdrcctrl-renderer.in) has no other recovery."""
    try:
        _service_action(MPD_SERVICE, "onestop")
        if _service_running(MPD_SERVICE):
            return jsonify({"ok": False, "error": "could not stop mpd"})
        r = _service_action(MPD_SERVICE, "onestart")
        if r.returncode != 0 and not _service_running(MPD_SERVICE):
            return jsonify({"ok": False,
                            "error": f"starting mpd: {(r.stderr or r.stdout).strip()}"})
        return jsonify({"ok": True, "running": _service_running(MPD_SERVICE)})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/mpd/info")
def mpd_info():
    import kiosk
    try:
        # pgrep -x is reliable on both Linux and FreeBSD; avoids ps flag
        # incompatibilities. musicpd is the FreeBSD port binary name.
        pid = None
        for name in ("musicpd", "mpd"):
            r = subprocess.run(["pgrep", "-x", name],
                               capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                pids = r.stdout.strip().split()
                if pids:
                    pid = pids[0]
                    break

        running = pid is not None
        cpu_total = 0.0
        conf = None

        if running:
            # One -o per column: FreeBSD reads everything after "pcpu=" as its title.
            r2 = subprocess.run(["ps", "-p", pid, "-o", "pcpu=", "-o", "args="],
                                capture_output=True, text=True, timeout=3)
            for line in r2.stdout.splitlines():
                parts = line.split(None, 1)
                if not parts:
                    continue
                try:
                    cpu_total += float(parts[0])
                except ValueError:
                    pass
                if conf is None and len(parts) > 1:
                    conf = _mpd_conf_from_cmdline(parts[1].strip())

        # Fallback: probe common default config paths (Linux and FreeBSD)
        if not conf:
            for p in ("/usr/local/etc/musicpd.conf",
                      "/usr/local/etc/mpd.conf",
                      "/etc/mpd.conf",
                      os.path.expanduser("~/.config/mpd/mpd.conf"),
                      os.path.expanduser("~/.mpdconf")):
                if os.path.isfile(p):
                    conf = p
                    break

        port = _mpd_port_from_conf(conf) if conf else None
        mpc = _mpc_status(port)
        is_linux = platform.system() == "Linux"
        voss_rate = _virtual_oss_rate() if not is_linux else None
        bridge_rate = _pcm_bridge_rate() if not is_linux else None
        bridge_backend = ("pcm_bridge" if bridge_rate else
                          "virtual_oss" if voss_rate else "none")
        alsa_hw   = _alsa_hw_params()   if is_linux     else None
        alsa_rate = alsa_hw["rate"] if alsa_hw else None
        bf_rate = _brutefir_rate()
        if bridge_rate:
            rate_status, path_status = _pcm_bridge_path_status(
                mpc["sample_rate"], bridge_rate, bf_rate)
        else:
            rate_status = _rate_status(mpc["sample_rate"], voss_rate, bf_rate)
            path_status = _path_status(rate_status, bf_rate is not None)
            if _IS_LINUX:
                route = _capture_route(_active_brutefir_conf())
                if route:
                    path_status = {"kind": "drc" if route == "drc" else "unknown",
                                   "text": {"drc": "Input routed through BruteFIR",
                                            "direct": "DRC bypassed · direct DAC playback",
                                            "unknown": "DRC route unverified"}[route],
                                   "detail": "Live ALSA input route"}
        return jsonify({
            "ok":      True,
            "running": running,
            "cpu":     round(cpu_total, 1),
            "conf":    conf  or "(unknown)",
            "port":    port  or "6600",
            "client":  mpc["client"] or "(not found)",
            "state":   mpc["state"],
            "song":    mpc["song"],
            "title":   mpc["title"],
            "album":   mpc["album"],
            "audio":   mpc["audio"],
            "sample_rate": mpc["sample_rate"],
            "bit_depth": mpc["bit_depth"],
            "channels": mpc["channels"],
            "mpc_error": mpc["error"],
            "is_linux": is_linux,
            "virtual_oss_rate": voss_rate,
            "bridge_backend": bridge_backend,
            "bridge_rate": bridge_rate or voss_rate,
            "alsa_rate": alsa_rate,
            "alsa": alsa_hw,
            "brutefir_rate": bf_rate,
            "rate_status": rate_status,
            "path_status": path_status,
            # how a person starts it: not just "musicpd start" on FreeBSD
            "mpd_start": None if running else kiosk.mpd_start_command(),
        })
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


def _read_memory() -> dict:
    try:
        system = platform.system()
        if system == "Linux":
            info: dict[str, int] = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    info[k.strip()] = int(v.strip().split()[0]) * 1024
            total     = info["MemTotal"]
            available = info["MemAvailable"]
            free      = info["MemFree"]
        elif system == "FreeBSD":
            r = subprocess.run(
                ["sysctl", "-n",
                 "hw.physmem",
                 "vm.stats.vm.v_page_size",
                 "vm.stats.vm.v_free_count",
                 "vm.stats.vm.v_inactive_count",
                 "vm.stats.vm.v_cache_count"],
                capture_output=True, text=True, timeout=5,
            )
            vals = [int(x) for x in r.stdout.split()]
            physmem, psize, v_free, v_inactive, v_cache = vals
            total     = physmem
            free      = v_free * psize
            available = (v_free + v_inactive + v_cache) * psize
        else:
            return {"ok": False, "error": f"unsupported platform: {system}"}
        used = total - available
        return {"ok": True, "total": total, "used": used, "free": free, "available": available}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.route("/system/sndstat")
def system_sndstat():
    try:
        sys = platform.system()
        if sys == "FreeBSD":
            with open("/dev/sndstat", errors="replace") as f:
                raw = f.read()
            lines = []
            for line in raw.splitlines():
                lines.append(_decode_sndstat_fmt(line))
            return jsonify({"ok": True, "lines": lines})
        elif sys == "Linux":
            r = subprocess.run(["aplay", "-l"],
                               capture_output=True, text=True, timeout=5)
            return jsonify({"ok": True, "lines": r.stdout.splitlines()})
        else:
            return jsonify({"ok": False, "error": f"unsupported platform: {sys}"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/system/advanced")
def system_advanced():
    if platform.system() != "FreeBSD":
        return jsonify({"ok": False, "error": "FreeBSD only"})

    sections = []
    for cmd in (["sysctl", f"dev.pcm.{_dac_unit()}"], ["sysctl", "hw.usb.uaudio"]):
        try:
            r = subprocess.run(
                cmd,
                capture_output=True, text=True, timeout=5, env=_env(),
            )
            output = (r.stdout + r.stderr).strip()
            sections.append({
                "title": " ".join(cmd),
                "ok": r.returncode == 0,
                "output": output or f"exit {r.returncode}",
            })
        except subprocess.TimeoutExpired:
            sections.append({
                "title": " ".join(cmd),
                "ok": False,
                "output": "timeout",
            })

    return jsonify({"ok": True, "sections": sections})


@app.route("/audio/diagnostics")
def audio_diagnostics_state():
    monitor = _audio_diagnostics()
    result = monitor.state()
    result["history"] = monitor.history(request.args.get("history", 12))
    return jsonify(result)


@app.route("/audio/diagnostics/control", methods=["POST"])
def audio_diagnostics_control():
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid configuration request token"}), 403
    body = request.get_json(silent=True) or {}
    try:
        result = _audio_diagnostics().set_control(
            str(body.get("name", "")), int(body.get("value")),
        )
        result["history"] = _audio_diagnostics().history(12)
        return jsonify(result)
    except (TypeError, ValueError, RuntimeError) as error:
        return jsonify({"ok": False, "error": str(error)}), 400


@app.route("/audio/diagnostics/mark", methods=["POST"])
def audio_diagnostics_mark():
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid configuration request token"}), 403
    body = request.get_json(silent=True) or {}
    record = _audio_diagnostics().mark(str(body.get("note", "")))
    return jsonify({"ok": True, "record": record})


@app.route("/system/memory")
def system_memory():
    return jsonify(_read_memory())


@app.route("/system/topcpu")
def system_topcpu():
    global _TOPCPU_CACHE, _TOPCPU_CACHE_AT
    now = time.monotonic()
    if _TOPCPU_CACHE is not None and now - _TOPCPU_CACHE_AT < TOPCPU_INTERVAL:
        return jsonify(_TOPCPU_CACHE)

    try:
        procs = []
        for row in _ps_processes():
            if _hide_from_topcpu(row):
                continue
            if row["cpu"] >= TOPCPU_THRESHOLD:
                procs.append(row)
        procs.sort(key=lambda p: p["cpu"], reverse=True)
        _TOPCPU_CACHE = {
            "ok": True,
            "procs": procs,
            "threshold": TOPCPU_THRESHOLD,
            "interval": TOPCPU_INTERVAL,
        }
        _TOPCPU_CACHE_AT = now
        return jsonify(_TOPCPU_CACHE)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/spectrum/settings")
def spectrum_settings():
    seq, frame = _SPECTRUM.snapshot()
    return jsonify({
        "ok": True,
        "seq": seq,
        "frame": frame,
        **_SPECTRUM.settings(),
    })


@app.route("/spectrum/floor", methods=["POST"])
def spectrum_floor():
    """Set (and remember) the analyzer floor in dBFS."""
    global SPECTRUM_FLOOR_DB
    raw = request.form.get("floor_db", request.args.get("floor_db"))
    if raw is None and request.is_json:
        raw = (request.get_json(silent=True) or {}).get("floor_db")
    try:
        floor = max(-90.0, min(-24.0, float(raw)))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "floor_db must be a number"}), 400
    SPECTRUM_FLOOR_DB = floor
    _write_state_float(_FLOOR_STATE_FILE, floor)
    return jsonify({"ok": True, "floor_db": round(floor, 1)})


@app.route("/spectrum/margin", methods=["POST"])
def spectrum_margin():
    """Set (and remember) how much sooner than the sound the box sends the frames.

    Meter calibration calls this when a screen finds the meters arriving AFTER
    the sound, which the screen's own delay cannot fix: a bigger margin means a
    smaller hold-back, for every screen (the others were early already and just
    wait a little more).  It takes effect on the analyzer's next frames."""
    global SPECTRUM_DRC_DELAY_MARGIN_MS
    body = request.get_json(silent=True) or {}
    raw = body.get("margin_ms", request.form.get("margin_ms"))
    try:
        margin = max(0.0, min(SPECTRUM_DRC_DELAY_MARGIN_MAX_MS, float(raw)))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "margin_ms must be a number"}), 400
    SPECTRUM_DRC_DELAY_MARGIN_MS = margin
    _write_state_float(_MARGIN_STATE_FILE, margin)
    terms = _drc_display_delay_breakdown()
    return jsonify({"ok": True, "margin_ms": round(margin, 1),
                    "drc_delay_base_ms": round(terms.get("total", 0.0) * 1000.0, 1),
                    "drc_delay_terms_ms": _drc_delay_terms_ms(terms)})


# What a compact DR stream carries (the kiosk's widgets/dr.js reads no more):
# the analyzer's status, and the DR state and history.
_DR_STREAM_FIELDS = ("ok", "state", "error", "rate", "source", "source_label", "dr")
# Both compact level consumers (kiosk and plasmoid) use these fields. In
# particular, a VU listener must not inherit FFT arrays merely because another
# listener enabled bands on their shared analyzer thread.
_LEVEL_STREAM_FIELDS = ("ok", "state", "error", "rate", "source", "source_label",
                        "vu", "published")
_MUSIC_STREAM_FIELDS = _LEVEL_STREAM_FIELDS + ("bands", "left", "right")


def _release_stream(mode: str, wants_bands: bool, wants_clip: bool = False):
    """Let go of an analyzer stream.  A DR stream is let go of only after
    DR_HOLD_SECONDS: the rolling DR history lives only while a DR listener is
    attached (the next first listener starts it afresh), so without the hold a
    reload of the page would always lose it.  A listener that comes back within
    the hold joins the still-running history and receives all of it at once."""
    if mode == "dr" and DR_HOLD_SECONDS > 0:
        timer = threading.Timer(DR_HOLD_SECONDS, _SPECTRUM.release,
                                kwargs={"wants_bands": wants_bands, "wants_dr": True})
        timer.daemon = True
        timer.start()
        return timer
    _SPECTRUM.release(wants_bands, wants_dr=mode == "dr",
                      wants_clip=wants_clip)
    return None


@app.route("/spectrum/stream")
def spectrum_stream():
    if not SPECTRUM_ENABLED:
        return jsonify({"ok": False, "error": "spectrum analyzer disabled"}), 404
    # VU and rolling DR share the FIFO reader without costing an FFT.
    raw_mode = request.args.get("mode")
    wants_clip = raw_mode in ("vu-clip", "music-clip")
    if wants_clip:
        raw_mode = raw_mode.removesuffix("-clip")
    mode = raw_mode if raw_mode in ("precision", "vu", "dr") else "music"
    wants_bands = mode not in ("vu", "dr")
    # max_s: end the stream after this many seconds, for a client that cannot
    # close one itself.  Qt's QML XMLHttpRequest is such a client: abort()
    # leaves the socket open and still downloading, so the KDE plasmoid
    # (kde/omdrc-plasmoid) would hold the analyzer on for ever after a pause.
    # It asks for bounded streams and opens the next before this one ends, so
    # the listener count, and with it MPD's FIFO output, never drops to zero.
    try:
        max_s = float(request.args.get("max_s", "0"))
    except ValueError:
        max_s = 0.0
    max_s = min(3600.0, max(5.0, max_s)) if math.isfinite(max_s) and max_s > 0 else 0.0
    # compact=1 (the kiosk): send each stream only what its mode is for.  A DR
    # stream carries the DR fields alone, and only when they change (every
    # DR_PUBLISH_SECONDS while playing) instead of every 25-Hz level frame,
    # and of the history only the blocks this connection has not had yet
    # ("dr_blocks_add"; the whole of it, "dr_blocks", on connecting and
    # whenever it starts afresh), with its length, end and generation to keep
    # in step.  A client that reconnects all the time (the plasmoid's bounded
    # streams) says which history it has, dr_gen and dr_end, and is sent only
    # what follows that; a
    # level/spectrum stream drops the DR state, and leaves out "bands" (the
    # static labels and edges) while they are the ones this connection last
    # sent, for the client to fill back in.  Without it, every frame whole, as
    # the panel, the plasmoid and the Android levels screen read them.
    compact = request.args.get("compact") == "1"
    try:
        held = (int(request.args.get("dr_gen", "-1")), int(request.args.get("dr_end", "0")))
    except ValueError:
        held = (-1, 0)

    def events():
        _SPECTRUM.acquire(mode, wants_clip=wants_clip)
        deadline = time.monotonic() + max_s if max_s else None
        dr_revision = -1
        dr_last = None              # compact DR: the fields last sent
        dr_gen, dr_end = held       # compact DR: the history this connection has
        bands_last = None           # compact levels: the bands last sent

        def payload(frame):
            nonlocal dr_revision, dr_last, bands_last, dr_gen, dr_end
            if compact and mode == "dr":
                frame = {k: frame[k] for k in _DR_STREAM_FIELDS if k in frame}
                fresh = _SPECTRUM.dr_revision != dr_revision     # read again, locked, below
                if frame == dr_last and not fresh:
                    return None
                dr_last = frame
                body = json.dumps({**frame, "sent": int(time.time() * 1000)},
                                  separators=(",", ":"))
                if not fresh:
                    return f"data: {body}\n\n"
                dr_revision, dr_gen, dr_end, length, whole, blocks = \
                    _SPECTRUM.dr_history_since(dr_gen, dr_end)
                end = dr_end
                key = "dr_blocks" if whole else "dr_blocks_add"
                sep = "," if len(body) > 2 else ""
                return (f'data: {body[:-1]}{sep}"dr_blocks_gen":{dr_gen},"dr_blocks_end":{end},'
                        f'"dr_blocks_len":{length},"{key}":{blocks}}}\n\n')
            elif compact:
                fields = _LEVEL_STREAM_FIELDS if mode == "vu" else _MUSIC_STREAM_FIELDS
                frame = {k: frame[k] for k in fields if k in frame}
                if "bands" in frame:
                    if frame["bands"] == bands_last:
                        del frame["bands"]
                    else:
                        bands_last = frame["bands"]
            # When it was sent (ms, this host's clock): a screen that finds the frames
            # reaching it ever later is reading a backlog queued in the network and
            # reconnects to drop it (kiosk core.js, K.streams).
            frame = {**frame, "sent": int(time.time() * 1000)}
            if mode == "dr":
                revision, history = _SPECTRUM.dr_history_json()
                if revision != dr_revision:
                    dr_revision = revision
                    body = json.dumps(frame, separators=(",", ":"))
                    # Splice the shared serialization instead of encoding
                    # the whole history again for every connected client.
                    sep = "," if len(body) > 2 else ""
                    return f'data: {body[:-1]}{sep}"dr_blocks":{history}}}\n\n'
            return f"data: {json.dumps(frame, separators=(',', ':'))}\n\n"

        try:
            seq, frame = _SPECTRUM.snapshot()
            yield payload(frame)
            written = time.monotonic()
            while deadline is None or time.monotonic() < deadline:
                next_seq, frame = _SPECTRUM.wait_next(seq, timeout=1.0)
                if next_seq != seq:
                    seq = next_seq
                    chunk = payload(frame)
                    if chunk is not None:
                        yield chunk
                        written = time.monotonic()
                    if _SPECTRUM.stop_event.is_set():
                        break
                # A silent or paused source produces no changed frames, and a
                # compact DR stream skips the ones that change nothing it carries.
                # Keep the connection writable so a closed/hidden tab is
                # noticed promptly and its last listener disables MPD's
                # otherwise idle 48-kHz FIFO output.
                if time.monotonic() - written >= 1.0:
                    yield ": keepalive\n\n"
                    written = time.monotonic()
        except GeneratorExit:
            pass
        finally:
            _release_stream(mode, wants_bands, wants_clip)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    if max_s:
        headers["X-Stream-Max-S"] = f"{max_s:g}"    # tells the client it is honoured
    return Response(events(), mimetype="text/event-stream", headers=headers)


# ── is the DRC chain installed on this box at all? ───────────────────────────
# A box that ships no BruteFIR (or, on FreeBSD, no virtual_oss) is a perfectly
# good control box: MPD plays straight to the DAC, and drc.sh reports that and
# succeeds instead of failing a reconcile.  The panel must not then offer rate,
# OFF and CD-input buttons whose only possible outcome is "DRC unavailable", so
# the whole DRC card — and the kiosk's DRC page — is hidden.
#
# Same rule as drc.sh's chain_missing(): PATH first, then the usual install
# locations, because services run with a minimal PATH.  Cached briefly so a
# `pkg install brutefir` is picked up without restarting omdrcctrl, while an
# ordinary page load does not stat the filesystem repeatedly.
_CHAIN_FALLBACK_PATHS = {
    "brutefir": ("/usr/local/bin/brutefir", "/usr/bin/brutefir"),
    "virtual_oss": ("/usr/local/sbin/virtual_oss", "/usr/local/bin/virtual_oss",
                    "/usr/sbin/virtual_oss"),
    "omdrc-pcm-bridge": ("/usr/local/sbin/omdrc-pcm-bridge",),
}
_CHAIN_CACHE_S = 30.0
_chain_missing_cache: tuple[float, tuple[str, ...]] = (0.0, ())


def _binary_present(name: str) -> bool:
    if shutil.which(name, path=_env().get("PATH")):
        return True
    return any(os.access(path, os.X_OK)
               for path in _CHAIN_FALLBACK_PATHS.get(name, ()))


def _drc_chain_missing() -> tuple[str, ...]:
    """The chain binaries this box lacks — () when DRC can run at all."""
    global _chain_missing_cache
    stamp, cached = _chain_missing_cache
    now = time.monotonic()
    if stamp and now - stamp < _CHAIN_CACHE_S:
        return cached
    missing_list = [] if _binary_present("brutefir") else ["brutefir"]
    if not _IS_LINUX and not (_binary_present("virtual_oss") or
                              _binary_present("omdrc-pcm-bridge")):
        missing_list.append("virtual_oss or omdrc-pcm-bridge")
    missing = tuple(missing_list)
    _chain_missing_cache = (now, missing)
    return missing


def _drc_available() -> bool:
    return not _drc_chain_missing()


def _drc_script() -> str | None:
    """The drc.sh entry point, derived from the configured drc_status command —
    its sibling in every supported layout:

        installed      ${PREFIX}/bin/omdrc-status  -> ${PREFIX}/bin/omdrc

    In an installed tree drc.sh itself lives in libexec, not beside the status
    command, so the plain `<dir>/drc.sh` guess resolves to a file that does not
    exist; the PATH wrapper next to omdrc-status is the right target.  Each
    candidate is checked for existence, and `omdrc` on PATH is the last resort,
    so a wrong guess surfaces as "not configured" instead of a command that
    silently fails to run.  Returns None when nothing runnable is found."""
    cmd = CMD_MAP.get("drc_status")
    if cmd:
        try:
            argv0 = shlex.split(cmd["cmd"])[0]
        except (ValueError, IndexError):
            argv0 = cmd["cmd"].strip()
        directory, base = os.path.split(argv0)
        candidates = []
        if base.endswith("-status"):
            candidates.append(os.path.join(directory, base[:-len("-status")]))
        for path in candidates:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return shutil.which("omdrc")


@app.route("/drc/status")
def drc_status_api():
    script = _drc_script()
    if not script:
        return jsonify({"ok": False, "error": "drc_status not configured"})
    try:
        r = subprocess.run(
            [script, "status"],
            capture_output=True, text=True, timeout=10, env=_env(),
        )
        rows = []
        route = _routed_drc({}, _active_brutefir_conf()) if _IS_LINUX else {}
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line or ':' not in line:
                continue
            k, _, v = line.partition(':')
            if k.strip() == "Active config" and route.get("route_message"):
                v = route["route_message"]
            rows.append({"key": k.strip(), "value": v.strip()})
        return jsonify({"ok": True, "rows": rows})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


def _drc_geometries(script: str) -> list[str]:
    """Filter sets installed under configs/, as reported by drc.sh."""
    r = subprocess.run(
        [script, "geometry", "--list"],
        capture_output=True, text=True, timeout=5, env=_env(),
    )
    if r.returncode != 0:
        return []
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]


# Switching filter set restarts the whole chain (virtual_oss, brutefir, the MPD
# output) and includes the DAC warm-up and its verify retries, so it can take
# tens of seconds.  Wait it out rather than returning early: the outcome — which
# set and which rate actually came up — is the whole point of the request.
_GEOMETRY_SWITCH_TIMEOUT = 120


def _run_drc_switch(script: str, arguments: list[str], action: str):
    """Run a chain-rebuilding drc.sh command without daemon pipe hangs."""
    log = tempfile.NamedTemporaryFile(
        mode="w+b", prefix=f"omdrcctrl-{action}-", suffix=".log", delete=False)
    log_path = log.name
    try:
        proc = subprocess.Popen(
            [script, *arguments], env=_env(), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
    except Exception as error:
        log.close()
        _unlink_quietly(log_path)
        return {"ok": False, "error": str(error)}
    log.close()
    try:
        rc = proc.wait(timeout=_GEOMETRY_SWITCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        threading.Thread(target=_wait_and_cleanup, args=(proc, log_path), daemon=True).start()
        return {"ok": False, "error": f"timeout switching {action}"}
    output = _read_text_quietly(log_path).strip()
    _unlink_quietly(log_path)
    if rc != 0:
        return {"ok": False, "error": output or f"exit {rc}", "output": output}
    return {"ok": True, "output": output}


@app.route("/drc/geometry", methods=["GET", "POST"])
def drc_geometry():
    cmd = CMD_MAP.get("drc_status")
    script = _drc_script()
    if not cmd or not script:
        return jsonify({"ok": False, "error": "drc_status not configured"})

    if request.method == "POST":
        want = (request.get_json(silent=True) or {}).get("geometry", "")
        want = str(want).strip()
        try:
            available = _drc_geometries(script)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)})
        # Only ever pass back a name drc.sh itself listed: the request body must
        # not be able to turn into an argument of its own.
        if want not in available:
            return jsonify({"ok": False, "error": f"unknown filter set: {want}"})
        result = _run_drc_switch(script, ["geometry", want], "filter set")
        if result["ok"]:
            result["geometry"] = want
        return jsonify(result)

    try:
        r = subprocess.run(
            cmd["cmd"] + " --geometry",
            shell=True, env=_env(),
            capture_output=True, text=True, timeout=5,
        )
        geo = r.stdout.strip()
        if r.returncode != 0 or not geo:
            return jsonify({"ok": False, "error": r.stderr.strip() or "empty"})
        try:
            available = _drc_geometries(script)
        except Exception:
            available = []
        # The active set always appears in the list, even if it somehow is not
        # on disk any more — the UI must be able to show what is running.
        if geo not in available:
            available.append(geo)
        return jsonify({"ok": True, "geometry": geo, "available": available})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


def _drc_designs(script: str) -> list[str]:
    result = subprocess.run(
        [script, "design", "--list"], capture_output=True, text=True,
        timeout=5, env=_env(),
    )
    if result.returncode:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _drc_saved_session(script: str) -> dict:
    """Read the one authoritative restore session maintained by drc.sh."""
    result = subprocess.run(
        [script, "session"], capture_output=True, text=True,
        timeout=5, env=_env(),
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "cannot read saved DRC session")
    session: dict[str, object] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in {"geometry", "power", "source", "mode", "rate",
                                 "design", "label", "backend"}:
            session[key] = value.strip()
    missing = {"geometry", "power", "mode", "rate", "design"} - session.keys()
    if missing:
        raise RuntimeError(f"incomplete saved DRC session: {', '.join(sorted(missing))}")
    try:
        session["rate"] = int(str(session["rate"]))
    except ValueError as error:
        raise RuntimeError("invalid rate in saved DRC session") from error
    # Named here rather than in the page, so the tokens have one spelling on
    # the box: the same table names the input the bridge is actually holding.
    saved_source = str(session.get("source", "music"))
    session["source_label"] = ("" if saved_source in ("", "music")
                               else CDIN_SOURCE_LABELS.get(saved_source,
                                                           saved_source))
    session["auto_saved"] = True
    return session


def _active_design_identity() -> dict:
    """Describe and provenance-check the config actually loaded by BruteFIR."""
    conf_path = _active_brutefir_conf()
    if not conf_path:
        return _routed_drc({
            "running": False,
            "verification": {"status": "stopped", "message": "BruteFIR is not running"},
        }, None)
    rate_from_name, selector = _design_selector_from_conf(conf_path)
    identity: dict[str, object] = {
        "running": True,
        "backend": ("snd_aloop" if _IS_LINUX else
                    "pcm_bridge" if _pcm_bridge_args() else
                    "virtual_oss" if _virtual_oss_args() else "none"),
        "geometry": os.path.basename(os.path.dirname(conf_path)),
        "rate": rate_from_name,
        "design": selector,
        "config": os.path.basename(conf_path),
        # What is feeding it.  The rate cannot stand in for this — 96,000 Hz
        # reads the same whether it is a hi-res file through MPD or the analog
        # input — and the bridge is the only thing that knows, so this comes
        # off its log rather than off the saved intent.
        "input": _engaged_capture_input(),
    }
    try:
        parsed = _parse_brutefir_conf(conf_path)
        if parsed.get("rate"):
            identity["rate"] = parsed["rate"]
        bundle, verification = _verified_filter_bundle(parsed)
        identity["verification"] = verification
        if bundle:
            manifest = bundle["manifest"]
            identity.update({
                "bundle_id": manifest["bundle_id"],
                "design_id": manifest.get("design_id", manifest["variant"]),
                "description": manifest.get(
                    "description", manifest.get("design_id", manifest["variant"])),
                "source_directory": manifest["source"]["directory"],
                "source_project": manifest["source"].get("project", {}),
                "session": manifest["source"].get("measurements", {}),
                "response_available": manifest.get("response_available", True),
                "response_unavailable_reason": bundle["analysis"].get(
                    "unavailable_reason", ""),
            })
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        identity["verification"] = {"status": "mismatch", "message": str(error)}
    return _routed_drc(identity, conf_path)


def _session_matches_active(session: dict, active: dict) -> bool:
    if active.get("route") == "unknown":
        return False
    if active.get("route") == "direct":
        return session.get("power") == "off" and session.get("source") in ("cdin", "linein")
    if session.get("power") == "off":
        return not active.get("running")
    return bool(
        active.get("running") and
        active.get("geometry") == session.get("geometry") and
        active.get("rate") == session.get("rate") and
        active.get("design") == session.get("design") and
        (not session.get("backend") or active.get("backend") == session.get("backend"))
    )


@app.route("/drc/design", methods=["GET", "POST"])
def drc_design():
    """List or switch immutable filter designs within the active geometry."""
    script = _drc_script()
    if not script:
        return jsonify({"ok": False, "error": "drc_status not configured"})
    try:
        available = _drc_designs(script)
        if request.method == "POST":
            want = str((request.get_json(silent=True) or {}).get("design", "")).strip()
            if want not in available:
                return jsonify({"ok": False, "error": f"unknown filter design: {want}"})
            before_session = _drc_saved_session(script)
            before = _active_design_identity()
            result = _run_drc_switch(script, ["design", want], "filter design")
            after_session = _drc_saved_session(script)
            after = _active_design_identity()
            result.update({
                "requested": want,
                "transition": {
                    "from": before.get("design", before_session.get("design")),
                    "to": want,
                },
                "active": after,
                "session": after_session,
            })
            if not result["ok"]:
                return jsonify(result)
            if after_session.get("power") == "off":
                if after_session.get("design") != want:
                    result.update(ok=False, error="requested design was not saved for restore")
                else:
                    result.update(design=want, state="saved")
                return jsonify(result)
            if not after.get("running") or after.get("design") != want:
                result.update(
                    ok=False,
                    error=after.get("route_message") or (f"switch command completed, but active config is "
                           f"{after.get('design', 'not running')} instead of {want}"),
                )
                return jsonify(result)
            verification = after.get("verification", {})
            if want.startswith("@") and verification.get("status") != "verified":
                result.update(
                    ok=False,
                    error=("design is active, but its config/filter provenance could not be verified: "
                           f"{verification.get('message', 'unknown mismatch')}"),
                )
                return jsonify(result)
            result.update(
                design=want,
                state="active",
                assurance=verification.get("status", "unknown"),
            )
            return jsonify(result)

        session = _drc_saved_session(script)
        active = _active_design_identity()
        current = str(active.get("design") if active.get("running") else session["design"])
        session["matches_active"] = _session_matches_active(session, active)
        return jsonify({
            "ok": True,
            "design": current,
            "available": available,
            "active": active,
            "session": session,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)})


@app.route("/drc/session", methods=["GET", "POST"])
def drc_session():
    """Show or restore the persistent DRC session used at boot/hotplug."""
    script = _drc_script()
    if not script:
        return jsonify({"ok": False, "error": "drc_status not configured"})
    try:
        if request.method == "GET":
            session = _drc_saved_session(script)
            active = _active_design_identity()
            session["matches_active"] = _session_matches_active(session, active)
            return jsonify({"ok": True, "session": session, "active": active})
        action = str((request.get_json(silent=True) or {}).get("action", "")).strip()
        if action != "restore":
            return jsonify({"ok": False, "error": "unknown session action"}), 400
        before = _active_design_identity()
        result = _run_drc_switch(script, ["restore"], "saved session")
        session = _drc_saved_session(script)
        active = _active_design_identity()
        matches = _session_matches_active(session, active)
        session["matches_active"] = matches
        assurance = (
            "off" if session.get("power") == "off" else
            active.get("verification", {}).get("status", "unknown")
        )
        result.update({
            "session": session, "active": active, "before": before,
            "assurance": assurance,
        })
        if result["ok"] and not matches:
            result.update(ok=False, error="restore completed, but the active chain does not match the saved session")
        if (result["ok"] and session.get("power") == "on" and
                str(session.get("design", "")).startswith("@") and
                active.get("verification", {}).get("status") != "verified"):
            result.update(
                ok=False,
                error="saved design is active, but its config/filter provenance is not verified",
            )
        return jsonify(result)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)})


@app.route("/drc/backend", methods=["GET", "POST"])
def drc_backend():
    """Select the persistent FreeBSD MPD-to-BruteFIR transport."""
    if _IS_LINUX:
        return jsonify({"ok": False, "error": "backend switching is FreeBSD-only"}), 400
    script = _drc_script()
    if not script:
        return jsonify({"ok": False, "error": "drc_status not configured"})
    available = [name for name, binary in (
        ("virtual_oss", "virtual_oss"),
        ("pcm_bridge", "omdrc-pcm-bridge"),
    ) if _binary_present(binary)]
    try:
        if request.method == "POST":
            wanted = str((request.get_json(silent=True) or {}).get("backend", "")).strip()
            if wanted not in available:
                return jsonify({"ok": False, "error": f"backend unavailable: {wanted}"}), 400
            result = _run_drc_switch(script, ["backend", wanted], "backend")
        else:
            result = {"ok": True}
        session = _drc_saved_session(script)
        active = _active_design_identity()
        result.update(backend=session.get("backend", "virtual_oss"),
                      available=available, active_backend=active.get("backend", "none"),
                      session=session)
        if request.method == "POST" and result["ok"] and session.get("power") == "on" \
                and active.get("backend") != wanted:
            result.update(ok=False, error="selected backend did not become active")
        return jsonify(result)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)})


@app.route("/filter-response")
def filter_response_page():
    return render_template("filter_response.html")


@app.route("/brutefir-config")
def brutefir_config_page():
    return render_template("brutefir_config.html")


@app.route("/drc/brutefir-config")
def drc_brutefir_config():
    """Live BruteFIR command, config identity and RAW-filter headroom."""
    try:
        state = _active_brutefir_configuration()
        return jsonify(_routed_drc(state, state.get("config_path")))
    except FileNotFoundError as error:
        return jsonify({
            "ok": False, "running": False,
            "error": f"active BruteFIR configuration not found: {error}",
        })
    except ImportError:
        return jsonify({
            "ok": False, "running": False,
            "error": "numpy is required for live filter headroom analysis",
        })
    except Exception as error:
        return jsonify({"ok": False, "running": False, "error": str(error)})


@app.route("/drc/brutefir-peak")
def drc_brutefir_peak():
    """BruteFIR's own peak-hold, tailed from its log.

    Deliberately cheap to poll every couple of seconds: unlike
    /drc/brutefir-config this never opens or FFTs a coefficient file, it only
    tails a bounded window of /tmp/brutefir.out.
    """
    try:
        status = _brutefir_peak_status()
        status["safety_limit_db"] = _configured_brutefir_safety_limit_db()
        return jsonify(status)
    except Exception as error:
        return jsonify({"available": False, "error": str(error)})




@app.route("/drc/brutefir-peak/reset", methods=["POST"])
def drc_brutefir_peak_reset():
    """Reset BruteFIR peak/overflow hold and hide pre-reset log records."""
    global _BRUTEFIR_PEAK_RESET_MARK
    if _active_brutefir_process() is None:
        return jsonify({"ok": False, "error": "BruteFIR is not running"}), 409
    try:
        _brutefir_cli("rpk")
        try:
            stat = os.stat("/tmp/brutefir.out")
            _BRUTEFIR_PEAK_RESET_MARK = (stat.st_dev, stat.st_ino, stat.st_size)
        except OSError:
            _BRUTEFIR_PEAK_RESET_MARK = None
        return jsonify({"ok": True})
    except OSError as error:
        return jsonify({"ok": False, "error": f"BruteFIR CLI unavailable: {error}"}), 503
    except RuntimeError as error:
        return jsonify({"ok": False, "error": str(error)}), 502
@app.route("/drc/brutefir-rti")
def drc_brutefir_rti():
    """BruteFIR's own real-time index (DSP scheduling headroom), tailed from
    its log — the gauge next to the active rate's Apply button on the control
    page polls this, separately from the peak-dBFS meter above."""
    try:
        return jsonify(_brutefir_rti_status())
    except Exception as error:
        return jsonify({"available": False, "error": str(error)})



@app.route("/drc/attenuation", methods=["GET", "POST"])
def drc_attenuation():
    """Read or set the persistent live BruteFIR output attenuation."""
    running = _active_brutefir_process() is not None
    if request.method == "GET":
        db, source = _effective_brutefir_attenuation_db()
        configured = _configured_brutefir_attenuation_db()
        if db is None:
            return jsonify({
                "ok": False, "running": running,
                "error": "cannot determine attenuation from saved state or the selected BruteFIR configuration",
            }), 503
        db = max(_BRUTEFIR_ATTENUATION_MIN_DB,
                 min(_BRUTEFIR_ATTENUATION_MAX_DB, db))
        return jsonify({"ok": True, "db": round(db, 1), "running": running,
                        "source": source,
                        "configured_db": (round(configured, 1)
                                          if configured is not None else None),
                        "min_db": _BRUTEFIR_ATTENUATION_MIN_DB,
                        "max_db": _BRUTEFIR_ATTENUATION_MAX_DB})
    payload = request.get_json(silent=True) or {}
    if payload.get("restore_default") is True:
        configured = _configured_brutefir_attenuation_db()
        if configured is None:
            return jsonify({"ok": False, "error":
                            "cannot read attenuation from the selected BruteFIR configuration"}), 503
        try:
            if running:
                _set_brutefir_attenuation(configured)
            try:
                os.unlink(_BRUTEFIR_ATTENUATION_FILE)
            except FileNotFoundError:
                pass
            return jsonify({"ok": True, "db": round(configured, 1),
                            "running": running, "source": "configuration"})
        except OSError as error:
            return jsonify({"ok": False, "error": f"BruteFIR CLI unavailable: {error}"}), 503
        except RuntimeError as error:
            return jsonify({"ok": False, "error": str(error)}), 502
    raw = payload.get("db")
    try:
        db = float(raw)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "db must be a number"}), 400
    if (not math.isfinite(db) or db < _BRUTEFIR_ATTENUATION_MIN_DB or
            db > _BRUTEFIR_ATTENUATION_MAX_DB or db * 10 != round(db * 10)):
        return jsonify({"ok": False, "error":
                        "db must be between 2 and 12 in 0.1 dB steps"}), 400
    try:
        if running:
            _set_brutefir_attenuation(db)
        _write_state_float(_BRUTEFIR_ATTENUATION_FILE, db)
        return jsonify({"ok": True, "db": round(db, 1), "running": running})
    except OSError as error:
        return jsonify({"ok": False, "error": f"BruteFIR CLI unavailable: {error}"}), 503
    except RuntimeError as error:
        return jsonify({"ok": False, "error": str(error)}), 502


@app.route("/drc/filter-response")
def drc_filter_response():
    """Verified room and filter curves for the *running* BruteFIR.

    Every curve is one REW text export stored in the bundle; this endpoint
    releases them only when a manifest matches the SHA-256 of both exact
    coefficient files named by the active .conf.  Nothing is calculated here:
    unverified coefficients get no graph at all, because an FFT of the live
    bytes would be a different curve than the one REW drew.
    """
    conf_path = _active_brutefir_conf()
    if not conf_path:
        return jsonify({
            "ok": False, "running": False,
            "error": "BruteFIR is not running — no active filter loaded.",
        })
    try:
        parsed = _parse_brutefir_conf(conf_path)
        rate = parsed["rate"]
        if not rate or not parsed["coeffs"]:
            return jsonify({"ok": False, "running": True,
                            "error": f"no coeff/sampling_rate in {conf_path}"})
        # geometry = the configs/<geometry>/ directory name, when present.
        geometry = os.path.basename(os.path.dirname(conf_path))
        bundle, verification = _verified_filter_bundle(parsed)
        channels = [{
            "name": _coeff_channel(c),
            "taps": _fir_taps(c["filename"], c["format"]),
            "attenuation": c["attenuation"],
            "format": c["format"],
            "file": os.path.basename(c["filename"]),
            "sha256": _sha256_file(c["filename"]),
        } for c in parsed["coeffs"]]
        result = {
            "ok": True, "running": True,
            "geometry": geometry,
            "rate": rate,
            "conf": os.path.basename(conf_path),
            "channels": channels,
            "verification": verification,
        }
        if bundle:
            manifest = bundle["manifest"]
            analysis = bundle["analysis"]
            if not manifest.get("response_available", True):
                result.update({
                    "response_available": False,
                    "response_unavailable_reason": analysis.get(
                        "unavailable_reason",
                        "This configuration was installed from WAV filters only."),
                })
                return jsonify(result)
            result.update({
                "response_available": True,
                "frequency_grids": analysis["frequency_grids"],
                "traces": analysis["traces"],
                "details": {
                    "bundle_id": manifest["bundle_id"],
                    "variant": manifest["variant"],
                    "design_id": manifest.get("design_id", manifest["variant"]),
                    "description": manifest.get(
                        "description", manifest.get("design_id", manifest["variant"])),
                    "manifest": bundle["manifest_file"],
                    "audited_at": manifest["verification"]["audited_at"],
                    "claims": manifest["verification"]["claims"],
                    "prediction": manifest["verification"]["prediction"],
                    "source_directory": manifest["source"]["directory"],
                    "project": manifest["source"].get("project", {}),
                    "session": manifest["source"].get("measurements", {}),
                    "aggregate": manifest["aggregate"],
                    "artifacts": manifest["source"]["artifacts"],
                    "measurements": analysis["source_headers"],
                    "validation": analysis["validation"],
                    "calculation": analysis["calculation"],
                    "runtime": manifest["runtime"]["rates"][str(rate)],
                },
            })
        return jsonify(result)
    except FileNotFoundError as e:
        return jsonify({"ok": False, "running": True, "error": f"filter file not found: {e}"})
    except Exception as e:
        return jsonify({"ok": False, "running": True, "error": str(e)})


def _brutefir_procs() -> tuple[list[dict], float]:
    """Find brutefir processes and their CPU% by argv[0] basename.

    brutefir renames its main process `comm` to an internal thread name (on
    Linux this shows up as e.g. "input"), so matching the `comm` column — as
    the generic `_ps_processes()` does — misses it entirely.  Matching the real
    binary name from the full argument list fixes Linux and is also correct on
    FreeBSD, where `comm` already reads "brutefir".  Checking argv[0] (not the
    whole line) avoids false positives from editors or greps that merely
    reference a brutefir config path.
    """
    candidates = (
        ["ps", "axo", "pid,pcpu,args"],
        ["ps", "ax", "-o", "pid=", "-o", "pcpu=", "-o", "args="],
    )
    for cmd in candidates:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            continue
        procs, total = [], 0.0
        for line in r.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            pid, cpu_s, args = parts
            try:
                cpu = float(cpu_s)
            except ValueError:
                continue   # header row or malformed line
            try:
                argv = shlex.split(args)
            except ValueError:
                argv = args.split()
            if not argv:
                continue
            binname = os.path.basename(argv[0])
            if binname == "sudo" and len(argv) > 1:
                binname = os.path.basename(argv[1])
            if binname != "brutefir":
                continue
            procs.append({"pid": pid, "cpu": cpu})
            total += cpu
        return procs, round(total, 1)
    return [], 0.0


@app.route("/brutefir/cpu")
def brutefir_cpu():
    try:
        procs, total = _brutefir_procs()
        return jsonify({"ok": True, "procs": procs, "total": total})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/status")
def status():
    units = {}
    for c in COMMANDS:
        if "details" not in c:
            continue
        if "process" in c:
            units[c["id"]] = "active" if _process_running(c["process"]) else "inactive"
        elif "unit" in c:
            units[c["id"]] = "active" if _unit_active(c["unit"]) else "inactive"
    return jsonify({"ok": True, "units": units})


# ── configuration page: filter bundles and physical audio roles ─────────────

def _configuration_selection() -> dict:
    """Running selection, or the saved selection when DRC is currently off."""
    try:
        active = _active_design_identity()
        script = _drc_script()
        session = _drc_saved_session(script) if script else {}
        if active.get("running"):
            result = dict(active)
        else:
            result = {"running": False, "geometry": session.get("geometry", ""),
                      "design": session.get("design", "default"),
                      "power": session.get("power", "off")}
        result["saved"] = session
        return result
    except Exception:
        return {}


def _configuration() -> ConfigurationManager:
    global _CONFIGURATION_MANAGER
    if _CONFIGURATION_MANAGER is None:
        _CONFIGURATION_MANAGER = ConfigurationManager(
            CONFIGURATION, _env, _configuration_selection)
    return _CONFIGURATION_MANAGER


def _configuration_mutation_allowed() -> bool:
    token = request.headers.get("X-OMDRC-CSRF", "")
    if token != _CONFIGURATION_CSRF:
        return False
    origin = request.headers.get("Origin")
    return not origin or origin.rstrip("/") == request.host_url.rstrip("/")


@app.route("/configuration")
def configuration_page():
    if not CONFIGURATION.enabled:
        return "Configuration page disabled", 404
    return render_template(
        "configuration.html", csrf=_CONFIGURATION_CSRF,
        os_name=platform.system(), max_upload=CONFIGURATION.max_upload_bytes,
        design_root=str(CONFIGURATION.design_root or "(not configured)"))


@app.route("/configuration/api/filters")
def configuration_filters():
    return jsonify({"ok": True, "designs": _configuration().designs()})


@app.route("/configuration/api/filters/install", methods=["POST"])
def configuration_filter_install():
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid configuration request token"}), 403
    manager = _configuration()
    job = manager._new_job("filter-install")
    try:
        geometry = request.form.get("geometry", "").strip()
        design = request.form.get("design", "").strip()
        project_folder = request.form.get("project_folder", "").strip()
        wav_only = request.form.get("wav_only", "") == "1"
        if wav_only:
            directory = manager.save_wav_uploads(
                job, request.files.get("left_wav"), request.files.get("right_wav"),
                geometry, design)
        else:
            directory = manager.save_uploads(
                job, request.files.getlist("measurements"), request.files.get("mdat"))
    except Exception as error:
        job.set_phase("failed", error=str(error), returncode=1)
        return jsonify({"ok": False, "error": str(error), "job": job.id}), 400
    if wav_only:
        manager.launch(job, lambda current: manager.install_wav_filter(
            current, directory, geometry, design))
    else:
        manager.launch(job, lambda current: manager.install_filter(
            current, directory, geometry, design, project_folder))
    return jsonify({"ok": True, "job": job.id}), 202


@app.route("/configuration/api/filters/<geometry>/<design>", methods=["DELETE"])
def configuration_filter_remove(geometry, design):
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid configuration request token"}), 403
    manager = _configuration()
    job = manager.start("filter-remove", lambda current:
                        manager.remove_filter(current, geometry, design))
    return jsonify({"ok": True, "job": job.id}), 202


@app.route("/configuration/api/audio")
def configuration_audio():
    manager = _configuration()
    cards = manager.cards()
    roles = _audio_roles()
    return jsonify({"ok": True, "os": platform.system(), "cards": cards,
                    "roles": roles, "linux_capture_operational": False})


@app.route("/configuration/api/audio/apply", methods=["POST"])
def configuration_audio_apply():
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid configuration request token"}), 403
    body = request.get_json(silent=True) or {}
    dac, capture = str(body.get("dac", "")), str(body.get("capture", ""))
    manager = _configuration()
    job = manager.start("audio-apply", lambda current:
                        manager.apply_audio(current, dac, capture))
    return jsonify({"ok": True, "job": job.id}), 202


@app.route("/configuration/api/jobs/<identifier>")
def configuration_job(identifier):
    job = _configuration().get_job(identifier)
    if job is None:
        return jsonify({"ok": False, "error": "unknown or expired job"}), 404
    return jsonify({"ok": True, "job": job.snapshot()})


@app.route("/configuration/api/jobs/<identifier>/events")
def configuration_job_events(identifier):
    job = _configuration().get_job(identifier)
    if job is None:
        return jsonify({"ok": False, "error": "unknown or expired job"}), 404
    return Response(_configuration().events(job), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── bit-perfect verification ─────────────────────────────────────────────────
#
# The page runs the tap suite from scripts/ and shows, byte by byte, what the
# DAC actually received.  Mutations share the /configuration CSRF token and the
# same Origin rule; the only unauthenticated route is the asset served to MPD's
# curl input plugin and to upmpdcli, which fetch by URL and carry no token.


def _bitperfect() -> BitPerfectManager:
    global _BITPERFECT_MANAGER
    if _BITPERFECT_MANAGER is None:
        _BITPERFECT_MANAGER = BitPerfectManager(BITPERFECT, _env)
    return _BITPERFECT_MANAGER


def _bitperfect_guard():
    """None when the request may proceed, else a ready (response, status)."""
    if not BITPERFECT.enabled:
        return jsonify({"ok": False, "error": "bit-perfect page disabled"}), 404
    return None


@app.route("/bitperfect")
def bitperfect_page():
    if not BITPERFECT.enabled:
        return "Bit-perfect page disabled", 404
    return render_template("bitperfect.html", csrf=_CONFIGURATION_CSRF,
                           os_name=platform.system())


@app.route("/bitperfect/api/state")
def bitperfect_state():
    guard = _bitperfect_guard()
    if guard:
        return guard
    manager = _bitperfect()
    try:
        readiness = manager.readiness()
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)}), 500
    return jsonify({"ok": True, "readiness": readiness,
                    "assets": manager.assets(), "material": manager.material(),
                    "runs": manager.runs()})


@app.route("/bitperfect/api/assets/generate", methods=["POST"])
def bitperfect_generate():
    guard = _bitperfect_guard()
    if guard:
        return guard
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid request token"}), 403
    body = request.get_json(silent=True) or {}
    manager = _bitperfect()
    try:
        rate = int(body.get("rate", 44100))
        bits = int(body.get("bits", 32))
        seconds = int(body.get("seconds") or manager.default_seconds(rate))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid rate/bits/seconds"}), 400
    job = manager.start("bitperfect-asset", lambda current:
                        manager.generate_asset(current, rate, bits, seconds))
    return jsonify({"ok": True, "job": job.id}), 202


@app.route("/bitperfect/api/material", methods=["POST"])
def bitperfect_material():
    guard = _bitperfect_guard()
    if guard:
        return guard
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid request token"}), 403
    manager = _bitperfect()
    job = manager._new_job("bitperfect-material")
    upload = request.files.get("file")
    try:
        if upload is not None and upload.filename:
            name = os.path.basename(upload.filename)
            if not name or "/" in name:
                raise ValueError("invalid file name")
            target = manager.bp.assets_root / name
            temporary = manager.bp.assets_root / f".{job.id}.upload"
            total = 0
            try:
                with temporary.open("xb") as stream:
                    while True:
                        block = upload.stream.read(1024 * 1024)
                        if not block:
                            break
                        total += len(block)
                        if total > manager.bp.max_upload_bytes:
                            raise ValueError(
                                "file exceeds the configured bit-perfect upload limit")
                        stream.write(block)
                os.replace(temporary, target)
            finally:
                try:
                    temporary.unlink()
                except OSError:
                    pass
            source = target
        else:
            given = (request.form.get("path") or "").strip()
            if not given:
                raise ValueError("choose a file to upload, or give a path")
            source = Path(given).expanduser().resolve()
            # A path is only accepted inside the configured music library:
            # this route must not become a way to read arbitrary files back
            # out through the byte view.
            root = manager.bp.music_root
            if root is None:
                raise ValueError("no music_root is configured; upload instead")
            root = root.expanduser().resolve()
            if root not in source.parents:
                raise ValueError(f"path must be inside {root}")
            if not source.is_file():
                raise ValueError(f"not a file: {source}")
    except Exception as error:
        job.set_phase("failed", error=str(error), returncode=1)
        return jsonify({"ok": False, "error": str(error), "job": job.id}), 400
    manager.launch(job, lambda current: manager.load_material(current, source))
    return jsonify({"ok": True, "job": job.id}), 202


@app.route("/bitperfect/api/run", methods=["POST"])
def bitperfect_run():
    guard = _bitperfect_guard()
    if guard:
        return guard
    if not _configuration_mutation_allowed():
        return jsonify({"ok": False, "error": "invalid request token"}), 403
    body = request.get_json(silent=True) or {}
    source = str(body.get("source", "aplay"))
    material = str(body.get("material", ""))
    allow_drc = bool(body.get("allow_drc"))
    route = (body.get("route") or "direct").strip()
    try:
        duration = float(body.get("duration", 30))
        if not 5 <= duration <= 600:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"ok": False,
                        "error": "tap window must be between 5 and 600 seconds"}), 400
    manager = _bitperfect()
    try:
        if source not in ("aplay", "mpd", "mpd-http", "upnp", "live"):
            raise ValueError(f"unknown source: {source}")
        if route not in ("direct", "drc"):
            raise ValueError(f"unknown route: {route}")
        if source != "live":
            resolved = manager.resolve_material(material)
            if source == "aplay" and resolved.suffix.lower() != ".wav":
                raise ValueError(
                    "the direct control accepts PCM WAV files only; choose a WAV "
                    "or use an MPD path for FLAC and other containers")
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    job = manager.start("bitperfect-run", lambda current: manager.run_test(
        current, source, material, duration, allow_drc, route))
    return jsonify({"ok": True, "job": job.id}), 202


@app.route("/bitperfect/api/jobs/<identifier>")
def bitperfect_job(identifier):
    guard = _bitperfect_guard()
    if guard:
        return guard
    job = _bitperfect().get_job(identifier)
    if job is None:
        return jsonify({"ok": False, "error": "unknown or expired job"}), 404
    return jsonify({"ok": True, "job": job.snapshot()})


@app.route("/bitperfect/api/jobs/<identifier>/events")
def bitperfect_job_events(identifier):
    guard = _bitperfect_guard()
    if guard:
        return guard
    manager = _bitperfect()
    job = manager.get_job(identifier)
    if job is None:
        return jsonify({"ok": False, "error": "unknown or expired job"}), 404
    return Response(manager.events(job), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/bitperfect/api/runs/<identifier>/report")
def bitperfect_report(identifier):
    guard = _bitperfect_guard()
    if guard:
        return guard
    try:
        return jsonify({"ok": True, "report": _bitperfect().report(identifier)})
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)}), 404


@app.route("/bitperfect/api/runs/<identifier>/window")
def bitperfect_window(identifier):
    guard = _bitperfect_guard()
    if guard:
        return guard
    try:
        offset = int(request.args.get("offset", 0))
        frames = int(request.args.get("frames", 64))
        return jsonify(_bitperfect().window(identifier, offset, frames))
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)}), 400


@app.route("/bitperfect/api/runs/<identifier>/leadin")
def bitperfect_leadin(identifier):
    guard = _bitperfect_guard()
    if guard:
        return guard
    try:
        offset = int(request.args.get("offset", 0))
        frames = int(request.args.get("frames", 32))
        return jsonify(_bitperfect().leadin(identifier, offset, frames))
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)}), 400


@app.route("/bitperfect/api/runs/<identifier>/scan")
def bitperfect_scan(identifier):
    guard = _bitperfect_guard()
    if guard:
        return guard
    try:
        buckets = int(request.args.get("buckets", 512))
        return jsonify(_bitperfect().scan(identifier, buckets))
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)}), 400


@app.route("/bitperfect/api/asset/<name>")
def bitperfect_asset(name):
    """Serve one cached asset by basename.

    Deliberately token-free: MPD's curl input plugin and upmpdcli fetch this
    URL themselves and cannot present a CSRF header.  asset_path() resolves
    basenames only, inside the asset cache, so nothing else is reachable."""
    guard = _bitperfect_guard()
    if guard:
        return guard
    try:
        path = _bitperfect().asset_path(name)
    except Exception as error:
        return jsonify({"ok": False, "error": str(error)}), 404
    return send_from_directory(str(path.parent), path.name, conditional=True)


def _resolve_config_path() -> str:
    """Default commands.conf location (see doc/FREEBSD-PORT-PLAN.md 1.3):

        $OMDRCCTRL_CONF                              explicit override
        ${PREFIX}/etc/open-media-drc/commands.conf   packaged install

    No checkout-local fallback is permitted. Kept distinct from drc.sh's
    $OMDRC_CONF, which names a different file (omdrc.conf)."""
    env_conf = os.environ.get("OMDRCCTRL_CONF")
    if env_conf:
        return env_conf
    packaged = os.path.join(os.environ.get("PREFIX", "/usr/local"),
                            "etc", "open-media-drc", "commands.conf")
    return packaged


# Small-screen (7" touch) UI under /k/.  A pure client of the routes above,
# kept in its own package; a broken kiosk must never take the main panel down.
def _kiosk_mpc(args: list[str]) -> tuple[bool, str]:
    """Run one mpc/musicpc command for the kiosk: (ok, stdout) or (False, error)."""
    cmd = _mpc_client()
    if not cmd:
        return False, "mpc/musicpc not found"
    port = _resolve_mpd_port()
    try:
        r = subprocess.run(cmd + (["-p", str(port)] if port else []) + list(args),
                           capture_output=True, text=True, timeout=5, env=_env())
    except (subprocess.TimeoutExpired, OSError) as error:
        return False, str(error)
    if r.returncode:
        return False, (r.stderr or r.stdout).strip() or f"mpc exit {r.returncode}"
    return True, r.stdout


def _kiosk_playback_rate() -> int:
    """The rate a calibration click track should be made at: the running DRC
    chain's rate (so it is not rebuilt), else what MPD is playing, else 48 kHz."""
    try:
        active = _active_design_identity()
        if active.get("running") and active.get("rate"):
            return int(active["rate"])
    except Exception:
        pass
    try:
        rate = _mpc_status(_resolve_mpd_port()).get("sample_rate")
        if rate:
            return int(rate)
    except Exception:
        pass
    return 48000


try:
    import kiosk
    kiosk.init_app(app, commands=lambda: COMMANDS,
                   features=lambda: {"drdb": DRDB.enabled,
                                     "cdin": CDIN_ENABLED and _drc_available(),
                                     "drc": _drc_available(),
                                     "qobuz_search": QOBUZ_SEARCH.enabled},
                   mpc=_kiosk_mpc, playback_rate=_kiosk_playback_rate,
                   mpd_port=_resolve_mpd_port)
except Exception as _kiosk_error:               # pragma: no cover
    print(f"kiosk UI unavailable: {_kiosk_error}", file=sys.stderr)

# Label- and date-filtered Qobuz album search under /qobuz/, in its own module
# for the same reason.  It searches with upmpdcli's Qobuz plugin credentials
# and is only offered while upmpdcli, which plays the results, is running.
try:
    import qobuz_web
    qobuz_web.init_app(app, settings=lambda: QOBUZ_SEARCH,
                       upmpdcli_conf=_upmpdcli_conf_path,
                       read_options=_upmpdcli_options,
                       token_file=_qobuz_cache_config,
                       plugin_dir=lambda: os.path.dirname(QOBUZ_OAUTH_SCRIPT),
                       renderer_running=lambda: _service_running(UPMPDCLI_SERVICE),
                       state_dir=lambda: _STATE_DIR,
                       queue_tail=kiosk.queue_tail, move_to_end=kiosk.move_to_end,
                       music_directory=_resolve_mpd_music_directory,
                       music_config=_mpd_music_config)
    qobuz_web.set_dr_lookup(_DR_STORE.lookup, refresh=_dr_import_folders)
except Exception as _qobuz_web_error:           # pragma: no cover
    print(f"Qobuz search unavailable: {_qobuz_web_error}", file=sys.stderr)


def _no_delay_request_handler():
    """werkzeug's handler with Nagle off.  The meters are a stream of small SSE
    frames, one send() each; with Nagle a frame waits for the ACK of the one
    before, and a phone on Wi-Fi delays its ACKs, so frames reached it 100-300 ms
    late and in bursts - more spread than any calibration can pair clicks
    across.  Harmless for everything else the panel serves."""
    from werkzeug.serving import WSGIRequestHandler

    class NoDelayHandler(WSGIRequestHandler):
        def setup(self):
            super().setup()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    return NoDelayHandler


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="OMDRC Control web interface")
    parser.add_argument("--host",   default="0.0.0.0")
    parser.add_argument("--port",   type=int, default=9090)
    parser.add_argument("--config", default=_resolve_config_path())
    args = parser.parse_args()
    load_config(args.config)
    # Make sure the spectrum FIFO output is off until Start is pressed, even if
    # a previous run was killed mid-stream.
    _SPECTRUM.ensure_disabled()
    # The DR log, if it was left on, listens again from the start; and the
    # collection's dr14.txt reports are brought into its album list.
    _dr_log_apply()
    threading.Thread(target=_dr_import_watch, name="dr-import-watch", daemon=True).start()
    _dr_sync_start()
    _BASS.start()
    if platform.system() == "FreeBSD":
        _audio_diagnostics().start()
    app.run(host=args.host, port=args.port, threaded=True,
            request_handler=_no_delay_request_handler())

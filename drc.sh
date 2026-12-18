#!/usr/bin/env bash
set -euo pipefail

# ── configuration ─────────────────────────────────────────────────────────────
# Configuration comes from the system-wide installation.  A checkout no longer
# becomes a separate runtime from source-tree files.
# $OMDRC_CONF may explicitly override the installed config location.  The config
# file may set GEOMETRY, OMDRC_SITE_DIR, OMDRC_STATE_DIR (and the DAC_* knobs
# below, which stay env-overridable).
base_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-/usr/local}"

OMDRC_CONF_FILE=""
if [ -n "${OMDRC_CONF:-}" ] && [ -f "$OMDRC_CONF" ]; then
  OMDRC_CONF_FILE="$OMDRC_CONF"
elif [ -f "$PREFIX/etc/open-media-drc/omdrc.conf" ]; then
  OMDRC_CONF_FILE="$PREFIX/etc/open-media-drc/omdrc.conf"
fi
if [ -n "$OMDRC_CONF_FILE" ]; then
  # shellcheck disable=SC1090
  . "$OMDRC_CONF_FILE"
fi

# Speaker geometry / filter set.  The repo ships "flat" (dirac-pulse identity
# filters, no correction); set GEOMETRY in the config file to select a real
# filter set under $SITE_DIR/configs/<GEOMETRY>/.
GEOMETRY="${GEOMETRY:-flat}"

# Where configs/<GEOMETRY>/ and filters/<GEOMETRY>/ live.
SITE_DIR="${OMDRC_SITE_DIR:-$PREFIX/etc/open-media-drc}"

# DAC warm-up before the MPD output is enabled.  The OKTO routes silence on a
# *cold* open until its clock relocks, and the host does not wait for that relock
# (see OKTO-DAC8-silent-first-open.md).  brutefir feeds the DAC zeros from the
# moment it starts, so we hold that silent stream open until the clock has locked
# before letting real audio flow — what used to require running drc.sh twice.
#
# Two distinct parts (measured on this box, see tests/dac-lock-latency notes):
#  * relock wait — ADAPTIVE: poll until the clock reaches the target rate, up to
#    DAC_WARMUP_SECS.  A rate change relocks in ~0.7–1.0 s; an unchanged rate is
#    already locked (the clock is retained across an off period) and returns
#    immediately, so no time is wasted when none is needed.  This is the cap.
#  * post-lock dwell — DAC_SETTLE_SECS of extra silence *after* lock.  The clock
#    being locked does not prove the OKTO is routing audio yet; this dwell guards
#    that device-side quirk and is the knob to tune by ear if silence recurs.
DAC_WARMUP_SECS=${DAC_WARMUP_SECS:-3}
DAC_SETTLE_SECS=${DAC_SETTLE_SECS:-1}

# Closed-loop verification (mitigation #3).  After warm-up, confirm the DAC is
# actually streaming at the requested rate before trusting the chain; if not,
# tear down and retry up to DAC_VERIFY_RETRIES extra times.  On FreeBSD the
# check reads the DAC's USB async feedback (dev.pcm.<unit>.feedback_rate), which
# tracks the live stream rate (~96002 while playing 96 kHz, ~48001 idle); on
# Linux it reads the ALSA hw_params rate.  Note: this verifies the *clock locked
# at the right rate*, not that audio is audible — the OKTO can still route
# silence with a healthy host stream (see OKTO-DAC8-silent-first-open.md) — but
# it catches EBUSY, a dead chain, and a clock that never switched family.
DAC_VERIFY_RETRIES=2
DAC_VERIFY_TOL=100      # Hz tolerance around the requested rate

# Rate-change prime (mitigation, confirmed by listening tests 2026-06).  The OKTO
# cold-opens SILENT after its clock PLL relocks for a new rate, and only starts
# routing audio after SEVERAL open/close cycles.  First seen across crystal
# families (its 44.1k family 44.1/88.2/176.4/352.8 and 48k family 48/96/192/384
# use different master crystals: e.g. idle→44.1k, 44.1k→`drc.sh resamp`), but it
# also happens WITHIN a family (observed 48k→192k silent).  So the trigger is a
# rate *change* of any kind — NOT just a crystal switch, and NOT 44.1k-only.
# Confirmed empirically: 1 cold open at a changed rate = silent, ~3 opens =
# audible.  So on any rate change (see the prime block below, which reads the
# current rate from dev.pcm.<unit>.feedback_rate) we "prime" with DAC_PRIME_CYCLES
# extra open/close bounces before the real open (total opens = cycles + 1); only
# a same-rate re-open is skipped.  This cannot be auto-verified — the silence is a
# DAC-side routing quirk and the USB feedback / UAC2 clock-valid both look healthy
# either way (see OKTO-DAC8-silent-first-open.md) — so it is a fixed recipe.
# Default is 0: the kernel-side fix (uaudio clock-before-alt reorder, see
# freebsd-uaudio-patch/uaudio-clock-before-alt.md) is installed and is meant to
# make this prime unnecessary. Still env-overridable in case the fix proves
# incomplete during testing (e.g. DAC_PRIME_CYCLES=2 drc.sh 44100).
DAC_PRIME_CYCLES=${DAC_PRIME_CYCLES:-0}

VIRTUAL_OSS_PID=/tmp/virtual_oss.pid
VIRTUAL_OSS_ARGS="-i 8 -C 2 -c 2 -b 32 -s 200ms -f /dev/null -a 0 -d dsp.play -L dsp.loop"
PCM_BRIDGE_BIN="${OMDRC_PCM_BRIDGE_BIN:-$PREFIX/sbin/omdrc-pcm-bridge}"
PCM_BRIDGE_USER="${OMDRC_PCM_BRIDGE_USER:-${AUDIO_USER:-$(id -un)}}"

IS_LINUX=false
[ "$(uname)" = "Linux" ] && IS_LINUX=true

# ── which card is the DAC ─────────────────────────────────────────────────────
# FreeBSD hands out pcm unit numbers in attach order, and USB attach order is
# port order, so /dev/dsp0 is not reliably the DAC on a box with more than one
# card.  /dev/dsp.dac is a symlink the omdrc_audio service keeps pointed at the
# right one (etc/rc.d/omdrc_audio, plus a devd rule for hotplug); brutefir and
# MPD open it by name.  There is deliberately no FreeBSD dsp0 fallback: on a
# multi-card machine that can be the capture interface, and silently opening the
# wrong card is worse than failing with a precise error.  Linux uses ALSA and
# does not use this OSS role link.
DAC_DEV_LINK="${OMDRC_DAC_DEV_LINK:-/dev/dsp.dac}"
# The pcm unit behind that link ("dsp0" -> 0).  A symlink covers a device node
# but not a sysctl OID, and dev.pcm.<unit>.* is keyed by the number we are trying
# to forget, so anything reading those resolves it here.
dac_unit() {
  local t
  t=$(readlink "$DAC_DEV_LINK" 2>/dev/null) || t=""
  case "$t" in
    dsp[0-9]*) echo "${t#dsp}" ;;
    *)         echo 0 ;;
  esac
}

# ── paths / state ─────────────────────────────────────────────────────────────
# Runtime state must not be written into a source checkout or packaged paths (pkg check -s flags modified files), so state goes
# to /var/db/omdrc when root, else ~/.local/state/omdrc.  Services and
# interactive runs that must share state should pin OMDRC_STATE_DIR in the
# config file.
if [ -n "${OMDRC_STATE_DIR:-}" ]; then
  STATE_DIR="$OMDRC_STATE_DIR"
elif [ "$(id -u)" -eq 0 ]; then
  STATE_DIR="/var/db/omdrc"
else
  STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/omdrc"
fi
mkdir -p "$STATE_DIR" 2>/dev/null || true

# One lock identity for every mutating entry point.  Never derive it from
# TMPDIR: desktop, login-shell and boot/service environments may use different
# TMPDIR values, which would silently split mutual exclusion.  The resolved
# state directory is shared by interactive and su -l service runs.
LOCK_FILE="${OMDRC_LOCK_FILE:-$STATE_DIR/drc.lock}"

# Decide whether this invocation mutates before reading any persistent state.
# Read-only queries stay responsive; restore, on/off/rate, geometry/design
# switches and reconcile all take the same lock before their first state read.
_drc_read_only=false
case "${1:-status}:${2:-}" in
  status:|session:|backend:|bridge-watchdog:*|geometry:|geometry:--list|geometry:-l|design:|design:--list|design:-l)
    _drc_read_only=true
    ;;
esac
if ! $_drc_read_only && [ -z "${DRC_LOCKED:-}" ]; then
  export DRC_LOCKED=1
  if command -v lockf >/dev/null 2>&1; then
    # Keep the inode after release.  FreeBSD lockf(1) recommends -k for
    # concurrent callers: unlink/recreate mode does not guarantee waiter order.
    exec lockf -k -s -t 30 "$LOCK_FILE" "$0" "$@"
  elif command -v flock >/dev/null 2>&1; then
    # Use an explicit fd and close it in daemons (9>&-) so a child cannot keep
    # the mutation lock after this orchestration process exits.
    exec 9>"$LOCK_FILE"
    if ! flock -w 30 9; then
      echo "drc.sh: another run holds $LOCK_FILE; aborting" >&2
      exit 1
    fi
  else
    echo "drc.sh: neither lockf nor flock is available; refusing an unlocked mutation" >&2
    exit 1
  fi
fi

STATE_FILE="$STATE_DIR/last_arg"
# Power state (on/off) kept separately from the rate: `off` records "off" here
# but leaves STATE_FILE (the remembered rate) intact, so `restore` stays off
# across a reboot yet can bring DRC back at the last rate when turned on.
POWER_FILE="$STATE_DIR/last_power"
# Positive dB attenuation used by BruteFIR cfoa; written by omdrc-ctrl.
ATTENUATION_FILE="$STATE_DIR/brutefir-attenuation-db"
# User-selected input mode.  The rate alone cannot distinguish ordinary
# 44.1-kHz music from the explicit CD/S-PDIF mode.  This survives reboot and
# lets restore bring the chain back before omdrc-cdin starts.
SOURCE_FILE="$STATE_DIR/last_source"
# Audible MPD output gated while the explicit CD source owns /dev/dsp.play.
# The web CDIN card reads the same file on STOP and restores this exact output;
# the Spectrum FIFO is intentionally not part of the gate.
CDIN_MPD_OUTPUT_FILE="$STATE_DIR/cdin-mpd-output"
BACKEND_FILE="$STATE_DIR/last_backend"
VOSS_STATE_FILE="$STATE_DIR/last_virtual_oss_arg"
WATCHDOG_STOP_FILE="$STATE_DIR/bridge-watchdog-stop"
BACKEND="virtual_oss"
if [ -r "$BACKEND_FILE" ]; then
  case "$(cat "$BACKEND_FILE" 2>/dev/null || true)" in
    virtual_oss|pcm_bridge) BACKEND=$(cat "$BACKEND_FILE") ;;
  esac
fi
$IS_LINUX && BACKEND="snd_aloop"
# Runtime filter-set (geometry) override, written by `drc.sh geometry <name>`
# and by the web remote.  The config file's GEOMETRY is the *default*; this file
# is the *current choice*.  Kept in the state dir beside last_arg / last_power so
# it survives a reboot and is honoured by restore and by the devd/udev
# re-attach path, exactly like the remembered rate.  A stale name (filter set
# removed since it was chosen) is ignored, so the config default wins again
# rather than every run failing on a missing config.
GEOMETRY_FILE="$STATE_DIR/last_geometry"
if [ -f "$GEOMETRY_FILE" ]; then
  _geo=$(cat "$GEOMETRY_FILE" 2>/dev/null || true)
  if [ -n "$_geo" ] && [ -d "$SITE_DIR/configs/$_geo" ]; then
    GEOMETRY="$_geo"
  fi
  unset _geo
fi

# Persistent operations log (survives reboots — lives beside last_arg, NOT in
# /tmp).  Each run appends machine-parseable `key=value` lines so the cost and
# necessity of each step can be mined later: how often brutefir needs attempt
# 2/3, how often verification fails and a retry is needed, whether warm-up
# correlates with fewer failures.  The goal is to drop steps that prove useless.
# Mine it e.g. with:  grep 'event=run_result' "$STATE_DIR/drc.log"
LOG_FILE="$STATE_DIR/drc.log"
RUN_ID="$$-$(date +%s 2>/dev/null || echo 0)"

# Append one structured event line.  Best-effort: never let logging failure abort
# a run (the log dir is normally writable, but be safe under `set -e`).
log_event() {
  local ts
  ts=$(date +%Y-%m-%dT%H:%M:%S 2>/dev/null || echo '?')
  printf '%s run=%s %s\n' "$ts" "$RUN_ID" "$*" >> "$LOG_FILE" 2>/dev/null || true
}

# Skip sudo when already root.  Otherwise use non-interactive mode: a password
# prompt while drc.lock is held is an unbounded system-wide audio transition.
_sudo() { [ "$(id -u)" -eq 0 ] && "$@" || sudo -n "$@"; }

# No MPD or rc-service client is allowed to wait forever while drc.lock is
# held.  timeout(1) is in FreeBSD base and GNU coreutils; fail closed when it is
# unavailable instead of quietly restoring the old unbounded behaviour.
OMDRC_MPC_TIMEOUT="${OMDRC_MPC_TIMEOUT:-2}"
OMDRC_SERVICE_TIMEOUT="${OMDRC_SERVICE_TIMEOUT:-8}"
_TIMEOUT_BIN=$(command -v timeout 2>/dev/null || true)
run_bounded() {
  local seconds="$1"
  shift
  if [ -z "$_TIMEOUT_BIN" ]; then
    echo "drc.sh: timeout(1) is required for bounded command execution" >&2
    return 125
  fi
  "$_TIMEOUT_BIN" -k 1 "$seconds" "$@"
}
mpc_bounded() { run_bounded "$OMDRC_MPC_TIMEOUT" mpc "$@"; }
# The direct output is host-specific (for example Cambridge here, OKTO on the
# listening player). Keep the name out of the backend switch and its rollback.
mpd_direct_output() {
  if [ -n "${OMDRC_MPD_DIRECT_OUTPUT:-}" ]; then
    printf '%s\n' "$OMDRC_MPD_DIRECT_OUTPUT"
    return
  fi
  local found
  found=$(mpc_bounded outputs 2>/dev/null | awk '
    /^Output [0-9]+ \(/ {
      name=$0; sub(/^Output [0-9]+ \(/, "", name)
      sub(/\) is (enabled|disabled)$/, "", name)
      if (name !~ /^(DRC-native|DRC-resamp|DRC-bridge|OMDRC Spectrum)$/) {
        print name; exit
      }
    }' || true)
  if [ -n "$found" ]; then printf '%s\n' "$found"; return; fi
  # MPD may reset connections until the failed CUSE output is stopped. Read its
  # installed output name so emergency rollback still reaches the right DAC.
  local conf="$PREFIX/etc/open-media-drc/musicpd.conf"
  [ -r "$conf" ] || return 0
  awk '
    /^[[:space:]]*audio_output[[:space:]]*\{/ { in_output=1; next }
    in_output && /^[[:space:]]*name[[:space:]]+"/ {
      name=$0; sub(/^[[:space:]]*name[[:space:]]+"/, "", name)
      sub(/".*/, "", name)
      if (name !~ /^(DRC-native|DRC-resamp|DRC-bridge|OMDRC Spectrum)$/) {
        print name; exit
      }
    }
    in_output && /^[[:space:]]*\}/ { in_output=0 }
  ' "$conf"
}
DIRECT_OUTPUT=$(mpd_direct_output)
[ -n "$DIRECT_OUTPUT" ] || DIRECT_OUTPUT=OKTO-DAC
# Select the audible route without disabling independent analyzer outputs.
# `mpc enable only` also turns off the Spectrum FIFO, stranding VU/DR readers.
mpc_select_audible() {
  local selected="$1" output
  for output in "$DIRECT_OUTPUT" DRC-native DRC-resamp DRC-bridge; do
    if [ "$output" != "$selected" ]; then
      mpc_bounded disable "$output" >/dev/null || return $?
    fi
  done
  mpc_bounded enable "$selected"
}

sudo_bounded() {
  local seconds="$1"
  shift
  if [ -z "$_TIMEOUT_BIN" ]; then
    echo "drc.sh: timeout(1) is required for bounded command execution" >&2
    return 125
  fi
  # service(8) may launch daemon(8), which deliberately outlives the rc script.
  # timeout's default process group follows that detached supervisor and kills
  # it when the deadline expires even though `service ... onestart` succeeded.
  # Foreground mode still bounds the direct sudo/service command, while leaving
  # the successfully detached service outside that cleanup group.
  if [ "$(id -u)" -eq 0 ]; then
    "$_TIMEOUT_BIN" --foreground -k 1 "$seconds" "$@"
  else
    "$_TIMEOUT_BIN" --foreground -k 1 "$seconds" sudo -n "$@"
  fi
}

state_to_args() {
  local state="$1"
  case "$state" in
    ""|"off")
      printf '%s\n' "${state:-off}"
      return
      ;;
  esac

  # Backward compatibility: older last_arg files stored "GEOMETRY rate [variant]".
  set -- $state
  if [ "${1:-}" != "resamp" ] && ! [[ "${1:-}" =~ ^[0-9]+$ ]]; then
    shift
  fi

  if [ "$#" -eq 0 ]; then
    printf 'off\n'
    return
  fi

  printf '%s' "$1"
  shift
  if [ "$#" -gt 0 ]; then
    printf ' %s' "$@"
  fi
  printf '\n'
}

# Extract just the sample rate (in Hz) from a saved state, for rate-change
# detection.  resamp always runs the DAC at 192000; an off/empty state yields
# an empty string so the prime logic treats the next start as a rate change.
state_to_rate() {
  local s
  s=$(state_to_args "$1")
  # shellcheck disable=SC2086
  set -- $s
  case "${1:-}" in
    resamp) printf '192000\n' ;;
    [0-9]*) printf '%s\n' "$1" ;;
    *)      printf '\n' ;;
  esac
}

format_rate() {
  case "$1" in
    44100)  printf '44.1k\n' ;;
    48000)  printf '48k\n' ;;
    88200)  printf '88.2k\n' ;;
    96000)  printf '96k\n' ;;
    192000) printf '192k\n' ;;
    *)      printf '%s Hz\n' "$1" ;;
  esac
}

# Accept shorthand sample-rate inputs and map them to the canonical Hz value:
# bare kHz (96, 88, 44.1) and an optional "k" suffix (96k, 44.1k, 192k).
# 88 / 88.2 both mean 88200 (88.2 kHz).  Unrecognised input is passed
# through unchanged so the later config-existence check reports it.
normalize_rate() {
  local r="${1%[kK]}"            # strip a trailing k/K: 96k -> 96, 44.1k -> 44.1
  case "$r" in
    44|44.1|44100) printf '44100\n' ;;
    48|48000)      printf '48000\n' ;;
    88|88.2|88200) printf '88200\n' ;;
    96|96000)      printf '96000\n' ;;
    192|192000)    printf '192000\n' ;;
    *)             printf '%s\n' "$1" ;;
  esac
}

state_label() {
  local state mode variant profile
  state=$(state_to_args "$1")
  case "$state" in
    ""|"off")
      printf 'off\n'
      return
      ;;
  esac

  set -- $state
  mode="${1:-}"
  variant="${2:-}"
  profile="${variant#@}"
  profile="${profile:-Flat}"

  if [ "$mode" = "resamp" ]; then
    printf '%s auto-resample\n' "$profile"
  elif [[ "$mode" =~ ^[0-9]+$ ]]; then
    printf '%s %s\n' "$profile" "$(format_rate "$mode")"
  else
    printf '%s\n' "$state"
  fi
}

# Filter sets installed under $SITE_DIR/configs/ — one line per name.  A
# directory only counts as a filter set once it holds at least one brutefir
# config, so a leftover/empty directory is never offered as a choice.
list_geometries() {
  local dir name conf
  for dir in "$SITE_DIR"/configs/*; do
    [ -d "$dir" ] || continue
    name=${dir##*/}
    for conf in "$dir"/brutefir-*.conf; do
      [ -f "$conf" ] || continue
      printf '%s\n' "$name"
      break
    done
  done
}

# Sample rates a filter set can serve, ascending.  Variant configs
# (brutefir-192000<variant>.conf) collapse onto their base rate.
geometry_rates() {
  local conf r
  for conf in "$SITE_DIR/configs/$1"/brutefir-*.conf; do
    [ -f "$conf" ] || continue
    r=${conf##*/brutefir-}
    r=${r%.conf}
    r=${r%%[!0-9]*}
    [ -n "$r" ] && printf '%s\n' "$r"
  done | sort -un
}

# Runtime filter designs available for one geometry/rate. The empty config
# suffix is the geometry's default design; @name is an immutable audited design
# deployed by new_filter_design.py. Legacy <variant> suffixes remain valid.
geometry_designs() {
  local geo="$1" rate="$2" conf key suffix
  for conf in "$SITE_DIR/configs/$geo"/brutefir-"$rate"*.conf; do
    [ -f "$conf" ] || continue
    key=${conf##*/brutefir-}
    key=${key%.conf}
    suffix=${key#"$rate"}
    [ -n "$suffix" ] && printf '%s\n' "$suffix" || printf 'default\n'
  done | sort -u
}

valid_variant() {
  case "$1" in
    "") return 0 ;;
    +[A-Za-z0-9]*|@[A-Za-z0-9]*)
      [[ "$1" =~ ^[+@][A-Za-z0-9][A-Za-z0-9._+-]*$ ]]
      ;;
    *) return 1 ;;
  esac
}

# ── is the DRC chain installed on this box at all? ───────────────────────────
# open-media-drc is useful as a plain control box: the panel, MPD, the renderers
# and the DAC role links all work with no room correction in the path.  A box
# that simply does not ship BruteFIR (or, on FreeBSD, virtual_oss) must
# therefore degrade to direct DAC output instead of failing — and in particular
# must NOT be left with virtual_oss running, since nothing would ever read the
# loopback it creates.
#
# Which binary is missing is reported, not just "unavailable": the panel hides
# the DRC controls on this answer, and an operator who expected correction needs
# to know what to install.
#
# Looked for on PATH first, then in the usual install locations: rc.d runs
# drc.sh under the audio user's login-class PATH, and "installed but not on this
# PATH" is a configuration error to name and work around, not a box without
# correction.  OMDRC_BRUTEFIR_PATHS/OMDRC_VIRTUAL_OSS_PATHS (settable in
# omdrc.conf) override the sweep; empty means "PATH only".
OMDRC_BRUTEFIR_PATHS="${OMDRC_BRUTEFIR_PATHS-/usr/local/bin/brutefir /usr/bin/brutefir}"
OMDRC_VIRTUAL_OSS_PATHS="${OMDRC_VIRTUAL_OSS_PATHS-/usr/local/sbin/virtual_oss /usr/local/bin/virtual_oss /usr/sbin/virtual_oss}"

# Resolve $1 on PATH, else in the sweep list $2.  Prints the path it found.
find_chain_binary() {
  local name="$1" sweep="$2" found=""
  found=$(command -v "$name" 2>/dev/null) || found=""
  if [ -n "$found" ]; then printf '%s' "$found"; return 0; fi
  for found in $sweep; do
    if [ -x "$found" ]; then
      echo "warning: $name is not on PATH; using $found" >&2
      printf '%s' "$found"
      return 0
    fi
  done
  return 1
}

BRUTEFIR_BIN=""
brutefir_available() {
  [ -n "$BRUTEFIR_BIN" ] && return 0
  BRUTEFIR_BIN=$(find_chain_binary brutefir "$OMDRC_BRUTEFIR_PATHS") || BRUTEFIR_BIN=""
  [ -n "$BRUTEFIR_BIN" ]
}

VIRTUAL_OSS_BIN=""
virtual_oss_available() {
  $IS_LINUX && return 0        # Linux uses snd-aloop; there is no virtual_oss
  [ -n "$VIRTUAL_OSS_BIN" ] && return 0
  VIRTUAL_OSS_BIN=$(find_chain_binary virtual_oss "$OMDRC_VIRTUAL_OSS_PATHS") ||
    VIRTUAL_OSS_BIN=""
  [ -n "$VIRTUAL_OSS_BIN" ]
}
pcm_bridge_available() {
  $IS_LINUX && return 1
  [ -x "$PCM_BRIDGE_BIN" ]
}

# Space-separated list of the chain binaries this box is missing (empty when the
# chain can be built).  Printed by `session` for the panel and by `status`.
chain_missing() {
  local missing=""
  brutefir_available   || missing="brutefir"
  if ! $IS_LINUX; then
    if [ "$BACKEND" = "pcm_bridge" ]; then
      pcm_bridge_available || missing="${missing:+$missing }omdrc-pcm-bridge"
    else
      virtual_oss_available || missing="${missing:+$missing }virtual_oss"
    fi
  fi
  printf '%s' "$missing"
}
chain_available() { [ -z "$(chain_missing)" ]; }

# Actual-chain probes used by reconcile.  Process existence alone is not
# enough: a stale BruteFIR at the wrong config/rate is a mismatch that needs one
# rebuild, while a fully matching chain must be a no-op.
bf_pattern='(^|/)brutefir .*\.conf'
bf_running() { pgrep -f "$bf_pattern" > /dev/null 2>&1; }

# Preserve the output of a brutefir that died, and say why in one word.
#
# /tmp/brutefir.out is opened with ">" on every start, so the retry that
# follows a death overwrites the evidence for it, and the next successful run
# overwrites whatever survived.  A death was therefore unexplainable by
# construction: drc.log said result=died and the reason was already gone.
#
# brutefir exits cleanly on these (no signal, no core), so the log file is the
# only place the cause is ever written.
bf_death_reason() {
  local out=/tmp/brutefir.out keep
  [ -s "$out" ] || { printf '%s' "no_output"; return; }
  keep="$STATE_DIR/brutefir-died-$(date +%Y%m%dT%H%M%S).out"
  cp "$out" "$keep" 2>/dev/null || true
  # Keep the last few only; these are diagnostics, not an archive.
  ls -1t "$STATE_DIR"/brutefir-died-*.out 2>/dev/null | tail -n +6 |
    while read -r old; do rm -f "$old"; done
  if   grep -q "Safety limit exceeded" "$out" 2>/dev/null; then printf '%s' "safety_limit"
  elif grep -q "NaN or Inf"            "$out" 2>/dev/null; then printf '%s' "nan_inf"
  elif grep -qi "cannot open\|unable to open\|could not open" "$out" 2>/dev/null; then printf '%s' "device_open"
  elif grep -qi "error\|aborting"     "$out" 2>/dev/null; then printf '%s' "error"
  else printf '%s' "unknown"; fi
}

# "is this process running", spelled so both pgrep implementations agree.
# `pgrep -q` is FreeBSD's; procps-ng has no -q and exits 2 on it, so on Linux
# every `pgrep -q` test answers "not running" whatever is actually running —
# which made drc.sh neither wait for the CD bridge to let go nor ever see it
# start.  The FreeBSD-only call sites below keep their -q; this is for the
# predicates both operating systems reach.
pgrep_x() { pgrep -x "$1" > /dev/null 2>&1; }

running_voss_rate() {
  ps -axww -o args= 2>/dev/null |
    awk '!found && ($1=="virtual_oss" || $1~/\/virtual_oss$/) && /-r/ {
      for (i=1; i<=NF; i++) if ($i=="-r") { print $(i+1); found=1; break }
    }'
}

# Match only a daemon owning the canonical production nodes. The isolated
# byte-test bridge has different names and must survive an ordinary switch.
pcm_bridge_pids() {
  ps -axww -o pid= -o comm= -o args= 2>/dev/null |
    awk '$2=="omdrc-pcm-bridge" && /--play dsp.play/ && /--capture dsp.loop/ {print $1}'
}
running_pcm_bridge_rate() {
  ps -axww -o comm= -o args= 2>/dev/null |
    awk '!found && $1=="omdrc-pcm-bridge" && /--play dsp.play/ && /--capture dsp.loop/ {
      for (i=1; i<=NF; i++) if ($i=="--rate") {print $(i+1); found=1; break}
    }'
}
pcm_bridge_running() { [ -n "$(pcm_bridge_pids)" ]; }

bf_matches_conf() {
  local wanted="$1"
  ps -axww -o args= 2>/dev/null |
    awk -v wanted="$wanted" '
      ($1=="brutefir" || $1~/\/brutefir$/) && index($0, wanted) { found=1 }
      END { exit found ? 0 : 1 }
    '
}

physical_chain_matches() {
  local wanted_rate="$1" wanted_conf="$2" have_rate
  bf_running || return 1
  bf_matches_conf "$wanted_conf" || return 1
  if $IS_LINUX; then
    return 0
  fi
  [ -e /dev/dsp.play ] && [ -e /dev/dsp.loop ] || return 1
  if [ "$BACKEND" = "pcm_bridge" ]; then
    pcm_bridge_running || return 1
    have_rate=$(running_pcm_bridge_rate)
  else
    pgrep -q -x virtual_oss 2>/dev/null || return 1
    have_rate=$(running_voss_rate)
  fi
  [ "$have_rate" = "$wanted_rate" ]
}

# Ask omdrc-cdin to hand /dev/dsp.play back before virtual_oss goes away.
#
# The CD bridge is meant to run continuously and normally holds nothing: it
# releases the output after a run of digital silence.  But a disc that is
# actually playing when the rate changes IS holding it, and an open cuse client
# handle at virtual_oss teardown is what wedges the teardown for good
# (VIRTUAL_OSS_CUSE_DEADLOCK.md — cuse_server_free() spins uninterruptibly
# until every client handle is gone, and only a reboot recovers the machine).
# So this is the same courtesy the MPD outputs get with `mpc disable` a few
# lines up, for the same reason.  SIGHUP also holds the daemon off for a few
# seconds, which covers the restart; nothing here fails if it is not running.
OMDRC_CDIN_LOG_FILE="${OMDRC_CDIN_LOG_FILE:-/tmp/omdrc-cdin.log}"
OMDRC_CDIN_RELEASE_POLLS="${OMDRC_CDIN_RELEASE_POLLS:-40}" # 4 s at 100 ms
OMDRC_CDIN_STOP_POLLS="${OMDRC_CDIN_STOP_POLLS:-80}"       # 8 s at 100 ms

# Linux: the bridge is a --user systemd unit wrapping alsaloop, and the process
# actually holding the loopback is alsaloop itself (the unit's ExecStart is a
# supervisor around it).  Both names matter: the unit is what gets started and
# stopped, the process is what proves the device was handed back.
OMDRC_CDIN_UNIT="${OMDRC_CDIN_UNIT:-omdrc-cdin.service}"
OMDRC_CDIN_PROCESS="${OMDRC_CDIN_PROCESS:-alsaloop}"

# ── the capture sources: what "not MPD" is allowed to mean ───────────────────
# `music` is MPD.  Every other source is a CAPTURE source: the bridge takes the
# single loopback seat, MPD is released, and the chain is built for the rate
# that source arrives at.  Two of them exist because one capture card is
# usually several inputs, and the ESI/Sound-Blaster class of card puts the
# digital and the analog input on different PCM devices with different rates.
#
# The rate belongs to the SOURCE and is not a thing the listener picks.  A CD
# is 44.1 kHz because Red Book says so.  The analog input is whatever the
# card's converter runs at — the USB Sound Blaster HD's analog device offers
# 48 and 96 kHz only, so asking it for 44.1 would not fail, it would quietly
# resample through ALSA's plug layer and the path would stop being bit-exact.
#
# CAPTURE_SOURCE is the mixer item to select on the card, passed through to the
# bridge verbatim ("auto" picks the digital item, "keep" leaves the card alone
# — see pick_capture_source in scripts/omdrc-cdin-alsaloop).  CAPTURE_DEVICE is
# the PCM device index within the card, for the cards that put their digital
# input on a second device rather than behind the selector.
CDIN_RATE="${CDIN_RATE:-44100}"
CDIN_CAPTURE_DEVICE="${CDIN_CAPTURE_DEVICE:-0}"
CDIN_CAPTURE_SOURCE="${CDIN_CAPTURE_SOURCE:-auto}"

# One place that knows the set, so a third source is a line here and not a
# hunt through every `case` in the file.
valid_source() {
  case "$1" in music|cdin) return 0 ;; esac
  return 1
}

is_capture_source() {
  case "$1" in cdin) return 0 ;; esac
  return 1
}

# The chain rate a capture source demands.  Empty for music, whose rate is
# whatever the listener last chose.
source_rate() {
  case "$1" in
    cdin)   printf '%s\n' "$CDIN_RATE" ;;
  esac
}

source_label() {
  case "$1" in
    cdin)   printf 'CD / S-PDIF input\n' ;;
    *)      printf 'music\n' ;;
  esac
}

# Linux: which input the bridge captures cannot be an argument.  The bridge is
# a --user systemd unit and is started by name, so the choice travels in an
# EnvironmentFile the unit reads at every start (cmake/cdin-linux.cmake names
# the same path).  Written immediately before the start, so the input the
# bridge opens and the chain that was just built for it cannot disagree: they
# are two halves of one action.
CDIN_ENV_FILE="${OMDRC_CDIN_ENV_FILE:-$STATE_DIR/cdin.env}"

write_cdin_env() {
  local src="$1" _device="$CDIN_CAPTURE_DEVICE" _item="$CDIN_CAPTURE_SOURCE"
  {
    echo "# Written by drc.sh for the '${src}' source. Do not edit: every"
    echo "# start of the bridge overwrites it."
    echo "OMDRC_CDIN_SOURCE=${src}"
    echo "OMDRC_CDIN_RATE=$(source_rate "$src")"
    echo "OMDRC_CDIN_CAPTURE_DEVICE=${_device}"
    echo "OMDRC_CDIN_CAPTURE_SOURCE=${_item}"
  } > "$CDIN_ENV_FILE" 2>/dev/null || {
    echo "warning: could not write ${CDIN_ENV_FILE};" \
         "the bridge will fall back to its own defaults" >&2
    return 0
  }
  chmod 644 "$CDIN_ENV_FILE" 2>/dev/null || true
}

# systemctl --user, bounded, run as the audio user.  No sudo: the renderer
# services already use this scope precisely so the panel and drc.sh can drive
# them without a sudoers grant.
#
# At boot the caller is a SYSTEM unit with User=, which gets neither
# XDG_RUNTIME_DIR nor DBUS_SESSION_BUS_ADDRESS, and systemctl --user cannot
# find the bus without them.  Same defaults as _env() in omdrc-ctrl/src/app.py.
systemctl_user() {
  local run_dir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  XDG_RUNTIME_DIR="$run_dir" \
  DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${run_dir}/bus}" \
    run_bounded "$OMDRC_SERVICE_TIMEOUT" systemctl --user "$@"
}

# The audio user's lingering manager may come up after the DAC's unit does, so
# a start at boot gives its bus a bounded moment to appear.
wait_user_bus() {
  local i=0 bus="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/bus"
  while [ ! -S "$bus" ] && [ "$i" -lt "${OMDRC_USER_BUS_POLLS:-100}" ]; do
    sleep 0.1
    i=$((i + 1))
  done
  [ -S "$bus" ]
}

# Is the input bridge up?  On Linux the unit counts as well as alsaloop: with
# the CD player switched off the supervisor is alive, retrying, and alsaloop
# is not there.
cdin_bridge_running() {
  if $IS_LINUX; then
    systemctl_user is-active --quiet "$OMDRC_CDIN_UNIT" >/dev/null 2>&1 ||
      pgrep_x "$OMDRC_CDIN_PROCESS"
  else
    pgrep_x omdrc-cdin
  fi
}

# qobuzconnect2mpd publishes its Connect endpoint while it is attached to MPD.
# Giving the audio path exclusively to a capture source leaves the daemon alive,
# but some versions do not advertise themselves again when MPD's output comes
# back.  Refresh only that already-running renderer when a successful rate action
# has just returned from CD/S-PDIF; never start a renderer that the user stopped,
# and do not disturb upmpdcli or ordinary rate changes.
refresh_qconnect_after_capture() {
  ${returning_from_capture:-false} || return 0

  if $IS_LINUX; then
    command -v systemctl >/dev/null 2>&1 || return 0
    systemctl is-active --quiet qobuzconnect2mpd.service >/dev/null 2>&1 || return 0
    echo "restarting qobuzconnect2mpd so it advertises the restored music input"
    if sudo_bounded "$OMDRC_SERVICE_TIMEOUT" systemctl stop \
        qobuzconnect2mpd.service >/dev/null 2>&1 && \
       sudo_bounded "$OMDRC_SERVICE_TIMEOUT" systemctl start \
        qobuzconnect2mpd.service >/dev/null 2>&1; then
      log_event "event=renderer_refresh renderer=qobuzconnect2mpd result=ok reason=capture_to_music"
    else
      log_event "event=renderer_refresh renderer=qobuzconnect2mpd result=fail reason=capture_to_music"
      echo "warning: qobuzconnect2mpd is running but could not be restarted" >&2
    fi
    return 0
  fi

  command -v service >/dev/null 2>&1 || return 0
  if ! service qobuzconnect2mpd onestatus >/dev/null 2>&1 && \
     ! pgrep -q -x qobuzconnect2mpd 2>/dev/null; then
    return 0
  fi
  echo "restarting qobuzconnect2mpd so it advertises the restored music input"
  if sudo_bounded "$OMDRC_SERVICE_TIMEOUT" service qobuzconnect2mpd onestop \
      >/dev/null 2>&1 && \
     sudo_bounded "$OMDRC_SERVICE_TIMEOUT" service qobuzconnect2mpd onestart \
      >/dev/null 2>&1; then
    log_event "event=renderer_refresh renderer=qobuzconnect2mpd result=ok reason=capture_to_music"
  else
    log_event "event=renderer_refresh renderer=qobuzconnect2mpd result=fail reason=capture_to_music"
    echo "warning: qobuzconnect2mpd is running but could not be restarted" >&2
  fi
}

# Linux: stop the CD bridge and wait for alsaloop to actually let go.
#
# This is the counterpart of release_cdin, but it is a STOP rather than a
# courtesy release, and the difference is forced by the loopback rather than
# chosen.  virtual_oss mixes, so on FreeBSD the bridge can hand /dev/dsp.play
# back and keep running.  hw:Loopback,0,0 is a single substream: there is one
# seat, and a bridge that is not using it has no reason to be up.  So the CD
# input is an exclusive source on Linux, and "release" means "stop".
#
# Waiting for the process (not the unit) is the same rule the panel applies:
# `systemctl stop` returns when the unit is inactive, which is before the
# kernel has finished closing the substream.  Opening it again too early is an
# EBUSY that reads to the user as "MPD will not play".
#
# Deciding whether to stop, though, has to look at the UNIT and not only at
# alsaloop.  The supervisor settles its output device once, at startup, and
# retries alsaloop on a backoff — so between retries the unit is active with no
# alsaloop in sight, and a stop that skipped on the process left it running
# with its old answer.  `start` on an already-active unit is a no-op, which is
# what made re-pressing "CD input" change nothing at all.
stop_cdin_linux() {
  local i=0
  $IS_LINUX || return 0
  command -v systemctl >/dev/null 2>&1 || return 0
  systemctl_user is-active --quiet "$OMDRC_CDIN_UNIT" >/dev/null 2>&1 ||
    pgrep_x "$OMDRC_CDIN_PROCESS" || return 0

  echo "stopping the input bridge so the loopback is free"
  systemctl_user stop "$OMDRC_CDIN_UNIT" >/dev/null 2>&1 || true
  while [ "$i" -lt "$OMDRC_CDIN_STOP_POLLS" ]; do
    pgrep_x "$OMDRC_CDIN_PROCESS" || {
      log_event "event=cdin_release result=ack polls=${i}"
      return 0
    }
    sleep 0.1
    i=$((i + 1))
  done
  log_event "event=cdin_release result=timeout polls=${i}"
  echo "warning: ${OMDRC_CDIN_PROCESS} still holds the loopback" >&2
  return 1
}

# Linux: start the CD bridge, once the chain it writes into is verified up.
#
# Deliberately not fatal and deliberately not eager: the same two rules
# restart_cdin follows on FreeBSD.  An incidental rate change restarts a bridge
# that was already running (its output device is settled at startup and cannot
# be re-taken while alsaloop runs); only selecting the input (`drc.sh cdin`) or
# bringing a saved selection back (restore, reconcile) may start one that was not.
start_cdin_linux() {
  local i=0 src="${1:-cdin}"
  $IS_LINUX || return 0
  command -v systemctl >/dev/null 2>&1 || return 0

  # The rate and the input first, then the unit: see write_cdin_env.
  write_cdin_env "$src"
  wait_user_bus || echo "warning: the user service manager is not up" >&2
  echo "starting the bridge for the selected $(source_label "$src")"
  if ! systemctl_user start "$OMDRC_CDIN_UNIT" >/dev/null 2>&1; then
    echo "warning: could not start ${OMDRC_CDIN_UNIT}" \
         "(is it linked into ~/.config/systemd/user?)" >&2
    return 0
  fi
  # Same reason as the stop path: the unit going active is not evidence that
  # alsaloop opened anything.  A bridge that dies on a missing capture card
  # should say so here rather than look like a success.
  while [ "$i" -lt "$OMDRC_CDIN_RELEASE_POLLS" ]; do
    pgrep_x "$OMDRC_CDIN_PROCESS" && {
      log_event "event=cdin_start result=ok source=${src} polls=${i}"
      return 0
    }
    sleep 0.1
    i=$((i + 1))
  done
  log_event "event=cdin_start result=timeout source=${src} polls=${i}"
  echo "warning: the bridge did not open its devices; see ${OMDRC_CDIN_LOG_FILE}" >&2
  return 0
}

CDIN_RESTART_NEEDED=0
release_cdin() {
  local i=0
  pgrep -q -x omdrc-cdin 2>/dev/null || return 0

  # Stop the bridge and use process exit as the release acknowledgement.  The
  # old SIGHUP path inferred release from a logfile, which was fragile when the
  # file had been rotated or unlinked.  Every successful transition restarts
  # the bridge below, so stopping it here also guarantees that it re-picks the
  # correct output device after the chain changes.
  CDIN_RESTART_NEEDED=1
  echo "stopping omdrc-cdin so it releases its output"
  sudo_bounded "$OMDRC_SERVICE_TIMEOUT" service omdrc_cdin onestop \
      >/dev/null 2>&1 || true
  while [ "$i" -lt "$OMDRC_CDIN_STOP_POLLS" ]; do
    if ! pgrep -q -x omdrc-cdin 2>/dev/null; then
      log_event "event=cdin_release result=ack source=process_exit polls=${i}"
      return 0
    fi
    sleep 0.1
    i=$((i + 1))
  done

  log_event "event=cdin_release result=timeout source=process_exit polls=${i}"
  echo "ERROR: omdrc-cdin did not stop; refusing virtual_oss teardown" >&2
  return 1
}

# release_cdin deliberately refuses to tear virtual_oss down unless the CD
# bridge acknowledges that it released the playback device.  By the time the
# transition calls us, however, BruteFIR is stopped and MPD's DRC outputs have
# already been disabled.  Letting `set -e` propagate a failed acknowledgement
# at that point leaves MPD with no enabled output.  Restore the direct output
# before returning the original failure to the caller/UI.  Keep virtual_oss
# intact: release_cdin's refusal means it is not safe to tear that device down.
release_cdin_or_restore_mpd() {
  release_cdin && return 0

  echo "warning: CD input release failed; restoring MPD direct output" >&2
  if mpc_select_audible "$DIRECT_OUTPUT" >/dev/null 2>&1; then
    log_event "event=cdin_release_recovery result=ok output=$DIRECT_OUTPUT"
    echo "MPD direct output restored to $DIRECT_OUTPUT; requested audio change was not applied" >&2
  else
    log_event "event=cdin_release_recovery result=fail output=$DIRECT_OUTPUT"
    echo "ERROR: could not restore MPD direct output after CD input release failure" >&2
  fi
  return 1
}

# Restart omdrc-cdin so it re-picks where to write the disc.
#
# The CD bridge settles its output ONCE, at startup: /dev/dsp.play when the DRC
# chain is up, /dev/dsp.dac straight when it is not (see the preference list in
# cdin/src/outsel.h).  That is not a shortcut — the daemon's ring is laid out in
# the width the chosen device negotiated, so the answer cannot be re-taken while
# it runs.  Restarting it is how the answer changes, and the chain just moved.
#
# This is the exact counterpart of the `mpc enable only` lines: both consumers
# have to be told where to write now, and neither can work it out for itself
# once it is running.
#
# Two rules:
#   * incidental rate/geometry changes only restart a daemon that is already
#     running.  OMDRC_START_CDIN=1 may start it: the explicit `drc.sh cdin`
#     action, and restore/reconcile bringing a saved CD selection back.  Boot
#     has no running bridge to restart, and without the permission the panel
#     shows CD input selected over a chain nothing feeds.
#   * never fatal.  The chain is up and the state is recorded by the time this
#     runs; a missing sudoers grant is worth a line on stderr, not a rollback.
restart_cdin() {
  local i
  if $IS_LINUX; then
    # Linux has no "restart in place": the bridge is exclusive, so it runs
    # exactly when the CD input is the selected source of a chain that is UP.
    # `source_mode` is the intent this run recorded, and off/stop deliberately
    # do not record one — which is also the honest answer for them.  On FreeBSD
    # a stopped chain leaves the bridge running and moves it to the DAC; here it
    # cannot, because the off path hands that same DAC to MPD's direct output
    # and the DAC is single-open.  So turning DRC off returns the box to MPD
    # direct, and the CD input is re-selected with `drc.sh cdin`.
    #
    # OMDRC_START_CDIN marks that explicit action; an incidental rate change
    # only moves a bridge that was already running, exactly as on FreeBSD.
    if is_capture_source "${source_mode:-}"; then
      if [ "${OMDRC_START_CDIN:-0}" = 1 ] || \
         pgrep_x "$OMDRC_CDIN_PROCESS"; then
        stop_cdin_linux || true
        start_cdin_linux "$source_mode"
      fi
    else
      stop_cdin_linux || true
    fi
    return 0
  fi
  command -v service >/dev/null 2>&1 || return 0

  # FreeBSD selects the chain rate for whichever capture source is saved, the
  # same as Linux, but it does NOT carry the input choice: omdrc-cdin is a
  # daemon configured from rc.conf, so which input of the card it opens is
  # omdrc_cdin_* there rather than anything written here.
  if ! pgrep -q -x omdrc-cdin 2>/dev/null; then
    # `drc.sh cdin` is the panel's explicit source-selection action.  Unlike
    # an ordinary rate/geometry change, it is allowed to start a bridge that
    # the panel had not started yet.  onestart deliberately ignores the NO
    # rcvar used by the web-controlled lifecycle.
    [ "${OMDRC_START_CDIN:-0}" = 1 ] || \
      [ "$CDIN_RESTART_NEEDED" = 1 ] || return 0
    echo "starting omdrc-cdin for the selected $(source_label "${source_mode:-cdin}")"
    sudo_bounded "$OMDRC_SERVICE_TIMEOUT" service omdrc_cdin onestart \
        >/dev/null 2>&1 ||
      echo "warning: could not start omdrc_cdin" \
           "(needs the rc.d sudoers grant)" >&2
    return 0
  fi

  echo "restarting omdrc-cdin so it re-picks its output device"
  # Keep the bridge web-controlled: its rcvar may deliberately be NO, while
  # the panel started this particular instance with `onestart`.  FreeBSD's
  # `onerestart` still uses the ordinary (rcvar-gated) start half, so it stops
  # that instance and then leaves it down.  Spell out both `one` verbs: they
  # preserve the running instance across a rate/output change without making
  # it a boot service.
  if ! sudo_bounded "$OMDRC_SERVICE_TIMEOUT" service omdrc_cdin onestop \
      >/dev/null 2>&1; then
    echo "warning: could not stop omdrc_cdin for its output handoff" \
         "(needs the rc.d sudoers grant)" >&2
    return 0
  fi

  # rc.subr may return before daemon(8)'s supervised child has finished its
  # shutdown and removed the pidfile.  Starting immediately races that exit:
  # onestart sees the old instance and refuses, then the old instance vanishes
  # and leaves the bridge down.  Poll the process that is the actual truth,
  # just as the web controller does after its Stop button.
  i=0
  while pgrep -q -x omdrc-cdin 2>/dev/null && \
      [ "$i" -lt "$OMDRC_CDIN_STOP_POLLS" ]; do
    sleep 0.1
    i=$((i + 1))
  done
  if pgrep -q -x omdrc-cdin 2>/dev/null; then
    echo "warning: omdrc_cdin did not stop before its restart deadline" >&2
    return 0
  fi

  sudo_bounded "$OMDRC_SERVICE_TIMEOUT" service omdrc_cdin onestart \
      >/dev/null 2>&1 ||
    echo "warning: omdrc_cdin stopped but could not be started again" \
         "(needs the rc.d sudoers grant)" >&2
}

stop_virtual_oss() {
  local pid
  pid=$(_sudo cat "$VIRTUAL_OSS_PID" 2>/dev/null) && _sudo kill "$pid" 2>/dev/null || true
  _sudo killall virtual_oss 2>/dev/null || true
  _sudo rm -f "$VIRTUAL_OSS_PID"
  # pgrep needs no root; escalate to SIGKILL after ~3 s if still alive
  local i=0
  while pgrep -q virtual_oss 2>/dev/null; do
    if [ "$i" -ge 15 ]; then
      _sudo killall -KILL virtual_oss 2>/dev/null || true
      break
    fi
    sleep 0.2
    i=$((i + 1))
  done
}

stop_pcm_bridge() {
  local pid i=0
  for pid in $(pcm_bridge_pids); do _sudo kill "$pid" 2>/dev/null || true; done
  while pcm_bridge_running; do
    if [ "$i" -ge 25 ]; then
      for pid in $(pcm_bridge_pids); do _sudo kill -KILL "$pid" 2>/dev/null || true; done
      break
    fi
    sleep 0.2
    i=$((i + 1))
  done
}

stop_freebsd_backend() {
  stop_virtual_oss
  stop_pcm_bridge
}

usage() {
  echo "Usage: $0 <rate>|resamp|cdin|reconcile|restore|off|stop|status|session|backend|geometry|design [variant]"
  echo "  rate     : 44100 | 48000 | 88200 | 96000 | 192000"
  echo "             shorthand ok: 44.1 48 88.2 96 192, optional k (96k, 44.1k)"
  echo "             native mode: select the rate matching the source track;"
  echo "             MPD uses DRC-native format *:*:* and does not resample"
  echo "  resamp   : MPD resamples everything to 192000 Hz"
  echo "  backend  : show or switch virtual_oss | pcm_bridge (FreeBSD, music only)"
  echo "             pcm_bridge always feeds BruteFIR stereo S32 at 192000 Hz"
  echo "  cdin     : select the persistent CD/S-PDIF input (${CDIN_RATE} Hz)"
  echo "  reconcile: make the actual chain match saved power/source/rate state"
  echo "  restore  : re-apply the last saved state (reads last_arg file);"
  echo "             falls back to 192000 if no previous active state exists"
  echo "  off      : stop brutefir and DRC; enable direct DAC output; record"
  echo "             the off state so a reboot stays off"
  echo "  stop     : like off but transient — does NOT record the off state."
  echo "             Used by the service stop-paths (shutdown, USB unplug) so a"
  echo "             reboot of a running system is restored, not left off"
  echo "  status   : show DRC state, virtual_oss rate, brutefir, and MPD output"
  echo "             (also the default when no argument is given)"
  echo "  session  : print the exact persistent state used by restore as key=value"
  echo "             lines (geometry, power, mode/rate, design and label)"
  echo "  geometry : print the active filter set; 'geometry --list' lists the"
  echo "             installed ones, 'geometry <name>' switches to one and"
  echo "             reloads brutefir with that set's config"
  echo "  design   : print/list/switch designs within the active geometry;"
  echo "             deployed designs use @name, default selects the base config"
  echo "  variant  : optional runtime selector, e.g. @flx8-2026-08"
  echo
  echo "  Geometry: $GEOMETRY  (config: ${OMDRC_CONF_FILE:-built-in defaults})"
  echo "  GEOMETRY in the config file is the default; 'geometry <name>' records"
  echo "  a runtime choice that overrides it (see $GEOMETRY_FILE)."
  echo "  'flat' (identity filters, no correction) is the shipped default."
  echo
  echo "Examples:"
  echo "  $0 192000"
  echo "  $0 resamp"
  echo "  $0 restore"
  echo "  $0 reconcile"
  echo "  $0 cdin"
  echo "  $0 status"
  echo "  $0 session"
  echo "  $0 geometry --list"
  echo "  $0 geometry 120.blue"
  echo "  $0 design --list"
  echo "  $0 design @flx8-2026-08"
  echo "  $0 off"
}

# ── default action: with no arguments, report status ─────────────────────────
# A bare `drc.sh` is a query, not a mutation — fall through to the status block
# below (which runs lock-free) rather than printing usage and exiting non-zero.
[ $# -eq 0 ] && set -- status

# An experimental bridge reader can exit after MPD closes/reset its output at
# track end. Never leave MPD pointing at that dead route on a headless player.
if [ "${1:-}" = "bridge-watchdog" ]; then
  [ $# -eq 2 ] || exit 2
  watch_pid="$2"
  case "$watch_pid" in *[!0-9]*|"") exit 2 ;; esac
  unset DRC_LOCKED
  log_event "event=bridge_watchdog_active watch_pid=$watch_pid"
  while :; do
    [ "$(cat "$BACKEND_FILE" 2>/dev/null || true)" = "pcm_bridge" ] || exit 0
    [ "$(cat "$POWER_FILE" 2>/dev/null || true)" = "on" ] || exit 0
    [ ! -e "$WATCHDOG_STOP_FILE" ] || exit 0
    if ! ps -p "$watch_pid" -o pid= >/dev/null 2>&1 || ! bf_running; then
      sleep 0.5
      [ ! -e "$WATCHDOG_STOP_FILE" ] || exit 0
      [ "$(cat "$BACKEND_FILE" 2>/dev/null || true)" = "pcm_bridge" ] || exit 0
      [ "$(cat "$POWER_FILE" 2>/dev/null || true)" = "on" ] || exit 0
      if ps -p "$watch_pid" -o pid= >/dev/null 2>&1 && bf_running; then continue; fi
      log_event "event=bridge_watchdog result=chain_died action=direct_fallback"
      exec "$0" off
    fi
    sleep 1
  done
  exit 0
fi

# Experimental backend choice is persistent so restore and hotplug reconciliation
# bring back the same route. Switching while powered on immediately rebuilds it.
if [ "${1:-}" = "backend" ]; then
  if [ $# -eq 1 ]; then
    printf '%s\n' "$BACKEND"
    exit 0
  fi
  [ $# -eq 2 ] || { usage; exit 2; }
  $IS_LINUX && { echo "backend switching is FreeBSD-only" >&2; exit 2; }
  case "$2" in
    virtual_oss|pcm_bridge) ;;
    *) echo "unknown backend: $2" >&2; exit 2 ;;
  esac
  want_backend="$2"
  if [ "$want_backend" = "$BACKEND" ]; then
    saved_power=on
    [ -r "$POWER_FILE" ] && saved_power=$(cat "$POWER_FILE")
    if [ "$saved_power" = "on" ]; then
      exec "$0" reconcile
    fi
    if [ "$BACKEND" = "pcm_bridge" ]; then exec "$0" 192000; fi
    voss_arg=resamp
    [ -r "$VOSS_STATE_FILE" ] && voss_arg=$(state_to_args "$(cat "$VOSS_STATE_FILE")")
    case "$voss_arg" in ""|off) voss_arg=resamp ;; esac
    # shellcheck disable=SC2086
    exec "$0" $voss_arg
  fi
  if [ "$want_backend" = "pcm_bridge" ]; then
    pcm_bridge_available || { echo "PCM bridge not installed: $PCM_BRIDGE_BIN" >&2; exit 1; }
    id -u "$PCM_BRIDGE_USER" >/dev/null 2>&1 || {
      echo "PCM bridge client user does not exist: $PCM_BRIDGE_USER" >&2; exit 1;
    }
    if ! geometry_rates "$GEOMETRY" | grep -qx 192000; then
      echo "PCM bridge requires a 192000 Hz config in $GEOMETRY" >&2
      exit 1
    fi
    if ! mpc_bounded outputs 2>/dev/null | grep -qF '(DRC-bridge)'; then
      echo "MPD has not loaded its DRC-bridge output" >&2
      exit 1
    fi
    saved_source=music
    [ -r "$SOURCE_FILE" ] && saved_source=$(cat "$SOURCE_FILE")
    if is_capture_source "$saved_source"; then
      echo "PCM bridge supports MPD music only; select music before switching" >&2
      exit 1
    fi
    saved_voss_arg=""
    [ -r "$STATE_FILE" ] && saved_voss_arg=$(state_to_args "$(cat "$STATE_FILE")")
    case "$saved_voss_arg" in ""|off) saved_voss_arg=resamp ;; esac
    printf '%s\n' "$saved_voss_arg" > "$VOSS_STATE_FILE"
  elif ! virtual_oss_available; then
    echo "virtual_oss is not installed" >&2
    exit 1
  fi
  printf '%s\n' "$want_backend" > "$BACKEND_FILE"
  chmod 644 "$BACKEND_FILE" 2>/dev/null || true
  log_event "event=backend_selected from=$BACKEND to=$want_backend"
  voss_arg=resamp
  [ -r "$VOSS_STATE_FILE" ] && voss_arg=$(state_to_args "$(cat "$VOSS_STATE_FILE")")
  case "$voss_arg" in ""|off) voss_arg=resamp ;; esac
  saved_power=on
  [ -r "$POWER_FILE" ] && saved_power=$(cat "$POWER_FILE")
  if [ "$saved_power" = "off" ]; then
    if [ "$want_backend" = "pcm_bridge" ]; then
      bridge_variant=""
      # shellcheck disable=SC2086
      set -- $saved_voss_arg
      candidate_variant="${2:-}"
      if [ -n "$candidate_variant" ] &&
         [ -f "$SITE_DIR/configs/$GEOMETRY/brutefir-192000${candidate_variant}.conf" ]; then
        bridge_variant="$candidate_variant"
      fi
      printf '192000%s\n' "${bridge_variant:+ $bridge_variant}" > "$STATE_FILE"
    else
      printf '%s\n' "$voss_arg" > "$STATE_FILE"
    fi
    echo "backend selected: $want_backend (DRC is off; next restore will use it)"
    exit 0
  fi
  if [ "$want_backend" = "pcm_bridge" ]; then
    exec "$0" 192000
  fi
  # shellcheck disable=SC2086
  exec "$0" $voss_arg
fi

# ── explicit persistent capture-input mode (CD / S-PDIF, or analog Line) ────
# One action for both: they differ only in the rate the chain is built for and
# in the input the bridge is told to open, and both of those come from the
# source table above.
if [ $# -eq 1 ] && is_capture_source "$1"; then
  if [ "$BACKEND" = "pcm_bridge" ]; then
    echo "PCM bridge is music-only; select virtual_oss before CD/line input" >&2
    exit 1
  fi
  _cdin_source="$1"
  _cdin_previous_output=$(mpc_bounded outputs 2>/dev/null | awk -v direct="$DIRECT_OUTPUT" '
    /^Output [0-9]+ \(.*\) is enabled$/ {
      sub(/^Output [0-9]+ \(/, ""); sub(/\) is enabled$/, "")
      if ($0==direct || $0=="DRC-native" || $0=="DRC-resamp") { print; exit }
    }')
  case "$_cdin_previous_output" in
    "$DIRECT_OUTPUT"|DRC-native|DRC-resamp)
      printf '%s\n' "$_cdin_previous_output" > "$CDIN_MPD_OUTPUT_FILE"
      chmod 644 "$CDIN_MPD_OUTPUT_FILE" 2>/dev/null || true
      ;;
  esac
  unset _cdin_previous_output
  printf '%s\n' "$_cdin_source" > "$SOURCE_FILE"
  chmod 644 "$SOURCE_FILE" 2>/dev/null || true
  log_event "event=source_saved source=${_cdin_source} rate=$(source_rate "$_cdin_source")"
  # This is an explicit source-selection action, not an incidental rate change:
  # once the verified chain exists, start the web-controlled bridge even when
  # its boot rcvar is deliberately disabled.
  export OMDRC_SOURCE_MODE="$_cdin_source" OMDRC_START_CDIN=1
  exec "$0" "$(source_rate "$_cdin_source")"
fi

# ── level-triggered lifecycle reconciliation ────────────────────────────────
if [ $# -eq 1 ] && [ "$1" = "reconcile" ]; then
  desired_power="on"
  [ -f "$POWER_FILE" ] && desired_power=$(cat "$POWER_FILE" 2>/dev/null || echo on)
  case "$desired_power" in on|off) ;; *) desired_power=on ;; esac

  desired_source="music"
  [ -f "$SOURCE_FILE" ] && desired_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  valid_source "$desired_source" || desired_source=music

  desired_state=""
  [ -f "$STATE_FILE" ] && desired_state=$(cat "$STATE_FILE" 2>/dev/null || true)
  desired_args=$(state_to_args "$desired_state")
  case "$desired_args" in ""|off) desired_args=192000 ;; esac
  is_capture_source "$desired_source" && desired_args=$(source_rate "$desired_source")

  dac_present=true
  if ! $IS_LINUX && [ ! -e "$DAC_DEV_LINK" ]; then
    dac_present=false
  fi

  if ! $dac_present; then
    if bf_running || { ! $IS_LINUX && { pgrep -q -x virtual_oss 2>/dev/null || pcm_bridge_running; }; }; then
      echo "DAC absent — transiently stopping the DRC chain"
      log_event "event=reconcile result=stop reason=dac_absent power=${desired_power} source=${desired_source}"
      exec "$0" stop
    fi
    log_event "event=reconcile result=noop reason=dac_absent power=${desired_power} source=${desired_source}"
    echo "DAC absent; desired state preserved"
    exit 0
  fi

  if [ "$desired_power" = "off" ]; then
    if bf_running || { ! $IS_LINUX && { pgrep -q -x virtual_oss 2>/dev/null || pcm_bridge_running; }; }; then
      echo "Desired power is off — stopping the active/partial chain"
      export OMDRC_SOURCE_MODE="$desired_source"
      exec "$0" off
    fi
    if $IS_LINUX && is_capture_source "$desired_source"; then
      # "Off with the CD input selected" is a real resting state on Linux: the
      # bridge owns the single-open DAC and MPD stays released.  Handing the
      # DAC to MPD here would evict the disc the next time anything calls
      # reconcile — boot, hotplug, a manual run — and from the listener's side
      # the music would simply stop by itself.
      # Start the bridge only when it is actually absent: reconcile is meant to
      # be safe to call repeatedly, and restarting a healthy bridge on every
      # call would chop the music up on its own.
      if ! pgrep_x "$OMDRC_CDIN_PROCESS"; then
        start_cdin_linux "$desired_source"
      fi
      log_event "event=reconcile result=noop reason=already_off source=${desired_source}"
      echo "DRC already off; the $(source_label "$desired_source") owns the DAC"
      exit 0
    fi
    # FreeBSD: the bridge coexists with MPD's direct output, so only make sure
    # that the selected input has one.
    if is_capture_source "$desired_source" && ! cdin_bridge_running; then
      export OMDRC_START_CDIN=1
      source_mode="$desired_source"
      restart_cdin
    fi
    mpc_select_audible "$DIRECT_OUTPUT" >/dev/null 2>&1 || true
    log_event "event=reconcile result=noop reason=already_off source=${desired_source}"
    echo "DRC already off"
    exit 0
  fi

  # Parse the remembered request without changing it.  `resamp` runs the
  # physical chain at 192 kHz but selects a different MPD output.
  # shellcheck disable=SC2086
  set -- $desired_args
  desired_mode="$1"
  desired_variant="${2:-}"
  if [ "$BACKEND" = "pcm_bridge" ]; then
    desired_rate=192000
    desired_output="DRC-bridge"
  elif [ "$desired_mode" = "resamp" ]; then
    desired_rate=192000
    desired_output="DRC-resamp"
  else
    desired_rate=$(normalize_rate "$desired_mode")
    desired_output="DRC-native"
  fi
  desired_conf="$SITE_DIR/configs/$GEOMETRY/brutefir-${desired_rate}${desired_variant}.conf"

  if physical_chain_matches "$desired_rate" "$desired_conf"; then
    if [ "$BACKEND" != "pcm_bridge" ] && is_capture_source "$desired_source" &&
       cdin_bridge_running; then
      # The bridge owns the source.  MPD runs this on every start, and giving it
      # an output here would mix it with the disc (FreeBSD) or fail with EBUSY
      # (Linux).  A bridge stopped by hand has handed the output back to MPD and
      # falls through to the ordinary selection.
      for _output in "$DIRECT_OUTPUT" DRC-native DRC-resamp DRC-bridge; do
        mpc_bounded disable "$_output" >/dev/null 2>&1 || true
      done
      mpd_reconcile=released
    elif mpc_select_audible "$desired_output" >/dev/null 2>&1; then
      mpd_reconcile=ok
    else
      mpd_reconcile=pending
    fi
    log_event "event=reconcile result=noop reason=physical_match rate=${desired_rate} source=${desired_source} mpd=${mpd_reconcile}"
    echo "DRC chain already correct at ${desired_rate} Hz (MPD: ${mpd_reconcile})"
    exit 0
  fi

  log_event "event=reconcile result=rebuild reason=physical_mismatch request=${desired_args} source=${desired_source}"
  echo "Reconciling DRC chain to $(state_label "$desired_args")"
  export OMDRC_SOURCE_MODE="$desired_source"
  is_capture_source "$desired_source" && export OMDRC_START_CDIN=1
  # shellcheck disable=SC2086
  exec "$0" $desired_args
fi

# ── restore: re-apply the last saved state ───────────────────────────────────
if [ $# -eq 1 ] && [ "$1" = "restore" ]; then
  # Honour the on/off state recorded at shutdown.  If DRC was off, stay off;
  # otherwise fall through and restore the last sample rate.  Kept separate from
  # STATE_FILE so turning off never erases the remembered rate.
  restore_power="on"
  [ -f "$POWER_FILE" ] && restore_power=$(cat "$POWER_FILE" 2>/dev/null || echo on)
  restore_state=""
  [ -f "$STATE_FILE" ] && restore_state=$(cat "$STATE_FILE" 2>/dev/null || true)
  restore_source="music"
  [ -f "$SOURCE_FILE" ] && restore_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  valid_source "$restore_source" || restore_source=music
  # Log what restore actually read, so a boot that ignores the saved state can
  # be told apart from a saved state that was never written in the first place.
  log_event "event=restore power=${restore_power:-unset} source=${restore_source} last_arg=${restore_state:-unset} state_dir=${STATE_DIR}"
  if [ "$restore_power" = "off" ]; then
    echo "Last power state was off — leaving DRC disabled (direct DAC)"
    exec "$0" off
  fi
  if [ "$BACKEND" = "pcm_bridge" ]; then
    echo "Restoring PCM bridge at 192000 Hz"
    export OMDRC_SOURCE_MODE=music
    exec "$0" 192000
  fi
  if is_capture_source "$restore_source"; then
    echo "Restoring the $(source_label "$restore_source") at $(source_rate "$restore_source") Hz"
    export OMDRC_SOURCE_MODE="$restore_source" OMDRC_START_CDIN=1
    exec "$0" "$(source_rate "$restore_source")"
  fi
  export OMDRC_SOURCE_MODE=music
  state="$restore_state"
  args=$(state_to_args "$state")
  case "$args" in
    off|"")
      echo "No previous active state — starting at default 192000 Hz"
      exec "$0" 192000
      ;;
    *)
      echo "Restoring last state: $(state_label "$args")"
      # shellcheck disable=SC2086
      exec "$0" $args
      ;;
  esac
fi

# ── session: expose the exact persistent restore state, without mutation ───────
# This is deliberately a view over last_arg / last_power / last_geometry, not a
# second session store. The web remote consumes these stable key=value lines.
if [ $# -eq 1 ] && [ "$1" = "session" ]; then
  session_state=""
  [ -f "$STATE_FILE" ] && session_state=$(state_to_args "$(cat "$STATE_FILE")")
  case "$session_state" in ""|off) session_state="192000" ;; esac
  # shellcheck disable=SC2086
  set -- $session_state
  session_mode="${1:-192000}"
  session_design="${2:-default}"
  session_rate="$session_mode"
  [ "$session_rate" = "resamp" ] && session_rate=192000
  session_power="on"
  [ -f "$POWER_FILE" ] && session_power=$(cat "$POWER_FILE")
  case "$session_power" in on|off) ;; *) session_power="on" ;; esac
  session_source="music"
  [ -f "$SOURCE_FILE" ] && session_source=$(cat "$SOURCE_FILE")
  valid_source "$session_source" || session_source="music"
  printf 'geometry=%s\n' "$GEOMETRY"
  printf 'power=%s\n' "$session_power"
  printf 'backend=%s\n' "$BACKEND"
  printf 'source=%s\n' "$session_source"
  printf 'mode=%s\n' "$session_mode"
  printf 'rate=%s\n' "$session_rate"
  printf 'design=%s\n' "$session_design"
  printf 'label=%s\n' "$(state_label "$session_state")"
  # The chain binaries this box lacks, for the panel: it hides the DRC controls
  # rather than offering buttons whose only possible outcome is "unavailable".
  session_missing="$(chain_missing)"
  if [ -n "$session_missing" ]; then
    printf 'drc_available=no\n'
    printf 'missing=%s\n' "$(printf '%s' "$session_missing" | tr ' ' ',')"
  else
    printf 'drc_available=yes\n'
    printf 'missing=\n'
  fi
  exit 0
fi

# ── design: show / list / switch within the active physical geometry ─────────
if [ $# -ge 1 ] && [ "$1" = "design" ]; then
  design_request="${2:-}"
  design_state=""
  [ -f "$STATE_FILE" ] && design_state=$(state_to_args "$(cat "$STATE_FILE")")
  case "$design_state" in ""|off) design_state="192000" ;; esac
  # shellcheck disable=SC2086
  set -- $design_state
  design_mode="$1"
  design_selector="${2:-}"
  design_rate="$design_mode"
  [ "$design_rate" = "resamp" ] && design_rate=192000
  if [ "$BACKEND" = "pcm_bridge" ]; then
    design_mode=192000
    design_rate=192000
  fi

  case "$design_request" in
    "")
      [ -n "$design_selector" ] && echo "$design_selector" || echo "default"
      exit 0
      ;;
    --list|-l)
      geometry_designs "$GEOMETRY" "$design_rate"
      exit 0
      ;;
  esac

  wanted="$design_request"
  [ "$wanted" = "default" ] && wanted=""
  if ! valid_variant "$wanted"; then
    echo "invalid design selector: $design_request" >&2
    exit 1
  fi
  listed="${wanted:-default}"
  if ! geometry_designs "$GEOMETRY" "$design_rate" | grep -qxF -- "$listed"; then
    echo "design not available for $GEOMETRY at ${design_rate} Hz: $design_request" >&2
    echo "available: $(geometry_designs "$GEOMETRY" "$design_rate" | tr '\n' ' ')" >&2
    exit 1
  fi

  previous="${design_selector:-default}"
  if [ "$previous" = "$listed" ]; then
    echo "design already selected: $listed"
    exit 0
  fi
  log_event "event=design_switch_request geometry=${GEOMETRY} rate=${design_rate} from=${previous} to=${listed}"
  if [ -f "$POWER_FILE" ] && [ "$(cat "$POWER_FILE")" = "off" ]; then
    printf '%s%s\n' "$design_mode" "${wanted:+ $wanted}" > "$STATE_FILE"
    chmod 644 "$STATE_FILE" 2>/dev/null || true
    design_history_file="$STATE_DIR/last_design.$GEOMETRY"
    printf '%s\n' "$listed" > "$design_history_file"
    chmod 644 "$design_history_file" 2>/dev/null || true
    log_event "event=design_switch_saved geometry=${GEOMETRY} rate=${design_rate} from=${previous} to=${listed} power=off"
    echo "saved filter design: $previous -> $listed (DRC is off; restore respects off, so it applies on the next activation)"
    exit 0
  fi
  echo "switching filter design: $previous -> $listed in geometry $GEOMETRY at ${design_rate} Hz"
  export OMDRC_SWITCH_FROM="$previous" OMDRC_SWITCH_TO="$listed"
  switch_source="music"
  [ -f "$SOURCE_FILE" ] && switch_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  valid_source "$switch_source" || switch_source=music
  export OMDRC_SOURCE_MODE="$switch_source"
  # An empty selector is meaningful here: it is the explicit `default`
  # selection, not an invitation for the rate path to re-use the old design.
  export OMDRC_EXPLICIT_DESIGN=1
  exec "$0" "$design_mode" ${wanted:+"$wanted"}
fi

# ── geometry: show / list / switch the active filter set ─────────────────────
# brutefir reads its .conf (and loads the coefficients it names) once, at start,
# so switching filter sets is not a live operation: the chain has to come back
# up on the new set's config.  Rather than duplicate that teardown here, record
# the choice and re-exec the ordinary rate run, which already stops brutefir,
# rebuilds the chain and re-enables the right MPD output.  The rate itself does
# not change, so the DAC keeps its clock lock and no cold-open prime is needed.
if [ $# -ge 1 ] && [ "$1" = "geometry" ]; then
  case "${2:-}" in
    "")
      echo "$GEOMETRY"
      exit 0
      ;;
    --list|-l)
      list_geometries
      exit 0
      ;;
    -*)
      echo "unknown geometry option: $2" >&2
      exit 1
      ;;
  esac

  new_geo="$2"
  if ! list_geometries | grep -qxF -- "$new_geo"; then
    echo "unknown filter set: $new_geo" >&2
    echo "installed: $(list_geometries | tr '\n' ' ')" >&2
    exit 1
  fi
  if [ "$BACKEND" = "pcm_bridge" ] &&
     ! geometry_rates "$new_geo" | grep -qx 192000; then
    echo "PCM bridge requires a 192000 Hz config in filter set $new_geo" >&2
    exit 1
  fi

  switch_source="music"
  [ -f "$SOURCE_FILE" ] && switch_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  valid_source "$switch_source" || switch_source=music
  if is_capture_source "$switch_source" && \
     ! geometry_rates "$new_geo" | grep -qx "$(source_rate "$switch_source")"; then
    echo "filter set $new_geo cannot preserve the $(source_label "$switch_source"):" \
         "it has no $(source_rate "$switch_source") Hz config" >&2
    exit 1
  fi

  # Capture the current geometry's selection before changing GEOMETRY, so the
  # first switch after an upgrade also has useful per-geometry history.
  previous_geo_state=""
  [ -f "$STATE_FILE" ] && previous_geo_state=$(state_to_args "$(cat "$STATE_FILE")")
  case "$previous_geo_state" in ""|off) previous_geo_state="192000" ;; esac
  # shellcheck disable=SC2086
  set -- $previous_geo_state
  previous_geo_design="${2:-default}"
  printf "%s\n" "$previous_geo_design" > "$STATE_DIR/last_design.$GEOMETRY"
  chmod 644 "$STATE_DIR/last_design.$GEOMETRY" 2>/dev/null || true

  echo "$new_geo" > "$GEOMETRY_FILE"
  chmod 644 "$GEOMETRY_FILE" 2>/dev/null || true
  GEOMETRY="$new_geo"
  log_event "event=geometry set=${new_geo}"

  geo_state=""
  [ -f "$STATE_FILE" ] && geo_state=$(state_to_args "$(cat "$STATE_FILE")")
  case "$geo_state" in ""|off) geo_state="192000" ;; esac
  # shellcheck disable=SC2086
  set -- $geo_state
  want_rate="$1"
  need_rate="$want_rate"
  [ "$want_rate" = "resamp" ] && need_rate=192000
  if [ "$BACKEND" = "pcm_bridge" ]; then
    want_rate=192000
    need_rate=192000
  fi

  # Designs belong to a geometry. Prefer the design last used with the target
  # geometry; otherwise select that geometry's first valid design. Never carry
  # a selector over merely because it was active in the previous geometry.
  available_designs=$(geometry_designs "$new_geo" "$need_rate")
  if [ -z "$available_designs" ]; then
    fallback_rate=$(geometry_rates "$new_geo" | tail -n 1)
    if [ -z "$fallback_rate" ]; then
      echo "filter set $new_geo has no usable brutefir config" >&2
      exit 1
    fi
    echo "filter set $new_geo has no ${need_rate} Hz config — switching to $(format_rate "$fallback_rate")"
    want_rate="$fallback_rate"
    need_rate="$fallback_rate"
    available_designs=$(geometry_designs "$new_geo" "$need_rate")
  fi

  design_history_file="$STATE_DIR/last_design.$new_geo"
  selected_design=""
  [ -r "$design_history_file" ] && selected_design=$(cat "$design_history_file" 2>/dev/null || true)
  if ! printf "%s\n" "$available_designs" | grep -qxF -- "$selected_design"; then
    selected_design=$(printf "%s\n" "$available_designs" | head -n 1)
  fi
  [ "$selected_design" = "default" ] && want_variant="" || want_variant="$selected_design"
  echo "filter design for $new_geo: $selected_design"

  # Record a coherent geometry/rate/design tuple even while DRC is off.
  if [ -f "$POWER_FILE" ] && [ "$(cat "$POWER_FILE")" = "off" ]; then
    printf "%s%s\n" "$want_rate" "${want_variant:+ $want_variant}" > "$STATE_FILE"
    printf "%s\n" "$selected_design" > "$design_history_file"
    chmod 644 "$STATE_FILE" "$design_history_file" 2>/dev/null || true
    echo "filter set: $new_geo (DRC is off — it applies when DRC is turned on)"
    exit 0
  fi

  echo "switching to filter set $new_geo"
  export OMDRC_SOURCE_MODE="$switch_source"
  # If the selected design was unavailable above, keep the deliberate plain
  # config fallback from being replaced by the selector still in last_arg.
  [ -z "$want_variant" ] && export OMDRC_EXPLICIT_DESIGN=1
  exec "$0" "$want_rate" ${want_variant:+"$want_variant"}
fi

# ── status: show DRC state, virtual_oss rate, brutefir, and MPD output ───────
# In resamp mode a rate difference is the point: the DRC-resamp output makes MPD
# convert every track to 192 kHz with soxr "very high".  Printing a bare
# [MISMATCH] there cries wolf on every non-192k track, which trains people to
# ignore the one line that guards against an ACCIDENTAL resample.  Keep the word
# MISMATCH — bitperfect_runner.py keys on it, and a resampler is in the path
# either way — but say why.
rate_mismatch_label() {
  case "$_st_drc" in
    resamp*) printf '%s' "[MISMATCH: deliberate - resamp mode resamples with MPD soxr]" ;;
    *)       printf '%s' "[MISMATCH]" ;;
  esac
}
if [ $# -eq 1 ] && [ "$1" = "status" ]; then
  _st_drc="off"
  [ -f "$STATE_FILE" ] && _st_drc=$(state_to_args "$(cat "$STATE_FILE")")

  # virtual_oss: find the -r argument in the running process command line
  _st_voss_rate=""
  _st_bridge_rate=""
  if ! $IS_LINUX; then
  _st_voss_rate=$(ps -ax -o args= 2>/dev/null \
      | awk '!found && ($1=="virtual_oss" || $1~/\/virtual_oss$/) && /-r/ {for(i=1;i<=NF;i++) if($i=="-r"){print $(i+1); found=1; break}}')
    _st_bridge_rate=$(ps -ax -o args= 2>/dev/null \
      | awk '!found && ($1=="omdrc-pcm-bridge" || $1~/\/omdrc-pcm-bridge$/) && /--rate/ {for(i=1;i<=NF;i++) if($i=="--rate"){print $(i+1); found=1; break}}')
  fi

  # Linux: sample rate of the active ALSA playback stream (DAC output).
  # hw_params says "closed" when the stream is idle.
  # Avoid nextfile (gawk-only); read each file individually instead.
  _st_alsa_rate=""
  if $IS_LINUX; then
    for _f in /proc/asound/card*/pcm*p/sub*/hw_params; do
      [ -f "$_f" ] || continue
      read -r _first < "$_f" 2>/dev/null || continue
      [ "$_first" = "closed" ] && continue
      _st_alsa_rate=$(awk '/^rate:/{print $2; exit}' "$_f")
      [ -n "$_st_alsa_rate" ] && break
    done
    unset _f _first
  fi

  # brutefir: extract rate and optional variant from the running conf path
  _st_bf_args=$(ps -ax -o args= 2>/dev/null | awk '!found && ($1=="brutefir" || $1~/\/brutefir$/) && /\.conf/{print; found=1}')
  _st_bf_conf_path=$(echo "$_st_bf_args" | grep -o '[^ ]*brutefir-[0-9][^ /]*\.conf' | head -1) || true
  _st_bf_conf=$(echo "$_st_bf_args" | grep -o 'brutefir-[0-9][^ /]*\.conf' | head -1) || true
  _st_bf_rate=$(echo "$_st_bf_conf" | sed 's/brutefir-\([0-9]*\).*/\1/')
  _st_bf_var=$(echo "$_st_bf_conf"  | sed 's/brutefir-[0-9]*//;s/\.conf//')

  # MPD via mpc (mpc exits non-zero when MPD is unreachable)
  _st_mpc=$(mpc_bounded status 2>/dev/null) || _st_mpc=""
  # -E, not -n alone: `\|` alternation in a BRE is a GNU sed extension that
  # FreeBSD's sed does not implement.  It does not fail — it simply never
  # matches, so this reported "MPD: stopped" during playback on every FreeBSD
  # box, and with no state there was no rate check either (see below).
  _st_mpc_state=$(echo "$_st_mpc" | sed -nE 's/.*\[(playing|paused|stopped)\].*/\1/p')
  [ -z "$_st_mpc_state" ] && _st_mpc_state="stopped"
  # audio: and bitrate: lines only appear when playing/paused; grep returns 1 on no match
  _st_mpc_audio=$(echo "$_st_mpc" | grep -i 'audio:'   | sed 's/^[^:]*:[[:space:]]*//') || true
  # mpc >= 0.34 dropped the "audio:" line from `mpc status`; the format is only
  # available by asking for it.  Without this the Output audio line never
  # printed and the rate comparison below never ran, so a chain silently
  # resampling every track still reported clean.  When nothing is playing mpc
  # echoes the unexpanded "%audioformat%", hence the shape check.
  if [ -z "$_st_mpc_audio" ]; then
    _st_mpc_audio=$(mpc_bounded status '%audioformat%' 2>/dev/null | head -1) || true
    case "$_st_mpc_audio" in
      [0-9]*:*:*) : ;;
      *) _st_mpc_audio="" ;;
    esac
  fi
  _st_mpc_br=$(echo    "$_st_mpc" | grep -i 'bitrate:' | sed 's/^[^:]*:[[:space:]]*//')  || true
  _st_mpc_song=$(mpc_bounded current 2>/dev/null) || _st_mpc_song=""

  # Active config reflects what is actually processing now, not STATE_FILE
  [ -z "$_st_bf_rate" ] && _st_drc="off"

  printf "%-17s %s\n" "Geometry:"    "$GEOMETRY"
  printf "%-17s %s\n" "Backend:"     "$BACKEND"
  printf "%-17s %s\n" "Active config:" "$(state_label "$_st_drc")"
  _st_attenuation=""
  _st_attenuation_source=""
  _st_attenuation_valid=false
  if [ -r "$ATTENUATION_FILE" ]; then
    _st_attenuation=$(tr -d "[:space:]" < "$ATTENUATION_FILE")
    # Migrate/display the short-lived gain-style negative representation.
    _st_attenuation="${_st_attenuation#-}"
    _st_attenuation_source="saved"
    [[ "$_st_attenuation" =~ ^([2-9]|1[0-2])(\.[0-9])?$ ]] && _st_attenuation_valid=true
  elif [ -r "$_st_bf_conf_path" ]; then
    # First run: until the web UI has written an override, the coefficient
    # attenuation in the config loaded by the running process is authoritative.
    # Use the largest value for deliberately asymmetric configurations, as the
    # web endpoint does.
    _st_attenuation=$(awk '/attenuation:[[:space:]]*[-0-9.]+/ {
      value=$2; gsub(/;/, "", value)
      if (!seen || value > maximum) maximum=value; seen=1
    } END { if (seen) printf "%.1f", maximum }' "$_st_bf_conf_path")
    _st_attenuation_source="configuration"
    [[ "$_st_attenuation" =~ ^[0-9]+(\.[0-9]+)?$ ]] && _st_attenuation_valid=true
  fi
  if $_st_attenuation_valid; then
    if [ -n "$_st_bf_rate" ]; then
      if [ "$_st_attenuation_source" = "configuration" ]; then
        printf "%-17s %s dB (from configuration; applied)\n" "Attenuation:" "$_st_attenuation"
      else
        printf "%-17s %s dB (applied)\n" "Attenuation:" "$_st_attenuation"
      fi
    else
      printf "%-17s %s dB (saved; BruteFIR stopped)\n" "Attenuation:" "$_st_attenuation"
    fi
  else
    printf "%-17s not set\n" "Attenuation:"
  fi
  _st_source="music"
  [ -f "$SOURCE_FILE" ] && _st_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  printf "%-17s %s\n" "Saved source:" "$_st_source"
  if $IS_LINUX; then
    if [ -n "$_st_alsa_rate" ]; then
      printf "%-17s running  %s Hz\n" "ALSA:"  "$_st_alsa_rate"
    else
      printf "%-17s not running\n"    "ALSA:"
    fi
  elif [ -n "$_st_bridge_rate" ]; then
    printf "%-17s running  %s Hz\n" "PCM bridge:" "$_st_bridge_rate"
  elif [ -n "$_st_voss_rate" ]; then
    printf "%-17s running  %s Hz\n"  "virtual_oss:"  "$_st_voss_rate"
  elif virtual_oss_available; then
    printf "%-17s not running\n"     "virtual_oss:"
  else
    # "not running" reads as "stopped, press a rate button"; on a box that
    # never had the binary it is the whole explanation for why DRC does nothing.
    printf "%-17s not installed\n"   "virtual_oss:"
  fi
  if [ -n "$_st_bf_rate" ]; then
    printf "%-17s running  %s Hz%s\n" "brutefir:" \
      "$_st_bf_rate" "${_st_bf_var:+  $_st_bf_var}"
  elif brutefir_available; then
    printf "%-17s not running\n" "brutefir:"
  else
    printf "%-17s not installed\n" "brutefir:"
  fi
  if ! chain_available; then
    echo ""
    echo "DRC is unavailable on this box (control box): $(chain_missing | tr ' ' ',') not installed"
  fi
  echo ""
  printf "%-17s %s\n" "MPD:"         "$_st_mpc_state"
  [ -n "$_st_mpc_song" ]  && printf "%-17s %s\n" "Song:"         "$_st_mpc_song"
  [ -n "$_st_mpc_audio" ] && printf "%-17s %s\n" "Output audio:" "$_st_mpc_audio"
  [ -n "$_st_mpc_br"    ] && printf "%-17s %s\n" "Bitrate:"      "$_st_mpc_br"

  # Rate comparison: MPD output rate vs audio sink rate.
  # Linux: compare against brutefir conf rate (always available when bf runs);
  # ALSA hw rate is shown as a bonus suffix when it can be detected.
  if $IS_LINUX; then
    if [ -n "$_st_bf_rate" ] && [ -n "$_st_mpc_audio" ]; then
      _st_mpd_rate=$(echo "$_st_mpc_audio" | cut -d: -f1)
      _st_alsa_suffix=${_st_alsa_rate:+  [ALSA: ${_st_alsa_rate} Hz]}
      echo ""
      if [ "$_st_mpd_rate" = "$_st_bf_rate" ]; then
        printf "%-17s MPD %s Hz = brutefir %s Hz  [match]%s\n" \
          "Rate:" "$_st_mpd_rate" "$_st_bf_rate" "$_st_alsa_suffix"
      else
        printf "%-17s MPD %s Hz != brutefir %s Hz  %s%s\n" \
          "Rate:" "$_st_mpd_rate" "$_st_bf_rate" "$(rate_mismatch_label)" "$_st_alsa_suffix"
      fi
    fi
  elif [ -n "$_st_bridge_rate" ] && [ -n "$_st_mpc_audio" ]; then
    _st_mpd_rate=$(echo "$_st_mpc_audio" | cut -d: -f1)
    echo ""
    if [ "$_st_bridge_rate" != "$_st_bf_rate" ]; then
      printf "%-17s bridge %s Hz != brutefir %s Hz [MISMATCH]\n" \
        "Rate:" "$_st_bridge_rate" "${_st_bf_rate:-unknown}"
    elif [ "$_st_mpd_rate" = "$_st_bridge_rate" ]; then
      printf "%-17s source %s Hz = bridge %s Hz [match]\n" \
        "Rate:" "$_st_mpd_rate" "$_st_bridge_rate"
    else
      printf "%-17s source %s Hz → MPD converts to bridge %s Hz\n" \
        "Rate:" "$_st_mpd_rate" "$_st_bridge_rate"
    fi
  elif [ -n "$_st_voss_rate" ] && [ -n "$_st_mpc_audio" ]; then
    _st_mpd_rate=$(echo "$_st_mpc_audio" | cut -d: -f1)
    echo ""
    if [ "$_st_mpd_rate" = "$_st_voss_rate" ]; then
      printf "%-17s MPD %s Hz = virtual_oss %s Hz  [match]\n" \
        "Rate:" "$_st_mpd_rate" "$_st_voss_rate"
    else
      printf "%-17s MPD %s Hz != virtual_oss %s Hz  %s\n" \
        "Rate:" "$_st_mpd_rate" "$_st_voss_rate" "$(rate_mismatch_label)"
    fi
  fi
  exit 0
fi

# ── argument parsing ──────────────────────────────────────────────────────────
if [ $# -eq 1 ] && { [ "$1" = "off" ] || [ "$1" = "stop" ]; }; then
  # off  = user intent to disable DRC — records the off state below.
  # stop = transient teardown used by the service stop-paths (shutdown, USB
  #        unplug); identical teardown but does NOT touch the saved state, so a
  #        clean reboot of a running system restores it instead of staying off.
  mode="$1"
  rate=""
  variant=""
elif [ $# -eq 1 ] || [ $# -eq 2 ]; then
  rate="$1"
  variant="${2:-}"
  variant_was_explicit=false
  [ $# -eq 2 ] && variant_was_explicit=true
  [ "${OMDRC_EXPLICIT_DESIGN:-}" = "1" ] && variant_was_explicit=true
  if ! valid_variant "$variant"; then
    echo "invalid filter variant: $variant" >&2
    exit 1
  fi
  if [ "$rate" = "resamp" ]; then
    mode="resamp"
    actual_rate=192000
  else
    mode="normal"
    # Canonicalise shorthand (96, 44.1k, 192 …) to Hz so the config path,
    # STATE_FILE, restore and rate-change detection all use the full value.
    rate="$(normalize_rate "$rate")"
    actual_rate="$rate"
  fi

  # A filter design is part of the saved listening configuration, independent
  # of the power switch.  The panel's ordinary rate buttons are also its DRC
  # enable buttons; after `off`, issuing the same bare rate must therefore
  # re-use the saved design instead of silently selecting the base (`default`)
  # config and overwriting last_arg.  Carry the saved selector across a rate
  # change only when that design actually exists at the requested rate.
  #
  # `design default` and geometry's documented fallback deliberately pass
  # OMDRC_EXPLICIT_DESIGN=1 so an empty selector remains an explicit choice.
  if ! $variant_was_explicit && [ -f "$STATE_FILE" ]; then
    saved_args=$(state_to_args "$(cat "$STATE_FILE" 2>/dev/null || true)")
    # shellcheck disable=SC2086
    set -- $saved_args
    saved_variant="${2:-}"
    if [ -n "$saved_variant" ] && \
       [ -f "$SITE_DIR/configs/$GEOMETRY/brutefir-${actual_rate}${saved_variant}.conf" ]; then
      variant="$saved_variant"
      log_event "event=design_reused geometry=${GEOMETRY} rate=${actual_rate} design=${variant}"
    fi
  fi
else
  usage
  exit 1
fi
if [ "$BACKEND" = "pcm_bridge" ] && [ "$mode" != "off" ] && [ "$mode" != "stop" ] \
   && [ "$actual_rate" != "192000" ]; then
  echo "PCM bridge is fixed at 192000 Hz; use 192000 or resamp, or switch to virtual_oss" >&2
  exit 2
fi

# ── confirm before disabling DRC ─────────────────────────────────────────────
# Every generated BruteFIR config bakes in a fixed 8 dB of attenuation (see
# FIXED_ATTENUATION_DB in scripts/deploy_filter.py) purely to prevent
# clipping; `off` routes MPD straight to the DAC and BruteFIR is not in the
# path at all, so that 8 dB of headroom disappears with it — the exact same
# digital signal plays roughly 8 dB LOUDER the instant this completes.
#
# Only prompt at a real terminal: the web UI shows its own confirmation
# dialog before it ever invokes `drc.sh off`, and a non-interactive caller
# (systemd, cron, another script) has no one to type "yes" and must not hang
# forever waiting for one.  OMDRC_ASSUME_YES lets an operator script bypass
# the prompt deliberately, the same way `off` itself is deliberate.
if [ "$mode" = "off" ] && [ -z "${OMDRC_ASSUME_YES:-}" ] && [ -t 0 ] && [ -t 1 ]; then
  echo "WARNING: turning DRC off removes BruteFIR's fixed 8 dB attenuation." >&2
  echo "         The same digital signal will play about 8 dB LOUDER." >&2
  echo "         Turn your amplifier/preamp volume DOWN first, then confirm." >&2
  printf "Type 'yes' to continue: " >&2
  read -r _drc_off_confirm || _drc_off_confirm=""
  if [ "$_drc_off_confirm" != "yes" ]; then
    echo "aborted: DRC left as-is" >&2
    exit 1
  fi
fi

# ── validate config ──────────────────────────────────────────────────────────
# Before anything is torn down: a bad argument (a typo, `--help`, or a rate the
# active filter set simply does not cover) must not cost the listener the chain
# that is currently playing.  Validated here, the run aborts with the box still
# making sound; validated after stop_brutefir — where this check used to live —
# it left brutefir dead, MPD still pointed at the DRC output, and silence.
# Persist the requested source as intent before any fallible device/config
# work.  In particular, an ordinary rate action means "leave CD input and use
# music"; if validation or startup fails, restore/reconcile must retry music,
# not resurrect the previously saved CD input at 44.1 kHz.  Explicit off and
# transient stop deliberately leave the source choice untouched.
returning_from_capture=false
if [ "$mode" != "off" ] && [ "$mode" != "stop" ]; then
  previous_source="music"
  [ -f "$SOURCE_FILE" ] && previous_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  source_mode="${OMDRC_SOURCE_MODE:-music}"
  valid_source "$source_mode" || source_mode=music
  if is_capture_source "$previous_source" && ! is_capture_source "$source_mode"; then
    returning_from_capture=true
  fi
  printf '%s\n' "$source_mode" > "$SOURCE_FILE"
  chmod 644 "$SOURCE_FILE" 2>/dev/null || true
  log_event "event=source_saved source=${source_mode} reason=transition_intent"

  # A box without the chain binaries is a control box, not a broken one.  This
  # is not an error: report it, leave MPD on the direct DAC, make sure no
  # orphaned virtual_oss is left feeding a loopback nobody reads, and succeed —
  # the rc.d scripts reconcile on every start, and a failure there is what used
  # to print "omdrc_audio reconcile failed" on a box that simply has no
  # brutefir.  Deliberately NOT recorded as power=off: installing the chain
  # later must be enough for the next restore to bring it up.
  #
  # Call the probes directly (not only through the $() below) so they cache the
  # resolved paths into BRUTEFIR_BIN / VIRTUAL_OSS_BIN in THIS shell: a command
  # substitution runs in a subshell, and anything it caches is lost with it, so
  # start_brutefir and the virtual_oss start would fall back to the bare name
  # and the off-PATH resolution this block exists for would never be used.
  brutefir_available || true
  virtual_oss_available || true
  chain_gap="$(chain_missing)"
  if [ -n "$chain_gap" ]; then
    echo "DRC unavailable on this box: $(echo "$chain_gap" | tr ' ' ',') not installed"
    echo "running as a control box — MPD plays straight to the DAC"
    if is_capture_source "$source_mode"; then
      echo "note: the $(source_label "$source_mode") bridge feeds the DRC chain," \
           "so it is unavailable too" >&2
    fi
    if ! $IS_LINUX; then
      echo "stopping FreeBSD bridge: with no brutefir nothing reads its loopback"
      stop_freebsd_backend
    fi
    if ! mpc_select_audible "$DIRECT_OUTPUT" >/dev/null 2>&1; then
      echo "warning: could not switch MPD to the direct DAC output" >&2
    fi
    log_event "event=chain_unavailable missing=$(echo "$chain_gap" | tr ' ' ',')" \
              "result=direct_dac rate=${actual_rate:-} source=${source_mode}"
    exit 0
  fi

  if ! $IS_LINUX && [ ! -e "$DAC_DEV_LINK" ]; then
    echo "required DAC role is missing: $DAC_DEV_LINK" >&2
    echo "run: service omdrc_audio roles" >&2
    exit 1
  fi
  conf_file="$SITE_DIR/configs/$GEOMETRY/brutefir-${actual_rate}${variant}.conf"
  if [ ! -f "$conf_file" ]; then
    echo "config not found: $conf_file" >&2
    exit 1
  fi
fi

# Detect a sample-rate change.  The OKTO DAC stays silent on the first stream
# opened at a new rate (it shows "play" and provides USB feedback but routes no
# audio); a second open at the same rate fixes it.  When the rate changes we
# prime the DAC below so a single drc.sh run no longer has to be issued twice.
prev_rate=""
[ -f "$STATE_FILE" ] && prev_rate=$(state_to_rate "$(cat "$STATE_FILE")")
prime=""
if [ "$mode" != "off" ] && [ "$mode" != "stop" ] && [ "$prev_rate" != "$actual_rate" ]; then
  prime=1
fi

stop_brutefir() {
  if bf_running; then
    echo "stopping brutefir"
    pkill -f "$bf_pattern" 2>/dev/null || true
    # Wait for the process to actually exit so it releases the DAC
    # (the DAC) and the loopback before we restart.  A bare "sleep 1"
    # is not enough when the (USB) DAC is slow to release — that race is
    # what made the new brutefir silently fail to open the device on the
    # first run.  Escalate to SIGKILL after ~5 s.
    local i=0
    while bf_running; do
      if [ "$i" -ge 25 ]; then
        pkill -KILL -f "$bf_pattern" 2>/dev/null || true
        sleep 0.5
        break
      fi
      sleep 0.2
      i=$((i + 1))
    done
  else
    echo "brutefir not running"
  fi
}

# Set by start_brutefir to the number of attempts it took (for the log/stats).
BF_ATTEMPTS=0
start_brutefir() {
  local attempt i
  # brutefir opens the DAC by the name in ~/.config/BruteFIR/brutefir_defaults
  # (/dev/dsp.dac).  If the link is missing the open fails for a reason that has
  # nothing to do with brutefir, so say so before it does.
  if ! $IS_LINUX && [ ! -e "$DAC_DEV_LINK" ]; then
    echo "warning: $DAC_DEV_LINK is missing — is omdrc_audio enabled?" >&2
    echo "         (service omdrc_audio status)" >&2
  fi
  for attempt in 1 2 3; do
    BF_ATTEMPTS="$attempt"
    echo "starting brutefir (attempt $attempt): $conf_file"
    # 9>&- closes the inherited flock lock fd (Linux) in the daemon so it does
    # not hold the lock for its whole lifetime and deadlock the next run; a
    # no-op on FreeBSD, where fd 9 is not the lock.  See the lock block above.
    "${BRUTEFIR_BIN:-brutefir}" "$conf_file" -daemon 9>&- > /tmp/brutefir.out 2>&1 || true
    # brutefir -daemon forks and the parent returns 0 immediately, before
    # the daemon has opened the audio devices.  Poll until the daemon shows
    # up, then confirm it *stays* up — it exits a moment later if it cannot
    # open the DAC / loopback.  This is the verification that was missing.
    i=0
    while [ "$i" -lt 10 ]; do
      sleep 0.3
      if bf_running; then
        break
      fi
      i=$((i + 1))
    done
    if bf_running; then
      sleep 0.5
      if bf_running; then
        # Restore the web panel gain override. The process can precede its CLI
        # listener, so retry the connection instead of assuming a fixed delay.
        local attenuation_file="$ATTENUATION_FILE"
        if [ -r "$attenuation_file" ]; then
          local gain attenuation configured_attenuation output_attenuation cli_try
          gain=$(tr -d "[:space:]" < "$attenuation_file")
          if [[ "$gain" =~ ^-?([2-9]|1[0-2])(\.[0-9])?$ ]]; then
            # Accept negative state written by the short-lived gain-style UI.
            attenuation="${gain#-}"
            # Coefficient attenuation is already active; cfoa supplies only
            # the difference needed to reach the persisted total.
            configured_attenuation=$(awk '/attenuation:[[:space:]]*[-0-9.]+/ {
              value=$2; gsub(/;/, "", value)
              if (!seen || value > maximum) maximum=value; seen=1
            } END { if (seen) printf "%.1f", maximum; else print "0.0" }' "$conf_file")
            output_attenuation=$(awk -v wanted="$attenuation" -v base="$configured_attenuation" 'BEGIN { printf "%.1f", wanted - base }')
            for cli_try in 1 2 3 4 5; do
              if exec 8<>/dev/tcp/127.0.0.1/3000 2>/dev/null; then
                printf 'cfoa "drc_l" "left_out" %s; cfoa "drc_r" "right_out" %s; quit\n' "$output_attenuation" "$output_attenuation" >&8
                exec 8>&- 8<&-
                echo "restored brutefir attenuation: ${attenuation} dB (cfoa ${output_attenuation} dB over configured ${configured_attenuation} dB)"
                break
              fi
              sleep 0.2
            done
          fi
        fi
        echo "brutefir running"
        return 0
      fi
    fi
    echo "brutefir did not stay up; last output:"
    tail -n 5 /tmp/brutefir.out 2>/dev/null | sed 's/^/  /' || true
    pkill -f "$bf_pattern" 2>/dev/null || true
    sleep 1
  done
  return 1
}

# True when two sample rates are the same to within the few-Hz slop of the USB
# feedback reading (e.g. 192000 vs the observed 192004).  Used to tell a genuine
# rate change (needs a PLL relock → cold-open prime) from a same-rate re-open
# (lock retained → no prime).
rates_equal() {
  local d=$(( ${1:-0} - ${2:-0} )); [ "$d" -lt 0 ] && d=$(( -d ))
  [ "$d" -le 60 ]
}

# Best-effort read of the DAC's *currently programmed* rate, to tell whether a
# requested rate crosses crystal families.  FreeBSD: the USB async feedback
# (dev.pcm.<unit>.feedback_rate, the unit behind /dev/dsp.dac) holds the live/last
# rate and persists while idle;
# Linux: the active ALSA hw_params rate.  Prints empty when unknown.
current_dac_rate() {
  if $IS_LINUX; then
    local f first
    for f in /proc/asound/card*/pcm*p/sub*/hw_params; do
      [ -f "$f" ] || continue
      read -r first < "$f" 2>/dev/null || continue
      [ "$first" = "closed" ] && continue
      awk '/^rate:/{print $2; exit}' "$f"; return
    done
  else
    sysctl -n "dev.pcm.$(dac_unit).feedback_rate" 2>/dev/null
  fi
}

# Prime the OKTO across a rate change: open brutefir at $conf_file, let it
# briefly hold the DAC, then tear it down — repeated $1 times.  Each bounce is
# one cold open at the target rate; the real open follows in the main loop, so
# the DAC sees (cycles + 1) opens, which is what gets the freshly-relocked clock
# to start routing audio.  Requires virtual_oss already up
# (brutefir's input).
prime_dac() {
  local n=$1 i w
  for i in $(seq 1 "$n"); do
    echo "priming DAC (rate change) cycle $i/$n at ${actual_rate} Hz"
    "${BRUTEFIR_BIN:-brutefir}" "$conf_file" -daemon 9>&- > /tmp/brutefir.out 2>&1 || true
    w=0; while [ "$w" -lt 15 ]; do bf_running && break; sleep 0.2; w=$((w + 1)); done
    sleep 0.8                       # hold the open so the 44.1k clock settles
    pkill -f "$bf_pattern" 2>/dev/null || true
    while bf_running; do sleep 0.1; done
    sleep 0.3                       # let the DAC release before the next open
  done
}

# Closed-loop check that the DAC is actually streaming at $actual_rate.
# Sets VERIFY_OBSERVED to the observed rate (or "" / "closed").  Returns 0 when
# the observed rate is within DAC_VERIFY_TOL of the target, 1 otherwise.
VERIFY_OBSERVED=""
verify_streaming() {
  VERIFY_OBSERVED=""
  local obs=""
  if $IS_LINUX; then
    # ALSA hw_params reports "closed" when the DAC stream is idle, else its rate.
    local f first
    for f in /proc/asound/card*/pcm*p/sub*/hw_params; do
      [ -f "$f" ] || continue
      read -r first < "$f" 2>/dev/null || continue
      [ "$first" = "closed" ] && continue
      obs=$(awk '/^rate:/{print $2; exit}' "$f")
      [ -n "$obs" ] && break
    done
    [ -z "$obs" ] && obs="closed"
  else
    # FreeBSD: the DAC's USB async feedback tracks the live stream rate.
    obs=$(sysctl -n "dev.pcm.$(dac_unit).feedback_rate" 2>/dev/null || echo "")
  fi
  VERIFY_OBSERVED="$obs"
  case "$obs" in
    ""|closed) return 1 ;;
  esac
  # |observed - target| <= tolerance ?
  local diff=$(( obs - actual_rate ))
  [ "$diff" -lt 0 ] && diff=$(( -diff ))
  [ "$diff" -le "$DAC_VERIFY_TOL" ]
}

# Hold brutefir's silent stream open until the DAC clock locks to the target
# rate, polling every 100 ms up to DAC_WARMUP_SECS.  Returns 0 once locked
# (clock at target), 1 if the cap elapsed without lock, 2 if brutefir died.
# Sets WARM_MS to the time spent (for the log/stats): an unchanged rate locks
# at ~0 ms, a real rate change at ~700–1000 ms.
WARM_MS=0
warm_until_locked() {
  local i=0 max=$(( DAC_WARMUP_SECS * 10 ))
  while :; do
    bf_running || { WARM_MS=$(( i * 100 )); return 2; }
    if verify_streaming; then WARM_MS=$(( i * 100 )); return 0; fi
    [ "$i" -ge "$max" ] && break
    sleep 0.1
    i=$(( i + 1 ))
  done
  WARM_MS=$(( i * 100 ))
  return 1
}

# How many MPD outputs are enabled right now.  0 also when MPD cannot be
# reached at all, which the caller must treat the same as "none": a wedged MPD
# needs the repair attempt just as much as one with genuinely nothing enabled.
mpd_enabled_outputs() {
  local n
  n=$(mpc_bounded outputs 2>/dev/null | grep -c ' is enabled$') || n=0
  printf '%s\n' "${n:-0}"
}

# Postcondition for every teardown: MPD must come out of it with somewhere to
# play.  The teardown disables the DRC outputs BEFORE killing brutefir (see the
# long note above stop_brutefir), so there is a window where MPD has nothing
# enabled at all, and the branch after that window is what closes it by handing
# MPD the direct DAC.  When that branch does not — a timed-out mpc (logged
# output=fail), or a CD bridge that was meant to take the DAC and never started
# (output=cdin) — MPD is left with every output disabled and answers its
# clients with "All audio outputs are disabled".  upmpdcli and qobuzconnect2mpd
# are only MPD clients, so this reads as "both renderers died" when neither was
# touched; the box stays silent until some later run happens to enable an
# output again.  So check the postcondition and repair it.
ensure_mpd_has_output() {
  if [ "$(mpd_enabled_outputs)" -gt 0 ]; then
    return 0
  fi
  # MPD owning no output is the correct end state for exactly one case: the CD
  # bridge has the DAC.  Tested against the RUNNING bridge rather than the
  # intent — "the user last selected CD input" is what made an empty output
  # list look deliberate while alsaloop was not actually up.
  if $IS_LINUX && ${keep_cdin:-false} && pgrep_x "$OMDRC_CDIN_PROCESS"; then
    return 0
  fi
  echo "MPD has no enabled output; re-enabling the direct DAC" >&2
  if mpc_select_audible "$DIRECT_OUTPUT" >/dev/null 2>&1; then
    log_event "event=mpd_output result=repaired output=$DIRECT_OUTPUT"
    return 0
  fi
  log_event "event=mpd_output result=repair_failed output=none"
  echo "warning: MPD still has no enabled output;" \
       "run 'mpc enable only $DIRECT_OUTPUT' to restore sound" >&2
  return 1
}


# Tear the half-built chain down and re-enable the direct DAC so there is always
# a working output (never leave the box silent with virtual_oss orphaned).
rollback_to_direct() {
  echo "rolling back to direct DAC output (off)" >&2
  if ! $IS_LINUX; then
    stop_freebsd_backend
  fi
  mpc_select_audible "$DIRECT_OUTPUT" 2>/dev/null || true
}

# ── stop brutefir ────────────────────────────────────────────────────────────
# Read the DAC's current crystal family *before* tearing the chain down, so the
# prime step below can tell whether the requested rate crosses crystal domains.
prev_rate="$(current_dac_rate)"
log_event "event=run_start mode=${mode} rate=${actual_rate:-} from=${prev_rate:-unknown} variant=${variant:-} warmup=${DAC_WARMUP_SECS} verify_retries=${DAC_VERIFY_RETRIES}"

# Persist user intent before the first teardown.  `stop` is deliberately
# transient (shutdown/device loss) and leaves it untouched; `off` is a user
# decision that must survive even if BruteFIR, MPD, sudo or CUSE teardown fails.
if [ "$mode" = "off" ]; then
  echo "off" > "$POWER_FILE"
  chmod 644 "$POWER_FILE" 2>/dev/null || true
  log_event "event=power_saved mode=off power=off"
fi
# Release MPD from the loopback outputs BEFORE brutefir — the reader on the
# other end of snd-aloop — goes away.  This is the same rule the blocks below
# state for virtual_oss, but on Linux the backend under DRC-native/DRC-resamp
# is brutefir itself, and it used to be killed first.
#
# What that cost: snd-aloop only advances the playback pointer while the
# capture side is open.  Kill brutefir while MPD is mid-write and pcm0p stays
# state=RUNNING with avail=0 forever — the output thread blocks in
# snd_pcm_writei on a buffer nothing will ever drain.  `mpc disable` then waits
# on that thread, so MPD stops answering its client socket entirely: every
# later mpc call (including the `enable only "OKTO-DAC"` that is the whole
# point of `off`) times out, MPD never opens the DAC, and it holds the
# loopback open until it is restarted.  Only a restart clears it — the stuck
# substream does not recover even if a reader comes back.
#
# Disabling here, while brutefir is still draining, lets the write complete and
# the output close cleanly.  Bounded and non-fatal: if MPD is already wedged
# from an earlier brutefir crash there is nothing to save, and the teardown
# must continue regardless.
if $IS_LINUX || pcm_bridge_running; then
  mpc_bounded disable "DRC-native" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-resamp" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-bridge" >/dev/null 2>&1 || true
  # `mpc disable` returns before the output thread has actually closed the
  # device; give it a moment so the loopback is released before the pkill.
  sleep 0.5
fi
if [ "$BACKEND" = "pcm_bridge" ]; then : > "$WATCHDOG_STOP_FILE"; fi
stop_brutefir

# ── off / stop: re-enable direct DAC, stop virtual_oss ───────────────────────
if [ "$mode" = "off" ] || [ "$mode" = "stop" ]; then
  # Record the off INTENT first, before touching a single device.  `off` is a
  # user decision, and the teardown below talks to MPD, sudo and a cuse device
  # — any of which can fail or wedge.  Recording last after the teardown meant
  # one failed `mpc` (a wedged MPD is exactly what a virtual_oss teardown can
  # produce) aborted the run under `set -e` with the intent unrecorded, and the
  # next boot's `restore` happily brought DRC back up.  Same rule the rate path
  # already applies to last_arg: the file records what was *asked for*.
  # `stop` is a transient teardown (service shutdown / USB unplug) and leaves
  # last_power untouched, so a running system that simply reboots is restored
  # rather than left off.  STATE_FILE (the rate) is never touched here.
  # Release MPD from the DRC outputs BEFORE the backend under them disappears.
  # brutefir is already down at this point, but MPD may still hold /dev/dsp.play
  # open through DRC-native/DRC-resamp; pulling virtual_oss out from under an
  # open output is what wedges MPD (and then the "enable only" below hangs).
  # This mirrors what the chain-rebuild path does a few lines further down.
  mpc_bounded disable "DRC-native" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-resamp" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-bridge" >/dev/null 2>&1 || true
  sleep 0.5
  # Does the disc survive "no DRC"?  On FreeBSD it always has: the bridge is
  # restarted at the bottom of this block and re-picks /dev/dsp.dac once
  # virtual_oss is gone, so turning the correction off leaves the CD playing
  # uncorrected rather than stopping it.  Linux now does the same, and the
  # saved source is what says whether to: `off` deliberately leaves it
  # untouched, so it still reads cdin here.
  #
  # `stop` is excluded on purpose.  It is the transient teardown (service
  # shutdown, USB unplug), and a bridge left holding the DAC across it is a
  # device that never gets handed back.
  #
  # The one thing NOT copied from FreeBSD is sharing the DAC with MPD.  There
  # the daemon can, because it releases the output after a run of digital
  # silence; alsaloop is a third-party binary and this supervisor never sees a
  # sample, so it has no silence to gate on, and the DAC is single-open.  MPD
  # therefore stays released — the same exclusivity the CD input already has on
  # the loopback, undone by selecting any rate, which means music.
  off_source="music"
  [ -f "$SOURCE_FILE" ] && off_source=$(cat "$SOURCE_FILE" 2>/dev/null || echo music)
  valid_source "$off_source" || off_source=music
  keep_cdin=false
  if $IS_LINUX && [ "$mode" = "off" ] && is_capture_source "$off_source"; then
    keep_cdin=true
  fi
  if $IS_LINUX; then
    stop_cdin_linux || true
  else
    release_cdin_or_restore_mpd
  fi
  # Now tear the chain down so the DAC is free before the direct output opens
  # it (the DAC is single-open: vchans off / bit-perfect).
  if ! $IS_LINUX; then
    echo "stopping FreeBSD bridge"
    stop_freebsd_backend
  fi
  # Enable ONLY the direct DAC output — this disables every other output.
  # NB: mpc has no "disable all" keyword (it errors "all: no such output");
  # "enable only <name>" is the correct idiom: it enables the named output
  # and disables all others atomically.  A failure here is reported, not fatal:
  # the DRC chain is already down and the state is already recorded, so aborting
  # would only hide the problem.
  if $keep_cdin; then
    # Deliberately not "enable only OKTO-DAC": the DAC is about to be the CD
    # bridge's, and handing it to MPD first is the EBUSY that would make this
    # look like the bridge failing to start.
    log_event "event=run_result mode=${mode} result=stopped source=${off_source} output=cdin"
    echo "The $(source_label "$off_source") keeps playing, straight to the DAC (no room correction)"
  elif mpc_select_audible "$DIRECT_OUTPUT"; then
    log_event "event=run_result mode=${mode} result=stopped output=$DIRECT_OUTPUT"
  else
    log_event "event=run_result mode=${mode} result=stopped output=fail"
    echo "warning: could not switch MPD to the direct DAC output" >&2
  fi
  # The loopback is gone with virtual_oss, so the bridge has to be moved to
  # the DAC — the same move `mpc enable only "OKTO-DAC"` just made for MPD.
  # On Linux restart_cdin reads these two: the source this run is honouring,
  # and the permission to start a bridge that is currently stopped (it was
  # stopped a few lines up so it would let go of the loopback).
  if $keep_cdin; then
    source_mode="$off_source"
    export OMDRC_START_CDIN=1
  fi
  restart_cdin
  # Last: the bridge above is the one legitimate reason for MPD to end this
  # run with no output, so the check has to come after it has started (or
  # failed to).  Non-fatal — it reports and repairs, it does not abort a
  # teardown that has already done its job.
  ensure_mpd_has_output || true
  echo "DRC stopped"
  exit 0
fi

# ── free the audio devices before rebuilding the chain ───────────────────────
# brutefir opens the DAC (/dev/dsp.dac, single-open); MPD's direct output holds it
# while playing, and the DRC outputs hold /dev/dsp.play.  Disable all MPD
# outputs now so brutefir is guaranteed a free DAC and virtual_oss a free
# loopback — then re-enable the right one once the chain is confirmed up.
# Disabling first also forces the later "enable only" to genuinely reopen the
# output instead of being a no-op on an already-enabled (but stale) output.
# stdout silenced: each "mpc disable" echoes the full output list, which is
# just noise here — the post-start "enable only" below prints the final state.
mpc_bounded disable "$DIRECT_OUTPUT" >/dev/null 2>&1 || true
mpc_bounded disable "DRC-native" >/dev/null 2>&1 || true
mpc_bounded disable "DRC-resamp" >/dev/null 2>&1 || true
mpc_bounded disable "DRC-bridge" >/dev/null 2>&1 || true
# "mpc disable" returns before MPD's player thread has actually closed the
# device; give it a moment so MPD releases /dev/dsp.play (and the DAC) before
# we tear down virtual_oss underneath it.  Yanking the backend out from under
# an open MPD output is what produced "exception: Failed to open audio output"
# and forced a second run.
sleep 0.5
if $IS_LINUX; then
  stop_cdin_linux || true
else
  release_cdin_or_restore_mpd
fi

# ── restart virtual_oss at the required sample rate ──────────────────────────
if ! $IS_LINUX; then
  echo "stopping FreeBSD bridge"
  stop_freebsd_backend
  if [ "$BACKEND" = "pcm_bridge" ]; then
    echo "starting PCM bridge at 192000 Hz for $PCM_BRIDGE_USER"
    _sudo "$PCM_BRIDGE_BIN" --rate 192000 --user "$PCM_BRIDGE_USER" \
      --capacity-ms 200 --play dsp.play --capture dsp.loop \
      > /tmp/omdrc-pcm-bridge.out 2>&1 &
  else
    echo "starting virtual_oss at ${actual_rate} Hz"
    # shellcheck disable=SC2086
    _sudo "${VIRTUAL_OSS_BIN:-virtual_oss}" -D "$VIRTUAL_OSS_PID" -r "$actual_rate" $VIRTUAL_OSS_ARGS &
  fi
  # BruteFIR opens /dev/dsp.loop immediately, so wait for both CUSE nodes.
  _vo=0
  while [ "$_vo" -lt 25 ]; do
    if [ -e /dev/dsp.play ] && [ -e /dev/dsp.loop ] && \
       { if [ "$BACKEND" = "pcm_bridge" ]; then
           pcm_bridge_running
         else
           pgrep -q -x virtual_oss 2>/dev/null
         fi; }; then
      break
    fi
    sleep 0.2
    _vo=$((_vo + 1))
  done
  if [ "$_vo" -eq 25 ] && [ "$BACKEND" = "pcm_bridge" ]; then
    echo "ERROR: $BACKEND did not create its OSS nodes" >&2
    rollback_to_direct
    exit 1
  fi
fi

# ── prime the DAC on any rate CHANGE ─────────────────────────────────────────
# The OKTO cold-opens *silent* after the clock PLL relocks for a new rate, then
# starts routing only after several open/close cycles.  This was first seen
# across crystal families (44.1k<->48k, e.g. idle→44.1k, 44.1k→resamp) but it
# also happens WITHIN a family (observed: 48k→192k silent), so the trigger is a
# rate *change* of any kind, not just a crystal switch.  Safe rule: prime on any
# change; skip only a confirmed same-rate re-open (off→on at the same rate keeps
# its lock).  The current rate is read from dev.pcm.<unit>.feedback_rate; when it is
# unknown (fresh boot / unreadable) we prime, since that is the coldest open.
do_prime=true
if [ -n "${prev_rate:-}" ] && [ "$prev_rate" != "0" ] && [ "$prev_rate" != "closed" ] \
   && rates_equal "$prev_rate" "$actual_rate"; then
  do_prime=false   # same rate as currently programmed → lock retained, no relock
fi
if $do_prime && [ "${DAC_PRIME_CYCLES:-0}" -gt 0 ]; then
  log_event "event=prime rate=${actual_rate} from=${prev_rate:-unknown} cycles=${DAC_PRIME_CYCLES}"
  prime_dac "$DAC_PRIME_CYCLES"
fi

# ── start brutefir, warm the DAC, and verify it streams (with retry) ─────────
# Flow per attempt: start brutefir → adaptive warm-up (hold the silent stream
# until the clock locks) → post-lock dwell.  A *verify* failure (clock never
# reached the target) is what the outer retry is for, up to DAC_VERIFY_RETRIES
# extra times.  A *hard start* failure is NOT outer-retried — start_brutefir
# already retries 3× internally for the "DAC slow to release" race, and testing
# showed outer-retrying a busy device just wastes ~30 s before the inevitable
# rollback.  brutefir feeds the DAC zeros from the moment it starts, so the
# warm-up replaces the old close/reopen "prime" (which cold-reopened the DAC and
# could need priming all over again).  See OKTO-DAC8-silent-first-open.md.
chain_ok=""
total_attempts=$(( DAC_VERIFY_RETRIES + 1 ))
vattempt=0
while [ "$vattempt" -lt "$total_attempts" ]; do
  vattempt=$(( vattempt + 1 ))

  if ! start_brutefir; then
    log_event "event=bf_start attempt=$vattempt bf_attempts=${BF_ATTEMPTS} result=fail"
    echo "brutefir failed to start (see /tmp/brutefir.out)" >&2
    break   # hard start failure: already retried internally — go to rollback
  fi
  log_event "event=bf_start attempt=$vattempt bf_attempts=${BF_ATTEMPTS} result=ok"

  echo "warming up DAC at ${actual_rate} Hz (silent stream, up to ${DAC_WARMUP_SECS}s)"
  # `warm_until_locked; warm_rc=$?` would be killed by `set -e` the moment the
  # function returns non-zero — i.e. on exactly the two outcomes the branches
  # below exist to handle (2 = brutefir died, 1 = clock never locked).  The run
  # then aborted silently: no verify event, no retry, no rollback, no state
  # written, and the box was left with brutefir up and every MPD output still
  # disabled (silence).  `|| warm_rc=$?` keeps the status without tripping -e.
  warm_rc=0
  warm_until_locked || warm_rc=$?
  if [ "$warm_rc" -eq 2 ]; then
    log_event "event=warmup attempt=$vattempt result=died warm_ms=${WARM_MS}"
    echo "brutefir exited during warm-up (attempt $vattempt/$total_attempts)" >&2
  elif [ "$warm_rc" -eq 0 ]; then
    log_event "event=verify attempt=$vattempt result=ok observed=${VERIFY_OBSERVED} want=${actual_rate} warm_ms=${WARM_MS}"
    echo "DAC clock locked at ${VERIFY_OBSERVED} Hz after ${WARM_MS}ms"
    # Post-lock dwell: locked clock != audio routed yet (device quirk).
    [ "${DAC_SETTLE_SECS:-0}" != "0" ] && sleep "$DAC_SETTLE_SECS"
    if bf_running; then
      chain_ok=1
      break
    fi
    bf_reason=$(bf_death_reason)
    log_event "event=settle attempt=$vattempt result=died reason=${bf_reason}"
    echo "brutefir exited during post-lock dwell (attempt $vattempt/$total_attempts): ${bf_reason}" >&2
    tail -n 3 /tmp/brutefir.out 2>/dev/null | sed 's/^/  /' >&2 || true
  else
    log_event "event=verify attempt=$vattempt result=fail observed=${VERIFY_OBSERVED} want=${actual_rate} warm_ms=${WARM_MS}"
    echo "clock did not lock: DAC at '${VERIFY_OBSERVED}', wanted ${actual_rate} Hz (attempt $vattempt/$total_attempts)" >&2
  fi

  # Verify/warm-up failed — tear brutefir down and (if attempts remain) retry.
  stop_brutefir
  [ "$vattempt" -lt "$total_attempts" ] && sleep 1
done

if [ -z "$chain_ok" ]; then
  echo "ERROR: chain did not come up after ${total_attempts} attempts (see /tmp/brutefir.out)" >&2
  rollback_to_direct
  log_event "event=run_result mode=${mode} rate=${actual_rate} result=rolled_back attempts=${vattempt} bf_attempts=${BF_ATTEMPTS} switch_from=${OMDRC_SWITCH_FROM:-} switch_to=${OMDRC_SWITCH_TO:-}"
  # last_arg is left unchanged on purpose: it records the *desired* state, so the
  # next trigger (devd ATTACH / drc.sh restore) retries this config rather than
  # silently staying off after a transient failure.
  exit 1
fi

# ── enable the matching MPD output ───────────────────────────────────────────
if [ "$BACKEND" = "pcm_bridge" ]; then
  mpd_output="DRC-bridge"
elif [ "$mode" = "resamp" ]; then
  mpd_output="DRC-resamp"
else
  mpd_output="DRC-native"
fi
# CD input is an exclusive source on both platforms. Linux enforces this at the
# ALSA loopback itself; FreeBSD's virtual_oss would otherwise mix CD and MPD,
# so enforce the same policy by gating MPD's audible outputs. The Spectrum FIFO
# remains independently controlled by the visible analyzer card.
if is_capture_source "${source_mode:-music}"; then
  mpc_bounded disable "$DIRECT_OUTPUT" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-native" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-resamp" >/dev/null 2>&1 || true
  mpc_bounded disable "DRC-bridge" >/dev/null 2>&1 || true
  mpd_output="none ($(source_label "$source_mode") owns the loopback)"
  mpd_result="cdin"
  log_event "event=mpd_output result=released reason=cdin_exclusive source=${source_mode}"
# Enable ONLY the selected DRC output (disables the direct + the other DRC
# output), leaving the analyzer FIFO under its listener's control.
elif mpc_select_audible "$mpd_output"; then
  mpd_result="$mpd_output"
  refresh_qconnect_after_capture
else
  mpd_result="pending"
  echo "warning: DRC is healthy but MPD output selection is pending" >&2
  log_event "event=mpd_output result=pending output=${mpd_output}"
fi

# ── record state ─────────────────────────────────────────────────────────────
state_args="${rate}${variant:+ ${variant}}"
echo "$state_args" > "$STATE_FILE"
chmod 644 "$STATE_FILE" 2>/dev/null || true
# Remember the last successfully activated design for this geometry.
design_history_file="$STATE_DIR/last_design.$GEOMETRY"
printf "%s\n" "${variant:-default}" > "$design_history_file"
chmod 644 "$design_history_file" 2>/dev/null || true
# DRC is now running — record the on state alongside the rate so `restore`
# brings it back (the off path above writes "off" here instead).
echo "on" > "$POWER_FILE"
chmod 644 "$POWER_FILE" 2>/dev/null || true

# Last, and only now: the chain is verified up, so /dev/dsp.play exists and is
# at the new rate.  Restarting the bridge any earlier would have it re-pick
# while virtual_oss was still being replaced, and land back on the DAC that
# brutefir is about to open.
restart_cdin

if [ "$BACKEND" = "pcm_bridge" ]; then
  rm -f "$WATCHDOG_STOP_FILE"
  bridge_pid=$(pcm_bridge_pids | head -n 1)
  if [ -n "$bridge_pid" ]; then
    log_event "event=bridge_watchdog_start watch_pid=$bridge_pid"
    if command -v daemon >/dev/null 2>&1; then
      daemon -cf -o /tmp/omdrc-pcm-bridge-watchdog.out \
        "$0" bridge-watchdog "$bridge_pid"
    else
      nohup "$0" bridge-watchdog "$bridge_pid" </dev/null \
        > /tmp/omdrc-pcm-bridge-watchdog.out 2>&1 &
    fi
  fi
fi

log_event "event=run_result mode=${mode} rate=${actual_rate} source=${source_mode} result=active attempts=${vattempt} bf_attempts=${BF_ATTEMPTS} warm_ms=${WARM_MS} observed=${VERIFY_OBSERVED} output=${mpd_result} switch_from=${OMDRC_SWITCH_FROM:-} switch_to=${OMDRC_SWITCH_TO:-}"
echo "DRC active: $(state_label "$state_args") (MPD output: ${mpd_output})"

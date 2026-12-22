#!/bin/sh
# install-filters.sh -- bring this box's room filters up to date.
#
# Pulls the room repository named in host.cmake, verifies every filter bundle,
# installs only the BruteFIR configs and coefficients (CMake component
# `filters`) and, when a design is named, selects it. The engine, the control
# panel, commands.conf and the services are left alone.
set -eu

usage() {
  cat <<'EOF'
usage: scripts/install-filters.sh [options] [@design]

  @design            select this design after installing (omit: install only)
  --geometry NAME    geometry to install; needed only when the design name
                     exists in several, or the geometry is not in host.cmake
  --no-pull          use the room repository as it is
  --list             pull, list the published designs and stop
  -h, --help         this text

With DESTDIR set, files are staged there without sudo and nothing is selected.
EOF
}
die() { printf 'install-filters: %s\n' "$*" >&2; exit 1; }
say() { printf '\n== %s\n' "$*"; }

design= geometry= pull=1 list=0
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --geometry) [ $# -ge 2 ] || die "--geometry needs a name"; geometry=$2; shift ;;
    --no-pull) pull=0 ;;
    --list) list=1 ;;
    -*) usage >&2; die "unknown option: $1" ;;
    *) [ -z "$design" ] || die "only one design can be selected"
       design=${1#@} ;;
  esac
  shift
done
case "$design$geometry" in *[!A-Za-z0-9._+-]*) die "invalid design or geometry name" ;; esac

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
[ "$(id -u)" -ne 0 ] || die "run as the normal user; sudo is used only for the install"
[ -f host.cmake ] || die "no host.cmake in $root (see host.cmake.sample)"

tmp=$(mktemp -d "${TMPDIR:-/tmp}/install-filters.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
trap 'exit 130' INT TERM

# Let CMake itself read host.cmake: its values may use variables and $ENV{}.
cat > "$tmp/read.cmake" <<'EOF'
include("${HOST}")
foreach(v GEOMETRY GEOMETRIES OMDRC_SITE_DATA_DIRS CMAKE_INSTALL_PREFIX AUDIO_USER)
  file(APPEND "${OUT}" "${v}=${${v}}\n")
endforeach()
EOF
cmake "-DHOST=$root/host.cmake" "-DOUT=$tmp/values" -P "$tmp/read.cmake"
value() { sed -n "s/^$1=//p" "$tmp/values"; }
host_default=$(value GEOMETRY)
host_extra=$(value GEOMETRIES)
prefix=$(value CMAKE_INSTALL_PREFIX); prefix=${prefix:-/usr/local}
audio_user=$(value AUDIO_USER)
value OMDRC_SITE_DATA_DIRS | tr ';' '\n' > "$tmp/dirs"
[ -s "$tmp/dirs" ] && [ -n "$(cat "$tmp/dirs")" ] || printf '%s\n' "$root" > "$tmp/dirs"

say "Room repository"
while IFS= read -r dir; do
  [ -n "$dir" ] || continue
  [ -d "$dir" ] || die "OMDRC_SITE_DATA_DIRS names a missing directory: $dir"
  [ "$(cd "$dir" && pwd)" != "$root" ] || continue
  if [ "$pull" = 1 ] && git -C "$dir" rev-parse --git-dir >/dev/null 2>&1; then
    [ -z "$(git -C "$dir" status --porcelain --untracked-files=no)" ] \
      || die "$dir has uncommitted changes; commit them, or use --no-pull"
    git -C "$dir" pull --ff-only </dev/null   # stdin is the directory list
  fi
  echo "$dir: $(git -C "$dir" log -1 --format='%h %s' 2>/dev/null || echo 'not a Git checkout')"
done < "$tmp/dirs"

# First directory defining a geometry wins, as in cmake/core-drc.cmake.
site_of() {
  while IFS= read -r dir; do
    [ -d "$dir/configs/$1" ] && { printf '%s\n' "$dir"; return 0; }
  done < "$tmp/dirs"
  return 1
}
published() {   # "geometry design" pairs, shadowed geometries left out
  while IFS= read -r dir; do
    for manifest in "$dir"/filters/*/provenance/*.json; do
      [ -f "$manifest" ] || continue
      case "$manifest" in *.source.json) continue ;; esac
      geo=${manifest%/provenance/*}; geo=${geo##*/}
      [ "$(site_of "$geo")" = "$dir" ] || continue
      name=${manifest##*/}; printf '%s %s\n' "$geo" "${name%.json}"
    done
  done < "$tmp/dirs"
}
published > "$tmp/published"

show_published() { sed 's/^\([^ ]*\) /  \1  @/; s/@default$/default/' "$tmp/published"; }
if [ "$list" = 1 ]; then
  say "Published designs"; show_published; exit 0
fi

if [ -n "$design" ]; then
  matches=$(awk -v d="$design" -v g="$geometry" '$2==d && (g=="" || $1==g) {print $1}' "$tmp/published")
  case "$(printf '%s\n' "$matches" | grep -c .)" in
    0) show_published >&2; die "design @$design is not published; see the list above" ;;
    1) geometry=$matches ;;
    *) die "@$design exists in: $(echo $matches); add --geometry" ;;
  esac
fi
[ -z "$geometry" ] || site_of "$geometry" >/dev/null || die "no configs/$geometry in the room repository"

geometries=$host_extra
case ";$host_default;$host_extra;" in
  *";$geometry;"*) missing= ;;
  *) missing=$geometry; geometries="${host_extra:+$host_extra;}$geometry" ;;
esac
[ -n "$geometry" ] || missing=

say "Verify and configure"
# A fresh build directory every time: -C never overrides a cached entry, so a
# reused one would ignore later edits to host.cmake. -D first, for that reason.
if ! cmake "-DGEOMETRIES=$geometries" -C host.cmake -S . -B "$tmp/build" > "$tmp/configure.log" 2>&1; then
  tail -n 40 "$tmp/configure.log" >&2; die "configuration or bundle verification failed; nothing installed"
fi
grep -E 'PASS|has no configs|no provenance' "$tmp/configure.log" || true

say "Install"
if [ -n "${DESTDIR:-}" ]; then
  DESTDIR=$DESTDIR cmake --install "$tmp/build" --component filters > "$tmp/install.log"
else
  sudo cmake --install "$tmp/build" --component filters > "$tmp/install.log"
fi
echo "$(grep -c -- '-- Installing:' "$tmp/install.log" || true) new or changed, $(grep -c -- '-- Up-to-date:' "$tmp/install.log" || true) already current"

etc="${DESTDIR:-}$prefix/etc/open-media-drc"
for geo in $(printf '%s;%s\n' "$host_default" "$geometries" | tr ';' ' '); do
  [ "$geo" != flat ] || continue
  site=$(site_of "$geo") || continue
  for raw in "$site/filters/$geo"/*/*.raw "$site/filters/$geo"/*/@*/*.raw; do
    [ -f "$raw" ] || continue
    cmp -s "$raw" "$etc/filters/$geo/${raw#"$site/filters/$geo/"}" \
      || die "installed coefficients differ from $raw"
  done
  echo "$geo: installed coefficients match the repository"
done

if [ -n "$missing" ]; then
  echo "NOTE: '$missing' is not in host.cmake. Add it to GEOMETRIES there, or later updates will skip it."
fi
if [ -n "${DESTDIR:-}" ]; then
  echo "Staged under $DESTDIR; nothing selected."; exit 0
fi
omdrc=${OMDRC:-$prefix/bin/omdrc}
if [ -z "$design" ]; then
  say "Installed. To select a design:"
  show_published
  echo "  $omdrc geometry <geometry> && $omdrc design @<design>"
  exit 0
fi

say "Select $geometry @$design"
if [ -n "$audio_user" ] && [ "$(id -un)" != "$audio_user" ]; then
  die "installed, but not selected: run as $audio_user: $omdrc geometry $geometry && $omdrc design @$design"
fi
selector=@$design; [ "$design" != default ] || selector=default
[ "$("$omdrc" geometry)" = "$geometry" ] || "$omdrc" geometry "$geometry"
"$omdrc" design "$selector"
[ "$("$omdrc" design)" = "$selector" ] || die "$omdrc reports design '$("$omdrc" design)', expected $selector"
echo "Active: $geometry $selector"

#!/bin/sh
# One-time library maintenance, in batches of album ids, run inside the beets pod.
#
#   library-maintenance.sh batch FROM TO [STEP...]   album ids FROM..TO, inclusive
#   library-maintenance.sh verify                    whole-library checks, read-only
#   library-maintenance.sh status                    which batches and steps are done
#
# Steps, in this order when none is named:
#   tags    beet mbsync, then lastgenre (trims the genres mbsync brought), then write
#   art     beet fetchart for albums with no cover
#   gain    beet replaygain for tracks with none, on $GAIN_THREADS threads
#   lyrics  beet lyrics for tracks with none
#   bad     beet bad: decode every file; read-only, the findings are in the log
#
# Each step leaves a marker when it finishes, so a batch can be rerun or resumed and
# only the unfinished steps run. Logs and markers are under $MAINT_DIR. The library
# database is copied before a batch's first writing step; the newest three copies are
# kept. A copy restores the database only: files already rewritten or renamed stay so.
#
# Never `beet lastgenre -f`: with its Last.fm lookup failing, force removes every genre.
#
# Install and run (e.g. where the pod is beets-0 in namespace beets):
#   kubectl -n beets exec -i beets-0 -- sh -c 'cat > /config/maint.sh && chmod +x /config/maint.sh' < scripts/library-maintenance.sh
#   kubectl -n beets exec beets-0 -- sh -c 'nohup /config/maint.sh batch 1 100 >/dev/null 2>&1 &'
#   kubectl -n beets exec beets-0 -- /config/maint.sh status
set -u

BEET=${BEET:-beet}
MAINT_DIR=${MAINT_DIR:-/config/maint}
LIBRARY=${LIBRARY:-/config/musiclibrary.blb}
AGENT=${AGENT:-http://127.0.0.1:8338}
# A media server's scheduled scan must not read files while they are rewritten (e.g. a
# daily scan at 07:00 UTC that takes 40 minutes). No writing step starts inside this
# UTC window, HHMM-HHMM; a step already running is not interrupted. Empty disables it.
QUIET_UTC=${QUIET_UTC-0630-0800}
# beets' default is one analysis per core of the node; a few leave room for the rest.
GAIN_THREADS=${GAIN_THREADS:-4}

mkdir -p "$MAINT_DIR"

say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

in_quiet_window() {
  [ -n "$QUIET_UTC" ] || return 1
  now=$(date -u +%H%M); start=${QUIET_UTC%-*}; end=${QUIET_UTC#*-}
  [ "$now" -ge "$start" ] && [ "$now" -lt "$end" ]
}

agent_busy() {
  # The Hermes agent in this pod: true while it is running an import.
  curl -fs -m 5 "$AGENT/healthz" 2>/dev/null | grep -q '"worker_busy": *true'
}

wait_until_clear() {
  while in_quiet_window; do say "inside the quiet window $QUIET_UTC UTC, waiting"; sleep 300; done
  while agent_busy; do say "the agent is importing, waiting"; sleep 60; done
}

backup() {
  copy="$MAINT_DIR/library-before-$1.blb"
  [ -e "$copy" ] && return 0
  cp "$LIBRARY" "$copy" || { say "could not copy the library database"; return 1; }
  say "library database copied to $copy"
  # Keep the newest three copies.
  ls -1t "$MAINT_DIR"/library-before-*.blb 2>/dev/null | tail -n +4 | while read -r old; do rm -f "$old"; done
}

# step_<name> FROM TO: the beet commands of one step. Albums are chosen by `id`, their
# tracks by `album_id`.
step_tags() {
  $BEET mbsync "id:$1..$2" && $BEET lastgenre "id:$1..$2" && $BEET write "album_id:$1..$2"
}
step_art() { $BEET fetchart "id:$1..$2"; }
step_lyrics() { $BEET lyrics "album_id:$1..$2"; }
step_gain() { $BEET replaygain -a -t "$GAIN_THREADS" "id:$1..$2"; }
step_bad() { $BEET bad "album_id:$1..$2"; }

run_step() {
  step=$1; from=$2; to=$3; tag="$from-$to"
  marker="$MAINT_DIR/$tag.$step.done"; log="$MAINT_DIR/$tag.$step.log"
  if [ -e "$marker" ]; then say "$tag $step: already done"; return 0; fi
  if [ "$step" != bad ]; then
    wait_until_clear
    backup "$tag" || return 1
  fi
  say "$tag $step: started, log $log"
  if "step_$step" "$from" "$to" > "$log" 2>&1; then
    touch "$marker"
    say "$tag $step: finished, $(grep -ci 'error' "$log") log lines mention an error"
  else
    say "$tag $step: FAILED, see $log"
    return 1
  fi
}

cmd_batch() {
  [ $# -ge 2 ] || { echo "usage: $0 batch FROM TO [STEP...]" >&2; exit 2; }
  from=$1; to=$2; shift 2
  [ $# -gt 0 ] || set -- tags art gain lyrics bad
  for step in "$@"; do
    case $step in tags | art | lyrics | bad | gain) ;; *) echo "unknown step: $step" >&2; exit 2 ;; esac
  done
  # One run at a time: two would fight over the library database.
  exec 9> "$MAINT_DIR/lock"
  flock -n 9 || { echo "another maintenance run is active" >&2; exit 1; }
  # Usage mistakes above reach the terminal; progress goes to the run log.
  exec >> "$MAINT_DIR/run.log" 2>&1
  for step in "$@"; do
    run_step "$step" "$from" "$to" || exit 1
  done
  say "$from-$to: all requested steps done"
}

cmd_verify() {
  log="$MAINT_DIR/verify-$(date -u +%Y%m%dT%H%M).log"
  {
    echo "== duplicates (same release twice; should be empty)"; $BEET duplicates -a -c
    echo "== unimported (audio under the library the database does not know)"; $BEET unimported
    echo "== missing (tracks per album; stored totals, so some are not real)"; $BEET missing -c
    echo "== albums with no cover"; $BEET ls -a -f '$artpath | $albumartist - $album' | grep '^ |'
    echo "== genres per album (count of albums)"
    $BEET ls -a -f '$genres' | awk -F'; ' '{print NF}' | sort -n | uniq -c
  } > "$log" 2>&1
  cat "$log"
}

cmd_status() {
  ls -1 "$MAINT_DIR" 2>/dev/null | sed -n 's/^\([0-9]*-[0-9]*\)\.\([a-z]*\)\.done$/\1 \2/p' |
    sort -t- -k1,1n | awk '{done[$1] = done[$1] " " $2} END {for (b in done) print b ":" done[b]}' |
    sort -t- -k1,1n
}

mode=${1:-}
[ $# -gt 0 ] && shift
case $mode in
  batch) cmd_batch "$@" ;;
  verify) cmd_verify ;;
  status) cmd_status ;;
  *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac

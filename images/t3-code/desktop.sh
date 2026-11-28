#!/bin/sh
# desktop: helpers for the Cua desktop that runs beside T3 Code (service `desktop` of im28-t3-code).
#
# The desktop is an Ubuntu 24.04 XFCE desktop with Chromium. It shares this container's network, so
# its control port is 127.0.0.1:3211 here and is reachable from nowhere else. Agents drive it with the
# `desktop` MCP server (cua mcp) or `cua` commands. People watch it and take over through a viewer
# link opened in the T3 app's browser panel, which reaches this container's localhost.
#
#   desktop status            is it up, its memory use, the browser windows that are open
#   desktop link [--ttl 2h] [--view-only]
#                             print a viewer link (default 2 hours, at most 24h)
#   desktop shot FILE         save a screenshot (PNG) to FILE
#   desktop open [URL] [--profile NAME]
#                             open a Chromium window on a saved browser profile (default: main) that
#                             no agent session owns, for a person to sign in to a site through the
#                             viewer. Close it afterwards: the agents' browser cannot use the
#                             profile while this window has it open.
#   desktop close-browsers    close every Chromium window to free memory (saved sign-ins stay)
#   desktop mcp               the stdio MCP server Claude Code starts (`claude mcp add --scope user
#                             desktop -- desktop mcp`): cua's computer tools, aimed at this desktop,
#                             plus call_tool/list_tools for the browser tools inside it
#
# Every command registers the desktop with `cua` first (`cua spaces add`, once per home folder),
# using CUA_ENV_TOKEN from the app. After that `cua sb ... desktop` works too.
set -eu

ADDR=127.0.0.1:3211
NAME=desktop

die() {
  echo "desktop: $*" >&2
  exit 1
}

usage() { sed -n '/^#   desktop/,/^#$/p' "$0" | sed 's/^# \{0,1\}//'; }

ensure() {
  curl -fsS -o /dev/null --max-time 3 "http://$ADDR/viewer/" 2>/dev/null ||
    die "the desktop is not answering on $ADDR. It starts with the T3 Code app; if the app was just started, wait 10 seconds. Otherwise tell the user."
  cua sb info "$NAME" >/dev/null 2>&1 && return 0
  [ -n "${CUA_ENV_TOKEN:-}" ] || die "CUA_ENV_TOKEN is not set, so the desktop cannot be registered."
  cua spaces add "$ADDR" --name "$NAME" >/dev/null ||
    die "could not register the desktop with cua (cua spaces add $ADDR)."
}

# Runs a shell line in the desktop as its user (cua).
in_desktop() { cua sb exec "$NAME" "$1"; }

status() {
  ensure
  in_desktop '
    used=$(cat /sys/fs/cgroup/memory.current 2>/dev/null || echo 0)
    max=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo max)
    [ "$max" = max ] && limit="no limit" || limit="$((max / 1048576)) MiB"
    echo "desktop: running, $((used / 1048576)) MiB used of $limit"
    wins=$(DISPLAY=:1 xdotool search --onlyvisible --class chromium 2>/dev/null | wc -l)
    echo "chromium: ${wins:-0} window(s) open"
    DISPLAY=:1 xdotool search --onlyvisible --class chromium getwindowname %@ 2>/dev/null | sed "s/^/  - /" || true
  '
}

link() {
  ttl=2h
  extra=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --ttl) [ $# -ge 2 ] || die "--ttl needs a value, e.g. 30m"; ttl="$2"; shift 2 ;;
      --ttl=*) ttl="${1#--ttl=}"; shift ;;
      --view-only) extra="--view-only"; shift ;;
      *) die "unknown option for link: $1" ;;
    esac
  done
  ensure
  # shellcheck disable=SC2086
  out=$(cua sb view "$NAME" --no-open --ttl "$ttl" $extra 2>&1) || die "$out"
  url=$(printf '%s\n' "$out" | grep -o 'http://[^ ]*' | head -n 1)
  [ -n "$url" ] || die "cua printed no link: $out"
  # localhost, not 127.0.0.1: the T3 browser panel treats both as this container, and localhost is
  # what people recognise.
  printf '%s\n' "$url" | sed 's#^http://127\.0\.0\.1:#http://localhost:#'
}

shot() {
  [ $# -eq 1 ] || die "usage: desktop shot FILE"
  ensure
  cua sb screenshot "$NAME" -o "$1" >/dev/null
  echo "$1"
}

open_browser() {
  url="about:blank"
  profile=main
  while [ $# -gt 0 ]; do
    case "$1" in
      --profile) [ $# -ge 2 ] || die "--profile needs a name"; profile="$2"; shift 2 ;;
      --profile=*) profile="${1#--profile=}"; shift ;;
      -*) die "unknown option for open: $1" ;;
      *) url="$1"; shift ;;
    esac
  done
  case "$profile" in *[!A-Za-z0-9._-]*|"") die "profile names use letters, digits, dot, dash and underscore" ;; esac
  case "$url" in http://*|https://*|about:*) ;; *) die "the URL must start with http://, https:// or about:" ;; esac
  case "$url" in *"'"*|*[[:space:]]*) die "the URL must not contain quotes or spaces (encode them)" ;; esac
  ensure
  # The same profile folder and flags the Cua driver uses for its isolated_named profiles, so the
  # agents' browser_prepare with {"mode":"isolated_named","name":"<profile>"} sees these sign-ins.
  in_desktop "set -a; . /run/cua-desktop/desktop.env; set +a
    dir=\$HOME/.local/state/cua-driver/browser-profiles/$profile
    if pgrep -f -- \"--user-data-dir=\$dir( |\$)\" >/dev/null; then
      echo 'desktop: that profile is already open in a browser window. Use it, or run: desktop close-browsers' >&2; exit 1
    fi
    mkdir -p \"\$dir\"
    setsid -f /usr/lib/chromium/chromium --user-data-dir=\"\$dir\" --no-first-run --no-default-browser-check \
      --password-store=basic --no-sandbox --hide-crash-restore-bubble '$url' </dev/null >/dev/null 2>&1
    echo 'chromium: opened on profile $profile'"
}

close_browsers() {
  ensure
  # Match process names (-x), not command lines: this shell's own command line contains "chromium".
  in_desktop 'pkill -TERM -x chromium 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -x "chromium|chrome" >/dev/null 2>&1 || break; sleep 0.5; done
    pkill -KILL -x "chromium|chrome|chrome_crashpad" 2>/dev/null || true
    echo "chromium: closed"'
}

# Tools the agents get: screen and input (computer:all), read-only sandbox info, the viewer, the
# isolated browser launch, the desktop's own tools (call_tool, list_tools: the browser_* tools live
# there) and file transfer. Leaves out cua's cloud, relay, team, volume and sandbox-creation tools.
MCP_PERMISSIONS="sandbox:readonly,sandbox:browser,sandbox:view,computer:all,spaces:call_tool,spaces:list_tools,spaces:upload,spaces:download"

mcp() {
  # Register if we can, but start anyway: if the desktop is down, its tools report that themselves.
  (ensure) >/dev/null 2>&1 || true
  exec cua mcp --sandbox "$NAME" --permissions "$MCP_PERMISSIONS"
}

cmd="${1:-}"
[ $# -eq 0 ] || shift
case "$cmd" in
  status) status ;;
  link) link "$@" ;;
  shot) shot "$@" ;;
  open) open_browser "$@" ;;
  close-browsers) close_browsers ;;
  mcp) mcp ;;
  ""|-h|--help|help) usage ;;
  *) usage >&2; exit 1 ;;
esac

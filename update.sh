#!/usr/bin/env bash
# UniFi Hotspot Gateway (uhg) — update from git and reinstall, only if something changed.
#
#   ./update.sh                  pull; if new commits arrived, run sudo ./install.sh
#   ./update.sh --force          run the installer even if nothing new was pulled
#   ./update.sh --check          only report whether an update is available (exit 10 if so)
#   ./update.sh -- --no-start    everything after -- is passed to install.sh
#
# Works from any directory (and through a symlink): it always operates on the checkout it
# lives in. Run it as the user who owns the checkout; it asks sudo for the install step only.
# Run as root (e.g. from cron or sudo), git runs as the checkout's owner, so .git never ends
# up with root-owned files.
#
# Only fast-forwards: local commits or uncommitted edits that conflict with the update stop
# it with git's message, and nothing is installed.
set -euo pipefail

# Everything is inside main(), and main is called on the script's last line. Bash reads a
# script as it runs it, so if `git pull` replaces this very file, the rest of a script without
# this wrapper could be read from the new version at a shifted offset. A function is parsed
# completely before it runs.
main() {
  cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"

  local force=0 check=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --force) force=1 ;;
      --check) check=1 ;;
      --) shift; break ;;
      -h|--help) sed -n '2,15p' "${BASH_SOURCE[0]}"; exit 0 ;;
      *) echo "unknown option: $1 (installer options go after --)"; exit 2 ;;
    esac
    shift
  done

  if [ -t 1 ]; then C=$'\e[36m'; G=$'\e[32m'; R=$'\e[0m'; else C='' G='' R=''; fi
  say() { echo "${C}>>${R} $*"; }

  [ -d .git ] || [ -f .git ] || { echo "$(pwd) is not a git checkout; clone the repository to use update.sh"; exit 1; }

  # git as the checkout's owner: as root in a user's checkout, git refuses to work
  # ("dubious ownership"), and anything it wrote would belong to root.
  local owner; owner=$(stat -c %U .git)
  g() {
    if [ "$(id -un)" = "$owner" ]; then git "$@"; else sudo -u "$owner" -H git "$@"; fi
  }

  g rev-parse --git-dir >/dev/null || { echo "git cannot read $(pwd) as $owner (see the error above)"; exit 1; }
  local branch upstream
  branch=$(g symbolic-ref --quiet --short HEAD) || { echo "not on a branch (detached HEAD); check out a branch first"; exit 1; }
  upstream=$(g rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null) \
    || { echo "branch $branch has no upstream; run: git branch --set-upstream-to=origin/$branch"; exit 1; }

  say "fetching $upstream"
  g fetch --quiet
  local before after
  before=$(g rev-parse HEAD)
  if [ "$(g rev-list --count "HEAD..$upstream")" = 0 ]; then
    after=$before
  elif [ $check = 1 ]; then
    say "update available:"
    g log --oneline --no-decorate "HEAD..$upstream"
    exit 10
  else
    g merge --ff-only --quiet "$upstream"
    after=$(g rev-parse HEAD)
  fi
  [ $check = 1 ] && { say "already up to date ($(g log -1 --format='%h %s'))"; exit 0; }

  if [ "$before" = "$after" ]; then
    if [ $force = 0 ]; then
      say "already up to date ($(g log -1 --format='%h %s')); nothing to install"
      exit 0
    fi
    say "no new commits; reinstalling anyway (--force)"
  else
    say "updated ${before:0:7} -> ${after:0:7}:"
    g log --oneline --no-decorate "$before..$after"
  fi

  say "running the installer"
  if [ "$(id -u)" = 0 ]; then ./install.sh "$@"; else sudo ./install.sh "$@"; fi
  echo "${G}update complete${R}"
}

main "$@"
exit

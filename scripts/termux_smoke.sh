#!/usr/bin/env bash
# Usage: termux_smoke.sh provision | wheels <dist-dir> | uvx <version>
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)

provision() {
  apt-get update -q
  # rust builds the engines upstream ships no Android binary for (jscpd, ast-grep);
  # nodejs-lts ships without npm, which installs the pinned npm packages.
  apt-get install -y -q -o Dpkg::Options::=--force-confnew \
    python uv git golang openjdk-17 nodejs-lts npm rust termux-exec
}

materialize() {
  # uvx's relocatable launchers need Termux's normal /bin/sh rewriting preload.
  export LD_PRELOAD=$PREFIX/lib/libtermux-exec-ld-preload.so
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  fixture=$work/fixture-repo
  python3 "$repo/scripts/materialize_fixture.py" "$fixture"
}

hook_protocol() {
  python3 "$repo/scripts/verify_fixture.py" hook "$fixture" "${tackbox[@]}"
}

doctor() {
  (cd "$fixture" && "${tackbox[@]}" doctor)
}

lint() {
  python3 "$repo/scripts/verify_fixture.py" lint "$fixture" "${tackbox[@]}"
}

wheels() {
  local dist=$1
  materialize
  uv venv -q --python python3 "$work/venv"
  uv pip install -q --python "$work/venv/bin/python" "$dist"/tackbox-*.whl
  tackbox=("$work/venv/bin/tackbox")
  hook_protocol
  doctor
  lint
}

uvx_canary() {
  local version=$1 out rc i
  materialize
  # Retry index propagation only; runtime failures must fail the canary at once.
  for i in $(seq 1 360); do
    rc=0
    out=$(cd "$fixture" && uvx --refresh "tackbox@$version" doctor 2>&1) || rc=$?
    if [ "$rc" = 0 ]; then
      printf '%s\n' "$out"
      echo "doctor green after $(((i - 1) * 10))s"
      break
    fi
    if ! printf '%s' "$out" | grep -q "No solution found" \
       || { ! printf '%s' "$out" | grep -q "no version of tackbox==$version" \
            && ! printf '%s' "$out" | grep -q "tackbox==$version has no wheels with a matching platform tag"; }; then
      printf '%s\n' "$out"
      exit "$rc"
    fi
    if [ "$i" = 360 ]; then
      echo "tackbox@$version not resolvable after 3600s; last resolver error:" >&2
      printf '%s\n' "$out" >&2
      exit 1
    fi
    sleep 10
  done
  tackbox=(uvx "tackbox@$version")
  hook_protocol
  lint
}

case "${1:-}" in
  provision) provision ;;
  wheels) wheels "$2" ;;
  uvx) uvx_canary "$2" ;;
  *) echo "usage: $0 provision | wheels <dist-dir> | uvx <version>" >&2; exit 2 ;;
esac

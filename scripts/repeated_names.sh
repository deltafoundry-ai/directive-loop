#!/usr/bin/env bash
# List the functions and classes a build defines twice in one scope.
#
#   scripts/repeated_names.sh <build root>      e.g. scripts/repeated_names.sh data/dl-58-1
#
# Run it after a build and before its review. scripts/repeated_names.py says what is listed. Its
# tests run first; when they fail, nothing is checked. Prints one line per repeat (file, line, name,
# first line, scope), and exits 0 when there is none, 1 when there is any, and 2 when the build was
# not checked. The build must sit under this framework's data/; the check runs in a one-off
# framework container.
set -euo pipefail

[ $# -eq 1 ] || { sed -n 4p "$0" >&2; exit 2; }
here=$(cd "$(dirname "$0")/.." && pwd -P)
[ -d "$1" ] || { echo "no such directory: $1" >&2; exit 2; }
build=$(cd "$1" && pwd -P)
[ "$(dirname "$build")" = "$here/data" ] || { echo "not a build under $here/data: $build" >&2; exit 2; }

cd "$here"
docker compose run --rm -T --no-deps -v "$here/scripts:/app/scripts:ro" delta sh -c '
  export PYTHONPATH="/app/scripts:$PYTHONPATH"
  out=$(python3 -B -m pytest /app/scripts/test_repeated_names.py -q --timeout=20 -p no:cacheprovider 2>&1) ||
    { printf "%s\n" "$out" >&2; echo "the check fails its own tests; the build was not checked" >&2; exit 2; }
  exec python3 -B /app/scripts/repeated_names.py "$1"' sh "$(basename "$build")" < /dev/null

#!/bin/sh
# One definition of the secret-scan file set for CI (tests.yml) and `make audit`:
# every tracked file except the exclusions below.
#   .secrets.baseline   the baseline itself
#   requirements/*.lock pinned sha256 hashes, not secrets
# detect-secrets exit 3 = baseline line numbers moved, not a new secret. It
# rewrites the baseline it is given when that happens, so it gets a copy.
files=$(git ls-files ':!:.secrets.baseline' ':!:requirements/*.lock')
baseline=$(mktemp) || exit
trap 'rm -f "$baseline"' EXIT
cp .secrets.baseline "$baseline" || exit
# shellcheck disable=SC2086  # tracked paths contain no whitespace
report=$(detect-secrets-hook --baseline "$baseline" $files 2>&1)
status=$?
[ "$status" -eq 3 ] && exit 0
[ -n "$report" ] && printf '%s\n' "$report"
exit "$status"

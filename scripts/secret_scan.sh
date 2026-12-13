#!/bin/sh
# One definition of the secret-scan file set for CI (tests.yml) and `make audit`:
# every tracked file except the exclusions below.
#   .secrets.baseline   the baseline itself
#   requirements/*.lock pinned sha256 hashes, not secrets
# detect-secrets exit 3 = baseline line numbers moved, not a new secret.
files=$(git ls-files ':!:.secrets.baseline' ':!:requirements/*.lock')
# shellcheck disable=SC2086  # tracked paths contain no whitespace
detect-secrets-hook --baseline .secrets.baseline $files
status=$?
[ "$status" -eq 3 ] && exit 0
exit "$status"

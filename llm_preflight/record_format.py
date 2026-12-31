"""Shared in-toto record identifiers and digest validation."""

import re
from typing import Any

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://in-toto.io/attestation/test-result/v0.1"
RECORD_SUFFIX = ".preflight.json"
SIGNATURE_NOTE = "not checked here — use gh attestation verify"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None

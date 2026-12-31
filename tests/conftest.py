import gc
import ipaddress
import math
import os
import socket
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pytest

from llm_preflight.client import MockClient, ProviderClient
from llm_preflight.scan import positions

# Deterministic clock at or after every bundled snapshot review date.
# Bump it when a newly reviewed row would otherwise be in the future.
SNAPSHOT_REVIEW_DAY = date(2026, 12, 29)


@pytest.fixture(autouse=True)
def shared_results_guard(monkeypatch):
    """Fail a test that locks the repository's `results`: parallel tests collide.

    Such a test asks for `own_results`.
    """
    shared = Path(__file__).resolve().parent.parent / "results"
    real_open = os.open
    locked = []

    def guarded(path, *args, **kwargs):
        lock = str(path).endswith(".llm-preflight.run.lock")
        if lock and Path(os.fsdecode(path)).resolve().parent == shared:
            locked.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded)
    yield
    assert not locked, "the test locked the repository's results directory"


@pytest.fixture
def own_results(tmp_path, monkeypatch):
    """Run in tmp_path, so the default `results` directory is the test's own."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def empty_credential_registry(monkeypatch):
    """Credential values recorded for redaction never leak between tests."""
    monkeypatch.setattr("llm_preflight.redaction._REGISTERED_CREDENTIALS", set())


@pytest.fixture(autouse=True)
def fresh_bundled_ids():
    """A test's replaced tables never leave their IDs cached for a later test."""
    positions.bundled_ids.cache_clear()


def _is_loopback_host(host):
    if host is None or host in ("", b""):
        return True
    name = os.fsdecode(host).lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def block_real_dns(monkeypatch):
    """Fail any test that resolves a non-loopback host (CONTRIBUTING.md: no live network).

    Tests that stub `getaddrinfo` themselves replace this guard for their own scope.
    """
    real_getaddrinfo = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        if not _is_loopback_host(host):
            raise AssertionError(f"test attempted a real DNS lookup of {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)


@pytest.fixture
def snapshot_review_day(monkeypatch):
    """Pin "today" to the snapshot review day so example pricing checks do not
    expire as the wall clock moves; the real-date check is `make release-freshness`."""

    class ReviewDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(
                SNAPSHOT_REVIEW_DAY.year,
                SNAPSHOT_REVIEW_DAY.month,
                SNAPSHOT_REVIEW_DAY.day,
                tzinfo=tz,
            )

    monkeypatch.setattr("llm_preflight.clock.datetime", ReviewDatetime)
    return SNAPSHOT_REVIEW_DAY


@pytest.fixture
def august_catalog_review(monkeypatch):
    """Keep the August catalogue fixtures independent of wall-clock expiry."""

    class ReviewDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 8, 31, tzinfo=tz)

    monkeypatch.setattr("llm_preflight.clock.datetime", ReviewDatetime)


@pytest.fixture
def tripwire(tmp_path):
    """Make shell commands that leave `<name>.ran` in tmp_path if they ever run.

    A passthrough command copies stdin to stdout, as a Git clean filter must.
    """

    def make(name, passthrough=False):
        script = tmp_path / f"{name}.sh"
        script.write_text(
            f'#!/bin/sh\ntouch "{tmp_path / f"{name}.ran"}"\n'
            + ("exec cat\n" if passthrough else "exit 1\n")
        )
        script.chmod(0o755)
        return str(script)

    return make


@pytest.fixture
def non_utf8_file_names(tmp_path):
    """Skip unless the filesystem stores a file name that is not UTF-8 as given.

    APFS rejects such names, HFS+ rewrites them, and Windows names are UTF-16.
    """
    try:
        probe = tmp_path / os.fsdecode(b"probe\xff")
        probe.touch()
    except (OSError, ValueError):
        pytest.skip("the filesystem rejects file names that are not UTF-8")
    stored = os.fsencode(probe.name) in os.listdir(os.fsencode(tmp_path))
    probe.unlink(missing_ok=True)
    if not stored:
        pytest.skip("the filesystem rewrites file names that are not UTF-8")


def _cpu_seconds(run, argument, clock):
    started = clock()
    run(argument)
    return clock() - started


# Load changes a machine's speed while a test runs. Each round times both sizes,
# so a spell of it cannot cover every run of one size only.
_ROUNDS = 10


@pytest.fixture
def assert_linear_time():
    """`run(build(size))` grows with `size`, not with its square.

    Four times the input takes 4 times the time when linear and 16 times when
    quadratic. The 20 ms floor keeps timer noise on tiny runs out of the ratio.
    The fastest run of each size counts, in CPU time: load only adds. After
    three rounds a ratio over the limit is measured again, up to `_ROUNDS`.
    """

    def check(run, build, size, times=8, clock=None):
        clock = clock or time.process_time
        inputs = build(size // 4), build(size)
        small = large = math.inf
        gc.disable()
        try:
            for done in range(1, _ROUNDS + 1):
                small = min(small, _cpu_seconds(run, inputs[0], clock))
                large = min(large, _cpu_seconds(run, inputs[1], clock))
                if done >= 3 and large < times * max(small, 0.02):
                    return
        finally:
            gc.enable()
        raise AssertionError(f"{small:.3f} s grew to {large:.3f} s")

    return check


@pytest.fixture
def count_calls():
    """How many Python and C calls `run()` makes: unlike time, load changes none.

    With `only`, the calls of the C functions of that name.
    """

    def count(run, only=None):
        calls = 0

        def seen(frame, event, argument):
            nonlocal calls
            if only is None:
                calls += event in ("call", "c_call")
            else:
                calls += event == "c_call" and argument.__name__ == only

        previous = sys.getprofile()
        sys.setprofile(seen)
        try:
            run()
        finally:
            sys.setprofile(previous)
        return calls

    return count


@pytest.fixture
def stop_on_first_request(monkeypatch):
    """Arm a live route: its first attempt sends `signum` to this process and is
    answered, by the mock, once the stop is set. Returns the attempts made."""

    def arm(signum):
        sent = []

        def run(self, prompt, options):
            sent.append(1)
            if len(sent) == 1:
                os.kill(os.getpid(), signum)
                assert self.stop.wait(5)
            return MockClient.run(self, prompt, options)

        monkeypatch.setattr(ProviderClient, "run", run)
        return sent

    return arm


@pytest.fixture(scope="session")
def public_markdown_pages():
    """Include new public pages before staging, but leave private notes alone."""
    root = Path(__file__).resolve().parents[1]
    paths = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "docs/*.md",
        ],
        cwd=root,
    )
    return [
        root / "README.md",
        *(root / os.fsdecode(name) for name in paths.split(b"\0") if name),
    ]


@pytest.fixture
def public_provider_dns(monkeypatch):
    """Keep unit fixtures independent from the machine's DNS configuration."""
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )


@pytest.fixture
def retired_gpt_table(monkeypatch):
    rows = {
        ("openai", "gpt-gone"): {
            "status": "deprecated",
            "retirement_date": "2026-10-01",
            "replacement": "gpt-new",
            "as_of": "2026-12-20",
            "source_url": "https://example.test/d",
        }
    }
    monkeypatch.setattr("llm_preflight.retirements.PUBLIC_RETIREMENTS", rows)

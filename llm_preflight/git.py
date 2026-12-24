"""Git invocations that never run a command the inspected repository configures."""

from __future__ import annotations

import os
import re
import shutil

# run_git uses an absolute executable and argument arrays.
import subprocess  # nosec B404
from pathlib import Path

_UNOPENED = re.compile(r"could not open directory '(?P<directory>.+?)'")
# A hook or wrapper that exports these would point Git at another repository,
# work tree or index than the path being inspected.
_REDIRECTING_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
)
# Repository configuration travels with a copied checkout, so it is untrusted.
# Command-line settings override it, and Git hands them to the processes it
# starts in submodules.
_HARDENING = (
    # Skip optional index writes. Git diff still rewrites the index when a
    # file's stat data changed but its content did not; keeping that refresh
    # lists only files whose content changed.
    "--no-optional-locks",
    # The file-system monitor hook is an arbitrary command.
    "-c",
    "core.fsmonitor=false",
    # An index rewrite runs the post-index-change hook. The null device cannot
    # hold a hook on any platform, so no repository hook runs.
    "-c",
    f"core.hooksPath={os.devnull}",
    # No transport at all, so a partial clone cannot fetch a missing object
    # through a configured SSH command or remote helper.
    "-c",
    "protocol.allow=never",
)
# The subcommands run_git accepts, with the options placed after each one. A
# diff driver's command cannot be disabled by configuration (an empty value
# makes Git fail), so patch output switches drivers off per command instead.
# Any other subcommand is refused: range-diff, for one, runs textconv even
# with --no-textconv.
_NO_DRIVERS = ("--no-ext-diff", "--no-textconv")
_SUBCOMMANDS: dict[str, tuple[str, ...]] = {
    "check-ignore": (),
    "ls-files": (),
    "rev-parse": (),
    "diff": _NO_DRIVERS,
    "log": _NO_DRIVERS,
    "show": _NO_DRIVERS,
}
# These would turn the diff drivers back on.
_DRIVER_OPTIONS = ("--ext-diff", "--textconv")


def run_git(
    repository: Path,
    *arguments: str,
    check: bool = True,
    untranslated: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run Git in repository with every command its configuration names disabled.

    `untranslated` keeps Git's messages in English, for a caller that reads them.

    Raises FileNotFoundError when Git is not installed, CalledProcessError when
    Git fails and check is true, and ValueError when a configured filter driver
    cannot be disabled, the arguments are empty or start with an option, the
    subcommand is not one of _SUBCOMMANDS, or an argument turns diff drivers on.
    """
    subcommand, *rest = arguments or ("",)
    if subcommand not in _SUBCOMMANDS or any(a in _DRIVER_OPTIONS for a in rest):
        raise ValueError("run_git does not accept these Git arguments")
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git is not installed")
    command = [
        str(Path(executable).resolve()),
        *_HARDENING,
        "-C",
        str(repository),
    ]
    environment = _environment()
    overrides = _filter_overrides(command, environment)
    if untranslated:
        environment["LC_ALL"] = "C"
    # No shell is used; callers pass fixed arguments or a validated reference.
    return subprocess.run(  # nosec B603
        [*command, *overrides, subcommand, *_SUBCOMMANDS[subcommand], *rest],
        check=check,
        # Git prints file names as raw bytes. Undecodable bytes become
        # surrogates, so a name that is not UTF-8 still opens as a path.
        encoding="utf-8",
        errors="surrogateescape",
        capture_output=True,
        env=environment,
    )


def _environment() -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in _REDIRECTING_VARIABLES
    }
    # Global and system configuration stay in effect. They belong to the person
    # running the command, not to the inspected repository, and hold the
    # safe.directory exceptions and core.excludesFile that Git must respect.
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment["GIT_NO_LAZY_FETCH"] = "1"
    return environment


def _filter_overrides(command: list[str], environment: dict[str, str]) -> list[str]:
    """Settings that disable every configured filter driver.

    Git runs a clean filter when it re-reads a work-tree file whose stat data
    changed, and no single setting turns filters off, so each configured
    driver is disabled by name.
    """
    # No shell is used and every argument is fixed.
    listed = subprocess.run(  # nosec B603
        [*command, "config", "-z", "--name-only", "--get-regexp", r"^filter\."],
        check=False,
        encoding="utf-8",
        errors="surrogateescape",
        capture_output=True,
        env=environment,
    )
    # Exit status 1 means that no filter driver is configured.
    if listed.returncode not in (0, 1):
        raise subprocess.CalledProcessError(
            listed.returncode, listed.args, listed.stdout, listed.stderr
        )
    drivers = []
    for name in listed.stdout.split("\0"):
        driver, dot, _ = name.removeprefix("filter.").rpartition(".")
        # An empty driver name is valid: [filter ""] with "filter=" attributes.
        if dot and driver not in drivers:
            drivers.append(driver)
    overrides = []
    for driver in drivers:
        if "=" in driver:
            # "-c name=value" splits at the first "=", so such a driver cannot
            # be disabled; refuse to run Git rather than let it run.
            raise ValueError(
                "a configured Git filter driver has a name that cannot be disabled"
            )
        for key in ("clean", "smudge", "process"):
            overrides.extend(["-c", f"filter.{driver}.{key}="])
        overrides.extend(["-c", f"filter.{driver}.required=false"])
    return overrides


def unopened_directories(stderr: str, *, other_is_root: bool = True) -> list[str]:
    """Directories Git warned it could not open.

    Any other warning counts as the root, unless `other_is_root` is false.
    """
    found: list[str] = []
    for line in stderr.splitlines():
        match = _UNOPENED.search(line)
        if match is None and not other_is_root:
            continue
        directory = Path(match["directory"]) if match else Path(".")
        if directory.is_absolute() or ".." in directory.parts:
            continue
        shown = directory.as_posix()
        entry = shown if shown == "." else shown + "/"
        if entry not in found:
            found.append(entry)
    return found

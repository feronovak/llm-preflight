import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "scripts/release_classify.py"

PRICING = "llm_preflight/pricing.py"
RETIREMENTS = "llm_preflight/retirements.py"
MODELS = "llm_preflight/data/models.json"
CI_DOC = "docs/automation/ci.md"
DATA_FILES = (PRICING, RETIREMENTS, MODELS)
REAL_FILES = (
    *DATA_FILES,
    "llm_preflight/__init__.py",
    "pyproject.toml",
    "server.json",
    "plugins/llm-preflight/.codex-plugin/plugin.json",
    "plugins/llm-preflight/.claude-plugin/plugin.json",
)


def _load():
    spec = importlib.util.spec_from_file_location("release_classify", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rc = _load()


def _version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "(\d+\.\d+\.\d+)"$', text, re.MULTILINE)
    assert match
    return match.group(1)


BASE_VERSION = _version()
MAJOR, MINOR, PATCH = (int(part) for part in BASE_VERSION.split("."))
NEXT_VERSION = f"{MAJOR}.{MINOR}.{PATCH + 1}"
# Any version below the base: the first release of a minor line has PATCH 0.
PREVIOUS_VERSION = (
    f"{MAJOR}.{MINOR}.{PATCH - 1}"
    if PATCH
    else f"{MAJOR}.{MINOR - 1}.0"
    if MINOR
    else f"{MAJOR - 1}.0.0"
)


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _replace(text: str, old: str, new: str) -> str:
    assert old in text, f"anchor not found: {old!r}"
    return text.replace(old, new, 1)


def _bump(text: str, version: str) -> str:
    # Only the version lines: a dependency pin can contain the same digits.
    return re.sub(
        rf'^(\s*"?(?:__)?version(?:__)?"?\s*[=:]\s*)"{re.escape(BASE_VERSION)}"',
        rf'\g<1>"{version}"',
        text,
        flags=re.MULTILINE,
    )


class Repo:
    """A temp git repo whose base commit holds the real data files."""

    def __init__(
        self,
        path: Path,
        extra: dict[str, str] | None = None,
        tag: str = BASE_VERSION,
    ) -> None:
        self.path = path
        self.tag = tag
        _git(path, "init", "-q")
        for relative in REAL_FILES:
            _write(path, relative, (ROOT / relative).read_text(encoding="utf-8"))
        _write(path, "CHANGELOG.md", "# Changelog\n\n## Unreleased\n")
        _write(
            path,
            CI_DOC,
            f"Run a pinned release:\npackage-version: {PREVIOUS_VERSION}\n",
        )
        _write(path, "docs/data/models.md", "rows\n")
        _write(path, "llm_preflight/client.py", "VALUE = 1\n")
        _write(path, "scripts/render_measured_models.py", "VALUE = 1\n")
        _write(path, "tests/conftest.py", "VALUE = 1\n")
        _write(path, ".github/workflows/tests.yml", "name: tests\n")
        for relative, text in (extra or {}).items():
            _write(path, relative, text)
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", "base")
        _git(path, "tag", f"v{tag}")

    def read(self, relative: str) -> str:
        return (self.path / relative).read_text(encoding="utf-8")

    def edit(self, relative: str, change) -> None:
        _write(self.path, relative, change(self.read(relative)))

    def release_prep(self, version: str = NEXT_VERSION, dated: bool = True) -> None:
        """The version files and CHANGELOG a release-prep commit changes."""
        for relative in REAL_FILES[len(DATA_FILES) :]:
            self.edit(relative, lambda text: _bump(text, version))
        heading = f"## {version} - 2026-11-14" if dated else f"## {version}"
        self.edit(
            "CHANGELOG.md",
            lambda t: t.replace("## Unreleased\n", f"## Unreleased\n\n{heading}\n"),
        )

    def head(self) -> str:
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-q", "--allow-empty", "-m", "head")
        return _git(self.path, "rev-parse", "HEAD")

    def classify(self) -> dict:
        return self.verdict(self.head())

    def verdict(self, head: str) -> dict:
        previous = Path.cwd()
        try:
            os.chdir(self.path)
            return rc.classify(f"v{self.tag}", head)
        finally:
            os.chdir(previous)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def _assert_no(verdict: dict, fragment: str) -> None:
    assert verdict["qualifies"] is False
    assert any(fragment in reason for reason in verdict["reasons"]), verdict["reasons"]


def _edit_rows(change):
    def edit(text):
        document = json.loads(text)
        change(document)
        return json.dumps(document, indent=2)

    return edit


def _price_row(**extra):
    return {
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2,
        "cached_input_cost_per_million": None,
        "as_of": "2026-01-01",
        "source_url": "https://example.com/pricing",
        **extra,
    }


def _add_price_row(model="new-model", **extra):
    return _edit_rows(
        lambda d: d["prices"]["openai"].update({model: _price_row(**extra)})
    )


# --- qualifies -----------------------------------------------------------------


def test_classify_accepts_json_row_change(repo):
    repo.edit(MODELS, _add_price_row(note="why"))
    repo.edit(
        MODELS,
        _add_price_row(
            "tiered",
            pricing_tiers=[
                {
                    "up_to_input_tokens": 10,
                    "input_cost_per_million": 1.0,
                    "output_cost_per_million": 2.0,
                }
            ],
            change={"from": "2027-01-01", "input_cost_per_million": 3.0},
        ),
    )
    repo.edit(
        MODELS,
        _edit_rows(
            lambda d: d["retirements"]["bedrock"].update(
                {
                    "new.model-v1:0": {
                        "status": "deprecated",
                        "as_of": "2026-01-01",
                        "source_url": "https://example.com/lifecycle",
                        "regions": [
                            {
                                "regions": ["us-east-1"],
                                "status": "deprecated",
                                "retirement_date": "2027-01-01",
                            }
                        ],
                    }
                }
            )
        ),
    )
    repo.release_prep()
    verdict = repo.classify()
    assert verdict["reasons"] == []
    assert verdict["qualifies"] is True
    assert verdict["version"] == NEXT_VERSION


def test_unicode_in_data_strings_qualifies(repo):
    repo.edit(MODELS, _add_price_row(note="m\u00f3del-\u00df"))
    repo.release_prep()
    assert repo.classify()["reasons"] == []


def test_moving_the_gemini_cache_write_date_qualifies(repo):
    repo.edit(
        MODELS,
        _edit_rows(
            lambda d: d["request_lists"]["gemini_4_cache_writes"].update(
                billed_from="2027-02-01", models=["gemini-helium", "gemini-new"]
            )
        ),
    )
    repo.release_prep()
    assert repo.classify()["reasons"] == []


def test_data_docs_tests_and_version_files_qualify(repo):
    _write(repo.path, "docs/data/models.md", "more rows\n")
    _write(repo.path, "docs/images/measured-models-a.svg", "<svg/>\n")
    _write(repo.path, "README.md", "readme\n")
    _write(repo.path, "tests/test_pricing.py", "def test_x(): pass\n")
    repo.release_prep()
    assert repo.classify()["reasons"] == []


def test_previous_pin_substitution_qualifies(repo):
    repo.edit(CI_DOC, lambda t: t.replace(PREVIOUS_VERSION, BASE_VERSION))
    repo.release_prep()
    assert repo.classify()["reasons"] == []


OLD_SHA = "a" * 40
GUIDE = "docs/automation/github-action.md"


def _pin_line(uses: str, sha: str, version: str) -> str:
    return f"  - uses: {uses}@{sha} # v{version}\n"


def _repin(tmp_path, uses: str, sha: str | None, version: str) -> dict:
    """Repin one `uses:` line; a None sha means the base tag's commit."""
    repo = Repo(tmp_path, {GUIDE: _pin_line(uses, OLD_SHA, PREVIOUS_VERSION)})
    sha = sha or _git(repo.path, "rev-parse", "HEAD")
    repo.edit(GUIDE, lambda _: _pin_line(uses, sha, version))
    repo.release_prep()
    return repo.classify()


def test_pin_sha_substitution_to_base_tag_commit_qualifies(tmp_path):
    verdict = _repin(tmp_path, "feronovak/llm-preflight", None, BASE_VERSION)
    assert verdict["reasons"] == []


def test_pin_sha_to_another_commit_does_not_qualify(tmp_path):
    verdict = _repin(tmp_path, "feronovak/llm-preflight", "b" * 40, BASE_VERSION)
    _assert_no(verdict, "pin is not the commit of")


def test_pin_comment_moved_without_sha_does_not_qualify(tmp_path):
    verdict = _repin(tmp_path, "feronovak/llm-preflight", OLD_SHA, BASE_VERSION)
    _assert_no(verdict, "moved apart")


def test_pin_sha_moved_without_comment_does_not_qualify(tmp_path):
    verdict = _repin(tmp_path, "feronovak/llm-preflight", None, PREVIOUS_VERSION)
    _assert_no(verdict, "moved apart")


def test_sha_change_without_version_change_on_third_party_action_does_not_qualify(
    tmp_path,
):
    verdict = _repin(tmp_path, "actions/checkout", None, PREVIOUS_VERSION)
    _assert_no(verdict, "outside the Action pin")


def test_real_action_guide_pin_is_a_pure_substitution(tmp_path):
    # The shape of a pin PR: the guide names only the current pin, so moving
    # the previous release's version to the base tag's version is all it takes.
    # The base is the pin the guide names, not the package version: between a
    # release-prep merge and its pin PR they differ.
    guide = "docs/automation/github-action.md"
    current = (ROOT / guide).read_text(encoding="utf-8")
    pins = set(
        re.findall(r"feronovak/llm-preflight@[0-9a-f]{40} # v(\d+\.\d+\.\d+)", current)
    )
    shas = set(re.findall(r"feronovak/llm-preflight@([0-9a-f]{40}) # v", current))
    assert len(pins) == len(shas) == 1
    (pin,) = pins
    (sha,) = shas
    major, minor, patch = (int(part) for part in pin.split("."))
    line = re.compile(rf"\b{major}\.{minor}\.(\d+)\b")

    def lower(match):
        return f"{major}.{minor}.{max(int(match.group(1)) - 1, 0)}"

    # Every pin in the guide moves up by one release, history included.
    previous = line.sub(lower, current).replace(sha, OLD_SHA)
    # A patch of 0 cannot be lowered; the tag comment still has to move.
    previous = previous.replace(
        f"{OLD_SHA} # v{pin}", f"{OLD_SHA} # v{major}.{minor - 1}.9"
    )
    pinned = Repo(tmp_path, {guide: previous}, tag=pin)
    base_commit = _git(pinned.path, "rev-parse", "HEAD")
    pinned.edit(guide, lambda _: current.replace(sha, base_commit))
    pinned.release_prep(version=f"{major}.{minor}.{patch + 1}")
    assert pinned.classify()["reasons"] == []


# --- does not qualify: data and logic -------------------------------------------

BAD_DOCUMENTS = {
    "schema version": (
        lambda d: d.update(schema_version=2),
        "schema_version",
    ),
    "unknown top key": (lambda d: d.update(extra={}), "extra"),
    "unknown price key": (
        lambda d: d["prices"]["openai"].update(m=_price_row(extra=1)),
        "extra",
    ),
    "unknown retirement key": (
        lambda d: d["retirements"]["openai"]["gpt-4o"].update(extra=1),
        "extra",
    ),
    "unknown tier key": (
        lambda d: d["prices"]["openai"].update(
            m=_price_row(pricing_tiers=[{"extra": 1}])
        ),
        "extra",
    ),
    "string rate": (
        lambda d: d["prices"]["openai"].update(
            m=_price_row(input_cost_per_million="1")
        ),
        "input_cost_per_million",
    ),
    "boolean rate": (
        lambda d: d["prices"]["openai"].update(
            m=_price_row(output_cost_per_million=True)
        ),
        "output_cost_per_million",
    ),
    "row not an object": (lambda d: d["prices"]["openai"].update(m=[1]), "openai.m"),
}


@pytest.mark.parametrize("name", sorted(BAD_DOCUMENTS))
def test_classify_rejects_schema_version_unknown_key_duplicate_key_or_added_file(
    repo, name
):
    change, fragment = BAD_DOCUMENTS[name]
    repo.edit(MODELS, _edit_rows(change))
    repo.release_prep()
    _assert_no(repo.classify(), fragment)


@pytest.mark.parametrize(
    "change",
    [
        lambda t: _replace(
            t, '"schema_version": 1,', '"schema_version": 1, "schema_version": 1,'
        ),
        lambda t: _replace(t, '"schema_version": 1,', '"schema_version": NaN,'),
        lambda t: t + "}",
        lambda t: "\ufeff" + t,
    ],
    ids=["duplicate key", "NaN", "syntax", "BOM"],
)
def test_classify_rejects_json_that_is_not_strict(repo, change):
    repo.edit(MODELS, change)
    repo.release_prep()
    with pytest.raises(rc.ClassifierError, match=r"models.json"):
        repo.classify()


def test_classify_rejects_an_added_data_file(tmp_path):
    repo = Repo(tmp_path)
    _git(repo.path, "rm", "-q", "--cached", MODELS)
    _git(repo.path, "commit", "-q", "-m", "without data")
    _git(repo.path, "tag", "-f", f"v{BASE_VERSION}")
    repo.release_prep()
    _assert_no(repo.classify(), "not a modification")


@pytest.mark.parametrize("action", ["delete", "rename"])
def test_deleted_or_renamed_data_file_does_not_qualify(repo, action):
    repo.release_prep()
    if action == "delete":
        _git(repo.path, "rm", "-q", MODELS)
    else:
        _git(repo.path, "mv", MODELS, "llm_preflight/data/old.json")
    _assert_no(repo.classify(), "models.json")


@pytest.mark.parametrize("path", [PRICING, RETIREMENTS, "llm_preflight/model_data.py"])
def test_classify_rejects_pricing_py_change(repo, path):
    if (repo.path / path).exists():
        repo.edit(path, lambda t: t + "\n# a comment\n")
    else:
        _write(repo.path, path, "VALUE = 1\n")
    repo.release_prep()
    _assert_no(repo.classify(), f"{path}: not an allowed path")


def test_non_utf8_encoding_declaration_is_rejected(repo):
    repo.release_prep()
    repo.edit("llm_preflight/__init__.py", lambda t: "# coding: gbk\n" + t)
    with pytest.raises(rc.ClassifierError, match="declares encoding gbk"):
        repo.classify()


def test_head_syntax_error_is_an_error(repo):
    repo.release_prep()
    repo.edit("llm_preflight/__init__.py", lambda t: t + "\ndef (\n")
    with pytest.raises(rc.ClassifierError):
        repo.classify()


def test_non_utf8_path_is_an_error(repo):
    (repo.path / os.fsdecode(b"bad-\xff.txt")).write_text("x\n", encoding="utf-8")
    repo.release_prep()
    with pytest.raises(rc.ClassifierError, match="not UTF-8"):
        repo.classify()


# --- does not qualify: paths and versions --------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "llm_preflight/client.py",
        ".github/workflows/tests.yml",
        "scripts/release_classify.py",
        "scripts/render_measured_models.py",
        "tests/conftest.py",
    ],
)
def test_other_paths_do_not_qualify(repo, path):
    _write(repo.path, path, "VALUE = 2\n")
    repo.release_prep()
    _assert_no(repo.classify(), path)


def test_pyproject_dependency_line_does_not_qualify(repo):
    repo.release_prep()
    repo.edit("pyproject.toml", lambda t: t + '\n[tool.extra]\nrequires = ["x"]\n')
    _assert_no(repo.classify(), "pyproject.toml")


def test_server_json_non_version_key_does_not_qualify(repo):
    repo.release_prep()
    repo.edit(
        "server.json",
        lambda t: t.replace('"title": "LLM Preflight"', '"title": "Other"'),
    )
    _assert_no(repo.classify(), "server.json")


def test_minor_bump_does_not_qualify(repo):
    repo.release_prep(f"{MAJOR}.{MINOR + 1}.0")
    _assert_no(repo.classify(), "not a patch bump")


def test_versions_that_disagree_do_not_qualify(repo):
    repo.release_prep()
    repo.edit("server.json", lambda t: t.replace(NEXT_VERSION, BASE_VERSION))
    _assert_no(repo.classify(), "disagree")


def test_undated_changelog_does_not_qualify(repo):
    repo.release_prep(dated=False)
    _assert_no(repo.classify(), "CHANGELOG.md")


def test_non_pin_edit_in_docs_does_not_qualify(repo):
    repo.edit(CI_DOC, lambda t: t + "A new sentence about nothing.\n")
    repo.release_prep()
    _assert_no(repo.classify(), CI_DOC)


def test_pin_to_another_version_does_not_qualify(repo):
    repo.edit(CI_DOC, lambda t: t.replace(PREVIOUS_VERSION, "9.9.9"))
    repo.release_prep()
    _assert_no(repo.classify(), "previous release")


def test_existing_tag_does_not_qualify(repo):
    _git(repo.path, "tag", f"v{NEXT_VERSION}")
    repo.release_prep()
    _assert_no(repo.classify(), "already exists")


def test_empty_diff_does_not_qualify(repo):
    verdict = repo.classify()
    assert verdict["qualifies"] is False
    assert "no changes" in verdict["reasons"][0]


def test_base_must_be_a_version_tag(repo):
    with pytest.raises(rc.ClassifierError):
        rc.classify("main", "HEAD")


# --- CLI and git ---------------------------------------------------------------


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_exit_codes_and_json_keys(repo):
    repo.edit(MODELS, _add_price_row())
    repo.release_prep()
    head = repo.head()
    ok = _run(repo.path, "--base", f"v{BASE_VERSION}", "--head", head)
    assert ok.returncode == 0
    assert set(json.loads(ok.stdout)) == {
        "qualifies",
        "base",
        "head",
        "version",
        "reasons",
    }

    _write(repo.path, "llm_preflight/client.py", "VALUE = 2\n")
    bad = _run(repo.path, "--base", f"v{BASE_VERSION}", "--head", repo.head())
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["qualifies"] is False

    missing = _run(repo.path, "--base", f"v{BASE_VERSION}", "--head", "no-such-ref")
    assert missing.returncode == 2
    assert "error" in json.loads(missing.stdout)


def test_git_range_end_to_end(repo):
    repo.edit(MODELS, _add_price_row())
    repo.release_prep()
    first = repo.head()
    _write(repo.path, "llm_preflight/client.py", "VALUE = 2\n")
    second = repo.head()
    assert repo.verdict(first)["qualifies"] is True
    assert repo.verdict(second)["qualifies"] is False
    assert repo.verdict(second)["head"] == second


def test_path_allowlist_is_pinned():
    assert rc.DATA_FILE == MODELS
    assert rc.VERSION_FILES == (
        "pyproject.toml",
        "llm_preflight/__init__.py",
        "server.json",
        "plugins/llm-preflight/.codex-plugin/plugin.json",
        "plugins/llm-preflight/.claude-plugin/plugin.json",
    )
    assert rc.DATA_DOC_PATTERNS == (
        r"docs/data/.*",
        r"docs/images/measured-models-[^/]*\.svg",
        r"docs/guides/observed-model-comparison\.md",
        r"docs/guides/current-snapshots\.md",
        r"docs/development/visual-assets\.md",
        r"docs/DOCMAP\.md",
        r"docs/index\.md",
        r"README\.md",
        r"tests/test_pricing\.py",
        r"tests/test_retirements\.py",
        r"tests/test_model_updates\.py",
        r"tests/test_documentation\.py",
        r"tests/test_package\.py",
    )
    assert rc.PIN_PATTERNS == (
        r"action\.yml",
        r"examples/.*",
        r"docs/.*\.md",
        r"tests/test_distribution\.py",
    )


def _add_changelog_entry(repo, entry: str, section: str) -> None:
    repo.edit(
        "CHANGELOG.md",
        lambda t: t.replace(section, f"{section}\n\n### Fixed\n\n- {entry}\n", 1),
    )


@pytest.mark.parametrize(
    "entry",
    [
        "Breaking: corrected a price; --pricing-check now exits 1 for X.",
        "Corrected a price. Breaking: --pricing-check now exits 1 for X.",
    ],
)
def test_breaking_entry_in_new_section_does_not_qualify(repo, entry):
    repo.release_prep()
    _add_changelog_entry(repo, entry, f"## {NEXT_VERSION} - 2026-11-14")
    verdict = repo.classify()
    assert verdict["qualifies"] is False
    _assert_no(verdict, "Breaking")


def test_breaking_entry_in_older_section_still_qualifies(repo):
    repo.edit(
        "CHANGELOG.md",
        lambda t: t + "\n## 1.0.0 - 2025-01-01\n\n- Breaking: old change.\n",
    )
    repo.release_prep()
    verdict = repo.classify()
    assert verdict["qualifies"] is True, verdict["reasons"]


def test_a_new_behaviour_row_qualifies(repo):
    def add(document):
        rows = document["behaviours"]["anthropic"]
        rows["claude-next-9"] = rows["claude-sonnet-5-6"]

    repo.edit(MODELS, _edit_rows(add))
    repo.release_prep()
    assert repo.classify()["reasons"] == []


def test_classify_accepts_a_behaviour_with_refused_with(repo):
    refusal = {
        "accepted": ["any"],
        "argument": "thinking.type",
        "values": ["enabled"],
        "source_url": "https://example.com/forced",
    }
    repo.edit(
        MODELS,
        _edit_rows(
            lambda d: d["behaviours"]["anthropic"]["claude-sonnet-5"][
                "forced_tool_choice"
            ].update(refused_with=refusal)
        ),
    )
    repo.release_prep()

    assert repo.classify()["reasons"] == []


OLD_HASH = "a" * 64
NEW_HASH = "b" * 64
NOT_A_SUBSTITUTION = "action.yml: change is not a version substitution"


def _pinned_step(version: str, digest: str, extra: str = "") -> str:
    return (
        f'        PINNED_VERSION: "{version}"\n'
        f'        PINNED_SHA256: "{digest}"  # pragma: allowlist secret\n'
        f"{extra}"
    )


def _repin_file(tmp_path, path: str, before: str, after: str) -> dict:
    repo = Repo(tmp_path, {path: before})
    repo.edit(path, lambda _: after)
    repo.release_prep()
    return repo.classify()


def _repin_action(tmp_path, after: str) -> dict:
    before = _pinned_step(PREVIOUS_VERSION, OLD_HASH)
    return _repin_file(tmp_path, "action.yml", before, after)


def test_pinned_hash_change_with_the_pinned_version_qualifies(tmp_path):
    verdict = _repin_action(tmp_path, _pinned_step(BASE_VERSION, NEW_HASH))
    assert verdict["reasons"] == []


@pytest.mark.parametrize(
    "after",
    [
        _pinned_step(PREVIOUS_VERSION, NEW_HASH),
        _pinned_step(BASE_VERSION, "b" * 63),
        _pinned_step(BASE_VERSION, "B" * 64),
        _pinned_step(BASE_VERSION, NEW_HASH).replace("  # ", " && run  # "),
        _pinned_step(BASE_VERSION, NEW_HASH).replace("PINNED_SHA", "OTHER_SHA"),
    ],
    ids=["without-repin", "short", "uppercase", "rest-of-line", "other-key"],
)
def test_other_pinned_hash_changes_do_not_qualify(tmp_path, after):
    _assert_no(_repin_action(tmp_path, after), NOT_A_SUBSTITUTION)


def test_another_hash_line_in_the_action_does_not_qualify(tmp_path):
    line = '        OTHER_SHA256: "{}"\n'
    verdict = _repin_file(
        tmp_path,
        "action.yml",
        _pinned_step(PREVIOUS_VERSION, OLD_HASH, line.format(OLD_HASH)),
        _pinned_step(BASE_VERSION, NEW_HASH, line.format(NEW_HASH)),
    )
    _assert_no(verdict, NOT_A_SUBSTITUTION)


def test_pinned_hash_line_outside_the_action_does_not_qualify(tmp_path):
    verdict = _repin_file(
        tmp_path,
        GUIDE,
        _pinned_step(PREVIOUS_VERSION, OLD_HASH),
        _pinned_step(BASE_VERSION, NEW_HASH),
    )
    _assert_no(verdict, f"{GUIDE}: change is not a version substitution")


@pytest.mark.parametrize(
    "separator",
    ["\u2028", "\u2029", "\x85", "\x0c", "\r"],
    ids=["u2028", "u2029", "u0085", "form-feed", "carriage-return"],
)
def test_action_lines_joined_by_another_separator_do_not_qualify(tmp_path, separator):
    # YAML 1.2 does not end a comment at U+2028, U+2029 or U+0085, so there the
    # step's `run:` line would be commented out.
    before = "    # the pinned release\n    run: ./check\n"
    after = before.replace("release\n", f"release{separator}")

    verdict = _repin_file(tmp_path, "action.yml", before, after)

    _assert_no(verdict, "action.yml: lines added or removed")


def test_a_repin_of_the_real_action_qualifies(tmp_path):
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    pinned = re.search(r'PINNED_VERSION: "([^"]+)"', text)
    digest = re.search(r'PINNED_SHA256: "([0-9a-f]{64})"', text)
    assert pinned and digest
    before = text.replace(pinned[1], PREVIOUS_VERSION)
    after = _replace(
        before.replace(PREVIOUS_VERSION, BASE_VERSION), digest[1], NEW_HASH
    )

    verdict = _repin_file(tmp_path, "action.yml", before, after)

    assert verdict["reasons"] == []

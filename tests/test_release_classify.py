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
CI_DOC = "docs/automation/ci.md"
REAL_FILES = (
    PRICING,
    RETIREMENTS,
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
    return text.replace(BASE_VERSION, version)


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
        for relative in REAL_FILES[2:]:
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


PRICING_HEADER = "PUBLIC_PRICING: dict[tuple[str, str], tuple[float, float, str]] = {\n"


def _add_price_row(row: str = '    ("test", "new-model"): (1.0, 2.0, "2026-01-01"),\n'):
    return lambda text: _replace(text, PRICING_HEADER, PRICING_HEADER + row)


def _bump_as_of(model: str, new: str):
    def edit(text):
        row = re.search(rf'"{model}"\): \([^)]*"(\d{{4}}-\d{{2}}-\d{{2}})"\)', text)
        assert row, model
        return _replace(text, row[0], row[0].replace(row[1], new))

    return edit


# --- qualifies -----------------------------------------------------------------


def test_price_row_added_and_as_of_bumped_qualifies(repo):
    repo.edit(PRICING, _add_price_row())
    repo.edit(PRICING, _bump_as_of("claude-opus-4-8", "2099-01-01"))
    repo.release_prep()
    verdict = repo.classify()
    assert verdict["reasons"] == []
    assert verdict["qualifies"] is True
    assert verdict["version"] == NEXT_VERSION


def test_retirement_row_and_reviewed_bump_qualifies(repo):
    repo.edit(
        RETIREMENTS,
        lambda t: _replace(
            t,
            "_ANTHROPIC: dict[str, dict[str, Any]] = {\n",
            '_ANTHROPIC: dict[str, dict[str, Any]] = {\n    "claude-new": _anthropic("active"),\n',
        ),
    )
    repo.edit(
        RETIREMENTS,
        lambda t: re.sub(r'_REVIEWED = "[^"]+"', '_REVIEWED = "2026-12-01"', t),
    )
    repo.release_prep()
    verdict = repo.classify()
    assert verdict["reasons"] == []


def test_model_tuple_in_comprehension_qualifies(repo):
    repo.edit(
        PRICING,
        lambda t: _replace(
            t, "for model in (\n", 'for model in (\n            "gpt-new",\n'
        ),
    )
    repo.edit(
        RETIREMENTS,
        lambda t: _replace(t, "for model in (", 'for model in ("gemini-new", '),
    )
    repo.release_prep()
    assert repo.classify()["reasons"] == []


def test_comment_only_edit_qualifies(repo):
    repo.edit(PRICING, lambda t: "# a new note\n" + t)
    repo.edit(RETIREMENTS, lambda t: t + "\n# trailing note\n")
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


# --- does not qualify: logic ---------------------------------------------------

BODY = "def estimate_sample_cost(sample: dict[str, Any], model: dict[str, Any]) -> float | None:\n"
ROW_STATUS = "def _row_status(row: dict[str, Any] | None, today: date) -> str:\n"
FIRST_NAME = "for model in (\n"

LOGIC_EDITS = {
    "function body": (PRICING, lambda t: _replace(t, BODY, BODY + "    sample = {}\n")),
    "retirement function body": (
        RETIREMENTS,
        lambda t: _replace(t, ROW_STATUS, ROW_STATUS + "    today = today\n"),
    ),
    "multiplier": (
        PRICING,
        lambda t: re.sub(
            r"ANTHROPIC_US_INFERENCE_MULTIPLIER = [\d.]+",
            "ANTHROPIC_US_INFERENCE_MULTIPLIER = 9.9",
            t,
        ),
    ),
    "expiry days": (
        RETIREMENTS,
        lambda t: re.sub(r"EXPIRY_NOTICE_DAYS = \d+", "EXPIRY_NOTICE_DAYS = 99", t),
    ),
    "gemini redirects": (
        RETIREMENTS,
        lambda t: _replace(
            t,
            "GEMINI_MODEL_REDIRECTS = {\n",
            'GEMINI_MODEL_REDIRECTS = {\n    "a": "b",\n',
        ),
    ),
    "pricing sources": (
        PRICING,
        lambda t: t + '\nPUBLIC_PRICING_SOURCES[("a", "b")] = "c"\n',
    ),
    "row builder": (
        RETIREMENTS,
        lambda t: _replace(
            t,
            "    row: dict[str, Any] = {",
            "    as_of = as_of\n    row: dict[str, Any] = {",
        ),
    ),
    "table update call": (PRICING, lambda t: t + "\nPUBLIC_PRICING.update({})\n"),
    "table item assignment": (
        PRICING,
        lambda t: t + '\nPUBLIC_PRICING[("a", "b")] = (1.0, 2.0, "2026-01-01")\n',
    ),
    "second table assignment": (
        PRICING,
        lambda t: t + "\nPUBLIC_PRICING_CHANGES = {}\n",
    ),
    "round in table": (
        PRICING,
        _add_price_row('    ("t", "m"): (round(1.0), 2.0, "2026-01-01"),\n'),
    ),
    "max in table": (
        PRICING,
        _add_price_row('    ("t", "m"): (max(1.0, 2.0), 2.0, "2026-01-01"),\n'),
    ),
    "lambda in table": (
        PRICING,
        _add_price_row('    ("t", "m"): ((lambda: 1.0)(), 2.0, "2026-01-01"),\n'),
    ),
    "arithmetic in table": (
        PRICING,
        _add_price_row('    ("t", "m"): (1.0 * 2, 2.0, "2026-01-01"),\n'),
    ),
    "annotation": (
        PRICING,
        lambda t: _replace(
            t, PRICING_HEADER, "PUBLIC_PRICING: dict[tuple[str, str], Any] = {\n"
        ),
    ),
    "comprehension element": (
        PRICING,
        lambda t: _replace(t, "api/docs/models/{model}", "api/docs/other/{model}"),
    ),
    "comprehension source": (
        PRICING,
        lambda t: _replace(t, FIRST_NAME, "for model in sorted(\n"),
    ),
    "new import": (
        PRICING,
        lambda t: _replace(t, "import json\n", "import json\nimport os\n"),
    ),
}


def test_non_utf8_encoding_declaration_is_rejected(repo):
    # Under GBK the last byte of the euro sign swallows the backslash, so the
    # string closes early and the print runs at import time.
    smuggled = 'OPENAI_DEPRECATIONS_URL = "\u20ac\\"; print(\'SMUGGLED\') # "'
    repo.edit(
        RETIREMENTS,
        lambda t: (
            "# coding: gbk\n"
            + re.sub(
                r"^OPENAI_DEPRECATIONS_URL = .*$",
                lambda _: smuggled,
                t,
                count=1,
                flags=re.MULTILINE,
            )
        ),
    )
    repo.release_prep()
    with pytest.raises(rc.ClassifierError, match="declares encoding gbk"):
        repo.classify()


def test_utf8_bom_is_rejected(repo):
    repo.edit(PRICING, lambda t: "\ufeff" + t)
    repo.release_prep()
    with pytest.raises(rc.ClassifierError, match="utf-8-sig"):
        repo.classify()


def test_comprehension_copied_from_outside_the_table_does_not_qualify(repo):
    routing = (
        "    **{key: _MODEL_PRICING_PAGES.get(key, _PROVIDER_PRICING_PAGES[key[0]])"
        " for key in PUBLIC_PRICING},\n"
    )
    repo.edit(
        PRICING,
        lambda t: _replace(
            t, "PUBLIC_PRICING_CHANGES = {\n", "PUBLIC_PRICING_CHANGES = {\n" + routing
        ),
    )
    repo.release_prep()
    _assert_no(repo.classify(), "PUBLIC_PRICING_CHANGES")


def test_non_utf8_path_is_an_error(repo):
    (repo.path / os.fsdecode(b"bad-\xff.txt")).write_text("x\n", encoding="utf-8")
    repo.release_prep()
    with pytest.raises(rc.ClassifierError, match="not UTF-8"):
        repo.classify()


@pytest.mark.parametrize("name", sorted(LOGIC_EDITS))
def test_logic_edit_does_not_qualify(repo, name):
    path, change = LOGIC_EDITS[name]
    repo.edit(path, change)
    repo.release_prep()
    verdict = repo.classify()
    assert verdict["qualifies"] is False, name
    assert any(path in reason for reason in verdict["reasons"]), verdict["reasons"]


def test_head_syntax_error_is_an_error(repo):
    repo.edit(PRICING, lambda t: t + "\ndef (\n")
    repo.release_prep()
    with pytest.raises(rc.ClassifierError):
        repo.classify()


@pytest.mark.parametrize("action", ["delete", "rename"])
def test_deleted_or_renamed_data_file_does_not_qualify(repo, action):
    repo.release_prep()
    if action == "delete":
        _git(repo.path, "rm", "-q", PRICING)
    else:
        _git(repo.path, "mv", PRICING, "llm_preflight/pricing_old.py")
    _assert_no(repo.classify(), "pricing")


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


def test_unicode_in_data_strings_qualifies(repo):
    repo.edit(
        PRICING, _add_price_row('    ("test", "módel-ß"): (1.0, 2.0, "2026-01-01"),\n')
    )
    repo.release_prep()
    assert repo.classify()["reasons"] == []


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
    repo.edit(PRICING, _add_price_row())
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
    repo.edit(PRICING, _add_price_row())
    repo.release_prep()
    first = repo.head()
    _write(repo.path, "llm_preflight/client.py", "VALUE = 2\n")
    second = repo.head()
    assert repo.verdict(first)["qualifies"] is True
    assert repo.verdict(second)["qualifies"] is False
    assert repo.verdict(second)["head"] == second


def test_path_allowlist_is_pinned():
    assert rc.DATA_TABLES == {
        PRICING: (
            "PUBLIC_PRICING",
            "_PROVIDER_PRICING_PAGES",
            "_MODEL_PRICING_PAGES",
            "PUBLIC_PRICING_CHANGES",
            "PUBLIC_PRICING_DETAILS",
            "FOUNDRY_PRICED_DEPLOYMENT_TYPES",
        ),
        RETIREMENTS: (
            "_ANTHROPIC",
            "_OPENAI",
            "_GEMINI",
            "_FOUNDRY",
            "_BEDROCK",
            "_REVIEWED",
            "ANTHROPIC_DEPRECATIONS_URL",
            "OPENAI_DEPRECATIONS_URL",
            "GEMINI_DEPRECATIONS_URL",
            "FOUNDRY_RETIREMENTS_URL",
            "BEDROCK_LIFECYCLE_URL",
            "BEDROCK_ERGO_URL",
        ),
    }
    assert rc.BUILDERS == {
        PRICING: ("date",),
        RETIREMENTS: ("_row", "_anthropic", "_openai", "_foundry", "_bedrock"),
    }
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

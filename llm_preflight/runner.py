from __future__ import annotations

import copy
import functools
import hashlib
import json
import os
import platform
import queue
import re
import signal
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from . import clock, reporting
from . import decision as decisions
from .catalog import (
    resolve_models,
)
from .client import create_client, needs_mistral_top_p, observed_model
from .config import (
    benchmark_name,
    require_prompt_selection,
    run_concurrency,
    run_counts,
    run_repetitions,
    selected_profiles,
    validate_config_validations,
)
from .contracts import (
    DEFAULT_REQUEST,
    check_contract,
    config_without_notes,
    contract_fixtures_declared,
    foundry_route_keys,
    profile_request_options,
    provenance,
    request_without_notes,
    selection_fingerprint,
    validation_evaluator,
)
from .decision import build_decision, result_model_name
from .eligibility import IncompatibleCatalogTypeError, assert_text_smoke_models
from .github_actions import ci_identity, valid_ci_identity
from .metrics import summarize
from .presets import expand_presets, is_preset_limit, preset_warnings
from .pricing import (
    estimate_sample_cost,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
)
from .private_files import PrivateLines, require_fcntl
from .profiles import (
    evaluate_consumer_response,
    evaluate_response,
    golden_expected,
    json_parsing_policy,
    normalize_golden,
)
from .providers import require_supported_providers
from .redaction import mask_base_urls, redact_secrets

if TYPE_CHECKING:
    from .shapes import ModelSummary, PricingEvidence, Result, RunFacts, Totals


@contextmanager
def benchmark_run_lock(output_dir: Path, *, create: bool = True) -> Iterator[None]:
    """Prevent two processes spending money on the same result directory.

    A --no-save run passes `create=False`: it only checks the lock, and
    creates nothing.
    """
    fcntl = require_fcntl()

    if create:
        output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            output_dir / ".llm-preflight.run.lock",
            os.O_WRONLY | (os.O_CREAT if create else 0),
            0o600,
        )
    except OSError:
        if create:
            raise
        yield  # no lock file, so no other run holds this directory
        return
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                f"a benchmark is already running for {output_dir}; wait for it to finish"
            ) from exc
        yield
    finally:
        os.close(descriptor)


# How long a stopped run waits for the requests that are already open.
STOP_GRACE_SECONDS = 5.0


class RunStopped(KeyboardInterrupt):
    """A signal stopped a paid run. `result` holds what finished; never a pass."""

    def __init__(self, signum: int, result: Result, path: Path | None):
        super().__init__(signum)
        self.signum = signum
        self.result = result
        self.path = path


class SaveFailed(Exception):
    """The requests were sent, but the result could not be saved."""

    def __init__(
        self,
        result: Result,
        partial: Path | None,
        error: Exception,
        signum: int | None,
    ):
        super().__init__(str(error))
        self.result = result
        self.partial = partial
        self.signum = signum  # a signal that also asked the run to stop


class RunControl:
    """One run's stop request, progress and partial file."""

    def __init__(
        self,
        run_id: str | None = None,
        resolved: tuple[list[dict[str, Any]], list[dict[str, str]]] | None = None,
        today: date | None = None,
    ):
        # The one date the run is priced on.
        self.today = today or clock.today_utc()
        self.run_id = run_id or str(uuid.uuid4())
        # Models and discovery notes the budget was checked against.
        self.resolved = resolved
        self.stop = threading.Event()
        self.signum: int | None = None
        self.deadline = float("inf")
        self.planned = self.finished = self.unanswered = 0
        self.partial: PrivateLines | None = None
        # What the next samples belong to, for the partial file.
        self.context: dict[str, Any] = {}
        self.keep_response: Callable[[dict[str, Any]], bool] = lambda _: True

    def request_stop(self, signum: int, _frame: Any = None) -> None:
        """The first signal stops new attempts; a second one exits at once."""
        if self.signum is not None:
            os._exit(128 + signum)
        self.signum = signum
        self.deadline = time.monotonic() + STOP_GRACE_SECONDS
        self.stop.set()
        with suppress(OSError):
            os.write(
                2,
                b"Stopping: waiting for open requests; "
                b"interrupt again to exit at once.\n",
            )

    def keep(self, sample: dict[str, Any]) -> None:
        """Count a finished request and append it to the partial file."""
        self.finished += 1
        if self.partial is None:
            return
        # Measured samples already follow `save_responses`; warmups do not.
        if self.context.get("phase") == "warmup" and not self.keep_response(sample):
            sample = {key: value for key, value in sample.items() if key != "response"}
        try:
            self.partial.add(
                mask_base_urls(redact_secrets({**self.context, "sample": sample}))
            )
        except OSError as exc:
            path, self.partial = self.partial.path, None
            print(f"warning: stopped writing {path}: {exc}", file=sys.stderr)

    def cancelled(self) -> dict[str, Any] | None:
        if self.signum is None:
            return None
        return {
            "signal": signal.Signals(self.signum).name,
            "planned": self.planned,
            "finished": self.finished,
            "unanswered": self.unanswered,
        }


@contextmanager
def _stop_on_signals(control: RunControl) -> Iterator[None]:
    """Turn Ctrl-C and terminate into a stop request while requests are sent."""
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            if signal.getsignal(signum) != signal.SIG_IGN:
                previous[signum] = signal.signal(signum, control.request_stop)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler or signal.SIG_DFL)


def _should_keep_response(config: dict[str, Any], sample: dict[str, Any]) -> bool:
    setting = config.get("save_responses", False)
    if setting is True:
        return True
    if setting == "failures":
        return not sample["ok"] or sample.get("valid_output") is False
    if isinstance(setting, int):
        return setting > 0
    return False


def _invalid_output_count(samples: list[dict[str, Any]]) -> int:
    return sum(sample.get("valid_output") is False for sample in samples)


def _should_stop(config: dict[str, Any], model_result: dict[str, Any]) -> bool:
    stop_on = config.get("stop_on")
    if config.get("fail_fast") and stop_on is None:
        stop_on = "any-fail"
    if stop_on == "api-error":
        return decisions.model_has_api_error(model_result)
    if stop_on == "test-fail":
        return decisions.model_has_test_failure(model_result)
    if stop_on == "any-fail":
        return decisions.model_failed(model_result)
    return False


def _add_response_preview(sample: dict[str, Any], limit: int = 240) -> None:
    response = sample.get("response")
    if (sample["ok"] and sample.get("valid_output") is not False) or not response:
        return
    preview = " ".join(str(response).split())
    sample["response_preview"] = preview[:limit]


def _run_identity() -> dict[str, str] | None:
    """The GitHub Actions run this run is part of, read before any request.

    An incomplete or malformed identity is recorded as none, never guessed;
    attest then explains why the record is local.
    """
    try:
        return ci_identity(os.environ)
    except ValueError:
        return None


def _judge(sample: dict[str, Any], evaluator: dict[str, Any]) -> float:
    """Record on `sample` whether its reply passes `evaluator`; return the score.

    Prompt runs and test runs both judge a reply here.
    """
    response = sample.get("response", "")
    evaluation: dict[str, Any] = (
        evaluate_response(response, evaluator)
        if sample["ok"]
        else {"score": 0.0, "valid": False, "error": "request failed"}
    )
    score: float = evaluation["score"]
    sample["valid_output"] = evaluation["valid"]
    sample["evaluation_error"] = evaluation["error"]
    if sample["ok"]:
        consumer_evaluation = evaluate_consumer_response(response, evaluator)
        if consumer_evaluation is not None:
            sample["consumer_valid_output"] = consumer_evaluation["valid"]
            sample["contract_only_failure"] = (
                not evaluation["valid"] and consumer_evaluation["valid"]
            )
            sample["consumer_rejection"] = (
                evaluation["valid"] and not consumer_evaluation["valid"]
            )
            if sample["consumer_rejection"]:
                score = 0.0
                sample["valid_output"] = False
                sample["evaluation_error"] = "declared consumer rejected response"
        if (expected := golden_expected(evaluator)) is not None:
            sample["golden_expected"] = normalize_golden(expected)
            sample["golden_observed"] = normalize_golden(response)
            sample["golden_valid"] = evaluate_response(
                response, {"type": "golden", "expected": expected}
            )["valid"]
    parsing_policy = json_parsing_policy(evaluator)
    if parsing_policy:
        sample["json_parsing_policy"] = parsing_policy
    _add_response_preview(sample)
    return score


def _request_exception_sample(exc: Exception) -> dict[str, Any]:
    error = str(exc)
    if isinstance(exc, IncompatibleCatalogTypeError):
        category = "incompatible_catalog_type"
    elif any(
        token in error.casefold()
        for token in ("resolve", "network", "connection", "timeout")
    ):
        category = "network"
    else:
        category = "provider_error"
    return {
        "ok": False,
        "latency_seconds": 0.0,
        "ttft_seconds": None,
        "output_tokens_per_second": None,
        "input_tokens": None,
        "output_tokens": None,
        "response_chars": 0,
        "response": "",
        "error": error,
        "attempts": 1,
        "retry_count": 0,
        "retry_reasons": [],
        "failure_category": category,
    }


def _safe_client_run(
    client: Any, prompt: str, options: dict[str, Any]
) -> dict[str, Any]:
    try:
        reply: dict[str, Any] = client.run(prompt, options)
        return reply
    except Exception as exc:  # noqa: BLE001 - provider adapters may raise arbitrary errors
        return _request_exception_sample(exc)


class _UnavailableClient:
    def __init__(self, model: dict[str, Any], error: Exception):
        self.model = {"base_url": model.get("base_url")}
        self.error = error

    def run(self, _prompt: str, _options: dict[str, Any]) -> dict[str, Any]:
        return _request_exception_sample(self.error)


def _run_pool(
    client: Any,
    jobs: list[tuple[str, dict[str, Any], Any]],
    concurrency: int,
    on_sample: Callable[[dict[str, Any], Any], None],
    control: RunControl,
) -> None:
    """Send each `(prompt, options, tag)` job; hand each sample on as it finishes.

    Workers are daemon threads, so a stopped run does not wait for a hung one.
    """
    pending = deque(jobs)
    replies: queue.SimpleQueue[Any] = queue.SimpleQueue()

    def work() -> None:
        try:
            while not control.stop.is_set():
                try:
                    prompt, options, tag = pending.popleft()
                except IndexError:
                    break
                replies.put((_safe_client_run(client, prompt, options), tag))
        except BaseException as exc:  # noqa: BLE001 - raised again by the caller
            replies.put(exc)
        finally:
            replies.put(None)

    workers = min(concurrency, len(jobs))
    for _ in range(workers):
        threading.Thread(target=work, daemon=True).start()
    received = 0
    try:
        while workers:
            try:
                reply = replies.get(timeout=0.1)
            except queue.Empty:
                if time.monotonic() >= control.deadline:
                    break
                continue
            if reply is None:
                workers -= 1
            elif isinstance(reply, BaseException):
                raise reply
            else:
                received += 1
                on_sample(*reply)
                control.keep(reply[0])
    finally:
        # Nothing queued is sent once this returns, however it returns.
        unsent = 0
        with suppress(IndexError):
            while True:
                pending.popleft()
                unsent += 1
        if control.stop.is_set():
            control.unanswered += len(jobs) - unsent - received


class _ModelRun(NamedTuple):
    """What every request to one model shares."""

    client: Any
    model: dict[str, Any]
    control: RunControl
    report: Callable[[dict[str, Any], str], None]


def _execute(
    run: _ModelRun,
    jobs: list[tuple[dict[str, Any], dict[str, Any], int | None]],
    concurrency: int,
    config: dict[str, Any],
    on_complete: Callable[[dict[str, Any], dict[str, Any]], None] | None,
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []

    def record(sample: dict[str, Any], tag: tuple[dict[str, Any], int | None]) -> None:
        case, level = tag
        sample["case_id"] = case["id"]
        sample["quality_score"] = _judge(sample, case["evaluator"])
        if level is not None:
            sample["concurrency"] = level
        if not _should_keep_response(config, sample):
            sample.pop("response", None)
        samples.append(sample)
        if on_complete:
            on_complete(sample, case)

    _run_pool(
        run.client,
        [(case["prompt"], options, (case, level)) for case, options, level in jobs],
        concurrency,
        record,
        run.control,
    )
    return samples


def _run_warmups(
    run: _ModelRun,
    prompt: str,
    options: dict[str, Any],
    count: int,
    samples: list[dict[str, Any]],
) -> None:
    run.control.context["phase"] = "warmup"
    _run_pool(
        run.client,
        [(prompt, options, None)] * count,
        1,
        lambda sample, _tag: samples.append(sample),
        run.control,
    )
    run.control.context["phase"] = "measured"


class _Setup(NamedTuple):
    """What a run sends to every model, fixed before the first request."""

    config: dict[str, Any]
    # The config the fingerprints cover: its request is the one actually sent.
    provenance_config: dict[str, Any]
    profiles: list[dict[str, Any]]
    prompt: str
    request_options: dict[str, Any]
    warmups: int
    repetitions: int
    suite_repetitions: int
    concurrency: int
    timeout: float

    @property
    def request_total(self) -> int:
        """The measured requests each model gets."""
        if not self.profiles:
            return self.repetitions
        return sum(
            entry["requests_per_model"]
            for entry in profile_request_breakdown(
                self.profiles, self.suite_repetitions
            )
        )


def _run_prompt(run: _ModelRun, setup: _Setup) -> list[dict[str, Any]]:
    """The measured samples of a prompt run for one model."""
    config = setup.config
    evaluator = validation_evaluator(config.get("validation", {}))
    samples: list[dict[str, Any]] = []

    def record(sample: dict[str, Any], _tag: None) -> None:
        _judge(sample, evaluator)
        run.report(sample, config.get("prompt_name", "config-prompt"))
        if not _should_keep_response(config, sample):
            sample.pop("response", None)
        samples.append(sample)

    _run_pool(
        run.client,
        [(setup.prompt, setup.request_options, None)] * setup.repetitions,
        run_concurrency(config),
        record,
        run.control,
    )
    return samples


def _profile_summary(
    samples: list[dict[str, Any]], model: dict[str, Any]
) -> ModelSummary:
    summary = summarize(samples, model)
    summary["quality_score"] = (
        sum(sample["quality_score"] for sample in samples) / len(samples)
        if samples
        else 0
    )
    summary["valid_output_rate"] = (
        sum(bool(sample["valid_output"]) for sample in samples) / len(samples)
        if samples
        else 0
    )
    return summary


def _profile_progress_callback(
    callback: Callable[[dict[str, Any], str], None] | None,
    profile_name: str,
) -> Callable[[dict[str, Any], dict[str, Any]], None] | None:
    if callback is None:
        return None

    def report_case(sample: dict[str, Any], case: dict[str, Any]) -> None:
        suffix = (
            f"@c{sample['concurrency']}"
            if sample.get("concurrency") is not None
            else ""
        )
        callback(sample, f"{profile_name}/{case['id']}{suffix}")

    return report_case


def profile_requests(
    profile: dict[str, Any], repetitions: int
) -> list[tuple[int | None, list[dict[str, Any]]]]:
    """The cases one test sends, in order, as `(load level, cases)` groups.

    A test without load levels is one group whose level is None.
    """
    cases = profile["cases"]
    if "concurrency_levels" not in profile:
        return [(None, [case for case in cases for _ in range(repetitions)])]
    return [
        (level, [cases[index % len(cases)] for index in range(max(repetitions, level))])
        for level in profile["concurrency_levels"]
    ]


def _run_profiles(
    run: _ModelRun,
    setup: _Setup,
    warmup_samples: list[dict[str, Any]],
    keep_mistral_top_p: bool,
) -> list[dict[str, Any]]:
    config = setup.config
    results = []
    for profile in setup.profiles:
        progress_callback = _profile_progress_callback(run.report, profile["name"])
        options = profile_request_options(
            setup.request_options,
            profile,
            config.get("presets"),
            keep_mistral_top_p=keep_mistral_top_p,
        )
        if options.get("input_images"):
            options["_image_base_dir"] = config.get("_config_dir")
        run.control.context["profile"] = profile["name"]
        _run_warmups(
            run,
            profile["cases"][0]["prompt"],
            options,
            setup.warmups,
            warmup_samples,
        )
        groups = [
            (
                level,
                _execute(
                    run,
                    [(case, options, level) for case in cases],
                    1 if level is None else level,
                    config,
                    progress_callback,
                ),
            )
            for level, cases in profile_requests(profile, setup.suite_repetitions)
        ]
        samples = [sample for _, group in groups for sample in group]
        result = {
            "name": profile["name"],
            "description": profile["description"],
            "dataset_version": 1,
            "samples": samples,
            "summary": _profile_summary(samples, run.model),
        }
        if "concurrency_levels" in profile:
            result["by_concurrency"] = [
                {"concurrency": level, "summary": _profile_summary(group, run.model)}
                for level, group in groups
            ]
        results.append(result)
    return results


def _sample_cost(sample: dict[str, Any], model: dict[str, Any]) -> float | None:
    if sample.get("retry_count"):
        return None
    return estimate_sample_cost(sample, model)


def profile_request_breakdown(
    profiles: list[dict[str, Any]], repetitions: int
) -> list[dict[str, Any]]:
    breakdown = []
    for profile in profiles:
        groups = profile_requests(profile, repetitions)
        if "concurrency_levels" in profile:
            details = "load levels: " + ", ".join(
                f"c{level}={len(cases)}" for level, cases in groups
            )
        else:
            details = f"{len(profile['cases'])} cases x {repetitions} repetitions"
        breakdown.append(
            {
                "name": profile["name"],
                "requests_per_model": sum(len(cases) for _, cases in groups),
                "details": details,
            }
        )
    return breakdown


def require_passing_contract(config: dict[str, Any]) -> None:
    """Refuse a config whose validations or their fixtures do not hold up."""
    validate_config_validations(config)
    if contract_fixtures_declared(config) and not check_contract(config)["ok"]:
        raise ValueError(
            "validation fixtures failed; run --contract-check to inspect the contract"
        )


def require_measured_requests(
    config: dict[str, Any], profiles: list[dict[str, Any]]
) -> None:
    """Refuse a run in which a prompt or test would get no measured request."""
    if run_repetitions(config, profiles):
        return
    if not profiles:
        setting, unmeasured = "repetitions", "the prompt"
    else:
        setting = "suite_repetitions"
        unmeasured = ", ".join(
            profile["name"]
            for profile in profiles
            if not any(cases for _, cases in profile_requests(profile, 0))
        )
        if not unmeasured:
            return
    raise ValueError(
        f"'{setting}' is 0, so {unmeasured} would get no measured request; "
        "set it to 1 or more"
    )


def require_text_models(models: list[dict[str, Any]]) -> None:
    """Refuse a run with no model, or with one that does not generate text."""
    if not models:
        raise ValueError("model discovery returned no models")
    assert_text_smoke_models(models)


def _request_options(config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The request every model is sent, and the config the fingerprints cover."""
    presets = [str(preset) for preset in config.get("presets") or []]
    # Presets without a request expand onto an empty one, as the CLI, the MCP
    # server and the gate do; the default request applies only without either.
    request_options = dict(config.get("request", {} if presets else DEFAULT_REQUEST))
    if presets:
        request_options = expand_presets(request_options, presets)
    # Fingerprints must cover the options actually sent. Callers that already
    # expanded presets, such as the CLI, keep the same request object.
    provenance_config = config
    if config.get("request", DEFAULT_REQUEST) != request_options:
        provenance_config = {**config, "request": copy.deepcopy(request_options)}
    if request_options.get("input_images"):
        request_options = dict(request_options)
        request_options["_image_base_dir"] = config.get("_config_dir")
    return request_options, provenance_config


def _prepare_run(config: dict[str, Any], profile_selector: str | None) -> _Setup:
    """Check `config` and fix what the run sends, before any request."""
    require_passing_contract(config)
    warmups, repetitions, suite_repetitions = run_counts(config)
    concurrency = run_concurrency(config)
    timeout = float(config.get("timeout_seconds", 120))
    request_options, provenance_config = _request_options(config)
    profiles = selected_profiles(config, profile_selector)
    require_prompt_selection(config, profiles)
    require_measured_requests(config, profiles)
    prompt = config.get("prompt", "")
    if prompt is None:
        # Refused here, before any request: there is nothing to send or hash.
        if not profiles:
            raise ValueError("'prompt' must be a string, got null")
        prompt = ""
    return _Setup(
        config=config,
        provenance_config=provenance_config,
        profiles=profiles,
        prompt=prompt,
        request_options=request_options,
        warmups=warmups,
        repetitions=repetitions,
        suite_repetitions=suite_repetitions,
        concurrency=concurrency,
        timeout=timeout,
    )


def _price_models(
    config: dict[str, Any], control: RunControl
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Resolve and price the run's models; refuse the ones it may not send to."""
    from . import plan as planning

    if control.resolved:
        resolved, discovery_notes = control.resolved
    else:
        discovery_notes = []
        resolved = resolve_models(config, notes=discovery_notes, today=control.today)
    pricing_resolution = resolve_pricing(resolved, {"today": control.today})
    models = pricing_resolution["models"]
    if config.get("require_current_pricing"):
        coverage = pricing_coverage_report(
            models, control.today, require_current_pricing=True
        )
        if not coverage["enforcement_ok"]:
            raise ValueError(planning.COVERAGE_REFUSAL)
    require_text_models(models)
    return pricing_resolution, discovery_notes


def _sample_reporter(
    progress: Callable[[dict[str, Any]], None] | None,
    model: dict[str, Any],
    request_total: int,
) -> Callable[[dict[str, Any], str], None]:
    """Report each of one model's finished requests to `progress`, numbered."""
    completed_requests = 0

    def report_sample(sample: dict[str, Any], phase: str) -> None:
        nonlocal completed_requests
        completed_requests += 1
        if progress:
            progress(
                {
                    "type": "request_complete",
                    "request_index": completed_requests,
                    "request_total": request_total,
                    "phase": phase,
                    "status": "ok" if sample["ok"] else "error",
                    "input_tokens": sample.get("input_tokens"),
                    "output_tokens": sample.get("output_tokens"),
                    "estimated_cost_usd": _sample_cost(sample, model),
                    "error": redact_secrets(sample.get("error")),
                    "valid_output": sample.get("valid_output"),
                    "evaluation_error": redact_secrets(sample.get("evaluation_error")),
                    "json_parsing_policy": sample.get("json_parsing_policy"),
                    "response_preview": redact_secrets(sample.get("response_preview")),
                }
            )

    return report_sample


def _model_result(
    run: _ModelRun, setup: _Setup, keep_mistral_top_p: bool
) -> dict[str, Any]:
    """Send one model its warmups and measured requests and summarize them."""
    model = run.model
    warmup_samples: list[dict[str, Any]] = []
    profile_results: list[dict[str, Any]] = []
    if setup.profiles:
        profile_results = _run_profiles(run, setup, warmup_samples, keep_mistral_top_p)
        samples = [
            sample
            for profile_result in profile_results
            for sample in profile_result["samples"]
        ]
    else:
        _run_warmups(
            run, setup.prompt, setup.request_options, setup.warmups, warmup_samples
        )
        samples = _run_prompt(run, setup)
    model_result = {
        "name": result_model_name(model),
        "model": model["model"],
        "provider": model.get("provider", "openai_compatible"),
        # What the provider said answered, warmups included; never inferred.
        "observed_model": observed_model(
            sample.get("observed_model") for sample in [*samples, *warmup_samples]
        ),
        "base_url": run.client.model["base_url"],
        **foundry_route_keys(model),
        "capabilities": model.get("capabilities", {}),
        "context_length": model.get("context_length"),
        "max_output_tokens": model.get("max_output_tokens"),
        "catalog_metadata": model.get("catalog_metadata"),
        "samples": samples,
        "summary": summarize(samples, model),
        "warmup_summary": summarize(warmup_samples, model),
    }
    if setup.profiles:
        model_result["profiles"] = profile_results
    return model_result


def _model_complete(model_result: dict[str, Any]) -> dict[str, Any]:
    """The progress event for a model that has been sent everything."""
    return {
        "type": "model_complete",
        "model": model_result["model"],
        **{
            key: model_result["summary"][key]
            for key in (
                "requests",
                "successful",
                "failed",
                "input_tokens",
                "output_tokens",
                "estimated_cost_usd",
            )
        },
        "invalid_outputs": _invalid_output_count(model_result["samples"]),
    }


def _run_models(
    setup: _Setup,
    models: list[dict[str, Any]],
    control: RunControl,
    progress: Callable[[dict[str, Any]], None] | None,
    stoppable: bool,
) -> list[dict[str, Any]]:
    """The results of the models the run reached, in order."""
    request_total = setup.request_total
    control.planned = len(models) * (
        request_total + setup.warmups * max(len(setup.profiles), 1)
    )
    keep_mistral_top_p = needs_mistral_top_p(models)
    models_result: list[dict[str, Any]] = []
    for model_index, model in enumerate(models, 1):
        if control.stop.is_set() and models_result:
            break
        control.context = {
            "model": model["model"],
            "provider": model.get("provider", "openai_compatible"),
            "phase": "measured",
        }
        if progress:
            progress(
                {
                    "type": "model_start",
                    "model_index": model_index,
                    "model_total": len(models),
                    "provider": model.get("provider", "openai_compatible"),
                    "model": model["model"],
                    "request_total": request_total,
                }
            )
        client: Any
        try:
            client = create_client(model, setup.timeout)
        except (OSError, ValueError) as exc:
            client = _UnavailableClient(model, exc)
        if stoppable:
            client.stop = control.stop
        run = _ModelRun(
            client, model, control, _sample_reporter(progress, model, request_total)
        )
        model_result = _model_result(run, setup, keep_mistral_top_p)
        models_result.append(model_result)
        if progress:
            progress(_model_complete(model_result))
        if _should_stop(setup.config, model_result):
            break
    return models_result


def run_benchmark(
    config: dict[str, Any],
    profile_selector: str | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    selection: Mapping[str, Any] | None = None,
    control: RunControl | None = None,
) -> Result:
    """Run the benchmark and return its result.

    `selection` names the run flags that shaped `config`: `prompt`, `tests`,
    `environment`, `migration_check` and `smoke`. The result records it, with
    how many times each prompt was sent, so a gate can tell which selection the
    run checked; it holds names only, never values. The result also records
    the GitHub Actions run it ran in, if any.

    `control` is `paid_run`'s; with it, a stop request ends the run early.
    """
    identity = _run_identity()
    setup = _prepare_run(config, profile_selector)
    stoppable = control is not None
    control = control or RunControl()
    control.keep_response = functools.partial(_should_keep_response, config)
    pricing_resolution, discovery_notes = _price_models(config, control)
    models_result = _run_models(
        setup, pricing_resolution["models"], control, progress, stoppable
    )
    outcome = _Outcome(models_result, pricing_resolution, discovery_notes)
    return _build_result(setup, outcome, selection, identity, control)


class _Outcome(NamedTuple):
    """What the run resolved and got back."""

    models_result: list[dict[str, Any]]
    pricing_resolution: dict[str, Any]
    discovery_notes: list[dict[str, str]]


def _settings(setup: _Setup) -> dict[str, Any]:
    settings = {
        "repetitions": setup.repetitions,
        "warmups": setup.warmups,
        "concurrency": setup.concurrency,
        "timeout_seconds": setup.timeout,
        "request": request_without_notes(setup.request_options),
        "profiles": [profile["name"] for profile in setup.profiles],
        "suite_repetitions": setup.suite_repetitions,
    }
    if is_preset_limit(setup.request_options, setup.config.get("presets")):
        settings["preset_output_limit"] = True
    return settings


def _totals(
    models_result: list[dict[str, Any]], cancelled: dict[str, Any] | None
) -> Totals:
    """The result's token, cost and coverage totals, warmups included."""
    every_summary = [
        model[summary]
        for model in models_result
        for summary in ("summary", "warmup_summary")
    ]
    summaries = [summary for summary in every_summary if summary["requests"] > 0]
    costs = [summary["estimated_cost_usd"] for summary in summaries]
    known_costs = [
        summary["priced_cost_usd"]
        for summary in summaries
        if summary["priced_cost_usd"] is not None
    ]
    cost_confidence = (
        "complete"
        if all(cost is not None for cost in costs)
        else "partial"
        if known_costs
        else "unknown"
    )
    if cancelled and cost_confidence == "complete":
        cost_confidence = "partial"  # an unanswered request may still be billed
    return {
        "total_input_tokens": sum(summary["input_tokens"] for summary in every_summary),
        "total_output_tokens": sum(
            summary["output_tokens"] for summary in every_summary
        ),
        "total_estimated_cost_usd": (
            sum(known_costs) if cost_confidence == "complete" else None
        ),
        "priced_cost_usd": sum(known_costs) if known_costs else None,
        "cost_confidence": cost_confidence,
        "cost_coverage": {
            field: sum(summary["cost_coverage"][field] for summary in summaries)
            for field in (
                "known_requests",
                "missing_usage_requests",
                "missing_price_requests",
                "unobserved_retry_requests",
            )
        },
        "usage_coverage": {
            field: sum(summary["usage_coverage"][field] for summary in summaries)
            for field in ("input_tokens", "output_tokens")
        },
        "unpriced_models": [
            {
                "name": model["name"],
                "provider": model["provider"],
                "model": model["model"],
            }
            for model in models_result
            if any(
                model[summary]["cost_coverage"]["missing_price_requests"] > 0
                for summary in ("summary", "warmup_summary")
            )
        ],
    }


def _pricing_evidence(setup: _Setup, outcome: _Outcome, today: date) -> PricingEvidence:
    """The prices the run used, what they cover and what the fingerprints name."""
    resolution = outcome.pricing_resolution
    models = resolution["models"]
    require_current = bool(setup.config.get("require_current_pricing"))
    return {
        "pricing_ledger": resolution["ledger"],
        "pricing_fingerprint": resolution["fingerprint"],
        "provenance": provenance(
            setup.provenance_config,
            models,
            resolution["fingerprint"],
            setup.profiles,
        ),
        "pricing_warnings": pricing_freshness_report(
            models, today, enforce_override_freshness=require_current
        )["warnings"],
        "pricing_coverage": pricing_coverage_report(
            models, today, require_current_pricing=require_current
        ),
    }


def _source_config(config: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """The config as the result records it, redacted."""
    source = config_without_notes(config)
    if settings.get("preset_output_limit"):
        # A load of a copy lets the preset fill the limit again, not read it as yours.
        source.get("request", {}).pop("max_output_tokens", None)
    redacted: dict[str, Any] = redact_secrets(source)
    return redacted


def _build_result(
    setup: _Setup,
    outcome: _Outcome,
    selection: Mapping[str, Any] | None,
    identity: dict[str, str] | None,
    control: RunControl,
) -> Result:
    """The redacted result of a finished or stopped run: totals, evidence and decision."""
    config = setup.config
    prompt = setup.prompt
    settings = _settings(setup)
    cancelled = control.cancelled()
    facts: RunFacts = {
        "schema_version": 1,
        "run_id": control.run_id,
        "timestamp": clock.now_utc().isoformat(),
        "benchmark": benchmark_name(config),
        "prompt_name": config.get("prompt_name"),
        "prompt_sha256": hashlib.sha256(
            prompt.encode("utf-8", "surrogatepass")
        ).hexdigest(),
        "prompt_chars": len(prompt),
        "settings": settings,
        "selection": {
            "prompt": None,
            "tests": None,
            "environment": None,
            "migration_check": False,
            "smoke": False,
            **(selection or {}),
            "repetitions": run_repetitions(config, setup.profiles),
        },
        "ci": identity,
        "environment": {
            "hostname": platform.node(),
            "python": platform.python_version(),
        },
        "models": outcome.models_result,
        **_pricing_evidence(setup, outcome, control.today),
        "configuration_warnings": [
            *preset_warnings(config, outcome.pricing_resolution["models"]),
            *outcome.discovery_notes,
        ],
        "source_config": _source_config(config, settings),
        **_totals(outcome.models_result, cancelled),
    }
    result = cast("Result", facts)  # the optional keys and the verdict follow
    if cancelled:
        result["cancelled"] = cancelled
    if config.get("_source_config_path"):
        result["source_config_path"] = config["_source_config_path"]
    if config.get("_source_sha256"):
        result["source_config_sha256"] = config["_source_sha256"]
    result["decision"] = build_decision(result)
    result["selection_sha256"] = selection_fingerprint(
        decisions.selection_record(result["selection"])
    )
    return redact_result(result)


def redact_result(result: Result) -> Result:
    """`result` with secret-like values and base URLs masked, except its run identity.

    A well-formed `ci` holds names and numbers that github_actions checks
    field by field, never a token; redacting it would turn a repository such
    as acme/sk-app into one no record can name.
    """
    redacted: dict[str, Any] = mask_base_urls(redact_secrets(result))
    if valid_ci_identity(result.get("ci")):
        redacted["ci"] = dict(cast("dict[str, str]", result["ci"]))
    return cast("Result", redacted)


# The longest config name in a result file name. With the timestamp, run ID and
# suffix it stays under the 255 bytes a file system allows.


_FILE_NAME_CHARS = 100


def _file_stem(timestamp: str, benchmark: str, run_id: str) -> str:
    stamp = timestamp.replace(":", "").replace("+00:00", "Z")
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", benchmark).strip("-")
    stem = f"{stamp}-{name[:_FILE_NAME_CHARS]}-{run_id[:8]}"
    # Replies are redacted: a name that reads like a key would name no file.
    return stem if redact_secrets(stem) == stem else f"{stamp}-{run_id[:8]}"


def save_result(result: Result, output_dir: Path) -> Path:
    result = redact_result(result)
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_dir.chmod(0o700)
    stem = _file_stem(result["timestamp"], result["benchmark"], result["run_id"])
    path = output_dir / f"{stem}.json"
    _write_private(path, json.dumps(result, indent=2) + "\n")
    _write_private(path.with_suffix(".md"), reporting.report(result))
    _write_private(
        path.with_suffix(".summary.md"),
        "\n".join(reporting.executive_summary(result)).strip() + "\n",
    )
    return path


def _write_private(path: Path, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    # Only a file created above is removed: an existing one raised already.
    try:
        # A lone surrogate in a name must not lose a paid result.
        with os.fdopen(descriptor, "w", errors="backslashreplace") as file:
            file.write(content)
    except BaseException:
        # A cut-off file must not pass for a result.
        with suppress(OSError):
            path.unlink()
        raise


def paid_run(
    config: dict[str, Any],
    output_dir: Path,
    *,
    save: bool = True,
    profile_selector: str | None = None,
    selection: Mapping[str, Any] | None = None,
    resolved: tuple[list[dict[str, Any]], list[dict[str, str]]] | None = None,
    today: date | None = None,
) -> tuple[Result, Path | None]:
    """The one way to a paid run: check the budget, lock, run and save.

    Each finished request is appended
    to a partial file, deleted once the result is saved. Raises `RunStopped`
    after a signal and `SaveFailed` when the result cannot be written; both
    carry the redacted result.
    """
    from . import plan as planning

    require_supported_providers(config)
    require_measured_requests(config, selected_profiles(config, profile_selector))
    today = today or clock.today_utc()
    if resolved is None:
        notes: list[dict[str, str]] = []
        resolved = (resolve_models(config, notes=notes, today=today), notes)
    planning.check_budget(
        planning.config_with_profiles(config, profile_selector), resolved[0], today
    )
    control = RunControl(resolved=resolved, today=today)
    path = None
    with benchmark_run_lock(output_dir, create=save):
        partial = None
        if save:
            stem = _file_stem(
                clock.now_utc().isoformat(),
                benchmark_name(config),
                control.run_id,
            )
            # Opened before any request, so it also proves the folder is writable.
            partial = PrivateLines(output_dir / f"{stem}.partial.jsonl")
            control.partial = partial
        try:
            with _stop_on_signals(control):
                result = redact_result(
                    run_benchmark(
                        config,
                        profile_selector=profile_selector,
                        selection=selection,
                        control=control,
                    )
                )
                if partial:
                    try:
                        path = save_result(result, output_dir)
                    except Exception as exc:
                        # A partial file that stopped early is no copy to point to.
                        whole = control.partial and control.finished
                        raise SaveFailed(
                            result,
                            partial.path if whole else None,
                            exc,
                            control.signum,
                        ) from exc
        except SaveFailed:
            raise  # it names the partial file itself
        except BaseException:
            if control.partial and control.finished:
                print(
                    f"Finished requests are kept in {control.partial.path}",
                    file=sys.stderr,
                )
            raise
        finally:
            if partial:
                partial.close(keep=path is None and control.finished > 0)
    if control.signum is not None:
        raise RunStopped(control.signum, result, path)
    return result, path

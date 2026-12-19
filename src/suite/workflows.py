from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import urlsplit

from .errors import SuiteError
from .models import (
    App,
    PullRequest,
    PullRequestResult,
    WorkflowIssue,
    WorkflowResult,
)

GH_TIMEOUT = 30
GH_LOG_TIMEOUT = 60
MAX_SUMMARY = 200
MAX_LINE_DETAIL = 240
MAX_DETAIL = 800
MAX_DETAIL_LINES = 4
MAX_ANNOTATED_JOBS = 3
MAX_GH_ERROR_LINES = 5
_PR_JSON_FIELDS = "number,title,url,author,headRefName,baseRefName,isDraft"

_FAILED_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "startup_failure", "action_required"}
)
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SCP_REMOTE_RE = re.compile(
    r"^(?:[^@/\s]+@)?github\.com:(?P<path>[^\s]+)$", re.IGNORECASE
)
_LOG_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+\s*")
_FORCED_ERROR_RE = re.compile(
    r"::error(?:\s+[^:]*)?::|##\[error\]", re.IGNORECASE
)
_ERROR_RE = re.compile(
    r"\berror\b|\bfailed\b|\bfailure\b|assertionerror|traceback|"
    r"\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b|\bfatal\b|"
    r"\bnpm ERR!|\berror TS\d+|\bpanic\b",
    re.IGNORECASE,
)
_GENERIC_ERROR_RE = re.compile(
    r"process completed with exit code", re.IGNORECASE
)
_SKIP_LOG_RE = re.compile(
    r"^(?:##\[(?:group|endgroup)\]|post job cleanup\b|"
    r"cleaning up orphan processes\b|remaining orphan processes\b)",
    re.IGNORECASE,
)
_CHECK_RUN_ID_RE = re.compile(r"/check-runs/(\d+)(?:$|[/?#])")


@dataclass(frozen=True, slots=True)
class _FailedJob:
    name: str
    step: str | None = None
    check_run_id: str | None = None


class _GhError(Exception):
    """An error reported by the GitHub CLI."""


def github_repo(remote: str | None) -> str | None:
    """Return ``owner/repo`` for a GitHub remote URL, or ``None``."""
    if not remote:
        return None
    value = remote.strip()
    if not value:
        return None

    scp_match = _SCP_REMOTE_RE.match(value)
    if scp_match:
        path = scp_match.group("path")
    else:
        parsed = urlsplit(value)
        if parsed.scheme not in ("https", "http", "ssh", "git"):
            return None
        if (parsed.hostname or "").lower() != "github.com":
            return None
        path = parsed.path

    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [part for part in path.split("/") if part]
    if len(parts) != 2:
        return None
    return f"{parts[0]}/{parts[1]}"


def ensure_gh_authenticated() -> None:
    """Fail with a useful message unless ``gh`` can talk to GitHub."""
    try:
        result = subprocess.run(
            ["gh", "auth", "status", "--hostname", "github.com"],
            check=False,
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise SuiteError(
            "gh is not installed or not on PATH; install the GitHub CLI "
            "and run `gh auth login`"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SuiteError("gh auth status timed out") from exc
    except OSError as exc:
        raise SuiteError(f"could not run gh: {exc}") from exc

    if result.returncode != 0:
        raise SuiteError(
            "gh is not authenticated; run `gh auth login` and retry"
        )


def check_private(app: App) -> bool:
    """Best-effort check whether an application's GitHub repo is private."""
    repo = github_repo(app.remote)
    if repo is None:
        return False
    try:
        payload = _gh_json("repo", "view", repo, "--json", "isPrivate")
    except _GhError:
        return False
    if isinstance(payload, Mapping):
        return cast(Mapping[str, Any], payload).get("isPrivate") is True
    return False


def check_pull_requests(app: App) -> PullRequestResult:
    """List all open pull requests for one application."""
    if app.kind == "misc":
        return PullRequestResult()
    repo = github_repo(app.remote)
    if repo is None:
        return PullRequestResult()
    try:
        payload = _gh_json(
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            "1000",
            "--json",
            _PR_JSON_FIELDS,
        )
    except _GhError as exc:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        first = lines[0] if lines else "unknown error"
        return PullRequestResult(
            state="error",
            repo=repo,
            message=_shorten(first, MAX_SUMMARY),
        )
    pull_requests = _parse_pull_requests(payload)
    if pull_requests is None:
        return PullRequestResult(
            state="error",
            repo=repo,
            message="gh returned an unexpected pull request list",
        )
    return PullRequestResult(
        state="ok",
        count=len(pull_requests),
        repo=repo,
        pull_requests=pull_requests,
    )


def merge_pull_request(repo: str, number: int) -> None:
    """Merge an open pull request."""
    try:
        _gh("pr", "merge", str(number), "--repo", repo, "--merge")
    except _GhError as exc:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        first = lines[0] if lines else "unknown error"
        raise SuiteError(
            f"could not merge pull request #{number}: "
            f"{_shorten(first, MAX_SUMMARY)}"
        ) from exc


def _parse_pull_requests(
    payload: object,
) -> tuple[PullRequest, ...] | None:
    if not isinstance(payload, list):
        return None
    pull_requests: list[PullRequest] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            return None
        data = cast(Mapping[str, Any], entry)
        number = data.get("number")
        title = data.get("title")
        url = data.get("url")
        head = data.get("headRefName")
        base = data.get("baseRefName")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or not isinstance(title, str)
            or not isinstance(url, str)
            or not isinstance(head, str)
            or not isinstance(base, str)
        ):
            return None
        author = "unknown"
        raw_author = data.get("author")
        if isinstance(raw_author, Mapping):
            login = cast(Mapping[str, Any], raw_author).get("login")
            if isinstance(login, str) and login:
                author = login
        pull_requests.append(
            PullRequest(
                number=number,
                title=title,
                url=url,
                author=author,
                head=head,
                base=base,
                draft=data.get("isDraft") is True,
            )
        )
    return tuple(pull_requests)


def check_workflows(app: App, *, branch: str | None = None) -> WorkflowResult:
    """Check the latest GitHub workflow runs for one application."""
    if app.kind == "misc":
        return WorkflowResult()
    repo = github_repo(app.remote)
    if repo is None:
        return WorkflowResult()
    try:
        return _check_workflows(repo, branch=branch)
    except _GhError as exc:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        first = lines[0] if lines else "unknown error"
        return WorkflowResult(
            state="error",
            repo=repo,
            issues=(
                WorkflowIssue(
                    summary=_shorten(
                        f"could not check workflows: {first}", MAX_SUMMARY
                    ),
                    details=_cap_details(lines[1:]),
                ),
            ),
        )


def _check_workflows(repo: str, *, branch: str | None) -> WorkflowResult:
    selected_branch = branch or _default_branch(repo)
    payload = _gh_json(
        "run",
        "list",
        "--repo",
        repo,
        "--branch",
        selected_branch,
        "--limit",
        "100",
        "--json",
        (
            "workflowName,displayTitle,conclusion,status,"
            "databaseId,createdAt,url"
        ),
    )
    latest = _latest_runs(payload)
    if not latest:
        return WorkflowResult(repo=repo)

    failed: list[tuple[str, Mapping[str, Any]]] = []
    running: list[str] = []
    for name in sorted(latest):
        run = latest[name]
        conclusion = str(run.get("conclusion") or "").lower()
        status = str(run.get("status") or "").lower()
        if conclusion in _FAILED_CONCLUSIONS:
            failed.append((name, run))
        elif status and status != "completed":
            running.append(status)

    if failed:
        issues = tuple(_failure_issue(repo, name, run) for name, run in failed)
        return WorkflowResult(state="failed", repo=repo, issues=issues)

    if running:
        return WorkflowResult(state="running", repo=repo)

    return WorkflowResult(state="ok", repo=repo)


def _latest_runs(payload: object) -> dict[str, Mapping[str, Any]]:
    if not isinstance(payload, list):
        raise _GhError("gh returned an unexpected workflow run list")
    latest: dict[str, Mapping[str, Any]] = {}
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        run = cast(Mapping[str, Any], item)
        name = str(run.get("workflowName") or "workflow")
        created = str(run.get("createdAt") or "")
        previous = latest.get(name)
        if previous is None or created > str(previous.get("createdAt") or ""):
            latest[name] = run
    return latest


def _default_branch(repo: str) -> str:
    payload = _gh_json("repo", "view", repo, "--json", "defaultBranchRef")
    if isinstance(payload, Mapping):
        ref = cast(Mapping[str, Any], payload).get("defaultBranchRef")
        if isinstance(ref, Mapping):
            name = cast(Mapping[str, Any], ref).get("name")
            if isinstance(name, str) and name:
                return name
    raise _GhError("could not determine the default branch")


def _failure_issue(
    repo: str, workflow: str, run: Mapping[str, Any]
) -> WorkflowIssue:
    run_id = str(run.get("databaseId") or "")
    url = str(run.get("url") or "")
    conclusion = str(run.get("conclusion") or "failed").lower()
    failed_jobs = _failed_jobs(repo, run_id)
    if failed_jobs:
        job = failed_jobs[0]
        location = f"{job.name} / {job.step}" if job.step else job.name
        message = f"{workflow} failed in {location}"
    elif conclusion != "failure":
        message = f"{workflow} failed ({conclusion.replace('_', ' ')})"
    else:
        message = f"{workflow} failed"

    candidates: list[str] = []
    candidates.extend(_run_annotations(repo, failed_jobs))
    candidates.extend(_failure_log_details(repo, run_id))
    return WorkflowIssue(
        summary=_shorten(message, MAX_SUMMARY),
        details=_cap_details(candidates),
        run_id=run_id or None,
        url=url or None,
    )


def _failed_jobs(repo: str, run_id: str) -> tuple[_FailedJob, ...]:
    if not run_id:
        return ()
    try:
        payload = _gh_json(
            "api",
            f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100",
        )
    except _GhError:
        return ()
    if not isinstance(payload, Mapping):
        return ()
    jobs = cast(Mapping[str, Any], payload).get("jobs")
    if not isinstance(jobs, list):
        return ()

    failed: list[_FailedJob] = []
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        job = cast(Mapping[str, Any], item)
        job_conclusion = str(job.get("conclusion") or "").lower()
        if job_conclusion not in _FAILED_CONCLUSIONS:
            continue
        job_name = str(job.get("name") or "job")
        step_name: str | None = None
        steps = job.get("steps")
        if isinstance(steps, list):
            for step_item in steps:
                if not isinstance(step_item, Mapping):
                    continue
                step = cast(Mapping[str, Any], step_item)
                step_conclusion = str(step.get("conclusion") or "").lower()
                if step_conclusion in _FAILED_CONCLUSIONS:
                    step_name = str(step.get("name") or "step")
                    break
        check_run_url = str(job.get("check_run_url") or "")
        match = _CHECK_RUN_ID_RE.search(check_run_url)
        check_run_id = match.group(1) if match else None
        failed.append(_FailedJob(job_name, step_name, check_run_id))
    return tuple(failed)


def _run_annotations(repo: str, failed_jobs: Sequence[_FailedJob]) -> list[str]:
    details: list[str] = []
    for job in failed_jobs[:MAX_ANNOTATED_JOBS]:
        if not job.check_run_id:
            continue
        try:
            payload = _gh_json(
                "api",
                f"repos/{repo}/check-runs/{job.check_run_id}/annotations",
            )
        except _GhError:
            continue
        if not isinstance(payload, list):
            continue
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            annotation = cast(Mapping[str, Any], item)
            level = str(annotation.get("annotation_level") or "failure").lower()
            if level not in ("failure", "warning"):
                continue
            text = _format_annotation(annotation)
            if text:
                details.append(text)
    return details


def _format_annotation(annotation: Mapping[str, Any]) -> str | None:
    message = _clean_text(str(annotation.get("message") or ""))
    title = _clean_text(str(annotation.get("title") or ""))
    if _GENERIC_ERROR_RE.search(message):
        message = ""
    if _GENERIC_ERROR_RE.search(title):
        title = ""
    if title and title.casefold() not in message.casefold():
        text = f"{title}: {message}" if message else title
    else:
        text = message
    if not text:
        return None
    path = str(annotation.get("path") or "").strip()
    line = annotation.get("start_line") or annotation.get("end_line")
    if path:
        location = f"{path}:{line}" if line else path
        text = f"{text} ({location})"
    return text


def _failure_log_details(repo: str, run_id: str) -> list[str]:
    if not run_id:
        return []
    try:
        output = _gh(
            "run",
            "view",
            run_id,
            "--repo",
            repo,
            "--log-failed",
            timeout=GH_LOG_TIMEOUT,
        )
    except _GhError:
        return []
    return _log_details(output)


def _log_details(output: str) -> list[str]:
    forced: list[str] = []
    errors: list[str] = []
    tail: list[str] = []
    for raw in output.splitlines():
        line = _clean_log_line(raw)
        if not line or _SKIP_LOG_RE.search(line):
            continue
        if _GENERIC_ERROR_RE.search(line):
            continue
        tail.append(line)
        tail = tail[-MAX_DETAIL_LINES:]
        match = _FORCED_ERROR_RE.search(line)
        if match:
            message = line[match.end() :].strip()
            if message and not _GENERIC_ERROR_RE.search(message):
                forced.append(message)
            continue
        if _ERROR_RE.search(line):
            errors.append(line)
    if forced or errors:
        return _dedupe(forced + errors[-MAX_DETAIL_LINES:])
    return _dedupe(tail[-MAX_DETAIL_LINES:])


def _clean_log_line(raw: str) -> str:
    line = _ANSI_RE.sub("", raw).strip()
    if "\t" in line:
        line = line.rsplit("\t", 1)[-1].strip()
    line = _LOG_TIMESTAMP_RE.sub("", line).strip()
    return _clean_text(line)


def _dedupe(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = _clean_text(item)
        if not text or _GENERIC_ERROR_RE.search(text):
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _cap_details(candidates: Sequence[str]) -> tuple[str, ...]:
    details: list[str] = []
    seen: set[str] = set()
    remaining = MAX_DETAIL
    for candidate in candidates:
        if len(details) >= MAX_DETAIL_LINES or remaining < 4:
            break
        text = _clean_text(candidate)
        if not text or _GENERIC_ERROR_RE.search(text):
            continue
        key = text.casefold()
        if key in seen:
            continue
        limit = min(MAX_LINE_DETAIL, remaining)
        if len(text) > limit:
            text = _shorten(text, limit)
        if not text:
            break
        seen.add(key)
        details.append(text)
        remaining -= len(text)
    return tuple(details)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _shorten(text: str, limit: int = MAX_DETAIL) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 3)].rstrip() + "..."


def _gh_json(*args: str) -> object:
    output = _gh(*args)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise _GhError("gh returned invalid JSON") from exc


def _gh(*args: str, timeout: int = GH_TIMEOUT) -> str:
    try:
        result = subprocess.run(
            ["gh", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise _GhError("gh is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise _GhError("gh command timed out") from exc
    except OSError as exc:
        raise _GhError(str(exc)) from exc

    if result.returncode != 0:
        lines = _error_lines(result.stderr) or _error_lines(result.stdout)
        if not lines:
            lines = [f"gh exited with status {result.returncode}"]
        raise _GhError("\n".join(lines[:MAX_GH_ERROR_LINES]))
    return result.stdout


def _error_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines():
        line = _clean_text(raw)
        if line:
            lines.append(_shorten(line, MAX_DETAIL))
    return lines

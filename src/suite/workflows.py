from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from .errors import SuiteError
from .models import App, WorkflowIssue, WorkflowResult

GH_TIMEOUT = 30
GH_LOG_TIMEOUT = 60
MAX_DETAIL = 400

_FAILED_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "startup_failure", "action_required"}
)
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SCP_REMOTE_RE = re.compile(
    r"^(?:[^@/\s]+@)?github\.com:(?P<path>[^\s]+)$", re.IGNORECASE
)
_LOG_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+\s*")
_FORCED_ERROR_RE = re.compile(r"::error::|##\[error\]", re.IGNORECASE)
_ERROR_RE = re.compile(
    r"\berror\b|\bfailed\b|\bfailure\b|assertionerror|traceback|exception"
    r"|\bfatal\b",
    re.IGNORECASE,
)
_GENERIC_ERROR_RE = re.compile(
    r"process completed with exit code", re.IGNORECASE
)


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
        return WorkflowResult(
            state="error",
            repo=repo,
            issues=(
                WorkflowIssue(summary=f"could not check workflows: {exc}"),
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
    failed_step = _failed_step(repo, run_id)
    if failed_step:
        message = f"{workflow} failed in {failed_step}"
    elif conclusion != "failure":
        message = f"{workflow} failed ({conclusion.replace('_', ' ')})"
    else:
        message = f"{workflow} failed"
    excerpt = _failure_log_line(repo, run_id)
    if excerpt:
        message = f"{message}: {excerpt}"
    return WorkflowIssue(
        summary=_shorten(message, MAX_DETAIL),
        run_id=run_id or None,
        url=url or None,
    )


def _failed_step(repo: str, run_id: str) -> str | None:
    if not run_id:
        return None
    try:
        payload = _gh_json(
            "run", "view", run_id, "--repo", repo, "--json", "jobs"
        )
    except _GhError:
        return None
    if not isinstance(payload, Mapping):
        return None
    jobs = cast(Mapping[str, Any], payload).get("jobs")
    if not isinstance(jobs, list):
        return None

    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        job = cast(Mapping[str, Any], item)
        job_conclusion = str(job.get("conclusion") or "").lower()
        if job_conclusion not in _FAILED_CONCLUSIONS:
            continue
        job_name = str(job.get("name") or "job")
        steps = job.get("steps")
        if isinstance(steps, list):
            for step_item in steps:
                if not isinstance(step_item, Mapping):
                    continue
                step = cast(Mapping[str, Any], step_item)
                step_conclusion = str(step.get("conclusion") or "").lower()
                if step_conclusion in _FAILED_CONCLUSIONS:
                    step_name = str(step.get("name") or "step")
                    return f"{job_name} / {step_name}"
        return job_name
    return None


def _failure_log_line(repo: str, run_id: str) -> str | None:
    if not run_id:
        return None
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
        return None
    return _error_line(output)


def _error_line(output: str) -> str | None:
    forced: str | None = None
    fallback: str | None = None
    for raw in output.splitlines():
        line = _ANSI_RE.sub("", raw).strip()
        if not line:
            continue
        if "\t" in line:
            line = line.rsplit("\t", 1)[-1].strip()
        line = _LOG_TIMESTAMP_RE.sub("", line).strip()
        if not line:
            continue
        match = _FORCED_ERROR_RE.search(line)
        if match:
            message = line[match.end() :].strip()
            if message and not _GENERIC_ERROR_RE.search(message):
                forced = message
            continue
        if _GENERIC_ERROR_RE.search(line):
            continue
        if _ERROR_RE.search(line):
            fallback = line
    chosen = forced or fallback
    if chosen is None:
        return None
    return re.sub(r"\s+", " ", chosen).strip()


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
        message = _first_line(result.stderr) or _first_line(result.stdout)
        raise _GhError(message or f"gh exited with status {result.returncode}")
    return result.stdout


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return ""

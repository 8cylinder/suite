from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Literal

import pytest

from suite import workflows
from suite.errors import SuiteError
from suite.models import App
from suite.workflows import (
    check_workflows,
    ensure_gh_authenticated,
    github_repo,
)


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://github.com/owner/repo.git", "owner/repo"),
        ("https://github.com/owner/repo", "owner/repo"),
        ("http://github.com/owner/repo/", "owner/repo"),
        ("git@github.com:owner/repo.git", "owner/repo"),
        ("ssh://git@github.com/owner/repo.git", "owner/repo"),
        ("git://github.com/owner/repo.git", "owner/repo"),
        ("git@gitlab.com:owner/repo.git", None),
        ("https://example.com/owner/repo", None),
        ("https://github.com/owner", None),
        ("https://github.com/owner/repo/extra", None),
        ("", None),
        (None, None),
    ],
)
def test_github_repo(remote: str | None, expected: str | None) -> None:
    assert github_repo(remote) == expected


def _app(
    *,
    remote: str | None = "https://github.com/owner/repo.git",
    kind: Literal["app", "misc"] = "app",
) -> App:
    return App(
        name="demo",
        local_dir=Path("/tmp/demo"),
        remote=remote,
        kind=kind,
    )


def _result(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_ensure_gh_authenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return _result()

    monkeypatch.setattr(workflows.subprocess, "run", fake_run)
    ensure_gh_authenticated()
    assert calls == [["gh", "auth", "status", "--hostname", "github.com"]]


def test_ensure_gh_authenticated_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflows.subprocess,
        "run",
        lambda *args, **kwargs: _result(1, stderr="not logged in"),
    )
    with pytest.raises(SuiteError, match="gh auth login"):
        ensure_gh_authenticated()


def test_ensure_gh_authenticated_missing_gh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(workflows.subprocess, "run", missing)
    with pytest.raises(SuiteError, match="not installed"):
        ensure_gh_authenticated()


def test_ensure_gh_authenticated_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(["gh"], 30)

    monkeypatch.setattr(workflows.subprocess, "run", timeout)
    with pytest.raises(SuiteError, match="timed out"):
        ensure_gh_authenticated()


def test_check_workflows_skips_misc_and_non_github() -> None:
    assert check_workflows(_app(kind="misc")).state == "skipped"
    assert check_workflows(_app(remote="git@example.com:a/b.git")).state == (
        "skipped"
    )
    assert check_workflows(_app(remote=None)).state == "skipped"


def test_check_workflows_reports_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "success",
            "status": "completed",
            "databaseId": 2,
            "createdAt": "2026-01-02T00:00:00Z",
        },
        {
            "workflowName": "CI",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 1,
            "createdAt": "2026-01-01T00:00:00Z",
        },
    ]

    def fake_gh(*args: str, timeout: int = 30) -> str:
        assert args[:2] == ("run", "list")
        assert "--branch" in args
        return json.dumps(runs)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "ok"
    assert result.repo == "owner/repo"
    assert result.issues == ()


def test_check_workflows_no_runs_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workflows, "_gh", lambda *args, **kwargs: "[]")
    assert check_workflows(_app(), branch="main").state == "skipped"


def test_check_workflows_fallback_to_default_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_gh(*args: str, timeout: int = 30) -> str:
        calls.append(args)
        if args[:2] == ("repo", "view"):
            return json.dumps({"defaultBranchRef": {"name": "trunk"}})
        assert "--branch" in args
        assert args[args.index("--branch") + 1] == "trunk"
        return json.dumps(
            [
                {
                    "workflowName": "CI",
                    "conclusion": "success",
                    "status": "completed",
                    "databaseId": 1,
                    "createdAt": "2026-01-01T00:00:00Z",
                }
            ]
        )

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch=None)
    assert result.state == "ok"
    assert calls[0][:2] == ("repo", "view")


def test_check_workflows_reports_failure_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 42,
            "createdAt": "2026-01-01T00:00:00Z",
            "url": "https://github.com/owner/repo/actions/runs/42",
        }
    ]
    jobs = {
        "jobs": [
            {
                "name": "test",
                "conclusion": "failure",
                "steps": [
                    {"name": "checkout", "conclusion": "success"},
                    {"name": "pytest", "conclusion": "failure"},
                ],
            }
        ]
    }
    log = (
        "test\tpytest\t2026-01-01T00:00:00.000Z ##[error]"
        "AssertionError: expected 1\n"
        "test\tpytest\t2026-01-01T00:00:00.000Z ##[error]"
        "Process completed with exit code 1.\n"
    )

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if "jobs" in args:
            return json.dumps(jobs)
        if "--log-failed" in args:
            return log
        raise AssertionError(args)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "failed"
    assert result.has_problem
    assert len(result.issues) == 1
    issue = result.issues[0]
    assert issue.summary == (
        "CI failed in test / pytest: AssertionError: expected 1"
    )
    assert issue.run_id == "42"
    assert issue.url == "https://github.com/owner/repo/actions/runs/42"


def test_check_workflows_counts_multiple_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "Lint",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 2,
            "createdAt": "2026-01-02T00:00:00Z",
        },
        {
            "workflowName": "Test",
            "conclusion": "timed_out",
            "status": "completed",
            "databaseId": 1,
            "createdAt": "2026-01-01T00:00:00Z",
        },
    ]

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if "jobs" in args:
            return json.dumps({"jobs": []})
        if "--log-failed" in args:
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "failed"
    assert [issue.summary for issue in result.issues] == [
        "Lint failed",
        "Test failed (timed out)",
    ]


def test_check_workflows_reports_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "",
            "status": "in_progress",
            "databaseId": 1,
            "createdAt": "2026-01-01T00:00:00Z",
        }
    ]
    monkeypatch.setattr(
        workflows, "_gh", lambda *args, **kwargs: json.dumps(runs)
    )
    result = check_workflows(_app(), branch="main")
    assert result.state == "running"
    assert result.issues == ()


def test_check_workflows_reports_gh_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError("network unavailable")

    monkeypatch.setattr(workflows, "_gh", fail)
    result = check_workflows(_app(), branch="main")
    assert result.state == "error"
    assert result.repo == "owner/repo"
    assert result.issues[0].summary == (
        "could not check workflows: network unavailable"
    )
    assert result.has_problem


def test_check_workflows_truncates_long_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_line = "error: " + "x" * 500
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 1,
            "createdAt": "2026-01-01T00:00:00Z",
        }
    ]

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if "jobs" in args:
            return json.dumps({"jobs": []})
        return long_line

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "failed"
    assert len(result.issues[0].summary) <= workflows.MAX_DETAIL
    assert result.issues[0].summary.endswith("...")


def test_gh_wraps_subprocess_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(workflows.subprocess, "run", missing)
    with pytest.raises(workflows._GhError, match="not installed"):
        workflows._gh("run", "list")

    def timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(["gh"], 30)

    monkeypatch.setattr(workflows.subprocess, "run", timeout)
    with pytest.raises(workflows._GhError, match="timed out"):
        workflows._gh("run", "list")


def test_gh_reports_stderr_and_invalid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflows.subprocess,
        "run",
        lambda *args, **kwargs: _result(1, stderr="boom\nmore"),
    )
    with pytest.raises(workflows._GhError, match="boom"):
        workflows._gh("run", "list")

    monkeypatch.setattr(
        workflows.subprocess,
        "run",
        lambda *args, **kwargs: _result(0, stdout="not json"),
    )
    with pytest.raises(workflows._GhError, match="invalid JSON"):
        workflows._gh_json("run", "list")


def test_error_line_prefers_forced_errors() -> None:
    output = (
        "job\tstep\t2026-01-01T00:00:00Z Error: something went wrong\n"
        "job\tstep\t2026-01-01T00:00:00Z \x1b[31m##[error]real failure\x1b[0m\n"
        "job\tstep\t2026-01-01T00:00:00Z ##[error]"
        "Process completed with exit code 1.\n"
    )
    assert workflows._error_line(output) == "real failure"


def test_error_line_falls_back_to_error_text() -> None:
    output = (
        "job\tstep\t2026-01-01T00:00:00Z starting build\n"
        "job\tstep\t2026-01-01T00:00:00Z npm ERR! failed to compile\n"
    )
    assert workflows._error_line(output) == "npm ERR! failed to compile"
    assert workflows._error_line("all good\n") is None


def test_failed_step_fallback_and_missing_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError("no jobs")

    monkeypatch.setattr(workflows, "_gh", fail)
    assert workflows._failed_step("owner/repo", "1") is None
    assert workflows._failed_step("owner/repo", "") is None


def test_failure_reason_uses_conclusion_without_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workflows, "_failed_step", lambda repo, run_id: None)
    monkeypatch.setattr(
        workflows, "_failure_log_line", lambda repo, run_id: None
    )
    issue = workflows._failure_issue(
        "owner/repo",
        "CI",
        {
            "databaseId": 1,
            "conclusion": "startup_failure",
            "url": "https://github.com/owner/repo/actions/runs/1",
        },
    )
    assert issue.summary == "CI failed (startup failure)"
    assert issue.run_id == "1"
    assert issue.url == "https://github.com/owner/repo/actions/runs/1"

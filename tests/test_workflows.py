from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Literal

import pytest

from suite import workflows
from suite.errors import SuiteError
from suite.models import App, PullRequest
from suite.workflows import (
    check_private,
    check_pull_requests,
    check_workflows,
    ensure_gh_authenticated,
    github_repo,
    merge_pull_request,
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


_REPO_INFO = json.dumps(
    {"isPrivate": False, "defaultBranchRef": {"name": "main"}}
)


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


def test_check_pull_requests_skips_misc_and_non_github() -> None:
    assert check_pull_requests(_app(kind="misc")).state == "skipped"
    assert (
        check_pull_requests(_app(remote="git@example.com:a/b.git")).state
        == "skipped"
    )
    assert check_pull_requests(_app(remote=None)).state == "skipped"


def test_check_pull_requests_counts_open_prs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_gh(*args: str, timeout: int = 30) -> str:
        calls.append(args)
        return json.dumps(
            [
                {
                    "number": 3,
                    "title": "Fix login redirect",
                    "url": "https://github.com/owner/repo/pull/3",
                    "author": {"login": "alice"},
                    "headRefName": "fix-login",
                    "baseRefName": "main",
                    "isDraft": False,
                },
                {
                    "number": 7,
                    "title": "Draft docs update",
                    "url": "https://github.com/owner/repo/pull/7",
                    "author": None,
                    "headRefName": "docs",
                    "baseRefName": "main",
                    "isDraft": True,
                },
            ]
        )

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_pull_requests(_app())
    assert result.state == "ok"
    assert result.count == 2
    assert result.repo == "owner/repo"
    assert result.message is None
    assert result.pull_requests == (
        PullRequest(
            number=3,
            title="Fix login redirect",
            url="https://github.com/owner/repo/pull/3",
            author="alice",
            head="fix-login",
            base="main",
        ),
        PullRequest(
            number=7,
            title="Draft docs update",
            url="https://github.com/owner/repo/pull/7",
            author="unknown",
            head="docs",
            base="main",
            draft=True,
        ),
    )
    assert calls == [
        (
            "pr",
            "list",
            "--repo",
            "owner/repo",
            "--state",
            "open",
            "--limit",
            "1000",
            "--json",
            "number,title,url,author,headRefName,baseRefName,isDraft",
        )
    ]


def test_check_pull_requests_reports_gh_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError("network unavailable\nextra detail")

    monkeypatch.setattr(workflows, "_gh", fail)
    result = check_pull_requests(_app())
    assert result.state == "error"
    assert result.repo == "owner/repo"
    assert result.message == "network unavailable"


def test_check_pull_requests_rejects_unexpected_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflows, "_gh", lambda *args, timeout=30: json.dumps({})
    )
    result = check_pull_requests(_app())
    assert result.state == "error"
    assert result.message == "gh returned an unexpected pull request list"


@pytest.mark.parametrize(
    "entry",
    [
        "not a mapping",
        {"number": 3, "title": "Missing details"},
        {
            "number": True,
            "title": "Bad number",
            "url": "https://example.com",
            "headRefName": "head",
            "baseRefName": "base",
        },
    ],
)
def test_check_pull_requests_rejects_malformed_entries(
    entry: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflows, "_gh", lambda *args, timeout=30: json.dumps([entry])
    )
    result = check_pull_requests(_app())
    assert result.state == "error"
    assert result.message == "gh returned an unexpected pull request list"


def test_merge_pull_request_merges_with_merge_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_gh(*args: str, timeout: int = 30) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    merge_pull_request("owner/repo", 3)
    assert calls == [("pr", "merge", "3", "--repo", "owner/repo", "--merge")]


def test_merge_pull_request_reports_gh_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError("not mergeable\nextra detail")

    monkeypatch.setattr(workflows, "_gh", fail)
    with pytest.raises(
        SuiteError, match="could not merge pull request #3: not mergeable"
    ):
        merge_pull_request("owner/repo", 3)


def test_check_workflows_skips_misc_and_non_github() -> None:
    assert check_workflows(_app(kind="misc")).state == "skipped"
    assert check_workflows(_app(remote="git@example.com:a/b.git")).state == (
        "skipped"
    )
    assert check_workflows(_app(remote=None)).state == "skipped"


def test_check_private(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: str, timeout: int = 30) -> str:
        raise AssertionError("gh should not be called")

    monkeypatch.setattr(workflows, "_gh", unexpected)
    assert check_private(_app(remote="git@example.com:a/b.git")) is False
    assert check_private(_app(remote=None)) is False
    assert (
        check_private(_app(kind="misc", remote="git@example.com:a/b.git"))
        is False
    )

    def private(*args: str, timeout: int = 30) -> str:
        return json.dumps({"isPrivate": True})

    monkeypatch.setattr(workflows, "_gh", private)
    assert check_private(_app()) is True
    assert check_private(_app(kind="misc")) is True

    def malformed(*args: str, timeout: int = 30) -> str:
        return json.dumps([])

    monkeypatch.setattr(workflows, "_gh", malformed)
    assert check_private(_app()) is False

    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError("unavailable")

    monkeypatch.setattr(workflows, "_gh", fail)
    assert check_private(_app()) is False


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
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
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
    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        return "[]"

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "skipped"
    assert result.private is False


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


def test_check_workflows_reports_failure_details(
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
                "check_run_url": (
                    "https://api.github.com/repos/owner/repo/check-runs/9001"
                ),
                "steps": [
                    {"name": "checkout", "conclusion": "success"},
                    {"name": "pytest", "conclusion": "failure"},
                ],
            }
        ]
    }
    annotations = [
        {
            "annotation_level": "failure",
            "title": "pytest",
            "message": "tests/test_api.py failed: expected 1",
            "path": "tests/test_api.py",
            "start_line": 12,
        },
        {
            "annotation_level": "notice",
            "message": "ignored notice",
        },
        {
            "annotation_level": "failure",
            "message": "Process completed with exit code 1.",
        },
    ]
    log = (
        "test\tpytest\t2026-01-01T00:00:00.000Z "
        "##[error]AssertionError: expected 1\n"
        "test\tpytest\t2026-01-01T00:00:00.000Z ##[error]"
        "Process completed with exit code 1.\n"
    )
    calls: list[tuple[str, ...]] = []

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        calls.append(args)
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if any("actions/runs/42/jobs" in arg for arg in args):
            return json.dumps(jobs)
        if any("check-runs/9001/annotations" in arg for arg in args):
            return json.dumps(annotations)
        if "--log-failed" in args:
            return log
        raise AssertionError(args)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "failed"
    assert result.has_problem
    assert len(result.issues) == 1
    issue = result.issues[0]
    assert issue.summary == "CI failed in test / pytest"
    assert issue.details == (
        "pytest: tests/test_api.py failed: expected 1 (tests/test_api.py:12)",
        "AssertionError: expected 1",
    )
    assert issue.run_id == "42"
    assert issue.url == "https://github.com/owner/repo/actions/runs/42"
    assert any(
        "check-runs/9001/annotations" in arg for call in calls for arg in call
    )


def test_check_workflows_extracts_traceback_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 42,
            "createdAt": "2026-01-01T00:00:00Z",
        }
    ]
    log = (
        "test\tpytest\t2026-01-01T00:00:00Z "
        "Traceback (most recent call last):\n"
        "test\tpytest\t2026-01-01T00:00:00Z "
        '  File "app.py", line 3, in <module>\n'
        "test\tpytest\t2026-01-01T00:00:00Z     assert value == 1\n"
        "test\tpytest\t2026-01-01T00:00:00Z ValueError: bad value\n"
        "test\tpytest\t2026-01-01T00:00:00Z "
        "##[error]Process completed with exit code 1.\n"
    )

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if any("actions/runs/42/jobs" in arg for arg in args):
            return json.dumps(
                {
                    "jobs": [
                        {
                            "name": "test",
                            "conclusion": "failure",
                            "steps": [
                                {"name": "pytest", "conclusion": "failure"}
                            ],
                        }
                    ]
                }
            )
        if "--log-failed" in args:
            return log
        raise AssertionError(args)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    issue = result.issues[0]
    assert issue.summary == "CI failed in test / pytest"
    assert issue.details == (
        "Traceback (most recent call last):",
        "ValueError: bad value",
    )


def test_check_workflows_uses_tail_when_no_error_keywords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 42,
            "createdAt": "2026-01-01T00:00:00Z",
        }
    ]
    log = (
        "test\tbuild\t2026-01-01T00:00:00Z compiling sources\n"
        "test\tbuild\t2026-01-01T00:00:00Z undefined symbol foo\n"
        "test\tbuild\t2026-01-01T00:00:00Z "
        "##[error]Process completed with exit code 1.\n"
    )

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if any("actions/runs/42/jobs" in arg for arg in args):
            return json.dumps({"jobs": []})
        if "--log-failed" in args:
            return log
        raise AssertionError(args)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.issues[0].details == (
        "compiling sources",
        "undefined symbol foo",
    )


def test_check_workflows_falls_back_when_annotations_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [
        {
            "workflowName": "CI",
            "conclusion": "failure",
            "status": "completed",
            "databaseId": 42,
            "createdAt": "2026-01-01T00:00:00Z",
        }
    ]

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if any("actions/runs/42/jobs" in arg for arg in args):
            return json.dumps(
                {
                    "jobs": [
                        {
                            "name": "test",
                            "conclusion": "failure",
                            "check_run_url": (
                                "https://api.github.com/repos/"
                                "owner/repo/check-runs/9001"
                            ),
                        }
                    ]
                }
            )
        if any("annotations" in arg for arg in args):
            raise workflows._GhError("forbidden")
        if "--log-failed" in args:
            return "test\tpytest\t2026-01-01T00:00:00Z error: log failure\n"
        raise AssertionError(args)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.issues[0].summary == "CI failed in test"
    assert result.issues[0].details == ("error: log failure",)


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
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if any("actions/runs" in arg for arg in args):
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

    def fake_gh(*args: str, timeout: int = 30) -> str:
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        return json.dumps(runs)

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "running"
    assert result.issues == ()


def test_check_workflows_reports_multiline_gh_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError(
            "HTTP 403: Resource not accessible\nTry gh auth login"
        )

    monkeypatch.setattr(workflows, "_gh", fail)
    result = check_workflows(_app(), branch="main")
    assert result.state == "error"
    assert result.repo == "owner/repo"
    assert result.issues[0].summary == (
        "could not check workflows: HTTP 403: Resource not accessible"
    )
    assert result.issues[0].details == ("Try gh auth login",)
    assert result.has_problem


def test_cap_details_truncates_and_limits() -> None:
    details = workflows._cap_details(
        [f"error {index}: " + "x" * 500 for index in range(8)]
    )
    assert len(details) == workflows.MAX_DETAIL_LINES
    assert all(len(detail) <= workflows.MAX_LINE_DETAIL for detail in details)
    assert all(detail.endswith("...") for detail in details)
    assert sum(len(detail) for detail in details) <= workflows.MAX_DETAIL

    long_details = workflows._cap_details(["y" * 500, "z" * 500])
    assert len(long_details) == 2
    assert all(
        len(detail) == workflows.MAX_LINE_DETAIL for detail in long_details
    )


def test_check_workflows_truncates_long_log_detail(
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
        if args[:2] == ("repo", "view"):
            return _REPO_INFO
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if any("actions/runs" in arg for arg in args):
            return json.dumps({"jobs": []})
        return long_line

    monkeypatch.setattr(workflows, "_gh", fake_gh)
    result = check_workflows(_app(), branch="main")
    assert result.state == "failed"
    detail = result.issues[0].details[0]
    assert len(detail) <= workflows.MAX_LINE_DETAIL
    assert detail.endswith("...")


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


def test_gh_reports_multiline_stderr_and_invalid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflows.subprocess,
        "run",
        lambda *args, **kwargs: _result(
            1, stderr="HTTP 403: denied\nmore detail\n"
        ),
    )
    with pytest.raises(workflows._GhError) as exc_info:
        workflows._gh("run", "list")
    assert str(exc_info.value) == "HTTP 403: denied\nmore detail"

    monkeypatch.setattr(
        workflows.subprocess,
        "run",
        lambda *args, **kwargs: _result(3),
    )
    with pytest.raises(workflows._GhError, match="exited with status 3"):
        workflows._gh("run", "list")

    monkeypatch.setattr(
        workflows.subprocess,
        "run",
        lambda *args, **kwargs: _result(0, stdout="not json"),
    )
    with pytest.raises(workflows._GhError, match="invalid JSON"):
        workflows._gh_json("run", "list")


def test_log_details_prioritizes_forced_errors() -> None:
    output = (
        "job\tstep\t2026-01-01T00:00:00Z Error: something went wrong\n"
        "job\tstep\t2026-01-01T00:00:00Z \x1b[31m##[error]real failure\x1b[0m\n"
        "job\tstep\t2026-01-01T00:00:00Z ##[error]"
        "Process completed with exit code 1.\n"
    )
    assert workflows._log_details(output) == [
        "real failure",
        "Error: something went wrong",
    ]


def test_log_details_falls_back_to_error_text() -> None:
    output = (
        "job\tstep\t2026-01-01T00:00:00Z starting build\n"
        "job\tstep\t2026-01-01T00:00:00Z npm ERR! failed to compile\n"
    )
    assert workflows._log_details(output) == ["npm ERR! failed to compile"]
    assert workflows._log_details("all good\n") == ["all good"]


def test_failed_jobs_fallback_and_missing_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: str, timeout: int = 30) -> str:
        raise workflows._GhError("no jobs")

    monkeypatch.setattr(workflows, "_gh", fail)
    assert workflows._failed_jobs("owner/repo", "1") == ()
    assert workflows._failed_jobs("owner/repo", "") == ()


def test_failed_jobs_ignores_malformed_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake(*args: str, timeout: int = 30) -> str:
        return json.dumps(
            {
                "jobs": [
                    "not-a-job",
                    {"name": "ok", "conclusion": "success"},
                    {
                        "name": "broken",
                        "conclusion": "failure",
                        "steps": [
                            "not-a-step",
                            {"name": "lint", "conclusion": "failure"},
                        ],
                        "check_run_url": "not-a-check-run",
                    },
                ]
            }
        )

    monkeypatch.setattr(workflows, "_gh", fake)
    jobs = workflows._failed_jobs("owner/repo", "1")
    assert len(jobs) == 1
    assert jobs[0].name == "broken"
    assert jobs[0].step == "lint"
    assert jobs[0].check_run_id is None


def test_format_annotation_handles_titles_and_paths() -> None:
    assert (
        workflows._format_annotation(
            {
                "message": "broken",
                "title": "lint",
                "path": "app.py",
                "start_line": 4,
            }
        )
        == "lint: broken (app.py:4)"
    )
    assert (
        workflows._format_annotation(
            {"message": "lint failed", "title": "lint", "path": "app.py"}
        )
        == "lint failed (app.py)"
    )
    assert (
        workflows._format_annotation(
            {"message": "Process completed with exit code 1.", "title": ""}
        )
        is None
    )


def test_failure_issue_uses_conclusion_without_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workflows, "_failed_jobs", lambda repo, run_id: ())
    monkeypatch.setattr(
        workflows, "_failure_log_details", lambda repo, run_id: []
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
    assert issue.details == ()
    assert issue.run_id == "1"
    assert issue.url == "https://github.com/owner/repo/actions/runs/1"

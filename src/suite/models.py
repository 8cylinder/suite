from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

CheckState = Literal["ok", "missing", "not-git", "error"]
AppKind = Literal["app", "misc"]
WorkflowState = Literal["ok", "failed", "running", "error", "skipped"]


@dataclass(frozen=True, slots=True)
class App:
    """An application tracked by suite."""

    name: str
    local_dir: Path
    remote: str | None = None
    description: str | None = None
    kind: AppKind = "app"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """The result of checking one application's repository."""

    app: App
    state: CheckState = "ok"
    changes: int = 0
    ahead: int = 0
    behind: int = 0
    branch: str | None = None
    upstream: str | None = None
    message: str | None = None
    fetch_error: str | None = None

    @property
    def has_problem(self) -> bool:
        return self.state != "ok"


@dataclass(frozen=True, slots=True)
class WorkflowIssue:
    """A failed workflow run or an error checking a repository."""

    summary: str
    details: tuple[str, ...] = ()
    run_id: str | None = None
    url: str | None = None


@dataclass(frozen=True, slots=True)
class PullRequest:
    """A summary of one open pull request."""

    number: int
    title: str
    url: str
    author: str
    head: str
    base: str
    draft: bool = False


@dataclass(frozen=True, slots=True)
class PullRequestResult:
    """The open pull requests for one application."""

    state: Literal["ok", "skipped", "error"] = "skipped"
    count: int = 0
    repo: str | None = None
    message: str | None = None
    pull_requests: tuple[PullRequest, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    """The status of one application's latest GitHub workflow runs."""

    state: WorkflowState = "skipped"
    repo: str | None = None
    private: bool = False
    issues: tuple[WorkflowIssue, ...] = ()

    @property
    def has_problem(self) -> bool:
        return self.state in ("failed", "error")

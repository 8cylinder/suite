from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

import click
from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markup import escape
from rich.measure import Measurement
from rich.segment import Segment
from rich.table import Table
from rich.text import Text

from .completions import has_bash_completion, install_bash_completion
from .config import (
    Config,
    absolute_path,
    config_path,
    display_path,
    stored_path,
)
from .errors import SuiteError
from .git import (
    check_app,
    clone_app,
    get_remote_url,
    has_gitleaks_pre_commit,
    pull_app,
)
from .make import has_install, run_install
from .models import App, CheckResult, PullRequestResult, WorkflowResult
from .prompt_projects import (
    add_projects,
    load_projects,
    normalized_project_path,
    project_paths,
)
from .workflows import (
    check_private,
    check_pull_requests,
    check_workflows,
    ensure_gh_authenticated,
    github_repo,
    merge_pull_request,
)

VIEW_PRIVATE = "\U0001f512\ufe0e"
VIEW_PUBLIC = "\U0001f310\ufe0e"
# Rich may measure the variation-selector icons as one cell wide. Lay them out
# with two single-width placeholders instead, then substitute the icons when
# rendering so the columns always treat them as double-width characters.
VIEW_PRIVATE_PLACEHOLDER = "\ue010\ue010"
VIEW_PUBLIC_PLACEHOLDER = "\ue011\ue011"
VIEW_PLACEHOLDERS = {
    VIEW_PRIVATE: VIEW_PRIVATE_PLACEHOLDER,
    VIEW_PUBLIC: VIEW_PUBLIC_PLACEHOLDER,
}
# The trailing space compensates for terminals such as Kitty that honor VS15
# and render the icons one cell wide instead of the two cells reserved above.
VIEW_REPLACEMENTS = {
    placeholder: f"{icon} " for icon, placeholder in VIEW_PLACEHOLDERS.items()
}

CHECK_HEADERS = (
    "App",
    "Local dir",
    "PRJ",
    "CMP",
    "To commit",
    "To push",
    "To pull",
    "Detail",
    "View",
    "Gitleaks",
    "Workflows",
    "PRs",
)

# A section break uses the box's "row" characters, while the header rule uses
# its "head_row" characters. The private-use marker is replaced with a rule by
# _CheckTable so the section rule can use its own color.
SECTION_MARKER = "\ue000"
CHECK_BOX = box.Box(
    f"    \n    \n ── \n    \n {SECTION_MARKER * 2} \n    \n    \n    \n"
)
CHECK_HEADER_STYLE = "#808080"  # 50% brightness
CHECK_SECTION_STYLE = "#404040"  # 25% brightness


@dataclass
class AppContext:
    """Global options shared by every command."""

    color: str = "auto"
    config: Config | None = None


@dataclass(slots=True)
class _MergeOutcome:
    """What happened while prompting to merge pull requests."""

    merged: bool = False
    failed: bool = False
    cancelled: bool = False


class _HelpOptions:
    """Give every command the same ``-h`` and ``--help`` options."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        context_settings = dict(kwargs.pop("context_settings", {}) or {})
        context_settings.setdefault("help_option_names", ["-h", "--help"])
        super().__init__(
            *args,
            context_settings=context_settings,  # ty: ignore[unknown-argument]
            **kwargs,
        )


class AppCommand(_HelpOptions, click.Command):
    """A leaf command with the app's standard help options."""


class AppGroup(_HelpOptions, click.Group):
    """A command group that propagates the standard command classes."""

    def command(  # ty: ignore[incompatible-method-override]
        self,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Callable[[Callable[..., object]], click.Command] | click.Command:
        kwargs.setdefault("cls", AppCommand)
        return super().command(*args, **kwargs)

    def group(  # ty: ignore[incompatible-method-override]
        self,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Callable[[Callable[..., object]], click.Group] | click.Group:
        kwargs.setdefault("cls", AppGroup)
        return super().group(*args, **kwargs)


@click.group(cls=AppGroup, invoke_without_command=True)
@click.version_option(package_name="suite-cli", prog_name="suite")
@click.option(
    "--completions",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=lambda ctx, param, value: _completions_callback(ctx, param, value),
    help="Write bash completions and exit.",
)
@click.option(
    "--config",
    "print_config",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=lambda ctx, param, value: _config_callback(ctx, param, value),
    help="Print the config file path and exit.",
)
@click.option(
    "--color",
    type=click.Choice(["auto", "always", "never"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Control colored output.",
)
@click.pass_context
def cli(ctx: click.Context, color: str) -> None:
    """Track the git status of every application in your suite."""
    ctx.obj = AppContext(color=color.lower())
    ctx.color = _resolve_force(ctx.obj.color)
    if ctx.invoked_subcommand is None:
        ctx.exit(_cmd_check(ctx, _load_config(ctx), []))


@cli.command(help="show changes to commit and commits to pull")
@click.argument("app", nargs=-1, help="only check these applications")
@click.option(
    "--no-fetch",
    is_flag=True,
    help="use cached remote state instead of running git fetch",
)
@click.option(
    "--update-dot-project",
    is_flag=True,
    help="add missing applications to ~/.prompt-projects",
)
@click.pass_context
def check(
    ctx: click.Context,
    app: tuple[str, ...],
    no_fetch: bool,
    update_dot_project: bool,
) -> None:
    """Show changes to commit and commits to pull."""
    ctx.exit(
        _cmd_check(
            ctx,
            _load_config(ctx),
            list(app),
            no_fetch=no_fetch,
            update_dot_project=update_dot_project,
        )
    )


@cli.command(help="check apps, commit hooks, workflows, and pull requests")
@click.argument("app", nargs=-1, help="only check these applications")
@click.option(
    "--no-fetch",
    is_flag=True,
    help="use cached remote state instead of running git fetch",
)
@click.option(
    "--update-dot-project",
    is_flag=True,
    help="add missing applications to ~/.prompt-projects",
)
@click.pass_context
def checkall(
    ctx: click.Context,
    app: tuple[str, ...],
    no_fetch: bool,
    update_dot_project: bool,
) -> None:
    """Check applications, commit hooks, workflows, and pull requests."""
    ctx.exit(
        _cmd_check(
            ctx,
            _load_config(ctx),
            list(app),
            no_fetch=no_fetch,
            update_dot_project=update_dot_project,
            workflows=True,
            pull_requests=True,
        )
    )


@cli.command(help="pull remote updates for clean applications")
@click.option(
    "--merge-pr",
    is_flag=True,
    help="prompt to merge each open pull request before updating",
)
@click.pass_context
def update(ctx: click.Context, merge_pr: bool) -> None:
    """Pull remote commits and optionally run make install."""
    ctx.exit(_cmd_update(ctx, _load_config(ctx), merge_pr=merge_pr))


@cli.command(help="add an application")
@click.argument("name", help="application name")
@click.argument(
    "path",
    type=click.Path(path_type=Path),
    help="local checkout (must be an existing directory)",
)
@click.option("-r", "--remote", help="override the checkout's git remote URL")
@click.option("--description", help="short description")
@click.option(
    "--misc",
    is_flag=True,
    help="mark a collection of apps and docs instead of a single app",
)
@click.pass_context
def add(
    ctx: click.Context,
    name: str,
    path: Path,
    remote: str | None,
    description: str | None,
    misc: bool,
) -> None:
    """Add an application to the database."""
    ctx.exit(
        _cmd_add(ctx, _load_config(ctx), name, path, remote, description, misc)
    )


@cli.command(help="install a configured application")
@click.argument("app", help="configured application name")
@click.pass_context
def install(ctx: click.Context, app: str) -> None:
    """Clone a configured application into its local directory."""
    ctx.exit(_cmd_install(ctx, _load_config(ctx), app))


@cli.command(help="remove an application")
@click.argument("name", help="application name")
@click.pass_context
def remove(ctx: click.Context, name: str) -> None:
    """Remove an application from the database."""
    ctx.exit(_cmd_remove(ctx, _load_config(ctx), name))


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI, returning an exit code instead of raising."""
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        with cli.make_context("suite", args) as ctx:
            cli.invoke(ctx)
        return 0
    except click.exceptions.Exit as exc:
        return exc.exit_code
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code
    except SuiteError as exc:
        _, err = _consoles(_color_mode_from_args(args))
        err.print(f"[red]error:[/red] {escape(str(exc))}", soft_wrap=True)
        return 2
    except (click.Abort, KeyboardInterrupt):
        return 1


def _completions_callback(
    ctx: click.Context,
    _param: click.Parameter,
    value: bool,
) -> None:
    if not value or ctx.resilient_parsing:
        return
    try:
        install_bash_completion(
            ctx.command,
            ctx.info_name or "suite",
            package_version("suite-cli"),
        )
    except OSError as exc:
        raise SuiteError(str(exc)) from exc
    ctx.exit()


def _config_callback(
    ctx: click.Context,
    _param: click.Parameter,
    value: bool,
) -> None:
    if not value or ctx.resilient_parsing:
        return
    click.echo(config_path())
    ctx.exit()


def _load_config(ctx: click.Context) -> Config:
    if isinstance(ctx.obj, AppContext) and ctx.obj.config is not None:
        return ctx.obj.config
    config = Config.load()
    _, err = _consoles(_context_color(ctx))
    if config.created:
        err.print(
            f"[dim]Created config:[/dim] {escape(display_path(config.path))}"
        )
    for warning in config.warnings:
        err.print(
            f"[yellow]warning:[/yellow] {escape(warning)}",
            soft_wrap=True,
        )
    if isinstance(ctx.obj, AppContext):
        ctx.obj.config = config
    return config


def _context_color(ctx: click.Context) -> str:
    if isinstance(ctx.obj, AppContext):
        return ctx.obj.color
    return "auto"


def _resolve_force(mode: str) -> bool | None:
    """Resolve a color mode, honoring the environment for auto."""
    if mode == "always":
        return True
    if mode == "never":
        return False
    force_color = os.environ.get("FORCE_COLOR")
    if force_color and force_color != "0":
        return True
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return None


def _consoles(mode: str) -> tuple[Console, Console]:
    force = _resolve_force(mode)
    options: dict[str, Any] = {}
    if force is True:
        options["force_terminal"] = True
    elif force is False:
        options["force_terminal"] = False
        options["no_color"] = True
    return Console(**options), Console(stderr=True, **options)


def _consoles_for(
    ctx: click.Context,
) -> tuple[Console, Console]:
    return _consoles(_context_color(ctx))


def _color_mode_from_args(args: Sequence[str]) -> str:
    for index, arg in enumerate(args):
        if arg == "--color" and index + 1 < len(args):
            return args[index + 1].lower()
        if arg.startswith("--color="):
            return arg.split("=", 1)[1].lower()
    return "auto"


def _stdout_is_tty() -> bool:
    """Report whether stdout is a terminal, where table chrome makes sense."""
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _cmd_check(
    ctx: click.Context,
    config: Config,
    names: list[str],
    *,
    no_fetch: bool = False,
    update_dot_project: bool = False,
    workflows: bool = False,
    pull_requests: bool = False,
) -> int:
    if names:
        known = {app.name for app in config.apps}
        unknown = [name for name in names if name not in known]
        if unknown:
            raise SuiteError(f"unknown app(s): {', '.join(unknown)}")
        apps = [app for app in config.apps if app.name in names]
    else:
        apps = config.apps
    apps = sorted(apps, key=_app_sort_key)

    out, err = _consoles_for(ctx)
    tty = _stdout_is_tty()
    if not apps:
        message = "No apps configured. Add one with `suite add NAME PATH`."
        if tty:
            out.print(message)
        else:
            err.print(message)
        return 0

    if (workflows or pull_requests) and any(
        app.kind != "misc" and github_repo(app.remote) for app in apps
    ):
        ensure_gh_authenticated()

    projects = load_projects()
    registered_paths = project_paths(projects)
    missing = [
        app
        for app in apps
        if normalized_project_path(app.local_dir) not in registered_paths
    ]
    if update_dot_project and missing:
        added = add_projects(missing)
        registered_paths.update(
            normalized_project_path(app.local_dir) for app in added
        )
        message = (
            f"Added {_plural(len(added), 'project')} to ~/.prompt-projects"
        )
        if tty:
            out.print(message)
        else:
            err.print(message)

    if tty:
        with out.status("Checking apps…", spinner="dots"):
            checked = _check_all(
                apps,
                fetch=not no_fetch,
                workflows=workflows,
                pull_requests=pull_requests,
                gitleaks=workflows,
            )
    else:
        checked = _check_all(
            apps,
            fetch=not no_fetch,
            workflows=workflows,
            pull_requests=pull_requests,
            gitleaks=workflows,
        )
    results = [result for result, _, _, _ in checked]
    gitleaks_results = {
        result.app.name: configured for result, _, _, configured in checked
    }
    workflow_results = {
        result.app.name: workflow
        for result, workflow, _, _ in checked
        if workflow is not None
    }
    pr_results = {
        result.app.name: pull_request
        for result, _, pull_request, _ in checked
        if pull_request is not None
    }
    results.sort(key=lambda result: _app_sort_key(result.app))

    entries = [
        (
            result,
            normalized_project_path(result.app.local_dir) in registered_paths,
            None
            if result.app.kind == "misc"
            else has_bash_completion(result.app.name),
            gitleaks_results.get(result.app.name),
            workflow_results.get(result.app.name),
            pr_results.get(result.app.name),
        )
        for result in results
    ]
    rows = [
        _check_row(
            result,
            listed,
            has_completion,
            gitleaks_configured,
            workflow,
            pull_request,
            abbreviate_home=tty,
        )
        for (
            result,
            listed,
            has_completion,
            gitleaks_configured,
            workflow,
            pull_request,
        ) in entries
    ]
    columns = _column_indices(
        rows,
        include_gitleaks=workflows,
        include_workflows=workflows,
        include_prs=pull_requests,
    )
    headers = tuple(CHECK_HEADERS[column] for column in columns)
    visible_rows = [tuple(row[column] for column in columns) for row in rows]

    if tty:
        out.print(
            _check_table(entries, visible_rows, headers, out, columns),
            soft_wrap=True,
            crop=False,
        )
    else:
        for row in visible_rows:
            click.echo("\t".join(row))

    if pull_requests:
        _report_pull_requests(out, err, results, pr_results, tty=tty)

    if workflows:
        _report_workflow_issues(out, err, results, workflow_results, tty=tty)

    if pull_requests:
        _report_pull_request_errors(err, results, pr_results)

    for result in results:
        if result.fetch_error:
            err.print(
                "[yellow]warning:[/yellow] "
                f"{escape(result.app.name)}: "
                f"{escape(result.fetch_error)}",
                soft_wrap=True,
            )

    workflow_problem = any(
        workflow.has_problem for workflow in workflow_results.values()
    )
    if any(result.has_problem for result in results) or workflow_problem:
        return 1
    return 0


def _cmd_update(
    ctx: click.Context,
    config: Config,
    *,
    merge_pr: bool = False,
) -> int:
    apps = sorted(config.apps, key=_app_sort_key)
    out, err = _consoles_for(ctx)
    tty = _stdout_is_tty()
    if not apps:
        message = "No apps configured. Add one with `suite add NAME PATH`."
        if tty:
            out.print(message)
        else:
            err.print(message)
        return 0

    if merge_pr and any(
        app.kind != "misc" and github_repo(app.remote) for app in apps
    ):
        ensure_gh_authenticated()

    def check(
        *, pull_requests: bool
    ) -> tuple[list[CheckResult], dict[str, PullRequestResult]]:
        if tty:
            with out.status("Checking apps…", spinner="dots"):
                checked = _check_all(
                    apps, fetch=True, pull_requests=pull_requests
                )
        else:
            checked = _check_all(
                apps, fetch=True, pull_requests=pull_requests
            )
        results = [result for result, _, _, _ in checked]
        results.sort(key=lambda result: _app_sort_key(result.app))
        pr_results = {
            result.app.name: pull_request
            for result, _, pull_request, _ in checked
            if pull_request is not None
        }
        return results, pr_results

    results, pr_results = check(pull_requests=merge_pr)
    merge_failed = False
    if merge_pr:
        _report_pull_request_errors(err, results, pr_results)
        outcome = _merge_pull_requests(out, err, results, pr_results)
        if outcome.cancelled:
            return 1
        merge_failed = outcome.failed
        if outcome.merged:
            results, _ = check(pull_requests=False)

    for result in results:
        if result.fetch_error:
            err.print(
                "[yellow]warning:[/yellow] "
                f"{escape(result.app.name)}: "
                f"{escape(result.fetch_error)}",
                soft_wrap=True,
            )

    candidates = [result for result in results if _can_update(result)]
    if not candidates:
        message = "No apps with remote updates to pull."
        if tty:
            out.print(message)
        else:
            err.print(message)
        return 1 if merge_failed else 0

    failures = 1 if merge_failed else 0
    for result in candidates:
        app = result.app
        if not click.confirm(f"Pull {app.name}?", default=True):
            continue

        try:
            pull_app(app)
        except SuiteError as exc:
            err.print(
                f"[red]error:[/red] {escape(app.name)}: {escape(str(exc))}",
                soft_wrap=True,
            )
            failures += 1
            continue
        out.print(f"Pulled {escape(app.name)}")

        if not has_install(app.local_dir):
            continue
        if not click.confirm('Run "make install"?', default=True):
            continue

        try:
            run_install(app.local_dir)
        except SuiteError as exc:
            err.print(
                f"[red]error:[/red] {escape(app.name)}: {escape(str(exc))}",
                soft_wrap=True,
            )
            failures += 1
            continue
        out.print(f"Installed {escape(app.name)}")

    return 1 if failures else 0


def _can_update(result: CheckResult) -> bool:
    """Report whether an application can safely fast-forward."""
    return (
        result.state == "ok"
        and result.fetch_error is None
        and result.upstream is not None
        and result.branch is not None
        and result.changes == 0
        and result.ahead == 0
        and result.behind > 0
    )


def _check_all(
    apps: Sequence[App],
    *,
    fetch: bool,
    workflows: bool = False,
    pull_requests: bool = False,
    gitleaks: bool = False,
) -> list[
    tuple[
        CheckResult,
        WorkflowResult | None,
        PullRequestResult | None,
        bool | None,
    ]
]:
    """Check every application concurrently, preserving the input order."""
    if not apps:
        return []

    def run(
        app: App,
    ) -> tuple[
        CheckResult,
        WorkflowResult | None,
        PullRequestResult | None,
        bool | None,
    ]:
        result = check_app(app, fetch=fetch)
        private = check_private(app)
        if workflows:
            branch = result.branch if result.state == "ok" else None
            workflow = replace(
                check_workflows(app, branch=branch), private=private
            )
        else:
            workflow = WorkflowResult(private=private)
        pr_result = check_pull_requests(app) if pull_requests else None
        gitleaks_configured: bool | None = None
        if gitleaks and result.state == "ok" and app.kind != "misc":
            gitleaks_configured = has_gitleaks_pre_commit(app.local_dir)
        return result, workflow, pr_result, gitleaks_configured

    with ThreadPoolExecutor(max_workers=len(apps)) as pool:
        return list(pool.map(run, apps))


def _merge_pull_requests(
    out: Console,
    err: Console,
    results: Sequence[CheckResult],
    pr_results: Mapping[str, PullRequestResult],
) -> _MergeOutcome:
    """Prompt to merge each open pull request; report failures."""
    outcome = _MergeOutcome()
    try:
        for result in results:
            pr_result = pr_results.get(result.app.name)
            if pr_result is None or pr_result.repo is None:
                continue
            for pull_request in pr_result.pull_requests:
                label = (
                    f"{result.app.name} #{pull_request.number} "
                    f"{pull_request.title}"
                )
                if pull_request.draft:
                    label += " (draft)"
                if not click.confirm(f"Merge {label}?", default=False):
                    out.print(
                        f"Skipped {escape(result.app.name)} "
                        f"#{pull_request.number}."
                    )
                    continue
                try:
                    merge_pull_request(pr_result.repo, pull_request.number)
                except SuiteError as exc:
                    err.print(
                        f"[red]error:[/red] {escape(result.app.name)}: "
                        f"{escape(str(exc))}",
                        soft_wrap=True,
                    )
                    outcome.failed = True
                    continue
                outcome.merged = True
                out.print(
                    f"Merged {escape(result.app.name)} #{pull_request.number}."
                )
    except (click.Abort, KeyboardInterrupt):
        err.print("[yellow]Merge cancelled.[/yellow]", soft_wrap=True)
        outcome.cancelled = True
    return outcome


def _report_pull_request_errors(
    err: Console,
    results: Sequence[CheckResult],
    pr_results: Mapping[str, PullRequestResult],
) -> None:
    """Warn about applications whose pull requests could not be counted."""
    for result in results:
        pr_result = pr_results.get(result.app.name)
        if pr_result is not None and pr_result.state == "error":
            message = pr_result.message or "unknown error"
            err.print(
                "[yellow]warning:[/yellow] "
                f"{escape(result.app.name)}: "
                f"could not count pull requests: {escape(message)}",
                soft_wrap=True,
            )


def _report_pull_requests(
    out: Console,
    err: Console,
    results: Sequence[CheckResult],
    pr_results: Mapping[str, PullRequestResult],
    *,
    tty: bool,
) -> None:
    """Print a grouped synopsis of open pull requests."""
    groups = [
        (result, pr_results[result.app.name])
        for result in results
        if result.app.name in pr_results
        and pr_results[result.app.name].pull_requests
    ]
    if not groups:
        return

    console = out if tty else err
    soft_wrap = not tty
    console.print("[bold]Pull requests[/bold]", soft_wrap=soft_wrap)
    for group_index, (result, pr_result) in enumerate(groups):
        if group_index:
            console.print(soft_wrap=soft_wrap)
        repo = pr_result.repo or result.app.remote or "unknown repository"
        console.print(
            f"[bold]{escape(result.app.name)}[/bold] ({escape(repo)})",
            soft_wrap=soft_wrap,
        )
        for pr_index, pull_request in enumerate(pr_result.pull_requests):
            if pr_index:
                console.print(soft_wrap=soft_wrap)
            title = (
                f"  [bold]#{pull_request.number}[/bold] "
                f"{escape(pull_request.title)}"
            )
            if pull_request.draft:
                title += " [yellow](draft)[/yellow]"
            console.print(title, soft_wrap=soft_wrap)
            console.print(
                f"    [dim]{escape(pull_request.author)} · "
                f"{escape(pull_request.head)} → "
                f"{escape(pull_request.base)}[/dim]",
                soft_wrap=soft_wrap,
            )
            if pull_request.url:
                console.print(
                    f"    [cyan]{escape(pull_request.url)}[/cyan]",
                    soft_wrap=soft_wrap,
                )


def _report_workflow_issues(
    out: Console,
    err: Console,
    results: Sequence[CheckResult],
    workflow_results: Mapping[str, WorkflowResult],
    *,
    tty: bool,
) -> None:
    """Print details and fix guidance for repositories with workflow issues."""
    issues = [
        (result, workflow_results[result.app.name])
        for result in results
        if result.app.name in workflow_results
        and workflow_results[result.app.name].issues
    ]
    if not issues:
        return

    console = out if tty else err
    soft_wrap = not tty
    console.print("[bold]Workflow issues[/bold]", soft_wrap=soft_wrap)
    for result, workflow in issues:
        repo = workflow.repo or result.app.remote or "unknown repository"
        console.print(
            f"[bold]{escape(result.app.name)}[/bold] ({escape(repo)})",
            soft_wrap=soft_wrap,
        )
        for issue in workflow.issues:
            console.print(f"  {escape(issue.summary)}", soft_wrap=soft_wrap)
            for detail in issue.details:
                console.print(f"    {escape(detail)}", soft_wrap=soft_wrap)
            if issue.url:
                console.print(
                    f"  Run: {escape(issue.url)}", soft_wrap=soft_wrap
                )
            if issue.run_id and workflow.repo:
                run = escape(issue.run_id)
                repo_arg = escape(workflow.repo)
                console.print(
                    "  Inspect logs: "
                    f"`gh run view {run} --repo {repo_arg} --log-failed`",
                    soft_wrap=soft_wrap,
                )
                console.print(
                    "  Fix the failing step locally and push, or rerun: "
                    f"`gh run rerun {run} --repo {repo_arg}`",
                    soft_wrap=soft_wrap,
                )
            elif workflow.state == "error":
                console.print(
                    "  Run `gh auth login`, confirm the repository is "
                    "accessible, then rerun `suite checkall`.",
                    soft_wrap=soft_wrap,
                )
            else:
                console.print(
                    "  Fix the failing step locally and push the fix, then "
                    "rerun `suite checkall`.",
                    soft_wrap=soft_wrap,
                )


def _column_indices(
    rows: Sequence[tuple[str, ...]],
    *,
    include_gitleaks: bool = False,
    include_workflows: bool,
    include_prs: bool = False,
) -> list[int]:
    """Drop blank optional columns, keeping requested flag columns."""
    columns = list(range(7))
    if any(row[7] for row in rows):
        columns.append(7)
    columns.append(8)
    if include_gitleaks:
        columns.append(9)
    if include_workflows:
        columns.append(10)
    if include_prs:
        columns.append(11)
    return columns


class _CheckTable:
    """Render the check table with a separately colored section rule."""

    def __init__(self, table: Table, section_style: str) -> None:
        self.table = table
        self.section_style = section_style

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        width = self.table.width or options.max_width
        lines = console.render_lines(
            self.table, options.update_width(width), pad=False
        )
        for line in lines:
            for segment in line:
                text = segment.text
                style = segment.style
                if SECTION_MARKER in text:
                    section_style = console.get_style(self.section_style)
                    if style is not None:
                        section_style = style + section_style
                    style = section_style
                    text = text.replace(SECTION_MARKER, "─")
                for placeholder, icon in VIEW_REPLACEMENTS.items():
                    text = text.replace(placeholder, icon)
                if text == segment.text and style == segment.style:
                    yield segment
                else:
                    yield Segment(text, style)
            yield Segment.line()


def _check_table(
    entries: Sequence[
        tuple[
            CheckResult,
            bool,
            bool | None,
            bool | None,
            WorkflowResult | None,
            PullRequestResult | None,
        ]
    ],
    rows: Sequence[Sequence[str]],
    headers: Sequence[str],
    console: Console,
    columns: Sequence[int],
) -> _CheckTable:
    table = Table(
        box=CHECK_BOX,
        border_style=CHECK_HEADER_STYLE,
        pad_edge=False,
        show_header=True,
        show_edge=False,
        header_style="bold",
        expand=False,
    )
    for header in headers:
        table.add_column(header, no_wrap=header in ("Detail", "Workflows"))
    for index, (
        (
            result,
            listed,
            has_completion,
            gitleaks_configured,
            workflow,
            pull_request,
        ),
        row,
    ) in enumerate(zip(entries, rows, strict=True)):
        full_styles = _check_styles(
            result,
            listed,
            has_completion,
            gitleaks_configured,
            workflow,
            pull_request,
        )
        styles = [full_styles[column] for column in columns]
        cells: list[Text] = []
        for cell_index, (cell, style) in enumerate(
            zip(row, styles, strict=True)
        ):
            column = columns[cell_index]
            cell = _check_display_cell(result, column, cell)
            cell = VIEW_PLACEHOLDERS.get(cell, cell)
            cells.append(Text(cell, style=style))
        table.add_row(*cells)
        if (
            result.app.kind == "misc"
            and index + 1 < len(entries)
            and entries[index + 1][0].app.kind != "misc"
        ):
            table.add_section()
    # Size the table from its contents and let long detail values overflow
    # the terminal instead of wrapping, matching how rows used to print.
    options = console.options.update_width(10_000)
    table.width = Measurement.get(console, options, table).maximum
    return _CheckTable(table, CHECK_SECTION_STYLE)


def _workflow_cell(workflow: WorkflowResult | None) -> str:
    if workflow is None or workflow.state in ("skipped", "running"):
        return "-"
    if workflow.state == "ok":
        return "✓"
    return "x"


def _view_cell(workflow: WorkflowResult | None) -> str:
    if workflow is not None and workflow.private:
        return VIEW_PRIVATE
    return VIEW_PUBLIC


def _gitleaks_cell(configured: bool | None) -> str:
    if configured is None:
        return "-"
    return "✓" if configured else "x"


def _pr_cell(pull_request: PullRequestResult | None) -> str:
    if pull_request is None or pull_request.state != "ok":
        return "-"
    return str(pull_request.count)


def _check_display_cell(result: CheckResult, column: int, cell: str) -> str:
    """Show a green checkmark in the terminal for clean status cells."""
    if result.state != "ok":
        return cell
    if column == 4 and result.changes == 0:
        return "✓"
    if column == 5 and result.upstream is not None and result.ahead == 0:
        return "✓"
    if column == 6 and result.upstream is not None and result.behind == 0:
        return "✓"
    return cell


def _check_row(
    result: CheckResult,
    listed: bool,
    has_completion: bool | None,
    gitleaks_configured: bool | None = None,
    workflow: WorkflowResult | None = None,
    pull_request: PullRequestResult | None = None,
    *,
    abbreviate_home: bool = False,
) -> tuple[str, ...]:
    name = result.app.name
    local_dir = (
        stored_path(result.app.local_dir)
        if abbreviate_home
        else display_path(result.app.local_dir)
    )
    project = "✓" if listed else "x"
    completion = (
        "-" if has_completion is None else ("✓" if has_completion else "x")
    )
    view_cell = _view_cell(workflow)
    gitleaks_cell = _gitleaks_cell(gitleaks_configured)
    workflow_cell = _workflow_cell(workflow)
    pr_cell = _pr_cell(pull_request)
    if result.state == "missing":
        return (
            name,
            local_dir,
            project,
            completion,
            "-",
            "-",
            "-",
            f"missing: {local_dir}",
            view_cell,
            gitleaks_cell,
            workflow_cell,
            pr_cell,
        )
    if result.state == "not-git":
        message = result.message or "not a git repository"
        return (
            name,
            local_dir,
            project,
            completion,
            "-",
            "-",
            "-",
            f"{message}: {local_dir}",
            view_cell,
            gitleaks_cell,
            workflow_cell,
            pr_cell,
        )
    if result.state == "error":
        return (
            name,
            local_dir,
            project,
            completion,
            "-",
            "-",
            "-",
            f"error: {result.message or 'unknown error'}",
            view_cell,
            gitleaks_cell,
            workflow_cell,
            pr_cell,
        )

    changes = (
        "clean" if result.changes == 0 else _plural(result.changes, "change")
    )
    if result.upstream is None:
        push = "-"
        pull = "no upstream"
    else:
        push = (
            "up to date"
            if result.ahead == 0
            else _plural(result.ahead, "commit")
        )
        pull = (
            "up to date"
            if result.behind == 0
            else _plural(result.behind, "commit")
        )

    detail = (
        "" if result.upstream is not None else result.branch or "detached HEAD"
    )
    return (
        name,
        local_dir,
        project,
        completion,
        changes,
        push,
        pull,
        detail,
        view_cell,
        gitleaks_cell,
        workflow_cell,
        pr_cell,
    )


def _workflow_style(workflow: WorkflowResult | None) -> str:
    if workflow is None or workflow.state in ("skipped", "running"):
        return "dim"
    if workflow.state == "ok":
        return "green"
    return "red"


def _gitleaks_style(configured: bool | None) -> str:
    if configured is None:
        return "dim"
    return "green" if configured else "red"


def _pr_style(pull_request: PullRequestResult | None) -> str:
    if pull_request is None or pull_request.state == "skipped":
        return "dim"
    if pull_request.state == "error":
        return "red"
    return "green" if pull_request.count == 0 else "yellow"


def _check_styles(
    result: CheckResult,
    listed: bool,
    has_completion: bool | None,
    gitleaks_configured: bool | None = None,
    workflow: WorkflowResult | None = None,
    pull_request: PullRequestResult | None = None,
) -> tuple[str, ...]:
    project = "green" if listed else "red"
    completion = (
        "dim"
        if has_completion is None
        else "green"
        if has_completion
        else "red"
    )
    view_style = ""
    gitleaks_style = _gitleaks_style(gitleaks_configured)
    workflow_style = _workflow_style(workflow)
    pr_style = _pr_style(pull_request)
    if result.state != "ok":
        return (
            "bold red",
            "dim",
            project,
            completion,
            "dim",
            "dim",
            "dim",
            "red",
            view_style,
            gitleaks_style,
            workflow_style,
            pr_style,
        )

    changes = "green" if result.changes == 0 else "yellow"
    if result.upstream is None:
        push = "dim"
        pull = "yellow"
    else:
        push = "green" if result.ahead == 0 else "yellow"
        pull = "green" if result.behind == 0 else "yellow"
    return (
        "bold bright_white",
        "dim",
        project,
        completion,
        changes,
        push,
        pull,
        "dim",
        view_style,
        gitleaks_style,
        workflow_style,
        pr_style,
    )


def _app_sort_key(app: App) -> tuple[int, str]:
    """Sort misc collections first, then applications, each by name."""
    return (0 if app.kind == "misc" else 1, app.name.casefold())


def _cmd_add(
    ctx: click.Context,
    config: Config,
    name: str,
    path: Path,
    remote: str | None,
    description: str | None,
    misc: bool,
) -> int:
    out, _ = _consoles_for(ctx)
    name = name.strip()
    if not name:
        raise SuiteError("application name cannot be empty")

    local_dir = absolute_path(path)
    if not local_dir.is_dir():
        raise SuiteError(
            f"path is not an existing directory: {display_path(local_dir)}"
        )

    remote = (remote or "").strip() or get_remote_url(local_dir)
    if remote is None:
        raise SuiteError(f"no git remote found for {display_path(local_dir)}")

    app = App(
        name=name,
        local_dir=local_dir,
        remote=remote,
        description=(description or "").strip() or None,
        kind="misc" if misc else "app",
    )
    existing = config.find(app.name)
    if existing is not None and not click.confirm(
        f"App {app.name!r} already exists. Overwrite?", default=False
    ):
        out.print(f"[yellow]Kept existing[/yellow] {escape(app.name)}.")
        return 0

    config.add_app(app, overwrite=existing is not None)
    config.save()

    action = "Updated" if existing is not None else "Added"
    out.print(
        f"{action} {escape(app.name)} -> {escape(stored_path(app.local_dir))}"
    )
    return 0


def _cmd_install(ctx: click.Context, config: Config, name: str) -> int:
    out, err = _consoles_for(ctx)
    name = name.strip()
    if not name:
        raise SuiteError("application name cannot be empty")

    app = config.find(name)
    if app is None:
        raise SuiteError(f"app {name!r} is not configured")
    if app.local_dir.exists():
        err.print(
            f"[yellow]warning:[/yellow] app {escape(app.name)} already exists "
            f"at {escape(display_path(app.local_dir))}; skipping install",
            soft_wrap=True,
        )
        return 0
    if app.remote is None:
        raise SuiteError(f"no git remote configured for {name!r}")

    clone_app(app.remote, app.local_dir)
    out.print(
        f"Installed {escape(app.name)} -> {escape(display_path(app.local_dir))}"
    )
    return 0


def _cmd_remove(ctx: click.Context, config: Config, name: str) -> int:
    out, _ = _consoles_for(ctx)
    app = config.remove_app(name.strip())
    config.save()
    out.print(
        f"Removed {escape(app.name)} ({escape(stored_path(app.local_dir))})"
    )
    return 0


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    if count == 1:
        return f"1 {singular}"
    return f"{count} {plural if plural is not None else singular + 's'}"

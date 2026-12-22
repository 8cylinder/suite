# suite

`suite` keeps a local database of your applications and checks each one for
uncommitted changes, commits waiting to be pulled, and installed bash
completions.

Repository: <https://github.com/8cylinder/suite>

## Requirements

- Python 3.11 or newer.
- [uv](https://docs.astral.sh/uv/).
- make and git.
- bash >= 4.4 for the completion script.
- bash-completion >= 2.18 for automatic completion loading.
- gitleaks >= 8.19 to commit; see the
  [gitleaks install instructions](https://github.com/gitleaks/gitleaks#installing).

`suite` is supported on Linux and macOS. The completion script is bash-only;
zsh and fish are not supported.

## Installation

Clone the repository and install from source:

```sh
git clone https://github.com/8cylinder/suite.git
cd suite
make sync
make install
```

`make install` installs the `suite` command, writes the bash completion
script, and installs the man page. To install only the command, run
`uv tool install --editable --force .`.

## Quick start

Add an application whose checkout already exists:

```sh
suite add cm ~/dev/cm
```

Check every application:

```sh
suite check
```

Check only the applications you name:

```sh
suite check cm tether
```

Check every application including GitHub Actions workflows and open pull
requests:

```sh
suite checkall
```

## Command reference

| Command | Description |
| --- | --- |
| `suite check [APP ...] [--no-fetch] [--update-dot-project]` | Check applications for uncommitted changes, commits to pull, installed completions, and prompt-project registration. |
| `suite checkall [APP ...] [--no-fetch] [--update-dot-project] [--merge-pr]` | Run `check` and also check gitleaks commit hooks, GitHub Actions workflow status, and open pull request counts, optionally prompting to merge each open pull request. |
| `suite` | Check every application; same as `suite check`. |
| `suite update` | Pull remote commits for clean applications, asking before each pull and offering `make install`. |
| `suite add NAME PATH [-r/--remote URL] [--description TEXT] [--misc]` | Add an application whose checkout already exists at `PATH`. |
| `suite install APP` | Clone a configured application into its local directory. |
| `suite remove NAME` | Remove an application from the database. |
| `suite -h`, `suite --help` | Show help for `suite` or a subcommand. |

Run `suite --help` or `man suite` for the complete option list.

### Global options

| Option | Description |
| --- | --- |
| `-h`, `--help` | Show help for `suite` or a subcommand. |
| `--version` | Print the installed version. |
| `--config` | Print the absolute config file path and exit without creating it. |
| `--completions` | Write the bash completion script and exit. |
| `--color [auto\|always\|never]` | Control colored output. Defaults to `auto`. |

`--config`, `--completions`, `--color`, `--version`, and `--help` are root
options and must appear before a subcommand.

With `--color=auto`, `NO_COLOR` disables color and `FORCE_COLOR` forces it.
`TERM=dumb` also disables color for `auto`. `--color=always` and
`--color=never` take precedence over the environment.

### `check`

```text
suite check [APP ...] [--no-fetch] [--update-dot-project]
```

- `APP ...`: check only these applications. Unknown names are an error.
- `--no-fetch`: use cached remote state instead of running `git fetch`.
- `--update-dot-project`: add missing applications to `~/.prompt-projects`
  before printing the table.

Running `suite` without a command is the same as `suite check`.

### `checkall`

```text
suite checkall [APP ...] [--no-fetch] [--update-dot-project] [--merge-pr]
```

`checkall` runs the same checks as `check`, with gitleaks commit-hook checks,
GitHub Actions workflow status, and open pull request counts always enabled. It
accepts the same application arguments and options as `check`, and adds
**Gitleaks**, **Workflows**, and **PRs** columns to the table.

- `--merge-pr`: after checking, prompt for each open pull request and merge it
  with `gh pr merge --merge` when confirmed, or skip it when declined.

Applications are checked in parallel, one thread per application, then printed
once every check has finished, in alphabetical order by name. On a terminal a
spinner is shown while the checks run. When stdout is not a terminal, the
header is omitted and the remaining columns are separated by a single tab, so
each application is one line of tab-separated fields (for example
`suite check | sort`, or `suite check | cut -f1,5-9`). When no row has a detail
value, the Detail field is omitted and each line has eight fields instead of
nine. For `suite checkall`, the View field follows Detail, the Gitleaks field
follows View, the Workflows field follows Gitleaks, and the PRs field follows
Workflows.

For every application, `suite check` and `suite checkall`:

1. Verifies the local directory exists and is a git working tree.
2. Runs `git fetch --all` so remote state is current (disable with
   `--no-fetch`).
3. Counts uncommitted, staged, and untracked files as **changes to commit**.
4. Compares `HEAD` with its upstream branch to count **commits to pull** and
   **commits to push**.
5. Checks whether the app has a bash completion script installed.
6. Checks whether the application is registered in `~/.prompt-projects`.
7. In `checkall`, checks whether the application's effective `pre-commit` hook
   is executable and invokes `gitleaks`.
8. In `checkall`, checks the latest GitHub Actions run for each workflow on
   the checkout's current branch, falling back to the repository's default
   branch when the checkout is detached.
9. In `checkall`, counts all open (unmerged) pull requests in the repository.

The **Local dir** column shows the absolute path to the application's local
checkout, abbreviating the user's home directory as `~`. Piped output always
uses the full absolute path without `~`.

The **PRJ** column shows `✓` when an entry in `~/.prompt-projects` has the
application's local path, regardless of the project name in that file, and
`x` when it is missing. Paths are normalized for `~`, relative segments, and
symlinks before comparison. Pass `--update-dot-project` to append missing
applications to `~/.prompt-projects` before the table is printed.

The **CMP** column shows `✓` when the application's completion script is
installed at `~/.local/share/bash-completion/completions/APP.bash` (or
`$XDG_DATA_HOME/bash-completion/completions/APP.bash` when `XDG_DATA_HOME` is
set), and `x` when it is missing. Install completions with
`APP --completions`. Misc entries show a dim `-` because completions do not
apply to them. A missing script is informational: it does not affect `check`'s
exit code.

The **To commit**, **To push**, and **To pull** columns show a green `✓` in
the terminal when the application is clean, has nothing to push, or has nothing
to pull, respectively. Otherwise they show the change or commit count, `-` when
there is no upstream branch, or `no upstream` in the **To pull** column. Piped
output keeps the text `clean` and `up to date` instead of a checkmark.

The **Detail** column stays blank for applications that track an upstream
branch. It shows the local branch when there is no upstream, `detached HEAD`
when the checkout is detached, and the reason an application is missing, is
not a git repository, or could not be inspected. When every row is blank the
column is omitted entirely.

The **Gitleaks** column appears only in `suite checkall`. It shows `✓` when
the repository's effective `pre-commit` hook is executable and invokes
`gitleaks` (for example `gitleaks git --staged`), and `x` when the hook is
missing, is not executable, or does not invoke `gitleaks`. The hook directory
is resolved through `core.hooksPath` when configured, otherwise `.git/hooks`,
so a committed `.githooks/pre-commit` that has not been activated shows `x`.
Misc entries and applications that could not be inspected show a dim `-`. The
check inspects hook configuration only, not whether `gitleaks` is installed on
`PATH`, and a missing hook is informational: it does not affect `checkall`'s
exit code. Run `make hooks` in an application to activate its hook.

The **Workflows** column appears only in `suite checkall`. It shows `✓` when
every latest workflow run passed, `x` when a workflow failed or could not be
checked, and `-` for misc entries, non-GitHub remotes, repositories with no
runs, and workflows still running. Workflow checks use the application's
configured GitHub remote and the `gh` CLI.

The **PRs** column appears only in `suite checkall`. It shows the number of all
open (unmerged) pull requests in the application's GitHub repository, and `-`
for misc entries, non-GitHub remotes, and lookups that failed. Pull request
counts use the application's configured GitHub remote and the `gh` CLI.
Lookup failures are reported as warnings and do not by themselves make
`checkall` exit `1`.

When open pull requests are found, `suite checkall` prints a **Pull requests**
section below the table, grouped by application. Each entry shows the pull
request number and title, a `(draft)` marker when applicable, its author,
source and target branches, and its URL. A blank line separates each pull
request. Piped output writes this section to stderr so the tab-separated rows
stay clean.

With `--merge-pr`, `suite checkall` then loops through every open pull request
and asks `Merge APP #NUMBER TITLE? [y/N]`. Confirming merges the pull request;
declining skips it. Merge failures are reported and the remaining pull
requests are still offered. Pressing Ctrl-C exits the merge loop without a
traceback.

The **View** column shows a red `🔒︎` for an application whose configured
remote is a private GitHub repository and a green `🌐︎` for a public one (for
example `dotfig-store`). Visibility is checked with `gh repo view` for every
application, including misc entries, on every `suite` run independently of
`checkall`. The lookup is best-effort. Piped output includes the same icons
without color.

After the table, `suite checkall` prints a **Workflow issues** section
for each application with failed workflows or check errors. Each entry names
the application and repository, describes every failed workflow with its
failed job and step, and adds several relevant detail lines. Those details come
from GitHub check-run annotations when available and from the failed step logs,
prioritizing explicit error annotations, tracebacks and tool errors, and the
last meaningful output before GitHub's generic exit-code message. Each entry
also links the run and shows how to inspect the logs
(`gh run view RUN --repo OWNER/REPO --log-failed`), rerun the workflow
(`gh run rerun RUN --repo OWNER/REPO`), or authenticate and check the repository
again for `gh` errors. Multi-line `gh` errors are preserved instead of showing
only the first line. Piped output writes this section to stderr so the
tab-separated rows stay clean.

If at least one application has a GitHub remote, `suite checkall` verifies
that `gh` is installed and authenticated before checking anything; otherwise
it exits `2` with a message telling you to run `gh auth login`. Workflow and
pull request requests run in parallel with the git checks. All repositories
are checked before the command exits, and failures or workflow check errors
make `checkall` exit `1` after the table and issue details are printed.

Misc entries are grouped at the top of the list and separated from applications
by the same rule used below the headers: the header rule is 50% grey and the
group rule is 25% grey. Within each group, entries are sorted by name. Piped
output uses the same ordering.

The table is colorized with [Rich](https://github.com/Textualize/rich): green
checkmarks for clean or up-to-date values, yellow for changes or commits to
pull/push,
red for unregistered projects, missing completions, application problems, and
failed or errored workflows, and dim for neutral details and workflows that are
skipped or still running. Application names are bold bright white, and turn
red when the app has a problem. Private repository locks are red and public
repository globes are green. The rule below the headers is 50% grey. Colors are
disabled automatically when output is not a terminal, along with the header.

```text
App     Local dir          PRJ  CMP  To commit    To push      To pull      Detail              View
────────────────────────────────────────────────────────────────────────────────────────────────────────
bin     ~/bin              x    -    ✓            ✓            ✓                                 🌐︎
────────────────────────────────────────────────────────────────────────────────────────────────────────
cm      ~/dev/cm           x    ✓    2 changes    1 commit     3 commits                     🌐︎
tether  ~/dev/tether       ✓    x    ✓            ✓            ✓                                 🌐︎
prism   ~/dev/prism        ✓    x    -            -            -            missing: ~/dev/prism  🔒︎
```

### `update`

```text
suite update
```

`update` fetches every application, then considers only applications that are
clean and have commits behind their upstream. Applications with uncommitted
changes, commits to push, no upstream branch, a detached HEAD, or a failed
fetch are skipped.

For each application with remote updates, `update` asks `Pull APP? [Y/n]`.
Confirming fast-forwards the checkout with `git pull --ff-only`. After a
successful pull, if the application has a `make install` target, it asks
`Run "make install"? [Y/n]` before running it.

```console
$ suite update
Pull cm? [Y/n]: y
Pulled cm
Run "make install"? [Y/n]: y
Installed cm
```

Pull and `make install` failures are reported and the command continues with
the remaining applications. It exits `1` when anything failed.

### `add`

```text
suite add NAME PATH [-r/--remote URL] [--description TEXT] [--misc]
```

`PATH` must point at an existing directory. `add` saves the checkout's git
remote (preferring `origin`) to the config; use `--remote` to override the
detected URL. If the checkout has no remote, `suite add` fails.

Use `--misc` for a directory such as `~/bin` that holds a collection of small
apps and docs rather than a single application. Misc entries are stored with
`kind = "misc"` and are not checked for bash completions.

If `NAME` is already configured, `add` asks before overwriting the existing
record. Confirming replaces the stored local directory, remote, description,
and misc flag; declining leaves the record unchanged.

### `install`

```text
suite install APP
```

`APP` must be an application name in the configuration. `install` creates the
application's `local_dir` and clones its configured `remote` into it. This is
how you populate a configuration on a new machine, or restore a checkout that
is missing.

If the application is not configured, `install` exits with an error. If the
application's `local_dir` already exists, or it has no `remote`, `install`
prints a warning or error and exits without cloning.

```console
$ suite install cm
Installed cm -> /home/user/dev/cm
```

### `remove`

```text
suite remove NAME
```

Removes an application from the database. It does not delete the checkout.

### Exit codes

- `0`: success. `check` also exits `0` when every app was inspected
  successfully, even if there are uncommitted changes or commits to pull/push.
- `1`: `check` or `checkall` found an app that is missing, is not a git
  repository, or cannot be inspected; in `checkall`, a workflow failed or
  could not be checked, a merge failed, or merging was cancelled with Ctrl-C.
  Ctrl-C outside the merge loop also exits `1` without a traceback.
- `2`: a configuration, usage, or command error, including running `checkall`
  when `gh` is missing or not authenticated.

If a fetch fails, `suite` shows a warning and still reports the state it can
read from the cached remote-tracking branch.

## Configuration

The configuration is a TOML file in the platform config directory. Print the
exact path with:

```sh
suite --config
```

| Platform | Default path |
| --- | --- |
| Linux | `~/.config/suite/config.toml` |
| macOS | `~/Library/Application Support/suite/config.toml` |
| Windows | `%LOCALAPPDATA%\suite\config.toml` |

The first command that needs the database creates an empty config file with
mode `0600`. A missing file is not an error. Older YAML configurations are not
converted automatically; convert each `apps:` entry into an `[[app]]` block.

```toml
# ~/.config/suite/config.toml
apps_root = "~/dev"

[[app]]
name = "cm"
local_dir = "~/dev/cm"
remote = "git@github.com:8cylinder/commit.git"
description = "Generate a git commit message from the working-tree diff."

[[app]]
name = "tether"
local_dir = "~/dev/tether"
remote = "git@github.com:8cylinder/tether.git"

[[app]]
name = "bin"
local_dir = "~/bin"
kind = "misc"
```

Paths may be absolute or start with `~` or an environment variable such as
`$HOME` or `${HOME}`. Relative paths are resolved against the config file's
directory. `suite add` stores paths under the home directory with `~` and all
other paths as absolute paths. In a terminal, `suite check` displays paths
under the home directory with `~`; piped output always prints the full
absolute path.

Precedence is command-line option, then the config value, then the code
default. Invalid TOML names the file and exits nonzero; unknown keys produce a
warning on stderr and are ignored.

## Bash completions

```sh
suite --completions
```

The command writes a static script named `suite.bash` and prints only its
absolute path to stdout. The source command and any warnings go to stderr:

```console
$ suite --completions
/home/user/.local/share/bash-completion/completions/suite.bash
To use it in this shell:
  source /home/user/.local/share/bash-completion/completions/suite.bash
```

Resolve the destination in this order:

1. The first non-empty `BASH_COMPLETION_USER_DIR` entry.
2. `XDG_DATA_HOME` when set.
3. `~/.local/share`.

The script requires bash >= 4.4. Automatic loading requires bash-completion
>= 2.18, which prefers the `.bash` suffix. On macOS, `/bin/bash` is 3.2 and the
default login shell is zsh; install a newer bash (for example
`brew install bash`) and source the script from bash. zsh is not supported.

## Man page

```sh
man suite
```

`make install` builds and installs the page to
`${XDG_DATA_HOME:-$HOME/.local/share}/man/man1/suite.1`. If `man suite` cannot
find it, add that directory to `MANPATH`. Installing the package with
`uv tool install` alone installs the command but not the man page.

Build the page without installing it with `make man`; the output is
`docs/_build/man/suite.1`.

## Development

```sh
make sync    # install dependencies
make hooks   # install the git hook that blocks secrets
make fmt     # format with ruff
make lint    # lint and autofix with ruff
make type    # type-check with ty
make test    # run pytest with coverage
make check   # format check, lint, type check, tests, and man page
make build   # build the wheel and sdist into dist/
```

`make hooks` sets `core.hooksPath` to `.githooks`; run it once per clone. The
hook refuses commits when gitleaks is missing or older than 8.19. Commit with
`git commit --no-verify` to bypass it. CI runs `make secrets`, so a bypassed
secret is still caught before it reaches the default branch.

`make secrets` scans the repository history with gitleaks and needs `gitleaks`
on `PATH`.

Run one test with:

```sh
uv run pytest tests/test_cli.py::test_first_run_creates_config
```

## License

`suite` is licensed under GPL-2.0-only. See [LICENSE](LICENSE).

Copyright (C) 2026 Sheldon McGrandle.

## Contributing and issues

Report bugs and request features at
<https://github.com/8cylinder/suite/issues>. The repository is at
<https://github.com/8cylinder/suite>.

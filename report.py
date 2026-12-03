"""Terminal reports about a GitHub account.

uv run report.py actions summary [--month YYYY-MM | --last-month]
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime, timedelta
from typing import Annotated

import typer
from asyncgh import api_json
from repokit import run_cli
from rich.console import Console, RenderableType
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    ProgressColumn,
    SpinnerColumn,
    Task,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text
from stamina.instrumentation import set_on_retry_hooks

from actions_usage import ActionsUsage, UsageRow, fetch_actions_usage
from digest import _console, _log, _log_retry

app = typer.Typer(no_args_is_help=True, help="GitHub account reports.")
actions = typer.Typer(no_args_is_help=True, help="Actions usage and budget.")
app.add_typer(actions, name="actions")

Owner = Annotated[
    str | None,
    typer.Option(envvar="GH_OWNER", help="Account to report on (default: you)."),
]
Month = Annotated[
    str | None, typer.Option(metavar="YYYY-MM", help="Month (default: this month).")
]
LastMonth = Annotated[bool, typer.Option(help="Report the previous month.")]
TopRepos = Annotated[int, typer.Option(min=1, help="Repos to list.")]
Budget = Annotated[float, typer.Option(help="Included monthly budget in USD.")]


def _now() -> datetime:
    return datetime.now(UTC)


class _MultiStepColumn(ProgressColumn):
    """Another column, left blank for tasks with no steps to count."""

    def __init__(self, column: ProgressColumn) -> None:
        super().__init__()
        self.column = column

    def render(self, task: Task) -> RenderableType:
        return self.column.render(task) if task.total != 1 else ""


def _progress() -> Progress:
    """Spinner and bars on stderr, cleared once done so only the report stays.
    Nothing is drawn when stderr isn't a terminal.
    """
    return Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        _MultiStepColumn(BarColumn()),
        _MultiStepColumn(MofNCompleteColumn()),
        TimeElapsedColumn(),
        console=_console,
        transient=True,
        disable=not _console.is_terminal,
    )


def _until(month: str | None, last_month: bool) -> datetime:
    """The last moment to report on: now for the current month, otherwise the
    end of the chosen one.
    """
    now = _now()
    if month and last_month:
        raise typer.BadParameter("--month and --last-month are mutually exclusive")
    if last_month:
        start = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
    elif month:
        try:
            start = datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC)
        except ValueError:
            raise typer.BadParameter(f"{month!r} is not a YYYY-MM month") from None
    else:
        return now
    if (start.year, start.month) > (now.year, now.month):
        raise typer.BadParameter(f"{month} is in the future")
    if (start.year, start.month) == (now.year, now.month):
        return now
    last_day = calendar.monthrange(start.year, start.month)[1]
    return start.replace(day=last_day, hour=23, minute=59, second=59)


def _fetch(
    owner: str | None,
    until: datetime,
    *,
    top_repos: int = 5,
    top_workflows: int = 0,
    budget: float = 12.0,
    workflow_repos: set[str] | None = None,
) -> ActionsUsage:
    result: list[ActionsUsage | None] = []

    async def entrypoint(_: None) -> int:
        if top_workflows and not _console.is_terminal:
            _log("Reading workflow runs; this can take a minute or two...")
        with _progress() as progress:
            login = owner
            if not login:
                lookup = progress.add_task("Finding your account", total=1)
                login = (await api_json("GET", "/user"))["login"]
                progress.advance(lookup)
            result.append(
                await fetch_actions_usage(
                    login,
                    until,
                    top_repos=top_repos,
                    top_workflows=top_workflows,
                    budget=budget,
                    workflow_repos=workflow_repos,
                    log=_log,
                    progress=progress,
                )
            )
        return 0

    code = run_cli(entrypoint, None)
    if code or result[0] is None:
        raise typer.Exit(code or 1)
    return result[0]


def _print_table(title: str, rows: list[UsageRow], *, workflows: bool = False) -> None:
    table = Table(title=title, title_justify="left")
    table.add_column("Repo")
    if workflows:
        table.add_column("Workflow")
    table.add_column("Minutes", justify="right")
    if not workflows:
        table.add_column("List price", justify="right")
    for row in rows:
        # Text, so a name containing [brackets] isn't read as rich markup
        cells = [Text(row.repo)]
        if workflows:
            cells.append(Text(row.workflow))
        cells.append(Text(str(row.minutes)))
        if not workflows:
            cells.append(Text(f"${row.cost:.2f}"))
        table.add_row(*cells)
    Console().print(table)


def _print_budget(usage: ActionsUsage, until: datetime) -> None:
    summary, trend, behind = usage.pace(until)
    color = "green" if behind else "red"
    Console().print(
        f"Actions usage, {until:%Y-%m}\n"
        f"Included budget: ${usage.budget_used:.2f} of ${usage.budget:.2f} "
        f"({summary} [{color}]{trend}[/]), {usage.private_minutes} private-repo minutes",
        highlight=False,
    )


@actions.command()
def summary(
    owner: Owner = None,
    month: Month = None,
    last_month: LastMonth = False,
    top: TopRepos = 5,
    workflows: Annotated[
        int, typer.Option(min=0, help="Workflows to list; 0 skips.")
    ] = 10,
    budget: Budget = 12.0,
) -> None:
    """Budget, top repos, top private repos and top workflows."""
    until = _until(month, last_month)
    usage = _fetch(owner, until, top_repos=top, top_workflows=workflows, budget=budget)
    _print_budget(usage, until)
    _print_table("Top repos", usage.top_repos)
    _print_table("Top private repos", usage.top_private)
    if usage.top_workflows is not None:
        _print_table("Top private-repo workflows", usage.top_workflows, workflows=True)


@actions.command()
def repos(
    owner: Owner = None,
    month: Month = None,
    last_month: LastMonth = False,
    top: TopRepos = 5,
    private: Annotated[
        bool, typer.Option("--private", help="Private repos only.")
    ] = False,
) -> None:
    """Top repos by minutes."""
    usage = _fetch(owner, _until(month, last_month), top_repos=top)
    if private:
        _print_table("Top private repos", usage.top_private)
    else:
        _print_table("Top repos", usage.top_repos)


@actions.command()
def workflows(
    owner: Owner = None,
    month: Month = None,
    last_month: LastMonth = False,
    top: Annotated[int, typer.Option(min=1, help="Workflows to list.")] = 10,
    repo: Annotated[
        list[str] | None, typer.Option(help="Limit to this repo (repeatable).")
    ] = None,
) -> None:
    """Top private-repo workflows by minutes."""
    usage = _fetch(
        owner,
        _until(month, last_month),
        top_workflows=top,
        workflow_repos=set(repo) if repo else None,
    )
    if usage.top_workflows is None:
        raise typer.Exit(1)
    _print_table("Top private-repo workflows", usage.top_workflows, workflows=True)


@actions.command()
def budget(
    owner: Owner = None,
    month: Month = None,
    last_month: LastMonth = False,
    budget: Budget = 12.0,
) -> None:
    """Included budget used."""
    until = _until(month, last_month)
    _print_budget(_fetch(owner, until, budget=budget), until)


if __name__ == "__main__":
    set_on_retry_hooks([_log_retry])
    app()

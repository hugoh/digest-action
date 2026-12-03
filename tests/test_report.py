from datetime import UTC, datetime

import pytest
from rich.console import Console
from rich.progress import SpinnerColumn
from rich.text import Text
from typer.testing import CliRunner

import report
from actions_usage import ActionsUsage, UsageRow

NOW = datetime(2026, 1, 15, tzinfo=UTC)
USAGE = ActionsUsage(
    top_repos=[UsageRow("pub-repo", 500, 3.0)],
    top_private=[UsageRow("priv-repo", 100, 6.0)],
    top_workflows=[UsageRow("priv-repo", 42, workflow="Deploy [prod]")],
    private_minutes=100,
    budget_used=6.0,
    budget=12.0,
)


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    async def fake(owner, until, **options):
        recorded.append({"owner": owner, "until": until, **options})
        return USAGE

    monkeypatch.setattr(report, "fetch_actions_usage", fake)
    monkeypatch.setattr(report, "_now", lambda: NOW)
    monkeypatch.setenv("GH_OWNER", "hugoh")
    monkeypatch.setenv("COLUMNS", "120")
    return recorded


def _run(*args):
    return CliRunner().invoke(report.app, ["actions", *args])


@pytest.mark.parametrize(
    ("flags", "month"),
    [
        ([], (2026, 1)),
        (["--last-month"], (2025, 12)),
        (["--month", "2025-02"], (2025, 2)),
    ],
)
def test_month_selection(calls, flags, month):
    result = _run("budget", *flags)

    assert result.exit_code == 0, result.output
    until = calls[0]["until"]
    assert (until.year, until.month) == month


@pytest.mark.parametrize(
    "flags",
    [
        ["--month", "2025-13"],
        ["--month", "March"],
        ["--month", "2026-02"],
        ["--month", "2025-12", "--last-month"],
    ],
)
def test_rejects_bad_month(calls, flags):
    assert _run("budget", *flags).exit_code == 2
    assert not calls


def test_summary_shows_every_report(calls):
    result = _run("summary")

    assert result.exit_code == 0, result.output
    for text in ("$6.00", "50%", "pub-repo", "priv-repo", "Deploy [prod]"):
        assert text in result.output
    assert calls[0]["top_workflows"] == 10


def test_budget_reports_the_pace(calls):
    result = _run("budget")

    # 15 of January's 31 days gone is 48%, with 50% of the budget spent
    assert "(50% · 16d ⇡2%)" in result.output


@pytest.mark.parametrize(("day", "trend", "color"), [(15, "⇡2%", 31), (20, "⇣15%", 32)])
def test_budget_colors_the_pace(calls, monkeypatch, day, trend, color):
    monkeypatch.setattr(report, "_now", lambda: NOW.replace(day=day))
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)

    result = CliRunner().invoke(report.app, ["actions", "budget"], color=True)

    assert f"\x1b[{color}m{trend}\x1b[0m" in result.output


def test_budget_skips_the_slow_workflow_fetch(calls):
    result = _run("budget", "--budget", "18")

    assert (calls[0]["top_workflows"], calls[0]["budget"]) == (0, 18.0)
    assert "pub-repo" not in result.output


def test_repos_private_only(calls):
    result = _run("repos", "--private", "--top", "3")

    assert calls[0]["top_repos"] == 3
    assert "priv-repo" in result.output
    assert "pub-repo" not in result.output


def test_workflows_can_be_limited_to_repos(calls):
    result = _run("workflows", "--repo", "iac", "--repo", "config")

    assert result.exit_code == 0, result.output
    assert calls[0]["workflow_repos"] == {"iac", "config"}


@pytest.mark.parametrize("usage", [None, ActionsUsage([], [], None, 0, 0.0, 12.0)])
def test_fails_when_the_report_is_unavailable(calls, monkeypatch, usage):
    async def fake(owner, until, **options):
        return usage

    monkeypatch.setattr(report, "fetch_actions_usage", fake)

    assert _run("workflows").exit_code == 1


@pytest.mark.parametrize(
    ("env", "flags", "owner", "lookups"),
    [
        (None, [], "me", 1),
        ("from-env", [], "from-env", 0),
        ("from-env", ["--owner", "from-flag"], "from-flag", 0),
    ],
)
def test_owner_defaults_to_the_authenticated_user(
    calls, monkeypatch, env, flags, owner, lookups
):
    seen = []

    async def fake_api_json(method, path):
        seen.append((method, path))
        return {"login": "me"}

    monkeypatch.setattr(report, "api_json", fake_api_json)
    if env:
        monkeypatch.setenv("GH_OWNER", env)
    else:
        monkeypatch.delenv("GH_OWNER")

    result = _run("budget", *flags)

    assert result.exit_code == 0, result.output
    assert calls[0]["owner"] == owner
    assert seen == [("GET", "/user")] * lookups


def test_shows_progress_while_fetching(calls):
    _run("budget")

    progress = calls[0]["progress"]
    assert any(isinstance(c, SpinnerColumn) for c in progress.columns)
    assert progress.live.transient


def test_shows_progress_during_the_account_lookup(calls, monkeypatch):
    bars = []
    shown = []
    make_progress = report._progress

    def spy():
        bars.append(make_progress())
        return bars[-1]

    async def fake_api_json(method, path):
        shown.extend(task.description for bar in bars for task in bar.tasks)
        return {"login": "me"}

    monkeypatch.setattr(report, "_progress", spy)
    monkeypatch.setattr(report, "api_json", fake_api_json)
    monkeypatch.delenv("GH_OWNER")

    result = _run("budget")

    assert result.exit_code == 0, result.output
    assert shown == ["Finding your account"]


@pytest.mark.parametrize(("total", "has_bar"), [(1, False), (12, True)])
def test_single_step_tasks_show_only_a_spinner(total, has_bar):
    progress = report._progress()
    progress.add_task("Working", total=total)
    # an unfilled bar is only drawn in color
    console = Console(width=120, force_terminal=True, color_system="standard")

    with console.capture() as capture:
        console.print(progress.get_renderable())
    shown = Text.from_ansi(capture.get()).plain

    assert "Working" in shown
    assert ("━" in shown) is has_bar
    assert (f"0/{total}" in shown) is has_bar

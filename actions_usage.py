"""GitHub Actions usage for a calendar month: the top repos, the top
private workflows, and how much of the account's included budget is spent.

Standard runners are free on public repos, so only private repos draw from the
budget -- which GitHub expresses in dollars, not minutes, because runners are
priced differently (https://docs.github.com/en/billing/concepts/product-billing/github-actions).

Repo totals come from the billing API. That has no per-workflow breakdown, so
workflow minutes are rebuilt from run and job timings.
"""

from __future__ import annotations

import asyncio
import calendar
import math
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from asyncgh import GhError, GhRateLimitError, api_json, fetch_repos, graphql
from repokit import DEFAULT_JOBS
from rich.progress import Progress, TaskID


@dataclass
class UsageRow:
    repo: str
    minutes: int
    cost: float = 0.0
    workflow: str = ""


@dataclass
class ActionsUsage:
    top_repos: list[UsageRow]
    top_private: list[UsageRow]
    top_workflows: list[UsageRow] | None
    private_minutes: int
    budget_used: float
    budget: float

    @property
    def budget_percent(self) -> float:
        return 100 * self.budget_used / self.budget if self.budget else 0.0

    def pace(self, until: datetime) -> tuple[str, str, bool]:
        """E.g. ("1% · 30d", "⇣2%", True): budget used and days left in the
        month; how far spend is above (⇡) or below (⇣) the share of days gone
        by; and whether it is below, leaving room to spend more.
        """
        days = calendar.monthrange(until.year, until.month)[1]
        used = round(self.budget_percent)
        delta = used - round(100 * until.day / days)
        trend = f"{'⇡' if delta > 0 else '⇣'}{abs(delta)}%" if delta else "on pace"
        return f"{used}% · {days - until.day}d", trend, delta < 0


def _top(rows: list[UsageRow], n: int) -> list[UsageRow]:
    return sorted(rows, key=lambda r: r.minutes, reverse=True)[:n]


def _repo_rows(items: list[dict]) -> list[UsageRow]:
    minutes: Counter[str] = Counter()
    cost: Counter[str] = Counter()
    for item in items:
        if (
            item["product"].lower() != "actions"
            or item["unitType"].lower() != "minutes"
        ):
            continue
        minutes[item["repositoryName"]] += item["quantity"]
        cost[item["repositoryName"]] += item["grossAmount"]
    return [UsageRow(repo, round(m), cost[repo]) for repo, m in minutes.items()]


async def _list_all(path: str, key: str, params: dict) -> list[dict]:
    """Pages through the Actions endpoints, which wrap their array in an object
    and so can't go through asyncgh's paginated().
    """
    items: list[dict] = []
    page = 1
    while True:
        body = await api_json(
            "GET", path, params={**params, "per_page": "100", "page": str(page)}
        )
        items.extend(body[key])
        if not body[key] or len(items) >= body.get("total_count", 0):
            return items
        page += 1


_SUITES_QUERY = """query($ids: [ID!]!) {
  nodes(ids: $ids) { ... on CheckSuite {
    workflowRun { workflow { name } }
    checkRuns(first: 100, filterBy: {checkType: ALL}) {
      pageInfo { hasNextPage }
      nodes { id startedAt completedAt conclusion }
    }
  } }
}"""
# Asked separately: nested under every check run, `steps` makes the query above
# cost about a point per run instead of one per batch.
_STEPS_QUERY = """query($ids: [ID!]!) {
  nodes(ids: $ids) { ... on CheckRun { id steps(first: 1) { totalCount } } }
}"""
# (batch size, concurrent queries). Step lookups for 100 jobs at once, four at a
# time, drew 502s and then GitHub's secondary rate limit.
_SUITES_PACE = (100, 4)
_STEPS_PACE = (25, 1)


async def _run_suites(
    owner: str, repo: str, period: str, sem: asyncio.Semaphore
) -> list[tuple[str, str]]:
    """(repo, check suite id) for each of the repo's runs in `period`."""
    try:
        async with sem:
            # shortcut: GitHub caps a filtered run listing at 1000 results, so a
            # repo with more runs this month is undercounted. Split the
            # `created` range by week if that happens.
            runs = await _list_all(
                f"/repos/{owner}/{repo}/actions/runs",
                "workflow_runs",
                {"created": period},
            )
    except GhError as exc:
        if exc.status_code == 404:  # deleted since it was billed
            return []
        raise
    return [
        (repo, run["check_suite_node_id"])
        for run in runs
        if run["conclusion"] != "skipped"
    ]


async def _query_nodes(
    query: str,
    ids: list[str],
    pace: tuple[int, int],
    progress: Progress,
    task: TaskID,
) -> list[dict]:
    """The node for each id, in order, a batch of ids per query."""
    size, concurrency = pace
    sem = asyncio.Semaphore(concurrency)

    async def batch(chunk: list[str]) -> list[dict]:
        async with sem:
            data = await graphql(query, {"ids": chunk})
        progress.advance(task, len(chunk))
        return data["nodes"]

    batches = await asyncio.gather(
        *(batch(ids[i : i + size]) for i in range(0, len(ids), size))
    )
    return [node for nodes in batches for node in nodes]


def _billed_minutes(job: dict) -> int:
    """Hosted jobs are billed per job, rounded up to the next whole minute.
    GraphQL doesn't say which runner a job used, so self-hosted jobs, which
    aren't billed, are counted too.
    """
    elapsed = datetime.fromisoformat(job["completedAt"]) - datetime.fromisoformat(
        job["startedAt"]
    )
    return max(0, math.ceil(elapsed.total_seconds() / 60))


async def _workflow_rows(
    owner: str,
    repos: list[str],
    period: str,
    jobs: int,
    progress: Progress,
    log: Callable[[str], None],
) -> list[UsageRow]:
    sem = asyncio.Semaphore(jobs)
    listing = progress.add_task("Listing workflow runs", total=len(repos))

    async def listed(repo: str) -> list[tuple[str, str]]:
        found = await _run_suites(owner, repo, period, sem)
        progress.advance(listing)
        return found

    runs = [
        run
        for repo_runs in await asyncio.gather(*(listed(repo) for repo in repos))
        for run in repo_runs
    ]
    reading = progress.add_task("Reading run jobs", total=len(runs))
    suites = await _query_nodes(
        _SUITES_QUERY, [suite for _, suite in runs], _SUITES_PACE, progress, reading
    )

    # shortcut: only a run's first 100 jobs are read; page the suite's
    # checkRuns if that warning ever shows up.
    if any(s["checkRuns"]["pageInfo"]["hasNextPage"] for s in suites):
        log("warning: a run has over 100 jobs; its workflow is undercounted")
    found = [
        (repo, suite["workflowRun"]["workflow"]["name"], job)
        for (repo, _), suite in zip(runs, suites, strict=True)
        for job in suite["checkRuns"]["nodes"]
        if job["conclusion"] != "SKIPPED" and job["startedAt"] and job["completedAt"]
    ]

    # A job refused before it reached a runner (e.g. over the budget) has a
    # duration but no steps, and isn't billed.
    doubtful = [job["id"] for *_, job in found if job["conclusion"] != "SUCCESS"]
    checking = progress.add_task("Checking unsuccessful jobs", total=len(doubtful))
    never_ran = {
        node["id"]
        for node in await _query_nodes(
            _STEPS_QUERY, doubtful, _STEPS_PACE, progress, checking
        )
        if not node["steps"]["totalCount"]
    }

    minutes: Counter[tuple[str, str]] = Counter()
    for repo, workflow, job in found:
        if job["id"] not in never_ran:
            minutes[repo, workflow] += _billed_minutes(job)
    return [
        UsageRow(repo, total, workflow=workflow)
        for (repo, workflow), total in minutes.items()
        if total
    ]


async def fetch_actions_usage(
    owner: str,
    until: datetime,
    *,
    top_repos: int,
    top_workflows: int,
    budget: float,
    jobs: int = DEFAULT_JOBS,
    log: Callable[[str], None] | None = None,
    workflow_repos: set[str] | None = None,
    progress: Progress | None = None,
) -> ActionsUsage | None:
    """Usage for `until`'s month, or None if the token can't read
    billing (a classic PAT with the `user` scope is needed). The workflow
    breakdown costs a REST call per repo and a GraphQL query per 100 runs;
    `top_workflows=0` skips it, and it is dropped on its own if runs can't be
    read.
    """
    log = log or (lambda message: print(message, file=sys.stderr))
    progress = progress or Progress(disable=True)
    billing = progress.add_task("Reading billing", total=1)
    try:
        body = await api_json(
            "GET",
            f"/users/{owner}/settings/billing/usage",
            params={"year": str(until.year), "month": str(until.month)},
        )
    except GhError as exc:
        if isinstance(exc, GhRateLimitError) or exc.status_code not in (403, 404):
            raise
        log("warning: token cannot read billing -- omitting the Actions usage section")
        return None

    rows = _repo_rows(body["usageItems"])
    visibility = {r["name"]: r["private"] for r in await fetch_repos(owner)}
    # A repo missing from the listing was deleted or renamed; assume it was
    # private so the budget is never understated.
    private = [r for r in rows if visibility.get(r.repo, True)]
    progress.advance(billing)

    workflows = None
    if top_workflows:
        last_day = calendar.monthrange(until.year, until.month)[1]
        period = f"{until:%Y-%m}-01..{until:%Y-%m}-{last_day}"
        names = [
            r.repo
            for r in private
            if workflow_repos is None or r.repo in workflow_repos
        ]
        try:
            rows_by_workflow = await _workflow_rows(
                owner, names, period, jobs, progress, log
            )
            workflows = _top(rows_by_workflow, top_workflows)
        except GhError as exc:
            log(f"warning: omitting the workflow breakdown: {exc}")

    return ActionsUsage(
        top_repos=_top(rows, top_repos),
        top_private=_top(private, top_repos),
        top_workflows=workflows,
        private_minutes=sum(r.minutes for r in private),
        budget_used=sum(r.cost for r in private),
        budget=budget,
    )

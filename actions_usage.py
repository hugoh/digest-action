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

from asyncgh import GhError, GhRateLimitError, api_json, fetch_repos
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


def _billed_minutes(job: dict) -> int:
    """Hosted jobs are billed per job, rounded up to the next whole minute."""
    if (
        job["conclusion"] == "skipped"
        or "self-hosted" in job["labels"]
        or not job["runner_id"]  # never started, e.g. refused over the budget
        or not job["started_at"]
        or not job["completed_at"]
    ):
        return 0
    elapsed = datetime.fromisoformat(job["completed_at"]) - datetime.fromisoformat(
        job["started_at"]
    )
    return max(0, math.ceil(elapsed.total_seconds() / 60))


async def _workflow_rows(
    owner: str,
    repo: str,
    period: str,
    sem: asyncio.Semaphore,
    progress: Progress,
    listing: TaskID,
    reading: TaskID,
) -> list[UsageRow]:
    base = f"/repos/{owner}/{repo}/actions/runs"
    try:
        async with sem:
            # shortcut: GitHub caps a filtered run listing at 1000 results, so a
            # repo with more runs this month is undercounted. Split the
            # `created` range by week if that happens.
            runs = await _list_all(base, "workflow_runs", {"created": period})
    except GhError as exc:
        if exc.status_code == 404:  # deleted since it was billed
            progress.advance(listing)
            return []
        raise

    runs = [run for run in runs if run["conclusion"] != "skipped"]
    # the total grows as each repo's listing comes in
    task = next(t for t in progress.tasks if t.id == reading)
    progress.update(reading, total=(task.total or 0) + len(runs))
    progress.advance(listing)

    async def jobs_of(run: dict) -> list[dict]:
        async with sem:
            found = await _list_all(
                f"{base}/{run['id']}/jobs", "jobs", {"filter": "all"}
            )
        progress.advance(reading)
        return found

    minutes: Counter[str] = Counter()
    for jobs in await asyncio.gather(*(jobs_of(run) for run in runs)):
        for job in jobs:
            minutes[job["workflow_name"]] += _billed_minutes(job)
    return [
        UsageRow(repo, total, workflow=name) for name, total in minutes.items() if total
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
    breakdown costs an API call per run; `top_workflows=0` skips it, and it is
    dropped on its own if runs can't be read.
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
        sem = asyncio.Semaphore(jobs)
        last_day = calendar.monthrange(until.year, until.month)[1]
        period = f"{until:%Y-%m}-01..{until:%Y-%m}-{last_day}"
        names = [
            r.repo
            for r in private
            if workflow_repos is None or r.repo in workflow_repos
        ]
        listing = progress.add_task("Listing workflow runs", total=len(names))
        reading = progress.add_task("Reading run jobs", total=0)
        try:
            per_repo = await asyncio.gather(
                *(
                    _workflow_rows(owner, name, period, sem, progress, listing, reading)
                    for name in names
                )
            )
            workflows = _top(
                [row for repo_rows in per_repo for row in repo_rows], top_workflows
            )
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

import asyncio
import json
import math
from datetime import UTC, datetime

import httpx
import pytest
import respx
from asyncgh import API_BASE, GhError
from rich.progress import Progress

from actions_usage import ActionsUsage, UsageRow, fetch_actions_usage
from digest import build_parser, render_html

UNTIL = datetime(2026, 7, 24, tzinfo=UTC)
USAGE_URL = f"{API_BASE}/users/hugoh/settings/billing/usage"


@pytest.fixture(autouse=True)
def fake_auth_token(monkeypatch):
    monkeypatch.setattr("asyncgh.client._auth_token", lambda: "fake-token")


def _item(repo, minutes, amount, product="actions", unit="Minutes"):
    return {
        "product": product,
        "unitType": unit,
        "quantity": minutes,
        "grossAmount": amount,
        "repositoryName": repo,
    }


def _mock_account(mock: respx.Router, items, **visibility):
    mock.get(url__startswith=USAGE_URL).respond(json={"usageItems": items})
    mock.get(f"{API_BASE}/user").respond(json={"login": "hugoh"})
    mock.get(url__startswith=f"{API_BASE}/user/repos").respond(
        json=[{"name": n, "private": private} for n, private in visibility.items()]
    )


def _job(start, end, conclusion="SUCCESS", steps=1):
    return {
        "startedAt": f"2026-07-20T{start}Z",
        "completedAt": f"2026-07-20T{end}Z",
        "conclusion": conclusion,
        "steps": steps,
    }


def _mock_runs(mock: respx.Router, repo, *runs, truncated=False, renamed_from=None):
    """Each run is (workflow name, jobs): listed over REST, read over GraphQL.
    The listing under `renamed_from` redirects, as GitHub does after a rename.
    """
    suites, jobs = {}, {}
    for r, (workflow, run_jobs) in enumerate(runs):
        nodes = []
        for j, job in enumerate(run_jobs):
            job_id = f"job-{r}-{j}"
            jobs[job_id] = {"id": job_id, "steps": {"totalCount": job["steps"]}}
            nodes.append(
                {"id": job_id} | {k: v for k, v in job.items() if k != "steps"}
            )
        suites[f"suite-{r}"] = {
            "workflowRun": {"workflow": {"name": workflow}},
            "checkRuns": {"pageInfo": {"hasNextPage": truncated}, "nodes": nodes},
        }

    def answer(request):
        body = json.loads(request.content)
        known = suites if "CheckSuite" in body["query"] else jobs
        found = [known[i] for i in body["variables"]["ids"]]
        return httpx.Response(200, json={"data": {"nodes": found}})

    mock.post(f"{API_BASE}/graphql").mock(side_effect=answer)
    listing = [
        {"check_suite_node_id": suite, "conclusion": "success"} for suite in suites
    ]

    def list_page(request):
        url = request.url
        size, page = int(url.params["per_page"]), int(url.params.get("page", 1))
        last = max(1, math.ceil(len(listing) / size))
        links = {"next": page + 1, "last": last} if page < last else {}
        return httpx.Response(
            200,
            headers={
                "link": ", ".join(
                    f'<{url.copy_set_param("page", n)}>; rel="{rel}"'
                    for rel, n in links.items()
                )
            },
            json={
                "total_count": len(listing),
                "workflow_runs": listing[(page - 1) * size : page * size],
            },
        )

    mock.get(
        url__regex=rf"^{API_BASE}/(repos/hugoh/{repo}|repositories/1)/actions/runs\?"
    ).mock(side_effect=list_page)
    if renamed_from:
        mock.get(
            url__startswith=f"{API_BASE}/repos/hugoh/{renamed_from}/actions/runs?"
        ).mock(
            side_effect=lambda request: httpx.Response(
                301,
                headers={
                    "location": f"{API_BASE}/repositories/1/actions/runs"
                    f"?{request.url.query.decode()}"
                },
                json={"message": "Moved Permanently"},
            )
        )
    return answer


def _graphql_ids(mock: respx.Router, kind: str) -> list[list[str]]:
    bodies = [
        json.loads(c.request.content)
        for c in mock.calls
        if c.request.url.path == "/graphql"
    ]
    return [b["variables"]["ids"] for b in bodies if f"on {kind} " in b["query"]]


async def _fetch(top_repos=5, top_workflows=0):
    return await fetch_actions_usage(
        "hugoh",
        UNTIL,
        top_repos=top_repos,
        top_workflows=top_workflows,
        budget=12.0,
    )


async def test_ranks_all_and_private_repos_by_minutes(httpx2_mock: respx.Router):
    _mock_account(
        httpx2_mock,
        [
            _item("pub", 500, 3.0),
            _item("priv-a", 100, 0.6),
            _item("priv-a", 50, 0.3),
            _item("priv-b", 200, 1.2),
            _item("pub", 7, 1.0, product="git_lfs"),
            _item("pub", 9, 1.0, unit="GigabyteHours"),
        ],
        pub=False,
        **{"priv-a": True, "priv-b": True},
    )

    usage = await _fetch(top_repos=2)

    assert usage is not None
    assert [(r.repo, r.minutes) for r in usage.top_repos] == [
        ("pub", 500),
        ("priv-b", 200),
    ]
    assert [(r.repo, r.minutes) for r in usage.top_private] == [
        ("priv-b", 200),
        ("priv-a", 150),
    ]


async def test_budget_counts_only_private_spend(httpx2_mock: respx.Router):
    _mock_account(
        httpx2_mock,
        [_item("pub", 500, 3.0), _item("priv", 100, 6.0), _item("gone", 10, 3.0)],
        pub=False,
        priv=True,
    )

    usage = await _fetch()

    assert usage is not None
    # a repo that no longer exists is assumed private
    assert usage.private_minutes == 110
    assert usage.budget_used == pytest.approx(9.0)
    assert usage.budget_percent == pytest.approx(75.0)


@pytest.mark.parametrize(
    ("used", "until", "pace"),
    [
        (0.08, datetime(2026, 12, 1, tzinfo=UTC), ("1% · 30d", "⇣2%", True)),
        (9.0, datetime(2026, 4, 15, tzinfo=UTC), ("75% · 15d", "⇡25%", False)),
        (6.0, datetime(2026, 4, 15, tzinfo=UTC), ("50% · 15d", "on pace", False)),
        (6.0, datetime(2026, 2, 28, 23, 59, tzinfo=UTC), ("50% · 0d", "⇣50%", True)),
    ],
)
def test_pace_compares_spend_to_days_of_the_month(used, until, pace):
    usage = ActionsUsage([], [], None, 0, used, 12.0)

    assert usage.pace(until) == pace


async def test_queries_the_month_of_until(httpx2_mock: respx.Router):
    _mock_account(httpx2_mock, [])

    await _fetch()

    params = httpx2_mock.calls[0].request.url.params
    assert (params["year"], params["month"]) == ("2026", "7")


async def test_top_workflows_sums_per_job_rounded_minutes(httpx2_mock: respx.Router):
    _mock_account(
        httpx2_mock,
        [_item("priv", 10, 0.06), _item("pub", 10, 0.06)],
        priv=True,
        pub=False,
    )
    _mock_runs(
        httpx2_mock,
        "priv",
        ("CI", [_job("10:00:00", "10:00:10"), _job("10:00:00", "10:01:01")]),
        (
            "Deploy",
            [
                _job("10:00:00", "10:05:00"),
                _job("10:00:00", "10:09:00", conclusion="SKIPPED"),
            ],
        ),
        ("Lint", [_job("10:00:00", "10:00:30")]),
        # refused before reaching a runner, so never billed
        ("Deploy", [_job("10:00:00", "10:00:02", conclusion="FAILURE", steps=0)]),
    )

    usage = await _fetch(top_workflows=2)

    assert usage is not None
    assert [(w.repo, w.workflow, w.minutes) for w in usage.top_workflows] == [
        ("priv", "Deploy", 5),
        ("priv", "CI", 3),
    ]


async def test_zero_top_workflows_makes_no_run_requests(httpx2_mock: respx.Router):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)

    usage = await _fetch(top_workflows=0)

    assert usage is not None
    assert usage.top_workflows is None
    assert not any("/actions/" in str(c.request.url) for c in httpx2_mock.calls)


@pytest.mark.parametrize("status", [403, 404])
async def test_none_when_billing_is_not_readable(
    httpx2_mock: respx.Router, status, capsys
):
    httpx2_mock.get(url__startswith=USAGE_URL).respond(status, json={"message": "no"})

    assert await _fetch() is None
    assert "billing" in capsys.readouterr().err


async def test_other_billing_errors_raise(httpx2_mock: respx.Router):
    httpx2_mock.get(url__startswith=USAGE_URL).respond(422, json={"message": "bad"})

    with pytest.raises(GhError):
        await _fetch()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"message": "no"}),
        httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"},
            json={"message": "API rate limit exceeded"},
        ),
    ],
)
async def test_keeps_totals_when_workflows_cannot_be_read(
    httpx2_mock: respx.Router, response, capsys
):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)
    httpx2_mock.get(url__startswith=f"{API_BASE}/repos/").mock(return_value=response)

    usage = await _fetch(top_workflows=10)

    assert usage is not None
    assert usage.private_minutes == 10
    assert usage.top_workflows is None
    assert "workflow" in capsys.readouterr().err


def _render(actions):
    return render_html([], [], [], UNTIL, UNTIL, UNTIL, UNTIL, actions=actions)


def test_render_html_shows_actions_usage():
    html = _render(
        ActionsUsage(
            top_repos=[UsageRow("pub", 500, 3.0)],
            top_private=[UsageRow("priv", 100, 6.0)],
            top_workflows=[UsageRow("priv", 42, workflow="<Deploy>")],
            private_minutes=100,
            budget_used=6.0,
            budget=12.0,
        )
    )

    assert "Actions usage" in html
    assert "$6.00 of $12.00" in html
    assert "50% · " in html
    # 50% spent with 77% of July gone
    assert '<span class="pace-behind">⇣27%</span>' in html
    assert "pub" in html
    assert "&lt;Deploy&gt;" in html


def test_render_html_omits_actions_section_when_unavailable():
    assert "Actions usage" not in _render(None)


def test_parser_actions_defaults():
    args = build_parser().parse_args([])

    assert (args.actions_top, args.actions_workflows, args.actions_budget) == (
        5,
        10,
        12.0,
    )


async def test_workflow_runs_are_bounded_to_the_month_and_repos(
    httpx2_mock: respx.Router,
):
    _mock_account(
        httpx2_mock,
        [_item("priv", 10, 0.06), _item("other", 10, 0.06)],
        priv=True,
        other=True,
    )
    _mock_runs(httpx2_mock, "priv", ("CI", [_job("10:00:00", "10:00:10")]))

    usage = await fetch_actions_usage(
        "hugoh",
        UNTIL,
        top_repos=5,
        top_workflows=5,
        budget=12.0,
        workflow_repos={"priv"},
    )

    assert usage is not None
    assert [w.repo for w in usage.top_workflows or []] == ["priv"]
    runs = [
        c.request.url for c in httpx2_mock.calls if c.request.url.path.endswith("/runs")
    ]
    assert [u.params["created"] for u in runs] == ["2026-07-01..2026-07-31"]


async def test_reports_progress_for_billing_repos_and_runs(
    httpx2_mock: respx.Router,
):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)
    _mock_runs(
        httpx2_mock,
        "priv",
        ("CI", [_job("10:00:00", "10:00:10")]),
        ("CI", [_job("10:00:00", "10:00:10")]),
    )
    progress = Progress(disable=True)

    await fetch_actions_usage(
        "hugoh",
        UNTIL,
        top_repos=5,
        top_workflows=5,
        budget=12.0,
        progress=progress,
    )

    assert [(t.description, t.completed, t.total) for t in progress.tasks] == [
        ("Reading billing", 1, 1),
        ("Listing workflow runs", 1, 1),
        ("Reading run jobs", 2, 2),
        ("Checking unsuccessful jobs", 0, 0),
    ]


async def test_reads_runs_in_batches_and_checks_steps_only_for_failures(
    httpx2_mock: respx.Router,
):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)
    ok = ("CI", [_job("10:00:00", "10:00:10")])
    failed = ("CI", [_job("10:00:00", "10:00:10", conclusion="FAILURE")])
    _mock_runs(httpx2_mock, "priv", *[ok] * 100, failed)

    usage = await _fetch(top_workflows=5)

    assert usage is not None
    assert [w.minutes for w in usage.top_workflows or []] == [101]
    assert sorted(len(ids) for ids in _graphql_ids(httpx2_mock, "CheckSuite")) == [
        1,
        100,
    ]
    assert _graphql_ids(httpx2_mock, "CheckRun") == [["job-100-0"]]


async def test_reads_every_page_of_the_run_listing(httpx2_mock: respx.Router):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)
    _mock_runs(httpx2_mock, "priv", *[("CI", [_job("10:00:00", "10:00:10")])] * 250)

    usage = await _fetch(top_workflows=5)

    assert usage is not None
    assert [w.minutes for w in usage.top_workflows or []] == [250]
    pages = [
        c.request.url.params
        for c in httpx2_mock.calls
        if c.request.url.path.endswith("/runs")
    ]
    assert sorted(p.get("page", "1") for p in pages) == ["1", "2", "3"]
    assert {(p["per_page"], p["created"]) for p in pages} == {
        ("100", "2026-07-01..2026-07-31")
    }


async def test_reads_runs_of_a_repo_renamed_since_it_was_billed(
    httpx2_mock: respx.Router,
):
    _mock_account(httpx2_mock, [_item("old", 10, 0.06)], new=True)
    _mock_runs(
        httpx2_mock,
        "new",
        *[("CI", [_job("10:00:00", "10:00:10")])] * 101,
        renamed_from="old",
    )

    usage = await _fetch(top_workflows=5)

    assert usage is not None
    assert usage.top_workflows == [UsageRow("old", 101, workflow="CI")]


async def test_counts_runs_once_when_billed_under_both_old_and_new_name(
    httpx2_mock: respx.Router,
):
    _mock_account(
        httpx2_mock, [_item("old", 10, 0.06), _item("new", 10, 0.06)], new=True
    )
    _mock_runs(
        httpx2_mock,
        "new",
        ("CI", [_job("10:00:00", "10:00:10")]),
        renamed_from="old",
    )

    usage = await _fetch(top_workflows=5)

    assert usage is not None
    assert sum(w.minutes for w in usage.top_workflows or []) == 1


async def test_ignores_a_repo_deleted_since_it_was_billed(httpx2_mock: respx.Router):
    _mock_account(
        httpx2_mock, [_item("gone", 10, 0.06), _item("priv", 10, 0.06)], priv=True
    )
    _mock_runs(httpx2_mock, "priv", ("CI", [_job("10:00:00", "10:00:10")]))
    httpx2_mock.get(
        url__startswith=f"{API_BASE}/repos/hugoh/gone/actions/runs?"
    ).respond(404, json={"message": "Not Found"})

    usage = await _fetch(top_workflows=5)

    assert usage is not None
    assert usage.top_workflows == [UsageRow("priv", 1, workflow="CI")]


async def test_warns_when_a_run_has_more_jobs_than_were_read(
    httpx2_mock: respx.Router, capsys
):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)
    _mock_runs(
        httpx2_mock, "priv", ("CI", [_job("10:00:00", "10:00:10")]), truncated=True
    )

    await _fetch(top_workflows=5)

    assert "undercounted" in capsys.readouterr().err


async def test_checks_steps_in_small_batches_one_at_a_time(
    httpx2_mock: respx.Router,
):
    _mock_account(httpx2_mock, [_item("priv", 10, 0.06)], priv=True)
    failed = ("CI", [_job("10:00:00", "10:00:10", conclusion="FAILURE")])
    answer = _mock_runs(httpx2_mock, "priv", *[failed] * 60)
    in_flight, peak = 0, 0

    async def tracked(request):
        nonlocal in_flight, peak
        if b"on CheckRun " not in request.content:
            return answer(request)
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return answer(request)

    httpx2_mock.post(f"{API_BASE}/graphql").mock(side_effect=tracked)

    await _fetch(top_workflows=5)

    assert [len(ids) for ids in _graphql_ids(httpx2_mock, "CheckRun")] == [25, 25, 10]
    assert peak == 1

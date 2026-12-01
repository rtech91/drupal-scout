import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from drupal_scout.tests.test_updates import FakeRunner, result
from drupal_scout.updates import ProgressEvent, build_report


def _outdated_payload(core="10.3.1", module="1.1.0", theme="2.1.0"):
    return json.dumps(
        {
            "locked": [
                {"name": "drupal/core", "version": "10.3.0", "latest": core},
                {
                    "name": "drupal/core-recommended",
                    "version": "10.3.0",
                    "latest": core,
                },
                {"name": "drupal/example", "version": "1.0.0", "latest": module},
                {"name": "custom/theme", "version": "2.0.0", "latest": theme},
            ]
        }
    )


@pytest.mark.asyncio
async def test_progress_starts_before_runner_and_is_optional(update_project):
    events: list[ProgressEvent] = []

    class Runner(FakeRunner):
        async def initialize(self):
            assert events[0].phase == "preparation"
            return await super().initialize()

    with_progress = await build_report(
        update_project, Runner(False), progress=events.append
    )
    without_progress = await build_report(update_project, FakeRunner(False))
    with_progress["context"]["checked_at"] = without_progress["context"]["checked_at"]
    assert with_progress == without_progress


@pytest.mark.asyncio
async def test_progress_observer_failure_does_not_change_report(update_project):
    def broken(event):
        raise RuntimeError("display failed")

    report = await build_report(update_project, FakeRunner(False), progress=broken)
    assert report["status"] == "incomplete"
    assert len(report["results"]) == 3


@pytest.mark.asyncio
async def test_progress_observer_cancellation_is_not_swallowed(update_project):
    def cancelled(event):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await build_report(update_project, FakeRunner(False), progress=cancelled)


@pytest.mark.asyncio
async def test_availability_retry_emits_one_phase(update_project):
    events: list[ProgressEvent] = []
    runner = FakeRunner(responses={"outdated": result("invalid")})
    await build_report(update_project, runner, progress=events.append)
    assert [event.phase for event in events] == ["preparation", "availability"]
    assert sum(call[0] == "outdated" for call in runner.calls) > 1


@pytest.mark.asyncio
async def test_stopped_ddev_estimate_emits_fallback_phase(update_project, monkeypatch):
    monkeypatch.setattr(
        "drupal_scout.public_releases.public_estimates", AsyncMock(return_value={})
    )
    runner = FakeRunner(False)
    runner.selected = "ddev"
    runner.ddev_stopped = True
    events: list[ProgressEvent] = []
    await build_report(update_project, runner, progress=events.append)
    assert [event.phase for event in events] == ["preparation", "fallback"]


@pytest.mark.asyncio
async def test_no_matching_package_does_not_initialize_runner(update_project):
    events: list[ProgressEvent] = []
    runner = FakeRunner(False)
    runner.initialize = lambda: pytest.fail("unexpected initialization")
    with pytest.raises(ValueError, match="not found"):
        await build_report(
            update_project, runner, package="missing*", progress=events.append
        )
    assert [event.phase for event in events] == ["preparation"]


@pytest.mark.asyncio
async def test_candidate_progress_counts_out_of_order_outcomes(
    update_project, monkeypatch
):
    gates = {
        name: asyncio.Event()
        for name in ("drupal/core", "drupal/example", "custom/theme")
    }
    started = asyncio.Event()
    progress_events = [asyncio.Event() for _ in range(4)]
    calls = []
    events: list[ProgressEvent] = []

    async def check(runner, item, candidate, include_dev):
        calls.append(item.name)
        if len(calls) == 3:
            started.set()
        await gates[item.name].wait()
        status = {
            "drupal/core": "installable",
            "drupal/example": "blocked",
            "custom/theme": "unknown",
        }[item.name]
        return {
            "status": status,
            "candidate": candidate,
            "scenario": "test",
            "reason": None,
        }

    def observe(event):
        events.append(event)
        if event.phase == "installability":
            progress_events[event.completed].set()

    monkeypatch.setattr("drupal_scout.updates._check_candidate", check)
    runner = FakeRunner(responses={"outdated": result(_outdated_payload())})
    task = asyncio.create_task(
        build_report(
            update_project, runner, check_installability=True, progress=observe
        )
    )
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(progress_events[0].wait(), 1)
    for index, name in enumerate(("custom/theme", "drupal/core", "drupal/example"), 1):
        gates[name].set()
        await asyncio.wait_for(progress_events[index].wait(), 1)
    report = await task
    counts = [
        (event.completed, event.total)
        for event in events
        if event.phase == "installability"
    ]
    assert counts == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert [row["installability"]["status"] for row in report["results"]] == [
        "installable",
        "blocked",
        "unknown",
    ]


@pytest.mark.asyncio
async def test_no_candidate_has_no_installability_counter(update_project):
    events: list[ProgressEvent] = []
    runner = FakeRunner(
        responses={"outdated": result(_outdated_payload("10.3.0", "1.0.0", "2.0.0"))}
    )
    await build_report(
        update_project, runner, check_installability=True, progress=events.append
    )
    assert all(event.phase != "installability" for event in events)


@pytest.mark.asyncio
async def test_cancelled_candidate_is_not_counted(update_project, monkeypatch):
    started = asyncio.Event()
    events: list[ProgressEvent] = []

    async def check(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("drupal_scout.updates._check_candidate", check)
    runner = FakeRunner(responses={"outdated": result(_outdated_payload())})
    task = asyncio.create_task(
        build_report(
            update_project, runner, check_installability=True, progress=events.append
        )
    )
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [
        (event.completed, event.total)
        for event in events
        if event.phase == "installability"
    ] == [(0, 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "audit",
    [
        result('{"advisories": []}'),
        result('{"advisories":{"drupal/example":[{"advisoryId":"A-1"}]}}', code=1),
        result("", code=1),
    ],
)
async def test_security_phase_does_not_change_audit_results(update_project, audit):
    responses = {
        "outdated": result(_outdated_payload("10.3.0", "1.0.0", "2.0.0")),
        "audit": audit,
    }
    events: list[ProgressEvent] = []
    runner = FakeRunner(responses=responses)
    with_progress = await build_report(
        update_project, runner, check_security=True, progress=events.append
    )
    without_progress = await build_report(
        update_project, FakeRunner(responses=responses), check_security=True
    )
    with_progress["context"]["checked_at"] = without_progress["context"]["checked_at"]
    assert with_progress == without_progress
    assert [event.phase for event in events].count("security") == 1
    assert sum(call[0] == "audit" for call in runner.calls) == 1
    assert next(event for event in events if event.phase == "security").total is None

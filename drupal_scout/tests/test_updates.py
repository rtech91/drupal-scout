import asyncio
import json
from types import SimpleNamespace

import pytest

from drupal_scout.updates import build_report, load_inventory


def result(stdout="", stderr="", code=0, error=None):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=code, error=error)


class FakeRunner:
    requested = "host"
    selected = "host"
    version = "2.8.0"
    reason = None

    def __init__(self, available=True, responses=None):
        self.available = available
        self.responses = responses or {}
        self.calls = []
        if not available:
            self.reason = "Composer unavailable"

    async def initialize(self):
        return self.available

    async def run(self, *args):
        self.calls.append(args)
        return self.responses.get(args[0], result())


def test_inventory_uses_types_and_dev_scope(update_project):
    inventory = load_inventory(update_project, include_dev=False)
    assert [item.name for item in inventory] == [
        "drupal/core",
        "drupal/example",
        "custom/theme",
    ]
    assert inventory[1].relationship == "direct"
    assert inventory[2].relationship == "transitive"
    assert len(inventory[0].members) == 1
    assert len(load_inventory(update_project, include_dev=True)) == 4


@pytest.mark.asyncio
async def test_wildcard_selects_all_matching_locked_groups(update_project):
    report = await build_report(update_project, FakeRunner(False), package="drupal/*")
    assert [row["name"] for row in report["results"]] == [
        "drupal/core",
        "drupal/example",
    ]
    assert report["context"]["scope"] == "packages"
    assert report["context"]["target_packages"] == ["drupal/core", "drupal/example"]
    assert report["categories"]["themes"] == "not_selected"


@pytest.mark.asyncio
async def test_wildcard_no_match_rejected_before_runner_initialization(update_project):
    runner = FakeRunner(False)
    runner.initialize = lambda: pytest.fail("runner initialized")
    with pytest.raises(ValueError, match="not found"):
        await build_report(update_project, runner, package="missing*")


@pytest.mark.asyncio
@pytest.mark.parametrize("network", [True, False])
async def test_stopped_ddev_estimate_is_separate_and_optional(
    update_project, monkeypatch, network
):
    from unittest.mock import AsyncMock

    lookup = AsyncMock(
        return_value={
            "drupal/example": {"version": "1.5.0", "source": "packages.drupal.org"}
        }
    )
    monkeypatch.setattr("drupal_scout.public_releases.public_estimates", lookup)
    runner = FakeRunner(False)
    runner.selected = "ddev"
    runner.ddev_stopped = True
    report = await build_report(
        update_project,
        runner,
        check_security=True,
        check_installability=True,
        fallback_network=network,
    )
    row = next(row for row in report["results"] if row["name"] == "drupal/example")
    assert ("approximate_release" in row) is network
    assert lookup.await_count == int(network)
    assert row["availability"]["status"] == "unknown"
    assert row["installability"]["status"] == "unknown"
    assert row["security"]["status"] == "unknown"
    assert report["status"] == "incomplete"
    assert not report["summary"]["advisories_complete"]


@pytest.mark.asyncio
async def test_wildcard_audit_and_candidate_checks_stay_within_selection(
    update_project,
):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.1",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.1.0"},
        ]
    }
    audit = {
        "advisories": {
            "drupal/core-recommended": [{"advisoryId": "C"}],
            "drupal/example": [{"advisoryId": "E"}, {"advisoryId": "E"}],
            "custom/theme": [{"advisoryId": "OTHER"}],
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    report = await build_report(
        update_project,
        runner,
        package="drupal/*",
        check_security=True,
        check_installability=True,
    )
    assert [row["name"] for row in report["results"]] == [
        "drupal/core",
        "drupal/example",
    ]
    assert report["summary"]["advisories"] == 2
    assert report["summary"]["advisories_complete"]
    assert sum(call[0] == "audit" for call in runner.calls) == 1
    assert sum(call[0] == "update" for call in runner.calls) == 2
    assert all(
        row["installability"]["status"] == "blocked" for row in report["results"]
    )


@pytest.mark.asyncio
async def test_failed_audit_on_empty_scope_is_not_reported_complete(update_project):
    lock_path = update_project / "composer.lock"
    lock = json.loads(lock_path.read_text())
    lock["packages"] = lock["packages"][:2]
    lock_path.write_text(json.dumps(lock))
    runner = FakeRunner(
        responses={
            "outdated": result('{"locked": []}'),
            "audit": result("", code=1),
        }
    )
    report = await build_report(
        update_project, runner, scope="modules", check_security=True
    )
    assert report["status"] == "incomplete"
    assert not report["summary"]["advisories_complete"]


@pytest.mark.asyncio
async def test_multiple_candidate_solves_are_bounded(update_project):
    lock_path = update_project / "composer.lock"
    lock = json.loads(lock_path.read_text())
    entries = []
    for number in range(6):
        name = f"drupal/item{number}"
        lock["packages"].append(
            {"name": name, "version": "1.0", "type": "drupal-module"}
        )
        entries.append({"name": name, "version": "1.0", "latest": "1.1"})
    lock_path.write_text(json.dumps(lock))

    class ConcurrentRunner(FakeRunner):
        active = 0
        maximum = 0

        async def run(self, *args):
            if args[0] != "update":
                return await super().run(*args)
            self.active += 1
            self.maximum = max(self.maximum, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            return result(stderr="Your requirements could not be resolved", code=2)

    runner = ConcurrentRunner(
        responses={"outdated": result(json.dumps({"locked": entries}))}
    )
    report = await build_report(
        update_project, runner, package="item*", check_installability=True
    )
    assert len(report["results"]) == 6
    assert runner.maximum == 4


@pytest.mark.asyncio
async def test_fallback_is_incomplete_and_includes_all_packages(update_project):
    report = await build_report(
        update_project, FakeRunner(False), check_security=True, scope="all"
    )
    assert report["status"] == "incomplete"
    assert len(report["results"]) == 3
    assert all(r["availability"]["status"] == "unknown" for r in report["results"])
    assert all(r["security"]["status"] == "unknown" for r in report["results"])
    assert all(
        r["installability"]["status"] == "not_checked" for r in report["results"]
    )


@pytest.mark.asyncio
async def test_fallback_groups_locked_packages_by_category(update_project):
    lock_path = update_project / "composer.lock"
    lock = json.loads(lock_path.read_text())
    lock["packages"].append(
        {"name": "drupal/other", "version": "1.0", "type": "drupal-module"}
    )
    lock_path.write_text(json.dumps(lock))
    report = await build_report(update_project, FakeRunner(False))
    assert [row["category"] for row in report["results"]] == [
        "core",
        "module",
        "module",
        "theme",
    ]


@pytest.mark.asyncio
async def test_source_updates_and_security_on_up_to_date_package(update_project):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.1",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    audit = {
        "advisories": {
            "custom/theme": [
                {"advisoryId": "A-1", "title": "Issue", "link": "https://example.org/a"}
            ]
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=2),
            "validate": result("ok"),
        }
    )
    report = await build_report(update_project, runner, check_security=True)
    assert report["status"] == "complete"
    assert report["summary"]["updates"] == 2
    theme = next(r for r in report["results"] if r["name"] == "custom/theme")
    assert theme["security"]["status"] == "advisories_found"
    assert theme["security"]["advisories"][0]["id"] == "A-1"


@pytest.mark.asyncio
async def test_invalid_or_missing_result_is_unknown(update_project):
    runner = FakeRunner(responses={"outdated": result('{"locked": []}')})
    report = await build_report(update_project, runner, scope="modules")
    assert report["status"] == "incomplete"
    assert report["categories"]["modules"] == "incomplete"
    assert report["categories"]["themes"] == "not_selected"
    assert len(report["results"]) == 1


def test_missing_core_rejected(update_project):
    lock = json.loads((update_project / "composer.lock").read_text())
    lock["packages"] = lock["packages"][1:]
    (update_project / "composer.lock").write_text(json.dumps(lock))
    with pytest.raises(ValueError, match="drupal/core"):
        load_inventory(update_project, False)


@pytest.mark.asyncio
async def test_specific_package_does_not_fall_back_to_other_packages(update_project):
    runner = FakeRunner(False)
    report = await build_report(update_project, runner, package="example")
    assert [row["name"] for row in report["results"]] == ["drupal/example"]
    assert report["categories"]["core"] == "not_selected"
    assert report["categories"]["themes"] == "not_selected"
    with pytest.raises(ValueError, match="not found"):
        await build_report(update_project, runner, package="missing")


@pytest.mark.asyncio
async def test_core_companion_resolves_to_core_group(update_project):
    report = await build_report(
        update_project, FakeRunner(False), package="drupal/core-recommended"
    )
    assert [row["name"] for row in report["results"]] == ["drupal/core"]


@pytest.mark.asyncio
async def test_specific_dev_package_requires_include_dev(update_project):
    with pytest.raises(ValueError, match="not found"):
        await build_report(update_project, FakeRunner(False), package="custom/dev")
    report = await build_report(
        update_project, FakeRunner(False), package="custom/dev", include_dev=True
    )
    assert report["results"][0]["name"] == "custom/dev"


@pytest.mark.asyncio
async def test_duplicate_advisory_records_count_once_per_package(update_project):
    audit = {
        "advisories": {
            "drupal/example": [
                {"advisoryId": "A-1", "title": "Issue"},
                {"advisoryId": "A-1", "title": "Issue"},
            ]
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result('{"locked": []}'),
            "audit": result(json.dumps(audit), code=1),
        }
    )
    report = await build_report(
        update_project, runner, package="example", check_security=True
    )
    assert report["summary"]["advisories"] == 1
    assert len(report["results"][0]["security"]["advisories"]) == 1


@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        ("composer.json", "not-json", "Cannot read valid"),
        ("composer.json", "[]", "expected an object"),
        ("composer.json", '{"require":[]}', "requirements must be objects"),
        ("composer.lock", '{"packages":{}}', "packages must be arrays"),
        ("composer.lock", '{"packages":[null]}', "Invalid package entry"),
        (
            "composer.lock",
            '{"packages":[{"name":"drupal/core"}]}',
            "Invalid package name",
        ),
        (
            "composer.lock",
            '{"packages":[{"name":"drupal/core","version":"10"},{"name":"drupal/core","version":"10"}]}',
            "Duplicate locked package",
        ),
    ],
)
def test_invalid_project_metadata_is_rejected(
    update_project, filename, content, message
):
    (update_project / filename).write_text(content)
    with pytest.raises((TypeError, ValueError), match=message):
        load_inventory(update_project, False)


@pytest.mark.parametrize(
    ("locked_member", "reported_member"),
    [(None, None), ("10.2.0", "10.2.0"), ("10.3.0", "10.2.0")],
)
@pytest.mark.asyncio
async def test_core_group_requires_consistent_members(
    update_project, locked_member, reported_member
):
    lock_path = update_project / "composer.lock"
    lock = json.loads(lock_path.read_text())
    if locked_member is not None:
        lock["packages"][1]["version"] = locked_member
    lock_path.write_text(json.dumps(lock))
    entries = [{"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"}]
    if reported_member is not None:
        entries.append(
            {
                "name": "drupal/core-recommended",
                "version": reported_member,
                "latest": "10.3.1",
            }
        )
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps({"locked": entries}))}),
        scope="core",
    )
    assert report["results"][0]["availability"]["status"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.parametrize(
    "advisories",
    [{"drupal/example": [None]}, {"drupal/example": {}}, ["invalid"]],
)
@pytest.mark.asyncio
async def test_malformed_advisories_never_mean_no_findings(update_project, advisories):
    runner = FakeRunner(
        responses={
            "outdated": result('{"locked": []}'),
            "audit": result(json.dumps({"advisories": advisories})),
        }
    )
    report = await build_report(update_project, runner, check_security=True)
    assert all(row["security"]["status"] == "unknown" for row in report["results"])


@pytest.mark.asyncio
async def test_unparseable_version_is_unknown(update_project):
    payload = {
        "locked": [
            {"name": "drupal/example", "version": "1.0.0", "latest": "dev-main"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(payload))}),
        scope="modules",
    )
    assert report["results"][0]["availability"]["status"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_installability_distinguishes_solve_conflict_and_timeout(update_project):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.0"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.0",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.1.0"},
        ]
    }

    class Solver(FakeRunner):
        async def run(self, *args):
            self.calls.append(args)
            if args[0] == "outdated":
                return result(json.dumps(outdated))
            if args[0] == "update" and "drupal/example:1.1.0" in args:
                return result(stderr="Upgrading drupal/example (1.0.0 => 1.1.0)")
            if args[0] == "update":
                return result(stderr="Your requirements could not be resolved", code=2)
            return result("ok")

    runner = Solver()
    report = await build_report(
        update_project, runner, scope="all", check_installability=True
    )
    assert [r["installability"]["status"] for r in report["results"]] == [
        "not_checked",
        "installable",
        "blocked",
    ]
    assert report["status"] == "complete"
    assert all("--dry-run" in call for call in runner.calls if call[0] == "update")
    assert all("--no-dev" in call for call in runner.calls if call[0] == "update")
    assert all(call[0] != "audit" for call in runner.calls)


@pytest.mark.asyncio
async def test_conflict_explains_root_requirement_and_prohibits(update_project):
    class Solver(FakeRunner):
        async def run(self, *args):
            if args[0] == "outdated":
                return result(
                    json.dumps(
                        {
                            "locked": [
                                {
                                    "name": "drupal/example",
                                    "version": "1.0.0",
                                    "latest": "2.0.0",
                                },
                                {
                                    "name": "custom/theme",
                                    "version": "2.0.0",
                                    "latest": "2.0.0",
                                },
                            ]
                        }
                    )
                )
            if args[0] == "update":
                return result(
                    stderr="Your requirements could not be resolved. Root composer.json requires drupal/example ^1",
                    code=2,
                )
            if args[0] == "prohibits":
                return result("custom/dependency 1.0 requires drupal/example (^1)")
            return result("ok")

    report = await build_report(
        update_project, Solver(), scope="modules", check_installability=True
    )
    reason = report["results"][0]["installability"]["reason"]
    assert "drupal/example ^1" in reason
    assert "custom/dependency requires drupal/example (^1)" in reason


@pytest.mark.asyncio
async def test_core_dry_run_checks_companion_versions(update_project):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.1",
            },
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "update": result(
                stderr=(
                    "Upgrading drupal/core (10.3.0 => 10.3.1)\n"
                    "Upgrading drupal/core-recommended (10.3.0 => 10.3.1)"
                )
            ),
        }
    )
    report = await build_report(
        update_project, runner, scope="core", check_installability=True
    )
    assert report["results"][0]["installability"]["status"] == "installable"
    call = next(call for call in runner.calls if call[0] == "update")
    assert "drupal/core:10.3.1" in call
    assert "drupal/core-recommended:10.3.1" in call


@pytest.mark.asyncio
async def test_non_solver_failure_is_not_reported_as_blocked(update_project):
    payload = {
        "locked": [
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(payload)),
            "update": result(stderr="repository conflict", code=1),
        }
    )
    report = await build_report(
        update_project, runner, scope="modules", check_installability=True
    )
    assert report["results"][0]["installability"]["status"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_installability_timeout_is_unknown(update_project):
    payload = {
        "locked": [
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(payload)),
            "update": result(error="process timed out"),
        }
    )
    report = await build_report(
        update_project, runner, scope="modules", check_installability=True
    )
    assert report["results"][0]["installability"]["status"] == "unknown"
    assert "timed out" in report["results"][0]["installability"]["reason"]


@pytest.mark.asyncio
async def test_failed_or_disabled_audit_is_unknown(update_project):
    runner = FakeRunner(
        responses={
            "outdated": result('{"locked": []}'),
            "audit": result('{"abandoned": {}}', code=0),
        }
    )
    report = await build_report(update_project, runner, check_security=True)
    assert report["status"] == "incomplete"
    assert all(r["security"]["status"] == "unknown" for r in report["results"])


@pytest.mark.asyncio
async def test_partial_audit_keeps_findings_without_claiming_completeness(
    update_project,
):
    audit = {
        "advisories": {"drupal/example": [{"advisoryId": "A-1", "title": "Issue"}]},
        "ignored-advisories": {"custom/theme": [{"advisoryId": "A-2"}]},
    }
    runner = FakeRunner(
        responses={
            "outdated": result('{"locked": []}'),
            "audit": result(json.dumps(audit), code=1),
        }
    )
    report = await build_report(update_project, runner, check_security=True)
    example = next(r for r in report["results"] if r["name"] == "drupal/example")
    assert example["security"]["status"] == "unknown"
    assert example["security"]["advisories"][0]["id"] == "A-1"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_core_companion_advisory_remains_visible(update_project):
    audit = {
        "advisories": {
            "drupal/core-recommended": [{"advisoryId": "A-CORE", "title": "Issue"}]
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result('{"locked": []}'),
            "audit": result(json.dumps(audit), code=1),
        }
    )
    report = await build_report(
        update_project, runner, scope="core", check_security=True
    )
    findings = report["results"][0]["security"]["advisories"]
    assert findings[0]["package"] == "drupal/core-recommended"
    assert findings[0]["id"] == "A-CORE"


@pytest.mark.asyncio
async def test_partial_lookup_preserves_known_results(update_project):
    payload = {
        "locked": [{"name": "drupal/example", "version": "1.0.0", "latest": "1.2.0"}]
    }
    runner = FakeRunner(responses={"outdated": result(json.dumps(payload))})
    report = await build_report(update_project, runner, scope="all")
    assert report["status"] == "incomplete"
    by_name = {row["name"]: row["availability"]["status"] for row in report["results"]}
    assert by_name["drupal/example"] == "update"
    assert by_name["custom/theme"] == "unknown"


@pytest.mark.asyncio
async def test_scope_and_dev_in_fallback(update_project):
    report = await build_report(
        update_project, FakeRunner(False), scope="modules", include_dev=True
    )
    assert [r["name"] for r in report["results"]] == [
        "drupal/example",
        "custom/dev",
    ]
    assert report["categories"]["core"] == "not_selected"
    assert report["categories"]["themes"] == "not_selected"

    themes_report = await build_report(
        update_project, FakeRunner(False), scope="themes"
    )
    assert [r["name"] for r in themes_report["results"]] == ["custom/theme"]
    assert themes_report["categories"] == {
        "core": "not_selected",
        "modules": "not_selected",
        "themes": "incomplete",
    }


@pytest.mark.asyncio
async def test_installability_cannot_claim_unconfirmed_candidate(update_project):
    payload = {
        "locked": [
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.2.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(payload)),
            "update": result("Nothing to modify"),
        }
    )
    report = await build_report(
        update_project, runner, scope="modules", check_installability=True
    )
    assert report["results"][0]["installability"]["status"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_bulk_failure_recovers_successful_individual_lookup(update_project):
    class PartialRunner(FakeRunner):
        async def run(self, *args):
            self.calls.append(args)
            if args[0] == "outdated" and len(args) > 1 and args[1] == "drupal/example*":
                return result(
                    json.dumps(
                        {
                            "locked": [
                                {
                                    "name": "drupal/example",
                                    "version": "1.0.0",
                                    "latest": "1.2.0",
                                }
                            ]
                        }
                    )
                )
            if args[0] == "outdated":
                return result(stderr="repository unavailable", code=1)
            return result("ok")

    report = await build_report(update_project, PartialRunner(), scope="all")
    by_name = {row["name"]: row["availability"]["status"] for row in report["results"]}
    assert by_name["drupal/example"] == "update"
    assert by_name["custom/theme"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_stale_lock_and_platform_version_reported(update_project):
    runner = FakeRunner(
        responses={
            "show": result('{"platform":[{"name":"php","version":"8.3.2"}]}'),
            "validate": result(stderr="The lock file is not up to date", code=2),
            "outdated": result('{"locked": []}'),
        }
    )
    report = await build_report(update_project, runner)
    assert report["context"]["php_version"] == "8.3.2"
    assert report["context"]["lock_freshness"] == "stale"
    assert any("out of sync" in warning for warning in report["warnings"])


@pytest.mark.asyncio
async def test_platform_metadata_does_not_change_requested_package_scope(
    update_project,
):
    runner = FakeRunner(
        responses={
            "show": result('{"platform":[{"name":"php","version":"8.3.2"}]}'),
            "outdated": result('{"locked": []}'),
        }
    )
    await build_report(update_project, runner, scope="modules")
    broad = next(call for call in runner.calls if call[0] == "outdated")
    assert broad[1] == "--locked"
    runner.calls.clear()
    await build_report(update_project, runner, package="example")
    targeted = next(call for call in runner.calls if call[0] == "outdated")
    assert targeted[1] == "drupal/example*"


@pytest.mark.asyncio
async def test_mismatched_composer_inventory_is_not_up_to_date(update_project):
    payload = {
        "locked": [
            {"name": "drupal/example", "version": "2.0.0", "latest": "2.0.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(payload))}),
        scope="modules",
    )
    assert report["results"][0]["availability"]["status"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_fallback_requested_installability_is_unknown(update_project):
    report = await build_report(
        update_project, FakeRunner(False), check_installability=True
    )
    for row in report["results"]:
        assessment = row["installability"]
        assert assessment["status"] == "unknown"
        assert assessment["candidate"] is None
        assert assessment["reason"]


@pytest.mark.asyncio
async def test_candidate_check_uses_30s_timeout(update_project):
    timeouts: list[tuple[str, float | None]] = []

    class TimeoutRunner(FakeRunner):
        async def run(self, *args, timeout=None):
            if args[0] in ("update", "prohibits"):
                timeouts.append((args[0], timeout))
            return await super().run(*args)

    payload = {
        "locked": [{"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"}]
    }
    runner = TimeoutRunner(
        responses={
            "outdated": result(json.dumps(payload)),
            "update": result(stderr="Your requirements could not be resolved", code=2),
            "prohibits": result("drupal/other 1.0.0 requires drupal/example (^1.0)"),
        }
    )
    await build_report(
        update_project, runner, scope="modules", check_installability=True
    )
    assert timeouts == [("update", 30.0), ("prohibits", 30.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected", "composer_path", "include_dev", "scope", "update_resp", "expected"),
    [
        (
            "host",
            None,
            False,
            "modules",
            result(error="process timed out after 30.0 seconds"),
            "composer update drupal/example:1.1.0 --with-all-dependencies --dry-run --no-dev",
        ),
        (
            "host",
            "/opt/bin/composer",
            True,
            "modules",
            result(error="process timed out after 30.0 seconds"),
            "/opt/bin/composer update drupal/example:1.1.0 --with-all-dependencies --dry-run",
        ),
        (
            "ddev",
            None,
            False,
            "core",
            result(stderr="unexpected failure", code=1),
            "ddev composer update drupal/core:10.3.1 drupal/core-recommended:10.3.1 --with-all-dependencies --dry-run --no-dev",
        ),
    ],
)
async def test_candidate_unknown_includes_environment_aware_manual_command(
    update_project, selected, composer_path, include_dev, scope, update_resp, expected
):
    payload = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.1",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(payload)),
            "update": update_resp,
        }
    )
    runner.selected = selected
    runner.composer_path = composer_path
    report = await build_report(
        update_project,
        runner,
        scope=scope,
        include_dev=include_dev,
        check_installability=True,
    )
    assessment = report["results"][0]["installability"]
    assert assessment["status"] == "unknown"
    assert expected in (assessment["reason"] or "")
    if include_dev:
        assert "--no-dev" not in (assessment["reason"] or "")


@pytest.mark.asyncio
async def test_update_kinds_filters_before_installability_and_preserves_unknown_and_advisories(
    update_project,
):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "11.0.0"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "11.0.0",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    audit = {
        "advisories": {
            "custom/theme": [{"advisoryId": "SA-THEME-1", "title": "Theme issue"}]
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
            "update": result(stderr="Upgrading drupal/example (1.0.0 => 1.1.0)"),
        }
    )
    report = await build_report(
        update_project,
        runner,
        scope="all",
        check_installability=True,
        check_security=True,
        update_kinds=["minor"],
    )
    assert report["context"]["update_kinds"] == ["minor"]
    assert [row["name"] for row in report["results"]] == [
        "drupal/example",
        "custom/theme",
    ]
    assert report["summary"]["updates"] == 1
    assert report["summary"]["advisories"] == 1
    # Major core update was filtered out BEFORE check_installability ran.
    update_calls = [call for call in runner.calls if call[0] == "update"]
    assert len(update_calls) == 1
    assert "drupal/example:1.1.0" in update_calls[0]

    # Unknown availability rows stay visible even when update_kinds is active.
    report_unknown = await build_report(
        update_project, FakeRunner(False), scope="all", update_kinds=["patch"]
    )
    assert len(report_unknown["results"]) == 3
    assert all(
        row["availability"]["status"] == "unknown" for row in report_unknown["results"]
    )


@pytest.mark.asyncio
async def test_update_kinds_keeps_non_matching_update_with_advisories_without_dry_run(
    update_project,
):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.0"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.0",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "2.0.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    audit = {
        "advisories": {
            "drupal/example": [{"advisoryId": "SA-MOD-1", "title": "Major-only fix"}]
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
        }
    )
    report = await build_report(
        update_project,
        runner,
        scope="all",
        check_installability=True,
        check_security=True,
        update_kinds=["patch"],
    )
    example = next(row for row in report["results"] if row["name"] == "drupal/example")
    assert example["availability"]["update_kind"] == "major"
    assert example["security"]["advisories"][0]["id"] == "SA-MOD-1"
    assert example["installability"]["status"] == "not_checked"
    assert report["summary"]["advisories"] == 1
    assert report["summary"]["updates"] == 1
    assert not any(call[0] == "update" for call in runner.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_version", "latest", "expected_status"),
    [
        ("dev-1.x abc1234", "dev-1.x", "up_to_date"),
        ("dev-1.x abc1234", "dev-1.x abc1234", "up_to_date"),
        ("1.x-dev", "1.x-dev", "up_to_date"),
        ("dev-1.x abc1234", "1.0.5", "unknown"),
    ],
)
async def test_dev_branch_version_normalization_matches_composer_output(
    update_project, reported_version, latest, expected_status
):
    lock = json.loads((update_project / "composer.lock").read_text())
    for package in lock["packages"]:
        if package["name"] == "drupal/example":
            package["version"] = "dev-1.x"
    (update_project / "composer.lock").write_text(json.dumps(lock))

    payload = {
        "locked": [
            {
                "name": "drupal/example",
                "version": reported_version,
                "latest": latest,
            }
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(payload))}),
        scope="modules",
    )
    availability = report["results"][0]["availability"]
    assert availability["status"] == expected_status
    if expected_status == "up_to_date":
        assert availability["stability"] == "dev"
        assert availability["update_kind"] == "unknown"
        assert availability["available_version"] == latest
        assert report["status"] == "complete"


@pytest.mark.asyncio
async def test_genuine_dev_version_mismatch_reports_both_values(update_project):
    lock = json.loads((update_project / "composer.lock").read_text())
    for package in lock["packages"]:
        if package["name"] == "drupal/example":
            package["version"] = "dev-1.x"
    (update_project / "composer.lock").write_text(json.dumps(lock))

    payload = {
        "locked": [
            {
                "name": "drupal/example",
                "version": "dev-2.x",
                "latest": "dev-2.x",
            }
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(payload))}),
        scope="modules",
    )
    availability = report["results"][0]["availability"]
    assert availability["status"] == "unknown"
    assert "locked dev-1.x" in (availability["reason"] or "")
    assert "reported dev-2.x" in (availability["reason"] or "")
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_dev_branch_differing_shas_and_non_string_reported_version(
    update_project,
):
    lock = json.loads((update_project / "composer.lock").read_text())
    for package in lock["packages"]:
        if package["name"] == "drupal/example":
            package["version"] = "dev-1.x"
    (update_project / "composer.lock").write_text(json.dumps(lock))

    differing_sha_payload = {
        "locked": [
            {
                "name": "drupal/example",
                "version": "dev-1.x abc1234",
                "latest": "dev-1.x def5678",
            }
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(differing_sha_payload))}),
        scope="modules",
    )
    availability = report["results"][0]["availability"]
    assert availability["status"] == "unknown"
    assert availability["available_version"] is None
    assert availability["stability"] == "dev"
    assert "abc1234 -> def5678" in (availability["reason"] or "")

    non_string_payload = {
        "locked": [{"name": "drupal/example", "version": None, "latest": "dev-1.x"}]
    }
    report_non_str = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(non_string_payload))}),
        scope="modules",
    )
    assert report_non_str["results"][0]["availability"]["status"] == "unknown"
    assert "reported None" in (
        report_non_str["results"][0]["availability"]["reason"] or ""
    )

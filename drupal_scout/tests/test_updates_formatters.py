import json
import re
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console
from rich.table import Table

from drupal_scout.formatters.updateformatter import format_json, format_table
from drupal_scout.output import ConsoleOutputHandler
from drupal_scout.tests.test_updates import FakeRunner, result
from drupal_scout.updates import build_report


@pytest.mark.asyncio
async def test_table_and_json_expose_same_fallback_status(update_project):
    report = await build_report(
        update_project, FakeRunner(False), check_security=True, scope="modules"
    )
    output = StringIO()
    Console(file=output, width=160).print(format_table(report))
    parsed = json.loads(format_json(report))
    text = output.getvalue()
    assert parsed["status"] == "incomplete"
    assert "incomplete" in text
    for package in parsed["results"]:
        assert package["name"] in text
        assert package["locked_version"] in text
        assert "?" in text
    assert "Lockfile-only fallback" in text


@pytest.mark.asyncio
async def test_table_identifies_completed_category_without_updates(update_project):
    payload = {
        "locked": [
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.0.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(payload))}),
        scope="modules",
    )
    output = StringIO()
    Console(file=output, width=160).print(format_table(report))
    assert "modules: no updates found" in output.getvalue()
    assert "themes: no updates found" not in output.getvalue()

    themes_report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(payload))}),
        scope="themes",
    )
    themes_output = StringIO()
    Console(file=themes_output, width=160).print(format_table(themes_report))
    assert "themes: no updates found" in themes_output.getvalue()
    assert "modules: no updates found" not in themes_output.getvalue()


@pytest.mark.parametrize(
    ("installability", "security"),
    [(False, False), (True, False), (False, True), (True, True)],
)
@pytest.mark.asyncio
async def test_optional_columns_follow_requested_checks(
    update_project, installability, security
):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=installability,
        check_security=security,
    )
    report["context"]["checked_at"] = "2026-11-30T22:00:12.123456+02:00"
    original_json = format_json(report)
    output = StringIO()
    Console(file=output, width=200).print(
        format_table(
            report,
            check_installability=installability,
            check_security=security,
        )
    )
    text = output.getvalue()
    assert ("Installability" in text) is installability
    assert ("Advisories" in text) is security
    assert "Checked: 2026-11-30 22:00 +0200" in text
    assert format_json(report) == original_json


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [True, False])
@pytest.mark.parametrize(
    ("installability", "security"),
    [(False, False), (True, False), (False, True), (True, True)],
)
async def test_table_omits_summary_but_json_retains_it(
    update_project, installability, security, compact
):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=installability,
        check_security=security,
    )
    output = StringIO()
    Console(file=output, width=200).print(
        format_table(
            report,
            check_installability=installability,
            check_security=security,
            compact=compact,
        )
    )
    assert "Summary:" not in output.getvalue()
    assert "Report: incomplete" in output.getvalue()
    parsed = json.loads(format_json(report))
    assert parsed["summary"]["not_checked"] == sum(
        not checked for checked in (installability, security)
    ) * len(report["results"])
    assert parsed["summary"]["advisories_complete"] is False
    for row in parsed["results"]:
        assert row["installability"]["status"] == (
            "unknown" if installability else "not_checked"
        )
        assert row["security"]["status"] == ("unknown" if security else "not_checked")


@pytest.mark.asyncio
async def test_requested_columns_appear_with_no_extension_rows(update_project):
    report = await build_report(update_project, FakeRunner(False))
    report["results"] = []
    output = StringIO()
    Console(file=output, width=200).print(
        format_table(report, check_installability=True, check_security=True)
    )
    assert "Installability" in output.getvalue()
    assert "Advisories" in output.getvalue()


@pytest.mark.asyncio
async def test_security_details_identify_core_member_and_locked_version(update_project):
    audit = {
        "advisories": {
            "drupal/core-recommended": [
                {
                    "advisoryId": "A-CORE",
                    "title": "Issue",
                    "link": "https://example.org/a",
                }
            ]
        }
    }
    report = await build_report(
        update_project,
        FakeRunner(
            responses={
                "outdated": result('{"locked": []}'),
                "audit": result(json.dumps(audit), code=1),
            }
        ),
        scope="core",
        check_security=True,
    )
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, check_security=True))
    text = output.getvalue()
    assert "Known security advisories affecting locked version 10.3.0" in text
    assert "drupal/core-recommended" in text
    assert "core group drupal/core" in text
    assert "A-CORE" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [True, False])
async def test_common_fallback_reason_is_shown_once(update_project, compact):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=True,
        check_security=True,
    )
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=compact))
    text = output.getvalue()
    assert text.count("Composer unavailable") == 1
    assert "Lockfile-only fallback:" in text
    assert "Report: incomplete" in text
    assert all(row["availability"]["status"] == "unknown" for row in report["results"])


@pytest.mark.asyncio
async def test_shared_nonfallback_reason_is_grouped_with_affected_checks(
    update_project,
):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=True,
        check_security=True,
    )
    report["warnings"] = []
    report["results"][0]["availability"]["reason"] = "Repository unavailable"
    report["results"][1]["security"]["reason"] = "Repository unavailable"
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=False))
    text = output.getvalue()
    assert text.count("Repository unavailable") == 1
    assert "drupal/core (availability)" in text
    assert "drupal/example (security)" in text


@pytest.mark.asyncio
async def test_advisories_are_concisely_grouped_and_json_unchanged(update_project):
    report = await build_report(update_project, FakeRunner(False), package="core")
    row = report["results"][0]
    row["security"]["advisories"] = [
        {
            "package": "drupal/core",
            "id": f"SA-CORE-2026-00{number}",
            "title": f"Drupal core - Critical - Issue {number} - SA-CORE-2026-00{number}",
            "url": f"https://example.org/{number}",
            "severity": "Critical",
        }
        for number in (1, 2)
    ]
    before = format_json(report)
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=False))
    text = output.getvalue()
    assert (
        text.count(
            "Known security advisories affecting locked version 10.3.0 (drupal/core):"
        )
        == 1
    )
    assert text.count("SA-CORE-2026-001") == 1
    assert text.count("SA-CORE-2026-002") == 1
    assert "Critical - Issue 1" in text and "https://example.org/1" in text
    assert format_json(report) == before


@pytest.mark.asyncio
async def test_advisory_missing_identifier_retains_severity_and_link(update_project):
    report = await build_report(update_project, FakeRunner(False), package="core")
    report["results"][0]["security"]["advisories"] = [
        {
            "package": "drupal/core-recommended",
            "id": None,
            "title": None,
            "url": "https://example.org/advisory",
            "severity": "high",
        }
    ]
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=False))
    text = output.getvalue()
    assert (
        "locked version 10.3.0 (drupal/core-recommended; core group drupal/core)"
        in text
    )
    assert "Advisory: high | https://example.org/advisory" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "installability",
        "security",
        "count",
        "symbols",
        "expected_install",
        "expected_security",
    ),
    [
        ("installable", "none_found", 0, True, "✓", "0"),
        ("blocked", "advisories_found", 2, True, "✕", "2"),
        ("not_checked", "none_found", 0, False, "-", "0"),
        ("installable", "unknown", 1, False, "OK", "? (1 found)"),
        ("unknown", "unknown", 0, False, "?", "?"),
    ],
)
async def test_detail_table_uses_status_symbols_and_advisory_counts(
    update_project,
    installability,
    security,
    count,
    symbols,
    expected_install,
    expected_security,
):
    report = await build_report(
        update_project,
        FakeRunner(False),
        package="core",
        check_installability=True,
        check_security=True,
    )
    row = report["results"][0]
    row["installability"]["status"] = installability
    row["security"]["status"] = security
    row["security"]["advisories"] = [
        {
            "package": row["name"],
            "id": f"A-{n}",
            "title": "Issue",
            "url": None,
            "severity": None,
        }
        for n in range(count)
    ]
    before = format_json(report)
    output = StringIO()
    Console(file=output, width=240).print(
        format_table(report, compact=False, use_symbols=symbols)
    )
    line = next(
        line for line in output.getvalue().splitlines() if "│ drupal/core " in line
    )
    cells = [cell.strip() for cell in line.split("│")[1:-1]]
    assert cells[-2:] == [expected_install, expected_security]
    assert bool(re.search(r"\bA-0\b", output.getvalue())) is bool(count)
    assert format_json(report) == before


@pytest.mark.asyncio
async def test_compact_report_uses_symbols_counts_and_unknown(update_project):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=True,
        check_security=True,
    )
    row = report["results"][0]
    row["installability"]["status"] = "installable"
    row["security"]["status"] = "none_found"
    report["results"][1]["installability"]["status"] = "blocked"
    output = StringIO()
    Console(file=output, width=160).print(
        format_table(
            report,
            check_installability=True,
            check_security=True,
            compact=True,
            use_symbols=True,
        )
    )
    text = output.getvalue()
    assert "✓" in text and "✕" in text
    assert "?" in text
    assert "Advisories" in text
    assert "module-status <package>" in text


@pytest.mark.asyncio
async def test_compact_partial_audit_does_not_show_zero(update_project):
    report = await build_report(
        update_project, FakeRunner(False), check_security=True, scope="modules"
    )
    row = report["results"][0]
    row["security"]["advisories"] = [
        {
            "package": row["name"],
            "id": "A-1",
            "title": None,
            "url": None,
            "severity": None,
        }
    ]
    output = StringIO()
    Console(file=output, width=160).print(
        format_table(report, check_security=True, compact=True)
    )
    assert "? (1 found)" in output.getvalue()
    assert "A-1" not in output.getvalue()


@pytest.mark.asyncio
async def test_header_omits_routine_prose_and_preserves_errors(update_project):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=True,
        check_security=True,
    )
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=True))
    text = output.getvalue()
    header = text.split("╭", 1)[0]
    for label in (
        "Project:",
        "Checked:",
        "Runner:",
        "Scope:",
        "Dev:",
        "Composer:",
        "Lock freshness:",
    ):
        assert label in header
    assert "Report:" not in header
    for sentence in (
        "Source:",
        "Installability scenario:",
        "Security advisories apply",
        "Drupal recommendation and support status",
        "DDEV checks bypass",
    ):
        assert sentence not in text
    assert "Composer unavailable" in text
    assert "Report: incomplete" in text
    assert "advisories: 0" not in text


@pytest.mark.asyncio
async def test_public_estimate_is_labeled_without_changing_availability(update_project):
    report = await build_report(
        update_project,
        FakeRunner(False),
        check_installability=True,
        check_security=True,
    )
    row = report["results"][0]
    row["approximate_release"] = {"version": "11.1.0", "source": "packages.drupal.org"}
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=True))
    text = output.getvalue()
    assert "estimate 11.1.0" in text
    assert "packages.drupal.org" in text
    assert row["availability"]["status"] == "unknown"
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_detail_findings_are_grouped_by_package(update_project):
    report = await build_report(
        update_project,
        FakeRunner(False),
        package="drupal/*",
        check_installability=True,
        check_security=True,
    )
    for row, advisory_id in zip(report["results"], ("CORE-1", "MODULE-1")):
        row["security"]["advisories"] = [
            {
                "package": row["name"],
                "id": advisory_id,
                "title": "Issue",
                "url": None,
                "severity": None,
            }
        ]
        row["installability"]["status"] = "blocked"
        row["installability"]["reason"] = f"conflict for {row['name']}"
    output = StringIO()
    Console(file=output, width=200).print(format_table(report, compact=False))
    text = output.getvalue()
    core_heading = text.index("drupal/core:\n")
    module_heading = text.index("drupal/example:\n")
    assert core_heading < text.index("CORE-1") < module_heading < text.index("MODULE-1")
    assert core_heading < text.index("conflict for drupal/core") < module_heading
    assert text.index("conflict for drupal/example") > module_heading


@pytest.mark.parametrize(
    ("terminal", "encoding", "expected"),
    [(True, "utf-8", True), (True, "ascii", False), (False, "utf-8", False)],
)
def test_unicode_symbols_require_compatible_terminal(
    monkeypatch, terminal, encoding, expected
):
    output = ConsoleOutputHandler()
    console = SimpleNamespace(
        is_terminal=terminal, file=SimpleNamespace(encoding=encoding)
    )
    monkeypatch.setattr(output, "_get_console", lambda: console)
    assert output.supports_unicode() is expected


@pytest.mark.asyncio
async def test_compact_updates_filters_clean_up_to_date_and_keeps_actionable_rows(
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
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    audit = {
        "advisories": {"custom/theme": [{"advisoryId": "SA-THEME-1", "title": "Issue"}]}
    }
    report = await build_report(
        update_project,
        FakeRunner(
            responses={
                "outdated": result(json.dumps(outdated)),
                "audit": result(json.dumps(audit), code=1),
                "update": result(
                    stderr="Your requirements could not be resolved", code=2
                ),
            }
        ),
        check_installability=True,
        check_security=True,
    )
    report["results"].append(
        {
            **report["results"][0],
            "name": "drupal/unknown_pkg",
            "category": "module",
            "availability": {
                "status": "unknown",
                "available_version": None,
                "update_kind": "unknown",
                "reason": "lookup failed",
            },
        }
    )

    compact_output = StringIO()
    compact_group = format_table(
        report, check_installability=True, check_security=True, compact=True
    )
    Console(file=compact_output, width=200).print(compact_group)
    compact_text = compact_output.getvalue()
    assert "Drupal Scout update report" in compact_text
    assert "drupal/core" not in compact_text
    assert "drupal/example" in compact_text
    assert "BLOCKED" in compact_text
    assert "custom/theme" in compact_text
    assert "drupal/unknown_pkg" in compact_text

    detail_output = StringIO()
    Console(file=detail_output, width=200).print(
        format_table(
            report, check_installability=True, check_security=True, compact=False
        )
    )
    detail_text = detail_output.getvalue()
    assert "drupal/core" in detail_text
    assert "drupal/example" in detail_text
    assert "custom/theme" in detail_text
    assert "drupal/unknown_pkg" in detail_text

    parsed = json.loads(format_json(report))
    assert [row["name"] for row in parsed["results"]] == [
        "drupal/core",
        "drupal/example",
        "custom/theme",
        "drupal/unknown_pkg",
    ]


@pytest.mark.asyncio
async def test_compact_updates_omits_table_when_all_rows_clean_up_to_date(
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
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.0.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    report = await build_report(
        update_project,
        FakeRunner(
            responses={
                "outdated": result(json.dumps(outdated)),
                "audit": result('{"advisories": []}'),
            }
        ),
        check_installability=True,
        check_security=True,
    )
    report["warnings"].append("Lockfile may be stale.")

    compact_group = format_table(
        report, check_installability=True, check_security=True, compact=True
    )
    assert not any(
        isinstance(renderable, Table) for renderable in compact_group.renderables
    )
    output = StringIO()
    Console(file=output, width=200).print(compact_group)
    text = output.getvalue()
    assert "Project:" in text
    assert "core: no updates found" in text
    assert "modules: no updates found" in text
    assert "themes: no updates found" in text
    assert "Lockfile may be stale." in text
    assert "Drupal Scout update report" not in text
    assert "OK = installable" not in text
    assert "Advisories: 0 = none known" not in text

    detail_group = format_table(
        report, check_installability=True, check_security=True, compact=False
    )
    assert any(isinstance(renderable, Table) for renderable in detail_group.renderables)


@pytest.mark.asyncio
async def test_compact_updates_shows_kind_aware_no_updates_message(update_project):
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
    report = await build_report(
        update_project,
        FakeRunner(responses={"outdated": result(json.dumps(outdated))}),
        scope="all",
        update_kinds=["patch"],
    )
    output = StringIO()
    group = format_table(report, compact=True)
    assert not any(isinstance(renderable, Table) for renderable in group.renderables)
    Console(file=output, width=200).print(group)
    text = output.getvalue()
    assert "core: no patch updates found" in text
    assert "modules: no patch updates found" in text
    assert "themes: no patch updates found" in text

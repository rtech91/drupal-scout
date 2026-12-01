import json

import pytest

from drupal_scout.mcp_server import get_update_details, mcp
from drupal_scout.tests.test_updates import FakeRunner, result


@pytest.mark.asyncio
async def test_mcp_focused_details_reuses_report_without_stdout(
    update_project, monkeypatch, capsys
):
    outdated = {
        "locked": [{"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"}]
    }
    audit = {
        "advisories": {"drupal/example": [{"advisoryId": "A-1", "title": "Issue"}]}
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    report = await get_update_details("example", directory=str(update_project))
    assert report["results"][0]["name"] == "drupal/example"
    assert report["results"][0]["security"]["advisories"][0]["id"] == "A-1"
    assert report["results"][0]["installability"]["status"] == "blocked"
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_mcp_missing_package_returns_error(update_project, monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    report = await get_update_details("missing", directory=str(update_project))
    assert "not found" in report["error"]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_mcp_wildcard_and_offline_fallback(update_project, monkeypatch):
    runner = FakeRunner(False)
    runner.selected = "ddev"
    runner.ddev_stopped = True
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    report = await get_update_details(
        "drupal/*", directory=str(update_project), fallback_network=False
    )
    assert report["context"]["target_packages"] == ["drupal/core", "drupal/example"]
    assert report["status"] == "incomplete"


@pytest.mark.asyncio
async def test_mcp_does_not_create_progress_context(
    update_project, monkeypatch, capsys
):
    monkeypatch.setattr(
        "drupal_scout.composer.ComposerRunner", lambda *a, **k: FakeRunner(False)
    )
    monkeypatch.setattr(
        "drupal_scout.output.SilentOutputHandler.update_progress",
        lambda *args: pytest.fail("MCP requested terminal progress"),
    )
    report = await get_update_details("example", directory=str(update_project))
    assert report["results"][0]["name"] == "drupal/example"
    assert report["status"] == "incomplete"
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_mcp_tool_is_discoverable():
    tools = await mcp.list_tools()
    assert any(tool.name == "get_update_details" for tool in tools)

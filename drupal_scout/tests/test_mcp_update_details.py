import asyncio
import json

import pytest
from fastmcp import Client

from drupal_scout.mcp_server import get_update_details, mcp
from drupal_scout.tests.test_updates import FakeRunner, result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("include", "install", "security"),
    [
        ("omitted", True, True),
        (None, True, True),
        ([], False, False),
        (["install"], True, False),
        (["security"], False, True),
        (["install", "security"], True, True),
        (["install", "install"], True, False),
    ],
)
async def test_mcp_include_selects_checks(
    update_project, monkeypatch, capsys, include, install, security
):
    outdated = {
        "locked": [{"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"}]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result('{"advisories": []}'),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    runner_kwargs = []

    def create_runner(*args, **kwargs):
        runner_kwargs.append(kwargs)
        return runner

    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", create_runner)
    options = {} if include == "omitted" else {"include": include}
    report = await get_update_details(
        "example", directory=str(update_project), **options
    )
    assert runner_kwargs[0]["check_installability"] is install
    assert runner_kwargs[0]["check_security"] is security
    assert any(call[0] == "update" for call in runner.calls) is install
    assert any(call[0] == "audit" for call in runner.calls) is security
    assert report["results"][0]["installability"]["status"] == (
        "blocked" if install else "not_checked"
    )
    assert report["results"][0]["security"]["status"] == (
        "none_found" if security else "not_checked"
    )
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "include", [["unknown"], "install", [None], True, [1], {"install": True}]
)
async def test_invalid_mcp_include_rejected_before_runner(
    update_project, monkeypatch, include
):
    monkeypatch.setattr(
        "drupal_scout.composer.ComposerRunner",
        lambda *args, **kwargs: pytest.fail("invalid include initialized runner"),
    )
    report = await get_update_details(
        "example", directory=str(update_project), include=include
    )
    assert "error" in report


@pytest.mark.asyncio
async def test_mcp_include_schema_and_protocol_validation(update_project, monkeypatch):
    runner = FakeRunner(False)
    created = []

    def create_runner(*args, **kwargs):
        created.append(kwargs)
        return runner

    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", create_runner)
    async with Client(mcp) as client:
        tool = next(
            tool
            for tool in await client.list_tools()
            if tool.name == "get_update_details"
        )
        schema = json.dumps(tool.inputSchema["properties"]["include"])
        assert '"array"' in schema and '"install"' in schema and '"security"' in schema
        response = await client.call_tool(
            "get_update_details",
            {"package": "example", "directory": str(update_project), "include": []},
        )
        report = response.data
        assert report["results"][0]["installability"]["status"] == "not_checked"
        assert report["results"][0]["security"]["status"] == "not_checked"
        for value, install, security in (
            (None, True, True),
            (["install"], True, False),
            (["security"], False, True),
            (["install", "security"], True, True),
        ):
            selected = await client.call_tool(
                "get_update_details",
                {
                    "package": "example",
                    "directory": str(update_project),
                    "include": value,
                },
            )
            assert created[-1]["check_installability"] is install
            assert created[-1]["check_security"] is security
            row = selected.data["results"][0]
            assert row["installability"]["status"] == (
                "unknown" if install else "not_checked"
            )
            assert row["security"]["status"] == (
                "unknown" if security else "not_checked"
            )
        before = len(created)
        for value in (["unknown"], "install", [None]):
            invalid = await client.call_tool(
                "get_update_details",
                {
                    "package": "example",
                    "directory": str(update_project),
                    "include": value,
                },
                raise_on_error=False,
            )
            assert invalid.is_error
            assert len(created) == before


@pytest.mark.asyncio
async def test_mcp_include_empty_respects_wildcard_selection(
    update_project, monkeypatch
):
    runner = FakeRunner(False)
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    report = await get_update_details(
        "drupal/*", directory=str(update_project), include=[]
    )
    assert report["context"]["target_packages"] == ["drupal/core", "drupal/example"]
    assert all(
        row["installability"]["status"] == "not_checked" for row in report["results"]
    )
    assert all(row["security"]["status"] == "not_checked" for row in report["results"])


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
    assert any(call[0] == "audit" for call in runner.calls)
    assert any(call[0] == "update" for call in runner.calls)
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
async def test_mcp_programmatic_cancellation_propagates(update_project, monkeypatch):
    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "drupal_scout.application.Application.get_update_report", cancel
    )
    with pytest.raises(asyncio.CancelledError):
        await get_update_details("example", directory=str(update_project))


@pytest.mark.asyncio
async def test_mcp_tool_is_discoverable():
    tools = await mcp.list_tools()
    assert any(tool.name == "get_update_details" for tool in tools)

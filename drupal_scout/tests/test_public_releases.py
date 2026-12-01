import asyncio
from contextlib import asynccontextmanager

import pytest
from aioresponses import CallbackResult, aioresponses

from drupal_scout.public_releases import public_estimates


@pytest.mark.asyncio
async def test_cancelled_public_lookup_closes_response_and_session(monkeypatch):
    started, response_closed, session_closed = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    class Content:
        async def iter_chunked(self, size):
            started.set()
            await asyncio.Event().wait()
            yield b""

    class Response:
        status = 200
        content = Content()

    class Session:
        @asynccontextmanager
        async def get(self, *args, **kwargs):
            try:
                yield Response()
            finally:
                response_closed.set()

    @asynccontextmanager
    async def session(*args, **kwargs):
        try:
            yield Session()
        finally:
            session_closed.set()

    monkeypatch.setattr("drupal_scout.public_releases.aiohttp.ClientSession", session)
    project = {
        "repositories": [{"type": "composer", "url": "https://packages.drupal.org/8"}]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            }
        ]
    }
    task = asyncio.create_task(public_estimates(project, lock, ["drupal/example"]))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert response_closed.is_set()
    assert session_closed.is_set()


@pytest.mark.asyncio
async def test_public_estimates_only_for_verified_official_package():
    project = {
        "repositories": [{"type": "composer", "url": "https://packages.drupal.org/8"}]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            },
            {
                "name": "drupal/private",
                "version": "1.0.0",
                "source": {"type": "git", "url": "https://private.example/repo"},
            },
        ]
    }
    url = "https://packages.drupal.org/files/packages/8/p2/drupal/example.json"
    with aioresponses() as mocked:
        mocked.get(
            url,
            payload={
                "packages": {
                    "drupal/example": [
                        {"version": "1.2.0", "name": "drupal/example"},
                        {"version": "1.1.0"},
                        {"version": "2.0.0-beta1"},
                    ]
                }
            },
        )
        result = await public_estimates(
            project, lock, ["drupal/example", "drupal/private"]
        )
    assert result == {
        "drupal/example": {"version": "1.2.0", "source": "packages.drupal.org"}
    }


@pytest.mark.asyncio
async def test_public_estimates_skip_custom_repositories():
    project = {
        "repositories": [
            {"type": "composer", "url": "https://packages.drupal.org/8"},
            {"type": "vcs", "url": "https://private.example/repo"},
        ]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            }
        ]
    }
    with aioresponses() as mocked:
        result = await public_estimates(project, lock, ["drupal/example"])
        assert not mocked.requests
    assert result == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {
            "packages": {
                "drupal/example": [{"version": "dev-main"}, {"version": "1.0.0"}]
            }
        },
        {"packages": {"drupal/example": "invalid"}},
        {"invalid": []},
    ],
)
async def test_public_lookup_failure_never_implies_no_update(payload):
    project = {
        "repositories": [{"type": "composer", "url": "https://packages.drupal.org/8"}]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            }
        ]
    }
    with aioresponses() as mocked:
        mocked.get(
            "https://packages.drupal.org/files/packages/8/p2/drupal/example.json",
            payload=payload,
        )
        assert await public_estimates(project, lock, ["drupal/example"]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"status": 404},
        {"status": 302, "headers": {"Location": "https://other.example/"}},
        {"body": "not json"},
        {"payload": {"packages": {"drupal/example": [None]}}},
    ],
)
async def test_public_lookup_failures_leave_unknown(response):
    project = {
        "repositories": [{"type": "composer", "url": "https://packages.drupal.org/8"}]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            }
        ]
    }
    with aioresponses() as mocked:
        mocked.get(
            "https://packages.drupal.org/files/packages/8/p2/drupal/example.json",
            **response,
        )
        assert await public_estimates(project, lock, ["drupal/example"]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repositories",
    [
        None,
        {},
        [],
        ["invalid"],
        [
            {
                "type": "composer",
                "url": "https://packages.drupal.org/8",
                "canonical": False,
            }
        ],
        [{"type": "composer", "url": "https://elsewhere.example"}],
    ],
)
async def test_unverified_repositories_never_contact_public_server(repositories):
    project = {"repositories": repositories}
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            }
        ]
    }
    with aioresponses() as mocked:
        assert await public_estimates(project, lock, ["drupal/example"]) == {}
        assert not mocked.requests


@pytest.mark.asyncio
async def test_core_estimate_uses_official_drupal_source():
    project = {
        "repositories": [
            {"type": "composer", "url": "https://packages.drupal.org/8"},
            {"packagist.org": False},
        ]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/core",
                "version": "11.3.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/drupal.git",
                },
            }
        ]
    }
    with aioresponses() as mocked:
        mocked.get(
            "https://packages.drupal.org/files/packages/8/p2/drupal/core.json",
            payload={"packages": {"drupal/core": [{"version": "11.4.0"}]}},
        )
        result = await public_estimates(project, lock, ["drupal/core", "drupal/core"])
        assert result["drupal/core"]["version"] == "11.4.0"
        assert len(mocked.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "too_large"])
async def test_public_lookup_is_bounded(failure, monkeypatch):
    project = {
        "repositories": [{"type": "composer", "url": "https://packages.drupal.org/8"}]
    }
    lock = {
        "packages": [
            {
                "name": "drupal/example",
                "version": "1.0",
                "source": {
                    "type": "git",
                    "url": "https://git.drupalcode.org/project/example.git",
                },
            }
        ]
    }
    with aioresponses() as mocked:
        url = "https://packages.drupal.org/files/packages/8/p2/drupal/example.json"
        if failure == "timeout":
            mocked.get(url, exception=TimeoutError())
        else:
            monkeypatch.setattr("drupal_scout.public_releases._LIMIT", 4)
            mocked.get(url, body="12345")
        assert await public_estimates(project, lock, ["drupal/example"]) == {}


@pytest.mark.asyncio
async def test_public_lookups_run_sequentially():
    project = {
        "repositories": [{"type": "composer", "url": "https://packages.drupal.org/8"}]
    }
    lock = {
        "packages": [
            {
                "name": f"drupal/{name}",
                "version": "1.0",
                "source": {
                    "type": "git",
                    "url": f"https://git.drupalcode.org/project/{name}.git",
                },
            }
            for name in ("one", "two")
        ]
    }
    active = 0
    maximum = 0

    async def respond(url, **kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0)
        active -= 1
        name = f"drupal/{url.path.split('/')[-1][:-5]}"
        return CallbackResult(payload={"packages": {name: [{"version": "2.0"}]}})

    with aioresponses() as mocked:
        for name in ("one", "two"):
            mocked.get(
                f"https://packages.drupal.org/files/packages/8/p2/drupal/{name}.json",
                callback=respond,
            )
        result = await public_estimates(project, lock, ["drupal/one", "drupal/two"])
    assert len(result) == 2
    assert maximum == 1

"""Conservative public release estimates for a stopped DDEV project."""

import json
import re
from typing import Any

import aiohttp

_ORIGIN = "https://packages.drupal.org"
_LIMIT = 8 * 1024 * 1024
_VERSION = re.compile(r"v?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?\Z")
_NAME = re.compile(r"drupal/([a-z0-9][a-z0-9_.-]*)\Z")


def _version(value: Any) -> tuple[int, int, int] | None:
    if not isinstance(value, str) or not (match := _VERSION.fullmatch(value)):
        return None
    return tuple(int(part or 0) for part in match.groups())  # type: ignore[return-value]


def _eligible(
    project: dict[str, Any], lock: dict[str, Any], names: list[str]
) -> dict[str, tuple[int, int, int]]:
    repositories = project.get("repositories")
    if not isinstance(repositories, list):
        return {}
    official = False
    for repo in repositories:
        if not isinstance(repo, dict):
            return {}
        if repo == {"packagist.org": False}:
            continue
        if (
            repo.get("type") == "composer"
            and repo.get("url") == f"{_ORIGIN}/8"
            and set(repo) <= {"type", "url"}
        ):
            official = True
        else:
            return {}
    if not official:
        return {}
    packages = lock.get("packages", [])
    dev = lock.get("packages-dev", [])
    if not isinstance(packages, list) or not isinstance(dev, list):
        return {}
    wanted = set(names)
    eligible = {}
    for item in packages + dev:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or name not in wanted:
            continue
        match = _NAME.fullmatch(name)
        current = _version(item.get("version"))
        source = item.get("source")
        if not match or current is None or not isinstance(source, dict):
            continue
        project_name = "drupal" if name == "drupal/core" else match.group(1)
        if source.get("type") == "git" and source.get("url") == (
            f"https://git.drupalcode.org/project/{project_name}.git"
        ):
            eligible[name] = current
    return eligible


async def public_estimates(
    project: dict[str, Any], lock: dict[str, Any], names: list[str]
) -> dict[str, dict[str, str]]:
    eligible = _eligible(project, lock, names)
    if not eligible:
        return {}
    estimates: dict[str, dict[str, str]] = {}
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(
        timeout=timeout, headers={"User-Agent": "drupal-scout update report"}
    ) as session:
        for name, current in eligible.items():
            try:
                url = f"{_ORIGIN}/files/packages/8/p2/{name}.json"
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        continue
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > _LIMIT:
                            raise ValueError("metadata exceeds size limit")
                payload = json.loads(body)
                versions = payload["packages"][name]
                if not isinstance(versions, list):
                    continue
                expanded: dict[str, Any] = {}
                newer: list[tuple[tuple[int, int, int], str]] = []
                for entry in versions:
                    if not isinstance(entry, dict):
                        raise TypeError("invalid version record")
                    for key, value in entry.items():
                        if value == "__unset":
                            expanded.pop(key, None)
                        else:
                            expanded[key] = value
                    version = expanded.get("version")
                    parsed = _version(version)
                    if (
                        parsed is not None
                        and parsed > current
                        and isinstance(version, str)
                    ):
                        newer.append((parsed, version))
                if newer:
                    estimates[name] = {
                        "version": max(newer)[1],
                        "source": "packages.drupal.org",
                    }
            except (
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
                TypeError,
                KeyError,
                UnicodeDecodeError,
            ):
                continue
    return estimates

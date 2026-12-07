#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 TracineHQ contributors
"""Sync marketplace versions and source pins to published release tags.

For every entry in ``plugins[]``, derive the GitHub ``owner/repo`` from the
``source.url`` (preferred) or ``homepage`` field, query the GitHub REST API
for the latest published release, then resolve its tag to a commit. A
dispatch can instead specify one plugin and version explicitly.

Stdlib-only by design -- this is operational tooling, not application code,
and pulling a third-party HTTP client in just for these endpoints would be
deadweight surface area. Reads ``GITHUB_TOKEN`` from the env to authenticate
(avoids the 60-req/hour unauthenticated rate limit). Resolution failures are
fatal and leave the manifest untouched; "no drift" is a successful no-op.

Usage:
    python3 scripts/sync_marketplace_versions.py [--dry-run]
    python3 scripts/sync_marketplace_versions.py --plugin guard --version 1.5.0
    python3 scripts/sync_marketplace_versions.py --check-pins
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKETPLACE = REPO_ROOT / ".claude-plugin" / "marketplace.json"
GITHUB_REPO_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)
# Marketplace versions are stable X.Y.Z releases with v-prefixed Git tags.
# Strict matching also keeps API paths and the manifest free of odd tag text.
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
# Claude Code accepts only a lowercase 40-hex commit SHA.
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
USER_AGENT = "tracinehq-marketplace-sync/1.0"


class SyncError(RuntimeError):
    """Operator-visible failure. Printed; non-zero exit."""


def _derive_repo(plugin: dict[str, Any]) -> str | None:
    """Return ``owner/repo`` from a plugin entry's source.url or homepage."""
    source = plugin.get("source")
    if isinstance(source, dict):
        url = source.get("url")
        if isinstance(url, str):
            m = GITHUB_REPO_RE.match(url)
            if m:
                return f"{m.group('owner')}/{m.group('repo')}"
    homepage = plugin.get("homepage")
    if isinstance(homepage, str):
        m = GITHUB_REPO_RE.match(homepage)
        if m:
            return f"{m.group('owner')}/{m.group('repo')}"
    return None


def _github_json(url: str, *, token: str | None, missing_ok: bool = False) -> Any:
    """Read one GitHub REST resource, preserving a missing latest release."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404 and missing_ok:
            return None
        raise SyncError(f"GitHub API error at {url}: HTTP {e.code} {e.reason}") from e
    except urllib.error.URLError as e:
        raise SyncError(f"Network error at {url}: {e.reason}") from e
    except (OSError, http.client.HTTPException) as e:
        # A timeout or dropped connection while reading the response. Without
        # this it exits 1, which the workflows read as "manifest changed".
        raise SyncError(f"Network error at {url}: {type(e).__name__}: {e}") from e
    try:
        return json.loads(body)
    except json.JSONDecodeError as e:
        raise SyncError(f"Malformed JSON at {url}: {e}") from e


def _fetch_latest_release_tag(owner_repo: str, *, token: str | None) -> str | None:
    """Return the latest release tag for ``owner_repo`` (e.g. ``"v1.4.1"``), or None.

    Uses the ``/releases/latest`` endpoint which excludes prereleases and
    drafts. Returns None for repos with zero published releases (200 missing,
    or 404 from GitHub). Raises SyncError on transport / auth / schema errors
    so a misconfigured run fails loudly rather than silently no-op.
    """
    url = f"https://api.github.com/repos/{owner_repo}/releases/latest"
    data = _github_json(url, token=token, missing_ok=True)
    if data is None:
        return None
    tag = data.get("tag_name") if isinstance(data, dict) else None
    if not isinstance(tag, str) or not tag.startswith("v") or not _VERSION_RE.fullmatch(tag[1:]):
        raise SyncError(f"{owner_repo}: latest release has invalid vX.Y.Z tag: {tag!r}")
    return tag


def _resolve_tag_commit(owner_repo: str, tag: str, *, token: str | None) -> str:
    """Follow GitHub's tag ref and annotated tag objects to a commit SHA."""
    if not tag.startswith("v") or not _VERSION_RE.fullmatch(tag[1:]):
        raise SyncError(f"{owner_repo}: invalid release tag {tag!r}")
    base = f"https://api.github.com/repos/{owner_repo}/git"
    try:
        ref = _github_json(f"{base}/ref/tags/{tag}", token=token)
    except SyncError as e:
        raise SyncError(f"{owner_repo}: cannot resolve {tag} to a commit SHA: {e}") from e
    obj = ref.get("object") if isinstance(ref, dict) else None
    for _ in range(10):
        if not isinstance(obj, dict):
            break
        sha, kind = obj.get("sha"), obj.get("type")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            break
        if kind == "commit":
            return sha.lower()
        if kind != "tag":
            break
        try:
            tag_object = _github_json(f"{base}/tags/{sha}", token=token)
        except SyncError as e:
            raise SyncError(f"{owner_repo}: cannot resolve {tag} to a commit SHA: {e}") from e
        obj = tag_object.get("object") if isinstance(tag_object, dict) else None
    raise SyncError(f"{owner_repo}: cannot resolve {tag} to a commit SHA")


def _check_pins(plugins: list[Any]) -> None:
    for plugin in plugins:
        if not isinstance(plugin, dict):
            raise SyncError("marketplace.json: plugin entry must be an object")
        name, version, source = plugin.get("name"), plugin.get("version"), plugin.get("source")
        if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
            raise SyncError(f"{name}: version must match X.Y.Z")
        if not isinstance(source, dict) or source.get("ref") != f"v{version}":
            raise SyncError(f"{name}: source.ref must equal v{version}")
        sha = source.get("sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise SyncError(f"{name}: source.sha must be a 40-hex commit SHA")


def sync(
    *,
    dry_run: bool,
    plugin_name: str | None = None,
    version: str | None = None,
    check_pins: bool = False,
) -> int:
    """Drive the sync. Returns 0 if no drift, 1 if changes written (or would be)."""
    if not MARKETPLACE.exists():
        msg = f"marketplace manifest not found at {MARKETPLACE}"
        raise SyncError(msg)
    raw_text = MARKETPLACE.read_text(encoding="utf-8")
    try:
        manifest = json.loads(raw_text)
    except json.JSONDecodeError as e:
        msg = f"marketplace.json is not valid JSON: {e}"
        raise SyncError(msg) from e
    if not isinstance(manifest, dict):
        raise SyncError("marketplace.json: top level must be an object")
    plugins = manifest.get("plugins")
    if not isinstance(plugins, list):
        msg = "marketplace.json: 'plugins' must be an array"
        raise SyncError(msg)
    if check_pins:
        _check_pins(plugins)
        print("marketplace pins valid")
        return 0
    if (plugin_name is None) != (version is None):
        raise SyncError("--plugin and --version must be given together")
    if version is not None and not _VERSION_RE.fullmatch(version):
        raise SyncError(f"invalid version {version!r}: expected X.Y.Z")
    if (
        plugin_name is not None
        and sum(p.get("name") == plugin_name for p in plugins if isinstance(p, dict)) != 1
    ):
        raise SyncError(f"expected one marketplace entry for {plugin_name!r}")

    token = os.environ.get("GITHUB_TOKEN") or None
    changed = False
    for plugin in plugins:
        if not isinstance(plugin, dict):
            raise SyncError("marketplace.json: plugin entry must be an object")
        name = plugin.get("name", "<unknown>")
        if plugin_name is not None and name != plugin_name:
            continue
        owner_repo = _derive_repo(plugin)
        if owner_repo is None:
            raise SyncError(f"{name}: no GitHub URL derivable from source/homepage")
        current = plugin.get("version")
        # The pin decides what users install, so a dispatch for an older tag
        # (a backport, a replayed event) would downgrade everyone.
        if (
            version is not None
            and isinstance(current, str)
            and _VERSION_RE.fullmatch(current)
            and tuple(map(int, version.split("."))) < tuple(map(int, current.split(".")))
        ):
            raise SyncError(f"{name}: refusing to move the pin back from {current} to {version}")
        latest = (
            f"v{version}"
            if version is not None
            else _fetch_latest_release_tag(owner_repo, token=token)
        )
        if latest is None:
            print(f"skip: {name}: {owner_repo} has no published release yet", file=sys.stderr)
            continue
        sha = _resolve_tag_commit(owner_repo, latest, token=token)
        new_version = latest[1:]
        source = plugin.get("source")
        if not isinstance(source, dict):
            raise SyncError(f"{name}: source must be an object")
        if current == new_version and source.get("ref") == latest and source.get("sha") == sha:
            print(f"ok:   {name}: already at {current} ({sha})")
            continue
        print(f"sync: {name}: {current!r} -> {new_version!r} ({latest}, {sha})")
        plugin["version"] = new_version
        source["ref"] = latest
        source["sha"] = sha
        changed = True

    _check_pins(plugins)

    if not changed:
        print("no drift; marketplace.json unchanged")
        return 0

    if dry_run:
        print("--dry-run: not writing")
        return 1

    MARKETPLACE.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {MARKETPLACE}")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report drift without writing; exit 1 if drift exists.",
    )
    parser.add_argument("--plugin", help="Sync only this marketplace entry")
    parser.add_argument("--version", help="Use this dispatched X.Y.Z release version")
    parser.add_argument("--check-pins", action="store_true", help="Validate pins offline")
    args = parser.parse_args()
    try:
        return sync(
            dry_run=args.dry_run,
            plugin_name=args.plugin,
            version=args.version,
            check_pins=args.check_pins,
        )
    except SyncError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

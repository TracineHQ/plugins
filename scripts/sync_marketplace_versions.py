#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 TracineHQ contributors
"""Sync marketplace versions and source pins to published release tags.

For every entry in ``plugins[]``, derive the GitHub ``owner/repo`` from its
``source.url`` (the repository Claude Code installs from), query the GitHub
REST API for the latest published release, then resolve its tag to a commit.
A dispatch can instead specify one plugin and version explicitly.

Stdlib-only by design -- this is operational tooling, not application code,
and pulling a third-party HTTP client in just for these endpoints would be
deadweight surface area. Reads ``GITHUB_TOKEN`` from the env to authenticate
(avoids the 60-req/hour unauthenticated rate limit). Resolution failures are
fatal and leave the manifest untouched; "no drift" is a successful no-op.

Exit codes: 0 no drift, 3 drift written (or found, with --dry-run), 2 error.
Python itself exits 1 on a crash, so 1 never means "changed".

Usage:
    python3 scripts/sync_marketplace_versions.py [--dry-run]
    python3 scripts/sync_marketplace_versions.py --plugin guard --version 1.5.0
    python3 scripts/sync_marketplace_versions.py --check-pins
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import math
import os
import re
import stat
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, NoReturn

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKETPLACE = REPO_ROOT / ".claude-plugin" / "marketplace.json"

EXIT_UNCHANGED = 0
EXIT_ERROR = 2
EXIT_CHANGED = 3

# Pins are resolved only from the repository an entry installs from, so the
# URL must name one GitHub repository exactly: https, no trailing text.
_SOURCE_URL_RE = re.compile(
    r"https://github\.com/"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?"
)
# Marketplace versions are stable X.Y.Z releases with v-prefixed Git tags.
# No leading zeros (semver 2.0.0, rule 2), so each version has one spelling
# and the numeric order matches the tag. Nine digits per part keeps int() cheap.
_VERSION_PART = r"(?:0|[1-9][0-9]{0,8})"
_VERSION_RE = re.compile(rf"{_VERSION_PART}\.{_VERSION_PART}\.{_VERSION_PART}")
# Claude Code accepts only a lowercase 40-hex commit SHA.
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Marketplace and plugin names: ASCII letters, digits, ".", "_" and "-",
# starting with a letter or digit. A marketplace name also may not hold "..".
# https://code.claude.com/docs/en/plugins/marketplace-reference#top-level-fields
# https://code.claude.com/docs/en/plugins/marketplace-reference#plugin-entries
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# The manifest is about four levels deep. How deep json.loads can go depends
# on the Python build, and the indented write grows with the square of the
# depth, so cap it here instead.
_MAX_DEPTH = 32
_VERSION_RULE = "X.Y.Z with no leading zeros and at most nine digits per part"
USER_AGENT = "tracinehq-marketplace-sync/1.0"


class SyncError(RuntimeError):
    """Operator-visible failure. Printed; non-zero exit."""


def _source_repo(plugin: dict[str, Any]) -> str:
    """Return ``owner/repo`` from the entry's source.url, or raise SyncError.

    A ``homepage``, when set, must name the same repository (case-insensitive).
    """
    name = plugin.get("name")
    source = plugin.get("source")
    if not isinstance(source, dict) or source.get("source") != "url":
        raise SyncError(f"{name}: source must be an object with source 'url'")
    url = source.get("url")
    m = _SOURCE_URL_RE.fullmatch(url) if isinstance(url, str) else None
    if m is None or m.group("repo") in {".", ".."}:
        raise SyncError(f"{name}: source.url must be https://github.com/OWNER/REPO, got {url!r}")
    owner_repo = f"{m.group('owner')}/{m.group('repo')}"
    # A homepage that names another repository would hide which one installs.
    if "homepage" in plugin:
        homepage = plugin["homepage"]
        h = _SOURCE_URL_RE.fullmatch(homepage) if isinstance(homepage, str) else None
        if h is None or f"{h.group('owner')}/{h.group('repo')}".lower() != owner_repo.lower():
            raise SyncError(
                f"{name}: homepage must be https://github.com/{owner_repo}, "
                f"the repository source.url installs, got {homepage!r}"
            )
    return owner_repo


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # JSON parsers keep the last duplicate, while a reviewer reads the first.
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise SyncError(f"marketplace.json: duplicate key {key!r}")
        obj[key] = value
    return obj


def _reject_constant(token: str) -> NoReturn:
    raise SyncError(f"marketplace.json: {token} is not valid JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise SyncError(f"marketplace.json: number {text[:40]} is out of range")
    return value


def _check_depth(manifest: Any) -> None:
    """Raise SyncError when arrays and objects nest deeper than _MAX_DEPTH."""
    stack: list[tuple[Any, int]] = [(manifest, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            children: Any = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth > _MAX_DEPTH:
            raise SyncError(f"marketplace.json is nested deeper than {_MAX_DEPTH} levels")
        stack.extend((child, depth + 1) for child in children)


def _encode_manifest(manifest: Any) -> bytes:
    """Serialize the manifest as strict UTF-8 JSON, or raise SyncError."""
    try:
        text = json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        return text.encode("utf-8")
    except (ValueError, RecursionError) as e:
        raise SyncError(f"marketplace.json cannot be written as UTF-8 JSON: {e}") from e


def _load_manifest() -> Any:
    """Read the manifest as strict JSON that this script can also write back."""
    if not MARKETPLACE.exists():
        raise SyncError(f"marketplace manifest not found at {MARKETPLACE}")
    try:
        raw_text = MARKETPLACE.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise SyncError(f"marketplace.json is not valid UTF-8: {e}") from e
    try:
        manifest = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError) as e:
        raise SyncError(f"marketplace.json is not valid JSON: {e}") from e
    _check_depth(manifest)
    # A lone surrogate escape parses but cannot be encoded, so a later write
    # would fail. Refuse it here, where --check-pins sees it too.
    _encode_manifest(manifest)
    return manifest


def _validate_manifest(manifest: Any) -> list[dict[str, Any]]:
    """Refuse a manifest that breaks the schema rules below or that this script cannot sync.

    Follows the marketplace reference (read 2026-12-08):
    https://code.claude.com/docs/en/plugins/marketplace-reference
    ``name``, ``owner`` and ``plugins`` are required, ``owner.name`` is
    required, and each entry needs a valid, unique ``name`` and a ``source``.
    Reserved marketplace names are left to ``claude plugin validate``: that
    list is long, partly pattern-based and grows between Claude Code releases.
    Three rules are this catalog's own. Claude Code only warns on an empty
    plugin list. It accepts other source types, but the sync needs a ``url``
    source on https://github.com to resolve pins. A ``homepage``, when set,
    must name that same repository.
    """
    if not isinstance(manifest, dict):
        raise SyncError("marketplace.json: top level must be an object")
    name = manifest.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or ".." in name:
        raise SyncError(f"marketplace.json: invalid marketplace name {name!r}")
    owner = manifest.get("owner")
    if not isinstance(owner, dict) or not isinstance(owner.get("name"), str) or not owner["name"]:
        raise SyncError("marketplace.json: owner.name is required")
    plugins = manifest.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise SyncError("marketplace.json: 'plugins' must be a non-empty array")
    seen: set[str] = set()
    for i, plugin in enumerate(plugins):
        if not isinstance(plugin, dict):
            raise SyncError(f"marketplace.json: plugins[{i}] must be an object")
        plugin_name = plugin.get("name")
        if not isinstance(plugin_name, str) or not _NAME_RE.fullmatch(plugin_name):
            raise SyncError(f"marketplace.json: plugins[{i}] has invalid name {plugin_name!r}")
        if plugin_name in seen:
            raise SyncError(f"marketplace.json: duplicate plugin name {plugin_name!r}")
        seen.add(plugin_name)
        _source_repo(plugin)
    return plugins


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` so readers see the old bytes or the new ones, never a partial file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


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
        raise SyncError(f"{owner_repo}: latest release tag {tag!r} is not v{_VERSION_RULE}")
    return tag


def _resolve_tag_commit(owner_repo: str, tag: str, *, token: str | None) -> str:
    """Follow GitHub's tag ref and annotated tag objects to a commit SHA."""
    if not tag.startswith("v") or not _VERSION_RE.fullmatch(tag[1:]):
        raise SyncError(f"{owner_repo}: release tag {tag!r} is not v{_VERSION_RULE}")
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
            raise SyncError(f"{name}: version must be {_VERSION_RULE}")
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
    """Drive the sync. Returns EXIT_UNCHANGED, or EXIT_CHANGED if changes were written
    (or would be, with ``dry_run``)."""
    manifest = _load_manifest()
    plugins = _validate_manifest(manifest)
    if check_pins:
        _check_pins(plugins)
        print("marketplace pins valid")
        return EXIT_UNCHANGED
    if (plugin_name is None) != (version is None):
        raise SyncError("--plugin and --version must be given together")
    if version is not None and not _VERSION_RE.fullmatch(version):
        raise SyncError(f"invalid version {version!r}: expected {_VERSION_RULE}")
    if (
        plugin_name is not None
        and sum(p.get("name") == plugin_name for p in plugins if isinstance(p, dict)) != 1
    ):
        raise SyncError(f"expected one marketplace entry for {plugin_name!r}")

    token = os.environ.get("GITHUB_TOKEN") or None
    changed = False
    for plugin in plugins:
        name = plugin["name"]
        if plugin_name is not None and name != plugin_name:
            continue
        owner_repo = _source_repo(plugin)
        current = plugin.get("version")
        # The pin decides what users install, so a dispatch for an older tag
        # (a backport, a replayed event) would downgrade everyone. A current
        # version that is not X.Y.Z cannot be compared, so refuse it too.
        if version is not None:
            if not isinstance(current, str) or not _VERSION_RE.fullmatch(current):
                raise SyncError(
                    f"{name}: current version {current!r} is not {_VERSION_RULE}, "
                    "so the downgrade check cannot run"
                )
            if _version_key(version) < _version_key(current):
                raise SyncError(
                    f"{name}: refusing to move the pin back from {current} to {version}"
                )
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
        source = plugin["source"]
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
        return EXIT_UNCHANGED

    # Encode before touching the file, then swap it in whole.
    data = _encode_manifest(manifest)
    if dry_run:
        print("--dry-run: not writing")
        return EXIT_CHANGED

    _write_atomic(MARKETPLACE, data)
    print(f"wrote {MARKETPLACE}")
    return EXIT_CHANGED


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=f"Report drift without writing; exit {EXIT_CHANGED} if drift exists.",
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
        return EXIT_ERROR
    except Exception as e:
        # Any other failure is still an error, never "changed".
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())

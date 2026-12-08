"""Offline tests for release lookup, tag peeling, and atomic manifest edits."""

import http.client
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_marketplace_versions as syncer

SHA_OLD = "a" * 40
SHA_NEW = "b" * 40
TAG_OBJECT_SHA = "c" * 40


def plugin(name, version="1.0.0"):
    return {
        "name": name,
        "version": version,
        "source": {
            "source": "url",
            "url": f"https://github.com/TracineHQ/{name}.git",
            "ref": f"v{version}",
            "sha": SHA_OLD,
        },
    }


def manifest_text(*plugins, metadata="{}"):
    """Return manifest JSON text; ``metadata`` is raw JSON so tests can plant odd tokens."""
    doc = {
        "name": "tracine",
        "owner": {"name": "TracineHQ"},
        "metadata": "__METADATA__",
        "plugins": list(plugins),
    }
    return json.dumps(doc, indent=2).replace('"__METADATA__"', metadata) + "\n"


def fake_github(url, **_kwargs):
    if url.endswith("/releases/latest"):
        return {"tag_name": "v2.0.0"}
    return {"object": {"type": "commit", "sha": SHA_NEW}}


class SyncTests(unittest.TestCase):
    def test_annotated_tag_is_peeled_to_commit(self):
        with patch.object(
            syncer,
            "_github_json",
            side_effect=[
                {"object": {"type": "tag", "sha": TAG_OBJECT_SHA}},
                {"object": {"type": "commit", "sha": SHA_NEW}},
            ],
        ) as get:
            self.assertEqual(
                syncer._resolve_tag_commit("TracineHQ/guard", "v2.0.0", token="DEMO_ONLY_VALUE"),
                SHA_NEW,
            )
        self.assertIn("/git/ref/tags/v2.0.0", get.call_args_list[0].args[0])
        self.assertIn(f"/git/tags/{TAG_OBJECT_SHA}", get.call_args_list[1].args[0])

    def test_latest_release_changes_version_ref_and_sha_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            path.write_text(manifest_text(plugin("guard")))
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(
                    syncer,
                    "_github_json",
                    side_effect=[
                        {"tag_name": "v2.0.0"},
                        {"object": {"type": "commit", "sha": SHA_NEW}},
                    ],
                ),
            ):
                self.assertEqual(syncer.sync(dry_run=False), syncer.EXIT_CHANGED)
            entry = json.loads(path.read_text())["plugins"][0]
            self.assertEqual(entry["version"], "2.0.0")
            self.assertEqual(entry["source"]["ref"], "v2.0.0")
            self.assertEqual(entry["source"]["sha"], SHA_NEW)

    def test_unresolved_tag_leaves_all_plugins_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            original = manifest_text(plugin("guard"), plugin("convo"))
            path.write_text(original)
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(
                    syncer,
                    "_github_json",
                    side_effect=[
                        {"tag_name": "v2.0.0"},
                        {"object": {"type": "commit", "sha": SHA_NEW}},
                        {"tag_name": "v2.0.0"},
                        {"object": {"type": "tree", "sha": TAG_OBJECT_SHA}},
                    ],
                ),
                self.assertRaisesRegex(syncer.SyncError, "cannot resolve"),
            ):
                syncer.sync(dry_run=False)
            self.assertEqual(path.read_text(), original)

    def test_dispatch_repairs_pin_even_when_version_is_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            path.write_text(manifest_text(plugin("guard")))
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(
                    syncer,
                    "_github_json",
                    return_value={"object": {"type": "commit", "sha": SHA_NEW}},
                ),
            ):
                self.assertEqual(
                    syncer.sync(dry_run=False, plugin_name="guard", version="1.0.0"),
                    syncer.EXIT_CHANGED,
                )
            self.assertEqual(json.loads(path.read_text())["plugins"][0]["source"]["sha"], SHA_NEW)

    def test_offline_pin_check_rejects_missing_sha(self):
        entry = plugin("guard")
        del entry["source"]["sha"]
        with self.assertRaisesRegex(syncer.SyncError, "40-hex"):
            syncer._check_pins([entry])

    def test_resolution_failure_exits_nonzero_with_message(self):
        with (
            patch.object(
                sys,
                "argv",
                ["sync_marketplace_versions.py", "--plugin", "guard", "--version", "2.0.0"],
            ),
            patch.object(
                syncer,
                "sync",
                side_effect=syncer.SyncError("cannot resolve v2.0.0 to a commit SHA"),
            ),
        ):
            self.assertEqual(syncer.main(), 2)

    def test_dropped_connection_while_reading_is_a_sync_error(self):
        # Exit 1 means "manifest changed" to the workflows, so a crash must not exit 1.
        for exc in (TimeoutError("read timed out"), http.client.RemoteDisconnected("closed")):
            with (
                patch.object(syncer.urllib.request, "urlopen", side_effect=exc),
                self.assertRaisesRegex(syncer.SyncError, "Network error"),
            ):
                syncer._github_json("https://api.github.com/x", token=None)

    def test_dispatch_refuses_to_move_a_pin_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            original = manifest_text(plugin("guard", "1.5.0"))
            path.write_text(original)
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(syncer, "_github_json") as get,
                self.assertRaisesRegex(syncer.SyncError, "back from 1.5.0 to 1.4.1"),
            ):
                syncer.sync(dry_run=False, plugin_name="guard", version="1.4.1")
            get.assert_not_called()
            self.assertEqual(path.read_text(), original)

    def test_offline_pin_check_rejects_uppercase_sha(self):
        entry = plugin("guard")
        entry["source"]["sha"] = "A" * 40
        with self.assertRaisesRegex(syncer.SyncError, "40-hex"):
            syncer._check_pins([entry])


class ManifestSafetyTests(unittest.TestCase):
    """Bad input must exit as an error and leave marketplace.json byte-identical."""

    def run_sync(self, data, **kwargs):
        """Run sync on raw manifest bytes; return (rc or SyncError, kept, files, urls)."""
        if isinstance(data, str):
            data = data.encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            path.write_bytes(data)
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(syncer, "_github_json", side_effect=fake_github) as get,
            ):
                try:
                    outcome = syncer.sync(**{"dry_run": False, **kwargs})
                except syncer.SyncError as e:
                    outcome = e
            kept = path.read_bytes() == data
            files = sorted(os.listdir(tmp))
        return outcome, kept, files, [c.args[0] for c in get.call_args_list]

    def assert_refused(self, data, pattern, **kwargs):
        outcome, kept, files, urls = self.run_sync(data, **kwargs)
        self.assertIsInstance(outcome, syncer.SyncError)
        self.assertRegex(str(outcome), pattern)
        self.assertTrue(kept, "marketplace.json changed")
        self.assertEqual(files, ["marketplace.json"])
        return urls

    def test_exit_codes_for_changed_and_unchanged_stay_clear_of_crash_codes(self):
        # Python exits 1 on an uncaught exception and argparse exits 2.
        self.assertNotIn(syncer.EXIT_CHANGED, (1, 2))
        self.assertEqual(syncer.EXIT_UNCHANGED, 0)
        self.assertEqual(syncer.EXIT_ERROR, 2)

    def test_unexpected_exception_exits_as_error(self):
        with (
            patch.object(sys, "argv", ["sync_marketplace_versions.py"]),
            patch.object(syncer, "sync", side_effect=ValueError("boom")),
        ):
            self.assertEqual(syncer.main(), syncer.EXIT_ERROR)

    def test_dry_run_reports_drift_without_writing(self):
        outcome, kept, files, _ = self.run_sync(manifest_text(plugin("guard")), dry_run=True)
        self.assertEqual(outcome, syncer.EXIT_CHANGED)
        self.assertTrue(kept)
        self.assertEqual(files, ["marketplace.json"])

    def test_unencodable_text_is_refused_before_any_write(self):
        # A lone surrogate escape parses but cannot be written as UTF-8. The
        # write used to truncate marketplace.json to 0 bytes first.
        text = manifest_text(plugin("guard"), metadata='{"description": "\\ud800"}')
        for kwargs in ({}, {"plugin_name": "guard", "version": "2.0.0"}, {"check_pins": True}):
            with self.subTest(**kwargs):
                self.assertEqual(self.assert_refused(text, "UTF-8", **kwargs), [])

    def test_failed_write_keeps_old_manifest_and_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            original = manifest_text(plugin("guard"))
            path.write_text(original)
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(syncer, "_github_json", side_effect=fake_github),
                patch.object(syncer.os, "fsync", side_effect=OSError("disk full")),
                self.assertRaisesRegex(OSError, "disk full"),
            ):
                syncer.sync(dry_run=False)
            self.assertEqual(path.read_text(), original)
            self.assertEqual(os.listdir(tmp), ["marketplace.json"])

    def test_write_keeps_file_mode_and_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            path.write_text(manifest_text(plugin("guard")))
            path.chmod(0o644)
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(syncer, "_github_json", side_effect=fake_github),
            ):
                self.assertEqual(syncer.sync(dry_run=False), syncer.EXIT_CHANGED)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(os.listdir(tmp), ["marketplace.json"])
            self.assertEqual(json.loads(path.read_text())["plugins"][0]["version"], "2.0.0")

    def test_unreadable_manifest_is_a_sync_error(self):
        bad_utf8 = manifest_text(plugin("guard"), metadata='{"d": "__B__"}').encode()
        data = bad_utf8.replace(b"__B__", b"\xff\xfe")
        self.assertEqual(self.assert_refused(data, "UTF-8"), [])

    def test_parser_recursion_error_is_a_sync_error(self):
        # Whether json.loads runs out of stack on deep input depends on the
        # Python build, so fake the failure instead of relying on one.
        with patch.object(syncer.json, "loads", side_effect=RecursionError("too deep")):
            urls = self.assert_refused(manifest_text(plugin("guard")), "not valid JSON")
        self.assertEqual(urls, [])

    def test_deep_nesting_is_refused_before_any_write(self):
        # Some Python builds parse 100000 levels, and the indented write then
        # grows with the square of the depth.
        text = manifest_text(plugin("guard"), metadata="[" * 100 + "]" * 100)
        for kwargs in ({}, {"plugin_name": "guard", "version": "2.0.0"}, {"check_pins": True}):
            with self.subTest(**kwargs):
                self.assertEqual(self.assert_refused(text, "deeper than 32 levels", **kwargs), [])

    def test_nesting_at_the_depth_limit_is_accepted(self):
        # The top-level object is level 1, so metadata adds 31 more.
        at_limit = manifest_text(plugin("guard"), metadata="[" * 31 + "]" * 31)
        self.assertEqual(self.run_sync(at_limit, check_pins=True)[0], syncer.EXIT_UNCHANGED)
        over = manifest_text(plugin("guard"), metadata="[" * 32 + "]" * 32)
        self.assert_refused(over, "deeper than 32 levels", check_pins=True)

    def test_overlong_dispatched_version_is_refused(self):
        for version in ("1.6." + "9" * 5000, "1000000000.0.0"):
            with self.subTest(version=version[:20]):
                urls = self.assert_refused(
                    manifest_text(plugin("guard", "1.5.0")),
                    "invalid version .*at most nine digits per part",
                    plugin_name="guard",
                    version=version,
                )
                self.assertEqual(urls, [])

    def test_non_finite_numbers_are_refused(self):
        # 1e400 used to be written back as the bare token Infinity, which is not JSON.
        for token in ("1e400", "-1e400", "NaN", "Infinity", "-Infinity"):
            text = manifest_text(plugin("guard"), metadata=f'{{"n": {token}}}')
            for kwargs in ({}, {"check_pins": True}):
                with self.subTest(token=token, **kwargs):
                    self.assert_refused(text, "not valid JSON|out of range", **kwargs)

    def test_encoder_never_emits_non_finite_numbers(self):
        with self.assertRaisesRegex(syncer.SyncError, "cannot be written"):
            syncer._encode_manifest({"n": float("inf")})

    def test_manifests_claude_code_rejects_are_refused(self):
        guard = plugin("guard")
        nameless = plugin("guard")
        del nameless["name"]
        cases = {
            "duplicate plugin": (manifest_text(guard, plugin("guard")), "duplicate plugin name"),
            "missing name": (manifest_text(nameless), "invalid name"),
            "empty plugins": (manifest_text(), "non-empty"),
            "duplicate key": (
                manifest_text(guard).replace(
                    '"name": "guard",', '"name": "guard",\n      "version": "9.9.9",', 1
                ),
                "duplicate key",
            ),
            "missing owner": (json.dumps({"name": "tracine", "plugins": [guard]}), "owner.name"),
            "bad marketplace name": (
                json.dumps({"name": "a..b", "owner": {"name": "x"}, "plugins": [guard]}),
                "marketplace name",
            ),
        }
        for bad in ("../guard", "..", "my guard", "guard@x", "guard:x", "-guard"):
            entry = plugin("guard")
            entry["name"] = bad
            cases[f"name {bad!r}"] = (manifest_text(entry), "invalid name")
        for bad in ("gu\u00e4rd", "guard\nx", "guard\u202e"):
            entry = plugin("guard")
            entry["name"] = bad
            cases[f"name {bad!r}"] = (manifest_text(entry), "invalid name")
        for label, (text, pattern) in cases.items():
            for kwargs in ({"check_pins": True}, {}):
                with self.subTest(label, **kwargs):
                    self.assertEqual(self.assert_refused(text, pattern, **kwargs), [])

    def test_dispatch_refuses_leading_zeros_and_uncomparable_current_version(self):
        urls = self.assert_refused(
            manifest_text(plugin("guard", "1.5.0")),
            "invalid version",
            plugin_name="guard",
            version="1.5.00",
        )
        current = plugin("guard", "1.5.0")
        current["version"] = "1.5.0-rc1"
        current["source"]["ref"] = "v1.5.0-rc1"
        urls += self.assert_refused(
            manifest_text(current), "cannot run", plugin_name="guard", version="1.4.1"
        )
        self.assertEqual(urls, [])

    def test_latest_release_tag_with_leading_zeros_is_refused(self):
        with (
            patch.object(syncer, "_github_json", return_value={"tag_name": "v1.5.00"}),
            self.assertRaisesRegex(syncer.SyncError, "is not vX.Y.Z with no leading zeros"),
        ):
            syncer._fetch_latest_release_tag("TracineHQ/guard", token=None)

    def test_pins_resolve_only_from_a_github_source_url(self):
        # A non-matching source.url used to fall back to the homepage repo, so the
        # pinned SHA could come from a different repo than the one installed.
        for url in (
            "https://gitlab.com/someone/guard.git",
            "https://github.com/TracineHQ/gu\u0430rd.git",
            "https://github.com/../..",
            "http://github.com/TracineHQ/guard.git",
            "https://github.com/TracineHQ/guard.git\n",
            "https://github.com/TracineHQ/guard/tree/main",
        ):
            entry = plugin("guard")
            entry["homepage"] = "https://github.com/TracineHQ/guard"
            entry["source"]["url"] = url
            for kwargs in ({}, {"check_pins": True}, {"plugin_name": "guard", "version": "2.0.0"}):
                with self.subTest(url=url, **kwargs):
                    urls = self.assert_refused(manifest_text(entry), "source.url", **kwargs)
                    self.assertEqual(urls, [])

    def test_source_url_names_the_repo_queried(self):
        # GitHub names are case-insensitive, and either URL may end in .git.
        entry = plugin("guard")
        entry["homepage"] = "https://github.com/tracinehq/GUARD.git"
        entry["source"]["url"] = "https://github.com/TracineHQ/guard"
        outcome, _, _, urls = self.run_sync(manifest_text(entry))
        self.assertEqual(outcome, syncer.EXIT_CHANGED)
        self.assertTrue(urls)
        for url in urls:
            self.assertTrue(url.startswith("https://api.github.com/repos/TracineHQ/guard/"), url)

    def test_homepage_must_name_the_installed_repo(self):
        # The entry used to show one repository as its homepage while it
        # installed, and took its pins, from another owner's repository.
        for homepage in (
            "https://github.com/TracineHQ/guard",
            "https://github.com/TracineHQ/guard-docs",
            "https://tracine.dev/guard",
            None,
        ):
            entry = plugin("guard")
            entry["source"]["url"] = "https://github.com/someone/guard.git"
            entry["homepage"] = homepage
            for kwargs in ({}, {"check_pins": True}, {"plugin_name": "guard", "version": "2.0.0"}):
                with self.subTest(homepage=homepage, **kwargs):
                    urls = self.assert_refused(manifest_text(entry), "homepage must be", **kwargs)
                    self.assertEqual(urls, [])


if __name__ == "__main__":
    unittest.main()

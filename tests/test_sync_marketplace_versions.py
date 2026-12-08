"""Offline tests for release lookup, tag peeling, and atomic manifest edits."""

import http.client
import json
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
            path.write_text(json.dumps({"plugins": [plugin("guard")]}) + "\n")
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
                self.assertEqual(syncer.sync(dry_run=False), 1)
            entry = json.loads(path.read_text())["plugins"][0]
            self.assertEqual(entry["version"], "2.0.0")
            self.assertEqual(entry["source"]["ref"], "v2.0.0")
            self.assertEqual(entry["source"]["sha"], SHA_NEW)

    def test_unresolved_tag_leaves_all_plugins_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "marketplace.json"
            original = json.dumps({"plugins": [plugin("guard"), plugin("convo")]}) + "\n"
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
            path.write_text(json.dumps({"plugins": [plugin("guard")]}) + "\n")
            with (
                patch.object(syncer, "MARKETPLACE", path),
                patch.object(
                    syncer,
                    "_github_json",
                    return_value={"object": {"type": "commit", "sha": SHA_NEW}},
                ),
            ):
                self.assertEqual(
                    syncer.sync(dry_run=False, plugin_name="guard", version="1.0.0"), 1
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
            original = json.dumps({"plugins": [plugin("guard", "1.5.0")]}) + "\n"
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


if __name__ == "__main__":
    unittest.main()

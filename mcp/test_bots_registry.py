"""Tests for the canonical BOTS_JSON registry (bots_registry.py).

Every historical consumer shape must normalize to the one documented
schema, and the canonical shape must round-trip. Run:
  python3 -m unittest discover -s mcp -p 'test_bots_registry.py'
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bots_registry as br


class NormalizeShapes(unittest.TestCase):
    def test_canonical_round_trip(self):
        bots = br.normalize_bots({"example-bot": {
            "display_name": "Example Bot", "username": "examplebot",
            "shim_port": 8791, "shim_url": "http://127.0.0.1:8791",
            "token_file": "./tokens/example-bot/token.env",
            "token_source": "env"}})
        entry = bots["example-bot"]
        self.assertEqual(entry["display_name"], "Example Bot")
        self.assertEqual(entry["username"], "examplebot")
        self.assertEqual(entry["shim_port"], 8791)
        self.assertEqual(entry["shim_url"], "http://127.0.0.1:8791")
        self.assertEqual(entry["token_file"],
                         "./tokens/example-bot/token.env")
        self.assertEqual(entry["token_source"], "env")
        # Legacy aliases ride along for old consumers.
        self.assertEqual(entry["name"], "Example Bot")
        self.assertEqual(entry["port"], 8791)

    def test_mcp_shape_derives_shim_url(self):
        bots = br.normalize_bots(
            {"a": {"display_name": "A", "shim_port": 9001}})
        self.assertEqual(bots["a"]["shim_url"], "http://127.0.0.1:9001")

    def test_daemon_shape_derives_shim_port(self):
        bots = br.normalize_bots({"a": {
            "display_name": "A", "shim_url": "http://127.0.0.1:9002/v1",
            "username": "@ExampleBot"}})
        self.assertEqual(bots["a"]["shim_port"], 9002)
        self.assertEqual(bots["a"]["port"], 9002)
        self.assertEqual(bots["a"]["username"], "ExampleBot")

    def test_approval_watchdog_shape(self):
        bots = br.normalize_bots({"a": {"port": 9003, "name": "A Bot"}})
        self.assertEqual(bots["a"]["shim_port"], 9003)
        self.assertEqual(bots["a"]["display_name"], "A Bot")
        self.assertEqual(bots["a"]["name"], "A Bot")
        self.assertEqual(bots["a"]["port"], 9003)

    def test_intake_watchdog_bare_list(self):
        bots = br.normalize_bots(["a", "b"])
        self.assertEqual(list(bots), ["a", "b"])
        self.assertEqual(bots["a"]["display_name"], "a")
        self.assertNotIn("shim_port", bots["a"])

    def test_miniapp_wrapper(self):
        bots = br.normalize_bots(
            {"bots": {"a": {"display_name": "A"}}, "_comment": "x"})
        self.assertEqual(list(bots), ["a"])
        self.assertEqual(bots["a"]["display_name"], "A")

    def test_bot_slugged_bots_is_not_a_wrapper(self):
        bots = br.normalize_bots(
            {"bots": {"display_name": "Bots"}, "a": {}})
        self.assertEqual(sorted(bots), ["a", "bots"])

    def test_string_shorthand_and_list_of_entries(self):
        self.assertEqual(
            br.normalize_bots({"a": "A Bot"})["a"]["display_name"], "A Bot")
        bots = br.normalize_bots(
            [{"slug": "a", "shim_port": 9004}, {"id": "b"}, {"nope": 1}])
        self.assertEqual(list(bots), ["a", "b"])
        self.assertEqual(bots["a"]["shim_port"], 9004)
        self.assertNotIn("slug", bots["a"])

    def test_comment_keys_are_not_bots(self):
        bots = br.normalize_bots(
            {"_comment": "docs", "a": {"shim_port": 9005}})
        self.assertEqual(list(bots), ["a"])

    def test_port_coercion_and_rejection(self):
        bots = br.normalize_bots({
            "str": {"shim_port": "9006"},
            "bool": {"shim_port": True},
            "junk": {"shim_port": "soon"},
            "range": {"shim_port": 70000},
        })
        self.assertEqual(bots["str"]["shim_port"], 9006)
        for slug in ("bool", "junk", "range"):
            self.assertNotIn("shim_port", bots[slug])
            self.assertNotIn("port", bots[slug])

    def test_unknown_fields_preserved_bad_token_source_defaults(self):
        bots = br.normalize_bots(
            {"a": {"future_field": 1, "token_source": "carrier-pigeon"},
             "b": {}})
        self.assertEqual(bots["a"]["future_field"], 1)
        self.assertEqual(bots["a"]["token_source"], "env")
        self.assertEqual(bots["b"]["token_source"], "env")

    def test_unusable_input_is_empty(self):
        for data in (None, 42, "nope", {}, [], {"_comment": "only"}):
            self.assertEqual(br.normalize_bots(data), {})


class LoadBots(unittest.TestCase):
    def test_inline_wins_over_file(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as fh:
            json.dump({"from-file": {"shim_port": 9007}}, fh)
            path = fh.name
        try:
            bots = br.load_bots(env={
                "BOTS_JSON": '{"from-env": {"port": 9008}}',
                "BOTS_JSON_FILE": path})
            self.assertEqual(list(bots), ["from-env"])
            self.assertEqual(bots["from-env"]["shim_port"], 9008)
        finally:
            os.unlink(path)

    def test_file_fallback_and_default(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as fh:
            json.dump({"_comment": "x",
                       "from-file": {"name": "File Bot", "port": 9009}}, fh)
            path = fh.name
        try:
            bots = br.load_bots(env={"BOTS_JSON_FILE": path})
            self.assertEqual(bots["from-file"]["display_name"], "File Bot")
        finally:
            os.unlink(path)
        self.assertEqual(br.load_bots(env={}), {})
        bots = br.load_bots(env={"BOTS_JSON": "not json"},
                            default=["fallback-bot"])
        self.assertEqual(list(bots), ["fallback-bot"])

    def test_example_file_is_canonical(self):
        here = os.path.dirname(os.path.abspath(__file__))
        bots = br.load_bots(
            env={"BOTS_JSON_FILE": os.path.join(here, "bots.example.json")})
        self.assertEqual(list(bots), ["example-bot"])
        entry = bots["example-bot"]
        for field in ("display_name", "username", "shim_port", "shim_url"):
            self.assertIn(field, entry)

    def test_single_quoted_bots_json_tolerated(self):
        # systemd EnvironmentFile keeps single quotes literally; a
        # shell-style BOTS_JSON='{...}' must not fall back silently.
        bots = br.load_bots(
            env={"BOTS_JSON": "'" + '{"alpha": {"username": "alphabot"}}' + "'"})
        self.assertEqual(list(bots), ["alpha"])


if __name__ == "__main__":
    unittest.main()

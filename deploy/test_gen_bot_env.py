import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gen_bot_env as g


def daemon_target(**extra):
    env = {"BOT_USERNAME": "botb", "OWNER_ID": "42",
           "MUSE_SHIM_URL": "http://127.0.0.1:8790/v1",
           "STATE_FILE": "/srv/b/state.json"}
    env.update(extra)
    return env


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for mod in g.MCP_MODULES:
            open(os.path.join(self.tmp, mod), "w").close()
        self.template = {
            "BOT_USERNAME": "canary", "OWNER_ID": "42",
            "MUSE_SHIM_URL": "http://127.0.0.1:8792/v1",
            "STATE_FILE": "/srv/canary/state.json",
            "MCP_DIR": self.tmp,
            "MINIAPP_BASE_URL": "https://miniapp.example.com/tg-app",
            "MUSE_IDLE_TIMEOUT": "0", "TG_STREAM_BUBBLES": "1",
            "BOTS_JSON": '{"bots": []}',
        }

    def test_shared_filled_identity_preserved(self):
        merged = g.merge("daemon", self.template, daemon_target(), {}, False)
        g.validate("daemon", merged)
        self.assertEqual(merged["BOT_USERNAME"], "botb")
        self.assertEqual(merged["MUSE_SHIM_URL"],
                         "http://127.0.0.1:8790/v1")
        self.assertEqual(merged["STATE_FILE"], "/srv/b/state.json")
        self.assertEqual(merged["MCP_DIR"], self.tmp)
        self.assertEqual(merged["TG_STREAM_BUBBLES"], "1")

    def test_native_stripped_unless_allowed(self):
        target = daemon_target(NATIVE_INTAKE="0", NATIVE_TARGET_BOT="x")
        merged = g.merge("daemon", self.template, target, {}, False)
        self.assertFalse([k for k in merged if k.startswith("NATIVE_")])
        kept = g.merge("daemon", self.template, target, {}, True)
        self.assertEqual(kept["NATIVE_INTAKE"], "0")

    def test_missing_identity_refused(self):
        target = daemon_target()
        del target["BOT_USERNAME"]
        with self.assertRaises(g.Refusal):
            g.merge("daemon", self.template, target, {}, False)

    def test_stray_template_key_refused(self):
        template = dict(self.template, MUSE_PROFILE_DIR="/srv/canary/p")
        with self.assertRaises(g.Refusal):
            g.merge("daemon", template, daemon_target(), {}, False)

    def test_override_identity_refused(self):
        with self.assertRaises(g.Refusal):
            g.merge("daemon", self.template, daemon_target(),
                    {"OWNER_ID": "7"}, False)

    def test_shim_prewarm_filled_port_preserved(self):
        template = {"MUSE_SHIM_PORT": "8792", "MUSE_PREWARM": "1",
                    "MUSE_IDLE_TIMEOUT": "0"}
        target = {"MUSE_SHIM_PORT": "8790",
                  "MUSE_PROFILE_DIR": "/srv/b/profile"}
        merged = g.merge("shim", template, target, {}, False)
        g.validate("shim", merged)
        self.assertEqual(merged["MUSE_SHIM_PORT"], "8790")
        self.assertEqual(merged["MUSE_PREWARM"], "1")


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for mod in g.MCP_MODULES:
            open(os.path.join(self.tmp, mod), "w").close()

    def base(self, **extra):
        env = daemon_target(MCP_DIR=self.tmp)
        env.update(extra)
        return env

    def test_missing_mcp_dir_refused(self):
        env = daemon_target()
        with self.assertRaises(g.Refusal):
            g.validate("daemon", env)

    def test_mcp_dir_without_modules_refused(self):
        empty = tempfile.mkdtemp()
        with self.assertRaises(g.Refusal):
            g.validate("daemon", self.base(MCP_DIR=empty))

    def test_http_miniapp_refused(self):
        with self.assertRaises(g.Refusal):
            g.validate("daemon",
                       self.base(MINIAPP_BASE_URL="http://x.example/tg"))

    def test_non_loopback_shim_refused(self):
        with self.assertRaises(g.Refusal):
            g.validate("daemon", self.base(
                MUSE_SHIM_URL="http://192.0.2.10:8790/v1"))

    def test_bad_bots_json_refused(self):
        with self.assertRaises(g.Refusal):
            g.validate("daemon", self.base(BOTS_JSON="{nope"))

    def test_bad_bool_and_numeric_refused(self):
        with self.assertRaises(g.Refusal):
            g.validate("daemon", self.base(TG_STREAM_BUBBLES="maybe"))
        with self.assertRaises(g.Refusal):
            g.validate("daemon", self.base(MUSE_IDLE_TIMEOUT="soon"))


class ParseRenderTest(unittest.TestCase):
    def test_duplicate_key_aborts(self):
        with self.assertRaises(g.Refusal):
            g.parse_env("A=1\nA=2\n", "x")

    def test_export_aborts(self):
        with self.assertRaises(g.Refusal):
            g.parse_env("export A=1\n", "x")

    def test_round_trip_with_special_chars(self):
        env = {"BOTS_JSON": '{"a": "b c"}', "PATH_LIKE": 'a"b\\c$d'}
        self.assertEqual(g.parse_env(g.render_env(env), "x"), env)

    def test_diff_keys_only(self):
        added, removed, changed = g.diff_keys(
            {"A": "1", "B": "2"}, {"A": "9", "C": "3"})
        self.assertEqual((added, removed, changed),
                         (["C"], ["B"], ["A"]))


class WriteTest(unittest.TestCase):
    def test_atomic_write_backup_and_mode(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "bot.env")
        with open(path, "w") as fh:
            fh.write('BOT_USERNAME="old"\n')
        backup = g.atomic_write(path, 'BOT_USERNAME="new"\n')
        self.assertTrue(os.path.exists(backup))
        self.assertEqual(open(path).read(), 'BOT_USERNAME="new"\n')
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_symlink_target_written_not_link(self):
        d = tempfile.mkdtemp()
        real = os.path.join(d, "real.env")
        link = os.path.join(d, "link.env")
        open(real, "w").write("A=1\n")
        os.symlink(real, link)
        g.atomic_write(link, "A=2\n")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(open(real).read(), "A=2\n")


if __name__ == "__main__":
    unittest.main()


class NormalizeTest(unittest.TestCase):
    def test_single_quoted_bots_json_normalized(self):
        tmp = tempfile.mkdtemp()
        for mod in g.MCP_MODULES:
            open(os.path.join(tmp, mod), "w").close()
        template = {"MCP_DIR": tmp, "BOTS_JSON": '\'{"bots": []}\''}
        merged = g.merge("daemon", template, daemon_target(), {}, False)
        g.validate("daemon", merged)
        self.assertEqual(merged["BOTS_JSON"], '{"bots": []}')

    def test_executable_path_preserved_if_present(self):
        template = {"MUSE_SHIM_PORT": "8792", "MUSE_PREWARM": "1",
                    "MUSE_EXECUTABLE_PATH": "/opt/chrome-a"}
        target = {"MUSE_SHIM_PORT": "8790",
                  "MUSE_PROFILE_DIR": "/srv/b/profile",
                  "MUSE_EXECUTABLE_PATH": "/opt/chrome-b"}
        merged = g.merge("shim", template, target, {}, False)
        self.assertEqual(merged["MUSE_EXECUTABLE_PATH"], "/opt/chrome-b")

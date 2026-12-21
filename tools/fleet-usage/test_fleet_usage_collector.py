#!/usr/bin/env python3
"""Collector parsing: fresh / stale / missing / malformed / mismatch.
Run: python3 -m unittest test_fleet_usage_collector (from this dir)."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fleet_usage_collector as collector


def payload(agent, fetched_at, pct=42):
    return {"agent": agent, "fetched_at": fetched_at,
            "muse": {"agent": agent, "weekly_used_pct": pct,
                     "weekly_resets": "2026-12-20T17:10:00-07:00",
                     "additional_used_pct": 10, "additional_left": "1.0B"}}


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, agent, data):
        (self.dir / f"{agent}.json").write_text(
            data if isinstance(data, str) else json.dumps(data))

    def test_fresh_stale_missing_malformed_mismatch(self):
        fresh = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (self.now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write("alpha", payload("alpha", fresh, 47))
        self.write("beta", payload("beta", old, 80))            # forced stale
        # gamma: missing entirely
        self.write("delta", "{not json")                        # malformed
        self.write("epsilon", payload("alpha", fresh, 47))      # wrong name
        agents = collector.collect(
            ["alpha", "beta", "gamma", "delta", "epsilon"], self.dir,
            now=self.now)["data"]["agents"]
        self.assertEqual(set(agents), {"alpha", "beta", "gamma", "delta", "epsilon"})
        self.assertEqual((agents["alpha"]["status"], agents["alpha"]["stale"],
                          agents["alpha"]["weekly_used_pct"]), ("ok", False, 47))
        self.assertEqual((agents["beta"]["status"], agents["beta"]["stale"]),
                         ("stale", True))
        self.assertEqual((agents["gamma"]["status"],
                          agents["gamma"]["weekly_used_pct"]), ("missing", None))
        self.assertEqual(agents["delta"]["status"], "error")
        self.assertEqual(agents["epsilon"]["status"], "error")
        self.assertIsNone(agents["epsilon"]["weekly_used_pct"])


if __name__ == "__main__":
    unittest.main()

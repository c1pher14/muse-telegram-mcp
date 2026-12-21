"""Round 3 parity drills: approve claim, visibility, phase, multipart,
chat cache validation/gzip."""
import gzip
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("OWNER_ID", "111111111")
import tg_miniapp as mini
import tg_stream as stream


class TestApproveClaim(unittest.TestCase):
    def setUp(self):
        mini._APPROVE_CLAIMS.clear()

    def test_concurrent_different_keys_one_claims(self):
        results = []
        def claim(k):
            results.append(mini._approve_claim("bot", 1, "approve_once", "sig", k)[0])
        ts = [threading.Thread(target=claim, args=(str(i),)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count("claimed"), 1)
        self.assertEqual(results.count("inflight"), 7)

    def test_replay_after_done(self):
        state, rec = mini._approve_claim("bot", 1, "deny", "sig2", "k1")
        self.assertEqual(state, "claimed")
        mini._approve_claim_finish(rec, 200, {"status": "ok"})
        state2, stored = mini._approve_claim("bot", 1, "deny", "sig2", "k2")
        self.assertEqual(state2, "replay")
        self.assertEqual(stored, (200, {"status": "ok"}))


class TestVisibilityPhase(unittest.TestCase):
    def test_visibility_window(self):
        stream.set_visibility("bot", 1, True)
        self.assertTrue(stream._is_visibly_watching("bot", 1))
        stream.set_visibility("bot", 1, False)
        self.assertFalse(stream._is_visibly_watching("bot", 1))
        self.assertFalse(stream._is_visibly_watching("bot", 999))

    def test_phase_transitions(self):
        rec = stream._register_stream("s-phase-test", "bot", 1)
        self.assertEqual(rec["phase"], "queued")
        stream._set_phase(rec, "thinking")
        stream._append_delta(rec, "hi")
        self.assertEqual(rec["phase"], "writing")
        stream._finish_stream(rec)
        self.assertEqual(rec["phase"], "done")


class TestMultipartCache(unittest.TestCase):
    def test_multipart_parse(self):
        raw = (b"--B\r\nContent-Disposition: form-data; name=\"token\"\r\n\r\nabc\r\n"
               b"--B\r\nContent-Disposition: form-data; name=\"file\"; "
               b"filename=\"a.txt\"\r\n\r\nhello\r\n--B--\r\n")
        fields = mini._parse_multipart(raw, "multipart/form-data; boundary=B")
        self.assertEqual(fields["token"][1], b"abc")
        self.assertEqual(fields["file"], ("a.txt", b"hello"))

    def test_chat_payload_validation(self):
        self.assertTrue(mini._chat_payload_valid(
            {"messages": [], "openedTarget": "t"}, ("bot", "t")))
        self.assertFalse(mini._chat_payload_valid(
            {"messages": [], "openedTarget": "other"}, ("bot", "t")))
        self.assertFalse(mini._chat_payload_valid({"error": "x"}, ("bot", "t")))

    def test_gzip_roundtrip_and_q0(self):
        body = b'{"messages":[' + b'"x",' * 500 + b'"y"]}'
        mini._REQ_HEADERS.set(((b"accept-encoding", b"gzip"),))
        out, headers = mini._gzip_if_accepted(body)
        self.assertIn((b"content-encoding", b"gzip"), headers)
        self.assertEqual(gzip.decompress(out), body)
        self.assertLess(len(out), len(body))
        mini._REQ_HEADERS.set(((b"accept-encoding", b"gzip;q=0"),))
        out2, headers2 = mini._gzip_if_accepted(body)
        self.assertNotIn((b"content-encoding", b"gzip"), headers2)
        self.assertEqual(out2, body)


if __name__ == "__main__":
    unittest.main()

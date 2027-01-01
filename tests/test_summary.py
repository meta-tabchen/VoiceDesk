"""Offline tests. No network access, project database, model or real credentials."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from scripts import check_summary as probe


def fixture(period="hourly"):
    items = [
        ("A", "纸鸢展改到周六上午。", None),
        ("B", "Nora will print twelve blue tickets.", "Nora"),
    ]
    if period == "daily":
        items += [
            ("D", "小岚负责清点八盏纸灯。", "小岚"),
            ("E", "The south gate will close at six.", None),
        ]
    return {"period": period, "points": [
        {"source_id": ref, "quote": text, "owner": owner} for ref, text, owner in items
    ]}


def envelope(result):
    return json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "OPENAI_API_KEY": "unit-test-only",
            "OPENAI_BASE_URL": "https://example.invalid/v1",
            "OPENAI_MODEL": "synthetic-model",
            "HTTPS_PROXY": "http://proxy.invalid",
            "OPENAI_EXTRA": "never-send-this",
        }, clear=True))
        self.tls = self.enterContext(patch.object(probe.http.client, "HTTPSConnection"))
        self.http = self.enterContext(patch.object(probe.http.client, "HTTPConnection"))
        self.conn = self.tls.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.side_effect = [envelope(fixture()), envelope(fixture("daily"))]

    def run_cli(self):
        output = io.StringIO()
        with patch("sys.argv", ["check_summary.py"]), redirect_stdout(output), redirect_stderr(output):
            status = probe.main()
        return status, output.getvalue()

    def test_two_scopes_and_safe_cli(self):
        status, text = self.run_cli()
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(text), {"ok": True, "hourly": True, "daily": True})
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertEqual(self.conn.close.call_count, 2)
        self.assertEqual(self.tls.call_args.args[0], "example.invalid")
        self.http.assert_not_called()
        for item, expected in zip(self.conn.request.call_args_list, ("ABC", "ABCDEF")):
            method, path, raw, headers = item.args
            self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
            self.assertEqual(headers["Authorization"], "Bearer unit-test-only")
            self.assertNotIn(b"unit-test-only", raw)
            self.assertNotIn(b"never-send-this", raw)
            body = json.loads(raw)
            self.assertEqual(body["model"], "synthetic-model")
            user = json.loads(body["messages"][1]["content"])
            self.assertEqual("".join(row["id"] for row in user["transcript"]), expected)

    def test_bad_endpoints_and_missing_credentials_fail_before_connection(self):
        for url in ("", "http://example.invalid", "http://127.0.0.1.example.invalid",
                    "https://user@example.invalid", "https://example.invalid/?key=secret",
                    "https://example.invalid/#secret", "https://[::1", "file:///tmp"):
            with self.subTest(url=url), self.assertRaises(probe.SummaryCheckError):
                probe.check(url, "test")
        del os.environ["OPENAI_API_KEY"]
        with self.assertRaises(probe.SummaryCheckError):
            probe.check("https://example.invalid", "test")
        self.tls.assert_not_called()
        self.http.assert_not_called()

    def test_loopback_and_version_path(self):
        self.assertEqual(probe._endpoint("http://localhost:1234"),
                         ("http", "127.0.0.1", 1234, "/v1/chat/completions"))
        self.assertEqual(probe._endpoint("http://[::1]:1234/v1/")[1], "::1")
        self.assertEqual(probe._endpoint("https://example.invalid/ai/v1/chat/completions")[3],
                         "/ai/v1/chat/completions")

    def test_rejects_unsupported_facts_and_missing_points(self):
        for change in ({"owner": "Nora"}, {"source_id": "B"}, {"source_id": "D"},
                       {"quote": "纸鸢展改到周日上午。"}, {"quote": "纸鸢展"}, {"extra": "text"}):
            bad = fixture()
            bad["points"][0].update(change)
            self.response.read.side_effect = [envelope(bad)]
            with self.subTest(change=change), self.assertRaises(probe.SummaryCheckError):
                probe.check("https://example.invalid", "test")
        for N in [0, 1, 2]:
            daily = fixture("daily")
            if N == 0:
                daily["points"].pop()
            elif N == 1:
                daily["points"].append(daily["points"][0])
            else:
                daily["points"][2]["owner"] = None
            self.response.read.side_effect = [envelope(fixture()), envelope(daily)]
            with self.assertRaisesRegex(probe.SummaryCheckError, "daily"):
                probe.check("https://example.invalid", "test")

    def test_no_redirect_or_echo(self):
        self.response.status = 307
        status, output = self.run_cli()
        self.assertEqual(status, 1)
        self.assertIn("307", output)
        self.conn.request.assert_called_once()
        self.response.read.assert_not_called()
        self.response.status = 200
        for failure in (b"private-body", ValueError("private-body unit-test-only"),
                        b"x" * (probe._LIMIT + 1)):
            self.response.read.side_effect = [failure]
            status, output = self.run_cli()
            self.assertEqual(status, 1)
            for secret in ("private-body", "unit-test-only", "example.invalid", "synthetic-model"):
                self.assertNotIn(secret, output)


if __name__ == "__main__":
    unittest.main()

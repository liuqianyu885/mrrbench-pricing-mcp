"""Guards that fail silently if removed: query length, result cap, daily quota.

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import datetime as dt
import io
from unittest.mock import patch
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pricing_mcp as m  # noqa: E402


def rpc(mod, method, args=None):
    handler = object.__new__(mod.H)
    handler.path = '/mcp'
    params = {'name': 'price_changes', 'arguments': args or {}} if method == 'tools/call' else {}
    payload = json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=params)).encode()
    handler.headers = {'Content-Length': str(len(payload)), 'X-Real-IP': '127.0.0.1'}
    handler.rfile = io.BytesIO(payload)
    result = []
    handler._send = lambda doc, code=200, headers=None: result.append((code, doc))
    handler.do_POST()
    (code, doc), = result
    assert code == 200 and doc['id'] == 1
    return doc

class ChangeAvailability(unittest.TestCase):
    def test_missing_or_invalid_feed_is_not_a_confirmed_empty_result(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'TOKEN', ''), \
                patch.object(m, 'USAGE', Path(tmp) / 'usage'), patch.object(m, '_cache', {}), \
                patch.object(m, 'CHANGES', Path(tmp) / 'changes'):
            feed = m.CHANGES
            for data in (None, 'broken', '{}'):
                if data is not None:
                    feed.write_text(data)
                with self.subTest(data=data):
                    self.assertEqual(rpc(m, 'tools/call').get('error', {}).get('code'), -32003)
            feed.write_bytes(b'')
            self.assertEqual(json.loads(rpc(m, 'tools/call')['result']['content'][0]['text'])['count'], 0)
            feed.write_text('{"confirmed":false}')
            result = rpc(m, 'tools/call')['result']['content'][0]['text']
            self.assertEqual(json.loads(result)['count'], 0)


    def test_validation_does_not_rewrite_price_payload(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'CHANGES', Path(tmp) / 'changes'), \
                patch.object(m, 'USAGE', Path(tmp) / 'usage'), patch.object(m, 'TOKEN', ''):
            event = {'confirmed': True, 'domain': 'demo.invalid', 'changed_on': '2025-01-01',
                     'from': '5', 'to': '5.0', 'kind': 'price', 'pct': 0}
            m.CHANGES.write_text(json.dumps(event))
            result = rpc(m, 'tools/call', {'since': '2024-01-01'})['result']['content'][0]['text']
            row, = json.loads(result)['changes']
            self.assertEqual((row['from_usd'], row['to_usd'], row['kind'], row['pct']), ('5', '5.0', 'price', 0))


class GuardTest(unittest.TestCase):
    def setUp(self):
        self._usage = m.USAGE
        self._quota_default = m.QUOTA
        m._quota.clear()

    def tearDown(self):
        m.USAGE = self._usage
        m.QUOTA = self._quota_default
        m._quota.clear()

    # 1) query length
    def test_short_query_rejected(self):
        for bad in ("", "   ", "a", "Z"):
            with self.assertRaises(ValueError):
                m.call("search_tools", {"query": bad})

    def test_two_char_query_works(self):
        out = m.call("search_tools", {"query": "demo", "limit": 50})
        self.assertTrue(out["results"])

    # 2) result cap
    def test_limit_is_capped(self):
        out = m.call("search_tools", {"query": "oo", "limit": 500})
        self.assertLessEqual(len(out["results"]), m.MAX_SEARCH)

    def test_schema_declares_caps(self):
        schema = next(s for s in m.SCHEMAS if s["name"] == "search_tools")
        props = schema["inputSchema"]["properties"]
        self.assertEqual(props["query"]["minLength"], 2)
        self.assertEqual(props["limit"]["maximum"], m.MAX_SEARCH)

    # 3) daily quota
    def test_quota_blocks_after_limit(self):
        m.USAGE = Path(tempfile.mkdtemp()) / "usage.jsonl"
        m.QUOTA = 2
        m._quota.clear()
        ip = "203.0.113.7"
        self.assertTrue(m.check_quota(ip)[0])
        self.assertTrue(m.check_quota(ip)[0])
        ok, left = m.check_quota(ip)
        self.assertFalse(ok)
        self.assertEqual(left, 0)

    def test_quota_counts_today_log(self):
        log = Path(tempfile.mkdtemp()) / "usage.jsonl"
        today = dt.date.today().isoformat()
        log.write_text("\n".join(json.dumps({"ts": f"{today}T09:0{i}:00", "tool": "get_pricing",
                                              "ip": "203.0.113.8"}) for i in range(2)) + "\n")
        m.USAGE = log
        m.QUOTA = 2
        m._quota.clear()
        self.assertFalse(m.check_quota("203.0.113.8")[0], "restart must not reset the daily counter")
        self.assertTrue(m.check_quota("203.0.113.9")[0])

    def test_yesterday_does_not_count(self):
        log = Path(tempfile.mkdtemp()) / "usage.jsonl"
        log.write_text(json.dumps({"ts": "2020-01-01T09:00:00", "tool": "get_pricing",
                                   "ip": "203.0.113.10"}) + "\n")
        m.USAGE = log
        m.QUOTA = 1
        m._quota.clear()
        self.assertTrue(m.check_quota("203.0.113.10")[0])


class DataRulesTest(unittest.TestCase):
    def test_annual_is_never_divided(self):
        out = m.call("stack_cost", {"domains": ["samplecrm.com"]})
        self.assertEqual(out["annual_usd_published"], 0, "annual-only plans must not enter the monthly sum")

    def test_unknown_domain_is_flagged(self):
        out = m.call("get_pricing", {"domain": "does-not-exist.example"})
        self.assertFalse(out["found"])
        self.assertEqual(out["plans"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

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
    def test_missing_pins_never_read_legacy_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'TOKEN', ''), \
                patch.object(m, 'USAGE', Path(tmp) / 'usage'), patch.dict(os.environ, {}, clear=True):
            gate = Path(tmp) / 'gate'
            changes = Path(tmp) / 'changes'
            event = {'domain': 'demo.invalid', 'changed_on': dt.date.today().isoformat(),
                     'from': 5, 'to': 10}
            gate.write_text(json.dumps({'strict_live': [event]}))
            changes.write_text(json.dumps(dict(event, confirmed=True, kind='price')))
            with (patch.object(m, 'PUBLISH_GATE', gate, create=True),
                  patch.object(m, 'CHANGES', changes, create=True),
                  patch.object(m, 'L2_FILE', Path(tmp) / 'l2', create=True)):
                self.assertEqual(rpc(m, 'tools/call').get('error', {}).get('code'), -32003)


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
    def test_one_time_stack(self):
        once = dict(plan="License", price=9.9, currency="USD", period="one-time", billing="annual")
        monthly = dict(plan="Team", price=49, currency="USD", period="month", billing="monthly")
        annual = dict(plan="Annual", price=99, currency="USD", period="year", billing="annual")
        data = {
            "once.test": {"plans": [dict(once, price=0), dict(once, price=49), once]},
            "mo.test": {"plans": [once, monthly]},
            "yr.test": {"plans": [annual, once]},
            "kind.test": {"plans": [dict(monthly, price_kind="once")]},
            "bad.test": {"plans": [dict(once, currency="EUR"), dict(once, price=True),
                                   dict(once, price=float("inf")), dict(once, currency=None)]},
        }
        with patch.object(m, "_load", return_value=data):
            result = m.call("stack_cost", {"domains": list(data) + ["unknown.test"]})
            self.assertEqual(result["no_price_on_record"], ["bad.test", "unknown.test"])
            self.assertEqual(result["monthly_usd"], 49)
            self.assertEqual(result["annual_usd_published"], 99)
            self.assertEqual(result["one_time_usd"], 58.9)
            self.assertEqual(result["billing_fields"]["one_time_usd"], "one_time")
            self.assertEqual(result["tools"][0], dict(domain="once.test", plan="License",
                                                       billing="one_time", one_time=9.9))
            self.assertEqual(m.call("get_pricing", {"domain": "once.test"})["plans"][1]["billing"], "one_time")

    def test_annual_is_never_divided(self):
        out = m.call("stack_cost", {"domains": ["samplecrm.com"]})
        self.assertEqual(out["annual_usd_published"], 0, "annual-only plans must not enter the monthly sum")

    def test_unknown_domain_is_flagged(self):
        out = m.call("get_pricing", {"domain": "does-not-exist.example"})
        self.assertFalse(out["found"])
        self.assertEqual(out["plans"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

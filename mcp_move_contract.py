"""Pinned, private same-build MCP change export. Keep identical in Pricing MCP."""
import hashlib
import json
import math
import os
import re
import stat
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

SCHEMA = 'mrrbench-formal-mcp-price-changes/v2'
MANIFEST = 'build_manifest.json'
CONFIG = ('MRR_MCP_CHANGE_BUILD', 'MRR_MCP_CHANGE_BUILD_SHA256',
          'MRR_MCP_CHANGE_EXPORT', 'MRR_MCP_CHANGE_EXPORT_SHA256')
LIVE_DAYS = 7  # Same as build.moves_admission.LIVE_WINDOW_DAYS.
MAX_BYTES = 4 << 20
ROWS = {'domain', 'date', 'from_usd', 'to_usd', 'plan', 'period', 'billing'}
PROPERTIES = {'domain': {'type': 'string'}, 'since': {'type': 'string', 'format': 'date'},
              'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}}


class ChangesUnavailable(Exception):
    """An unavailable projection is not evidence of zero changes."""


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def pin(value, length):
    return isinstance(value, str) and len(value) == length and bool(re.fullmatch('[0-9a-f]+', value))


def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('not a single regular file')
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('oversize')
    return raw


def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate member')
            result[key] = value
        return result

    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique)


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('expected YYYY-MM-DD')
    return date.fromisoformat(value)


def validate_projection(payload, today):
    if set(payload) != {'gate_cut', 'rows'} or not 0 <= (today - day(payload['gate_cut'])).days <= LIVE_DAYS:
        raise ValueError('invalid or inactive projection')
    rows = payload['rows']
    if not isinstance(rows, list):
        raise ValueError('invalid rows')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != ROWS:
            raise ValueError('invalid row shape')
        dom = row['domain']
        if not isinstance(dom, str) or len(dom) > 253 or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', dom):
            raise ValueError('invalid domain')
        if day(row['date']) > today:
            raise ValueError('future event')
        plan = row['plan']
        if (not isinstance(plan, str) or not plan.strip() or len(plan) > 200
                or row['period'] != 'month' or row['billing'] != 'monthly'):
            raise ValueError('unsupported terms')
        a, b = row['from_usd'], row['to_usd']
        if any(type(n) not in (int, float) or not math.isfinite(n) or n <= 0 for n in (a, b)) or a == b:
            raise ValueError('invalid price change')
        key = (dom, row['date'], a, b)
        if key in seen:
            raise ValueError('duplicate event')
        seen.add(key)
    return rows


def query(args):
    build_path, build_pin, feed_path, feed_pin = (os.environ.get(key, '') for key in CONFIG)
    today = datetime.now(UTC).date()
    try:
        manifest_path, export_path = Path(build_path), Path(feed_path)
        if (not manifest_path.is_absolute() or manifest_path.name != MANIFEST or not export_path.is_absolute()
                or not pin(build_pin, 64) or not pin(feed_pin, 64)):
            raise ValueError('missing or invalid private export selection')
        build_raw, raw = read(manifest_path), read(export_path)
        if digest(build_raw) != build_pin or digest(raw) != feed_pin:
            raise ValueError('wrong build or export')
        build = strict_json(build_raw)
        if not (pin(build['source_sha'], 40) and pin(build['baseline_source_commit'], 40)
                and pin(build['policy_sha256'], 64) and pin(build['search']['data_version'], 64)):
            raise ValueError('missing build provenance')
        payload = strict_json(raw)
        if payload.pop('schema') != SCHEMA or payload.pop('build_manifest_sha256') != build_pin:
            raise ValueError('wrong binding or schema')
        rows = validate_projection(payload, today)
    except (AttributeError, OSError, TypeError, ValueError, KeyError, OverflowError, RecursionError) as exc:
        raise ChangesUnavailable from exc
    if args.get('include_unverified') is True:
        raise ChangesUnavailable
    if args.keys() - PROPERTIES.keys() or not isinstance(args.get('domain', ''), str):
        raise ValueError('invalid price_changes argument')
    limit = args.get('limit', 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('invalid limit')
    since = args.get('since', (today - timedelta(days=90)).isoformat())
    day(since)
    dom = args.get('domain', '').strip().lower()
    changes = [row for row in rows if row['date'] >= since and (not dom or row['domain'] == dom)]
    changes.sort(key=lambda row: row['date'], reverse=True)
    return dict(count=len(changes), changes=changes[:limit], since=since, gate_cut=payload['gate_cut'],
                basis='Formal live monthly USD publication projection', build_manifest_sha256=build_pin)

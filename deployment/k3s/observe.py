"""One bounded, operator-invoked production observation batch; no scheduler."""
import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any


UP = 'up'
METRICS = {'application': 'probe_success', 'longhorn': 'longhorn_volume_robustness'}
SOURCE_LABELS = {'application': 'Production application readiness', 'longhorn': 'Longhorn volume robustness'}
APP_STATES: dict[float, str] = {0: 'unhealthy', 1: 'healthy'}
VOLUME_STATES: dict[float, str] = {0: 'unknown', 1: 'healthy', 2: 'unhealthy', 3: 'unhealthy'}
REGISTRY_STATES = {'healthy': 'ok', 'unhealthy': 'failed', 'unknown': 'unknown'}
FRESH_SECONDS = 120
MAX_REPLY = 2**20
SELECTOR = '{eh_environment="production"}'
PROBE_TOOL = 'hub_infrastructure_probe_record'
GET_TOOL = 'hub_infrastructure_get'


@dataclass(frozen=True)
class Target:
    kind: str
    job: str
    instance: str
    device_id: str
    probe_id: str
    volume: str | None = None


@dataclass(frozen=True)
class Config:
    enabled: bool
    prometheus: str
    hub: str
    targets: tuple[Target, ...]


@dataclass(frozen=True)
class Report:
    target: Target
    reason: str
    probe: dict | None = None


def _require(condition):
    if not condition:
        raise ValueError('invalid production observation input')


def _object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def _json(raw: bytes) -> Any:
    def invalid_constant(_):
        raise ValueError('nonfinite JSON constant')

    return json.loads(raw, object_pairs_hook=_object, parse_constant=invalid_constant)


def _origin(obj: Any):
    _require(type(obj) is dict and set(obj) == {'scheme', 'address', 'port'})
    scheme, port, literal = obj['scheme'], obj['port'], obj['address']
    if scheme not in ('http', 'https') or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('invalid origin scheme or port')
    if type(literal) is not str or '%' in literal:
        raise ValueError('expected an unscoped literal IP address')
    address = ipaddress.ip_address(literal)
    _require(not address.is_unspecified and not address.is_multicast and not address.is_link_local)
    host = f'[{address}]' if address.version == 6 else str(address)
    return f'{scheme}://{host}:{port}'


def load_config(path):
    # JSON-compatible YAML, intentionally no YAML tags, aliases, or dependencies.
    with path.open('rb') as file:
        raw = file.read(16385)
    _require(len(raw) <= 16384)
    obj = _json(raw)
    _require(type(obj) is dict and set(obj) == {'enabled', 'prometheus', 'hub', 'targets'})
    _require(type(obj['enabled']) is bool and type(obj['targets']) is list and 1 <= len(obj['targets']) <= 32)
    targets = []
    for entry in obj['targets']:
        _require(type(entry) is dict and entry.get('kind') in ('application', 'longhorn'))
        keys = {'kind', 'job', 'instance', 'device_id', 'probe_id'}
        if entry['kind'] == 'longhorn':
            keys.add('volume')
        _require(set(entry) == keys)
        for key in keys - {'kind'}:
            pattern = r'[a-z0-9][a-z0-9-]{0,63}' if key.endswith('_id') else r'[!-~]{1,128}'
            _require(type(entry[key]) is str and re.fullmatch(pattern, entry[key]))
        targets.append(Target(**entry))
    _require(len({target.device_id for target in targets}) == len(targets))
    _require(len({(t.kind, t.job, t.instance, t.volume) for t in targets}) == len(targets))
    return Config(obj['enabled'], _origin(obj['prometheus']), _origin(obj['hub']), tuple(targets))


def _series(raw, kind):
    _require(type(raw) is bytes and len(raw) <= MAX_REPLY)
    obj = _json(raw)
    _require(type(obj) is dict and obj.get('status') == 'success' and not obj.get('warnings'))
    data: Any = obj.get('data')
    _require(type(data) is dict and data.get('resultType') == kind)
    rows = data.get('result')
    _require(type(rows) is list and len(rows) <= 2048 and all(
        type(r) is dict and type(r.get('metric')) is dict for r in rows))
    return rows


def _latest(rows, target, *, volume=None, instant=False):
    labels = {'eh_environment': 'production', 'job': target.job, 'instance': target.instance}
    if volume is not None:
        labels['volume'] = volume
    matches = [r for r in rows if all(r['metric'].get(k) == v for k, v in labels.items())]
    if len(matches) != 1:
        return None
    row = matches[0]
    values = [row.get('value')] if instant else row.get('values')
    if (not isinstance(values, list) or not 1 <= len(values) <= 512
            or row.get('histogram') or row.get('histograms')):
        return None
    previous = 0.0
    for pair in values:
        if (type(pair) is not list or len(pair) != 2 or type(pair[0]) not in (int, float)
                or not previous < pair[0] < 253402300800 or type(pair[1]) is not str or len(pair[1]) > 32):
            return None
        previous = pair[0]
    try:
        stamp, text = values[-1]
        value = float(text)
    except ValueError:
        return None
    return (stamp, value) if math.isfinite(value) else None


def _report(target, sources, presence, now):
    metric = METRICS[target.kind]
    if sources[UP] is None or presence is None:
        return Report(target, 'source_unavailable')
    evaluation = now.timestamp()
    up = _latest(sources[UP], target)
    if up is None or up[0] > evaluation:
        return Report(target, 'scrape_unobserved')
    stamp, reachability = up
    if stamp <= evaluation - FRESH_SECONDS:
        return Report(target, 'stale')
    current = _latest(presence, target, instant=True)
    # Prometheus rounds fractional Unix query seconds to the nearest millisecond.
    fraction, seconds = math.modf(evaluation)
    vector_time = seconds + math.floor(fraction * 1000 + 0.5) / 1000
    if current != (vector_time, reachability):
        return Report(target, 'scrape_unobserved')
    if reachability != 1:
        status, reason = 'unknown', 'scrape_failed'
    elif sources[metric] is None:
        return Report(target, 'source_unavailable')
    else:
        signal = _latest(sources[metric], target, volume=target.volume)
        if signal is None or signal[0] != stamp:
            status, reason = 'unknown', 'no_paired_signal'
        else:
            states = APP_STATES if target.kind == 'application' else VOLUME_STATES
            status = states.get(signal[1], 'unknown')
            reason = 'signal_unknown' if status == 'unknown' else 'measured'
    observed = datetime.fromtimestamp(stamp, timezone.utc)
    return Report(target, reason, {
        'probe_id': target.probe_id, 'source_label': SOURCE_LABELS[target.kind], 'status': status,
        'observed_at': observed.isoformat(), 'valid_until': (observed + timedelta(seconds=FRESH_SECONDS)).isoformat(),
    })


async def collect(targets, fetch, now):
    """Use original sample times, not API evaluation or collector wall time."""
    sources = {}
    for metric in dict.fromkeys([UP, *(METRICS[t.kind] for t in targets)]):
        try:
            sources[metric] = _series(await fetch(metric + SELECTOR + '[5m]'), 'matrix')
        except (OSError, ValueError, RecursionError):
            sources[metric] = None
    # Range selectors omit stale markers. The instant selector is only a
    # presence gate; its evaluation timestamp must not become source time.
    try:
        presence = _series(await fetch(UP + SELECTOR), 'vector')
    except (OSError, ValueError, RecursionError):
        presence = None
    return [_report(target, sources, presence, now) for target in targets]


def _tool_document(response):
    if response.isError is not False:
        return None
    document = response.structuredContent
    if document is None:
        # The packaged unified MCP returns this tool's dict as one JSON text
        # content block; also accept the SDK's structured representation.
        if len(response.content) != 1 or response.content[0].type != 'text':
            return None
        text = response.content[0].text
        if len(text) > 256 * 1024:
            return None
        try:
            document = _json(text.encode('utf-8'))
        except (ValueError, RecursionError):
            return None
    return document if type(document) is dict else None


def _registry_time(text):
    _require(type(text) is str and len(text) <= 40)
    stamp = datetime.fromisoformat(text)
    _require(stamp.utcoffset() is not None)
    return stamp.astimezone(timezone.utc)


def _valid_registry_observation(item):
    # InfrastructureService._device projects readings and probe_state's null
    # unknown sentinel into the same five-field wire shape.
    if type(item) is not dict or set(item) != {'probe_id', 'source_label', 'state', 'observed_at', 'valid_until'}:
        return False
    label, state = item['source_label'], item['state']
    observed, valid = item['observed_at'], item['valid_until']
    if state == 'unknown' and label is None and observed is None and valid is None:
        return True
    if (state not in ('ok', 'failed', 'unknown', 'stale') or type(label) is not str
            or len(label) > 100 or not label.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in label)):
        return False
    try:
        label.encode('utf-8')
        return _registry_time(observed) < _registry_time(valid)
    except (ValueError, OverflowError):
        return False


def _probe_matches(response, target):
    document = _tool_document(response)
    device = document.get('device') if document is not None else None
    if (type(device) is not dict or device.get('id') != target.device_id
            or device.get('retired') is not False):
        return None
    observations = device.get('observations')
    if type(observations) is not list:
        return None
    by_id = {}
    for item in observations:
        if not _valid_registry_observation(item):
            return None
        probe_id = item['probe_id']
        if (type(probe_id) is not str or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', probe_id)
                or probe_id in by_id):
            return None
        by_id[probe_id] = item
    return [by_id[target.probe_id]] if target.probe_id in by_id else []


async def publish(reports, call_tool):
    accepted = set()
    for report in reports:
        if report.probe is None:
            continue
        target = report.target
        identity = {'device_id': target.device_id}
        expected = {k: v for k, v in report.probe.items() if k != 'status'}
        expected['state'] = REGISTRY_STATES[report.probe['status']]
        # Every invocation can follow a lost response. No write until the
        # registry proves the current probe absent or strictly older.
        matches = _probe_matches(await call_tool(GET_TOOL, identity), target)
        if matches is None:
            continue
        if matches:
            current = matches[0]
            try:
                stamp = _registry_time(current['observed_at'])
                incoming = _registry_time(expected['observed_at'])
            except (ValueError, OverflowError):
                continue
            if stamp >= incoming:
                if stamp == incoming and all(current.get(k) == v for k, v in expected.items()):
                    accepted.add(target.device_id)
                continue
        # Both tools return get_device(), not the raw write DTO.
        response = await call_tool(PROBE_TOOL, identity | {'payload': report.probe})
        matches = _probe_matches(response, target)
        if matches and all(matches[0].get(k) == v for k, v in expected.items()):
            accepted.add(target.device_id)
    return accepted


async def observe(config, token, *, read_only):
    import httpx

    now = datetime.now(timezone.utc)
    async with httpx.AsyncClient(base_url=config.prometheus, trust_env=False,
                                 follow_redirects=False, timeout=5) as prometheus:
        async def fetch(query):
            try:
                async with asyncio.timeout(10):
                    async with prometheus.stream('GET', '/api/v1/query',
                                                 params={'query': query, 'time': str(now.timestamp())},
                                                 headers={'Accept-Encoding': 'identity'}) as response:
                        response.raise_for_status()
                        _require(response.headers.get('content-encoding', 'identity') == 'identity')
                        raw = bytearray()
                        async for chunk in response.aiter_raw():
                            _require(len(raw) + len(chunk) <= MAX_REPLY)
                            raw.extend(chunk)
                        return bytes(raw)
            except httpx.HTTPError:
                raise OSError('Prometheus query unavailable') from None

        reports = await collect(config.targets, fetch, now)
    for report in reports:
        print(json.dumps({'device_id': report.target.device_id, 'probe_id': report.target.probe_id,
                          'reason': report.reason, 'observation': report.probe}), flush=True)
    complete = all(r.reason == 'measured' for r in reports)
    if read_only or not any(r.probe is not None for r in reports):
        return 0 if complete else 1

    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with asyncio.timeout(30):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5,
                                     headers={'Authorization': 'Bearer ' + token}) as client:
            async with streamable_http_client(config.hub + '/mcp', http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    accepted = await publish(reports, session.call_tool)
    for report in reports:
        if report.probe is not None:
            print(json.dumps({'device_id': report.target.device_id,
                              'write_confirmed': report.target.device_id in accepted}), flush=True)
    return 0 if complete and len(accepted) == len(reports) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path, help='reviewed, private operator configuration')
    parser.add_argument('--read-only', action='store_true', help='query Prometheus only; do not contact EH')
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        _require(config.enabled)
        token = '' if args.read_only else os.environ.get('EH_OBSERVER_TOKEN', '')
        _require(args.read_only or re.fullmatch(r'[!-~]{1,1024}', token))
    except (OSError, ValueError, RecursionError):
        print('Production observer disabled or invalid configuration/credential', file=sys.stderr)
        return 2
    try:
        return asyncio.run(observe(config, token, read_only=args.read_only))
    except Exception:
        # Do not output endpoints, remote text, credentials, or uncertain receipts.
        print('Production observer batch did not complete; no automatic replay', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

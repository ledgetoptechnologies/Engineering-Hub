"""Firing NAS Prometheus alerts as Needs Me items (tasks waiting on Beau).

Off unless HUB_ALERT_ROUTING_ORIGIN names the approved NAS Prometheus and this
process owns the ledger's infrastructure state lock (see app composition).

One read-only GET of /api/v1/alerts per poll, with the Machine health bounds
(fetch deadline and response byte cap) plus a cap on the alert count. The
ALERTS series is not used: it has no annotations.

A read is complete only with HTTP 200 and a body that parses strictly: no
duplicate JSON members, no non-finite numbers, status "success", no warnings,
only known fields, a known state for every alert, string labels with a
displayable alertname, no repeated label set and the count within MAX_ALERTS.
Only a complete read may close an item, by the alert's absence. Any other read
is unknown: it changes no alert item and raises (or keeps) one 'alerts unknown'
item, which closes on the next complete read.

Identity is the alert's full label set. Each identity is bound to its task by
a server-only binding record, never by editable task text or a public request
key; HubRepository.apply_alert_episode moves the binding and the task in one
transaction through the ordinary audited task paths. An episode is one
continuous firing period: the item is raised once per episode, so Beau
resolving it while the alert keeps firing is not undone; a complete read
without the alert ends the episode (withdrawing an item still waiting) and the
next firing raises the same task again. A task closed as done or withdrawn
starts a new task at the next episode. Clearing withdraws only the wait this
router raised for the episode, matched by its recorded provenance (raiser and
time); any other wait on the task stays, and its episode still ends.
"""
import asyncio
import html
import hashlib
import json
import logging
import math
import re
from datetime import datetime
import unicodedata

import httpx

from .infrastructure_prometheus import FETCH_DEADLINE_SECONDS, MAX_RESPONSE_BYTES, PrometheusOrigin, _need
from .lifecycle import finish_owned
from .repository import HubError

APPROVED_ORIGIN = PrometheusOrigin('192.168.50.80', 30104)
ALERTS_PATH = '/api/v1/alerts'
MAX_ALERTS = 200
MAX_LABELS = 64
POLL_SECONDS = 60
UNKNOWN_KEY = 'unknown'
STATES = frozenset({'firing', 'pending', 'inactive'})
ALERT_FIELDS = frozenset({'labels', 'annotations', 'state', 'activeAt', 'value', 'keepFiringSince'})
RUNBOOK = ('https://github.com/ledgetoptechnologies/LedgeTop-Ops/blob/main/k3s/monitoring/README.md'
           '#alerts-what-each-means-and-the-first-fix')
# A concurrent change to the binding or task: the item is retried at the next poll. Protected
# human waits are not errors; apply_alert_episode leaves them in place.
EXPECTED = frozenset({'revision_conflict'})
log = logging.getLogger(__name__)


def clean(value, maximum):
    """Rule-file text for display: no control, format or separator characters, HTML-escaped, bounded."""
    text = ''.join(' ' if unicodedata.category(char)[0] in 'CZ' else char for char in str(value))
    text = html.escape(' '.join(text.split()))
    return text if len(text) <= maximum else text[:maximum - 1].rstrip() + '…'


def alert_key(labels):
    return hashlib.sha256(json.dumps(labels, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _strict_object(pairs):
    keys = [key for key, _ in pairs]
    _need(len(set(keys)) == len(keys))
    return dict(pairs)


def _reject_constant(name):
    raise ValueError('non-finite JSON number')


def _finite(text):
    value = float(text)
    _need(math.isfinite(value))  # 1e999 parses to inf without reaching parse_constant
    return value


# RFC3339 date-time as Prometheus writes it; checked before the (more lenient) calendar parse.
RFC3339 = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})')


def _timestamp(value):
    _need(type(value) is str and len(value) <= 64 and RFC3339.fullmatch(value) is not None)
    datetime.fromisoformat(value.replace('Z', '+00:00'))  # calendar check (month 13, day 32, ...)


def _optional_fields(alert):
    """Supplied optional fields must have Prometheus's types; malformed rows make the read unknown."""
    for name in ('activeAt', 'keepFiringSince'):
        if name in alert:
            _timestamp(alert[name])
    if 'value' in alert:
        _need(type(alert['value']) is str and len(alert['value']) <= 64)
        _finite(alert['value'])


def parse_alerts(raw):
    """Complete response bytes to {key: alert}; ValueError for anything not provably complete."""
    _need(type(raw) is bytes and len(raw) <= MAX_RESPONSE_BYTES)
    data = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant, parse_float=_finite)
    _need(type(data) is dict and set(data) <= {'status', 'data', 'warnings', 'infos'})
    _need(data.get('status') == 'success' and type(data.get('data')) is dict and set(data['data']) == {'alerts'})
    _need(all(data.get(name, []) == [] for name in ('warnings', 'infos')))  # any warning: maybe partial
    alerts = data['data']['alerts']
    _need(type(alerts) is list and len(alerts) <= MAX_ALERTS)
    firing, seen = {}, set()
    for alert in alerts:
        _need(type(alert) is dict and set(alert) <= ALERT_FIELDS and alert.get('state') in STATES)
        _optional_fields(alert)
        labels, annotations = alert.get('labels'), alert.get('annotations', {})
        _need(type(labels) is dict and 0 < len(labels) <= MAX_LABELS and type(annotations) is dict)
        _need(all(type(k) is str and type(v) is str for k, v in (*labels.items(), *annotations.items())))
        name = clean(labels.get('alertname', ''), 150)
        _need(name != '')
        key = alert_key(labels)
        _need(key not in seen)
        seen.add(key)
        if alert['state'] != 'firing':
            continue
        summary = clean(annotations.get('summary', ''), 300) or name
        firing[key] = dict(title=clean(f"Alert {labels.get('severity', 'unknown')}: {labels['alertname']}", 200),
                           text=summary,
                           details=clean(', '.join(f'{k}={v}' for k, v in sorted(labels.items())), 3500))
    return firing


class AlertRouter:
    def __init__(self, repository, origin, *, actor, project, interval=POLL_SECONDS, test_transport=None):
        _need(type(origin) is PrometheusOrigin and (test_transport is None or type(test_transport) is httpx.MockTransport))
        _need(type(interval) in (int, float) and math.isfinite(interval) and interval >= 0)
        self.repository, self.origin, self.actor, self.project = repository, origin, actor, project
        self.interval, self._transport = interval, test_transport

    async def _fetch(self):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, transport=self._transport,
                                     timeout=httpx.Timeout(5, connect=2, write=2, pool=2),
                                     headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'}) as client:
            async with client.stream('GET', self.origin.url + ALERTS_PATH) as response:
                _need(response.status_code == 200)
                _need(response.headers.get('content-encoding', 'identity').lower() == 'identity')
                _need('content-range' not in response.headers)  # explicit partial evidence
                sizes = response.headers.get_list('content-length')
                _need(len(sizes) <= 1 and (not sizes or len(sizes[0]) <= 9 and sizes[0].isdigit()
                      and int(sizes[0]) <= MAX_RESPONSE_BYTES))
                result = bytearray()
                async for part in response.aiter_raw():
                    _need(len(result) + len(part) <= MAX_RESPONSE_BYTES)
                    result.extend(part)
                return bytes(result)

    async def read(self):
        """('complete', {key: alert}) or ('unknown', reason)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + FETCH_DEADLINE_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                alerts = parse_alerts(await self._fetch())
            _need(loop.time() < deadline)  # as the Machine health reader: parsing counts too
            return 'complete', alerts
        except TimeoutError:
            return 'unknown', 'timed out'
        except (httpx.HTTPError, ValueError, TypeError, RecursionError, UnicodeError):
            return 'unknown', 'failed, capped or unreadable response'

    def _episode(self, key, binding, **change):
        """One atomic repository transition; expected races are retried at the next poll."""
        try:
            self.repository.apply_alert_episode(self.actor, self.project, key, binding, **change)
        except HubError as error:
            if error.code not in EXPECTED:
                raise
            log.info('alert item %s retried next poll: %s', key[:12], error.code)

    def apply(self, outcome, value):
        bindings = self.repository.alert_bindings()
        if outcome != 'complete':
            text = clean(f'NAS Prometheus alerts are unknown ({value}). Open alerts stay open until a '
                         'complete read.', 300)
            self._episode(UNKNOWN_KEY, bindings.get(UNKNOWN_KEY), raise_item=dict(
                title='Alerts unknown: NAS Prometheus', text=text, links=[{'label': 'Alert runbook', 'url': RUNBOOK}],
                details='The last NAS Prometheus alert read was not complete.'))
            return
        for key, alert in value.items():
            self._episode(key, bindings.get(key), raise_item=dict(
                alert, links=[{'label': 'Alert runbook', 'url': RUNBOOK}]))
        for key, binding in bindings.items():
            if key not in value:
                self._episode(key, binding, clear_reason='Cleared in a complete Prometheus read'
                              if key != UNKNOWN_KEY else 'Prometheus alerts read completely again')

    async def poll_once(self):
        outcome, value = await self.read()
        # Accepted ledger writes finish even if the poller is cancelled mid-apply.
        await finish_owned(asyncio.to_thread(self.apply, outcome, value))
        return outcome

    async def run(self):
        # The first poll waits one interval, so startup never blocks on or races Prometheus.
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.poll_once()
            except Exception:  # One bad poll never stops routing; the next poll retries.
                log.exception('alert routing poll failed')

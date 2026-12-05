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
a server-only binding record, never by editable task text. An episode is one
continuous firing period: the item is raised once per episode, so Beau
resolving it while the alert keeps firing is not undone; a complete read
without the alert ends the episode (withdrawing an item still waiting) and the
next firing raises the same task again. A task closed as done or withdrawn
starts a new task at the next episode.
"""
import asyncio
import html
import hashlib
import json
import logging
import math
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
CLOSED = frozenset({'done', 'withdrawn'})
# Expected races with Beau or another writer: the item is retried at the next poll.
EXPECTED = frozenset({'revision_conflict', 'waiting_on_beau', 'not_waiting', 'waiting_already_answered',
                      'waiting_restored_by_owner', 'task_closed'})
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


def parse_alerts(raw):
    """Complete response bytes to {key: alert}; ValueError for anything not provably complete."""
    _need(type(raw) is bytes and len(raw) <= MAX_RESPONSE_BYTES)
    data = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    _need(type(data) is dict and set(data) <= {'status', 'data', 'warnings', 'infos'})
    _need(data.get('status') == 'success' and type(data.get('data')) is dict and set(data['data']) == {'alerts'})
    _need(all(data.get(name, []) == [] for name in ('warnings', 'infos')))  # any warning: maybe partial
    alerts = data['data']['alerts']
    _need(type(alerts) is list and len(alerts) <= MAX_ALERTS)
    firing, seen = {}, set()
    for alert in alerts:
        _need(type(alert) is dict and set(alert) <= ALERT_FIELDS and alert.get('state') in STATES)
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
                result = bytearray()
                async for part in response.aiter_raw():
                    _need(len(result) + len(part) <= MAX_RESPONSE_BYTES)
                    result.extend(part)
                return bytes(result)

    async def read(self):
        """('complete', {key: alert}) or ('unknown', reason)."""
        try:
            async with asyncio.timeout(FETCH_DEADLINE_SECONDS):
                return 'complete', parse_alerts(await self._fetch())
        except TimeoutError:
            return 'unknown', 'timed out'
        except (httpx.HTTPError, ValueError, TypeError, RecursionError, UnicodeError):
            return 'unknown', 'failed, capped or unreadable response'

    def _bound_task(self, binding):
        if binding is None:
            return None
        try:
            task = self.repository.get_task(binding['task_id'])
        except HubError:
            return None
        return task if task.get('project') == self.project else None

    def _raise(self, key, binding, alert):
        """Raise the item once per firing episode."""
        task = self._bound_task(binding)
        episode = 0 if binding is None else binding['episode']
        if binding is not None and binding['state'] == 'firing':
            return  # Raised this episode; Beau may have resolved or closed it. Never undo that.
        if task is None or task['status'] in CLOSED:
            episode = episode + 1 if binding is not None else 0
            task = self.repository.create_task(
                self.actor, self.project, alert['title'], f'prom-alert:{key}:{episode}',
                details=alert['details'], links=[{'label': 'Alert runbook', 'url': RUNBOOK}])
            self.repository.put_alert_binding(key, task['id'], episode, 'raising')
        if task['status'] != 'waiting_on_beau':
            self.repository.update_task(self.actor, task['id'], task['revision'], status='waiting_on_beau',
                                        waiting={'type': 'decision', 'text': alert['text']})
        self.repository.put_alert_binding(key, task['id'], episode, 'firing')

    def _clear(self, key, binding, reason):
        """End the episode: withdraw the item if it is still waiting."""
        if binding['state'] == 'cleared':
            return
        task = self._bound_task(binding)
        if task is not None and task['status'] == 'waiting_on_beau':
            try:
                self.repository.withdraw_waiting(self.actor, task['id'], task['revision'], reason)
            except HubError as error:
                # Beau restored or answered it: his item stays, but the episode still ends.
                if error.code not in {'waiting_restored_by_owner', 'waiting_already_answered'}:
                    raise
        self.repository.put_alert_binding(key, binding['task_id'], binding['episode'], 'cleared')

    def _isolated(self, operation, key, *args):
        try:
            operation(key, *args)
        except HubError as error:
            if error.code not in EXPECTED:
                raise
            log.info('alert item %s retried next poll: %s', key[:12], error.code)

    def apply(self, outcome, value):
        bindings = self.repository.alert_bindings()
        if outcome != 'complete':
            text = clean(f'NAS Prometheus alerts are unknown ({value}). Open alerts stay open until a '
                         'complete read.', 300)
            self._isolated(self._raise, UNKNOWN_KEY, bindings.get(UNKNOWN_KEY),
                           dict(title='Alerts unknown: NAS Prometheus', text=text,
                                details='The last NAS Prometheus alert read was not complete.'))
            return
        for key, alert in value.items():
            self._isolated(self._raise, key, bindings.get(key), alert)
        for key, binding in bindings.items():
            if key not in value:
                self._isolated(self._clear, key, binding, 'Cleared in a complete Prometheus read'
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

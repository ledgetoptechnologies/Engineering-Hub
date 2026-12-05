"""Firing NAS Prometheus alerts as Needs Me items (tasks waiting on Beau).

One read-only GET of /api/v1/alerts per poll, with the Machine health bounds
(fetch deadline and response byte cap) plus a cap on the alert count. The
ALERTS series is not used: it has no annotations.

A read is complete only with HTTP 200, status "success", the whole body parsed
within the byte cap, the alert count within MAX_ALERTS and every alert well
formed. Only a complete read may close an item, by the alert's absence. Any
other read is unknown: it closes or changes no alert item and raises (or keeps)
one 'alerts unknown' item, which closes on the next complete read.

Identity is the alert's full label set (alertname included). Each identity
maps to one task; a cleared alert's item is withdrawn and a flapping alert
raises the same task again. Pending alerts are ignored.
"""
import asyncio
import hashlib
import html
import json
import logging
import unicodedata

import httpx

from .infrastructure_prometheus import FETCH_DEADLINE_SECONDS, MAX_RESPONSE_BYTES, PrometheusOrigin, _need
from .repository import HubError

ALERTS_PATH = '/api/v1/alerts'
MAX_ALERTS = 200
MAX_LABELS = 64
POLL_SECONDS = 60
MARKER = 'prometheus-alert: '
UNKNOWN_KEY = 'unknown'
RUNBOOK = ('https://github.com/ledgetoptechnologies/LedgeTop-Ops/blob/main/k3s/monitoring/README.md'
           '#alerts-what-each-means-and-the-first-fix')
CLOSED = frozenset({'done', 'withdrawn'})
log = logging.getLogger(__name__)


def clean(value, maximum):
    """Rule-file text for display: no control or format characters, one line, HTML-escaped, bounded."""
    text = ''.join(' ' if unicodedata.category(char)[0] in 'CZ' else char for char in str(value))
    text = html.escape(' '.join(text.split()))
    return text if len(text) <= maximum else text[:maximum - 1].rstrip() + '…'


def alert_key(labels):
    return hashlib.sha256(json.dumps(labels, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def parse_alerts(raw):
    """Complete response bytes to {key: alert}; ValueError for anything not provably complete."""
    _need(type(raw) is bytes and len(raw) <= MAX_RESPONSE_BYTES)
    data = json.loads(raw)
    _need(type(data) is dict and data.get('status') == 'success' and type(data.get('data')) is dict)
    alerts = data['data'].get('alerts')
    _need(type(alerts) is list and len(alerts) <= MAX_ALERTS)
    firing = {}
    for alert in alerts:
        _need(type(alert) is dict and type(alert.get('state')) is str)
        labels, annotations = alert.get('labels'), alert.get('annotations', {})
        _need(type(labels) is dict and 0 < len(labels) <= MAX_LABELS and type(annotations) is dict)
        _need(all(type(k) is str and type(v) is str for k, v in labels.items()))
        _need(type(labels.get('alertname')) is str and labels['alertname'].strip())
        if alert['state'] != 'firing':
            continue
        summary = annotations.get('summary')
        firing[alert_key(labels)] = dict(labels=labels, summary=summary if type(summary) is str and summary.strip()
                                         else labels['alertname'])
    return firing


class AlertRouter:
    def __init__(self, repository, origin, *, actor, project, interval=POLL_SECONDS, test_transport=None):
        _need(type(origin) is PrometheusOrigin and (test_transport is None or type(test_transport) is httpx.MockTransport))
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

    def _tasks(self):
        """{key: newest task for that alert identity} for this router's tasks."""
        found = {}
        for task in self.repository.list_tasks():
            details = task.get('details') or ''
            # Only tasks this router created count, so another task's text cannot close or hijack an item.
            if (task.get('project') != self.project or task.get('proposed_by') != self.actor
                    or not details.startswith(MARKER)):
                continue
            key = details[len(MARKER):].split('\n', 1)[0]
            found.setdefault(key, []).append(task)
        return found

    def _open(self, tasks, key, title, details, text):
        """Raise the identity's item; reuse its open task, else create the next one."""
        current = [task for task in tasks.get(key, []) if task['status'] not in CLOSED]
        task = current[0] if current else self.repository.create_task(
            self.actor, self.project, title, f'prom-alert:{key[:40]}:{len(tasks.get(key, []))}',
            details=details, links=[{'label': 'Alert runbook', 'url': RUNBOOK}])
        if task['status'] != 'waiting_on_beau':
            self.repository.update_task(self.actor, task['id'], task['revision'], status='waiting_on_beau',
                                        waiting={'type': 'decision', 'text': text})

    def _close(self, tasks, key, reason):
        for task in tasks.get(key, []):
            if task['status'] == 'waiting_on_beau':
                try:
                    self.repository.withdraw_waiting(self.actor, task['id'], task['revision'], reason)
                except HubError as error:  # Beau's own or restored items stay until he clears them.
                    log.info('alert item kept: %s', error.code)

    def apply(self, outcome, value):
        tasks = self._tasks()
        if outcome != 'complete':
            self._open(tasks, UNKNOWN_KEY, 'Alerts unknown: NAS Prometheus',
                       MARKER + UNKNOWN_KEY + '\nThe last alert read was not complete.',
                       clean(f'NAS Prometheus alerts are unknown ({value}). Open alerts stay open until a '
                             'complete read.', 300))
            return
        for key, alert in value.items():
            labels = alert['labels']
            title = clean(f"Alert {labels.get('severity', 'unknown')}: {labels['alertname']}", 200)
            details = clean(', '.join(f'{k}={v}' for k, v in sorted(labels.items())), 3500)
            self._open(tasks, key, title, MARKER + key + '\nLabels: ' + details, clean(alert['summary'], 300))
        for key in tasks:
            if key not in value:
                self._close(tasks, key, 'Cleared in a complete Prometheus read'
                            if key != UNKNOWN_KEY else 'Prometheus alerts read completely again')

    async def poll_once(self):
        outcome, value = await self.read()
        await asyncio.to_thread(self.apply, outcome, value)
        return outcome

    async def run(self):
        # The first poll waits one interval, so startup never blocks on or races Prometheus.
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.poll_once()
            except Exception:  # One bad poll never stops routing; the next poll retries.
                log.exception('alert routing poll failed')

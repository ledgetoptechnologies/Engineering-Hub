"""Synthetic /api/v1/alerts responses into a real repository; no network."""
import asyncio
import json

import httpx
import pytest

from engineering_hub import alert_routing
from engineering_hub.alert_routing import MAX_ALERTS, AlertRouter, alert_key, parse_alerts
from engineering_hub.infrastructure_prometheus import MAX_RESPONSE_BYTES, PrometheusOrigin
from engineering_hub.repository import HubRepository

DISK = {'alertname': 'NodeDiskFull', 'severity': 'critical', 'instance': '192.168.50.80:9100'}


def alert(labels=DISK, state='firing', summary='Disk <b>full</b> on NAS'):
    return {'labels': labels, 'state': state, 'annotations': {'summary': summary} if summary else {}}


def body(*alerts, status='success'):
    return json.dumps({'status': status, 'data': {'alerts': list(alerts)}}).encode()


class Prometheus:
    """Serves the next queued response; an Exception instance is raised instead."""
    def __init__(self):
        self.responses = []

    def handler(self, request):
        assert request.method == 'GET' and request.url.path == '/api/v1/alerts'
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, content = item
        return httpx.Response(status, stream=httpx.ByteStream(content), headers={'content-type': 'application/json'})


@pytest.fixture
def env(tmp_path):
    repo = HubRepository(tmp_path / 'hub.sqlite3')
    prom = Prometheus()
    router = AlertRouter(repo, PrometheusOrigin('192.168.50.80', 30104), actor='hermes', project='engineering-hub',
                         test_transport=httpx.MockTransport(prom.handler))
    return repo, prom, router


def poll(router):
    return asyncio.run(router.poll_once())


def needs_me(repo):
    return {task['title']: task for task in repo.list_tasks() if task['status'] == 'waiting_on_beau'}


def test_firing_alert_is_one_escaped_needs_me_item_with_runbook(env):
    repo, prom, router = env
    prom.responses = [(200, body(alert(), alert({**DISK, 'alertname': 'Pending'}, state='pending')))] * 2
    assert poll(router) == 'complete' and poll(router) == 'complete'
    items = needs_me(repo)
    assert list(items) == ['Alert critical: NodeDiskFull']
    item = items['Alert critical: NodeDiskFull']
    assert item['waiting_on']['text'] == 'Disk &lt;b&gt;full&lt;/b&gt; on NAS'
    assert item['links'][0]['url'].endswith('README.md#alerts-what-each-means-and-the-first-fix')
    assert len([t for t in repo.list_tasks() if t['details'].startswith('prometheus-alert: ')]) == 1


def test_same_alertname_with_other_labels_is_its_own_item_and_missing_summary_uses_alertname(env):
    repo, prom, router = env
    other = {**DISK, 'instance': '192.168.50.89:9100'}
    prom.responses = [(200, body(alert(), alert(other, summary=None)))]
    poll(router)
    texts = sorted(t['waiting_on']['text'] for t in repo.list_tasks() if t['status'] == 'waiting_on_beau')
    assert texts == ['Disk &lt;b&gt;full&lt;/b&gt; on NAS', 'NodeDiskFull']


def test_complete_read_without_alert_closes_and_flapping_reopens_same_item(env):
    repo, prom, router = env
    prom.responses = [(200, body(alert())), (200, body()), (200, body(alert()))]
    poll(router)
    first = needs_me(repo)['Alert critical: NodeDiskFull']['id']
    poll(router)
    assert needs_me(repo) == {}
    poll(router)
    assert needs_me(repo)['Alert critical: NodeDiskFull']['id'] == first


@pytest.mark.parametrize('failure', [
    httpx.ConnectError('down'),
    (500, body()),
    (200, body(status='error')),
    (200, body(alert())[:-5]),                                   # truncated
    (200, b'not json'),
    (200, body(*[alert({**DISK, 'n': str(i)}) for i in range(MAX_ALERTS + 1)])),  # alert count capped
    (200, b' ' * (MAX_RESPONSE_BYTES + 1)),                      # byte cap
    (200, body({'labels': {'severity': 'critical'}, 'state': 'firing'})),  # malformed: no alertname
])
def test_unknown_read_keeps_items_and_raises_one_unknown_item(env, failure):
    repo, prom, router = env
    prom.responses = [(200, body(alert())), failure, failure, (200, body())]
    poll(router)
    assert poll(router) == 'unknown' and poll(router) == 'unknown'
    items = needs_me(repo)
    assert set(items) == {'Alert critical: NodeDiskFull', 'Alerts unknown: NAS Prometheus'}
    assert items['Alert critical: NodeDiskFull']['revision'] == 2  # unchanged by the unknown reads
    poll(router)  # the next complete read clears both
    assert needs_me(repo) == {}


def test_timeout_is_unknown(env, monkeypatch):
    repo, prom, router = env
    monkeypatch.setattr(alert_routing, 'FETCH_DEADLINE_SECONDS', 0.05)

    async def slow():
        await asyncio.sleep(1)
    monkeypatch.setattr(router, '_fetch', slow)
    assert poll(router) == 'unknown'
    assert set(needs_me(repo)) == {'Alerts unknown: NAS Prometheus'}


def test_tasks_from_others_with_the_marker_are_never_touched(env):
    repo, prom, router = env
    decoy = repo.create_task('codex', 'engineering-hub', 'Decoy', 'decoy',
                             details='prometheus-alert: ' + alert_key(DISK))
    decoy = repo.update_task('codex', decoy['id'], decoy['revision'], status='waiting_on_beau',
                             waiting={'type': 'decision', 'text': 'Not an alert'})
    prom.responses = [(200, body())]
    poll(router)
    assert needs_me(repo)['Decoy']['revision'] == decoy['revision']


def test_parse_rejects_non_string_labels():
    with pytest.raises(ValueError):
        parse_alerts(body({'labels': {'alertname': 'A', 'n': 1}, 'state': 'firing'}))


def test_app_composes_router_for_agent_listeners_only(tmp_path):
    from fastapi.testclient import TestClient
    from agent_message_bus.auth import AuthSettings
    from engineering_hub.app import Settings, create_app
    from engineering_hub.auth import AuthConfig
    ORIGIN = 'https://hub.example'

    def settings(root, mode='agents'):
        (root / 'ui').mkdir()
        (root / 'ui' / 'index.html').write_text('ui')
        # GitHub mode names a default owner, which composes the default NAS Prometheus origin.
        auth = AuthConfig(ORIGIN, beau_github_id=42) if mode == 'agents' else AuthConfig(
            ORIGIN, beau_github_id=42, human_auth_mode='cloudflare_access',
            cloudflare_issuer='https://hub-test.cloudflareaccess.com',
            cloudflare_audience='hub-only', cloudflare_allowed_emails=('beau@example.com',))
        return Settings(root / 'hub.db', AuthSettings('test-hermes', 'test-codex', claude_token='test-claude'),
                        auth, root / 'ui', mode)
    (tmp_path / 'a').mkdir(); (tmp_path / 'b').mkdir()
    agents = create_app(settings(tmp_path / 'a'))
    assert agents.state.infrastructure.prometheus_origin is not None
    assert type(agents.state.alert_router) is AlertRouter
    with TestClient(agents, base_url=ORIGIN):  # lifespan starts and cancels the poller cleanly
        pass
    assert create_app(settings(tmp_path / 'b', 'browser')).state.alert_router is None


def test_run_survives_a_failing_poll(env, monkeypatch):
    repo, prom, router = env
    router.interval = 0
    calls = []

    async def poll_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('boom')
        raise asyncio.CancelledError

    monkeypatch.setattr(router, 'poll_once', poll_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(router.run())
    assert len(calls) == 2

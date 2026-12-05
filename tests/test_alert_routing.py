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
    assert len(repo.list_tasks()) == 1 and len(repo.alert_bindings()) == 1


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
    (200, body(alert(state='malformed-state'))),                 # Hermes PR215 hold: unknown state
    (200, b'{"status":"success","data":{"alerts":[' + json.dumps(alert()).encode() + b'],"alerts":[]}}'),
    (200, b'{"status":"success","data":{"alerts":[]},"warnings":["partial"]}'),
    (200, b'{"status":"success","data":{"alerts":[{"labels":{"alertname":"A"},"state":"firing","value":NaN}]}}'),
    (200, body(alert(), alert())),                               # repeated label set
    (200, body({**alert(), 'extra': 1})),                        # unknown field
    (200, body(alert({**DISK, 'alertname': '\u200b'}))),        # alertname not displayable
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


def _settings(root, mode='agents', origin=None):
    from agent_message_bus.auth import AuthSettings
    from engineering_hub.app import Settings
    from engineering_hub.auth import AuthConfig
    root.mkdir(exist_ok=True)
    (root / 'ui').mkdir(exist_ok=True)
    (root / 'ui' / 'index.html').write_text('ui')
    # GitHub mode names a default owner, which composes the default NAS Prometheus origin.
    auth = AuthConfig('https://hub.example', beau_github_id=42) if mode == 'agents' else AuthConfig(
        'https://hub.example', beau_github_id=42, human_auth_mode='cloudflare_access',
        cloudflare_issuer='https://hub-test.cloudflareaccess.com',
        cloudflare_audience='hub-only', cloudflare_allowed_emails=('beau@example.com',))
    return Settings(root / 'hub.db', AuthSettings('test-hermes', 'test-codex', claude_token='test-claude'),
                    auth, root / 'ui', mode, alert_routing_origin=origin)


def test_routing_is_off_by_default_and_only_for_the_approved_origin(tmp_path):
    from engineering_hub.app import create_app
    assert create_app(_settings(tmp_path / 'off')).state.alert_router is None
    for bad in ('http://192.168.50.80:9090', 'http://10.0.0.1:30104', 'https://192.168.50.80:30104'):
        with pytest.raises(ValueError, match='HUB_ALERT_ROUTING_ORIGIN'):
            _settings(tmp_path / 'bad', origin=bad)
    with pytest.raises(ValueError, match='HUB_ALERT_ROUTING_ORIGIN'):
        _settings(tmp_path / 'browser', 'browser', origin='http://192.168.50.80:30104')


def test_only_the_ledger_owner_process_routes_and_lifespan_stops_it(tmp_path):
    from fastapi.testclient import TestClient
    from engineering_hub.app import create_app
    first = create_app(_settings(tmp_path / 'hub', origin='http://192.168.50.80:30104'))
    assert type(first.state.alert_router) is AlertRouter
    # A second process on the same ledger cannot take the infrastructure state lock.
    assert create_app(_settings(tmp_path / 'hub', origin='http://192.168.50.80:30104')).state.alert_router is None
    with TestClient(first, base_url='https://hub.example'):  # lifespan starts and cancels the poller
        pass


def test_cancel_during_apply_waits_for_the_accepted_write(env, monkeypatch):
    import threading
    repo, prom, router = env
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    real_apply = router.apply

    def held_apply(outcome, value):
        started.set()
        release.wait(5)
        real_apply(outcome, value)
        finished.set()

    monkeypatch.setattr(router, 'apply', held_apply)
    prom.responses = [(200, body(alert()))]

    async def scenario():
        task = asyncio.create_task(router.poll_once())
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0.2)
        assert not task.done()  # cancellation waits for the accepted ledger write
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(scenario())
    assert list(needs_me(repo)) == ['Alert critical: NodeDiskFull']


def test_beau_resolution_is_kept_while_firing_and_next_episode_reraises(env):
    repo, prom, router = env
    prom.responses = [(200, body(alert()))] * 2 + [(200, body()), (200, body(alert()))]
    poll(router)
    item = needs_me(repo)['Alert critical: NodeDiskFull']
    repo.resolve_waiting('human:1', item['id'], item['revision'], note='Seen')
    poll(router)
    assert needs_me(repo) == {}  # still firing, but Beau resolved it this episode
    poll(router)  # cleared
    poll(router)  # fires again: same task raised again
    assert needs_me(repo)['Alert critical: NodeDiskFull']['id'] == item['id']


def test_done_task_starts_a_new_task_next_episode(env):
    repo, prom, router = env
    prom.responses = [(200, body(alert())), (200, body()), (200, body(alert()))]
    poll(router)
    item = needs_me(repo)['Alert critical: NodeDiskFull']
    repo.resolve_waiting('human:1', item['id'], item['revision'])
    item = repo.get_task(item['id'])
    repo.update_task('human:1', item['id'], item['revision'], status='done')
    poll(router)
    poll(router)
    again = needs_me(repo)['Alert critical: NodeDiskFull']
    assert again['id'] != item['id'] and repo.get_task(item['id'])['status'] == 'done'


def test_empty_display_summary_falls_back_and_peers_still_route(env):
    repo, prom, router = env
    peer = alert({**DISK, 'alertname': 'HealthyPeer'})
    prom.responses = [(200, body(alert(summary='\u200b'), peer))]
    poll(router)
    texts = sorted(t['waiting_on']['text'] for t in repo.list_tasks() if t['status'] == 'waiting_on_beau')
    assert texts == ['Disk &lt;b&gt;full&lt;/b&gt; on NAS', 'NodeDiskFull']


def test_unexpected_error_is_not_swallowed_but_conflicts_are(env, monkeypatch):
    from engineering_hub.repository import HubError
    repo, prom, router = env
    prom.responses = [(200, body(alert())), (200, body(alert()))]
    monkeypatch.setattr(repo, 'update_task', lambda *a, **k: (_ for _ in ()).throw(HubError('revision_conflict', 409)))
    assert poll(router) == 'complete'  # isolated: retried next poll
    monkeypatch.setattr(repo, 'update_task', lambda *a, **k: (_ for _ in ()).throw(HubError('forbidden', 403)))
    with pytest.raises(HubError):
        poll(router)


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

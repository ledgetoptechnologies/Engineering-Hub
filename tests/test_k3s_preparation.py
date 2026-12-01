"""Offline K3s preparation checks. Never contacts Kubernetes or production."""
from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
K3S = ROOT / 'deployment/k3s'
BASELINE = ROOT / 'docker/Dockerfile.hub-control'


def deployment():
    path = K3S / 'hub.yaml'
    return list(yaml.safe_load_all(path.read_text())) if path.is_file() else []


class DeploymentTests(unittest.TestCase):
    def test_opt_in_one_writer_uses_packaged_split_ingress_and_retained_state(self):
        docs = deployment()
        self.assertEqual([d['kind'] for d in docs].count('Deployment'), 1,
                         'expected an opt-in unified Hub Deployment')
        deploy = next(d for d in docs if d['kind'] == 'Deployment')['spec']
        self.assertEqual(deploy['replicas'], 0)
        self.assertEqual(deploy['strategy'], {'type': 'Recreate'})
        pod = deploy['template']['spec']
        self.assertEqual(len(pod['containers']), 1)
        container = pod['containers'][0]
        self.assertEqual(pod['securityContext']['runAsUser'], 568)
        self.assertEqual(pod['securityContext']['runAsGroup'], 568)
        self.assertFalse(pod['automountServiceAccountToken'])
        for key in ('hostNetwork', 'hostPID', 'hostIPC'):
            self.assertFalse(pod.get(key))
        self.assertFalse(container['securityContext'].get('privileged'))
        self.assertFalse(container['securityContext']['allowPrivilegeEscalation'])
        self.assertTrue(container['securityContext']['readOnlyRootFilesystem'])
        self.assertEqual(container['securityContext']['capabilities']['drop'], ['ALL'])
        args = container['args']
        packaged = next(line for line in BASELINE.read_text().splitlines() if line.startswith('ENTRYPOINT '))
        entrypoint = json.loads(packaged.removeprefix('ENTRYPOINT '))
        self.assertEqual(args[1:1 + len(entrypoint)], entrypoint)
        self.assertEqual(args[1 + len(entrypoint):],
                         ['--config', '/var/lib/hub/settings.json', '--browser-host', '0.0.0.0'])
        self.assertEqual({p['containerPort'] for p in container['ports']}, {8770, 8771})
        self.assertEqual({e['name'] for e in container['env'] if 'secretKeyRef' in e.get('valueFrom', {})},
                         {'HERMES_TOKEN', 'CODEX_TOKEN', 'CLAUDE_TOKEN', 'ADMIN_TOKEN'})
        claim = next(d for d in docs if d['kind'] == 'PersistentVolumeClaim')
        self.assertEqual(claim['spec']['accessModes'], ['ReadWriteOnce'])
        self.assertEqual(claim['spec']['storageClassName'], 'longhorn-retain')
        self.assertTrue(claim['spec']['volumeName'], 'must not dynamically provision blank state')
        self.assertEqual(pod['volumes'], [{'name': 'state', 'persistentVolumeClaim': {'claimName': claim['metadata']['name']}}])
        self.assertEqual(container['volumeMounts'], [{'name': 'state', 'mountPath': '/var/lib/hub'}])
        services = [d['spec'] for d in docs if d['kind'] == 'Service']
        self.assertEqual(sorted(s['ports'][0]['port'] for s in services), [8770, 8771])
        self.assertTrue(all(s['type'] == 'ClusterIP' and len(s['ports']) == 1 and
                            'externalIPs' not in s for s in services))
        self.assertFalse(any(d['kind'] in ('Ingress', 'Gateway', 'HTTPRoute') for d in docs))
        policy = next(d['spec'] for d in docs if d['kind'] == 'NetworkPolicy')
        self.assertEqual(set(policy['policyTypes']), {'Ingress', 'Egress'})
        self.assertEqual(policy['egress'], [])
        self.assertEqual(policy['ingress'], [{
            'from': [{'podSelector': {'matchLabels': {'engineering-hub-access': 'browser-connector'}}}],
            'ports': [{'protocol': 'TCP', 'port': 8771}],
        }])

    @unittest.skipUnless(find_spec('engineering_hub'), 'requires the packaged settings contract')
    def test_startup_guard_refuses_blank_lookalikes_and_a_second_writer(self):
        from engineering_hub.deployment_config import load_deployment_config

        docs = deployment()
        self.assertTrue(docs, 'no deployment guard runs before unified Hub opens state')
        container = next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']['spec']['containers'][0]
        source, *entrypoint = container['args']
        guard = compile(source, 'startup guard in hub.yaml', 'exec')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = root / 'settings.json'
            entrypoint[entrypoint.index('--config') + 1] = str(settings)
            with patch.object(sys, 'argv', ['-c', *entrypoint]), patch('os.execvp') as handoff:
                with self.assertRaises(SystemExit):
                    exec(guard, {})
                handoff.assert_not_called()
                bus = root / 'agent-message-bus'
                (bus / 'files').mkdir(parents=True)
                (bus / 'audit.jsonl').touch()
                (root / '.eh-restore-approved').write_text('engineering-hub-k3s-v1\n')
                ordinary = {
                    'schema_version': 1, 'base_url': 'https://hub.example.test',
                    'cloudflare_access': {
                        'issuer': 'https://fixture.cloudflareaccess.com', 'audience': 'a' * 64,
                        'allowed_emails': ['operator@example.test'],
                    },
                    'agent_allowed_hosts': ['192.0.2.81:8770'], 'agent_allowed_ips': ['192.0.2.20'],
                }
                settings.write_text(json.dumps(ordinary))
                for db_file in (root / 'hub.sqlite3', bus / 'messages.sqlite3'):
                    with closing(sqlite3.connect(db_file)) as db:
                        db.execute('CREATE TABLE unrelated (id)')
                with self.assertRaises(SystemExit):
                    exec(guard, {})
                handoff.assert_not_called()
                for db_file, tables in ((root / 'hub.sqlite3', ('hub_entities', 'hub_outbox')),
                                        (bus / 'messages.sqlite3', ('messages',))):
                    with closing(sqlite3.connect(db_file)) as db:
                        for table in tables:
                            db.execute(f'CREATE TABLE {table} (id)')
                protected = ordinary | {'schema_version': 2, 'storage': {'layout': 'protected-ledger-v1'}}
                for fixture in ({}, ordinary | {'agent_allowed_ips': ['not-an-ip']}, protected):
                    with self.subTest(settings=fixture):
                        settings.write_text(json.dumps(fixture))
                        if fixture is protected:
                            # A parser rejection would not exercise the wrapper's layout gate.
                            self.assertTrue(load_deployment_config(settings).protected_ledger)
                        namespace = {}
                        try:
                            with self.assertRaisesRegex(SystemExit, 'Hub startup refused'):
                                exec(guard, namespace)
                            handoff.assert_not_called()
                        finally:
                            if handoff.called:
                                os.close(namespace['lock_fd'])
                                handoff.reset_mock()
                settings.write_text(json.dumps(ordinary))
                namespace = {}
                try:
                    exec(guard, namespace)
                    handoff.assert_called_once_with(entrypoint[0], entrypoint)
                    handoff.reset_mock()
                    with self.assertRaises(SystemExit):
                        exec(guard, {})
                    handoff.assert_not_called()
                finally:
                    if 'lock_fd' in namespace:
                        os.close(namespace['lock_fd'])


NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
STAMP = NOW.timestamp() - 30
UP_QUERY = 'up{eh_environment="production"}[5m]'
PRESENCE_QUERY = 'up{eh_environment="production"}'
WORKLOAD_QUERY = 'probe_success{eh_environment="production"}[5m]'
VOLUME_QUERY = 'longhorn_volume_robustness{eh_environment="production"}[5m]'


def sample(job, instance, value, stamp=STAMP, **labels):
    return {'metric': {'job': job, 'instance': instance, 'eh_environment': 'production', **labels},
            'values': [[stamp, str(value)]]}


def prometheus_fixture():
    fixtures = {
        UP_QUERY: [sample('production-readiness', 'ledge-top-ops', 1),
                   sample('production-readiness', 'other-service', 1), sample('longhorn', 'manager-a', 1)],
        WORKLOAD_QUERY: [sample('production-readiness', 'ledge-top-ops', 1),
                         sample('production-readiness', 'other-service', 0)],
        VOLUME_QUERY: [sample('longhorn', 'manager-a', 2, volume='restored-hub-state')],
    }
    fixtures[PRESENCE_QUERY] = [
        {'metric': dict(row['metric']), 'value': [NOW.timestamp(), row['values'][0][1]]}
        for row in fixtures[UP_QUERY]
    ]
    return fixtures


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    def observer(self):
        script = K3S / 'observe.py'
        self.assertTrue(script.is_file(), 'configured Prometheus evidence does not yet reach Hub probe inputs')
        from deployment.k3s import observe
        return observe

    async def exercise(self, change=lambda _: None, *, now=NOW):
        observer = self.observer()
        config = observer.load_config(K3S / 'observations.yaml')
        self.assertFalse(config.enabled)
        fixtures = prometheus_fixture()
        change(fixtures)

        async def fetch(query):
            if fixtures[query] is None:
                raise OSError('synthetic Prometheus outage')
            shape = 'vector' if query == PRESENCE_QUERY else 'matrix'
            return json.dumps({'status': 'success', 'data': {'resultType': shape,
                               'result': fixtures[query]}}).encode()

        reports = await observer.collect(config.targets, fetch, now)
        return observer, {r.target.device_id: r for r in reports}

    async def test_application_assertion_and_volume_robustness_reach_existing_mcp_tool(self):
        observer, reports = await self.exercise()
        self.assertEqual({key: r.probe['status'] for key, r in reports.items()},
                         {'ledge-top-ops': 'healthy', 'other-service': 'unhealthy',
                          'longhorn-hub-state': 'unhealthy'})
        self.assertEqual(reports['ledge-top-ops'].probe, {
            'probe_id': 'app-readiness', 'source_label': 'Production application readiness',
            'status': 'healthy', 'observed_at': '2026-10-20T11:59:30+00:00',
            'valid_until': '2026-10-20T12:01:30+00:00',
        })
        calls = []

        async def call_tool(name, arguments):
            calls.append((name, arguments))
            if name == 'hub_infrastructure_get':
                older = [{
                    'probe_id': 'app-readiness', 'source_label': 'Production application readiness',
                    'state': 'stale', 'observed_at': '2026-10-20T11:50:00+00:00',
                    'valid_until': '2026-10-20T11:52:00+00:00',
                }] if arguments['device_id'] == 'ledge-top-ops' else [{
                    'probe_id': 'other-probe', 'source_label': 'Unrelated probe',
                    'state': 'stale', 'observed_at': '2026-10-20T11:50:00+00:00',
                    'valid_until': '2026-10-20T11:52:00+00:00',
                }, {
                    'probe_id': 'unknown-probe', 'source_label': None, 'state': 'unknown',
                    'observed_at': None, 'valid_until': None,
                }]
                return SimpleNamespace(isError=False, structuredContent={
                    'device': {'id': arguments['device_id'], 'retired': False, 'observations': older},
                })
            observation = dict(arguments['payload'])
            observation['state'] = {'healthy': 'ok', 'unhealthy': 'failed', 'unknown': 'unknown'}[
                observation.pop('status')]
            return SimpleNamespace(isError=False, structuredContent={
                'device': {'id': arguments['device_id'], 'retired': False, 'observations': [observation]},
            })

        self.assertEqual(await observer.publish(reports.values(), call_tool), set(reports))
        self.assertEqual(calls, [call for key, r in reports.items() for call in (
            ('hub_infrastructure_get', {'device_id': key}),
            ('hub_infrastructure_probe_record', {'device_id': key, 'payload': r.probe}),
        )])

    async def test_newer_or_uncertain_registry_read_never_allows_a_write(self):
        observer, reports = await self.exercise()
        report = reports['ledge-top-ops']
        assert report.probe is not None
        observation = {k: v for k, v in report.probe.items() if k != 'status'} | {'state': 'ok'}
        unrelated = observation | {'probe_id': 'other-probe'}
        device = {'id': 'ledge-top-ops', 'retired': False}
        for read in (
            None,
            device | {'id': 'wrong-device', 'observations': []},
            device | {'retired': True, 'observations': []},
            device | {'observations': [None]},
            device | {'observations': [observation, observation]},
            device | {'observations': [observation | {'observed_at': None}]},
            device | {'observations': [observation | {'observed_at': '2026-10-20T11:59:31+00:00'}]},
            device | {'observations': [observation | {'state': 'failed'}]},
            device | {'observations': [observation | {'observed_at': '2026-10-20T06:59:30-05:00'}]},
            device | {'observations': [{'probe_id': 'other-probe'}]},
            device | {'observations': [unrelated | {'state': 'healthy'}]},
            device | {'observations': [unrelated | {'source_label': ' '}]},
            device | {'observations': [unrelated | {'valid_until': unrelated['observed_at']}]},
            device | {'observations': [unrelated | {'observed_at': '2026-10-20T11:59:30'}]},
            device | {'observations': [unrelated | {'state': 'unknown', 'source_label': None}]},
        ):
            with self.subTest(read=read):
                calls = []

                async def call_tool(name, arguments):
                    calls.append((name, arguments))
                    return SimpleNamespace(isError=read is None, structuredContent={'device': read})

                self.assertEqual(await observer.publish([report], call_tool), set())
                self.assertEqual(calls, [('hub_infrastructure_get', {'device_id': 'ledge-top-ops'})])

    async def test_missing_stale_failed_and_ambiguous_samples_never_certify_health(self):
        def change(fixtures):
            fixtures[UP_QUERY][0]['values'] = [[STAMP, '0']]
            fixtures[PRESENCE_QUERY][0]['value'][1] = '0'
            fixtures[UP_QUERY][1]['values'] = [[NOW.timestamp() - 121, '1']]
            fixtures[VOLUME_QUERY].clear()

        _, reports = await self.exercise(change)
        self.assertEqual(reports['ledge-top-ops'].probe['status'], 'unknown')
        self.assertEqual(reports['ledge-top-ops'].reason, 'scrape_failed')
        self.assertIsNone(reports['other-service'].probe)
        self.assertEqual(reports['other-service'].reason, 'stale')
        self.assertEqual(reports['longhorn-hub-state'].probe['status'], 'unknown')

        def ambiguous(fixtures):
            fixtures[WORKLOAD_QUERY].append(sample('production-readiness', 'ledge-top-ops', 1))
            fixtures[VOLUME_QUERY] = None
            fixtures[UP_QUERY][1]['metric']['eh_environment'] = 'staging'

        _, reports = await self.exercise(ambiguous)
        self.assertEqual(reports['ledge-top-ops'].probe['status'], 'unknown')
        self.assertIsNone(reports['other-service'].probe)
        self.assertIsNone(reports['longhorn-hub-state'].probe)
        self.assertEqual(reports['longhorn-hub-state'].reason, 'source_unavailable')

    async def test_removed_target_with_recent_good_history_is_not_observed(self):
        _, reports = await self.exercise(lambda fixtures: fixtures[PRESENCE_QUERY].pop(0))
        self.assertIsNone(reports['ledge-top-ops'].probe)
        self.assertEqual(reports['ledge-top-ops'].reason, 'scrape_unobserved')
        self.assertEqual(reports['other-service'].probe, {
            'probe_id': 'app-readiness', 'source_label': 'Production application readiness',
            'status': 'unhealthy', 'observed_at': '2026-10-20T11:59:30+00:00',
            'valid_until': '2026-10-20T12:01:30+00:00',
        })

    async def test_unavailable_or_ambiguous_instant_presence_fails_closed(self):
        _, reports = await self.exercise(lambda fixtures: fixtures.update({PRESENCE_QUERY: None}))
        self.assertTrue(all(r.probe is None and r.reason == 'source_unavailable' for r in reports.values()))
        _, reports = await self.exercise(lambda fixtures: fixtures[PRESENCE_QUERY].append(
            fixtures[PRESENCE_QUERY][0]))
        self.assertIsNone(reports['ledge-top-ops'].probe)

    async def test_instant_presence_requires_the_requested_millisecond(self):
        now = NOW.replace(microsecond=123600)

        def vector_times(fixtures):
            # Prometheus rounds the requested .123600 seconds to .124 in its vector.
            for row, offset in zip(fixtures[PRESENCE_QUERY], (.123, .124, .1241), strict=True):
                row['value'][0] = NOW.timestamp() + offset

        _, reports = await self.exercise(vector_times, now=now)
        for device in ('ledge-top-ops', 'longhorn-hub-state'):
            with self.subTest(device=device):
                self.assertIsNone(reports[device].probe)
                self.assertEqual(reports[device].reason, 'scrape_unobserved')
        self.assertEqual(reports['other-service'].probe, {
            'probe_id': 'app-readiness', 'source_label': 'Production application readiness',
            'status': 'unhealthy', 'observed_at': '2026-10-20T11:59:30+00:00',
            'valid_until': '2026-10-20T12:01:30+00:00',
        })

    @unittest.skipUnless(find_spec('mcp') and find_spec('engineering_hub'),
                         'requires the project locked runtime; no installation via system Python')
    async def test_real_unified_mcp_records_production_fixture_through_private_listener(self):
        await self.exercise_real_mcp()

    @unittest.skipUnless(find_spec('mcp') and find_spec('engineering_hub'),
                         'requires the project locked runtime; no installation via system Python')
    async def test_real_unified_mcp_reconciles_a_commit_after_response_loss(self):
        await self.exercise_real_mcp(lose_response=True)

    async def exercise_real_mcp(self, *, lose_response=False):
        import httpx
        from agent_message_bus.auth import AuthSettings
        from agent_message_bus.database import MessageRepository
        from engineering_hub.app import Settings
        from engineering_hub.auth import AuthConfig
        from engineering_hub.frontends import HubFrontends
        from engineering_hub.unified_app import create_unified_app

        observer = self.observer()
        config = replace(observer.load_config(K3S / 'observations.yaml'), enabled=True)
        fixture = prometheus_fixture()
        real_client = httpx.AsyncClient
        requests = []
        tools = []
        dropped = False
        evaluation_time = datetime.now(timezone.utc).replace(microsecond=123600)

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return evaluation_time.astimezone(tz)

        class HubTransport(httpx.ASGITransport):
            async def handle_async_request(self, request):
                nonlocal dropped
                body = json.loads(request.content) if request.method == 'POST' else {}
                response = await super().handle_async_request(request)
                if body.get('method') == 'tools/call':
                    name = body['params']['name']
                    device = body['params']['arguments']['device_id']
                    tools.append((name, device))
                    if lose_response and not dropped and name == 'hub_infrastructure_probe_record':
                        await response.aclose()
                        dropped = True
                        raise httpx.ReadError('synthetic loss after commit', request=request)
                return response

        def prometheus(request):
            requests.append(request)
            self.assertNotIn('Authorization', request.headers)
            self.assertEqual(request.url.path, '/api/v1/query')
            query = request.url.params['query']
            series = fixture[query]
            evaluation = float(request.url.params['time'])
            self.assertEqual(evaluation, evaluation_time.timestamp())
            if query == PRESENCE_QUERY:
                shape = 'vector'
                rows = [dict(row, value=[int(evaluation) + .124, row['value'][1]]) for row in series]
            else:
                shape = 'matrix'
                rows = [dict(row, values=[[int(evaluation) - 30, row['values'][0][1]]]) for row in series]
            raw = json.dumps({'status': 'success', 'data': {
                'resultType': shape, 'result': rows,
            }}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(raw))

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / 'infrastructure.json'
            registry.write_text(json.dumps({'schema_version': 1, 'enabled': True, 'principals': [
                {'kind': 'human', 'identity': 'human:42', 'capabilities': ['read', 'device_write']},
                {'kind': 'agent', 'identity': 'hermes', 'capabilities': ['read', 'probe_write']},
            ]}))
            registry.chmod(0o600)
            token = 'fixture-observer-hermes'
            source_ip = '192.0.2.20'
            settings = Settings(root / 'hub.sqlite3', AuthSettings(token, 'fixture-codex',
                                allowed_ips=frozenset({source_ip})),
                                AuthConfig('https://hub.example.test', human_auth_mode='cloudflare_access',
                                           cloudflare_issuer='https://fixture.cloudflareaccess.com',
                                           cloudflare_audience='a' * 64,
                                           cloudflare_allowed_emails=('operator@example.test',)),
                                agent_allowed_hosts=('192.0.2.81:8770',), infrastructure_config_path=registry)
            bus = root / 'agent-message-bus'
            (bus / 'files').mkdir(parents=True)
            (bus / 'audit.jsonl').touch()
            MessageRepository(bus / 'messages.sqlite3')
            app = create_unified_app(settings, bus_paths={'AGENT_BUS_DB': bus / 'messages.sqlite3',
                                     'AGENT_BUS_AUDIT': bus / 'audit.jsonl', 'AGENT_BUS_FILE_ROOT': bus / 'files'})
            pair = HubFrontends(app)
            service = app.state.infrastructure.service
            for target in config.targets:
                service.upsert_device('human:42', {'id': target.device_id, 'name': target.device_id,
                                      'addresses': [], 'role': 'Fixture'}, expected_revision=0)

            def client(**options):
                self.assertFalse(options['trust_env'])
                self.assertFalse(options['follow_redirects'])
                if options.get('base_url') == config.prometheus:
                    transport = httpx.MockTransport(prometheus)
                else:
                    self.assertEqual(options['headers'], {'Authorization': 'Bearer ' + token})
                    transport = HubTransport(app=pair.agents, client=(source_ip, 12345))
                return real_client(transport=transport, **options)

            async with pair.lifespan():
                stdout = io.StringIO()
                with (patch('httpx.AsyncClient', side_effect=client),
                      patch.object(observer, 'datetime', FixedClock), redirect_stdout(stdout)):
                    if lose_response:
                        with self.assertRaises(ExceptionGroup) as failure:
                            await observer.observe(config, token, read_only=False)
                        self.assertIsNotNone(failure.exception.subgroup(httpx.ReadError))
                        self.assertTrue(dropped)
                        self.assertEqual(service.get_device('hermes', 'ledge-top-ops')['device'][
                            'observations'][0]['state'], 'ok')
                        requests.clear()
                        stdout.truncate(0)
                        stdout.seek(0)
                    status = await observer.observe(config, token, read_only=False)
                self.assertEqual(tools.count(('hub_infrastructure_probe_record', 'ledge-top-ops')), 1)
                self.assertCountEqual([request.url.params['query'] for request in requests],
                                      (UP_QUERY, WORKLOAD_QUERY, VOLUME_QUERY, PRESENCE_QUERY))
                self.assertEqual(len({request.url.params['time'] for request in requests}), 1)
                self.assertEqual({t.device_id: service.get_device('hermes', t.device_id)['device'][
                    'observations'][0]['state'] for t in config.targets}, {
                    'ledge-top-ops': 'ok', 'other-service': 'failed', 'longhorn-hub-state': 'failed',
                })
            receipts = [json.loads(line) for line in stdout.getvalue().splitlines() if 'write_confirmed' in line]
            self.assertEqual(status, 0, receipts)
            self.assertEqual({r['device_id'] for r in receipts if r['write_confirmed']},
                             {target.device_id for target in config.targets})

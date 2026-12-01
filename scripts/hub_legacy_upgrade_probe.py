"""Standard-library probe run inside the disposable packaged Hub container."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener


MESSAGE_COLUMNS = (
    "id, sender, recipient, message_type, priority, body_json, status, correlation_id, "
    "requires_user_approval, created_at, claimed_by, claim_expires_at, acknowledged_at, "
    "rejected_at, rejection_reason"
)
ROWS = {
    'messages': f'SELECT {MESSAGE_COLUMNS} FROM messages ORDER BY id',
    'files': 'SELECT path,size,sha256,content_type,created_at,updated_at FROM files ORDER BY path',
    'knowledge': (
        'SELECT project,path,title,content,version,sha256,created_by,updated_by,created_at,updated_at '
        'FROM knowledge ORDER BY project,path'
    ),
}
COUNTS = {'messages': 4, 'files': 1, 'knowledge': 1}


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':')).encode()).hexdigest()


def capture(database, *, migrated):
    """Record fixed fixture row digests and the SQL definitions on a read-only connection."""
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
        db.execute('PRAGMA query_only = ON')
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'Fixture integrity check failed')
        require(not db.execute('PRAGMA foreign_key_check').fetchall(), 'Fixture foreign key check failed')
        schema = dict(db.execute('SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name'))
        messages = schema['messages']
        columns = {row[1]: row[4] for row in db.execute('PRAGMA table_info(messages)')}
        indexes = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='index' "
                                  "AND tbl_name='messages' AND sql IS NOT NULL ORDER BY name"))
        rows = {}
        for table, query in ROWS.items():
            records = db.execute(query).fetchall()
            require(len(records) == COUNTS[table], 'Historical sentinel count changed')
            rows[table] = {'count': len(records), 'sha256': digest(records)}
        require('idx_messages_custom' in indexes, 'Historical custom index missing')
        result = {'message_sql': messages, 'indexes': indexes, 'schema_sha256': digest(schema),
                  'rows': rows, 'integrity': 'ok', 'foreign_keys': 'ok'}
        if not migrated:
            require(messages.count("IN ('hermes', 'codex')") == 2, 'Historical agent checks missing')
            require(not {'in_reply_to', 'hop_count'} & columns.keys(), 'Fixture already has new columns')
            require('idx_messages_in_reply_to' not in indexes and 'message_delivery_sequence' not in schema,
                    'Fixture already has new indexes or delivery sequence')
            return result

        require(messages.count("IN ('hermes', 'codex', 'claude')") == 2, 'Agent checks were not migrated')
        require({'in_reply_to', 'hop_count'} <= columns.keys()
                and columns['in_reply_to'] is None and columns['hop_count'] == '0', 'Reply column defaults changed')
        require(db.execute('PRAGMA index_info(idx_messages_in_reply_to)').fetchall() == [
            (0, list(columns).index('in_reply_to'), 'in_reply_to')
        ], 'Reply index missing or incorrect')
        require(db.execute('SELECT in_reply_to, hop_count FROM messages').fetchall()
                == [(None, 0)] * COUNTS['messages'], 'Migrated reply defaults changed')
        expected_ids = [row[0] for row in db.execute('SELECT id FROM messages ORDER BY created_at, id')]
        sequence = db.execute('SELECT seq, message_id FROM message_delivery_sequence ORDER BY seq').fetchall()
        require(sequence == list(enumerate(expected_ids, 1)), 'Delivery sequence was not backfilled in order')
        high_water = db.execute("SELECT seq FROM sqlite_sequence WHERE name='message_delivery_sequence'").fetchone()
        require(high_water == (len(sequence),), 'Delivery sequence high-water changed')
        result['delivery'] = {'count': len(sequence), 'sha256': digest(sequence), 'high_water': high_water[0],
                              'sql': schema['message_delivery_sequence']}
        return result


def seed(root, sql):
    database = root / 'legacy' / 'messages.sqlite3'
    require(not (root / 'hub.sqlite3').exists(), 'Fixture Hub database already exists')
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(sql)
    return capture(database, migrated=False)


def health(commit):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 20
    for port in (8770, 8765):
        request = Request(f'http://127.0.0.1:{port}/health', headers={'Host': 'hub.ledgetoptechnologies.com'})
        while True:
            try:
                with opener.open(request, timeout=1) as response:
                    state = json.load(response)
                    if response.status == 200 and state.get('ok') is True:
                        break
            except (OSError, ValueError):
                pass
            require(time.monotonic() < deadline, 'Synthetic Hub readiness expired')
            time.sleep(.1)
        require(state.get('build_commit') == commit and state.get('service') == 'engineering-hub-control'
                and state.get('bus', {}).get('push', {}).get('state') == 'healthy',
                'Packaged Hub health identity did not match')
    return {'build_commit': commit, 'agent_ports': [8770, 8765], 'bus_push': 'healthy'}


if __name__ == '__main__':
    require(os.getuid() == os.getgid() == 568, 'Fixture container identity changed')
    stage, argument = sys.argv[1:]
    root = Path('/var/lib/hub')
    if stage == 'seed':
        print(json.dumps({'stage': stage, 'database': seed(root, argument),
                          'fixture_sha256': hashlib.sha256(argument.encode()).hexdigest()}))
    else:
        require(stage in {'cutover', 'recreate'}, 'Unknown historical fixture stage')
        service = health(argument)
        print(json.dumps({'stage': stage, 'health': service,
                          'database': capture(root / 'legacy' / 'messages.sqlite3', migrated=True)}))

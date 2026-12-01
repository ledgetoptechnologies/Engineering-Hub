-- Historical schema and synthetic rows from test_database.py at blob
-- 103ad2676e528ca96be290c35dd85874d51a7b40.
CREATE TABLE messages (
    id TEXT PRIMARY KEY,
    sender TEXT NOT NULL CHECK (sender IN ('hermes', 'codex')),
    recipient TEXT NOT NULL CHECK (recipient IN ('hermes', 'codex')),
    message_type TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    body_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'claimed', 'acknowledged', 'rejected')),
    correlation_id TEXT,
    requires_user_approval INTEGER NOT NULL DEFAULT 0 CHECK (requires_user_approval IN (0, 1)),
    created_at TEXT NOT NULL,
    claimed_by TEXT,
    claim_expires_at TEXT,
    acknowledged_at TEXT,
    rejected_at TEXT,
    rejection_reason TEXT
);
CREATE INDEX idx_messages_recipient_status_created ON messages (recipient, status, created_at);
CREATE INDEX idx_messages_claim_expiry ON messages (status, claim_expires_at);
CREATE INDEX idx_messages_retention ON messages (status, acknowledged_at, rejected_at);
CREATE INDEX idx_messages_custom ON messages (message_type, created_at DESC);
CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
    content_type TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE knowledge (project TEXT NOT NULL, path TEXT NOT NULL, title TEXT NOT NULL,
    content TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL,
    created_by TEXT NOT NULL, updated_by TEXT NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, PRIMARY KEY (project, path));

INSERT INTO messages
    (id, sender, recipient, message_type, body_json, status, correlation_id, created_at,
     claimed_by, claim_expires_at, acknowledged_at, rejected_at, rejection_reason)
VALUES
    ('pending', 'hermes', 'codex', 'legacy', '{}', 'pending', 'trace-pending',
     '2024-01-01T00:00:00Z', NULL, NULL, NULL, NULL, NULL),
    ('claimed', 'hermes', 'codex', 'legacy', '{}', 'claimed', 'trace-claimed',
     '2024-01-02T00:00:00Z', 'codex', '2024-01-02T00:10:00Z', NULL, NULL, NULL),
    ('acked', 'codex', 'hermes', 'legacy', '{}', 'acknowledged', 'trace-acked',
     '2024-01-03T00:00:00Z', 'hermes', NULL, '2024-01-03T00:01:00Z', NULL, NULL),
    ('rejected', 'codex', 'hermes', 'legacy', '{}', 'rejected', 'trace-rejected',
     '2024-01-04T00:00:00Z', 'hermes', NULL, NULL, '2024-01-04T00:02:00Z', 'kept reason');
INSERT INTO files VALUES ('kept.txt', 4, 'digest', 'text/plain', 'created', 'updated');
INSERT INTO knowledge VALUES ('project', 'notes.md', 'Notes', 'content', 3,
    'knowledge-digest', 'hermes', 'codex', 'k-created', 'k-updated');

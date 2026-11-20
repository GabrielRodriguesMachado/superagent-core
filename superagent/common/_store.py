import json
import re
import sqlite3
from pathlib import Path

from ._config import SuperagentError

SCHEMA_VERSION = 57


SCHEMA_V1 = """
BEGIN;
CREATE TABLE source_state (
    repository TEXT PRIMARY KEY,
    baseline TEXT NOT NULL,
    cursor TEXT NOT NULL,
    next_poll_at TEXT
);
CREATE TABLE conversations (
    url TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    number INTEGER NOT NULL,
    is_pull_request INTEGER CHECK (is_pull_request IN (0, 1))
);
CREATE TABLE triggers (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline')),
    CHECK ((decision = 'candidate' AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
PRAGMA user_version = 1;
COMMIT;
"""


MIGRATION_V2 = """
BEGIN IMMEDIATE;
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    conversation_url TEXT NOT NULL UNIQUE REFERENCES conversations(url),
    trigger_id TEXT NOT NULL REFERENCES triggers(identity),
    thread_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE effects (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind = 'spawn'),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
PRAGMA user_version = 2;
COMMIT;
"""


MIGRATION_V3 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN pending_command TEXT;
ALTER TABLE effects ADD COLUMN retry_requested_by TEXT;
ALTER TABLE effects ADD COLUMN retry_requested_at TEXT;
CREATE TABLE plan_revisions (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    revision INTEGER NOT NULL,
    interaction_id TEXT NOT NULL,
    plan TEXT NOT NULL,
    approval_state TEXT CHECK (approval_state IN ('inflight', 'accepted', 'uncertain')),
    approver TEXT,
    approval_requested_at TEXT,
    receipt TEXT,
    error TEXT,
    PRIMARY KEY (task_id, revision),
    UNIQUE (task_id, interaction_id)
);
PRAGMA user_version = 3;
COMMIT;
"""


MIGRATION_V4 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v4 (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT
);
INSERT INTO effects_v4 SELECT * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v4 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE TABLE effect_triggers (
    trigger_id TEXT PRIMARY KEY REFERENCES triggers(identity),
    effect_id TEXT NOT NULL REFERENCES effects(id)
);
INSERT INTO effect_triggers
    SELECT tasks.trigger_id, effects.id FROM tasks JOIN effects ON effects.task_id = tasks.id;
PRAGMA user_version = 4;
COMMIT;
"""


MIGRATION_V5 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN pr_number INTEGER;
ALTER TABLE tasks ADD COLUMN last_delivered_commit TEXT;
CREATE TABLE effects_v5 (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v5 (id, task_id, kind, state, machine, receipt, error, created_at,
                       updated_at, retry_requested_by, retry_requested_at)
    SELECT * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v5 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
PRAGMA user_version = 5;
COMMIT;
"""


MIGRATION_V6 = """
BEGIN IMMEDIATE;
CREATE TABLE file_change_approvals (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    interaction_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    pending INTEGER NOT NULL CHECK (pending IN (0, 1)),
    approved_revision INTEGER,
    approved_at TEXT,
    receipt TEXT,
    error TEXT,
    PRIMARY KEY (task_id, interaction_id),
    FOREIGN KEY (task_id, approved_revision) REFERENCES plan_revisions(task_id, revision)
);
PRAGMA user_version = 6;
COMMIT;
"""


MIGRATION_V7 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN approval TEXT NOT NULL DEFAULT 'before_code'
    CHECK (approval IN ('before_code', 'at_pr'));
ALTER TABLE tasks ADD COLUMN last_evaluated_turn_seq INTEGER;
PRAGMA user_version = 7;
COMMIT;
"""


MIGRATION_V8 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN closed_at TEXT;
ALTER TABLE tasks ADD COLUMN closed_reason TEXT CHECK (closed_reason IN ('merged', 'closed'));
ALTER TABLE effects ADD COLUMN tell_plan INTEGER CHECK (tell_plan IN (0, 1));
UPDATE effects SET tell_plan = (
    SELECT approval = 'before_code' FROM tasks WHERE tasks.id = effects.task_id
) WHERE kind = 'tell';
CREATE TABLE triggers_v8 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision = 'candidate' AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v8 (identity, kind, external_id, conversation_url, author, title, body, created_at, decision, reason)
    SELECT * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v8 RENAME TO triggers;
PRAGMA user_version = 8;
COMMIT;
"""


MIGRATION_V9 = """
BEGIN IMMEDIATE;
CREATE TABLE triggers_v9 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed', 'plan_approval')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision = 'candidate' AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v9 SELECT * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v9 RENAME TO triggers;
PRAGMA user_version = 9;
COMMIT;
"""


MIGRATION_V10 = """
BEGIN IMMEDIATE;
CREATE TABLE triggers_v10 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored', 'router_pending')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed', 'plan_approval', 'router_grouped', 'router_ask', 'router_ignore', 'router_invalid')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision IN ('candidate', 'router_pending') AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v10 SELECT * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v10 RENAME TO triggers;
CREATE TABLE router_decisions (
    id TEXT PRIMARY KEY,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    action TEXT NOT NULL CHECK (action IN ('start_task', 'ask', 'ignore', 'invalid')),
    reason TEXT,
    question TEXT,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    error TEXT,
    receipt TEXT,
    publication_error TEXT,
    CHECK ((action = 'invalid' AND error IS NOT NULL) OR
           (action != 'invalid' AND reason IS NOT NULL AND error IS NULL)),
    CHECK ((action = 'ask' AND question IS NOT NULL) OR (action != 'ask' AND question IS NULL))
);
CREATE TABLE router_decision_events (
    trigger_id TEXT PRIMARY KEY REFERENCES triggers(identity),
    decision_id TEXT NOT NULL REFERENCES router_decisions(id)
);
PRAGMA user_version = 10;
COMMIT;
"""


MIGRATION_V11 = """
BEGIN IMMEDIATE;
CREATE TABLE watchdog_occurrences (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    reason TEXT NOT NULL CHECK (reason IN ('thread_error', 'pending_command', 'uncertain_effect')),
    first_seen_at TEXT NOT NULL,
    closed_at TEXT,
    details TEXT NOT NULL,
    effect_id TEXT REFERENCES effects(id)
);
CREATE UNIQUE INDEX one_open_watchdog_reason ON watchdog_occurrences(task_id, reason)
    WHERE closed_at IS NULL;
PRAGMA user_version = 11;
COMMIT;
"""


MIGRATION_V12 = """
BEGIN IMMEDIATE;
CREATE TABLE worker_summaries (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    turn_seq INTEGER NOT NULL,
    effect_id TEXT NOT NULL UNIQUE REFERENCES effects(id),
    final_text TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'done')),
    model TEXT,
    attempted_at TEXT,
    summary TEXT,
    error TEXT,
    PRIMARY KEY (task_id, turn_seq)
);
PRAGMA user_version = 12;
COMMIT;
"""


MIGRATION_V13 = """
BEGIN IMMEDIATE;
CREATE TABLE memory_calls (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    model TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'done', 'error', 'failed')),
    accepted TEXT NOT NULL DEFAULT '[]',
    discarded TEXT NOT NULL DEFAULT '[]',
    error TEXT
);
CREATE INDEX memory_calls_task ON memory_calls(task_id);
CREATE TABLE repository_notes (
    id TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    text TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    created_at TEXT NOT NULL
);
CREATE TABLE note_deletions (
    note_id TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    text TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    requester TEXT NOT NULL,
    deleted_at TEXT NOT NULL
);
PRAGMA user_version = 13;
COMMIT;
"""


MIGRATION_V14 = """
BEGIN IMMEDIATE;
CREATE TABLE tasks_v14 (
    id TEXT PRIMARY KEY,
    conversation_url TEXT NOT NULL UNIQUE REFERENCES conversations(url),
    trigger_id TEXT NOT NULL REFERENCES triggers(identity),
    thread_id TEXT,
    created_at TEXT NOT NULL,
    pending_command TEXT,
    pr_number INTEGER,
    last_delivered_commit TEXT,
    approval TEXT NOT NULL DEFAULT 'before_code' CHECK (approval IN ('before_code', 'at_pr')),
    last_evaluated_turn_seq INTEGER,
    closed_at TEXT,
    closed_reason TEXT CHECK (closed_reason IN ('merged', 'closed', 'issue_closed'))
);
INSERT INTO tasks_v14 SELECT * FROM tasks ORDER BY rowid;
DROP TABLE tasks;
ALTER TABLE tasks_v14 RENAME TO tasks;
PRAGMA user_version = 14;
COMMIT;
"""


MIGRATION_V15 = """
BEGIN IMMEDIATE;
ALTER TABLE router_decisions ADD COLUMN publication_required INTEGER NOT NULL DEFAULT 0
    CHECK (publication_required IN (0, 1));
UPDATE router_decisions SET publication_required = 1 WHERE action = 'ask';
CREATE TABLE router_decision_events_v15 (
    trigger_id TEXT NOT NULL REFERENCES triggers(identity),
    decision_id TEXT NOT NULL REFERENCES router_decisions(id),
    PRIMARY KEY (trigger_id, decision_id)
);
INSERT INTO router_decision_events_v15 SELECT * FROM router_decision_events ORDER BY rowid;
DROP TABLE router_decision_events;
ALTER TABLE router_decision_events_v15 RENAME TO router_decision_events;
CREATE TABLE router_requeues (
    id TEXT PRIMARY KEY,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    event_ids TEXT NOT NULL,
    requester TEXT NOT NULL,
    created_at TEXT NOT NULL
);
PRAGMA user_version = 15;
COMMIT;
"""


MIGRATION_V16 = """
BEGIN IMMEDIATE;
ALTER TABLE router_decisions ADD COLUMN input_tokens INTEGER;
ALTER TABLE router_decisions ADD COLUMN output_tokens INTEGER;
ALTER TABLE worker_summaries ADD COLUMN input_tokens INTEGER;
ALTER TABLE worker_summaries ADD COLUMN output_tokens INTEGER;
ALTER TABLE memory_calls ADD COLUMN input_tokens INTEGER;
ALTER TABLE memory_calls ADD COLUMN output_tokens INTEGER;
PRAGMA user_version = 16;
COMMIT;
"""


MIGRATION_V17 = """
BEGIN IMMEDIATE;
CREATE TABLE plan_revisions_v17 (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    revision INTEGER NOT NULL,
    interaction_id TEXT,
    plan TEXT NOT NULL,
    approval_state TEXT CHECK (approval_state IN ('inflight', 'accepted', 'uncertain')),
    approver TEXT,
    approval_requested_at TEXT,
    receipt TEXT,
    error TEXT,
    turn_seq INTEGER,
    approval_effect_id TEXT UNIQUE REFERENCES effects(id),
    PRIMARY KEY (task_id, revision),
    UNIQUE (task_id, interaction_id),
    UNIQUE (task_id, turn_seq),
    CHECK ((interaction_id IS NOT NULL AND turn_seq IS NULL) OR
           (interaction_id IS NULL AND turn_seq IS NOT NULL))
);
INSERT INTO plan_revisions_v17
    SELECT *, NULL, NULL FROM plan_revisions ORDER BY rowid;
DROP TABLE plan_revisions;
ALTER TABLE plan_revisions_v17 RENAME TO plan_revisions;
PRAGMA user_version = 17;
COMMIT;
"""


MIGRATION_V18 = """
BEGIN IMMEDIATE;
CREATE TABLE triggers_v18 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored', 'router_pending')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed', 'plan_approval', 'router_grouped', 'router_ask', 'router_ignore', 'router_invalid', 'unowned_pr')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision IN ('candidate', 'router_pending') AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v18 SELECT * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v18 RENAME TO triggers;
PRAGMA user_version = 18;
COMMIT;
"""


MIGRATION_V19 = """
BEGIN IMMEDIATE;
CREATE TABLE watchdog_occurrences_v19 (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    reason TEXT NOT NULL CHECK (reason IN ('thread_error', 'pending_command', 'uncertain_effect', 'pending_plan', 'stale_pr')),
    first_seen_at TEXT NOT NULL,
    closed_at TEXT,
    details TEXT NOT NULL,
    effect_id TEXT REFERENCES effects(id)
);
INSERT INTO watchdog_occurrences_v19 SELECT * FROM watchdog_occurrences;
DROP TABLE watchdog_occurrences;
ALTER TABLE watchdog_occurrences_v19 RENAME TO watchdog_occurrences;
CREATE UNIQUE INDEX one_open_watchdog_reason ON watchdog_occurrences(task_id, reason)
    WHERE closed_at IS NULL;
PRAGMA user_version = 19;
COMMIT;
"""


MIGRATION_V20 = """
BEGIN IMMEDIATE;
DROP INDEX one_open_watchdog_reason;
CREATE UNIQUE INDEX one_open_watchdog_reason ON watchdog_occurrences(task_id, reason)
    WHERE closed_at IS NULL AND reason != 'uncertain_effect';
PRAGMA user_version = 20;
COMMIT;
"""


MIGRATION_V21 = """
BEGIN IMMEDIATE;
CREATE TABLE router_failures (
    id TEXT PRIMARY KEY,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    error TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER
);
PRAGMA user_version = 21;
COMMIT;
"""


MIGRATION_V22 = """
BEGIN IMMEDIATE;
ALTER TABLE memory_calls ADD COLUMN evicted TEXT NOT NULL DEFAULT '[]';
PRAGMA user_version = 22;
COMMIT;
"""


MIGRATION_V23 = """
BEGIN IMMEDIATE;
CREATE TABLE triggers_v23 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure', 'pr_conflict')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored', 'router_pending')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed', 'plan_approval', 'router_grouped', 'router_ask', 'router_ignore', 'router_invalid', 'unowned_pr')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision IN ('candidate', 'router_pending') AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v23 SELECT * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v23 RENAME TO triggers;
PRAGMA user_version = 23;
COMMIT;
"""


MIGRATION_V24 = """
BEGIN IMMEDIATE;
ALTER TABLE router_failures ADD COLUMN publication_required INTEGER NOT NULL DEFAULT 0
    CHECK (publication_required IN (0, 1));
ALTER TABLE router_failures ADD COLUMN receipt TEXT;
ALTER TABLE router_failures ADD COLUMN publication_error TEXT;
PRAGMA user_version = 24;
COMMIT;
"""


MIGRATION_V25 = """
BEGIN IMMEDIATE;
CREATE TABLE webhook_deliveries (
    sequence INTEGER PRIMARY KEY,
    delivery_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    repository TEXT NOT NULL,
    payload TEXT,
    received_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'processed', 'failed')),
    CHECK ((state = 'pending' AND payload IS NOT NULL) OR (state != 'pending' AND payload IS NULL))
);
PRAGMA user_version = 25;
COMMIT;
"""


MIGRATION_V26 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN pr_read_pending INTEGER NOT NULL DEFAULT 0
    CHECK (pr_read_pending IN (0, 1));
PRAGMA user_version = 26;
COMMIT;
"""


MIGRATION_V27 = """
BEGIN IMMEDIATE;
ALTER TABLE webhook_deliveries ADD COLUMN error TEXT;
PRAGMA user_version = 27;
COMMIT;
"""


MIGRATION_V28 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN thread_archived_at TEXT;
PRAGMA user_version = 28;
COMMIT;
"""


MIGRATION_V29 = """
BEGIN IMMEDIATE;
CREATE TABLE watchdog_occurrences_v29 (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    reason TEXT NOT NULL CHECK (reason IN ('thread_error', 'pending_command', 'uncertain_effect', 'pending_plan', 'stale_pr', 'pr_head_diverged')),
    first_seen_at TEXT NOT NULL,
    closed_at TEXT,
    details TEXT NOT NULL,
    effect_id TEXT REFERENCES effects(id)
);
INSERT INTO watchdog_occurrences_v29 SELECT * FROM watchdog_occurrences;
DROP TABLE watchdog_occurrences;
ALTER TABLE watchdog_occurrences_v29 RENAME TO watchdog_occurrences;
CREATE UNIQUE INDEX one_open_watchdog_reason ON watchdog_occurrences(task_id, reason)
    WHERE closed_at IS NULL AND reason != 'uncertain_effect';
PRAGMA user_version = 29;
COMMIT;
"""


MIGRATION_V30 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v30 (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v30 SELECT * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v30 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE TABLE read_threads (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    type TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    commit_sha TEXT NOT NULL,
    base_sha TEXT,
    pr_number INTEGER NOT NULL,
    thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    dispatched_at TEXT,
    stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0, 1)),
    result TEXT,
    error TEXT,
    thread_archived_at TEXT,
    UNIQUE (task_id, type)
);
PRAGMA user_version = 30;
COMMIT;
"""


MIGRATION_V31 = """
BEGIN IMMEDIATE;
CREATE TABLE read_threads_v31 (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    type TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    commit_sha TEXT NOT NULL,
    base_sha TEXT,
    pr_number INTEGER NOT NULL,
    thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    dispatched_at TEXT,
    stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0, 1)),
    result TEXT,
    error TEXT,
    thread_archived_at TEXT,
    requester TEXT,
    focus TEXT,
    previous_id TEXT REFERENCES read_threads(effect_id)
);
INSERT INTO read_threads_v31 SELECT *, NULL, NULL, NULL FROM read_threads ORDER BY rowid;
DROP TABLE read_threads;
ALTER TABLE read_threads_v31 RENAME TO read_threads;
PRAGMA user_version = 31;
COMMIT;
"""


MIGRATION_V32 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v32 (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    CHECK (task_id IS NOT NULL OR kind = 'read_spawn'),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v32 SELECT * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v32 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE TABLE read_threads_v32 (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    type TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(id),
    commit_sha TEXT,
    base_sha TEXT,
    pr_number INTEGER,
    thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    dispatched_at TEXT,
    stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0, 1)),
    result TEXT,
    error TEXT,
    thread_archived_at TEXT,
    requester TEXT,
    focus TEXT,
    previous_id TEXT REFERENCES read_threads(effect_id),
    repository TEXT,
    request_data TEXT,
    CHECK ((type = 'notes' AND task_id IS NULL AND pr_number IS NULL AND repository IS NOT NULL AND request_data IS NOT NULL)
        OR (type = 'review' AND task_id IS NOT NULL AND pr_number IS NOT NULL AND commit_sha IS NOT NULL))
);
INSERT INTO read_threads_v32 SELECT *, NULL, NULL FROM read_threads ORDER BY rowid;
DROP TABLE read_threads;
ALTER TABLE read_threads_v32 RENAME TO read_threads;
PRAGMA user_version = 32;
COMMIT;
"""


MIGRATION_V33 = """
BEGIN IMMEDIATE;
CREATE TABLE task_records (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    effect_id TEXT NOT NULL REFERENCES read_threads(effect_id),
    data TEXT NOT NULL
);
CREATE TABLE subject_versions (
    repository TEXT NOT NULL,
    slug TEXT NOT NULL,
    effect_id TEXT NOT NULL REFERENCES read_threads(effect_id),
    data TEXT
);
UPDATE read_threads
SET state = 'failed', error = 'Formato do pedido de notas anterior à migração V33.',
    stop_pending = (thread_id IS NOT NULL)
WHERE type = 'notes' AND state IN ('pending', 'running');
PRAGMA user_version = 33;
COMMIT;
"""


MIGRATION_V34 = """
BEGIN IMMEDIATE;
ALTER TABLE router_decisions ADD COLUMN memory TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN memory TEXT NOT NULL DEFAULT '[]';
PRAGMA user_version = 34;
COMMIT;
"""


MIGRATION_V35 = """
BEGIN IMMEDIATE;
ALTER TABLE read_threads ADD COLUMN write_token_hash TEXT;
PRAGMA user_version = 35;
COMMIT;
"""


MIGRATION_V36 = """
BEGIN IMMEDIATE;
UPDATE subject_versions
SET data = json_set(data, '$.issues', (
    SELECT json_group_array(lower(subject_versions.repository) || '#' || value)
    FROM json_each(subject_versions.data, '$.issues')
))
WHERE data IS NOT NULL;
PRAGMA user_version = 36;
COMMIT;
"""


MIGRATION_V37 = """
BEGIN IMMEDIATE;
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    login TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
PRAGMA user_version = 37;
COMMIT;
"""


MIGRATION_V38 = """
BEGIN IMMEDIATE;
ALTER TABLE subject_versions RENAME TO subject_versions_old;
CREATE TABLE subject_versions (
    repository TEXT NOT NULL,
    slug TEXT NOT NULL,
    effect_id TEXT REFERENCES read_threads(effect_id),
    data TEXT,
    author TEXT,
    written_at TEXT,
    reason TEXT
);
INSERT INTO subject_versions (rowid, repository, slug, effect_id, data)
SELECT rowid, repository, slug, effect_id, data FROM subject_versions_old;
DROP TABLE subject_versions_old;
PRAGMA user_version = 38;
COMMIT;
"""


MIGRATION_V39 = """
BEGIN IMMEDIATE;
CREATE TABLE conversations_v39 (
    url TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    number INTEGER,
    is_pull_request INTEGER CHECK (is_pull_request IN (0, 1)),
    channel TEXT NOT NULL DEFAULT 'github' CHECK (channel IN ('github', 'page')),
    CHECK ((channel = 'github' AND number IS NOT NULL) OR
           (channel = 'page' AND number IS NULL AND is_pull_request IS NULL))
);
INSERT INTO conversations_v39 (rowid, url, repository, number, is_pull_request)
    SELECT rowid, url, repository, number, is_pull_request FROM conversations;
DROP TABLE conversations;
ALTER TABLE conversations_v39 RENAME TO conversations;
CREATE TABLE triggers_v39 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure', 'pr_conflict', 'page_request', 'page_message')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored', 'router_pending')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed', 'plan_approval', 'router_grouped', 'router_ask', 'router_ignore', 'router_invalid', 'unowned_pr')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision IN ('candidate', 'router_pending') AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v39 (rowid, identity, kind, external_id, conversation_url, author, title, body,
                          created_at, decision, reason, task_id, path, line)
    SELECT rowid, * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v39 RENAME TO triggers;
CREATE TABLE page_comments (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
PRAGMA user_version = 39;
COMMIT;
"""


MIGRATION_V40 = """
BEGIN IMMEDIATE;
CREATE TABLE task_follows (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    login TEXT NOT NULL,
    following INTEGER NOT NULL CHECK (following IN (0, 1)),
    PRIMARY KEY (task_id, login)
);
CREATE TABLE task_visits (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    login TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (task_id, login)
);
INSERT INTO task_visits (task_id, login, seen_at)
SELECT task_id, login, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now') FROM (
    SELECT tasks.id AS task_id, lower(triggers.author) AS login
    FROM tasks JOIN conversations AS origin ON origin.url = tasks.conversation_url
    JOIN conversations ON lower(conversations.repository) = lower(origin.repository)
        AND (conversations.url = tasks.conversation_url OR conversations.number = tasks.pr_number)
    JOIN triggers ON triggers.conversation_url = conversations.url
    UNION
    SELECT task_id, lower(approver) FROM plan_revisions
    WHERE approver IS NOT NULL
);
PRAGMA user_version = 40;
COMMIT;
"""


MIGRATION_V41 = """
BEGIN IMMEDIATE;
CREATE TABLE conversation_messages (
    id TEXT PRIMARY KEY,
    login TEXT NOT NULL,
    speaker TEXT NOT NULL CHECK (speaker IN ('person', 'agent')),
    text TEXT NOT NULL,
    repository TEXT,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'decided', 'failed')),
    response_to TEXT UNIQUE REFERENCES conversation_messages(id),
    attempted_at TEXT,
    budget_repository TEXT,
    decision TEXT
);
CREATE INDEX conversation_messages_login ON conversation_messages(login, created_at);
CREATE TABLE conversation_links (
    message_id TEXT NOT NULL REFERENCES conversation_messages(id),
    trigger_id TEXT UNIQUE REFERENCES triggers(identity),
    task_id TEXT REFERENCES tasks(id),
    memory TEXT NOT NULL DEFAULT '[]',
    CHECK ((trigger_id IS NOT NULL) != (task_id IS NOT NULL))
);
PRAGMA user_version = 41;
COMMIT;
"""


MIGRATION_V42 = """
BEGIN IMMEDIATE;
CREATE TABLE memory_requests (
    id TEXT PRIMARY KEY,
    login TEXT NOT NULL,
    repository TEXT NOT NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    instruction TEXT NOT NULL,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed')),
    effect_id TEXT UNIQUE REFERENCES read_threads(effect_id),
    version INTEGER,
    result TEXT,
    error TEXT
);
PRAGMA user_version = 42;
COMMIT;
"""


MIGRATION_V43 = """
BEGIN IMMEDIATE;
CREATE TABLE linear_cards (
    message_id TEXT REFERENCES conversation_messages(id),
    trigger_id TEXT REFERENCES triggers(identity),
    identifier TEXT NOT NULL,
    url TEXT NOT NULL,
    data TEXT,
    read_at TEXT,
    CHECK ((message_id IS NOT NULL) != (trigger_id IS NOT NULL)),
    UNIQUE (message_id, identifier),
    UNIQUE (trigger_id, identifier)
);
PRAGMA user_version = 43;
COMMIT;
"""


MIGRATION_V44 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v44 (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    CHECK (task_id IS NOT NULL OR kind = 'read_spawn' OR
           (kind = 'comment' AND json_type(payload, '$.refused_conversation') IS 'text')),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v44 (rowid, id, task_id, kind, state, machine, receipt, error, created_at, updated_at,
    retry_requested_by, retry_requested_at, payload, dedupe_key, depends_on, tell_plan)
    SELECT rowid, * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v44 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
PRAGMA user_version = 44;
COMMIT;
"""


MIGRATION_V45 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v45 (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain', 'rejected')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    CHECK (task_id IS NOT NULL OR kind = 'read_spawn' OR
           (kind = 'comment' AND json_type(payload, '$.refused_conversation') IS 'text')),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v45 (rowid, id, task_id, kind, state, machine, receipt, error, created_at, updated_at,
    retry_requested_by, retry_requested_at, payload, dedupe_key, depends_on, tell_plan)
    SELECT rowid, * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v45 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE TABLE triggers_v45 (
    identity TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'comment', 'pr_comment', 'review_comment', 'review', 'ci_failure', 'pr_conflict', 'pr_branch_advanced', 'page_request', 'page_message')),
    external_id INTEGER NOT NULL,
    conversation_url TEXT NOT NULL REFERENCES conversations(url),
    author TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('candidate', 'ignored', 'router_pending')),
    reason TEXT CHECK (reason IN ('repository', 'self', 'author', 'mention', 'baseline', 'closed', 'plan_approval', 'router_grouped', 'router_ask', 'router_ignore', 'router_invalid', 'unowned_pr')),
    task_id TEXT REFERENCES tasks(id),
    path TEXT,
    line INTEGER,
    CHECK ((decision IN ('candidate', 'router_pending') AND reason IS NULL) OR (decision = 'ignored' AND reason IS NOT NULL))
);
INSERT INTO triggers_v45 (rowid, identity, kind, external_id, conversation_url, author, title, body,
                          created_at, decision, reason, task_id, path, line)
    SELECT rowid, * FROM triggers ORDER BY rowid;
DROP TABLE triggers;
ALTER TABLE triggers_v45 RENAME TO triggers;
PRAGMA user_version = 45;
COMMIT;
"""


MIGRATION_V46 = """
BEGIN IMMEDIATE;
CREATE TABLE read_threads_v46 (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    type TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(id),
    commit_sha TEXT,
    base_sha TEXT,
    pr_number INTEGER,
    thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    dispatched_at TEXT,
    stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0, 1)),
    result TEXT,
    error TEXT,
    thread_archived_at TEXT,
    requester TEXT,
    focus TEXT,
    previous_id TEXT REFERENCES read_threads(effect_id),
    repository TEXT,
    request_data TEXT,
    write_token_hash TEXT,
    pr_closed_at TEXT,
    CHECK ((type = 'notes' AND task_id IS NULL AND pr_number IS NULL AND repository IS NOT NULL AND request_data IS NOT NULL)
        OR (type = 'review' AND task_id IS NOT NULL AND pr_number IS NOT NULL AND commit_sha IS NOT NULL)
        OR (type = 'review' AND task_id IS NULL AND pr_number IS NOT NULL AND repository IS NOT NULL AND requester IS NOT NULL))
);
INSERT INTO read_threads_v46 (rowid, effect_id, type, task_id, commit_sha, base_sha, pr_number, thread_id,
    state, dispatched_at, stop_pending, result, error, thread_archived_at, requester, focus, previous_id,
    repository, request_data, write_token_hash)
    SELECT rowid, effect_id, type, task_id, commit_sha, base_sha, pr_number, thread_id,
        state, dispatched_at, stop_pending, result, error, thread_archived_at, requester, focus, previous_id,
        repository, request_data, write_token_hash FROM read_threads ORDER BY rowid;
DROP TABLE read_threads;
ALTER TABLE read_threads_v46 RENAME TO read_threads;
PRAGMA user_version = 46;
COMMIT;
"""


MIGRATION_V47 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v47 (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn', 'reaction')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain', 'rejected')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    CHECK (kind != 'reaction' OR task_id IS NULL),
    CHECK (task_id IS NOT NULL OR kind IN ('read_spawn', 'reaction') OR
           (kind = 'comment' AND json_type(payload, '$.refused_conversation') IS 'text')),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v47 (rowid, id, task_id, kind, state, machine, receipt, error, created_at, updated_at,
    retry_requested_by, retry_requested_at, payload, dedupe_key, depends_on, tell_plan)
    SELECT rowid, * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v47 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE UNIQUE INDEX reaction_target ON effects(json_extract(payload, '$.repository'), dedupe_key) WHERE kind = 'reaction';
PRAGMA user_version = 47;
COMMIT;
"""


MIGRATION_V48 = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS loop_heartbeats (
    repository TEXT NOT NULL COLLATE NOCASE,
    step TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    failures INTEGER NOT NULL,
    PRIMARY KEY (repository, step)
);
PRAGMA user_version = 48;
COMMIT;
"""


MIGRATION_V49 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN worker_provider TEXT;
ALTER TABLE tasks ADD COLUMN worker_model TEXT;
ALTER TABLE tasks ADD COLUMN worker_reasoning_level TEXT;
PRAGMA user_version = 49;
COMMIT;
"""


MIGRATION_V50 = """
BEGIN IMMEDIATE;
CREATE TABLE read_threads_v50 (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    type TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(id),
    commit_sha TEXT,
    base_sha TEXT,
    pr_number INTEGER,
    thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    dispatched_at TEXT,
    stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0, 1)),
    result TEXT,
    error TEXT,
    thread_archived_at TEXT,
    requester TEXT,
    focus TEXT,
    previous_id TEXT REFERENCES read_threads(effect_id),
    repository TEXT,
    request_data TEXT,
    write_token_hash TEXT,
    pr_closed_at TEXT,
    CHECK ((type IN ('notes', 'portrait') AND task_id IS NULL AND pr_number IS NULL
                AND repository IS NOT NULL AND request_data IS NOT NULL)
        OR (type = 'review' AND task_id IS NOT NULL AND pr_number IS NOT NULL AND commit_sha IS NOT NULL)
        OR (type = 'review' AND task_id IS NULL AND pr_number IS NOT NULL AND repository IS NOT NULL AND requester IS NOT NULL))
);
INSERT INTO read_threads_v50 (
    rowid, effect_id, type, task_id, commit_sha, base_sha, pr_number, thread_id, state,
    dispatched_at, stop_pending, result, error, thread_archived_at, requester, focus,
    previous_id, repository, request_data, write_token_hash, pr_closed_at
)
SELECT rowid, * FROM read_threads ORDER BY rowid;
DROP TABLE read_threads;
ALTER TABLE read_threads_v50 RENAME TO read_threads;
PRAGMA user_version = 50;
COMMIT;
"""


MIGRATION_V51 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v51 (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn', 'reaction', 'issue')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain', 'rejected')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    CHECK (kind != 'reaction' OR task_id IS NULL),
    CHECK (task_id IS NOT NULL OR kind IN ('read_spawn', 'reaction', 'issue') OR
           (kind = 'comment' AND json_type(payload, '$.refused_conversation') IS 'text')),
    CHECK (kind != 'issue' OR (task_id IS NULL AND dedupe_key IS NOT NULL
           AND json_type(payload, '$.repository') IS 'text')),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v51 (rowid, id, task_id, kind, state, machine, receipt, error, created_at, updated_at,
    retry_requested_by, retry_requested_at, payload, dedupe_key, depends_on, tell_plan)
    SELECT rowid, * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v51 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE UNIQUE INDEX reaction_target ON effects(json_extract(payload, '$.repository'), dedupe_key) WHERE kind = 'reaction';
CREATE UNIQUE INDEX portrait_issue_key ON effects(dedupe_key) WHERE kind = 'issue';

CREATE TABLE IF NOT EXISTS portrait_items (
    portrait_id TEXT NOT NULL REFERENCES read_threads(effect_id),
    position INTEGER NOT NULL,
    issue_effect_id TEXT UNIQUE REFERENCES effects(id),
    conversation_url TEXT UNIQUE COLLATE NOCASE,
    task_id TEXT UNIQUE REFERENCES tasks(id),
    refused_comments TEXT,
    PRIMARY KEY (portrait_id, position)
);

PRAGMA user_version = 51;
COMMIT;
"""


MIGRATION_V52 = """
BEGIN;
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY,
    repository TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('rule', 'fix', 'eval_case', 'config')),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    target TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    measure TEXT,
    config_values TEXT,
    task_id TEXT UNIQUE REFERENCES tasks(id),
    checked_portrait_id TEXT REFERENCES read_threads(effect_id)
);
PRAGMA user_version = 52;
COMMIT;
"""


MIGRATION_V53 = """
BEGIN IMMEDIATE;
CREATE TABLE effects_v53 (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn', 'reaction', 'issue', 'close_issue')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'inflight', 'accepted', 'uncertain', 'rejected')),
    machine TEXT NOT NULL,
    receipt TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_requested_by TEXT,
    retry_requested_at TEXT,
    payload TEXT,
    dedupe_key TEXT,
    depends_on TEXT REFERENCES effects(id),
    tell_plan INTEGER CHECK (tell_plan IN (0, 1)),
    CHECK (kind != 'reaction' OR task_id IS NULL),
    CHECK (task_id IS NOT NULL OR kind IN ('read_spawn', 'reaction', 'issue', 'close_issue') OR
           (kind = 'comment' AND (json_type(payload, '$.refused_conversation') IS 'text'
                                 OR json_type(payload, '$.repository') IS 'text'))),
    CHECK (kind NOT IN ('issue', 'close_issue') OR (task_id IS NULL AND dedupe_key IS NOT NULL
           AND json_type(payload, '$.repository') IS 'text')),
    UNIQUE (task_id, dedupe_key)
);
INSERT INTO effects_v53 (rowid, id, task_id, kind, state, machine, receipt, error, created_at, updated_at,
    retry_requested_by, retry_requested_at, payload, dedupe_key, depends_on, tell_plan)
    SELECT rowid, * FROM effects ORDER BY rowid;
DROP TABLE effects;
ALTER TABLE effects_v53 RENAME TO effects;
CREATE UNIQUE INDEX one_spawn_per_task ON effects(task_id) WHERE kind = 'spawn';
CREATE UNIQUE INDEX reaction_target ON effects(json_extract(payload, '$.repository'), dedupe_key) WHERE kind = 'reaction';
CREATE UNIQUE INDEX portrait_issue_key ON effects(dedupe_key) WHERE kind = 'issue';

CREATE TABLE changes_v53 (
    id INTEGER PRIMARY KEY,
    repository TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('rule', 'fix', 'eval_case', 'config', 'lesson')),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    target TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    measure TEXT,
    config_values TEXT,
    task_id TEXT UNIQUE REFERENCES tasks(id),
    checked_portrait_id TEXT REFERENCES read_threads(effect_id)
);
INSERT INTO changes_v53 SELECT * FROM changes;
DROP TABLE changes;
ALTER TABLE changes_v53 RENAME TO changes;

CREATE TABLE IF NOT EXISTS portrait_proposals (
    portrait_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('pending', 'skipped', 'applied', 'failed', 'refused')),
    refused_at TEXT,
    PRIMARY KEY (portrait_id, position),
    FOREIGN KEY (portrait_id, position) REFERENCES portrait_items(portrait_id, position)
);
CREATE TABLE IF NOT EXISTS portrait_approvals (
    issue_effect_id TEXT NOT NULL REFERENCES portrait_items(issue_effect_id),
    comment_id INTEGER NOT NULL,
    author TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0 CHECK (processed IN (0, 1)),
    PRIMARY KEY (issue_effect_id, comment_id)
);
CREATE UNIQUE INDEX portrait_response_key ON effects(dedupe_key)
    WHERE kind = 'close_issue' OR (kind = 'comment' AND task_id IS NULL
                                  AND json_type(payload, '$.repository') IS 'text');

PRAGMA user_version = 53;
COMMIT;
"""


MIGRATION_V54 = """
BEGIN IMMEDIATE;
ALTER TABLE loop_heartbeats ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_heartbeats ADD COLUMN error TEXT;
UPDATE loop_heartbeats SET consecutive_failures = 1 WHERE failures > 0;

CREATE TABLE uncertain_effects (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id) ON DELETE CASCADE,
    since TEXT NOT NULL
);
INSERT INTO uncertain_effects SELECT id, updated_at FROM effects WHERE state = 'uncertain';

CREATE TRIGGER track_inserted_uncertain_effect AFTER INSERT ON effects
WHEN NEW.state = 'uncertain'
BEGIN
    INSERT INTO uncertain_effects VALUES (NEW.id, NEW.updated_at);
END;

CREATE TRIGGER track_uncertain_effect AFTER UPDATE OF state ON effects
WHEN OLD.state != NEW.state AND (OLD.state = 'uncertain' OR NEW.state = 'uncertain')
BEGIN
    DELETE FROM uncertain_effects WHERE effect_id = OLD.id AND OLD.state = 'uncertain';
    INSERT INTO uncertain_effects SELECT NEW.id, NEW.updated_at WHERE NEW.state = 'uncertain';
END;

CREATE TABLE read_threads_v54 (
    effect_id TEXT PRIMARY KEY REFERENCES effects(id),
    type TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(id),
    commit_sha TEXT,
    base_sha TEXT,
    pr_number INTEGER,
    thread_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    dispatched_at TEXT,
    stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0, 1)),
    result TEXT,
    error TEXT,
    thread_archived_at TEXT,
    requester TEXT,
    focus TEXT,
    previous_id TEXT REFERENCES read_threads(effect_id),
    repository TEXT,
    request_data TEXT,
    write_token_hash TEXT,
    pr_closed_at TEXT,
    CHECK ((type IN ('notes', 'portrait', 'investigation') AND task_id IS NULL AND pr_number IS NULL
                AND repository IS NOT NULL AND request_data IS NOT NULL)
        OR (type = 'review' AND task_id IS NOT NULL AND pr_number IS NOT NULL AND commit_sha IS NOT NULL)
        OR (type = 'review' AND task_id IS NULL AND pr_number IS NOT NULL AND repository IS NOT NULL AND requester IS NOT NULL))
);
INSERT INTO read_threads_v54 (rowid, effect_id, type, task_id, commit_sha, base_sha, pr_number, thread_id, state,
    dispatched_at, stop_pending, result, error, thread_archived_at, requester, focus, previous_id, repository,
    request_data, write_token_hash, pr_closed_at)
    SELECT rowid, * FROM read_threads ORDER BY rowid;
DROP TABLE read_threads;
ALTER TABLE read_threads_v54 RENAME TO read_threads;

PRAGMA user_version = 54;
COMMIT;
"""


MIGRATION_V55 = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS router_decision_details (
    decision_id TEXT PRIMARY KEY REFERENCES router_decisions(id),
    context TEXT,
    error_mark TEXT
);
PRAGMA user_version = 55;
COMMIT;
"""


MIGRATION_V56 = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS observed_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    values_json TEXT NOT NULL
);
PRAGMA user_version = 56;
COMMIT;
"""


MIGRATION_V57 = """
BEGIN IMMEDIATE;
ALTER TABLE tasks ADD COLUMN thread_total_tokens INTEGER;
ALTER TABLE tasks ADD COLUMN thread_input_tokens INTEGER;
ALTER TABLE tasks ADD COLUMN thread_cache_read_tokens INTEGER;
ALTER TABLE tasks ADD COLUMN thread_cache_write_tokens INTEGER;
ALTER TABLE tasks ADD COLUMN thread_output_tokens INTEGER;
ALTER TABLE tasks ADD COLUMN thread_reasoning_output_tokens INTEGER;
ALTER TABLE read_threads ADD COLUMN thread_total_tokens INTEGER;
ALTER TABLE read_threads ADD COLUMN thread_input_tokens INTEGER;
ALTER TABLE read_threads ADD COLUMN thread_cache_read_tokens INTEGER;
ALTER TABLE read_threads ADD COLUMN thread_cache_write_tokens INTEGER;
ALTER TABLE read_threads ADD COLUMN thread_output_tokens INTEGER;
ALTER TABLE read_threads ADD COLUMN thread_reasoning_output_tokens INTEGER;
PRAGMA user_version = 57;
COMMIT;
"""


def connect(path: Path) -> sqlite3.Connection:  # noqa: C901, PLR0915 - migrações em ordem; exceção permanente
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(SCHEMA_V1)
            version = 1
        if version == 1:
            db.executescript(MIGRATION_V2)
            version = 2
        if version == 2:
            db.executescript(MIGRATION_V3)
            version = 3
        if version == 3:
            db.executescript(MIGRATION_V4)
            version = 4
        if version == 4:
            # effect_triggers referencia a tabela reconstruída; seus vínculos permanecem intactos.
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V5)
            db.execute("PRAGMA foreign_keys = ON")
            version = 5
        if version == 5:
            db.executescript(MIGRATION_V6)
            version = 6
        if version == 6:
            db.executescript(MIGRATION_V7)
            version = 7
        if version == 7:
            # tasks e effect_triggers mantêm suas referências à tabela reconstruída.
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V8)
            db.execute("PRAGMA foreign_keys = ON")
            version = 8
        if version == 8:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V9)
            db.execute("PRAGMA foreign_keys = ON")
            version = 9
        if version == 9:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V10)
            db.execute("PRAGMA foreign_keys = ON")
            version = 10
        if version == 10:
            db.executescript(MIGRATION_V11)
            version = 11
        if version == 11:
            db.executescript(MIGRATION_V12)
            version = 12
        if version == 12:
            db.executescript(MIGRATION_V13)
            version = 13
        if version == 13:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V14)
            db.execute("PRAGMA foreign_keys = ON")
            version = 14
        if version == 14:
            db.executescript(MIGRATION_V15)
            version = 15
        if version == 15:
            db.executescript(MIGRATION_V16)
            version = 16
        if version == 16:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V17)
            db.execute("PRAGMA foreign_keys = ON")
            version = 17
        if version == 17:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V18)
            db.execute("PRAGMA foreign_keys = ON")
            version = 18
        if version == 18:
            db.executescript(MIGRATION_V19)
            version = 19
        if version == 19:
            db.executescript(MIGRATION_V20)
            version = 20
        if version == 20:
            db.executescript(MIGRATION_V21)
            version = 21
        if version == 21:
            db.executescript(MIGRATION_V22)
            version = 22
        if version == 22:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V23)
            db.execute("PRAGMA foreign_keys = ON")
            version = 23
        if version == 23:
            db.executescript(MIGRATION_V24)
            version = 24
        if version == 24:
            db.executescript(MIGRATION_V25)
            version = 25
        if version == 25:
            db.executescript(MIGRATION_V26)
            version = 26
        if version == 26:
            db.executescript(MIGRATION_V27)
            version = 27
        if version == 27:
            db.executescript(MIGRATION_V28)
            version = 28
        if version == 28:
            db.executescript(MIGRATION_V29)
            version = 29
        if version == 29:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V30)
            db.execute("PRAGMA foreign_keys = ON")
            version = 30
        if version == 30:
            db.executescript(MIGRATION_V31)
            version = 31
        if version == 31:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V32)
            db.execute("PRAGMA foreign_keys = ON")
            version = 32
        if version == 32:
            db.executescript(MIGRATION_V33)
            version = 33
        if version == 33:
            db.executescript(MIGRATION_V34)
            version = 34
        if version == 34:
            db.executescript(MIGRATION_V35)
            version = 35
        if version == 35:
            db.executescript(MIGRATION_V36)
            version = 36
        if version == 36:
            db.executescript(MIGRATION_V37)
            version = 37
        if version == 37:
            db.executescript(MIGRATION_V38)
            version = 38
        if version == 38:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V39)
            db.execute("PRAGMA foreign_keys = ON")
            version = 39
        if version == 39:
            db.executescript(MIGRATION_V40)
            version = 40
        if version == 40:
            db.executescript(MIGRATION_V41)
            version = 41
        if version == 41:
            db.executescript(MIGRATION_V42)
            version = 42
        if version == 42:
            db.executescript(MIGRATION_V43)
            version = 43
        if version == 43:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V44)
            db.execute("PRAGMA foreign_keys = ON")
            version = 44
        if version == 44:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V45)
            db.execute("PRAGMA foreign_keys = ON")
            version = 45
        if version == 45:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V46)
            db.execute("PRAGMA foreign_keys = ON")
            version = 46
        if version == 46:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V47)
            db.execute("PRAGMA foreign_keys = ON")
            version = 47
        if version == 47:
            db.executescript(MIGRATION_V48)
            version = 48
        if version == 48:
            db.executescript(MIGRATION_V49)
            version = 49
        if version == 49:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V50)
            db.execute("PRAGMA foreign_keys = ON")
            version = 50
        if version == 50:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V51)
            db.execute("PRAGMA foreign_keys = ON")
            version = 51
        if version == 51:
            db.executescript(MIGRATION_V52)
            version = 52
        if version == 52:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V53)
            db.execute("PRAGMA foreign_keys = ON")
            version = 53
        if version == 53:
            db.execute("PRAGMA foreign_keys = OFF")
            db.executescript(MIGRATION_V54)
            db.execute("PRAGMA foreign_keys = ON")
            version = 54
        if version == 54:
            db.executescript(MIGRATION_V55)
            version = 55
        if version == 55:
            db.executescript(MIGRATION_V56)
            version = 56
        if version == 56:
            db.executescript(MIGRATION_V57)
        elif version != SCHEMA_VERSION:
            raise SuperagentError("Versão do banco não suportada.")
        return db
    except Exception:
        db.close()
        raise


def save_event(db, event, decision, reason, task_id=None):
    if event.kind != 'page_message' and (event.kind == 'page_request') != (event.channel == 'page'):
        raise ValueError('Evento incompatível com o canal da conversa.')
    if event.kind in ('page_request', 'page_message') and not re.fullmatch(r'[A-Za-z0-9-]+', event.author):
        raise ValueError('Evento da página exige login de pessoa.')
    conversation = db.execute(
        """
        INSERT INTO conversations (url, repository, number, is_pull_request, channel) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET is_pull_request = COALESCE(excluded.is_pull_request, conversations.is_pull_request)
        WHERE conversations.channel = excluded.channel
        RETURNING channel
    """,
        (event.conversation_url, event.repository, event.number, event.is_pull_request, event.channel),
    ).fetchone()
    if conversation is None:
        raise ValueError('Evento incompatível com o canal da conversa.')
    return db.execute(
        """
        INSERT INTO triggers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(identity) DO NOTHING
    """,
        (
            event.identity,
            event.kind,
            event.external_id,
            event.conversation_url,
            event.author,
            event.title,
            event.body,
            event.created_at,
            decision,
            reason,
            task_id,
            event.path,
            event.line,
        ),
    ).rowcount


def list_deliveries(path: Path, state: str | None = None) -> list[dict]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        query = "SELECT delivery_id, event_type, received_at, state, error FROM webhook_deliveries"
        params = ()
        if state:
            query += " WHERE state = ?"
            params = (state,)
        return [dict(row) for row in db.execute(query + " ORDER BY sequence", params)]
    finally:
        db.close()


def list_triggers(path: Path, decision: str | None = None) -> list[dict]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        query = "SELECT * FROM triggers"
        params = ()
        if decision:
            query += " WHERE decision = ?"
            params = (decision,)
        return [dict(row) for row in db.execute(query + " ORDER BY rowid", params)]
    finally:
        db.close()


def list_tasks(path: Path, *, include_issue: bool = False) -> list[dict]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        tasks = [
            dict(row)
            for row in db.execute("""
            SELECT tasks.*, effects.id AS effect_id, effects.state AS effect_state,
                   effects.machine, effects.receipt, effects.error, conversations.repository
            FROM tasks JOIN effects ON effects.task_id = tasks.id AND effects.kind = 'spawn'
            JOIN conversations ON conversations.url = tasks.conversation_url
            ORDER BY tasks.created_at, tasks.rowid
        """)
        ]
        for task in tasks:
            if include_issue:
                task.update(
                    db.execute(
                        """SELECT conversations.number,
                            (SELECT title FROM triggers WHERE conversation_url = ? AND kind IN ('issue', 'page_request')
                             ORDER BY rowid DESC LIMIT 1) AS title
                           FROM conversations WHERE conversations.url = ?""",
                        (task["conversation_url"], task["conversation_url"]),
                    ).fetchone()
                )
            task["stalled_reasons"] = [
                dict(row)
                for row in db.execute(
                    """SELECT reason, first_seen_at FROM watchdog_occurrences
                   WHERE task_id = ? AND closed_at IS NULL ORDER BY id""",
                    (task["id"],),
                )
            ]
            task["pending_file_changes"] = [
                {"interaction_id": row["interaction_id"], "subject": json.loads(row["subject"]), "error": row["error"]}
                for row in db.execute(
                    """SELECT interaction_id, subject, error FROM file_change_approvals
                                         WHERE task_id = ? AND pending = 1 ORDER BY rowid""",
                    (task["id"],),
                )
            ]
        return tasks
    finally:
        db.close()


def list_plans(path: Path) -> list[dict]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute("""
            SELECT * FROM plan_revisions AS plan
            WHERE revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = plan.task_id)
            ORDER BY rowid
        """)
        ]
    finally:
        db.close()


def list_effects(path: Path, task_id: str) -> list[dict]:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute("SELECT * FROM effects WHERE task_id = ? ORDER BY created_at, rowid", (task_id,))
        ]
    finally:
        db.close()

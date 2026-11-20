import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from . import linear
from .auth import session_login
from .bb import BBError
from .config import SuperagentError
from .github import Event
from .notes import SUBJECT_LIMITS
from .plans import approve_revision
from .recall import index_item, issue_record, memory_index, subject_detail, subject_parts
from .store import connect, save_event
from .task_search import search_tasks, task_documents


def task_items(db, repositories, task_id=None):
    return [
        {key: row[key] for key in row.keys() if key != 'position'}
        for row in db.execute(
            """SELECT tasks.id, lower(conversations.repository) AS repository, conversations.number AS issue, conversations.channel,
                      COALESCE((SELECT title FROM triggers WHERE conversation_url = tasks.conversation_url
                                AND kind = 'issue' ORDER BY rowid DESC LIMIT 1), origin.title) AS title,
                      origin.author AS requester, tasks.created_at, tasks.closed_at, tasks.closed_reason,
                      tasks.pr_number,
                      CASE WHEN tasks.closed_at IS NOT NULL THEN
                               CASE WHEN tasks.closed_reason = 'merged' THEN 'merged' ELSE 'closed' END
                           WHEN tasks.approval = 'before_code' AND plan.revision IS NOT NULL
                               AND plan.approval_state IS NOT 'accepted' THEN 'plan_pending'
                           WHEN tasks.pr_number IS NOT NULL THEN 'pr_open'
                           ELSE 'working' END AS stage, tasks.rowid AS position
               FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
               JOIN triggers AS origin ON origin.identity = tasks.trigger_id
               LEFT JOIN plan_revisions AS plan ON plan.task_id = tasks.id
                   AND plan.revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = tasks.id)
               WHERE lower(conversations.repository) IN (SELECT value FROM json_each(?))
                   AND (? IS NULL OR tasks.id = ?)
               UNION ALL
               SELECT NULL, lower(conversations.repository), NULL, conversations.channel,
                      triggers.title, triggers.author, triggers.created_at, NULL, NULL, NULL, 'queued', triggers.rowid
               FROM triggers JOIN conversations ON conversations.url = triggers.conversation_url
               WHERE ? IS NULL AND lower(conversations.repository) IN (SELECT value FROM json_each(?))
                   AND conversations.channel = 'page' AND triggers.kind = 'page_request'
                   AND triggers.decision = 'candidate' AND NOT EXISTS (
                       SELECT 1 FROM tasks WHERE tasks.conversation_url = conversations.url)
               ORDER BY created_at DESC, position DESC""",
            (json.dumps(repositories), task_id, task_id, task_id, json.dumps(repositories)),
        )
    ]


def thread_status(db, task, login, agent_login):
    if task['id'] is None:
        return {'following': False, 'unseen': False, 'last_activity_at': task['created_at']}
    login = login.casefold()
    activity = [
        (row['author'].casefold() if row['author'] is not None else None, datetime.fromisoformat(row['created_at']))
        for row in db.execute(
            '''SELECT triggers.author, triggers.created_at
               FROM tasks JOIN conversations ON lower(conversations.repository) = ?
                   AND (conversations.url = tasks.conversation_url OR conversations.number = tasks.pr_number)
               JOIN triggers ON triggers.conversation_url = conversations.url
               WHERE tasks.id = ?
               UNION ALL
               SELECT page_comments.author, page_comments.created_at
               FROM page_comments JOIN tasks ON tasks.conversation_url = page_comments.conversation_url
               WHERE tasks.id = ?
               UNION ALL
               SELECT NULL, effects.created_at FROM plan_revisions JOIN effects
                   ON effects.task_id = plan_revisions.task_id AND effects.dedupe_key = 'plan:' || revision
               WHERE plan_revisions.task_id = ?''',
            (task['repository'], task['id'], task['id'], task['id']),
        )
    ]
    personal = db.execute(
        '''SELECT task_follows.following, task_visits.seen_at,
                  EXISTS (SELECT 1 FROM plan_revisions WHERE task_id = tasks.id
                          AND lower(approver) = ?) AS approved
           FROM tasks LEFT JOIN task_follows ON task_follows.task_id = tasks.id AND task_follows.login = ?
           LEFT JOIN task_visits ON task_visits.task_id = tasks.id AND task_visits.login = ?
           WHERE tasks.id = ?''',
        (login, login, login, task['id']),
    ).fetchone()
    automatic = any(author == login for author, _ in activity) or personal['approved']
    following = login != agent_login.casefold() and bool(
        personal['following'] if personal['following'] is not None else automatic
    )
    seen_at = datetime.fromisoformat(personal['seen_at']) if personal['seen_at'] is not None else None
    return {
        'following': following,
        'unseen': following and any(author != login and (seen_at is None or at > seen_at) for author, at in activity),
        'last_activity_at': max(
            (at for _, at in activity), default=datetime.fromisoformat(task['created_at'])
        ).isoformat(),
    }


def task_detail(db, repositories, task_id):
    items = task_items(db, repositories, task_id)
    if not items:
        return None
    task = items[0]
    task['can_act'] = task['closed_at'] is None
    conversation = db.execute("SELECT conversation_url FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
    task['events'] = [
        {key: row[key] for key in ('kind', 'author', 'title', 'body', 'created_at')}
        | {'plan_approval': bool(row['plan_approval'])}
        | (
            {'cards': linear.cards(db, trigger_id=row['identity'], summary=True)}
            if row['kind'] in ('page_request', 'page_message') and linear.enabled()
            else {}
        )
        for row in db.execute(
            '''SELECT triggers.kind, triggers.author, triggers.title, triggers.body, triggers.created_at, triggers.identity,
                      triggers.reason IS 'plan_approval' AS plan_approval, 0 AS source, triggers.rowid AS position
               FROM triggers JOIN conversations ON conversations.url = triggers.conversation_url
               WHERE lower(conversations.repository) = ? AND (conversations.url = ? OR conversations.number = ?)
               UNION ALL
               SELECT 'agent_comment', author, '', body, created_at, NULL, 0, 1, rowid
               FROM page_comments WHERE conversation_url = ?
               ORDER BY created_at, source, position''',
            (task['repository'], conversation, task['pr_number'], conversation),
        )
    ]
    task['plans'] = [
        dict(row)
        for row in db.execute(
            '''SELECT revision, plan, approval_state, approver FROM plan_revisions
               WHERE task_id = ? ORDER BY revision''',
            (task_id,),
        )
    ]
    return task


def subject_versions(db, repository, slug):
    versions = []
    for row in db.execute(
        '''SELECT subject_versions.data, subject_versions.author, subject_versions.reason,
                      COALESCE(subject_versions.written_at, read_threads.dispatched_at) AS written_at
               FROM subject_versions LEFT JOIN read_threads USING (effect_id)
               WHERE subject_versions.repository = ? AND slug = ? ORDER BY subject_versions.rowid''',
        (repository, slug),
    ):
        data = json.loads(row['data']) if row['data'] is not None else None
        versions.append(
            {key: data[key] if data is not None else None for key in ('title', 'description', 'state', 'evidence')}
            | {key: row[key] for key in ('written_at', 'author', 'reason')}
            | {'removed': data is None}
        )
    return versions or None


def record_items(db, repositories):
    return [
        dict(row)
        for row in db.execute(
            '''SELECT lower(conversations.repository) AS repository,
                      COALESCE(conversations.number, tasks.pr_number) AS issue,
                      COALESCE((SELECT title FROM triggers WHERE conversation_url = tasks.conversation_url
                                AND kind = 'issue' ORDER BY rowid DESC LIMIT 1), origin.title) AS title,
                      tasks.pr_number, tasks.closed_at
               FROM task_records JOIN tasks ON tasks.id = task_records.task_id
               JOIN conversations ON conversations.url = tasks.conversation_url
               JOIN triggers AS origin ON origin.identity = tasks.trigger_id
               WHERE lower(conversations.repository) IN (SELECT value FROM json_each(?))
               ORDER BY tasks.closed_at DESC, tasks.rowid DESC''',
            (json.dumps(repositories),),
        )
    ]


def last_round(db, repositories):
    reading = db.execute(
        """SELECT effect_id, dispatched_at FROM read_threads
           WHERE type = 'notes' AND state = 'completed' AND repository IN (SELECT value FROM json_each(?))
             AND NOT EXISTS (SELECT 1 FROM memory_requests WHERE effect_id = read_threads.effect_id)
           ORDER BY dispatched_at DESC, rowid DESC LIMIT 1""",
        (json.dumps(repositories),),
    ).fetchone()
    if reading is None:
        return None
    records = db.execute(
        '''SELECT COUNT(*) FROM task_records JOIN tasks ON tasks.id = task_records.task_id
           JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE effect_id = ? AND lower(conversations.repository) IN (SELECT value FROM json_each(?))''',
        (reading['effect_id'], json.dumps(repositories)),
    ).fetchone()[0]
    parts = []
    for row in db.execute(
        '''SELECT version.repository, version.slug, json_extract(version.data, '$.title') AS title,
                  NOT EXISTS (SELECT 1 FROM subject_versions WHERE repository = version.repository
                              AND slug = version.slug AND rowid < version.rowid
                              AND effect_id IS NOT version.effect_id) AS new,
                  (SELECT author FROM subject_versions WHERE repository = version.repository
                   AND slug = version.slug AND rowid < version.rowid
                   AND effect_id IS NOT version.effect_id
                   ORDER BY rowid DESC LIMIT 1) IS NOT NULL AS overwrote_person
           FROM subject_versions AS version WHERE rowid IN (
               SELECT MAX(rowid) FROM subject_versions WHERE effect_id = ?
                 AND repository IN (SELECT value FROM json_each(?)) GROUP BY repository, slug)
           ORDER BY version.rowid''',
        (reading['effect_id'], json.dumps(repositories)),
    ):
        parts.append(dict(row) | {key: bool(row[key]) for key in ('new', 'overwrote_person')})
    return {'at': reading['dispatched_at'], 'records': records, 'parts': parts}


def search(db, repositories, query):
    result = {'tasks': [], 'parts': [], 'records': []}
    if len(query) < 2:
        return result
    documents = [document for repository in repositories for document in task_documents(db, repository)]
    for document in search_tasks(documents, query, 10):
        result['tasks'].extend(task_items(db, repositories, document['id'].removeprefix('task:')))
    text = query.casefold()
    result['parts'] = [
        index_item(part)
        for part in subject_parts(db, repositories)
        if any(text in part[key].casefold() for key in ('slug', 'title', 'description', 'state'))
    ]
    for item in record_items(db, repositories):
        record = issue_record(db, item['repository'], item['issue'])
        if any(
            text in value.casefold()
            for value in (record['title'], record['request'], record['cause'], record['change'], *record['files'])
        ):
            result['records'].append(item)
    return result


def handle(handler):  # noqa: C901, PLR0915 - acima do limite antes da regra; sai quando a função for dividida
    server = handler.server
    url = urlsplit(handler.path)
    path = unquote(url.path)
    task = re.fullmatch(r'/api/tasks/([^/]+)', path)
    subject = re.fullmatch(r'/api/memory/subjects/([a-z0-9-]+)', path)
    versions = re.fullmatch(r'/api/memory/subjects/([^/]+)/([^/]+)/([a-z0-9-]+)/versions', path)
    record = re.fullmatch(r'/api/memory/records/([^/]+)/([^/]+)/([1-9][0-9]*)', path)
    if (
        not server.oauth_client_id
        or not server.oauth_client_secret
        or not (
            path
            in (
                '/api/repositories',
                '/api/conversation',
                '/api/tasks',
                '/api/me/threads',
                '/api/memory/index',
                '/api/memory/records',
                '/api/memory/rounds/last',
                '/api/search',
            )
            or task
            or subject
            or versions
            or record
        )
    ):
        handler.respond_json(404)
        return
    repositories = handler.config.repository_names
    try:
        with closing(sqlite3.connect(Path(server.database).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            login = session_login(db, handler)
            if login is None:
                handler.respond_json(401)
                return
            if path == '/api/conversation':
                from .conversation import read_conversation

                data = read_conversation(db, login, repositories, handler.config.router)
            elif path == '/api/repositories':
                data = repositories
            elif path in ('/api/tasks', '/api/me/threads'):
                data = []
                for item in task_items(db, repositories):
                    status = thread_status(db, item, login, handler.config.agent_login)
                    item['unseen'] = status['unseen']
                    if path == '/api/me/threads':
                        if not status['following'] or (item['closed_at'] is not None and not status['unseen']):
                            continue
                        item['needs_you'] = item['stage'] == 'plan_pending'
                        item['last_activity_at'] = status['last_activity_at']
                    data.append(item)
                if path == '/api/me/threads':
                    data.sort(
                        key=lambda item: (item['needs_you'], datetime.fromisoformat(item['last_activity_at'])),
                        reverse=True,
                    )
            elif task:
                data = task_detail(db, repositories, task[1])
                if data is not None:
                    status = thread_status(db, data, login, handler.config.agent_login)
                    data.update(following=status['following'], unseen=status['unseen'])
            elif path == '/api/memory/index':
                data = memory_index(db, repositories, metadata=True)
            elif subject:
                data = subject_detail(db, repositories, subject[1])
            elif versions:
                repository = (versions[1] + '/' + versions[2]).casefold()
                data = subject_versions(db, repository, versions[3]) if repository in repositories else None
            elif path == '/api/memory/records':
                data = record_items(db, repositories)
            elif record:
                repository = (record[1] + '/' + record[2]).casefold()
                data = issue_record(db, repository, record[3]) if repository in repositories else None
            elif path == '/api/memory/rounds/last':
                data = last_round(db, repositories)
            else:
                data = search(db, repositories, parse_qs(url.query).get('q', [''])[0])
    except sqlite3.Error:
        handler.respond_json(500)
        return
    handler.respond_json(404 if data is None else 200, data)


def write_request(db, handler, *, body_limit=20_000):
    server = handler.server
    if not server.oauth_client_id or not server.oauth_client_secret:
        handler.respond_json(404)
        return None
    login = session_login(db, handler)
    if login is None:
        handler.respond_json(401)
        return None
    try:
        origin = urlsplit(handler.headers.get('Origin', ''))
        same_host = (
            origin.scheme in ('http', 'https')
            and bool(origin.netloc)
            and origin.netloc.casefold() == handler.headers.get('Host', '').casefold()
        )
    except ValueError:
        same_host = False
    if not same_host:
        handler.respond_json(403)
        return None
    if handler.headers.get_content_type() != 'application/json':
        handler.respond_json(415)
        return None
    try:
        length = int(handler.headers.get('Content-Length', ''))
        if length < 0 or handler.headers.get('Transfer-Encoding'):
            raise ValueError
        if length > body_limit:
            handler.respond_json(413)
            return None
        body = handler.rfile.read(length)
        if len(body) != length:
            raise ValueError
        data = json.loads(body.decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, RecursionError):
        handler.respond_json(400)
        return None
    return login, data


def write_thread(handler, task_action):
    try:
        with closing(connect(handler.server.database)) as db, db:
            request = write_request(db, handler)
            if request is None:
                return
            login, _ = request
            db.execute('BEGIN IMMEDIATE')
            task = db.execute(
                '''SELECT tasks.id FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
                   WHERE tasks.id = ? AND lower(conversations.repository) IN (SELECT value FROM json_each(?))''',
                (task_action[1], json.dumps(handler.config.repository_names)),
            ).fetchone()
            if task is None:
                handler.respond_json(404)
                return
            if task_action[2] == 'seen':
                db.execute(
                    '''INSERT INTO task_visits (task_id, login, seen_at) VALUES (?, ?, ?)
                       ON CONFLICT(task_id, login) DO UPDATE SET seen_at = excluded.seen_at''',
                    (task['id'], login.casefold(), datetime.now(UTC).isoformat()),
                )
            else:
                db.execute(
                    '''INSERT INTO task_follows (task_id, login, following) VALUES (?, ?, ?)
                       ON CONFLICT(task_id, login) DO UPDATE SET following = excluded.following''',
                    (task['id'], login.casefold(), task_action[2] == 'follow'),
                )
    except sqlite3.Error:
        handler.respond_json(500)
        return
    handler.respond_json(200, {'ok': True})


def write_task(handler, task_action):
    try:
        with closing(connect(handler.server.database)) as db, db:
            request = write_request(db, handler, body_limit=128_000)
            if request is None:
                return
            login, data = request
            action = 'approve' if task_action[3] else task_action[2]
            if action != 'approve':
                db.execute('BEGIN IMMEDIATE')
            task = db.execute(
                '''SELECT tasks.*, conversations.repository, conversations.channel,
                          conversations.number, conversations.is_pull_request
                   FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
                   WHERE tasks.id = ? AND lower(conversations.repository) IN (SELECT value FROM json_each(?))''',
                (task_action[1], json.dumps(handler.config.repository_names)),
            ).fetchone()
            if task is None:
                handler.respond_json(404)
                return
            if (action == 'close' and task['channel'] != 'page') or (
                action != 'close' and task['closed_at'] is not None
            ):
                handler.respond_json(409)
                return
            repository = task['repository']
            conversation = task['conversation_url']
            if action == 'approve':
                if task['approval'] == 'at_pr':
                    handler.respond_json(409)
                    return
                approve_revision(db, task['id'], int(task_action[3]), login)
            elif action == 'close':
                db.execute(
                    """UPDATE tasks SET closed_at = ?, closed_reason = 'closed', pr_read_pending = 0
                       WHERE id = ? AND closed_at IS NULL""",
                    (datetime.now(UTC).isoformat(), task['id']),
                )
            else:
                body = data.get('body')
                if not isinstance(body, str) or not body.strip() or len(body) > 10_000:
                    handler.respond_json(400)
                    return
                event = Event(
                    identity=f'page:{uuid4()}',
                    kind='page_message',
                    external_id=0,
                    repository=repository,
                    number=task['number'],
                    conversation_url=conversation,
                    is_pull_request=task['is_pull_request'],
                    author=login,
                    title='',
                    body=body,
                    created_at=datetime.now(UTC).isoformat(),
                    channel=task['channel'],
                )
                save_event(db, event, 'candidate', None)
    except BBError:
        handler.respond_json(502)
        return
    except SuperagentError:
        handler.respond_json(409)
        return
    except sqlite3.Error:
        handler.respond_json(500)
        return
    handler.server.wake.set()
    handler.respond_json(200, {'ok': True})


def write_conversation(handler):
    try:
        with closing(connect(handler.server.database)) as db, db:
            request = write_request(db, handler, body_limit=128_000)
            if request is None:
                return
            login, data = request
            body, repository = data.get('body'), data.get('repository')
            if not isinstance(body, str) or not 1 <= len(body) <= 10_000:
                handler.respond_json(400)
                return
            if repository is not None and (
                not isinstance(repository, str) or repository.casefold() not in handler.config.repository_names
            ):
                handler.respond_json(400)
                return
            if handler.config.policy != 'router':
                handler.respond_json(409)
                return
            db.execute(
                """INSERT INTO conversation_messages (id, login, speaker, text, repository, created_at, state)
                   VALUES (?, ?, 'person', ?, ?, ?, 'pending')""",
                (
                    str(uuid4()),
                    login.casefold(),
                    body,
                    repository.casefold() if repository is not None else None,
                    datetime.now(UTC).isoformat(),
                ),
            )
    except sqlite3.Error:
        handler.respond_json(500)
        return
    handler.server.wake.set()
    handler.respond_json(201, {'ok': True})


def write_memory_request(handler, subject):
    repository = (subject[1] + '/' + subject[2]).casefold()
    slug = subject[3]
    try:
        with closing(connect(handler.server.database)) as db, db:
            request = write_request(db, handler)
            if request is None:
                return
            login, data = request
            instruction = data.get('instruction')
            if not isinstance(instruction, str) or not 1 <= len(instruction) <= 2000:
                handler.respond_json(400)
                return
            if repository not in handler.config.repository_names:
                handler.respond_json(404)
                return
            db.execute('BEGIN IMMEDIATE')
            part = db.execute(
                'SELECT data FROM subject_versions WHERE repository = ? AND slug = ? ORDER BY rowid DESC LIMIT 1',
                (repository, slug),
            ).fetchone()
            if part is None:
                handler.respond_json(404)
                return
            if part['data'] is None or handler.config.notes is None:
                handler.respond_json(409)
                return
            db.execute(
                '''INSERT INTO memory_requests (id, login, repository, slug, title, instruction, created_at, state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'queued')''',
                (
                    str(uuid4()),
                    login,
                    repository,
                    slug,
                    json.loads(part['data'])['title'],
                    instruction,
                    datetime.now(UTC).isoformat(),
                ),
            )
    except sqlite3.Error:
        handler.respond_json(500)
        return
    handler.server.wake.set()
    handler.respond_json(201, {'ok': True})


def write(handler):  # noqa: C901, PLR0915 - acima do limite antes da regra; sai quando a função for dividida
    path = unquote(urlsplit(handler.path).path)
    thread_action = re.fullmatch(r'/api/tasks/([^/]+)/(follow|unfollow|seen)', path)
    if handler.command == 'POST' and thread_action:
        write_thread(handler, thread_action)
        return
    task_action = re.fullmatch(r'/api/tasks/([^/]+)/(messages|close|plans/([1-9][0-9]*)/approve)', path)
    if handler.command == 'POST' and path == '/api/conversation/messages':
        write_conversation(handler)
        return
    if handler.command == 'POST' and task_action:
        write_task(handler, task_action)
        return
    memory_request = re.fullmatch(r'/api/memory/subjects/([^/]+)/([^/]+)/([a-z0-9-]+)/requests', path)
    if handler.command == 'POST' and memory_request:
        write_memory_request(handler, memory_request)
        return
    subject = re.fullmatch(r'/api/memory/subjects/([^/]+)/([^/]+)/([a-z0-9-]+)(/restore)?', path)
    if subject is None or handler.command not in (('POST',) if subject[4] else ('PUT', 'DELETE')):
        handler.respond_json(404)
        return
    repository = (subject[1] + '/' + subject[2]).casefold()
    slug = subject[3]
    try:
        with closing(connect(handler.server.database)) as db, db:
            request = write_request(db, handler)
            if request is None:
                return
            login, data = request
            if repository not in handler.config.repository_names:
                handler.respond_json(404)
                return
            db.execute('BEGIN IMMEDIATE')
            versions = db.execute(
                'SELECT data FROM subject_versions WHERE repository = ? AND slug = ? ORDER BY rowid',
                (repository, slug),
            ).fetchall()
            if not versions:
                handler.respond_json(404)
                return
            if handler.command == 'DELETE' and versions[-1]['data'] is None:
                handler.respond_json(404)
                return
            reason = data.get('reason')
            base = data.get('base')
            if (
                not isinstance(reason, str)
                or not reason.strip()
                or len(reason) > 200
                or type(base) is not int
                or base < 1
            ):
                handler.respond_json(400)
                return
            if base != len(versions):
                handler.respond_json(409)
                return
            if handler.command == 'PUT':
                if any(
                    not isinstance(data.get(key), str) or not data[key].strip() or len(data[key]) > limit
                    for key, limit in SUBJECT_LIMITS.items()
                ):
                    handler.respond_json(400)
                    return
                if versions[-1]['data'] is None:
                    handler.respond_json(404)
                    return
                content = json.loads(versions[-1]['data']) | {key: data[key] for key in SUBJECT_LIMITS}
            elif handler.command == 'POST':
                version = data.get('version')
                if (
                    type(version) is not int
                    or not 1 <= version <= len(versions)
                    or versions[version - 1]['data'] is None
                ):
                    handler.respond_json(400)
                    return
                content = json.loads(versions[version - 1]['data'])
                latest = next(row['data'] for row in reversed(versions) if row['data'] is not None)
                if lessons := json.loads(latest).get('lessons'):
                    content['lessons'] = lessons
                reason = f'Restaurada a versão {version}: {reason}'
            else:
                content = None
            db.execute(
                '''INSERT INTO subject_versions (repository, slug, data, author, written_at, reason)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (
                    repository,
                    slug,
                    json.dumps(content, ensure_ascii=False) if content is not None else None,
                    login,
                    datetime.now(UTC).isoformat(),
                    reason,
                ),
            )
    except sqlite3.Error:
        handler.respond_json(500)
        return
    handler.respond_json(200, {'ok': True})

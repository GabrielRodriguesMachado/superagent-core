import re

from .fast_path import visible_text


def limited(text, limit):
    marker = "\n[texto cortado pelo limite do router]"
    return text if len(text) <= limit else text[:limit - len(marker)] + marker


def referenced_conversations(db, config, current_number, events):
    numbers = []
    for event in events:
        text = visible_text(event['title'] + '\n\n' + event['body'])
        for match in re.finditer(r'(?<![\w/])#([1-9][0-9]*)', text):
            number = int(match[1])
            if number != current_number and number not in numbers:
                numbers.append(number)
            if len(numbers) == 3:
                break
        if len(numbers) == 3:
            break
    authors = {author.casefold() for author in (*config.allowed_authors, config.agent_login)}
    return [_conversation(db, config.repository.casefold(), authors, number) for number in numbers]


def _conversation(db, repository, authors, number):
    # O texto evita OverflowError para um número citado acima da faixa inteira do SQLite.
    conversation = db.execute('''SELECT * FROM conversations
        WHERE lower(repository) = ? AND number = ?''', (repository, str(number))).fetchone()
    if conversation is None:
        return {'number': number, 'error': 'not_found'}
    events = [row for row in db.execute('''SELECT rowid, * FROM triggers
        WHERE conversation_url = ? ORDER BY created_at, rowid''', (conversation['url'],))
        if row['author'].casefold() in authors]
    issue = max((event for event in events if event['kind'] == 'issue'),
                key=lambda event: event['rowid'], default=None)
    task = db.execute('''SELECT tasks.*, origin.body FROM tasks
        JOIN conversations ON tasks.conversation_url = url JOIN triggers AS origin ON trigger_id = origin.identity
        WHERE lower(repository) = ? AND (tasks.conversation_url = ? OR pr_number = ?)
        ORDER BY (pr_number = ?) DESC, tasks.rowid LIMIT 1''',
        (repository, conversation['url'], number, number)).fetchone()
    task_context = None
    if task is not None:
        summary = db.execute('''SELECT summary FROM worker_summaries JOIN effects ON effect_id = effects.id
            WHERE worker_summaries.task_id = ? AND summary IS NOT NULL AND effects.state = 'accepted'
            ORDER BY turn_seq DESC LIMIT 1''', (task['id'],)).fetchone()
        state = 'open' if task['closed_at'] is None else 'closed'
        pr_state = None
        if task['pr_number'] is not None:
            pr_state = 'open' if state == 'open' else {'merged': 'merged', 'closed': 'closed_without_merge'}.get(task['closed_reason'])
        task_context = {'state': state, 'request': limited(visible_text(task['body']).strip(), 300),
                        'pr_number': task['pr_number'], 'pr_state': pr_state,
                        'last_summary': limited(summary['summary'], 500) if summary else None}
    return {'number': number, 'kind': {0: 'issue', 1: 'pull_request', None: 'unknown'}[conversation['is_pull_request']],
            'title': issue['title'] if issue else '',
            'events': [{'kind': event['kind'], 'author': event['author'],
                        'text': limited(visible_text(event['body']).strip(), 300)} for event in events[-5:]],
            'task': task_context}

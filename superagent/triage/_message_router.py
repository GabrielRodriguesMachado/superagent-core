from typing import TYPE_CHECKING, cast

from ..common import InvalidRouterOutput, JSONObject, JSONValue

if TYPE_CHECKING:
    from ..router_model import MessageContext

ACTIONS = ('new', 'join', 'follow', 'answer', 'ask', 'none')


def text_field(value: object, field: str, limit: int | None = None, *, one_line: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or (limit is not None and len(value) > limit)
        or (one_line and value.splitlines() != [value])
    ):
        raise InvalidRouterOutput(f'Campo {field} vazio, inválido ou fora do limite.')
    return value.strip()


def validate_message_decision(value: object, context: 'MessageContext') -> JSONObject:
    if not isinstance(value, dict) or cast(JSONObject, value).get('action') not in ACTIONS:
        raise InvalidRouterOutput('Ação da mensagem inválida.')
    value = cast(JSONObject, value)
    action = value['action']
    decision: JSONObject = {'action': action, 'reason': text_field(value.get('reason'), 'reason')}
    if action == 'new':
        tasks: JSONValue = value.get('tasks')
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 3:
            raise InvalidRouterOutput('new exige de uma a três tarefas.')
        repositories = {repository.casefold() for repository in context['repositories']}
        selected = context['repository']
        new_tasks: list[JSONObject] = []
        decision['tasks'] = new_tasks
        for task in tasks:
            if not isinstance(task, dict):
                raise InvalidRouterOutput('Tarefa nova deve ser um objeto.')
            repository = text_field(task.get('repository'), 'repository')
            if repository.casefold() not in repositories:
                raise InvalidRouterOutput('Repositório não configurado.')
            if selected is not None and repository.casefold() != selected.casefold():
                raise InvalidRouterOutput('Repositório diferente do escolhido.')
            memory: JSONValue = task.get('memory')
            if (
                not isinstance(memory, list)
                or len(memory) > 5
                or any(not isinstance(id, str) or not id.strip() for id in memory)
            ):
                raise InvalidRouterOutput('memory exige até cinco IDs textuais não vazios.')
            new_tasks.append(
                {
                    'repository': repository,
                    'title': text_field(task.get('title'), 'title', 80, one_line=True),
                    'request': text_field(task.get('request'), 'request', 10_000),
                    'memory': memory,
                }
            )
    elif action in ('join', 'follow'):
        task = text_field(value.get('task'), 'task')
        if task not in {item['id'] for item in context['open_tasks']}:
            raise InvalidRouterOutput('Tarefa ausente em open_tasks.')
        decision['task'] = task
    elif action in ('answer', 'ask'):
        field = 'text' if action == 'answer' else 'question'
        decision[field] = text_field(value.get(field), field, 2000)
        if action == 'ask' and 'options' in value:
            options: JSONValue = value['options']
            if isinstance(options, list) and 2 <= len(options) <= 4:
                try:
                    decision['options'] = [text_field(option, 'options', 60, one_line=True) for option in options]
                except InvalidRouterOutput:
                    pass
    return decision

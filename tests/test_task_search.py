import pytest

from superagent.tasks._search import search_tasks


def document(title='', request='', summary=None):
    return {'title': title, 'request': request, 'summary': summary}


@pytest.mark.parametrize('query', ['autorização', 'autorizacao', 'AUTORIZAÇÃO', 'AUTORIZACAO'])
def test_accents_and_case(query):
    matching = document(title='Correção de autorização')
    assert search_tasks([document(title='Calendário'), matching], query, 3) == [matching]


def test_query_preserves_unicode61_spelling():
    matching = document(title='Straße')
    assert search_tasks([matching], 'Straße', 3) == [matching]
    assert search_tasks([matching], 'strasse', 3) == []


@pytest.mark.parametrize('field', ['title', 'request', 'summary'])
def test_each_document_field_is_searchable(field):
    matching = document(**{field: 'autorização'})
    assert search_tasks([matching], 'autorização', 3) == [matching]
    assert search_tasks([matching], 'calendário', 3) == []


@pytest.mark.parametrize('limit', [0, 1, 2, 3, 10])
def test_bm25_ranking_and_limit(limit):
    broad = document(request='autorização calendário entrega relógio máquina tarefa comando execução')
    close = document(title='autorização', request='corrigir token')
    closest = document(title='autorização token', request='autorização token')
    documents = [broad, close, document(title='sem correspondência'), closest]
    assert search_tasks(documents, 'autorização token', limit) == [closest, close, broad][:limit]


@pytest.mark.parametrize(
    'query',
    [
        '"autorização"',
        '(autorização)',
        'autorização*',
        '-autorização',
        'title:autorização',
        'NEAR(autorização)',
        'OR autorização',
    ],
)
def test_fts_syntax_in_input_is_literal(query):
    matching = document(title='autorização')
    assert search_tasks([matching, document(title='calendário')], query, 3) == [matching]


@pytest.mark.parametrize('query', ['', 'a de um é só', '" () * - : OR', 'calendário'])
def test_no_valid_term_or_no_match(query):
    assert search_tasks([document(title='autorização')], query, 3) == []


def test_query_term_limit_and_deduplication():
    documents = [document(title=f'palavra{i}') for i in range(33)]
    query = ' '.join(f'PALAVRA{i} palavra{i}' for i in range(33))
    assert search_tasks(documents, query, 40) == documents[:32]
    assert search_tasks(documents, 'palavra32', 40) == documents[32:]
    assert search_tasks([], query, 3) == []

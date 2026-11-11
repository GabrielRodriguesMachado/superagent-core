# superagent-core

O núcleo recebe issues e comentários do GitHub, registra Triggers e decide quais são candidatos.
Esta fatia não usa modelo, não inicia workers e não chama o BB.

## Execução

Requisitos: Python 3.12 e `uv`.

```sh
uv sync --frozen
cp config.example.toml config.toml
uv run python -m superagent.cli ingest --config config.toml --database superagent.sqlite3
uv run python -m superagent.cli triggers --database superagent.sqlite3
uv run python -m superagent.cli triggers --database superagent.sqlite3 --decision candidate
```

Ajuste `repository`, `agent_login`, `allowed_authors` e `[github].policy` no TOML.
Forneça a credencial somente pela variável de ambiente `SUPERAGENT_GITHUB_TOKEN`.
O TOML não aceita credenciais. A aplicação não imprime respostas de erro da API nem erros internos de transporte.
Se uma resposta contiver a credencial, o ciclo falha antes de gravar seu conteúdo.

A primeira execução grava a referência inicial e o cursor em UTC, sem consultar o GitHub ou criar Triggers.
As execuções seguintes exigem o token e consultam desde o cursor menos 60 segundos.
O cursor recebe o instante de início do ciclo, após a obtenção da trava do banco.

## Políticas e identidade

- `ignore`: termina com sucesso antes de abrir o banco ou preparar a consulta. Não exige token nem altera arquivos.
- `explicit`: exige uma menção válida ao login completo, além das regras comuns.
- `candidate`: dispensa a menção e mantém as regras comuns.

O Fast Path verifica, nesta ordem: repositório, própria conta, autor permitido, menção quando exigida e referência inicial.
O evento criado antes da referência inicial, ou no mesmo instante, recebe motivo `baseline`.
Os motivos dos ignorados são `repository`, `self`, `author`, `mention` e `baseline`.
O candidato tem decisão `candidate` e motivo nulo. Autor e login não diferenciam maiúsculas.

Uma menção no título ou corpo pode admitir a issue.
Menções em código Markdown, código HTML, citações e comentários HTML não contam.
`@robot-extra` não corresponde a `@robot`.

A identidade combina fonte, tipo, ID numérico e SHA-256 do conteúdo serializado em JSON.
Para issues, o conteúdo inclui título e corpo. Para comentários, inclui somente corpo.
`updated_at` não participa da identidade. Uma edição gera outro Trigger; respostas repetidas não geram duplicatas.
Retornar exatamente a um conteúdo anterior também mantém a identidade anterior.

Comentários usam `issue_url` para identificar a conversa.
Um comentário de outro repositório fica registrado como ignorado, com motivo `repository`.
Issues com `pull_request` marcam a conversa como PR.
Se apenas um comentário apresentar a conversa, seu tipo fica desconhecido até uma issue fornecer essa informação.

## Persistência e falhas

SQLite contém somente `source_state`, `conversations` e `triggers`.
A migração inicial usa `PRAGMA user_version = 1`. Versões desconhecidas são recusadas.

Cada consulta usa prazo de 30 segundos e páginas de até 100 itens.
A paginação segue `Link` somente dentro do endpoint consultado, para impedir envio da credencial a outro destino.
O ciclo coleta todas as páginas antes de gravar eventos.
Triggers, conversas e cursor são gravados na mesma transação.
Se uma página ou gravação falhar, o ciclo não persiste eventos e mantém o cursor.

Em limite da API, somente `next_poll_at` muda; Triggers, conversas e cursor permanecem iguais.
O prazo usa `retry-after` ou `x-ratelimit-reset`; se ambos existirem, prevalece o maior.
Sem prazo nos cabeçalhos, o bloqueio dura 60 segundos, conforme a orientação do GitHub para limites secundários.
Uma execução antes desse prazo não consulta a API.
A aplicação não repete requisições automaticamente.

HTTP 401, 403 sem limite e 404 geram erro de autenticação ou acesso.
Outras falhas HTTP e redirecionamentos encerram o ciclo. Não há fallback.
O comando retorna código 1 nas falhas e código 0 na inicialização, ingestão, política `ignore` ou espera por limite.
As saídas de sucesso são JSON.

## Testes

```sh
uv run --frozen --no-sync python -m pytest -q
docker build -t superagent-core-slice1 .
docker run --rm --network none superagent-core-slice1
```

O Dockerfile usa `python:3.12-slim`, instala `uv` e aplica o lock de dependências.
A suíte usa `httpx.MockTransport`; uma fixture impede transporte HTTP real.
O teste principal é `tests/test_ingest.py::test_updated_at_does_not_create_new_trigger`.

## Limites desta fatia

- A aplicação usa `api.github.com`, inclusive para repositórios privados. GitHub Enterprise e comentários de revisão de código ficam fora desta fatia.
- A API não oferece snapshot transacional da paginação. Alterações durante a consulta podem mover itens entre páginas.
- A sobreposição de 60 segundos permite reler eventos entre ciclos. Ela não recupera versões intermediárias nunca observadas.
- A referência inicial considera `created_at`, inclusive quando um evento antigo recebe edição recente.
- O SQLite mantém a trava de escrita durante a consulta. Outra execução pode falhar por banco ocupado; não há retry.
- O contrato real e o acesso da conta dedicada ainda precisam da validação do coordenador.

Referências: [issues](https://docs.github.com/en/rest/issues/issues#list-repository-issues),
[comentários](https://docs.github.com/en/rest/issues/comments#list-issue-comments-for-a-repository) e
[limites da API](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#handle-rate-limit-errors-appropriately).

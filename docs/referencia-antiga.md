# superagent-core

> **Referência antiga, em transição.** Este arquivo guarda o texto do README anterior à reorganização da documentação.
> Cada seção sai daqui quando a área ganha o próprio arquivo em `docs/areas/`.
> Atualize aqui só as seções das áreas que ainda não têm arquivo próprio. Uma área nova ganha um arquivo em `docs/areas/`.
> Quando o arquivo ficar vazio, ele é apagado.

O núcleo recebe issues, comentários, revisões de PR e falhas de CI do GitHub. Ele registra Triggers e decide quais são candidatos.
O primeiro candidato de cada conversa cria uma tarefa e um efeito `spawn` para iniciar um worker no BB.
Os candidatos seguintes geram efeitos `tell` na mesma thread.
O núcleo exige aprovação de plano em `before_code` ou entrega a implementação para revisão do PR em `at_pr`.
O núcleo valida e executa decisões em código. A política opcional `router` consulta um modelo externo para triar pedidos sem menção.

## Execução

Requisitos: Python 3.12 e `uv`. O despacho exige o CLI `bb` 0.49.0 no `PATH`.

```sh
uv sync --frozen
cp config.example.toml config.toml
uv run python -m superagent.cli ingest --config config.toml --database superagent.sqlite3
uv run python -m superagent.cli triggers --database superagent.sqlite3
uv run python -m superagent.cli triggers --database superagent.sqlite3 --decision candidate
uv run python -m superagent.cli dispatch --config config.toml --database superagent.sqlite3
uv run python -m superagent.cli tasks --database superagent.sqlite3
uv run python -m superagent.cli effects TASK_ID --database superagent.sqlite3
uv run python -m superagent.cli sync --database superagent.sqlite3
uv run python -m superagent.cli plans --database superagent.sqlite3
uv run python -m superagent.cli approve TASK_ID 1 --approver alice --config config.toml --database superagent.sqlite3
uv run python -m superagent.cli retry EFFECT_ID --requester alice --config config.toml --database superagent.sqlite3
```

Ajuste `repository`, `agent_login`, `allowed_authors`, `approval`, `[github].policy`, `[github].ci_fix_attempts`, `[watchdog].stale_minutes`, `[bb]` e `[machines.<nome>]` no TOML.
`approval` é obrigatório, sem valor padrão: `before_code` exige aprovação do plano; `at_pr` usa a revisão do PR como aprovação.
Cada máquina exige `permission_mode`: `accept-edits`, `auto` ou `full`.
A chave opcional `network` aceita apenas booleanos e assume `false` quando ausente.
Fora de `full`, `network = true` informa no prompt de spawn e recover que o worker tem rede para instalar dependências e executar testes.
A máquina de `[bb].machine` deve existir em `[machines]`.
Configurações antigas são recusadas com uma mensagem que cita `approval` e `machines`.
O exemplo usa `at_pr`, `dev-linux` em `full` e `dev-mac` em `accept-edits`.
A tabela `[bb]` exige `project`, `machine`, `provider` e `model`. Chaves desconhecidas são recusadas.
A chave opcional `reasoning_level` aceita texto não vazio, sem espaços; por exemplo, `reasoning_level = "high"`.
Não há nível padrão. Sem a chave, o comando de spawn permanece igual.
Com a chave, o spawn envia `--reasoning-level <valor>`. Os tells não enviam essa opção.
O nível vale para a thread inteira, inclusive os turnos seguintes.
Informe `BB_SERVER_URL` no ambiente de execução para selecionar o servidor BB.
Forneça a credencial somente pela variável de ambiente `SUPERAGENT_GITHUB_TOKEN`.
O TOML não aceita credenciais. A aplicação não imprime respostas de erro da API nem erros internos de transporte.

O servidor BB precisa de credencial git válida para buscar a base remota ao criar a worktree do worker.
No ambiente de teste, configure `GH_TOKEN` no escopo global do BB, com `bb machine env set GH_TOKEN`.
A variável no escopo de projeto não chega ao fetch da worktree.
Uma credencial removida continua valendo até o reinício do daemon da máquina.
Sem credencial válida, o BB recusa a worktree, o worker não começa e `sync` relata a tarefa.

Os commits do worker usam `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` e `GIT_COMMITTER_EMAIL`.
Configure essas variáveis no escopo de projeto do BB: `bb machine env set NOME --project <projeto>`.
No ambiente de teste, elas apontam para a conta dedicada.

Para recuperar uma falha de provisionamento, corrija a causa e execute:
```sh
.venv/bin/python -m superagent.cli recover TASK_ID --requester alice --config config.toml --database superagent.sqlite3
```
O solicitante precisa estar em `allowed_authors`.
O comando exige tarefa aberta com thread em `error`, sem evento `turn/started` no log.
Tarefa inexistente, encerrada, sem thread ou com turno iniciado é recusada, sem criar efeito.
Outra recuperação ainda não aceita também impede o comando.
O comando grava um efeito `tell` pendente com o pedido original completo e o marcador do efeito novo.
Ele reconstrói o mesmo pedido que o spawn enviaria agora, usando a máquina e a política de aprovação da tarefa.
O próximo `dispatch` envia pela fila do BB; `recover` não envia mensagens.
Em `before_code`, o envio usa `--plan`; em `at_pr`, não usa plano.
A mensagem refaz o provisionamento. O BB não reenvia o pedido original do spawn.
O efeito usa os estados, recibos por marcador, reconciliação e `retry` existentes de `tell`.
Se a thread falhar novamente antes do primeiro turno, `sync` relata a falha e outra recuperação pode ser solicitada.
O comando retorna JSON e usa os mesmos códigos de saída de `retry`.

A primeira execução grava a referência inicial e o cursor em UTC, sem consultar o GitHub ou criar Triggers.
As execuções seguintes exigem o token e consultam desde o cursor menos 60 segundos.
O cursor recebe o instante de início do ciclo, após a obtenção da trava inicial do banco.
Se outro ciclo já gravou um cursor mais recente, o núcleo mantém esse cursor.

## Commit em execução

O comando `version` informa o commit fornecido pela variável de ambiente `SUPERAGENT_COMMIT`:

```sh
SUPERAGENT_COMMIT=abc123 .venv/bin/python -m superagent.cli version
```

A saída contém uma única linha JSON: `{"commit": "abc123"}`.
Sem a variável, ou com ela vazia, a saída é `{"commit": null}`.
O comando não exige `--config` nem `--database`, não abre banco e não faz chamadas de rede.
Ele lê somente a variável; não consulta o git. O ambiente de execução deve fornecer o valor do commit implantado.

## Nova tentativa de efeito

`retry EFFECT_ID --requester LOGIN` exige um login em `allowed_authors` e um efeito em `uncertain`.
Para `spawn`, o comando procura o recibo pelo título da thread, incluindo threads arquivadas:

- Uma correspondência: grava o recibo e `accepted`, sem reenvio.
- Múltiplas correspondências ou falha na consulta: recusa e mantém `uncertain`, com o motivo.
- Nenhuma correspondência: muda para `pending`, registrando solicitante e data. O próximo `dispatch` envia o efeito.

Para `tell`, `retry` confere a fila e o log antes de liberar o envio.
Um marcador encontrado grava `accepted`; sem marcador, grava `pending`, solicitante e data.
Se a consulta falhar, mantém `uncertain` e recusa a nova tentativa.

Para `comment`, `push` e `pr`, `retry` também confere o recibo antes de liberar o envio.
Um recibo encontrado grava `accepted`. Sem recibo, grava `pending`, solicitante e data.
Uma falha na consulta mantém `uncertain`. O comando respeita o prazo de limite da API.

`approve`, `retry` e `recover` retornam JSON. Recusas retornam `ok: false`, mensagem clara e código 1.
Uma chamada de aprovação com resultado incerto retorna o registro com `approval_state: "uncertain"`; `sync` fará a conferência.

## Limites desta fatia

- A aplicação usa `api.github.com`, inclusive para repositórios privados. GitHub Enterprise fica fora desta fatia.
- A API não oferece snapshot transacional da paginação. Alterações durante a consulta podem mover itens entre páginas.
- A sobreposição de 60 segundos permite reler eventos entre ciclos. Ela não recupera versões intermediárias nunca observadas.
- A referência inicial considera `created_at`, inclusive quando um evento antigo recebe edição recente.
- Não há reabertura de tarefa, commit statuses legados ou webhooks nesta fatia.
- O CLI não oferece chave de idempotência para spawn ou tell. Um efeito incerto pode exigir inspeção, caso seu recibo não apareça.
- Mantenha o repositório e o projeto configurados durante a vida dos efeitos; a conferência de recibos consulta esse projeto.
- A integração real com o BB depende da validação do coordenador.

Referências: [issues](https://docs.github.com/en/rest/issues/issues#list-repository-issues),
[comentários](https://docs.github.com/en/rest/issues/comments#list-issue-comments-for-a-repository) e
[limites da API](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#handle-rate-limit-errors-appropriately).

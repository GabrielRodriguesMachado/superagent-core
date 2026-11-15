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

## Laço contínuo

Execute o núcleo continuamente com intervalo de 60 segundos:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 --interval 60
```

`--interval` é obrigatório, inteiro e maior que zero, sem valor padrão.
O comando lê a configuração uma vez e executa `ingest`, `sync` e `dispatch`, nessa ordem, no mesmo processo.
Com `policy = "router"`, executa `route` entre `ingest` e `sync`, com o mesmo formato de linha JSON.
Após o último passo, espera o intervalo informado antes do próximo ciclo.
Os comandos individuais continuam disponíveis e podem executar junto do laço, com as transações existentes.

Após cada passo, stdout recebe uma linha JSON com `time` em ISO 8601 UTC, `step` e `result`:

```json
{"time":"2026-01-02T00:00:00+00:00","step":"ingest","result":{"status":"ignored","message":"Fonte GitHub ignorada pela política."}}
```

Se o passo lançar `SuperagentError`, a linha contém `error`.
No modo webhook, `result` também aparece quando há relatório de processamento das entregas.
Os passos seguintes e os próximos ciclos continuam. Resultados com `tasks_failed` também mantêm o laço ativo.
O limite de taxa mantém o resultado normal e o prazo persistido em `next_poll_at`.
Uma exceção inesperada encerra o processo com código de erro e traceback; o ambiente deve reiniciá-lo.

`SIGTERM` e `SIGINT` deixam o passo atual terminar e impedem o início de outro passo.
O tratador apenas registra a parada, sem adquirir locks. Durante a espera entre ciclos, o comando verifica essa marca a cada 100 ms.
Nessa espera, os sinais encerram o comando em até um segundo. A parada solicitada encerra o receptor de webhook e retorna código 0.
A credencial da API continua somente na variável `SUPERAGENT_GITHUB_TOKEN`.

### Cópias agendadas do banco

Para habilitar cópias locais, informe a pasta de destino ao `run`:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 \
  --interval 60 --backup-dir backups --backup-interval 86400 --backup-keep 7
```

`--backup-dir DIR` habilita as cópias e cria a pasta quando necessário.
`--backup-interval SEGUNDOS` aceita inteiro positivo e tem padrão 86400.
`--backup-keep N` aceita inteiro positivo e tem padrão 7.
Sem `--backup-dir`, o comportamento anterior permanece; informar intervalo ou retenção sem essa opção causa erro de argumentos.

O núcleo verifica as cópias na partida e no início de cada volta do laço.
Ele copia quando não há cópia ou quando a mais nova atinge o intervalo, calculado pelo instante no nome.
Assim, vários ciclos dentro do intervalo não geram várias cópias.
Na partida, um banco com versão anterior a `SCHEMA_VERSION` recebe uma cópia mesmo quando há outra recente.
Essa tentativa ocorre antes de qualquer abertura que possa migrar, inclusive a abertura do receptor de webhook.
Se o banco ainda não existir, a verificação não cria cópia nem gera erro.

A API de backup do SQLite lê uma conexão somente leitura e grava um temporário na pasta de destino.
Após `PRAGMA integrity_check` retornar `ok`, o núcleo renomeia o temporário de forma atômica.
O nome inclui o instante UTC e a versão copiada: `state-20261115T030000Z-v29.sqlite3`.
Após concluir uma cópia, o núcleo mantém as N mais novas e apaga as anteriores.
Somente arquivos com esse padrão e instante válido entram na rotação; outros arquivos permanecem intactos.

Uma cópia concluída gera uma linha JSON da etapa `backup`, com `result.file`, `result.size` em bytes e `result.schema_version`.
Uma falha gera uma linha dessa etapa com `error`, remove o temporário e permite que as outras etapas continuem.
A volta seguinte verifica novamente a necessidade de cópia pela regra do intervalo.
A política de falhas das outras etapas permanece igual.
Uma falha da cópia anterior à migração também não bloqueia a abertura do banco.

Para restaurar: pare o núcleo, copie o arquivo escolhido sobre o caminho informado em `--database` e inicie o núcleo.

### Recebimento por webhook

Para usar entregas do GitHub como fonte principal, defina `SUPERAGENT_WEBHOOK_SECRET` no ambiente e execute:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 \
  --interval 60 --webhook-port 8080 --reconcile-interval 600
```

`--webhook-port` e `--reconcile-interval` exigem uso conjunto e valores inteiros positivos.
A porta deve estar entre 1 e 65535. O intervalo de conferência é medido em segundos.
Sem essas opções, o laço mantém o comportamento anterior, sem receptor e sem exigir o segredo.
Com as opções, segredo ausente ou vazio impede a partida.

O receptor usa HTTP da biblioteca padrão, escuta na porta configurada e roda em uma thread do mesmo processo.
Ele aceita `POST /github`. Outro caminho recebe 404; outro método nesse caminho recebe 405.
O corpo tem limite de 5 MB (5.000.000 bytes); acima disso, recebe 413.
O receptor exige `Content-Length`; tamanho inválido, cabeçalhos de identificação ausentes ou transferência chunked recebem 400.
Antes de interpretar o conteúdo, confere `X-Hub-Signature-256` por HMAC SHA-256 e comparação em tempo constante.
Assinatura ausente ou inválida recebe 401. JSON inválido ou `repository.full_name` diferente do repositório configurado recebe 422.
Essas rejeições não gravam entregas. O segredo não entra no banco, nos logs nem nas mensagens de erro.

Uma entrega válida grava `X-GitHub-Delivery`, `X-GitHub-Event`, conteúdo e instante de recebimento em `webhook_deliveries`.
O receptor responde 202 somente depois do commit e sinaliza o laço para antecipar o próximo ciclo.
Se a entrega chegar durante um ciclo, o próximo começa sem esperar `--interval`.
Um identificador já gravado recebe 202 sem nova linha, inclusive após o processamento. Falha de gravação recebe 500.

`ingest` processa entregas pendentes na sequência de recebimento, usando a normalização, identidade e decisão do Fast Path existentes:

- `issues`, qualquer ação: o objeto `issue` gera evento `issue` e aplica a regra existente de encerramento sem PR próprio.
- `issue_comment`, `created` ou `edited`: o objeto `comment` gera evento `comment`; `issue.pull_request` determina o tipo da conversa.
  A associação existente transforma o evento em `pr_comment` quando existe tarefa dona do PR.
- `pull_request_review`, `submitted` ou `edited`: o objeto `review` gera evento `review`, com estado convertido para maiúsculas antes da identidade.
  Revisões sem corpo ou em `PENDING` não geram evento.
- `pull_request_review_comment`, `created` ou `edited`: o objeto `comment` gera evento `review_comment`, sujeito às regras existentes.
- `pull_request`, `closed`: encerra a tarefa dona com `merged` ou `closed`.
  Encerra também a tarefa sem PR próprio originada naquela conversa, se o fechamento for posterior à criação da tarefa.
  Essa segunda tarefa mantém o motivo `issue_closed`. O fechamento não gera Trigger pelo webhook.
- No modo webhook, `check_run` e `check_suite`, com ação `completed`, marcam tarefas abertas com PR pelo `head_sha` igual a `last_delivered_commit`.
  A associação não depende de `pull_requests`, que pode estar vazio. Sem tarefa correspondente, a entrega termina sem efeito.
- No modo webhook, `push` para `refs/heads/<repository.default_branch>` marca todas as tarefas abertas com PR daquele repositório.
  Push para outra branch ou tag não marca tarefas.
- No modo webhook, `pull_request`, com ação `opened`, `synchronize` ou `reopened`, marca somente a tarefa aberta dona desse PR.
- Outros tipos e ações: concluem a entrega sem evento. A abertura de PR continua vindo da conferência pela lista de issues.

O mesmo objeto recebido por webhook e pela API mantém uma única identidade de Trigger.
Cada entrega confirma seus eventos, fechamentos, marcas e estado final na mesma transação.
Formato inesperado gera estado `failed`, sem nova tentativa, e não bloqueia as entregas seguintes.
O campo `error` da entrega guarda somente a etapa e a classe do erro, como `normalize_delivery: ValueError`.
O motivo nunca inclui a mensagem da exceção, trechos do conteúdo, credenciais ou segredos.
Entregas concluídas recebem `processed`. Em ambos os estados finais, o conteúdo é apagado; identificador, tipo, recebimento, estado e motivo permanecem.
Falhas de banco continuam interrompendo a ingestão; a entrega não confirmada permanece pendente.
O comando avulso `ingest` também consome entregas pendentes, mantendo sua consulta normal das listas.
A política `ignore` continua sem processar eventos ou consultar a API.

O comando `deliveries` lista as entregas em JSON, na sequência de recebimento, sem exigir configuração ou credenciais:

```sh
.venv/bin/python -m superagent.cli deliveries --database superagent.sqlite3
.venv/bin/python -m superagent.cli deliveries --database superagent.sqlite3 --state failed
```

Cada item contém `delivery_id`, `event_type`, `received_at`, `state` e `error`, sem o conteúdo da entrega.
O filtro opcional `--state` aceita `pending`, `processed` ou `failed`; outros valores retornam erro de uso, com código 2.
Sem filtro, o comando lista todos os estados. Sem entregas correspondentes, retorna `[]`.
O comando abre o banco somente para leitura: não cria arquivos, não migra o esquema e não altera registros.
O banco deve ter sido atualizado pelo fluxo normal de inicialização do núcleo antes da consulta.
Entregas pendentes, processadas ou existentes antes da migração têm motivo nulo.

No modo webhook, a conferência das listas `issues`, `issues/comments` e `pulls/comments` ocorre no primeiro ciclo do processo.
Depois, ocorre quando o relógio de parede indicar o intervalo desde o início da última conferência.
O instante fica em memória; reiniciar o processo exige nova conferência.
O bloqueio por `next_poll_at` continua impedindo consultas à API, mas não impede processar entregas.
Cursor, sobreposição de 60 segundos, paginação e política de falhas da API permanecem.
Ciclos sem conferência não avançam o cursor das listas. Uma falha da API não desfaz entregas já confirmadas.
Na conferência, o núcleo também consulta todas as tarefas abertas com PR, marcadas ou não.
Nos outros ciclos, consulta somente as tarefas com `pr_read_pending` gravado no banco.
Sem tarefa marcada e sem conferência, não faz leituras por tarefa no GitHub.
Cada leitura reutiliza estado do PR, revisões, checks, trecho do log e detecção de conflito existentes.
A identidade do aviso de CI continua por tarefa e commit. Um aviso já persistido impede nova leitura do log.
O GitHub não envia evento quando surge conflito; as marcações por push e PR e a conferência permitem detectá-lo.
Se a leitura concluir com `mergeable` booleano e sem adoção de atualização pendente, a marca sai junto da gravação dos resultados.
Se o estado de merge continuar desconhecido, a tarefa fica marcada para o próximo ciclo, inclusive após uma conferência.
O encerramento da tarefa também retira a marca. Falha de leitura mantém a marca e entra em `tasks_failed`, sem bloquear outras tarefas.
Limite de taxa não apaga marcas nem impede processar entregas; mantém o tratamento e a atomicidade atuais da API.
Sem as opções de webhook, a leitura por tarefa continua em todo ciclo.

No modo webhook, o resultado de `ingest` inclui `deliveries_processed`, `deliveries_failed`, `reconciled` e `tasks_read`.
O primeiro campo conta entregas concluídas sem falha, inclusive descartes.
O segundo lista identificadores com falha definitiva; `deliveries_failed[].error` contém o mesmo motivo gravado na entrega.
`reconciled` indica se a consulta das listas começou naquele ciclo, mesmo quando terminou com erro ou limite de taxa.
`inserted` conta Triggers novos das duas fontes. Erros da API preservam o relatório das entregas na saída do passo.
`tasks_read` conta leituras por tarefa concluídas no ciclo, inclusive com merge desconhecido ou PR encerrado.
Leituras interrompidas por falha ou limite de taxa não entram nessa contagem. Sem leitura concluída, o valor é zero.
A contagem informa trabalho de leitura, mesmo quando um limite posterior impede persistir o lote da API.
No comando avulso, falhas definitivas retornam código 1 após processar as demais entregas.

## Políticas e identidade

- `ignore`: termina com sucesso antes de abrir o banco ou preparar a consulta. Não exige token nem altera arquivos.
- `explicit`: exige uma menção válida ao login completo quando a conversa ainda não tem tarefa.
  Se a conversa já tem tarefa, dispensa a menção e mantém as regras comuns.
- `candidate`: dispensa a menção e mantém as regras comuns.
- `router`: preserva o caminho de menções e tarefas existentes; encaminha pedidos admitidos sem menção para triagem por conversa.

O Fast Path verifica, nesta ordem: repositório, própria conta, autor permitido, PR sem tarefa dona, menção quando exigida e referência inicial.
O evento criado antes da referência inicial, ou no mesmo instante, recebe motivo `baseline`.
Os motivos dos ignorados são `repository`, `self`, `author`, `mention`, `baseline`, `closed`, `plan_approval` e `unowned_pr`.
Eventos de tarefas encerradas recebem `closed` antes das regras de autor e menção.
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
Nas políticas `explicit` e `router`, comentários de autores permitidos sem menção precisam do tipo da conversa.
A ingestão usa os metadados do lote ou do banco; se faltarem, consulta a issue no GitHub.
Falhas nessa consulta preservam o cursor e os eventos anteriores; limites da API mantêm o adiamento existente.

## Persistência e falhas

SQLite contém `source_state`, `conversations`, `triggers`, `tasks`, `effects`, `effect_triggers`, `plan_revisions`, `file_change_approvals`, `router_decisions`, `router_failures`, `router_decision_events`, `watchdog_occurrences`, `worker_summaries`, `memory_calls`, `repository_notes`, `note_deletions` e `router_requeues`.
A migração explícita de versão 1 para 2 preserva os Triggers existentes e acrescenta somente tarefas e efeitos.
A migração explícita de versão 2 para 3 preserva tarefas, efeitos e recibos existentes.
Ela acrescenta revisões com aprovação, comando pendente e dados da solicitação de nova tentativa.
A migração explícita de versão 3 para 4 reconstrói `effects` para aceitar `spawn` e `tell`, preservando dados e aprovações.
Um índice único parcial mantém um único `spawn` por tarefa.
`effect_triggers` vincula cada Trigger a um único efeito, incluindo o Trigger que originou cada tarefa existente.
A migração explícita de versão 4 para 5 preserva esses dados e acrescenta efeitos `comment`, `push` e `pr`.
Os efeitos novos guardam conteúdo, chave de deduplicação e dependência. As tarefas guardam `pr_number` e `last_delivered_commit`.
A migração de versão 5 para 6 acrescenta `file_change_approvals`, preservando os dados existentes.
A migração de versão 6 para 7 acrescenta `tasks.approval` e atribui `before_code` às tarefas existentes.
Também acrescenta `last_evaluated_turn_seq`, inicialmente nulo.
Cada tarefa nova grava o `approval` da configuração. Alterações posteriores da configuração não mudam esse valor.
A migração de versão 7 para 8 reconstrói `triggers`, preservando os dados, a ordem e os vínculos de `tasks` e `effect_triggers`.
Ela acrescenta tipos de evento do PR, `task_id`, `path` e `line` aos Triggers.
As tarefas recebem `closed_at` e `closed_reason`, inicialmente nulos; todas permanecem abertas.
Os efeitos `tell` recebem `tell_plan`, com a decisão persistida de exigir plano.
Nos efeitos existentes, essa decisão mantém o `approval` da tarefa.
A migração de versão 8 para 9 reconstrói `triggers` para aceitar o motivo `plan_approval`.
Ela preserva os dados, a ordem e os vínculos existentes.
A migração explícita de versão 9 para 10 reconstrói `triggers` para aceitar `router_pending` e os motivos do router.
Ela preserva dados, ordem e vínculos existentes, e acrescenta `router_decisions` e `router_decision_events`.
A migração explícita de versão 10 para 11 acrescenta `watchdog_occurrences`, sem reconstruir tabelas existentes.
Ela preserva dados e vínculos. Cada ocorrência guarda tarefa, motivo, início UTC, encerramento, detalhes e efeito de aviso.
Um índice parcial permite somente uma ocorrência aberta por tarefa e motivo.
A migração explícita de versão 11 para 12 acrescenta somente `worker_summaries`, sem reconstruir tabelas existentes.
Ela preserva dados, ordem e vínculos. A tabela guarda tarefa, turno, efeito de comentário e resposta final limitada.
Também guarda estado, modelo, instante da chamada, resumo ou erro. A chave primária é `(task_id, turn_seq)`.
Essa persistência permite aguardar o `route` e impede repetir a chamada do mesmo turno após reiniciar o processo.
A migração explícita de versão 13 para 14 reconstrói `tasks` para aceitar `issue_closed`, preservando dados, ordem e vínculos existentes.
A migração explícita de versão 14 para 15 preserva decisões e vínculos e permite várias decisões por evento.
Ela acrescenta `router_requeues` e `router_decisions.publication_required`, inicialmente zero, exceto nas perguntas existentes.
Novas perguntas e decisões inválidas gravam esse campo como 1; o recibo confirma a publicação.
Assim, decisões inválidas antigas não recebem avisos, sem recibos artificiais nem comparação de datas.
A migração explícita de versão 15 para 16 acrescenta somente `input_tokens` e `output_tokens` às três tabelas de chamadas.
Ela usa `ALTER TABLE ADD COLUMN`, sem reconstruir tabelas. Os dados e vínculos permanecem, e as colunas novas começam nulas.
A migração explícita de versão 16 para 17 reconstrói `plan_revisions`, preservando dados e vínculos das revisões por interação.
A revisão por mensagem guarda `turn_seq`, único por tarefa, e deixa `interaction_id` nulo.
`approval_effect_id` vincula a revisão ao efeito `tell` de aprovação. As duas colunas novas começam nulas nas revisões existentes.
A migração de versão 17 para 18 reconstrói `triggers` para aceitar `unowned_pr`, preservando registros, ordem e vínculos.
A migração de versão 18 para 19 reconstrói `watchdog_occurrences` para aceitar `pending_plan` e `stale_pr`.
Ela preserva registros, identificadores, recibos vinculados e o índice de uma ocorrência aberta por tarefa e motivo.
A migração de versão 19 para 20 altera somente esse índice para permitir várias ocorrências abertas de `uncertain_effect` por tarefa.
Os registros e vínculos permanecem intactos. Os demais motivos continuam limitados a uma ocorrência aberta por tarefa.
A migração de versão 20 para 21 acrescenta somente `router_failures`, preservando tabelas, registros e vínculos existentes.
A migração de versão 21 para 22 acrescenta `memory_calls.evicted`, inicialmente `[]`, preservando os registros e vínculos existentes.
A migração de versão 23 para 24 acrescenta `publication_required`, `receipt` e `publication_error` a `router_failures`, sem criar tabela.
Os registros e vínculos existentes permanecem. Os campos novos começam com zero, nulo e nulo, respectivamente.
A migração de versão 24 para 25 acrescenta `webhook_deliveries`, preservando as tabelas, os registros e os vínculos existentes.
A migração de versão 25 para 26 acrescenta `tasks.pr_read_pending`, inicialmente zero, preservando registros, ordem e vínculos existentes.
A migração de versão 26 para 27 acrescenta `webhook_deliveries.error`, inicialmente nulo, preservando registros, ordem e vínculos existentes.
A migração de versão 27 para 28 acrescenta `tasks.thread_archived_at`, inicialmente nulo, preservando registros, ordem e vínculos existentes.
Tarefas já encerradas ficam elegíveis ao arquivamento da thread pelo próximo `sync`.
A migração de versão 28 para 29 reconstrói `watchdog_occurrences` para aceitar `pr_head_diverged`, preservando registros, vínculos e o índice dos motivos existentes.
Versões desconhecidas são recusadas.

Cada consulta usa prazo de 30 segundos e páginas de até 100 itens.
A paginação segue `Link` somente dentro do endpoint consultado, para impedir envio da credencial a outro destino.
O ciclo coleta todas as páginas antes de gravar eventos, sem manter transação de escrita durante a rede.
Triggers, conversas e cursor são gravados na mesma transação.
Se uma página das listas ou sua gravação falhar, o lote da API não persiste eventos e mantém o cursor.
No modo webhook, entregas já confirmadas permanecem gravadas.
Se uma leitura específica de tarefa falhar, `ingest` registra tarefa e erro em `tasks_failed` e processa as demais.
Nesse caso, grava o ciclo, imprime o resumo e termina com código 1.

Em limite da API, seu lote altera somente `next_poll_at`; seus Triggers, conversas e cursor permanecem iguais.
No modo webhook, o processamento independente das entregas pode gravar Triggers e conversas durante esse bloqueio.
O prazo usa `retry-after` ou `x-ratelimit-reset`; se ambos existirem, prevalece o maior.
Sem prazo nos cabeçalhos, o bloqueio dura 60 segundos, conforme a orientação do GitHub para limites secundários.
Uma execução antes desse prazo não consulta a API.
Ciclos concorrentes preservam o maior prazo de limite observado. Um ciclo iniciado antes desse prazo não o limpa.
A aplicação não repete requisições automaticamente.
Se uma tarefa falhou antes do limite, o resumo mantém `tasks_failed` e o comando termina com código 1.

HTTP 401, 403 sem limite e 404 geram erro de autenticação ou acesso.
Outras falhas HTTP e redirecionamentos encerram o ciclo. Não há fallback.
O comando retorna código 1 nas falhas e código 0 na inicialização, ingestão, política `ignore` ou espera por limite.
As saídas de sucesso são JSON.

## Vigia de tarefas paradas

O vigia avisa na issue de origem quando uma tarefa aberta precisa de intervenção humana.
Ele vale para todas as políticas, inclusive `ignore`, e não usa modelo.
A tabela `[watchdog]` é obrigatória, sem valor padrão:

```toml
[watchdog]
stale_minutes = 30
# Opcional; sem esta chave, o lembrete de PR fica desligado.
# pr_stale_minutes = 1440
```

`stale_minutes` exige um inteiro maior que zero. Configurações sem essa tabela são recusadas com uma mensagem que cita `watchdog`.
O núcleo mantém os três avisos de bloqueio, separadamente por tarefa:

- `thread_error`: a thread do worker está em `error`.
- `pending_command`: existe pedido de aprovação de comando pendente na thread.
- `uncertain_effect`: existe efeito da tarefa em `uncertain`, exceto efeitos de aviso do próprio vigia.

Para esses três motivos, o prazo começa na primeira observação pelo núcleo, em UTC, e persiste entre execuções.
Quando o motivo dura `stale_minutes` ou mais, o núcleo reserva um único efeito `comment` por ocorrência.
Dois motivos simultâneos geram avisos separados. Vários comandos pendentes compartilham uma ocorrência; mudanças nessa lista não geram outro aviso enquanto ela permanecer aberta.
Efeitos incertos novos, observados juntos, compartilham uma ocorrência e seu prazo.
Efeitos observados depois recebem outra ocorrência, sem herdar o prazo nem depender da resolução dos efeitos anteriores.
Cada aviso cita os efeitos do grupo ainda incertos na preparação e seus comandos `retry`.
Um efeito já avisado não recebe outro aviso enquanto continuar incerto.

Quando uma consulta confirma que o motivo desapareceu, a ocorrência fecha.
Uma falha de consulta não confirma o desaparecimento e mantém a ocorrência anterior.
Se o motivo voltar após o encerramento, uma ocorrência nova começa com outro prazo, inclusive quando a anterior já gerou aviso.
Para efeitos incertos, cada ocorrência fecha quando nenhum efeito do seu grupo permanece em `uncertain`.
O encerramento da tarefa impede novas ocorrências e avisos, inclusive avisos pendentes; o próximo despacho fecha as ocorrências abertas.

O motivo `pr_head_diverged` acompanha a cabeça do PR quando ela difere do último commit entregue pela tarefa.
Se a cabeça corresponder ao commit do efeito `push` aceito mais recente da própria tarefa, o vigia não abre nem mantém essa ocorrência e não publica o aviso.
Isso inclui o intervalo em que o push foi aceito, mas o comentário da entrega ainda não tem recibo; o aviso de efeito incerto permanece independente.
A ingestão reutiliza a leitura e a classificação existentes do PR, sem alterar os critérios de adoção.
O aviso distingue atualização do GitHub à espera de adoção de commit de outra origem e cita os dois commits.
O prazo começa na primeira observação persistida daquela cabeça divergente.
Quando a divergência dura `stale_minutes` ou mais, o vigia reserva um efeito `comment` para a issue de origem pelo fluxo existente.
Cada tarefa recebe no máximo um aviso por commit da cabeça, inclusive após reinícios ou quando um commit já avisado reaparece.
Se a cabeça mudar, a ocorrência anterior fecha e começa outro prazo.
Se a cabeça corresponder ao commit entregue, inclusive após adoção, ou a tarefa encerrar, a ocorrência fecha.
Uma falha de consulta mantém a observação anterior; uma adoção concluída fecha a ocorrência mesmo se uma consulta posterior falhar.
O motivo não altera o acompanhamento de CI, o tratamento de conflitos nem as tentativas de adoção.

O vigia também acompanha dois motivos de espera por uma pessoa:

- `pending_plan`: a revisão mais recente de uma tarefa `before_code` tem comentário publicado, sem aprovação pedida.
  O prazo de `stale_minutes` começa quando o efeito desse comentário recebe confirmação de publicação.
  O lembrete sai uma vez por revisão e cita seu número.
  Ele orienta aprovar com um comentário contendo somente `/aprovar`, ou comentar para pedir revisão.
  Uma revisão nova encerra a ocorrência anterior e reinicia o prazo quando seu comentário é publicado.
  Uma aprovação pedida encerra a ocorrência, mesmo enquanto sua entrega ao worker estiver pendente ou incerta.
  A regra vale para planos por interação e por mensagem.
- `stale_pr`: a tarefa tem PR aberto e não registra atividade por `pr_stale_minutes`.
  A chave opcional aceita somente inteiro maior que zero. Sem ela, o lembrete de PR fica desligado.
  O prazo considera os eventos da issue e do PR, além da criação ou atualização dos efeitos da tarefa.
  Avisos do vigia e sua reingestão como comentários do agente não contam como atividade.
  Eventos editados com data antiga reiniciam o prazo na observação quando essa data não avança o início da ocorrência.
  O lembrete cita o número do PR e orienta revisar, comentar nele ou fazer o merge.
  Cada período de inatividade gera um lembrete. Atividade nova encerra a ocorrência e inicia outro prazo.
  O estado do PR usa o encerramento registrado pela ingestão, sem consulta adicional do vigia ao GitHub.

Os dois lembretes usam ocorrências persistidas e efeitos `comment` com recibo, como os três avisos existentes.
Um lembrete já enfileirado segue o envio dos demais avisos, mesmo se a ocorrência fechar; tarefas encerradas continuam sem envio.
Nenhum lembrete cria novas tentativas automáticas ou altera os prazos dos três avisos anteriores.

O `sync` aproveita o estado, o log de erro e os comandos que já consulta no BB.
Somente para threads em erro, ele acrescenta uma consulta de interações para detectar comandos pendentes simultâneos.
O `dispatch` observa efeitos incertos no banco, confere o prazo das ocorrências e envia os comentários pelo fluxo existente.
Ele observa novamente após o envio para registrar efeitos que acabaram de ficar incertos.
Essas avaliações não consultam BB, GitHub ou modelo. Somente a publicação e a reconciliação do aviso usam GitHub.
Assim, cada ciclo de `run` executa o vigia; os comandos avulsos `sync` e `dispatch` mantêm o mesmo fluxo, sem comando novo.
O `sync` registra observações, mas não publica. Execute o `dispatch` para preparar e enviar avisos, como os outros comentários.
O comando `tasks` mostra `stalled_reasons`, com `reason` e `first_seen_at`, usando somente leitura do banco.

Os textos dos avisos informam a situação, o início observado e a ação humana.
Todos os motivos mostram o início em `DD/MM/AAAA às HH:MM UTC`, convertido para UTC, sem alterar o valor gravado no banco:

- Thread em erro: “A thread está em erro desde 13/11/2026 às 02:31 UTC”, com a causa registrada em bloco de código.
  Se nenhum turno começou, o texto orienta corrigir a causa e executar `recover TASK_ID --requester LOGIN --config CONFIG --database BANCO`.
  Nos demais casos, orienta enviar uma mensagem à thread no BB.
  Se a leitura do log falhar, o aviso informa que a causa está indisponível e não sugere `recover`.
- Comando pendente: “A tarefa aguarda aprovação de comando desde 13/11/2026 às 02:31 UTC”, seguido do comando em bloco de código.
  O texto orienta aprovar ou negar no BB. Acima de 2000 caracteres, o comando termina com `[comando cortado pelo limite do vigia]`.
  O bloco usa delimitadores maiores que os delimitadores presentes no comando; seu conteúdo permanece dado externo.
- Efeito incerto: “A tarefa tem efeito incerto desde 13/11/2026 às 02:31 UTC”, com tipo e `retry EFFECT_ID --requester LOGIN --config CONFIG --database BANCO`.
  O texto pede conferir o resultado antes de solicitar a nova tentativa.

Substitua `LOGIN`, `CONFIG` e `BANCO` pelos valores da instalação ao executar os comandos sugeridos.
O vigia omite valores exatos das credenciais conhecidas do ambiente e credenciais embutidas em URLs antes de preparar o aviso.
Ele não altera argumentos apenas pelo nome da opção.
Cada comentário termina com `<!-- superagent-effect: ID -->` e usa recibo, reconciliação e limite da API comuns.
Se a resposta da publicação se perder, o próximo despacho adota o comentário pelo marcador, sem republicar.
Se não houver recibo, o efeito continua incerto e exige `retry` humano; não há repetição automática.
Um aviso incerto não gera outro aviso e não bloqueia a entrega do worker.

O vigia nunca aprova comandos, executa `recover` ou `retry`, nem faz merge.
Ele não cobre plano pendente, pedidos de alteração de arquivos, PR sem atividade, ausência genérica de progresso ou tarefas encerradas.
O comentário do plano já pede aprovação. Não há e-mail, Slack, resumo diário ou recuperação automática.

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

## Arquivamento da thread após o encerramento

No `sync`, tarefas encerradas como `merged`, `closed` ou `issue_closed`, com thread e sem `thread_archived_at`, ficam elegíveis ao arquivamento.
A regra inclui tarefas encerradas antes da migração. A ordem usa `closed_at` e, em empate, a ordem de criação no banco.
Esse caminho não altera tarefas abertas nem tarefas sem thread. Tarefas abertas mantêm a sincronização existente.

O núcleo consulta `thread show`. Se `archivedAt` já estiver preenchido, apenas registra `thread_archived_at`, sem solicitar novo arquivamento.
Os estados `idle` e `error` representam threads sem turno em execução no BB.
Se a thread estiver em outro estado ou houver interação pendente, solicita `thread stop` e não arquiva nesse ciclo.
Em um ciclo seguinte, quando estiver sem turno em execução e sem interação pendente, solicita `thread archive`.
Somente após confirmação do BB, grava `thread_archived_at` com o momento UTC do registro.
Depois desse registro, ciclos seguintes não consultam a thread encerrada.

Cada ciclo faz no máximo cinco chamadas de arquivamento; as demais ficam para ciclos seguintes.
Uma chamada que falha também consome esse limite, pois o BB pode ter arquivado a thread sem devolver o recibo.
Falhas do BB entram em `tasks_failed`, não gravam o arquivamento e não impedem o processamento das outras tarefas.
O próximo ciclo consulta novamente o BB antes de tentar arquivar.
O resultado `threads_archived` conta arquivamentos confirmados neste ciclo; registros de threads previamente arquivadas não aumentam esse contador.

O núcleo apenas arquiva a thread. Ele não remove worktree, branch nem ambiente.
Após arquivar a última thread do ambiente, o BB espera cinco minutos, executa `.bb-env-teardown.sh`, encerra os processos da worktree e a remove.
A branch e o histórico da conversa permanecem. Se uma thread for desarquivada durante esse prazo, o BB cancela a limpeza.

## Limpeza de imagens Docker

Os alvos `app-core`, `app` e `tests` declaram a etiqueta `io.superagent.project=superagent-core`.
Ao destruir a worktree de um worker, o BB executa `.bb-env-teardown.sh`, rastreado na raiz.
O script remove somente imagens com essa etiqueta que nenhum contêiner utiliza, parado ou em execução.
Ele preserva imagens sem a etiqueta, contêineres, volumes e cache de build.
Procura `docker` no `PATH`, em `$HOME/.docker/bin`, em `/usr/local/bin` e em `/opt/homebrew/bin`, nessa ordem.
Se o executável faltar, o serviço estiver parado ou a remoção falhar, informa o problema e retorna código 0.
O comando manual equivalente é:

```sh
docker image prune --all --force --filter 'label=io.superagent.project=superagent-core'
```

## Imagens e testes

A implantação da VPS, com o daemon de máquina do BB e o núcleo no mesmo contêiner, está documentada em [deploy/vps/](../deploy/vps/).

O CI executa a suíte e o Ruff em jobs separados com Python 3.12.
As regras deste repositório para agentes estão em [AGENTS.md](../AGENTS.md).
O workflow `.github/workflows/ci.yml` roda somente em pull requests.
Os jobs `pytest` e `ruff` usam a variável do repositório `CI_RUNNER` para escolher o executor.
Sem a variável, ou com ela vazia, ambos usam `ubuntu-latest`.
Defina `CI_RUNNER` como `superagent-ci` para usar a etiqueta do executor próprio.
Apagar a variável devolve o CI às máquinas do GitHub, sem alterar o workflow.
A ação oficial `astral-sh/setup-uv` instala uv 0.12.19, que fornece Python 3.12 sem depender do Python do sistema.
O workflow `.github/workflows/docker.yml` roda somente em pull requests que alteram `Dockerfile`, `pyproject.toml`, `uv.lock`, `.dockerignore` ou o próprio workflow.
Esse workflow continua em `ubuntu-latest`, independentemente de `CI_RUNNER`.
Ele constrói `app-core`, `app` e `tests`, verifica `--help` nas duas imagens de aplicação e executa a suíte completa na imagem `tests`.
A suíte roda sem rede, com `/tmp` em memória e permissão de execução (`--tmpfs /tmp:exec`).
O workflow não publica imagens e não integra os checks obrigatórios da `main`, pois não roda em todos os pull requests.

```sh
uv run --frozen --all-groups python -m pytest -q
uv run --frozen --all-groups ruff check .
uv run --frozen --all-groups ruff format .
docker build --target tests -t superagent-core-tests .
docker run --rm --network none --tmpfs /tmp:exec superagent-core-tests
docker build --target app -t superagent-core-app .
docker build --target app-core -t superagent-core-app-core .
docker run --rm -e BB_SERVER_URL -v "$PWD:/data" superagent-core-app \
  dispatch --config /data/config.toml --database /data/superagent.sqlite3
```

O alvo padrão `tests` e o CI instalam todos os grupos e executam a suíte completa com Python 3.12 e o lock de dependências.
A suíte roda em paralelo por padrão no CI, no comando acima e na imagem `tests`.
A opção `addopts = "-n auto"` em `pyproject.toml` centraliza essa configuração.
Para depurar em série, execute `uv run --frozen --all-groups python -m pytest -q -n 0`.

Cada teste deve ser independente, com pasta, banco, porta e variáveis de ambiente próprios, sem depender da ordem de execução.
Um teste que falha só de vez em quando é um defeito e deve ser corrigido assim que aparecer.
Não é aceito repetir a execução até passar, marcar o teste para ser ignorado nem aumentar o tempo de espera sem identificar a causa.
Quem encontrar a falha deve registrar o teste, a mensagem e a causa na correção.

A suíte usa `httpx.MockTransport`; uma fixture impede transporte HTTP real.
O executável `bb` simulado entra no `PATH`, registra argumentos e entrada padrão, e recebe subprocessos reais.
Os testes de queda encerram o despacho após criar a thread ou entregar a mensagem simulada e verificam a recuperação do recibo.

O alvo `app` contém Python 3.12, Node 22.19.0 e `bb-app@0.49.0`.
Ele mantém as dependências do grupo `router` e suporta todas as políticas.
O alvo `app-core` contém os mesmos executáveis, mas não instala o grupo `router`; use as políticas `explicit`, `candidate` ou `ignore`.
Nos dois alvos, `uv` e `npm` ficam nos estágios de construção; as imagens finais recebem os artefatos instalados, sem essas ferramentas.
O alvo `tests` mantém o `uv` e todos os grupos de dependências.
`BB_DATA_DIR` aponta para `/var/lib/superagent/bb`; `BB_SERVER_URL` deve ser fornecido na execução.
O banco deve ficar em um volume persistente. `ingest`, `sync` e `dispatch` executam somente um ciclo.
Para manter o laço ativo e reiniciar após uma falha inesperada:

```sh
docker run -d --name superagent-core --restart unless-stopped \
  -e BB_SERVER_URL -e SUPERAGENT_GITHUB_TOKEN -v "$PWD:/data" superagent-core-app \
  run --config /data/config.toml --database /data/superagent.sqlite3 --interval 60
```

Configure o prazo de parada do ambiente para permitir que o passo em andamento termine.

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

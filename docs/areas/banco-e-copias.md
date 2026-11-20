# Banco e cópias

## Para que serve

O estado do núcleo fica em um arquivo SQLite: eventos, tarefas, efeitos com recibos, decisões e memória.
O laço pode fazer cópias agendadas desse arquivo.

## Como funciona hoje

### Tabelas

SQLite contém `source_state`, `conversations`, `triggers`, `tasks`, `effects`, `effect_triggers`, `plan_revisions`, `file_change_approvals`,
`router_decisions`, `router_failures`, `router_decision_events`, `router_requeues`, `watchdog_occurrences`, `worker_summaries`, `memory_calls`,
`repository_notes`, `note_deletions`, `webhook_deliveries`, `read_threads`, `task_records`, `subject_versions`, `sessions`,
`page_comments`, `task_follows`, `task_visits`, `conversation_messages`, `conversation_links` e `linear_cards`.

- `conversation_messages` guarda mensagens e respostas por login, com data, estado e decisão.
  `response_to` identifica a mensagem respondida e é único, para impedir respostas duplicadas.
  `attempted_at` e `budget_repository` registram a tentativa antes da chamada e permitem contabilizar o limite diário.
  Chamadas em `running` que não concluíram viram falha; não são executadas novamente.
- `linear_cards` guarda as tentativas e cópias dos cards por mensagem da Conversa ou evento da página.
  Cada vínculo contém o identificador consultado e o endereço; `data` nulo significa card não lido.
  A cópia em `data` guarda o identificador devolvido pelo Linear, também usado nas leituras da página.
  O identificador consultado permanece como chave da tentativa para impedir outra consulta ao mesmo link.
  Uma cópia lida contém identificador, título, descrição, estado, etiquetas e endereço; `read_at` registra a hora UTC.
  A descrição tem até 8.000 caracteres, incluindo o marcador de corte do router.
  A unicidade por mensagem e identificador impede outra tentativa, inclusive após reiniciar o processo.
  O registro antecede a chamada HTTP; nenhuma transação de escrita permanece aberta durante a rede.
  Decisões `new` e `join` copiam esses registros para seus eventos na mesma transação da decisão.
  A chave e os detalhes de erros do Linear não são gravados.
- `conversation_links` liga decisões a eventos `page_request` ou tarefas existentes.
  Cada pedido guarda sua seleção de memória, lida pelo `dispatch` na criação da tarefa.
  A decisão e seus resultados locais são persistidos na mesma transação.
- `effects`: um índice único parcial mantém um único `spawn` por tarefa.
  Os efeitos `comment`, `push` e `pr` guardam conteúdo, chave de deduplicação e dependência.
  Os efeitos `tell` guardam `tell_plan`, com a decisão persistida de exigir plano.
  `retry_requested_by` e `retry_requested_at` guardam quem pediu a nova tentativa e quando.
- `effect_triggers` vincula cada Trigger a um único efeito, incluindo o Trigger que originou cada tarefa.
- `tasks` guarda `pr_number`, `last_delivered_commit`, `last_evaluated_turn_seq` e `pending_command`, o comando que aguarda aprovação na thread.
  Cada tarefa nova grava o `approval` da configuração. Alterações posteriores da configuração não mudam esse valor.
  Enquanto a tarefa está aberta, `closed_at` e `closed_reason` são nulos.
- `triggers` guarda os tipos de evento do PR, `task_id`, `path` e `line`.
  A decisão é `candidate`, `ignored` ou `router_pending`; os motivos do router estão em [triagem](triagem.md).
- `plan_revisions`: a revisão por mensagem guarda `turn_seq`, único por tarefa, e deixa `interaction_id` nulo.
  `approval_effect_id` vincula a revisão ao efeito `tell` de aprovação.
- `task_follows` guarda a escolha explícita de acompanhar ou não acompanhar uma tarefa, em `following`.
  A chave é `(task_id, login)`, com login em minúsculas. Sem registro, vale a regra automática de participação.
- `task_visits` guarda `seen_at`, o instante UTC da última visita, também com chave `(task_id, login)` e login em minúsculas.
  A escolha de acompanhamento e a visita são independentes. Cada pessoa lê apenas o resultado de seus próprios registros.
  As rotas `POST /api/tasks/<id>/follow`, `/unfollow` e `/seen` gravam essas tabelas sem efeitos externos nem despertar do laço.
  `GET /api/me/threads`, `/api/tasks` e `/api/tasks/<id>` consultam esses dados; veja [página do time](pagina.md).
- `router_decisions.publication_required`: perguntas e decisões inválidas gravam esse campo como 1; o recibo confirma a publicação.
- `router_decision_events` permite várias decisões por evento, sem repetir o par evento/decisão.
- `router_failures` guarda `publication_required`, `receipt` e `publication_error`.
- `watchdog_occurrences`: cada ocorrência guarda tarefa, motivo, início UTC, encerramento, detalhes e efeito de aviso.
  Um índice parcial permite somente uma ocorrência aberta por tarefa e motivo.
  O motivo `uncertain_effect` é a exceção: ele aceita várias ocorrências abertas por tarefa.
- `worker_summaries` guarda tarefa, turno, efeito de comentário e resposta final limitada.
  Também guarda estado, modelo, instante da chamada, resumo ou erro. A chave primária é `(task_id, turn_seq)`.
  Essa persistência permite aguardar o `route` e impede repetir a chamada do mesmo turno após reiniciar o processo.
- `router_decisions`, `worker_summaries` e `memory_calls` guardam `input_tokens` e `output_tokens` de cada chamada (ver [custo e uso](custo-e-uso.md)).
- `memory_calls.evicted` guarda as notas removidas pelo limite (ver [memória](memoria.md)).

### Versão do esquema

Ao abrir o banco para escrita, `connect`, em `superagent/common/_store.py`, aplica as migrações explícitas em ordem.
`superagent/common/_schema.py` define o SQL das migrações e a versão de destino, `SCHEMA_VERSION`.
As migrações preservam os registros e os vínculos existentes.
Versões desconhecidas são recusadas.

### Cópias agendadas

Para habilitar cópias locais, informe a pasta de destino ao `run`:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 \
  --interval 60 --backup-dir backups --backup-interval 86400 --backup-keep 7
```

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

### Restauração

Para restaurar: pare o núcleo, copie o arquivo escolhido sobre o caminho informado em `--database` e inicie o núcleo.

## Configuração

`--backup-dir DIR` habilita as cópias e cria a pasta quando necessário.
`--backup-interval SEGUNDOS` aceita inteiro positivo e tem padrão 86400.
`--backup-keep N` aceita inteiro positivo e tem padrão 7.
Sem `--backup-dir`, o núcleo não faz cópias; informar intervalo ou retenção sem essa opção causa erro de argumentos.

## Falhas e limites

Uma falha gera uma linha dessa etapa com `error`, remove o temporário e permite que as outras etapas continuem.
A volta seguinte verifica novamente a necessidade de cópia pela regra do intervalo.
A política de falhas das outras etapas permanece igual.
Uma falha da cópia anterior à migração também não bloqueia a abertura do banco.

## Onde está no código

- `superagent/common/_schema.py`: esquema, SQL das migrações e `SCHEMA_VERSION`.
- `superagent/common/_store.py`: abertura do banco, aplicação das migrações e listagens.
- `superagent/common/_backup.py`: cópia, conferência de integridade e rotação.
- `superagent/cli.py`: opções de cópia do comando `run`.
- `tests/test_backup.py`: testes das cópias.

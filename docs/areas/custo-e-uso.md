# Uso de tokens e custo estimado

## Para que serve

O núcleo registra os tokens do router e estima seu custo em dólar, por dia e por tipo de chamada.
Também registra os tokens das threads do worker e de leitura para comparar o consumo das tarefas.

## Uso do router

Cada chamada registra `input_tokens` e `output_tokens`: decisões de triagem em `router_decisions`, falhas de execução em `router_failures`.
Resumos usam `worker_summaries`; memória usa `memory_calls`.
Os campos somam o `usage_metadata` válido das mensagens do modelo naquela chamada, inclusive quando há chamadas de ferramentas.
Mensagens sem uso ou com metadados malformados não entram na soma.
Se nenhuma mensagem informar uso válido, os dois campos ficam nulos. O núcleo não estima tokens ausentes.
Um uso informado como zero permanece zero.
Tokens de raciocínio fazem parte de `output_tokens`; não há campo separado nem soma adicional.
Se o agente terminar e a validação rejeitar a saída, o registro mantém os tokens junto com o erro.
Se a triagem falhar, `router_failures` registra conversa, modelo, momento UTC e o mesmo erro sanitizado apresentado pelo ciclo.
O erro contém somente o tipo da exceção, sem sua mensagem, credenciais ou corpo da requisição.
Os callbacks do SDK preservam tokens válidos recebidos antes da exceção, inclusive de respostas parciais quando disponíveis.
Se o SDK não informar tokens, os campos ficam nulos. O núcleo não reconstrói uso a partir do texto do erro.
Cada tentativa por conversa conta como uma chamada, mesmo quando agrupa vários eventos ou solicita o modelo várias vezes.
Essas falhas entram em `usage` e no limite diário, mas continuam sem decisão.
Os eventos permanecem em `router_pending`. Após a espera, um novo ciclo pode tentar novamente, respeitando os limites diário e por ciclo.
O valor em dólar não é gravado no banco. Os limites diários e por ciclo continuam contando chamadas.

As funções `decide`, `summarize` e `remember` retornam `AgentResult`, com o valor anterior e os dois campos de tokens.
Funções injetadas que retornam somente o valor continuam funcionando; nesse caso, o núcleo registra uso nulo.
O resultado do passo `route` não inclui tokens.

### Comando usage

Com vários repositórios configurados, `usage` exige `--repository NOME` e mostra somente o uso desse repositório.

```sh
.venv/bin/python -m superagent.cli usage --config config.toml --database superagent.sqlite3
```

O comando abre o banco em modo somente leitura, sem executar migrações, e retorna uma lista JSON.
Ele considera somente o repositório da configuração, sem diferenciar maiúsculas.
Cada registro agrupa um dia UTC (`day`) e um tipo (`kind`): `triage`, `summary` ou `memory`.
Os campos são `calls`, `failed_calls`, `calls_without_usage`, `input_tokens`, `output_tokens` e `estimated_cost_usd`.
`failed_calls` conta falhas de execução da triagem, decisões inválidas e chamadas de resumo ou memória com erro registrado.
Falhas de publicação não contam como falhas do modelo.
Por exemplo, duas triagens bem-sucedidas e uma falha no mesmo dia produzem `calls: 3` e `failed_calls: 1`.
O último registro tem `day: null` e `kind: "total"`. Um banco vazio retorna somente esse total, com valores zero.
Os totais somam somente tokens conhecidos; `calls_without_usage` informa quantas chamadas ficaram sem uso registrado.
Resumos preparados sem tentativa de chamada não entram na consulta.
Com outra política, o comando retorna código 1 e `usage exige a política router.`, antes de acessar o banco.
O comando não migra o banco: um banco de versão anterior precisa de um ciclo normal antes da consulta.

### Cálculo do custo

O custo estimado usa `(input_tokens × input_price_per_mtok + output_tokens × output_price_per_mtok) / 1.000.000`.
O campo `estimated_cost_usd` é arredondado para 6 casas decimais em cada linha e no total.
O total é calculado sobre os tokens somados, antes do arredondamento, e não pela soma dos custos arredondados das linhas.
A estimativa usa os preços da configuração atual, inclusive para chamadas antigas.
Ela não distingue tokens de cache nem aplica preços específicos de leitura e escrita de cache.
Chamadas sem uso informado não entram no custo estimado.
Alterar os preços muda somente a estimativa; os tokens permanecem iguais.

### Comando metrics

```sh
.venv/bin/python -m superagent.cli metrics --config config.toml --database superagent.sqlite3 --since 2026-11-18 --until 2026-11-19
```

`--since` e `--until` aceitam data ou data e hora ISO 8601. Uma data começa à meia-noite UTC. Uma hora sem fuso usa UTC.
O período inclui `--since` e exclui `--until`. Se faltar `--until`, o comando usa o instante da consulta.
O JSON tem uma chave por repositório configurado. `--repository NOME` seleciona um repositório sem distinguir maiúsculas.
O comando abre o banco em modo somente leitura, sem migrações. Ele dispensa acesso ao GitHub, ao BB e ao modelo.

Cada repositório tem cinco blocos.

- `volume` conta criações pela data de criação da tarefa. Conta encerramentos pela data registrada pelo núcleo.
  O grupo `merged` inclui tarefas encerradas por merge. `closed` inclui as demais, inclusive as encerradas pelo fechamento da issue.
- `tasks.total` e `tasks.by_worker` medem somente as tarefas encerradas no período. As atividades dessas tarefas podem ter começado antes do período.
  Ao reservar o envio do spawn, o núcleo grava o provedor, o modelo e o esforço usados no envio. O esforço pode ser nulo.
  Tarefas sem registro do worker formam um grupo com `provider`, `model` e `reasoning_level` nulos.
  `tasks.portrait` reúne as tarefas de candidatos do retrato e das investigações.
- Em `health.watchdog_by_reason`, `occurrences` conta, por motivo, todas as ocorrências do vigia com `first_seen_at` no período.
  `warnings` conta, entre essas ocorrências, as que têm `effect_id`.
  O bloco inclui todos os motivos do vigia, mesmo com as duas contagens em zero.
  O horário da primeira observação pode preceder a publicação do aviso.
  O bloco `health` também conta efeitos por tipo e estado atual `uncertain` ou `rejected`, quando seu `updated_at` cai no período.
  Uma reconciliação pode alterar `updated_at` enquanto o efeito continua `uncertain`.
- `router` conta decisões de triagem por ação, incluindo decisões inválidas. Conta como falha uma decisão com erro ou uma falha de execução registrada.
  Soma tokens conhecidos dessas duas fontes e aplica o mesmo cálculo de custo de `usage` aos totais do período.
  Se houver tokens e a configuração não tiver preços, o custo é `null`.
- `merge` conta comentários de revisão aceitos com avaliação em `evaluations` e avaliações com cinco condições atendidas em `all_met`.
  `failed` conta reprovações em `ci`, `review`, `guardrails`, `suppressions` e `base`. Uma avaliação pode reprovar mais de uma condição.
  `not_evaluated` conta comentários aceitos com a seção de falha da avaliação.
  O comando usa a data de aceitação do efeito do comentário e conta apenas resultados gravados como metadados.
  `merged` e `refused` contam efeitos de merge aceitos e rejeitados pela data da transição.
  Um merge no período pode contar mesmo se o comentário foi aceito antes dele.
  Sem `merge_policy` ou sem eventos no período, todas as contagens de `merge` são zero.

Cada grupo em `tasks` também informa o número de tarefas.

- `plans` traz a média de revisões por tarefa e conta as tarefas com mais de uma revisão.
- `median_minutes` traz três medianas. A primeira vai da criação até o `updated_at` do primeiro comentário de plano aceito.
  A segunda vai do registro da aprovação da revisão entregue até o `updated_at` do primeiro comentário de entrega aceito.
  A terceira vai da criação até o encerramento das tarefas `merged`.
- `first_automatic_review` considera o primeiro registro de revisão automática de cada tarefa sem solicitante humano.
  Conta tarefas com revisão, vereditos `approve`, achados por classe e revisões em estado `failed`.
- `tokens` traz dois blocos em cada grupo de tarefas, `worker` e `first_automatic_review`.
  Em cada bloco, `tasks_with_usage` conta as tarefas com registro de tokens.
  `mean` informa as médias por tarefa de `total`, `output`, `cache_read`, `cache_write` e `input`, em tokens.
- `rework` calcula quatro médias por tarefa. Conta entregas com commit e comentário aceito, uma vez por entrega mesmo com vários destinos.
  Conta eventos de comentário ou revisão depois da primeira entrega e até o encerramento, com autor diferente de `agent_login` e decisão diferente de `ignored`.
  Conta falhas de CI e conflitos pelos eventos registrados para a tarefa. Uma falha anterior no contexto de um PR assumido pode não ter evento da tarefa.

Se faltar um dado necessário, a observação fica fora da média ou mediana. Sem observações, a medida retorna `null`.
Um grupo sem registros retorna contagens zero.

### Uso das threads

Ao arquivar a thread do worker, o núcleo grava os contadores na tarefa encerrada.
Ao arquivar uma thread de revisão, notas, retrato ou investigação, grava os contadores nos registros de leitura daquela thread.
O núcleo usa o acumulado do último evento `thread/tokenUsage/updated` do BB.
Ele guarda também `reasoningOutputTokens`. Se faltar o acumulado ou a leitura falhar, o arquivamento segue e os campos ficam nulos.
Se revisões reaproveitam uma thread, o acumulado inclui todo o uso dessa thread até o arquivamento.

No Codex, `inputTokens` inclui os tokens lidos do cache. No Claude Code, `inputTokens` exclui esses tokens.

## Configuração

Os preços vêm de `input_price_per_mtok` e `output_price_per_mtok`, na tabela `[router]`, descrita em [triagem](triagem.md).

## Falhas e limites

- Chamadas sem uso informado pelo SDK ficam com tokens nulos e não entram no custo estimado.
- A estimativa usa os preços atuais da configuração, inclusive para chamadas antigas, e não distingue tokens de cache.
- O comando `usage` exige a política `router`.

## Onde está no código

- `superagent/common/_usage.py`: soma dos tokens e comando `usage`.
- `superagent/improvement/_metrics.py`: medidas por período do comando `metrics`.
- `superagent/triage/_route.py`, `superagent/delivery/_worker_summary.py` e `superagent/memory/_loose_notes.py`: registro dos tokens de cada chamada.
- `tests/test_usage.py`: testes da área.

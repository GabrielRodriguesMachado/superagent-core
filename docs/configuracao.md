# Configuração

O núcleo lê o arquivo TOML indicado por `--config` ou `SUPERAGENT_CONFIG`, além das variáveis de ambiente.
O arquivo [config.example.toml](../config.example.toml) é o ponto de partida.

## Arquivo TOML

| Chave | Obrigatória | Efeito | Detalhes |
| --- | --- | --- | --- |
| `repository` | sim | Primeiro repositório acompanhado, no formato `dono/nome`. | [Ingestão](areas/ingestao-e-webhook.md) |
| `agent_login` | sim | Conta do agente no GitHub. | [Políticas](areas/ingestao-e-webhook.md#políticas) |
| `allowed_authors` | sim | Logins que podem entrar pelo GitHub, pedir trabalho, aprovar planos e usar os comandos com `--requester` ou `--approver`. | [Políticas](areas/ingestao-e-webhook.md#políticas) e [página do time](areas/pagina.md) |
| `approval` | sim | `before_code` ou `at_pr`. | [Planos e aprovação](areas/planos-e-aprovacao.md) |
| `page_public_url` | não | Endereço público da página, usado no link do fio nos PRs de tarefas `page`. | Abaixo |
| `quick_follow_up` | não | Encurta para 1 segundo a espera após um ciclo que deixa um efeito novo pendente. Padrão `true`. | [Abaixo](#quick_follow_up) |
| `[github].policy` | sim | `ignore`, `explicit`, `candidate` ou `router`. | [Políticas](areas/ingestao-e-webhook.md#políticas) |
| `[github].ci_fix_attempts` | sim | Limite de avisos de CI ou de conflito por tarefa. Inteiro maior que zero. | [Acompanhamento do PR](areas/acompanhamento-do-pr.md#limite-de-tentativas-de-correção) |
| `[watchdog]` | sim | Prazos dos avisos do vigia. | [Vigia](areas/vigia.md#configuração) |
| `[bb]` | sim | Projeto do primeiro repositório; máquina, provedor e modelo compartilhados. | Abaixo |
| `[repositories."dono/nome"]` | não | Repositório adicional, com seu `project` do BB e as chaves opcionais descritas abaixo. | [Repositórios](#repositórios) |
| `guardrails` | não | Lista de caminhos protegidos do repositório principal. | [Repositórios](#repositórios) |
| `screen_paths` | não | Lista de caminhos do front do repositório principal. | [Repositórios](#repositórios) |
| `merge_policy` | não | Aceita `"report"` para publicar as condições de merge e `"merge"` para também habilitar o merge pelo núcleo. | [Repositórios](#repositórios) |
| `[machines.<nome>]` | sim | Modo de permissão e rede de cada máquina. | Abaixo |
| `[router]` | só com `policy = "router"` | Modelo, limites e preços da triagem. | [Triagem](areas/triagem.md#configuração) |
| `[review]` | não | Liga a revisão automática. | [Revisão automática](areas/revisao-automatica.md#configuração) |
| `[notes]` | não | Com `SUPERAGENT_MEMORY_READ_TOKEN` preenchida, liga as rodadas de notas da memória. | [Memória](areas/memoria.md#configuração) |
| `[portrait]` | não | Liga as rodadas de retrato e as investigações por sinal. | [Retrato](areas/retrato.md#configuração) |

Uma configuração inválida é recusada com uma mensagem que lista as chaves a conferir.

### Edição pelo CLI

`config set` aceita as seguintes chaves:

| Tipo | Chaves |
| --- | --- |
| Texto | `approval`, `page_public_url`, `github.policy`, `bb.provider`, `bb.model`, `bb.reasoning_level`, `bb.service_tier`, `bb.observe`, `watchdog.core_machine`, `router.model`, `machines.<nome>.permission_mode` |
| Texto | `review.provider`, `review.model`, `review.reasoning_level`, `notes.provider`, `notes.model`, `notes.reasoning_level` |
| Texto | `portrait.provider`, `portrait.model`, `portrait.reasoning_level` |
| Inteiro | `github.ci_fix_attempts`, `router.daily_event_limit`, `router.cycle_event_limit`, `notes.every_merged_tasks`, `watchdog.stale_minutes`, `watchdog.pr_stale_minutes`, `watchdog.turn_minutes`, `watchdog.machine_offline_minutes`, `watchdog.core_machine_offline_minutes`, `watchdog.bb_offline_minutes`, `portrait.every_closed_tasks`, `portrait.max_interval_days` |
| Inteiro | `watchdog.close_awaiting_reply_minutes`, `watchdog.close_pending_plan_minutes`, `watchdog.close_stale_pr_minutes`, `watchdog.close_notice_minutes` |
| Inteiro | `portrait.loop_failure_cycles`, `portrait.uncertain_minutes`, `portrait.read_failure_threads`, `portrait.watchdog_warnings`, `portrait.ci_failed_tasks` |
| Inteiro | `portrait.summary_failures`, `portrait.triage_failures`, `portrait.pending_minutes` |
| Inteiro | `portrait.investigation_interval_hours` |
| Inteiro | `review.follow_up_limit` |
| Decimal | `router.input_price_per_mtok`, `router.output_price_per_mtok` |
| Booleano (`true` ou `false`) | `quick_follow_up`, `review.deliver_findings`, `review.wait_for_ci`, `machines.<nome>.network` |

`review.follow_up_limit` aceita inteiros maiores ou iguais a zero, com padrão `0`.
Use `config set review.follow_up_limit N` para limitar as [revisões de acompanhamento](areas/revisao-automatica.md#revisão-de-acompanhamento) por tarefa.

Os [limiares e o intervalo de investigação](areas/retrato.md#investigação-por-sinal) de `[portrait]` têm valores padrão. Omitir uma chave usa o padrão.
`portrait.summary_failures` e `portrait.triage_failures` contam tentativas seguidas com falha, com padrão 3.
`portrait.pending_minutes` define o limite de espera de efeitos em `pending`, com padrão 30.
As três chaves aceitam inteiros maiores que zero.

`watchdog.turn_minutes` é opcional e aceita um inteiro maior que zero. A chave liga o [aviso de turno longo](areas/vigia.md#turno-longo) na política `router`.
Use `config unset watchdog.turn_minutes` para desligar o aviso.

`watchdog.machine_offline_minutes` é opcional e aceita um inteiro maior que zero.
A chave liga o [aviso de máquina dos workers desconectada](areas/vigia.md#máquina-dos-workers-desconectada).
Depois de uma falha de consulta ao BB, o vigia aguarda o mesmo prazo de consultas bem-sucedidas antes de abrir um novo aviso de máquina.
Use `config unset watchdog.machine_offline_minutes` para desligar a verificação.

`watchdog.core_machine` aceita o nome da máquina do núcleo no BB como texto não vazio.
Use `config set watchdog.core_machine vps-superagent` para ligar o [aviso de desconexão do núcleo](areas/vigia.md#máquina-do-núcleo-desconectada).
A máquina do núcleo dispensa uma entrada em `[machines]`. A chave `bb.machine` continua indicando a máquina dos workers.
`watchdog.core_machine_offline_minutes` aceita um inteiro positivo e tem padrão de 30 minutos.
Use `config unset watchdog.core_machine_offline_minutes` para restaurar o prazo padrão.
Sem `watchdog.core_machine`, o aviso fica desligado mesmo com prazo definido. Para desligá-lo, use `config unset watchdog.core_machine`.

`watchdog.bb_offline_minutes` é opcional e aceita um inteiro maior que zero.
A chave define o prazo de abertura e a janela de recuperação do [aviso de servidor do BB sem resposta](areas/vigia.md#servidor-do-bb-sem-resposta).
Use `config set watchdog.bb_offline_minutes 5` para definir cinco minutos e `config unset watchdog.bb_offline_minutes` para suspender o aviso do servidor.
Os efeitos já enfileirados seguem a publicação normal.

`watchdog.close_awaiting_reply_minutes` e `watchdog.close_pending_plan_minutes` ativam o [encerramento por falta de resposta](areas/vigia.md#encerramento-por-falta-de-resposta) para os respectivos motivos.
`watchdog.close_stale_pr_minutes` ativa o [encerramento por inatividade no PR](areas/vigia.md#encerramento-por-inatividade-no-pr) e exige `watchdog.pr_stale_minutes`.
Cada prazo é opcional. Use `config unset` para desativar o encerramento pelo motivo correspondente.
`watchdog.close_notice_minutes` é opcional e define a antecedência do aviso, com padrão de 1440 minutos.
As quatro chaves aceitam inteiros maiores que zero. A antecedência efetiva deve ser menor que cada prazo de encerramento configurado.

Use `config authors` para os autores e `config repositories` para os repositórios adicionais.
O CLI recusa mudanças em `agent_login` e `repository`. Cada operação deve produzir um TOML válido, inclusive nas tabelas com chaves obrigatórias.

Passe um ou mais pares `CHAVE VALOR` ao `config set`. Para ligar `[review]` em um comando, informe o provedor e o modelo:

```sh
config set --config /data/config.toml review.provider codex review.model meu-modelo
```

`set` reúne todos os pares em um candidato e valida o resultado uma vez. Se uma chave se repetir ou algum par for recusado, o comando retorna 1.
Se todos os valores forem iguais aos atuais, o comando dispensa a gravação.

O comando valida o arquivo temporário antes de guardar a versão anterior ao lado do original.
Por gravação, o comando cria uma cópia com o nome do arquivo, a data e a hora UTC, e a extensão `.bak`.
Em seguida, o comando substitui o original de forma atômica. A regravação pode remover comentários do TOML.
Após a substituição, o núcleo mantém as cinco cópias mais recentes de cada arquivo, pela data no nome, e apaga as anteriores.
A limpeza considera apenas cópias com o nome e a data no formato gerado pelo núcleo. Uma falha ao apagar uma cópia preserva a gravação.
Se algum argumento, par ou candidato for recusado, o original fica intacto e o comando não cria cópia.
Os segredos ficam exclusivamente nas variáveis de ambiente.

### quick_follow_up

`quick_follow_up` é uma chave booleana opcional na raiz do TOML. Se a chave estiver ausente, vale `true`.
Use `config set quick_follow_up false` para usar sempre o `--interval` e dispensar a consulta.
Use `config set quick_follow_up true` ou `config unset quick_follow_up` para ativar a espera curta.
O laço aplica a mudança no ciclo seguinte.

### Mudanças observadas na releitura

Na partida e em cada releitura válida, `run` compara os valores das chaves abaixo com os últimos valores guardados no banco.
Se o banco ainda não tiver valores guardados, `run` só guarda os valores observados.
Para cada valor alterado, `run` registra uma mudança `config` por repositório configurado.
O registro guarda a chave em `target`, os valores anterior e novo em `config_values` e o instante da partida ou da releitura.
Um valor opcional ausente aparece como `null`.
O laço registra a mudança no banco e mantém o arquivo intacto. Consulte os registros com [`changes`](comandos.md) e a conferência no [retrato](areas/retrato.md#mudanças-em-teste).

- `bb.provider`, `bb.model`, `bb.reasoning_level` e `bb.service_tier`.
- `review.provider`, `review.model` e `review.reasoning_level`.
- `router.model` e `github.ci_fix_attempts`.
- `watchdog.stale_minutes` e `watchdog.pr_stale_minutes`.

Uma [proposta de configuração do retrato](areas/retrato.md#issues-e-tarefas-dos-candidatos) só pode alterar uma dessas chaves.
Quando a proposta recebe aprovação, o núcleo usa a mesma validação, cópia datada, troca atômica e limpeza de `config set`.
Se a validação recusar o valor, o arquivo atual continua em uso. Quando a troca conclui, o laço adota o valor no próximo ciclo.

### Repositórios

`repository` e `[bb].project` definem o primeiro repositório e seu projeto do BB.
A tabela opcional acrescenta repositórios:

```toml
[repositories."acme/outro"]
project = "proj_abc"
```

Cada entrada exige `project`, com texto não vazio, e aceita `guardrails`, `screen_paths`, `merge_policy`, `evidence` e `require_mention`.
Use `evidence = true` na raiz para o repositório principal ou na tabela do repositório adicional.
A chave aceita booleanos, vale `false` por padrão e habilita [capturas do worker](areas/publicacao-e-entrega.md#capturas-do-worker).
`config evidence set DONO/NOME true` liga as capturas e `config evidence set DONO/NOME false` desliga as capturas.
`config evidence unset DONO/NOME` remove a chave e restaura o padrão.
Use `require_mention` na raiz para o repositório principal ou na tabela do repositório adicional.
A chave aceita booleanos e vale `false` por padrão. O valor `true` exige `github.policy = "router"` e faz a issue esperar uma menção antes da triagem.
Chaves desconhecidas, projeto ausente ou vazio e repositórios repetidos são recusados.
A comparação de repositórios ignora maiúsculas e inclui o valor de `repository`.
A ordem é o repositório principal, seguido dos adicionais na ordem do arquivo.
Autores, aprovação, política, máquinas, vigia, router, revisão, notas e a configuração do retrato valem para todos os repositórios.
Cada repositório mantém sua referência inicial e seus limites do router.
A memória e as rodadas de notas são compartilhadas pelo grupo de todos os repositórios configurados.
A API, os índices e as consultas de assuntos e tarefas do router usam esse grupo.

Para configurar caminhos protegidos no repositório principal, use `guardrails` na raiz do TOML.
Para um repositório adicional, use `guardrails` na tabela dele. O valor deve ser uma lista de textos não vazios.
`config guardrails set DONO/NOME [CAMINHO ...]` substitui a lista. `config guardrails unset DONO/NOME` remove a chave.

Um caminho literal casa com o caminho exato e com os arquivos dentro dele. Por exemplo, `.github` inclui `.github/workflows/ci.yml`.
Itens com `*`, `?` ou `[` usam `fnmatchcase`. A comparação distingue maiúsculas de minúsculas e `*` inclui `/`.
Se a chave existir, o núcleo inclui `guardrails` no pedido de revisão. Uma lista vazia ativa o relatório de supressões sem proteger caminhos.
Consulte as [marcas detectadas e o formato do relatório](areas/revisao-automatica.md#guardrails-por-repositório).

`screen_paths` declara quais arquivos fazem parte do front. Use a chave na raiz para o repositório principal ou na tabela do repositório adicional.
O valor deve ser uma lista de textos não vazios. Use caminhos de arquivos, diretórios e padrões `fnmatchcase`, como em `guardrails`.
Se a chave estiver ausente, o repositório fica sem telas declaradas. Se um arquivo do diff de uma tarefa casar com a lista, o revisor deve [usar as telas alteradas](areas/revisao-automatica.md#uso-das-telas-alteradas).
`config screen-paths set DONO/NOME [CAMINHO ...]` substitui a lista. `config screen-paths unset DONO/NOME` remove a chave.

Use `merge_policy = "report"` ou `merge_policy = "merge"` na raiz para o repositório principal ou na tabela do repositório adicional.
Use `config merge-policy set DONO/NOME report` ou `config merge-policy set DONO/NOME merge` para gravar a chave.
Use `config merge-policy unset DONO/NOME` para remover a chave.

Com a chave, o comentário de uma revisão de tarefa concluída inclui a seção **Condições do merge pelo núcleo**.
A seção informa o CI, a revisão na ponta do PR, os guardrails, as supressões e a atualização em relação à base.
Ela lista os motivos das reprovações e o total de condições atendidas.
Com `report`, a decisão de merge fica com uma pessoa.
Com `merge`, o núcleo só faz o merge se as cinco condições passarem novamente para o commit revisado no envio.
Se a conferência reprovar ou o GitHub recusar o merge, o núcleo reserva um comentário de recusa com o motivo no PR da tarefa.
Consulte as [regras das cinco condições](areas/revisao-automatica.md#condições-do-merge-pelo-núcleo).

### approval

`approval` é obrigatório, sem valor padrão: `before_code` exige aprovação do plano; `at_pr` usa a revisão do PR como aprovação.

### page_public_url

A chave opcional `page_public_url` fica na raiz do TOML e aceita um endereço HTTP ou HTTPS, sem query nem fragmento.
Por exemplo: `page_public_url = "https://time.example"`.
O núcleo acrescenta `/app/#/t/ID`, usando o identificador da tarefa, e remove a barra final do endereço configurado.
Sem essa chave, o PR da tarefa `page` não inclui a linha `Fio:`.
Essa configuração não cria rotas nem altera a autenticação da página.

### [machines.<nome>]

Cada máquina exige `permission_mode`: `accept-edits`, `auto` ou `full`.
A chave opcional `network` aceita apenas booleanos e assume `false` quando ausente.
Fora de `full`, `network = true` informa no prompt de spawn e recover que o worker tem rede para instalar dependências e executar testes.
A máquina de `[bb].machine` deve existir em `[machines]`.
O exemplo usa `at_pr`, `dev-linux` em `full` e `dev-mac` em `accept-edits`.

### [bb]

A tabela `[bb]` exige `project`, `machine`, `provider` e `model`. Chaves desconhecidas são recusadas.
A chave opcional `reasoning_level` aceita texto não vazio, sem espaços; por exemplo, `reasoning_level = "high"`.
Não há nível padrão. Sem a chave, o spawn não envia a opção.
Com a chave, o spawn envia `--reasoning-level <valor>`. Os tells não enviam essa opção.
O nível vale para a thread inteira, inclusive os turnos seguintes.

A chave opcional `service_tier` aceita texto não vazio, sem espaços. Por exemplo, `service_tier = "fast"`.
O BB decide quais modos o modelo aceita. Sem a chave, o BB usa o modo padrão.

`bb.observe` aceita `all`, `list` e `notice`. O padrão é `list`.
Em `run`, `list` consulta os projetos com tarefas abertas e seleciona as threads que precisam de leitura completa.
`all` lê todas as threads de tarefas abertas.

Use `config set bb.observe notice` para selecionar `notice`.
`notice` vale em `run` com receptor ativo, `SUPERAGENT_BB_SECRET` preenchida e sinal do plugin recebido há até 180 segundos.
Se faltar uma dessas condições, o núcleo usa `list`. O núcleo reavalia o sinal no início de cada ciclo.
O `dispatch` avulso também usa `list` quando a configuração pede `notice`.

Com `notice` ativo, os leitores dispensam a lista do projeto.
Uma mudança sem aviso aparece na leitura de segurança, no primeiro ciclo em que a observação tiver mais de 300 segundos.
Na partida, `run` apaga as observações dos leitores em qualquer modo.
O laço aplica mudanças da chave no ciclo seguinte.
Aprovações, reconciliação de recibos, arquivamento e paradas consultam o BB quando seus fluxos exigem.

Use `config set bb.observe all` para ativar a leitura completa em todos os ciclos.
Use `config unset bb.observe` para voltar ao padrão. O comando avulso `sync` sempre faz a leitura completa.

## Variáveis de ambiente

| Variável | Quando é necessária | Efeito |
| --- | --- | --- |
| `SUPERAGENT_CONFIG` | Ao omitir `--config` em um comando que aceita a opção. | Indica o caminho do arquivo TOML no ambiente do CLI. |
| `SUPERAGENT_DATABASE` | Ao omitir `--database` em um comando que aceita a opção. | Indica o caminho do banco SQLite no ambiente do CLI. |
| `SUPERAGENT_INSTALACOES` | Opcional, para o [atalho remoto](comandos.md#uso-remoto-pelo-bb). | Seleciona o arquivo local de instalações no lugar de `~/.config/superagent/instalacoes.toml`. |
| `SUPERAGENT_GITHUB_TOKEN` | Em toda consulta ou escrita no GitHub. | Token da conta do agente. Com `policy = "ignore"`, a ingestão não consulta o GitHub. |
| `BB_SERVER_URL` | No ambiente de execução do núcleo. | Seleciona o servidor BB que o CLI `bb` usa. |
| `SUPERAGENT_LINEAR_API_KEY` | Opcional, para ler cards citados em mensagens humanas da página. | Sem ela, o núcleo não consulta o Linear nem expõe cards nas leituras. A chave permanece no núcleo. |
| `ANTHROPIC_API_KEY` | Com `policy = "router"`. | Credencial do modelo do router ([triagem](areas/triagem.md#configuração)). |
| `SUPERAGENT_WEBHOOK_SECRET` | Com `--webhook-port`. | Segredo que assina as entregas de webhook ([ingestão e webhook](areas/ingestao-e-webhook.md#recebimento-por-webhook)). |
| `SUPERAGENT_BB_SECRET` | Opcional, para ligar o aviso do BB no receptor iniciado com `--webhook-port`. | Segredo lido na partida para verificar [avisos assinados do BB](areas/ingestao-e-webhook.md#aviso-do-bb). |
| `SUPERAGENT_MEMORY_READ_TOKEN` | Para ligar a API da memória e as rodadas de notas. | Credencial de leitura da memória. A API exige o servidor iniciado com `--webhook-port` ([memória](areas/memoria.md#consulta-pelos-workers)). |
| `SUPERAGENT_OAUTH_CLIENT_ID` | Para ligar a entrada de pessoas pelo GitHub. | Identificador do OAuth App, lido na inicialização do servidor ([página do time](areas/pagina.md)). |
| `SUPERAGENT_OAUTH_CLIENT_SECRET` | Para ligar a entrada de pessoas pelo GitHub. | Segredo do OAuth App, lido na inicialização do servidor. Se qualquer variável OAuth faltar ou estiver vazia, `/auth/` e `/api/` retornam 404. |
| `SUPERAGENT_WEB_DIR` | Para servir o front em `/app/`. | Diretório dos arquivos construídos, lido na inicialização. Sem ele, `/app/` responde 404. As imagens `app` e `app-core` usam `/app/web` ([página do time](areas/pagina.md#arquivos-construídos)). |
| `SUPERAGENT_COMMIT` | Opcional. | Commit que o comando `version` informa ([comandos](comandos.md#version)). |

Forneça a credencial da conta do agente somente pela variável de ambiente `SUPERAGENT_GITHUB_TOKEN`.
O TOML não aceita credenciais. A aplicação não imprime respostas de erro da API nem erros internos de transporte.

Na [implantação da VPS](../deploy/vps/README.md), `SUPERAGENT_BUILD_TOKEN` fornece o segredo de construção `GIT_AUTH_TOKEN`, com acesso de leitura ao `superagent-core`.
Essa variável não entra no ambiente do contêiner; `SUPERAGENT_GITHUB_TOKEN` permanece exclusivo da execução do núcleo.

## Ambiente do BB para os workers

O servidor BB precisa de credencial git válida para buscar a base remota ao criar a worktree do worker.
No ambiente de teste, configure `GH_TOKEN` no escopo global do BB, com `bb machine env set GH_TOKEN`.
A variável no escopo de projeto não chega ao fetch da worktree.
Uma credencial removida continua valendo até o reinício do daemon da máquina.
Sem credencial válida, o BB recusa a worktree, o worker não começa e `sync` relata a tarefa.

Os commits do worker usam `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` e `GIT_COMMITTER_EMAIL`.
Configure essas variáveis no escopo de projeto do BB: `bb machine env set NOME --project <projeto>`.
No ambiente de teste, elas apontam para a conta dedicada.

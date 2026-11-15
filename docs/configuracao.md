# Configuração

O núcleo lê um arquivo TOML, informado em `--config`, e variáveis de ambiente.
O arquivo [config.example.toml](../config.example.toml) é o ponto de partida.

## Arquivo TOML

| Chave | Obrigatória | Efeito | Detalhes |
| --- | --- | --- | --- |
| `repository` | sim | Repositório acompanhado, no formato `dono/nome`. | [Ingestão](areas/ingestao-e-webhook.md) |
| `agent_login` | sim | Conta do agente no GitHub. | [Políticas](areas/ingestao-e-webhook.md#políticas) |
| `allowed_authors` | sim | Logins que podem pedir trabalho, aprovar planos e usar os comandos com `--requester` ou `--approver`. | [Políticas](areas/ingestao-e-webhook.md#políticas) |
| `approval` | sim | `before_code` ou `at_pr`. | [Planos e aprovação](areas/planos-e-aprovacao.md) |
| `[github].policy` | sim | `ignore`, `explicit`, `candidate` ou `router`. | [Políticas](areas/ingestao-e-webhook.md#políticas) |
| `[github].ci_fix_attempts` | sim | Limite de avisos de CI ou de conflito por tarefa. Inteiro maior que zero. | [Acompanhamento do PR](areas/acompanhamento-do-pr.md#limite-de-tentativas-de-correção) |
| `[watchdog]` | sim | Prazos dos avisos do vigia. | [Vigia](areas/vigia.md#configuração) |
| `[bb]` | sim | Projeto, máquina, provedor e modelo do worker. | Abaixo |
| `[machines.<nome>]` | sim | Modo de permissão e rede de cada máquina. | Abaixo |
| `[router]` | só com `policy = "router"` | Modelo, limites e preços da triagem. | [Triagem](areas/triagem.md#configuração) |
| `[review]` | não | Liga a revisão automática. | [Revisão automática](areas/revisao-automatica.md#configuração) |
| `[notes]` | não | Com `SUPERAGENT_MEMORY_READ_TOKEN` preenchida, liga as rodadas de notas da memória. | [Memória](areas/memoria.md#configuração) |

Uma configuração inválida é recusada com uma mensagem que lista as chaves a conferir.

### approval

`approval` é obrigatório, sem valor padrão: `before_code` exige aprovação do plano; `at_pr` usa a revisão do PR como aprovação.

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

## Variáveis de ambiente

| Variável | Quando é necessária | Efeito |
| --- | --- | --- |
| `SUPERAGENT_GITHUB_TOKEN` | Em toda consulta ou escrita no GitHub. | Token da conta do agente. Com `policy = "ignore"`, a ingestão não consulta o GitHub. |
| `BB_SERVER_URL` | No ambiente de execução do núcleo. | Seleciona o servidor BB que o CLI `bb` usa. |
| `ANTHROPIC_API_KEY` | Com `policy = "router"`. | Credencial do modelo do router ([triagem](areas/triagem.md#configuração)). |
| `SUPERAGENT_WEBHOOK_SECRET` | Com `--webhook-port`. | Segredo que assina as entregas de webhook ([ingestão e webhook](areas/ingestao-e-webhook.md#recebimento-por-webhook)). |
| `SUPERAGENT_MEMORY_READ_TOKEN` | Para ligar a API da memória e as rodadas de notas. | Credencial de leitura da memória. A API exige o servidor iniciado com `--webhook-port` ([memória](areas/memoria.md#consulta-pelos-workers)). |
| `SUPERAGENT_COMMIT` | Opcional. | Commit que o comando `version` informa ([comandos](comandos.md#version)). |

Forneça a credencial somente pela variável de ambiente `SUPERAGENT_GITHUB_TOKEN`.
O TOML não aceita credenciais. A aplicação não imprime respostas de erro da API nem erros internos de transporte.

## Ambiente do BB para os workers

O servidor BB precisa de credencial git válida para buscar a base remota ao criar a worktree do worker.
No ambiente de teste, configure `GH_TOKEN` no escopo global do BB, com `bb machine env set GH_TOKEN`.
A variável no escopo de projeto não chega ao fetch da worktree.
Uma credencial removida continua valendo até o reinício do daemon da máquina.
Sem credencial válida, o BB recusa a worktree, o worker não começa e `sync` relata a tarefa.

Os commits do worker usam `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` e `GIT_COMMITTER_EMAIL`.
Configure essas variáveis no escopo de projeto do BB: `bb machine env set NOME --project <projeto>`.
No ambiente de teste, elas apontam para a conta dedicada.

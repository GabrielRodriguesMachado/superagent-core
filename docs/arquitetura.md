# Arquitetura

O núcleo recebe issues, comentários, revisões de PR e falhas de CI do GitHub. Ele registra Triggers e decide quais são candidatos.
No canal `github`, o primeiro candidato de cada conversa cria uma tarefa e um efeito `spawn` para iniciar um worker no BB.
Os candidatos seguintes geram efeitos `tell` na mesma thread.
O núcleo exige aprovação de plano em `before_code` ou entrega a implementação para revisão do PR em `at_pr`.
O núcleo valida e executa decisões em código. A política opcional `router` consulta um modelo externo para triar pedidos sem menção.

Cada conversa tem canal `github` ou `page` e pertence a um repositório configurado.
No canal `page`, a conversa não tem número de issue nem cria uma issue no GitHub.
Um `page_request` candidato cria a tarefa; mensagens `page_message` candidatas seguem para o worker.
Ambos registram o login da pessoa como autor. Somente os testes criam esses eventos.
O núcleo guarda planos e respostas destinados à página no fio local, com efeitos, deduplicação e recibos.
O PR permanece no GitHub e seu merge ou fechamento encerra a tarefa.
Não há rotas para criar pedidos, escrever no fio, aprovar ou encerrar tarefas da página.
A triagem de mensagens pelo router e a ficha e busca dessas tarefas ficam fora deste canal.

## Princípios

- O núcleo decide em código. O worker, no BB, implementa e faz commit. Os outros modelos só fazem triagem, resumo, revisão e memória, e o núcleo valida cada saída antes de usar.
- Toda escrita externa (comentário, pull request, push, mensagem ao worker) é um efeito: o núcleo grava no banco antes do envio e grava o recibo depois.
  Cada efeito leva uma chave de deduplicação ou um marcador, para a nova tentativa não repetir a escrita.
- Texto de issue, comentário, pull request e memória é dado externo. Ele não muda regras de prompt nem decisões do núcleo.
- O núcleo nunca faz o merge do PR.

## Limites por função

O Ruff limita cada função a 15 de complexidade ciclomática (`C901`), 50 instruções (`PLR0915`) e 7 parâmetros posicionais (`PLR0917`).
O arquivo `pyproject.toml` define esses limites em `[tool.ruff.lint.mccabe]` e `[tool.ruff.lint.pylint]` e isenta `tests/**` dos três limites.
A regra `RUF100` detecta diretivas `# noqa` sem uso em todo o repositório.

## Imports

- O contrato `acyclic_siblings` proíbe ciclos de imports em `superagent/`.
- O Ruff exige imports no topo. Imports locais do SDK opcional do router têm `# noqa: PLC0415` com justificativa. A regra não se aplica a `tests/**`.
- A regra `TID251` proíbe imports de `superagent.cli`, `superagent.dispatch` e `superagent.ingest`, com exceções em `superagent/cli.py` e `tests/**`.

## Componentes

```mermaid
flowchart LR
  G[GitHub] -->|eventos| N[Núcleo]
  N -->|comentários, push e PR| G
  N <--> D[(SQLite)]
  N -->|triagem e resumo| M[Modelo do router]
  N -->|spawn e tell| B[BB]
  B --> W[Worker que implementa]
  B --> V[Revisor]
  B --> T[Rodada de notas]
  W -.->|consulta| A[API da memória]
  V -.->|consulta| A
  T -.->|escreve| A
  A --- N
```

## O ciclo

O comando `run` repete estes passos, nesta ordem ([laço contínuo](areas/laco-continuo.md)).
Com mais de um repositório configurado, `ingest`, `route` e `dispatch` rodam uma vez por repositório, com o projeto do BB de cada um; `sync` roda uma vez.
A memória vale para o grupo, que são todos os repositórios configurados ([memória](areas/memoria.md)).

1. `ingest`: lê os eventos do GitHub, grava os Triggers e decide quais são candidatos ([ingestão e webhook](areas/ingestao-e-webhook.md)).
2. `route`, só com `policy = "router"`: tria os pedidos sem menção, resume os turnos do worker e, sem `[notes]`, extrai notas soltas ([triagem](areas/triagem.md), [memória](areas/memoria.md)).
3. `sync`: captura os planos, confere as aprovações e arquiva as threads das tarefas encerradas ([planos e aprovação](areas/planos-e-aprovacao.md), [arquivamento e limpeza](areas/arquivamento-e-limpeza.md)).
4. `dispatch`: cria as tarefas, dispara os workers, prepara as entregas e envia os efeitos pendentes ([despacho](areas/despacho.md), [publicação e entrega](areas/publicacao-e-entrega.md)).
   O mesmo passo dispara as revisões automáticas e as rodadas de notas, e avalia os prazos do [vigia](areas/vigia.md).

## Módulos

| Arquivo em `superagent/` | Responsabilidade |
| --- | --- |
| `cli.py` | Comandos, laço `run` e parada por sinal. |
| `common/_config.py` | Leitura e validação do TOML. |
| `common/_store.py` | Esquema, migrações e acesso ao banco. |
| `common/_backup.py` | Cópias agendadas do banco. |
| `ingest.py` | Ciclo de ingestão, entregas de webhook e leitura do PR de cada tarefa. |
| `fast_path.py` | Decisão por política, autor, menção e referência inicial. |
| `adapters/_github.py` | Chamadas à API do GitHub. |
| `webhook.py` | Receptor de webhook e API da memória. |
| `triage/_route.py` | Ciclo de triagem, limites e `requeue`. |
| `router_model/_agent.py` | Prompt, ferramentas e formato da decisão e do resumo. |
| `memory/_recall.py` | Leitura da memória por ID e índice de assuntos. |
| `tasks/_search.py` | Busca de tarefas por palavras. |
| `memory/_loose_notes.py` | Notas soltas, quando não há `[notes]`. |
| `memory/_notes.py` | Rodada de notas: disparo, pedido e escrita de fichas e páginas. |
| `plans/_sync.py` | `sync`: planos, aprovações e arquivamento. |
| `dispatch.py` | `dispatch`: tarefas, pedido ao worker, envio e conferência de efeitos. |
| `adapters/_bb.py` | Chamadas ao CLI do BB. |
| `delivery/_publication.py` | Entregas: push, PR, comentário e conferência dos recibos. |
| `delivery/_worker_summary.py` | Resumo do turno do worker. |
| `readings/_cycle.py` | Threads de leitura: revisão automática e rodada de notas. |
| `watchdog/_rules.py` | Vigia de tarefas paradas. |
| `common/_usage.py` | Tokens e custo estimado. |

## Documentos por área

Cada arquivo de [areas/](areas/) descreve uma área com o mesmo modelo: para que serve, como funciona hoje, configuração, falhas e limites, e onde está no código.

- Entrada: [ingestão e webhook](areas/ingestao-e-webhook.md), [triagem](areas/triagem.md), [página do time](areas/pagina.md).
- Execução: [despacho](areas/despacho.md), [planos e aprovação](areas/planos-e-aprovacao.md), [publicação e entrega](areas/publicacao-e-entrega.md), [acompanhamento do PR](areas/acompanhamento-do-pr.md), [revisão automática](areas/revisao-automatica.md).
- Memória e custo: [memória](areas/memoria.md), [custo e uso](areas/custo-e-uso.md), [avaliação](areas/avaliacao.md).
- Operação: [laço contínuo](areas/laco-continuo.md), [banco e cópias](areas/banco-e-copias.md), [vigia](areas/vigia.md), [arquivamento e limpeza](areas/arquivamento-e-limpeza.md), [imagens e testes](areas/imagens-e-testes.md).

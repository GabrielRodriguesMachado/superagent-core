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
- O núcleo só faz o merge do PR com `merge_policy = "merge"` no repositório e as cinco condições atendidas no commit revisado.

## Limites por função

O Ruff limita cada função a 15 de complexidade ciclomática (`C901`), 50 instruções (`PLR0915`) e 7 parâmetros posicionais (`PLR0917`).
O arquivo `pyproject.toml` define esses limites em `[tool.ruff.lint.mccabe]` e `[tool.ruff.lint.pylint]` e isenta `tests/**` dos três limites.
A regra `RUF100` detecta diretivas `# noqa` sem uso em todo o repositório.

## Imports

- O contrato `acyclic_siblings` proíbe ciclos de imports em `superagent/`.
- O contrato `private_modules` restringe os imports de módulos privados ao próprio pacote.
- O contrato `layers` aplica a ordem do [mapa de pacotes](#pacotes). Permite imports entre seus itens apenas para camadas abaixo. Exige uma camada para cada módulo ou pacote diretamente abaixo de `superagent`.
- O Ruff exige imports no topo. Imports locais do SDK opcional do router têm `# noqa: PLC0415` com justificativa. A regra não se aplica a `tests/**`.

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

## Pacotes

As camadas seguem de cima para baixo. Pacotes com o mesmo número pertencem à mesma camada.

| Camada | Item em `superagent/` | Responsabilidade | Arquivos |
| --- | --- | --- | --- |
| 1 | `cli.py` | Ponto de entrada dos comandos, laço `run` e parada por sinal. | `cli.py` |
| 2 | `dispatch/` | Cria tarefas, despacha pedidos e processa os efeitos pendentes. | `__init__.py`, `_cycle.py`, `_effects.py`, `_prompt.py`, `_tasks.py`, `_tell.py` |
| 2 | `intake/` | Recebe webhooks, ingere eventos, identifica candidatos e envia reações de recebimento. | `__init__.py`, `_fast_path.py`, `_ingest.py`, `_reactions.py`, `_webhook.py` |
| 3 | `readings/` | Mantém o registro dos tipos e o ciclo comum em `_cycle.py`. Implementa `ReviewReading` em `_review.py`. | `__init__.py`, `_cycle.py`, `_review.py` |
| 4 | `improvement/` | Registra mudanças observadas e prepara métricas, retratos e investigações. Implementa `PortraitReading` e `InvestigationReading` em `_candidate_readings.py`. | `__init__.py`, `_candidate_readings.py`, `_changes.py`, `_investigation.py`, `_metrics.py`, `_portrait.py`, `_portrait_proposals.py`, `_portrait_query.py`, `_portrait_recording.py`, `_portrait_validation.py` |
| 4 | `page/` | Atende à API da página do time e gerencia autenticação e sessões. | `__init__.py`, `_api.py`, `_auth.py` |
| 5 | `plans/` | Captura planos, processa aprovações e arquiva threads encerradas. | `__init__.py`, `_sync.py` |
| 5 | `triage/` | Processa a triagem de eventos e as decisões sobre mensagens da Conversa pessoal. | `__init__.py`, `_conversation.py`, `_message_router.py`, `_route.py` |
| 6 | `memory/` | Mantém notas soltas e consulta a memória do repositório. Implementa `NotesReading` em `_notes_reading.py`. | `__init__.py`, `_loose_notes.py`, `_notes.py`, `_notes_reading.py`, `_recall.py` |
| 6 | `watchdog/` | Acompanha o estado do núcleo e registra ocorrências que exigem atenção. | `__init__.py`, `_rules.py`, `_status.py` |
| 7 | `delivery/` | Grava efeitos, prepara e confere entregas e resume turnos do worker. | `__init__.py`, `_effects.py`, `_publication.py`, `_worker_summary.py` |
| 7 | `tasks/` | Monta pedidos ao worker e fornece busca e resumos de tarefas. | `__init__.py`, `_request.py`, `_search.py` |
| 8 | `adapters/` | Integra o núcleo com BB, GitHub e Linear. | `__init__.py`, `_bb.py`, `_github.py`, `_github_oauth.py`, `_github_publication.py`, `_linear.py` |
| 8 | `router_model/` | Define prompts, ferramentas e chamadas ao modelo do router. | `__init__.py`, `_agent.py` |
| 9 | `common/` | Fornece acesso ao banco, cópias, configuração, utilitários de texto e contagem de uso. Define a interface dos tipos de leitura em `_reading.py`. | `__init__.py`, `_backup.py`, `_config.py`, `_config_cli.py`, `_reading.py`, `_schema.py`, `_store.py`, `_text.py`, `_usage.py` |

As funções `accept` e `record_failure`, em `delivery/_effects.py`, executam a transição e as reações na mesma transação.
`dispatch/_effects.py` mantém o registro completo e `readings/_cycle.py` mantém o registro para o envio de `read_spawn`.
As reações ficam em `plans`, `dispatch`, `readings`, `delivery` e `improvement`, conforme a operação que executam.

## Documentos por área

Cada arquivo de [areas/](areas/) descreve uma área com o mesmo modelo: para que serve, como funciona hoje, configuração, falhas e limites, e onde está no código.

- Uso: [mapa das funcionalidades](funcionalidades.md).
- Entrada: [ingestão e webhook](areas/ingestao-e-webhook.md), [triagem](areas/triagem.md), [página do time](areas/pagina.md).
- Execução: [despacho](areas/despacho.md), [planos e aprovação](areas/planos-e-aprovacao.md), [publicação e entrega](areas/publicacao-e-entrega.md), [acompanhamento do PR](areas/acompanhamento-do-pr.md), [revisão automática](areas/revisao-automatica.md).
- Memória e custo: [memória](areas/memoria.md), [custo e uso](areas/custo-e-uso.md), [avaliação](areas/avaliacao.md).
- Operação: [laço contínuo](areas/laco-continuo.md), [banco e cópias](areas/banco-e-copias.md), [vigia](areas/vigia.md), [arquivamento e limpeza](areas/arquivamento-e-limpeza.md), [imagens e testes](areas/imagens-e-testes.md).

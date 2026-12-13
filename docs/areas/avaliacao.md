# Avaliação

## Para que serve

As avaliações de triagem de issues e de decisão de mensagens chamam o modelo e custam dinheiro.
A avaliação da busca de tarefas relacionadas só lê um banco.
O ensaio dos contratos do BB usa uma máquina conectada e faz pedidos curtos ao modelo.

## Como funciona hoje

### Avaliação da triagem

O executor em `evals/triagem/run.py` mede a triagem antes de mudar o prompt ou o modelo.
Ele chama `superagent.router_model._agent.decide` e `superagent.triage._route.validate_decision`, sem modelo juiz, banco, publicação ou execução de tarefas.
A rodada paga não integra o pytest nem o CI. Os testes do executor usam uma função de triagem simulada.

O conjunto real fica em `evals/triagem/cases.jsonl`. Uma pessoa pode escrever um caso ou revisar uma proposta do retrato.
Para uma proposta válida, o núcleo abre uma issue com a linha JSONL pronta para acrescentar ao arquivo.
A linha usa o contexto guardado na decisão do router e traz `objects: {}`. O núcleo não guarda as consultas feitas durante a decisão.
Veja [como o retrato propõe casos](retrato.md#casos-de-avaliação-da-triagem).
Esse arquivo é separado dos três exemplos sintéticos em [examples.jsonl](../../evals/triagem/examples.jsonl), usados pelos testes.
Cada linha contém um objeto JSON em UTF-8 com estes campos:

| Campo | Conteúdo |
| --- | --- |
| `id` | Texto não vazio, único no arquivo. |
| `tags` | Lista de textos para agrupar medidas; uma tag repetida conta uma vez por caso. |
| `context` | Objeto recebido por `decide`: `conversation`, `events`, `decisions`, `open_tasks`, `notes`, `pending_event_ids` e `objects`. |
| `acceptable` | Lista não vazia das ações aceitas: `start_task`, `ask` e `ignore`. Pode aceitar mais de uma ação. |
| `note` | Texto curto que explica o caso. |

`conversation` é um objeto. `events`, `decisions`, `open_tasks` e `notes` são listas de objetos, na ordem recebida pela triagem.
Cada evento contém `identity`, `kind`, `author`, `decision`, `title` e `body` textuais, além de `reason` textual ou nulo.
Cada tarefa aberta exige `id` textual não vazio, `number` inteiro, `title` textual ou nulo, `request` textual e `pr_number` inteiro ou nulo.
Por exemplo: `{"id":"task:abc","number":55,"title":"A moda está com problema","request":"Em empate, devolver o menor valor, com teste.","pr_number":60}`.
Cada nota contém `text` textual.
`objects` é obrigatório e pode ser vazio. Cada chave é texto; cada valor é um objeto com `id` igual à chave.
O campo `type` de cada valor deve ser `conversation`, `task` ou `event`.
O executor preserva esses dados em um dicionário que também oferece `search_tasks`, sem mudar o formato dos arquivos.
A busca usa somente objetos `task` do caso e a mesma função de busca do núcleo, com até cinco resultados.
O número vem de `origin_conversation`; o título vem da conversa referenciada ou, na ausência dele, do evento de origem.
Os campos `request` e `last_summary` fornecem o pedido e o resumo para a busca.
Um caso sem objetos ou sem tarefas devolve `[]`. `recall` continua lendo os objetos pelos mesmos IDs.
O adaptador da avaliação também oferece `memory_index`, sempre com índice vazio; os casos atuais não mudam.
O teto de passos e os limites de texto são aplicados pelo router também na avaliação.
`pending_event_ids` lista identidades presentes em `events`. O executor preserva os campos adicionais do contexto.
Antes de chamar o modelo, o executor valida o arquivo inteiro. Um erro informa a linha e a causa, sem chamada paga.

Execute pela imagem `tests`, que contém `evals/`. A imagem `app` não contém esse diretório.
Forneça `ANTHROPIC_API_KEY` pelo ambiente e use um diretório de saída novo em cada rodada:

```sh
docker build --target tests -t superagent-core-tests .
mkdir -p eval-results
docker run --rm -e ANTHROPIC_API_KEY \
  -v "$PWD/evals:/app/evals:ro" -v "$PWD/eval-results:/results" \
  superagent-core-tests /app/.venv/bin/python -m evals.triagem.run \
  --cases evals/triagem/cases.jsonl --model anthropic:claude-haiku-5-5 \
  --repetitions 3 --output /results/rodada-1
```

Para experimentar o formato, substitua `cases.jsonl` por `examples.jsonl`; essa execução também gera custo.
`--model` usa o formato de `router.model`. `--repetitions` exige inteiro positivo e tem padrão 3.
As chamadas são sequenciais: todas as repetições de um caso precedem o próximo caso.
A unidade avaliada é uma chamada de triagem com o contexto completo, independentemente da quantidade de eventos.

### Arquivos de resultado

`results.jsonl` registra caso, repetição iniciada em 1, resultado, motivo, pergunta, erro, acerto e duração em segundos.
Também registra `input_tokens` e `output_tokens` por chamada; sem uso disponível, ambos ficam nulos.
Os resultados são `start_task`, `ask`, `ignore`, `invalid` ou `failed`.
`invalid` preserva a causa da validação. `failed` registra somente a classe da exceção. Ambos contam como incorretos; a rodada continua.
O executor não grava mensagens internas de exceções de execução, pois elas podem conter credenciais.

`summary.json` registra modelo, início UTC, quantidade de casos, repetições, medidas gerais, medidas por tag e `problem_cases`.
Também registra os totais conhecidos em `input_tokens` e `output_tokens`, além de `calls_without_usage`.
Essa lista contém os identificadores dos casos com alguma chamada incorreta ou com resultados diferentes entre repetições.
Cada medida contém `count`, `total` e `proportion`; quando `total` é zero, a proporção é `null`.

| Medida | Numerador / denominador |
| --- | --- |
| `correct` | Ações presentes em `acceptable` / todas as chamadas. |
| `undue_start` | `start_task` indevido / chamadas de casos que não aceitam `start_task`. |
| `lost_request` | `ignore` indevido / chamadas de casos que não aceitam `ignore`. |
| `invalid` | Saídas inválidas / todas as chamadas. |
| `failed` | Falhas de execução / todas as chamadas. |
| `stable_cases` | Casos com resultado igual em todas as repetições / todos os casos. |

A estabilidade compara somente o resultado, sem comparar motivos, perguntas ou causas. Um caso sempre inválido pode ser estável, mas continua incorreto.
As medidas por tag usam somente os casos daquela tag, com os mesmos denominadores condicionais.
Uma rodada completa retorna código 0, mesmo com erros de triagem. Arquivo inválido ou falha de leitura ou gravação retorna código 1.
O executor não sobrescreve saídas existentes. Uma falha de gravação pode deixar arquivos parciais; repita com outro diretório após corrigir a causa.

### Avaliação da busca de tarefas relacionadas

A avaliação da busca de tarefas relacionadas usa 21 casos reais do piloto:
`python -m evals.trilha.run --database BANCO --cases evals/trilha/cases.jsonl`.
O comando abre o banco somente para leitura, sem rede ou modelo, e busca entre tarefas encerradas antes da criação da tarefa avaliada.
A saída é um JSON em uma linha: `cases` conta todos os casos; `hits`, os casos com alguma issue esperada entre os três resultados;
`skipped`, os casos sem tarefa no banco; `misses` lista `issue`, `expected` e `received` de cada caso avaliado sem acerto.

### Avaliação da decisão de mensagens

`evals/conversa/run.py` chama `superagent.router_model._agent.decide_message` e `superagent.triage._message_router.validate_message_decision`.
Cada chamada avalia uma mensagem com seu contexto, mesmo quando a decisão propõe várias tarefas.
O executor não executa decisões, não publica conteúdo e não acessa o banco do núcleo.
A rodada paga fica fora do pytest e do CI. Os testes usam uma decisão simulada e três exemplos sintéticos.
Não há arquivo de casos reais nesse conjunto.

Cada linha JSONL exige `id` único, `tags`, `context`, `acceptable` e `note`.
`acceptable` lista ações aceitas entre `new`, `join`, `follow`, `answer`, `ask` e `none`.
`expected_task`, opcional, identifica a tarefa esperada em `join` ou `follow`.
`expected_repositories`, opcional, lista os repositórios esperados nas tarefas de `new`.

O contexto segue o contrato da [decisão de mensagens](triagem.md#decisão-de-mensagens-soltas).
No JSONL, `history` é uma lista de trocas anteriores a `recent`, com `speaker` e `text`.
`objects` é um dicionário de objetos por ID; cada objeto contém `id` igual à chave.
O executor adapta esses campos para as interfaces de leitura do agente.
`recall` também encontra as tarefas de `open_tasks`; objetos explícitos prevalecem quando o ID se repete.
A busca usa tarefas de `open_tasks` e objetos `task:ID` dos repositórios configurados.
Ela consulta título, pedido e `last_summary` opcional, usando a busca textual do núcleo, com até cinco resultados.
Objetos de tarefa exigem `repository` e `state`; campos ausentes usam os dados de `open_tasks`, quando disponíveis.
Sem título ou pedido em nenhuma fonte, a busca usa texto vazio nesses campos.

Execute com um diretório de saída novo e a credencial do provedor no ambiente:

```sh
uv run --frozen --all-groups python -m evals.conversa.run \
  --cases evals/conversa/examples.jsonl --model anthropic:claude-haiku-5-5 \
  --repetitions 3 --recent 5 --output eval-results/conversa-1
```

O modelo é informado pelo chamador; o executor não altera a configuração do router.
`--repetitions` exige inteiro positivo e tem padrão 3.
`--recent N` aceita de 0 a 20, com padrão 20, e mantém as N trocas mais recentes em ordem.
As trocas retiradas passam para `history`, antes das trocas mantidas; a ferramenta devolve até 20 anteriores à janela resultante.
O executor valida os casos antes de chamar o modelo e não sobrescreve resultados existentes.
O alvo Docker `tests` inclui o executor e os exemplos; `app` não inclui `evals/`.

`results.jsonl` registra caso, repetição, decisão validada, resultado, erro, tokens, duração e indicadores de acerto.
`summary.json` registra parâmetros, medidas gerais e medidas por tag; uma tag repetida no caso conta apenas uma vez.

| Medida | Significado |
| --- | --- |
| `accepted_action` | Chamadas cuja ação válida está em `acceptable`. |
| `wrong_task` | `join` ou `follow` válido com tarefa diferente de `expected_task`, quando informado. |
| `wrong_repository` | `new` válido com repositórios diferentes de `expected_repositories`, quando informado. |
| `invalid` | Saídas recusadas pelo esquema ou pelo validador. |
| `failed` | Falhas de execução, registradas somente pelo nome da classe da exceção. |
| `correct` | Ação aceita, sem divergência de tarefa nem de repositório. |
| `mean_input_tokens`, `mean_output_tokens` | Média dos consumos conhecidos; nulo quando não há consumo disponível. |
| `mean_duration_seconds` | Duração média das chamadas, incluindo falhas. |
| `calls_without_usage` | Chamadas sem informação completa de consumo. |

A comparação de repositórios ignora maiúsculas e ordem, mas preserva a quantidade de tarefas por repositório.
Uma tarefa ausente de `open_tasks` ou um repositório proibido gera `invalid`; divergências entre destinos válidos usam os indicadores específicos.
Uma ação aceita com tarefa ou repositório divergente continua contando em `accepted_action`, mas não em `correct`.
Uma rodada completa retorna 0, mesmo com decisões incorretas; erros de arquivo ou argumentos retornam 1.
Os resultados medem ação e destino, sem julgar a qualidade do texto nem acrescentar um modelo avaliador.

### Ensaio dos contratos do BB

Execute a partir do repositório, com o CLI `bb` autenticado e a versão do BB que deseja conferir.
Informe o ID de um projeto de ensaio com uma origem Git e uma máquina conectada com acesso ao clone.
Use um provedor e um modelo disponíveis nessa máquina.
Para conferir um modo de serviço específico, acrescente `--service-tier MODO`.

```sh
python -m evals.bb.run --project PROJETO --machine MÁQUINA --provider PROVEDOR --model MODELO --output DIRETÓRIO
```

O ensaio roda manualmente, fora do pytest e do CI, e reutiliza uma thread para os pedidos de modelo.

- **Base válida.** Solicita uma worktree a partir de `origin/<branch padrão>`. Aguarda com prazo até o ambiente ficar disponível e confere `id`, `branchName` e `path` em `thread show`.
- **Base inexistente.** Confere que o BB aceita o spawn para um SHA inexistente e que a thread termina em `error`, sem ambiente. O log deve registrar `invalid reference` com o SHA solicitado.
- **Terminal.** Confere a saída dos comandos, o código do comando que falha, um argumento com espaço e o diretório inicial sob `<base>/plugins/`.
- **Turno.** Confere a ordem do pedido inicial, do início e do término, além do status e da resposta final. O pedido de spawn vem sem marcador e `turn_events` atribui a ele o efeito inicial.
- **Lista de threads.** Confere que `live_threads` inclui a thread ociosa do ensaio com `id`, `status`, `updatedAt` e `hasPendingInteraction` válidos. Antes do pedido, exige `hasPendingInteraction` falso. Após o término do turno do pedido, exige que `updatedAt` seja diferente do valor anterior.
- **Modo de serviço.** Com `--service-tier`, o ensaio confere o modo no pedido de criação e no pedido seguinte da mesma thread. O segundo envio omite a opção. Sem `--service-tier`, o ensaio registra os dois modos observados sem exigir um valor.
- **Mensagem em turno.** Envia um segundo pedido durante um turno ativo. Exige o recibo `queued` com `queuedMessage.id` para `queue` e o recibo `sent` para `auto`. Confere no log que `queue` separa os pedidos em turnos e que `auto` reúne os pedidos no mesmo turno.
- **Tokens.** Lê os seis contadores inteiros que `thread_token_usage` devolve depois de um turno.
- **Plano.** Pede um plano curto e o lê na mensagem final do turno correspondente ou em uma interação pendente de plano. O Codex devolve o plano na mensagem final.
- **Limpeza.** Confere que a pasta de armazenamento existe e que `clean_thread_storage` a remove.
- **Arquivamento.** Arquiva a thread duas vezes e confere que `archivedAt` está preenchido após cada chamada. Compara a sequência e o tipo dos eventos que o núcleo lê. A comparação inclui `client/turn/requested`, `turn/started`, `turn/completed`, `item/completed` e `thread/tokenUsage/updated`. O resultado registra quantos eventos de outros tipos deixaram de aparecer.
- **Pergunta.** Pede ao agente uma pergunta pela ferramenta de pergunta do provedor. Enquanto o cartão está pendente, confere e registra `hasPendingInteraction` verdadeiro na lista de threads. Confere que o cartão aceita texto livre, que o recibo é válido e que a resposta final traz `ensaio-bb-pergunta`. Se o turno terminar sem cartão, o contrato registra esse resultado como observado e passa.

Use um diretório de saída novo para cada rodada. O ensaio grava `report.json` com versão do BB, data, resultados e eventuais falhas na finalização.
Cada contrato registra o nome, o esperado, o obtido e se passou.
O arquivo JSONL de cada contrato guarda a saída bruta do BB e o código de saída de cada chamada.
O executor avança após falhas quando o contrato seguinte tem seus pré-requisitos.
Na finalização, o executor tenta limpar o armazenamento das threads com ambiente e arquivar todas as threads que criou.
O executor imprime uma linha por contrato. Retorna `0` se todos os contratos passarem ou `1` se algum falhar.

### Ensaio do piloto

Execute manualmente `python -m evals.rehearsal.run --repository DONO/NOME --agent LOGIN --issue-file ARQUIVO --output DIRETÓRIO`.
Use um diretório sem `report.json` e um arquivo com `Título: …` na primeira linha e o corpo nas linhas seguintes.
Forneça `SUPERAGENT_REHEARSAL_TOKEN` pelo ambiente. Use o token de um autor permitido com acesso à issue, ao PR e aos checks.
O roteiro abre a issue, salva o plano do agente, envia `/aprovar`, identifica o PR que fecha a issue e espera a entrega do agente.
Com `--expect-captures N`, ele exige N ou mais imagens com legenda em um comentário de capturas, sem `Legendas ignoradas`.
O roteiro exige `Veredito: approve` e checks com sucesso no SHA da ponta. O veredito `changes` encerra a rodada.
Com `--merge`, o token precisa de permissão de merge. O roteiro envia o SHA conferido e espera o GitHub fechar a issue.
`--timeout-minutes N` limita a rodada inteira e tem padrão 15. O roteiro consulta em intervalos de pelo menos cinco segundos e respeita os limites da API.
Em caso de falha, consulte `report.json` e abra a issue ou o PR indicado para investigar. O roteiro preserva o estado no GitHub.
O terminal e o relatório registram estado, tempo desde a criação da issue e detalhe por passo. Uma falha retorna `1`. Uma rodada bem-sucedida retorna `0`.

### Quebras nas linhas do PR

Na raiz do repositório, execute `python -m evals.mutations.run --base REF --output ARQUIVO`.
Use um caminho de saída fora da worktree. Ao concluir, o roteiro sobrescreve o arquivo indicado se ele existir.
O roteiro compara a base de junção de `REF` com `HEAD`. Ele altera apenas linhas novas do diff em arquivos Python de `superagent/`, em cópias temporárias.

As quebras trocam operadores de comparação (`comparison`) ou booleanos (`boolean_operator`), removem `not` (`remove_not`), invertem booleanos (`boolean_literal`) ou somam 1 a inteiros (`increment_integer`).
Também negam condições de `if`, `while` e expressões condicionais que não sejam comparações (`negate_condition`).
Uma quebra pode trocar uma chamada solta ou um `raise` por `pass` (`replace_call_with_pass`, `replace_raise_with_pass`) ou um retorno com valor por `return None` (`replace_return_with_none`).

Para cada quebra, o pytest executa os arquivos `tests/**/test_*.py` adicionados ou alterados no diff e os arquivos de teste da ponta que importam o módulo quebrado, sem repetição.
Um arquivo de teste importa `superagent/a/_b.py` se tiver, em qualquer ponto, `import superagent.a._b`, `from superagent.a._b import nome` ou `from superagent.a import _b`. O roteiro lê os imports sem executar o teste.
O import pela fachada, `from superagent.a import nome`, conta só para quebras em `superagent/a/__init__.py`. Imports relativos e imports de arquivos que não são de teste, como `tests/conftest.py`, não contam.
O pytest para na primeira falha. A execução inicial roda uma vez todos os arquivos escolhidos, sem quebras, com `-n auto`.
Somente os comandos do pytest que o gerador inicia usam `tmp_path_retention_policy=failed` para descartar os temporários dos testes que passam.
Se faltarem testes para todas as quebras, o relatório registra zero execuções e o campo `reason` informa o motivo, também exibido no terminal. Se a execução inicial falhar ou não terminar no orçamento, o comando retorna erro sem gravar o relatório.
Uma quebra sem nenhum arquivo de teste não roda, fica fora das contagens e marca `truncated`.
Uma falha do pytest pega a quebra. Se todos os testes passarem, a quebra entra no relatório.
Se o orçamento acabar durante uma quebra, o gerador omite essa execução das contagens e marca `truncated`.

`--max N` limita a seleção a 60 por padrão. O roteiro distribui a seleção pela ordem de arquivo, linha, coluna e operador.
`--jobs N` limita o número de quebras simultâneas. Com o padrão 1, o gerador alterna os arquivos em rodízio e usa `-n auto` por quebra.
Se o tempo acabar, o corte atinge as últimas voltas, e não os últimos arquivos.
Com mais de um executor, o gerador inicia primeiro as quebras com mais arquivos de teste. O rodízio só desempata.
Se o tempo acabar com quebras na fila, ficam de fora as que têm menos arquivos de teste.
Nesse modo, cada executor usa uma worktree exclusiva do mesmo commit e um processo do pytest por quebra, sem workers do xdist.
Em caso de falha do gerador ou interrupção, o roteiro encerra os grupos de processos ativos e remove as cópias.
`--budget SEGUNDOS` limita o tempo total a 240 segundos por padrão. O roteiro restaura o arquivo depois de cada quebra.
O JSON registra `tests`, `candidates`, `run`, `killed`, `survived`, `truncated`, `seconds` e `survivors`.
`tests` lista em ordem alfabética todos os arquivos de teste usados. `survivors` segue a ordem de arquivo, linha, coluna e operador.
`truncated` indica corte por quantidade ou tempo, ou quebra sem arquivo de teste. Cada item de `survivors` tem `file`, `line`, `operator`, `original` e `mutated`. Os trechos ocupam uma linha e têm até 160 caracteres.

Em cada PR, o job `mutation-report` compara a ponta do PR com a branch base e pré-compila a biblioteca padrão e as dependências.
O job usa quatro processos do pytest na execução inicial e `--jobs 8 --max 150 --budget 600`.
O prazo de 12 minutos reserva dois minutos além do orçamento do gerador para preparar o ambiente, publicar o relatório e limpar os temporários.
`python -m evals.mutations.publish` publica o JSON no check `mutations` do commit da ponta. Se o texto exceder 65.535 caracteres, o publicador corta o fim de `survivors`, marca `truncated` e preserva a contagem `survived`.
Se o gerador falhar, o job publica o check sem lista e inclui o fim do log no resumo. A conclusão `neutral` permite o merge em ambos os casos. Se o GitHub recusar a publicação, o job falha.

### Medições do gerador

Medições no `dell-g15`, com Python 3.12.14. Os tempos incluem a execução inicial e a criação e remoção das cópias.
O PR #729 usa `78c18b6` contra `bc76dce`. O PR #714 usa `1ed4d9b` contra `8408fdb`.

| PR | Modo | Candidatas | Rodadas | Pegas | Passaram | Segundos |
|---|---|---:|---:|---:|---:|---:|
| #729 | Sequencial, 60 quebras e 240 s | 55 | 9 | 9 | 0 | 240,0 |
| #729 | Sequencial, sem corte | 55 | 55 | 50 | 5 | 822,6 |
| #729 | Paralelo, parâmetros do CI | 55 | 55 | 50 | 5 | 391,0 |
| #714 | Sequencial, 60 quebras e 240 s | 85 | 8 | 8 | 0 | 240,0 |
| #714 | Paralelo, parâmetros do CI | 85 | 85 | 60 | 25 | 550,0 |

No PR #729, os dois modos deram a mesma classificação para cada uma das 55 quebras.
Em um ensaio separado do PR #714, duas cópias sem quebras rodaram junto com os oito executores para verificar o efeito da carga.
O rodízio sem prioridade levou 639,2 s. Com prioridade, as mesmas 85 quebras levaram 569,3 s. Os controles passaram nas duas execuções.

## Configuração

A avaliação da triagem recebe `--cases`, `--model`, `--repetitions` e `--output`, e lê `ANTHROPIC_API_KEY` do ambiente.
A avaliação da busca recebe `--database` e `--cases`.
A avaliação de mensagens recebe `--cases`, `--model`, `--repetitions`, `--recent` e `--output`.

## Falhas e limites

Cada rodada faz `quantidade de casos × repetições` chamadas de triagem; cada chamada pode executar várias requisições pagas ao modelo.
O executor não aplica os limites diários de `route`. O custo depende do modelo, dos contextos e das ferramentas consultadas.
As respostas podem variar entre rodadas. A nota mede somente a ação aceita pelos casos, sem avaliar a qualidade dos textos.
O executor não calcula dólar, pois não lê a configuração do núcleo.

## Onde está no código

- `evals/triagem/run.py`, `evals/triagem/cases.jsonl` e `evals/triagem/examples.jsonl`: avaliação da triagem.
- `evals/trilha/run.py` e `evals/trilha/cases.jsonl`: avaliação da busca.
- `tests/test_triage_eval.py` e `tests/test_trilha_eval.py`: testes dos executores.
- `evals/conversa/run.py` e `evals/conversa/examples.jsonl`: avaliação de mensagens e exemplos sintéticos.
- `tests/test_message_router.py`: validação de mensagens, executor simulado e contraprova do esquema da triagem.
- `evals/bb/run.py` e `tests/test_bb_eval.py`: ensaio dos contratos do BB e teste offline do executor.

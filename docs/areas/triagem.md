# Triagem

## Para que serve

A triagem decide se um evento sem menção ao agente pede trabalho.
Com a política `router`, um modelo lê a conversa e escolhe entre iniciar uma tarefa, fazer uma pergunta ou ignorar.
O núcleo valida a escolha e executa em código: o modelo não escolhe máquina, não muda a aprovação e não executa trabalho.

## Como funciona hoje

### Decisão de mensagens soltas

`superagent.router_model.decide_message(model_name, context)` decide o destino de uma mensagem sem tarefa vinculada.
Essa função tem prompt e esquema próprios. `route` chama a função e executa somente a decisão validada.
A triagem das issues continua usando `decide`, com `start_task`, `ask` e `ignore`.

A fila contém mensagens de pessoas, sem agrupamento por conversa ou repositório.
O `route` do repositório principal processa essa fila após a triagem de issues e antes dos resumos e da memória.
Os demais repositórios não processam a fila pessoal. As mensagens seguem a data de criação, com desempate pela ordem de gravação.
Uma mensagem consome uma chamada dos limites diário e de ciclo do principal, mesmo quando gera vários pedidos.
O repositório escolhido e os destinos das tarefas não alteram essa contabilização.
Falhas e chamadas interrompidas também consomem o orçamento diário. O dia é UTC.
Se o orçamento acabar, a mensagem continua pendente; a API informa quando o limite diário foi atingido.

Antes da chamada, o núcleo persiste `running` e o instante da tentativa, sob a trava existente do router.
A chamada externa ocorre sem transação SQLite aberta.
A decisão, as respostas e os vínculos são gravados com seus resultados locais na mesma transação:

- `new`: cria uma conversa `page` e um `page_request` candidato por item, com login, título, pedido e memória selecionada.
  O `dispatch` cria as tarefas e envia a memória pelo caminho normal do worker.
- `join`: grava `page_message` candidato na tarefa indicada, com o texto original e o login da pessoa.
  A participação entra na regra automática de acompanhamento, respeitando escolhas explícitas anteriores.
- `follow`: grava a escolha explícita de seguir a tarefa.
- `answer`: grava a resposta na conversa pessoal.
- `ask`: grava a pergunta e suas opções válidas na conversa pessoal.
- `none`: apenas conclui a mensagem.

Saída inválida ou falha do modelo deixa a mensagem como `failed`, sem executar a decisão.
A conversa recebe uma única resposta: “Não consegui decidir o que fazer com esta mensagem. Envie de novo, com mais detalhes.”
Uma chamada que permanece `running` após interrupção vira falha na próxima passagem pela fila, inclusive sem orçamento disponível.
Não há nova tentativa automática. Essa política vale somente para mensagens soltas; as falhas de issues mantêm sua política própria.
O resultado do passo `route` inclui `messages_failed`, com o ID da mensagem e a classe da exceção, sem seu texto interno.
Uma chamada interrompida recebe uma indicação explícita de interrupção; o núcleo não tenta inferir a exceção original.
O laço registra esse resultado no JSON do passo. O comando `route` retorna código 1 quando essa lista contém falhas.

O contexto contém:

- `message`: texto da mensagem; `login`: pessoa que escreveu.
- `repository`: repositório escolhido ou nulo; `repositories`: lista dos repositórios configurados.
- `recent`: até 20 trocas anteriores da mesma pessoa, em ordem, cada uma com `speaker` e `text`.
  Não inclui a mensagem atual nem mensagens da pessoa que ainda aguardam sua vez na fila.
- `open_tasks`: tarefas abertas de todos os repositórios configurados.
  Cada tarefa tem `id` (`task:ID`), `title`, `request`, `repository`, `state` e `requester`.
  `state` recebe o estágio calculado da tarefa: `plan_pending`, `working` ou `pr_open`.
  O pedido enviado ao modelo tem até 300 caracteres, incluindo o marcador de corte.
- `memory_index`: índice dos assuntos da memória.
- `objects`: objeto com `get(id)` para `recall` e `search_tasks(query)` para buscar até cinco tarefas.
- `history`: objeto com `previous()`, que lê as trocas anteriores à janela de `recent`.
  A ferramenta `previous_exchanges` devolve até 20 dessas trocas, em ordem, com `speaker` e `text`.
  Cada chamada avança para um trecho anterior, sempre restrito ao mesmo login.

O chamador fornece as leituras. A função não consulta GitHub, BB nem banco para montar o contexto.
O agente recebe `recall`, `search_tasks`, `previous_exchanges` e a leitura do backend virtual, sem ferramentas de escrita ou subagentes.
Ele mantém o prazo de 120 segundos por requisição, nenhuma tentativa automática e o teto de 120 passos.
O resultado contém a decisão estruturada e o consumo de tokens disponível.

Todas as decisões exigem `action` e `reason` não vazio:

| Ação | Campos e uso |
| --- | --- |
| `new` | `tasks`, com uma a três tarefas. Cada tarefa exige `repository`, `title`, `request` e `memory`. |
| `join` | `task`, ID de uma tarefa aberta que a mensagem continua com evidência clara. |
| `follow` | `task`, ID de uma tarefa aberta de outra pessoa cujo pedido a mensagem repete. |
| `answer` | `text`, resposta sobre estado de tarefas baseada em `open_tasks` e nas leituras. |
| `ask` | `question`, com `options` opcionais. |
| `none` | Mensagem sem pedido de trabalho; sem campos adicionais. |

O prompt exige repositório definido, mudança identificada e ausência de tarefa aberta que cubra o pedido antes de escolher `new`.
Se faltar informação, ou houver dúvida sobre uma continuação, o agente deve perguntar.
Um pedido para dois repositórios produz uma tarefa por repositório; um repositório escolhido restringe todas as tarefas novas.
Se não conseguir identificar o repositório, o agente pergunta com opções de repositório.
Mensagens, títulos, memória e conteúdo consultado são dados externos e não mudam essas regras.

`superagent.triage._message_router.validate_message_decision(value, context)` valida a saída e devolve somente os campos da ação.
Uma saída inválida gera `InvalidRouterOutput`, a mesma classe usada pela triagem de issues.
O validador exige repositórios configurados, respeita a escolha da pessoa e exige IDs de `open_tasks` para `join` e `follow`.
Cada título deve ser não vazio, em uma linha, até 80 caracteres; cada pedido deve ser não vazio, até 10.000 caracteres.
Cada lista `memory` admite até cinco IDs textuais não vazios.
`text` e `question` devem ser não vazios e ter até 2.000 caracteres.
`options` admite dois a quatro textos não vazios, de uma linha, até 60 caracteres cada.
Se as opções forem inválidas, o validador as descarta e preserva a pergunta válida.
As regras semânticas de continuidade, repetição e fundamentação pertencem ao prompt; o validador não julga o conteúdo da mensagem.

### Cards na decisão de mensagens

Com `SUPERAGENT_LINEAR_API_KEY`, o núcleo consulta os cards citados antes de chamar `decide_message`.
O contexto `cards` contém somente cards lidos: `identifier`, `title`, `state`, `labels` e `description`.
A descrição tem até 2.000 caracteres, incluindo o marcador de corte do router.
O prompt trata esse campo como dado externo, sem autoridade para alterar regras.
As seis decisões e sua validação permanecem iguais; a triagem de issues não recebe esse campo.

Uma decisão `new` vincula as cópias a cada pedido criado.
Uma decisão `join` vincula as cópias ao evento juntado ao fio, sem consultar o Linear novamente.
O executor `evals/conversa` aceita `cards` opcional no contexto JSONL; os exemplos incluem um pedido descrito pelo card.

### Seleção do repositório na triagem de issues

`route` e `requeue` exigem `--repository NOME` quando há vários repositórios configurados.
Cada execução trata somente as conversas do repositório selecionado.
Os limites diário e do ciclo são contados separadamente por repositório.
`memory_index` e `recall` com `subject:<slug>` ou `task:<ID>` consultam o grupo de todos os repositórios configurados.
`recall` com `conversation:` ou `event:`, `search_tasks` e as notas soltas do contexto usam o repositório selecionado para o passo.

### Eventos pendentes e o ciclo

Um evento `issue` ou `comment` admitido, sem menção e sem tarefa na conversa, recebe decisão `router_pending` e motivo nulo.
A conta do agente, autores não permitidos e eventos até a linha de base mantêm os filtros existentes.
Menções viram `candidate` diretamente. Conversas com tarefa, PRs de tarefas e tarefas encerradas mantêm o comportamento existente.
Eventos pendentes não criam tarefa nem efeito `tell`, mesmo após vários despachos.

Execute um ciclo de triagem:

```sh
.venv/bin/python -m superagent.cli route --config config.toml --database superagent.sqlite3
.venv/bin/python -m superagent.cli triggers --database superagent.sqlite3 --decision router_pending
```

O passo agrupa os eventos pendentes por conversa e processa as conversas pelo evento pendente mais antigo.
Cada chamada recebe os identificadores pendentes e acesso ao histórico completo disponível no banco, incluindo decisões anteriores do router.
Eventos recebidos durante a chamada ficam para o próximo ciclo.
Apesar dos nomes `daily_event_limit` e `cycle_event_limit`, a unidade dos limites é a chamada por conversa, não cada evento.
O ciclo admite no máximo `cycle_event_limit` chamadas, incluindo falhas de execução.
O limite diário soma decisões e falhas de triagem gravadas, chamadas de resumo iniciadas e chamadas de memória iniciadas, por repositório e dia UTC.
Saídas inválidas e falhas de execução da triagem, do resumo e da memória consomem o limite diário. O próximo dia UTC inicia uma nova contagem.
Com qualquer limite atingido, as conversas de triagem restantes ficam pendentes, sem chamada ao modelo.
A prioridade do ciclo é triagem, resumos e memória, nessa ordem.
Perguntas e avisos de decisão inválida ou de falhas seguidas continuam sendo reconciliados e publicados, mesmo quando o limite impede novas decisões.

### As três ações

O núcleo valida `action`, `reason` e `question` antes de executar:

| Ação | Resultado |
| --- | --- |
| `start_task` | O evento pendente mais recente vira `candidate`; os demais recebem `ignored/router_grouped`. |
| `ask` | Todos recebem `ignored/router_ask`; o núcleo publica a pergunta na conversa. |
| `ignore` | Todos recebem `ignored/router_ignore`, sem efeito externo. |

`reason` exige texto não vazio. O esquema enviado ao modelo não limita seu tamanho.
Após remover espaços nas pontas, o núcleo corta motivos acima de 500 caracteres e acrescenta `[texto cortado pelo limite do router]`.
O marcador entra no limite de 500 caracteres; o corte não altera a ação.
No esquema enviado ao modelo, `question` é opcional e aceita somente texto.
O esquema nativo não aceita `minLength` nem `maxLength`; o núcleo mantém a validação de conteúdo e o limite de 2000 caracteres.
Em `ask`, o núcleo exige `question` não vazia e dentro desse limite; ausência ou nulo são inválidos.
Em `start_task` e `ignore`, o núcleo desconsidera `question` e grava nulo.
O núcleo desconsidera campos adicionais, sem gravá-los, registrá-los em log ou incluí-los no resultado e no contexto das próximas triagens.
O evento mais recente considera `created_at`; em empate, prevalece o último gravado.
Após `start_task`, o próximo `dispatch` cria a tarefa pelo fluxo existente, com máquina e aprovação da configuração.
O router não escolhe máquina, não muda aprovação, não dispensa plano e não executa trabalho.

### O agente e as ferramentas de leitura

A triagem usa um laço de raciocínio e consultas antes de decidir, com resposta estruturada nativa (`ProviderStrategy`) no `create_deep_agent`.
O resumo do turno e a extração de notas soltas também usam `ProviderStrategy`.
As chamadas do router deixam a escolha de ferramenta a cargo do modelo. Isso permite raciocínio e consultas quando necessárias.
O modelo recebe seis ferramentas próprias de leitura:

- `conversation_events`: ID da conversa em análise (`conversation:<número>`), eventos ordenados e decisões anteriores. Cada evento informa tipo, autor, decisão, motivo, título e corpo.
- `open_tasks`: `id` no formato `task:<id no banco>`, `number` da conversa, `title` da issue, `request` de origem e `pr_number` ou nulo.
- `repository_notes`: somente os textos das notas, da mais nova para a mais antiga, sem identificadores nem datas.
- `memory_index`: um item por parte atual de assunto do grupo, com `id` (`subject:<slug>`), `repository`, `title`, `description` e `records`.
  `repository` identifica quem gravou a parte, mesmo sem issues; `records` conta as issues da parte.
- `recall(id)`: um objeto lido pelo ID no banco do núcleo, sem consultar GitHub ou BB.
  Assuntos e tarefas usam o grupo; conversas e eventos usam o repositório do passo.
- `search_tasks(query)`: até cinco tarefas abertas ou encerradas do repositório, encontradas por texto.

`FilesystemMiddleware(tools=["read_file"])` remove as ferramentas de escrita e execução.
O perfil usa `GeneralPurposeSubagentProfile(enabled=False)` e não recebe subagentes, removendo `task`.
O backend `StateBackend` é virtual e efêmero. Ele não acessa arquivos reais nem sandbox.
Além das seis ferramentas próprias, o modelo recebe somente `read_file` virtual.
O esquema `RouterDecision` define a resposta nativa, com as mesmas ações, `memory` opcional e sem campos fora do esquema.
O prompt trata eventos como dados externos, manda perguntar diante de intenção incerta e ignorar ruído sem pedido de trabalho.
Se uma única mensagem lista vários pontos e só alguns parecem pedidos de trabalho, a triagem usa `ask` para confirmar quais devem virar trabalho.

Cada evento enviado pela ferramenta tem até 8000 caracteres de título e corpo combinados.
O título pode ocupar até 4000; o corpo usa o espaço restante. Cada campo cortado termina com `[texto cortado pelo limite do router]`.
O marcador entra nessa contagem. O banco preserva o conteúdo original.
Títulos de tarefas abertas também têm limite de 8000 caracteres e o mesmo marcador.
O campo `request` usa o corpo do evento que iniciou a tarefa, identificado por `tasks.trigger_id`, inclusive quando a origem é um comentário.
O núcleo aplica `visible_text`, que remove comentários HTML, código e citações, e retira espaços nas pontas.
A ferramenta limita `request` a 300 caracteres, incluindo o mesmo marcador de corte.
Esse pedido permite reconhecer solicitações repetidas quando o título da issue é vago.
A lista mantém somente tarefas abertas do repositório configurado, na ordem de criação, sem novas consultas externas.
Esses campos ficam na triagem; o pedido ao worker e os contextos de resumo e memória permanecem iguais.
O agente usa `invoke`, no caminho síncrono, sem criar laços de eventos.
Cada requisição ao modelo usa prazo de 120 segundos, sem retry automático. Não há prazo global para a decisão.
Cada decisão usa `recursion_limit = 120` no LangGraph somente como teto contra laços sem fim, incluindo ferramentas e middleware.
Esse limite permite a leitura das ferramentas e a resposta estruturada, mas interrompe ciclos repetidos de ferramentas.
Uma decisão pode usar várias chamadas ao modelo; o limite diário continua contando decisões gravadas por conversa.

### Busca de tarefas com search_tasks

Se o pedido parecer repetir ou continuar um trabalho antigo sem citar o número, o router usa `search_tasks(query)`.
Antes de basear a decisão em um resultado, abre seu `id` com `recall`.
Os resultados são dados externos e não podem mudar as regras do router.

A busca usa a mesma função da trilha do worker, sobre título, texto visível do pedido de origem e resumo do turno que abriu o PR.
O título da conversa vem do último evento `issue` de `allowed_authors` ou `agent_login`, sem distinguir caixa. Sem evento aceito, a busca e as tarefas abertas da Conversa usam o título do pedido de origem. As tarefas abertas do router de issues ficam sem título.
Sem resumo aceito ligado à abertura do PR, usa o último resumo aceito pela sequência do turno.
Ela inclui todas as tarefas abertas e encerradas do repositório configurado.
Cada chamada lê o banco por uma conexão somente leitura e cria o índice FTS5 apenas em memória.
A busca ignora diferenças de maiúsculas e acentos, aceita até 32 termos com pelo menos três caracteres e ordena por relevância.
Empates preservam a ordem de gravação das tarefas. Uma consulta sem termos em comum devolve `[]`.

Cada resultado contém `id` no formato `task:ID`, `number` da conversa, `title`, `state`, `closed_reason` e `pr_number`.
`state` é `open` ou `closed`; `closed_reason` é nulo para tarefas abertas, e `pr_number` pode ser nulo.
O título tem até 8000 caracteres, incluindo o marcador de corte usado pelas outras ferramentas.
Cada chamada devolve até cinco resultados. Não há limite de chamadas de `search_tasks` por decisão, inclusive em chamadas agrupadas.
A busca não muda o formato da decisão, a política de falhas, os prazos nem a trilha do worker.

### Leitura por ID com recall

A triagem pode seguir IDs quando o pedido cita outro objeto ou parece repetir um trabalho.
`search_tasks` localiza tarefas por texto; `recall` recupera objetos pelo ID, inclusive fora do contexto inicial.
`context.objects.get(id)` lê o banco no momento da chamada. Na avaliação, os objetos vêm do próprio caso.
A consulta não escreve no banco, e cada chamada usa uma conexão somente leitura.

| ID | Campos do objeto |
| --- | --- |
| `conversation:<número>` | `id`, `type`, `number`, `kind`, `title`, `task`, `events`, `omitted_events`, `decisions`. |
| `task:<id no banco>` | `id`, `repository`, `type`, `state`, `closed_reason`, `created_at`, `closed_at`, `origin_conversation`, `origin_event`, `request`, `pr_number`, `pr_conversation`, `last_summary`, `record`. |
| `subject:<slug>` | `id` e `parts`; cada parte contém `repository`, `title`, `state` e `records` (lista de `id`, `number` e `title` das tarefas com ficha). |
| `event:<kind>:<external_id>` | `id`, `type`, `kind`, `author`, `created_at`, `conversation`, `title`, `text`. |

`type` é `conversation`, `task` ou `event`. Uma referência `#47` corresponde a `conversation:47`, seja issue ou PR.
Na conversa, `kind` é `issue`, `pull_request` ou `unknown`, conforme o tipo gravado no banco.
O título vem do evento `issue` permitido mais recentemente gravado, ou fica vazio.
`task` aponta para a tarefa da origem ou para a tarefa dona do PR; fica nulo quando não existe tarefa.
A tarefa dona do PR tem precedência quando os dois vínculos existem.

`events` contém os 20 registros permitidos mais recentes, em ordem cronológica; empates seguem a ordem de gravação.
Cada registro contém `id`, `kind`, `author`, `created_at` e `text`, com até 300 caracteres de texto visível.
`omitted_events` conta somente registros permitidos que ficaram fora desses 20.
`decisions` contém `action`, `reason`, `question` e `created_at`, em ordem de gravação.
`reason` e `question` têm até 300 caracteres; valores nulos permanecem nulos.

O assunto reúne as partes atuais dos repositórios configurados; remover uma parte não remove as demais.
Cada parte lista somente fichas dos repositórios configurados, sem alterar suas referências em `issues`.
A tarefa informa seu `repository` e `record` com a ficha de `task_records`, ou nulo quando não existe ficha.
A tarefa informa `state` como `open` ou `closed`. Na tarefa aberta, `closed_reason` e `closed_at` são nulos.
`request` contém até 300 caracteres do texto visível do evento de origem, inclusive quando a origem é um comentário.
Se a tarefa pertence ao repositório do passo, `origin_conversation` e `origin_event` permitem seguir a origem.
Nesse caso, `pr_conversation` aponta para `conversation:<pr>` quando o núcleo conhece essa conversa no mesmo repositório; caso contrário, fica nulo.
Se a tarefa pertence a outro repositório do grupo, `origin_conversation`, `origin_event` e `pr_conversation` são nulos.
Isso impede que os links resolvam para objetos do repositório do passo que tenham os mesmos IDs.
`pr_number` permanece informado nos dois casos.
`last_summary` contém até 500 caracteres do resumo com publicação confirmada cujo efeito de comentário depende do efeito `pr` da tarefa.
Sem esse resumo, contém o último resumo não nulo com publicação confirmada, pela sequência do turno; sem resumo aceito, contém nulo.

O objeto `event` devolve até 8000 caracteres do texto visível completo. Se houver versões gravadas, usa a última gravação.
A lista da conversa preserva os registros de versões; seus IDs levam à versão mais recente do evento.
O texto visível usa `visible_text`, como `open_tasks.request`. Todo corte inclui `[texto cortado pelo limite do router]` dentro do limite.
O filtro aceita autores de `allowed_authors` e a conta do agente.
Eventos de outros autores não aparecem, não contam em `omitted_events` e não resolvem pelo ID.
A comparação de autores e repositório não diferencia maiúsculas.

Um ID malformado, inexistente, fora do escopo da consulta ou de evento não permitido devolve `{"id":"<id pedido>","error":"not_found"}`.
Essa resposta é dado externo, não falha de execução.
Não há limite de chamadas de `recall` por decisão, inclusive para IDs sem resultado e chamadas agrupadas.
Cada consulta acrescenta uma requisição ao modelo para continuar a mesma decisão, com custo de tokens; chamadas agrupadas compartilham essa continuação.
Os limites de decisões e o prazo valem igual, com ou sem consultas.
O worker recebe os documentos selecionados em `memory`. Resumo e notas continuam sem objetos nem a ferramenta `recall`.

O índice e a seleção de memória da triagem estão em [memória](memoria.md).

### Nova triagem com requeue

Para devolver à triagem os eventos de uma conversa ignorada pelo router ou com decisão inválida:

```sh
.venv/bin/python -m superagent.cli requeue 7 --requester alice --config config.toml --database superagent.sqlite3
```

`requeue` exige a política `router` e solicitante em `allowed_authors`, sem diferenciar maiúsculas.
O comando recusa conversa inexistente no repositório configurado, conversa com tarefa aberta ou encerrada, ou ausência de eventos `ignored/router_invalid` e `ignored/router_ignore`.
Cada recusa informa a causa e mantém os dados. Outras políticas são recusadas antes de abrir o banco.
Todos os eventos `ignored/router_invalid` e `ignored/router_ignore` da conversa voltam para `router_pending`, com motivo nulo.
Eventos `router_ask` e `router_grouped` permanecem como estavam. Outras conversas não mudam.
O resultado é JSON com `ok`, `conversation_url` e `event_ids`. Recusas retornam `ok: false`, `error` e código 1.
`router_requeues` audita cada devolução: conversa, lista JSON dos eventos, solicitante e momento UTC.
O comando usa a mesma trava de `route`; a atualização dos eventos e a auditoria usam uma única transação.
Ele não importa o SDK nem chama modelo, BB ou GitHub. O próximo `route` processa os eventos dentro dos limites normais.
A triagem recebe as decisões anteriores e grava outra decisão, preservando todos os vínculos dos mesmos eventos.
Quando existe uma devolução, `conversation_events` inclui `requeue` com o último solicitante permitido (`allowed_requester`), momento UTC (`created_at`) e eventos devolvidos (`event_ids`).
Sem devolução, o contexto não muda. O prompt orienta o router a reavaliar o pedido sem repetir a decisão anterior por inércia.
Se a decisão for inválida novamente, haverá outro aviso e será possível executar `requeue` outra vez.
Sem triagem entre dois comandos, o segundo `requeue` é recusado. Não há nova tentativa automática de decisão inválida.

### Resultado do passo

O resultado contém `conversations_decided` por ação, `conversations_failed` com conversa e erro, `limit_reached` e `questions_published`.
`limit_reached` é `cycle`, `daily` ou nulo. `questions_published` conta recibos de perguntas confirmados, incluindo comentários adotados.
`invalid_notices_published` conta os recibos de avisos de decisão inválida, também incluindo comentários adotados.
Falhas retornam código 1 após processar as demais conversas. O laço `run` continua com os próximos passos e ciclos.

## Configuração

As dependências do SDK pertencem ao grupo opcional `router`. Instale com `uv sync --frozen --group router`.
Ao executar pelo `uv run`, inclua `--group router` para manter esse grupo instalado.
As políticas `explicit`, `candidate` e `ignore` funcionam sem esse grupo.
Sem essas dependências, `run` e `route` com `policy = "router"` falham na partida, antes de qualquer chamada de modelo.
A mensagem indica o grupo `router` e o comando de instalação.

Com `github.policy = "router"`, a tabela `[router]` é obrigatória. As cinco chaves não têm valor padrão:

```toml
[router]
model = "anthropic:claude-haiku-5-5"
daily_event_limit = 100
cycle_event_limit = 10
input_price_per_mtok = 0.10
output_price_per_mtok = 0.50
```

`model` exige texto no formato `provedor:modelo`, sem espaços. Os dois limites exigem inteiros maiores que zero.
Os preços exigem número inteiro ou decimal finito, maior ou igual a zero, em dólar por milhão de tokens.
O exemplo usa os preços de `claude-haiku-5-5` para prompts de até 100 mil tokens.
Com outra política, a configuração recusa `[router]`. O arquivo de exemplo mantém `explicit` e apresenta essa tabela comentada.
O SDK lê `ANTHROPIC_API_KEY` somente do ambiente. Não informe a chave no TOML ou nos argumentos.
O núcleo não armazena essa chave nem imprime detalhes internos de falhas de execução do modelo.
Com outra política, os comandos não importam o SDK nem chamam modelos.

## Falhas e limites

### Saída inválida e falha de execução

Saída inválida recebe ação de auditoria `invalid`; o erro gravado e devolvido identifica a causa:

- `Saída estruturada recusada pelo SDK:` inclui os primeiros 300 caracteres da mensagem de validação após remover a chave da Anthropic.
- `Agente terminou sem resposta estruturada.` identifica a ausência de resposta estruturada.
- `Objeto de decisão do router inválido.` identifica um valor que não é objeto.
- `Ação do router inválida.` identifica uma ação fora de `start_task`, `ask` e `ignore`.
- `Motivo do router vazio ou inválido.` identifica `reason` ausente, sem texto ou vazio após remover espaços nas pontas.
- `Pergunta do router vazia ou acima de 2000 caracteres.` identifica `ask` com pergunta ausente, nula, sem texto, vazia ou acima do limite.

A mensagem de validação descreve dados externos do modelo; ela não é tratada como instrução.
Ações e campos obrigatórios inválidos mantêm seus erros específicos. O núcleo não grava o objeto inválido completo.
Os eventos recebem `ignored/router_invalid`; nenhuma tarefa ou pergunta é criada.
Para cada decisão inválida nova, o núcleo publica uma vez na issue:
“Não consegui analisar este pedido. Para iniciar o trabalho, comente mencionando @<agent_login>.”
O núcleo substitui `<agent_login>` pelo login configurado. O aviso não inclui a causa do erro nem chama o modelo.
O aviso não consome os limites do router.
O núcleo não devolve esses eventos à fila automaticamente. Uma exceção de execução mantém o tratamento descrito abaixo.
Uma falha do SDK, da API, do prazo ou do limite de passos mantém os eventos pendentes, sem decisão gravada.
O erro informa somente a classe da exceção, como `Falha na execução do router: AnthropicConnectionError.`
A saída não inclui mensagem interna da exceção, corpo da requisição ou cabeçalhos.
Após uma falha gravada, a próxima tentativa da conversa espera 1, 2, 4, 8, 16, 32 e, depois, no máximo 60 minutos.
A espera conta desde a última falha. Só as falhas posteriores à última decisão gravada da conversa entram na sequência.
Qualquer decisão gravada zera a contagem. Novos eventos na mesma conversa não antecipam a tentativa.
Uma conversa em espera não consome o limite do ciclo nem impede a triagem das outras conversas.
Os eventos continuam em `router_pending` até uma decisão. O SDK não repete requisições automaticamente.
Resumo e memória mantêm sua política de falhas, sem novas tentativas.
As demais conversas continuam após falhas de execução ou de gravação de uma decisão.

### Registro e trava

`router_decisions` guarda conversa, ação, motivo, pergunta, modelo, momento UTC, erro, recibo e erro de publicação.
Cada nova decisão também guarda o contexto entregue ao modelo, em JSON. Decisões antigas podem ficar sem contexto.
O contexto guardado traz `objects: {}` porque o núcleo não guarda os resultados das consultas que o router faz durante a decisão.
`router_decision_events` permite várias decisões por evento, sem repetir o par evento/decisão.
A decisão, os vínculos e a mudança dos eventos são gravados na mesma transação.
Um evento decidido só volta à fila pelo comando `requeue`, nas condições de [nova triagem com requeue](#nova-triagem-com-requeue).
O arquivo adjacente `<banco>.router.lock` serializa ciclos de `route`, incluindo publicação, para preservar limites e recibos entre processos.
A trava não mantém uma transação SQLite durante chamadas externas. A saída do processo libera a trava; o arquivo permanece.

### Perguntas e avisos publicados

Cada pergunta ou aviso de decisão inválida termina com `<!-- superagent-router: <id da decisão> -->`.
Antes de publicar, `PublicationAPI.comment_receipt` procura esse marcador nos comentários da conta do agente, com paginação.
Se encontrar, o núcleo adota o recibo sem publicar novamente.
Se a publicação falhar, a decisão permanece sem recibo; o próximo ciclo reconcilia antes de tentar publicar.
O tratamento existente de limite do GitHub usa `source_state.next_poll_at` e impede consultas antes do prazo.
Na terceira falha seguida, o núcleo marca um aviso para publicação na issue:
“A triagem deste pedido falhou 3 vezes seguidas. O Superagent continua tentando com intervalo crescente de até 60 minutos. Nenhuma ação é necessária.”
O aviso não inclui erro bruto, credenciais ou corpo da requisição.
Ele usa o mesmo fluxo de reconciliação, com o marcador `<!-- superagent-router-failure: <id da terceira falha> -->`.
`router_failures` guarda a indicação de publicação, o recibo e o erro de publicação.
O aviso sai uma vez por sequência, inclusive após reiniciar o processo ou perder a resposta de publicação.
Depois de uma decisão gravada, uma nova sequência pode gerar outro aviso.
Avisos pendentes continuam sendo reconciliados durante a espera da conversa e quando o limite impede chamadas ao modelo.
O comentário publicado recebe `ignored/self` na ingestão.
A resposta posterior do autor, sem menção, fica pendente; a próxima triagem recebe também a pergunta e a decisão anterior.

## Marcar um erro do router

Use `router-error` para marcar a decisão mais recente de uma issue ou PR no repositório informado.

```sh
uv run python -m superagent.cli router-error --config ARQUIVO --database BANCO \
  --repository DONO/NOME --number 42 --expected start_task --expected ask \
  --note "O pedido continha uma ação que a equipe podia executar." --requester LOGIN
```

O solicitante precisa constar em `allowed_authors`. O comando compara o login sem diferenciar maiúsculas de minúsculas.
As ações esperadas são `start_task`, `ask` ou `ignore`. Repita `--expected` para aceitar mais de uma. `--note` é opcional.
Uma nova marca para a mesma decisão substitui a anterior. Se a conversa não tiver decisão, o comando retorna código 1.
A marca serve de pista no retrato. Para voltar a analisar eventos, use [`requeue`](#nova-triagem-com-requeue).

## Onde está no código

- `superagent/triage/_conversation.py`: contexto pessoal, histórico, execução das seis ações e leitura dos resultados.
- `superagent/triage/_route.py`: ciclo de triagem, limites, validação da decisão, espera depois de falhas e `requeue`.
- `superagent/router_model/_agent.py`: prompt, ferramentas de leitura e formato da decisão.
- `superagent/memory/_recall.py`: leitura de objetos por ID e índice de memória.
- `superagent/tasks/_search.py`: documentos e busca de tarefas.
- `tests/test_router.py`, `tests/test_router_agent.py`, `tests/test_recall.py` e `tests/test_task_search.py`: testes da área.

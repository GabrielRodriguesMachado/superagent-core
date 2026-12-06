# Publicação e entrega

## Para que serve

Quando o worker termina um turno com commit novo, o núcleo publica a branch, abre ou atualiza o PR e comenta o resultado.
Cada escrita é um efeito com registro antes do envio, recibo e conferência.

## Como funciona hoje

O despacho prepara e publica somente entregas do repositório selecionado.
As chamadas ao GitHub usam o endereço desse repositório, mesmo quando outros compartilham o banco.

### Quando uma entrega acontece

Em `before_code`, a entrega exige que a revisão mais recente tenha aprovação `accepted`.
Em `at_pr`, a entrega não exige plano aprovado.
Nos dois casos, a thread deve estar `idle` e não pode ter interações pendentes.
O último evento `turn/completed` precisa ter `data.status: completed`.
Nenhum `tell` da tarefa pode estar `pending`, `inflight` ou `uncertain`.
Na avaliação da entrega, o núcleo lê somente eventos posteriores a `last_evaluated_turn_seq`, com `--after-seq`, em páginas de até 100 eventos.
Sem `seq` gravado, o núcleo lê desde o início.
Ao capturar uma revisão por mensagem, o núcleo avança `last_evaluated_turn_seq` até o turno do plano na mesma transação.
Assim, turnos usados como plano não geram entrega, aviso de execução sem alteração nem resumo do router.
Na avaliação da entrega, o núcleo também identifica os pedidos de plano por mensagem nos turnos lidos do log.
Se encontrar um plano concluído com resposta final ainda sem revisão, não prepara push, PR, comentário de turno nem resumo.
Essa proteção cobre planos concluídos entre o `sync` e o `dispatch`, inclusive quando o worker fez commit durante o plano.
O próximo `sync` cria a revisão, que mantém a entrega bloqueada até sua aprovação.
Turnos de plano sem resposta final não geram entrega nem revisão e não bloqueiam os turnos seguintes.
A proteção vale para `explicit` e `router`; planos por interação e tarefas `at_pr` mantêm o fluxo existente.
Mesmo após aceitar a aprovação, a entrega espera um turno de implementação concluído posterior ao último plano.
Em `at_pr`, o núcleo grava o `seq` do último turno concluído avaliado, inclusive quando não há entrega nova.
Em `before_code`, também grava esse `seq` e dispensa o terminal para turnos já avaliados, inclusive na primeira entrega de uma revisão.
Essa gravação ocorre na mesma transação que prepara a entrega. Se a avaliação falhar, o núcleo não grava o `seq`.
Se o turno já foi avaliado, o núcleo dispensa as consultas ao terminal. Um turno novo concluído exige outra avaliação.

### Push, PR e comentário

O terminal do BB executa `git rev-parse HEAD` e `git rev-list --count origin/HEAD..HEAD` na worktree do worker.
Sem commit novo e sem entrega anterior, o núcleo comenta que a execução terminou sem alteração.
Em `before_code`, comenta uma vez por revisão. Em `at_pr`, comenta uma única vez por tarefa.
Com commit ainda não entregue, grava a sequência de efeitos: push, PR e comentário de entrega.
A sequência guarda o commit esperado e, em `before_code`, a revisão aprovada.
Em `before_code`, a primeira entrega de cada revisão mantém a chave por revisão.
Após essa entrega, as chaves usam o commit, como em `at_pr`.
O último commit entregue também bloqueia uma entrega repetida.
Uma entrega nova espera o término da entrega anterior.
Um aviso de recusa de merge em `pending`, `inflight` ou `uncertain` não bloqueia a criação da próxima entrega.

O push executa `bb terminal run --environment <env> --timeout 120s --json -- git push -u origin HEAD`.
O BB fornece a autenticação dedicada; o núcleo não coloca o token no comando.
Se HEAD mudou desde a preparação, o efeito fica `uncertain` antes do push.
O prazo local das chamadas ao BB permanece em 30 segundos; um prazo esgotado exige conferência.

O PR usa a branch da worktree como `head`, a branch padrão como `base` e o título do pedido.
No canal `github`, seu corpo contém `Closes #<n>` e a identificação do Superagent.
Em `before_code`, também contém o plano aprovado.
Em `at_pr`, informa que o Superagent abriu o PR sem aprovação prévia de plano e que a revisão do PR é a aprovação.
Se a tarefa começou por comentário, a ingestão precisa registrar o título da issue antes da entrega.
Sem esse título, o despacho informa o impedimento e não prepara a entrega.
Antes de criar o PR, o núcleo consulta os PRs da branch, incluindo fechados, e reaproveita um existente.
Se a tarefa já tem PR, um commit novo gera somente push e comentário.
Em `before_code`, correções do PR podem usar o plano atual aceito; uma revisão nova ainda sem aprovação bloqueia a entrega.
Em `at_pr`, não exige plano nem revisão nova.
O comentário informa o link do PR e o commit.

Cada efeito posterior espera o anterior ficar `accepted`.
O número do PR é gravado com seu recibo. O último commit entregue é gravado com o recibo do comentário final.
O núcleo não mantém transação de escrita durante chamadas externas.
Quando `bb terminal run` retorna `status: exited` e um `exitCode` inteiro, o núcleo interpreta o resultado do comando mesmo se o processo BB indicar falha.
Se o Git recusar o push porque a branch do PR assumido avançou, o núcleo marca o efeito como `rejected`.
Dentro do limite de correções, o worker recebe o aviso para incorporar os commits por merge. A próxima entrega usa a mesma branch, sem push forçado.
Outras falhas de publicação e prazos esgotados deixam o efeito `uncertain`, sem repetição automática.

### Capturas do worker

Use [`config evidence`](../configuracao.md#repositórios) para configurar a publicação de capturas por repositório.

Se `evidence = true` e a entrega reserva um `push`, o núcleo lista `evidence/` no armazenamento da thread após despachar os efeitos normais.
A listagem tenta uma vez por ciclo e termina após três falhas com a causa registrada. Se a tarefa encerrar, o núcleo cancela a listagem.
O núcleo aceita até seis arquivos regulares diretamente nessa pasta, sem links simbólicos, em ordem de nome.
O nome deve seguir `[A-Za-z0-9][A-Za-z0-9._-]*`, com até 80 caracteres e extensão `.png`, `.jpg` ou `.jpeg`.
Na leitura, o núcleo confere a assinatura do conteúdo e o limite de 1 a 1.000.000 bytes.
Se houver candidatos, o núcleo usa o `gh` para publicar um comentário no PR com as imagens e os motivos das recusas.
O comentário lista até dez recusas em ordem de nome. Limita cada nome a 80 caracteres e informa quantas recusas ficaram de fora.
Ao listar `captions.txt`, o núcleo aceita um arquivo regular de 1 a 4.000 bytes, sem link simbólico.
No envio, o núcleo lê esse arquivo uma vez dentro de `evidence/` e confere o tamanho e a codificação UTF-8.
Cada linha usa o formato `arquivo: frase`. Para cada imagem, vale a primeira frase válida com o nome exato.
O núcleo tira os espaços das pontas da frase e ignora linhas sem separador, nomes desconhecidos e frases fora de 1 a 200 caracteres.
Abaixo de cada imagem, o comentário mostra o nome do arquivo e, quando houver, a frase como texto literal após `redact`.
Se faltar o arquivo ou houver um problema na leitura ou na validação, o comentário mostra os nomes das imagens e informa o motivo.
O marcador evita repetir o comentário. O recibo guarda o SHA-256 das imagens anexadas e dos arquivos recusados no envio.
Nas próximas entregas da tarefa, o núcleo reserva arquivos com conteúdo novo e imagens que o `gh` deixou sem anexo.
As imagens não passam por `redact`.

### Entrega do canal da página

O PR de uma tarefa `page` não contém `Closes #N`.
Sua descrição contém, nesta ordem:

1. `Pedido de @LOGIN pela página do time:`, com o autor do pedido original.
2. O corpo original, limitado aos primeiros 2.000 caracteres e formatado como citação.
3. O plano aprovado; em `at_pr`, a frase sobre abertura sem aprovação prévia e aprovação pela revisão do PR.
4. `Fio: ENDEREÇO`, somente quando `page_public_url` está configurado.
5. `PR aberto pelo Superagent.`

O endereço do fio combina `page_public_url`, sem a barra final, com `/app/#/t/ID`, usando o identificador da tarefa.
A publicação do PR continua usando efeito persistido e recibo do GitHub.
Revisões, comentários, falhas de CI e conflitos do PR seguem o processamento existente.
O merge encerra a tarefa com `merged`; o fechamento sem merge encerra com `closed`.

Ao registrar o merge de uma tarefa iniciada em uma issue do GitHub, a ingestão registra um efeito de fechamento por tarefa.
No despacho, se a issue ainda estiver aberta, o núcleo solicita seu fechamento ao GitHub.
Se a conferência já encontrar a issue fechada, o despacho encerra o efeito sem escrever no GitHub.
Se o histórico confirmar o fechamento pelo núcleo, o recibo libera um comentário na issue com o número do PR e o SHA do merge.
Se faltar confirmação do fechamento, o efeito fica incerto e o núcleo consulta o histórico nos ciclos seguintes.
Uma reabertura após o fechamento não gera outro efeito.

### Destino das respostas

Os planos usam as conversas do pedido que iniciou o turno. Respostas e comentários de entrega usam as conversas de todos os pedidos atendidos pelo turno.
O núcleo identifica essas conversas pelos vínculos em `effect_triggers` e publica no máximo um comentário por conversa.
Um pedido na issue recebe resposta nela, mesmo após abrir o PR.
Comentários, revisões e comentários de linha do PR recebem resposta na conversa do PR, sem criar respostas em threads de linhas.
Se um lote reunir issue e PR, o núcleo publica a resposta uma vez em cada conversa, sem dividir a execução do worker.
Fora do `router`, uma entrega pode reunir vários turnos concluídos desde `last_evaluated_turn_seq`.
Nesse caso, o núcleo publica uma vez em cada conversa dos pedidos desses turnos, sem repetir push ou PR.
O último turno precisa estar concluído com sucesso; planos pendentes continuam bloqueando a entrega.
Na política `router`, essas publicações compartilham um único resumo e aguardam sua conclusão.
O tell de aprovação de um plano por mensagem conserva os destinos registrados nos comentários desse plano.
Sem origem identificável, o núcleo mantém a conversa original da tarefa como destino.
Avisos automáticos sem pedido do usuário mantêm seus destinos existentes.

Para destinos GitHub, cada comentário guarda seu destino em `effects.payload.number`, antes do envio, com marcador e recibo próprios.
Para destinos `page`, `number` é nulo e `conversation_url` identifica o fio local.
Planos, entregas, resumos e avisos do vigia destinados a esse fio são gravados em `page_comments`.
Cada texto guarda autor, corpo, data e uma referência única ao efeito, usada como recibo local.
Reenvio e reconciliação consultam essa referência e não duplicam o texto nem chamam o GitHub.
Um lote com mensagens da página e do PR recebe uma resposta em cada destino, com um único push e PR.
O primeiro efeito mantém a chave de turno, entrega ou plano; os demais acrescentam `:destination:<número>` à chave.
Todos os comentários de uma entrega dependem do mesmo push ou PR, sem duplicar essas operações.
No GitHub, a reconciliação procura o marcador no destino registrado, inclusive quando outra publicação do mesmo lote já terminou.

### Resumo do worker com router

Somente `policy = "router"` acrescenta um resumo ao comentário de conclusão. Outras políticas mantêm o comportamento descrito acima.
O router não responde perguntas de status: comentários de autores permitidos em conversas com tarefa continuam indo ao worker.
A unidade é um turno concluído e avaliado para entrega. Cada turno gera no máximo um comentário por conversa do pedido.
Se vários turnos estiverem concluídos, o núcleo avalia um por vez, em ordem, sem saltar ao último.
Cada avaliação avança `last_evaluated_turn_seq` na mesma transação que cria o comentário e seu registro de resumo.
As condições comuns de entrega continuam válidas: aprovação quando exigida, thread ociosa, ausência de interações e de efeitos anteriores pendentes.
Tarefas encerradas não recebem resumo nem comentário novo.

A resposta final é o último evento `item/completed` com `data.item.type = agentMessage` antes do `turn/completed` daquele turno.
O texto vem de `data.item.text`. Mensagens de outros turnos não completam uma resposta ausente.
O núcleo limita essa resposta a 16000 caracteres antes de gravar ou enviar ao modelo.
O contexto começa com o evento de origem no turno do spawn ou com os eventos do `tell` que iniciou o turno.
Entre `turn/started` e `turn/completed`, cada `client/turn/requested` com marcador `superagent-effect` acrescenta um pedido ao turno ativo.
Após `turn/completed`, o próximo pedido pertence ao turno seguinte.
O comentário guarda os identificadores em `request_effect_ids`, na ordem do log. O resumo lê os eventos de cada pedido em `effect_triggers`.
Quando o comentário contém apenas `request_effect_id`, o resumo lê os eventos desse pedido.
Comentários adicionais do lote guardam `summary_effect_id`, apontando para o efeito associado ao único registro de resumo daquele turno.
Se o comentário não identificar pedidos ou seus marcadores não corresponderem a efeitos da tarefa, o contexto fica vazio.
O contexto serializa tipo, autor, título e corpo em ordem, com limite total de 8000 caracteres e corte marcado.
O contexto do resumo contém somente a resposta final do worker e os pedidos atendidos pelo turno, sem o fato `delivery`.
O prompt declara os eventos e a resposta do worker como dados externos.
O router resume somente ações, conclusões e motivos relatados pelo worker, no idioma do pedido daquele turno.
Ele não avalia o cumprimento do pedido original nem afirma ou nega push, pull request ou publicação, pois o núcleo publica depois do turno.
Ele não informa se o turno gerou entrega nem cita o número do PR. Também não repete links ou commits que já constam no comentário.
O núcleo recusa resumo vazio ou não textual. Após validar, limita o resumo a 2000 caracteres.
Os cortes incluem o marcador `[texto cortado pelo limite do router]` dentro dos limites.
O valor de `ANTHROPIC_API_KEY`, se aparecer nesses textos, é removido antes da gravação ou do uso pelo modelo.

O `dispatch` prepara os efeitos e envia push e PR sem esperar o resumo.
No próximo `route`, após a triagem, o núcleo chama o modelo configurado em `[router]`, `anthropic:claude-haiku-5-5` no exemplo.
O comentário aguarda esse passo e depois sai pelo `dispatch`.
Quando há resumo, o comentário com commit novo contém link do PR, commit e resumo. Sem commit novo, contém somente o resumo.
Isso inclui o primeiro turno sem alteração e respostas posteriores sem commit, mesmo quando a tarefa já tem uma entrega.
O commit representa o HEAD disponível na avaliação; o log não fornece um commit histórico para cada turno.

Sem resposta final, não há chamada ao modelo. Se faltar limite no ciclo ou no dia, também não há chamada.
Nesses casos, o comentário sai sem resumo e não aguarda o próximo dia.
Falhas de execução e saídas inválidas também liberam o comentário sem resumo.
Sem resumo, o comentário com commit contém o link do PR e o commit.
Sem resumo nem commit, o comentário começa com a frase que informa que a execução terminou sem alteração.
Se houver resposta final com conteúdo, o núcleo acrescenta o aviso `O resumo automático não foi gerado. Resposta final do worker:`.
Em seguida, acrescenta a resposta guardada após remover credenciais com `redact`.
O núcleo separa a frase, o aviso e a resposta com linhas em branco. A regra vale para todos os destinos no GitHub e na página.
Se a resposta for nula, vazia ou contiver apenas espaços em branco, o comentário contém somente a frase sobre a execução.
O resultado de `route` inclui `summaries_written` e `summaries_failed`, com tarefa, turno e causa; falhas resultam em código 1.
Falhas de execução identificam a classe da exceção, sem mensagem interna. Saídas inválidas identificam a situação encontrada.
Se o SDK recusar a saída estruturada, o núcleo remove a chave da Anthropic antes de limitar o diagnóstico a 300 caracteres.
O núcleo grava e devolve o prefixo da recusa seguido do diagnóstico.
Não existe nova tentativa de resumo para o mesmo turno.

Antes da chamada, o núcleo grava `running`, modelo e instante UTC. Depois, grava `done`, resumo ou erro.
Se o processo parar durante a chamada, o próximo `route` registra a interrupção e libera o comentário sem resumo.
A trava existente de `route` serializa essas decisões. Nenhuma chamada ao modelo mantém uma transação SQLite aberta.
Cada chamada iniciada de resumo consome os limites compartilhados de ciclo e dia, inclusive se falhar.
A política de contagem de falhas da triagem permanece igual.

O resumo usa `invoke` síncrono, prazo de 120 segundos por requisição e `recursion_limit = 20`, sem retry do SDK.
O agente pede a saída JSON nativa do provedor com `ProviderStrategy` e o esquema `WorkerSummary`.
A única ferramenta disponível é `read_file` no backend virtual. O agente não força a escolha de ferramenta.
O comentário mantém o efeito `comment`, o marcador, o recibo e a reconciliação existentes.
A chave do comentário usa o turno, sem depender do texto do resumo ou do commit, para impedir duplicatas.

### Conferência dos recibos

A conferência usa estes recibos:

- `comment`: marcador final `<!-- superagent-effect: <id> -->` em comentário de `agent_login`, com paginação.
- `push`: a API retorna o commit esperado na branch.
- `pr`: a API retorna um PR da branch.

### Transição do efeito e reações

```mermaid
stateDiagram-v2
  [*] --> pending: create_publication, create_read_spawn, create_recovery_tell, create_review_tell, create_spawn, create_tell
  inflight --> accepted: mark_accepted, record_reaction_result
  inflight --> pending: mark_failed
  inflight --> rejected: mark_failed, record_reaction_result, reject_inflight_or_uncertain
  inflight --> uncertain: mark_failed
  pending --> accepted: record_reaction_result
  pending --> inflight: claim, claim_read
  pending --> rejected: record_reaction_result, reject_pending, reject_pending_dependents
  rejected --> accepted: record_reaction_result
  rejected --> rejected: record_reaction_result
  uncertain --> accepted: mark_accepted, record_reaction_result
  uncertain --> pending: mark_failed, retry
  uncertain --> rejected: mark_failed, record_reaction_result, reject_inflight_or_uncertain
  uncertain --> uncertain: mark_failed
```

`delivery/_effects.py` grava o aceite ou a falha e recebe o registro de reações de quem o chama.
Antes de gravar um texto em `effects.error`, o núcleo aplica `redact`.
Se a linha mudar, as reações do tipo do efeito rodam na ordem do registro, na mesma transação.
Se o tipo faltar no registro, a função lança `SuperagentError` antes da transação.

`dispatch/_effects.py` define o registro completo, usado no despacho e na conferência.
`readings/_cycle.py` fornece um registro com apenas `read_spawn` para o envio de leituras.
As reações de aprovação ficam em `plans/_sync.py`, e a gravação da thread da tarefa fica em `dispatch/_effects.py`.
`readings/_cycle.py` grava a thread da leitura e reserva a revisão.
`delivery/_publication.py` grava o número do PR e o commit entregue.
`improvement/_portrait_recording.py` admite a issue do retrato.
Para `pr`, o efeito grava o número antes de reservar a revisão.

## Configuração

As escritas no GitHub usam a variável de ambiente `SUPERAGENT_GITHUB_TOKEN`.
O resumo usa o modelo da tabela `[router]` e só existe com `policy = "router"`.

## Falhas e limites

As escritas usam `SUPERAGENT_GITHUB_TOKEN` e o tratamento de erros e limites da ingestão.
O prazo `source_state.next_poll_at` também bloqueia chamadas de publicação e conferência.
Os comentários da conta dedicada continuam ignorados na ingestão, com motivo `self`.

- Se a publicação ficar `uncertain`, o núcleo confere o recibo, sem repetição automática.
- O núcleo só faz o merge do PR com `merge_policy = "merge"` no repositório e as cinco condições atendidas no commit revisado.
  O efeito `merge` depende do comentário da revisão. Consulte a [conferência antes do envio](revisao-automatica.md#condições-do-merge-pelo-núcleo).
- O comentário pode sair sem resumo. O núcleo faz no máximo uma tentativa de resumo por turno.

No despacho de cada repositório, o núcleo recusa os efeitos `pending` das tarefas encerradas.
O erro é `Tarefa encerrada antes do envio.`
A recusa inclui os dependentes pendentes da tarefa e vale para efeitos já gravados.

Para cada efeito `uncertain` de tarefa encerrada, o núcleo confere o recibo uma última vez.
Se encontrar o recibo, aceita o efeito pelo fluxo comum.
Se a consulta falhar ou não encontrar recibo, recusa o efeito com o erro `Tarefa encerrada; recibo não encontrado.`
Se o limite de taxa impedir a consulta ao GitHub, o efeito fica `uncertain` até o acesso voltar.
O fluxo comum continua a tratar os efeitos `inflight` e os efeitos sem tarefa.

Ao recusar um comentário pendente, o núcleo marca o resumo vinculado como `done` se o resumo ainda estiver incompleto.
Nesse caso, grava o erro `Tarefa encerrada antes do resumo.` e deixa o campo de resumo vazio.
Um resumo já concluído conserva o resultado e o erro gravados.
Se recusar um `read_spawn` pendente, o núcleo marca a leitura pendente como `failed`.
O comando `status` deixa de contar os efeitos recusados como pendentes ou incertos.

## Onde está no código

- `superagent/delivery/_effects.py` reúne os comandos de escrita na tabela `effects`.
- `superagent/delivery/_publication.py`: preparação das entregas, destinos, push, PR, comentário e conferência dos recibos.
- `superagent/delivery/_worker_summary.py`: chamada de resumo do turno.
- `superagent/router_model/_agent.py`: pedido e formato do resumo.
- `superagent/adapters/_github_publication.py`: chamadas ao GitHub.
- `tests/test_publication.py`, `tests/test_worker_publication.py`, `tests/test_reply_destinations.py` e `tests/test_worker_summary.py`: testes da área.

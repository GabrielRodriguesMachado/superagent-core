# Acompanhamento do PR e encerramento

## Para que serve

Depois da entrega, o núcleo acompanha o PR da tarefa: leva comentários e revisões ao worker, avisa falhas de CI e conflitos,
e encerra a tarefa quando o PR fecha. Uma tarefa sem PR próprio encerra quando a conversa de origem fecha.

## Como funciona hoje

### Eventos do PR

O `ingest` acompanha somente o PR registrado em `tasks.pr_number`, no repositório configurado, enquanto a tarefa estiver aberta.
Ele consulta o estado do PR, suas revisões e os check runs de `tasks.last_delivered_commit`.
Também lê `pulls/comments` com paginação, cursor e sobreposição de 60 segundos, junto das listas de issues e comentários.

Comentários na conversa do PR, comentários em linha e revisões pertencem à tarefa dona do PR.
Eles dispensam menção, mantêm os filtros `self`, `author` e `baseline`, e geram `tell` para o mesmo worker.
Nas políticas `explicit` e `router`, eventos de PR sem tarefa do Superagent e sem menção explícita recebem `ignored/unowned_pr`.
A regra cobre abertura, comentários, revisões recebidas e comentários de revisão, antes de encaminhar eventos ao router ou criar tarefas.
A ingestão considera a tarefa dona pelo repositório e `tasks.pr_number`, ou a tarefa originada na conversa do PR.
Se a tarefa estiver aberta, comentários e revisões sem menção continuam chegando ao worker; se estiver encerrada, recebem `ignored/closed`.
Se uma menção iniciar uma tarefa na conversa de um PR elegível, a tarefa assume esse PR desde a criação.
Os comentários seguintes, o plano e a entrega usam o próprio PR.
O pedido inicial concentra o histórico de revisão, a falha de CI do SHA inicial e o conflito informado pelo GitHub no momento do spawn.
Comentários e revisões anteriores à criação da tarefa não geram avisos, mesmo quando chegam depois por consulta ou webhook.
No spawn, o despacho grava a ponta da branch do PR em `start_commit` e consulta os checks desse SHA para compor o pedido.
O plano e a primeira entrega contam os commits do worker a partir desse mesmo SHA.
O acompanhamento consulta o CI somente de `last_delivered_commit` e identifica o conflito inicial pelo par head/base.
A falha de CI e o conflito incluídos no pedido inicial não consomem tentativas.
Comentários de revisão em linha com menção continuam exigindo uma tarefa dona.
Com revisão automática configurada, o primeiro push da tarefa para o PR assumido reserva a revisão.
A coleta de revisões continua restrita aos PRs das tarefas acompanhadas.
Revisões `PENDING` ou com corpo vazio não geram Trigger.
Os tipos são `pr_comment`, `review_comment`, `review`, `ci_failure`, `pr_conflict` e `pr_branch_advanced`.
Comentários em linha usam somente `id` e corpo na identidade, além da fonte e do tipo.
Mudanças de localização não geram outro Trigger. Uma edição do corpo gera outro Trigger.
A mensagem inclui `path` e a linha: `line` quando for número, ou `original_line` caso contrário.
Revisões incluem corpo e estado na identidade.
Uma edição gera outro Trigger; reler conteúdo igual não duplica o evento.

### Adoção de atualização de branch

Com `merge_policy = "merge"`, o núcleo pode [pedir ao GitHub uma atualização por revisão](revisao-automatica.md#condições-do-merge-pelo-núcleo).
A regra vale quando o PR aprovado só está atrás da base.
Antes de consultar o CI, o núcleo pode adotar uma atualização de branch já existente no PR, como a criada por `Update branch` no GitHub.
O PR deve estar aberto, usar a branch padrão como base e ter head diferente de `last_delivered_commit`.
A partir do head, a cadeia pelo primeiro pai deve chegar ao commit entregue em até 10 commits.
Cada commit deve ter exatamente dois pais, e o segundo deve pertencer ao histórico da branch padrão.
A aceitação usa essa estrutura do histórico; autor, committer e assinatura não acrescentam critérios.
Commits de outra origem que não atendam a essa estrutura, incluindo commits comuns com um pai, mantêm o comportamento anterior.

Para adotar, a thread deve estar ociosa e o HEAD local deve ser igual a `last_delivered_commit`.
Arquivos rastreados não podem ter alterações, preparadas ou não.
Arquivos não rastreados não adiam a adoção; se houver colisão, o próprio fast-forward falha e segue o tratamento existente.
O núcleo executa `git fetch origin` e `git merge --ff-only <head-do-PR>` pelo terminal do BB, no mesmo ambiente usado pelo push.
Esse avanço não cria commit de merge, não executa rebase e não resolve conflitos.
Somente após o fast-forward bem-sucedido, o núcleo grava o novo `last_delivered_commit` e passa a acompanhar seu CI.
Se o fetch ou o fast-forward falhar, o commit entregue não muda; `tasks_failed` registra a falha e outras tarefas continuam.
Se uma condição local impedir o avanço, o núcleo tenta novamente no próximo ciclo, sem criar evento para o worker.
No modo webhook, a tarefa permanece com `pr_read_pending`, inclusive quando a reconciliação periódica detectou a atualização.
A adoção já concluída permanece gravada se uma consulta posterior falhar; a leitura pendente permite acompanhar o CI no ciclo seguinte disponível.
As novas consultas preservam o tratamento de limite de taxa e de falhas por tarefa.
A regra também vale sem webhook, quando todas as tarefas abertas com PR são consultadas a cada ciclo.
Os avisos de CI com log, a detecção de conflito e a publicação da entrega seguinte mantêm suas regras existentes.

Com `merge_policy = "merge"`, a adoção pode [reaproveitar a aprovação da última revisão concluída](revisao-automatica.md#condições-do-merge-pelo-núcleo).
Para isso, a cadeia entre a ponta nova e o commit revisado deve atender à mesma regra estrutural da adoção. Cada commit também precisa ter a mesma árvore que o merge automático dos seus dois pais, sem conflitos.
O Git confere as árvores após o fetch, sem alterar o índice ou os arquivos da worktree. Se a conferência falhar, a adoção segue sem registrar o efeito `merge`. A adoção não reserva nova revisão.
Se a base avançar de novo antes do merge da ponta adotada, a conferência do merge reprova e o merge fica com uma pessoa.

### Falha de CI

Uma falha de CI exige todos os check runs concluídos e ao menos um com `failure` ou `timed_out`.
Sem check runs, com algum em andamento ou sem falha, o núcleo não cria Trigger de CI.
O Trigger de CI é único por tarefa e commit, mesmo se a lista de falhas mudar.
Ele não tem autor humano nem exige menção.
Seu corpo lista `name`, `conclusion`, `html_url` e, quando for texto, `output.title` de cada check run com falha.
O núcleo aceita `output.title: null`; não consulta anotações.
Para checks do GitHub Actions, consulta o log do job indicado em `details_url` e inclui um trecho em `log_tail`.
Se houver `##[error]`, o trecho termina no fim da primeira linha com esse marcador e inclui o texto imediatamente anterior, respeitando o limite.
Sem esse marcador, inclui o trecho final do log.
Cada trecho tem até 3000 caracteres, incluindo o marcador `[início do log cortado]` quando houver corte.
O evento completo serializado ao worker tem até 10000 caracteres, incluindo metadados e escapes do JSON.
Se necessário, o núcleo reduz os trechos. Se os metadados sozinhos excederem o limite, remove títulos opcionais e checks finais.
Nesse último caso, a lista termina com `{"omitted_checks": N}`, indicando quantos checks ficaram fora do aviso.
Checks de outros provedores e logs indisponíveis, expirados ou inválidos continuam no aviso sem `log_tail`.
Falhas de leitura não impedem o aviso; limites de taxa preservam o adiamento compartilhado e interrompem o ciclo.
O download do endereço indicado pelo redirecionamento não recebe o cabeçalho de autorização do GitHub.
Tokens granulares precisam de `Actions: read` para consultar logs privados; sem acesso, o aviso segue sem o trecho.
Os logs continuam dentro dos dados externos da mensagem, sem alterar a identidade por tarefa e commit.
A mensagem pede incorporação da branch padrão atual antes da reprodução local, correção e commit.
A reprodução usa os testes do projeto.

### Conflito com a branch padrão

Se o PR aberto tiver `mergeable: false`, o núcleo cria um evento `pr_conflict` para a tarefa.
O evento é único por tarefa e pelo par `head.sha` e `base.sha` retornado pelo GitHub.
O corpo contém esses commits em `head_sha` e `base_sha`, sem autor humano nem exigência de menção.
Reler o mesmo par não repete o evento; mudar qualquer commit permite um novo evento se o conflito persistir.
Enquanto `mergeable` estiver desconhecido, o núcleo não cria evento de conflito e aguarda o próximo ciclo.
A mensagem pede incorporar a branch padrão atual, resolver os conflitos, rodar os testes do projeto e fazer commit.
O merge pelo núcleo segue as [condições da revisão automática](revisao-automatica.md#condições-do-merge-pelo-núcleo).

Antes de enviar um `tell` com falha de CI ou conflito, o núcleo executa `git fetch origin` na worktree da tarefa.
O fetch usa o terminal do BB, pelo mesmo caminho do push, uma vez por aviso, inclusive em lotes com ambos os eventos.
Se o fetch falhar, o aviso sai mesmo assim e `tasks_failed` registra a falha da tarefa no ciclo de `dispatch`.
PR sem conflito e com CI verde não gera esses eventos nem fetch.

### Avanço da branch de um PR assumido

Se o Git recusar a entrega porque a branch remota contém commits ausentes no worker, o núcleo registra `pr_branch_advanced`.
Como nos avisos de CI e conflito, o núcleo executa `git fetch origin` antes de enviar o lote.
O worker deve incorporar `origin/<branch do PR>` por merge, resolver conflitos, rodar os testes do projeto e fazer commit.
O núcleo usa o push normal na entrega seguinte.

### Limite de tentativas de correção

Em toda tarefa `before_code`, os três avisos de correção aguardam o aceite da revisão mais recente do plano.
Durante a espera, os avisos não reservam tentativa.
Após o aceite, se houver tentativa disponível, o despacho envia o aviso por `tell` direto, sem `--plan`.
Em `at_pr`, o despacho aplica o limite assim que recebe os avisos.

`[github].ci_fix_attempts` é obrigatório, inteiro maior que zero, sem valor padrão. O exemplo usa `ci_fix_attempts = 3`.
Uma tentativa é um aviso `tell` com falha de CI, conflito ou avanço da branch do PR, mesmo quando o lote contém vários desses eventos.
O núcleo conta esses efeitos por tarefa, usando `effects` e `effect_triggers`; reiniciar o processo não zera a contagem.
Efeitos pendentes ou sem recibo reservam tentativas para impedir envios além do limite, inclusive com comandos concorrentes.
Enquanto falta confirmar esses avisos, novas falhas de CI e conflitos aguardam; a política existente de reconciliação e `retry` permanece.

Após confirmar N avisos, uma falha de CI ou conflito novo gera um único comentário na issue de origem:
“O CI continuou falhando depois de N tentativas. A tarefa aguarda um humano.”
Se o lote contiver avanço da branch, o comentário identifica os commits de outra origem e informa quantas tentativas foram consumidas.
O núcleo não envia esse evento ao worker nem executa fetch para ele.
Falhas de CI e conflitos seguintes ficam vinculados ao mesmo comentário, sem novo aviso ou comentário.
O comentário usa efeito, marcador, recibo e reconciliação comuns.
Comentários, comentários de revisão e revisões de autores permitidos continuam chegando ao worker, inclusive em lotes com CI ou conflito bloqueado.
O limite não encerra a tarefa nem impede a entrega de correções solicitadas por humanos.

### Encerramento pelo PR

Se o PR estiver fechado, o núcleo grava `closed_at` e `closed_reason`: `merged` se mesclado, ou `closed` caso contrário.
O encerramento é definitivo, mesmo se o GitHub reabrir o PR.
Depois disso, `ingest` não consulta estado, revisões ou CI dessa tarefa.
Eventos novos da origem ou do PR encontrados nas listas do repositório ficam `ignored/closed`.
`dispatch` não envia efeitos `pending` nem avalia novas entregas; `sync` consulta o BB somente até registrar o arquivamento da thread.
Efeitos `inflight` e `uncertain` continuam na reconciliação existente.
O núcleo arquiva a thread pelo `sync`, sem comentar o encerramento nem fazer merge. A limpeza posterior da worktree pertence ao BB.

### Encerramento sem PR

Se a tarefa estiver aberta e sem `pr_number`, `ingest` considera o fechamento da conversa de origem, seja uma issue ou um PR.
Se a conversa vier com `state = closed`, seu `closed_at` deve ser posterior ao `created_at` da tarefa.
Isso inclui PRs de origem fechados por merge.
Nesse caso, o núcleo grava `closed_reason = issue_closed` e `closed_at` com o início do ciclo, na mesma transação do cursor.
A condição de data impede encerrar uma tarefa por um fechamento anterior à sua criação durante a sobreposição de 60 segundos.
O estado vem da lista de issues já consultada com `state=all`; não há chamadas adicionais ao GitHub.
Estado inválido impede a gravação do ciclo. Se a conversa estiver fechada, uma data de fechamento inválida também impede a gravação.
O fechamento não cria Trigger nem altera a identidade dos eventos. `tasks` mostra o motivo no formato existente.

Uma tarefa com PR próprio continua encerrando somente por esse PR. Uma conversa aberta ou reaberta não encerra nem reabre tarefas.
Após o encerramento, eventos novos recebem `ignored/closed`; não há tells, entregas, sincronização de planos, resumos nem novos avisos do vigia.
O `sync` passa a processar somente o arquivamento da thread dessa tarefa.
As ocorrências abertas do vigia fecham na avaliação existente. Com `policy = "router"`, a tarefa passa pela extração de memória.
O núcleo não fecha a conversa de origem nem cancela efeitos já enviados.
Se necessário, o `sync` solicita a parada da thread antes de arquivá-la em outro ciclo.
A reconciliação de efeitos `inflight` e `uncertain` permanece igual. Não há comando local de encerramento nem encerramento por tempo.
O núcleo depende das conversas recebidas na lista de issues pelo cursor existente; não busca fechamentos históricos fora desse cursor.
Uma tarefa encerrada não reabre.

## Configuração

`[github].ci_fix_attempts` define quantos avisos de CI ou de conflito o worker recebe antes de a tarefa aguardar uma pessoa.

## Falhas e limites

- O núcleo só faz o merge do PR com `merge_policy = "merge"` no repositório e as cinco condições atendidas no commit revisado.
  O núcleo não faz rebase nem resolve conflitos. A adoção de uma atualização de branch usa só fast-forward.
- Uma tarefa encerrada não reabre, mesmo se o GitHub reabrir o PR ou a issue.
- Não há comando local de encerramento nem encerramento por tempo.
- Tokens granulares precisam de `Actions: read` para os logs privados; sem acesso, o aviso de CI segue sem o trecho do log.

## Onde está no código

- `superagent/intake/_ingest.py` e `superagent/adapters/_github.py`: leitura do PR, das revisões, dos check runs e dos logs; encerramento da tarefa.
- `superagent/dispatch/_tasks.py` cria os efeitos dos avisos de CI e de conflito e aplica o limite de tentativas.
- `superagent/dispatch/_tell.py` envia os avisos ao worker.
- `tests/test_pr_followup.py`, `tests/test_branch_update.py`, `tests/test_issue_closure.py` e `tests/test_unowned_pr.py`: testes da área.

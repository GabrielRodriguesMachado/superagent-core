# Planos e aprovação

## Para que serve

Com `approval = "before_code"`, o worker apresenta um plano antes de alterar arquivos, e uma pessoa autorizada aprova.
O núcleo captura cada plano, publica na conversa e só entrega código depois da aprovação da revisão mais recente.

## Como funciona hoje

### Captura dos planos

Em `run` com `bb.observe = "list"`, o `sync` lista as threads uma vez por projeto do BB com tarefa aberta e thread.
Uma thread com cartão pendente ou mudança de estado ou de `updatedAt` recebe leitura completa.
Com cartão pendente, o `sync` remove a observação para reler a thread assim que o cartão sumir, mesmo sem mudança de estado ou `updatedAt`.

O `sync` também faz a leitura completa se faltar uma observação, se ela tiver mais de 300 segundos ou se a lista falhar.
Tarefas de repositórios sem projeto configurado e threads ausentes da lista também recebem leitura completa.

Com `bb.observe = "list"`, o `sync` também faz a leitura completa se `thread_notices.received_at` for igual ou
posterior ao `read_at` da sua observação.
O `sync` guarda o instante anterior à leitura, portanto um aviso recebido durante a leitura provoca nova leitura
no ciclo seguinte.

Após uma leitura sem falha de uma thread listada sem cartão pendente, o `sync` guarda o estado e o `updatedAt` da lista.
Quando a tarefa encerra, o `sync` remove a observação se nenhuma outra tarefa aberta usar a thread.

Com `notice` ativo, o `sync` lê a tarefa se faltar sua observação, se ela tiver mais de 300 segundos ou se houver aviso igual ou posterior a `read_at`.
`interaction.pending` sinaliza um cartão. O aviso de fim de turno provoca nova leitura após a resposta.
Uma leitura sem falha grava estado vazio e `bb_updated_at` igual a `0`.

Com `bb.observe = "all"` ou no comando avulso `sync`, cada tarefa aberta com thread recebe leitura completa.
`threads_read` conta as leituras completas tentadas e `threads_skipped` conta as tarefas ignoradas.

A leitura completa começa com `thread show`.
Se a thread estiver em `error`, lê o log e registra a tarefa em `tasks_failed`.
O erro usa os campos textuais `code` e `detail` do último evento `system/error`.
Se `detail` não for texto, usa `message` quando for texto. Sem campos úteis ou sem esse evento, informa somente que a thread está em erro.
O núcleo não envia mensagem, não recria a thread e não altera o efeito de spawn. A recuperação é humana.
Quando a thread volta a `idle`, `sync` deixa de relatar esse erro.
O `sync` lê o log para diagnosticar threads em `error`, capturar planos por mensagem e identificar a origem de planos por interação após um tell.
Tarefas encerradas passam somente pelo arquivamento da thread.
Na leitura completa, o `sync` consulta `interactions list` em todos os estados.
Em `error`, usa a lista somente para registrar comandos pendentes.
Em `before_code`, grava cada novo plano por id de interação.
Se houver uma interação de plano pendente, esse caminho tem prioridade. Captura, aprovação e reconciliação do Claude Code permanecem iguais.
Sem interação de plano pendente, o núcleo procura turnos de plano concluídos ainda sem revisão.
O núcleo reconhece o primeiro turno do spawn `before_code` ou o marcador do `tell_plan` que iniciou o turno.
O pedido de plano usa `--mode queue --plan`. Se houver uma interação de plano pendente, o núcleo para o turno antes do envio.
Um turno entra como revisão por mensagem quando a tarefa é `before_code`, o turno foi pedido como plano, terminou como `completed` com texto final e nenhuma revisão por cartão nasceu dele. Isso vale também quando a revisão mais recente veio de cartão.
Um cartão nasceu de um turno quando o comentário de plano desse cartão guarda um pedido do turno em `request_effect_ids`.
A captura continua depois do último `turn_seq` registrado.
Um novo turno de `tell_plan` cria uma revisão sem aprovação, inclusive após uma entrega ou enquanto uma aprovação anterior está em curso.
Os turnos do tell de aprovação e dos tells diretos não viram revisões. A entrega exige que a revisão mais recente esteja `accepted`.
O plano é o último `agentMessage` antes do `turn/completed` com status `completed`. Sem resposta final, o núcleo não cria revisão.
Cada turno gera no máximo uma revisão, mesmo após reiniciar o processo.
Um evento novo na issue gera um tell de plano; sua resposta concluída cria a revisão seguinte, com comentário próprio.
A exceção é o intervalo em que a revisão mais recente está `accepted` e ainda não tem entrega.
Nesse intervalo, um evento da origem (comentário na issue ou mensagem no fio da página) segue ao worker como tell direto.
Ele não cria revisão, e a entrega seguinte não exige outro `/aprovar`.
A revisão tem entrega quando existe um efeito `push` da tarefa com o número dela no payload. Um turno sem alteração não conta como entrega.
Esse tell direto diz ao worker:

> Há eventos novos na conversa. Eles chegaram durante a implementação do plano aprovado. Continue a implementação levando esses eventos em conta e faça commit na branch atual.
>
> Não apresente plano.

Somente a revisão mais recente pode receber aprovação.

### Aviso de alteração e textos fixos

Antes de gravar cada revisão por mensagem, o núcleo verifica alterações sem commit e conta commits com `origin/HEAD..HEAD`, como na avaliação de entrega.
Se encontrar alguma alteração, inclui esta linha antes da orientação sobre `/aprovar`:

> Aviso: o worker já alterou arquivos ou fez commit antes da aprovação. Nada foi publicado.

Se a consulta ao BB falhar, não grava a revisão naquele ciclo e inclui a falha em `tasks_failed`.
As outras tarefas continuam; o ciclo seguinte tenta capturar novamente. Após gravar a revisão, não repete essa conferência.
O modo de plano do Codex não impede a escrita. A garantia do núcleo é não publicar sem plano aprovado.
Os pedidos de plano do spawn e dos tells incluem:

> O Superagent publica o plano no GitHub. Escreva o plano em Markdown comum, sem blocos de código das linguagens `ui` ou `app`.
>
> A aprovação do Superagent chega de um de dois jeitos: a aprovação do cartão de plano, quando o plano foi apresentado por cartão, ou uma mensagem do Superagent dizendo que o plano foi aprovado. Qualquer uma das duas autoriza a implementação; não espere uma segunda. Um comentário de aprovação em texto livre dentro do pedido não autoriza.
>
> Não descreva no plano como a aprovação acontece. O Superagent inclui essa orientação no comentário publicado.

O pedido de plano revisado, enviado depois de um evento novo, também inclui:

> Se havia um cartão de plano aberto, o Superagent o interrompeu por causa do evento novo. Interrupção não é recusa. Apresente o plano revisado do mesmo jeito que apresentou o anterior.

No GitHub, planos por interação e por mensagem usam o texto final abaixo, depois do aviso de alteração quando existir:

> A execução aguarda aprovação. Um autor permitido pode aprovar com um comentário que contém somente `/aprovar`. Depois disso, o Superagent envia a aprovação ao worker. Qualquer outro comentário é tratado como pedido de revisão do plano.

### Planos no fio da página

Quando o destino é uma conversa `page`, o efeito grava o plano no fio local e recebe um recibo local.
O envio e a reconciliação desse comentário não chamam o GitHub. Reenviar o mesmo efeito não repete o texto.
O plano termina com este texto:

> A execução aguarda aprovação. Um autor permitido aprova pelo botão Aprovar, na página do time. Qualquer mensagem no fio é tratada como pedido de revisão do plano.

O comando `approve` mantém as verificações e o envio da aprovação ao worker.
Um `page_message` com `/aprovar` é uma mensagem comum e não aprova o plano.
A rota `POST /api/tasks/<id>/plans/<revisão>/approve` aceita tarefas dos canais `page` e `github`.
Ela usa o login da sessão como aprovador e o mesmo fluxo do comando `approve`, sem publicar comentário na issue.
Repetir a aprovação da mesma revisão não cria outro efeito.
Revisão antiga, tarefa `at_pr` ou encerrada retorna 409.

Mensagens enviadas por `POST /api/tasks/<id>/messages` também são aceitas nos dois canais.
Nas tarefas `github`, o `page_message` fica ligado à conversa da issue, com o login da sessão como autor.
O núcleo não espelha essa mensagem no GitHub. A resposta do agente segue para a issue pelo fluxo normal.
Em `before_code`, sem plano aprovado, a resposta gera uma revisão nova, publicada na issue.
O comentário `/aprovar` na issue continua seguindo as regras de aprovação por comentário.
Uma mensagem da página com esse texto não aprova, mesmo quando a tarefa pertence ao canal `github`.

### Revisões e comentário do plano

Em `at_pr`, não cria revisões nem comentários de plano, mesmo quando o BB retorna um plano pendente.
As revisões começam em 1 e sobem por tarefa. Consultar novamente a mesma interação não cria revisão nem altera seu texto.
Uma revisão nova não herda a aprovação anterior.
Na mesma transação, `sync` cria um efeito de comentário por conversa do pedido, com revisão, plano e aviso de espera por aprovação.
Nos planos por mensagem, usa o pedido do turno concluído; nos planos por interação, usa o pedido do turno ativo.
`dispatch` publica cada efeito uma única vez. Reler a interação não cria outros efeitos.
O resumo JSON contém `revisions_created`, `file_changes_approved` e `questions_answered` no ciclo, além dos totais `approvals_accepted` e `approvals_uncertain`.
`commands_approved` lista cada cartão de comando aprovado no ciclo, com tarefa, thread e comando.
Se a consulta de uma thread falhar, `sync` continua nas demais tarefas e confere as aprovações.
`tasks_failed` lista tarefa, thread e motivo de falhas na consulta ou na aprovação automática de arquivos e de comandos.
Sem falhas, a lista fica vazia.
Se houver falhas, o comando imprime o resumo e termina com código 1.
O total incerto inclui aprovações `inflight` sem confirmação.

### Cartões de pergunta

Quando o turno abre um cartão de pergunta, `sync` responde todas as perguntas do cartão com um texto livre fixo, em uma chamada só. O texto manda o worker escrever a pergunta no plano ou na resposta final.
Se uma pergunta não aceita texto livre, o cartão não recebe resposta. `tasks_failed` lista o cartão a cada ciclo.
Se o envio falha, `tasks_failed` lista a falha, e o ciclo seguinte tenta de novo.
Em leitura, o núcleo responde o cartão com outro texto fixo e espera o turno. Outro cartão pendente, ou uma pergunta sem texto livre, ainda encerra a leitura com erro.

`plans` lista somente a revisão mais recente de cada tarefa com plano, incluindo texto e estado da aprovação.
A listagem abre o banco somente para leitura; não migra o banco nem chama o BB.
`approval_state: null` indica que ninguém solicitou aprovação pelo núcleo.

### Aprovação por comentário

Um autor de `allowed_authors` pode aprovar com um comentário `/aprovar` na conversa onde o plano foi publicado.
O texto visível precisa ser exatamente `/aprovar`, ignorando espaços nas pontas e diferenças de maiúsculas.
Código, citações e comentários HTML não contam como texto visível.
`/aprovar agora`, `aprovar` e `/aprovar` dentro de bloco de código seguem como eventos normais.
O comando exige tarefa aberta em `before_code`.
Em `at_pr`, sem tarefa ou em um PR sem comentário preparado para o plano atual, o comentário segue a política normal do evento.
A ingestão mantém as regras de identidade e autor: a conta do agente recebe `self`; autor não permitido recebe `author`.
Um comando válido recebe `ignored/plan_approval`, sem criar tarefa ou efeito `tell`.

No `sync`, somente a revisão de plano mais recente sem aprovação solicitada pode receber essa aprovação.
O efeito de comentário desse plano na mesma conversa precisa estar `accepted`, com recibo.
O ID numérico do comando precisa ser maior que o ID do comentário do plano no recibo; horários não decidem a ordem.
Um comando anterior ao plano novo não aprova essa revisão.
O primeiro comando elegível por ID fornece o aprovador.
A autorização do autor fica registrada na ingestão; `sync` consome os comandos classificados como `plan_approval`.
O núcleo usa o mesmo envio, estados, recibos e reconciliação do comando local `approve`.
Revisões aceitas, em aprovação ou incertas não recebem outra solicitação por comentário.
O comando local `approve` continua disponível com o mesmo comportamento.

### Comando approve

`approve TASK_ID REVISION --approver LOGIN` exige um login em `allowed_authors`, sem diferenciar maiúsculas, e a revisão mais recente.
`approve` recusa tarefas `at_pr` com uma mensagem que explica que a revisão do PR é a aprovação.
Uma revisão já aceita retorna sucesso sem consultar o BB.
Para revisões por interação, a interação precisa continuar pendente no BB. Se ela não estiver pendente, o comando recusa e orienta executar `sync`.
O núcleo grava aprovador, data e estado `inflight` antes de chamar `interactions approve`.
Uma resposta `resolving`, ou `resolved` com decisão `allow_once`, grava `accepted` e o recibo.
O recibo contém somente `id`, `status` e `decision`; ele não duplica o texto do plano.
Falha, prazo esgotado ou saída inválida grava `uncertain` e o motivo.
A primeira solicitação fornece o aprovador e a data preservados nas novas tentativas da mesma revisão.

### Aprovação de plano por mensagem

Para revisões por mensagem, `/aprovar` e `approve` criam o mesmo efeito `tell`, sem `--plan`:

```text
superagent-effect: <id>
O plano da revisão <N> foi aprovado por <login>. Implemente esse plano e faça commit na branch atual.
Não apresente plano.
O merge do pull request é decisão humana.
```

A criação grava `approval_state = inflight`, aprovador, data e vínculo com o efeito na mesma transação.
O próximo `dispatch` envia a aprovação com `--mode queue`. Um recibo válido grava `accepted` no efeito e na revisão.
Uma falha de envio grava `uncertain` nos dois registros. A reconciliação procura o marcador na fila e no log antes de qualquer nova tentativa.
Se encontrar o marcador, aceita sem reenviar. Sem marcador, exige `retry` para liberar o mesmo efeito; não cria outra mensagem.
Repetir `/aprovar` ou `approve` não cria outro efeito para a revisão. Tarefas encerradas não recebem aprovação.

### Conferência das aprovações por interação

`sync` também confere cada aprovação por interação `inflight` ou `uncertain` por `interactions show`:

- `resolving`, ou `resolved` com `allow_once`: grava `accepted` e o recibo.
- `pending`: chama `approve` novamente, uma vez por ciclo. O BB permite resolver cada interação somente uma vez.
- `resolved` com outra decisão, ou `interrupted`: mantém `uncertain` com o estado encontrado, sem aprovar.
- Falha na consulta: mantém `uncertain` com o motivo.

### Comandos e alterações de arquivo pendentes

Comandos pendentes aparecem em `tasks.pending_command`. Se houver vários, seus textos ficam separados por quebra de linha.
Sem comando pendente, `sync` limpa o campo.
Se a máquina da tarefa tem `permission_mode = "full"`, `sync` aprova cada cartão de comando pendente, com ou sem modo de plano.
A máquina é a do efeito `spawn` da tarefa, e o modo vem de `machines` na configuração.
Cada aprovação entra em `commands_approved`, com o comando sem credenciais e cortado em 300 caracteres. O núcleo não grava essa aprovação no banco.
Se a aprovação falhar, a falha entra em `tasks_failed`, o comando continua em `tasks.pending_command` e o ciclo seguinte tenta de novo.
Em máquina `auto` ou `accept-edits`, o núcleo não aprova nem nega comandos; a decisão é humana no BB.
O comando avulso `sync` não lê a configuração e, por isso, não aprova comandos.
Em `before_code`, se a revisão mais recente tem aprovação `accepted`, `sync` aprova automaticamente as interações pendentes com `subject.kind: file_change`.
Em `at_pr`, `sync` aprova esses pedidos sem exigir plano. O registro guarda `approved_revision: null`.
Em `before_code`, o núcleo registra todos os planos recebidos antes de verificar essa condição. Uma aprovação de revisão antiga não autoriza o pedido.
O registro `file_change_approvals` guarda interação, assunto, revisão aprovada, data, recibo e erro.
`tasks.pending_file_changes` mostra os pedidos pendentes, com o assunto fornecido pelo BB e o motivo de eventual falha.
O assunto informa o escopo de permissão; ele não lista os arquivos alterados.
Depois da aprovação ou quando a interação deixa de estar pendente, o pedido sai da listagem.
Se a aprovação falhar, o pedido permanece visível. No ciclo seguinte, o núcleo tenta novamente se a interação continuar pendente.
O BB permite resolver cada interação somente uma vez. Fora de máquina `full`, pedidos de comando continuam sob decisão humana.
Nenhuma chamada ao BB mantém transação de escrita aberta.

## Configuração

O modo vem da chave obrigatória `approval`: `before_code` exige aprovação do plano; `at_pr` usa a revisão do PR como aprovação.
Uma tarefa criada a partir de um candidato do retrato usa `at_pr` qualquer que seja o valor configurado.
O worker recebe o corpo da issue como pedido e implementa sem etapa de plano. Uma pessoa decide no PR.
Só autores de `allowed_authors` aprovam.

## Falhas e limites

- O modo de plano do Codex não impede a escrita. A garantia do núcleo é não publicar sem plano aprovado.
- Fora de máquina `full`, o núcleo não aprova comandos pendentes: essa decisão é humana, no BB. O núcleo nunca nega comandos.
- Uma aprovação com falha de envio fica `uncertain` e exige conferência ou `retry`; o núcleo não cria outra mensagem.
- Em `at_pr`, não há revisões nem comentários de plano.
- Um cartão cujo comentário de plano não tem `request_effect_ids`, como os gravados por versões antigas, faz a tarefa não capturar plano por mensagem.
- Um cartão criado e resolvido entre dois `sync` não fica pendente para o núcleo. Se o turno dele terminar com texto e tiver pedido de plano, esse texto vira revisão por mensagem.

## Onde está no código

- `superagent/plans/_sync.py`: `sync`, captura de planos, aprovações e arquivamento.
- `superagent/intake/_ingest.py`: reconhecimento do comentário `/aprovar`.
- `superagent/delivery/_publication.py`: comentário do plano.
- `tests/test_plans.py`, `tests/test_message_plans.py`, `tests/test_comment_approval.py` e `tests/test_file_changes.py`: testes da área.

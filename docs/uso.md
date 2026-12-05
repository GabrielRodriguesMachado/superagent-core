# Uso

Você pode pedir trabalho ao Superagent pelo GitHub ou pela página do time. Use um login que esteja em `allowed_authors`.

Consulte o [mapa das funcionalidades](funcionalidades.md) para ver os nomes e as evidências de cada passo.

## 1. Pedir

Abra uma issue ou comente em uma issue de um repositório configurado. A política de `[github].policy` define o que vira tarefa:

- `explicit`: o pedido precisa mencionar a conta do agente, por exemplo `@conta-do-agente`. Depois que a conversa tem tarefa, a menção é dispensada.
- `router`: por padrão, um pedido com menção segue como em `explicit`. Um pedido sem menção passa pela [triagem](areas/triagem.md), que inicia a tarefa, publica uma pergunta na conversa ou ignora.
- `candidate`: todo pedido de autor permitido vira candidato, sem menção.

Com `require_mention = true`, uma issue nova espera uma menção no título, no corpo ou em um comentário de autor permitido.
Você pode abrir a issue como ideia e depois comentar `@conta-do-agente implemente esta ideia` para enviar a conversa à triagem.

Quando o agente aceita uma issue ou um comentário do GitHub para tratamento, marca o item com 👀.
Isso inclui pedidos enviados à triagem, aprovações de plano e pedidos de revisão.
Se o GitHub falhar ao registrar a reação, o agente continua tratando o pedido.

Para pedir trabalho em um PR aberto, mencione o agente em um comentário na conversa do PR.
Por exemplo, escreva `@conta-do-agente corrija o CI deste PR`.
A branch do PR precisa estar no mesmo repositório, e a base precisa ser a branch padrão.
Se o PR cumprir essas condições, o worker parte dos commits existentes e entrega na mesma branch.
Se o PR estiver fechado, vier de um fork ou tiver outra base, o agente comenta o motivo da recusa.

Os comentários seguintes na mesma conversa vão para o mesmo worker. Detalhes em [ingestão e webhook](areas/ingestao-e-webhook.md#políticas).

## 2. Aprovar o plano

Com `approval = "before_code"`, o Superagent comenta o plano do worker na conversa.

- Para aprovar, comente somente `/aprovar`.
- Para pedir mudança, comente o que deve mudar. O worker apresenta outra revisão do plano, e só a revisão mais recente pode ser aprovada.
- Depois da aprovação e antes da entrega, um comentário seu segue ao worker como mensagem comum. O worker continua a implementação levando a mensagem em conta, sem plano novo e sem outro `/aprovar`.
- Depois da entrega, um comentário na issue volta a pedir um plano.

Com `approval = "at_pr"`, não há plano: a revisão do PR é a aprovação. Detalhes em [planos e aprovação](areas/planos-e-aprovacao.md).

## 3. Receber a entrega

Quando o worker conclui um turno com commit novo e nada bloqueia a entrega, o Superagent publica a branch, abre ou atualiza o PR e publica o comentário de entrega.
Com `approval = "before_code"`, a entrega exige o plano aprovado. As condições estão em [publicação e entrega](areas/publicacao-e-entrega.md#quando-uma-entrega-acontece).
Comentários e revisões no PR da tarefa voltam ao worker. Falhas de CI e conflitos com a branch padrão também, até o limite configurado ([acompanhamento do PR](areas/acompanhamento-do-pr.md)).

## 4. Revisão automática

Com a seção `[review]`, a abertura do PR reserva a revisão automática.
Se a tarefa assumiu um PR existente, a primeira entrega com commits reserva essa revisão.
Com `review.wait_for_ci = true`, o núcleo aguarda o CI do commit antes de disparar a revisão.
No PR da tarefa, comente `/revisar` ou `@agente /revisar`. Você pode acrescentar um foco depois do comando.
Para revisar um PR sem criar tarefa, use o login do agente. Por exemplo, `@agente /revisar confira os nomes traduzidos`.
O PR deve estar aberto e a branch deve pertencer ao mesmo repositório. O núcleo publica os achados no PR.
Consulte as condições de [revisão automática](areas/revisao-automatica.md).

## 5. Merge e encerramento

Com `merge_policy = "merge"`, o núcleo pode mesclar o PR se as cinco condições forem atendidas no commit revisado.
Nos outros modos, uma pessoa decide o merge. Veja as [condições do merge](areas/revisao-automatica.md#condições-do-merge-pelo-núcleo).
A tarefa encerra quando o PR é mesclado ou fechado.
Uma tarefa sem PR próprio encerra quando a issue de origem fecha. Uma tarefa encerrada não reabre.

## Pedir pela página do time

- **Conversa.** Abra `/app/` e clique em **Entrar com o GitHub**. Com `github.policy = "router"`, escreva o que você quer e envie.
  Você pode escolher o repositório. Se o pedido virar tarefa, abra o cartão quando ele mostrar o link do fio.
- **Fio da tarefa.** Abra pelo cartão na **Conversa**, pela lista em **Tarefas** ou em **Meus fios**.
  Escreva no fio para continuar uma tarefa aberta. Se houver um plano pendente, clique em **Aprovar** na revisão mais recente ou escreva o que quer mudar.
- **Parte do assunto.** Em **Assuntos**, abra a parte do repositório e clique em **Editar** para corrigir o conteúdo.
  Se `[notes]` estiver configurado, você pode usar **Pedir ao agente** para solicitar uma revisão da parte. Acompanhe o resultado na **Conversa**.

Veja os detalhes no [guia da página do time](areas/pagina.md#front).

## Avisos

Quando a tarefa fica parada à espera de uma pessoa, o [vigia](areas/vigia.md) comenta na issue de origem com a situação e a ação esperada.

## Relatos e propostas do agente

- **Relato do retrato ou da investigação.** Leia o resumo. O núcleo fecha a issue e deixa o relato para consulta.
- **Proposta com PR.** O núcleo abre uma tarefa a partir da issue. Revise o PR quando ele chegar. Feche o PR sem merge para recusar a proposta.
- **Lição proposta.** Confira o assunto e o texto da lição. Para gravar a lição na memória, comente somente `/aprovar` na issue.
- **Configuração proposta.** Confira a chave e os valores. Para aplicar o valor proposto, comente somente `/aprovar` na issue.

Para aprovar uma lição ou configuração, use um login autorizado. Para recusar, feche a issue antes da aplicação.
Veja [issues e tarefas dos candidatos](areas/retrato.md#issues-e-tarefas-dos-candidatos).

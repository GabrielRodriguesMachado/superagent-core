# Uso

Este guia é para quem pede trabalho ao Superagent pelo GitHub. Só os logins de `allowed_authors` são atendidos.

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

O merge é sempre decisão de uma pessoa. A tarefa encerra quando o PR é mesclado ou fechado.
Uma tarefa sem PR próprio encerra quando a issue de origem fecha. Uma tarefa encerrada não reabre.

## Avisos

Quando a tarefa fica parada à espera de uma pessoa, o [vigia](areas/vigia.md) comenta na issue de origem com a situação e a ação esperada.

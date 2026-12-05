# Resposta ao worker depois do plano

## A pessoa abre a issue e aprova o plano

Issue #7 · Alice · Pedido

> Corrija o cálculo.

Cartão plan-1 · Implementar o pedido

Comentário na issue #7 · Alice

> /aprovar

Reação de robot na issue #7 · 👀

Comentário na issue #7 · robot

> Plano — revisão 1
> 
> Implementar o pedido
> 
> A execução aguarda aprovação. Um autor permitido pode aprovar com um comentário que contém somente `/aprovar`. Depois disso, o Superagent envia a aprovação ao worker. Qualquer outro comentário é tratado como pedido de revisão do plano.
> 
> <!-- superagent-effect: <efeito 1> -->

Reação de robot no comentário #456 · 👀

Worker · Trabalhe somente no pedido informado.

Worker · Aprovação do cartão plan-1

## O worker para com uma pergunta, sem entrega

## O núcleo publica a pergunta

Comentário na issue #7 · robot

> Resumo: Qual arredondamento devo usar?
> 
> <!-- superagent-effect: <efeito 2> -->

## A pessoa responde

Comentário na issue #7 · Alice

> Use duas casas decimais.

Reação de robot no comentário #457 · 👀

## O núcleo envia a resposta ao worker

Worker · Há eventos novos na conversa. Eles chegaram durante a implementação do plano aprovado. Continue a implementação levando esses eventos em conta e faça commit na branch atual.

## O worker entrega um commit

Push do commit `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`

PR #12 · Pedido · base `main`

> Closes #7
> 
> Implementar o pedido
> 
> PR aberto pelo Superagent.

## O núcleo publica a entrega

Comentário na issue #7 · robot

> Entrega da revisão 1: https://github.com/owner/project/pull/12
> 
> Commit: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
> 
> Resumo: Corrigi o cálculo e validei os testes.
> 
> <!-- superagent-effect: <efeito 3> -->

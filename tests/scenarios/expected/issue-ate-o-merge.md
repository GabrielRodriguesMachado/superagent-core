# Da issue ao merge

## A pessoa abre a issue

Issue #7 · Alice · Pedido

> Corrija o cálculo.

Reação de robot na issue #7 · 👀

## O núcleo cria a tarefa

Worker · Trabalhe somente no pedido informado.

## O worker apresenta o plano

Cartão plan-1 · Implementar o pedido

## O núcleo publica o plano

Comentário na issue #7 · robot

> Plano — revisão 1
> 
> Implementar o pedido
> 
> A execução aguarda aprovação. Um autor permitido pode aprovar com um comentário que contém somente `/aprovar`. Depois disso, o Superagent envia a aprovação ao worker. Qualquer outro comentário é tratado como pedido de revisão do plano.
> 
> <!-- superagent-effect: <efeito 1> -->

## A pessoa comenta `/aprovar`

Comentário na issue #7 · Alice

> /aprovar

Reação de robot no comentário #456 · 👀

Worker · Aprovação do cartão plan-1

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
> <!-- superagent-effect: <efeito 2> -->

## A revisão automática aprova

Revisor · Você é o revisor de um pull request. Você só lê o repositório: não altere arquivos versionados, não faça commit e não publique nada.

## O núcleo publica a revisão

Comentário no PR #12 · robot

> Revisão automática em modo sombra. O worker não recebeu os achados.
> 
> Modelo: review-model
> Commit revisado: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
> 
> Veredito: approve
> 
> Sem achados e sem sugestões.
> 
> ## Condições do merge pelo núcleo
> 
> - CI do commit revisado: atendida.
> - Revisão aprovada, sem achado nem sugestão, na ponta do PR: atendida.
> - Nenhum arquivo de guardrail tocado: atendida.
> - Nenhuma supressão nova: atendida.
> - Branch atualizada com a base: atendida.
> 
> Resultado: 5 de 5 condições atendidas. O núcleo vai fazer o merge deste commit.
> 
> <!-- superagent-effect: <efeito 3> -->

## O núcleo faz o merge

Merge do PR #12 · squash · commit `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`

Fechamento da issue #7

## A tarefa encerra

Tarefa encerrada · merged

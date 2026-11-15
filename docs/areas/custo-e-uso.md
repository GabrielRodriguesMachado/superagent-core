# Uso de tokens e custo estimado

## Para que serve

O núcleo registra os tokens de cada chamada de modelo e estima o custo em dólar, por dia e por tipo de chamada.
Isso permite acompanhar quanto a triagem, os resumos e a memória gastam.

## Como funciona hoje

Cada chamada registra `input_tokens` e `output_tokens`: decisões de triagem em `router_decisions`, falhas de execução em `router_failures`.
Resumos usam `worker_summaries`; memória usa `memory_calls`.
Os campos somam o `usage_metadata` válido das mensagens do modelo naquela chamada, inclusive quando há chamadas de ferramentas.
Mensagens sem uso ou com metadados malformados não entram na soma.
Se nenhuma mensagem informar uso válido, os dois campos ficam nulos. O núcleo não estima tokens ausentes.
Um uso informado como zero permanece zero.
Tokens de raciocínio fazem parte de `output_tokens`; não há campo separado nem soma adicional.
Se o agente terminar e a validação rejeitar a saída, o registro mantém os tokens junto com o erro.
Se a triagem falhar, `router_failures` registra conversa, modelo, momento UTC e o mesmo erro sanitizado apresentado pelo ciclo.
O erro contém somente o tipo da exceção, sem sua mensagem, credenciais ou corpo da requisição.
Os callbacks do SDK preservam tokens válidos recebidos antes da exceção, inclusive de respostas parciais quando disponíveis.
Se o SDK não informar tokens, os campos ficam nulos. O núcleo não reconstrói uso a partir do texto do erro.
Cada tentativa por conversa conta como uma chamada, mesmo quando agrupa vários eventos ou solicita o modelo várias vezes.
Essas falhas entram em `usage` e no limite diário, mas continuam sem decisão.
Os eventos permanecem em `router_pending`. Após a espera, um novo ciclo pode tentar novamente, respeitando os limites diário e por ciclo.
O valor em dólar não é gravado no banco. Os limites diários e por ciclo continuam contando chamadas.

As funções `decide`, `summarize` e `remember` retornam `AgentResult`, com o valor anterior e os dois campos de tokens.
Funções injetadas que retornam somente o valor continuam funcionando; nesse caso, o núcleo registra uso nulo.
O resultado do passo `route` não inclui tokens.

### Comando usage

Com vários repositórios configurados, `usage` exige `--repository NOME` e mostra somente o uso desse repositório.

```sh
.venv/bin/python -m superagent.cli usage --config config.toml --database superagent.sqlite3
```

O comando abre o banco em modo somente leitura, sem executar migrações, e retorna uma lista JSON.
Ele considera somente o repositório da configuração, sem diferenciar maiúsculas.
Cada registro agrupa um dia UTC (`day`) e um tipo (`kind`): `triage`, `summary` ou `memory`.
Os campos são `calls`, `failed_calls`, `calls_without_usage`, `input_tokens`, `output_tokens` e `estimated_cost_usd`.
`failed_calls` conta falhas de execução da triagem, decisões inválidas e chamadas de resumo ou memória com erro registrado.
Falhas de publicação não contam como falhas do modelo.
Por exemplo, duas triagens bem-sucedidas e uma falha no mesmo dia produzem `calls: 3` e `failed_calls: 1`.
O último registro tem `day: null` e `kind: "total"`. Um banco vazio retorna somente esse total, com valores zero.
Os totais somam somente tokens conhecidos; `calls_without_usage` informa quantas chamadas ficaram sem uso registrado.
Resumos preparados sem tentativa de chamada não entram na consulta.
Com outra política, o comando retorna código 1 e `usage exige a política router.`, antes de acessar o banco.
O comando não migra o banco: um banco de versão anterior precisa de um ciclo normal antes da consulta.

### Cálculo do custo

O custo estimado usa `(input_tokens × input_price_per_mtok + output_tokens × output_price_per_mtok) / 1.000.000`.
O campo `estimated_cost_usd` é arredondado para 6 casas decimais em cada linha e no total.
O total é calculado sobre os tokens somados, antes do arredondamento, e não pela soma dos custos arredondados das linhas.
A estimativa usa os preços da configuração atual, inclusive para chamadas antigas.
Ela não distingue tokens de cache nem aplica preços específicos de leitura e escrita de cache.
Chamadas sem uso informado não entram no custo estimado.
Alterar os preços muda somente a estimativa; os tokens permanecem iguais.

## Configuração

Os preços vêm de `input_price_per_mtok` e `output_price_per_mtok`, na tabela `[router]`, descrita em [triagem](triagem.md).

## Falhas e limites

- Chamadas sem uso informado pelo SDK ficam com tokens nulos e não entram no custo estimado.
- A estimativa usa os preços atuais da configuração, inclusive para chamadas antigas, e não distingue tokens de cache.
- O comando `usage` exige a política `router`.

## Onde está no código

- `superagent/usage.py`: soma dos tokens e comando `usage`.
- `superagent/route.py`, `superagent/worker_summary.py` e `superagent/memory.py`: registro dos tokens de cada chamada.
- `tests/test_usage.py`: testes da área.

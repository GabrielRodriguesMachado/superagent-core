# Retrato por repositório

O retrato reúne medidas e casos de tarefas encerradas. Uma thread de leitura aponta padrões, compara períodos e propõe candidatos sustentados por evidências.

## Configuração

```toml
[portrait]
provider = "codex"
model = "meu-modelo"
reasoning_level = "high"
every_closed_tasks = 10
max_interval_days = 30
```

`provider` e `model` são textos não vazios. `reasoning_level` é opcional e aceita texto sem espaços. A contagem e o prazo em dias são inteiros positivos.
Para ativar por `config set`, envie as quatro chaves obrigatórias juntas. `config unset portrait` remove a seção. Sem a seção, o despacho de retratos fica desativado.
A saída de `dispatch` inclui `portraits_dispatched`, `portraits_completed` e `portraits_failed`. Sem a seção, os três valores são zero.

## Reserva e período

O passo `dispatch` reserva uma rodada se nenhum repositório configurado tiver uma rodada pendente ou em andamento.
A contagem e o período são próprios de cada repositório.
Toda tarefa com `closed_at` entra na contagem de encerramentos, inclusive as encerradas sem merge.
Para reservar, o repositório precisa ter pelo menos uma tarefa encerrada depois do fim do último retrato concluído. Também precisa atingir a contagem ou o prazo configurado.
O prazo conta desde a última reserva. Antes da primeira reserva, conta desde o primeiro encerramento do repositório.

O primeiro período começa no fechamento mais antigo entre as últimas tarefas, até o número de `every_closed_tasks`.
Se essa rodada falhar, as próximas mantêm esse início até a primeira conclusão.
Os períodos seguintes começam no fim do último retrato concluído. Cada período termina no instante da reserva.
Após uma falha, a próxima reserva exige um encerramento posterior ao instante da reserva que falhou. A falha mantém disponíveis as tarefas da tentativa para o período seguinte.

## Thread e resultado

A thread usa o projeto BB do repositório, a máquina de `[bb]` e uma worktree a partir de `origin/<branch padrão>`. Roda sem plano, com prazo de `watchdog.stale_minutes`.
O pedido contém as medidas de `metrics`, o último retrato concluído e os casos do período.
Cada caso traz identificação, pedido, encerramento, revisões do plano, primeira revisão automática, comentários de pessoas após a primeira entrega e contagens de CI e conflitos.
Os textos seguem a medida `person_comments`. Incluem comentários após a primeira entrega e até o encerramento, com autor diferente do agente e decisão diferente de `ignored`.
Cada comentário entra uma vez, inclusive após edição.
O pedido de cada tarefa tem até 1.000 caracteres. Evidências e comentários têm até 300 caracteres cada.
Se a rodada exceder 64.000 caracteres, o núcleo encurta esses textos. Se ainda precisar de espaço, retira as tarefas mais antigas.

A thread lê o repositório e cita links para os casos. Para propor uma correção, confere a causa no código.
A resposta tem um único bloco JSON com `summary` em Markdown e `candidates`. Cada candidato traz `type`, `title`, `evidence` com links, `target`, `proposal` e `measure`.
Os tipos aceitos são `rule`, `fix`, `lesson`, `config` e `eval_case`. Uma lista vazia é válida.
O núcleo aceita qualquer texto não vazio em `measure`.
Uma resposta inválida encerra a rodada como falha. O núcleo guarda o resultado no SQLite, sem publicação no GitHub.

## Consulta

`portraits --config ARQUIVO --database BANCO` lista identificador, repositório, período, estado e número de candidatos por tipo. Use `--repository DONO/NOME` para filtrar.
`portraits --database BANCO --id ID` mostra o retrato com as medidas e a resposta. Com `SUPERAGENT_DATABASE` definido, pode omitir `--database`.
As consultas retornam JSON e só leem o banco. `status` conta as rodadas pendentes e em andamento.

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
A contagem inclui as tarefas com `closed_at`, inclusive encerramentos sem merge, e exclui tarefas originadas de candidatos do retrato.
Para reservar, o repositório precisa ter pelo menos uma tarefa encerrada depois do fim do último retrato concluído. Também precisa atingir a contagem ou o prazo configurado.
O prazo conta desde a última reserva. Antes da primeira reserva, conta desde o primeiro encerramento do repositório.

O primeiro período começa no fechamento mais antigo entre as últimas tarefas, até o número de `every_closed_tasks`.
Se essa rodada falhar, as próximas mantêm esse início até a primeira conclusão.
Os períodos seguintes começam no fim do último retrato concluído. Cada período termina no instante da reserva.
Após uma falha, a próxima reserva exige um encerramento posterior ao instante da reserva que falhou. A falha mantém disponíveis as tarefas da tentativa para o período seguinte.

## Thread e resultado

A thread usa o projeto BB do repositório, a máquina de `[bb]` e uma worktree a partir de `origin/<branch padrão>`. Roda sem plano, com prazo de `watchdog.stale_minutes`.
O pedido contém as medidas de `metrics`, o último retrato concluído e os casos do período. A lista de casos exclui tarefas originadas de candidatos.
O pedido inclui também tipo, título, desfecho e comentários de recusa dos candidatos dos cinco retratos concluídos mais recentes do mesmo repositório.
A thread só pode retomar uma proposta recusada quando os dados trazem evidência nova.
Cada caso traz identificação, pedido, encerramento, revisões do plano, primeira revisão automática, comentários de pessoas após a primeira entrega e contagens de CI e conflitos.
Os textos seguem a medida `person_comments`. Incluem comentários após a primeira entrega e até o encerramento, com autor diferente do agente e decisão diferente de `ignored`.
Cada comentário entra uma vez, inclusive após edição.
O pedido de cada tarefa tem até 1.000 caracteres. Evidências e comentários têm até 300 caracteres cada.
Se o pedido exceder 64.000 caracteres, o núcleo encurta esses textos. Se ainda precisar de espaço, retira as tarefas mais antigas.
O núcleo preserva as comparações das mudanças elegíveis mesmo quando o pedido ultrapassa esse tamanho sem a lista de casos.

A thread lê o repositório e cita links para os casos. Para propor uma correção, confere a causa no código.
A resposta tem um único bloco JSON com `summary` em Markdown e `candidates`. Cada candidato traz `type`, `title`, `evidence` com links, `target`, `proposal` e `measure`.
Use `repository` no candidato quando o alvo estiver em outro repositório configurado. Se o campo estiver ausente ou nulo, vale o repositório do retrato.
Cada tipo de candidato define o alvo da proposta.

- `rule` propõe uma regra para os agentes do repositório. O alvo é o `AGENTS.md` do repositório ou um texto fixo do núcleo.
- `fix` propõe uma correção de código ou teste. O alvo é o arquivo.
- `lesson` propõe uma lição para um assunto existente na memória do time. O alvo é o assunto.
- `config` propõe trocar o valor de uma chave da configuração do núcleo. O alvo é a chave.
- `eval_case` propõe um caso novo em `evals/triagem/cases.jsonl` para uma decisão errada do router na triagem demonstrada pelos dados.

Se a evidência não sustentar nenhum tipo de candidato, a thread registra a evidência apenas no resumo. Uma lista vazia é válida.
O núcleo aceita qualquer texto não vazio em `measure`.
Uma resposta inválida encerra a rodada como falha. Quando a rodada conclui com sucesso, o núcleo guarda o resultado no SQLite e reserva as publicações.
Somente novas conclusões reservam publicações.

## Issues e tarefas dos candidatos

O núcleo usa a conta do agente para abrir uma issue por candidato `rule`, `fix` ou `eval_case` no repositório de destino.
O corpo traz, nesta ordem, a evidência com links, o alvo e a proposta, a medida e a origem. Fechar o PR sem merge recusa a proposta.
Se o destino de um candidato `rule`, `fix` ou `eval_case` estiver fora da configuração, o núcleo marca `skipped`.
Os candidatos `lesson` e `config` ficam no retrato com desfecho nulo. Candidatos de retratos concluídos antes da publicação de propostas também têm desfecho nulo.
Se a lista estiver vazia, o núcleo abre uma issue de relato no repositório do retrato.
O título é `Retrato de AAAA-MM-DD a AAAA-MM-DD: nenhuma mudança proposta`, com datas em UTC. O corpo contém o resumo. O relato fica sem tarefa.

Cada publicação usa um efeito `issue` com chave única por retrato e candidato ou relato. Após envio incerto, o despacho procura o marcador no GitHub para reconciliar o efeito.
Ao confirmar uma issue de proposta, o núcleo registra o corpo como pedido de origem. O despacho cria uma tarefa com `approval = 'at_pr'` e guarda o vínculo com o candidato.
A issue confirmada recebe a exceção ao filtro `self`. Pessoas autorizadas podem escrever na issue e no PR. A decisão de merge cabe à pessoa.

O candidato fica `open` após o recibo, `merged` quando a tarefa encerra com merge e `refused` quando encerra sem merge.
Se o efeito `issue` terminar em `rejected`, o desfecho fica `failed`.
Na recusa, o núcleo guarda até três comentários de pessoas da issue e do PR, em ordem do mais recente ao mais antigo. Cada texto tem até 300 caracteres.
Se a leitura falhar, o próximo retrato inclui o desfecho da recusa e os comentários que o núcleo já guardou.
Em `metrics`, `tasks.portrait` reúne as tarefas desta origem. `tasks.total` e `tasks.by_worker` excluem esse grupo.

## Mudanças em teste

Quando a tarefa de um candidato `rule`, `fix` ou `eval_case` encerra com merge, o núcleo registra uma mudança em teste no repositório do candidato.
O registro usa o tipo, o título, a proposta e a medida do candidato. A mudança passa a valer no instante do encerramento da tarefa.
O núcleo também registra as trocas observadas na [releitura da configuração](../configuracao.md#mudanças-observadas-na-releitura), com tipo `config` e medida nula.

Na reserva, o núcleo inclui as mudanças em teste do repositório com pelo menos `every_closed_tasks` tarefas encerradas após a mudança e antes da reserva.
Essa contagem inclui encerramentos com ou sem merge e tarefas originadas de candidatos. O gatilho da rodada segue a contagem descrita em [Reserva e período](#reserva-e-período).
Cada item de `changes` contém o registro em `change` e as medidas de `metrics` em `before` e `after`.
`before` usa até `every_closed_tasks` tarefas imediatamente anteriores à mudança. Com menos tarefas, usa as disponíveis.
`after` usa todas as tarefas encerradas depois da mudança e antes da reserva.
Várias mudanças podem estar em teste ao mesmo tempo. Se as mudanças se sobrepõem, `before` e `after` mostram o efeito combinado, sem isolar o efeito de cada mudança.

Se a rodada receber mudanças, a resposta deve trazer `verdicts` com um objeto por mudança.
Cada objeto traz `change_id`, `verdict` (`keep`, `remove` ou `inconclusive`) e `reason` com uma frase.
O objeto `numbers` informa os valores `before` e `after` por medida usada. Use `null` para valores indisponíveis.
Para `remove`, a thread acrescenta uma proposta de reversão a `candidates`. O campo `candidate_index` indica sua posição, a partir de zero.
A proposta passa pelo fluxo de candidatos. A decisão de aplicar a reversão cabe a uma pessoa.
Se faltar um veredito, a rodada falha. Ao concluir uma rodada válida, o núcleo guarda os vereditos e marca as mudanças como conferidas.

## Consulta

`portraits --config ARQUIVO --database BANCO` lista identificador, repositório, período, estado e número de candidatos por tipo. Use `--repository DONO/NOME` para filtrar.
`portraits --database BANCO --id ID` mostra o retrato com as medidas, a resposta, o desfecho e o link da issue de cada candidato.
Os vereditos da rodada aparecem em `result.verdicts` quando a rodada conferiu mudanças.
Enquanto o envio aguarda confirmação, o desfecho e o link são nulos. Com `SUPERAGENT_DATABASE` definido, pode omitir `--database`.
`changes --config ARQUIVO --database BANCO` lista as mudanças dos repositórios configurados. Use `--repository DONO/NOME` para filtrar.
`state` vale `testing` para mudanças em teste e `checked` para mudanças conferidas. O campo `verdict` é nulo até a conferência.
As consultas retornam JSON e só leem o banco. `status` conta as rodadas pendentes e em andamento.

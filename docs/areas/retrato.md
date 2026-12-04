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
Para ativar por `config set`, envie as quatro chaves obrigatórias juntas. `config unset portrait` desativa o despacho de retratos e investigações.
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

`PortraitReading` fica em `superagent/improvement/_candidate_readings.py`. A classe prepara o pedido, valida o resultado, registra os vereditos e grava os candidatos.

A thread usa o projeto BB do repositório, a máquina de `[bb]` e uma worktree a partir de `origin/<branch padrão>`. Roda sem plano, com prazo de `watchdog.stale_minutes`.
O pedido contém as medidas de `metrics`, o último retrato concluído e os casos do período. A lista de casos exclui tarefas originadas de candidatos.
Nos casos de tarefa, o título vem do último evento `issue` de `allowed_authors` ou `agent_login`, sem distinguir caixa. Sem evento aceito, usa o título do pedido de origem.
O campo `subjects` lista o `slug` e o título de cada parte ativa da memória no repositório do retrato.
O campo `router_clues` lista as decisões com pistas de erro na triagem.
O pedido inclui também tipo, título, desfecho e comentários de recusa dos candidatos dos cinco retratos concluídos mais recentes do mesmo repositório.
O último retrato e o histórico de candidatos no pedido incluem apenas candidatos dentro do formato.
A thread só pode retomar uma proposta recusada quando os dados trazem evidência nova.
Cada caso traz identificação, pedido, encerramento, revisões do plano, primeira revisão automática, comentários de pessoas após a primeira entrega e contagens de CI e conflitos.
Os textos seguem a medida `person_comments`. Incluem comentários após a primeira entrega e até o encerramento, com autor diferente do agente e decisão diferente de `ignored`.
Cada comentário entra uma vez, inclusive após edição.
O pedido de cada tarefa tem até 1.000 caracteres. Evidências e comentários têm até 300 caracteres cada.
Depois de selecionar as mudanças em teste, o núcleo usa o espaço restante para as tarefas.
Se o pedido exceder 64.000 caracteres, o núcleo encurta evidências e comentários. Se ainda precisar de espaço, retira as tarefas mais antigas.
O núcleo registra uma falha se o pedido ainda exceder o limite com as listas de tarefas e mudanças vazias.
No início do despacho seguinte, o núcleo rejeita o efeito `read_spawn` com o mesmo erro da leitura.

A thread lê o repositório e cita links para os casos. Para propor uma correção, confere a causa no código.
A resposta tem um único bloco JSON com `summary` em Markdown e `candidates`. Cada candidato traz `type`, `title`, `evidence` com links, `target`, `proposal` e `measure`.
Para o retrato e a investigação, o núcleo pede Markdown comum em `summary`, `evidence` e `proposal` para publicação no GitHub. O pedido proíbe blocos de código `ui` e `app` nesses campos.
O retrato e a investigação pedem frases curtas e diretas em `title`, `evidence` e `proposal`. O título diz o que muda.
Cada nome interno do código leva uma explicação ao lado. Em `measure`, o nome da medida vem seguido do que ela conta, entre parênteses, em palavras simples.
Para `rule`, `fix` e `eval_case`, use `repository` quando o alvo estiver em outro repositório configurado. Se o campo estiver ausente ou nulo, vale o repositório do retrato.
Cada tipo de candidato define o alvo da proposta.

- `rule` propõe uma regra para os agentes do repositório. O alvo é o `AGENTS.md` do repositório ou um texto fixo do núcleo.
- `fix` propõe uma correção de código ou teste. O alvo é o arquivo.
- `lesson` usa como alvo um slug de `subjects`. O campo `proposal` contém o texto da lição, com até 500 caracteres.
- `config` usa como alvo uma das [chaves observadas na releitura](../configuracao.md#mudanças-observadas-na-releitura). O campo `proposal` contém somente o valor.
- `eval_case` propõe um [caso de avaliação da triagem](#casos-de-avaliação-da-triagem). O alvo é o identificador de uma decisão em `router_clues`.

A thread do retrato só propõe `lesson` quando as quatro condições valem.

1. O mesmo erro aparece em duas ou mais tarefas dos dados ou repete um erro citado no retrato anterior.
2. O código e os testes atuais ainda permitem o erro. A thread confere na pasta de trabalho.
3. A lição diz quando vale e o que o worker deve fazer.
4. O assunto em `subjects` trata da área do erro. Se faltar um assunto adequado, a thread registra a observação apenas no resumo.

Antes de propor `rule` ou `lesson`, o retrato segue esta ordem.

1. Se uma mudança no código eliminar o erro, propõe `fix`.
2. Se um teste, uma regra de lint ou um tipo impedir o erro, propõe `fix` e indica o arquivo do check em `target`.
3. Se o caso exigir um julgamento que um check não faz, pode propor `rule` ou `lesson`. Em `evidence`, explica por que um check automático não impede o erro.

A investigação usa `fix` para correções de código ou teste, inclusive checks automáticos que impeçam o erro.
Se um check automático não impedir o erro, a investigação pode propor `rule` e explica o motivo em `evidence`.

Se a evidência não sustentar nenhum tipo de candidato, a thread registra a evidência apenas no resumo. Uma lista vazia é válida.
O núcleo aceita qualquer texto não vazio em `measure`.
O núcleo exige `summary` em texto não vazio, `candidates` em lista e vereditos válidos. Se a resposta quebrar essas regras, a rodada falha.
Quando a rodada conclui, o núcleo guarda a resposta original no SQLite, com todos os itens nas posições recebidas.
O núcleo grava `skipped` para um candidato fora do formato, sem reservar issue para ele. Os demais passam pelas regras de publicação.
Somente novas conclusões reservam publicações.

### Casos de avaliação da triagem

`router_clues` inclui até 20 decisões do repositório no período. O núcleo seleciona as mais recentes com contexto guardado e pelo menos uma pista.

- `marked` indica uma marca gravada por [`router-error`](triagem.md#marcar-um-erro-do-router).
- `requeued` indica que alguém devolveu à triagem eventos da decisão.
- `repeated` indica que, após um `ignore`, o router decidiu `start_task` na mesma conversa.
- `closed_unmerged` indica que a tarefa iniciada pela decisão encerrou sem merge.

Cada item traz identificador, link, título, pedido de até 1.000 caracteres, ação, motivo e pistas.
Se houver marca, o item inclui as ações esperadas. Se houver nota, o item inclui seus primeiros 300 caracteres.
Se um retrato anterior já registrou um candidato `eval_case` dentro do formato para a decisão, a decisão fica fora das pistas.
O campo `proposal` traz um texto com um objeto JSON com `acceptable` e `note`. A lista contém as ações aceitas, e a nota explica o caso.
Se `evals/triagem/cases.jsonl` existir na worktree, a thread pode propor o caso. Se `closed_unmerged` for a única pista, a thread cita outra evidência nos dados.
O núcleo monta a linha JSONL com o ID da decisão, as pistas como tags, o contexto guardado, as ações aceitas e a nota.
A issue traz a linha em um bloco de código e pede para acrescentá-la ao arquivo.
O contexto traz `objects: {}` porque o núcleo não guarda as consultas do router.
O núcleo exige um alvo em `router_clues`, ações válidas e uma linha de até 40.000 caracteres. Se algum requisito falhar, o candidato fica `skipped` e o núcleo não abre issue.

## Issues e tarefas dos candidatos

O núcleo usa a conta do agente para abrir uma issue por candidato `rule`, `fix` ou `eval_case` no repositório de destino.
O corpo traz, nesta ordem, a evidência com links, o alvo e a proposta, a medida e a origem. Fechar o PR sem merge recusa a proposta.
Se o destino de um candidato `rule`, `fix` ou `eval_case` estiver fora da configuração, o núcleo marca `skipped`.
O núcleo publica `lesson` e `config` no repositório do retrato. O título começa com `Lição proposta:` ou `Configuração proposta:`, seguido do título do candidato.
O corpo explica que a proposta não altera código. Para `lesson`, mostra o título do assunto, o identificador e o texto que será gravado.
Para `config`, mostra a chave, o valor atual e o valor proposto em linhas separadas. Ambos os tipos mostram a evidência e a medida que deve mudar.
A seção `O que acontece` explica o efeito da aprovação e do fechamento sem aplicação. A linha de origem encerra o corpo.
O núcleo marca `skipped` sem abrir issue se o slug não existir nesse repositório ou se a lição exceder 500 caracteres.
O mesmo vale se a chave não for permitida ou se o valor já estiver em uso.
O corpo avisa que a avaliação da triagem ainda precisa rodar para `config` em `router.model` e para `rule` ou `fix` em `superagent/router_model/_agent.py`.
O aviso inclui o comando de [avaliação da triagem](avaliacao.md). Em `config`, o aviso vem antes de `O que acontece`.
Se a lista não tiver candidatos dentro do formato, o núcleo abre uma issue de relato no repositório do retrato.
O título é `Retrato de AAAA-MM-DD a AAAA-MM-DD: nenhuma mudança proposta`, com datas em UTC. O corpo contém o resumo. O relato fica sem tarefa.
Ao aceitar o recibo da publicação do relato, o núcleo registra um efeito `close_issue` para a mesma issue.
Se o fechamento falhar, o relato continua publicado e o núcleo não repete a abertura. O núcleo não registra fechamento retroativo para relatos com recibo já aceito.

Cada publicação usa um efeito `issue` com chave única por retrato e candidato ou relato. Após envio incerto, o despacho procura o marcador no GitHub para reconciliar o efeito.
Ao confirmar uma issue de `rule`, `fix` ou `eval_case`, o núcleo registra o corpo como pedido de origem. O despacho cria uma tarefa com `approval = 'at_pr'`.
A issue confirmada recebe a exceção ao filtro `self`. Pessoas autorizadas podem escrever na issue e no PR. A decisão de merge cabe à pessoa.

O candidato fica `open` após o recibo. Se a proposta tem tarefa, o candidato fica `merged` com merge ou `refused` no encerramento sem merge.
Se o efeito `issue` terminar em `rejected`, o desfecho fica `failed`.
Issues de `lesson` e `config` ficam sem tarefa.
Para uma pessoa em `allowed_authors`, vale a mesma [regra de texto visível](planos-e-aprovacao.md#aprovação-por-comentário) dos planos.
Com `/aprovar` válido, o despacho confirma que a issue está aberta e aplica a proposta. Os demais comentários ficam sem resposta.
Para `config`, a gravação segue a [regra de retenção das cópias da configuração](../configuracao.md#edição-pelo-cli).
O valor passa a valer no ciclo seguinte para todos os repositórios da instalação.
Após aplicar, o núcleo grava `applied`, publica o que gravou e fecha a issue. Se a aplicação falhar, grava `failed`, publica o motivo e mantém a issue aberta.
Cada novo `/aprovar` autorizado tenta de novo após uma falha. Se a issue fechar sem aplicação, o núcleo grava `refused`.
Na recusa, o núcleo guarda até três comentários de pessoas da issue e do PR, se houver. Ordena pelo mais recente primeiro e limita cada texto a 300 caracteres.
Se a leitura falhar, o próximo retrato inclui o desfecho da recusa e os comentários que o núcleo já guardou.
Em `metrics`, `tasks.portrait` reúne as tarefas dos candidatos do retrato e das investigações. `tasks.total` e `tasks.by_worker` excluem esse grupo.

## Mudanças em teste

Quando a tarefa de um candidato `rule`, `fix` ou `eval_case` encerra com merge, o núcleo registra uma mudança em teste no repositório do candidato.
O registro usa o tipo, o título, a proposta e a medida do candidato. A mudança passa a valer no instante do encerramento da tarefa.
Ao aplicar uma lição, o núcleo registra uma mudança em teste do tipo `lesson` para o repositório.
O núcleo guarda no banco os últimos valores das [chaves observadas da configuração](../configuracao.md#mudanças-observadas-na-releitura).
Na primeira partida sem valores guardados, `run` só guarda os valores carregados.
Na partida ou numa releitura válida, cada chave com valor diferente gera uma mudança `config` por repositório configurado, com medida nula.
O registro usa o instante da partida ou da releitura. Se a gravação falhar, o núcleo adota a configuração válida e segue.
Use [`changes add`](../comandos.md#changes-add) para registrar uma troca histórica com seu próprio instante. O comando só grava no banco.
Use [`changes discard`](../comandos.md#changes-discard) quando uma mudança ainda em teste só serviu a um teste e dispensa avaliação.
Se a mesma troca gerou registros em vários repositórios, informe os IDs de todos os registros que deseja descartar. O descarte só afeta a avaliação pelo retrato.

Na reserva, o núcleo reúne as mudanças em teste do repositório com pelo menos `every_closed_tasks` tarefas encerradas após a mudança e antes da reserva.
Essa contagem inclui encerramentos com ou sem merge e tarefas originadas de candidatos. O gatilho da rodada segue a contagem descrita em [Reserva e período](#reserva-e-período).
Cada item de `changes` contém o registro em `change` e as medidas de `metrics` em `before` e `after`.
`before` usa até `every_closed_tasks` tarefas imediatamente anteriores à mudança. Com menos tarefas, usa as disponíveis.
`after` usa todas as tarefas encerradas depois da mudança e antes da reserva.
Várias mudanças podem estar em teste ao mesmo tempo. Se as mudanças se sobrepõem, `before` e `after` mostram o efeito combinado, sem isolar o efeito de cada mudança.

Na preparação do envio, o núcleo seleciona todas as mudanças se couberem no pedido com a lista de tarefas vazia.
Caso contrário, reserva espaço para até dez tarefas recentes com evidências e comentários vazios. Em ordem de `id`, seleciona as mudanças que couberem no espaço restante.
Se nenhuma couber nesse espaço, seleciona a mais antiga que caiba com a lista de tarefas vazia. Se nenhuma couber, envia a lista de mudanças vazia.
Antes de enviar, o núcleo grava em `request_data` a lista de mudanças selecionadas. As demais continuam em observação para as próximas rodadas.

Se a rodada receber mudanças, a resposta deve trazer `verdicts` com um objeto por mudança.
Cada objeto traz `change_id`, `verdict` (`keep`, `remove` ou `inconclusive`) e `reason` com uma frase.
O objeto `numbers` informa os valores `before` e `after` por medida usada. Use `null` para valores indisponíveis.
Para `remove` de uma mudança que não seja `lesson`, a thread acrescenta uma proposta de reversão a `candidates`. O campo `candidate_index` indica sua posição, a partir de zero.
A avaliação de `lesson` registra o veredito sem propor remoção da lição.
A proposta passa pelo fluxo de candidatos. A decisão de aplicar a reversão cabe a uma pessoa.
Se `candidate_index` apontar para um candidato fora do formato, o núcleo guarda o veredito e pula a publicação desse item.
Se faltar um veredito, a rodada falha. Ao concluir uma rodada válida, o núcleo guarda os vereditos e marca como conferidas as mudanças ainda em teste.

## Investigação por sinal

`InvestigationReading` fica em `superagent/improvement/_candidate_readings.py`. A classe prepara o pedido e compartilha com o retrato a validação do resultado e a gravação de candidatos.

Com `[portrait]`, cada `dispatch` consulta os sinais no banco do repositório selecionado.
Os limiares e o intervalo são opcionais e aceitam inteiros positivos. Use `config set --config ARQUIVO portrait.<chave> VALOR` para alterá-los.

| Sinal | Chave | Condição com o valor padrão |
| --- | --- | --- |
| `loop:<passo>` | `loop_failure_cycles` | O passo terminou com falha em 3 ciclos seguidos. Um ciclo sem falha zera a contagem. |
| `uncertain:<tipo>` | `uncertain_minutes` | Um efeito do tipo está em `uncertain` há mais de 30 minutos. |
| `read:<tipo>` | `read_failure_threads` | As 2 últimas leituras do tipo falharam. |
| `watchdog:<motivo>` | `watchdog_warnings` | O vigia publicou 3 avisos com o motivo em 24 horas. |
| `ci:<nome do check>` | `ci_failed_tasks` | O check falhou em 3 tarefas distintas em 7 dias. O evento `ci_failure` informa o nome em `name`. |
| `summary` | `summary_failures` | As 3 últimas tentativas de resumo do turno terminaram com erro. |
| `triage` | `triage_failures` | As 3 últimas tentativas de triagem falharam. |
| `pending:<tipo>` | `pending_minutes` | Um efeito do tipo, de tarefa aberta ou sem tarefa, está em `pending` há mais de 30 minutos. |

O sinal `summary` conta apenas linhas com tentativa registrada. O sinal `triage` reúne falhas de execução e decisões, em ordem de tentativa. Decisões `invalid` contam como falha. Se houver menos tentativas que o limiar, o sinal fica inativo.

O sinal `pending:<tipo>` inclui efeitos de todos os tipos, inclusive efeitos do vigia e da própria investigação.
A consulta ao GitHub pode indicar que uma revisão automática aguarda o CI naquele ciclo. Nesse caso, o efeito fica fora de `pending:read_spawn`.
Se o despacho estiver pendente por máquina desconectada ou falha de consulta, o efeito continua elegível para o sinal.
A espera começa na criação do efeito ou na última nova tentativa solicitada por `retry`.
Atualizar o erro de um efeito que aguarda uma máquina preserva o início da espera.

O núcleo permite uma investigação pendente ou em andamento entre os repositórios configurados na instalação.
Para o mesmo sinal e repositório, o núcleo espera `investigation_interval_hours` horas desde a última reserva. O padrão é 24 horas.
O intervalo vale para qualquer desfecho, inclusive se a investigação falhar ou a issue fechar.
Para reservar outra investigação, o núcleo também exige pelo menos uma linha de evidência com instante posterior à última reserva do mesmo sinal e repositório.
Se uma proposta tem tarefa, o candidato bloqueia o sinal enquanto seu desfecho é `open`. O encerramento da tarefa libera a proposta, com ou sem merge.
Uma proposta ainda sem tarefa bloqueia o sinal enquanto sua issue está aberta no GitHub.
Se o estado da publicação ou da issue da proposta estiver incerto, o núcleo aguarda confirmação.
O relato fica no histórico. A reserva independe do estado do relato e não consulta sua issue no GitHub.

A thread usa o projeto BB do repositório e os parâmetros da rodada do retrato.
O pedido traz o sinal, as evidências do banco e os desfechos das investigações anteriores desse sinal. Cada texto de evidência tem até 300 caracteres.
A thread lê o código, confirma a causa e responde com `summary` e `candidates`. Se a causa estiver fora do repositório, a thread produz um relato.

Cada candidato `rule`, `fix` ou `eval_case` segue o fluxo do retrato, com uma issue e uma tarefa sem plano.
O núcleo grava `skipped` para candidatos fora do formato e os omite do histórico da investigação.
Na investigação, o alvo de `eval_case` é o arquivo `evals/triagem/cases.jsonl`.
Se a lista não tiver candidatos dentro do formato, o núcleo publica uma issue de relato com o sinal no título. Todas as issues indicam o sinal no corpo.
Ao aceitar o recibo do relato da investigação, o núcleo registra o fechamento pelo mesmo fluxo do retrato.
O retrato mantém seu próprio gatilho e período. A contagem do gatilho exclui as tarefas geradas por investigações.

## Consulta

`portraits --config ARQUIVO --database BANCO` lista retratos e investigações por repositório. Use `--repository DONO/NOME` para filtrar.
A listagem mostra o identificador, o período, o estado e o número de candidatos dentro do formato por tipo. Para investigações, mostra `signal` e retorna `period` nulo.
`portraits --database BANCO --id ID` mostra a resposta, o desfecho e a issue de cada candidato. O detalhe traz as medidas do retrato ou o sinal da investigação.
O detalhe mostra cada item fora do formato na posição original, com `outcome: skipped`.
Se o item não for um objeto ou contiver um campo usado pelo detalhe, a consulta preserva seu conteúdo em `candidate`.
Os vereditos da rodada aparecem em `result.verdicts` quando a rodada conferiu mudanças.
Enquanto o envio aguarda confirmação, o desfecho e o link são nulos. Com `SUPERAGENT_DATABASE` definido, pode omitir `--database`.
`changes --config ARQUIVO --database BANCO` lista as mudanças dos repositórios configurados. Use `--repository DONO/NOME` para filtrar.
`state` vale `testing` para mudanças em teste, `checked` para mudanças conferidas e `discarded` para mudanças descartadas.
O campo `verdict` é nulo para mudanças em teste ou descartadas. O campo `discarded_at` aparece só nas mudanças descartadas.
As consultas retornam JSON e só leem o banco. `status` conta os retratos e as investigações pendentes ou em andamento.

# Comandos

Todos os comandos são subcomandos de `python -m superagent.cli`. Exemplo: `uv run python -m superagent.cli tasks --database superagent.sqlite3`.
Os comandos que leem a configuração recebem `--config`. Os comandos que abrem o banco recebem `--database`.
O CLI usa `SUPERAGENT_CONFIG` e `SUPERAGENT_DATABASE` quando você omite a opção correspondente.
Se você informar a opção, o CLI usa o caminho da opção.

Para rodar `python -m evals.rehearsal.run` manualmente, veja as [opções do ensaio do piloto](areas/avaliacao.md#ensaio-do-piloto).
Para gerar ou publicar o relatório com `python -m evals.mutations.run` ou `python -m evals.mutations.publish`, veja [Quebras nas linhas do PR](areas/avaliacao.md#quebras-nas-linhas-do-pr).

| Comando | O que faz | Detalhes |
| --- | --- | --- |
| `config` | Mostra, confere e altera o arquivo TOML. | [Abaixo](#config) |
| `run` | Executa os passos em laço. | [Laço contínuo](areas/laco-continuo.md) |
| `status --config ARQUIVO --database BANCO [--interval SEGUNDOS] [--json]` | Mostra o commit, os modelos, as contagens, as últimas batidas e o uso diário do router. A contagem de investigações inclui pendentes e em andamento. | [Estado do núcleo](areas/laco-continuo.md#estado-do-núcleo) |
| `ingest` | Executa um ciclo de ingestão. | [Ingestão e webhook](areas/ingestao-e-webhook.md) |
| `route` | Executa um ciclo de triagem pelo router. | [Triagem](areas/triagem.md) |
| `sync` | Captura planos, confere aprovações e arquiva threads de tarefas encerradas. | [Planos e aprovação](areas/planos-e-aprovacao.md) |
| `dispatch` | Executa um ciclo de despacho ao BB e envia os efeitos pendentes. | [Despacho](areas/despacho.md) |
| `triggers [--decision D]` | Lista os Triggers em JSON. `D` é `candidate`, `ignored` ou `router_pending`. | [Ingestão e webhook](areas/ingestao-e-webhook.md) |
| `tasks [--format json\|text]` | Lista as tarefas, só leitura. | [Despacho](areas/despacho.md#consulta-das-tarefas) |
| `effects TASK_ID` | Lista os efeitos de uma tarefa em JSON. | [Despacho](areas/despacho.md) |
| `plans` | Lista as revisões de plano mais recentes em JSON. | [Planos e aprovação](areas/planos-e-aprovacao.md) |
| `deliveries [--state S]` | Lista as entregas de webhook, só leitura. | [Ingestão e webhook](areas/ingestao-e-webhook.md#comando-deliveries) |
| `usage` | Lista tokens e custo estimado, só leitura. | [Custo e uso](areas/custo-e-uso.md#comando-usage) |
| `metrics --config ARQUIVO --database BANCO --since DATA [--until DATA] [--repository NOME]` | Resume tarefas, saúde e router por período em JSON, só leitura. Inclui médias de tokens do worker e da primeira revisão automática. `tasks.portrait` reúne as tarefas de candidatos do retrato e das investigações. `merge` conta avaliações, reprovações por condição, falhas de avaliação, merges aceitos e recusas. | [Medidas por período](areas/custo-e-uso.md#comando-metrics) |
| `portraits --config ARQUIVO --database BANCO [--repository NOME]` | Lista retratos e investigações dos repositórios configurados. Inclui o sinal de cada investigação. JSON, só leitura. | [Retrato](areas/retrato.md#consulta) |
| `portraits --database BANCO --id ID` | Mostra o detalhe do retrato ou da investigação, com o desfecho e o link da issue por candidato. JSON, só leitura. | [Retrato](areas/retrato.md#consulta) |
| `changes --config ARQUIVO --database BANCO [--repository NOME]` | Lista mudanças em teste, conferidas e descartadas em JSON. Só leitura. | [Retrato](areas/retrato.md#consulta) |
| `changes add --config ARQUIVO --database BANCO --key CHAVE --before VALOR --after VALOR --at INSTANTE [--repository NOME]` | Registra uma troca de configuração no instante informado. Retorna as mudanças criadas em JSON. | [Registro manual](#changes-add) |
| `changes discard --config ARQUIVO --database BANCO --id N [--id M ...]` | Descarta mudanças em teste. Retorna as mudanças descartadas em JSON. | [Descarte manual](#changes-discard) |
| `approve TASK_ID REVISION --approver LOGIN` | Aprova a revisão atual do plano de uma tarefa. | [Planos e aprovação](areas/planos-e-aprovacao.md#comando-approve) |
| `retry EFFECT_ID --requester LOGIN` | Libera nova tentativa de um efeito incerto. | [Abaixo](#retry) |
| `recover TASK_ID --requester LOGIN` | Retoma uma thread que falhou antes do primeiro turno. | [Abaixo](#recover) |
| `requeue NÚMERO --requester LOGIN` | Devolve à triagem eventos ignorados ou com decisão inválida. | [Triagem](areas/triagem.md#nova-triagem-com-requeue) |
| `router-error --config ARQUIVO --database BANCO --repository NOME --number N --expected AÇÃO [--note TEXTO] --requester LOGIN` | Marca a decisão mais recente do router. Repita `--expected` para aceitar mais de uma ação. | [Triagem](areas/triagem.md#marcar-um-erro-do-router) |
| `notes` | Lista as notas soltas em JSON, só leitura. | [Memória](areas/memoria.md) |
| `forget NOTE_ID --requester LOGIN` | Remove uma nota solta, com auditoria. | [Memória](areas/memoria.md) |
| `version` | Informa o commit em execução. | [Abaixo](#version) |

`approve`, `retry` e `recover` retornam JSON. Recusas retornam `ok: false`, mensagem clara e código 1.
Uma chamada de aprovação com resultado incerto retorna o registro com `approval_state: "uncertain"`; `sync` fará a conferência.

Para propostas `lesson` e `config`, use `/aprovar` como único texto visível do comentário na issue aberta. O núcleo exige um autor em `allowed_authors`.
O comando `portraits --id ID` mostra o desfecho. O comando `memoria subject SLUG` devolve as lições da parte depois da aplicação.

## Uso remoto pelo BB

Na máquina de origem, use o roteiro [superagent-remoto](../deploy/remoto/superagent-remoto) com Python 3.11 ou posterior.
Para chamar o roteiro pelo nome, coloque-o no `PATH`.
Cadastre a instalação em `~/.config/superagent/instalacoes.toml`.
Para usar outro arquivo, defina `SUPERAGENT_INSTALACOES` com o caminho desejado.

```toml
[piloto]
command = ["bb", "terminal", "run", "--machine", "vps-superagent", "--cwd", "/app", "--json", "--"]
python = "/app/.venv/bin/python"
config = "/data/config.toml"
database = "/data/state.sqlite3"
```

```sh
superagent-remoto piloto status --interval 60
```

O roteiro usa os caminhos do contêiner e repassa os argumentos ao CLI.
Ele imprime a saída do comando e devolve seu código de saída.
Quando o BB corta a saída, o roteiro avisa no erro padrão.

Os segredos do núcleo ficam fora do ambiente do terminal do BB no contêiner.
Use o atalho com `status`, `config`, `usage`, `portraits`, `changes`, `tasks`, `effects`, `plans`, `triggers`, `deliveries` e `version`, que dispensam esses segredos.

## config

No contêiner, use um dos subcomandos abaixo após `python -m superagent.cli`:

```sh
config show --config ARQUIVO
config check --config ARQUIVO
config set --config ARQUIVO CHAVE VALOR [CHAVE VALOR ...]
config unset --config ARQUIVO CHAVE
config authors add LOGIN --config ARQUIVO
config authors remove LOGIN --config ARQUIVO
config repositories add DONO/NOME --project ID --config ARQUIVO
config repositories remove DONO/NOME --config ARQUIVO
config guardrails set --config ARQUIVO DONO/NOME [CAMINHO ...]
config guardrails unset --config ARQUIVO DONO/NOME
config screen-paths set --config ARQUIVO DONO/NOME [CAMINHO ...]
config screen-paths unset --config ARQUIVO DONO/NOME
config merge-policy set --config ARQUIVO DONO/NOME report
config merge-policy set --config ARQUIVO DONO/NOME merge
config merge-policy unset --config ARQUIVO DONO/NOME
config evidence set --config ARQUIVO DONO/NOME true
config evidence set --config ARQUIVO DONO/NOME false
config evidence unset --config ARQUIVO DONO/NOME
config require-mention set --config ARQUIVO DONO/NOME true|false
config require-mention unset --config ARQUIVO DONO/NOME
```

`show` confere o arquivo e imprime suas chaves e valores em JSON. `check` retorna 0 se o arquivo for válido.
Se a configuração for inválida, o comando retorna 1 e indica as chaves a conferir.
`set` interpreta cada valor conforme o tipo da chave. `unset` remove uma chave opcional.
Por exemplo, `config set --config /data/config.toml bb.model novo-modelo` grava o modelo. O laço usa esse valor nos spawns a partir da releitura.

Para ligar a revisão automática, informe as duas chaves obrigatórias de `[review]` no mesmo comando:

```sh
config set --config /data/config.toml review.provider codex review.model meu-modelo
```

Se algum valor mudar, `set` imprime um objeto JSON com uma entrada por chave, cada uma com `antes` e `depois`.
Se todos os valores forem iguais aos atuais, `set` imprime apenas `Nada mudou.` na saída padrão, retorna 0 e dispensa a gravação.
Se faltar um valor ou uma chave se repetir, o comando retorna 1 e preserva o arquivo.
Se o comando recusar um par ou o TOML final, também retorna 1 e preserva o arquivo.
`unset`, `authors`, `repositories`, `guardrails`, `screen-paths`, `merge-policy`, `evidence` e `require-mention` imprimem `antes` e `depois` em JSON quando gravam uma alteração.
O CLI compara nomes de autores e repositórios sem diferenciar maiúsculas.
Acrescentar uma entrada existente ou remover uma ausente informa `Nada mudou.` e retorna 0.
O repositório principal não pode ser removido.
`config guardrails set` substitui a lista do repositório indicado. Sem caminhos, grava uma lista vazia.
`config guardrails unset` remove a lista do repositório indicado.
`config screen-paths set` substitui a lista de caminhos do front do repositório indicado. Sem caminhos, grava uma lista vazia.
Os caminhos seguem o formato de `guardrails`. `config screen-paths unset` remove a chave `screen_paths`.
`config merge-policy set` ativa o relatório das condições do merge para o repositório indicado.
O valor `merge` também habilita o squash merge pelo núcleo após a conferência das cinco condições no commit revisado antes do envio.
Se a conferência reprovar ou o GitHub recusar o merge, o núcleo reserva um comentário de recusa no PR da tarefa.
`config merge-policy unset` remove a chave `merge_policy` desse repositório.
`config evidence set` aceita apenas `true` ou `false` e grava o valor para o repositório indicado.
`config evidence unset` remove a chave.
Se o valor já estiver gravado ou a chave a remover estiver ausente, o comando imprime `Nada mudou.`
As duas operações de `config evidence` exigem um repositório configurado.
`config require-mention set` grava `true` ou `false` para o repositório indicado. `unset` remove a chave e restaura o padrão `false`.
Consulte as [chaves editáveis e as regras de gravação](configuracao.md#edição-pelo-cli).

## Seleção do repositório

`ingest`, `route`, `dispatch`, `usage`, `requeue` e `forget` aceitam `--repository NOME`.
Com vários repositórios configurados, a opção é obrigatória.
O nome deve corresponder a um repositório configurado, sem diferenciar maiúsculas.
Com um único repositório, omitir a opção seleciona esse repositório.
Para `metrics`, `changes add` e as listagens de `changes` e `portraits`, omitir `--repository` inclui todos os repositórios configurados.

```sh
uv run python -m superagent.cli requeue 5 --repository acme/outro --requester alice --config config.toml --database superagent.sqlite3
```

`run` percorre todos os repositórios. `tasks` mostra o repositório de cada tarefa em JSON e texto.
`retry` seleciona automaticamente a configuração do repositório do efeito, inclusive o projeto BB e o endereço GitHub.
`recover` seleciona a configuração do repositório da tarefa. Ambos exigem que o repositório esteja configurado.

## changes add

Use uma das [chaves observadas](configuracao.md#mudanças-observadas-na-releitura) em `--key`.
Informe os valores anterior e novo conforme o tipo da chave. Use `null` para indicar a ausência de um valor opcional.
Passe uma data e hora ISO 8601 em `--at`. O comando usa UTC se você omitir o fuso e recusa instantes futuros.
O comando registra a troca em todos os repositórios configurados, ou só no selecionado com `--repository`.
Se a chave, os valores e o instante já estiverem registrados para um repositório, o comando mantém o registro existente.
A saída contém apenas as mudanças criadas. Se todos os registros já existirem, retorna `[]`.

```sh
uv run python -m superagent.cli changes add --config config.toml --database superagent.sqlite3 \
  --key bb.model --before gpt-6.2-astra --after gpt-6.2-sol --at 2026-11-18T03:35:58Z
```

## changes discard

Informe um `--id` por mudança. Cada ID identifica uma linha no banco, inclusive em lotes com vários repositórios. O comando recusa `--repository`.
Se um ID estiver ausente do banco ou identificar uma mudança conferida ou descartada, o comando recusa o lote inteiro.
O comando preserva cada linha e só grava `discarded_at`. O JSON da resposta traz os registros descartados com o instante em UTC.

```sh
uv run python -m superagent.cli changes discard --config config.toml --database superagent.sqlite3 --id 13 --id 15
superagent-remoto piloto changes discard --id 13 --id 15
```

## retry

`retry EFFECT_ID --requester LOGIN` exige um login em `allowed_authors` e um efeito em `uncertain`.
Para `spawn`, o comando procura o recibo pelo título da thread, incluindo threads arquivadas:

- Uma correspondência: grava o recibo e `accepted`, sem reenvio.
- Múltiplas correspondências ou falha na consulta: recusa e mantém `uncertain`, com o motivo.
- Nenhuma correspondência: muda para `pending`, registrando solicitante e data. O próximo `dispatch` envia o efeito.

Para `tell`, `retry` confere a fila e o log antes de liberar o envio.
Um marcador encontrado grava `accepted`; sem marcador, grava `pending`, solicitante e data.
Se a consulta falhar, mantém `uncertain` e recusa a nova tentativa.

Para `comment`, `push`, `pr`, `issue`, `close_issue` e `merge`, `retry` também confere o recibo antes de liberar o envio.
Para `issue`, a consulta procura o marcador do efeito nas issues abertas e fechadas que a conta do agente criou.
Se o núcleo já observou a issue e a consulta perdeu o marcador, o efeito fica em `uncertain`.
Para `close_issue`, a consulta confirma se a issue já está fechada.
Para `merge`, a consulta confirma se o PR já foi mesclado com a ponta igual ao commit revisado.
Um recibo encontrado grava `accepted`. Sem recibo, grava `pending`, solicitante e data.
Uma falha na consulta mantém `uncertain`. O comando respeita o prazo de limite da API.

## recover

Para recuperar uma falha de provisionamento, corrija a causa e execute:

```sh
.venv/bin/python -m superagent.cli recover TASK_ID --requester alice --config config.toml --database superagent.sqlite3
```

O solicitante precisa estar em `allowed_authors`.
O comando exige tarefa aberta com thread em `error`, sem evento `turn/started` no log.
Tarefa inexistente, encerrada, sem thread ou com turno iniciado é recusada, sem criar efeito.
Outra recuperação ainda não aceita também impede o comando.
O comando grava um efeito `tell` pendente com o pedido original completo e o marcador do efeito novo.
Ele reconstrói o mesmo pedido que o spawn enviaria agora, usando a máquina e a política de aprovação da tarefa.
O próximo `dispatch` envia pela fila do BB; `recover` não envia mensagens.
Em `before_code`, o envio usa `--plan`; em `at_pr`, não usa plano.
A mensagem refaz o provisionamento. O BB não reenvia o pedido original do spawn.
O efeito usa os estados, recibos por marcador, reconciliação e `retry` existentes de `tell`.
Se a thread falhar novamente antes do primeiro turno, `sync` relata a falha e outra recuperação pode ser solicitada.
O comando retorna JSON e usa os mesmos códigos de saída de `retry`.

## Avaliação de mensagens soltas

O executor avalia decisões sem executá-las. Chamadas reais ao modelo geram custo e não integram o pytest nem o CI.

```sh
uv run --frozen --all-groups python -m evals.conversa.run \
  --cases evals/conversa/examples.jsonl --model anthropic:claude-haiku-5-5 \
  --repetitions 3 --recent 5 --output eval-results/conversa-1
```

Forneça a credencial do provedor pelo ambiente e use um diretório de saída novo.
`--recent` mantém de 0 a 20 trocas recentes, com padrão 20.
O comando grava `results.jsonl` e `summary.json`; veja o [formato dos casos e das medidas](areas/avaliacao.md#avaliação-da-decisão-de-mensagens).

## version

O comando `version` informa o commit fornecido pela variável de ambiente `SUPERAGENT_COMMIT`:

```sh
SUPERAGENT_COMMIT=abc123 .venv/bin/python -m superagent.cli version
```

A saída contém uma única linha JSON: `{"commit": "abc123"}`.
Sem a variável, ou com ela vazia, a saída é `{"commit": null}`.
O comando não exige `--config` nem `--database`, não abre banco e não faz chamadas de rede.
Ele lê somente a variável; não consulta o git. O ambiente de execução deve fornecer o valor do commit implantado.

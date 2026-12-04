# Operação

Este guia é para quem instala e mantém o núcleo em execução.
As chaves e as variáveis estão em [configuração](configuracao.md). Os comandos estão em [comandos](comandos.md).

## Primeira execução

Requisitos: Python 3.12 e `uv`. O despacho exige o CLI `bb` 0.50.1 no `PATH`.

Sem o receptor de webhook, a primeira execução grava a referência inicial e o cursor em UTC, sem consultar o GitHub ou criar Triggers.
Com o receptor, a primeira execução grava a referência inicial e continua o ciclo, que já exige o token.
As execuções seguintes exigem o token e consultam desde o cursor menos 60 segundos.
O cursor recebe o instante de início do ciclo, após a obtenção da trava inicial do banco.
Se outro ciclo já gravou um cursor mais recente, o núcleo mantém esse cursor.

## Manter em execução

- O comando `run` repete os passos com um intervalo: veja [laço contínuo](areas/laco-continuo.md).
- Para receber eventos do GitHub sem esperar o intervalo, ligue o receptor: veja [ingestão e webhook](areas/ingestao-e-webhook.md#recebimento-por-webhook).
- Para rodar em contêiner, use a imagem `app`: veja [imagens e testes](areas/imagens-e-testes.md#imagens).
- A implantação na VPS, com o daemon de máquina do BB no mesmo contêiner, está em [deploy/vps/README.md](../deploy/vps/README.md).
- O comando `version` informa o commit em execução: veja [comandos](comandos.md#version).
- Quando a versão do BB mudar, execute manualmente o [ensaio dos contratos do BB](areas/avaliacao.md#ensaio-dos-contratos-do-bb) em um projeto de ensaio.

## Conferir a saúde

Use `status --config ARQUIVO --database BANCO` para conferir o commit, as contagens, as últimas batidas do laço e suas falhas.
Passe o mesmo `--interval` de `run` para destacar as batidas atrasadas. Veja [estado do núcleo](areas/laco-continuo.md#estado-do-núcleo).

## Mudar a configuração

Use `config show` para consultar o TOML em JSON e `config check` para validar o arquivo.
Use `config set` para mudar valores e `config repositories add` para cadastrar outro repositório. Veja os [exemplos de `config`](comandos.md#config).
Para rodar esses comandos pelo terminal do BB, use [`deploy/remoto/superagent-remoto`](../deploy/remoto/superagent-remoto).
O atalho usa os caminhos da instalação cadastrada. Por exemplo, `superagent-remoto piloto config check`. Veja [uso remoto pelo BB](comandos.md#uso-remoto-pelo-bb).

## Receber avisos do BB

Quando o núcleo tiver a entrada `/bb` ativa, o plugin pode avisá-lo entre ciclos sobre turnos encerrados, falhas e cartões pendentes. Veja [instalação e configuração do plugin](../bb-plugin/README.md).

## Acrescentar um repositório

Um núcleo atende vários repositórios, cada um com o seu projeto do BB ([configuração](configuracao.md#repositórios)).

1. Dê à conta do agente acesso de escrita ao repositório. Confira que o token de `SUPERAGENT_GITHUB_TOKEN` lê e escreve nesse repositório.
2. Na máquina dos workers, faça um clone próprio do repositório, com credencial git válida para buscar a base remota e para enviar a branch da entrega.
3. Crie um projeto do BB para esse clone e defina nele as variáveis de commit do worker ([ambiente do BB](configuracao.md#ambiente-do-bb-para-os-workers)).
4. Acrescente `[repositories."dono/nome"]`, com o `project`, ao TOML e salve o arquivo. O `run` relê a configuração no próximo ciclo.
   Procure no log a linha com `"step": "config"` e `"result": "Configuração relida."`.
   Se o arquivo for inválido, o núcleo registra o erro e mantém a configuração anterior.
5. No modo webhook, crie o webhook do repositório com o mesmo endereço, os mesmos tipos de evento e o mesmo `SUPERAGENT_WEBHOOK_SECRET`.

O repositório novo começa na própria referência inicial: issues e comentários anteriores a ela não viram tarefa.

## Cópias do banco

O laço faz cópias agendadas do banco com `--backup-dir`. A restauração é manual: veja [banco e cópias](areas/banco-e-copias.md#cópias-agendadas).

## Quando uma tarefa para

O [vigia](areas/vigia.md) comenta na issue de origem quando uma tarefa precisa de uma pessoa. O comando `tasks --format text` mostra o estado de cada tarefa.

| Situação | Ação |
| --- | --- |
| Efeito em `uncertain` | Confira o resultado e execute [`retry`](comandos.md#retry). |
| Thread em erro | Veja [como retomar a thread](#retomar-uma-thread-em-erro). |
| Comando pendente de aprovação na thread | Aprove ou negue no BB. |
| Plano sem aprovação | Comente `/aprovar` na conversa ou execute [`approve`](areas/planos-e-aprovacao.md#comando-approve). |
| Evento ignorado ou com decisão inválida do router | Execute [`requeue`](areas/triagem.md#nova-triagem-com-requeue). |
| Entrega de webhook com falha | Consulte [`deliveries --state failed`](areas/ingestao-e-webhook.md#comando-deliveries). |

O núcleo não repete escritas incertas sozinho.
O núcleo só faz o merge do PR com `merge_policy = "merge"` no repositório e as cinco condições atendidas no commit revisado.

### Retomar uma thread em erro

Confira a causa no aviso do vigia e corrija o problema. Se a thread já iniciou um turno, envie uma mensagem à mesma thread no BB para continuar.
Se nenhum turno começou, execute [`recover`](comandos.md#recover). Veja [textos dos avisos](areas/vigia.md#textos-dos-avisos).

## Issues que o agente abre

- **Máquina fora do ar.** Restabeleça a conexão da máquina dos workers com o BB.
- **Servidor do BB sem resposta.** Confira o último erro na issue e restabeleça o acesso do núcleo ao servidor.
- **Plugin de avisos do BB sem sinal.** Confira se o plugin está ligado, se o endereço e o segredo estão corretos e se a rota `/bb` está acessível.

O núcleo fecha esses avisos quando detecta o retorno. Veja os prazos no [guia do vigia](areas/vigia.md).

O agente também publica relatos para consulta, propostas para revisar no PR e propostas de lição ou configuração para aprovar na issue.
Veja [como tratar cada uma](uso.md#relatos-e-propostas-do-agente).

## Limites

- A aplicação usa `api.github.com`, inclusive para repositórios privados. GitHub Enterprise não é suportado.
- A API não oferece snapshot transacional da paginação. Alterações durante a consulta podem mover itens entre páginas.
- A sobreposição de 60 segundos permite reler eventos entre ciclos. Ela não recupera versões intermediárias nunca observadas.
- A referência inicial considera `created_at`, inclusive quando um evento antigo recebe edição recente.
- Não há reabertura de tarefa nem leitura de commit statuses legados.
- O CLI não oferece chave de idempotência para spawn ou tell. Um efeito incerto pode exigir inspeção, caso seu recibo não apareça.
- Mantenha o repositório e o projeto configurados durante a vida dos efeitos; a conferência de recibos consulta esse projeto.

Referências: [issues](https://docs.github.com/en/rest/issues/issues#list-repository-issues),
[comentários](https://docs.github.com/en/rest/issues/comments#list-issue-comments-for-a-repository) e
[limites da API](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#handle-rate-limit-errors-appropriately).

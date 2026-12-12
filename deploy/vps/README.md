# Implantação na VPS

Esta pasta registra a implantação do daemon de máquina do BB e do núcleo do Superagent no mesmo contêiner.

- `compose.yml` define a construção da imagem `app`, o serviço, os scripts e os volumes.
- `start.sh` faz o pareamento inicial, inicia o daemon, aguarda sua resposta e inicia o núcleo quando `SUPERAGENT_RUN` habilita a execução.
- `bb-shim.sh` fornece o atalho `bb` usado pelo núcleo.
- `render.py` gera a composição em texto único, com os scripts embutidos.

## Texto da implantação

O texto implantado deve ser a saída deste comando, executado no checkout do commit que será implantado:

```sh
python deploy/vps/render.py <sha>
```

Substitua `<sha>` pelo identificador completo do commit, com 40 caracteres hexadecimais.
O script fixa esse commit no contexto de construção e em `SUPERAGENT_COMMIT`.
Ele embute os dois scripts e duplica seus dólares para preservar o conteúdo durante a interpolação do Compose.
As demais referências `${...}` continuam disponíveis para o ambiente de implantação.
Use essa saída no Dokploy; os arquivos desta pasta são a fonte do texto implantado.

## Variáveis de ambiente

O contêiner espera estas variáveis:

- `BB_DATA_DIR`
- `BB_REMOTE_URL`
- `BB_BOOTSTRAP_B64`
- `SUPERAGENT_RUN`
- `SUPERAGENT_COMMIT`
- `SUPERAGENT_GITHUB_TOKEN`: token da conta do agente, usado pelo núcleo para ler e escrever nos repositórios atendidos.
- `SUPERAGENT_LINEAR_API_KEY`: chave de leitura do Linear, com padrão vazio; habilita cards citados em mensagens da página.
- `ANTHROPIC_API_KEY`
- `SUPERAGENT_WEBHOOK_SECRET`
- `SUPERAGENT_BB_SECRET`: segredo opcional para aceitar avisos assinados do BB, com padrão vazio.
- `SUPERAGENT_MEMORY_READ_TOKEN`: token de leitura da API de memória, com padrão vazio.
- `SUPERAGENT_OAUTH_CLIENT_ID`: identificador do OAuth App do GitHub para a entrada de pessoas, com padrão vazio.
- `SUPERAGENT_OAUTH_CLIENT_SECRET`: segredo do OAuth App do GitHub para a entrada de pessoas, com padrão vazio.

O texto gerado fornece o commit implantado em `SUPERAGENT_COMMIT`, usado pelo comando `version`.
No Compose original, essa variável mantém a referência ao ambiente, com padrão vazio.
Se a variável estiver ausente ou vazia no contêiner, o comando informa `null` para o commit.

O ambiente de implantação também aceita `BB_APP_VERSION` como argumento de construção, com padrão `0.50.1`.
Esse valor define a versão do pacote `bb-app` instalada na imagem.

A construção usa o segredo `GIT_AUTH_TOKEN`, fornecido pela variável `SUPERAGENT_BUILD_TOKEN`, com acesso de leitura ao repositório `superagent-core`.
`SUPERAGENT_BUILD_TOKEN` fica somente no ambiente de implantação e não entra no ambiente do contêiner.
`SUPERAGENT_GITHUB_TOKEN` permanece no contêiner e não é usado na construção; esse token não precisa de acesso ao `superagent-core`.
Forneça as credenciais pelo ambiente de implantação; não grave seus valores no repositório.

## Persistência, webhook e memória

- `bb_maquina` monta `/var/lib/superagent/bb` e preserva os dados e a autenticação da máquina do BB.
- `nucleo_dados` monta `/data` e preserva `config.toml` e `state.sqlite3`, usados pelo núcleo.
- `nucleo_copias` monta `/backups` e preserva as cópias SQLite produzidas por `run --backup-dir /backups`.
  O intervalo padrão é 86400 segundos, com retenção das sete cópias mais novas.
  Antes de uma migração na partida, o núcleo também tenta copiar o banco, mesmo com cópia recente.

Para restaurar, pare o núcleo, copie o arquivo escolhido de `/backups` sobre `/data/state.sqlite3` e inicie o núcleo.

O núcleo recebe o webhook por `POST /github`, na porta `38990` do contêiner.
A API de memória usa `/memory` na mesma porta.
O Compose não publica essa porta no host.
O ambiente de implantação deve expor `/github`, `/bb`, `/memory`, `/app`, `/auth` e `/api` na mesma porta.
O endereço público deve usar HTTPS, pois os cookies da entrada de pessoas têm o atributo `Secure`.

## Primeira partida e atalho bb

Se `auth.json` ainda não existir em `BB_DATA_DIR`, o script usa `BB_BOOTSTRAP_B64` para parear a máquina com o BB.
Sem essa credencial, o contêiner aguarda. O volume preserva o pareamento nas próximas partidas.
Depois do pareamento, o script remove `BB_BOOTSTRAP_B64` do ambiente e inicia o daemon sem os segredos do núcleo.
Isso inclui `SUPERAGENT_BB_SECRET`, `SUPERAGENT_MEMORY_READ_TOKEN`, `SUPERAGENT_OAUTH_CLIENT_SECRET` e `SUPERAGENT_LINEAR_API_KEY`.
Esses segredos permanecem disponíveis para o núcleo.

O núcleo chama `bb`, mas uma máquina remota precisa do CLI de máquina e da porta local de autenticação do daemon.
Essa porta muda a cada partida. O atalho procura uma porta que responda, guarda seu número em `/run/bb-proxy-port` e encaminha os argumentos.

## Consultas de outra máquina

Na máquina de origem, use [superagent-remoto](../remoto/superagent-remoto) com Python 3.11 ou posterior.
Para chamar o roteiro pelo nome, coloque-o no `PATH`.
No arquivo local `~/.config/superagent/instalacoes.toml`, cadastre a VPS com o nome da máquina no BB e os caminhos no contêiner.
Use `SUPERAGENT_INSTALACOES` para selecionar outro arquivo.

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

Os segredos do núcleo ficam fora do ambiente do terminal do BB no contêiner.
Use o atalho com `status`, `config`, `usage`, `tasks`, `effects`, `plans`, `triggers`, `deliveries` e `version`, que dispensam esses segredos.
Consulte a [referência dos comandos](../../docs/comandos.md#uso-remoto-pelo-bb).

## Atualização do servidor BB

Para ativar o [aviso de desconexão da VPS](../../docs/areas/vigia.md#máquina-do-núcleo-desconectada), defina `watchdog.core_machine` com o nome da máquina no BB, por exemplo, `vps-superagent`.
Se a desconexão ultrapassar `watchdog.core_machine_offline_minutes` (padrão de 30 minutos), o núcleo abre uma issue com as versões disponíveis e a orientação de correção.
Quando a VPS voltar, o núcleo comenta o horário e fecha a issue.

Depois de atualizar o servidor BB, confira se a máquina da VPS continua conectada.
Se ela perder a conexão, defina `BB_APP_VERSION` no ambiente de implantação com a versão do servidor e reimplante.

## Testes

Os testes ficam em `tests/test_vps_deploy.py` e integram a suíte normal no checkout, no CI e na imagem `tests`.
Eles verificam a sintaxe dos scripts, as referências do Compose, o volume de cópias, o parâmetro de backup e os segredos.
Também verificam a renderização, a rejeição de SHA inválido, a versão do BB e a remoção dos segredos de memória e OAuth do daemon.
Os testes não iniciam a implantação.

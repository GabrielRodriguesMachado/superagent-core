# Imagens e testes

## Para que serve

Esta área descreve como o repositório é testado, no CI e na máquina de quem altera, e as imagens Docker que ele constrói.

## Como funciona hoje

### CI

O CI executa a suíte e o Ruff em jobs separados com Python 3.12.
O passo `Run tests` cria uma pasta exclusiva em `/dev/shm` a cada execução e exporta seu caminho como `TMPDIR`.
Os temporários do pytest ficam em memória, fora do `/tmp` compartilhado da máquina.
Um `trap` remove essa pasta ao encerrar o passo, que é o último do job, inclusive quando os testes falham.
O executor precisa permitir escrita e execução em `/dev/shm`, pois a suíte executa arquivos temporários.
Nesse passo, `PYTEST_XDIST_AUTO_NUM_WORKERS=8` define oito processos para o pytest.
O workflow `.github/workflows/ci.yml` roda somente em pull requests.
Os jobs `pytest` e `ruff` usam a variável do repositório `CI_RUNNER` para escolher o executor.
Sem a variável, ou com ela vazia, ambos usam `ubuntu-latest`.
Defina `CI_RUNNER` como `superagent-ci` para usar a etiqueta do executor próprio.
Apagar a variável devolve o CI às máquinas do GitHub, sem alterar o workflow.
A ação oficial `astral-sh/setup-uv` instala uv 0.12.19, que fornece Python 3.12 sem depender do Python do sistema.
O workflow `.github/workflows/docker.yml` roda somente em pull requests que alteram `Dockerfile`, `pyproject.toml`, `uv.lock`, `.dockerignore`, `tests/container_tests.txt` ou o próprio workflow.
Esse workflow continua em `ubuntu-latest`, independentemente de `CI_RUNNER`.
Ele constrói `app-core`, `app` e `tests` e verifica `--help` nas duas imagens de aplicação.
Na imagem `tests`, o primeiro passo coleta a suíte inteira sem executá-la. O segundo executa somente os testes de `tests/container_tests.txt`.
Esses testes rodam sem rede, com `/tmp` em memória e permissão de execução (`--tmpfs /tmp:exec`).
`tests/container_tests.txt` lista, um por linha, os testes que rodam no check `docker`. Cada teste da lista representa uma dependência da imagem: um arquivo ou pasta copiado, um programa instalado nela ou o pacote rodando como processo. A lista não inclui todo teste que usa essas dependências. `tests/test_repository_rules.py` falha se a lista tiver linha que não seja um arquivo `tests/test_*.py` existente ou linha repetida.
O workflow não publica imagens e não integra os checks obrigatórios da `main`, pois não roda em todos os pull requests.

### Comandos locais

```sh
uv run --frozen --all-groups python -m pytest -q
uv run --frozen --all-groups ruff check .
uv run --frozen --all-groups ruff format .
docker build --target tests -t superagent-core-tests .
docker run --rm --network none --tmpfs /tmp:exec superagent-core-tests
docker build --target app -t superagent-core-app .
docker build --target app-core -t superagent-core-app-core .
docker run --rm -e BB_SERVER_URL -v "$PWD:/data" superagent-core-app \
  dispatch --config /data/config.toml --database /data/superagent.sqlite3
```

O alvo padrão `tests` e o CI instalam todos os grupos e executam a suíte completa com Python 3.12 e o lock de dependências.
A suíte roda em paralelo por padrão no CI, no comando acima e na imagem `tests`.
A opção `addopts = "-n auto"` em `pyproject.toml` centraliza essa configuração.
Sem `PYTEST_XDIST_AUTO_NUM_WORKERS`, `-n auto` usa até quatro processos, conforme o número de núcleos detectados.
Se a variável estiver definida, `-n auto` usa o valor dela. Se o comando informar `-n N`, o pytest usa `N`.
Para depurar em série, execute `uv run --frozen --all-groups python -m pytest -q -n 0`.

Por padrão, a fixture `fake_bb` responde às chamadas ao BB dentro do processo do teste.
A fixture também instala o executável simulado `bb` no `PATH`.

Use `@pytest.mark.fake_bb_subprocess` quando um teste precisar que a chamada ao BB inicie um processo, como nos testes de prazo esgotado.
Defina `FAKE_BB_SUBPROCESS=1` para usar o executável em toda a suíte.

Os testes que iniciam o núcleo como processo filho usam o executável do `PATH`, incluindo os testes de recuperação com `kill_parent`.
Os testes de paridade também chamam o executável diretamente.
Os dois modos usam os mesmos formatos para o estado e para o registro de chamadas.

### Quem roda cada check

O worker roda antes do commit o linter, a formatação, os ciclos de imports, a verificação de tipos e os testes da área alterada.
Os testes da área alterada são os arquivos de teste que o diff cria ou altera, os que exercitam os módulos alterados, e sempre `tests/test_repository_rules.py` e `tests/test_docs.py`.
O CI roda a suíte inteira em todo pull request, sobre o commit entregue. O job `ruff` roda o linter, a formatação, os ciclos de imports e a verificação de tipos.
O merge exige o check `pytest` verde no commit.

O check `pytest-subprocess` roda a suíte inteira com `FAKE_BB_SUBPROCESS=1`, no mesmo executor do job `pytest`.
Ele roda quando um pull request altera `tests/fake_bb.py`, `tests/conftest.py`, `tests/test_fake_bb_parity.py`, `tests/test_fake_bb_fixture.py`, `superagent/adapters/_bb.py` ou `.github/workflows/pytest-subprocess.yml`.
A proteção da `main` dispensa esse check porque ele só roda em pull requests que alteram pelo menos um desses arquivos.

### Regras da suíte

O basedpyright usa o modo estrito em todo o pacote `superagent`.
Um pacote novo entra no modo estrito sem mudar a configuração.

O Ruff usa `TID251` para impedir imports de `httpx` e `subprocess` em `superagent/` fora de `superagent/adapters/`.
O pytest verifica a lista de isenções e aponta imports de fixtures entre módulos de teste.
Se mais de um módulo usar uma fixture, defina a fixture em `tests/conftest.py`.

O pytest conta tokens de comentário nos arquivos `.py` de `superagent/`, `tests/` e `evals/`.
A contagem exclui `# noqa` com códigos, `#!` no início da primeira linha, strings e docstrings.
Os tetos por arquivo ficam em `tests/comment_limits.json`. A lista está vazia (`{}`) e o limite da soma é zero: qualquer comentário contado nesses arquivos faz o check falhar.

O pytest conta nomes criados com menos de três caracteres nos arquivos `.py` de `superagent/`, `tests/` e `evals/`.
O check conta variáveis, parâmetros, nomes de `except ... as`, apelidos de import e nomes de funções e classes.
O check exclui atribuições a atributos, nomes compostos só de `_` e as siglas `db`, `pr`, `id`, `bb`, `ci`, `i` e `st`.
O teto é zero em `superagent/` e em arquivos sem entrada em `tests/short_name_limits.json`.
O JSON guarda os tetos de `tests/` e `evals/`. A lista está vazia (`{}`) e o limite da soma é zero: qualquer nome curto nesses arquivos faz o check falhar.
Quando a contagem de um arquivo cair, reduza seu teto. Se a contagem chegar a zero, remova a entrada.

Cada teste deve ser independente, com pasta, banco, porta e variáveis de ambiente próprios, sem depender da ordem de execução.
Um teste que falha só de vez em quando é um defeito e deve ser corrigido assim que aparecer.
Não é aceito repetir a execução até passar, marcar o teste para ser ignorado nem aumentar o tempo de espera sem identificar a causa.
Quem encontrar a falha deve registrar o teste, a mensagem e a causa na correção.

A suíte usa `httpx.MockTransport`; uma fixture impede transporte HTTP real.
O executável `bb` simulado entra no `PATH`, registra argumentos e entrada padrão, e recebe subprocessos reais.
Os testes de queda encerram o despacho após criar a thread ou entregar a mensagem simulada e verificam a recuperação do recibo.

### Cenários

Um cenário executa o núcleo com o GitHub e o BB simulados e compara a conversa com um arquivo Markdown em `tests/scenarios/expected/`.

- `issue-ate-o-merge` acompanha a tarefa da abertura da issue até o merge pelo núcleo.
- `revisao-automatica-com-achado` mostra o achado enviado ao worker, a correção em outro commit e o merge após a segunda revisão.
- `merge-com-arquivo-protegido` mostra o núcleo informar que o merge fica com uma pessoa e encerrar a tarefa após o merge no GitHub.

Quando uma mudança intencional alterar a conversa esperada, regenere a referência e revise o diff no mesmo PR.

```sh
SUPERAGENT_UPDATE_SCENARIOS=1 uv run --frozen --all-groups python -m pytest -q tests/scenarios/test_scenarios.py
```

O CI lê as referências sem regravá-las.

### Imagens

O alvo `app` contém Python 3.12, Node 22.19.0 e `bb-app@0.50.1`.
Ele mantém as dependências do grupo `router` e suporta todas as políticas.
O alvo `app-core` contém os mesmos executáveis, mas não instala o grupo `router`; use as políticas `explicit`, `candidate` ou `ignore`.
O alvo `runtime` inclui `gh` 2.101.0 para anexar capturas a comentários. A construção confere o SHA-256 do arquivo oficial.
Nos dois alvos, `uv` e `npm` ficam nos estágios de construção; as imagens finais recebem os artefatos instalados, sem essas ferramentas.
O alvo `tests` mantém o `uv` e todos os grupos de dependências.
`BB_DATA_DIR` aponta para `/var/lib/superagent/bb`; `BB_SERVER_URL` deve ser fornecido na execução.
O banco deve ficar em um volume persistente. `ingest`, `sync` e `dispatch` executam somente um ciclo.
Para manter o laço ativo e reiniciar após uma falha inesperada:

```sh
docker run -d --name superagent-core --restart unless-stopped \
  -e BB_SERVER_URL -e SUPERAGENT_GITHUB_TOKEN -v "$PWD:/data" superagent-core-app \
  run --config /data/config.toml --database /data/superagent.sqlite3 --interval 60
```

Configure o prazo de parada do ambiente para permitir que o passo em andamento termine.

## Configuração

A variável do repositório `CI_RUNNER` escolhe o executor dos jobs `pytest` e `ruff`.
A implantação da VPS, com o daemon de máquina do BB e o núcleo no mesmo contêiner, está em [deploy/vps/](../../deploy/vps/). As regras para agentes estão em [AGENTS.md](../../AGENTS.md).
Nessa implantação, `SUPERAGENT_BUILD_TOKEN` fornece o segredo `GIT_AUTH_TOKEN` para baixar o código do `superagent-core` durante a construção.
O token de construção não entra no ambiente do contêiner; `SUPERAGENT_GITHUB_TOKEN` permanece disponível somente para a execução do núcleo.

## Falhas e limites

- O workflow `docker.yml` não integra os checks obrigatórios da `main`.
- O alvo `app-core` não suporta a política `router`.
- Uma exceção inesperada encerra o laço; o ambiente deve reiniciar o contêiner.

## Onde está no código

- `.github/workflows/ci.yml` e `.github/workflows/docker.yml`: workflows.
- `Dockerfile`: alvos `app-core`, `app` e `tests`.
- `pyproject.toml`: opções da suíte e do Ruff.
- `tests/container_tests.txt`: lista de testes do check `docker`.
- `tests/conftest.py`, `tests/fake_bb.py` e `tests/fake_github.py`: fixtures e simuladores.

# superagent-core

O Superagent recebe pedidos em issues do GitHub e entrega pull requests feitos por agentes de código.
O `superagent-core` é o núcleo desse fluxo: ele decide o que vira tarefa, dispara os agentes no BB,
publica o resultado e acompanha o PR até o merge, que é sempre decisão de uma pessoa.

O núcleo valida e executa cada decisão em código. Os modelos só fazem triagem, resumo, revisão e memória.

## Como uma issue vira um PR

```mermaid
flowchart LR
  I[Issue ou comentário] --> N[Núcleo]
  N -->|triagem| R[Router]
  R -->|inicia a tarefa| N
  N -->|dispara| W[Worker no BB]
  W -->|plano| P[Aprovação com /aprovar]
  P --> W
  W -->|commit| N
  N -->|push e PR| G[GitHub]
  G -->|CI e revisão automática| N
  G --> M[Merge por uma pessoa]
```

1. Uma pessoa autorizada abre uma issue ou comenta.
2. O núcleo registra o evento e decide se ele pede trabalho. Com a política `router`, um modelo faz essa triagem.
3. O núcleo dispara um worker no BB. Com `approval = "before_code"`, o worker apresenta um plano,
   e uma pessoa aprova com um comentário `/aprovar`.
4. O worker implementa e faz commit. O núcleo publica a branch, abre o PR e comenta o que foi feito.
5. O núcleo acompanha o CI e pode pedir uma revisão automática do PR.
6. Uma pessoa revisa e faz o merge, e a tarefa encerra. Com a memória ligada (seção `[notes]` e API da memória), um agente atualiza a memória do repositório a cada grupo de tarefas mescladas.

## Primeiro uso

Requisitos: Python 3.12, `uv` e o CLI `bb` no `PATH`.

```sh
uv sync --frozen
cp config.example.toml config.toml
uv run python -m superagent.cli run --config config.toml --database superagent.sqlite3 --interval 60
```

Antes de rodar, ajuste o `config.toml`: o repositório, a conta do agente, os autores permitidos,
o modo de aprovação, a política do GitHub, o projeto e a máquina do BB.
Defina no ambiente a variável `SUPERAGENT_GITHUB_TOKEN`, com o token da conta do agente.
As chaves e as variáveis de ambiente estão em [docs/configuracao.md](docs/configuracao.md).

O comando `run` executa o ciclo completo (ler eventos, triar, sincronizar e despachar) e espera 60 segundos entre um ciclo e o seguinte.

Para instalar em um servidor, veja [deploy/vps/README.md](deploy/vps/README.md).

## Documentação

| Onde | O que tem |
| --- | --- |
| [docs/uso.md](docs/uso.md) | Como pedir trabalho pelo GitHub: pedido, plano, entrega, revisão e merge. |
| [docs/operacao.md](docs/operacao.md) | Instalar, manter em execução e agir quando uma tarefa para. |
| [docs/configuracao.md](docs/configuracao.md) | Chaves do TOML e variáveis de ambiente. |
| [docs/comandos.md](docs/comandos.md) | Os comandos do CLI. |
| [docs/arquitetura.md](docs/arquitetura.md) | Princípios, componentes, ciclo e mapa dos módulos. |
| [docs/areas/](docs/areas/) | Um arquivo por área do sistema, com o comportamento de hoje. |
| [deploy/vps/README.md](deploy/vps/README.md) | Implantação na VPS. |
| [AGENTS.md](AGENTS.md) | Regras para agentes que alteram este repositório. |
| [CLAUDE.md](CLAUDE.md) | Faz o Claude Code ler o `AGENTS.md`. |
| [evals/](evals/) | Avaliações da triagem e da busca de tarefas relacionadas. |

A documentação descreve o estado atual. O histórico das mudanças está nos pull requests.

## Desenvolvimento

```sh
uv sync --frozen --all-groups
uv run --frozen --all-groups python -m pytest -q
uv run --frozen --all-groups ruff check .
uv run --frozen --all-groups ruff format --check .
```

Os três comandos têm de passar antes de um commit. Mudança de comportamento atualiza o arquivo da área em `docs/areas/`.

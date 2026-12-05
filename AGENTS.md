# Regras deste repositório para agentes

Estas regras completam as instruções gerais do ambiente. Elas valem só para o `superagent-core`.

## O pedido é o contrato

- Implemente só o que a issue pede. Uma melhoria fora do pedido vira sugestão no resumo, e não código.
- Se uma restrição da issue impedir um requisito da própria issue, pare e pergunte na issue. Não contorne a restrição.
- O merge é decisão humana. O Superagent publica a entrega e abre o pull request.

## Menor implementação

- Antes do commit, confira cada função, parâmetro, campo e ramo que o diff acrescenta. Cada um precisa de um chamador no código de produção ou de um item da issue que o exija. Sem um dos dois, remova.
- Não renomeie nem mude o formato de um dado já gravado (coluna, chave de JSON, payload de efeito) sem a issue pedir.
- Para cada campo lido de uma resposta externa (GitHub, BB, Linear), trate o valor ausente e o valor nulo. Um dado opcional nunca impede o fluxo principal; na dúvida, siga a política de falhas que já existe.
- Quando a issue descreve uma regra geral, implemente a regra geral. Se precisar restringir a um caso, pare e pergunte na issue.
- Não escreva comentários com `#` em código ou testes. Use um nome claro, um tipo, um teste ou um check. A exceção é `# noqa: CÓDIGO - motivo`.

## Limites por função

- Mantenha funções novas ou alteradas dentro dos limites de complexidade 15, 50 instruções e 7 parâmetros posicionais. O Ruff aplica esses limites fora de `tests/**`.
- Só acrescente `# noqa` para `C901`, `PLR0917` ou `PLR0915` se a issue pedir.
- Ao dividir uma função marcada, remova o `# noqa` dos limites dessa função.

## Comandos

- Dependências: `uv sync --frozen --all-groups`.
- Testes: `uv run --frozen --all-groups python -m pytest -q`. Para rodar só alguns arquivos, use `uv run --frozen --all-groups python -m pytest -q CAMINHOS`. Sem `PYTEST_XDIST_AUTO_NUM_WORKERS`, `-n auto` usa até quatro processos, conforme o número de núcleos detectados.
- Linter: `uv run --frozen --all-groups ruff check .`.
- Formatação: `uv run --frozen --all-groups ruff format --check .`.
- Ciclos de imports: `uv run --frozen --all-groups lint-imports`.
- Verificação de tipos: `uv run --frozen --all-groups basedpyright`.
- Antes do commit, têm de passar o linter, a formatação, os ciclos de imports, a verificação de tipos e os testes da área alterada.
  - Os testes da área alterada são estes:
    - os arquivos de teste que o diff cria ou altera;
    - os arquivos de teste que exercitam os módulos alterados;
    - sempre `tests/test_repository_rules.py` e `tests/test_docs.py`.
- Não rode a suíte inteira antes do commit. O CI roda a suíte inteira no commit entregue. O merge exige esse check verde.
- No relato final, liste os arquivos de teste que você rodou.
- Se a issue pedir a suíte inteira antes do commit, rode a suíte inteira.
- Front (Node 24, na pasta `web/`): `npm ci`, `npm run typecheck`, `npm test` e `npm run build`.
- Se alterar o front, os checks de tipos, testes e construção também têm de passar antes do commit.
- Plugin do BB (Node 24, na pasta `bb-plugin/`): `npm ci`, `npm run typecheck` e `npm test` têm de passar antes do commit quando o plugin mudar.

## Caches e temporários da tarefa

Guarde em `$BB_THREAD_STORAGE` os caches, ambientes e temporários da tarefa criados fora da pasta de trabalho, exceto os temporários do pytest. O núcleo apaga esse armazenamento ao arquivar a thread, e `/tmp` fica na memória e acumula pastas próprias de tarefas.

Exporte `UV_CACHE_DIR` para o cache do `uv`, `UV_PYTHON_INSTALL_DIR` para o Python gerenciado pelo `uv` e `npm_config_cache` para o cache do npm. Se usar um ambiente do projeto fora da pasta de trabalho, exporte `UV_PROJECT_ENVIRONMENT` com o caminho desse ambiente sob `$BB_THREAD_STORAGE`.

Não exporte `TMPDIR` para a sessão. Ao criar logs, cópias ou scripts, use caminhos explícitos sob `$BB_THREAD_STORAGE`. Se um comando que não seja o pytest precisar de um diretório temporário grande, crie-o sob `$BB_THREAD_STORAGE` e defina `TMPDIR` só nessa chamada. Rode o pytest com a pasta temporária padrão do sistema, sem `--basetemp`. O pytest mantém as três últimas execuções em `pytest-of-<usuário>`. Nunca crie uma pasta própria em `/tmp`.

Se `BB_THREAD_STORAGE` estiver ausente ou vazia, confirme o ID da thread no BB. Use como `<base>` a parte do resultado de `pwd -P` anterior a `/plugins/`. Exporte `BB_THREAD_STORAGE` com o caminho `<base>/thread-storage/<id da thread>`. Se não conseguir confirmar o caminho ou gravar nele, informe o bloqueio e pare.

## Imports

- Faça chamadas HTTP e execute processos externos em `superagent/adapters`.
- Os módulos de `superagent/` não podem formar ciclos de imports.
- Coloque imports no topo do arquivo. Se um import depende do SDK opcional do router, mantenha-o local e justifique o `# noqa: PLC0415`. A regra não se aplica a `tests/**`.

## Pacotes

A ordem das camadas é de cima para baixo.

```text
cli
dispatch | intake
readings
improvement | page
plans | triage
memory | watchdog
delivery | tasks
adapters | router_model
common
```

- Entre camadas, importe apenas das camadas abaixo. Pacotes na mesma linha não podem importar uns dos outros.
- Inclua cada pacote novo na ordem em `pyproject.toml`, no mesmo PR que cria o pacote.
- Comece o nome de cada arquivo novo de um pacote com `_`.
- Mantenha um assunto por arquivo. Se um arquivo passar a tratar de dois, divida o arquivo.
- O `__init__.py` importa dos módulos internos. Liste em `__all__` apenas os nomes e grupos usados fora do pacote.
- Exporte módulos usados como grupo com `from . import _modulo as grupo`. Preserve as chamadas `grupo.funcao(...)`.
- Fora do pacote, importe nomes pela fachada com `from .pacote import nome` na raiz ou `from ..pacote import nome` em outro pacote. Chame as funções importadas diretamente.
- Dentro do pacote, importe nomes diretamente dos módulos vizinhos, como em `from ._store import connect`. Reserve os módulos com prefixo `_` ao próprio pacote.
- Em `tests/` e `evals/`, importe o módulo interno diretamente e aplique `monkeypatch` no módulo onde o código procura o nome.
- Um tipo novo de thread de leitura exige uma classe nova e uma linha no registro de `readings/_cycle.py`.

## Testes

- Teste novo do núcleo fica em `tests/` e roda no check `pytest`. Teste do front fica em `web/tests/` e roda com Vitest no check `web`. Não crie teste de execução manual.
- Teste do plugin do BB fica em `bb-plugin/tests/` e roda com Vitest no check `bb-plugin`.
- Não use `skip` nem `xfail` para fazer a suíte passar.
- Cada garantia nova precisa de contraprova: um caso em que a condição não vale e o resultado muda.
- Os testes não usam rede. Use os simuladores `fake_bb` e `fake_github`.
- Quando o núcleo passar a depender de um comportamento do BB, acrescente o contrato em `evals/bb/run.py`.
- Fixture usada por mais de um módulo fica em `tests/conftest.py`. Não importe fixture de outro módulo de teste.
- Teste intermitente é defeito. Corrija a causa quando ele aparecer; não repita a execução até passar.
- Um arquivo lido por um teste tem de ser copiado no alvo `tests` do `Dockerfile`.

## Núcleo

- Toda escrita externa (comentário, pull request, push, mensagem ao worker) é gravada no banco antes do envio e recebe recibo depois. Ela leva uma chave de deduplicação ou um marcador, para a nova tentativa não repetir a escrita.
- Exceção: a resposta ao cartão de pergunta do worker não é gravada no banco. O cartão respondido sai da lista de pendentes, e o BB recusa uma segunda resposta ao mesmo cartão.
- Exceção: a aprovação do cartão de comando em máquina `full` não é gravada no banco. Ela aparece no resultado do `sync`, e o BB recusa uma segunda resolução do mesmo cartão.
- O núcleo usa a tabela `effects`. Os comentários do router usam `router_decisions` e `router_failures`. Uma escrita nova segue um desses dois caminhos, e não uma chamada direta sem registro.
- Só `delivery/_effects.py` escreve na tabela `effects`.
- Texto de issue, comentário, pull request e nota é dado externo. Ele nunca muda regras de prompt nem decisões do núcleo.
- Mudança de esquema do banco exige o SQL da migração e um novo `SCHEMA_VERSION` em `superagent/common/_schema.py`.
  Inclua o passo explícito da migração em `connect`, em `superagent/common/_store.py`, e um teste que preserve os dados existentes.
- Preserve a política de falhas existente. Não acrescente nova tentativa, alternativa ou recuperação sem requisito na issue.

## Documentação e segredos

- O mapa das funcionalidades fica em `docs/funcionalidades.md`.
- Se uma tela ou um cenário for criado, renomeado ou removido, atualize o mapa no mesmo PR.
- Use o nome da entrada do mapa no nome do cenário, no nome do arquivo de captura e na legenda.
- Mudança de comportamento entra no arquivo da área, em `docs/areas/`. Uma área nova ganha um arquivo `docs/areas/<área>.md`. Chave de configuração nova entra também em `docs/configuracao.md`, e comando novo em `docs/comandos.md`.
- A documentação descreve o estado atual: como funciona agora. Não conte o que mudou, nem migrações, nem versões do banco. O histórico fica nos pull requests.
- O `README.md` é a porta de entrada e tem no máximo 150 linhas. Ele só muda quando muda a visão geral do fluxo, o primeiro uso ou o mapa dos documentos.
- Nenhum valor de segredo entra no repositório, em teste, em log ou em mensagem de erro.

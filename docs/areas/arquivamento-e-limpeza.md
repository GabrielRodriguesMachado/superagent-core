# Arquivamento da thread e limpeza

## Para que serve

Depois que uma tarefa encerra, o núcleo arquiva a thread do worker no BB.
O BB remove a pasta de trabalho, e um script do repositório apaga as imagens Docker do projeto que nenhum contêiner usa.

## Como funciona hoje

### Arquivamento da thread

No `sync`, tarefas encerradas como `merged`, `closed` ou `issue_closed`, com thread e sem `thread_archived_at`, ficam elegíveis ao arquivamento.
Esse caminho não altera tarefas abertas nem tarefas sem thread. Tarefas abertas mantêm a sincronização existente.
A ordem usa `closed_at` e, em empate, a ordem de criação no banco.

O núcleo consulta `thread show`. Se `archivedAt` já estiver preenchido, apenas registra `thread_archived_at`, sem solicitar novo arquivamento.
Os estados `idle` e `error` representam threads sem turno em execução no BB.
Se a thread estiver em outro estado ou houver interação pendente, solicita `thread stop` e não arquiva nesse ciclo.
Em um ciclo seguinte, quando estiver sem turno em execução e sem interação pendente, solicita `thread archive`.
Somente após confirmação do BB, grava `thread_archived_at` com o momento UTC do registro.
Depois desse registro, ciclos seguintes não consultam a thread encerrada.
O resultado `threads_archived` conta arquivamentos confirmados neste ciclo; registros de threads previamente arquivadas não aumentam esse contador.

O núcleo apenas arquiva a thread. Ele não remove worktree, branch nem ambiente.
Após arquivar a última thread do ambiente, o BB espera cinco minutos, executa `.bb-env-teardown.sh`, encerra os processos da worktree e a remove.
A branch e o histórico da conversa permanecem. Se uma thread for desarquivada durante esse prazo, o BB cancela a limpeza.

### Limpeza de imagens Docker

Os alvos `app-core`, `app` e `tests` declaram a etiqueta `io.superagent.project=superagent-core`.
Ao destruir a worktree de um worker, o BB executa `.bb-env-teardown.sh`, rastreado na raiz.
O script remove somente imagens com essa etiqueta que nenhum contêiner utiliza, parado ou em execução.
Ele preserva imagens sem a etiqueta, contêineres, volumes e cache de build.
Procura `docker` no `PATH`, em `$HOME/.docker/bin`, em `/usr/local/bin` e em `/opt/homebrew/bin`, nessa ordem.
O comando manual equivalente é:

```sh
docker image prune --all --force --filter 'label=io.superagent.project=superagent-core'
```

## Configuração

Esta área não tem chaves de configuração.

## Falhas e limites

Cada ciclo faz no máximo cinco chamadas de arquivamento; as demais ficam para ciclos seguintes.
Uma chamada que falha também consome esse limite, pois o BB pode ter arquivado a thread sem devolver o recibo.
Falhas do BB entram em `tasks_failed`, não gravam o arquivamento e não impedem o processamento das outras tarefas.
O próximo ciclo consulta novamente o BB antes de tentar arquivar.

Se o executável `docker` faltar, o serviço estiver parado ou a remoção falhar, o script informa o problema e retorna código 0.

## Onde está no código

- `superagent/plans.py`: `archive_closed_threads`, chamada pelo `sync`.
- `.bb-env-teardown.sh`: limpeza das imagens na destruição da pasta de trabalho.
- `Dockerfile`: etiqueta `io.superagent.project` dos três alvos.
- `tests/test_thread_archive.py` e `tests/test_docker_cleanup.py`: testes da área.

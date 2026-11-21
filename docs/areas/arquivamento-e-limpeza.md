# Arquivamento da thread e limpeza

## Para que serve

Depois que uma tarefa encerra, o núcleo arquiva a thread do worker no BB.
O núcleo apaga a pasta de armazenamento de cada thread que arquiva, incluindo as de revisão, notas, retrato e investigação.
O BB remove a pasta de trabalho, e um script do repositório apaga as imagens Docker do projeto que nenhum contêiner usa.

## Como funciona hoje

### Arquivamento da thread

No `sync`, tarefas encerradas como `merged`, `closed` ou `issue_closed`, com thread e sem `thread_archived_at`, ficam elegíveis ao arquivamento.
Esse caminho não altera tarefas abertas nem tarefas sem thread. Tarefas abertas mantêm a sincronização existente.
A ordem usa `closed_at` e, em empate, a ordem de criação no banco.

O núcleo consulta `thread show`. Se `archivedAt` já estiver preenchido, registra o horário e os tokens disponíveis.
Os estados `idle` e `error` representam threads sem turno em execução no BB.
Se a thread estiver em outro estado ou houver interação pendente, solicita `thread stop` e não arquiva nesse ciclo.
Quando a thread pode ser arquivada, o núcleo lê o uso de tokens, tenta limpar o armazenamento e solicita `thread archive`, nessa ordem.
Somente após confirmação do BB, grava `thread_archived_at` com o momento UTC do registro.
Depois desse registro, ciclos seguintes não consultam a thread encerrada.
O resultado `threads_archived` conta arquivamentos confirmados neste ciclo; registros de threads previamente arquivadas não aumentam esse contador.

Após arquivar a última thread do ambiente, o BB espera cinco minutos, executa `.bb-env-teardown.sh`, encerra os processos da worktree e a remove.
A branch e o histórico da conversa permanecem. Se alguém desarquivar uma thread durante esse prazo, o BB cancela a remoção da worktree.

### Limpeza do armazenamento da thread

O núcleo usa o terminal do ambiente da thread, na máquina em que ela rodou.
O comando obtém `<base>` pelo trecho da pasta atual anterior a `/plugins/`.
Ele valida o ID no formato `thr_` seguido de dez letras minúsculas ou algarismos.
Se o ID for inválido ou a pasta atual estiver fora de `<base>/plugins/`, o comando informa qual validação falhou.
Se o alvo ou `thread-storage` for um link simbólico, o comando informa a falha e preserva o link.
O comando apaga apenas `<base>/thread-storage/<id>` quando o alvo é um diretório real. Se a pasta estiver ausente, o comando retorna sucesso.

Os workers guardam em `$BB_THREAD_STORAGE` os caches, ambientes e temporários da tarefa, exceto os temporários do pytest. Essa é a pasta que o núcleo apaga ao arquivar a thread.

Links na conversa para os arquivos removidos deixam de abrir. O histórico da conversa continua legível no servidor do BB.
O BB guarda nessa pasta os anexos enviados à thread. Se as threads do núcleo passarem a receber anexos, a equipe precisa rever a regra de limpeza.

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
Se a limpeza falhar, o núcleo registra a falha em `tasks_failed` com o prefixo `Limpeza:` e tenta arquivar a thread.
O núcleo só tenta limpar enquanto a thread ainda precisa de arquivamento.
Se o BB não confirmar o arquivamento, o núcleo registra a falha em `tasks_failed`.
No próximo ciclo, o núcleo consulta a thread antes de tentar arquivá-la.

Se o executável `docker` faltar, o serviço estiver parado ou a remoção falhar, o script informa o problema e retorna código 0.

## Onde está no código

- `superagent/plans/_sync.py`: `archive_closed_threads`, chamada pelo `sync`.
- `superagent/adapters/_bb.py`: comando de limpeza no terminal da thread.
- `.bb-env-teardown.sh`: limpeza das imagens na destruição da pasta de trabalho.
- `Dockerfile`: etiqueta `io.superagent.project` dos três alvos.
- `tests/test_thread_archive.py` e `tests/test_docker_cleanup.py`: testes da área.

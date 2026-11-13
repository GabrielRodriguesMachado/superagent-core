#!/bin/sh

docker_bin=$(command -v docker 2>/dev/null)
if [ -z "$docker_bin" ]; then
    for directory in "$HOME/.docker/bin" /usr/local/bin /opt/homebrew/bin; do
        if [ -x "$directory/docker" ]; then
            docker_bin="$directory/docker"
            break
        fi
    done
fi

if [ -z "$docker_bin" ]; then
    printf '%s\n' 'Limpeza de imagens ignorada: docker não encontrado.'
elif "$docker_bin" image prune --all --force --filter 'label=io.superagent.project=superagent-core'; then
    printf '%s\n' 'Limpeza de imagens superagent-core concluída.'
else
    printf '%s\n' 'Limpeza de imagens falhou: Docker indisponível ou erro na remoção; encerramento mantido.'
fi
exit 0

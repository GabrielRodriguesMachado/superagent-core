# Avisos do BB para o Superagent

O plugin avisa o núcleo quando um turno do BB termina, falha ou abre um cartão pendente em um projeto configurado.
Cada aviso envia um `POST` assinado para `/bb` com um corpo como `{"thread_id":"thr_abc","event":"thread.idle"}`.
O campo `thread_id` fornece ao núcleo o ID para ler só a thread avisada.
O receptor atual valida a assinatura do corpo e sinaliza um ciclo.

Uma vez por minuto, o plugin envia um sinal de vida assinado com o corpo `{"event":"heartbeat"}`.
O sinal só precisa de `url` e `secret`. O receptor atual aceita o sinal e acorda o ciclo do núcleo.
O sinal permite que o núcleo detecte a ausência do plugin quando esse monitoramento for implementado.

## Instalar e configurar

Na raiz do repositório, execute `bb plugin install ./bb-plugin`.
O BB carrega o servidor TypeScript diretamente desse pacote.
Abra as configurações do plugin no BB e preencha os campos abaixo.

| Configuração | Valor |
| --- | --- |
| `url` — Endereço do núcleo | URL completa da entrada do núcleo, incluindo `/bb`. O padrão é vazio. |
| `secret` — Segredo de assinatura | O mesmo segredo configurado no receptor `/bb` do núcleo. O BB armazena o valor como segredo do plugin. |
| `projects` — IDs dos projetos do BB | IDs separados por vírgula. O plugin ignora espaços ao redor dos IDs. O padrão é vazio. |

O plugin relê as configurações a cada evento de thread e a cada disparo do sinal de vida.
Para enviar um aviso de thread, ele exige URL, segredo e o projeto do evento na lista.

## Falhas e desativação

O envio tem prazo de 5 segundos. Se a resposta for diferente de HTTP `202` ou o envio falhar, o plugin grava um aviso no log e encerra o envio sem repetir.
Após uma falha, o núcleo lê os eventos no próximo ciclo periódico.
Após uma falha no sinal de vida, o BB executa o próximo disparo no horário agendado.

Para desligar o plugin, execute `bb plugin disable superagent-wake`.

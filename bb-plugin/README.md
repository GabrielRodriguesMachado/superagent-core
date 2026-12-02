# Avisos do BB para o Superagent

O plugin avisa o núcleo quando um turno do BB termina, falha ou abre um cartão pendente em um projeto configurado.
Cada aviso envia um `POST` assinado para `/bb` com um corpo como `{"thread_id":"thr_abc","event":"thread.idle"}`.
O campo `thread_id` fornece ao núcleo o ID para ler só a thread avisada.
O receptor atual valida a assinatura do corpo e sinaliza um ciclo.

## Instalar e configurar

Na raiz do repositório, execute `bb plugin install ./bb-plugin`.
O BB carrega o servidor TypeScript diretamente desse pacote.
Abra as configurações do plugin no BB e preencha os campos abaixo.

| Configuração | Valor |
| --- | --- |
| `url` — Endereço do núcleo | URL completa da entrada do núcleo, incluindo `/bb`. O padrão é vazio. |
| `secret` — Segredo de assinatura | O mesmo segredo configurado no receptor `/bb` do núcleo. O BB armazena o valor como segredo do plugin. |
| `projects` — IDs dos projetos do BB | IDs separados por vírgula. O plugin ignora espaços ao redor dos IDs. O padrão é vazio. |

O plugin lê as configurações a cada evento. Ele só envia avisos quando a URL e o segredo estão preenchidos e a lista inclui o projeto do evento.

## Falhas e desativação

O envio tem prazo de 5 segundos. Se a resposta for diferente de HTTP `202` ou o envio falhar, o plugin grava um aviso no log e encerra o envio sem repetir.
Após uma falha, o núcleo lê os eventos no próximo ciclo periódico.

Para desligar o plugin, execute `bb plugin disable superagent-wake`.

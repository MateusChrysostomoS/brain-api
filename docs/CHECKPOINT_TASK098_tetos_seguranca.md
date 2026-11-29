# CHECKPOINT — TASK-098: tetos persistidos do código do Portal, IP confiável, limite de texto

A configuração final para publicação e os ajustes nos desafios do paciente estão no
[checkpoint da TASK-100](CHECKPOINT_auditoria_seguranca_20261127.md). Use esse roteiro de publicação.

Estado: **LOCAL**, branch `task/TASK-098-portal-codigo-limites` (base `main` 0162492). Sem push, sem
deploy. Origem: achados S2-01/S1-01, S2-02/S1-02 e S2-03 (lado brain-api) da auditoria TASK-095.

## O que entrou

| Achado | Onde | O quê |
|---|---|---|
| S2-01 = S1-01 | `core/ratelimit.py::PersistentWindowLimiter`; `services/portal/patient_access.py::issue_account_otp` / `verify_account_otp` / `OtpThrottled` | Teto **por endereço**, no banco (`security_rate_events`, chave só como SHA-256): emissão 5/h e 10/dia; palpites errados 10/h e 20/dia somando todos os códigos. Reemitir código **não** zera. Acerto zera só os errados. Acima do teto, até o código certo é recusado. |
| S2-01 (pernas) | `api/portal/patient_access.py` (`request_otp`, `verify_otp`, `request_pending_otp`, `verify_pending_otp`), `api/portal/internal.py` (`request_pending_otp_internal`, `verify_pending_otp_internal`) | Rotas públicas: mesma resposta de sempre (200 genérico sem e-mail; 400 "código inválido"). Perna interna (secretarIA): 429, que já era tratado. Como o teto mora no serviço (ponto único), nenhum caminho fica de fora. |
| S2-02 | `core/ratelimit.py::client_ip`, `config.py::TRUSTED_PROXY_CIDRS` | `X-Forwarded-For` só é lido se o par TCP é proxy confiável, e da **direita para a esquerda**: o primeiro salto fora das redes confiáveis é o cliente. String vazia = só o par TCP. |
| S1-02 | `api/auth.py::_check_auth_rate_limit` (+ `record_login_failure`, `clear_login_failures`), `api/staff_account.py::login` | Login da equipe (`/auth/token` e `/staff-account/login`): falhas por e-mail persistidas, 10/h e 30/dia; login certo zera. Não depende do IP. |
| S2-03 | `api/portal/patient_access.py::_relay_send` (`_message_limiter`, `_pending_message_limiter`) | Texto ao produto: 20/min por identidade e, para visitante não verificado, 60/min por clínica (mesmo desenho dos anexos). 429. Réplica idempotente não gasta (não chega ao `_relay_send`). Em memória (anti-spam barato), de propósito. |

Migração: `0036_security_rate_events` (aditiva, reversível: `downgrade` derruba índice e tabela).

## Valor certo de `TRUSTED_PROXY_CIDRS` em produção

Caminhos: cliente → Traefik → brain-api, e cliente → Traefik → nginx do Portal → brain-api. Os dois
proxies estão na rede Docker do Easypanel (faixa privada). O padrão do código já é
`10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128,fc00::/7`, que cobre os dois caminhos sem
mexer em variável de ambiente. **A confirmar na S6 (ambiente de teste)**: que o par TCP visto pelo
brain-api é mesmo um IP privado e que o Traefik acrescenta o IP real à direita do cabeçalho. Se a rede do
Easypanel usar faixa pública, configure a variável com a faixa exata da rede overlay.

Atenção: se o par TCP **não** for privado (por exemplo, brain-api exposto direto), todos os clientes
contam pelo próprio IP TCP — o que é o comportamento seguro.

## Riscos e trocas assumidos

- Quem sabe o e-mail de um paciente consegue gastar o teto dele e travar o login dele por até um dia
  (mesma troca da recuperação de senha da equipe). Preferido ao risco de abrirem a conta.
- O 429 da perna interna diz à secretarIA que o endereço estourou o teto mesmo quando o gasto veio de
  outra clínica. É um serviço só nosso, não chega ao visitante (a secretarIA responde texto próprio).
- Os limites de texto continuam em memória (por processo); com mais de um worker o teto efetivo
  multiplica. Aceitável para anti-spam; o teto de turnos da IA do lado secretarIA é outra tarefa.

## Pendências

- S6: confirmar o valor de `TRUSTED_PROXY_CIDRS` no ambiente de teste (ver acima).
- `Brain-Message-Frontend/nginx.conf` não foi tocado (fora do repo); não foi necessário.
- Revisão cruzada (Codex) → `tasks/TASK-098/REVIEW.md`.
- Deploy: rodar a migração `0036_security_rate_events` **antes** de subir a imagem nova.

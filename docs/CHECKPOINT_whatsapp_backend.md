# CHECKPOINT — WhatsApp conectado pela secretarIA (TASK-093, Plano 3, lado brain-api)

Estado: **LOCAL, commitado, sem push, sem deploy** (branch `task/TASK-093-whatsapp-notify`,
base `d0f3b71`, commit `6a35cd8`). Deployment: NOT AUTHORIZED. Etapa a (construir sem virar a
chave); a feature completa está em `secretarIA/docs/CHECKPOINT_whatsapp_backend.md`.

## O que entrou aqui

- `services/onboarding_sync.py::mark_whatsapp_connected(session, tenant, *, attempt_id)` →
  `(SignupAttempt, is_new)`: a parte "virou conectado" que antes vivia só dentro de
  `api/onboarding.py::post_attempt`, **extraída, não copiada**. Grava a tentativa `pass`
  (origem `user`) via `record_attempt`, faz commit e, **só para tentativa nova**, chama
  `billing.harden_charge`, envia o e-mail `connection_success` ao dono e roda
  `refresh_config_status`. `post_attempt` agora chama essa função (resultado igual ao de antes).
- `api/internal.py`: `POST /internal/tenants/{tenant_id}/whatsapp-connected` (chave interna do
  par, mesmo invariante do §12.1 de `CONTRACTS.md`). Contrato em `CONTRACTS.md` §16.5.
  - Corpo `InternalWhatsAppConnectedIn` (`schemas/internal.py`): `{attempt_id (1–64),
    phone_number_id (1–64), waba_id?}`, sem campos extras.
  - Resposta `InternalWhatsAppConnectedOut`: `{onboarding_state, replayed}`.
  - `404` clínica desconhecida; `403` chave não configurada; `401` chave errada.
  - Idempotência: o id do `signup_attempts` é
    `secretaria_whatsapp_attempt_uuid(tenant_id, attempt_id)` = `uuid5(namespace fixo,
    "tenant:attempt_id")`. Repetir o aviso devolve `replayed: true` e não cobra nem manda
    e-mail de novo.

## Quem chama

A secretarIA, logo depois de gravar a conexão (`whatsapp_connect.notify_brain_connected`) e,
se a Brain estiver fora, o cron do worker `retry_whatsapp_connected_notices` (:03/:23/:43) até
receber 200. Com a flag da secretarIA desligada (padrão), ninguém chama esta rota.

## Provas

- `tests/test_internal_whatsapp_connected.py` (7): RED visto, depois verde. Stripe sempre
  simulado (`billing._stripe_post` falso).
- Onboarding/test-window/internal: 127 passed.
- Suíte completa em `6a35cd8`: **1776 passed, 32 skipped, 0 failed** (base `d0f3b71`: 1769
  passed, 32 skipped → +7 novos, nenhuma regressão).

## O que NÃO foi feito / riscos

- A virada do site/Portal para o caminho novo (etapa b) não foi feita; o caminho atual
  (`post_attempt`) segue sendo o único em uso.
- Reconectar uma clínica `ativo` passa por `conectado` até o próximo `refresh_config_status`
  (idêntico ao `post_attempt` de hoje).
- Conflito provável de merge com o Plano 1 da TASK-093 se ele também mexer em
  `api/internal.py`/`schemas/internal.py`.

## Ordem de deploy

1. **brain-api com esta rota primeiro.**
2. Migração da secretarIA (`e7b3d1f9a5c2`), depois `secretaria_api` e `secretaria-worker`
   juntos.
3. Só então, se o dono quiser, ligar a flag na secretarIA. Pendências do dono no painel da Meta:
   domínio autorizado para o SDK, `config_id` do Embedded Signup, URL do webhook.

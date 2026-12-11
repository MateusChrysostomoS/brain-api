# CHECKPOINT — Pagamento sem bloqueio do Portal (TASK-093, Plano 1, lado brain-api)

Desenho: `../../tasks/TASK-093/DESIGN.md` (raiz BRAIN). Plano: `../../tasks/TASK-093/plans/PLANO_1_BRAIN_E_PORTAL.md`
(inclui o "Adendo 2026-11-24" com as decisões do dono depois deste lado).
Resultado da execução: `../../tasks/TASK-093/results/plano1-brain-api.md`.

## Estado

- **LOCAL**, branch `task/TASK-093-pagamento-portal`, worktree `C:\TECH\BRAIN-worktrees\TASK-093\brain-api`,
  base `d0f3b71` (origin/main em 2026-11-24). Sem push, sem deploy, **sem migração**.
- Feito aqui: Tasks 1–4 do Plano 1 + esta documentação + o complemento pedido pelo dono em 2026-11-24
  (Stripe `unpaid` como atraso; pagamento também para clínica só PreCheck). Portal (Tasks 5–6) e
  brain-frontend (Task 7) são de outros worktrees (prompts em `z_prompts/PROMPT_TASK093_PLANO1_PORTAL_E_BRAIN_FRONTEND.md`
  na raiz BRAIN).

## O que mudou

1. **Estado do pagamento** — `services/payment_state.py::payment_state` (e `payment_state_for` para a
   linha ORM): `paid` = status active/trialing **e** o produto da clínica ligado (secretarIA para clínica
   com secretarIA; PreCheck para clínica sem secretarIA — `has_secretaria=False`); `overdue` = past_due,
   unpaid, incomplete, incomplete_expired; `canceled` = canceled; qualquer outro caso = `never_paid`.
2. **"A clínica tem secretarIA?"** — `services/secretaria_access.py::secretaria_access`. Com status
   active/trialing: a regra antiga (produto secretarIA ligado). Fora disso: produto ligado, **ou** plano
   âncora de secretarIA (a cobrança só grava `plan` a partir de assinatura viva ou produto manual, e o
   mantém ao cancelar) — ou seja, **pagou pelo menos uma vez**. Só escolheu no cadastro e nunca pagou =
   **não** (revisão H2, decisão do dono 2026-11-25: nunca pagou nem entra no Portal; antes a escolha do
   cadastro contava e o Portal quebrava, porque a clínica não existe na secretarIA). Só PreCheck ou
   nada = **não**. O gêmeo `precheck_access` responde o mesmo sobre o PreCheck; só escolhe o e-mail
   certo, não abre trava nenhuma.
3. **Token do hub sem trava de pagamento** — `api/doctor.py::secretaria_hub_token` e
   `api/internal.py::verify_hub_token` usam `secretaria_access`. Clínica com secretarIA atrasada,
   ou cancelada (que já pagou) recebe o token e a sessão fica `active=true`; a que nunca pagou, não. Só PreCheck continua 403
   `secretaria_not_entitled` / `active=false` (→ `agenda_scope="own"`). A verificação ganha
   `payment_state` (aditivo; `null` quando o token ou o usuário é recusado). Nesta resposta o estado é
   o da secretarIA (só clínica com secretarIA recebe o hub).
4. **`GET /entitlements`** (`schemas/entitlement.py::EntitlementReadOut`, só nesta rota) ganha
   `payment_state` (lido pelo produto da clínica), `can_manage_billing` (regra de
   `require_billing_manager`: gestor, nunca secretária, nunca clínica de teste) e `secretaria_access`.
5. **E-mail ao gestor** — `services/billing.py::apply_stripe_event` compara o estado antes/depois sob a
   trava da linha (eventos de assinatura **e** de fatura) e, só na mudança para `overdue`/`canceled`,
   chama `services/payment_notices.py::notify_managers_payment_problem` depois de gravar, protegido
   (falha de e-mail nunca derruba o webhook). Um e-mail por gestor ativo com e-mail
   (`services/team.py::active_managers`): `payment_attention` (fala da secretária) para clínica com
   secretarIA; `payment_attention_precheck` (fala das anamneses) para clínica sem secretarIA mas com
   PreCheck. Nunca clínica de teste, nunca clínica sem nenhum produto. Corpo só com nome da clínica e
   link `{FRONTEND_BASE_URL}/app/billing`.
6. **Stripe `unpaid`** (o Stripe desistiu de cobrar uma assinatura que pagava) — `billing._STATUS_MAP`
   grava `unpaid` (antes `inactive`): a clínica aparece como `overdue`, não "nunca pagou". Não é
   assinatura viva: travas fechadas e produtos desligados como antes. `incomplete` (primeiro pagamento
   nunca passou) continua `inactive`.

## Contrato (para quem consome)

- `POST /internal/secretaria/hub-token/verify`: `active` = token + usuário válidos **e** clínica com
  secretarIA, seja qual for o pagamento. Campo novo `payment_state`. A trava de **resposta ao paciente**
  continua sendo `GET /internal/tenants/{id}/entitlements` (inalterado: `active` = status active/trialing).
- `GET /entitlements`: `payment_state`, `can_manage_billing`, `secretaria_access` (detalhes em
  `CONTRACTS.md` §3.1). Para o Portal (Plano 1 Tasks 5–6 + adendo):
  - quais telas aparecem: `secretaria_access`, **nunca** `products.secretaria` (este desliga quando a
    clínica cancela ou nunca pagou);
  - `secretaria_access=false` → clínica sem secretarIA (ex.: só PreCheck): **só anamneses** (decisão do
    dono, 2026-11-24); aviso de pagamento, quando houver, fala das anamneses;
  - `secretaria_access=true` e `payment_state≠paid` → faixa/avisos da secretária;
  - botão "regularizar" só com `can_manage_billing=true`;
  - campo ausente (brain-api antigo) → tratar como `paid`; valor desconhecido → aviso genérico.
  - **TASK-115 (2026-12-11, LOCAL em `release/TASK-115`):** `payment_problem` — por que a renovação não
    foi paga (`card_declined | authentication_required | processing`, ou `null`). Só preenchido com
    `payment_state=overdue`: é a ÚNICA leitura do Stripe desta rota, e só para clínica atrasada; falha →
    `null` + WARNING `entitlements_payment_problem_failed`. O Portal põe o motivo na faixa e no pop-up.
- `status` pode valer `unpaid` (novo). brain-frontend precisa rotular ("Pagamento pendente").

## Riscos aceitos pelo dono (2026-11-24)

- **SecretarIA antiga abre o hub inteiro com `active=true`.** Ações do médico no hub que avisam
  pacientes **sem** checar pagamento — vagas liberadas (sinal devolvido, manter/recusar vaga →
  `release_offer_dispatch`) e mudança de preço (e-mail aos pacientes, `price_change`) — ficam alcançáveis
  por clínica sem pagamento. O dono aceitou e confirmou depois: **sem tarefa nova na secretarIA** (o custo
  é só de servidor; a automação da secretária não ganha carga).
- Janela brain-api novo + Portal antigo: clínica sem pagamento entra no Portal **sem** faixa de aviso até
  o Portal (Tasks 5–6) ir ao ar. Janela brain-api novo + brain-frontend antigo: `unpaid` aparece como
  "Situação não disponível" na tela de pagamento.

## Ordem de deploy (decisão do dono; não executada)

brain-api → secretarIA (API + worker) → Portal (+ brain-frontend). Sem migração neste lado.

## Pendências

- Portal (Tasks 5–6) e brain-frontend (Task 7 + rótulo de `unpaid`): sessões próprias, prompts prontos.
- Uma assinatura `unpaid` continua aberta no Stripe e, como antes (quando virava `inactive`), não bloqueia
  um novo checkout; não mudou neste trabalho.
- E-mails saem dentro da requisição do webhook (depois de gravar); SMTP lento pode fazer o Stripe
  reenviar (o reenvio é descartado, não duplica e-mail).
- Clínica com secretarIA **e** PreCheck recebe só o e-mail da secretária (não cita o PreCheck).
- Graphify deste repo fica STALE nesta branch; reconstruir no checkout integrado.

## Validação

Ver `../../tasks/TASK-093/results/plano1-brain-api.md` (suíte base, testes por task e suíte final).

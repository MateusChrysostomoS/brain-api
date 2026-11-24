# CHECKPOINT — Pagamento sem bloqueio do Portal (TASK-093, Plano 1, lado brain-api)

Desenho: `../../tasks/TASK-093/DESIGN.md` (raiz BRAIN). Plano: `../../tasks/TASK-093/plans/PLANO_1_BRAIN_E_PORTAL.md`.
Resultado da execução: `../../tasks/TASK-093/results/plano1-brain-api.md`.

## Estado

- **LOCAL**, branch `task/TASK-093-pagamento-portal`, worktree `C:\TECH\BRAIN-worktrees\TASK-093\brain-api`,
  base `d0f3b71` (origin/main em 2026-11-24). Sem push, sem deploy, **sem migração**.
- Feito aqui: Tasks 1–4 do Plano 1 + esta documentação. Portal (Tasks 5–6) e brain-frontend (Task 7)
  são de outros worktrees.

## O que mudou

1. **Estado do pagamento** — `services/payment_state.py::payment_state` (e `payment_state_for` para a
   linha ORM): `paid` = status active/trialing **e** secretarIA ligada; `overdue` = past_due, unpaid,
   incomplete, incomplete_expired; `canceled` = canceled; qualquer outro caso = `never_paid`.
2. **"A clínica tem secretarIA?"** — `services/secretaria_access.py::secretaria_access`. Com status
   active/trialing: a regra antiga (produto secretarIA ligado). Fora disso: produto ligado, **ou** plano
   âncora de secretarIA (a cobrança mantém `plan` ao cancelar), **ou** o último cadastro
   (`signup_intents.catalog_ids`) escolheu um plano com secretarIA. Só PreCheck (comprado ou escolhido)
   ou nada = **não**.
3. **Token do hub sem trava de pagamento** — `api/doctor.py::secretaria_hub_token` e
   `api/internal.py::verify_hub_token` usam `secretaria_access`. Clínica com secretarIA atrasada,
   cancelada ou que nunca pagou recebe o token e a sessão fica `active=true`. Só PreCheck continua 403
   `secretaria_not_entitled` / `active=false` (→ `agenda_scope="own"`). A verificação ganha
   `payment_state` (aditivo; `null` quando o token ou o usuário é recusado).
4. **`GET /entitlements`** (`schemas/entitlement.py::EntitlementReadOut`, só nesta rota) ganha
   `payment_state`, `can_manage_billing` (regra de `require_billing_manager`: gestor, nunca secretária,
   nunca clínica de teste) e `secretaria_access`.
5. **E-mail ao gestor** — `services/billing.py::apply_stripe_event` compara o estado antes/depois sob a
   trava da linha (eventos de assinatura **e** de fatura) e, só na mudança para `overdue`/`canceled`,
   chama `services/payment_notices.py::notify_managers_payment_problem` depois de gravar, protegido
   (falha de e-mail nunca derruba o webhook). Um e-mail `payment_attention` por gestor ativo com e-mail
   (`services/team.py::active_managers`); nunca clínica de teste, nunca clínica sem secretarIA. Corpo só
   com nome da clínica e link `{FRONTEND_BASE_URL}/app/billing`.

## Contrato (para quem consome)

- `POST /internal/secretaria/hub-token/verify`: `active` = token + usuário válidos **e** clínica com
  secretarIA, seja qual for o pagamento. Campo novo `payment_state`. A trava de **resposta ao paciente**
  continua sendo `GET /internal/tenants/{id}/entitlements` (inalterado: `active` = status active/trialing).
- `GET /entitlements`: `payment_state`, `can_manage_billing`, `secretaria_access` (detalhes em
  `CONTRACTS.md` §3.1). Para o Portal (Plano 1 Tasks 5–6):
  - `secretaria_access=false` → clínica sem secretarIA (ex.: só PreCheck): mostrar **só anamneses**
    (decisão do dono, 2026-11-24) e **nenhuma** faixa de pagamento da secretária;
  - `secretaria_access=true` e `payment_state≠paid` → faixa/avisos; botão "regularizar" só com
    `can_manage_billing=true`;
  - campo ausente (brain-api antigo) → tratar como `paid`; valor desconhecido → aviso genérico.

## Riscos aceitos pelo dono (2026-11-24)

- **SecretarIA antiga abre o hub inteiro com `active=true`.** Ações do médico no hub que avisam
  pacientes **sem** checar pagamento — vagas liberadas (sinal devolvido, manter/recusar vaga →
  `release_offer_dispatch`) e mudança de preço (e-mail aos pacientes, `price_change`) — ficam alcançáveis
  por clínica sem pagamento. O dono aceitou ("hoje não tenho nenhum cliente fiel pagando"). Fechar isso
  é trabalho na secretarIA (fora deste plano; o Plano 2 não cobre esses caminhos).
- Janela brain-api novo + Portal antigo: clínica sem pagamento entra no Portal **sem** faixa de aviso até
  o Portal (Tasks 5–6) ir ao ar.

## Ordem de deploy (decisão do dono; não executada)

brain-api → secretarIA (API + worker) → Portal. Sem migração neste lado.

## Pendências

- SecretarIA: calar os disparos ao paciente que partem de ações do hub (vagas liberadas, mudança de
  preço) quando a clínica não está em dia.
- Portal: usar `secretaria_access` (só anamneses para clínica só PreCheck) — não está no texto do Plano 1.
- Cobrança grava `unpaid`/`incomplete` do Stripe como `inactive`; essas clínicas aparecem como
  `never_paid` ("pagamento não iniciado"), não `overdue`. Decidir se muda o mapeamento.
- E-mails saem dentro da requisição do webhook (depois de gravar); SMTP lento pode fazer o Stripe
  reenviar (o reenvio é descartado, não duplica e-mail).
- Gestor de clínica só PreCheck não recebe e-mail da Brain no atraso/cancelamento.
- Graphify deste repo fica STALE nesta branch; reconstruir no checkout integrado.

## Validação

Ver `../../tasks/TASK-093/results/plano1-brain-api.md` (suíte base, testes por task e suíte final).

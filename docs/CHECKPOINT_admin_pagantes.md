# CHECKPOINT — TASK-120: marcas "$" e desconto na lista de clínicas do admin

Pedido do dono (2026-12-13): na tela `/admin/tenants`, um "$" ao lado das clínicas que pagam de verdade e outra marca
dizendo que há desconto e de quanto.

## Estado

Mesclado no `main` do brain-api e do brain-frontend em 2026-12-13, a pedido do dono, sem conflito com os commits
que o `main` recebeu depois da base (brain-api `4911243`; brain-frontend `e736579` e `66b0598`, este último também
mexe em `admin/tenants/page.tsx`, juntado sem conflito). Sem migração, sem variável nova. Publicação no EasyPanel
pela ordem abaixo.

## Contrato (`GET /admin/tenants`, cada item — aditivo)

- `paying: bool` — `services/admin.py::is_paying`: há `stripe_subscription_id`, o `status` é `active`/`trialing` e a
  clínica NÃO está em `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS`. Clínica ligada à mão (cortesia/admin,
  `manual_products`, sem assinatura), atrasada (`past_due`), cancelada ou sem linha de direito = `false`.
- `discounts: [{amount_off, percent_off, currency, duration}]` — cupons da assinatura, lidos do Stripe
  (`services/subscription_discounts.py::subscription_discounts`), só para as clínicas com `paying=true` da página.
  `amount_off` em centavos (4999 = R$ 49,99); `duration` = `once | repeating | forever`.
  - Lê `GET /v1/subscriptions/{id}?expand[]=discounts`; aceita o cupom em `discount.coupon` (versão fixada
    `2025-07-30.basil`) ou `discount.source.coupon` (versões novas); cupom só com id → `GET /v1/coupons/{id}`.
  - Cache em memória de 5 min por assinatura (só respostas boas); até 5 leituras em paralelo por página.
  - Falha do Stripe (sem chave, rede, id desconhecido) → lista sem desconto, nunca 5xx; WARNING
    `admin_subscription_discounts_failed`.
- O detalhe (`GET /admin/tenants/{id}`) não mudou.

## Tela (brain-frontend)

`app/(site)/admin/tenants/lib/payment-marks.ts::paymentMarks` → selo verde "$" e, por cupom, selo azul "−R$ 49,99"
(ou "−20%"), com dica "Desconto de R$ 49,99 (todo mês)". brain-api antigo (sem os campos) → nenhuma marca.

## Ordem de deploy

brain-api → brain-frontend (o front aguenta o brain-api antigo). Sem migração, sem variável nova.

## Validação

- brain-api: `tests/test_admin_paying_marks.py` (6) + admin/catálogo relacionados: 62 passed; ruff limpo nos arquivos
  tocados. Suíte completa: ver `tasks/TASK-120/TASK.md` (raiz BRAIN).
- brain-frontend: `tsc --noEmit` ok, vitest 668 passed, `npm run build` ok.
- Não provado contra o Stripe real (a leitura do desconto só aparece com uma assinatura com cupom).

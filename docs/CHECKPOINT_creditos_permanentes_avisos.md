# CHECKPOINT — créditos permanentes de pré-consulta, contador da secretarIA e avisos gerais (TASK-119)

Estado: LOCAL na branch `task/TASK-119-cobranca-creditos` (base `task/TASK-118-sem-clinica-teste`).
Sem push, sem deploy, sem mudança no Stripe. Registro central: `C:\TECH\BRAIN\tasks\TASK-119\TASK.md`.

## O que mudou

- **Crédito avulso de pré-consulta é permanente.** `precheck_topup_credits` ganhou `consumed` e
  `expires_at` passou a aceitar nulo (migração `0048_topup_credits_permanent`). Créditos novos nascem
  com `expires_at = NULL`. A franquia mensal do plano é gasta primeiro; só o que passa dela consome
  crédito, do mais antigo para o mais novo (`precheck_billing.consume_topup_credits`, chamado por
  `usage.record_usage` com a linha de entitlement travada). O que sobra fica para os meses seguintes.
- **Preço: R$ 3,00 por pré-consulta, compra mínima de 1.** `PRECHECK_TOPUP_UNIT_AMOUNT_CENTS=300`
  vai em linha para o Stripe Checkout (`price_data`); não existe mais Price de recarga para
  configurar. Retorno do Checkout: `/app/billing/?recarga=ok|cancelada`.
- **`GET /billing/precheck/usage`** ganhou `plan_remaining`, `topup_unit_amount_cents`,
  `topup_currency`, `topup_min_quantity`, `topup_max_quantity`. `remaining` = sobra do plano + créditos.
  `topup_expires_at` é sempre `null` (mantido para clientes antigos).
- **`GET /billing/secretaria/usage`** (novo): consultas marcadas pela secretarIA que contam no período
  (livro local `usage_events`, `booked_appointments`), valor unitário e estimativa. É a fase 1 do
  plano da TASK-118; fases 2 a 4 (conferência com o Stripe, "a vencer", visão do admin) não foram feitas.
- **`GET /notices`** (novo): lista de avisos gerais por código. Provedores em
  `services/portal_notices.py::PROVIDERS`: `operator_message` (variáveis
  `PORTAL_EMERGENCY_NOTICE_TITLE/BODY`) e `precheck_credits_exhausted`. Novo aviso = novo provedor +
  texto nos dois frontends (`lib/portal-notices.ts` de cada um); código desconhecido é ignorado por eles.

## Ordem de deploy (quando autorizado)

1. Migração `0048` ANTES do código (o código novo lê `consumed`).
2. brain-api. 3. brain-frontend e Brain-Message-Frontend (toleram a API antiga: campos opcionais,
   `/notices` e `/billing/secretaria/usage` ausentes viram "sem aviso"/"não foi possível carregar").

## Decisões tomadas sem o dono (revisar)

- Créditos ainda válidos no momento da migração viram permanentes com `consumed = 0` (o uso antigo
  deles não era registrado por crédito); os já vencidos continuam vencidos.
- O aviso de esgotado só aparece quando o plano tem limite aplicado (`enforced`). O bloqueio real do
  paciente no PreCheck continua atrás de `quota_block_enabled` (desligado) no PreCheck.

## Verificação

`uv run pytest tests/test_task119_credits_notices.py tests/test_precheck_billing.py
tests/test_task115_migration_models.py tests/test_entitlement_dual_readers.py` -> 62 passed.
Compra real no Stripe (modo teste) NÃO foi exercitada.

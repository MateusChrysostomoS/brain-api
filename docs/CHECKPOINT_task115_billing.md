# CHECKPOINT — TASK-115 (Plano 2): cobrança por consulta e plano anual (brain-api)

## Estado

- **LOCAL**, branch `task/TASK-115-billing` (worktree `C:\TECH\BRAIN-worktrees\TASK-115\brain-api-billing`),
  base `437c451` (topo do Plano 1). Commits de código `960f251`..`ee373a9` + o commit de documentação.
- Sem push, sem deploy, nenhuma migração aplicada em banco real, nenhuma chamada à Stripe real.
- Contrato: `CONTRACTS.md` §3.2, §6.3, §6.3d, §7, §12.2, §13.1, §13.3, §13.5, §13.7, §15.

## O que é

- Todo plano com secretarIA passa a ser **preço fixo + preço por consulta marcada** pela secretária.
- Plano anual novo (`secretaria_anual`); o combo passa a incluir o PreCheck **Basic** (100/mês).
- O brain-api registra cada consulta uma vez (`usage_events`) e é o único que a entrega ao medidor da Stripe.

## O que entrou onde

- `960f251` — `services/catalog.py`: `PLAN_SECRETARIA_ANUAL`, `SECRETARIA_PLAN_IDS`, `PlanDef.interval`,
  `LIMIT_BOOKED_APPOINTMENTS`, cota do combo.
- `d2fd9bf` — migração `0046_usage_meter_delivery` (aditiva), `models/usage_event.py`, `models/entitlement.py`
  (`trial_start`, `trial_end`, `stripe_metered_prices`).
- `ddc0f85` — `services/billing.py`: `validate_selection`, `_selection_price_items`,
  `metered_appointments_price_for`, `_families_from_subscription`.
- `fc660d6` — `billing._stripe_headers`, `FLEXIBLE_BILLING_MODE`, `subscription_period`,
  `_apply_period_trial_and_meters` (também em `api/onboarding.py::restart_test_window`).
- `6b88e88`, `7b4f301` — `billing.create_checkout_session` (sessão `mode=setup` no anual),
  `_apply_tenant_setup_checkout`; `services/signup.py::provision_tenant_from_intent` grava período, teste e
  preços medidos pelo mesmo escritor do webhook.
- `c6064f3` — `services/signup.py::create_checkout_session_for_intent`: reaproveita a sessão aberta e põe a
  tentativa na chave de idempotência.
- `255b435` — `schemas/internal.py::UsageEventIn`, `services/usage.py::record_usage`,
  `api/internal.py::create_usage_event`.
- `ec38400`, `34e41ac`, `ee373a9` — `services/meter_delivery.py` (`decide`, `deliver_one`, `deliver_now`,
  `sweep_once`, `meter_delivery_loop`), `main.py::lifespan`.

## Variáveis que o dono configura à mão (nomes; padrões de `config.py`)

- `STRIPE_PRICE_MAP` (padrão `{}`): para a secretarIA são seis chaves — `secretaria_basico`,
  `secretaria_basico_metered_appointments`, `secretaria_anual`, `secretaria_anual_metered_appointments`,
  `complete_clinic_combo`, `complete_clinic_combo_metered_appointments`. **Acrescentar** às que já existem;
  não apagar as do PreCheck.
- `STRIPE_API_VERSION` (padrão `2025-07-30.basil`): não precisa definir. Não subir para `2025-09-30.clover`
  ou depois sem revisar os leitores de resposta.
- `STRIPE_METER_EVENT_BOOKED_APPOINTMENTS` (padrão vazio): nome do medidor
  (`secretaria_booked_appointment`; soma, cliente em `stripe_customer_id`, valor em `value`).
- `USAGE_METER_DELIVERY_ENABLED` (padrão `false`): liga o envio à Stripe. Lida na subida do serviço.
- `USAGE_METER_SWEEP_SECONDS` (padrão `300`).
- `STRIPE_TRIAL_PERIOD_DAYS` (padrão `0`, já existia): o dono decidiu em 2026-12-09 que não há período de
  teste (`tasks/TASK-115/results/plan4-implementer.md`); manter `0` ou ausente.
- As quatro variáveis novas **não** estão no `.env.example`.

## Ordem de deploy

- **Migrações (`0045`, `0046`) → brain-api → secretarIA.** O brain-api antigo recusa
  `booked_appointments` com `422`.
- **Portão obrigatório:** o `STRIPE_PRICE_MAP` de produção precisa ter `{plano}` **e**
  `{plano}_metered_appointments` para **todos** os planos com secretarIA **antes** de este código entrar no ar.
  Sem isso:
  - checkout da secretarIA (logado, anônimo, add-product) responde `503 price_not_configured:...`;
  - a recriação da assinatura no reinício da janela de teste responde `503`;
  - no webhook, um cadastro **já pago** antes de o mapa ser corrigido **falha** (intent `failed`,
    `subscription_create_failed`, evento confirmado: não há reenvio);
  - no plano anual de conta existente o webhook devolve `503` e a Stripe reenvia (se o mapa for corrigido
    dentro da janela de reenvio dela, a compra se completa).
- **Armadilha no sentido contrário:** o brain-api **antigo** (o que está em produção hoje) **rejeita** as
  chaves novas (`secretaria_anual` e `*_metered_appointments`) em `_parse_price_map`, e aí **toda** a
  cobrança quebra, inclusive PreCheck e o webhook. Portanto o mapa novo e o código novo entram **no mesmo
  deploy**: não reiniciar o serviço antigo com o mapa novo. Num rollback de código, tirar as chaves novas
  junto. (O rollback do banco não é necessário: `0046` é aditiva.)
- **Ligar a entrega:** `USAGE_METER_DELIVERY_ENABLED=true` só depois de o `APPOINTMENT_BILLING_ENABLED` da
  secretarIA estar ligado.
  - O `PLAN_5_STRIPE_AND_RELEASE.md` (Task 5, passo 4) lista a ordem inversa. No código as duas são
    seguras; o dono/controlador deve fechar uma só.
  - Não deixar muito tempo entre os dois: com a entrega desligada as linhas ficam `pending`, e a que passar
    de uns 35 dias vira `too_old` e **nunca é cobrada**.
- Nada migra assinaturas antigas: sem o preço por consulta na assinatura, a consulta fica `skipped`
  (`no_metered_price`).

## A confirmar no sandbox (Plano 5)

- O código de erro da Stripe para `identifier` repetido é um **palpite**
  (`meter_delivery._DUPLICATE_IDENTIFIER_CODES`, com a mensagem como reserva): registrar o erro real.
- A assinatura anual (intervalos mistos) fatura o uso **mensalmente**.
- A Stripe pode repetir um `500` para a mesma chave de idempotência por ~24 h; essas linhas terminam em
  `needs_reconciliation`.
- A versão de API do endpoint de webhook (Dashboard) é `2025-07-30.basil` ou mais nova. Os leitores aceitam
  os dois formatos; reconferir um evento de renovação do PreCheck.

## Nota para o operador

Não há tela: o estado está em `usage_events` (`stripe_status`, `stripe_skip_reason`, `stripe_attempts`,
`stripe_send_started_at`) e nos logs.

Motivos de `skipped` (todos os que o código produz):

- `test_tenant` — clínica de teste (ou clínica inexistente). Nada a fazer.
- `no_customer` — sem cliente na Stripe (cortesia, clínica manual). Nada a fazer.
- `no_metered_price` — a assinatura não tem o preço por consulta (antiga, cancelada, ou sem secretarIA
  paga). Se a clínica **deveria** pagar por consulta, conferir a assinatura e o `STRIPE_PRICE_MAP`.
- `subscription_dead` — assinatura `canceled`. Nada a fazer.
- `in_trial` — consulta dentro do teste grátis. Nada a fazer.
- `too_old` — passou da janela de 35 dias da Stripe (log ERROR `meter_event_too_old`).
- `needs_reconciliation` — houve um envio de resultado desconhecido há mais de 23 h (log ERROR
  `meter_event_needs_reconciliation`).

O que fazer com `needs_reconciliation` e `too_old`:

- **Conferir na Stripe primeiro** (consumo do medidor daquele cliente no período, contra as linhas `sent`).
- `stripe_send_started_at` vazio: nenhum envio ficou em dúvida, a consulta **não** foi cobrada. Cobrar à mão
  ou perdoar é decisão do dono.
- `stripe_send_started_at` preenchido: **pode já ter sido contada**. Só cobrar à mão se a Stripe mostrar que
  não foi. Atenção: hoje `too_old` tem precedência sobre `needs_reconciliation`, então uma linha `too_old`
  também pode estar nesse caso.
- Não voltar a linha para `pending` sem essa conferência: um reenvio depois de 24 h pode cobrar duas vezes.
- Corrigir a causa (chave da Stripe, nome do medidor, rede) antes que as próximas envelheçam.

Linhas ainda `pending`:

- `subscription_inactive` (assinatura incompleta ou pausada) e `meter_not_configured` (falta o nome do
  medidor) são esperas, só no log `meter_event_waiting`.
- Falha de envio: `meter_event_send_failed`, vira ERROR a partir da 10ª tentativa.

Compra do plano anual, logs ERROR que pedem ação:

- `tenant_setup_checkout_blocked` — já havia assinatura viva: **o cartão fica salvo e nada é cobrado**; o
  comprador não é avisado.
- `tenant_setup_checkout_failed` — o campo `reason` diz o motivo; com `other_live_subscription` pode haver
  **duas assinaturas cobrando**.
- `tenant_setup_checkout_without_payment_method` — a Stripe reenvia sozinha.

## Limites conhecidos

- A página de cartão do plano anual (`mode=setup`) não tem **nenhum texto sobre a cobrança**.
- Caminho bloqueado do plano anual: salva o cartão, não cobra, só deixa log ERROR.
- Clínica com produto de cortesia continua `active` depois de a assinatura paga deixar de estar viva, até o
  `customer.subscription.deleted` limpar os preços medidos; nesse intervalo o envio ainda é tentado.
- Fixos no plano **mensal** (`secretaria_basico`):
  - `billing._selection_for_product` (add-product só vende o mensal);
  - `billing._manual_secretaria_plan`;
  - `billing.apply_subscription_state` (combo esperando pagamento e combo de cortesia que volta a ser só
    secretarIA);
  - `services/admin.py::_TEST_TENANT_PLANS` (clínicas de teste do admin).
- Linhas de direito de clínicas combo já existentes guardam a cota antiga do PreCheck (300) até o próximo
  evento de assinatura recalcular.
- `409 usage_event_conflict` e `404 tenant_not_found` valem para **todas** as `feature`, inclusive as antigas
  da secretarIA, que antes recebiam sempre `200`.
- A rota de uso do PreCheck (`POST /internal/precheck/usage-events`) passa pelo mesmo `record_usage`: pode
  responder `409` (e, em tese, `404 tenant_not_found`; antes disso ela já responde
  `404 entitlement_not_found`). O OpenAPI dela não declara o `409`.
- Com a entrega ligada, `POST /internal/usage-events` espera uma chamada à Stripe (até
  `STRIPE_TIMEOUT_SECONDS`) antes de responder; se quem chamou desistir, o reenvio devolve
  `recorded: false`.
- Cadastro anônimo: clicar de novo com a sessão ainda aberta devolve a mesma URL e **não** renova
  `last_activity_at` do lead (o "abandonado" conta desde a criação da sessão).

## Itens em aberto do SPEC (§10) que tocam a cobrança

- Horário liberado e não reaproveitado **é cobrado** (a consulta continua de pé); a regra é aplicada pela
  secretarIA, o brain-api só entrega o que recebe.
- O combo mantém os extras atuais (`reactivation_pack`, `verified_identity`).
- Cupom de cortesia conta como `subscribed` no lead; sem cliente na Stripe, nunca há cobrança por consulta.
- Fora do escopo: trocar assinatura viva entre mensal, anual e combo.

## Validação

- `uv run ruff check src tests`: 9 erros, todos anteriores a esta tarefa (linha de base).
- Última suíte completa registrada antes das mudanças de entrega: 2244 passed / 33 skipped (em `c6064f3`).
  A suíte completa no estado final é rodada pelo controlador.
- Nada foi provado contra Stripe real nem Postgres (a suíte usa SQLite).

## Pendências

- Revisão final (Task 10) e as confirmações de sandbox do Plano 5.
- Push e deploy: só a pedido explícito do dono, na ordem acima.

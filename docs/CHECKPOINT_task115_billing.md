# CHECKPOINT — TASK-115 (Plano 2): cobrança por consulta e plano anual (brain-api)

## Estado

- **LOCAL**, branch `task/TASK-115-billing` (worktree `C:\TECH\BRAIN-worktrees\TASK-115\brain-api-billing`),
  base `437c451` (topo do Plano 1). Commits de código `960f251`..`ee373a9` + o commit de documentação +
  as correções da revisão final (`tasks/TASK-115/REVIEW_PLAN_2.md`: H1, M1, M2, M3, L1, segurança m1/m2).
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
- Correções da revisão final — `billing.has_non_monthly_item` (recusa no add-product e no
  `upgrade_precheck_plan`), `billing.redact_stripe_message` (logs de erro da Stripe), unicidade do preço por
  consulta em `billing._parse_price_map`, log ERROR em `billing._apply_tenant_setup_checkout`,
  `meter_delivery.deliver_one` (`needs_reconciliation` acima de `too_old`; WARNING em `no_metered_price`),
  `.env.example` e comentário de `config.py`.

## Variáveis que o dono configura à mão (nomes; padrões de `config.py`)

- `STRIPE_PRICE_MAP` (padrão `{}`): para a secretarIA são seis chaves — `secretaria_basico`,
  `secretaria_basico_metered_appointments`, `secretaria_anual`, `secretaria_anual_metered_appointments`,
  `complete_clinic_combo`, `complete_clinic_combo_metered_appointments`. **Acrescentar** às que já existem;
  não apagar as do PreCheck. Cada preço `*_metered_appointments` tem de ser **único** no mapa (não pode
  repetir o de nenhuma outra chave): se repetir, o serviço recusa o mapa inteiro e a cobrança toda para.
- `STRIPE_API_VERSION` (padrão `2025-07-30.basil`): não precisa definir. Não subir para `2025-09-30.clover`
  ou depois sem revisar os leitores de resposta.
- `STRIPE_METER_EVENT_BOOKED_APPOINTMENTS` (padrão vazio): nome do medidor
  (`secretaria_booked_appointment`; soma, cliente em `stripe_customer_id`, valor em `value`).
- `USAGE_METER_DELIVERY_ENABLED` (padrão `false`): liga o envio à Stripe. Lida na subida do serviço.
- `USAGE_METER_SWEEP_SECONDS` (padrão `300`).
- `STRIPE_TRIAL_PERIOD_DAYS` (padrão `0`, já existia): o dono decidiu em 2026-12-09 que não há período de
  teste (`tasks/TASK-115/results/plan4-implementer.md`); manter `0` ou ausente.
- As quatro variáveis novas estão no `.env.example` (nomes e padrões, sem valores reais).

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
    de uns 35 dias sem nunca ter sido enviada vira `too_old` e **nunca é cobrada**.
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
- O Checkout em `mode=subscription` aceita `subscription_data[billing_mode][type]=flexible` nessa versão
  (se recusar, todo checkout mensal logado responde `502`).
- A prévia do add-product da secretarIA (item fixo + item por consulta, `always_invoice`) não cai em
  `preview_unavailable`.
- Adicionar o PreCheck a uma assinatura **anual**: hoje recusado com `409 subscription_shape_unsupported`;
  medir prévia e cobrança no sandbox antes de liberar.
- Relatórios de erro do medidor (Dashboard): um `2xx` em `/v1/billing/meter_events` **não** quer dizer
  cobrado — a Stripe valida o cliente depois.
- O Billing Portal **não** pode oferecer troca de plano (mensal/anual/combo): passaria por fora das regras.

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
- `too_old` — passou da janela de 35 dias da Stripe **sem nenhum envio em dúvida** (log ERROR
  `meter_event_too_old`).
- `needs_reconciliation` — houve um envio de resultado desconhecido (sem resposta da Stripe) e: ou ele tem
  mais de 23 h, ou a linha passou dos 35 dias (log ERROR `meter_event_needs_reconciliation`). Uma linha
  com envio em dúvida **nunca** fica como `too_old`.

`no_metered_price` numa clínica com secretarIA ligada e `active` sai como WARNING
`meter_event_no_metered_price` (ela deveria ser cobrada por consulta: conferir o `STRIPE_PRICE_MAP`); nos
outros casos é INFO `meter_event_skipped`.

O que fazer com `needs_reconciliation` e `too_old`:

- **Conferir na Stripe primeiro** (consumo do medidor daquele cliente no período, contra as linhas `sent`).
- `too_old` (`stripe_send_started_at` vazio): nenhum envio ficou em dúvida. Mesmo assim, conferir na
  Stripe antes de cobrar à mão ou perdoar (decisão do dono).
- `needs_reconciliation` (`stripe_send_started_at` preenchido): **pode já ter sido contada**. Só cobrar à
  mão se a Stripe mostrar que não foi.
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
- `tenant_setup_subscription_incomplete` — a assinatura foi criada (ou reaproveitada) mas não está
  `active`: a primeira fatura pediu autenticação do banco ou foi recusada. Nada é liberado, mas o comprador
  já viu a página de sucesso; alguém precisa contatá-lo (a solução de tela fica para o Plano 5).

Outros logs novos: `precheck_upgrade_refused` e `billing_add_product_refused` com
`reason=subscription_shape_unsupported` (WARNING) — clínica com assinatura anual tentou subir de faixa do
PreCheck ou adicionar produto: é "fale conosco". Os logs `stripe_api_error` mascaram ids da Stripe e e-mails
na mensagem de erro.

## Plano anual: primeira cobrança não concluída (implementado em 2026-12-10, só local)

**O problema.** O plano anual grava o cartão e a assinatura nasce no webhook. Se a primeira cobrança é
recusada ou pede confirmação do banco, a assinatura fica `incomplete` por 23 h (depois vira
`incomplete_expired` e a fatura é anulada) e quem comprou não era avisado.

**Escolha do dono:** e-mail **e** aviso na tela de cobrança, os dois levando à página de pagamento da Stripe
(`hosted_invoice_url`). Vale para clínica existente e cadastro novo.

**O que entrou onde** (`services/pending_payment.py`; nada é gravado no banco, tudo é lido da Stripe):

- `read_pending_payment` — aviso da tela (`GET /billing/pending-payment`) e do e-mail. Falha da Stripe = sem
  aviso. Só consulta a Stripe se há `stripe_subscription_id`, o status não é `canceled` e a clínica não está
  paga (ativa sem cortesia).
- `is_pending` — trava de segunda compra: `POST /billing/checkout` responde `409 payment_pending`, e uma
  segunda sessão de cartão concluída não cria assinatura (`reason=payment_pending`). Falha da Stripe = `502`.
  Assinatura que a Stripe não conhece (`404`) não trava.
- `notify_managers` — e-mail `first_charge_pending` aos gestores, depois do commit; clínica de teste não recebe.
  Nunca derruba o webhook (e não faz `rollback`, que expiraria as linhas de quem chamou).
- `services/billing.py`: `invoice.payment_failed` com `billing_reason=subscription_create` não marca
  `past_due`; assinaturas criadas por nós levam `payment_settings[save_default_payment_method]=on_subscription`
  (`SAVE_PAYING_CARD`), senão o cartão recusado continuaria sendo o cobrado depois; e
  `incomplete_expired` em clínica com cortesia limpa o `stripe_subscription_id` (senão ela nunca mais compraria).

**Limites deste trecho:**

- Se a leitura da fatura falhar logo após criar a assinatura, o e-mail daquela compra não sai (o aviso na
  tela continua aparecendo).
- Uma aba de checkout **mensal** aberta antes de a cobrança anual ficar pendente ainda pode ser paga: dá para
  ficar com as duas se a fatura anual também for paga dentro das 23 h.
- Para cortesia, durante as 23 h o checkout responde `has_active_subscription` em vez de `payment_pending`.
- Confirmar no sandbox (Plano 5): pagamento pela página da fatura liga o plano; o cartão usado vira o padrão
  da assinatura; a expiração chega como `customer.subscription.updated`.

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
- Assinatura com item anual: add-product e subida de faixa do PreCheck respondem
  `409 subscription_shape_unsupported` (atendimento manual) até o Plano 5 provar o comportamento.
- Dois links de pagamento de assinatura ainda podem ficar abertos ao mesmo tempo (ver "Cobrança em
  dobro"): quem paga o segundo é cobrado uma vez nele e precisa de **reembolso manual**.

## Cobrança em dobro (correções de 2026-12-10, branch `task/TASK-115-double-charge`)

Duas falhas anteriores à TASK-115, achadas na revisão do Plano 2. LOCAL, sem push/deploy.

- **Recarga do PreCheck** (`billing.create_precheck_topup_checkout_session`): agora tem chave de
  idempotência (clínica + nº de recargas já creditadas + hora + conteúdo). Duas abas ou um reenvio recebem
  a **mesma** página de pagamento; depois que a recarga é creditada, a próxima compra abre uma nova.
  Quantidades diferentes abrem páginas diferentes. A virada de hora também abre outra: é o que limita por
  quanto tempo a Stripe repete um erro guardado na chave.
- **Duas assinaturas** (`billing._cancel_if_duplicate_checkout`): quando um checkout mensal pago chega e a
  clínica já tem outra assinatura viva **na Stripe**, a nova é cancelada na hora e a linha não muda. Log
  ERROR `duplicate_subscription_canceled` (`subscription_id` = a cancelada, `kept_subscription_id`):
  **reembolsar à mão o primeiro pagamento da cancelada** — o cancelamento só para as renovações.
- **Ordem inversa** (`billing._apply_tenant_setup_checkout`): o anual agora também pergunta à Stripe se a
  assinatura já ligada está viva (`billing._linked_subscription_is_live`), porque o status local pode ainda
  não ter sido atualizado; se estiver, nada é cobrado (`tenant_setup_checkout_blocked`).
- **Avisos fora de ordem:** um `customer.subscription.created/updated` de OUTRO id, com o status local ainda
  não vivo, só assume a linha se a assinatura ligada não estiver viva na Stripe — senão o segundo pagamento
  passaria despercebido. Um id que a Stripe não conhece (resto de chaves de teste) conta como morto.
- Fora daqui: invalidar o link de pagamento antigo ao abrir um novo (evitaria até o primeiro pagamento em
  dobro; exige guardar o id da sessão ou criar o cliente na Stripe antes do checkout).
- Sandbox (Plano 5): confirmar o `DELETE /v1/subscriptions/{id}` e a repetição da recarga com a mesma chave.

## Reassinar depois de cancelar (2026-12-10, branch `task/TASK-115-resubscribe`)

- **Erro (anterior à TASK-115, também na `main` em `b8acbf5`):** se o `checkout.session.completed` chegava antes
  dos avisos da assinatura nova, a linha ficava com o id novo e o status `canceled` da anterior; a trava contra
  avisos atrasados descartava então **todos** os avisos da nova. A clínica pagava e não recebia nada.
- **Correção** (`billing.apply_stripe_event`): `canceled` com o mesmo id só descarta o aviso se a linha já
  aplicou algum aviso daquela assinatura, ou se a Stripe não a reporta viva
  (`billing._linked_subscription_is_live`). Assinatura excluída continua barrada pelo registro de exclusão.
- **Clínica que já ficou presa:** volta sozinha no próximo `customer.subscription.updated` (renovação ou
  qualquer alteração na assinatura). Reenviar o aviso antigo pela Stripe não adianta (id já processado).
- **A correção não está na `main`:** vai junto com a TASK-115, ou precisa ser levada à parte.
- Testes: `tests/test_billing_resubscribe.py`.

## Itens em aberto do SPEC (§10) que tocam a cobrança

- Horário liberado e não reaproveitado **é cobrado** (a consulta continua de pé); a regra é aplicada pela
  secretarIA, o brain-api só entrega o que recebe.
- O combo mantém os extras atuais (`reactivation_pack`, `verified_identity`).
- Cupom de cortesia conta como `subscribed` no lead; sem cliente na Stripe, nunca há cobrança por consulta.
- Fora do escopo: trocar assinatura viva entre mensal, anual e combo.

## Validação

- `uv run ruff check src tests`: 9 erros, todos anteriores a esta tarefa (linha de base).
- Última suíte completa registrada antes das mudanças de entrega: 2244 passed / 33 skipped (em `c6064f3`).
  A suíte completa no estado final é rodada pelo controlador. Correções da revisão final: arquivos focados
  de cobrança (`test_task115_*`, `test_billing*`, `test_test_window_add_product`, `test_precheck_billing`,
  `test_usage_events`) 520 passed / 1 skipped.
- Nada foi provado contra Stripe real nem Postgres (a suíte usa SQLite).

## Pendências

- Revisão final (Task 10) e as confirmações de sandbox do Plano 5.
- Push e deploy: só a pedido explícito do dono, na ordem acima.

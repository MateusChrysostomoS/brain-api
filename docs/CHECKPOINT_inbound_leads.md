# CHECKPOINT — TASK-115 (Plano 1): leads de entrada do cadastro público (brain-api)

Estado: **LOCAL**, branch `task/TASK-115-leads` (worktree `C:\TECH\BRAIN-worktrees\TASK-115\brain-api`,
base `main` `b8acbf5`). Commits de código `1d3d217`..`b551feb` + o commit de documentação deste
arquivo. **Sem push, sem deploy.** Contrato: `CONTRACTS.md` §6.6a (tabela), §7 (`SIGNUP_CODE_*`),
§11.5 (rotas do admin), §15.1 e §15.3 (cadastro). Frontend que consome: brain-frontend
`/admin/inbound` (Plano 4, outro repo).

## O que é

Quem prova um e-mail no cadastro público deixa uma linha em `inbound_leads` (uma por e-mail), que
acompanha até onde a pessoa chegou: `verified` → `checkout_started` → `subscribed` → `paid`, ou
`lost`. O time vê a lista no admin, filtra os que largaram (`abandoned`) e marca o que fez
(`contact_status`). Junto, esta tarefa fechou duas brechas do mesmo caminho: teto persistido no envio
do código de e-mail e chave de idempotência no checkout anônimo.

## O que entrou onde

| Commit | Onde (âncoras estáveis) | O quê |
|---|---|---|
| `1d3d217` | `migrations/versions/0045_inbound_leads.py`, `models/inbound_lead.py::InboundLead` | Tabela `inbound_leads` (aditiva, reversível), `email` único, `tenant_id` com `ON DELETE SET NULL`, índices `ix_inbound_leads_tenant_id` e `ix_inbound_leads_stage_activity` |
| `32073ec`, `078be8d` | `services/inbound_leads.py` (`can_advance`, `record_verified`, `mark_checkout_started`, `mark_subscribed`, `mark_paid`, `mark_lost`, `on_stripe_event`, `record_privacy_acceptance`, `_fail_soft`) | Máquina de estágios e todos os escritores. Um escritor nunca derruba quem o chamou |
| `2d67d87` | `api/public_signup.py::request_signup_email_code`, `core/ratelimit.py::PersistentWindowLimiter`, `config.py` (`SIGNUP_CODE_*`), `services/signup.py::create_checkout_session_for_intent` | Tetos persistidos no envio do código e chave de idempotência do checkout anônimo |
| `8f2bea9` | `api/public_signup.py::register_signup` e `redeem_courtesy_coupon`, `api/billing.py::privacy_acceptance`, `schemas/billing.py::PrivacyAcceptanceIn` | O cadastro grava o lead; aceite de privacidade depois de assinar |
| `c3ed0af` | `services/billing.py::apply_stripe_event` | O webhook do Stripe leva o lead a `subscribed` / `paid` / `lost` |
| `2659a7b` | `services/billing.py` (ramo do cadastro), `services/inbound_leads.py::_fail_soft` | Ordem do `mark_subscribed` e sessão envenenada (ver "Decisões") |
| `b551feb` | `api/admin.py` (`list_inbound_leads`, `patch_inbound_lead`, `delete_inbound_lead`), `schemas/admin.py`, `services/admin.py::delete_tenant` | Rotas do admin; apagar a clínica solta o lead (`tenant_id` → NULL) |

Quem escreve lead (e só estes pontos): `register_signup` (`record_verified`) e
`redeem_courtesy_coupon` (`mark_subscribed`); `create_checkout_session_for_intent`
(`mark_checkout_started`); o webhook em `services/billing.py` (`mark_subscribed` e `on_stripe_event`,
que chama `mark_paid` / `mark_lost`); e `POST /billing/privacy-acceptance`
(`record_privacy_acceptance`). As ações do admin (`set_contact_status`, `delete_lead`) não são
fail-soft: o admin quer ver o erro.

## Regras do funil

- Só anda para a frente: `verified` → `checkout_started` → `subscribed` → `paid`. Escrita que não
  avança é ignorada (mas ainda atualiza `last_activity_at`).
- `lost` sai de `verified`, `checkout_started` ou `subscribed`; nunca de `paid` e nunca depois que
  `first_paid_at` existe. De `lost` só se volta para `subscribed`/`paid` (reassinatura).
- `abandoned` não é gravado: é `verified` ou `checkout_started` parado há 24 h ou mais
  (`last_activity_at`). O filtro `abandoned` da lista é o mesmo cálculo em SQL.
- `paid` só com `invoice.paid` de valor maior que zero (fatura de teste grátis tem valor zero).
- `lost` só com `customer.subscription.deleted` cujo resultado na clínica é `canceled`.
- Quem não tem lead (conta que compra outra clínica, clínica criada pelo admin) é ignorado por todo
  escritor, assim como `tenant_id` nulo.

## Decisões tomadas por este plano (o spec não dizia)

1. **Cortesia** ativa o lead como `subscribed` (é uma ativação) e nunca vira `paid` nem `lost` pelo
   Stripe; o registro é feito depois do provisionamento dos produtos.
2. **Lead `lost` que verifica de novo** (só possível depois que o admin apagou a conta antiga) volta
   a `verified`; **`lost` que reassina** vai a `subscribed`/`paid`.
3. **`consent_at` é nulo** até o comprador aceitar depois de assinar (decisão do dono). O aceite
   guarda só o primeiro (`consent_at IS NULL` no UPDATE).
4. **`DELETE /admin/inbound-leads/{id}`** apaga só a linha do lead. Os dados do próprio cadastro
   (`signup_intents`, usuário) seguem o fluxo de LGPD já existente.
5. **`abandoned` usa `last_activity_at`**, que todo escritor aceito atualiza, inclusive um segundo
   clique em "ir para o pagamento".
6. **Webhook do cadastro:** o `mark_subscribed` passou a rodar **antes** de
   `ensure_products_provisioned`. Nada reentrega esse ramo, e o provisionamento é rede lenta que pode
   envenenar ou sobreviver à sessão; com o lead primeiro, uma falha ali não perde o lead.
7. **`_fail_soft` desfaz (rollback) uma sessão já envenenada** pelo chamador antes de escrever, em vez
   de perder o lead junto com o trabalho que já estava perdido.
8. **Escritor sem tenant não faz nada** (`tenant_id=None`): `== None` casaria com todos os leads cujas
   clínicas foram apagadas.
9. **Escritor faz commit na sessão do chamador**, então é chamado por último, depois do commit do
   chamador, com os valores já copiados para variáveis locais (um commit que falha expira os objetos).
10. **Versão da política** (`version` do aceite) é validada só pelo formato `AAAA-MM-DD`; a API não
    sabe quais datas são versões reais.
11. **Teto por e-mail é silencioso** (mesmo `202`, sem e-mail); o teto por IP responde `429`. Detalhes
    em `CONTRACTS.md` §15.3.

## Antes de publicar: TRUSTED_PROXY_CIDRS (portão de deploy)

O teto por IP do envio do código (`SIGNUP_CODE_IP_MAX_PER_HOUR`=20, `SIGNUP_CODE_IP_MAX_PER_DAY`=60)
só separa uma pessoa da outra se `TRUSTED_PROXY_CIDRS` estiver certo em produção
(ver `docs/CHECKPOINT_TASK098_tetos_seguranca.md` e `docs/CHECKPOINT_auditoria_seguranca_20261127.md`).
Se não estiver, **todo cadastro do site inteiro divide o mesmo teto por IP**: 20 códigos por hora e 60
por dia para todo mundo, e o resto toma `429`.

Atenção: o checkpoint da TASK-098 diz que o padrão do código já cobre as redes privadas. **O código
atual não confere**: `config.py` tem `TRUSTED_PROXY_CIDRS: str = ""` e o `.env.example` também vem
vazio, e vazio significa "só vale o endereço TCP direto", que atrás do proxy é o do próprio proxy. A
variável precisa estar definida no Easypanel. O dono configura variáveis à mão; nenhum agente lê o
ambiente, então **isto não foi conferido em produção**.

Se não der para confirmar o valor antes do deploy, suba `SIGNUP_CODE_IP_MAX_PER_HOUR` e
`SIGNUP_CODE_IP_MAX_PER_DAY` (ou ponha `0`, que desliga a janela) só para este deploy. O teto por
e-mail (`SIGNUP_CODE_EMAIL_MAX_PER_HOUR`=5, `_PER_DAY`=10) não depende de IP.

## Ordem de deploy

1. `alembic upgrade head` até `0045_inbound_leads` (aditiva; o código antigo nunca mapeia a tabela, então
   o rollback de código é seguro).
2. brain-api (esta branch).
3. brain-frontend `/admin/inbound` (Plano 4) e o aceite de privacidade do comprador.

A migração vai **antes**: o brain-api novo escreve na tabela. Nenhum push nem deploy foi feito.

## O que o frontend precisa saber

- `POST /billing/privacy-acceptance` devolve `204` mesmo quando a clínica não tem lead ou a escrita
  falhou, e `403` para clínica de teste e para quem não gerencia a cobrança. O frontend deve tratar
  **qualquer resposta que não seja `204` como não bloqueante**: o comprador nunca fica preso nisso.
- `abandoned` **ignora `contact_status`**: um lead já contatado ou descartado continua
  `abandoned: true`. Para "largou e ainda não foi tratado", o frontend combina os dois filtros.
- `DELETE` é irreversível. `PATCH` só mexe em `contact_status` e não renova `last_activity_at`.
- `tenant_id` fica `null` quando a clínica foi apagada; `consent_*` ficam `null` até o aceite.

## Limites conhecidos (ditos sem rodeio)

- **Processo morto entre o commit do webhook e a escrita do lead:** pode deixar um cliente em período
  de teste como `checkout_started`. Uma rede de proteção seria tirar de "abandonado" todo lead cuja
  clínica já tem direito ativo; não foi feita.
- **`abandoned` ignora `contact_status`** (acima).
- **Chave fixa do checkout anônimo:** um erro do Stripe devolvido para aquele pedido exato é repetido
  por cerca de 24 h (o Stripe guarda a chave esse tempo). Mudar qualquer parâmetro muda a chave.
- **`security_rate_events`:** as linhas de IPs e e-mails que aparecem uma vez só nunca são podadas
  (a poda do limitador só limpa a chave que está sendo consultada).
- **Exclusão antes da ativação:** uma assinatura apagada antes de a clínica ser ativada pode terminar
  com a clínica cancelada e o lead `subscribed`.
- **Reassinatura por `customer.subscription.created`:** um lead `lost` que reassina por esse evento
  continua `lost` até a primeira fatura cobrada (`invoice.paid` > 0).
- **Cortesia** marca `subscribed` depois do provisionamento (decisão 1), ao contrário do webhook, que
  marca antes: uma queda do processo entre os dois passos deixa o lead sem marcar.
- **Versão da política** só tem o formato validado (decisão 10).
- **Aceite de privacidade** devolve `204` mesmo se a escrita falhar, e `403` para clínica de teste e
  para quem não é gestor da cobrança.

## Validação

Suíte completa do brain-api (`uv run python -m pytest -q -p no:cacheprovider`) na branch: **2175 passed,
33 skipped, 0 falhas** (33 min 52 s). Referência em `b8acbf5`: 2114 passed / 33 skipped; os 61 a mais são
os testes novos da tarefa (`test_inbound_leads_*`, `test_admin_inbound_leads`,
`test_migration_0045_inbound_leads`, `test_signup_security_ceilings`).

`ruff check` e `ruff format --check` nos `.py` alterados contra `b8acbf5`: limpos nos arquivos novos e nos
testes. Sobram só pendências que já existiam em `b8acbf5`: E501 em `config.py` (comentário de
`BRAIN_MESSAGE_PUBLIC_URL`) e `format` em `config.py`, `services/billing.py`, `services/signup.py` e
`tests/conftest.py` (mesma quantidade de trechos que o arquivo em `b8acbf5`; não foram reformatados).

Não provado: nada rodou contra Stripe real nem contra Postgres de produção (a suíte usa SQLite); a
confirmação de `TRUSTED_PROXY_CIDRS` em produção está pendente.

## Pendências

- Confirmar `TRUSTED_PROXY_CIDRS` em produção (portão acima) ou afrouxar os dois tetos por IP no deploy.
- Plano 4 (brain-frontend `/admin/inbound`) e a tela do aceite de privacidade.
- Revisão cruzada e registro em `tasks/TASK-115/`.
- Push e deploy: só a pedido explícito do dono, na ordem acima.

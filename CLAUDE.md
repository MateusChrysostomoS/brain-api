# brain-api

TASK-124 (2026-12-14, LOCAL, branch `task/TASK-124-equipe-remocao`, sem push/deploy): Equipe — `DELETE /doctor/team/{user_id}` remove a pessoa da clínica (lápide em `users`, migração `0050`) e cancela convite pendente; `TeamMember.has_entered` (quem ainda não entrou fica fora da grade); revogar/devolver acesso avisam a secretarIA (`PUT /internal/tenants/{id}/professionals/{id}/active`) para esconder/mostrar o médico ao paciente, falhando fechado (`502 secretaria_unavailable`); leituras internas ignoram revogados/removidos. Ordem de deploy: migração `0050` → secretarIA (só a API) → brain-api → Portal: [checkpoint](docs/CHECKPOINT_equipe_remocao.md). Contrato em `CONTRACTS.md` (seção TASK-124).

TASK-115 Plano 2 (2026-12-09): secretarIA passa a preço fixo + preço por consulta marcada, plano anual `secretaria_anual`, combo com PreCheck Basic, entrega de `booked_appointments` ao medidor da Stripe (migração `0046`). LOCAL na branch `task/TASK-115-billing`, sem push/deploy; **o `STRIPE_PRICE_MAP` com as chaves novas e este código entram no mesmo deploy** (o código antigo recusa as chaves; o novo exige): [checkpoint](docs/CHECKPOINT_task115_billing.md). Contrato em `CONTRACTS.md` §12.2, §13.3 e §13.7.

TASK-115 (2026-12-07): leads de entrada do cadastro público — tabela `inbound_leads` (migração `0045`), rotas `GET/PATCH/DELETE /admin/inbound-leads`, `POST /billing/privacy-acceptance`, tetos persistidos no envio do código de e-mail e chave de idempotência no checkout anônimo. LOCAL na branch `task/TASK-115-leads`, sem push/deploy; migração antes do código, e **confirmar `TRUSTED_PROXY_CIDRS` em produção antes de publicar**: [checkpoint](docs/CHECKPOINT_inbound_leads.md). Contrato em `CONTRACTS.md` §6.6a, §11.5 e §15.3.

TASK-113 (2026-12-05): conta do paciente no Portal — `GET /patient-access/account`, `PATCH .../account/name`, troca de e-mail em dois passos (`POST .../account/email/request-code` + `PATCH .../account/email`, código no novo endereço com escopo da conta) e `GET /patient-access/consultation-history` (token da clínica). LOCAL, sem migração, sem deploy; secretarIA (A1/A2) vai ANTES: `docs/PORTAL_MESSAGING_API.md`, seção "Conta do paciente e histórico de consultas".

TASK-093 Plano 3 (2026-11-24): `POST /internal/tenants/{id}/whatsapp-connected` — a secretarIA avisa que conectou o WhatsApp pelo caminho novo; reusa a lógica "virou conectado" (`onboarding_sync.mark_whatsapp_connected`, extraída de `post_attempt`), idempotente. LOCAL, sem migração, sem deploy; esta rota vai ANTES da secretarIA: [checkpoint](docs/CHECKPOINT_whatsapp_backend.md). Contrato em `CONTRACTS.md` §16.5.

TASK-083 (2026-11-13): `GET /internal/tenants/{id}/professional-accounts` → lista nua `[{professional_id, account_id}]` só de vínculos aceitos e ativos (pendente/revogado/conta desativada ficam de fora); a secretarIA usa para dividir a agenda da mesma pessoa entre clínicas. LOCAL, sem migração, sem deploy; esta rota vai ANTES da secretarIA: [checkpoint](docs/CHECKPOINT_agenda_multi_unidades.md) (feature completa: `secretarIA/docs/CHECKPOINT_agenda_multi_unidades.md`). Contrato em `CONTRACTS.md` §16.6.

Planejamento out-of-MVP (2026-10-21): [ordem e prompts das sessões](../z_prompts/PROMPT_OUT_OF_MVP_ORDEM_SESSOES.md) — sessões 02 e 06; aceite integrado 08. Planejado em 2026-10-21 e hoje EXECUTADO na maior parte (em `main` desde 2026-10-27); o roteiro fica como histórico, sessões sequenciais em worktrees de tarefa. Continuidade central em `../tasks/TASK-066/CONTINUACAO_OUT_OF_MVP.md`.

Separação de produtos (2026-10-19, decisão do fundador: "secretarIA e PreCheck compartilham o Portal e nada mais"): a perna Portal do `POST /internal/precheck-handoff` fica desligada por padrão (`PORTAL_PRECHECK_HANDOFF_ENABLED=false` → `403 precheck_portal_handoff_disabled`, nada vai ao PreCheck); WhatsApp intacto. Contrato em `CONTRACTS.md` §12.3.2 e `docs/PORTAL_MESSAGING_API.md` §8.6. Par no Brain-Message-Frontend. Branch `fix/portal-product-separation`, sem deploy, sem migração.

Planejamento 2026-10-13: [equipe, conta multi-clínica e clínica própria](../z_prompts/ROTEIRO_EQUIPE_CONTA_MULTI_CLINICA.md), prompts 1/2/4 e contrato de 3. Planejado em 2026-10-13 e hoje EXECUTADO (conta única multi-clínica, criação de clínica com conta existente — TASK-062/065, em `main`); o roteiro fica como histórico.

Roteiro revisado após TASK-056: manter recuperação por código/mailer próprio; fase 1 antes de 2/3 paralelas com ownership isolado; fase 4 após consolidação. Sem correção de produto nesta revisão de prompts.

TASK-055: bases públicas únicas e rotas derivadas; configuração por serviço em [URLs públicas](docs/CHECKPOINT_urls_publicas.md). Commit e push para origin/main autorizados; sem deploy manual.

Continuação TASK-055: convite médico preserva recusas de plano que viravam 502; teste reproduziu o defeito, correção revisada. A causa da tentativa real ainda depende de logs: [checkpoint](docs/CHECKPOINT_convite_medico_502.md).

TASK-054: equipe e primeiro acesso com senha temporária; implementação local, sem publicação: [checkpoint](docs/CHECKPOINT_equipe_primeiro_acesso.md).

TASK-067 s06 (TASK-052 Task 16): `GET /internal/tenants/{id}/staff-roles` → papéis distintos dos membros ATIVOS (`services/team.active_staff_roles`), 404 para clínica desconhecida; consumidor: secretarIA `services/brain_staff.py` (prazo da liberação com sinal pago). Contrato em `CONTRACTS.md` (tabela do `professional-emails`). LOCAL, sem publicação.

Plano preparado (2026-10-08): [avisos ao médico, entrada por lembrete e QA R6](../z_prompts/PROMPT_CORRECAO_EMAIL_MEDICO_ENTRADA_LEMBRETE_R6.md). Participação condicional do gateway na propagação do contexto/autenticação; nenhuma correção aplicada nesta rodada.

## Plano preparado — TASK-036

- [Vínculo PreCheck e estabilidade Brain-Message](../z_prompts/PROMPT_BRAIN_MESSAGE_PRECHECK_VINCULO_E_ESTABILIDADE.md): resposta 409 confirmada; conferir identidade/tenant, reparar vínculo e validar os produtos preservando P2a. PLANEJADO; nenhum reparo/deploy realizado por esta sessão.

## Documentação

`docs/` é a fonte de verdade deste repo. Regra geral de quando/como atualizar (CHECKPOINT,
âncoras estáveis) em `AI_WORKFLOW.md` — aqui só o que diverge, se houver.

O contrato de integração do canal Brain-Message (envio/recebimento entre produtos, autenticação
`/internal/brain-message/*`, anexos, erros) está em `docs/PORTAL_MESSAGING_API.md` — mantenha em
dia ao mudar este lado do contrato.

O estado de assinatura por família (uma assinatura com PreCheck e secretarIA, cortesia + compra,
`POST /billing/add-product`) está em `docs/CHECKPOINT_billing_add_product.md`. Leia antes de mudar
`services/billing.py::apply_subscription_state`, `catalog.compose_entitlement_state` ou leitores de
`Entitlement.plan`.

Guarda 409 `has_active_subscription` em `POST /billing/checkout` (TASK B, 2026-09-29,
`services/billing.py::checkout_block_reason`; temporário até a TASK C): decisões, provas e pendências em
`Brain-Message-Frontend/docs/CHECKPOINT_brain_message_link_compra.md`.

`docs/CHECKPOINT_hub_token_agenda_scope.md` — TASK-044: a introspecção do hub token responde
`agenda_scope` ("clinic" | "own", lido ao vivo do usuário) para a secretarIA aplicar quem vê a
agenda inteira; local, não deployado; deploy ANTES da secretarIA R7.

## Prompts pendentes

- `z_prompts/PROMPT_BRAIN_ADMIN_TEST_TENANT_1_BRAIN_API.md` (raiz de BRAIN, gerado 2026-09-24
  via `/prompt-generator`) — parte 1/2: endpoint novo `POST /admin/tenants` pra criar clínicas de
  teste (tenant + entitlement + usuário dono/gestor na mesma chamada) sem depender do Stripe.
  Hoje não existe NENHUM jeito de criar um tenant pelo admin — o único criador de `Tenant` no
  repo é `services/signup.py::register_signup` (fluxo público pago). Decisões já fechadas com o
  dono: tenant+usuário na mesma chamada; produtos (secretaria/precheck) são escolhidos pelo
  admin, não sempre os dois; nasce `status="active"` pronto pra uso. Como a imunidade ao Stripe é
  automática (entitlements nunca fazem leitura live do Stripe, só o webhook escreve, e só em
  tenants com `stripe_customer_id`), não precisa de lógica de bypass — só nunca setar esse id.
  Conectado com o item abaixo: o endpoint novo já nasce chamando as pontes de provisionamento.
  Parte 2 é `..._2_BRAIN_FRONTEND.md`, no `brain-frontend`. **EXECUTADO 2026-09-24 — BUILT, não
  commitado, não deployado, sem migração.** `services/admin.py::create_tenant`: plano real do
  catálogo por conjunto de produtos (`_TEST_TENANT_PLANS`), dono `manager`, pontes pós-commit.
  Depende do helper de pontes (item abaixo, também sem commit) — commitar/deployar juntos.
  Contrato HTTP pra parte 2 e decisões em `docs/CHECKPOINT_admin_test_tenant.md`.
  **Emenda 2026-09-25:** migração `0025_tenant_is_test` (não aplicada); clínica de teste recebe
  403 `test_tenant_billing_disabled` nas 4 rotas Stripe de `/billing` e o webhook a ignora.
  Deploy: `alembic upgrade head` → brain-api. **TEMPORÁRIO: remover endpoint + coluna ANTES do
  lançamento real** (pedido do dono; checklist ordenado no fim do CHECKPOINT).
- `z_prompts/PROMPT_BRAIN_API_SECRETARIA_PROVISIONING_GAP.md` (raiz de BRAIN, gerado 2026-09-24
  via `/prompt-generator`, a partir do bug ao vivo que motivou o fix de `brain_message_enabled`
  abaixo) — `services/onboarding_sync.py::ensure_secretaria_provisioned`/
  `ensure_precheck_provisioned` (as pontes fail-soft/idempotentes que criam a linha do tenant na
  secretarIA/PreCheck) só são chamadas em 2-3 lugares (webhook Stripe, `/doctor/onboarding`,
  cupom de cortesia — e este último só chama a do PreCheck, não a da secretarIA, uma assimetria já
  identificada em `api/public_signup.py:225-232`); qualquer clínica ativada por outro caminho
  fica 404 no Brain-Message até alguém visitar `/app/onboarding` manualmente. Pedido do dono:
  "let's make this other way work too" — fechar a lacuna em todos os caminhos de ativação, não só
  nesse um caso. **EXECUTADO 2026-09-24 — BUILT, não commitado, não deployado, sem migração.**
  Helper `onboarding_sync.ensure_products_provisioned` chamado pós-commit na cortesia, no `PATCH
  /admin/tenants/{id}/entitlements` e no webhook `customer.subscription.created/updated` (os dois
  últimos também estavam sem ponte). `register_signup` segue sem provisionar (entitlement
  inerte). Tabela de cobertura, regra, grep de auditoria e decisões em
  `docs/CHECKPOINT_provisioning_bridge_coverage.md` — **todo caminho novo de ativação (inclusive o
  `POST /admin/tenants` do item acima) precisa chamar o helper.**
- `z_prompts/PLANO_BRAIN_MESSAGE_ENTRAR_TAMBEM_SESSAO_ATIVA.md` (raiz de BRAIN, gerado 2026-09-24
  via `/prompt-generator`, a partir dos Achados 9-11 de
  `secretarIA/docs/CHECKPOINT_jornada_sem_gate_e2e.md` — linha 7 da onda 4, testada ao vivo em
  2026-09-23) — decisão do dono: paciente com sessão de conta ativa (`__Host-patient_session`) que
  abre o link de uma clínica nova não deve ver NEM pergunta de e-mail nem código — a conversa
  começa direto e a clínica é adicionada à conta em silêncio (não é a tela "Entrar também em
  `<clínica>`?" da matriz antiga, que fica definitivamente descartada). Parte 1/3 deste repo:
  `z_prompts/PROMPT_BRAIN_MESSAGE_ENTRAR_TAMBEM_1_BRAIN_API.md` — `open_pending`
  (`api/portal/patient_access.py`, ~linha 1535) nunca olha `__Host-patient_session`, só o cookie de
  visita pendente; a maquinaria de conta (`add_clinic`, `issue_patient_session`) já existe e está
  testada, só falta o atalho. Partes 2/3 (secretarIA) e 3/3 (Brain-Message-Frontend) dependem do
  contrato desta. **Parte 1 EXECUTADA em 2026-09-24 — BUILT, não commitada, não deployada, sem
  migração.** `api/portal/patient_access.py::_open_with_account`: cookie de conta vivo +
  `X-Brain-Client: web` → `add_clinic` e resposta `session_kind: "account"` com `access_token` de
  clínica (sem visita, sem e-mail, sem código); qualquer outra coisa → visita de hoje. Nenhum
  campo novo para a secretarIA (o probe `pending-identity` já responde `verified`). Revisão de
  segurança sem bloqueante. **Emenda 2026-09-24 (dono: a clínica precisa do nome):** migração
  `0024_message_patient_name` + `POST /internal/brain-message/patient-name`; o nome da conta vai no
  `open` da próxima clínica e no `pending-otp/verify` — só via `account_id` (§8 do CHECKPOINT,
  `docs/PORTAL_MESSAGING_API.md` §8.8). Migração ANTES do código. Contrato com JSON, decisões, riscos aceitos e provas em
  `docs/CHECKPOINT_portal_sessao_ativa_pula_pendente.md`; skill `cross-tenant-account-linking`
  estendida. Deploy: este repo → frontend (parte 3). Prompt irmão, independente deste plano, mesmo repo:
  `z_prompts/PROMPT_BRAIN_MESSAGE_LINHA7_ACHADO10_TESTE_CONTA_CLINICA_NOVA.md` — investiga por que
  o menu pós-ativação de um teste ao vivo já mostrou "Remarcar/Cancelar" numa clínica nova, e
  reforça teste de não-duplicação de `MessagePatient.id` no caminho JÁ EXISTENTE de e-mail
  conhecido (`claim_pending_email` — decisão "sempre pede código" de
  `docs/CHECKPOINT_portal_email_ja_cadastrado.md` NÃO é reaberta por nenhum dos dois prompts).
  **NÃO EXECUTADO ainda.**
- `z_prompts/PLANO_CONSOLIDACAO_PORTAL_BRAIN_MESSAGE.md` (raiz de BRAIN, gerado 2026-09-23) —
  plano de consolidação: brain-frontend vira só gerenciador de tenants/pagamento/login,
  secretarIA-frontend vira marketing-only, Brain-Message vira o portal operacional único
  (PreCheck e admin ficam intocados). Este repo entra na Onda B, item B1:
  `z_prompts/PROMPT_BRAIN_MESSAGE_LOGIN_HANDOFF_1_BRAIN_API.md` — emite `POST
  /auth/handoff/brain-message` (código de uso único, curto, hasheado — mesmo molde do onboarding
  token) e `POST /auth/handoff/exchange` (troca o código por uma sessão normal, refreshable), pra
  brain-frontend e Brain-Message-Frontend deixarem de depender de qualquer sessão/cookie
  pré-existente ao trocar de origem — a causa raiz exata do bug cross-tenant investigado na sessão
  que gerou este plano. **NÃO EXECUTADO ainda.**
- `z_prompts/PROMPT_SECRETARIA_CONFIG_PROFISSIONAIS_NAO_CARREGA.md` (raiz de BRAIN, gerado
  2026-09-12) — bug ao vivo: aba "Profissionais" de `/configuracao` no `secretarIA-frontend`
  não carrega dados de clínica real nenhum. Duas das pistas levantadas tocam este repo: CORS
  allowlist (`46b4eb3`, `src/brain_api/config.py`) e a migração `0012_role_taxonomy`
  (`docs/CHECKPOINT_role_taxonomy_admin_tabs.md`, ainda marcada "NOT yet run in production"
  em 2026-08-07, sem confirmação mais recente) — nenhuma confirmada ainda, exige reproduzir
  ao vivo primeiro.
- `z_prompts/PROMPT_BRAIN_MESSAGE_CANAL_ENTITLEMENT.md`,
  `..._OTP_SWITCHBOARD.md` (raiz de BRAIN, convenção compartilhada, gerados 2026-09-07) —
  trazem secretarIA e PreCheck pra funcionar também pelo canal Brain-Message: campo de canal
  (`whatsapp`/`brain_message`) no Tenant/EntitlementOut, e o switchboard de acesso do
  paciente por OTP e-mail (decisão já tomada com o dono) que roteia pra secretarIA e/ou
  PreCheck pela malha `/internal` existente. Parte de um conjunto de 10 prompts cross-repo —
  o segundo depende do primeiro e dos endpoints internos criados em secretarIA e PreCheck
  (`PROMPT_BRAIN_MESSAGE_SECRETARIA_PIPELINE_CANAL.md`,
  `PROMPT_BRAIN_MESSAGE_PRECHECK_CONDUTOR.md`).
  **`..._CANAL_ENTITLEMENT.md` EXECUTADO em 2026-09-08** (canal no `Tenant` +
  `EntitlementOut.channels`, migração `0017_message_channels`) — estado, provas e as
  4 decisões tomadas sem consulta estão em `docs/CHECKPOINT_brain_message_canal.md`.
  **`..._OTP_SWITCHBOARD.md` EXECUTADO em 2026-09-08, COMMITADO** (`795cc26`, `/patient-access/*`
  + migração `0018_patient_access`) — a migração não estava aplicada em produção (500 em
  `request-otp`), corrigido 2026-09-09 via `alembic upgrade head` manual no console EasyPanel.
  `z_prompts/PROMPT_BRAIN_MESSAGE_E2E_QA_PRODUCAO.md` (raiz de BRAIN, gerado 2026-09-09) é o
  roteiro de QA ao vivo pra essa cadeia inteira (staff + portal do paciente), com um bug ainda
  não corrigido: e-mail do OTP nunca chega porque a secretarIA não tem o template
  `patient_access_otp` cadastrado.
- `z_prompts/PROMPT_BRAIN_MESSAGE_PORTAL_INTERACTIVE_TAP.md` (raiz de BRAIN, gerado 2026-09-11,
  com autorização explícita do dono pra tocar este repo) — toque real em botões/listas no Portal
  do paciente (`/conversa`), continuação de `PROMPT_BRAIN_MESSAGE_INTERACTIVE_BUBBLES_RENDERING.md`
  (que só cobriu o console de staff). `PatientMessageIn` (`schemas/portal/patient_access.py`,
  `extra="forbid"`) e `message_switchboard.py::send_message` ganham um campo novo
  (`interactive_reply_id`) só no ramo secretarIA — PreCheck fica intocado. **NÃO EXECUTADO
  ainda.** Confirmar com o dono antes de qualquer deploy real aqui (ver §0 do prompt).
- `z_prompts/PROMPT_BRAIN_MESSAGE_PORTAL_MULTI_CLINICA_CONTA_SEGURA.md` (raiz de BRAIN, gerado
  2026-09-12 via `/prompt-generator`, com pesquisa de práticas de segurança embutida) — o dono
  pediu conta única multi-clínica pro paciente (hoje `MessagePatient` isola identidade por
  `(tenant_id, email)` de propósito, ver o docstring do modelo). Descoberta de clínicas-irmãs
  por e-mail (`find_sibling_candidates`) + confirmação explícita nomeada (nunca vínculo
  silencioso por e-mail sozinho, padrão OWASP de account-linking) antes de mintar qualquer
  sessão nova; logout revoga a conta inteira; nota de risco aceito sobre e-mail OTP não
  atender NIST SP 800-63B Rev. 4 AAL2. Sem migração. Roda nesta mesma branch
  (`feature/whatsapp-patient-vision`, decisão do dono em 2026-09-12 — não abrir branch nova
  aqui). Depende do frontend (`PROMPT_BRAIN_MESSAGE_PORTAL_MULTI_CLINICA_FRONTEND.md`,
  Brain-Message-Frontend) rodar depois. **EXECUTADO em 2026-09-12, commitado (`54bffe4`)
  em 2026-09-14 junto com o merge de `feature/whatsapp-patient-vision` pra `main` — ainda não
  deployado** (sem migração): estado, contrato HTTP pro frontend, as decisões tomadas sem
  consulta — incluindo dois desvios do texto (o JWT do paciente ganhou `sid`/`login_sid`
  conferidos em `get_current_patient`, e confirmar exige o cookie do próprio login + login
  recente) —, a revisão de segurança com o tratamento de cada achado e a nota de risco
  aceito NIST SP 800-63B-4 estão em `docs/CHECKPOINT_conta_unica_multi_clinica.md`. Padrão
  registrado como skill: `TECH/.claude/skills/cross-tenant-account-linking/`. O `pytest` não
  precisa de Docker/Postgres local — a suíte usa SQLite em memória (`tests/conftest.py`).
- `z_prompts/PROMPT_BRAIN_MESSAGE_PATIENT_SESSION_REFRESH_BACKEND.md` (raiz de BRAIN, gerado
  2026-09-14 via `/prompt-generator`) — fecha a lacuna que a conta única multi-clínica acima
  deixou aberta: `__Host-patient_session` existe (`verify_otp`) mas nunca é lido pra emitir
  um access token novo (`PATIENT_TOKEN_EXPIRE_MINUTES=30`, sem rota de refresh —
  `config.py:359-361` já admite isso no comentário). Pede `POST /patient-access/refresh`
  espelhando `api/auth.py::refresh`/`rotate_refresh_token` (padrão já documentado em
  `TECH/.claude/skills/auth-jwt-multitenant/`), teto de sessão subindo de 30 pra **90 dias**
  deslizantes (decisão do dono, 2026-09-14), e resolvendo três riscos concretos achados na
  investigação: girar o `id` da sessão de login invalidaria `login_sid` de clínicas-irmãs já
  vinculadas; polling concorrente pode disparar a detecção de reuso do rotate-on-use e
  derrubar a conta inteira; `session_is_recent`/`created_at` (usado por `confirm_sibling`)
  fica preso aos 30 minutos do login original se a sessão renovar indefinidamente. Depende
  do frontend (`..._FRONTEND.md`, Brain-Message-Frontend) rodar DEPOIS e só contra produção
  deployada. **EXECUTADO em 2026-09-14, commit `c6cede8` — migração
  `0019_patient_session_rotation` NÃO aplicada em produção, não deployado.** `POST
  /patient-access/refresh` renova a linha de login IN PLACE (id estável, só o valor gira, teto de
  90 dias deslizante), reemite as clínicas já vinculadas (`linked_sessions`), aceita o cookie
  anterior por 60s de graça (compare-and-swap; fora da janela = reuso → conta revogada), e
  `created_at` NÃO desliza (vincular clínica nova numa sessão antiga segue pedindo código).
  Estado, contrato HTTP pro frontend, as três escolhas dos riscos e as decisões sem consulta em
  `docs/CHECKPOINT_patient_session_refresh.md`. Skill `auth-jwt-multitenant` estendida com a
  seção "The patient population". **Ordem de deploy: `alembic upgrade head` → brain-api → só
  então o prompt irmão do frontend.** **Atualização 2026-09-14 (noite): deployado e PROVADO em
  produção** com contas reais (F5, aba fechada/reaberta, 2 clínicas, renovação automática com a aba
  aberta) — ver a memória/relatório "Auditoria do Portal em Produção".
- `z_prompts/PROMPT_BRAIN_MESSAGE_PORTAL_CLINICAS_BACKEND.md` (raiz de BRAIN, gerado 2026-09-14 via
  `/prompt-generator`, com decisões fechadas com o dono) — **reverte parte da conta multi-clínica**:
  o login passa a ser **só por e-mail** (hoje `issue_otp` exige `tenant_id`), a descoberta de
  clínicas-irmãs por e-mail + `POST /siblings/{tenant_id}/confirm` SAI, e uma clínica só entra na conta
  por convite (link da clínica, ou link/código curto colado pela paciente), sem pedir código de novo
  para quem já tem conta. Inclui `tenants.patient_invite_code`, compatibilidade com o frontend atual
  (corpo antigo com `tenant_id` = login + convite) e a restrição de nunca mudar `MessagePatient.id`
  (handle da secretarIA e do PreCheck). Resolve o bug de prioridade média da auditoria (link de outra
  clínica ignorado com conta aberta). **EXECUTADO em 2026-09-15, COMMITADO em `main`
  (`bc29f76 Add comprehensive tests for patient account invites and clinic associations`, confirmado
  2026-09-16) — deploy em produção segue NÃO confirmado (migração `0020_patient_accounts`, sem forma
  de checar por código; não presuma aplicada).** Conta =
  `message_patient_accounts` (e-mail único) + `MessagePatient.account_id`; token de conta
  (`scope=patient_account`) + um token por clínica ligado à linha de login; `POST /patient-access/clinics`
  (convite por UUID, código curto de 8 ou link); `GET /entitlements/patient-invite` (staff); corpo antigo
  com `tenant_id` segue valendo na janela. Estado, contrato HTTP com exemplos, compatibilidade, decisões
  sem consulta, revisão e provas (migração provada em `postgres:16` descartável) em
  `docs/CHECKPOINT_portal_clinicas_convite.md`; skill `cross-tenant-account-linking` reescrita para o
  modelo de convite. Deploy: `alembic upgrade head` → brain-api → só então o irmão
  `PROMPT_BRAIN_MESSAGE_PORTAL_CLINICAS_FRONTEND.md` (substituído, ver `PORTAL_CHAT_SEM_GATE.md` no
  Brain-Message-Frontend).
- `z_prompts/PROMPT_BRAIN_MESSAGE_PORTAL_SESSAO_PENDENTE.md` (raiz de BRAIN, gerado 2026-09-16 via
  `/prompt-generator`, onda 1 de `PLANO_LOGIN_SEM_GATE_PACIENTE_NOVO.md`) — cria o conceito de sessão
  pendente (identidade sem e-mail verificado, para o paciente conversar e agendar antes de confirmar
  a conta) e o link direto ao PreCheck sem autenticação. Consome o modelo de conta do prompt acima
  (nunca muda `MessagePatient.id`). **EXECUTADO em 2026-09-16, COMMITADO
  (`5a2d5e6 feat(patient-access): implement pending visit flow allowing chat before email
  verification`), DEPLOYADO e PROVADO ao vivo em produção no mesmo dia** — migração `0021`
  confirmada aplicada; `/pending`, `/clinics/lookup` e o relay ponta a ponta pro PreCheck testados
  contra `https://secretaria-brain-api.cpux9k.easypanel.host` no tenant "Chrysostomo For Eyes"
  (evidência em `docs/CHECKPOINT_portal_sessao_pendente.md` §11). Não provado ainda: o round-trip
  de OTP da visita pendente, que exige a `X-Internal-Api-Key` real (não obtida do EasyPanel de
  propósito). Uma visita
  (`message_pending_sessions`) carrega a conversa antes de qualquer e-mail; a identidade nasce com
  `MessagePatient.email` anulável e **mantém o mesmo id** depois do código. Quatro rotas novas
  (`POST /patient-access/clinics/lookup`, `/pending`, `/pending/request-otp`,
  `/pending/verify-otp`) + `POST /internal/brain-message/pending-email` (a secretarIA entrega o
  e-mail pela perna de serviço — o navegador nunca nomeia a caixa que recebe o código). Terceiro
  token do paciente (`scope=patient_pending`) + cookie `__Host-patient_pending`. Link direto do
  PreCheck = `POST /pending` com `product: "precheck"`, aberto, sem gate de agendamento em lugar
  nenhum. Contrato HTTP completo, formato do token, 9 decisões sem consulta, 6 riscos aceitos,
  ordem de deploy e provas em `docs/CHECKPOINT_portal_sessao_pendente.md`; skill
  `cross-tenant-account-linking` estendida com a seção "identidade antes do atributo". **Ordem de
  deploy: `alembic upgrade head` → brain-api → só então secretarIA (onda 2) → frontend (onda 3).**
  **EMENDA 2026-09-17 PARA A ONDA 2: COMMITADA E PUSHED em `main` (`3ee89b7`); endpoints públicos
  e guardas observados em produção via Browser Act, incluindo `pending/status=200`, o que também
  prova a coluna da migração `0022`; a revisão exata do build ainda deve ser registrada no
  fechamento operacional** — migração
  aditiva `0022`, status/request/verify internos sem PII/credencial e os endpoints públicos
  `GET /patient-access/pending/status` + `POST /patient-access/pending/complete`; contrato, segurança,
  compatibilidade do `/pending/verify-otp` e provas em
  `docs/CHECKPOINT_portal_sessao_pendente.md` §12. A ordem agora é 0022 → brain-api →
  `secretaria_api`+worker → frontend.
- `z_prompts/PROMPT_BRAIN_MESSAGE_FECHAR_ONDA_2_ROLLOUT_E2E.md` (raiz de BRAIN, gerado 2026-09-17
  via `$prompt-generator`, revisado após o primeiro QA) — fechamento sequencial da onda 2. Trata
  este repo como contrato congelado já comprovado por probes públicos; a falha localizada era o gate
  WhatsApp `Tenant.is_active` herdado por `brain_message` na secretarIA. A correção está
  commitada/pushed em `secretarIA/main@b2f3055`. **EXECUTADO 2026-09-17 — ONDA 2 FECHADA.**
  `secretaria_api` e `secretaria-worker` rodam `secretarIA/main@697c24a` (`595b1f80df8c`,
  `deploy_parity=match`), e o E2E foi provado ponta a ponta na clínica QA contra ESTE repo em
  `3ee89b7`: `pending` → `pending_unclaimed` → `pending_claimed` → `otp_sent` → `verified` →
  `POST /pending/complete` uma única vez (a segunda chamada devolve `401`), com `patient_ref`
  preservado e a visita sobrevivendo a F5 via cookie `__Host-`. O contrato deste repo não mudou;
  o defeito corrigido estava na secretarIA. Ver `docs/CHECKPOINT_portal_sessao_pendente.md` §12.
- TASK-107 (2026-12-01, LOCAL, sem migração, sem deploy): a junção da visita na conta é pedida na verificação (`/internal/brain-message/pending-otp/verify`) e o `pending → complete` acima ganhou o campo aditivo `merge` em `/pending/status` (consulta `visits/merge-state` à secretarIA) e o pedido de junção com dois corpos (`browser_completed: false` na verificação, com 3 tentativas e reconciliação horária `visit_merge_reconcile`; corpo legado no `complete`, com aceite registrado — migração `0041_pending_merge_acks` antes do brain-api); ver `docs/PORTAL_MESSAGING_API.md` ("Visita fundida na conta"). Deploy: secretarIA antes do brain-api.
- `z_prompts/PROMPT_BRAIN_MESSAGE_ABERTURA_EMAIL_NOME_1_BRAIN_API.md` (raiz de BRAIN, gerado
  2026-09-20 via `/prompt-generator`, parte 1/2 — parte 2 é `..._2_SECRETARIA.md` na secretarIA) —
  item 2 da Prioridade 1 de `PLANO_PORTAL_COMO_WHATSAPP.md`: `services/portal/patient_access.py::claim_pending_email`
  (linha 797) passa a detectar se o e-mail digitado já pertence a uma `MessagePatientAccount`
  existente e, quando sim, devolver o endereço mascarado via `core/email_mask.py::mask_email`
  (mesmo padrão que `RequestCodeResult.email_masked` já usa) — para a secretarIA pular a pergunta
  de nome estilizada e pedir o código direto. Só Portal (`brain_message`); WhatsApp não toca este
  repo. **NÃO EXECUTADO ainda.**
- `z_prompts/PROMPT_BRAIN_MESSAGE_PRECHECK_PARIDADE_4_EXAMES_BRAIN_API.md` (raiz de BRAIN, gerado 2026-09-14;
  **Opus 5, esforço alto**) — parte 4 da série de paridade do PreCheck no Portal: `PatientMessageIn`
  (`extra="forbid"`) passa a aceitar anexo só no produto precheck, com validação de tipo real/tamanho antes de
  repassar ao PreCheck, e uma rota autenticada para a mídia do transcript chegar ao Portal sem afrouxar a CSP.
  Depende da parte 3 (PreCheck) deployada; depois vem a parte 5 (frontend). **NÃO EXECUTADO.**
- `z_prompts/PLANO_PORTAL_API_MVP.md` (raiz de BRAIN, gerado 2026-09-17) — prioridade atual do dono:
  terminar o MVP da API de mensageria do Portal (estilo WhatsApp, documentada, adaptável a qualquer
  produto) antes de retomar `PLANO_ATUALIZADO_LOGIN_E_FLUXO_PACIENTE_PRECHECK.md`. Duas peças deste
  repo:
  - `z_prompts/PROMPT_BRAIN_MESSAGE_PORTAL_API_REFERENCE_DOC.md` (Sonnet 5, médio) — cria
    `docs/PORTAL_MESSAGING_API.md`, o documento de referência único do canal Brain-Message (hoje
    espalhado em ~15 `CHECKPOINT_*` sem nenhuma seção em `CONTRACTS.md`). Só documentação, sem
    dependência. **EXECUTADO em 2026-09-18** — `docs/PORTAL_MESSAGING_API.md` criado (10 seções +
    changelog, cada afirmação verificada contra o código nesta data), com o achado de que a
    seção "enviar clínica→paciente" do prompt original estava desatualizada (o bug de despacho
    do console já tinha sido corrigido na Onda 0, ver acima) — o documento reflete o código
    real, não a suposição do prompt. 4 ponteiros de 1 linha adicionados neste arquivo e nos
    `CLAUDE.md` de `secretarIA`, `PreCheck` e `Brain-Message-Frontend`. Nenhum código de produto
    mudou.
  - `z_prompts/PROMPT_BRAIN_MESSAGE_ANEXOS_SECRETARIA_1_BRAIN_API.md` (Opus 5, alto) — anexo de
    arquivo no canal Brain-Message, revertendo a decisão da `PARIDADE_4` acima: sai para o produto
    `secretaria` primeiro (a cadeia PreCheck nunca rodou), com PreCheck explicitamente adiado.
    Multipart de ponta a ponta, validação de tipo real + tamanho, streaming autenticado de volta ao
    navegador (nunca URL assinada direta, mesmo motivo de CSP que a `PARIDADE_4` já havia registrado).
    Depende da parte 2 (secretarIA) para ir a produção; pode ser codado com mock antes.
    **EXECUTADO em 2026-09-18 — BUILT, não commitado, não deployado.** Mesma rota em dois encodings
    (JSON intacto; multipart com `file`), corpo lido dentro do handler (auth antes do 1º byte),
    tipo pelos magic bytes, 20 MiB, upload por qualquer paciente — inclusive e-mail não
    verificado, decisão do dono —, rota
    `GET /patient-access/threads/{product}/media/{message_id}` em stream, referência na listagem
    sem chave de armazenamento. Nova dependência `python-multipart` (não existia). Contrato que a
    parte 2 consome, decisões e provas em `docs/CHECKPOINT_brain_message_anexos.md`; resumo em
    `docs/PORTAL_MESSAGING_API.md` §7. Ordem de deploy: secretarIA parte 2 → este → frontend.
  - `z_prompts/PROMPT_BRAIN_MESSAGE_STATUS_ENTREGA_2_BRAIN_API.md` (Opus 5, médio-alto; adicionada
    2026-09-18, achado do dono) — Onda 3: estado de entrega/leitura (✓/✓✓) nunca funcionou de
    verdade (evento do WhatsApp descartado, frontend fixo em "enviado" — causa raiz completa na
    parte 1 deste item, repo secretarIA). Este repo ganha `GET .../messages` repassando o status
    real e `POST /patient-access/threads/{product}/messages/read`, sempre com `tenant_id`/
    `external_id` tirados da sessão, nunca do corpo. Sequencie DEPOIS da peça de anexos acima
    (mesmos arquivos). **EXECUTADO 2026-09-19 — BUILT, UNCOMMITTED, não deployado, sem
    migração.** Três premissas do prompt caíram: não há schema por mensagem (`RelayOut` repassa
    o status sem código novo, e agora há teste provando), não há cursor próprio (o `since` é
    opaco) e o envio de texto não tem limitador (a rota nova também não ganhou um). O corpo usa
    `up_to_message_id` xor `up_to`, os nomes da parte 1, e `extra="forbid"` recusa
    `tenant_id`/`external_id` com 422. PreCheck responde `applied: false` sem ir à rede. A metade
    da secretarIA está em `secretarIA/docs/CHECKPOINT_brain_message_status_entrega.md`. A deste
    repo, com contrato para a parte 3, decisões e provas, está em
    `docs/CHECKPOINT_brain_message_status_entrega.md`, e o resumo em
    `docs/PORTAL_MESSAGING_API.md` §8.5. Ordem de deploy: secretarIA parte 1 → este → frontend.
  - `z_prompts/PROMPT_BRAIN_MESSAGE_ANEXOS_BRAIN_API_UPLOAD_CRASH.md` (Opus 5, alto; gerado
    2026-09-18 via `/prompt-generator` a partir de um teste ao vivo em produção) — **bug de
    produção achado ao testar a peça de anexos acima já deployada**: qualquer mensagem de texto
    funciona (200), multipart sem arquivo dá 422 correto, mas multipart **com** um arquivo real
    derruba a conexão com o brain-api (502 "Service is not reachable" — a página do PRÓPRIO
    EasyPanel, não um JSON do brain-api, o que aponta pro processo crashando, não pro secretarIA
    fora do ar). Suspeito principal: `message_switchboard.py::send_attachment` construindo
    `httpx.Request` multipart numa thread, forçando `fileno()`/rollover do `SpooledTemporaryFile`
    do Starlette — mas não confirmado (log do EasyPanel bloqueado por `401 Unauthorized` do MCP
    nesta sessão). Divergência achada: o teste que exercita esse caminho passa localmente no
    Windows (`uv run pytest`) mas nunca rodou no container Linux real da imagem de produção.
    **EXECUTADO 2026-09-19 — premissa do prompt FALSA, não havia crash** (logs dos dois containers;
    o projeto EasyPanel é `secretaria`, não `secretara`): a secretarIA recusou o arquivo com `409
    attachment_consent_required` (visitante sem aceite LGPD, por desenho), este repo achatou em `502
    product_error`, e o gateway do EasyPanel troca todo 502 do app pela página HTML dele. Correção:
    `core/attachments.py::PRODUCT_REFUSALS` (409 consentimento, 429 cota) repassadas como 4xx por
    `message_switchboard._call(refusals=...)`. Causa, provas e o achado "todo 502 vira HTML" em
    `docs/CHECKPOINT_brain_message_anexos.md` §10.
- `BRAIN/tasks/TASK-003/TASK.md` (2026-09-19, tarefa cross-repo de 3 implementers, **não** é um
  `z_prompts/`) — Portal sem tela de login do paciente + 3 formatos de link + tela de links da
  clínica. A perna deste repo tem três peças: (1) a **automação fala primeiro** — dois gatilhos
  fire-and-forget (`POST /patient-access/pending` só em visita criada, `POST /patient-access/clinics`
  em toda adição) chamando `POST {SECRETARIA}/internal/brain-message/open`, nunca fabricando bolha
  de paciente; (2) `email_masked` na resposta de `POST /internal/brain-message/pending-otp/request`
  (`core/email_mask.py`, função pura — o endereço cru nunca sai daqui); (3) `PrecheckHandoffIn`
  passa a aceitar `external_id` XOR `phone_number`. **A peça 3 PAROU de propósito**: o único
  endpoint de pré-abertura de sessão que o PreCheck expõe exige `phone_number` (conferido no
  `openapi.json` ao vivo), e a alternativa fabricaria uma mensagem do paciente — motivo completo
  em `CONTRACTS.md` **§12.3.2**, e o ramo responde `501 precheck_portal_handoff_unsupported`.
  **EXECUTADO 2026-09-19 — BUILT, commitado só em `task/TASK-003-brain-api`, não mergeado, não
  deployado, sem migração.** Estado, 10 decisões sem consulta, o que as duas revisões
  (`ecc:fastapi-reviewer`, `ecc:python-reviewer`) mudaram, e a ordem de deploy (livre nos dois
  sentidos) em `docs/CHECKPOINT_portal_saudacao_automatica.md`; contrato em
  `docs/PORTAL_MESSAGING_API.md` §8.6/§8.7.
- `z_prompts/PROMPT_STATUS_ENTREGA_ONDA3_DEPLOY_E_VALIDACAO_PRODUCAO.md` (raiz de BRAIN, gerado
  2026-09-19 via `/prompt-generator`) — o contrato da Onda 3 (status ✓/✓✓) já está implementado e
  COMMITADO nos 3 repos (`secretarIA@9cc9b7a` com a migração `8b4d2f6e1a37`, este repo em
  `7796949`, `Brain-Message-Frontend@d56bd8f`/`0b42ded`); `docs/CHECKPOINT_brain_message_status_entrega.md`
  ainda diz "não deployado" e isso segue valendo. Falta: migração em Postgres real (só provada em
  SQLite), deploy dos 3 na ordem documentada, e um recibo real do Meta em produção. Não é mais
  tarefa de código — é deploy + validação, com autorização do dono em cada etapa. **NÃO
  EXECUTADO.**
- `z_prompts/PROMPT_502_EASYPANEL_HTML_CONTRATO_3_FRONTENDS.md` (raiz de BRAIN, gerado 2026-09-19
  via `/prompt-generator`) — fecha o achado do §10.6 acima: todo `502` de
  `product_error`/`product_unreachable` (`message_switchboard.py::_call`) chega ao navegador como
  a página HTML do EasyPanel, não como JSON. Muda o contrato dos 3 frontends — releia o prompt
  antes de executar. **NÃO EXECUTADO.**
- `z_prompts/PROMPT_POLL_THREAD_MESSAGES_DB_SESSION_LEAK.md` (raiz de BRAIN, gerado 2026-09-19 via
  `/prompt-generator`) — `poll_thread_messages`
  (`api/portal/patient_access.py::poll_thread_messages`, a rota GET mais chamada) ainda não
  fechava a sessão do banco (`await session.close()`) antes da chamada de rede ao switchboard, ao
  contrário de `send_thread_message` e `mark_thread_read`, que já seguiam esse padrão.
  **Este prompt NÃO precisa mais ser executado — já corrigido diretamente em 2026-09-19**: ver
  `docs/CHECKPOINT_brain_message_anexos.md` §10.7 para a correção real, com o teste de regressão que
  prova a ordem certa.

## graphify

Limpeza administrativa de pacientes (TASK-029): ver `docs/CHECKPOINT_tenant_patient_cleanup.md`; integrado à main local, não publicado em produção.

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).

O contrato universal de digitação (`POST /patient-access/threads/{product}/typing`, registro
`TYPING_PRODUCTS`, corpo fechado e escopo da sessão) está em `docs/PORTAL_MESSAGING_API.md`,
seção “Typing — o contrato de digitação, qualquer produto”; estado local, validação e provas
pendentes em `docs/CHECKPOINT_digitando_backend.md` (TASK-033, sem deploy).

TASK-034: Portal visit discard on account promotion; local validation and deployment order: `../secretarIA/docs/CHECKPOINT_portal_visita_fundida.md`. Not deployed.

TASK-042: retenção de visitas vazias do Portal (job, migração 0027, e-mail digitado nunca apagado): `docs/CHECKPOINT_retencao_visitas_portal.md`. Local, não deployado.

TASK-082: rota do paciente para as listas longas do Portal (`POST .../messages/{id}/options`, corpo JSON, sem eco, endurecida); mesclado no `main` local, sem deploy: `docs/CHECKPOINT_listas_paginadas.md` e `docs/PORTAL_MESSAGING_API.md` §5.1.

TASK-093 (Plano 1): médico sem pagamento em dia continua entrando (token do hub não trava mais por pagamento; só PreCheck segue recusado), `GET /entitlements` com `payment_state`/`can_manage_billing`/`secretaria_access` e e-mail ao gestor no atraso/cancelamento. LOCAL na branch `task/TASK-093-pagamento-portal`, sem push/deploy: `docs/CHECKPOINT_pagamento_sem_bloqueio_portal.md`.

TASK-112: a clínica cadastra o paciente por e-mail e código dito por ele, com lista de pendentes, e busca os pacientes cadastrados (migração 0043 antes do código; conflita em `down_revision` com a 0042 da TASK-109): `docs/CHECKPOINT_cadastro_paciente_pela_clinica.md`. Local, não deployado.

TASK-119: crédito avulso de pré-consulta permanente (R$ 3, mínimo 1, gasto só depois da franquia; migração 0048 antes do código), `GET /billing/secretaria/usage` e `GET /notices`. LOCAL na branch `task/TASK-119-cobranca-creditos`, sem push/deploy: `docs/CHECKPOINT_creditos_permanentes_avisos.md`.

TASK-120: marcas "$" (paga de verdade) e desconto do Stripe na lista `GET /admin/tenants` (`paying`, `discounts`): `docs/CHECKPOINT_admin_pagantes.md`.

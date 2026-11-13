# CHECKPOINT — rota `professional-accounts` (agenda compartilhada por pessoa, TASK-083)

Estado (2026-11-13): **pronto e validado, só LOCAL** (branch `task/TASK-083-multi-unidades`, worktree
`BRAIN-worktrees/TASK-083/brain-api`; commits `3ae2471` e `88c47c8`). Sem push, sem deploy, **sem migração, sem env
nova, sem tabela/coluna nova**. O trabalho grande está na secretarIA: leia
`secretarIA/docs/CHECKPOINT_agenda_multi_unidades.md` (modelo, locks, fluxo do paciente, ordem de deploy completa,
limitações) — este documento cobre só o lado do brain-api.

## O que entrou

Uma rota interna, ao lado de `professional-emails`, em `src/brain_api/api/internal.py`
(`internal_professional_accounts`; schema `InternalProfessionalAccountOut` em `schemas/internal.py`):

`GET /internal/tenants/{tenant_id}/professional-accounts` → **lista nua** (não `{items}`):
`[{"professional_id": "<uuid>", "account_id": "<uuid>"}]`.

- `professional_id` = `users.professional_id` (a ligação deste tenant, id do lado da secretarIA);
  `account_id` = `users.account_id` → `staff_accounts.id`, a **chave da pessoa**: igual em toda clínica onde a mesma
  pessoa trabalha, com `professional_id` diferente em cada uma. A secretarIA usa isso (e só isso) para decidir que
  dois profissionais de clínicas diferentes são a mesma pessoa e dividem uma agenda. Nunca e-mail, nome ou id de
  usuário no corpo.
- Mesmo escopo de tenant, mesma chave interna e mesmo 401/403 de `professional-emails`; tenant desconhecido ou
  ninguém vinculado → `200 []`.
- **Só devolve vínculo que a pessoa ACEITOU e ainda tem:** `users.membership_pending = false`,
  `users.access_revoked_at IS NULL` e `staff_accounts.disabled_at IS NULL` (junta `StaffAccount`). Convidar um
  e-mail que já existe grava a linha do usuário com o `account_id` da pessoa ANTES de ela aceitar; sem esse filtro,
  uma clínica poderia entrar na agenda de outro médico só digitando o e-mail dele (achado crítico C1 da revisão
  final; reverte a decisão anterior de manter pendente/revogado na lista). Sair da lista é o que faz a
  reconciliação da secretarIA desligar aquele profissional da agenda compartilhada.
- Contrato na tabela de `CONTRACTS.md` §16.6 (linha da rota; conferida na onda final — já descreve o
  comportamento final, incluindo pendente/revogado/desativado ausentes).

## Ordem de deploy

Migrações da secretarIA → **esta rota (brain-api)** antes de ligar agendas → secretarIA API+worker juntos →
Brain-Message-Frontend → `scripts/reconcile_agendas.py` uma vez. A ligação da secretarIA tolera a rota ausente
(404 = nada muda), mas enquanto ela não existe nenhuma agenda é ligada.

## Testes

`tests/test_internal_professional_accounts.py`: **14 passed** (chave ausente/errada/sem header; lista nua; tenant
sem profissionais e tenant desconhecido → `[]`; só os dois ids; mesma pessoa em duas clínicas mantém um
`account_id`; isolamento de tenant; id malformado → 422; e os três do C1 — pendente, revogado e conta desativada
nunca aparecem — mais "aceito aparece nas duas clínicas"; os testes do C1 falharam antes da correção). Com
`test_staff_account_invites` e `test_team`: 26 passed. Suíte completa do brain-api (HEAD `3ae2471`, antes da onda
final, que só mudou esta rota): **1664 passed, 32 skipped, 0 failed**
(`../tasks/TASK-083/results/suites.md`). `ruff check` limpo nos arquivos tocados.

## Limites

- O filtro da rota não é idêntico ao de `services/team.active_staff_roles` (`requires_password_change`,
  `invite_token_hash`); não é vetor entre clínicas — só quem aceitou entra, e isso basta para a regra de privacidade.
- Sem `ORDER BY` na resposta (a secretarIA monta um dicionário por `professional_id`).

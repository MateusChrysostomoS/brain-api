# CHECKPOINT — Equipe: remover da clínica, convites fora da lista e médico oculto ao paciente (TASK-124, brain-api)

Estado em 2026-12-14: **LOCAL** — branch `task/TASK-124-equipe-remocao` (a partir de `ddd830d`), sem push, sem deploy. Desenho aprovado pelo dono: `tasks/TASK-124/SPEC.md` (workspace BRAIN).
Relatório do construtor: `tasks/TASK-124/results/implementer-b2.md`. Contrato resumido em `CONTRACTS.md` (seção "TASK-124").

## Ordem de deploy (só com autorização do dono)

1. **Migração `0050_team_member_removal`** — três colunas anuláveis em `users`, aditiva e reversível; o código antigo nem mapeia as colunas, então o **esquema** nunca impede reverter o código.
   O código antigo, porém, não conhece lápides: depois da primeira remoção ele as listaria como membros revogados com e-mail de mentira. Reverta o código antes de remover alguém, ou limpe essas linhas à mão.
2. **secretarIA (só a API)** — rota nova `PUT /internal/tenants/{tenant_id}/professionals/{professional_id}/active` (docs da secretarIA: `CHECKPOINT_profissional_oculto.md`).
3. **brain-api** (este código).
4. **Portal** (Brain-Message-Frontend).

Se o brain-api subir antes da secretarIA, "Revogar" e "Remover" **recusam** com `502 secretaria_unavailable` e não mudam nada (falham fechado) — inclusive quando a secretarIA responde o `404 Not Found` de uma
rota que ainda não existe: só o `404` com o detalhe `Unknown professional` (resposta da própria rota) conta como "esse cadastro não é desta clínica".

## O que muda

- **`has_entered`** (`TeamMember`, `services/team.has_entered`): a pessoa passou pelo primeiro acesso DESTA clínica — sem senha temporária por trocar (`requires_password_change`), sem convite de vínculo por aceitar
  (`membership_pending`) e sem link de convite antigo (`invite_token_hash`). Quem ainda não entrou o Portal mostra à parte ("Convites aguardando"), não na grade.
- **Revogar** (`revoke_member_access`): antes de gravar qualquer coisa, pede à secretarIA que desligue o cadastro de agenda do médico (`set_professional_active(active=false)`); se não der, `502`, nada muda.
  Só grava `professional_hidden_at` quando ESTA chamada desligou um cadastro que estava ativo.
- **Devolver acesso** (`restore_member_access` = `_restore_access` + `reactivate_hidden_professional`): o acesso volta como antes; depois, **só se** `professional_hidden_at` está preenchido, liga o cadastro de novo.
  Cadastro que a clínica já tinha desligado por escolha continua desligado. Resultado em `TeamMember.professional_reactivation`: `"refused"` (o plano não tem vaga; a marca é limpa),
  `"unavailable"` (secretarIA fora do ar; a marca fica e o próximo "Devolver acesso" tenta de novo) ou `null`.
- **Remover da clínica** (`DELETE /doctor/team/{user_id}`, `remove_member`): é também o "Cancelar convite". Detalhes abaixo.
- **Convidar de novo** o mesmo e-mail depois de remover: ver "Convidar de novo".
- **Leituras** deixam de ver removidos (e, nos avisos por e-mail, também revogados): ver "Leituras".

## Contrato (rotas `/doctor/team`, gestor da clínica)

| Rota | Resposta |
|---|---|
| `GET /doctor/team` | sem linhas removidas; cada linha com `has_entered` (padrão `true`) |
| `POST /doctor/team/{id}/revoke` | `TeamMember`; **novo erro** `502 secretaria_unavailable` (nada mudou) |
| `POST /doctor/team/{id}/restore` | `TeamMember` com `professional_reactivation` |
| `DELETE /doctor/team/{id}` | **`204`** (de novo `204` se já estava removida); `404 Team member not found` (outra clínica ou inexistente); `409 clinic_owner_protected`; `409 cannot_remove_self`; `409 last_manager_protected`; `502 secretaria_unavailable` |

Só gestor mexe (`require_team_manager`); secretária e médico sem gestão recebem `403`.

## O que acontece com o cadastro de agenda (`services/team.py::agenda_plan`, SPEC §8.2)

| Pessoa | Revogar | Remover |
|---|---|---|
| Sem cadastro de agenda (`professional_id` vazio: secretária, gestor sem atendimento) | não chama | não chama |
| **Já entrou** | desliga (`active=false`) | desliga |
| Nunca entrou e o convite **criou** o cadastro (`professional_created_by_invite = true`) | desliga | desliga |
| Nunca entrou e o cadastro **já existia** (`false`) | não chama | não chama; a lápide solta o vínculo (`professional_id = NULL`) |
| Nunca entrou, convite antigo sem memória (`NULL`) | chama com `only_if_unconfigured_invitee=true` (a secretarIA só desliga cadastro de convidado sem preparo) | idem; se a secretarIA respondeu "continua ativo", solta o vínculo |

Resultado da chamada (`services/secretaria_provisioning.set_professional_active`): `ok`, `refused` (só ao ligar: o plano não tem vaga), `not_found` (o `404 Unknown professional` da rota) ou `unavailable`
(sem configuração, erro de rede, chave errada, qualquer 5xx, corpo ilegível, outro `404`). `unavailable` e `refused` ao revogar/remover = `502 secretaria_unavailable` sem gravar nada; `not_found` segue sem desligar ninguém.
O corpo da resposta nunca vai para o log: só ids e status.

## A lápide (pessoa removida)

A linha **fica** (histórico) com `removed_at` e: `access_revoked_at` preenchido (se faltava), `credential_version` +1, e-mail trocado por `removed-<id>@example.com` (válido para `EmailStr`, domínio reservado, único por linha),
`account_id = NULL`, `password_hash = "!removed"`, foto, tokens de convite e de recuperação e `professional_hidden_at` zerados; nome, papel, datas e `professional_id` ficam (salvo "solta o vínculo" acima).
Sessões da linha (`refresh_tokens`) revogadas; **todos** os convites de vínculo da linha e do par (conta, clínica) apagados (a restrição `UNIQUE(account_id, tenant_id)` impediria convidar de novo quem já aceitou).
Se a conta pessoal lembrava justamente essa clínica (`preferred_user_id`), esquece. Se a conta nunca saiu da senha temporária e não tem outra clínica, a senha temporária é invalidada (senha aleatória, vencida, `credential_version` +1).
**A conta pessoal e as outras clínicas não são tocadas.**

## Quem foi removido tenta entrar (SPEC §9.13, medido pelo teste `test_removed_person_with_no_other_clinic_gets_a_clean_refusal`)

| Quem | `POST /auth/account/login` | `POST /auth/token` |
|---|---|---|
| Já ativada, com conta pessoal | `200` com `memberships: []`, `preferred_user_id: null`, `selection_state: "selection_required"`, `clinical_session: null` | `401 Credenciais inválidas` |
| Sem conta pessoal (legado) | `401 Credenciais inválidas` | `401 Credenciais inválidas` |
| Convidada que nunca entrou | `401 Credenciais inválidas` (senha temporária invalidada) | `401 Credenciais inválidas` |

Abrir a clínica removida (`/auth/account/select`) dá `404 membership_not_found`. Se a pessoa tem outra clínica, o login lista só as outras e ela entra nelas normalmente.

## Convidar de novo

- Conta pessoal **ativada** (tem outra clínica ou já entrou): convite de vínculo de sempre (`invite_existing`), a pessoa aceita e volta.
- Conta pessoal que **nunca saiu da senha temporária** e não está em nenhuma clínica (o que "Cancelar convite" deixa): `_invite_never_activated_account` cria a linha nova na mesma conta, com senha temporária nova
  de 72 h (a antiga morre) e e-mail de primeiro acesso. `api/staff_account.py::login` acha a linha nova pendente da conta quando a original virou lápide.
- Sem conta pessoal (legado): linha nova com e-mail de primeiro acesso, como sempre.
- `invite_team_member` grava `professional_created_by_invite` (o `created` da secretarIA). O convite legado `api/onboarding.py::invite_professional` **não** grava: cai na regra segura `NULL`.
- O guarda `professional_already_linked` (3 lugares) ignora lápides.

## Leituras

`GET /doctor/team`, `/doctor/secretaries`, `/doctor/professionals` (o cadastro de agenda **inativo** de uma pessoa removida some; ativo aparece sem e-mail), contagens do `/admin/tenants`, `/admin/tenants/{id}` e `/admin/users`,
`active_staff_roles`/`active_managers`/`/internal/tenants/{id}/staff-roles`, `/internal/tenants/{id}/professional-accounts` — todos ignoram removidos. `/internal/tenants/{id}/professional-emails` ignora também **revogados**
(avisos de consulta não vão mais para quem perdeu o acesso; quem foi convidado e ainda não entrou continua recebendo, como antes). Apagar a clínica (`delete_tenant`) continua apagando tudo.
Teste de auditoria: `test_removed_row_is_invisible_to_every_listing`.

## Limites conhecidos (não é defeito)

- **Já revogados antes do deploy** (ex.: o Dr. Davi) não têm `professional_hidden_at` e **continuam oferecidos ao paciente** até serem removidos (remover sempre desliga quem já entrou) ou desligados pela API do Hub da
  secretarIA. O atalho "Devolver acesso" + revogar de novo também esconde, mas **reabre o acesso da pessoa por alguns segundos**: evitar.
- O apagamento **e a exportação** por e-mail da LGPD (`services/privacy.py`) não acham lápides (o e-mail virou `removed-<id>@example.com`; o nome e a função ficam por decisão do desenho, como histórico).
  A lápide só é alcançável pelo id da linha (admin). Apagar o nome de quem saiu é outra tarefa.
- Revogar e remover seguram a trava da clínica (e, ao remover, a da conta) durante a chamada à secretarIA (`SECRETARIA_TIMEOUT_SECONDS`, padrão 10 s); o religar do "Devolver acesso" segura só a trava da linha.
  Ordem de travas lida sem ciclo (conta → clínica → linha em remover/devolver/reenviar; clínica → linha em revogar; clínica → conta só em convidar quem nunca entrou, onde a conta não tem linha) e **medida em
  Postgres de verdade** (banco descartável; `tests/test_team_removal_postgres.py`, 48 testes, opt-in por `STAFF_TEST_POSTGRES_URL`): ~180 operações simultâneas, **nenhum deadlock, nenhum erro de banco
  inesperado, nenhum estado quebrado**; quem chega em segundo espera a vez ou recebe 404/409 limpo. O que isso custa, medido com a secretarIA falsa demorando 1,2 s: **toda a equipe da clínica** (convidar,
  remover, revogar, devolver, reenviar) espera em fila atrás da chamada; a trava da **conta pessoal** liga clínicas (uma remoção lenta atrasa o convite do mesmo e-mail em outra clínica); um "Remover" que
  chega durante a 2ª fase do "Devolver acesso" faz a fila da clínica andar atrás do Devolver. O teto por elo é `SECRETARIA_TIMEOUT_SECONDS` (10 s). Outras clínicas, com outras pessoas, não esperam.
  Relatório: `tasks/TASK-124/results/postgres-rehearsal.md`.
- `last_manager_protected` no `DELETE` não é alcançável por HTTP (quem pede já é um gestor funcionando); é defesa em profundidade e tem teste de serviço. Dono tentando se remover recebe
  `clinic_owner_protected` (a checagem do dono vem antes de `cannot_remove_self`); os dois são 409.
- As consultas futuras de quem foi revogado/removido ficam na agenda (o desligamento não cancela nada). Quem já tem consulta marcada e quer remarcar sozinho pode precisar da equipe (ver
  `secretarIA/docs/CHECKPOINT_profissional_oculto.md`).
- **Duas falhas seguidas** deixam o médico escondido sem a marca ou com ela, sempre do lado seguro (escondido, nunca oferecido por engano): a secretarIA desliga o cadastro e o banco recusa gravar a
  revogação (sem marca: só o Hub religa); ou o processo cai entre devolver o acesso e religar o cadastro (a marca fica: repetir "Devolver acesso" religa).
- **Devolver acesso** (decisão do desenho, medida): se a secretarIA não responde, a marca é **mantida** (repetir religa); se o plano recusa, a marca é **apagada** (repetir não tenta mais; só o Hub liga).
- Linha de convite antiga (sem a marca "criado pelo convite") e a secretarIA responde que o cadastro "continua ligado": remover **solta o vínculo** com o cadastro, sem tocar nele.
- **Convite duplo (D1, achado do testador, NÃO corrigido):** pessoa **nova** convidada por **duas clínicas** antes de entrar em qualquer uma; se uma cancela (ou revoga) o convite, a senha provisória
  que a outra clínica ainda espera deixa de abrir o login (`401`), porque o primeiro acesso é reconhecido só pela linha com `requires_password_change` (a da clínica que cancelou). Saída: "esqueci minha
  senha" e depois aceitar o convite. Já acontecia ao **revogar** e a remoção virou um segundo caminho. Corrigir mexe em como o núcleo de identidade reconhece o primeiro acesso (login, token de
  configuração, troca de senha): tarefa à parte, com revisão. Teste que prova o buraco: `tests/test_tester_team_journeys.py::test_j1_cancelling_one_of_two_pending_invitations_does_not_strand_the_other`
  (`xfail(strict)`: fica vermelho no dia em que alguém corrigir, para tirar a marca). Reproduzido também em Postgres de verdade, nos dois caminhos (cancelar e revogar): `tests/test_team_removal_postgres.py::
  test_c_d1_...` (também `xfail(strict)`); a saída "esqueci minha senha" funciona no Postgres (2 testes verdes).
- **Duas clínicas convidando, no mesmo instante, o mesmo e-mail novo** (medido em Postgres): uma é aceita e a outra recebe `409 email_already_registered`, mas a secretarIA **já tinha criado** o cadastro de agenda
  da segunda: sobra um cadastro de médico sem ninguém por trás naquela clínica. **Já era assim antes desta tarefa** (o convite cria o cadastro na secretarIA e só depois grava a pessoa; conferido no commit-base
  `ddd830d`); rara (mesmo instante) e não medida na caminhada aleatória. Limpar (desligar o cadastro órfão quando o 409 sai) seria uma tarefa à parte.
- **Escolher a senha no instante em que o convite é cancelado**: vence quem pegar a conta primeiro. Se foi a senha, a conta fica ativa e **sem clínica** (login `200` com lista vazia, como quem foi removido e só
  tinha aquela clínica); se foi o cancelamento, o login dá `401` e a senha provisória já está morta. Nunca fica estado pela metade.
- `GET /doctor/team` devolve os convidados (nome e função, sem e-mail) também à secretária; esconder "Convites aguardando" dela é papel do Portal (feito: só gestor).
- Cancelar um convite **não devolve** o limite diário de convites (20 por pessoa, 40 por clínica; `429 team_invite_rate_limit`). Já era assim; convidar e cancelar em ciclo pode travar o gestor até o dia seguinte.
- Remover não toca o vínculo com o PreCheck nem sessões que o PreCheck já emitiu (igual a revogar hoje): vivem no prazo dele. A pessoa removida não abre novo acesso ao PreCheck pelo brain-api.

## Testes

`tests/test_team_removal.py` (novo, 64 testes: `has_entered`, lápide, convidar de novo, revogar/devolver, remover, auditoria de listagens), `tests/test_secretaria_provisioning_active.py` (cliente real, 33; inclui
a recusa de um `200` que diz o contrário do pedido, revisão R2),
`tests/agenda_spy.py` + fixture autouse `agenda_visibility` em `tests/conftest.py` (**toda** a suíte troca `set_professional_active` por um espião; nenhum teste fala com a secretarIA de verdade),
`tests/test_internal_professional_accounts.py` (+1), pino do head único em `tests/test_migration_0041_pending_merge_acks.py` (agora `0050_team_member_removal`).
Testador independente (122 testes, dados inventados, sem rede): `tests/test_tester_world.py` (auxiliar), `test_tester_team_journeys.py` (60: convidar/cancelar, revogar/devolver, duas clínicas, proteções, falha
fechada, autorização), `test_tester_team_invisibility.py` (11: ninguém removido aparece em lista, contagem ou leitura interna), `test_tester_migration_0050.py` (4), `test_tester_secretaria_client.py` (38: o
cliente real contra HTTP simulado) e `test_tester_random_walk.py` (9: caminhada aleatória com invariantes). Levam ~3,5 min; relatório em `tasks/TASK-124/results/tester-brain-api.md`.
Ensaio em Postgres de verdade (**opt-in**): `tests/test_team_removal_postgres.py` (48; pula inteiro sem `STAFF_TEST_POSTGRES_URL`; só aceita host local e banco `task057_*`; não faz TRUNCATE; **não rodar junto**
de `test_staff_account_postgres.py` nem de `test_team_restore_postgres.py` no mesmo banco, que fazem TRUNCATE): 46 passam + 2 `xfail(strict)` (D1); leva 40–75 s; relatório em
`tasks/TASK-124/results/postgres-rehearsal.md`.
Comando: `.\.venv\Scripts\python.exe -m pytest <arquivos> -p no:cacheprovider -q`; lint só nos arquivos tocados (`ruff check`, nunca `ruff format .`).
Rodada inteira e falhas já existentes na base: `tasks/TASK-124/results/baseline.md` e `final-validation.md`.

# CHECKPOINT — Convite da Equipe mais rápido: e-mail depois da resposta (TASK-125, brain-api)

Estado em 2026-12-15: **no `main`** (commit `31cd12d`, a partir de `16e9225`; enviado a pedido do dono), **sem deploy** — o deploy é do dono. Registro da tarefa: `tasks/TASK-125/TASK.md` (workspace BRAIN).
Achado de origem: A2 da validação em produção da TASK-124 — convidar levava 6–7,5 s e reenviar ~3 s (`tasks/TASK-124/results/production-validation.md`, §5).

## Ordem de deploy (só com autorização do dono)

1. **secretarIA (só a API)** — aceita `defer_followups` (docs da secretarIA: `CHECKPOINT_convite_rapido.md`).
2. **brain-api** (este código).
3. **Portal** (Brain-Message-Frontend) — recarrega a lista sozinho enquanto alguém está "na fila".

Qualquer ordem funciona: sem migração, sem variável nova. brain-api novo com secretarIA antiga = convite ainda lento (a secretarIA antiga ignora o campo novo), porém correto. Portal antigo com brain-api novo = a lista mostra "Boas-vindas na fila" até o gestor atualizar.

## O que muda

- **`defer`** (`services/team.py`): `invite_team_member`, `resend_member_first_access`, `deliver_first_access`, `_invite_never_activated_account` e (`services/staff_invitations.py`) `invite_existing`, `deliver_invitation`, `resend_invitation` ganham um argumento opcional `defer` — o `BackgroundTasks.add_task` da rota. **Sem `defer` nada muda** (onboarding, `restore_member_access` e os testes antigos continuam entregando na hora).
  As rotas `POST /doctor/team/invites` e `POST /doctor/team/{user_id}/first-access/resend` (`api/team.py`) passam `defer`.
- **Com `defer`** a linha vai para `invite_delivery_status = "queued"` (valor que o contrato já tinha) por um UPDATE guardado (só a partir de `not_requested`, na versão de credencial atual), a resposta sai com `delivery_status: "queued"` e, **depois** dela, um job envia o e-mail e grava `sent` ou `failed`.
- **`services/invite_delivery.py`** (novo): `send_first_access` (senha provisória) e `send_membership_invite` (convite para conta que já existe; grava também `StaffMembershipInvite.delivery_status`). O job abre as **próprias sessões curtas** na mesma base da requisição (`session_factory_of(session)`: `session.bind`, `expire_on_commit=False`) e não segura conexão enquanto o SMTP conversa.
  **A sessão da requisição NÃO está fechada quando o job roda**: o FastAPI só a fecha depois da resposta *e* das tarefas de fundo (conferido em `fastapi/routing.py` e `starlette/responses.py` das versões fixadas). Por isso o serviço (`_queue_first_access`, `_queue_invitation`) lê a linha de volta **dentro** da transação que a gravou e só então faz o `commit` — nenhuma transação fica aberta quando a resposta sai, e nenhuma conexão do pool fica "idle in transaction" durante o SMTP (achado R1 da revisão independente; teste que o prova: ver abaixo).
- **bcrypt em thread** (`team._hash` = `asyncio.to_thread(hash_password, …)`); o reenviar calcula **um** hash, usado pela conta e pelo usuário.
- **`create_professional(..., defer_followups=True)`** (`services/secretaria_provisioning.py`) só no convite de médico da Equipe com `defer`: o corpo ganha `"defer_followups": true`; ausente = como antes.

## Guarda do job (por que um job atrasado não faz mal)

O job só **envia** se o convite ainda vale e só **grava** o resultado na mesma linha, mesma versão de credencial e ainda `queued`:

- mesma `credential_version`; o status continua `queued`;
- primeiro acesso: `requires_password_change`, a senha provisória não expirou; convite de vínculo: `membership_pending`, mesmo `token_hash` e `membership_version`, não aceito, não expirado;
- a pessoa não foi revogada nem removida.

Reenviar, cancelar, revogar, remover ou convidar de novo no intervalo mudam a versão/estado e o job velho some sozinho (nada é enviado, nada é gravado). Um job que roda duas vezes envia uma vez. O job **nunca levanta** e só registra `code=<tipo do erro>`: nunca a senha, o link nem o e-mail. Falha de envio = `failed` (a lista mostra "Falha no envio"; "Reenviar" tenta de novo).

## Contrato (rotas `/doctor/team`, gestor da clínica)

| Rota | Antes | Agora |
|---|---|---|
| `POST /doctor/team/invites` | `delivery_status` `sent`/`failed` na resposta | `queued` (o estado final aparece em `GET /doctor/team`) |
| `POST /doctor/team/{id}/first-access/resend` | idem | idem |
| `POST /doctor/team/{id}/restore` | `sent`/`failed` | **igual** (continua síncrono) |

## Limites conhecidos

- Se o servidor reiniciar nos poucos segundos entre a resposta e o job, a linha fica `queued` (o e-mail não saiu): "Reenviar" resolve. Não há fila durável: o job roda no próprio processo da API (`BackgroundTasks`), como o envio de e-mail já rodava dentro da requisição; o caso é raro e fica visível na lista.
- Mudar a gestão (`set_member_management`) de um convite pendente nesse intervalo zera o status para `not_requested` (semântica que já existia no convite de vínculo; agora também no primeiro acesso que ainda está `queued`, porque a versão mudou e o job velho não envia nem grava): a linha não fica "na fila" para sempre, e "Reenviar" manda um e-mail novo (achado R3).
- O Portal conta o tempo: se depois de ≈ 20 s a lista ainda mostra alguém "na fila" (servidor reiniciado, ou servidor de e-mail muito lento), ele avisa que o e-mail "ainda não saiu" e aponta o "Reenviar".
- Fora do pedido, deixado como está: `remove_member` e `_restore_access` ainda calculam hash de senha dentro do laço de eventos (achado R4, ~0,25 s só quando há senha nova). Quem cancela/remove/restaura não foi medido como lento (A2 só mediu convidar e reenviar).
- `tests/team_auto_email_acceptance.py` (script manual, fora do pytest) foi ajustado para esperar o e-mail depois da resposta, **mas não foi executado**: pede um Postgres descartável na porta 55458.
- Ganho esperado (a confirmar em produção depois do deploy): convidar ≈ 1 s, reenviar < 1 s. Medição de produção da TASK-125: pendente.

## Testes

`tests/test_team_deferred_delivery.py` (novo, 30 testes): fila antes do envio, envio único, `sent`/`failed`, nenhuma senha em log, guardas do primeiro acesso (revogado, removido, versão nova, expirado, já entrou) e do convite de vínculo (aceito, expirado, revogado, removido), job velho contra reenviar, execução dupla, sem `defer` igual a antes, bcrypt fora do laço (`threading.get_ident`), reenviar com um hash só, convite de vínculo (as duas linhas), `defer_followups` só no convite de médico com `defer`, e rotas de ponta a ponta.
Depois da revisão independente: **nenhuma transação aberta** quando a resposta sai (primeiro acesso e convite de vínculo, convite e reenvio — `Session.in_transaction()` falso) e, pela rota, a sessão que a rota usou **não** está em transação no instante em que o job envia o e-mail (os 3 testes estavam vermelhos antes da correção); mudar a gestão com o primeiro acesso `queued` zera o status, o job velho não envia e o "Reenviar" depois envia e grava `sent`.
`tests/test_team.py`: duas asserções passaram para o contrato novo (`queued` na resposta; o estado final na lista).

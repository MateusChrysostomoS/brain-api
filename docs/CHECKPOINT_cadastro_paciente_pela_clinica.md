# CHECKPOINT — a clínica cadastra o paciente por e-mail e código (TASK-112)

**Estado (2026-12-03):** construído, testado e commitado na branch `task/TASK-112-consulta-revisao`. Sem push, sem
deploy. **Migrações `0043_staff_patient_registrations` (só cria uma tabela) e `0044_account_terms_pending` (só cria uma
coluna) antes do código.**
Registro completo: `C:\TECH\BRAIN\tasks\TASK-112\TASK.md`.

> A 0043 parte da `0041`. A `0042_pending_email_fingerprint` é da TASK-109, ainda fora da `main`, e parte da mesma 0041.
> Quem entrar por último aponta o `down_revision` para a outra.

## Rotas (`api/portal/staff_patients.py`; a clínica sai sempre do token da equipe)

- `POST /doctor/portal-patients/search {q?, limit?}` → `{items:[{patient_ref,name,email}], truncated}`. É POST para o
  nome e o e-mail digitados não irem para a URL nem para os logs de acesso.
- `GET /doctor/patient-registrations` → cadastros esperando código ou nome.
- `POST /doctor/patient-registrations {email}`, `POST …/{id}/resend`, `…/{id}/verify {code}`, `…/{id}/name {name}`,
  `DELETE …/{id}`.
- Interno, para a secretarIA: `POST /internal/brain-message/registered-patient {tenant_id, external_id}`.

## Regras (`services/portal/staff_patients.py`)

- O nome de quem já tem conta só aparece **depois** do código. Conta existente: é ligada à clínica com o nome que o
  paciente escolheu. Conta nova: a clínica digita o nome, que nunca vence o que o próprio paciente der depois.
- O código vale 24 h, serve só para aquele cadastro e **não abre a conta**. Tentativas por código como no login
  (`PATIENT_OTP_MAX_ATTEMPTS`).
- Tetos próprios (`STAFF_PATIENT_REGISTRATION_*`, todos com padrão; nenhuma variável nova é obrigatória): 60 códigos por
  hora e 200 por dia por clínica; 3 por hora e 5 por dia para o mesmo endereço.
- Cadastro não terminado sai da lista 7 dias depois do último código.
- Toda pessoa da equipe pode buscar os pacientes cadastrados na clínica por nome e e-mail.

## Aceite dos Termos: um por CONTA do Portal (`services/portal/patient_access.py`)

- Regra do dono e dos Termos publicados (item 3.1): o "Concordo" dado uma vez vale em todas as clínicas da mesma conta.
- `message_patient_accounts.terms_pending`: verdadeiro em toda conta **nova** (cadastrada pela clínica ou criada pelo
  login), até alguém registrar um "Concordo". Contas que já existiam ficam `false`: não são perguntadas de novo.
- Cadastrar ou entrar com o código **não é aceitar**. O "Concordo" dado numa visita só vale para a conta depois que o
  código prova o e-mail.
- `POST /internal/brain-message/pending-identity` ganhou `terms_pending` (aditivo). Novo: `POST
  /internal/brain-message/terms-acceptance {tenant_id, external_id}` → `{status:"recorded"}`; repetir não grava de novo.
- Fim do cadastro (ou busca de quem já era cadastrado): `message_switchboard.announce_registered_patient` avisa a
  secretarIA em segundo plano, para o paciente aparecer no Chat da clínica. Falhar nunca derruba o cadastro.

**Aceito como está:** reenviar dá novas tentativas de código (cerca de 25 palpites por dia por endereço, num código de 6
dígitos que não abre conta).

Testes: `tests/test_staff_patients.py`, `test_account_terms.py`, `test_mailer.py`. Pendência: texto legal do consentimento desse cadastro.

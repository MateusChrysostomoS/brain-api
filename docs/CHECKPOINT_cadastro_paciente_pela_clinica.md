# CHECKPOINT — a clínica cadastra o paciente por e-mail e código (TASK-112)

**Estado (2026-12-03):** construído, testado e commitado na branch `task/TASK-112-consulta-revisao`. Sem push, sem
deploy. **Migração `0043_staff_patient_registrations` antes do código** (só cria uma tabela).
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

**Aceito como está:** reenviar dá novas tentativas de código (cerca de 25 palpites por dia por endereço, num código de 6
dígitos que não abre conta).

Testes: `tests/test_staff_patients.py`, `test_mailer.py`. Pendência: texto legal do consentimento desse cadastro.

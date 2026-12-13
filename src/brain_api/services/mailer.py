"""Outbound authentication e-mail — brain-api's own SMTP sender.

Until TASK-056 every e-mail of this service went through secretarIA
(`POST /internal/notifications/email`). Authentication mail is the identity authority's
job, so the four auth templates live HERE now; secretarIA keeps only its own product mail
(`connection_success` still goes through `secretaria_provisioning`).

Contract: `send_email` NEVER raises and returns whether the message was handed to the SMTP
server. Rendering is STRICT — a missing variable is a code defect and refuses the send,
instead of mailing a literal `{placeholder}`. Logs carry the template id and the outcome
only: never the recipient, the body, a code, a password or a link.

Same transport as secretarIA's sender (stdlib `smtplib` in a worker thread, 15 s timeout),
so a slow mail server never blocks the event loop — but STARTTLS here VERIFIES the server
certificate, and credentials are refused on a connection without TLS.
"""

import asyncio
import re
import smtplib
import ssl
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import EmailMessage

from brain_api.config import get_settings
from brain_api.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class EmailTemplate:
    subject: str
    body: str


TEMPLATES: dict[str, EmailTemplate] = {
    "signup_email_code": EmailTemplate(
        subject="Confirme seu e-mail para o cadastro — Brain",
        body=(
            "Seu código para continuar o cadastro na Brain é:\n\n{code}\n\n"
            "Ele expira em {ttl_minutes} minutos e só pode ser usado uma vez. "
            "Se você não solicitou o código, ignore este e-mail.\n\n— Equipe Brain"
        ),
    ),
    "staff_membership_invite": EmailTemplate(
        subject="Convite para a equipe da {clinic_name} — Brain",
        body=(
            "Olá, {name}!\n\nA clínica “{clinic_name}” convidou você para sua equipe.\n"
            "Entre com sua conta pessoal e aceite o convite: {link}\n\n"
            "Sua senha pessoal continua a mesma. Este convite expira em 72 horas "
            "e só pode ser aceito pela sua conta.\n\n— Equipe Brain"
        ),
    ),
    # Staff password reset — api/auth.py::password_reset_request.
    "password_reset_code": EmailTemplate(
        subject="Seu código para redefinir a senha — Brain",
        body=(
            "Olá, {name}!\n\n"
            "Recebemos um pedido para redefinir a senha da sua conta Brain.\n\n"
            "Seu código é:\n\n"
            "{code}\n\n"
            "Ele expira em {ttl_minutes} minutos e só pode ser usado uma vez. "
            "Não compartilhe este código com ninguém.\n\n"
            "Se você não pediu a redefinição, ignore este e-mail — sua senha continua a mesma.\n\n"
            "— Equipe Brain"
        ),
    ),
    # Team first access — services/team.py::deliver_first_access.
    "staff_temporary_password": EmailTemplate(
        subject="Bem-vindo(a) à equipe da {clinic_name} — Brain",
        body=(
            "Olá, {name}!\n\nBem-vindo(a) à equipe da “{clinic_name}”.\n\n"
            "Seu e-mail de acesso: {email}\nSua senha temporária: {temporary_password}\n\n"
            "Acesse o portal: {login_url}\n\n"
            "No primeiro acesso, você deverá criar sua senha pessoal antes de usar o portal. "
            "A senha temporária expira em 72 horas. Não compartilhe sua senha.\n\n— Equipe Brain"
        ),
    ),
    # Professional / secretary invite — api/onboarding.py.
    "professional_invite": EmailTemplate(
        subject="Você foi convidado(a) para a equipe da {clinic_name} — Brain",
        body=(
            "Olá, {name}!\n\n"
            "Você foi adicionado(a) à equipe da “{clinic_name}” na Brain.\n\n"
            "Para definir sua senha e acessar o painel, abra o link abaixo:\n"
            "{link}\n\n"
            "Este link é de uso único e expira em 72 horas.\n\n"
            "— Equipe Brain"
        ),
    ),
    # Patient access code — api/portal/patient_access.py and api/portal/internal.py.
    # ONLY code + ttl: the request answers alike whether or not the clinic exists, so
    # naming a clinic here would leak in the inbox what the endpoint refuses to leak.
    "patient_access_otp": EmailTemplate(
        subject="Seu código de acesso — Brain",
        body=(
            "Olá!\n\n"
            "Seu código para entrar na conversa com a clínica é:\n\n"
            "{code}\n\n"
            "Ele expira em {ttl_minutes} minutos e só pode ser usado uma vez.\n\n"
            "Se você não pediu esse código, pode ignorar este e-mail — ninguém entra "
            "na conversa sem ele.\n\n"
            "— Equipe Brain"
        ),
    ),
    # The patient is moving the Portal account to a NEW address (TASK-113,
    # api/portal/patient_access.py::request_email_change_code). Sent to the new address only;
    # this code changes the account's e-mail and never opens it.
    "patient_email_change_code": EmailTemplate(
        subject="Confirme seu novo e-mail — Brain",
        body=(
            "Olá!\n\n"
            "Recebemos um pedido para usar este e-mail na sua conta do Portal Brain.\n\n"
            "Seu código de confirmação é:\n\n"
            "{code}\n\n"
            "Ele expira em {ttl_minutes} minutos e só pode ser usado uma vez.\n\n"
            "Se você não pediu essa troca, ignore este e-mail — nada muda sem o código.\n\n"
            "— Equipe Brain"
        ),
    ),
    # A staff member moves their OWN login to a new address (TASK-121,
    # api/staff_account.py::request_email_code). Sent to the new address only.
    "staff_email_change_code": EmailTemplate(
        subject="Confirme seu novo e-mail de acesso — Brain",
        body=(
            "Olá, {name}!\n\n"
            "Recebemos um pedido para usar este e-mail como o seu acesso ao Portal Brain.\n\n"
            "Seu código de confirmação é:\n\n"
            "{code}\n\n"
            "Ele expira em {ttl_minutes} minutos e só pode ser usado uma vez. "
            "Não compartilhe este código com ninguém.\n\n"
            "Se você não pediu essa troca, ignore este e-mail — nada muda sem o código.\n\n"
            "— Equipe Brain"
        ),
    ),
    # Sent to the OLD address once the change went through (TASK-121,
    # api/staff_account.py::change_email). The new address appears masked only.
    "staff_email_changed_notice": EmailTemplate(
        subject="Seu e-mail de acesso foi trocado — Brain",
        body=(
            "Olá, {name}!\n\n"
            "O e-mail de acesso da sua conta no Portal Brain foi trocado para "
            "{masked_new_email}. A partir de agora, este endereço não entra mais no Portal.\n\n"
            "Se foi você, não precisa fazer nada.\n\n"
            "Se não foi você, fale com o gestor da sua clínica ou com o suporte da Brain "
            "o quanto antes.\n\n"
            "— Equipe Brain"
        ),
    ),
    # The clinic is registering this patient — services/portal/staff_patients.py (TASK-112).
    # Unlike the login code, the patient is EXPECTED to tell this one to the clinic, so the
    # message says who asked and that silence is the right answer to an unknown request.
    "staff_patient_registration": EmailTemplate(
        subject="{clinic_name} quer cadastrar você — Brain",
        body=(
            "Olá!\n\n"
            "{clinic_name} está fazendo o seu cadastro na Brain para marcar e "
            "acompanhar as suas consultas.\n\n"
            "Seu código é:\n\n"
            "{code}\n\n"
            "Se você está falando com a clínica, diga este código para a pessoa que está "
            "atendendo você. Ele vale por {ttl_hours} horas, serve só para esse cadastro e "
            "não abre a sua conta.\n\n"
            "Se você não reconhece esse pedido, não diga o código a ninguém e ignore este "
            "e-mail: nada será cadastrado.\n\n"
            "— Equipe Brain"
        ),
    ),
    # Payment overdue or canceled — services/payment_notices.py (TASK-093), to each active
    # gestor of the clinic. ONLY the clinic name, the link to Brain's billing screen and
    # `reason`, one of payment_notices.RENEWAL_REASONS / CANCELED_REASON (owner, 2026-12-11).
    "payment_attention": EmailTemplate(
        subject="O pagamento da {clinic_name} não está em dia — Brain",
        body=(
            "Olá!\n\n"
            "O pagamento da assinatura da {clinic_name} na Brain não está em dia. {reason}\n\n"
            "Enquanto ele não for regularizado, a secretária fica desligada e não responde "
            "aos pacientes. Você e sua equipe continuam podendo entrar no Portal e "
            "configurar tudo.\n\n"
            "Para regularizar o pagamento, acesse:\n"
            "{link}\n\n"
            "— Equipe Brain"
        ),
    ),
    # First charge of a new subscription declined or waiting for the bank (TASK-115) —
    # services/pending_payment.py. `link` is Stripe's hosted invoice page; `reason` is one of
    # `pending_payment.MAIL_REASONS` (why it failed + what to do; owner, 2026-12-11).
    "first_charge_pending": EmailTemplate(
        subject="Falta concluir o pagamento da {clinic_name} — Brain",
        body=(
            "Olá!\n\n"
            "A cobrança da assinatura da {clinic_name} na Brain não foi concluída: "
            "{reason} na página segura de pagamento:\n"
            "{link}\n\n"
            "O prazo é de 23 horas a partir da compra. Depois disso ela é cancelada, nada é "
            "cobrado e será preciso contratar de novo.\n\n"
            "— Equipe Brain"
        ),
    ),
    # TASK-093 follow-up (owner, 2026-11-24) — the same notice for a clinic that has PreCheck
    # but not the secretary (services/payment_notices.py). Same three variables, nothing else.
    "payment_attention_precheck": EmailTemplate(
        subject="O pagamento da {clinic_name} não está em dia — Brain",
        body=(
            "Olá!\n\n"
            "O pagamento da assinatura da {clinic_name} na Brain não está em dia. {reason}\n\n"
            "Para manter ou retomar as anamneses (PreCheck), regularize o pagamento. Você e "
            "sua equipe continuam podendo entrar no Portal.\n\n"
            "Para regularizar o pagamento, acesse:\n"
            "{link}\n\n"
            "— Equipe Brain"
        ),
    ),
}


def is_configured() -> bool:
    return bool(get_settings().SMTP_HOST.strip())


def _header(value: str) -> str:
    """One line, no CR/LF: header values carry clinic-supplied text (clinic_name)."""
    return " ".join(str(value).splitlines()).strip()


def _display_label(value: object, fallback: str) -> str:
    """Render profile data as a single name, with no address or clickable URL."""
    label = " ".join(unicodedata.normalize("NFKC", str(value)).split())
    if (
        not label
        or len(label) > 80
        or re.search(r"\S\.\S", label)
        or any(
            unicodedata.category(character)[0] not in ("L", "M", "N")
            and character not in " .-'’&()"
            for character in label
        )
    ):
        return fallback
    return label


def render(template: str, variables: Mapping[str, object]) -> tuple[str, str]:
    """(subject, body). Raises KeyError for an unknown template or a missing variable."""
    tpl = TEMPLATES[template]
    values = dict(variables)
    for key, fallback in (("name", "pessoa convidada"), ("clinic_name", "clínica contratante")):
        if key in values:
            values[key] = _display_label(values[key], fallback)
    return _header(tpl.subject.format_map(values)), tpl.body.format_map(values)


def _smtp_send(to: str, subject: str, body: str) -> None:
    """Blocking send — always called through `asyncio.to_thread`."""
    settings = get_settings()
    from_addr = settings.EMAIL_FROM_ADDRESS or settings.SMTP_USERNAME
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = (
        f"{settings.EMAIL_FROM_NAME} <{from_addr}>" if settings.EMAIL_FROM_NAME else from_addr
    )
    message["To"] = to
    message.set_content(body)
    credentials = bool(settings.SMTP_USERNAME and settings.SMTP_PASSWORD)
    if credentials and not settings.SMTP_USE_TLS:
        # Never put the mail account's password (or the codes and temporary passwords
        # in the body) on a cleartext connection. Without credentials — a local sink —
        # plain SMTP stays possible.
        raise RuntimeError("smtp_credentials_require_tls")
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as smtp:
        if settings.SMTP_USE_TLS:
            # `starttls()` without a context does NOT verify the certificate or the
            # hostname; the default context does both (TASK-056 review F1).
            smtp.starttls(context=ssl.create_default_context())
        if credentials:
            smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
        smtp.send_message(message)


async def send_email(to: str, template: str, variables: Mapping[str, object]) -> bool:
    """Render and send one authentication e-mail. NEVER raises."""
    if not is_configured():
        logger.warning("email_not_configured", template=template)
        return False
    if template not in TEMPLATES:
        logger.error("email_unknown_template", template=template)
        return False
    try:
        subject, body = render(template, variables)
    except (KeyError, IndexError, ValueError) as exc:
        logger.error("email_render_failed", template=template, error_type=type(exc).__name__)
        return False
    try:
        await asyncio.to_thread(_smtp_send, _header(to), subject, body)
    except Exception as exc:  # noqa: BLE001 — the contract is "never raises"
        logger.warning("email_send_failed", template=template, error_type=type(exc).__name__)
        return False
    logger.info("email_sent", template=template)
    return True

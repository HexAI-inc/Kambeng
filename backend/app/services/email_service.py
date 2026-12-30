import logging
from pathlib import Path

import resend
from jinja2 import Environment, FileSystemLoader, TemplateNotFound, select_autoescape
from resend.exceptions import ResendError

from app.core.config import settings

logger = logging.getLogger(__name__)

# Initialize the Resend client with your API key
resend.api_key = settings.RESEND_API_KEY

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates" / "emails"
jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)


def render_template(template_name: str, **context: object) -> str:
    base_context = {
        "app_name": "Kambeng",
        "brand_color": "#14784a",
        "brand_dark": "#0f5e3a",
        "brand_color_soft": "#e6f4ec",
        "brand_accent": "#e8650f",
        "brand_accent_ink": "#b9500b",
        "brand_accent_soft": "#fdf0e6",
        "brand_bg": "#f6f4ef",
        "brand_surface": "#ffffff",
        "brand_soft": "#faf9f5",
        "brand_text": "#15201a",
        "brand_body": "#36443c",
        "brand_muted": "#626d66",
        "frontend_url": settings.FRONTEND_URL.rstrip("/"),
    }

    try:
        template = jinja_env.get_template(template_name)
        return template.render(**base_context, **context)
    except TemplateNotFound:
        logger.error("Email template not found", extra={"template": template_name})
        return ""

def send_email(to_email: str, subject: str, html_content: str) -> bool:
    """
    Sends an email using the Resend service.
    In testing/dev without a verified domain, 'to_email' must be the email address your Resend account is registered with.
    """
    if not settings.RESEND_API_KEY or settings.ENVIRONMENT == "test":
        logger.warning(f"MOCK EMAIL to {to_email}: {subject} | {html_content}")
        return True

    params = {
        "from": settings.RESEND_FROM_EMAIL,
        "to": to_email,
        "subject": subject,
        "html": html_content,
    }

    try:
        email = resend.Emails.send(params)
        logger.info(f"Email sent successfully to {to_email}")
        return True
    except Exception as e:
        logger.error(f"Failed to send email to {to_email}: {str(e)}")
        return False


def deliver_notice(to_email: str, subject: str, html_content: str, key: str) -> tuple[str, str | None]:
    """Send an email that must arrive once, and say what happened to it:

    sent     — accepted by the mail service
    refused  — this address was not accepted; trying again won't help
    failed   — certainly not sent (quota, rate limit, account); try again later
    unclear  — no usable answer, so it may have been sent

    The mail service remembers `key` for 24 hours. Repeating a call with the
    same key in that time never sends a second email.
    """
    if not settings.RESEND_API_KEY or settings.ENVIRONMENT == "test":
        logger.warning(f"MOCK EMAIL to {to_email}: {subject}")
        return "sent", None

    params = {"from": settings.RESEND_FROM_EMAIL, "to": to_email, "subject": subject, "html": html_content}
    try:
        resend.Emails.send(params, {"idempotency_key": key})
        return "sent", None
    except ResendError as exc:
        code, message = int(exc.code), str(exc.message).strip()
        if exc.error_type == "invalid_idempotent_request":
            return "sent", None  # the first call with this key went through
        if code >= 500 or exc.error_type == "concurrent_idempotent_requests":
            return "unclear", message
        # Our own account or sender address can fail with the same codes as a
        # bad recipient. That is not the user's address being refused.
        ours = any(word in message.lower() for word in ("api key", "`from`"))
        if code in (400, 422) and not ours:
            return "refused", message
        return "failed", message
    except Exception as exc:
        return "unclear", str(exc)


def render_password_reset_email(full_name: str, reset_link: str) -> str:
    return render_template(
        "password_reset.html",
        full_name=full_name,
        reset_link=reset_link,
    )


def render_email_verification_email(full_name: str, verification_code: str, wave_number: str) -> str:
    return render_template(
        "verify_email.html",
        full_name=full_name,
        verification_code=verification_code,
        wave_number=wave_number,
    )


def render_recurring_donation_reminder(
    donor_name: str,
    campaign_title: str,
    amount: float,
    frequency: str,
    payment_link: str,
) -> str:
    return render_template(
        "recurring_donation_reminder.html",
        donor_name=donor_name,
        campaign_title=campaign_title,
        amount=f"{amount:,.0f}",
        frequency=frequency,
        payment_link=payment_link,
    )


def render_recurring_donation_confirmation_email(
    full_name: str,
    campaign_title: str,
    amount: float,
    frequency: str,
    next_charge_date: str,
) -> str:
    return render_template(
        "recurring_donation_confirmation.html",
        full_name=full_name,
        campaign_title=campaign_title,
        amount=f"{amount:,.0f}",
        frequency=frequency,
        next_charge_date=next_charge_date,
    )


def render_recurring_donation_issue_email(
    full_name: str,
    campaign_title: str,
    amount: float,
) -> str:
    return render_template(
        "recurring_donation_issue.html",
        full_name=full_name,
        campaign_title=campaign_title,
        amount=f"{amount:,.0f}",
    )


def render_kyc_submission_review(full_name: str, user_email: str, document_type: str, review_link: str) -> str:
    return render_template(
        "kyc_submission_review.html",
        full_name=full_name,
        user_email=user_email,
        document_type=document_type,
        review_link=review_link,
    )


def render_campaign_update_notification(
    full_name: str,
    campaign_title: str,
    update_title: str | None,
    update_preview: str,
    campaign_link: str,
) -> str:
    return render_template(
        "campaign_update_notification.html",
        full_name=full_name,
        campaign_title=campaign_title,
        update_title=update_title,
        update_preview=update_preview,
        campaign_link=campaign_link,
    )


def render_followed_organizer_new_campaign(
    full_name: str,
    organizer_name: str,
    campaign_title: str,
    campaign_link: str,
    profile_link: str,
) -> str:
    return render_template(
        "followed_organizer_new_campaign.html",
        full_name=full_name,
        organizer_name=organizer_name,
        campaign_title=campaign_title,
        campaign_link=campaign_link,
        profile_link=profile_link,
    )


def render_kyc_pending_reminder(pending_count: int, submissions: list, queue_link: str) -> str:
    return render_template(
        "kyc_pending_reminder.html",
        pending_count=pending_count,
        submissions=submissions,
        queue_link=queue_link,
    )


def render_kyc_approved_email(full_name: str, dashboard_link: str) -> str:
    return render_template(
        "kyc_approved.html",
        full_name=full_name,
        dashboard_link=dashboard_link,
    )


def render_kyc_rejected_email(full_name: str, rejection_reason: str, kyc_link: str) -> str:
    return render_template(
        "kyc_rejected.html",
        full_name=full_name,
        rejection_reason=rejection_reason,
        kyc_link=kyc_link,
    )


def render_org_verification_submission_review(
    full_name: str, user_email: str, organization_name: str, evidence_type: str, review_link: str
) -> str:
    return render_template(
        "org_verification_submission_review.html",
        full_name=full_name,
        user_email=user_email,
        organization_name=organization_name,
        evidence_type=evidence_type,
        review_link=review_link,
    )


def render_org_verification_approved_email(
    full_name: str, organization_name: str, payout_wave_number: str, dashboard_link: str
) -> str:
    return render_template(
        "org_verification_approved.html",
        full_name=full_name,
        organization_name=organization_name,
        payout_wave_number=payout_wave_number,
        dashboard_link=dashboard_link,
    )


def render_org_verification_rejected_email(
    full_name: str, organization_name: str, rejection_reason: str, dashboard_link: str
) -> str:
    return render_template(
        "org_verification_rejected.html",
        full_name=full_name,
        organization_name=organization_name,
        rejection_reason=rejection_reason,
        dashboard_link=dashboard_link,
    )


def render_withdrawal_approval_needed_email(
    full_name: str, requester_name: str, organization_name: str, campaign_title: str, amount: float, review_link: str
) -> str:
    return render_template(
        "withdrawal_approval_needed.html",
        full_name=full_name,
        requester_name=requester_name,
        organization_name=organization_name,
        campaign_title=campaign_title,
        amount=f"{amount:,.0f}",
        review_link=review_link,
    )


def render_organization_invite_email(
    full_name: str, inviter_name: str, organization_name: str, title: str | None, accept_link: str
) -> str:
    return render_template(
        "organization_invite.html",
        full_name=full_name,
        inviter_name=inviter_name,
        organization_name=organization_name,
        title=title,
        accept_link=accept_link,
    )


def render_receipt_reminder_email(
    full_name: str, campaign_title: str, amount: float, unaccounted: float, update_link: str
) -> str:
    return render_template(
        "receipt_reminder.html",
        full_name=full_name,
        campaign_title=campaign_title,
        amount=f"{amount:,.0f}",
        unaccounted=f"{unaccounted:,.0f}",
        update_link=update_link,
    )


def render_withdrawal_initiated_email(
    full_name: str,
    campaign_title: str,
    gross_amount: float,
    hexai_fee: float,
    platform_fee: float,
    net_amount: float,
    wave_number: str,
    reference: str,
) -> str:
    return render_template(
        "withdrawal_initiated.html",
        full_name=full_name,
        campaign_title=campaign_title,
        gross_amount=f"{gross_amount:,.0f}",
        hexai_fee=f"{hexai_fee:,.0f}",
        platform_fee=f"{platform_fee:,.0f}",
        net_amount=f"{net_amount:,.0f}",
        wave_number=wave_number,
        reference=reference,
    )


def render_withdrawal_confirmed_email(
    full_name: str,
    campaign_title: str,
    net_amount: float,
    wave_number: str,
    reference: str,
    dashboard_link: str,
    update_link: str | None = None,
) -> str:
    return render_template(
        "withdrawal_confirmed.html",
        full_name=full_name,
        campaign_title=campaign_title,
        net_amount=f"{net_amount:,.0f}",
        wave_number=wave_number,
        reference=reference,
        dashboard_link=dashboard_link,
        update_link=update_link,
    )


def render_moderation_warning_email(
    full_name: str,
    reason: str,
    warning_message: str,
    dashboard_link: str,
) -> str:
    return render_template(
        "moderation_warning.html",
        full_name=full_name,
        reason=reason,
        warning_message=warning_message,
        dashboard_link=dashboard_link,
    )


def render_withdrawal_failed_email(
    full_name: str,
    campaign_title: str,
    gross_amount: float,
    wave_number: str,
    reference: str,
    dashboard_link: str,
) -> str:
    return render_template(
        "withdrawal_failed.html",
        full_name=full_name,
        campaign_title=campaign_title,
        gross_amount=f"{gross_amount:,.0f}",
        wave_number=wave_number,
        reference=reference,
        dashboard_link=dashboard_link,
    )


def render_fee_change_notice_email(rail: str, start: str, old_fee: str, new_fee: str, examples: list[dict]) -> str:
    return render_template(
        "fee_change_notice.html", rail=rail, start=start, old_fee=old_fee, new_fee=new_fee, examples=examples
    )


def render_refund_needs_admin_email(problem: str, facts: list[tuple[str, str]], next_step: str, link: str) -> str:
    return render_template("refund_needs_admin.html", problem=problem, facts=facts, next_step=next_step, link=link)


def render_fee_change_cancelled_email(rail: str, start: str, old_fee: str) -> str:
    return render_template("fee_change_cancelled.html", rail=rail, start=start, old_fee=old_fee)

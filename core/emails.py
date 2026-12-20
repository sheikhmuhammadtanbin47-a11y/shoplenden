"""Proof/summary email on every ledger write (baki/payment/return).

Sending: Brevo HTTPS API first (BREVO_API_KEY env) because Render
free blocks outgoing SMTP; Gmail SMTP is the fallback when no Brevo
key is set. Honest behaviour: without either configured, summaries
stay PENDING in the queue, shown on the shopkeeper dashboard —
never marked sent without being sent. Keys/passwords live only in
Render Environment, never in code/GitHub/chat.
"""
import json
import logging
import re
import smtplib
import urllib.error
import urllib.request

from django.conf import settings
from django.core.mail import EmailMessage
from django.utils import timezone

from .models import EmailSummary, LedgerEntry

logger = logging.getLogger(__name__)

KIND_LABEL = {
    LedgerEntry.Kind.BAKI: "new due (baki) written",
    LedgerEntry.Kind.PAYMENT: "payment recorded",
    LedgerEntry.Kind.RETURN: "goods return recorded",
}


def smtp_configured():
    return bool(getattr(settings, "EMAIL_HOST", "")
                and getattr(settings, "EMAIL_HOST_USER", "")
                and getattr(settings, "EMAIL_HOST_PASSWORD", ""))


def brevo_configured():
    return bool(getattr(settings, "BREVO_API_KEY", ""))


def email_configured():
    return brevo_configured() or smtp_configured()


class BrevoError(Exception):
    """Brevo API rejected/failed the send (message is redacted)."""


def _brevo_sender(summary):
    return (getattr(settings, "SHOP_GMAIL", "")
            or getattr(settings, "EMAIL_HOST_USER", "")
            or summary.from_email or "")


def _send_brevo(summary):
    """Send via Brevo transactional HTTPS API (works where SMTP
    ports are blocked, e.g. Render free). Raises BrevoError."""
    sender_email = _brevo_sender(summary)
    if not sender_email:
        raise BrevoError(
            "No sender Gmail set: set SHOP_GMAIL (or EMAIL_HOST_USER) "
            "in Render Environment and verify it in Brevo.")
    shop_name = summary.shop.name if summary.shop else "ShopPulse"
    payload = {
        "sender": {"name": shop_name, "email": sender_email},
        "to": [{"email": summary.to_email}],
        "subject": summary.subject,
        "textContent": summary.body,
    }
    if summary.from_email and summary.from_email != sender_email:
        payload["replyTo"] = {"email": summary.from_email}
    request = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": settings.BREVO_API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
                request, timeout=getattr(settings, "EMAIL_TIMEOUT", 10)
        ) as response:
            status = getattr(response, "status", 200)
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise BrevoError(
            f"Brevo API HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BrevoError(f"Brevo API unreachable: {exc}") from None
    if status not in (200, 201, 202):
        raise BrevoError(f"Brevo API HTTP {status}: {body[:300]}")


def _safe_error(exc):
    """Short, honest failure reason for dashboard/logs — never the
    App Password (plain or spaced) or other credentials."""
    text = f"{type(exc).__name__}: {exc}".strip()
    for secret in (getattr(settings, "BREVO_API_KEY", "") or "",):
        if secret:
            text = text.replace(secret, "[redacted]")
    password = getattr(settings, "EMAIL_HOST_PASSWORD", "") or ""
    if password:
        text = text.replace(password, "[redacted]")
        spaced = " ".join(password[i:i + 4]
                           for i in range(0, len(password), 4))
        text = text.replace(spaced, "[redacted]")
    # Catch any spaced app-password-looking groups in provider text.
    text = re.sub(r"\b(?:[A-Za-z]{4}\s+){3}[A-Za-z]{4}\b",
                  "[redacted]", text)
    if isinstance(exc, BrevoError):
        text += (" — check BREVO_API_KEY in Render Environment and "
                 "that the sender Gmail (SHOP_GMAIL) is verified "
                 "in Brevo (Senders & IP).")
    elif isinstance(exc, smtplib.SMTPAuthenticationError):
        text += (" — Gmail refused the login. Check EMAIL_HOST_USER "
                 "is the same Gmail that made the App Password, and "
                 "EMAIL_HOST_PASSWORD is that 16-letter App Password "
                 "(not the normal Gmail password).")
    elif isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        text += (" — could not reach the mail server. Check "
                 "EMAIL_HOST=smtp.gmail.com, EMAIL_PORT=587, "
                 "EMAIL_USE_TLS=True; some free hosts block "
                 "outgoing SMTP ports (Render free does) — use "
                 "BREVO_API_KEY instead.")
    return text[:500]


def queue_summary(customer, entry=None):
    """Queue (and try to send) the proof email for one write.

    Shows shop name, shopkeeper Gmail, items, amount, confirmed and
    pending totals, date/time — so if a dishonest person writes a
    false due, the victim knows which shop/Gmail did it, can Dispute
    in the app and keep this email as proof.
    """
    totals = customer.ledger_totals()
    shop = customer.shop
    from_email = (shop.email if shop else "") or \
        getattr(settings, "DEFAULT_FROM_EMAIL", "") or \
        getattr(settings, "EMAIL_HOST_USER", "")
    shop_name = shop.name if shop else "ShopPulse"
    shop_gmail = (shop.email if shop else "") or from_email or "not saved"
    when = entry.created_at if entry is not None else timezone.now()
    lines = [
        f"Assalamu alaikum {customer.first_name or 'Customer'},",
        "",
        f"Shop: {shop_name}",
        f"Shopkeeper Gmail: {shop_gmail}",
        f"Date/time: {timezone.localtime(when).strftime('%d %b %Y, %I:%M %p')}",
        "",
    ]
    if entry is not None:
        lines.append(f"{KIND_LABEL[entry.kind].capitalize()} now: "
                     f"৳{entry.amount}")
        if entry.item:
            lines.append(f"Items: {entry.item}")
        if entry.kind == LedgerEntry.Kind.RETURN and entry.returned_from:
            lines.append(
                f"Returned against baki of "
                f"{timezone.localtime(entry.returned_from.created_at).strftime('%d %b %Y')}"
                f" (৳{entry.returned_from.amount}): "
                f"{entry.returned_from.item}")
        if entry.note:
            lines.append(f"Note: {entry.note}")
        lines += [
            "",
            "This entry is PENDING. Open the ShopPulse app and tap "
            "Accept if it is correct, or Dispute if it is wrong. "
            "It becomes final only after your Accept.",
            "If you did not take this / this is not your shop, tap "
            "Dispute in the app and contact the shopkeeper Gmail "
            "above. Keep this email as proof.",
            "",
        ]
    lines += [
        f"Confirmed total baki taken: ৳{totals['total_baki']}",
        f"Confirmed total paid (shod): ৳{totals['total_paid']}",
        f"Confirmed total returned: ৳{totals['total_returned']}",
        f"Confirmed remaining due (baki): ৳{totals['due']}",
        f"Pending (waiting for your Accept): ৳{totals['pending_due']}",
        f"New total due if pending is accepted: "
        f"৳{totals['due'] + totals['pending_due']}",
    ]
    if totals["due"] == 0 and totals["pending_due"] == 0:
        lines.append("Your due is now ৳0 — fully paid. Thank you!")
    lines += ["", "Open the ShopPulse app and log in with your mobile "
              "number to see your full history.", f"— {shop_name}"]
    subject = f"{shop_name}: " + (
        f"{KIND_LABEL[entry.kind]} ৳{entry.amount} — please Accept"
        if entry is not None else f"your due is ৳{totals['due']}")
    summary = EmailSummary.objects.create(
        shop=shop, customer=customer, entry=entry,
        from_email=from_email, to_email=customer.email or "",
        subject=subject, body="\n".join(lines),
        total_baki=totals["total_baki"], total_paid=totals["total_paid"],
        total_returned=totals["total_returned"], due=totals["due"])
    sent = try_send(summary)
    logger.info("Proof email %s to %s: %s%s", summary.pk,
                summary.to_email, "sent" if sent else "not sent",
                "" if sent else f" ({summary.error})")
    return summary


def try_send(summary):
    if summary.status == EmailSummary.Status.SENT:
        return True
    if not summary.to_email:
        summary.error = "Customer Gmail is not saved yet."
        summary.save(update_fields=["error"])
        logger.warning("Proof email %s not sent: %s",
                       summary.pk, summary.error)
        return False
    if not email_configured():
        summary.error = ("Email sending is not set up yet (set "
                         "BREVO_API_KEY, or EMAIL_HOST / "
                         "EMAIL_HOST_USER / EMAIL_HOST_PASSWORD, in "
                         "Render Environment); summary is queued.")
        summary.save(update_fields=["error"])
        logger.warning("Proof email %s not sent: %s",
                       summary.pk, summary.error)
        return False
    try:
        if brevo_configured():
            _send_brevo(summary)
        else:
            # Gmail SMTP fallback: sends from the authenticated
            # Gmail; shop Gmail goes in Reply-To.
            EmailMessage(
                summary.subject, summary.body,
                settings.DEFAULT_FROM_EMAIL or settings.EMAIL_HOST_USER,
                [summary.to_email],
                reply_to=[summary.from_email]
                if summary.from_email else None,
            ).send(fail_silently=False)
    except Exception as exc:  # keep queued, show honest error
        summary.status = EmailSummary.Status.FAILED
        summary.error = _safe_error(exc)
        summary.save(update_fields=["status", "error"])
        logger.warning("Proof email %s to %s FAILED: %s",
                       summary.pk, summary.to_email, summary.error)
        return False
    summary.status = EmailSummary.Status.SENT
    summary.error = ""
    summary.sent_at = timezone.now()
    summary.save(update_fields=["status", "error", "sent_at"])
    return True


def send_pending(limit=100, shop=None, exclude_id=None):
    """Retry queued proof emails (optionally one shop only).
    Returns (sent_count, attempted_count). Called automatically on
    every ledger write/sync — the shopkeeper never sends email
    separately; Add/Total sends the mail by itself."""
    queued = EmailSummary.objects.filter(
        status__in=[EmailSummary.Status.PENDING,
                    EmailSummary.Status.FAILED])
    if shop is not None:
        queued = queued.filter(shop=shop)
    if exclude_id is not None:
        queued = queued.exclude(pk=exclude_id)
    sent = attempted = 0
    for summary in queued.order_by("created_at", "id")[:limit]:
        attempted += 1
        if try_send(summary):
            sent += 1
    logger.info("send_pending: %s/%s proof emails sent%s",
                sent, attempted,
                f" for shop {shop.pk}" if shop is not None else "")
    return sent, attempted


def queue_daily_summaries(shop=None):
    """Daily Gmail info: customers with activity today or a standing
    due. Same-day duplicates skipped; without Brevo/SMTP they stay
    PENDING. Runs automatically when the shopkeeper opens the
    dashboard on a new day (shop-scoped), and from the
    send_email_summaries --daily command (all shops)."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    today = timezone.localdate()
    queued, seen = 0, set()
    base = User.objects.filter(role=User.Role.CUSTOMER)
    if shop is not None:
        base = base.filter(shop=shop)
    candidates = list(base.filter(
        ledger_entries__created_at__date=today).distinct())
    candidates += [c for c in base if c.ledger_totals()["due"] > 0
                   or c.ledger_totals()["not_accepted_count"] > 0]
    for customer in candidates:
        if customer.pk in seen:
            continue
        seen.add(customer.pk)
        if EmailSummary.objects.filter(
                customer=customer, subject__startswith="Daily summary",
                created_at__date=today).exists():
            continue
        summary = queue_summary(customer)
        summary.subject = f"Daily summary — {summary.subject}"
        summary.save(update_fields=["subject"])
        queued += 1
    return queued

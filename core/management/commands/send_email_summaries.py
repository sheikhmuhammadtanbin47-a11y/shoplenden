"""Retry queued Gmail summaries.

Run after setting EMAIL_HOST / EMAIL_HOST_USER /
EMAIL_HOST_PASSWORD (Gmail App Password) in Render Environment, or
any time summaries are pending. Without SMTP settings nothing is
sent and summaries stay honestly PENDING.
"""
from django.core.management.base import BaseCommand

from core.emails import (queue_daily_summaries, send_pending,
                         smtp_configured)
from core.models import EmailSummary


class Command(BaseCommand):
    help = "Send queued customer Gmail account summaries"

    def add_arguments(self, parser):
        parser.add_argument(
            "--daily", action="store_true",
            help="Queue today's daily summary for every customer "
                 "with a due or today's activity, then send.")

    def handle(self, *args, **options):
        if options.get("daily"):
            queued = queue_daily_summaries()
            self.stdout.write(f"Queued {queued} daily summar"
                              f"{'y' if queued == 1 else 'ies'}.")
        if not smtp_configured():
            pending = EmailSummary.objects.filter(
                status__in=[EmailSummary.Status.PENDING,
                            EmailSummary.Status.FAILED]).count()
            self.stdout.write(self.style.WARNING(
                f"SMTP is not configured (EMAIL_HOST etc. missing); "
                f"{pending} summar{'y' if pending == 1 else 'ies'} "
                f"stay pending. Nothing was sent."))
            return
        sent = send_pending(limit=500)
        self.stdout.write(self.style.SUCCESS(
            f"Sent {sent} Gmail summar{'y' if sent == 1 else 'ies'}."))

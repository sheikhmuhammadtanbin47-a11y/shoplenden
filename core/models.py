"""ShopPulse models — one coherent design (rebuilt from scratch).

A businessman/shopkeeper opens a shop account (name + mobile + Gmail
+ own password). The shopkeeper creates customer IDs with name +
mobile + Gmail (both required, no password). The customer installs
the PWA app, enters that mobile number and sets their own password
(min 8 characters). One mobile number = one account in the whole
system.

Every money write is a LedgerEntry: BAKI (goods taken on credit),
PAYMENT (cash paid, partial is fine: due 100, paid 60, remaining
40) or RETURN (goods given back, linked to the original baki item,
shown crossed out in history, due reduced). Anti-fraud: every
shopkeeper write starts PENDING and becomes final only when the
customer one-tap Accepts it in the app; Dispute freezes it. A proof
email (shop name, shopkeeper Gmail, items, amount, time) is queued
to the customer's Gmail on every write. History is never deleted.
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import Sum
from django.utils import timezone

ZERO = Decimal("0")


class Shop(models.Model):
    name = models.CharField(max_length=200)
    owner_name = models.CharField(max_length=200, blank=True)
    mobile = models.CharField(max_length=30, blank=True)
    # Shopkeeper's Gmail: proof emails show it and summaries are
    # sent from the shop's Gmail (SMTP env) to the customer's Gmail.
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class User(AbstractUser):
    class Role(models.TextChoices):
        OWNER = "owner", "Shop Owner"
        STAFF = "staff", "Staff"
        CUSTOMER = "customer", "Customer"

    role = models.CharField(max_length=20, choices=Role.choices,
                            default=Role.CUSTOMER)
    shop = models.ForeignKey(Shop, null=True, blank=True,
                             on_delete=models.CASCADE, related_name="users")
    mobile = models.CharField(max_length=30, blank=True, db_index=True)
    # Customers are created by the shopkeeper with name + mobile +
    # Gmail and NO password; they set their own (min 8) in the app.
    # Until then password_set is False and the account cannot log in.
    password_set = models.BooleanField(default=True)
    # Offline-created customer on the shop phone: sync dedupe.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True,
                                   default=None)

    class Meta:
        constraints = [
            # One mobile number = one account, across the whole system.
            models.UniqueConstraint(
                fields=["mobile"],
                condition=models.Q(mobile__gt=""),
                name="unique_mobile_account"),
        ]

    @property
    def is_shop_side(self):
        return self.role in (self.Role.OWNER, self.Role.STAFF)

    def ledger_totals(self):
        """Confirmed (customer-Accepted) totals + pending/disputed.

        due = accepted baki - accepted payments - accepted returns.
        Pending/Disputed are shown separately, never hidden.
        """
        def agg(status):
            a = self.ledger_entries.filter(status=status).aggregate(
                baki=Sum("amount", filter=models.Q(
                    kind=LedgerEntry.Kind.BAKI)),
                paid=Sum("amount", filter=models.Q(
                    kind=LedgerEntry.Kind.PAYMENT)),
                returned=Sum("amount", filter=models.Q(
                    kind=LedgerEntry.Kind.RETURN)))
            return (a["baki"] or ZERO, a["paid"] or ZERO,
                    a["returned"] or ZERO)
        baki, paid, returned = agg(LedgerEntry.Status.ACCEPTED)
        p_baki, p_paid, p_ret = agg(LedgerEntry.Status.PENDING)
        d_baki, d_paid, d_ret = agg(LedgerEntry.Status.DISPUTED)
        return {
            "total_baki": baki, "total_paid": paid,
            "total_returned": returned,
            "due": baki - paid - returned,
            "pending_baki": p_baki, "pending_paid": p_paid,
            "pending_returned": p_ret,
            "pending_due": p_baki - p_paid - p_ret,
            "disputed_baki": d_baki, "disputed_paid": d_paid,
            "disputed_returned": d_ret,
            "disputed_due": d_baki - d_paid - d_ret,
            "not_accepted_count": self.ledger_entries.filter(
                status=LedgerEntry.Status.PENDING).count(),
            "disputed_count": self.ledger_entries.filter(
                status=LedgerEntry.Status.DISPUTED).count(),
        }

    def __str__(self):
        return (f"{self.get_full_name() or self.username} "
                f"({self.get_role_display()})")


class LedgerEntry(models.Model):
    class Kind(models.TextChoices):
        BAKI = "baki", "Baki (credit taken)"
        PAYMENT = "payment", "Payment received"
        RETURN = "return", "Goods returned"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending — waiting for customer Accept"
        ACCEPTED = "accepted", "Accepted by customer"
        DISPUTED = "disputed", "Disputed by customer"
        WITHDRAWN = "withdrawn", "Withdrawn by shopkeeper"

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE,
                             related_name="ledger_entries")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL,
                                 on_delete=models.CASCADE,
                                 related_name="ledger_entries")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    item = models.CharField(max_length=300, blank=True,
                            help_text="What was taken/returned")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    note = models.CharField(max_length=300, blank=True)
    # Return entries link to the original baki entry they cross out.
    returned_from = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="returns")
    # Default accepted only for seed rows; every shopkeeper write
    # path (web + offline sync) explicitly creates PENDING.
    status = models.CharField(max_length=20, choices=Status.choices,
                              default=Status.ACCEPTED, db_index=True)
    status_at = models.DateTimeField(null=True, blank=True)
    dispute_note = models.CharField(max_length=300, blank=True)
    # Offline dedupe: syncing the same entry twice never doubles money.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True,
                                   default=None)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True,
                                   blank=True, on_delete=models.SET_NULL,
                                   related_name="created_entries")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "-id"]

    @property
    def signed_amount(self):
        """Effect on due once Accepted: baki +, payment/return -."""
        return self.amount if self.kind == self.Kind.BAKI else -self.amount

    @property
    def returned_amount(self):
        """How much of this baki entry has been returned
        (Accepted + Pending returns; Disputed/Withdrawn excluded)."""
        if self.kind != self.Kind.BAKI:
            return ZERO
        return self.returns.filter(status__in=[
            self.Status.ACCEPTED, self.Status.PENDING]).aggregate(
                s=Sum("amount"))["s"] or ZERO

    @property
    def returnable_amount(self):
        return max(self.amount - self.returned_amount, ZERO)

    @property
    def is_returned(self):
        return self.kind == self.Kind.BAKI and \
            self.returned_amount >= self.amount and self.amount > 0

    @property
    def is_partly_returned(self):
        return self.kind == self.Kind.BAKI and \
            ZERO < self.returned_amount < self.amount

    def __str__(self):
        return f"{self.get_kind_display()} ৳{self.amount} — {self.customer}"


def new_client_uuid():
    return uuid.uuid4()


class EmailSummary(models.Model):
    """Proof/summary email queued on every ledger write.

    Sent immediately when SMTP is configured in the environment;
    otherwise stays PENDING on the shopkeeper dashboard — never
    faked as sent. Shows shop name + shopkeeper Gmail so a victim
    of a false due knows exactly which shop/Gmail wrote it.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE,
                             related_name="email_summaries")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL,
                                 on_delete=models.CASCADE,
                                 related_name="email_summaries")
    entry = models.ForeignKey(LedgerEntry, null=True, blank=True,
                              on_delete=models.SET_NULL,
                              related_name="email_summaries")
    from_email = models.EmailField(blank=True)   # shopkeeper Gmail
    to_email = models.EmailField(blank=True)     # customer Gmail
    subject = models.CharField(max_length=300)
    body = models.TextField()
    total_baki = models.DecimalField(max_digits=12, decimal_places=2)
    total_paid = models.DecimalField(max_digits=12, decimal_places=2)
    total_returned = models.DecimalField(
        max_digits=12, decimal_places=2, default=0)
    due = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=20, choices=Status.choices,
                              default=Status.PENDING)
    error = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return (f"{self.get_status_display()} summary to "
                f"{self.to_email or self.customer}")

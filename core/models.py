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
shown crossed out in history, due reduced). No customer Accept
step (customers have no time): every write is final immediately
and due updates instantly. A proof email (shop name, shopkeeper
Gmail, items, amount, time) is queued to the customer's Gmail on
every write — that is the anti-fraud proof. Dispute stays optional
in the customer view; a disputed entry freezes until the
shopkeeper withdraws it.
"""
import secrets
import uuid
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import Sum
from django.utils import timezone

ZERO = Decimal("0")


def generate_referral_code():
    """Shortest unique referral ID, easy to remember (Sheikh).

    Pure 3 digits first (100-999 = 900 shops). If those ever run
    out, one letter + 3 digits (A123 style, 23,400 more) — still
    short. Uniqueness is checked against every existing shop."""
    used = set(Shop.objects.exclude(referral_code__isnull=True)
               .values_list("referral_code", flat=True))
    free = [str(n) for n in range(100, 1000) if str(n) not in used]
    if free:
        return secrets.choice(free)
    while True:
        code = secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ") + str(
            secrets.randbelow(900) + 100)
        if code not in used:
            return code


class Shop(models.Model):
    name = models.CharField(max_length=200)
    owner_name = models.CharField(max_length=200, blank=True)
    mobile = models.CharField(max_length=30, blank=True)
    # Shopkeeper's Gmail: proof emails show it and summaries are
    # sent from the shop's Gmail (SMTP env) to the customer's Gmail.
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=300, blank=True)
    # Shopkeeper's own referral ID: a customer joins this shop by
    # entering it, and the shopkeeper must Accept the join request
    # before the account becomes active — nobody can join (or frame
    # the shopkeeper / a customer) without that approval.
    referral_code = models.CharField(
        max_length=20, unique=True, null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.referral_code:
            self.referral_code = generate_referral_code()
        super().save(*args, **kwargs)

    def ensure_referral_code(self):
        """Old shops (created before referral IDs) get one on use."""
        if not self.referral_code:
            self.save(update_fields=["referral_code"])
        return self.referral_code

    def __str__(self):
        return self.name


class JoinRequest(models.Model):
    """Customer asks to join a shop with the shopkeeper's referral ID.

    Nothing is active until the shopkeeper Accepts: only then is the
    customer account created (they then set their own password and
    see due + history, view-only). Reject keeps the record; the same
    mobile cannot hold two pending requests (one number, one account).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for shopkeeper Accept"
        APPROVED = "approved", "Accepted by shopkeeper"
        REJECTED = "rejected", "Rejected by shopkeeper"

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE,
                             related_name="join_requests")
    name = models.CharField(max_length=200)
    mobile = models.CharField(max_length=30, db_index=True)
    email = models.EmailField()
    status = models.CharField(max_length=20, choices=Status.choices,
                              default=Status.PENDING, db_index=True)
    # Account created on Accept (audit link, kept forever).
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True,
                                 blank=True, on_delete=models.SET_NULL,
                                 related_name="join_requests")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True,
                                   blank=True, on_delete=models.SET_NULL,
                                   related_name="decided_join_requests")
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            # One pending request per number PER SHOP: the same
            # customer may ask to join many shops at once.
            models.UniqueConstraint(
                fields=["mobile", "shop"],
                condition=models.Q(status="pending"),
                name="unique_pending_join_mobile_shop"),
        ]

    def __str__(self):
        return (f"Join {self.name} ({self.mobile}) -> {self.shop} "
                f"[{self.get_status_display()}]")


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
    # Delete = archive: removed from the active list, audit record
    # (account + full history) is kept, never erased.
    is_archived = models.BooleanField(default=False, db_index=True)
    archived_at = models.DateTimeField(null=True, blank=True)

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

    def joined_shops(self):
        """All shops this customer joined (one customer, many shops).

        Memberships are the source of truth; the legacy home shop
        (User.shop, from before multi-shop) counts too unless that
        membership was archived (deleted from that shop)."""
        shops = {}
        if self.shop_id:
            shops[self.shop_id] = self.shop
        for m in self.memberships.select_related("shop"):
            if m.is_archived:
                shops.pop(m.shop_id, None)
            else:
                shops[m.shop_id] = m.shop
        return sorted(shops.values(), key=lambda sh: sh.name)

    def ledger_totals(self, shop=None):
        """Totals: entries are final immediately (no Accept step).

        due = baki - payments - returns (disputed/withdrawn excluded,
        shown separately). Pass shop= to see ONE shop's hisab only
        (a customer can join many shops). Pending keys kept at zero
        for old clients.
        """
        entries = self.ledger_entries.all()
        if shop is not None:
            entries = entries.filter(shop=shop)
        def agg(status):
            a = entries.filter(status=status).aggregate(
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
            "not_accepted_count": entries.filter(
                status=LedgerEntry.Status.PENDING).count(),
            "disputed_count": entries.filter(
                status=LedgerEntry.Status.DISPUTED).count(),
        }

    def __str__(self):
        return (f"{self.get_full_name() or self.username} "
                f"({self.get_role_display()})")



class ShopMembership(models.Model):
    """One customer joined to one shop. A customer can join MANY
    shops (each via that shopkeeper's referral ID + Accept, or an
    ID the shopkeeper created) and switch between shops to see each
    shop's due/history separately. Delete from a shop archives the
    membership only — account + audit history stay."""

    customer = models.ForeignKey(settings.AUTH_USER_MODEL,
                                 on_delete=models.CASCADE,
                                 related_name="memberships")
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE,
                             related_name="memberships")
    is_archived = models.BooleanField(default=False, db_index=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["customer", "shop"],
                                    name="unique_customer_shop"),
        ]

    def __str__(self):
        return f"{self.customer} @ {self.shop}"


class LedgerEntry(models.Model):
    class Kind(models.TextChoices):
        BAKI = "baki", "Baki (credit taken)"
        PAYMENT = "payment", "Payment received"
        RETURN = "return", "Goods returned"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending (old entries, auto-confirmed)"
        ACCEPTED = "accepted", "Confirmed"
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
    # Every write is confirmed immediately — no customer Accept.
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
        (confirmed returns; Disputed/Withdrawn excluded)."""
        if self.kind != self.Kind.BAKI:
            return ZERO
        return self.returns.filter(
            status=self.Status.ACCEPTED).aggregate(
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


class PasswordResetCode(models.Model):
    """Forgot-password code emailed to the account's Gmail.

    Professional flow: login -> Forgot password -> mobile/Gmail ->
    6-digit code to their Gmail -> code + new password (min 8).
    Only the hash is stored, never the plain code. Code expires in
    15 minutes, max 5 wrong attempts, one use only; asking for a
    new code cancels the old one. Email status is honest: SENT
    only when Brevo/SMTP really sent it, otherwise PENDING/FAILED
    with the reason — never faked.
    """

    class EmailStatus(models.TextChoices):
        PENDING = "pending", "Pending (email not sent yet)"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    user = models.ForeignKey(settings.AUTH_USER_MODEL,
                             on_delete=models.CASCADE,
                             related_name="password_reset_codes")
    code_hash = models.CharField(max_length=256)
    email_status = models.CharField(
        max_length=20, choices=EmailStatus.choices,
        default=EmailStatus.PENDING)
    email_error = models.CharField(max_length=500, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    @property
    def is_usable(self):
        return (self.used_at is None
                and self.attempts < 5
                and timezone.now() < self.expires_at)

    def __str__(self):
        return f"Password reset code for {self.user} ({self.email_status})"

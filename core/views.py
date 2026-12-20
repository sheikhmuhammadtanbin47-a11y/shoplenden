"""ShopPulse views — rebuilt cleanly in one design.

Businessman/shop account -> customer IDs (name+mobile+Gmail) ->
customer sets own password in the installable PWA -> shopkeeper
search bar / total due / all customers -> Add items -> Total ->
entry final immediately (no customer Accept) + proof email ->
partial payment, returns crossed out in history, 30-day/1000 alarm for
shopkeeper only, offline queue with instant sync.
"""
import json
import secrets
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .ai import answer_question, detect_language, parse_action
from .emails import (email_configured, queue_daily_summaries,
                     queue_summary, send_pending, send_plain_email)
from .models import (EmailSummary, JoinRequest, LedgerEntry,
                     PasswordResetCode, Shop, ShopMembership)

User = get_user_model()
OVERDUE_DAYS = 30
ALARM_AMOUNT = Decimal("1000")


def _money(value):
    return f"{Decimal(value):.2f}"


def _amount(raw):
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value > 0 else None


def _valid_gmail(email):
    """Gmail is required at account creation (shopkeeper + customer),
    so daily account info can go to that Gmail."""
    email = (email or "").strip().lower()
    if not email.endswith("@gmail.com"):
        return ""
    try:
        validate_email(email)
    except ValidationError:
        return ""
    return email


def _oldest_unpaid(customer, shop=None):
    """Oldest baki still unpaid, payments allocated oldest-first.

    Alarm rule (Sheikh): due older than 30 days AND total due more
    than ৳1000 -> alarm on the shopkeeper dashboard only.
    """
    entries = customer.ledger_entries.all()
    if shop is not None:
        entries = entries.filter(shop=shop)
    payments = sum((e.amount for e in entries.filter(
        kind__in=[LedgerEntry.Kind.PAYMENT, LedgerEntry.Kind.RETURN],
        status=LedgerEntry.Status.ACCEPTED)), Decimal("0"))
    for entry in entries.filter(
            kind=LedgerEntry.Kind.BAKI,
            status=LedgerEntry.Status.ACCEPTED).order_by("created_at", "id"):
        if payments >= entry.amount:
            payments -= entry.amount
            continue
        return entry
    return None


def _shop_customers(user):
    # Customers of THIS shop: membership (multi-shop) or legacy home
    # shop. Archived membership (deleted from this shop) leaves the
    # active list; audit record + history stay, never erased, and
    # the customer's other shops are untouched.
    shop = user.shop
    archived_ids = ShopMembership.objects.filter(
        shop=shop, is_archived=True).values("customer_id")
    return User.objects.filter(
        role=User.Role.CUSTOMER, is_archived=False).filter(
        Q(shop=shop) | Q(memberships__shop=shop)).exclude(
        id__in=archived_ids).distinct()


def _ensure_membership(customer, shop):
    membership, _ = ShopMembership.objects.get_or_create(
        customer=customer, shop=shop)
    if membership.is_archived:
        membership.is_archived = False
        membership.archived_at = None
        membership.save(update_fields=["is_archived", "archived_at"])
    return membership


def _selected_shop(request):
    """Customer's currently viewed shop (switch anytime).

    ?shop=<id> switches and is remembered in the session; only
    shops the customer actually joined can be selected."""
    shops = request.user.joined_shops()
    wanted = request.GET.get("shop") or         request.session.get("customer_shop_id")
    selected = next((sh for sh in shops if str(sh.pk) == str(wanted)),
                    None)
    if selected is None and shops:
        latest = request.user.memberships.filter(
            is_archived=False).order_by("-created_at", "-id").first()
        selected = next(
            (sh for sh in shops if latest and sh.pk == latest.shop_id),
            shops[0])
    if selected is not None:
        request.session["customer_shop_id"] = selected.pk
    return selected, shops


def _customer_rows(user, query=""):
    customers = _shop_customers(user)
    if query:
        customers = customers.filter(
            Q(first_name__icontains=query) | Q(mobile__icontains=query))
    rows = []
    cutoff = timezone.now() - timedelta(days=OVERDUE_DAYS)
    for customer in customers.order_by("first_name"):
        totals = customer.ledger_totals(shop=user.shop)
        oldest_unpaid = _oldest_unpaid(customer, shop=user.shop) \
            if totals["due"] > 0 else None
        alarm = bool(
            totals["due"] > ALARM_AMOUNT and oldest_unpaid
            and oldest_unpaid.created_at < cutoff)
        age_days = (timezone.now() - oldest_unpaid.created_at).days \
            if oldest_unpaid else 0
        # Overdue = oldest unpaid baki older than 30 days (any
        # amount, amber highlight); alarm adds the >৳1000 rule (red).
        overdue = bool(oldest_unpaid
                       and oldest_unpaid.created_at < cutoff)
        rows.append({"customer": customer, **totals,
                     "overdue": overdue, "alarm": alarm,
                     "oldest_unpaid_at": oldest_unpaid.created_at
                     if oldest_unpaid else None,
                     "alarm_age_days": age_days})
    return rows



def _history(customer, shop=None):
    """Full history, never deleted. Running confirmed due oldest ->
    newest, displayed newest first. Returned baki items carry their
    returned amount so templates cross them out."""
    running = Decimal("0")
    rows = []
    entries = customer.ledger_entries.all()
    if shop is not None:
        entries = entries.filter(shop=shop)
    for entry in reversed(list(entries)):
        if entry.status == LedgerEntry.Status.ACCEPTED:
            running += entry.signed_amount
        rows.append({"entry": entry, "balance_after": running,
                     "date": timezone.localtime(
                         entry.created_at).date()})
    rows.reverse()
    return rows


def _write_entry(request, customer, kind, amount, item="", note="",
                 returned_from=None, client_uuid=None, created_at=None):
    """One write path for baki/payment/return, web + offline sync
    + AI commands: final immediately (no customer Accept — they
    have no time), due updates instantly, proof email queued to
    customer Gmail automatically, UUID dedupe for offline."""
    shop = (request.user.shop if request.user.is_authenticated
            and request.user.is_shop_side else customer.shop)
    defaults = {
        "shop": shop, "customer": customer, "kind": kind,
        "amount": amount, "item": item[:300], "note": note[:300],
        "returned_from": returned_from,
        "created_by": request.user if request.user.is_authenticated else None,
        "status": LedgerEntry.Status.ACCEPTED,
        "status_at": timezone.now(),
    }
    if created_at:
        defaults["created_at"] = created_at
    if client_uuid:
        entry, created = LedgerEntry.objects.get_or_create(
            client_uuid=client_uuid, defaults=defaults)
    else:
        entry, created = LedgerEntry.objects.create(**defaults), True
    if created:
        # Mail goes by itself when the shopkeeper presses Total /
        # writes payment or return — no separate email sending.
        # Older queued mails auto-retry on this write too.
        summary = queue_summary(customer, entry)
        send_pending(shop=shop, exclude_id=summary.pk)
    return entry, created


def _parse_items(names, amounts):
    """Add-items rows -> (item_text, total) or (None, None)."""
    lines, total = [], Decimal("0")
    for name, raw in zip(names, amounts):
        if not str(name).strip() and not str(raw).strip():
            continue
        line_amount = _amount(raw)
        if line_amount is None:
            return None, None
        lines.append(f"{str(name).strip() or 'Item'} — ৳{line_amount}")
        total += line_amount
    if not lines:
        return None, None
    return "; ".join(lines), total


_BANGLA_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def _price_number(raw):
    """One price-box line -> Decimal or None. Only the number counts:
    '100', '১০০', '৳100', '100 taka', '1,000' all mean the number."""
    text = str(raw).translate(_BANGLA_DIGITS).strip().lower()
    for token in ("৳", ",", "taka", "tk", "টাকা"):
        text = text.replace(token, "")
    return _amount(text.strip())


def _parse_two_column(items_text, prices_text):
    """Offline entry box (Sheikh's design): ONE chat box, two columns
    side by side — left what was taken (chal 2kg / dal 1kg / lobon),
    right the price of each (100 / 80 / 20). Press Total: only the
    numbers are summed. No repeated Add, no AI, no internet needed.

    Returns (item_text, total, error). Line counts differing, or a
    price that is not a number, is an error — money is never guessed.
    """
    items = [line.strip() for line in str(items_text or "").splitlines()
             if line.strip()]
    prices = [line.strip() for line in str(prices_text or "").splitlines()
              if line.strip()]
    if not items and not prices:
        return None, None, "Write the items on the left and each " \
                           "price on the right, then press Total."
    if len(items) != len(prices):
        return None, None, (
            f"⚠️ Lines do not match: {len(items)} item line(s) on the "
            f"left, {len(prices)} price line(s) on the right. Every "
            f"item needs its own price line — nothing was saved.")
    lines, total = [], Decimal("0")
    for item, raw_price in zip(items, prices):
        price = _price_number(raw_price)
        if price is None:
            return None, None, (
                f"⚠️ '{raw_price}' is not a price number. Write only "
                f"numbers in the right box — nothing was saved.")
        lines.append(f"{item} — ৳{price}")
        total += price
    return "; ".join(lines), total, ""


# ---------------------------------------------------------------- auth

def login_view(request):
    """Everyone logs in with mobile number + password.

    First-time customer: the shopkeeper created their ID with name +
    mobile (+ Gmail) and NO password. The customer installs the app,
    enters the mobile number the shopkeeper gave, and sets their own
    password (at least 8 characters, digits or words). One mobile
    number = one account in the whole system.
    """
    if request.user.is_authenticated:
        return redirect("home")
    error = ""
    if request.method == "POST":
        mobile = request.POST.get("mobile", "").strip()
        password = request.POST.get("password", "")
        candidate = User.objects.filter(mobile=mobile, is_active=True,
                                        is_archived=False).first()
        if candidate and candidate.role == User.Role.CUSTOMER \
                and not candidate.password_set:
            return redirect(f"/set-password/?mobile={mobile}")
        if candidate and candidate.check_password(password):
            login(request, candidate)
            return redirect("home")
        error = "Mobile number or password is wrong."
    return render(request, "login.html", {"error": error})


def set_password_view(request):
    """Customer sets their OWN password the first time.

    Shopkeeper gave only name + mobile (+ Gmail). Customer enters
    that mobile number here, chooses a password of at least 8
    characters (digits or words), and the account is complete.
    """
    if request.user.is_authenticated:
        return redirect("home")
    mobile = (request.POST.get("mobile") or
              request.GET.get("mobile", "")).strip()
    customer = User.objects.filter(
        mobile=mobile, role=User.Role.CUSTOMER, is_active=True,
        is_archived=False).first() \
        if mobile else None
    error = ""
    if request.method == "POST" and customer is not None:
        if customer.password_set:
            error = ("Password is already set for this number. "
                     "Please log in with your password.")
        else:
            password = request.POST.get("password", "")
            confirm = request.POST.get("confirm", "")
            gmail = _valid_gmail(customer.email) or \
                _valid_gmail(request.POST.get("email", ""))
            if not gmail:
                error = ("Your Gmail is required with your mobile "
                         "number, so your daily account info can "
                         "reach you. Enter a valid Gmail address.")
            elif len(password) < 8:
                error = ("Password must be at least 8 characters "
                         "(digits or words, your choice).")
            elif password != confirm:
                error = "The two passwords do not match. Try again."
            else:
                customer.email = gmail
                customer.set_password(password)
                customer.password_set = True
                customer.save(update_fields=[
                    "password", "password_set", "email"])
                login(request, customer)
                messages.success(
                    request,
                    "Your account is ready. This is your due and "
                    "payment history.")
                return redirect("my_account")
    elif request.method == "POST" and mobile and customer is None:
        error = ("No customer ID with this mobile number. Ask your "
                 "shopkeeper to create your ID first.")
    return render(request, "set_password.html", {
        "mobile": mobile, "customer": customer, "error": error})



# ------------------------------------------------- forgot password
# Professional flow: Forgot password -> mobile/Gmail -> 6-digit
# code to their Gmail (Brevo first) -> code + new password (min 8)
# -> log in. Code: 15-minute expiry, max 5 wrong attempts, one use,
# new code cancels old, max 3 codes per account per hour. The
# reply is always the same whether the account exists or not, so
# nobody can probe which mobile/Gmail has an account.

RESET_CODE_MINUTES = 15
RESET_MAX_ATTEMPTS = 5
RESET_MAX_PER_HOUR = 3
RESET_GENERIC = ("If an account with that mobile number / Gmail "
                 "exists, a 6-digit code has been sent to its "
                 "Gmail. The code works for 15 minutes.")


def _reset_user(identifier):
    """Account for a mobile number or Gmail, or None. Ambiguous
    Gmail (same Gmail on 2+ accounts) returns None — use mobile."""
    identifier = (identifier or "").strip()
    if not identifier:
        return None
    base = User.objects.filter(is_active=True, is_archived=False,
                               password_set=True)
    user = base.filter(mobile=identifier).first()
    if user is not None:
        return user
    matches = list(base.filter(email__iexact=identifier)[:2])
    return matches[0] if len(matches) == 1 else None


def forgot_password_view(request):
    if request.user.is_authenticated:
        return redirect("home")
    if request.method == "POST":
        identifier = request.POST.get("identifier", "").strip()
        user = _reset_user(identifier)
        if user is not None and user.email:
            recent = PasswordResetCode.objects.filter(
                user=user,
                created_at__gte=timezone.now() - timedelta(hours=1))
            if recent.count() < RESET_MAX_PER_HOUR:
                # A new code cancels every older unused code.
                PasswordResetCode.objects.filter(
                    user=user, used_at__isnull=True).update(
                    used_at=timezone.now())
                code = f"{secrets.randbelow(1000000):06d}"
                reset = PasswordResetCode.objects.create(
                    user=user, code_hash=make_password(code),
                    expires_at=timezone.now() + timedelta(
                        minutes=RESET_CODE_MINUTES))
                sent, error = send_plain_email(
                    user.email,
                    "ShopPulse: your password reset code",
                    "Assalamu alaikum "
                    f"{user.first_name or 'there'},\n\n"
                    "Someone asked to reset the password for your "
                    "ShopPulse account (mobile "
                    f"{user.mobile}).\n\n"
                    f"Your code is: {code}\n\n"
                    "The code works for 15 minutes and can be used "
                    "once.\n\n"
                    "If you did not ask for this, ignore this email "
                    "— your password stays the same. Never share "
                    "this code with anyone.\n\n— ShopPulse")
                reset.email_status = (
                    PasswordResetCode.EmailStatus.SENT if sent else
                    PasswordResetCode.EmailStatus.FAILED)
                reset.email_error = error
                reset.save(update_fields=["email_status",
                                          "email_error"])
        messages.success(request, RESET_GENERIC)
        return redirect(
            f"/reset-password/?identifier={identifier}")
    return render(request, "forgot_password.html")


def reset_password_view(request):
    if request.user.is_authenticated:
        return redirect("home")
    identifier = (request.POST.get("identifier")
                  or request.GET.get("identifier", "")).strip()
    error = ""
    if request.method == "POST":
        code = request.POST.get("code", "").strip()
        password = request.POST.get("password", "")
        confirm = request.POST.get("confirm", "")
        user = _reset_user(identifier)
        reset = (PasswordResetCode.objects.filter(
            user=user, used_at__isnull=True)
            .order_by("-created_at", "-id").first()
            if user is not None else None)
        if len(password) < 8:
            error = ("New password must be at least 8 characters "
                     "(digits or words, your choice).")
        elif password != confirm:
            error = "The two passwords do not match. Try again."
        elif reset is None or not reset.is_usable:
            error = ("That code is wrong or has expired. Ask for a "
                     "new code and try again.")
        elif not check_password(code, reset.code_hash):
            reset.attempts += 1
            reset.save(update_fields=["attempts"])
            error = ("That code is wrong or has expired. Ask for a "
                     "new code and try again.")
        else:
            reset.used_at = timezone.now()
            reset.save(update_fields=["used_at"])
            PasswordResetCode.objects.filter(
                user=user, used_at__isnull=True).update(
                used_at=timezone.now())
            user.set_password(password)
            user.password_set = True
            user.save(update_fields=["password", "password_set"])
            messages.success(
                request,
                "Password changed. Log in with your mobile number "
                "and your new password.")
            return redirect("login")
    return render(request, "reset_password.html", {
        "identifier": identifier, "error": error})


def register_shop(request):
    """Shopkeeper creates their shop account: shop name, own name,
    mobile number AND Gmail (both required, so daily info can go to
    Gmail), plus their own password (min 8). One number = one account.
    """
    if request.user.is_authenticated:
        return redirect("home")
    error = ""
    if request.method == "POST":
        shop_name = request.POST.get("shop_name", "").strip()
        owner_name = request.POST.get("owner_name", "").strip()
        mobile = request.POST.get("mobile", "").strip()
        gmail = _valid_gmail(request.POST.get("email", ""))
        password = request.POST.get("password", "")
        confirm = request.POST.get("confirm", "")
        if not shop_name or not owner_name or not mobile:
            error = "Shop name, your name and mobile number are required."
        elif not gmail:
            error = ("Your Gmail is required with your mobile number, "
                     "so account info can go to your Gmail every day.")
        elif User.objects.filter(mobile=mobile).exists():
            error = ("This mobile number already has an account. "
                     "One mobile number = one account.")
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif password != confirm:
            error = "The two passwords do not match. Try again."
        else:
            shop = Shop.objects.create(
                name=shop_name, owner_name=owner_name, mobile=mobile,
                email=gmail)
            owner = User(username=mobile, first_name=owner_name,
                         mobile=mobile, email=gmail,
                         role=User.Role.OWNER, shop=shop)
            owner.set_password(password)
            owner.save()
            login(request, owner)
            messages.success(
                request, "Your shop account is ready. Add your first "
                         "customer with their name, mobile and Gmail.")
            return redirect("dashboard")
    return render(request, "register_shop.html", {"error": error})


def _normalize_referral_code(raw):
    return "".join(str(raw or "").split()).upper()


def join_shop(request):
    """Customer joins a shop with the shopkeeper's referral ID.

    Customer enters referral ID + own name/mobile/Gmail. The request
    goes to that shopkeeper, who must Accept before anything is
    active — nobody joins a shop (or frames the shopkeeper / a
    customer) without approval. One customer can join MANY shops
    with the same account and switch between them; each shop's
    due/history stays separate. After Accept, a new customer sets
    their own password and logs in view-only (due + history). The
    shopkeeper-created customer ID flow keeps working as before.
    """
    if request.user.is_authenticated and request.user.is_shop_side:
        return redirect("dashboard")
    code = _normalize_referral_code(
        request.POST.get("referral_code") or request.GET.get("code", ""))
    error = ""
    sent_shop = None
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        mobile = request.POST.get("mobile", "").strip()
        gmail = _valid_gmail(request.POST.get("email", ""))
        shop = Shop.objects.filter(referral_code=code).first() \
            if code else None
        existing = User.objects.filter(mobile=mobile).first() \
            if mobile else None
        if request.user.is_authenticated:
            # Logged-in customer joining another shop: own number only.
            mobile = request.user.mobile
            name = name or request.user.first_name
            gmail = gmail or _valid_gmail(request.user.email)
            existing = request.user
        if not code or shop is None:
            error = ("This referral ID is not correct. Ask your "
                     "shopkeeper for their referral ID and try again.")
        elif not name or not mobile:
            error = "Your name and mobile number are required."
        elif not gmail:
            error = ("Your Gmail is required with your mobile number, "
                     "so your account info can go to your Gmail.")
        elif existing is not None and existing.role != User.Role.CUSTOMER:
            error = ("This mobile number is a shopkeeper/staff "
                     "account, so it cannot join as a customer.")
        elif existing is not None and \
                name.strip().lower() != existing.first_name.strip().lower():
            # Number + name given to the shopkeeper must match the
            # account, so nobody can use another person's number.
            error = ("Name does not match this mobile number's "
                     "account. Enter the name you gave your "
                     "shopkeeper.")
        elif existing is not None and shop in existing.joined_shops():
            error = (f"You already joined {shop.name}. Log in and "
                     "switch to that shop to see your due there.")
        elif JoinRequest.objects.filter(
                mobile=mobile, shop=shop,
                status=JoinRequest.Status.PENDING).exists():
            error = ("Your join request to this shop is already "
                     "waiting. The shopkeeper must Accept it first.")
        else:
            JoinRequest.objects.create(
                shop=shop, name=name, mobile=mobile, email=gmail,
                customer=existing)
            sent_shop = shop
    return render(request, "join.html", {
        "code": code, "error": error, "sent_shop": sent_shop})


@login_required
@require_POST
def join_request_decide(request, pk, decision):
    """Shopkeeper Accepts/Rejects a referral join request.

    Only this shop's pending requests (isolation: another shop's
    request is a 404). Accept: new number -> customer account with
    no password (they set their own, min 8); existing customer ->
    this shop is added to their account (multi-shop), other shops
    untouched. Reject makes nothing.
    """
    if not request.user.is_shop_side:
        return redirect("my_account")
    join_request = get_object_or_404(
        JoinRequest, pk=pk, shop=request.user.shop,
        status=JoinRequest.Status.PENDING)
    if decision == "reject":
        join_request.status = JoinRequest.Status.REJECTED
        join_request.decided_by = request.user
        join_request.decided_at = timezone.now()
        join_request.save(update_fields=[
            "status", "decided_by", "decided_at"])
        messages.success(
            request,
            f"Join request from {join_request.name} "
            f"({join_request.mobile}) rejected. No account was made.")
        return redirect("dashboard")
    customer = User.objects.filter(mobile=join_request.mobile).first()
    if customer is not None and customer.role != User.Role.CUSTOMER:
        messages.error(
            request,
            f"{join_request.mobile} is a shopkeeper/staff account, "
            "so this request cannot be accepted as a customer.")
        return redirect("dashboard")
    if customer is None:
        customer = User(
            username=join_request.mobile, first_name=join_request.name,
            mobile=join_request.mobile, email=join_request.email,
            role=User.Role.CUSTOMER, shop=request.user.shop,
            password_set=False)
        customer.set_unusable_password()
        customer.save()
    _ensure_membership(customer, request.user.shop)
    join_request.status = JoinRequest.Status.APPROVED
    join_request.customer = customer
    join_request.decided_by = request.user
    join_request.decided_at = timezone.now()
    join_request.save(update_fields=[
        "status", "customer", "decided_by", "decided_at"])
    messages.success(
        request,
        f"Accepted: {customer.first_name} ({customer.mobile}) is "
        "now your customer. They log in with their mobile number "
        "(new customers set their own password first) and can "
        "switch to your shop to see their due here.")
    return redirect("dashboard")

def logout_view(request):
    logout(request)
    return redirect("login")


@login_required
def home(request):
    if request.user.role == User.Role.CUSTOMER:
        return redirect("my_account")
    return redirect("dashboard")


# ---------------------------------------------------------------- shop side

@login_required
def dashboard(request):
    """Shopkeeper home, in Sheikh's order:
    1) search bar at the top (mobile number -> customer account),
    2) total due till today across all customers (falls as paid),
    3) all customers list / dashboard below.
    """
    if not request.user.is_shop_side:
        return redirect("my_account")
    shop = request.user.shop
    today = timezone.localdate()
    # ---- Automation, no manual steps: opening the dashboard
    # retries waiting proof emails by itself, and on a new day it
    # queues+sends each customer's daily summary automatically
    # (once per day per customer, deduped in queue_daily_summaries).
    if email_configured():
        send_pending(limit=20, shop=shop)
    if request.session.get("daily_summary_date") != today.isoformat():
        request.session["daily_summary_date"] = today.isoformat()
        queue_daily_summaries(shop=shop)
    entries = LedgerEntry.objects.filter(shop=shop)
    rows = _customer_rows(request.user)
    # Needs-attention first: alarm, then overdue, then biggest due.
    rows.sort(key=lambda r: (not r["alarm"], not r["overdue"],
                             -r["due"]))
    total_due = sum((r["due"] for r in rows), Decimal("0"))
    disputed = LedgerEntry.objects.filter(
        shop=shop, status=LedgerEntry.Status.DISPUTED).select_related(
            "customer")[:30]
    today_collection = entries.filter(
        kind=LedgerEntry.Kind.PAYMENT,
        created_at__date=today).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    today_baki = entries.filter(
        kind=LedgerEntry.Kind.BAKI,
        created_at__date=today).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    today_returned = entries.filter(
        kind=LedgerEntry.Kind.RETURN,
        created_at__date=today).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    query = request.GET.get("q", "").strip()
    search_rows = _customer_rows(request.user, query) if query else []
    pending_emails = EmailSummary.objects.filter(
        shop=shop,
        status__in=[EmailSummary.Status.PENDING,
                    EmailSummary.Status.FAILED]).select_related(
                        "customer")[:20]
    join_requests = JoinRequest.objects.filter(
        shop=shop, status=JoinRequest.Status.PENDING)
    referral_code = shop.ensure_referral_code()
    return render(request, "dashboard.html", {
        "shop": shop,
        "referral_code": referral_code,
        "join_url": request.build_absolute_uri(
            f"/join/?code={referral_code}"),
        "join_requests": join_requests,
        "query": query,
        "search_rows": search_rows,
        "rows": rows,
        "total_due": total_due,
        "disputed_entries": disputed,
        "disputed_count": entries.filter(
            status=LedgerEntry.Status.DISPUTED).count(),
        "today_collection": today_collection,
        "today_baki": today_baki, "today_returned": today_returned,
        "customer_count": len(rows),
        "overdue_rows": [r for r in rows if r["alarm"]],
        "alarm_rows": [r for r in rows if r["alarm"]],
        "recent": entries.select_related("customer")[:10],
        "pending_emails": pending_emails,
        "email_configured": email_configured(),
    })


@login_required
@require_POST
def update_shop_email(request):
    """Owner saves the shopkeeper Gmail summaries are sent from."""
    if request.user.role != User.Role.OWNER:
        messages.error(request, "Only the shop owner can do this.")
        return redirect("dashboard")
    email = _valid_gmail(request.POST.get("email", ""))
    if not email:
        messages.error(request, "A valid shopkeeper Gmail is required "
                                "(number + Gmail, so daily info can "
                                "go to Gmail).")
        return redirect("dashboard")
    shop = request.user.shop
    shop.email = email
    shop.save(update_fields=["email"])
    request.user.email = email
    request.user.save(update_fields=["email"])
    sent, _attempted = send_pending(shop=shop)
    messages.success(request, "Shop Gmail saved." +
                     (f" {sent} queued summar"
                      f"{'y' if sent == 1 else 'ies'} sent." if sent else ""))
    return redirect("dashboard")


@login_required
def customers(request):
    if not request.user.is_shop_side:
        return redirect("my_account")
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        mobile = request.POST.get("mobile", "").strip()
        email = _valid_gmail(request.POST.get("email", ""))
        if not name or not mobile:
            messages.error(request, "Customer name and mobile number "
                                    "are required.")
        elif not email:
            messages.error(request, "Customer Gmail is required with "
                                    "their mobile number, so daily "
                                    "account info can go to their Gmail.")
        elif User.objects.filter(mobile=mobile).exists():
            # One number = one account, but that account can join
            # many shops: give them your referral ID, they send a
            # join request, you Accept. (No shopkeeper can add an
            # existing customer without that two-sided approval.)
            messages.error(
                request,
                "This mobile number already has an account. Give "
                "them your referral ID (on the dashboard) — they "
                "send a join request and you Accept it, then they "
                "are your customer too.")
        else:
            # No password here: the customer sets their own password
            # (min 8 characters) when they first open the app and
            # enter this mobile number.
            customer = User(
                username=mobile, first_name=name, mobile=mobile,
                email=email, role=User.Role.CUSTOMER,
                shop=request.user.shop, password_set=False)
            customer.set_unusable_password()
            customer.save()
            _ensure_membership(customer, request.user.shop)
            messages.success(
                request,
                f"Customer ID created for {name} ({mobile}). Tell "
                f"them to install/open the ShopPulse app, enter "
                f"their mobile number and set their own password.")
            return redirect("customer_detail", pk=customer.pk)
    query = request.GET.get("q", "").strip()
    rows = _customer_rows(request.user, query)
    rows.sort(key=lambda r: (not r["alarm"], not r["overdue"],
                             -r["due"]))
    return render(request, "customers.html", {
        "rows": rows, "query": query,
        # Auto totals for the listed customers.
        "totals": {
            "due": sum((r["due"] for r in rows), Decimal("0")),
            "total_baki": sum((r["total_baki"] for r in rows),
                              Decimal("0")),
            "total_paid": sum((r["total_paid"] for r in rows),
                              Decimal("0")),
        }})


@login_required
def customer_detail(request, pk):
    if not request.user.is_shop_side:
        return redirect("my_account")
    customer = get_object_or_404(_shop_customers(request.user), pk=pk)
    if request.method == "POST" and request.POST.get("action") == "email":
        gmail = _valid_gmail(request.POST.get("email", ""))
        if not gmail:
            messages.error(request, "A valid customer Gmail is "
                                    "required with their mobile number.")
        else:
            customer.email = gmail
            customer.save(update_fields=["email"])
            send_pending(shop=request.user.shop)
            messages.success(request, "Customer Gmail saved.")
        return redirect("customer_detail", pk=customer.pk)
    if request.method == "POST":
        kind = request.POST.get("kind")
        item_text = request.POST.get("item", "").strip()
        amount = _amount(request.POST.get("amount"))
        returned_from = None
        if kind == LedgerEntry.Kind.BAKI:
            if "items_text" in request.POST or \
                    "prices_text" in request.POST:
                # Offline entry box: one box, two columns — left
                # items, right prices, press Total. Works with no
                # MB/wifi (queued on the phone, syncs later) and
                # online. Only the numbers are summed.
                parsed_text, parsed_total, error = _parse_two_column(
                    request.POST.get("items_text", ""),
                    request.POST.get("prices_text", ""))
                if error:
                    messages.error(request, error)
                    return redirect("customer_detail",
                                    pk=customer.pk)
                item_text, amount = parsed_text, parsed_total
            else:
                # Add flow: write items, press Total. System adds
                # items, adds total to old due, proof email same
                # day. Next day same number -> Add -> Total again.
                parsed_text, parsed_total = _parse_items(
                    request.POST.getlist("item_name"),
                    request.POST.getlist("item_amount"))
                if parsed_total is not None:
                    item_text, amount = parsed_text, parsed_total
                elif request.POST.getlist("item_name"):
                    amount = None
        elif kind == LedgerEntry.Kind.RETURN:
            # Goods returned: cross out in history, due reduces.
            # Partial return allowed, never more than returnable.
            returned_from = customer.ledger_entries.filter(
                pk=request.POST.get("returned_from"),
                kind=LedgerEntry.Kind.BAKI).first()
            if returned_from is None:
                amount = None
            else:
                if amount is None:
                    amount = returned_from.returnable_amount or None
                if amount is not None and \
                        amount > returned_from.returnable_amount:
                    messages.error(
                        request,
                        f"Return cannot be more than the remaining "
                        f"৳{returned_from.returnable_amount} of that item.")
                    amount = None
                if not item_text:
                    item_text = f"Returned: {returned_from.item}"
        if kind not in LedgerEntry.Kind.values or amount is None:
            messages.error(request, "Enter a valid amount.")
        else:
            entry, created = _write_entry(
                request, customer, kind, amount, item=item_text,
                note=request.POST.get("note", "").strip(),
                returned_from=returned_from,
                client_uuid=request.POST.get("client_uuid") or None)
            totals = customer.ledger_totals(shop=request.user.shop)
            label = {"baki": "Total", "payment": "Payment",
                     "return": "Return"}[kind]
            messages.success(
                request,
                f"{label} ৳{amount} written — due now "
                f"৳{totals['due']}. Proof email goes to customer "
                f"Gmail automatically. No Accept needed.")
        return redirect("customer_detail", pk=customer.pk)
    history = _history(customer, shop=request.user.shop)
    return render(request, "customer_detail.html", {
        "customer": customer, "history": history,
        **customer.ledger_totals(shop=request.user.shop)})


@login_required
@require_POST
def add_staff(request):
    if request.user.role != User.Role.OWNER:
        messages.error(request, "Only the shop owner can add staff.")
        return redirect("dashboard")
    name = request.POST.get("name", "").strip()
    mobile = request.POST.get("mobile", "").strip()
    password = request.POST.get("password", "").strip()
    gmail = _valid_gmail(request.POST.get("email", ""))
    if not name or not mobile or len(password) < 8:
        messages.error(request, "Name, mobile and password (8+) required.")
    elif not gmail:
        messages.error(request, "Staff Gmail is required with their "
                                "mobile number.")
    elif User.objects.filter(mobile=mobile).exists():
        messages.error(request, "This mobile number already has an "
                                "account. One number = one account.")
    else:
        staff = User(username=mobile,
                     first_name=name, mobile=mobile,
                     email=gmail, role=User.Role.STAFF,
                     shop=request.user.shop)
        staff.set_password(password)
        staff.save()
        messages.success(request, f"Staff {name} added.")
    return redirect("dashboard")


# ---------------------------------------------------------------- AI bot

def _entry_row(entry):
    return {
        "customer": entry.customer.first_name,
        "mobile": entry.customer.mobile,
        "kind": entry.get_kind_display(),
        "item": entry.item, "amount": entry.amount,
        "status": entry.get_status_display(),
        "when": timezone.localtime(entry.created_at).strftime(
            "%d %b %Y, %I:%M %p"),
    }


def _shop_ai_data(user):
    """Live data for the AI bot — THIS shop only (isolation)."""
    shop = user.shop
    today = timezone.localdate()
    entries = LedgerEntry.objects.filter(shop=shop)
    rows = _customer_rows(user)

    def today_sum(kind):
        return entries.filter(kind=kind, created_at__date=today) \
            .aggregate(s=Sum("amount"))["s"] or Decimal("0")

    def entry_list(status):
        return [_entry_row(e) for e in entries.filter(status=status)
                .select_related("customer")[:50]]

    return {
        "shop_name": shop.name,
        "date": today.strftime("%d %b %Y"),
        "customer_count": len(rows),
        "total_due": sum((r["due"] for r in rows), Decimal("0")),
        "today": {
            "collection": today_sum(LedgerEntry.Kind.PAYMENT),
            "baki": today_sum(LedgerEntry.Kind.BAKI),
            "returned": today_sum(LedgerEntry.Kind.RETURN),
        },
        "customers": [{
            "name": r["customer"].first_name,
            "mobile": r["customer"].mobile,
            "due": r["due"], "total_baki": r["total_baki"],
            "total_paid": r["total_paid"],
            "total_returned": r["total_returned"],
            "disputed_count": r["disputed_count"],
            "alarm": r["alarm"], "alarm_age_days": r["alarm_age_days"],
            "oldest_unpaid_at": r["oldest_unpaid_at"].strftime(
                "%d %b %Y") if r["oldest_unpaid_at"] else "",
        } for r in rows],
        "alarm": [{
            "name": r["customer"].first_name,
            "mobile": r["customer"].mobile, "due": r["due"],
            "alarm_age_days": r["alarm_age_days"],
            "oldest_unpaid_at": r["oldest_unpaid_at"].strftime(
                "%d %b %Y") if r["oldest_unpaid_at"] else "",
        } for r in rows if r["alarm"]],
        "disputed": entry_list(LedgerEntry.Status.DISPUTED),
        "recent": [_entry_row(e) for e in
                   entries.select_related("customer")[:50]],
    }


@login_required
def ai_bot(request):
    """Shopkeeper AI assistant: ask anything shop-related, get
    separate lists from live data (no searching around)."""
    if not request.user.is_shop_side:
        return redirect("my_account")
    if request.method == "POST":
        if request.POST.get("action") == "clear":
            request.session.pop("shop_ai_history", None)
            return redirect("ai_bot")
        question = request.POST.get("question", "").strip()
        ajax = request.headers.get("X-Requested-With") == "fetch"
        if not question:
            if ajax:
                return JsonResponse(
                    {"error": "Question was empty — please type "
                              "again and press Ask."}, status=400)
            return redirect("ai_bot")
        if question:
            history = request.session.get("shop_ai_history", [])
            answer = _ai_write_action(request, question) or \
                answer_question(
                    question, _shop_ai_data(request.user),
                    history=history,
                    show_diagnostics=(
                        request.user.role == User.Role.OWNER))
            history = (history + [
                {"role": "user", "text": question},
                {"role": "assistant", "text": answer},
            ])[-12:]
            request.session["shop_ai_history"] = history
            if ajax:
                return JsonResponse({"answer": answer,
                                     "question": question})
        return redirect("ai_bot")
    return render(request, "ai_bot.html", {
        "history": request.session.get("shop_ai_history", []),
        "shop": request.user.shop,
    })


def _ai_write_action(request, question):
    """AI full access: shopkeeper tells, AI writes the hisab.

    "Rahim chal 2kg 100 taka, dal 1kg 80 taka nise" -> baki added,
    total auto, proof email auto. "Rahim 500 taka shod dise" ->
    payment minus. Return -> adjust. Ambiguous/missing -> the AI
    asks back, money never guessed. Returns answer text, or None
    if this was a normal question."""
    data = _shop_ai_data(request.user)
    parsed = parse_action(question, data["customers"])
    if parsed is None:
        return None
    if parsed.get("clarify"):
        return parsed["clarify"]
    customer = get_object_or_404(
        _shop_customers(request.user), mobile=parsed["customer"]["mobile"])
    bn = detect_language(question) == "bn"
    kind = {"baki": LedgerEntry.Kind.BAKI,
            "payment": LedgerEntry.Kind.PAYMENT,
            "return": LedgerEntry.Kind.RETURN}[parsed["action"]]
    item_text = "; ".join(
        f"{i['item']} — ৳{i['amount']}" for i in parsed["items"]
        if i.get("item"))[:300]
    returned_from = None
    if kind == LedgerEntry.Kind.RETURN:
        for entry in customer.ledger_entries.filter(
                shop=request.user.shop,
                kind=LedgerEntry.Kind.BAKI,
                status=LedgerEntry.Status.ACCEPTED):
            if entry.returnable_amount >= parsed["amount"]:
                returned_from = entry
                break
        if not item_text:
            item_text = (f"Returned: {returned_from.item}"
                         if returned_from else "Goods returned")
    _write_entry(request, customer, kind, parsed["amount"],
                 item=item_text, returned_from=returned_from)
    due = customer.ledger_totals(shop=request.user.shop)["due"]
    name = customer.first_name
    if kind == LedgerEntry.Kind.BAKI:
        lines = [f"- {i['item']}: ৳{i['amount']}"
                 for i in parsed["items"]]
        head = (f"✅ {name}-এর বাকি লিখে দিলাম:" if bn else
                f"✅ Baki written for {name}:")
        tail = (f"মোট: ৳{parsed['amount']}। {name}-এর বাকি এখন "
                f"৳{due}। Proof email customer-এর Gmail-এ নিজে "
                f"চলে গেছে/যাবে।" if bn else
                f"Total: ৳{parsed['amount']}. {name}'s due is now "
                f"৳{due}. Proof email goes to the customer Gmail "
                f"automatically.")
        return "\n".join([head] + lines + [tail])
    if kind == LedgerEntry.Kind.PAYMENT:
        return (f"✅ {name} ৳{parsed['amount']} শোধ লিখে দিলাম। "
                f"বাকি এখন ৳{due}। Proof email নিজে চলে গেছে/যাবে।"
                if bn else
                f"✅ Payment ৳{parsed['amount']} recorded for "
                f"{name}. Due is now ৳{due}. Proof email goes "
                f"automatically.")
    return (f"✅ {name}-এর ফেরত ৳{parsed['amount']} লিখে দিলাম। "
            f"বাকি এখন ৳{due}। Proof email নিজে চলে গেছে/যাবে।"
            if bn else
            f"✅ Return ৳{parsed['amount']} recorded for {name}. "
            f"Due is now ৳{due}. Proof email goes automatically.")


@login_required
def history_page(request):
    """History front and centre, with search.

    Shopkeeper: search customer name/mobile in History -> that
    customer's full history, date-wise (when, what taken / paid /
    returned). Customer: own history, per joined shop — switch
    shop anytime, each shop's hisab separate."""
    if request.user.role == User.Role.CUSTOMER:
        shop, shops = _selected_shop(request)
        query = request.GET.get("q", "").strip()
        return render(request, "history.html", {
            "customer": request.user, "shop": shop, "shops": shops,
            "query": query,
            "history": _filter_history(
                _history(request.user, shop=shop), query),
            **request.user.ledger_totals(shop=shop),
            "is_customer": True})
    if not request.user.is_shop_side:
        return redirect("my_account")
    query = request.GET.get("q", "").strip()
    customer = None
    matches = []
    if query:
        matches = list(_shop_customers(request.user).filter(
            Q(first_name__icontains=query) |
            Q(mobile__icontains=query)).order_by("first_name")[:20])
        exact = [c for c in matches if c.mobile == query]
        if exact:
            customer = exact[0]
        elif len(matches) == 1:
            customer = matches[0]
    context = {"query": query, "matches": matches,
               "customer": customer, "is_customer": False}
    if customer is not None:
        context.update({
            "history": _history(customer, shop=request.user.shop),
            **customer.ledger_totals(shop=request.user.shop)})
    return render(request, "history.html", context)


@login_required
def customer_delete(request, pk):
    """Shopkeeper can delete a customer if they want (confirm
    step first). Delete = archive: off the active list, audit
    record + history kept forever, never erased. Shop isolation:
    only own shop's customers."""
    if not request.user.is_shop_side:
        return redirect("my_account")
    customer = get_object_or_404(_shop_customers(request.user), pk=pk)
    if request.method == "POST":
        if request.POST.get("confirm") == "yes":
            name, mobile = customer.first_name, customer.mobile
            # Archive THIS shop's membership only: the account and
            # their other shops stay; audit history kept forever.
            membership = _ensure_membership(customer, request.user.shop)
            membership.is_archived = True
            membership.archived_at = timezone.now()
            membership.save(update_fields=["is_archived",
                                           "archived_at"])
            messages.success(
                request, f"Customer {name} ({mobile}) deleted from "
                         f"your shop's active list. Audit history "
                         f"is kept archived, never erased.")
            return redirect("customers")
        messages.error(request, "Delete not confirmed.")
        return redirect("customer_detail", pk=customer.pk)
    return render(request, "customer_delete.html", {
        "customer": customer,
        **customer.ledger_totals(shop=request.user.shop)})


# ---------------------------------------------------------------- customer

def _filter_history(rows, query):
    query = (query or "").strip().lower()
    if not query:
        return rows
    return [r for r in rows if query in
            f"{r['entry'].item} {r['entry'].note}".lower()]


@login_required
@require_POST
def referral_switch(request):
    """Referral ID bar beside the customer's search bar (Sheikh).

    Logged-in customer types a shop's referral ID — no logout:
    member shop -> straight to that shop's baki khata/history;
    not a member -> join request goes to that shopkeeper, who
    must Accept first time (nobody frames anybody). Wrong ID ->
    clear error, nothing happens."""
    if request.user.is_shop_side:
        return redirect("dashboard")
    back = request.POST.get("next", "my_account")
    if back not in ("my_account", "history"):
        back = "my_account"
    code = _normalize_referral_code(request.POST.get("referral_code"))
    shop = Shop.objects.filter(referral_code=code).first() if code else None
    if shop is None:
        messages.error(
            request, "This referral ID is not correct. Ask your "
                     "shopkeeper for their referral ID and try again.")
        return redirect(back)
    if shop in request.user.joined_shops():
        request.session["customer_shop_id"] = shop.pk
        messages.success(
            request, f"Showing your baki khata at {shop.name}.")
        return redirect(f"{reverse(back)}?shop={shop.pk}")
    if JoinRequest.objects.filter(
            mobile=request.user.mobile, shop=shop,
            status=JoinRequest.Status.PENDING).exists():
        messages.success(
            request, f"Your join request to {shop.name} is already "
                     "waiting. The shopkeeper must Accept it first — "
                     "then this referral ID will open that shop's "
                     "baki khata here, no logout needed.")
        return redirect(back)
    JoinRequest.objects.create(
        shop=shop, name=request.user.first_name,
        mobile=request.user.mobile, email=request.user.email,
        customer=request.user)
    messages.success(
        request, f"Join request sent to {shop.name}. The shopkeeper "
                 "must Accept first — after that, enter this "
                 "referral ID here again to see that shop's baki "
                 "khata. No logout needed.")
    return redirect(back)


@login_required
def my_account(request):
    if request.user.is_shop_side:
        return redirect("dashboard")
    shop, shops = _selected_shop(request)
    shop_rows = [{"shop": sh,
                  "due": request.user.ledger_totals(shop=sh)["due"]}
                 for sh in shops]
    query = request.GET.get("q", "").strip()
    return render(request, "my_account.html", {
        "shop": shop, "shops": shops, "shop_rows": shop_rows,
        "query": query,
        "history": _filter_history(
            _history(request.user, shop=shop), query),
        **request.user.ledger_totals(shop=shop)})


@login_required
@require_POST
def entry_accept(request, pk):
    """Customer one-tap Accept: entry becomes final/confirmed."""
    entry = get_object_or_404(
        LedgerEntry, pk=pk, customer=request.user,
        status=LedgerEntry.Status.PENDING)
    entry.status = LedgerEntry.Status.ACCEPTED
    entry.status_at = timezone.now()
    entry.save(update_fields=["status", "status_at"])
    messages.success(request, "Accepted. Thank you — entry is final.")
    return redirect("my_account")


@login_required
@require_POST
def entry_accept_all(request):
    """Customer one-tap Accept all pending entries at once."""
    pending = request.user.ledger_entries.filter(
        status=LedgerEntry.Status.PENDING)
    count = pending.update(status=LedgerEntry.Status.ACCEPTED,
                           status_at=timezone.now())
    messages.success(
        request, f"Accepted {count} entr"
                 f"{'y' if count == 1 else 'ies'}. Thank you — "
                 f"everything is final now.")
    return redirect("my_account")


@login_required
@require_POST
def entry_dispute(request, pk):
    """Customer is view-only (no Accept, no Dispute, no actions):
    they just see due + history. Anti-fraud is the instant proof
    email + undeletable audit history + shop identity in the mail."""
    return redirect("my_account")


@login_required
@require_POST
def entry_withdraw(request, pk):
    """Shopkeeper withdraws a disputed entry (record kept)."""
    if not request.user.is_shop_side:
        return redirect("my_account")
    entry = get_object_or_404(
        LedgerEntry, pk=pk, shop=request.user.shop,
        status=LedgerEntry.Status.DISPUTED)
    entry.status = LedgerEntry.Status.WITHDRAWN
    entry.status_at = timezone.now()
    entry.save(update_fields=["status", "status_at"])
    messages.success(request, "Entry withdrawn. Record kept in history.")
    return redirect("customer_detail", pk=entry.customer_id)


# ---------------------------------------------------------------- offline

@login_required
@require_POST
def sync_entries(request):
    """Receive offline-queued baki/payment entries from the shop phone.

    Each entry carries a client-generated UUID; re-syncing the same
    entry is a no-op (dedupe), so a flaky connection can never
    double-count money.
    """
    if not request.user.is_shop_side:
        return JsonResponse({"error": "shop side only"}, status=403)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "bad json"}, status=400)
    accepted, duplicates, rejected = [], [], []
    # 1) Customers created offline on the shop phone.
    uuid_to_customer = {}
    for raw in payload.get("customers", []):
        try:
            client_uuid = uuid.UUID(str(raw.get("client_uuid")))
        except (ValueError, AttributeError, TypeError):
            rejected.append(str(raw.get("client_uuid")))
            continue
        name = str(raw.get("name", "")).strip()
        mobile = str(raw.get("mobile", "")).strip()
        # Gmail required at account creation, offline-created too.
        email = _valid_gmail(str(raw.get("email", "")))
        existing = User.objects.filter(client_uuid=client_uuid).first() or \
            _shop_customers(request.user).filter(mobile=mobile).first()
        if existing:
            uuid_to_customer[str(client_uuid)] = existing
            duplicates.append(str(client_uuid))
            continue
        # One mobile number = one account in the whole system.
        if not name or not mobile or not email or \
                User.objects.filter(mobile=mobile).exists():
            rejected.append(str(client_uuid))
            continue
        # No password: customer sets their own (min 8) in the app.
        customer = User(username=mobile,
                        first_name=name, mobile=mobile, email=email,
                        role=User.Role.CUSTOMER, shop=request.user.shop,
                        client_uuid=client_uuid, password_set=False)
        customer.set_unusable_password()
        customer.save()
        _ensure_membership(customer, request.user.shop)
        uuid_to_customer[str(client_uuid)] = customer
        accepted.append(str(client_uuid))
    # 2) Baki/payment entries (may reference an offline-created customer).
    # Each synced Total/payment queues its own Gmail summary, in order,
    # so the customer gets that day's info when sync happens.
    for raw in payload.get("entries", []):
        try:
            client_uuid = uuid.UUID(str(raw.get("client_uuid")))
        except (ValueError, AttributeError, TypeError):
            rejected.append(str(raw.get("client_uuid")))
            continue
        amount = _amount(raw.get("amount"))
        item_text = str(raw.get("item", ""))[:300]
        items = raw.get("items") or []
        if items:
            lines, total, valid = [], Decimal("0"), True
            for line in items:
                line_amount = _amount(line.get("amount"))
                if line_amount is None:
                    valid = False
                    break
                lines.append(
                    f"{str(line.get('item', '')).strip() or 'Item'}"
                    f" — ৳{line_amount}")
                total += line_amount
            amount = total if valid and lines else None
            item_text = "; ".join(lines)[:300]
        kind = raw.get("kind")
        created_at = None
        if raw.get("created_at"):
            try:
                from django.utils.dateparse import parse_datetime
                created_at = parse_datetime(str(raw["created_at"]))
                if created_at and timezone.is_naive(created_at):
                    created_at = timezone.make_aware(created_at)
                if created_at and created_at > timezone.now():
                    created_at = timezone.now()
            except (ValueError, TypeError):
                created_at = None
        customer = _shop_customers(request.user).filter(
            pk=raw.get("customer_id")).first() if raw.get("customer_id") \
            else uuid_to_customer.get(str(raw.get("customer_client_uuid")))
        if customer is None and raw.get("customer_client_uuid"):
            customer = _shop_customers(request.user).filter(
                client_uuid=raw["customer_client_uuid"]).first()
        returned_from = None
        if kind == LedgerEntry.Kind.RETURN and customer is not None:
            if raw.get("returned_from_id"):
                returned_from = customer.ledger_entries.filter(
                    pk=raw["returned_from_id"],
                    kind=LedgerEntry.Kind.BAKI).first()
            elif raw.get("returned_from_client_uuid"):
                returned_from = customer.ledger_entries.filter(
                    client_uuid=raw["returned_from_client_uuid"],
                    kind=LedgerEntry.Kind.BAKI).first()
            if returned_from is None or amount is None or \
                    amount > returned_from.returnable_amount:
                rejected.append(str(client_uuid))
                continue
            if not item_text:
                item_text = f"Returned: {returned_from.item}"
        if amount is None or kind not in LedgerEntry.Kind.values \
                or customer is None:
            rejected.append(str(client_uuid))
            continue
        entry, created = _write_entry(
            request, customer, kind, amount, item=item_text,
            note=str(raw.get("note", "")),
            returned_from=returned_from, client_uuid=client_uuid,
            created_at=created_at)
        (accepted if created else duplicates).append(str(client_uuid))
    send_pending(shop=request.user.shop)
    return JsonResponse({"accepted": accepted, "duplicates": duplicates,
                         "rejected": rejected})


@login_required
def live_stats(request):
    """Instant-update polling endpoint (every ~5s from the browser).

    Returns fresh totals so the customer view and shop dashboard update
    shathe shathe (immediately) when baki/payment is recorded, with no
    manual refresh. Lightweight JSON, free-tier friendly.
    """
    today = timezone.localdate()
    if request.user.role == User.Role.CUSTOMER:
        shop, _shops = _selected_shop(request)
        totals = request.user.ledger_totals(shop=shop)
        latest = request.user.ledger_entries.filter(
            shop=shop).order_by("-id").first() if shop else None
        return JsonResponse({
            "due": _money(totals["due"]),
            "total_baki": _money(totals["total_baki"]),
            "total_paid": _money(totals["total_paid"]),
            "total_returned": _money(totals["total_returned"]),
            "pending_due": _money(totals["pending_due"]),
            "not_accepted_count": totals["not_accepted_count"],
            "latest_entry_id": latest.id if latest else 0,
            "entry_count": request.user.ledger_entries.filter(
                shop=shop).count() if shop else 0,
            "shop_id": shop.pk if shop else None,
        })
    if not request.user.is_shop_side:
        return JsonResponse({"error": "forbidden"}, status=403)
    entries = LedgerEntry.objects.filter(shop=request.user.shop)
    data = {
        "total_due": _money(sum(
            (r["due"] for r in _customer_rows(request.user)), Decimal("0"))),
        "today_collection": _money(entries.filter(
            kind=LedgerEntry.Kind.PAYMENT,
            created_at__date=today).aggregate(s=Sum("amount"))["s"]
            or Decimal("0")),
        "today_baki": _money(entries.filter(
            kind=LedgerEntry.Kind.BAKI,
            created_at__date=today).aggregate(s=Sum("amount"))["s"]
            or Decimal("0")),
        "latest_entry_id": (entries.order_by("-id").first().id
                            if entries.exists() else 0),
        "entry_count": entries.count(),
    }
    customer_id = request.GET.get("customer_id")
    if customer_id:
        customer = _shop_customers(request.user).filter(
            pk=customer_id).first()
        if customer:
            totals = customer.ledger_totals(shop=request.user.shop)
            data.update({
                "due": _money(totals["due"]),
                "total_baki": _money(totals["total_baki"]),
                "total_paid": _money(totals["total_paid"]),
            "total_returned": _money(totals["total_returned"]),
                "pending_due": _money(totals["pending_due"]),
                "not_accepted_count": totals["not_accepted_count"],
            })
    return JsonResponse(data)


@login_required
def snapshot(request):
    """Full local-cache snapshot for offline viewing on the phone.

    Shop side: all customers with totals + recent ledger entries.
    Customer: own balance + history (last-synced view offline).
    """
    if request.user.role == User.Role.CUSTOMER:
        shop, shops = _selected_shop(request)
        totals = request.user.ledger_totals(shop=shop)
        return JsonResponse({
            "shop_id": shop.pk if shop else None,
            "shops": [{"id": sh.pk, "name": sh.name,
                       "due": _money(request.user.ledger_totals(
                           shop=sh)["due"])} for sh in shops],
            "synced_at": timezone.now().isoformat(),
            "me": {"name": request.user.first_name,
                   "mobile": request.user.mobile,
                   "due": _money(totals["due"]),
                   "total_baki": _money(totals["total_baki"]),
                   "total_paid": _money(totals["total_paid"]),
            "total_returned": _money(totals["total_returned"]),
                   "pending_due": _money(totals["pending_due"]),
                   "not_accepted_count": totals["not_accepted_count"]},
            "entries": [{
                "kind": e.kind, "item": e.item, "note": e.note,
                "status": e.status, "returned_from_id": e.returned_from_id,
                "is_returned": e.is_returned,
                "amount": _money(e.amount),
                "created_at": e.created_at.isoformat(),
            } for e in request.user.ledger_entries.filter(
                shop=shop)[:200]] if shop else [],
        })
    if not request.user.is_shop_side:
        return JsonResponse({"error": "forbidden"}, status=403)
    rows = _customer_rows(request.user)
    return JsonResponse({
        "synced_at": timezone.now().isoformat(),
        "customers": [{
            "id": r["customer"].id, "name": r["customer"].first_name,
            "mobile": r["customer"].mobile,
            "email": r["customer"].email,
            "password_set": r["customer"].password_set,
            "due": _money(r["due"]),
            "total_baki": _money(r["total_baki"]),
            "total_paid": _money(r["total_paid"]),
            "total_returned": _money(r["total_returned"]),
            "pending_due": _money(r["pending_due"]),
            "not_accepted_count": r["not_accepted_count"],
            "overdue": r["alarm"],
            "alarm": r["alarm"], "alarm_age_days": r["alarm_age_days"],
        } for r in rows],
        "entries": [{
            "customer_id": e.customer_id, "kind": e.kind,
            "status": e.status, "returned_from_id": e.returned_from_id,
            "is_returned": e.is_returned,
            "item": e.item, "note": e.note, "amount": _money(e.amount),
            "created_at": e.created_at.isoformat(),
        } for e in LedgerEntry.objects.filter(
            shop=request.user.shop).order_by("-id")[:500]],
    })


def manifest(request):
    data = {
        "name": "ShopPulse — Shop Baki Khata",
        "short_name": "ShopPulse",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "icons": [{"src": "/static/core/icon.svg", "sizes": "any",
                   "type": "image/svg+xml", "purpose": "any"}],
    }
    return JsonResponse(data, content_type="application/manifest+json")


def service_worker(request):
    js = """
const CACHE = 'shoppulse-v2';
const SHELL = ['/', '/login/', '/customers/', '/offline/',
               '/static/core/icon.svg'];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL))
    .then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  // AI chat always goes straight to the network, never cache/offline.
  if (url.pathname.startsWith('/ai/')) return;
  if (e.request.method !== 'GET') return;  // writes go via sync queue
  e.respondWith(
    fetch(e.request).then(res => {
      const copy = res.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy));
      return res;
    }).catch(() => caches.match(e.request)
      .then(hit => hit || caches.match('/offline/')))
  );
});
"""
    return HttpResponse(js, content_type="application/javascript")


def offline_page(request):
    return render(request, "offline.html")

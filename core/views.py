"""ShopPulse views — rebuilt cleanly in one design.

Businessman/shop account -> customer IDs (name+mobile+Gmail) ->
customer sets own password in the installable PWA -> shopkeeper
search bar / total due / all customers -> Add items -> Total ->
pending entry + proof email -> customer Accept/Dispute -> partial
payment, returns crossed out in history, 30-day/1000 alarm for
shopkeeper only, offline queue with instant sync.
"""
import json
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .ai import answer_question
from .emails import (email_configured, queue_daily_summaries,
                     queue_summary, send_pending)
from .models import EmailSummary, LedgerEntry, Shop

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


def _oldest_unpaid(customer):
    """Oldest baki still unpaid, payments allocated oldest-first.

    Alarm rule (Sheikh): due older than 30 days AND total due more
    than ৳1000 -> alarm on the shopkeeper dashboard only.
    """
    payments = sum((e.amount for e in customer.ledger_entries.filter(
        kind__in=[LedgerEntry.Kind.PAYMENT, LedgerEntry.Kind.RETURN],
        status=LedgerEntry.Status.ACCEPTED)), Decimal("0"))
    for entry in customer.ledger_entries.filter(
            kind=LedgerEntry.Kind.BAKI,
            status=LedgerEntry.Status.ACCEPTED).order_by("created_at", "id"):
        if payments >= entry.amount:
            payments -= entry.amount
            continue
        return entry
    return None


def _shop_customers(user):
    return User.objects.filter(shop=user.shop, role=User.Role.CUSTOMER)


def _customer_rows(user, query=""):
    customers = _shop_customers(user)
    if query:
        customers = customers.filter(
            Q(first_name__icontains=query) | Q(mobile__icontains=query))
    rows = []
    cutoff = timezone.now() - timedelta(days=OVERDUE_DAYS)
    for customer in customers.order_by("first_name"):
        totals = customer.ledger_totals()
        oldest_unpaid = _oldest_unpaid(customer) \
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



def _history(customer):
    """Full history, never deleted. Running confirmed due oldest ->
    newest, displayed newest first. Returned baki items carry their
    returned amount so templates cross them out."""
    running = Decimal("0")
    rows = []
    for entry in reversed(list(customer.ledger_entries.all())):
        if entry.status == LedgerEntry.Status.ACCEPTED:
            running += entry.signed_amount
        rows.append({"entry": entry, "balance_after": running})
    rows.reverse()
    return rows


def _write_entry(request, customer, kind, amount, item="", note="",
                 returned_from=None, client_uuid=None, created_at=None):
    """One write path for baki/payment/return, web + offline sync:
    always PENDING (customer Accept makes it final), proof email
    queued to customer Gmail, UUID dedupe for offline."""
    defaults = {
        "shop": customer.shop, "customer": customer, "kind": kind,
        "amount": amount, "item": item[:300], "note": note[:300],
        "returned_from": returned_from,
        "created_by": request.user if request.user.is_authenticated else None,
        "status": LedgerEntry.Status.PENDING,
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
        send_pending(shop=customer.shop, exclude_id=summary.pk)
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
        candidate = User.objects.filter(mobile=mobile,
                                        is_active=True).first()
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
        mobile=mobile, role=User.Role.CUSTOMER, is_active=True).first() \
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
    total_pending = sum((r["pending_due"] for r in rows), Decimal("0"))
    not_accepted = LedgerEntry.objects.filter(
        shop=shop, status=LedgerEntry.Status.PENDING).select_related(
            "customer")[:30]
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
    # Auto reminder list: who still has to Accept, grouped by
    # customer, oldest first — shopkeeper just reads and reminds.
    reminder_map = {}
    for entry in LedgerEntry.objects.filter(
            shop=shop, status=LedgerEntry.Status.PENDING) \
            .select_related("customer").order_by("created_at", "id"):
        group = reminder_map.setdefault(entry.customer_id, {
            "customer": entry.customer, "count": 0,
            "amount": Decimal("0"), "oldest": entry.created_at})
        group["count"] += 1
        group["amount"] += entry.signed_amount
    reminder_rows = sorted(reminder_map.values(),
                           key=lambda g: g["oldest"])
    for group in reminder_rows:
        group["waiting_days"] = (timezone.now() - group["oldest"]).days
    query = request.GET.get("q", "").strip()
    search_rows = _customer_rows(request.user, query) if query else []
    pending_emails = EmailSummary.objects.filter(
        shop=shop,
        status__in=[EmailSummary.Status.PENDING,
                    EmailSummary.Status.FAILED]).select_related(
                        "customer")[:20]
    return render(request, "dashboard.html", {
        "shop": shop,
        "query": query,
        "search_rows": search_rows,
        "rows": rows,
        "total_due": total_due,
        "total_pending": total_pending,
        "not_accepted": not_accepted,
        "reminder_rows": reminder_rows,
        "disputed_entries": disputed,
        "disputed_count": entries.filter(
            status=LedgerEntry.Status.DISPUTED).count(),
        "not_accepted_count": entries.filter(
            status=LedgerEntry.Status.PENDING).count(),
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
            messages.error(
                request,
                "This mobile number already has an account. One "
                "mobile number can have only one account.")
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
            "pending_due": sum((r["pending_due"] for r in rows),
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
            # Add flow: write items, press Total. System adds items,
            # adds total to old due, proof email same day. Next day
            # same number -> Add -> Total accumulates again.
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
            totals = customer.ledger_totals()
            label = {"baki": "Total", "payment": "Payment",
                     "return": "Return"}[kind]
            messages.success(
                request,
                f"{label} ৳{amount} written — Pending customer Accept. "
                f"Confirmed due: ৳{totals['due']}, pending: "
                f"৳{totals['pending_due']}. Proof email goes to "
                f"customer Gmail automatically.")
        return redirect("customer_detail", pk=customer.pk)
    history = _history(customer)
    return render(request, "customer_detail.html", {
        "customer": customer, "history": history,
        **customer.ledger_totals()})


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
        "total_pending": sum((r["pending_due"] for r in rows),
                              Decimal("0")),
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
            "pending_due": r["pending_due"],
            "not_accepted_count": r["not_accepted_count"],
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
        "not_accepted": entry_list(LedgerEntry.Status.PENDING),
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
            answer = answer_question(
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


# ---------------------------------------------------------------- customer

@login_required
def my_account(request):
    if request.user.is_shop_side:
        return redirect("dashboard")
    history = _history(request.user)
    pending = request.user.ledger_entries.filter(
        status=LedgerEntry.Status.PENDING)
    return render(request, "my_account.html", {
        "history": history, "pending_entries": pending,
        **request.user.ledger_totals()})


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
    """Customer Dispute: entry freezes, both sides see it, never deleted."""
    entry = get_object_or_404(
        LedgerEntry, pk=pk, customer=request.user,
        status=LedgerEntry.Status.PENDING)
    entry.status = LedgerEntry.Status.DISPUTED
    entry.status_at = timezone.now()
    entry.dispute_note = request.POST.get("dispute_note", "").strip()[:300]
    entry.save(update_fields=["status", "status_at", "dispute_note"])
    messages.success(
        request, "Disputed. This entry is frozen and the shopkeeper "
                 "can see it. Keep your proof email.")
    return redirect("my_account")


@login_required
@require_POST
def entry_withdraw(request, pk):
    """Shopkeeper withdraws a disputed/pending entry (record kept)."""
    if not request.user.is_shop_side:
        return redirect("my_account")
    entry = get_object_or_404(
        LedgerEntry, pk=pk, shop=request.user.shop,
        status__in=[LedgerEntry.Status.PENDING,
                    LedgerEntry.Status.DISPUTED])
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
        totals = request.user.ledger_totals()
        latest = request.user.ledger_entries.order_by("-id").first()
        return JsonResponse({
            "due": _money(totals["due"]),
            "total_baki": _money(totals["total_baki"]),
            "total_paid": _money(totals["total_paid"]),
            "total_returned": _money(totals["total_returned"]),
            "pending_due": _money(totals["pending_due"]),
            "not_accepted_count": totals["not_accepted_count"],
            "latest_entry_id": latest.id if latest else 0,
            "entry_count": request.user.ledger_entries.count(),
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
            totals = customer.ledger_totals()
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
        totals = request.user.ledger_totals()
        return JsonResponse({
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
            } for e in request.user.ledger_entries.all()[:200]],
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

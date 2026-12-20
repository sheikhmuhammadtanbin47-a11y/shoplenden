"""Create/refresh ShopPulse demo data. Safe to run more than once.

Demo password: set DEMO_PASSWORD in the Render Environment (never in
code/GitHub/chat). Every seed run then sets all demo users to that
password, so rotating it in Render + redeploying kills the old one.
Without DEMO_PASSWORD, new demo users get a local-dev default and a
warning is logged; existing passwords are left untouched.
"""
import logging
import os
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models import LedgerEntry, Shop, ShopMembership

logger = logging.getLogger(__name__)
User = get_user_model()
DEFAULT_PASSWORD = "demo12345"  # local-dev only; set DEMO_PASSWORD on Render


class Command(BaseCommand):
    help = "Create/refresh demo shop, owner, staff, customers and ledger"

    def handle(self, *args, **options):
        demo_password = os.environ.get("DEMO_PASSWORD", "").strip()
        password = demo_password or DEFAULT_PASSWORD
        if not demo_password:
            warning = ("DEMO_PASSWORD env var is not set: new demo users "
                       "get the public local-dev default password. Set "
                       "DEMO_PASSWORD in the Render Environment before "
                       "using this anywhere public.")
            logger.warning(warning)
            self.stdout.write(self.style.WARNING(warning))

        # Shopkeeper Gmail: set SHOP_GMAIL in Render Environment so
        # summaries show the real shop Gmail. Demo customers use
        # example.com addresses on purpose (never email real people
        # from demo data) — replace with real Gmails in real use.
        shop_gmail = os.environ.get("SHOP_GMAIL", "").strip()
        shop, _ = Shop.objects.get_or_create(
            name="Rahim General Store",
            defaults={"owner_name": "Md. Rahim Uddin",
                      "mobile": "01700000001", "address": "Bazar Road",
                      "email": shop_gmail})
        if shop_gmail and shop.email != shop_gmail:
            shop.email = shop_gmail
            shop.save(update_fields=["email"])
        other, _ = Shop.objects.get_or_create(
            name="Karim Pharmacy",
            defaults={"owner_name": "Karim Sheikh",
                      "mobile": "01700000009"})

        def make_user(mobile, name, role, shop_obj, email=""):
            # One mobile number = one account; username is the mobile.
            user, created = User.objects.get_or_create(
                mobile=mobile,
                defaults={"username": mobile, "first_name": name,
                          "role": role, "shop": shop_obj,
                          "email": email})
            user.username = mobile
            user.first_name, user.mobile = name, mobile
            user.role, user.shop = role, shop_obj
            if email:
                user.email = email
            user.password_set = True  # demo users use DEMO_PASSWORD
            if created or demo_password:
                user.set_password(password)
            user.save()
            return user

        owner = make_user("01700000001", "Md. Rahim Uddin",
                          User.Role.OWNER, shop, email=shop_gmail)
        make_user("01700000002", "Shop Staff", User.Role.STAFF, shop,
                  email="demo.staff@example.com")
        make_user("01700000009", "Karim Sheikh", User.Role.OWNER, other,
                  email="demo.other@example.com")
        cust1 = make_user("01811111111", "Abdul Karim",
                          User.Role.CUSTOMER, shop,
                          email="demo.customer1@example.com")
        cust2 = make_user("01822222222", "Fatema Begum",
                          User.Role.CUSTOMER, shop,
                          email="demo.customer2@example.com")
        cust3 = make_user("01833333333", "Jamal Hossain",
                          User.Role.CUSTOMER, shop,
                          email="demo.customer3@example.com")
        for cust in (cust1, cust2, cust3):
            ShopMembership.objects.get_or_create(
                customer=cust, shop=shop)
        shop.ensure_referral_code()
        other.ensure_referral_code()

        if not LedgerEntry.objects.filter(shop=shop).exists():
            now = timezone.now()
            demo_entries = [
                # Abdul Karim: baki 1000, paid 400 -> due 600
                (cust1, LedgerEntry.Kind.BAKI, "Rice 10kg, Oil 2L",
                 "1000", now - timedelta(days=6)),
                (cust1, LedgerEntry.Kind.PAYMENT, "", "400",
                 now - timedelta(days=2)),
                # Fatema: alarm demo — over ৳1000, over 30 days
                (cust2, LedgerEntry.Kind.BAKI, "Sugar, Tea, Milk powder",
                 "1500", now - timedelta(days=45)),
                # Jamal: fully paid
                (cust3, LedgerEntry.Kind.BAKI, "Soap, Shampoo",
                 "320", now - timedelta(days=3)),
                (cust3, LedgerEntry.Kind.PAYMENT, "", "320",
                 now - timedelta(days=1)),
            ]
            created = []
            for customer, kind, item, amount, when in demo_entries:
                created.append(LedgerEntry.objects.create(
                    shop=shop, customer=customer, kind=kind, item=item,
                    amount=Decimal(amount), created_by=owner,
                    created_at=when))
            # Abdul Karim returned Oil 1L (৳200): crossed in history,
            # due 1000 - 400 paid - 200 returned = 400.
            LedgerEntry.objects.create(
                shop=shop, customer=cust1, kind=LedgerEntry.Kind.RETURN,
                item="Returned: Oil 1L", amount=Decimal("200"),
                returned_from=created[0], created_by=owner,
                created_at=now - timedelta(days=1))

        source = ("from DEMO_PASSWORD env var" if demo_password
                  else "local-dev default (DEMO_PASSWORD not set)")
        self.stdout.write(self.style.SUCCESS(
            f"Demo ready ({source}; password not printed). Log in with "
            "mobile + password: owner 01700000001, staff 01700000002, "
            "customers 01811111111 / 01822222222 / 01833333333."))

import io
import re
import json
import os
import smtplib
import subprocess
import sys
import urllib.error
import uuid
from unittest import mock
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .emails import queue_daily_summaries
from .models import (EmailSummary, JoinRequest, LedgerEntry,
                     PasswordResetCode, Shop, ShopMembership)

User = get_user_model()
FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class ShopPulseBase(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(
            name="Rahim General Store", email="rahimshop@gmail.com")
        self.other_shop = Shop.objects.create(
            name="Karim Pharmacy", email="karimshop@gmail.com")
        self.owner = self._user("01700000001", "Owner", User.Role.OWNER,
                                self.shop, "owner@gmail.com")
        self.other_owner = self._user("01700000009", "Other",
                                      User.Role.OWNER, self.other_shop,
                                      "other@gmail.com")
        self.customer = self._user("01811111111", "Abdul Karim",
                                   User.Role.CUSTOMER, self.shop,
                                   "karim@gmail.com")
        self.other_customer = self._user("01899999999", "Other Cust",
                                         User.Role.CUSTOMER,
                                         self.other_shop,
                                         "othercust@gmail.com")

    def _user(self, mobile, name, role, shop, email="",
              password="pin12345"):
        user = User(username=mobile, first_name=name, mobile=mobile,
                    email=email, role=role, shop=shop)
        user.set_password(password)
        user.save()
        return user

    def _entry(self, customer, kind, amount, shop=None, days_ago=0,
               item=""):
        return LedgerEntry.objects.create(
            shop=shop or customer.shop, customer=customer, kind=kind,
            amount=Decimal(amount), item=item, created_by=self.owner,
            created_at=timezone.now() - timedelta(days=days_ago))

    def _sync(self, payload):
        return self.client.post(reverse("sync_entries"),
                                data=json.dumps(payload),
                                content_type="application/json")


class PartialPaymentTests(ShopPulseBase):
    def test_due_1000_pay_400_remaining_600(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1000")
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "400")
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["total_baki"], Decimal("1000"))
        self.assertEqual(totals["total_paid"], Decimal("400"))
        self.assertEqual(totals["due"], Decimal("600"))

    def test_due_100_pay_60_remaining_40_then_due_0(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "100")
        self.client.force_login(self.owner)
        url = reverse("customer_detail", args=[self.customer.pk])
        response = self.client.post(
            url, {"kind": "payment", "amount": "60"}, follow=True)
        # No Accept step: due updates instantly, 100 - 60 = 40.
        self.assertContains(response, "No Accept needed")
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("40"))
        self.client.post(url, {"kind": "payment", "amount": "40"})
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("0"))


class TotalAddFlowTests(ShopPulseBase):
    def test_total_press_adds_items_old_plus_new_and_queues_email(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "100")
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "baki",
             "item_name": ["Rice 5kg", "Oil 1L"],
             "item_amount": ["300", "200"]}, follow=True)
        self.assertContains(response, "Total ৳500 written")
        self.assertContains(response, "due now ৳600")
        entry = LedgerEntry.objects.order_by("-id").first()
        self.assertEqual(entry.amount, Decimal("500"))
        self.assertIn("Rice 5kg", entry.item)
        self.assertIn("Oil 1L", entry.item)
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.to_email, "karim@gmail.com")
        # Due updated instantly: 100 old + 500 new = 600.
        self.assertEqual(summary.due, Decimal("600"))
        self.assertIn("Rahim General Store", summary.body)
        self.assertIn("rahimshop@gmail.com", summary.body)
        self.assertIn("Rice 5kg", summary.body)
        self.assertIn("Remaining due (baki) now: ৳600", summary.body)
        self.assertIn("No action needed", summary.body)
        self.assertEqual(summary.status, EmailSummary.Status.PENDING)

    def test_next_day_add_again_accumulates(self):
        self.client.force_login(self.owner)
        url = reverse("customer_detail", args=[self.customer.pk])
        self.client.post(url, {"kind": "baki", "item_name": ["Rice"],
                               "item_amount": ["100"]})
        self.client.post(url, {"kind": "baki", "item_name": ["Oil"],
                               "item_amount": ["50"]})
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("150"))
        self.assertEqual(
            EmailSummary.objects.filter(customer=self.customer).count(), 2)


@override_settings(
    BREVO_API_KEY="",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.gmail.com", EMAIL_HOST_USER="rahimshop@gmail.com",
    EMAIL_HOST_PASSWORD="app-password",
    DEFAULT_FROM_EMAIL="rahimshop@gmail.com")
class EmailSendTests(ShopPulseBase):
    def test_summary_actually_sent_when_smtp_configured(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "baki", "item_name": ["Rice"],
             "item_amount": ["100"]})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["karim@gmail.com"])
        self.assertIn("100", mail.outbox[0].body)
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.status, EmailSummary.Status.SENT)
        self.assertIsNotNone(summary.sent_at)

    def test_smtp_failure_redacted_then_auto_retry_on_dashboard(self):
        self.client.force_login(self.owner)
        secret = "abcdefghijklmnop"
        failure = smtplib.SMTPAuthenticationError(
            535, f"Username and Password not accepted {secret}")
        with override_settings(EMAIL_HOST_PASSWORD=secret), \
                mock.patch("core.emails.EmailMessage.send",
                           side_effect=failure), \
                self.assertLogs("core.emails", level="WARNING") as logs:
            self.client.post(
                reverse("customer_detail", args=[self.customer.pk]),
                {"kind": "payment", "amount": "60"})
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.status, EmailSummary.Status.FAILED)
        self.assertIn("SMTPAuthenticationError", summary.error)
        self.assertIn("Gmail refused the login", summary.error)
        self.assertNotIn(secret, summary.error)
        self.assertTrue(any("FAILED" in line for line in logs.output))
        self.assertFalse(any(secret in line for line in logs.output))
        # No manual send button: opening the dashboard retries the
        # queue automatically and now succeeds.
        dashboard = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, "Send pending emails now")
        self.assertNotContains(dashboard, secret)
        summary.refresh_from_db()
        self.assertEqual(summary.status, EmailSummary.Status.SENT)
        self.assertEqual(summary.error, "")
        self.assertGreaterEqual(len(mail.outbox), 1)
        # Manual email endpoint is gone entirely.
        self.assertEqual(
            self.client.post("/emails/send-pending/").status_code, 404)

    def test_app_password_spaces_stripped_in_settings(self):
        env = dict(os.environ, EMAIL_HOST_PASSWORD="abcd efgh ijkl mnop",
                   DJANGO_SETTINGS_MODULE="shoppulse.settings")
        out = subprocess.run(
            [sys.executable, "-c",
             "from django.conf import settings; "
             "print(' ' in settings.EMAIL_HOST_PASSWORD, "
             "len(settings.EMAIL_HOST_PASSWORD))"],
            capture_output=True, text=True, env=env, check=True)
        self.assertEqual(out.stdout.strip(), "False 16")

    def test_daily_summaries_queue_once(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "250")
        self.assertEqual(queue_daily_summaries(), 1)
        self.assertEqual(queue_daily_summaries(), 0)
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertTrue(summary.subject.startswith("Daily summary"))


@override_settings(BREVO_API_KEY="brevo-secret-key",
                   SHOP_GMAIL="rahimshop@gmail.com",
                   EMAIL_HOST="", EMAIL_HOST_USER="",
                   EMAIL_HOST_PASSWORD="")
class BrevoEmailTests(ShopPulseBase):
    def _fake_response(self, status=201, body=b'{"messageId":"x"}'):
        response = mock.MagicMock()
        response.status = status
        response.read.return_value = body
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        return response

    def test_brevo_https_send_success(self):
        self.client.force_login(self.owner)
        with mock.patch("core.emails.urllib.request.urlopen",
                        return_value=self._fake_response()) as urlopen:
            self.client.post(
                reverse("customer_detail", args=[self.customer.pk]),
                {"kind": "baki", "item_name": ["Rice"],
                 "item_amount": ["100"]})
        request = urlopen.call_args[0][0]
        self.assertEqual(request.full_url,
                         "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(request.headers.get("Api-key"),
                         "brevo-secret-key")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["sender"]["email"],
                         "rahimshop@gmail.com")
        self.assertEqual(payload["to"], [{"email": "karim@gmail.com"}])
        self.assertIn("100", payload["textContent"])
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.status, EmailSummary.Status.SENT)
        self.assertEqual(summary.error, "")

    def test_brevo_failure_redacted_and_queued(self):
        self.client.force_login(self.owner)
        failure = urllib.error.HTTPError(
            "https://api.brevo.com/v3/smtp/email", 401, "Unauthorized",
            None, io.BytesIO(
                b'{"message":"bad key brevo-secret-key"}'))
        with mock.patch("core.emails.urllib.request.urlopen",
                        side_effect=failure), \
                self.assertLogs("core.emails", level="WARNING") as logs:
            self.client.post(
                reverse("customer_detail", args=[self.customer.pk]),
                {"kind": "payment", "amount": "60"})
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.status, EmailSummary.Status.FAILED)
        self.assertIn("Brevo API HTTP 401", summary.error)
        self.assertIn("verified", summary.error)
        self.assertNotIn("brevo-secret-key", summary.error)
        self.assertFalse(any("brevo-secret-key" in line
                             for line in logs.output))
        # Dashboard auto-retries (still failing here, mocked) and
        # shows the waiting mail quietly — no manual send button.
        failure2 = urllib.error.HTTPError(
            "https://api.brevo.com/v3/smtp/email", 401, "Unauthorized",
            None, io.BytesIO(b'{"message":"bad key"}'))
        with mock.patch("core.emails.urllib.request.urlopen",
                        side_effect=failure2):
            dashboard = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, "Send pending emails now")
        self.assertContains(dashboard, "No need to send separately")
        self.assertContains(dashboard, "Last error")
        self.assertNotContains(dashboard, "brevo-secret-key")
        summary.refresh_from_db()
        self.assertEqual(summary.status, EmailSummary.Status.FAILED)


class AccountCreationTests(ShopPulseBase):
    def test_customer_id_requires_gmail_customer_sets_own_password(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("customers"), {
            "name": "No Gmail", "mobile": "01855555555"})
        self.assertFalse(User.objects.filter(
            mobile="01855555555").exists())
        self.client.post(reverse("customers"), {
            "name": "Rahim", "mobile": "01855555555",
            "email": "rahim@gmail.com"})
        created = User.objects.get(mobile="01855555555")
        self.assertFalse(created.password_set)
        self.client.logout()
        response = self.client.post(reverse("set_password"), {
            "mobile": "01855555555", "password": "1234567",
            "confirm": "1234567"})
        self.assertContains(response, "at least 8")
        response = self.client.post(reverse("set_password"), {
            "mobile": "01855555555", "password": "rahim2026",
            "confirm": "rahim2026"})
        self.assertRedirects(response, reverse("my_account"),
                             fetch_redirect_response=False)
        created.refresh_from_db()
        self.assertTrue(created.password_set)
        self.assertTrue(created.check_password("rahim2026"))

    def test_one_number_one_account_across_shops(self):
        self.client.force_login(self.other_owner)
        self.client.post(reverse("customers"), {
            "name": "Copy", "mobile": "01811111111",
            "email": "copy@gmail.com"})
        self.assertEqual(User.objects.filter(
            mobile="01811111111").count(), 1)

    def test_shop_registration_requires_gmail(self):
        response = self.client.post(reverse("register_shop"), {
            "shop_name": "New Shop", "owner_name": "New Owner",
            "mobile": "01711111111", "password": "password1",
            "confirm": "password1"})
        self.assertContains(response, "Gmail is required")
        self.assertFalse(User.objects.filter(
            mobile="01711111111").exists())
        response = self.client.post(reverse("register_shop"), {
            "shop_name": "New Shop", "owner_name": "New Owner",
            "mobile": "01711111111", "email": "newshop@gmail.com",
            "password": "password1", "confirm": "password1"})
        self.assertRedirects(response, reverse("dashboard"),
                             fetch_redirect_response=False)
        owner = User.objects.get(mobile="01711111111")
        self.assertEqual(owner.shop.email, "newshop@gmail.com")

    def test_staff_requires_gmail(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("add_staff"), {
            "name": "Staff", "mobile": "01722222222",
            "password": "password1"})
        self.assertFalse(User.objects.filter(
            mobile="01722222222").exists())
        self.client.post(reverse("add_staff"), {
            "name": "Staff", "mobile": "01722222222",
            "email": "staff@gmail.com", "password": "password1"})
        self.assertTrue(User.objects.filter(
            mobile="01722222222").exists())


class AlarmTests(ShopPulseBase):
    def _dashboard(self):
        self.client.force_login(self.owner)
        return self.client.get(reverse("dashboard"))

    def test_alarm_over_30_days_and_over_1000_shopkeeper_only(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45)
        response = self._dashboard()
        self.assertContains(response, "Alarm")
        self.assertContains(response, "Abdul Karim")
        self.assertContains(response, "1500")
        self.client.force_login(self.customer)
        mine = self.client.get(reverse("my_account"))
        self.assertNotContains(mine, "Alarm")

    def test_no_alarm_at_exactly_1000(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1000",
                    days_ago=45)
        self.assertNotContains(self._dashboard(), "Alarm — due over")
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    days_ago=0)
        self.assertContains(self._dashboard(), "Alarm — due over")

    def test_no_alarm_when_old_portion_paid(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45)
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "1500",
                    days_ago=1)
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=1)
        self.assertNotContains(self._dashboard(), "Alarm — due over")


class DashboardOrderTests(ShopPulseBase):
    def test_search_top_then_total_due_then_all_customers(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        self.client.force_login(self.owner)
        content = self.client.get(
            reverse("dashboard")).content.decode()
        self.assertLess(content.index("Search customer by mobile"),
                        content.index("Total baki due till today"))
        self.assertLess(content.index("Total baki due till today"),
                        content.index("All customers"))
        found = self.client.get(reverse("dashboard"),
                                {"q": "01811111111"})
        self.assertContains(found, "Abdul Karim")
        self.assertContains(found, "Open account")


class IsolationTests(ShopPulseBase):
    def test_owner_cannot_see_other_shop_customer(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("customer_detail", args=[self.other_customer.pk]))
        self.assertEqual(response.status_code, 404)

    def test_customer_sees_only_own_data(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1000")
        self._entry(self.other_customer, LedgerEntry.Kind.BAKI, "7777",
                    shop=self.other_shop)
        self.client.force_login(self.customer)
        response = self.client.get(reverse("my_account"))
        self.assertContains(response, "1000")
        self.assertNotContains(response, "7777")
        self.assertRedirects(self.client.get(reverse("dashboard")),
                             reverse("my_account"))
        self.assertRedirects(self.client.get(reverse("customers")),
                             reverse("my_account"))

    def test_customer_login_with_mobile_and_password(self):
        response = self.client.post(reverse("login"), {
            "mobile": "01811111111", "password": "pin12345"})
        self.assertRedirects(response, reverse("home"),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.session["_auth_user_id"],
                         str(self.customer.pk))

    def test_wrong_password_rejected(self):
        response = self.client.post(reverse("login"), {
            "mobile": "01811111111", "password": "wrong"})
        self.assertContains(response, "wrong")


class SyncTests(ShopPulseBase):
    def test_offline_entry_sync_and_dedupe(self):
        self.client.force_login(self.owner)
        entry_uuid = str(uuid.uuid4())
        payload = {"entries": [{
            "client_uuid": entry_uuid,
            "customer_id": self.customer.pk, "kind": "baki",
            "items": [{"item": "Rice", "amount": "300"},
                      {"item": "Oil", "amount": "200"}]}]}
        first = self._sync(payload).json()
        self.assertEqual(first["accepted"], [entry_uuid])
        second = self._sync(payload).json()
        self.assertEqual(second["duplicates"], [entry_uuid])
        self.assertEqual(LedgerEntry.objects.count(), 1)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("500"))
        self.assertEqual(EmailSummary.objects.count(), 1)

    def test_offline_customer_requires_gmail_then_entry_sync(self):
        self.client.force_login(self.owner)
        cust_uuid, entry_uuid = str(uuid.uuid4()), str(uuid.uuid4())
        payload = {
            "customers": [{"client_uuid": cust_uuid,
                           "name": "Offline Cust",
                           "mobile": "01866666666"}],
            "entries": [{"client_uuid": entry_uuid,
                         "customer_client_uuid": cust_uuid,
                         "kind": "baki", "amount": "250",
                         "item": "Oil"}],
        }
        data = self._sync(payload).json()
        self.assertIn(cust_uuid, data["rejected"])
        payload["customers"][0]["email"] = "offline@gmail.com"
        data = self._sync(payload).json()
        self.assertIn(cust_uuid, data["accepted"])
        self.assertIn(entry_uuid, data["accepted"])
        customer = User.objects.get(mobile="01866666666")
        self.assertEqual(customer.ledger_totals()["due"],
                         Decimal("250"))
        self.assertFalse(customer.password_set)
        again = self._sync(payload).json()
        self.assertEqual(again["accepted"], [])
        self.assertEqual(User.objects.filter(
            mobile="01866666666").count(), 1)
        self.assertEqual(LedgerEntry.objects.count(), 1)

    def test_sync_rejects_other_shop_customer(self):
        self.client.force_login(self.owner)
        data = self._sync({"entries": [{
            "client_uuid": str(uuid.uuid4()),
            "customer_id": self.other_customer.pk, "kind": "baki",
            "amount": "100"}]}).json()
        self.assertEqual(len(data["rejected"]), 1)
        self.assertEqual(LedgerEntry.objects.count(), 0)

    def test_customer_cannot_sync(self):
        self.client.force_login(self.customer)
        self.assertEqual(self._sync({"entries": []}).status_code, 403)


class LiveAndPwaTests(ShopPulseBase):
    def test_live_stats_customer(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1000")
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "400")
        self.client.force_login(self.customer)
        data = self.client.get(reverse("live_stats")).json()
        self.assertEqual(data["due"], "600.00")
        self.assertEqual(data["entry_count"], 2)

    def test_snapshot_customer_own_only_no_alarm(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45)
        self.client.force_login(self.customer)
        data = self.client.get(reverse("snapshot")).json()
        self.assertEqual(data["me"]["due"], "1500.00")
        self.assertNotIn("alarm", json.dumps(data))

    def test_snapshot_shop_side_has_alarm(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45)
        self.client.force_login(self.owner)
        data = self.client.get(reverse("snapshot")).json()
        row = [c for c in data["customers"]
               if c["mobile"] == "01811111111"][0]
        self.assertTrue(row["alarm"])

    def test_manifest_installable_and_service_worker(self):
        manifest = self.client.get(reverse("manifest"))
        self.assertEqual(manifest.status_code, 200)
        data = manifest.json()
        self.assertEqual(data["short_name"], "ShopPulse")
        self.assertEqual(data["display"], "standalone")
        self.assertTrue(data["icons"])
        sw = self.client.get(reverse("service_worker"))
        self.assertContains(sw, "shoppulse-v2")

    def test_logout_get_works(self):
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get(reverse("logout")),
                             reverse("login"))


class AntiFraudViewOnlyTests(ShopPulseBase):
    def _write_baki(self, amount="500", item="Rice 5kg"):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "baki", "item_name": [item],
             "item_amount": [amount]})
        return LedgerEntry.objects.order_by("-id").first()

    def test_no_accept_entry_final_immediately(self):
        entry = self._write_baki()
        self.assertEqual(entry.status, LedgerEntry.Status.ACCEPTED)
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("500"))
        self.assertEqual(totals["not_accepted_count"], 0)
        # Customer view-only: due + history + shopkeeper identity,
        # no Accept/Dispute/action buttons at all.
        self.client.force_login(self.customer)
        response = self.client.get(reverse("my_account"))
        self.assertContains(response, "rahimshop@gmail.com")
        self.assertContains(response, "View only")
        self.assertNotContains(response, "Accept all")
        self.assertNotContains(response, "Dispute / Report")

    def test_customer_no_power_dispute_does_nothing(self):
        entry = self._write_baki()
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_dispute", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual(entry.status, LedgerEntry.Status.ACCEPTED)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("500"))
        self.assertTrue(LedgerEntry.objects.filter(pk=entry.pk).exists())

    def test_other_customer_cannot_dispute(self):
        entry = self._write_baki()
        self.client.force_login(self.other_customer)
        self.client.post(reverse("entry_dispute", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual(entry.status, LedgerEntry.Status.ACCEPTED)

    def test_dashboard_no_accept_reminder_history_front(self):
        self._write_baki()
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, "Reminder list")
        self.assertContains(response, "History search")
        self.assertContains(response, "Abdul Karim")

    def test_proof_email_content_shop_gmail_items_time(self):
        self._write_baki()
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.from_email, "rahimshop@gmail.com")
        self.assertEqual(summary.to_email, "karim@gmail.com")
        for text in ["Rahim General Store", "rahimshop@gmail.com",
                     "Rice 5kg", "500", "No action needed", "never be changed",
                     "proof", "Date/time:"]:
            self.assertIn(text, summary.body)
        self.assertNotIn("Accept", summary.subject)


class ReturnTests(ShopPulseBase):
    """Goods returned: crossed out in history, due reduces
    immediately, proof email, partial allowed."""

    def _return(self, original, amount=None):
        self.client.force_login(self.owner)
        data = {"kind": "return", "returned_from": original.pk}
        if amount is not None:
            data["amount"] = amount
        return self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            data, follow=True)

    def test_full_return_crosses_out_and_due_reduces_immediately(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "500", item="Oil 2L")
        response = self._return(original)
        self.assertContains(response, "Return ৳500")
        ret = LedgerEntry.objects.get(kind=LedgerEntry.Kind.RETURN)
        self.assertEqual(ret.returned_from, original)
        self.assertEqual(ret.status, LedgerEntry.Status.ACCEPTED)
        self.assertTrue(original.is_returned)
        self.assertContains(response, "Returned")
        self.assertContains(response, "returned")
        # Due 0 immediately, no Accept.
        self.client.force_login(self.customer)
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("0"))
        self.assertEqual(totals["total_returned"], Decimal("500"))
        # Customer history shows crossed item + badge, never deleted.
        page = self.client.get(reverse("my_account"))
        self.assertContains(page, "Returned")
        self.assertContains(page, "Oil 2L")
        self.assertTrue(LedgerEntry.objects.filter(pk=original.pk).exists())

    def test_partial_return_math(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "1000", item="Rice 10kg, Oil 2L")
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "400")
        self._return(original, "200")
        totals = self.customer.ledger_totals()
        # 1000 - 400 paid - 200 returned = 400
        self.assertEqual(totals["due"], Decimal("400"))
        self.assertTrue(original.is_partly_returned)
        self.assertEqual(original.returnable_amount, Decimal("800"))

    def test_return_more_than_item_blocked(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "300", item="Soap")
        self._return(original, "301")
        self.assertFalse(LedgerEntry.objects.filter(
            kind=LedgerEntry.Kind.RETURN).exists())
        self._return(original, "300")
        self._return(original, "1")  # nothing returnable left
        self.assertEqual(LedgerEntry.objects.filter(
            kind=LedgerEntry.Kind.RETURN).count(), 1)

    def test_return_proof_email_customer_view_only(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "500", item="Oil 2L")
        self._return(original, "500")
        ret = LedgerEntry.objects.get(kind=LedgerEntry.Kind.RETURN)
        summary = EmailSummary.objects.get(entry=ret)
        self.assertIn("Rahim General Store", summary.body)
        self.assertIn("rahimshop@gmail.com", summary.body)
        self.assertIn("goods return recorded", summary.subject)
        self.assertIn("Returned against baki", summary.body)
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_dispute", args=[ret.pk]))
        ret.refresh_from_db()
        self.assertEqual(ret.status, LedgerEntry.Status.ACCEPTED)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("0"))
        self.assertTrue(original.is_returned)

    def test_offline_return_sync_dedupe(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "500", item="Oil 2L")
        self.client.force_login(self.owner)
        payload = {"entries": [{
            "client_uuid": str(uuid.uuid4()),
            "customer_id": self.customer.pk, "kind": "return",
            "amount": "200", "returned_from_id": original.pk}]}
        first = self._sync(payload)
        second = self._sync(payload)
        self.assertEqual(len(first.json()["accepted"]), 1)
        self.assertEqual(len(second.json()["duplicates"]), 1)
        self.assertEqual(LedgerEntry.objects.filter(
            kind=LedgerEntry.Kind.RETURN).count(), 1)
        ret = LedgerEntry.objects.get(kind=LedgerEntry.Kind.RETURN)
        self.assertEqual(ret.returned_from, original)
        self.assertEqual(ret.status, LedgerEntry.Status.ACCEPTED)
        self.assertTrue(EmailSummary.objects.filter(entry=ret).exists())


NO_AI_KEYS = dict(GEMINI_API_KEY="", GROQ_API_KEY="",
                  OPENROUTER_API_KEY="", MISTRAL_API_KEY="")


@override_settings(**NO_AI_KEYS)
class AIBotFallbackTests(ShopPulseBase):
    """No AI key: bot answers separate lists from live shop data."""

    def setUp(self):
        super().setUp()
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1000",
                    item="ChalBosta")
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "400")
        # due 600; alarm customer: 1500, 45 days old
        self.alarm_cust = self._user("01822222222", "Alarm Rahim",
                                     User.Role.CUSTOMER, self.shop,
                                     "alarm@gmail.com")
        self._entry(self.alarm_cust, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45, item="Oil")
        # disputed entry
        LedgerEntry.objects.create(
            shop=self.shop, customer=self.customer,
            kind=LedgerEntry.Kind.BAKI, amount=Decimal("300"),
            item="Tea", status=LedgerEntry.Status.DISPUTED)
        # other shop must never leak into answers
        self._entry(self.other_customer, LedgerEntry.Kind.BAKI, "9999")
        self.client.force_login(self.owner)

    def _ask(self, question):
        response = self.client.post(reverse("ai_bot"),
                                    {"question": question},
                                    follow=True)
        self.assertEqual(response.status_code, 200)
        return response

    def test_who_owes_banglish_list_isolation(self):
        response = self._ask("kara baki ache list dao")
        self.assertContains(response, "যাদের বাকি আছে")
        self.assertContains(response, "Abdul Karim")
        self.assertContains(response, "৳600")
        self.assertContains(response, "Alarm Rahim")
        self.assertNotContains(response, "Other Cust")
        self.assertNotContains(response, "9,999")

    def test_alarm_list_bangla(self):
        response = self._ask("alarm list দাও")
        self.assertContains(response, "Alarm Rahim")
        self.assertContains(response, "৳1,500")
        self.assertNotContains(response, "Abdul Karim (01811111111): ৳600")

    def test_disputed_list(self):
        response = self._ask("disputed list")
        self.assertContains(response, "Tea")

    def test_today_collection_english(self):
        response = self._ask("What is today's collection?")
        self.assertContains(response, "Collection")
        self.assertContains(response, "৳400")

    def test_customer_lookup_by_mobile_and_name(self):
        response = self._ask("01811111111 er baki koto?")
        self.assertContains(response, "Abdul Karim")
        self.assertContains(response, "৳600")
        response = self._ask("Alarm Rahim er hisab dao")
        self.assertContains(response, "৳1,500")

    def test_chat_ui_input_clears_sticky(self):
        response = self.client.get(reverse("ai_bot"))
        self.assertContains(response, "chat-inputbar")
        self.assertContains(response, 'name="question"')
        self.assertContains(response, 'value=""')
        self.assertContains(response, "Who owes?")
        response = self._ask("kara baki ache")
        # question bubble shown, input empty again for next question
        self.assertContains(response, "kara baki ache")
        self.assertContains(response, 'value=""')

    def test_customer_cannot_use_ai_bot_staff_can(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse("ai_bot"))
        self.assertRedirects(response, reverse("my_account"))
        staff = self._user("01700000002", "Staff", User.Role.STAFF,
                           self.shop, "staff@gmail.com")
        self.client.force_login(staff)
        self.assertEqual(self.client.get(
            reverse("ai_bot")).status_code, 200)


class AIBotProviderTests(ShopPulseBase):
    def setUp(self):
        super().setUp()
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        self._entry(self.other_customer, LedgerEntry.Kind.BAKI, "9999")
        self.client.force_login(self.owner)

    def _fake(self, payload):
        response = mock.MagicMock()
        response.read.return_value = json.dumps(payload).encode()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        return response

    @override_settings(GEMINI_API_KEY="gemini-test-key",
                       GROQ_API_KEY="", OPENROUTER_API_KEY="",
                       MISTRAL_API_KEY="")
    def test_gemini_answer_with_live_data_context(self):
        payload = {"candidates": [{"content": {"parts": [
            {"text": "Abdul Karim owes ৳600."}]}}]}
        with mock.patch("core.ai.urllib.request.urlopen",
                        return_value=self._fake(payload)) as urlopen:
            response = self.client.post(
                reverse("ai_bot"),
                {"question": "who owes baki?"}, follow=True)
        self.assertContains(response, "Abdul Karim owes ৳600.")
        request = urlopen.call_args[0][0]
        self.assertIn("generativelanguage.googleapis.com",
                      request.full_url)
        self.assertEqual(request.headers.get("X-goog-api-key"),
                         "gemini-test-key")
        sent = json.loads(request.data.decode())
        prompt = sent["contents"][-1]["parts"][-1]["text"]
        self.assertIn("Abdul Karim", prompt)
        self.assertIn("CUSTOMERS WHO OWE", prompt)
        self.assertNotIn("Other Cust", prompt)
        self.assertIn("Never invent",
                      sent["systemInstruction"]["parts"][0]["text"])

    @override_settings(GEMINI_API_KEY="gemini-test-key",
                       GROQ_API_KEY="groq-test-key",
                       OPENROUTER_API_KEY="", MISTRAL_API_KEY="")
    def test_gemini_failure_falls_back_to_groq(self):
        def http_error():
            return urllib.error.HTTPError(
                "https://generativelanguage.googleapis.com", 500,
                "Server Error", None, io.BytesIO(b'{"error":'
                                                  b'{"message":"down"}}'))
        groq_payload = {"choices": [{"message": {
            "content": "Groq answer: due ৳600."}}]}
        with mock.patch("core.ai.urllib.request.urlopen",
                        side_effect=[http_error(), http_error(),
                                     http_error(),
                                     self._fake(groq_payload)]):
            response = self.client.post(
                reverse("ai_bot"),
                {"question": "who owes baki?"}, follow=True)
        self.assertContains(response, "Groq answer: due ৳600.")
        self.assertNotContains(response, "gemini-test-key")
        self.assertNotContains(response, "groq-test-key")


class AutomationTests(ShopPulseBase):
    def _pending_summary(self):
        return EmailSummary.objects.create(
            shop=self.shop, customer=self.customer,
            from_email="rahimshop@gmail.com",
            to_email="karim@gmail.com", subject="proof",
            body="body", total_baki=Decimal("100"),
            total_paid=Decimal("0"), due=Decimal("100"),
            status=EmailSummary.Status.FAILED, error="old error")

    def test_dashboard_quiet_pending_no_manual_button(self):
        self._pending_summary()
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, "Send pending emails now")
        self.assertContains(response, "No need to send separately")
        self.assertContains(response, "Last error")

    @override_settings(
        BREVO_API_KEY="",
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_HOST="smtp.gmail.com",
        EMAIL_HOST_USER="rahimshop@gmail.com",
        EMAIL_HOST_PASSWORD="app-password",
        DEFAULT_FROM_EMAIL="rahimshop@gmail.com")
    def test_dashboard_load_auto_retries_waiting_email(self):
        summary = self._pending_summary()
        self.client.force_login(self.owner)
        self.client.get(reverse("dashboard"))
        summary.refresh_from_db()
        self.assertEqual(summary.status, EmailSummary.Status.SENT)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        BREVO_API_KEY="",
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_HOST="smtp.gmail.com",
        EMAIL_HOST_USER="rahimshop@gmail.com",
        EMAIL_HOST_PASSWORD="app-password",
        DEFAULT_FROM_EMAIL="rahimshop@gmail.com")
    def test_write_auto_retries_old_waiting_email(self):
        summary = self._pending_summary()
        self.client.force_login(self.owner)
        self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "payment", "amount": "60"})
        summary.refresh_from_db()
        self.assertEqual(summary.status, EmailSummary.Status.SENT)
        self.assertEqual(len(mail.outbox), 2)  # old + new proof mail

    def test_dashboard_new_day_daily_summary_once_shop_scoped(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500")
        self._entry(self.other_customer, LedgerEntry.Kind.BAKI, "700")
        self.client.force_login(self.owner)
        self.client.get(reverse("dashboard"))
        daily = EmailSummary.objects.filter(
            subject__startswith="Daily summary")
        self.assertEqual(daily.count(), 1)
        self.assertEqual(daily.first().customer, self.customer)
        self.client.get(reverse("dashboard"))  # same day: no repeat
        self.assertEqual(EmailSummary.objects.filter(
            subject__startswith="Daily summary").count(), 1)

    def test_overdue_alarm_highlighting_no_reminder(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    days_ago=40)  # overdue, not alarm (<=1000)
        alarm_cust = self._user("01822222222", "Alarm Rahim",
                                User.Role.CUSTOMER, self.shop,
                                "alarm@gmail.com")
        self._entry(alarm_cust, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, "Reminder list")
        self.assertContains(response, "row-alarm")
        self.assertContains(response, "row-overdue")
        self.assertContains(response, "Overdue 40d")
        self.assertContains(response, "data-quick-search")
        self.assertContains(response, "data-search-row")

    def test_one_tap_paid_full_and_customers_totals(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        self.client.force_login(self.owner)
        response = self.client.get(reverse("customers"))
        self.assertContains(response, "Total due (listed customers)")
        self.assertContains(response, "Paid full")
        self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "payment", "amount": "600"})
        entry = LedgerEntry.objects.order_by("-id").first()
        self.assertEqual(entry.kind, LedgerEntry.Kind.PAYMENT)
        self.assertEqual(entry.amount, Decimal("600"))
        # Paid full instantly: due 0, no Accept, button gone.
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("0"))
        detail = self.client.get(
            reverse("customer_detail", args=[self.customer.pk]))
        self.assertNotContains(detail, "Paid full ৳600 — one tap")
        self.assertContains(detail, "📜 History")

    def test_customer_reminder_card_no_accept(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        self.client.force_login(self.customer)
        response = self.client.get(reverse("my_account"))
        self.assertContains(response, "🔔 Reminder")
        self.assertContains(response, "My History")
        self.assertNotContains(response, "Accept all")
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("600"))

    def test_ai_ajax_post_returns_answer_json(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("ai_bot"),
            {"question": "Who owes baki? Give me the list"},
            HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("600", data["answer"])
        self.assertEqual(data["question"],
                         "Who owes baki? Give me the list")
        # Plain form fallback still works (full-page POST).
        response = self.client.post(
            reverse("ai_bot"), {"question": "Alarm list dao"})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(reverse("ai_bot"))
        self.assertContains(page, "Alarm list dao")

    def test_ai_ajax_empty_question_error_json(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("ai_bot"), {"question": ""},
            HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 400)
        self.assertIn("empty", response.json()["error"])

    def test_ai_page_js_captures_question_and_sw_bypasses_ai(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("ai_bot"))
        # Question captured before clearing; error bubble + timeout.
        self.assertContains(page, "body.set('question', text)")
        self.assertContains(page, "bubble error")
        self.assertContains(page, "AbortController")
        self.assertContains(page, "plainFallback")
        sw = self.client.get(reverse("service_worker"))
        self.assertContains(sw, "startsWith('/ai/')")
        self.assertContains(sw, "shoppulse-v2")


class SessionPersistenceTests(TestCase):
    def test_long_rolling_session_no_auto_logout(self):
        from django.conf import settings
        self.assertEqual(settings.SESSION_COOKIE_AGE, 60*60*24*90)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertFalse(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)


@override_settings(**NO_AI_KEYS)
class EasyHisabTests(ShopPulseBase):
    """Delete=archive, History search, AI writes hisab."""

    def _ask(self, question):
        return self.client.post(reverse("ai_bot"),
                                {"question": question}, follow=True)

    def test_delete_customer_archives_audit_kept_isolation(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    item="ChalBosta")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("customer_delete",
                                       args=[self.customer.pk]))
        self.assertContains(page, "Delete customer?")
        self.assertContains(page, "never erased")
        # No confirm -> not deleted.
        self.client.post(reverse("customer_delete",
                                 args=[self.customer.pk]), {})
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_archived)
        # Confirm -> off active list, audit + history kept.
        self.client.post(reverse("customer_delete",
                                 args=[self.customer.pk]),
                         {"confirm": "yes"})
        # Multi-shop: delete archives THIS shop's membership; the
        # account itself stays (other shops untouched), audit kept.
        self.assertTrue(ShopMembership.objects.filter(
            customer=self.customer, shop=self.shop,
            is_archived=True).exists())
        self.assertTrue(LedgerEntry.objects.filter(
            customer=self.customer).exists())
        self.client.get(reverse("customers"))  # consume flash msg
        listing = self.client.get(reverse("customers"))
        self.assertNotContains(listing, "Abdul Karim")
        self.assertEqual(self.client.get(reverse(
            "customer_detail", args=[self.customer.pk])).status_code,
            404)
        # Other shop cannot delete this shop's customer.
        cust2 = self._user("01833333333", "Second",
                           User.Role.CUSTOMER, self.shop, "s@gmail.com")
        self.client.force_login(self.other_owner)
        self.assertEqual(self.client.post(reverse(
            "customer_delete", args=[cust2.pk]),
            {"confirm": "yes"}).status_code, 404)
        cust2.refresh_from_db()
        self.assertFalse(cust2.is_archived)

    def test_history_search_name_number_and_customer_own(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    item="Rice 5kg", days_ago=2)
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "200")
        self.client.force_login(self.owner)
        for query in ("Abdul", "01811111111"):
            page = self.client.get(reverse("history"), {"q": query})
            self.assertContains(page, "Abdul Karim")
            self.assertContains(page, "Rice 5kg")
            self.assertContains(page, "Full history")
        page = self.client.get(reverse("history"))
        self.assertContains(page, "Search customer")
        # Customer: one history, everything, shopkeeper identity.
        self.client.force_login(self.customer)
        page = self.client.get(reverse("history"))
        self.assertContains(page, "Rice 5kg")
        self.assertContains(page, "rahimshop@gmail.com")
        self.assertNotContains(page, "Dispute / Report")
        self.assertNotContains(page, "Search customer")

    def test_ai_writes_baki_items_total_email_due(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "100")
        self.client.force_login(self.owner)
        response = self._ask(
            "Abdul Karim chal 2kg 100 taka, dal 1kg 80 taka nise")
        self.assertContains(response, "বাকি লিখে দিলাম")
        entry = LedgerEntry.objects.order_by("-id").first()
        self.assertEqual(entry.kind, LedgerEntry.Kind.BAKI)
        self.assertEqual(entry.amount, Decimal("180"))
        self.assertIn("chal 2kg", entry.item)
        self.assertIn("dal 1kg", entry.item)
        self.assertEqual(entry.status, LedgerEntry.Status.ACCEPTED)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("280"))
        summary = EmailSummary.objects.filter(entry=entry).get()
        self.assertEqual(summary.to_email, "karim@gmail.com")
        self.assertIn("chal 2kg", summary.body)

    def test_ai_writes_payment_and_return(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "500", item="Oil 2L")
        self.client.force_login(self.owner)
        response = self._ask("Abdul Karim 200 taka shod dise")
        self.assertContains(response, "শোধ লিখে দিলাম")
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("300"))
        response = self._ask("Abdul Karim oil ferot dise 100 taka")
        self.assertContains(response, "ফেরত")
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("200"))
        ret = LedgerEntry.objects.get(kind=LedgerEntry.Kind.RETURN)
        self.assertEqual(ret.returned_from, original)
        self.assertEqual(EmailSummary.objects.filter(
            customer=self.customer).count(), 2)

    def test_ai_ambiguous_or_missing_asks_never_guesses(self):
        self._user("01844444444", "Abdul Rahman", User.Role.CUSTOMER,
                   self.shop, "rahman@gmail.com")
        self.client.force_login(self.owner)
        before = LedgerEntry.objects.count()
        response = self._ask("Abdul 500 taka shod dise")
        self.assertContains(response, "mobile number")
        response = self._ask("Abdul Karim shod dise")
        self.assertContains(response, "কত টাকা")
        response = self._ask("Unknown Person 500 taka shod dise")
        self.assertContains(response, "কোন customer")
        self.assertEqual(LedgerEntry.objects.count(), before)

    def test_ai_question_still_answers_not_writes(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        self.client.force_login(self.owner)
        before = LedgerEntry.objects.count()
        response = self._ask("Abdul Karim er baki koto?")
        self.assertContains(response, "৳600")
        self.assertEqual(LedgerEntry.objects.count(), before)


@override_settings(GEMINI_API_KEY="test-key", GROQ_API_KEY="",
                   OPENROUTER_API_KEY="", MISTRAL_API_KEY="")
class AIWriteGeminiParseTests(ShopPulseBase):
    def test_gemini_strict_json_parse_writes(self):
        self.client.force_login(self.owner)
        payload = {"candidates": [{"content": {"parts": [{"text":
            '{"action":"baki","customer_mobile":"01811111111",'
            '"customer_name":"Abdul Karim","items":['
            '{"item":"chal 2kg","amount":100},'
            '{"item":"dal 1kg","amount":80}],"amount":180}'}]},
            "finishReason": "STOP"}]}

        class Resp:
            def read(self):
                return json.dumps(payload).encode()
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        with mock.patch("core.ai.urllib.request.urlopen",
                        return_value=Resp()):
            response = self.client.post(
                reverse("ai_bot"),
                {"question": "Karim ajke chal dal nise, hisab likho"},
                follow=True)
        self.assertContains(response, "180")
        entry = LedgerEntry.objects.order_by("-id").first()
        self.assertEqual(entry.amount, Decimal("180"))
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("180"))


class ReferralJoinTests(ShopPulseBase):
    """Referral ID join: customer requests, shopkeeper Accepts."""

    def _join(self, code=None, mobile="01911111111", name="New Cust",
              email="newcust@gmail.com"):
        return self.client.post(reverse("join_shop"), {
            "referral_code": code or self.shop.referral_code,
            "name": name, "mobile": mobile, "email": email})

    def test_every_shop_gets_own_referral_code(self):
        # Short 3-digit referral IDs, easy to remember.
        self.assertRegex(self.shop.referral_code, r"^\d{3}$")
        self.assertRegex(self.other_shop.referral_code, r"^\d{3}$")
        self.assertNotEqual(self.shop.referral_code,
                            self.other_shop.referral_code)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, self.shop.referral_code)
        self.assertContains(response, "/join/?code=")

    def test_join_request_waits_for_accept_then_customer_sets_password(self):
        response = self._join()
        self.assertContains(response, "must")
        self.assertContains(response, "Accept")
        join_request = JoinRequest.objects.get(mobile="01911111111")
        self.assertEqual(join_request.shop, self.shop)
        self.assertEqual(join_request.status, JoinRequest.Status.PENDING)
        # No account yet: cannot log in / set password before Accept.
        self.assertFalse(User.objects.filter(
            mobile="01911111111").exists())
        # Shopkeeper sees it on the dashboard and Accepts.
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Join requests waiting")
        self.assertContains(response, "New Cust")
        self.client.post(reverse("join_request_accept",
                                 args=[join_request.pk]))
        join_request.refresh_from_db()
        self.assertEqual(join_request.status,
                         JoinRequest.Status.APPROVED)
        customer = User.objects.get(mobile="01911111111")
        self.assertEqual(customer.shop, self.shop)
        self.assertEqual(customer.role, User.Role.CUSTOMER)
        self.assertFalse(customer.password_set)
        self.assertEqual(join_request.customer, customer)
        # Customer sets own password, logs in view-only.
        self.client.logout()
        response = self.client.post(reverse("set_password"), {
            "mobile": "01911111111", "password": "mypassword1",
            "confirm": "mypassword1"}, follow=True)
        self.assertContains(response, "Your account is ready")

    def test_wrong_referral_code_rejected(self):
        response = self._join(code="000")
        self.assertContains(response, "referral ID is not correct")
        self.assertEqual(JoinRequest.objects.count(), 0)

    def test_reject_makes_no_account(self):
        self._join()
        join_request = JoinRequest.objects.get(mobile="01911111111")
        self.client.force_login(self.owner)
        self.client.post(reverse("join_request_reject",
                                 args=[join_request.pk]))
        join_request.refresh_from_db()
        self.assertEqual(join_request.status,
                         JoinRequest.Status.REJECTED)
        self.assertFalse(User.objects.filter(
            mobile="01911111111").exists())
        # After Reject they may ask again.
        self.client.logout()
        self._join()
        self.assertEqual(JoinRequest.objects.filter(
            mobile="01911111111",
            status=JoinRequest.Status.PENDING).count(), 1)

    def test_duplicate_mobile_and_double_pending_blocked(self):
        # Already joined this shop: cannot join it again.
        response = self._join(mobile=self.customer.mobile,
                              name="Abdul Karim",
                              email="karim@gmail.com")
        self.assertContains(response, "already joined")
        # Same number cannot hold two pending requests at SAME shop.
        self._join()
        response = self._join()
        self.assertContains(response, "already waiting")
        self.assertEqual(JoinRequest.objects.filter(
            status=JoinRequest.Status.PENDING).count(), 1)

    def test_other_shop_cannot_accept_or_see_request(self):
        self._join()
        join_request = JoinRequest.objects.get(mobile="01911111111")
        self.client.force_login(self.other_owner)
        response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, "New Cust")
        response = self.client.post(
            reverse("join_request_accept", args=[join_request.pk]))
        self.assertEqual(response.status_code, 404)
        join_request.refresh_from_db()
        self.assertEqual(join_request.status, JoinRequest.Status.PENDING)
        self.assertFalse(User.objects.filter(
            mobile="01911111111").exists())

    def test_customer_cannot_accept_own_request(self):
        self._join()
        join_request = JoinRequest.objects.get(mobile="01911111111")
        self.client.force_login(self.customer)
        response = self.client.post(
            reverse("join_request_accept", args=[join_request.pk]))
        self.assertEqual(response.status_code, 302)
        join_request.refresh_from_db()
        self.assertEqual(join_request.status, JoinRequest.Status.PENDING)

    def test_shopkeeper_created_customer_id_still_works(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("customers"), {
            "name": "Direct Cust", "mobile": "01922222222",
            "email": "direct@gmail.com"}, follow=True)
        self.assertContains(response, "Customer ID created")
        self.assertTrue(User.objects.filter(
            mobile="01922222222", shop=self.shop).exists())


class MultiShopCustomerTests(ShopPulseBase):
    """One customer, many shops: join each via referral + Accept,
    switch anytime, each shop's due/history separate."""

    def _join_other_shop_and_accept(self):
        # Existing customer (already at self.shop) joins other shop.
        response = self.client.post(reverse("join_shop"), {
            "referral_code": self.other_shop.referral_code,
            "name": "Abdul Karim", "mobile": self.customer.mobile,
            "email": "karim@gmail.com"})
        self.assertContains(response, "Accept")
        join_request = JoinRequest.objects.get(
            mobile=self.customer.mobile, shop=self.other_shop)
        self.client.force_login(self.other_owner)
        self.client.post(reverse("join_request_accept",
                                 args=[join_request.pk]))
        self.client.logout()
        return join_request

    def test_existing_customer_joins_second_shop_same_account(self):
        self._join_other_shop_and_accept()
        self.assertEqual(User.objects.filter(
            mobile=self.customer.mobile).count(), 1)
        self.assertEqual(
            {sh.pk for sh in self.customer.joined_shops()},
            {self.shop.pk, self.other_shop.pk})

    def test_switch_shops_separate_due_and_history(self):
        self._join_other_shop_and_accept()
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    shop=self.shop, item="ChalBosta")
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "200",
                    shop=self.other_shop, item="Medicine")
        self.assertEqual(
            self.customer.ledger_totals(shop=self.shop)["due"],
            Decimal("500"))
        self.assertEqual(
            self.customer.ledger_totals(shop=self.other_shop)["due"],
            Decimal("200"))
        self.client.force_login(self.customer)
        response = self.client.get(
            reverse("my_account") + f"?shop={self.other_shop.pk}")
        self.assertContains(response, "Karim Pharmacy")
        self.assertContains(response, "Medicine")
        self.assertNotContains(response, "ChalBosta")
        response = self.client.get(
            reverse("my_account") + f"?shop={self.shop.pk}")
        self.assertContains(response, "ChalBosta")
        self.assertNotContains(response, "Medicine")
        # History switches the same way.
        response = self.client.get(
            reverse("history") + f"?shop={self.other_shop.pk}")
        self.assertContains(response, "Medicine")
        self.assertNotContains(response, "ChalBosta")

    def test_shopkeeper_sees_only_own_shop_hisab(self):
        self._join_other_shop_and_accept()
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    shop=self.shop, item="ChalBosta")
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "200",
                    shop=self.other_shop, item="Medicine")
        self.client.force_login(self.other_owner)
        response = self.client.get(reverse("customer_detail",
                                           args=[self.customer.pk]))
        self.assertContains(response, "Medicine")
        self.assertNotContains(response, "ChalBosta")
        self.assertContains(response, "200")

    def test_proof_email_shows_that_shop_only(self):
        self._join_other_shop_and_accept()
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    shop=self.shop, item="ChalBosta")
        self.client.force_login(self.other_owner)
        self.client.post(reverse("customer_detail",
                                 args=[self.customer.pk]), {
            "kind": "baki", "item_name": ["Medicine"],
            "item_amount": ["200"]})
        summary = EmailSummary.objects.order_by("-id").first()
        self.assertEqual(summary.shop, self.other_shop)
        self.assertEqual(summary.due, Decimal("200"))
        self.assertIn("Karim Pharmacy", summary.body)

    def test_delete_from_one_shop_keeps_other_shop(self):
        self._join_other_shop_and_accept()
        self.client.force_login(self.owner)
        self.client.post(reverse("customer_delete",
                                 args=[self.customer.pk]),
                         {"confirm": "yes"})
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_archived)
        self.assertEqual([sh.pk for sh in self.customer.joined_shops()],
                         [self.other_shop.pk])
        response = self.client.get(reverse("customers"))
        self.assertEqual(response.context["rows"], [])
        # Other shop still has the customer.
        self.client.force_login(self.other_owner)
        response = self.client.get(reverse("customers"))
        self.assertContains(response, "Abdul Karim")

    def test_logged_in_customer_joins_another_shop(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse("join_shop"), {
            "referral_code": self.other_shop.referral_code,
            "name": "Abdul Karim", "mobile": self.customer.mobile,
            "email": "karim@gmail.com"})
        self.assertContains(response, "Accept")
        self.assertTrue(JoinRequest.objects.filter(
            mobile=self.customer.mobile, shop=self.other_shop,
            status=JoinRequest.Status.PENDING).exists())


class ShortReferralCodeTests(ShopPulseBase):
    def test_name_must_match_number_on_join(self):
        response = self.client.post(reverse("join_shop"), {
            "referral_code": self.other_shop.referral_code,
            "name": "Wrong Name", "mobile": self.customer.mobile,
            "email": "karim@gmail.com"})
        self.assertContains(response, "Name does not match")
        self.assertEqual(JoinRequest.objects.count(), 0)


class ReferralSwitchBarTests(ShopPulseBase):
    """Search bar beside referral ID bar on the customer page:
    enter referral ID -> that shop's baki khata, no logout.
    Not a member -> join request, shopkeeper Accepts first."""

    def test_bars_shown_on_my_account_and_history(self):
        self.client.force_login(self.customer)
        for name in ("my_account", "history"):
            response = self.client.get(reverse(name))
            self.assertContains(response, "Search your history")
            self.assertContains(response, "Shop referral ID")
            self.assertContains(response, "no logout")

    def test_member_referral_opens_that_shop_khata(self):
        ShopMembership.objects.create(customer=self.customer,
                                      shop=self.other_shop)
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    shop=self.shop, item="ChalBosta")
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "200",
                    shop=self.other_shop, item="Medicine")
        self.client.force_login(self.customer)
        response = self.client.post(reverse("referral_switch"), {
            "referral_code": self.other_shop.referral_code,
            "next": "my_account"}, follow=True)
        self.assertContains(response, "Karim Pharmacy")
        self.assertContains(response, "Medicine")
        self.assertNotContains(response, "ChalBosta")
        # Still logged in — no logout to switch back either.
        response = self.client.post(reverse("referral_switch"), {
            "referral_code": self.shop.referral_code,
            "next": "history"}, follow=True)
        self.assertContains(response, "ChalBosta")
        self.assertNotContains(response, "Medicine")

    def test_non_member_referral_sends_join_request_once(self):
        self.client.force_login(self.customer)
        for _ in range(2):
            response = self.client.post(reverse("referral_switch"), {
                "referral_code": self.other_shop.referral_code,
                "next": "my_account"}, follow=True)
        self.assertContains(response, "Accept")
        self.assertEqual(JoinRequest.objects.filter(
            mobile=self.customer.mobile, shop=self.other_shop,
            status=JoinRequest.Status.PENDING).count(), 1)
        # Not a member yet: that shop's khata does not open.
        self.assertNotIn(self.other_shop.pk,
                         [sh.pk for sh in self.customer.joined_shops()])
        # Shopkeeper Accepts -> same referral ID now opens it.
        join_request = JoinRequest.objects.get(
            mobile=self.customer.mobile, shop=self.other_shop)
        self.client.force_login(self.other_owner)
        self.client.post(reverse("join_request_accept",
                                 args=[join_request.pk]))
        self.client.force_login(self.customer)
        response = self.client.post(reverse("referral_switch"), {
            "referral_code": self.other_shop.referral_code,
            "next": "my_account"}, follow=True)
        self.assertContains(response, "Karim Pharmacy")

    def test_wrong_referral_id_nothing_happens(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse("referral_switch"), {
            "referral_code": "999999", "next": "my_account"},
            follow=True)
        self.assertContains(response, "not correct")
        self.assertEqual(JoinRequest.objects.count(), 0)

    def test_search_bar_filters_own_history(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "100",
                    shop=self.shop, item="Chal 2kg")
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "80",
                    shop=self.shop, item="Dal 1kg")
        self.client.force_login(self.customer)
        response = self.client.get(reverse("my_account") + "?q=chal")
        self.assertContains(response, "Chal 2kg")
        self.assertNotContains(response, "Dal 1kg")


class TwoColumnOfflineBoxTests(ShopPulseBase):
    """Sheikh's offline entry box: one box, two columns — left
    items, right prices, press Total, only numbers summed."""

    def test_parser_sums_only_numbers(self):
        from .views import _parse_two_column
        text, total, error = _parse_two_column(
            "chal 2kg\ndal 1kg\nlobon", "100\n80\n20")
        self.assertEqual(error, "")
        self.assertEqual(total, Decimal("200"))
        self.assertIn("chal 2kg — ৳100", text)
        self.assertIn("dal 1kg — ৳80", text)

    def test_parser_bangla_digits_and_taka(self):
        from .views import _parse_two_column
        text, total, error = _parse_two_column(
            "chal 2kg\ndal 1kg", "১০০\n80 taka")
        self.assertEqual((total, error), (Decimal("180"), ""))

    def test_parser_mismatch_warns_never_guesses(self):
        from .views import _parse_two_column
        text, total, error = _parse_two_column(
            "chal 2kg\ndal 1kg\nlobon", "100\n80")
        self.assertIsNone(total)
        self.assertIn("Lines do not match", error)
        text, total, error = _parse_two_column("chal", "abc")
        self.assertIsNone(total)
        self.assertIn("not a price number", error)

    def test_total_press_saves_baki_and_queues_email(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "50")
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "baki", "items_text": "chal 2kg\ndal 1kg",
             "prices_text": "100\n80"}, follow=True)
        self.assertContains(response, "Total ৳180 written")
        self.assertContains(response, "due now ৳230")
        entry = LedgerEntry.objects.order_by("-id").first()
        self.assertEqual(entry.amount, Decimal("180"))
        self.assertIn("chal 2kg", entry.item)
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertIn("chal 2kg", summary.body)

    def test_mismatch_post_saves_nothing(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "baki", "items_text": "chal\ndal\nlobon",
             "prices_text": "100\n80"}, follow=True)
        self.assertContains(response, "Lines do not match")
        self.assertEqual(LedgerEntry.objects.count(), 0)

    def test_offline_queue_sync_two_column_items_dedupe(self):
        entry_uuid = str(uuid.uuid4())
        payload = {"customers": [], "entries": [{
            "client_uuid": entry_uuid,
            "customer_id": self.customer.pk, "kind": "baki",
            "amount": 180,
            "items": [{"item": "chal 2kg", "amount": 100},
                      {"item": "dal 1kg", "amount": 80}],
            "item": "chal 2kg — ৳100; dal 1kg — ৳80"}]}
        self.client.force_login(self.owner)
        self._sync(payload)
        self._sync(payload)  # re-sync: UUID dedupe, no double count
        entries = LedgerEntry.objects.filter(customer=self.customer)
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.first().amount, Decimal("180"))
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("180"))

    def test_box_in_page_with_offline_js(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("customer_detail", args=[self.customer.pk]))
        self.assertContains(response, "data-two-column")
        self.assertContains(response, 'name="items_text"')
        self.assertContains(response, 'name="prices_text"')
        self.assertContains(response, "parseTwoColumn")
        self.assertContains(response, "works offline")


@override_settings(
    BREVO_API_KEY="",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_HOST="smtp.gmail.com", EMAIL_HOST_USER="rahimshop@gmail.com",
    EMAIL_HOST_PASSWORD="app-password",
    DEFAULT_FROM_EMAIL="rahimshop@gmail.com")
class ForgotPasswordTests(ShopPulseBase):
    """Forgot password: code to their Gmail, 15-min expiry,
    attempts limit, reset, log in. No enumeration leak."""

    def _ask_code(self, identifier):
        return self.client.post(reverse("forgot_password"),
                                {"identifier": identifier})

    def _code_from_mail(self):
        match = re.search(r"Your code is: (\d{6})",
                          mail.outbox[-1].body)
        self.assertIsNotNone(match)
        return match.group(1)

    def _reset(self, identifier, code, password="newpass123",
               confirm=None):
        return self.client.post(reverse("reset_password"), {
            "identifier": identifier, "code": code,
            "password": password,
            "confirm": confirm if confirm is not None else password})

    def test_customer_reset_by_mobile_then_login(self):
        response = self._ask_code(self.customer.mobile)
        self.assertRedirects(
            response,
            f"/reset-password/?identifier={self.customer.mobile}")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["karim@gmail.com"])
        code = self._code_from_mail()
        reset = PasswordResetCode.objects.get(user=self.customer)
        self.assertEqual(reset.email_status,
                         PasswordResetCode.EmailStatus.SENT)
        self.assertNotIn(code, reset.code_hash)  # hash only
        response = self._reset(self.customer.mobile, code)
        self.assertRedirects(response, reverse("login"))
        # Old password dead, new password logs in.
        bad = self.client.post(reverse("login"), {
            "mobile": self.customer.mobile, "password": "pin12345"})
        self.assertContains(bad, "wrong")
        good = self.client.post(reverse("login"), {
            "mobile": self.customer.mobile, "password": "newpass123"})
        self.assertRedirects(good, reverse("home"),
                             fetch_redirect_response=False)
        # Code is one-use only.
        self.client.logout()
        again = self._reset(self.customer.mobile, code,
                            password="another123")
        self.assertContains(again, "wrong or has expired")

    def test_shopkeeper_and_staff_reset_by_gmail(self):
        staff = self._user("01700000002", "Staff", User.Role.STAFF,
                           self.shop, "staff@gmail.com")
        for user in (self.owner, staff):
            mail.outbox.clear()
            self._ask_code(user.email)
            self.assertEqual(mail.outbox[-1].to, [user.email])
            code = self._code_from_mail()
            response = self._reset(user.email, code,
                                   password="freshpass99")
            self.assertRedirects(response, reverse("login"))
            user.refresh_from_db()
            self.assertTrue(user.check_password("freshpass99"))

    def test_unknown_account_same_reply_no_mail_no_leak(self):
        known = self._ask_code(self.customer.mobile)
        known_page = self.client.get(known.url)
        mail.outbox.clear()
        unknown = self._ask_code("01999999999")
        unknown_page = self.client.get(unknown.url)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(PasswordResetCode.objects.filter(
            user=self.customer).count(), 1)
        for page in (known_page, unknown_page):
            self.assertContains(
                page, "If an account with that mobile number")
        # Reset with unknown identifier: same generic error.
        response = self._reset("01999999999", "123456")
        self.assertContains(response, "wrong or has expired")

    def test_expired_code_rejected(self):
        self._ask_code(self.customer.mobile)
        code = self._code_from_mail()
        PasswordResetCode.objects.filter(user=self.customer).update(
            expires_at=timezone.now() - timedelta(minutes=1))
        response = self._reset(self.customer.mobile, code)
        self.assertContains(response, "wrong or has expired")
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password("pin12345"))

    def test_wrong_code_attempts_limit_locks_code(self):
        self._ask_code(self.customer.mobile)
        code = self._code_from_mail()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            response = self._reset(self.customer.mobile, wrong)
            self.assertContains(response, "wrong or has expired")
        # Even the right code is now locked.
        response = self._reset(self.customer.mobile, code)
        self.assertContains(response, "wrong or has expired")
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password("pin12345"))

    def test_new_code_cancels_old_and_rate_limit(self):
        codes = []
        for _ in range(3):
            self._ask_code(self.customer.mobile)
            codes.append(self._code_from_mail())
        self.assertEqual(len(mail.outbox), 3)
        # 4th within the hour: no new code, no mail, same reply.
        response = self._ask_code(self.customer.mobile)
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(PasswordResetCode.objects.filter(
            user=self.customer).count(), 3)
        page = self.client.get(response.url)
        self.assertContains(page, "If an account with that mobile")
        # Old code cancelled, newest still works (if distinct).
        if codes[0] != codes[-1]:
            old = self._reset(self.customer.mobile, codes[0])
            self.assertContains(old, "wrong or has expired")
        ok = self._reset(self.customer.mobile, codes[-1])
        self.assertRedirects(ok, reverse("login"))

    def test_short_or_mismatched_password_rejected_code_kept(self):
        self._ask_code(self.customer.mobile)
        code = self._code_from_mail()
        short = self._reset(self.customer.mobile, code,
                            password="short")
        self.assertContains(short, "at least 8 characters")
        mismatch = self._reset(self.customer.mobile, code,
                               confirm="different123")
        self.assertContains(mismatch, "do not match")
        # Code not burned by password mistakes.
        ok = self._reset(self.customer.mobile, code)
        self.assertRedirects(ok, reverse("login"))

    @override_settings(BREVO_API_KEY="", EMAIL_HOST="",
                       EMAIL_HOST_USER="", EMAIL_HOST_PASSWORD="")
    def test_no_email_config_honest_pending_not_faked(self):
        response = self._ask_code(self.customer.mobile)
        self.assertEqual(len(mail.outbox), 0)
        reset = PasswordResetCode.objects.get(user=self.customer)
        self.assertEqual(reset.email_status,
                         PasswordResetCode.EmailStatus.FAILED)
        self.assertIn("not set up yet", reset.email_error)
        # User still sees only the generic reply (no leak).
        page = self.client.get(response.url)
        self.assertContains(page, "If an account with that mobile")

    def test_login_page_has_forgot_password_link(self):
        response = self.client.get(reverse("login"))
        self.assertContains(response, "Forgot password?")
        self.assertContains(response, reverse("forgot_password"))

import io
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
from .models import EmailSummary, LedgerEntry, Shop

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
        # Pending until customer Accepts: confirmed due still 100,
        # pending -60 (40 left if accepted).
        self.assertContains(response, "Pending customer Accept")
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("100"))
        self.assertEqual(totals["pending_due"], Decimal("-60"))
        for entry in LedgerEntry.objects.filter(
                status=LedgerEntry.Status.PENDING):
            self.client.force_login(self.customer)
            self.client.post(reverse("entry_accept", args=[entry.pk]))
            self.client.force_login(self.owner)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("40"))
        self.client.post(url, {"kind": "payment", "amount": "40"})
        entry = LedgerEntry.objects.order_by("-id").first()
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_accept", args=[entry.pk]))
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
        self.assertContains(response, "Pending customer Accept")
        entry = LedgerEntry.objects.order_by("-id").first()
        self.assertEqual(entry.amount, Decimal("500"))
        self.assertIn("Rice 5kg", entry.item)
        self.assertIn("Oil 1L", entry.item)
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.to_email, "karim@gmail.com")
        # Confirmed due still 100; 500 pending Accept.
        self.assertEqual(summary.due, Decimal("100"))
        self.assertIn("Rahim General Store", summary.body)
        self.assertIn("rahimshop@gmail.com", summary.body)
        self.assertIn("Rice 5kg", summary.body)
        self.assertIn("New total due if pending is accepted: ৳600",
                      summary.body)
        self.assertEqual(summary.status, EmailSummary.Status.PENDING)

    def test_next_day_add_again_accumulates(self):
        self.client.force_login(self.owner)
        url = reverse("customer_detail", args=[self.customer.pk])
        self.client.post(url, {"kind": "baki", "item_name": ["Rice"],
                               "item_amount": ["100"]})
        self.client.post(url, {"kind": "baki", "item_name": ["Oil"],
                               "item_amount": ["50"]})
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("0"))
        self.assertEqual(totals["pending_due"], Decimal("150"))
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
        self.assertEqual(self.customer.ledger_totals()["pending_due"],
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
        self.assertEqual(customer.ledger_totals()["pending_due"],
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


class AntiFraudAcceptDisputeTests(ShopPulseBase):
    def _write_baki(self, amount="500", item="Rice 5kg"):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            {"kind": "baki", "item_name": [item],
             "item_amount": [amount]})
        return LedgerEntry.objects.order_by("-id").first()

    def test_pending_until_accept_then_confirmed(self):
        entry = self._write_baki()
        self.assertEqual(entry.status, LedgerEntry.Status.PENDING)
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("0"))
        self.assertEqual(totals["pending_due"], Decimal("500"))
        self.assertEqual(totals["not_accepted_count"], 1)
        # Customer sees one-tap Accept/Dispute reminder on app open.
        self.client.force_login(self.customer)
        response = self.client.get(reverse("my_account"))
        self.assertContains(response, "Accept or Dispute")
        self.client.post(reverse("entry_accept", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual(entry.status, LedgerEntry.Status.ACCEPTED)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("500"))

    def test_dispute_freezes_both_see_never_deleted(self):
        entry = self._write_baki()
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_dispute", args=[entry.pk]),
                         {"dispute_note": "I did not take this"})
        entry.refresh_from_db()
        self.assertEqual(entry.status, LedgerEntry.Status.DISPUTED)
        totals = self.customer.ledger_totals()
        self.assertEqual(totals["due"], Decimal("0"))
        self.assertEqual(totals["disputed_due"], Decimal("500"))
        self.assertTrue(LedgerEntry.objects.filter(pk=entry.pk).exists())
        # Shopkeeper sees disputed + cannot be accepted after dispute.
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Disputed by customers")
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_accept", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual(entry.status, LedgerEntry.Status.DISPUTED)

    def test_other_customer_cannot_accept(self):
        entry = self._write_baki()
        self.client.force_login(self.other_customer)
        response = self.client.post(
            reverse("entry_accept", args=[entry.pk]))
        self.assertEqual(response.status_code, 404)
        entry.refresh_from_db()
        self.assertEqual(entry.status, LedgerEntry.Status.PENDING)

    def test_dashboard_lists_not_accepted(self):
        self._write_baki()
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Reminder list")
        self.assertContains(response, "Abdul Karim")

    def test_proof_email_content_shop_gmail_items_time(self):
        self._write_baki()
        summary = EmailSummary.objects.get(customer=self.customer)
        self.assertEqual(summary.from_email, "rahimshop@gmail.com")
        self.assertEqual(summary.to_email, "karim@gmail.com")
        for text in ["Rahim General Store", "rahimshop@gmail.com",
                     "Rice 5kg", "500", "PENDING", "Dispute",
                     "proof", "Date/time:"]:
            self.assertIn(text, summary.body)
        self.assertIn("please Accept", summary.subject)


class ReturnTests(ShopPulseBase):
    """Goods returned: crossed out in history, due reduces, same
    Accept/Dispute + proof email flow, partial allowed."""

    def _return(self, original, amount=None):
        self.client.force_login(self.owner)
        data = {"kind": "return", "returned_from": original.pk}
        if amount is not None:
            data["amount"] = amount
        return self.client.post(
            reverse("customer_detail", args=[self.customer.pk]),
            data, follow=True)

    def test_full_return_crosses_out_and_due_reduces_after_accept(self):
        original = self._entry(self.customer, LedgerEntry.Kind.BAKI,
                               "500", item="Oil 2L")
        response = self._return(original)
        self.assertContains(response, "Return ৳500")
        ret = LedgerEntry.objects.get(kind=LedgerEntry.Kind.RETURN)
        self.assertEqual(ret.returned_from, original)
        self.assertEqual(ret.status, LedgerEntry.Status.PENDING)
        # Pending: confirmed due still 500, original already crossed.
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("500"))
        self.assertTrue(original.is_returned)
        self.assertContains(response, "Returned")
        self.assertContains(response, "returned")
        # Customer Accepts -> due 0, total_returned 500.
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_accept", args=[ret.pk]))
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
        ret = LedgerEntry.objects.get(kind=LedgerEntry.Kind.RETURN)
        self.client.force_login(self.customer)
        self.client.post(reverse("entry_accept", args=[ret.pk]))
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

    def test_return_dispute_freezes_and_proof_email(self):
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
        self.assertEqual(ret.status, LedgerEntry.Status.DISPUTED)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("500"))
        self.assertFalse(original.is_returned)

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
        self.assertEqual(ret.status, LedgerEntry.Status.PENDING)
        self.assertTrue(EmailSummary.objects.filter(entry=ret).exists())


NO_AI_KEYS = dict(GEMINI_API_KEY="", GROQ_API_KEY="",
                  OPENROUTER_API_KEY="", MISTRAL_API_KEY="")


@override_settings(**NO_AI_KEYS)
class AIBotFallbackTests(ShopPulseBase):
    """No AI key: bot answers separate lists from live shop data."""

    def setUp(self):
        super().setUp()
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "1000",
                    item="Rice")
        self._entry(self.customer, LedgerEntry.Kind.PAYMENT, "400")
        # due 600; alarm customer: 1500, 45 days old
        self.alarm_cust = self._user("01822222222", "Alarm Rahim",
                                     User.Role.CUSTOMER, self.shop,
                                     "alarm@gmail.com")
        self._entry(self.alarm_cust, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45, item="Oil")
        # pending + disputed entries
        LedgerEntry.objects.create(
            shop=self.shop, customer=self.customer,
            kind=LedgerEntry.Kind.BAKI, amount=Decimal("200"),
            item="Sugar", status=LedgerEntry.Status.PENDING)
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

    def test_pending_and_disputed_lists(self):
        response = self._ask("pending list dao, ke accept koreni")
        self.assertContains(response, "Sugar")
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

    def test_reminder_grouped_overdue_alarm_highlighting(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "500",
                    days_ago=40)  # overdue, not alarm (<=1000)
        alarm_cust = self._user("01822222222", "Alarm Rahim",
                                User.Role.CUSTOMER, self.shop,
                                "alarm@gmail.com")
        self._entry(alarm_cust, LedgerEntry.Kind.BAKI, "1500",
                    days_ago=45)
        LedgerEntry.objects.create(
            shop=self.shop, customer=self.customer,
            kind=LedgerEntry.Kind.BAKI, amount=Decimal("200"),
            item="Sugar", status=LedgerEntry.Status.PENDING,
            created_at=timezone.now() - timedelta(days=5))
        self.client.force_login(self.owner)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Reminder list")
        self.assertContains(response, "row-alarm")
        self.assertContains(response, "row-overdue")
        self.assertContains(response, "Overdue 40d")
        self.assertContains(response, "5 days")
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
        detail = self.client.get(
            reverse("customer_detail", args=[self.customer.pk]))
        self.assertContains(detail, "Paid full ৳600 — one tap")

    def test_customer_reminder_card_and_accept_all(self):
        self._entry(self.customer, LedgerEntry.Kind.BAKI, "600")
        for amount in ("100", "200"):
            LedgerEntry.objects.create(
                shop=self.shop, customer=self.customer,
                kind=LedgerEntry.Kind.BAKI, amount=Decimal(amount),
                status=LedgerEntry.Status.PENDING)
        other_pending = LedgerEntry.objects.create(
            shop=self.other_shop, customer=self.other_customer,
            kind=LedgerEntry.Kind.BAKI, amount=Decimal("50"),
            status=LedgerEntry.Status.PENDING)
        self.client.force_login(self.customer)
        response = self.client.get(reverse("my_account"))
        self.assertContains(response, "🔔 Reminder")
        self.assertContains(response, "Accept all (2) — one tap")
        self.client.post(reverse("entry_accept_all"))
        self.assertEqual(self.customer.ledger_entries.filter(
            status=LedgerEntry.Status.PENDING).count(), 0)
        self.assertEqual(self.customer.ledger_totals()["due"],
                         Decimal("900"))
        other_pending.refresh_from_db()
        self.assertEqual(other_pending.status,
                         LedgerEntry.Status.PENDING)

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

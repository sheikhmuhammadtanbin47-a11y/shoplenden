# ShopPulse — Offline-First Shop Baki Khata

A digital baki (credit) ledger for small shops in Bangladesh. The main
system stays with the shopkeeper; each customer gets a link / installs
the app and logs in with mobile number + their own password to see how
much they paid (shod) and how much is still due (baki). No SMS, so no
SMS cost. Account info goes to the customer's Gmail instead.

## How it works (Sheikh's design)

1. **Shopkeeper account:** shop name + own name + mobile number +
   **Gmail (required with the number)** + own password (min 8).
   One mobile number = one account in the whole system.
2. **Customer ID:** shopkeeper creates it with customer name + mobile
   number + **customer Gmail (required)**. No password is set by the
   shopkeeper.
3. **Customer sets own password:** customer installs/opens the app,
   enters the mobile number the shopkeeper gave, and sets their own
   password (at least 8 characters, digits or words). Account complete.
4. **Add / Total flow:** customer takes goods → shopkeeper opens the
   account (search by mobile number), presses **Add**, writes each
   item + price, presses **Total**. The system adds the items up,
   adds the total to the old due, shows it on the dashboard, and
   emails the customer that same day. Next day again: same number →
   Add → items → Total → old due + new due together, email again.
5. **Partial payment:** search the number, open the account, write
   paid amount. Due ৳100, paid ৳60 → remaining ৳40 automatically.
   Fully paid shows due ৳0.
6. **Shopkeeper home:** search bar at the top (mobile number →
   customer account), below it total due till today across all
   customers (falls as they pay), below that all customers/dashboard.
7. **🚨 Alarm (shopkeeper only):** if a customer's due is older than
   30 days **and** more than ৳1000, an alarm card on the shopkeeper
   dashboard lists who and how much. The customer does **not** see
   this alarm.
8. **Gmail summaries — fully automatic, no separate sending:**
   pressing **Total** / writing a payment or return emails the
   customer by itself (total baki, paid, remaining due; due ৳0
   when fully paid). There is no "send email" button. Waiting
   mails retry automatically on the next entry, on sync, and when
   the dashboard is opened. Offline entries queue and go out on
   sync. Opening the dashboard on a new day also queues+sends each
   customer's daily summary automatically (once per day).

9. **Returns (goods given back):** in the customer's history, press
   **Return** on that baki item (partial amount allowed). The item is
   crossed out with a Returned badge, history is never deleted, and
   due reduces (baki − paid − returned). Returns follow the same
   Accept/Dispute + proof-email flow, offline too.
10. **Anti-fraud Accept/Dispute + proof email:** every due/payment/return the
   shopkeeper writes stays **Pending** until the customer one-tap
   **Accepts** it in the app (can accept later at home; reminder on
   app open). **Dispute** freezes the entry — both sides see it and
   the record is never deleted. Confirmed due counts Accepted entries
   only; pending/disputed are shown separately. The shopkeeper
   dashboard lists not-accepted and disputed entries. Every write
   emails proof to the customer Gmail: shop name, shopkeeper Gmail,
   items, amount, new total due, date/time — so a victim of a false
   due knows exactly which shop/Gmail did it and can act. Offline
   proof emails queue and send on sync; without Brevo/SMTP they stay
   honestly PENDING.

## Gmail sending setup (Brevo HTTPS, free, honest)

Render free blocks outgoing SMTP ("Network is unreachable"), so
proof email sends through the **Brevo transactional HTTPS API**:

1. Create a free account at **brevo.com** (sign up with your Gmail).
2. In Brevo **Senders & IP**, add and verify your shop Gmail as a
   sender (Brevo emails a code/link to confirm). Unverified senders
   cannot send.
3. In Brevo **SMTP & API → API Keys**, create an API key and copy it.
   Never share it or screenshot it.
4. In Render → Environment set:
   - `BREVO_API_KEY=<the API key>`
   - `SHOP_GMAIL=<the verified shop Gmail>` (sender; falls back to
     `EMAIL_HOST_USER`)
5. Save/rebuild/deploy, then just open the dashboard — waiting
   mails send automatically. No button to press.

Without `BREVO_API_KEY`, Gmail SMTP remains as fallback
(`EMAIL_HOST=smtp.gmail.com`, `EMAIL_PORT=587`, `EMAIL_USE_TLS=True`,
`EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` App Password) — but SMTP
is blocked on Render free, so Brevo is the working path there.
With neither configured, summaries stay safely **PENDING** on the
dashboard with the last error shown — never faked as sent.

## Offline-first (installable app / PWA)

- Installable on the phone home screen (install prompt + icon).
- **First load needs internet.** After that, everything works
  offline: add customer (name + mobile + Gmail required, offline
  too), Add items + Total, record payment, view customers/ledgers
  from the local cache. Customer offline view shows last-synced
  balance/history.
- Offline entries queue on the phone and **sync instantly** when
  internet returns; Gmail summaries go out at sync. Every offline
  customer/entry carries a client-generated UUID, so syncing twice
  never double-counts money.
- Clear offline banner, pending-sync count and "last synced" time.

## 🤖 AI Assistant (shopkeeper chatbot)

Top menu **🤖 AI Assistant**: ask anything shop-related in Bangla,
English or Banglish — "kara baki ache list dao", "alarm list",
"ke accept koreni", "ajke koto collection", "Rahim er baki koto"
(name or mobile) — and the bot answers with separate lists from
live shop data, so no searching around. Muse-style chat: input
clears after asking, stays at the bottom, quick-ask buttons.

Free multi-provider chain (same as EduPulse): **Gemini → Groq →
OpenRouter → Mistral**. Set any of these in Render Environment
(never in code/GitHub/chat): `GEMINI_API_KEY`, `GROQ_API_KEY`,
`OPENROUTER_API_KEY`, `MISTRAL_API_KEY` (optional `*_MODEL`
overrides). The bot is told never to invent numbers and only ever
sees this shop's data. **With no AI key it still answers** the
same lists from live data with built-in rules.

## Automation (no hassle for the shopkeeper)

- Proof email sends itself on Total/payment/return; waiting mails
  auto-retry on write, sync and dashboard open. No send button.
- Daily summary email queues+sends itself when the dashboard is
  opened on a new day (once per customer per day).
- Dashboard needs-attention strip: alarm / not-accepted / disputed
  counts at a glance; customer list auto-sorted alarm → overdue →
  biggest due, red/amber highlighting (overdue = 30+ days).
- Auto reminder list: who has not Accepted yet, grouped by
  customer, oldest first, waiting days shown.
- Quick search: customer list filters as you type (name/mobile).
- One-tap **Paid full** (dashboard/customers/customer page),
  Paid half, one-tap Return full, customer one-tap **Accept all**.
- Auto totals everywhere: dashboard, customers page, customer
  account, customer reminder card (due + pending) on app open.
- Live 5-second updates, offline queue + instant sync (below).

## Instant updates

Online, the customer view and shop dashboard poll every 5 seconds and
update immediately (shathe shathe) when baki/payment is recorded — no
manual refresh.

## Roles & isolation

Shop Owner, Staff, Customer. Multi-shop isolation: each shop sees
only its own customers and ledger; each customer sees only their own
account. The 30-day/৳1000 alarm is shopkeeper-side only.

## Run locally

```
python -m venv venv
venv/Scripts/activate        # Windows; Linux/Mac: source venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo
python manage.py runserver
```

Demo logins (mobile + password; password set via `DEMO_PASSWORD` env
on Render, never share it): owner `01700000001`, staff `01700000002`,
customers `01811111111` (due ৳400 after ৳400 paid + ৳200 returned), `01822222222` (alarm demo: ৳1500,
45 days), `01833333333` (due ৳0). Demo customer Gmails are
example.com addresses on purpose — never email real people from demo
data; real customers get real Gmails at ID creation.

## Deploy on Render (free) + Neon

1. Push this folder to a new public GitHub repo named `shoppulse`.
2. Create a free Neon Postgres database, copy its connection string.
3. Render → New → Web Service → connect the repo (`render.yaml`
   pre-fills build/start; build runs migrate + seed_demo). Free plan.
4. Environment variables: `DATABASE_URL` (Neon string),
   `DEMO_PASSWORD` (your own strong password, never share),
   `SECRET_KEY` (Render can generate), `DEBUG=False`,
   `PYTHON_VERSION=3.12.3`, `SHOP_GMAIL`, `BREVO_API_KEY`
   above for Gmail sending, and AI keys (`GEMINI_API_KEY` and/or
   `GROQ_API_KEY` / `OPENROUTER_API_KEY` / `MISTRAL_API_KEY`) for
   the AI Assistant (optional — rules fallback without).
5. Deploy. Open the site once on the shop phone with internet, tap
   **Install app**, then it works offline. Or create your real shop
   account from the login page (mobile + Gmail).

## Tests

```
python manage.py test
```

57 tests: partial payment (1000−400=600, 100−60=40, due 0), returns
(full/partial math, crossed-out display both sides, over-return
blocked, dispute freeze, proof email, offline sync dedupe),
Accept/Dispute anti-fraud, Total/Add
multi-item flow + old/new due + email queue, real send with SMTP/Brevo
configured (mocked), daily summaries, Gmail-required account creation
(shopkeeper/customer/staff/offline), customer sets own min-8
password, one-number-one-account, alarm rule (>30 days and >৳1000,
shopkeeper only), dashboard order (search → total due → all
customers), isolation, offline sync dedupe, live stats, snapshot,
installable PWA manifest/service worker, logout, AI bot
(no-key Bangla/Banglish/English lists, customer lookup, isolation,
Gemini mock + Groq fallback chain, customer blocked/staff allowed,
chat UI), automation (no manual email button/endpoint, auto-retry
on dashboard load and on write, new-day daily summary once +
shop-scoped, reminder grouping, overdue/alarm highlighting,
one-tap paid-full, customers auto totals, customer reminder card
+ Accept all).

## Honest limitations

- First load/install and the customer's first login (setting their
  password) need internet; after that the cached view works offline.
- Offline-created customer login starts working after sync.
- Gmail summaries send only with the free Brevo setup above
  (SMTP fallback is blocked on Render free); otherwise they stay pending on the dashboard.
- Daily summaries go automatically when the shopkeeper opens the
  dashboard on a new day (or via `send_email_summaries --daily`
  command/cron); if nobody opens the dashboard that day, that
  day's summary waits. Total/payment proof mail is immediate.
- AI Assistant needs internet for the AI providers; offline it
  cannot answer (the rest of the app works offline).
- No SMS/WhatsApp sending (by design — it costs money).
- This is an installable PWA app, not a Play Store app; install is
  from the browser's "Install app" prompt.
- Free Render instances sleep when idle, so first online load can be
  slow; offline use is unaffected.

App Password spaces are removed automatically. If a proof email does not arrive, just open the shopkeeper dashboard: waiting mails retry automatically and the quiet pending card shows the last error reason (password redacted) under Details.

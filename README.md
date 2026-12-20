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
2. **Customer ID (two ways):** (a) shopkeeper creates it with customer
   name + mobile number + **customer Gmail (required)**. No password
   is set by the shopkeeper. (b) **Referral-ID join:** every shop has
   its own referral ID (shown on the dashboard, copy/share + join
   link; short 3-digit ID, e.g. `123` — letter+3 digits only if
   3-digit IDs ever run out). The customer enters it with the
   name/mobile they gave the shopkeeper + Gmail; the request goes
   to the shopkeeper, who must **Accept** before anything is
   active (Reject = no account). Nobody joins a shop without
   approval — shopkeeper and customer both safe from fraud. One
   customer can join **many shops** with one account and switch
   between them anytime; each shop's due/history is separate, and
   proof emails show only that shop's hisab. On the customer's
   page, **beside the search bar there is a referral ID bar**:
   enter a shop's referral ID and that shop's baki khata opens
   right there — **no logout** to switch shops. Not joined yet?
   The same bar sends the join request; after the shopkeeper
   Accepts, the same ID opens that shop.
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
   due reduces immediately (baki − paid − returned), proof email
   automatic, offline too.
10. **Easy + anti-fraud, customer view-only:** NO customer Accept
   (customers have no time) and no customer action buttons at all —
   the customer just sees due + history. Every entry is final
   immediately and proof email goes instantly to the customer
   Gmail: shop name, shopkeeper Gmail/mobile, items, amount, new
   due, date/time — so a victim of a false due knows exactly which
   shop/Gmail did it. History/audit entries can never be edited or
   deleted; corrections are return/adjustment entries only.
11. **📜 History with search:** shopkeeper searches name/mobile in
   History -> that customer's full date-wise history. Customer has
   one history: their own, everything.
12. **Delete customer = archive:** confirm step, removed from the
   active list, audit record + history kept archived, never erased.
13. **🤖 AI writes hisab:** tell the AI "Rahim chal 2kg 100 taka,
   dal 1kg 80 taka nise" -> baki + total + proof email automatic.
   "Rahim 500 taka shod dise" -> payment minus. Return -> adjust.
   Ambiguous customer / missing amount -> AI asks, never guesses
   money. Voice input (🎤) too. Manual UI all stays.

## Forgot password

Login page -> **Forgot password?** -> enter mobile number or Gmail -> a 6-digit code is emailed to the account's Gmail (Brevo HTTPS first, Gmail SMTP fallback) -> enter the code + a new password (min 8) -> log in. Code expires in 15 minutes, max 5 wrong attempts, one use only, max 3 codes per account per hour, and the reply is identical whether the account exists or not (no enumeration). Works for shopkeeper, staff and customer. Without Brevo/SMTP configured the code email is recorded FAILED with the honest reason, never faked as sent.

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
"ajke koto collection", "Rahim er baki koto"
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
- Dashboard needs-attention strip: alarm + History search at a
  glance; customer list auto-sorted alarm → overdue → biggest due,
  red/amber highlighting (overdue = 30+ days).
- Quick search: customer list filters as you type (name/mobile).
- One-tap **Paid full** (dashboard/customers/customer page),
  Paid half, one-tap Return full.
- Auto totals everywhere: dashboard, customers page, customer
  account + reminder card on app open.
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

104 tests: partial payment, returns, no-Accept instant due, customer view-only, proof email, delete=archive, History search, AI writes baki/payment/return + clarification + Gemini JSON parse, alarm, isolation, offline sync, PWA, long session, referral-ID join (request -> shopkeeper Accept/Reject, isolation, duplicate number), referral switch bar beside customer search (member opens khata no-logout, non-member join request once, wrong ID, history search), offline two-column entry box (items | prices, Total sums numbers only, mismatch saves nothing), forgot password (6-digit code to Gmail via Brevo/SMTP, 15-min expiry, 5-attempt lock, 3/hour rate limit, no account enumeration, honest email status).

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

## Offline entry box (no MB/wifi, no AI)

On the customer page: ONE box, two columns side by side — left
what they took (chal 2kg / dal 1kg / lobon, one per line), right
the price of each (100 / 80 / 20, one number per line). Press
**Total**: only the numbers are summed, baki is saved, proof email
goes automatically. Fully offline (pure JS + queue, syncs when
internet returns) and online. Line counts differing = warning,
nothing saved — money is never guessed. Bangla digits work too.

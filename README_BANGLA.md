# ShopPulse — দোকানের বাকি খাতা (Offline App)

দোকানদারের কাছে মূল system থাকবে। Customer link পেয়ে app install
করে নিজের mobile number আর নিজের দেওয়া password দিয়ে login করে
দেখবে কত টাকা শোধ হলো আর কত বাকি আছে। SMS নাই, তাই টাকাও কাটবে
না — হিসাব যাবে customer-এর Gmail-এ।

## কীভাবে কাজ করে (তোমার design অনুযায়ী)

১. **দোকানদারের account:** দোকানের নাম + নিজের নাম + mobile number
   + **Gmail (number-এর সাথে বাধ্যতামূলক)** + নিজের password
   (কমপক্ষে ৮ অক্ষর)। এক number-এ একটাই account।
২. **Customer-এর ID:** দোকানদার নাম + mobile number + **customer-এর
   Gmail (বাধ্যতামূলক)** দিয়ে ID খুলে দেবে। Password দোকানদার দেবে না।
৩. **Customer নিজের password দেবে:** app install/open করে দোকানদারের
   দেওয়া number দিলে নিজের মনমতো password দেওয়ার option আসবে
   (কমপক্ষে ৮ digit বা word)। তাহলেই account পুরো হবে।
৪. **Add / Total:** customer মাল নিলে দোকানদার number দিয়ে search করে
   account খুলে **Add** চাপবে, কী কী নিল আর দাম লিখবে, **Total**
   চাপবে। System নিজে যোগ করে আগের বাকির সাথে মিলিয়ে dashboard-এ
   দেবে, আর সেদিনই customer-এর Gmail-এ হিসাব যাবে। পরের দিন আবার
   নিলে একই number-এ গিয়ে Add → মাল লেখা → Total: আগের বাকি +
   নতুন বাকি যোগ হবে, আবার mail যাবে।
৫. **আংশিক শোধ:** বাকি ১০০, দিল ৬০ — number দিয়ে search করে paid
   ৬০ লিখলেই বাকি দেখাবে ৪০। পুরো শোধ হলে due ০।
৬. **দোকানদারের home:** সবার উপরে search bar (number দিলে নাম/account),
   নিচে আজ পর্যন্ত সব customer মিলিয়ে মোট বাকি (শোধ হলে কমবে),
   তার নিচে সব customer-এর নাম আর dashboard।
৭. **🚨 Alarm (শুধু দোকানদার দেখবে):** কারো বাকি ৩০ দিনের বেশি আর
   ১০০০ টাকার বেশি হলে dashboard-এ alarm চিহ্নসহ দেখাবে কারা কারা
   ৩০ দিনেও শোধ করেনি, কার কত বাকি। Customer এটা দেখবে না।
৮. **Gmail-এ হিসাব — পুরো automatic, আলাদা করে পাঠাতে হবে না:**
   **Total** চাপলেই / payment বা return লিখলেই mail নিজে নিজে
   customer-এর Gmail-এ চলে যাবে (মোট বাকি, শোধ, বাকি রইল কত;
   পুরো শোধে due ০)। "Email পাঠাও" বলে কোনো button নাই। কোনো
   mail আটকে থাকলে পরের হিসাব লেখার সময়, sync-এ আর dashboard
   খুললেই নিজে নিজে আবার যাবে। Offline থাকলে জমা থাকবে, sync
   হলেই যাবে। নতুন দিনে dashboard খুললেই সবার daily summary
   mail-ও নিজে নিজে যাবে (দিনে একবার)।

৯. **Anti-fraud Accept/Dispute + proof email:** দোকানদার বাকি/payment
   লিখলেই সেটা **Pending** থাকবে, customer app-এ এক tap-এ
   **Accept** করলেই পাকা হবে (বাসায় গিয়ে পরে করলেও হবে)। ভুল হলে
   **Dispute** — entry freeze হবে, দুজনেই দেখবে, record মুছবে না।
   Confirmed due শুধু Accepted হিসাবেই হবে, pending/disputed আলাদা
   দেখাবে। প্রতিটা লেখায় customer-এর Gmail-এ proof mail যাবে:
   দোকানের নাম, দোকানদারের Gmail, item, টাকা, নতুন মোট বাকি,
   তারিখ/সময় — মিথ্যা বাকি লিখলে ভুক্তভোগী বুঝবে কোন দোকান/Gmail
   থেকে হয়েছে, তখন সে ব্যবস্থা নিতে পারবে। Offline-এ mail queue
   হয়ে sync-এ যাবে।

## Gmail পাঠানোর ব্যবস্থা (Brevo, free, সৎ কথা)

Render free-তে সরাসরি Gmail SMTP দিয়ে mail যায় না (Render বাইরের
SMTP port বন্ধ রাখে, "Network is unreachable" error আসে)। তাই mail
যাবে **Brevo** দিয়ে HTTPS-এ, free account-এই হবে:

১. **brevo.com**-এ free account খোলো (নিজের Gmail দিয়ে sign up)।
২. Brevo-তে **Senders & IP** (বা Settings → Senders) থেকে নিজের
   Gmailটা sender হিসেবে যোগ করে verify করো (Brevo ওই Gmail-এ
   একটা code/link পাঠাবে, সেটা দিয়ে confirm করো)। Verify না করলে
   mail যাবে না।
৩. Brevo-তে **SMTP & API** → **API Keys** থেকে নতুন API key বানাও,
   copy করে রাখো। কাউকে পাঠাইও না, screenshot দিও না।
৪. Render → shoplenden → **Environment**-এ বসাও:
   - `BREVO_API_KEY=<copy করা API key>`
   - `SHOP_GMAIL=<verify করা দোকানদারের Gmail>`
৫. **Save, rebuild, and deploy** করো। Deploy Live হলে শুধু
   dashboardটা খোলো — জমে থাকা mail নিজে নিজে যাবে, কোনো
   button চাপতে হবে না।

`BREVO_API_KEY` না থাকলে পুরনো Gmail SMTP ব্যবস্থা fallback হিসেবে
থাকবে (`EMAIL_HOST=smtp.gmail.com`, `EMAIL_PORT=587`,
`EMAIL_USE_TLS=True`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`
App Password), কিন্তু Render free-তে SMTP আটকায় বলে Brevo-ই আসল
পথ। কোনোটাই না বসালে হিসাব dashboard-এ **PENDING** জমা থাকবে —
হারাবে না, মিথ্যা "sent" দেখাবে না, **Last error**-এ কারণ দেখা যাবে।

## 🤖 AI Assistant (দোকানদারের chatbot)

উপরে **🤖 AI Assistant** menu: দোকান নিয়ে যা খুশি জিজ্ঞেস করো,
বাংলা/English/Banglish যেভাবে খুশি — "কারা বাকি আছে list দাও",
"alarm list দাও", "কে accept করেনি", "আজকে কত collection",
"Rahim-এর বাকি কত" (নাম বা number) — bot আলাদা আলাদা list করে
সাথে সাথে দিয়ে দেবে, দোকানদারকে আলাদা করে খুঁজতে হবে না।
Muse-এর মতো chat: জিজ্ঞেস করলেই লেখার ঘর খালি, ঘরটা সবসময়
নিচে থাকবে, quick button-ও আছে।

Free AI chain (EduPulse-এর মতোই): **Gemini → Groq → OpenRouter →
Mistral**। Render Environment-এ যেকোনোটা বসালেই হবে (কাউকে
পাঠাইও না, GitHub-এ দিও না): `GEMINI_API_KEY`, `GROQ_API_KEY`,
`OPENROUTER_API_KEY`, `MISTRAL_API_KEY`। Bot শুধু নিজের দোকানের
হিসাব দেখবে, সংখ্যা বানিয়ে বলবে না। **কোনো AI key না বসালেও**
bot একই listগুলো হিসাব থেকে সরাসরি দিয়ে দেবে।

## Automation (দোকানদারের কোনো ঝামেলা নাই)

- Total/payment/return লিখলেই proof mail নিজে যাবে; আটকে থাকা
  mail পরের লেখায়, sync-এ, dashboard খুললেই নিজে আবার যাবে।
- নতুন দিনে dashboard খুললেই সবার daily summary mail নিজে যাবে।
- Dashboard-এর উপরে এক নজরে: alarm কয়জন, accept করেনি কয়টা,
  disputed কয়টা। Customer list নিজে নিজে সাজানো: alarm আগে,
  তারপর overdue, তারপর বড় বাকি; লাল/হলুদ রঙে চিহ্নিত।
- Reminder list: কারা accept করেনি, customer অনুযায়ী গোছানো,
  পুরনোটা আগে, কত দিন ধরে অপেক্ষা তাও দেখাবে।
- Quick search: লিখতে লিখতেই customer list ছোট হয়ে আসবে।
- এক tap-এ **Paid full**, Paid half, Return full; customer-এর
  এক tap-এ **Accept all**।
- সব জায়গায় মোট হিসাব নিজে নিজে: dashboard, customers page,
  customer-এর account; customer app খুললেই reminder card-এ
  বাকি আর pending দেখাবে।

## Offline (MB ছাড়া)

- Phone-এ app install করা যাবে (Install app button আসবে)।
- **প্রথমবার internet লাগবে।** তারপর MB ছাড়াই সব চলবে: customer
  যোগ (নাম + number + Gmail, offline-এও লাগবে), Add/Total, টাকা
  নেওয়া, হিসাব দেখা। Customer offline-এ শেষ sync করা হিসাব দেখবে।
- Offline-এ লেখা জিনিস phone-এ জমা থাকবে, internet এলেই সাথে সাথে
  sync হবে আর Gmail-এ হিসাব যাবে। দুইবার sync হলেও টাকা দুইবার
  গুনবে না।
- Online থাকলে customer-এর page আর dashboard সাথে সাথে update হবে,
  refresh লাগবে না।

## GitHub-এ তোলা

১. GitHub-এ নতুন public repo বানাও: `shoppulse`
২. Zip extract করে ভেতরের সব file/folder repo-তে upload করো
   (folder অনুযায়ী: `core/`, `shoppulse/`, বাইরের fileগুলো)।
৩. Commit করো।

## Render-এ deploy (free)

১. Neon-এ free database বানিয়ে connection string copy করো
   (কাউকে পাঠাইও না)।
২. Render → New → Web Service → `shoppulse` repo connect করো।
   Free plan নাও ($0/month দেখে নিশ্চিত হও)।
৩. Build Command: `pip install -r requirements.txt && python manage.py collectstatic --noinput && python manage.py migrate && python manage.py seed_demo`
৪. Start Command: `gunicorn shoppulse.wsgi:application --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`
৫. Environment-এ বসাও: `DATABASE_URL` (Neon string),
   `DEMO_PASSWORD` (নিজের শক্ত password, কাউকে বলো না),
   `SECRET_KEY` (Render generate), `DEBUG=False`,
   `PYTHON_VERSION=3.12.3`, `SHOP_GMAIL`, উপরের `BREVO_API_KEY`,
   আর AI Assistant-এর জন্য `GEMINI_API_KEY` (EduPulse-এর keyটাই
   আবার বসানো যাবে; চাইলে `GROQ_API_KEY` / `OPENROUTER_API_KEY`
   / `MISTRAL_API_KEY`-ও)। AI key না বসালেও bot হিসাব থেকে
   উত্তর দেবে।
৬. Deploy হলে site খুলে owner mobile `01700000001` আর তোমার
   `DEMO_PASSWORD` দিয়ে login করো। অথবা login page থেকে নিজের
   আসল দোকানের account খোলো (number + Gmail)।
৭. Phone-এ site খুলে **Install app** চাপো — তারপর offline চলবে।

Demo customer: `01811111111` (বাকি ৬০০), `01822222222` (alarm demo:
১৫০০ টাকা, ৪৫ দিন), `01833333333` (due ০) — password একই
`DEMO_PASSWORD`। Demo Gmailগুলো example.com-এর, আসল মানুষকে mail
যাবে না।

## সৎ সীমা

- প্রথমবার খোলা/install আর customer-এর প্রথম login (password
  বসানো)-এ internet লাগবে; তারপর cached হিসাব offline দেখা যাবে।
- Offline-এ খোলা customer ID sync হওয়ার পর login করতে পারবে।
- Gmail-এ হিসাব যাবে শুধু উপরের free Brevo ব্যবস্থা বসালে;
  না বসালে dashboard-এ pending জমা থাকবে।
- রোজের daily summary নতুন দিনে dashboard খুললেই নিজে যাবে;
  সেদিন কেউ dashboard না খুললে সেদিনের summary অপেক্ষা করবে।
  Total/payment-এর mail online থাকলেই সাথে সাথে যায়।
- AI Assistant-এর AI উত্তর পেতে internet লাগবে; বাকি app
  offline চলবে।
- SMS/WhatsApp পাঠানো নাই (টাকা লাগে বলে)।
- এটা install করা যায় এমন PWA app, Play Store-এর app না; browser
  থেকে **Install app** চেপে বসাতে হয়।


## মাল ফেরত (Return)

Customer মাল ফেরত দিলে দোকানদার তার history-তে গিয়ে ওই item-এর
পাশে **Return** চাপবে (আংশিক টাকাও হবে)। Itemটা কেটে (cross)
দেখাবে, Returned লেখা থাকবে, history মুছবে না, বাকি কমে যাবে।
Customer app-এ Accept করলেই পাকা হবে, Gmail-এ proof mail যাবে।
Offline-এও Return লেখা যাবে, internet এলে sync হবে।

App Password-এর ফাঁকা জায়গা নিজে নিজে মুছে যাবে। Mail না গেলে শুধু dashboardটা খোলো — আটকে থাকা mail নিজে আবার যাবে, আর কারণটা pending card-এর Details-এ **Last error**-এ দেখা যাবে।

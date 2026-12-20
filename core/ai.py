"""ShopPulse AI assistant for the shopkeeper.

Ask anything shop-related — who owes baki, the 30-day/৳1000 alarm
list, entries not yet Accepted, disputed entries, today's
collection/baki/returns, one customer's account, total due — and
the bot answers with separate lists from LIVE shop data, so the
shopkeeper does not have to search around.

Free multi-provider chain (same as EduPulse): Gemini -> Groq ->
OpenRouter -> Mistral. Keys come only from Render environment
variables (GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY,
MISTRAL_API_KEY; each provider also accepts a *_MODEL override).
Providers without a key are skipped. With no key at all — or if
every provider fails — the bot still answers from live shop data
with built-in rules (separate lists, customer lookup, today
summary). Shop isolation: the view only ever passes this shop's
data in, so the bot cannot see another shop's customers.
"""
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from django.conf import settings

logger = logging.getLogger(__name__)
AI_TIMEOUT_SECONDS = 20
AUTH_FALLBACK_STATUSES = {400, 401, 403}

SYSTEM_PROMPT = (
    "You are ShopPulse AI, the assistant inside ShopPulse, a shop "
    "baki (credit) khata for small shops in Bangladesh. You help "
    "the shopkeeper only. "
    "Always answer in the same language as the user: if the question "
    "is in Bangla script, answer in Bangla script; if it is in "
    "English, answer in English; if it is in Banglish (Bangla "
    "written with English letters, like 'kara baki ache list dao'), "
    "answer in Bangla script. "
    "Answer ONLY from the live shop data provided below. Never "
    "invent numbers, names, mobile numbers, dates or amounts that "
    "are not in the data. If the data does not contain the answer, "
    "say so clearly. Money is in taka (৳). "
    "Give separate clear lists when asked (who owes, alarm list, "
    "not-accepted list, disputed list), one customer per line with "
    "name, mobile and amount. Confirmed due counts only entries "
    "the customer Accepted; Pending means written but not yet "
    "Accepted; Disputed means the customer says it is wrong. "
    "The alarm list (due older than 30 days and over ৳1000) is "
    "shopkeeper-only information. Be concise and friendly."
)

# Banglish markers: one strong word is enough (shopkeepers ask in
# Banglish like "ajke koto collection hoise").
BANGLISH_STRONG = set(
    "ajke ajker kara kar kake koto kokhon kothay keno kivabe ache "
    "ase nai hobe bolo bolen dekhao dao janai ekhn ekhon koreni "
    "koreche hoise hoiche geche asche mot shob sob".split())
BANGLISH_WEAK = set("baki taka list customer dokan alarm pending".split())


def detect_language(text):
    """Return 'bn' for Bangla/Banglish questions, else 'en'."""
    text = text or ""
    if re.search(r"[ঀ-৿]", text):
        return "bn"
    words = set(re.findall(r"[a-z]+", text.lower()))
    if words & BANGLISH_STRONG:
        return "bn"
    if len(words & BANGLISH_WEAK) >= 2 and "who" not in words \
            and "what" not in words and "show" not in words:
        return "bn"
    return "en"


def _money(value):
    amount = Decimal(str(value or 0))
    if amount == amount.to_integral_value():
        return f"৳{int(amount):,}"
    return f"৳{amount:,.2f}"


# ------------------------------------------------------------ live data

def build_context(data):
    """Live shop data as separate lists for the AI prompt."""
    lines = [
        f"Shop: {data['shop_name']} (today: {data['date']})",
        f"Customers: {data['customer_count']}",
        f"Total confirmed due till today (all customers): "
        f"{_money(data['total_due'])}",
        f"Total pending (written, not yet Accepted): "
        f"{_money(data['total_pending'])}",
        "",
        "TODAY:",
        f"- Collection (payments received today): "
        f"{_money(data['today']['collection'])}",
        f"- New baki written today: {_money(data['today']['baki'])}",
        f"- Goods returned today: {_money(data['today']['returned'])}",
        "",
        "CUSTOMERS WHO OWE (confirmed due, biggest first):",
    ]
    owing = [c for c in data["customers"] if Decimal(str(c["due"])) > 0]
    owing.sort(key=lambda c: Decimal(str(c["due"])), reverse=True)
    if owing:
        for c in owing:
            lines.append(
                f"- {c['name']} ({c['mobile']}): due {_money(c['due'])}"
                f" | total baki {_money(c['total_baki'])}, paid "
                f"{_money(c['total_paid'])}, returned "
                f"{_money(c['total_returned'])}, pending "
                f"{_money(c['pending_due'])}")
    else:
        lines.append("- Nobody owes confirmed baki right now.")
    lines += ["", "ALARM LIST (due older than 30 days AND over "
                  "৳1000, shopkeeper only):"]
    if data["alarm"]:
        for c in data["alarm"]:
            lines.append(
                f"- {c['name']} ({c['mobile']}): due {_money(c['due'])}, "
                f"oldest unpaid {c['alarm_age_days']} days "
                f"(since {c['oldest_unpaid_at']})")
    else:
        lines.append("- Alarm list is empty.")
    lines += ["", "NOT ACCEPTED YET (Pending entries):"]
    if data["not_accepted"]:
        for e in data["not_accepted"]:
            lines.append(
                f"- {e['customer']} ({e['mobile']}): {e['kind']} "
                f"{_money(e['amount'])} {e['item']} ({e['when']})")
    else:
        lines.append("- Nothing pending.")
    lines += ["", "DISPUTED BY CUSTOMERS (frozen entries):"]
    if data["disputed"]:
        for e in data["disputed"]:
            lines.append(
                f"- {e['customer']} ({e['mobile']}): {e['kind']} "
                f"{_money(e['amount'])} {e['item']} ({e['when']})")
    else:
        lines.append("- No disputed entries.")
    lines += ["", "ALL CUSTOMERS:"]
    if data["customers"]:
        for c in data["customers"]:
            lines.append(
                f"- {c['name']} ({c['mobile']}): due {_money(c['due'])}, "
                f"total baki {_money(c['total_baki'])}, paid "
                f"{_money(c['total_paid'])}, returned "
                f"{_money(c['total_returned'])}, pending "
                f"{_money(c['pending_due'])}, not accepted "
                f"{c['not_accepted_count']}, disputed "
                f"{c['disputed_count']}")
    else:
        lines.append("- No customers yet.")
    lines += ["", "RECENT ENTRIES (newest first):"]
    if data["recent"]:
        for e in data["recent"]:
            lines.append(
                f"- {e['when']}: {e['customer']} ({e['mobile']}) "
                f"{e['kind']} {_money(e['amount'])} {e['item']} "
                f"[{e['status']}]")
    else:
        lines.append("- No entries yet.")
    return "\n".join(lines)


# --------------------------------------------- rules fallback (no AI key)

def _has(question, *words):
    q = question.lower()
    return any(w in q for w in words)


def _find_customer(question, data):
    """Customer lookup by mobile number or name in the question."""
    digits = re.sub(r"\D", "", question)
    if len(digits) >= 6:
        for c in data["customers"]:
            if digits in re.sub(r"\D", "", c["mobile"]):
                return c
    q = question.lower()
    for c in data["customers"]:
        name = c["name"].lower()
        if name and name in q:
            return c
        # First name alone, e.g. "Rahim er baki koto?"
        first = name.split()[0] if name.split() else ""
        if len(first) >= 3 and re.search(rf"\b{re.escape(first)}\b", q):
            return c
    return None


def _customer_answer(c, data, lang):
    lines = [
        (f"{c['name']} ({c['mobile']})-এর হিসাব:" if lang == "bn"
         else f"Account of {c['name']} ({c['mobile']}):"),
        f"- " + ("বাকি (due): " if lang == "bn" else "Due: ")
        + _money(c["due"]),
        f"- " + ("মোট বাকি নিয়েছে: " if lang == "bn"
                 else "Total baki taken: ") + _money(c["total_baki"]),
        f"- " + ("মোট শোধ: " if lang == "bn" else "Total paid: ")
        + _money(c["total_paid"]),
        f"- " + ("ফেরত: " if lang == "bn" else "Returned: ")
        + _money(c["total_returned"]),
        f"- " + ("Pending (Accept হয়নি): " if lang == "bn"
                 else "Pending (not Accepted yet): ")
        + _money(c["pending_due"]),
    ]
    if c.get("alarm"):
        lines.append(
            f"- 🚨 " + (f"Alarm list-এ আছে: {c['alarm_age_days']} "
                        f"দিনের পুরনো বাকি।" if lang == "bn" else
                        f"On the alarm list: oldest unpaid "
                        f"{c['alarm_age_days']} days."))
    recent = [e for e in data["recent"]
              if e["mobile"] == c["mobile"]][:5]
    if recent:
        lines.append("সাম্প্রতিক হিসাব:" if lang == "bn"
                     else "Recent entries:")
        for e in recent:
            lines.append(f"- {e['when']}: {e['kind']} "
                         f"{_money(e['amount'])} {e['item']} "
                         f"[{e['status']}]")
    return "\n".join(lines)


def fallback_answer(question, data):
    """Answer from live shop data with rules — separate lists."""
    lang = detect_language(question)
    bn = lang == "bn"
    customer = _find_customer(question, data)
    if customer is not None:
        return _customer_answer(customer, data, lang)
    if _has(question, "alarm", "overdue", "30 din", "30 দিন",
            "পুরনো", "purono", "long due"):
        head = ("🚨 Alarm list (৩০ দিনের বেশি পুরনো আর ৳১০০০-এর "
                "বেশি বাকি):" if bn else
                "🚨 Alarm list (due older than 30 days and over ৳1000):")
        if not data["alarm"]:
            return head + "\n" + ("Alarm list খালি, কেউ নাই।" if bn
                                  else "Alarm list is empty.")
        return "\n".join([head] + [
            f"- {c['name']} ({c['mobile']}): {_money(c['due'])}, "
            f"{c['alarm_age_days']} " + ("দিন পুরনো" if bn
                                         else "days old")
            for c in data["alarm"]])
    if _has(question, "dispute", "disputed", "আপত্তি", "ভুল বলেছে"):
        head = ("🚨 Disputed list (customer আপত্তি করেছে):" if bn
                else "🚨 Disputed by customers:")
        if not data["disputed"]:
            return head + "\n" + ("কোনো dispute নাই।" if bn
                                  else "No disputed entries.")
        return "\n".join([head] + [
            f"- {e['customer']} ({e['mobile']}): {e['kind']} "
            f"{_money(e['amount'])} {e['item']} ({e['when']})"
            for e in data["disputed"]])
    if _has(question, "pending", "not accepted", "accept koreni",
            "accept করেনি", "accept হয়নি", "গ্রহণ করেনি"):
        head = ("⏳ Not accepted yet (Pending list):" if bn
                else "⏳ Not accepted yet (Pending entries):")
        if not data["not_accepted"]:
            return head + "\n" + ("সব Accept হয়ে গেছে, pending নাই।"
                                  if bn else
                                  "Everything is Accepted, "
                                  "nothing pending.")
        return "\n".join([head] + [
            f"- {e['customer']} ({e['mobile']}): {e['kind']} "
            f"{_money(e['amount'])} {e['item']} ({e['when']})"
            for e in data["not_accepted"]])
    if _has(question, "today", "ajke", "ajker", "আজকে", "আজকের",
            "collection"):
        t = data["today"]
        if bn:
            return ("আজকের হিসাব:\n"
                    f"- Collection (শোধ পেয়েছেন): "
                    f"{_money(t['collection'])}\n"
                    f"- নতুন বাকি: {_money(t['baki'])}\n"
                    f"- ফেরত: {_money(t['returned'])}\n"
                    f"- মোট বাকি (সবার): {_money(data['total_due'])}")
        return ("Today:\n"
                f"- Collection (payments received): "
                f"{_money(t['collection'])}\n"
                f"- New baki: {_money(t['baki'])}\n"
                f"- Returned: {_money(t['returned'])}\n"
                f"- Total due (all customers): "
                f"{_money(data['total_due'])}")
    if _has(question, "who owes", "kara baki", "কে কে বাকি",
            "কারা বাকি", "baki ache", "বাকি আছে", "due list",
            "total due", "mot baki", "মোট বাকি", "owe"):
        owing = [c for c in data["customers"]
                 if Decimal(str(c["due"])) > 0]
        owing.sort(key=lambda c: Decimal(str(c["due"])), reverse=True)
        head = (f"যাদের বাকি আছে (মোট {_money(data['total_due'])}):"
                if bn else
                f"Customers who owe (total {_money(data['total_due'])}):")
        if not owing:
            return head + "\n" + ("কারো বাকি নাই।" if bn
                                  else "Nobody owes right now.")
        return "\n".join([head] + [
            f"- {c['name']} ({c['mobile']}): {_money(c['due'])}"
            for c in owing])
    # Default: short overview with every list's size + examples.
    owing = [c for c in data["customers"]
             if Decimal(str(c["due"])) > 0]
    if bn:
        return (
            f"{data['shop_name']}-এর বর্তমান হিসাব:\n"
            f"- মোট বাকি: {_money(data['total_due'])} "
            f"({len(owing)} জনের কাছে)\n"
            f"- আজকের collection: "
            f"{_money(data['today']['collection'])}, নতুন বাকি: "
            f"{_money(data['today']['baki'])}\n"
            f"- 🚨 Alarm list: {len(data['alarm'])} জন\n"
            f"- ⏳ Accept হয়নি: {len(data['not_accepted'])}টা\n"
            f"- 🚨 Disputed: {len(data['disputed'])}টা\n\n"
            "এভাবে জিজ্ঞেস করতে পারেন: \"কারা বাকি আছে list দাও\", "
            "\"alarm list দাও\", \"আজকে কত collection\", "
            "\"Rahim-এর বাকি কত\", \"pending list দাও\"।")
    return (
        f"Current {data['shop_name']} summary:\n"
        f"- Total due: {_money(data['total_due'])} "
        f"({len(owing)} customers owe)\n"
        f"- Today: collection {_money(data['today']['collection'])}, "
        f"new baki {_money(data['today']['baki'])}\n"
        f"- 🚨 Alarm list: {len(data['alarm'])} customers\n"
        f"- ⏳ Not accepted yet: {len(data['not_accepted'])} entries\n"
        f"- 🚨 Disputed: {len(data['disputed'])} entries\n\n"
        "Try asking: \"who owes baki, give the list\", \"alarm list\", "
        "\"today's collection\", \"how much does Rahim owe\", "
        "\"pending list\".")


# ------------------------------------------------------ provider chain

class AIRequestError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = str(message or "request failed")
        super().__init__(self.message)


def _clean_api_key(value):
    value = re.sub(r"\s+", "", value or "")
    return value.strip("\"'")


def _provider_key(env_name):
    return _clean_api_key(getattr(settings, env_name, "") or "")


def _sanitize_error(message, secrets=()):
    text = str(message or "request failed")
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
            text = text.replace(
                urllib.parse.quote(secret, safe=""), "[redacted]")
    text = re.sub(r"(?i)([?&](?:key|api_key)=)[^&\s]+",
                  r"\1[redacted]", text)
    text = re.sub(
        r"(?i)\b(api[_-]?key|authorization|bearer)\b\s*[:=]?\s*[^\s,;]+",
        r"\1 [redacted]", text)
    text = re.sub(
        r"\b(?:AQ\.|AIza|gsk_|csk-|sk-or-|sk-)[A-Za-z0-9._-]{8,}\b",
        "[redacted]", text)
    return re.sub(r"\s+", " ", text).strip()[:220] or "request failed"


def _error_message_from_body(body):
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return body
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return error.get("message") or error.get("status") or body
        if isinstance(error, str):
            return error
        if data.get("message"):
            return str(data["message"])
    return body


def _post_json(url, payload, headers, timeout=AI_TIMEOUT_SECONDS):
    secrets = []
    for name, value in (headers or {}).items():
        if name.lower() in ("x-goog-api-key", "authorization"):
            secrets.append(str(value).removeprefix("Bearer ").strip())
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    secrets.extend(query.get("key", []))
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise AIRequestError(
            exc.code, _sanitize_error(
                _error_message_from_body(body), secrets)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AIRequestError(
            None, _sanitize_error(
                getattr(exc, "reason", exc), secrets)) from None
    try:
        return json.loads(body)
    except ValueError:
        raise AIRequestError(
            None, "provider returned a non-JSON response") from None


def _gemini_models():
    override = (getattr(settings, "GEMINI_MODEL", "") or "").strip()
    override = override.removeprefix("models/").strip()
    models = [override] if override else []
    # Same live-verified chain as EduPulse (2.x retired for new keys).
    for model in ("gemini-3.8-flash", "gemini-3.5-flash-lite",
                  "gemini-2.5-flash"):
        if model not in models:
            models.append(model)
    return models


def _thinking_config(model):
    name = (model or "").lower()
    match = re.match(r"gemini-(\d+)\.(\d+)-", name)
    if not match or "flash" not in name:
        return None
    major, minor = int(match.group(1)), int(match.group(2))
    if major >= 3:
        return {"thinkingLevel": "low"}
    if (major, minor) == (2, 5) and "lite" not in name:
        return {"thinkingBudget": 0}
    return None


def _clean_history(history):
    cleaned = []
    for turn in (history or [])[-12:]:
        if not isinstance(turn, dict):
            continue
        role, text = turn.get("role"), (turn.get("text") or "").strip()
        if role not in ("user", "assistant") or not text:
            continue
        if not cleaned and role != "user":
            continue
        text = text[:2000]
        if cleaned and cleaned[-1]["role"] == role:
            cleaned[-1]["text"] = (
                cleaned[-1]["text"] + "\n" + text)[:2000]
        else:
            cleaned.append({"role": role, "text": text})
    return cleaned


def _raise_for_error_payload(data):
    if isinstance(data, dict) and data.get("error"):
        error = data["error"]
        if isinstance(error, dict):
            raise AIRequestError(
                error.get("code"),
                error.get("message") or error.get("status")
                or "provider error")
        raise AIRequestError(None, error)


def _extract_gemini_text(data):
    _raise_for_error_payload(data)
    candidates = data.get("candidates") if isinstance(data, dict) else None
    if candidates:
        parts = ((candidates[0] or {}).get("content") or {}).get(
            "parts") or []
        text = "".join(part.get("text", "") for part in parts
                       if isinstance(part, dict)
                       and not part.get("thought"))
        if text.strip():
            return text.strip()
        finish = (candidates[0] or {}).get("finishReason") or "unknown"
        raise AIRequestError(
            None, f"empty Gemini response (finishReason={finish})")
    raise AIRequestError(None, "empty Gemini response")


def _extract_openai_text(data, provider):
    _raise_for_error_payload(data)
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise AIRequestError(None, f"empty {provider} response") from None
    if isinstance(text, list):
        text = "".join(part.get("text", "") for part in text
                       if isinstance(part, dict))
    if not str(text).strip():
        raise AIRequestError(None, f"empty {provider} response")
    return str(text).strip()


OPENAI_PROVIDERS = (
    {"name": "Groq", "key_env": "GROQ_API_KEY",
     "model_env": "GROQ_MODEL",
     "default_model": "llama-3.3-70b-versatile",
     "url": "https://api.groq.com/openai/v1/chat/completions",
     "extra_headers": {}},
    {"name": "OpenRouter", "key_env": "OPENROUTER_API_KEY",
     "model_env": "OPENROUTER_MODEL",
     "default_model": "deepseek/deepseek-chat-v3-0324:free",
     "url": "https://openrouter.ai/api/v1/chat/completions",
     "extra_headers": {
         "HTTP-Referer": "https://shoplenden.onrender.com",
         "X-Title": "ShopPulse"}},
    {"name": "Mistral", "key_env": "MISTRAL_API_KEY",
     "model_env": "MISTRAL_MODEL",
     "default_model": "mistral-small-latest",
     "url": "https://api.mistral.ai/v1/chat/completions",
     "extra_headers": {}},
)
ALL_KEY_ENVS = ("GEMINI_API_KEY",) + tuple(
    p["key_env"] for p in OPENAI_PROVIDERS)


def _has_any_key():
    return any(_provider_key(env) for env in ALL_KEY_ENVS)


def ask_ai_with_diagnostics(prompt, history=None, system=SYSTEM_PROMPT):
    """Gemini -> Groq -> OpenRouter -> Mistral. (answer, diagnostics)"""
    history = _clean_history(history)
    diagnostics = {}
    gemini_key = _provider_key("GEMINI_API_KEY")
    provider_keys = {p["name"]: _provider_key(p["key_env"])
                     for p in OPENAI_PROVIDERS}
    secrets = tuple(k for k in [gemini_key, *provider_keys.values()] if k)

    def note(provider, model, auth, exc):
        status = getattr(exc, "status", None)
        message = _sanitize_error(getattr(exc, "message", exc), secrets)
        logger.warning(
            "AI provider failure provider=%s model=%s status=%s "
            "error=%s", provider, model, status, message)
        diagnostics[(provider, model)] = (
            f"{provider} {model} "
            f"{'HTTP ' + str(status) if status else 'network error'}"
            f": {message}")

    if gemini_key:
        contents = [
            {"role": "user" if t["role"] == "user" else "model",
             "parts": [{"text": t["text"]}]} for t in history]
        if contents and contents[-1]["role"] == "user":
            contents[-1]["parts"].append({"text": prompt})
        else:
            contents.append({"role": "user", "parts": [{"text": prompt}]})
        for model in _gemini_models():
            config = {"temperature": 0.4, "maxOutputTokens": 800}
            thinking = _thinking_config(model)
            if thinking:
                config["thinkingConfig"] = thinking
                if "thinkingLevel" in thinking:
                    config["maxOutputTokens"] = 2048
            payload = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": contents,
                "generationConfig": config,
            }
            base = ("https://generativelanguage.googleapis.com/v1beta/"
                    "models/" + urllib.parse.quote(model, safe="-._")
                    + ":generateContent")
            attempts = [
                ("header", base, {"x-goog-api-key": gemini_key}),
                ("query", base + "?key=" + urllib.parse.quote(
                    gemini_key, safe=""), {}),
            ]
            for auth, url, headers in attempts:
                try:
                    data = _post_json(url, payload, headers)
                    return _extract_gemini_text(data), []
                except Exception as exc:
                    note("Gemini", model, auth, exc)
                    if not (auth == "header" and getattr(
                            exc, "status", None)
                            in AUTH_FALLBACK_STATUSES):
                        break
    else:
        diagnostics[("Gemini", "config")] = (
            "Gemini not configured (GEMINI_API_KEY missing)")

    messages = [{"role": "system", "content": system}]
    messages += [{"role": t["role"], "content": t["text"]}
                 for t in history]
    messages.append({"role": "user", "content": prompt})
    for provider in OPENAI_PROVIDERS:
        key = provider_keys[provider["name"]]
        if not key:
            diagnostics[(provider["name"], "config")] = (
                f"{provider['name']} backup not configured "
                f"({provider['key_env']} missing)")
            continue
        model = ((getattr(settings, provider["model_env"], "") or "")
                 .strip() or provider["default_model"])
        try:
            data = _post_json(
                provider["url"],
                {"model": model, "messages": messages,
                 "temperature": 0.4, "max_tokens": 800},
                {"Authorization": "Bearer " + key,
                 **provider["extra_headers"]})
            return _extract_openai_text(data, provider["name"]), []
        except Exception as exc:
            note(provider["name"], model, "header", exc)
    return "", list(diagnostics.values())


def answer_question(question, data, history=None,
                    show_diagnostics=False):
    """AI answer from live shop data; rules fallback if no key/fail."""
    prompt = ("LIVE SHOP DATA (current, this shop only):\n"
              + build_context(data)
              + "\n\nSHOPKEEPER QUESTION: " + question)
    ai, diagnostics = ask_ai_with_diagnostics(prompt, history=history)
    if ai:
        return ai
    lang = detect_language(question)
    if _has_any_key():
        prefix = ("দুঃখিত, AI service-এ এখন যোগাযোগ করা যাচ্ছে না। "
                  "দোকানের বর্তমান হিসাব থেকে উত্তর দিলাম:\n\n"
                  if lang == "bn" else
                  "Sorry, the AI service could not be reached right "
                  "now. Here is the answer from your live shop data:\n\n")
    else:
        prefix = ("AI key বসানো নেই, তাই দোকানের বর্তমান হিসাব থেকে "
                  "সরাসরি উত্তর দিলাম:\n\n" if lang == "bn" else
                  "AI key is not set, so here is the answer from "
                  "your live shop data:\n\n")
    answer = prefix + fallback_answer(question, data)
    if show_diagnostics and diagnostics:
        answer += "\n\nDiagnostic: " + "; ".join(diagnostics) + "."
    return answer

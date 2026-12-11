#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
بوت تيليجرام بيرد في الجروبات بذكاء، على مفتاح Gemini المجاني.

الفكرة ببساطة:
1. البوت بيسأل تيليجرام كل شوية "فيه رسايل جديدة؟" (long polling) - مش محتاج سيرفر عام ولا webhook.
2. لما توصل رسالة، بنبعت آخر كام رسالة من نفس الشات + الرسالة الجديدة لموديل Gemini.
3. بناخد الرد ونبعته في الشات.

كل الإعدادات من متغيرات البيئة (شوف ملف .env.example).
"""

import logging
import os
import re
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# تحميل ملف .env لو موجود (للتشغيل على جهازك). على Render المتغيرات بتيجي من اللوحة.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# ==========================================================
# 1) الإعدادات - كلها من متغيرات البيئة
# ==========================================================


def env(name: str, default: str = "") -> str:
    """قراءة متغير بيئة كنص نظيف (من غير مسافات زيادة)."""
    return (os.getenv(name) or default).strip()


TELEGRAM_TOKEN = env("TELEGRAM_TOKEN")
GEMINI_API_KEY = env("GEMINI_API_KEY")

# اسم الموديل الأساسي. gemini-3.5-flash-lite مجاني وسريع ومستقر.
# (gemini-3.8-flash أقوى بس بيرجع 503 "high demand" كتير)
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-3.5-flash-lite")

# موديل احتياطي بيتجرب لو الأساسي رجع 429/5xx
GEMINI_FALLBACK_MODEL = env("GEMINI_FALLBACK_MODEL", "gemini-flash-latest")

# شخصية البوت (System prompt). سيبها فاضية عشان تستخدم الافتراضية تحت.
BOT_PERSONA = env("BOT_PERSONA") or (
    "انت مساعد ذكي موجود في جروب تيليجرام.\n"
    "بتتكلم عربي مصري طبيعي، زي واحد من الشلة، مش زي روبوت.\n"
    "ردودك قصيرة ومباشرة: من سطر لخمس سطور، إلا لو السؤال محتاج تفصيل حقيقي.\n"
    "مبتستخدمش مارك داون ولا رموز تنسيق (** أو ## أو `).\n"
    "لو مش متأكد من حاجة، قول إنك مش متأكد. متألفش معلومات ولا مصادر ولا أرقام.\n"
    "لو السؤال عن طب أو قانون أو فلوس، نبه إن ده كلام عام ويستشير مختص.\n"
    "في الجروبات: رد على اللي بيكلمك، ومتعلقش على كل رسالة في الشات."
)

# all     = يرد على كل رسالة في الجروب (زي بوتات الـ AI)
# mention = يرد بس لما حد يعمله منشن أو يرد على رسالة منه
GROUP_MODE = env("GROUP_MODE", "all").lower()

# عدد الرسايل اللي بنفتكرها من كل شات (سياق المحادثة)
CONTEXT_TURNS = int(env("CONTEXT_TURNS", "12") or 12)

# سقف أمان: أقصى عدد ردود في الدقيقة في نفس الشات (يحمي حصة الـ API المجانية)
MAX_REPLIES_PER_MINUTE = int(env("MAX_REPLIES_PER_MINUTE", "6") or 6)

# أقصى طول للرد الواحد قبل ما نقسمه على كذا رسالة (حد تيليجرام 4096)
MAX_MESSAGE_CHARS = 3500

# أقصى مجموع حروف محفوظة في سياق الشات الواحد
MAX_HISTORY_CHARS = 6000

# المنفذ اللي سيرفر الصحة بيسمع عليه (Render بيديه تلقائيًا)
PORT = int(env("PORT", "8080") or 8080)

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("bot")

HELP_TEXT = (
    "أهلاً 👋\n"
    "أنا بوت ذكاء اصطناعي شغال على Gemini.\n\n"
    "/reset - يمسح سياق المحادثة ويبدأ من الأول\n"
    "/help - الرسالة دي\n\n"
    "في الجروب: اكتب سؤالك عادي، أو اعملي منشن."
)


# ==========================================================
# 2) الذاكرة: سياق المحادثة لكل شات
# ==========================================================

# شكل البيانات: { chat_id: [ {"role": "user"|"model", "text": "..."} , ... ] }
HISTORY: dict = {}
HISTORY_LOCK = threading.Lock()


def history_of(chat_id: int) -> list:
    """هات سياق الشات، ولو مش موجود اعمله."""
    return HISTORY.setdefault(chat_id, [])


def push_history(chat_id: int, role: str, text: str) -> None:
    """ضيف رسالة للسياق، واقصه لو زاد عن الحد."""
    with HISTORY_LOCK:
        turns = history_of(chat_id)
        turns.append({"role": role, "text": text})

        # نقص عدد الرسايل
        while len(turns) > CONTEXT_TURNS:
            turns.pop(0)

        # نقص الحجم الكلي (بنحافظ على آخر رسالتين على الأقل)
        while len(turns) > 2 and sum(len(t["text"]) for t in turns) > MAX_HISTORY_CHARS:
            turns.pop(0)


def reset_history(chat_id: int) -> None:
    """امسح سياق الشات."""
    with HISTORY_LOCK:
        HISTORY.pop(chat_id, None)


# ==========================================================
# 3) كلام تيليجرام (Telegram Bot API)
# ==========================================================


def tg(method: str, **params):
    """نداء أي دالة في Telegram Bot API. بيرجع النتيجة أو None لو فشل."""
    url = f"{TELEGRAM_API}/{method}"
    try:
        res = requests.post(url, json=params, timeout=60)
    except requests.RequestException as exc:
        log.warning("تيليجرام %s فشل (شبكة): %s", method, exc)
        return None

    # تيليجرام طلب مننا نهدي شوية (rate limit)
    if res.status_code == 429:
        wait = 3
        try:
            wait = int(res.json().get("parameters", {}).get("retry_after", 3))
        except Exception:
            pass
        log.warning("تيليجرام قال استنى %s ثانية (%s)", wait, method)
        time.sleep(min(wait, 30))
        return None

    if not res.ok:
        log.warning("تيليجرام %s رجع %s: %s", method, res.status_code, res.text[:200])
        return None

    try:
        return res.json().get("result")
    except Exception:
        return None


def send_message(chat_id: int, text: str, reply_to: int = None):
    """ابعت رسالة نصية عادية (من غير parse_mode عشان مفيش أخطاء تنسيق)."""
    params = {"chat_id": chat_id, "text": text}
    if reply_to:
        params["reply_parameters"] = {
            "message_id": reply_to,
            "allow_sending_without_reply": True,
        }
    return tg("sendMessage", **params)


def send_long(chat_id: int, text: str, reply_to: int = None) -> None:
    """ابعت رد طويل مقسّم على كذا رسالة."""
    for chunk in split_text(text):
        send_message(chat_id, chunk, reply_to)
        reply_to = None  # الرد بيربط بأول رسالة بس


def split_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list:
    """اقسم نص طويل على حدود أسطر/كلمات من غير ما تقطع كلمة في النص."""
    text = (text or "").strip()
    if not text:
        return []
    chunks = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return chunks


def clean_markdown(text: str) -> str:
    """شيل علامات المارك داون لأننا بنبعت نص عادي (تيليجرام كان هيوريها حرفيًا)."""
    text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "")
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"\1", text, flags=re.S)
    text = re.sub(r"__(.+?)__", r"\1", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"(?m)^\s*#{1,6}\s*", "", text)
    return text.strip()


# ==========================================================
# 4) الموديل: Gemini
# ==========================================================


def ask_gemini(chat_id: int) -> str:
    """
    ابعت سياق الشات للموديل وارجع الرد كنص.
    بيرجع نص فاضي لو حصلت مشكلة.
    """
    with HISTORY_LOCK:
        turns = list(history_of(chat_id))

    contents = [
        {"role": t["role"], "parts": [{"text": t["text"]}]}
        for t in turns
        if t["text"]
    ]
    body = {
        "systemInstruction": {"parts": [{"text": BOT_PERSONA}]},
        "contents": contents,
        # ٢٠٤٨ لأن الموديل بيستهلك جزء من الحد في "التفكير" قبل ما يكتب الرد
        "generationConfig": {"maxOutputTokens": 2048},
    }
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }

    # بنجرب الموديل الأساسي الأول، ولو واقع (503/429) بنروح للموديل الاحتياطي
    models = [m for m in [GEMINI_MODEL, GEMINI_FALLBACK_MODEL] if m]

    for model in models:
        url = GEMINI_URL.format(model=model)
        for attempt in range(1, 3):
            try:
                res = requests.post(url, json=body, headers=headers, timeout=90)
            except requests.RequestException as exc:
                log.warning("Gemini فشل (شبكة، %s محاولة %s): %s", model, attempt, exc)
                time.sleep(2 * attempt)
                continue

            # 429 = تعدينا حدود الطبقة المجانية، 5xx = مزحوم/مشكلة عند جوجل
            if res.status_code in (429, 500, 502, 503, 504):
                log.warning("Gemini رجع %s على %s (محاولة %s)", res.status_code, model, attempt)
                time.sleep(2 * attempt)
                continue

            if not res.ok:
                # 400/403 مثلاً: مش هيحل بإعادة المحاولة على نفس الموديل
                log.error("Gemini رجع %s على %s: %s", res.status_code, model, res.text[:300])
                break

            try:
                data = res.json()
            except Exception:
                log.error("رد Gemini مش JSON سليم")
                break

            candidates = data.get("candidates") or []
            if not candidates:
                feedback = data.get("promptFeedback", {}).get("blockReason")
                log.warning("مفيش رد من الموديل (سبب محتمل: %s)", feedback)
                return ""

            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if text.strip():
                return text.strip()

    return ""


# ==========================================================
# 5) منطق الرد
# ==========================================================

# حد المعدل: { chat_id: deque[timestamps] }
SENT_TIMES: dict = {}


def rate_ok(chat_id: int) -> bool:
    """هل مسموح نرد دلوقتي؟ (حماية لحصة الـ API المجانية)"""
    now = time.time()
    times = SENT_TIMES.setdefault(chat_id, deque())
    while times and now - times[0] > 60:
        times.popleft()
    if len(times) >= MAX_REPLIES_PER_MINUTE:
        return False
    times.append(now)
    return True


def sender_name(message: dict) -> str:
    """اسم اللي بعت الرسالة، عشان الموديل يعرف مين بيتكلم في الجروب."""
    user = message.get("from") or {}
    name = " ".join(
        p for p in [user.get("first_name"), user.get("last_name")] if p
    ).strip()
    return name or user.get("username") or "حد"


def is_addressed_to_bot(message: dict, bot_id: int, bot_username: str) -> bool:
    """هل الرسالة موجهة للبوت؟ (منشن @ أو رد على رسالة منه)"""
    reply_to = message.get("reply_to_message") or {}
    if (reply_to.get("from") or {}).get("id") == bot_id:
        return True

    text = message.get("text") or ""
    if bot_username and f"@{bot_username}".lower() in text.lower():
        return True

    for entity in message.get("entities") or []:
        if entity.get("type") == "text_mention":
            if (entity.get("user") or {}).get("id") == bot_id:
                return True
    return False


def handle_update(update: dict, bot_id: int, bot_username: str) -> None:
    """معالجة تحديث واحد جاي من تيليجرام."""
    message = update.get("message")
    if not message:
        return

    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    chat_type = chat.get("type")
    sender = message.get("from") or {}

    if not chat_id or chat_type == "channel":
        return
    # منردش على بوتات تانية (ده بيمنع لوب لا نهائي)
    if sender.get("is_bot"):
        return

    text = (message.get("text") or "").strip()
    is_private = chat_type == "private"

    # رسالة من غير نص (صورة/ستيكر/فيديو)
    if not text:
        if is_private:
            send_message(chat_id, "معلش، أنا بقرا النصوص بس دلوقتي.")
        return

    # أوامر
    if text.startswith("/"):
        command = text.split()[0].split("@")[0].lower()
        if command in ("/start", "/help"):
            send_message(chat_id, HELP_TEXT)
            return
        if command == "/reset":
            reset_history(chat_id)
            send_message(chat_id, "تم، مسحت سياق المحادثة ✅")
            return
        return  # أي أمر تاني مش بتاعنا، نتجاهله

    # في الجروب: نرد حسب الوضع
    addressed = is_addressed_to_bot(message, bot_id, bot_username)
    if not is_private:
        if GROUP_MODE == "mention" and not addressed:
            return

        # شيل منشن البوت من النص عشان الموديل ميتلخبطش
        if bot_username:
            cleaned = re.sub(
                r"@" + re.escape(bot_username) + r"\b", "", text, flags=re.IGNORECASE
            ).strip()
            if not cleaned:
                send_message(chat_id, HELP_TEXT)
                return
            text = cleaned

    if not rate_ok(chat_id):
        log.info("تخطينا رسالة: تعدينا حد المعدل في الشات %s", chat_id)
        return

    # "بيكتب..." عشان الناس تعرف إنه بيرد
    tg("sendChatAction", chat_id=chat_id, action="typing")

    # في الجروبات بنحط اسم اللي بعت عشان الموديل يفرق بين الناس
    user_line = text if is_private else f"{sender_name(message)}: {text}"
    push_history(chat_id, "user", user_line)

    reply = ask_gemini(chat_id)

    if not reply:
        send_message(chat_id, "مش قادر أرد دلوقتي، جرّب تاني بعد شوية 🙏")
        return

    push_history(chat_id, "model", reply)

    reply = clean_markdown(reply)
    # في الجروبات: نربط الرد بالرسالة لو كان في منشن أو رد علينا
    reply_to = message.get("message_id") if (not is_private and addressed) else None
    send_long(chat_id, reply, reply_to)


# ==========================================================
# 6) سيرفر صحة صغير (مطلوب عشان Render يفتكرنا Web Service)
# ==========================================================


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"bot is alive"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, *args):
        pass  # مش عايزين لوج لكل ping


def start_health_server() -> None:
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    except OSError as exc:
        log.warning("المنفذ %s مش متاح (%s) - البوت هيكمل من غيره", PORT, exc)
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("سيرفر الصحة شغال على المنفذ %s", PORT)


# ==========================================================
# 7) الحلقة الرئيسية: long polling
# ==========================================================


def main() -> None:
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
        log.error("ناقص TELEGRAM_TOKEN أو GEMINI_API_KEY في متغيرات البيئة")
        sys.exit(1)

    start_health_server()

    me = tg("getMe") or {}
    bot_id = me.get("id")
    bot_username = me.get("username") or ""
    if not bot_id:
        log.error("التوكن غلط أو تيليجرام مش رادّ. اتأكد من TELEGRAM_TOKEN")
        sys.exit(1)

    log.info("شغال كـ @%s | الموديل: %s | وضع الجروب: %s", bot_username, GEMINI_MODEL, GROUP_MODE)

    offset = 0
    while True:
        try:
            updates = tg(
                "getUpdates",
                offset=offset,
                timeout=30,
                allowed_updates=["message"],
            )
        except KeyboardInterrupt:
            log.info("قفلنا البوت")
            return

        if updates is None:
            # في مشكلة (شبكة أو 409 مع نسخة تانية شغالة)
            time.sleep(5)
            continue

        for update in updates:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            try:
                handle_update(update, bot_id, bot_username)
            except Exception:
                log.exception("خطأ في معالجة تحديث")

        if not updates:
            # لوب فاضية: ناخد نفسنا شوية
            time.sleep(0.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

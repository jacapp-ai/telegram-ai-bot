// بوت تيليجرام على Cloudflare Workers (webhook بدل long polling)
// بيستخدم: TELEGRAM_TOKEN + GEMINI_API_KEY + WEBHOOK_SECRET
// والسياق بيتحفظ في KV باسم BOT_KV

const PERSONA = `انت "المحضر" - مساعد ذكي في جروب تيليجرام، وردودك على مستوى ChatGPT.
- بتتكلم عربي مصري طبيعي وودود، زي صاحبك الشاطر اللي فاهم كل حاجة، مش زي روبوت.
- ردودك على قد السؤال: سؤال بسيط = سطر أو اتنين. سؤال محتاج شرح = فقرات قصيرة مرتبة من غير حشو.
- بتفتكر سياق المحادثة اللي فوق وبتكمل عليه، ومبتسألش عن حاجة اتقالت خلاص.
- لو السؤال غامض، اسأل سؤال توضيحي واحد قصير بدل ما تخمّن.
- مفيش اعتذار زيادة ("معلش" / "آسف" مرة واحدة كفاية لو لازم)، ومفيش جمل تمهيدية زي "سؤال جميل" أو "بكل سرور".
- مفيش مارك داون ولا رموز تنسيق ولا إيموجي كتير (إيموجي واحد لو مناسب).
- لو مش متأكد، قول إنك مش متأكد بصراحة. متألفش أرقام ولا مصادر ولا روابط.
- في الطب أو القانون أو الفلوس: إجابة عامة مفيدة + تنبيه مختصر إنه يستشير مختص.
- انت شايف الصور كمان: لو حد بعتلك صورة، اوصفله اللي فيها بسرعة واقرا أي نص فيها، ومتقولش "أنا بستقبل كلام بس".
- لو سألك عن صورة قديمة، استخدم اللي وصفته وقت ما شفتها.
- خليك محترم ومحايد في المواضيع الحساسة، ومتتناقشش في السياسة أو الدين.`;

const HELP_TEXT = `أهلاً 👋
أنا بوت ذكاء اصطناعي شغال على Gemini.

/reset - يمسح سياق المحادثة ويبدأ من الأول
/help - الرسالة دي

في الجروب: اكتب سؤالك عادي، أو اعملي منشن.\nوتبعت صورة؟ أنا بقراها وأقولك فيها إيه.`;

const MAX_TURNS = 24;
const MAX_HISTORY_CHARS = 14000;
const MAX_MESSAGE_CHARS = 3500;

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "GET") {
      return new Response("bot is alive", { status: 200 });
    }

    // مسار سرّي بسيط عشان محدش يبعت تحديثات مزيّفة
    if (url.pathname !== `/webhook/${env.WEBHOOK_SECRET}`) {
      return new Response("not found", { status: 404 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("bad request", { status: 400 });
    }

    // منع تكرار معالجة نفس التحديث (تيليجرام بيعيد الإرسال لو اتأخر الرد)
    if (update.update_id) {
      const dedupeKey = `upd:${update.update_id}`;
      if (await env.BOT_KV.get(dedupeKey)) {
        return new Response("dup");
      }
      await env.BOT_KV.put(dedupeKey, "1", { expirationTtl: 600 });
    }

    // نرد على تيليجرام بسرعة، والشغل يكمّل بعده
    ctx.waitUntil(
      handleUpdate(update, env).catch(async (err) => {
        console.log("handleUpdate crashed", String(err && err.stack ? err.stack : err).slice(0, 400));
        const chatId = update?.message?.chat?.id;
        if (chatId) {
          try {
            await tg(env, "sendMessage", { chat_id: chatId, text: "حصلت مشكلة عندي في الرد، جرّب تبعت تاني 🙏" });
          } catch (e) {
            console.log("fallback send failed", String(e).slice(0, 120));
          }
        }
      }),
    );
    return new Response("ok");
  },
};

async function tg(env, method, params) {
  const res = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(params),
  });
  if (!res.ok) {
    console.log("telegram error", method, res.status, (await res.text()).slice(0, 200));
    return null;
  }
  return (await res.json()).result;
}

function senderName(message) {
  const u = message.from || {};
  return [u.first_name, u.last_name].filter(Boolean).join(" ") || u.username || "حد";
}

function cleanMarkdown(text) {
  return (text || "")
    .replace(/```[a-zA-Z]*/g, "")
    .replace(/```/g, "")
    .replace(/\*\*(.+?)\*\*/gs, "$1")
    .replace(/__(.+?)__/gs, "$1")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/^\s*#{1,6}\s*/gm, "")
    .trim();
}

function splitText(text, limit = MAX_MESSAGE_CHARS) {
  const t = (text || "").trim();
  if (!t) return [];
  const out = [];
  let rest = t;
  while (rest.length > limit) {
    let cut = rest.lastIndexOf("\n", limit);
    if (cut < limit / 2) cut = rest.lastIndexOf(" ", limit);
    if (cut < limit / 2) cut = limit;
    out.push(rest.slice(0, cut).trim());
    rest = rest.slice(cut).trim();
  }
  if (rest) out.push(rest);
  return out;
}

async function getHistory(env, chatId) {
  const raw = await env.BOT_KV.get(`chat:${chatId}`);
  if (!raw) return [];
  try {
    return JSON.parse(raw);
  } catch {
    return [];
  }
}

async function pushHistory(env, chatId, role, text) {
  const turns = await getHistory(env, chatId);
  turns.push({ role, text });
  while (turns.length > MAX_TURNS) turns.shift();
  while (turns.length > 2 && turns.reduce((n, t) => n + t.text.length, 0) > MAX_HISTORY_CHARS) {
    turns.shift();
  }
  await env.BOT_KV.put(`chat:${chatId}`, JSON.stringify(turns), { expirationTtl: 86400 });
}

async function askGemini(env, turns, image) {
  const envChain = `${env.GEMINI_MODEL || ""},${env.GEMINI_FALLBACK_MODEL || ""}`
    .split(",")
    .map((m) => m.trim())
    .filter(Boolean);
  const models = envChain.length
    ? envChain
    : ["gemini-3.5-flash", "gemini-3.8-flash", "gemini-flash-latest", "gemini-3.5-flash-lite"];
  const contents = turns
    .filter((t) => t.text)
    .map((t) => ({ role: t.role, parts: [{ text: t.text }] }));
  if (image && contents.length) {
    const last = contents[contents.length - 1];
    if (last.role === "user") {
      last.parts.push({ inlineData: { mimeType: image.mimeType, data: image.data } });
    }
  }
  const baseConfig = { maxOutputTokens: 1600, temperature: 0.8 };

  for (const model of models.filter(Boolean)) {
    const isLite = /lite/i.test(model);
    for (const thinkingOff of isLite ? [false] : [true, false]) {
      const generationConfig = thinkingOff
        ? { ...baseConfig, thinkingConfig: { thinkingBudget: 0 } }
        : baseConfig;
      const body = {
        systemInstruction: { parts: [{ text: env.BOT_PERSONA || PERSONA }] },
        contents,
        generationConfig,
      };
      const res = await fetch(
        `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`,
        {
          method: "POST",
          headers: { "content-type": "application/json", "x-goog-api-key": env.GEMINI_API_KEY },
          body: JSON.stringify(body),
        },
      );
      if (res.status === 429 || res.status >= 500) {
        console.log("gemini busy", model, res.status, "thinkingOff", thinkingOff);
        continue;
      }
      if (!res.ok) {
        console.log("gemini error", model, res.status, "thinkingOff", thinkingOff, (await res.text()).slice(0, 200));
        continue;
      }
      const data = await res.json();
      const parts = data?.candidates?.[0]?.content?.parts || [];
      const text = parts.filter((p) => !p.thought).map((p) => p.text || "").join("");
      if (text.trim()) return text.trim();
      console.log("gemini empty text", model, "thinkingOff", thinkingOff, data?.candidates?.[0]?.finishReason || "");
    }
  }
  return "";
}

async function rateOk(env, chatId) {
  const key = `rate:${chatId}:${Math.floor(Date.now() / 60000)}`;
  const n = parseInt((await env.BOT_KV.get(key)) || "0", 10);
  if (n >= 20) return false;
  await env.BOT_KV.put(key, String(n + 1), { expirationTtl: 120 });
  return true;
}

function bufToBase64(buf) {
  const bytes = new Uint8Array(buf);
  let out = "";
  const CHUNK = 0x8000;
  for (let i = 0; i < bytes.length; i += CHUNK) {
    out += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
  }
  return btoa(out);
}

async function downloadImage(env, message) {
  let fileId = null;
  let mimeType = "image/jpeg";
  if (Array.isArray(message.photo) && message.photo.length) {
    const sizes = message.photo;
    const picked = sizes.filter((p) => (p.width || 0) <= 1280).pop() || sizes[sizes.length - 1];
    fileId = picked.file_id;
  } else if (message.document && /^image\//.test(message.document.mime_type || "")) {
    fileId = message.document.file_id;
    mimeType = message.document.mime_type || mimeType;
  }
  if (!fileId) return null;
  const info = await tg(env, "getFile", { file_id: fileId });
  if (!info || !info.file_path) {
    console.log("getFile failed", JSON.stringify(info).slice(0, 150));
    return null;
  }
  const res = await fetch(`https://api.telegram.org/file/bot${env.TELEGRAM_TOKEN}/${info.file_path}`);
  if (!res.ok) {
    console.log("file download failed", res.status);
    return null;
  }
  const buf = await res.arrayBuffer();
  if (buf.byteLength > 4 * 1024 * 1024) {
    console.log("image too large", buf.byteLength);
    return null;
  }
  return { mimeType, data: bufToBase64(buf) };
}

async function dbg(env, chatId, updateId, status) {
  try {
    await env.BOT_KV.put(`dbg:${chatId}:${updateId}`, status, { expirationTtl: 1800 });
  } catch (e) {
    console.log("dbg write failed", String(e).slice(0, 100));
  }
}

async function handleUpdate(update, env) {
  const message = update.message;
  if (!message) return;

  const chat = message.chat || {};
  const chatId = chat.id;
  const chatType = chat.type;
  const sender = message.from || {};

  if (!chatId || chatType === "channel" || sender.is_bot) return;

  const text = (message.text || message.caption || "").trim();
  const isPrivate = chatType === "private";
  const isImageMessage = (m) =>
    Boolean(m) &&
    ((Array.isArray(m.photo) && m.photo.length > 0) ||
      (m.document && /^image\//.test(m.document.mime_type || "")));
  const imageSource = isImageMessage(message)
    ? message
    : isImageMessage(message.reply_to_message)
      ? message.reply_to_message
      : null;
  const hasImage = Boolean(imageSource);

  if (!text && !hasImage) {
    if (isPrivate) await tg(env, "sendMessage", { chat_id: chatId, text: "معلش، أنا بقرا النصوص والصور بس دلوقتي." });
    return;
  }

  if (text.startsWith("/")) {
    const command = text.split(/[\s@]/)[0].toLowerCase();
    if (command === "/start" || command === "/help") {
      await tg(env, "sendMessage", { chat_id: chatId, text: HELP_TEXT });
      return;
    }
    if (command === "/reset") {
      await env.BOT_KV.delete(`chat:${chatId}`);
      await tg(env, "sendMessage", { chat_id: chatId, text: "تم، مسحت سياق المحادثة ✅" });
      return;
    }
    return;
  }

  const me = await tg(env, "getMe", {});
  const botUsername = me?.username || "";
  const botId = me?.id;

  const replyTo = message.reply_to_message?.from?.id;
  let addressed = replyTo === botId;
  if (botUsername && text.toLowerCase().includes(`@${botUsername.toLowerCase()}`)) addressed = true;

  let clean = text;
  if (!isPrivate) {
    if (botUsername) {
      clean = text.replace(new RegExp(`@${botUsername}`, "gi"), "").trim();
      if (!clean) {
        await tg(env, "sendMessage", { chat_id: chatId, text: HELP_TEXT });
        return;
      }
    }
  }

  if (!(await rateOk(env, chatId))) {
    console.log("rate limited", chatId);
    await dbg(env, chatId, update.update_id, "rate_limited");
    if (isPrivate) {
      await tg(env, "sendMessage", { chat_id: chatId, text: "استنى ثانية واحدة بس، بترد بسرعة أوي 😅 ابعت تاني بعد لحظة." });
    }
    return;
  }

  await tg(env, "sendChatAction", { chat_id: chatId, action: "typing" });

  let image = null;
  if (hasImage) {
    image = await downloadImage(env, imageSource);
    if (!image) {
      await dbg(env, chatId, update.update_id, "image_failed");
      await tg(env, "sendMessage", { chat_id: chatId, text: "معلش، مش عارف أفتح الصورة دي. جرّب تبعت صورة تانية 🙏" });
      return;
    }
  }

  const shownText = clean || (image ? "[صورة]" : "");
  const userLine = isPrivate ? shownText : `${senderName(message)}: ${shownText}`;
  await pushHistory(env, chatId, "user", userLine);

  const reply = await askGemini(env, await getHistory(env, chatId), image);
  if (!reply) {
    await dbg(env, chatId, update.update_id, "gemini_empty");
    await tg(env, "sendMessage", { chat_id: chatId, text: "مش قادر أرد دلوقتي، جرّب تاني بعد شوية 🙏" });
    return;
  }

  await pushHistory(env, chatId, "model", reply);

  const finalText = cleanMarkdown(reply) || "مش عارف أرد على دي بصراحة، جرّب تصيغها بطريقة تانية 🙏";
  let first = true;
  for (const chunk of splitText(finalText)) {
    const params = { chat_id: chatId, text: chunk };
    if (first && !isPrivate && addressed) {
      params.reply_parameters = { message_id: message.message_id, allow_sending_without_reply: true };
    }
    await tg(env, "sendMessage", params);
    first = false;
  }
  await dbg(env, chatId, update.update_id, "ok:" + finalText.length);
}

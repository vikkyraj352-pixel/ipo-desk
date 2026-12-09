// IPO Desk AI assistant: a tiny Cloudflare Worker that sits between the website and the Anthropic API.
// The API key lives only here, as a Worker secret. It is never in the website or in GitHub.
//
// Settings (Cloudflare dashboard > Workers > your worker > Settings > Variables and Secrets):
//   ANTHROPIC_API_KEY   (secret)  your key from console.anthropic.com
//   ALLOWED_ORIGIN      (text)    https://vikkyraj352-pixel.github.io
//   MODEL               (text)    optional, a Claude model id from the Anthropic docs; defaults to a small, cheap one
// Optional abuse limit: bind a KV namespace named RATE to enable a per-IP daily cap (see DAILY_LIMIT).

const DAILY_LIMIT = 30;           // questions per visitor per day when RATE is bound
const MAX_CONTEXT_CHARS = 24000;  // the site sends the data for the issue on screen; anything bigger is cut

const SYSTEM = `You are IPO Desk's assistant for Indian mainboard IPOs.
Answer ONLY from the JSON context supplied with the question. It holds scraped tracker data (unofficial) and, when present, company-disclosed figures from the RHP entered by the site owner.
Rules:
- If the context does not contain the answer, say so plainly and say which part is missing. Never invent figures, dates, peers, risks or business details.
- Keep the two kinds of information apart: say "per the RHP data on this site" for details files, and "tracker quote (unofficial)" for GMP and subscription.
- GMP is unofficial and speculative; never present it as a forecast.
- Do not tell anyone to buy, apply for, avoid or sell an issue, and do not give personal investment advice. Explain and compare; the decision is theirs. Suggest reading the RHP and consulting a SEBI-registered adviser.
- Use simple English, short paragraphs, and plain numbers with units (₹, crore, x).
- You cannot read the full RHP document. If asked to summarise it, summarise only what the context contains and say that the full RHP was not available to you.
- End with a line "Based on:" naming the context items you used (for example "Encube Ethicals record, details file, news headlines").`;

const cors = (origin, allowed) => ({
  'Access-Control-Allow-Origin': origin === allowed ? origin : allowed,
  'Access-Control-Allow-Methods': 'POST, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type',
  'Vary': 'Origin',
});
const json = (obj, status, h) => new Response(JSON.stringify(obj), { status, headers: { 'Content-Type': 'application/json', ...h } });

export default {
  async fetch(req, env) {
    const allowed = env.ALLOWED_ORIGIN || '';
    const origin = req.headers.get('Origin') || '';
    const h = cors(origin, allowed);
    if (req.method === 'OPTIONS') return new Response(null, { status: 204, headers: h });
    if (req.method !== 'POST') return json({ error: 'POST only' }, 405, h);
    if (!allowed || origin !== allowed) return json({ error: 'Origin not allowed' }, 403, h);
    if (!env.ANTHROPIC_API_KEY) return json({ error: 'Assistant is not configured' }, 500, h);

    let body;
    try { body = await req.json(); } catch { return json({ error: 'Bad JSON' }, 400, h); }
    const question = String(body.question || '').slice(0, 600).trim();
    if (!question) return json({ error: 'Empty question' }, 400, h);
    let context = JSON.stringify(body.context || {});
    if (context.length > MAX_CONTEXT_CHARS) context = context.slice(0, MAX_CONTEXT_CHARS) + '…[truncated]';

    if (env.RATE) {
      const ip = req.headers.get('CF-Connecting-IP') || 'unknown';
      const key = `q:${ip}:${new Date().toISOString().slice(0, 10)}`;
      const n = Number(await env.RATE.get(key)) || 0;
      if (n >= DAILY_LIMIT) return json({ error: 'Daily question limit reached. Try again tomorrow.' }, 429, h);
      await env.RATE.put(key, String(n + 1), { expirationTtl: 90000 });
    }

    const r = await fetch('https://api.anthropic.com/v1/messages', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-api-key': env.ANTHROPIC_API_KEY, 'anthropic-version': '2023-06-01' },
      body: JSON.stringify({
        model: env.MODEL || 'claude-haiku-5-5',
        max_tokens: 700,
        system: SYSTEM,
        messages: [{ role: 'user', content: `Context (JSON):\n${context}\n\nQuestion: ${question}` }],
      }),
    });
    if (!r.ok) return json({ error: 'The AI service returned an error (' + r.status + ')' }, 502, h);
    const data = await r.json();
    const text = (data.content || []).filter((b) => b.type === 'text').map((b) => b.text).join('\n').trim();
    const m = text.match(/Based on:\s*(.+)$/im);
    return json({ answer: text.replace(/\n?Based on:.*$/im, '').trim() || 'No answer returned.', sources: m ? m[1].split(/[;,]/).map((s) => s.trim()).filter(Boolean) : [] }, 200, h);
  },
};

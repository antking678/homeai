// Tools for the local data platform. Everything goes through the platform HTTP API (PLATFORM_URL + PLATFORM_API_TOKEN, see compose.yaml).
// Restart OpenClaw after changing this file: docker compose restart openclaw
const BASE = process.env.PLATFORM_URL || 'http://platform:8000';
const TOKEN = process.env.PLATFORM_API_TOKEN || '';

async function call(method, path, body) {
  const r = await fetch(BASE + path, {
    method,
    headers: { Authorization: `Bearer ${TOKEN}`, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(20000),
  });
  const text = await r.text();
  let data; try { data = JSON.parse(text); } catch { data = text; }
  if (!r.ok) return { ok: false, error: (data && data.detail) || text.slice(0, 300) };
  return data;
}
const qs = (o) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== undefined && v !== null && v !== '') p.set(k, String(v));
  const s = p.toString(); return s ? '?' + s : '';
};
const since = (days) => days ? new Date(Date.now() - days * 864e5).toISOString() : '';
const out = (v) => ({ content: [{ type: 'text', text: JSON.stringify(v) }], details: { ok: !(v && v.ok === false) }, isError: !!(v && v.ok === false) });
const obj = (properties, required = []) => ({ type: 'object', additionalProperties: false, required, properties });
const str = (description) => ({ type: 'string', description });
const int = (description) => ({ type: 'integer', description });
const TIME = 'time exactly as the user said it, e.g. "tomorrow 3pm", "Monday 8:00", "next Wednesday at 3:30pm", "in 3 days", "12/20 10am" (or Chinese like "明天 15:00"); the platform converts it';

// trim long records so small models' context isn't flooded
const trimRecords = (rows) => Array.isArray(rows) ? rows.map(r => ({ ...r, content: (r.content || '').slice(0, 400) })) : rows;

const TOOLS = [
  {
    name: 'records_search',
    description: 'Search incoming information: e-mail, chats, texts, newest first. For "any new / important e-mail" set only type and days (no keyword) and judge importance yourself. Use keyword only when the user names something specific (a person, company, topic).',
    parameters: obj({
      keyword: str('a specific word the user mentioned, e.g. a name or company; never words like "important"'), type: { type: 'string', enum: ['mail', 'chat', 'sms', 'other'], description: 'mail / chat / sms (texts)' },
      sender: str('sender (part of a name, e-mail address or chat id)'), thread: str('part of a chat conversation or group name'),
      days: int('only the last N days'), limit: int('max results, default 15'),
    }),
    run: async (a) => trimRecords(await call('GET', '/api/records' + qs({ kw: a.keyword, type: a.type, sender: a.sender, thread: a.thread, since: since(a.days), limit: a.limit || 15 }))),
  },
  {
    name: 'finance_query',
    description: 'Bank, card and wallet money. what=accounts: balances. what=transactions: a period summary with total spending, total income, '
      + 'the largest expenses and incomes, and spending by merchant. Spending and income are already separated and positive; use them as given. '
      + 'Transfers between the user\'s own accounts (card payments, wallet top-ups) and duplicate lines are already excluded; refunds already reduce spending. '
      + 'With several currencies the totals are per currency (e.g. {"USD": 120, "CNY": 30}); never add them up.',
    parameters: obj({
      what: { type: 'string', enum: ['accounts', 'transactions'] },
      period: { type: 'string', enum: ['this_month', 'last_month', 'this_year', 'last_7_days', 'last_30_days', 'last_90_days'],
                description: '"this month" → this_month, "last month" → last_month' },
      keyword: str('only transactions whose description contains this, e.g. a merchant'), account: str('part of an account or bank name'),
    }, ['what']),
    run: async (a) => {
      if (a.what === 'accounts') return call('GET', '/api/finance/accounts');
      const now = new Date(); const y = now.getFullYear(), m = now.getMonth();
      const d = (x) => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}-${String(x.getDate()).padStart(2, '0')}`;
      const ago = (n) => d(new Date(Date.now() - n * 864e5));
      const P = { this_month: [d(new Date(y, m, 1)), d(now)], last_month: [d(new Date(y, m - 1, 1)), d(new Date(y, m, 0))],
                  this_year: [d(new Date(y, 0, 1)), d(now)], last_7_days: [ago(7), d(now)], last_30_days: [ago(30), d(now)], last_90_days: [ago(90), d(now)] };
      const [since, until] = P[a.period || 'this_month'] || P.this_month;
      const rows = await call('GET', '/api/finance/transactions' + qs({ since, until, kw: a.keyword, account: a.account, limit: 1000 }));
      if (!Array.isArray(rows)) return rows;
      const r2 = (x) => Math.round(x * 100) / 100;
      const counted = rows.filter(r => r.counted !== false);
      const desc = (r) => (r.payee ? r.payee + ' · ' : '') + (r.description || '');
      const row = (r, sign) => ({ date: r.posted, amount: r2(sign * Number(r.amount)), currency: r.currency, description: desc(r), account: r.account, category: r.category || undefined });
      const out = counted.filter(r => Number(r.amount) < 0).map(r => row(r, -1));
      const refunds = counted.filter(r => Number(r.amount) > 0 && r.category === 'refund').map(r => row(r, 1));
      const inc = counted.filter(r => Number(r.amount) > 0 && r.category !== 'refund').map(r => row(r, 1));
      const byDesc = {}; for (const r of out) byDesc[r.description] = r2((byDesc[r.description] || 0) + r.amount);
      const sum = (xs) => { const t = {}; for (const r of xs) t[r.currency] = r2((t[r.currency] || 0) + r.amount); return t; };
      const flat = (t) => { const k = Object.keys(t); return k.length === 1 ? t[k[0]] : t; };
      const spend = sum(out); for (const [c, v] of Object.entries(sum(refunds))) spend[c] = r2((spend[c] || 0) - v);
      const cur = [...new Set(counted.map(r => r.currency))];
      return {
        period: `${since} to ${until}`, transactions: counted.length, excluded_transfers_or_duplicates: rows.length - counted.length,
        currency: cur.length === 1 ? cur[0] : cur,
        spending_total: flat(spend), refunds_total: flat(sum(refunds)), income_total: flat(sum(inc)),
        largest_spending: out.sort((p, q) => q.amount - p.amount).slice(0, 5),
        largest_income: inc.sort((p, q) => q.amount - p.amount).slice(0, 3),
        spending_by_description: Object.entries(byDesc).sort((p, q) => q[1] - p[1]).slice(0, 8).map(([k, v]) => ({ description: k, total: v })),
      };
    },
  },
  {
    name: 'task_add',
    description: 'Record something. kind: todo (no set time) / event (a set time, needs start_at) / reminder (a ping, needs remind_at) / follow_up. '
      + 'Quote the returned summary to the user (it has the real converted time). If it returns duplicate_of, the item exists: update it with task_update instead.',
    parameters: obj({
      title: str('one line saying what it is, with people/place; no time'),
      kind: { type: 'string', enum: ['todo', 'event', 'reminder', 'follow_up'] },
      role: { type: 'string', enum: ['act', 'observe', 'reminder'], description: 'act: the user does it; observe: waiting on someone (reply/delivery/payment); reminder: just a ping' },
      start_at: str('event start: ' + TIME), due_at: str('due: ' + TIME), remind_at: str('when to push a reminder to the phone: ' + TIME),
      repeat: { type: 'string', enum: ['', 'daily', 'weekly', 'monthly', 'yearly'], description: 'repeat the reminder' },
      next_review_at: str('for observe items, when to check on progress: ' + TIME),
      priority: { type: 'string', enum: ['low', 'normal', 'high', 'urgent'] },
      notes: str('extra details'), force: { type: 'boolean', description: 'true only when sure it is not a duplicate' },
    }, ['title', 'kind']),
    run: (a) => call('POST', '/api/tasks', { ...a, created_by: 'assistant' }),
  },
  {
    name: 'task_list',
    description: 'List recorded items. status: active (default) / done / all. Filter by kind, keyword, or the next N days.',
    parameters: obj({
      status: { type: 'string', enum: ['active', 'done', 'all'] }, kind: { type: 'string', enum: ['todo', 'event', 'reminder', 'follow_up'] },
      keyword: str('word in the title or notes'), within_days: int('only items timed within the next N days'),
    }),
    run: (a) => call('GET', '/api/tasks' + qs({ status: a.status || 'active', kind: a.kind, kw: a.keyword, days: a.within_days, limit: 40 })),
  },
  {
    name: 'task_update',
    description: 'Change a recorded item (id from task_list). Done: status=done; cancelled: status=cancelled; waiting on someone: status=waiting (change only status for these, never the title). New time: fill the time field; progress: one line of news. Quote the returned summary.',
    parameters: obj({
      id: int('item id'), status: { type: 'string', enum: ['open', 'waiting', 'done', 'cancelled'] },
      title: str('new title'), start_at: str(TIME), due_at: str(TIME), remind_at: str(TIME), next_review_at: str(TIME),
      role: { type: 'string', enum: ['act', 'observe', 'reminder'] }, priority: { type: 'string', enum: ['low', 'normal', 'high', 'urgent'] },
      progress: str('one line of progress, appended to the history'),
    }, ['id']),
    run: ({ id, ...rest }) => call('PATCH', `/api/tasks/${id}`, rest),
  },
  {
    name: 'notify_send',
    description: 'Push a message to the user\'s phone. Only when asked, or when something truly needs their attention now. level: info / important / urgent (gets through quiet hours).',
    parameters: obj({ title: str('title, under 60 characters'), body: str('text'), level: { type: 'string', enum: ['info', 'important', 'urgent'] } }, ['title']),
    run: (a) => call('POST', '/api/notify', { title: a.title, body: a.body || '', level: a.level || 'info', source: 'assistant' }),
  },
  {
    name: 'rule_add',
    description: 'Save a standing rule the user sets ("from now on …", "always …", "remember …"). Keep the user\'s wording. When it replaces an old rule, set replaces=old id.',
    parameters: obj({ text: str('the rule'), replaces: int('id of the rule it replaces') }, ['text']),
    run: (a) => call('POST', '/api/rules', a),
  },
  {
    name: 'rule_list',
    description: 'List all standing rules the user has set.',
    parameters: obj({}),
    run: () => call('GET', '/api/rules'),
  },
  {
    name: 'platform_status',
    description: 'Status and errors of every data source (mail, bank, chats …). Use for "is everything working" or "why no new mail".',
    parameters: obj({}),
    run: () => call('GET', '/api/status'),
  },
];

export default {
  id: 'platform-tools',
  register(api) {
    for (const t of TOOLS) {
      api.registerTool(() => ({
        name: t.name, label: t.name, description: t.description, parameters: t.parameters,
        catalogMode: 'direct-only',  // not hidden behind tool search: small models must see these directly
        async execute(_id, args = {}) {
          try { return out(await t.run(args || {})); }
          catch (e) { return out({ ok: false, error: `platform API unavailable: ${e.message || e}` }); }
        },
      }), { name: t.name, workspaceAccess: false });
    }
  },
};

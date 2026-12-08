// agent-roster browser broker: real Chrome/Chromium for sandboxed workers, without letting them run code outside.
//
// Workers cannot start a browser inside their CLI sandbox (macOS seatbelt denies the services Chrome needs). The
// broker runs next to the lane runner, bound to 127.0.0.1, and accepts only a declarative request:
//   POST /shot {"url": "http://127.0.0.1:5173/", "viewport": [390, 844], "full_page": true,
//               "actions": [{"click": "text=Start"}, {"fill": ["#email", "a@b.c"]}, {"press": "Enter"},
//                           {"wait": 500}, {"scroll": 800}, {"goto": "http://127.0.0.1:5173/lesson/2"}]}
// and returns JSON {png (base64), title, url, text (first 6000 chars), console_errors, failed_requests}.
// With "session": "name", the same tab (and its cookies, e.g. a login into the team's own preview) is kept for the next
// requests of that session, which may omit "url" to continue where the page is. A session closes after 30 idle
// minutes, or with POST /close {"session": "name"}.
// Any http(s) page can be opened: previews and the workers' own dev servers on 127.0.0.1 / localhost, and external
// sites. Pages are untrusted, so Chrome keeps its own sandbox on (on Ubuntu 24.04 install.sh adds the AppArmor rule
// it needs).
//
// Start: node browser-broker.js [port]   (PLAYWRIGHT_DIR = directory containing node_modules/playwright;
//        BROWSER_CHANNEL = chrome to use the installed Google Chrome, empty for Playwright's Chromium;
//        BROWSER_HEADED=1: a normal, non-headless Chromium, on the display in DISPLAY (the runner starts it under
//        xvfb-run); BROWSER_NO_SANDBOX=1 turns Chromium's own sandbox off — only when it cannot work on a host)
const http = require('http');
const path = require('path');
const pwDir = process.env.PLAYWRIGHT_DIR || __dirname;
const { chromium } = require(path.join(pwDir, 'node_modules', 'playwright'));
const PORT = +(process.argv[2] || process.env.BROWSER_BROKER_PORT || 41999);
const HEADED = process.env.BROWSER_HEADED === '1', NO_SANDBOX = process.env.BROWSER_NO_SANDBOX === '1';
function webPage(u) {
  try {
    const x = new URL(u);
    return x.protocol === 'http:' || x.protocol === 'https:';
  } catch (e) { return false; }
}

const SESSIONS = new Map();          // name -> {ctx, page, last, errors, failed}
const IDLE_MS = 30 * 60 * 1000, MAX_SESSIONS = 6;

let browserPromise = null;
function browser() {
  if (!browserPromise) {
    const channel = process.env.BROWSER_CHANNEL === undefined ? 'chrome' : process.env.BROWSER_CHANNEL;
    browserPromise = chromium.launch({ headless: !HEADED, chromiumSandbox: !NO_SANDBOX, ...(channel ? { channel } : {}) });
    browserPromise.then(b => b.on('disconnected', () => { browserPromise = null; SESSIONS.clear(); }),
                        () => { browserPromise = null; });
  }
  return browserPromise;
}

async function newTab(viewport) {
  const ctx = await (await browser()).newContext({ viewport });
  const tab = { ctx, page: await ctx.newPage(), last: Date.now(), errors: [], failed: [] };
  tab.page.on('console', m => { if (m.type() === 'error') tab.errors.push(m.text().slice(0, 300)); });
  tab.page.on('pageerror', e => tab.errors.push(String(e).slice(0, 300)));
  tab.page.on('requestfailed', r => tab.failed.push(r.url().slice(0, 200)));
  return tab;
}

async function closeSession(name) {
  const tab = SESSIONS.get(name);
  SESSIONS.delete(name);
  if (tab) await tab.ctx.close().catch(() => {});
}

setInterval(() => {
  for (const [name, tab] of SESSIONS) if (Date.now() - tab.last > IDLE_MS) closeSession(name);
}, 60 * 1000).unref();

async function withRetry(req) {
  try { return await shot(req); }
  catch (e) {
    const b = browserPromise && await browserPromise.catch(() => null);
    if (b && b.isConnected()) throw e;          // a page error, not a dead browser
    browserPromise = null;                       // relaunch once
    return await shot(req);
  }
}

async function shot(req) {
  const name = req.session === undefined || req.session === null ? null : String(req.session);
  if (name !== null && !/^[A-Za-z0-9_-]{1,40}$/.test(name)) throw new Error('session: letters, digits, - and _');
  const hasUrl = req.url !== undefined && req.url !== null;
  if (hasUrl && !webPage(req.url)) throw new Error('only http(s) pages can be opened');
  const [w, h] = Array.isArray(req.viewport) ? req.viewport : [1280, 800];
  const viewport = { width: +w || 1280, height: +h || 800 };
  let tab = name !== null ? SESSIONS.get(name) : null;
  if (!tab) {
    if (!hasUrl) throw new Error('url is required: no open session ' + name);
    tab = await newTab(viewport);
    if (name !== null) {
      if (SESSIONS.size >= MAX_SESSIONS) {
        const oldest = [...SESSIONS.entries()].sort((a, b) => a[1].last - b[1].last)[0][0];
        await closeSession(oldest);
      }
      SESSIONS.set(name, tab);
    }
  } else {
    await tab.page.setViewportSize(viewport);
  }
  tab.errors.length = 0; tab.failed.length = 0;
  const page = tab.page, consoleErrors = tab.errors, failed = tab.failed;
  try {
    if (hasUrl) await page.goto(req.url, { waitUntil: 'networkidle', timeout: 30000 });
    for (const a of (req.actions || []).slice(0, 50)) {
      if (a.goto !== undefined) { if (!webPage(a.goto)) throw new Error('goto: only http(s) pages'); await page.goto(a.goto, { waitUntil: 'networkidle', timeout: 30000 }); }
      else if (a.click !== undefined) await page.click(String(a.click), { timeout: 10000 });
      else if (a.fill !== undefined) await page.fill(String(a.fill[0]), String(a.fill[1]), { timeout: 10000 });
      else if (a.press !== undefined) await page.keyboard.press(String(a.press));
      else if (a.wait !== undefined) await page.waitForTimeout(Math.min(+a.wait || 0, 10000));
      else if (a.scroll !== undefined) await page.mouse.wheel(0, +a.scroll || 0);
    }
    const png = await page.screenshot({ fullPage: req.full_page !== false });
    const text = (await page.evaluate(() => document.body ? document.body.innerText : '')).slice(0, 6000);
    return { png: png.toString('base64'), title: await page.title(), url: page.url(), text, session: name,
             console_errors: consoleErrors.slice(0, 30), failed_requests: failed.slice(0, 30) };
  } finally {
    tab.last = Date.now();
    if (name === null) await tab.ctx.close();
  }
}

http.createServer((q, r) => {
  if (q.method === 'GET' && q.url === '/health') {
    r.setHeader('content-type', 'application/json');
    r.end(JSON.stringify({ ok: true, headed: HEADED, sandbox: !NO_SANDBOX,
                           rev: process.env.BROWSER_BROKER_REV || '' })); return;
  }
  if (q.method !== 'POST' || (q.url !== '/shot' && q.url !== '/close')) { r.statusCode = 404; r.end(); return; }
  let body = '';
  q.on('data', d => { body += d; if (body.length > 1e6) q.destroy(); });
  q.on('end', async () => {
    try {
      const parsed = JSON.parse(body);
      const out = q.url === '/close' ? (await closeSession(String(parsed.session)), { closed: true })
                                     : await withRetry(parsed);
      r.setHeader('content-type', 'application/json'); r.end(JSON.stringify(out));
    } catch (e) {
      r.statusCode = 400; r.setHeader('content-type', 'application/json');
      r.end(JSON.stringify({ error: String(e.message || e).split('\n')[0] }));
    }
  });
}).on('error', e => { console.error('broker:', e.message); process.exit(1); })
  .listen(PORT, '127.0.0.1', () => console.log('browser broker on 127.0.0.1:' + PORT));

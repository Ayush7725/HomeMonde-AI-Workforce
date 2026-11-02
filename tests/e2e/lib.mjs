// DevTools helpers for the browser tests.
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const CHROME = process.env.CHROME_BIN || '/usr/bin/google-chrome';
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------- a small DevTools client
export async function launch() {
  const profile = mkdtempSync(join(tmpdir(), 'wf-e2e-'));
  const proc = spawn(CHROME, ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`, '--no-first-run',
    '--no-default-browser-check', '--disable-gpu', '--window-size=1400,900', 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] });
  const wsUrl = await new Promise((resolve, reject) => {
    let buf = '';
    const t = setTimeout(() => reject(new Error('Chrome did not start')), 20000);
    proc.stderr.on('data', (d) => {
      buf += d;
      const m = buf.match(/DevTools listening on (ws:\/\/\S+)/);
      if (m) { clearTimeout(t); resolve(m[1]); }
    });
  });
  const ws = new WebSocket(wsUrl);
  await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });
  let id = 0;
  const waiting = new Map();
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.id && waiting.has(msg.id)) {
      const { resolve, reject } = waiting.get(msg.id);
      waiting.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message)); else resolve(msg.result);
    }
  };
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const n = ++id;
    waiting.set(n, { resolve, reject });
    ws.send(JSON.stringify({ id: n, method, params, sessionId }));
  });
  const close = async () => {
    try { ws.close(); } catch { /* gone */ }
    const exited = new Promise((r) => proc.once('exit', r));
    proc.kill('SIGKILL');
    await exited;
    try { rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }); } catch { /* a temp folder; the OS clears it */ }
  };
  return { send, close };
}

export async function newTab(browser, url, cfg) {
  const { targetId } = await browser.send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await browser.send('Target.attachToTarget', { targetId, flatten: true });
  const tab = {
    send: (m, p) => browser.send(m, p, sessionId),
    async eval(expr) {
      const r = await browser.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, sessionId);
      if (r.exceptionDetails) throw new Error(`${r.exceptionDetails.text} ${(r.exceptionDetails.exception || {}).description || ''}`);
      return r.result.value;
    },
    async waitFor(expr, what, ms = 10000) {
      const end = Date.now() + ms;
      let last;
      while (Date.now() < end) {
        try { last = await tab.eval(expr); if (last) return last; } catch (e) { last = e.message; }
        await sleep(150);
      }
      throw new Error(`timed out waiting for ${what} (last: ${JSON.stringify(last)})`);
    },
    async go(path) {
      await tab.send('Page.navigate', { url: cfg.base + path });
      await tab.waitFor("document.readyState === 'complete'", 'page load');
    },
    text: () => tab.eval("document.querySelector('#app').hidden ? document.querySelector('#login').innerText : document.querySelector('#content').innerText"),
  };
  await tab.send('Page.enable');
  await tab.send('Runtime.enable');
  if (url) await tab.go(url);
  return tab;
}

// ---------------------------------------------------------------- page helpers
export const q = JSON.stringify;
export async function signIn(tab, email, cfg) {
  await tab.waitFor("!document.querySelector('#login').hidden", 'sign-in screen');
  await tab.eval(`(() => { document.querySelector('#email').value = ${q(email)}; document.querySelector('#password').value = ${q(cfg.password)};
    document.querySelector('#loginForm').requestSubmit(); })()`);
  await tab.waitFor("!document.querySelector('#app').hidden && document.querySelector('#userName').textContent.length > 0", `signed in as ${email}`);
}

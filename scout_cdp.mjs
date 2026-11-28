// Minimal Chrome DevTools Protocol helper for the scout.
// Same approach as accounts-dashboard/cdp.mjs: open a temporary tab in an
// already-running Chrome profile, navigate it, and evaluate JS in the page.
// Kept in Clipper so scouting has no dependency on the dashboard folder.
import http from 'node:http';

function httpReq(url, method = 'GET') {
  return new Promise((resolve, reject) => {
    const req = http.request(url, { method }, (res) => {
      let data = '';
      res.on('data', c => data += c);
      res.on('end', () => resolve({ status: res.statusCode, body: data }));
    });
    req.on('error', reject);
    req.end();
  });
}

async function httpGet(url) {
  // Newer Chrome requires PUT for /json/new and /json/close.
  const r = await httpReq(url, 'GET');
  if (r.status >= 400 || /unsafe HTTP verb/i.test(r.body || '')) {
    const p = await httpReq(url, 'PUT');
    if (p.status < 400 && !/unsafe HTTP verb/i.test(p.body || '')) return p;
    if (r.status < 400) return r;
    return p;
  }
  return r;
}

function cdpEval(wsUrl, expression, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => { try { ws.close(); } catch {} reject(new Error('timeout')); }, timeoutMs);
    ws.addEventListener('open', () => {
      ws.send(JSON.stringify({ id: 1, method: 'Runtime.evaluate', params: { expression, returnByValue: true, awaitPromise: true } }));
    });
    ws.addEventListener('message', (e) => {
      clearTimeout(timer);
      try {
        const msg = JSON.parse(String(e.data));
        if (msg.id === 1) {
          try { ws.close(); } catch {}
          resolve(msg);
        }
      } catch (err) { try { ws.close(); } catch {} reject(err); }
    });
    ws.addEventListener('error', (e) => { clearTimeout(timer); reject(new Error(e.message || 'ws error')); });
  });
}

function cdpNavigate(wsUrl, url, timeoutMs = 20000) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => { clearTimeout(timer); try { ws.close(); } catch {} reject(new Error('timeout')); }, timeoutMs);
    ws.addEventListener('open', () => {
      ws.send(JSON.stringify({ id: 1, method: 'Page.enable' }));
      ws.send(JSON.stringify({ id: 2, method: 'Page.navigate', params: { url } }));
    });
    ws.addEventListener('message', (e) => {
      try {
        const msg = JSON.parse(String(e.data));
        if (msg.method === 'Page.loadEventFired') {
          clearTimeout(timer);
          // Give YouTube's SPA a moment to render ytInitialData.
          setTimeout(() => { try { ws.close(); } catch {} resolve({ ok: true }); }, 1500);
        }
        if (msg.id === 2 && msg.error) {
          clearTimeout(timer); try { ws.close(); } catch {} reject(new Error(msg.error.message || 'nav error'));
        }
      } catch {}
    });
    ws.addEventListener('error', (e) => { clearTimeout(timer); reject(new Error(e.message || 'ws error')); });
  });
}

async function main() {
  const [action, argJson] = process.argv.slice(2);
  const args = argJson ? JSON.parse(argJson) : {};
  if (action === 'list') {
    const cdp = (args.cdp || 'http://127.0.0.1:9231').replace(/\/$/, '');
    const r = await httpGet(cdp + '/json/list');
    console.log(r.body);
    return;
  }
  if (action === 'open') {
    const cdp = (args.cdp || 'http://127.0.0.1:9231').replace(/\/$/, '');
    const url = encodeURIComponent(args.url || 'about:blank');
    const r = await httpGet(cdp + '/json/new?' + url);
    console.log(r.body);
    return;
  }
  if (action === 'close') {
    const cdp = (args.cdp || 'http://127.0.0.1:9231').replace(/\/$/, '');
    const r = await httpGet(cdp + '/json/close/' + args.id);
    console.log(JSON.stringify({ status: r.status, body: r.body }));
    return;
  }
  if (action === 'eval') {
    const r = await cdpEval(args.ws, args.expression, args.timeoutMs || 15000);
    console.log(JSON.stringify(r));
    return;
  }
  if (action === 'navigate') {
    const r = await cdpNavigate(args.ws, args.url, args.timeoutMs || 20000);
    console.log(JSON.stringify(r));
    return;
  }
  throw new Error('unknown action: ' + action);
}

main().catch(e => { console.error(String(e && e.stack || e)); process.exit(1); });

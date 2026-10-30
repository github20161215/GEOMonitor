// Minimal CDP driver: nav / shot / eval  (Chrome DevTools Protocol over WebSocket)
// usage: node cdp.mjs <port> nav <url> [waitMs]
//        node cdp.mjs <port> shot <file> [waitMs]
//        node cdp.mjs <port> eval "<js>"
const port = process.argv[2];
const cmd = process.argv[3];
const arg = process.argv[4];
const waitMs = parseInt(process.argv[5] || '0', 10);

async function getTabWs() {
  const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const tab = tabs.find(t => t.type === 'page' && t.url.includes('qidian.qq.com')) || tabs.find(t => t.type === 'page');
  if (!tab) throw new Error('no page tab');
  return tab.webSocketDebuggerUrl;
}

async function main() {
  const ws = new WebSocket(await getTabWs());
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let id = 0;
  const pending = new Map();
  const events = [];
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
    else if (msg.method) events.push(msg.method);
  };
  const send = (method, params = {}) => new Promise((res) => {
    const i = ++id;
    pending.set(i, res);
    ws.send(JSON.stringify({ id: i, method, params }));
  });
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));

  if (cmd === 'nav') {
    await send('Page.enable');
    events.length = 0;
    await send('Page.navigate', { url: arg });
    await sleep(parseInt(waitMs || '9000', 10));
    const r = await send('Runtime.evaluate', { expression: 'document.title + " @ " + location.href', returnByValue: true });
    console.log(r.result?.result?.value || JSON.stringify(r.result));
  } else if (cmd === 'shot') {
    await send('Page.enable');
    await sleep(waitMs || 0);
    const r = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
    if (!r.result || !r.result.data) { console.error('RESP', JSON.stringify(r).slice(0, 400)); process.exit(1); }
    const fs = await import('fs');
    fs.writeFileSync(arg, Buffer.from(r.result.data, 'base64'));
    console.log('saved ' + arg);
  } else if (cmd === 'eval') {
    const r = await send('Runtime.evaluate', { expression: arg, returnByValue: true, awaitPromise: true });
    const v = r.result?.result?.value;
    console.log(typeof v === 'string' ? v : JSON.stringify(v));
    if (r.result?.exceptionDetails) console.error('EXC', JSON.stringify(r.result.exceptionDetails).slice(0, 300));
  }
  ws.close();
}
main().catch(e => { console.error('ERR', e.message); process.exit(1); });

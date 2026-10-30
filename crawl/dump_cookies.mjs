// Dump all cookies from Chrome CDP (browser-level) to JSON file
const port = process.argv[2] || '59149';
const out = process.argv[3] || 'D:/htdocs/Agent-Ai/Ai-answerbit/crawl/qidian_cookies.json';

async function main() {
  const ver = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
  const ws = new WebSocket(ver.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  const result = await new Promise((res, rej) => {
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id === 1) res(msg.result);
    };
    ws.send(JSON.stringify({ id: 1, method: 'Storage.getCookies', params: {} }));
    setTimeout(() => rej(new Error('timeout')), 10000);
  });
  const cookies = result.cookies || [];
  const fs = await import('fs');
  fs.writeFileSync(out, JSON.stringify(cookies, null, 2));
  const qd = cookies.filter(c => c.domain.includes('qidian.qq.com'));
  console.log(`total=${cookies.length} qidian=${qd.length}`);
  for (const c of qd.slice(0, 15)) console.log(`  ${c.name} @ ${c.domain} httpOnly=${c.httpOnly}`);
  ws.close();
}
main().catch(e => { console.error('ERR', e.message); process.exit(1); });

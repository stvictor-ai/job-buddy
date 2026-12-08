// 把内容脚本抓到的数据转发给本机投递台。只发往 127.0.0.1。
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.kind !== 'ingest') return;
  fetch('http://127.0.0.1:8799/api/ingest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(msg.payload),
  })
    .then((r) => r.json())
    .then((j) => sendResponse({ ok: true, result: j }))
    .catch((e) => sendResponse({ ok: false, error: String(e) }));
  return true;
});

// 投递台采集：只读页面内容，不点击、不输入、不发送。
(() => {
  const dec = (s) => (s || '').replace(/[-]/g, (c) => String(c.charCodeAt(0) - 0xe031));
  const txt = (el) => (el ? dec(el.innerText || '').replace(/\s+/g, ' ').trim() : '');
  const q = (sel, root = document) => root.querySelector(sel);
  const send = (payload) => {
    try {
      chrome.runtime.sendMessage({ kind: 'ingest', payload }, () => void chrome.runtime.lastError);
    } catch (e) { /* 扩展重载后旧页面会报错，忽略 */ }
  };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const waitFor = async (sel, ms = 15000) => {
    const t0 = Date.now();
    while (Date.now() - t0 < ms) { const e = q(sel); if (e && txt(e)) return e; await sleep(400); }
    return null;
  };
  const jobIdFrom = (href) => ((href || '').match(/job_detail\/([^.?/]+)/) || [])[1] || '';

  // 岗位详情页
  async function captureJob() {
    const jdEl = await waitFor('.job-sec-text');
    if (!jdEl) return;
    const banner = q('.job-banner');
    const tags = [...document.querySelectorAll('.job-banner .info-primary span, .job-banner p span, .job-primary .job-tags span')].map(txt);
    const bannerText = txt(banner);
    const exp = (bannerText.match(/(经验不限|在校\/应届|\d+-\d+年|\d+年以上|1年以内)/) || [])[1] || '';
    const degree = (bannerText.match(/(学历不限|初中及以下|中专\/中技|高中|大专|本科|硕士|博士)/) || [])[1] || '';
    const company = txt(q('.sider-company .company-info a[ka*="company"], .sider-company .company-info')) ||
      txt(q('.sider-company')).replace(/^公司基本信息\s*/, '').split(' ')[0] || '';
    send({
      type: 'job',
      id: jobIdFrom(location.pathname),
      url: location.origin + location.pathname,
      title: txt(q('.job-banner .name h1')) || txt(q('.job-banner .name')).replace(txt(q('.job-banner .salary')), '').trim(),
      salary: txt(q('.job-banner .salary')),
      city: (bannerText.match(/(杭州|上海|北京|深圳|广州|南京|苏州|宁波)/) || [])[1] || '',
      experience: exp,
      degree,
      company: company.replace(/^公司基本信息\s*/, ''),
      companyInfo: txt(q('.sider-company')).replace(/^公司基本信息\s*/, '').replace(/查看全部职位/, '').trim(),
      address: txt(q('.location-address')),
      jd: txt(jdEl),
      tags,
      headhunter: /猎头/.test(bannerText) || !!document.querySelector('img[alt*="猎头"]'),
      boss: txt(q('.job-boss-info .name')) + ' ' + txt(q('.job-boss-info .boss-info-attr')),
      button: txt(q('.job-banner .btn-container')),
    });
  }

  // 搜索结果页：卡片
  let lastCards = '';
  function captureCards() {
    const cards = [...document.querySelectorAll('.job-card-box, .job-card-wrapper')];
    const items = cards.map((e) => {
      const a = e.querySelector('a[href*="job_detail"]');
      const t = txt(e);
      return {
        id: jobIdFrom(a && a.getAttribute('href')),
        url: a ? 'https://www.zhipin.com/job_detail/' + jobIdFrom(a.getAttribute('href')) + '.html' : '',
        title: txt(e.querySelector('.job-name')),
        salary: txt(e.querySelector('.job-salary, .salary')),
        company: txt(e.querySelector('.boss-name, .company-name')),
        area: txt(e.querySelector('.company-location, .job-area')),
        tags: [...e.querySelectorAll('.tag-list li')].map(txt),
        raw: t.slice(0, 200),
      };
    }).filter((x) => x.id);
    const sig = items.map((x) => x.id).join(',');
    if (!items.length || sig === lastCards) return;
    lastCards = sig;
    const u = new URL(location.href);
    send({ type: 'cards', query: u.searchParams.get('query') || '', city: u.searchParams.get('city') || '', items });
  }

  // 聊天页：列表状态 + 当前打开的会话（会话只在本人自己点开时才有）
  let lastChats = '';
  let lastConvo = '';
  function captureChats() {
    const items = [...document.querySelectorAll('.friend-content')].map((e) => {
      const spans = [...e.querySelectorAll('.name-box > span')].map(txt);
      const st = e.querySelector('.message-status');
      const cls = st ? st.className : '';
      const status = !st ? '' : /read/.test(cls) ? '已读' : /deliver|send|arrive/.test(cls) ? '送达' : txt(st).replace(/[\[\]]/g, '');
      const fig = e.querySelector('.figure');
      const badge = fig ? [...fig.querySelectorAll('*')].map(txt).find((x) => /^\d+$/.test(x)) : '';
      const name = spans[0] || '', company = spans[1] || '', hrTitle = spans[2] || '';
      return {
        key: name + '|' + company,
        name, company, hrTitle,
        time: txt(e.querySelector('.time')),
        status, // 送达/已读=最后一条是我发的；空=最后一条是对方发的
        last: txt(e.querySelector('.last-msg-text')),
        unread: badge ? Number(badge) : 0,
      };
    }).filter((x) => x.company || x.name);
    const sig = JSON.stringify(items);
    if (items.length && sig !== lastChats) { lastChats = sig; send({ type: 'chats', items }); }

    const sel = document.querySelector('.friend-content.selected');
    const msgs = [...document.querySelectorAll('.im-list .message-item')].map((li) => ({
      from: /item-myself/.test(li.className) ? 'me' : /item-friend/.test(li.className) ? 'them' : 'system',
      text: txt(li).slice(0, 1000),
    }));
    if (sel && msgs.length) {
      const spans = [...sel.querySelectorAll('.name-box > span')].map(txt);
      const key = (spans[0] || '') + '|' + (spans[1] || '');
      const head = txt(document.querySelector('.chat-position-content, .position-content, .chat-header'));
      const csig = key + JSON.stringify(msgs);
      if (csig !== lastConvo) { lastConvo = csig; send({ type: 'conversation', key, position: head.slice(0, 200), messages: msgs }); }
    }
  }

  let lastPath = '';
  async function tick() {
    const p = location.pathname;
    if (/^\/job_detail\//.test(p) && p !== lastPath) { lastPath = p; captureJob(); }
    if (/^\/web\/geek\/jobs/.test(p)) captureCards();
    if (/^\/web\/geek\/chat/.test(p)) captureChats();
    if (!/^\/job_detail\//.test(p)) lastPath = p;
  }
  tick();
  setInterval(tick, 5000);
})();

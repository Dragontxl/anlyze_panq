const fs = require('fs');
const { chromium } = require('playwright');
const selectors = require('../selectors');

// 以 Cookie 文件方式启动时（browser.newContext），关闭 context 不会关掉 browser，这里记下对应关系
const _browsers = new WeakMap();

function isChatApi(url) {
  return selectors.chatApi.some((re) => re.test(url));
}

// 清理答案文本：去掉零宽字符、文心搜索标记（:ml-search[词]{text="词"} 等）、多余空行
function cleanAnswer(text) {
  let t = String(text || '').replace(/[\u200b-\u200d\ufeff]/g, '');
  t = t
    .replace(/:ml-[a-zA-Z-]+\[([^\]]*)\]\{[^}]*\}/g, '$1')
    .replace(/:ml-[a-zA-Z-]+\[([^\]]*)\]/g, '$1')
    .replace(/:ml-[a-zA-Z-]+(?:\{[^}]*\})?/g, '');
  t = t.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  return t;
}

function isBaiduCookie(c) {
  return !!(c && c.name && c.value !== undefined && c.value !== null && String(c.value) !== '' &&
    /baidu\.com$/i.test(String(c.domain || '').replace(/^\./, '')));
}

// 把导出的 Cookie JSON（数组，或 { cookies: [...] }）整理成 Playwright addCookies 需要的格式
function normalizeCookies(raw) {
  const list = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.cookies) ? raw.cookies : []);
  const out = [];
  for (const c of list) {
    if (!isBaiduCookie(c)) continue;
    const item = {
      name: String(c.name),
      value: String(c.value),
      domain: String(c.domain),
      path: c.path || '/',
      secure: c.secure === undefined ? true : !!c.secure,
      httpOnly: !!c.httpOnly,
    };
    const ss = c.sameSite;
    if (ss === 'Strict' || ss === 'Lax' || ss === 'None') item.sameSite = ss;
    const exp = Number(c.expires !== undefined ? c.expires : c.expirationDate);
    if (Number.isFinite(exp) && exp > 0) item.expires = exp;
    out.push(item);
  }
  return out;
}

function loadCookiesFile(file) {
  let raw;
  try {
    raw = JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch (e) {
    throw new Error('读取百度登录态文件失败：' + file + '（' + e.message + '）');
  }
  const cookies = normalizeCookies(raw);
  if (!cookies.length) throw new Error('登录态文件里没有百度 Cookie：' + file);
  return cookies;
}

// 启动浏览器上下文：
// - 默认用持久化登录态目录 cfg.profileDir（本机 npm run login 后的目录）；
// - 设了 cfg.cookiesFile 时（流水线 / 导出的 Cookie JSON），改为全新上下文并注入 Cookie。
async function launchContext(cfg) {
  const common = {
    headless: cfg.headless,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
  };
  const stealthArgs = ['--disable-blink-features=AutomationControlled', '--window-size=1440,960'];
  let context;
  if (cfg.cookiesFile) {
    const cookies = loadCookiesFile(cfg.cookiesFile);
    const browser = await chromium.launch({
      headless: cfg.headless,
      ignoreDefaultArgs: ['--enable-automation'],
      args: stealthArgs,
    });
    context = await browser.newContext(common);
    _browsers.set(context, browser);
    await context.addCookies(cookies);
  } else {
    context = await chromium.launchPersistentContext(cfg.profileDir, {
      ...common,
      ignoreDefaultArgs: ['--enable-automation'],
      args: stealthArgs,
    });
  }
  // 去掉 navigator.webdriver 标志，减少被识别为机器人的概率
  await context.addInitScript(() => {
    try {
      Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    } catch (_) {}
  });
  return context;
}

// 统一关闭：Cookie 模式下同时关掉浏览器进程（否则 node 进程不会退出）
async function closeContext(context) {
  if (!context) return;
  const browser = _browsers.get(context);
  _browsers.delete(context);
  try { await context.close(); } catch (_) {}
  if (browser) {
    try { await browser.close(); } catch (_) {}
  }
}

async function hasLoginCookie(context, cookieName) {
  for (const url of ['https://yiyan.baidu.com', 'https://chat.baidu.com']) {
    try {
      const cookies = await context.cookies(url);
      if (cookies.some((c) => c.name === cookieName && c.value)) return true;
    } catch (_) {}
  }
  return false;
}

// 在候选选择器里找第一个可见元素；多个匹配时从后往前找（聊天页底部通常是最新内容）
async function findVisible(page, list) {
  for (const sel of list) {
    try {
      const loc = page.locator(sel);
      const n = await loc.count();
      for (let i = n - 1; i >= 0; i--) {
        const item = loc.nth(i);
        try {
          if (await item.isVisible()) return { sel, loc: item };
        } catch (_) {}
      }
    } catch (_) {}
  }
  return null;
}

async function dismissPopups(page) {
  for (const text of selectors.popupTexts) {
    try {
      const btn = page.getByText(text, { exact: true }).first();
      if (await btn.isVisible()) {
        await btn.click({ timeout: 1500 }).catch(() => {});
        await page.waitForTimeout(300);
      }
    } catch (_) {}
  }
}

// 解析回答接口返回。支持三种格式，按优先级：
// 1) chat.baidu.com（文心助手）SSE：每个 message 事件里 generator 可能是对象或数组，
//    component 为 markdown-yiyan / ai-markdown 的分片，data.value 依次拼接就是完整回答；
//    metaData.state==='generate-complete' 且 metaData.endTurn===true 表示生成结束。
// 2) 旧版 yiyan：data.tokens_all + data.is_end===1。
// 3) OpenAI 风格：choices[0].delta.content / message.content + finish_reason。
function parsePayloads(raw) {
  let mdText = '';
  let tokensAll = '';
  let legacyText = '';
  let done = false;
  let legacyDone = false;

  const handle = (obj) => {
    if (!obj || typeof obj !== 'object') return;

    const msg = obj.data && obj.data.message;
    if (msg) {
      const meta = msg.metaData || {};
      if (meta.state === 'generate-complete' && meta.endTurn === true) done = true;
      const gen = msg.content && msg.content.generator;
      const arr = Array.isArray(gen) ? gen : gen ? [gen] : [];
      for (const g of arr) {
        if (g && typeof g === 'object' && /markdown/i.test(g.component || '') &&
            g.data && typeof g.data.value === 'string') {
          mdText += g.data.value;
        }
      }
    }

    const d = obj.data && typeof obj.data === 'object' ? obj.data : obj;
    if (typeof d.tokens_all === 'string' && d.tokens_all.length >= tokensAll.length) {
      tokensAll = d.tokens_all;
    }
    if (d.is_end === 1 || d.is_end === true) legacyDone = true;

    const choice = Array.isArray(obj.choices) ? obj.choices[0] : null;
    if (choice) {
      const delta = choice.delta && typeof choice.delta.content === 'string' ? choice.delta.content : '';
      if (delta) legacyText += delta;
      const m = choice.message && typeof choice.message.content === 'string' ? choice.message.content : '';
      if (m) legacyText += m;
      if (choice.finish_reason) legacyDone = true;
    }
  };

  const trimmed = String(raw || '').trim();
  if (trimmed.startsWith('{') && !/\ndata:/.test(trimmed)) {
    try { handle(JSON.parse(trimmed)); } catch (_) {}
    return { text: mdText || tokensAll || legacyText, done: done || legacyDone };
  }

  for (const line of String(raw || '').split(/\r?\n/)) {
    const t = line.trim();
    if (!t || t.startsWith(':') || t.startsWith('event:')) continue;
    let payload = null;
    if (t.startsWith('data:')) payload = t.slice(5).trim();
    else if (t.startsWith('{')) payload = t;
    if (!payload) continue;
    if (payload === '[DONE]') { legacyDone = true; continue; }
    try { handle(JSON.parse(payload)); } catch (_) {}
  }
  return { text: mdText || tokensAll || legacyText, done: done || legacyDone };
}

// 在 page 上挂一次网络监听，抓到的答案写进 state
function attachCapture(page, state) {
  page.on('response', (res) => {
    if (!isChatApi(res.url())) return;
    (async () => {
      try {
        const raw = await res.text();
        const parsed = parsePayloads(raw);
        const text = cleanAnswer(parsed.text);
        if (text && text.length >= (state.netText || '').length) {
          state.netText = text;
          state.via = 'network';
        }
        if (parsed.done) state.netDone = true;
      } catch (_) {
        // 预检请求、空响应等直接忽略
      }
    })();
  });
}

// DOM 兜底：把回答区节点转成 Markdown 风格的文本（保留标题、列表、表格、代码块、加粗）
async function getAnswerText(page) {
  for (const sel of selectors.answer) {
    try {
      const loc = page.locator(sel);
      const n = await loc.count();
      if (!n) continue;
      const parts = await page.evaluate(({ selector }) => {
        const zw = /[\u200b-\u200d\ufeff]/g;
        const skipTags = new Set(['SCRIPT', 'STYLE', 'SVG', 'BUTTON', 'NOSCRIPT', 'TEXTAREA', 'INPUT', 'SELECT']);
        const visible = (el) => {
          const st = getComputedStyle(el);
          return st.display !== 'none' && st.visibility !== 'hidden';
        };
        const inline = (node) => {
          if (node.nodeType === 3) return node.textContent.replace(zw, '');
          if (node.nodeType !== 1) return '';
          if (skipTags.has(node.tagName) || !visible(node)) return '';
          const inner = () => [...node.childNodes].map(inline).join('');
          switch (node.tagName) {
            case 'BR': return '\n';
            case 'STRONG': case 'B': { const t = inner(); return t.trim() ? '**' + t + '**' : t; }
            case 'EM': case 'I': { const t = inner(); return t.trim() ? '*' + t + '*' : t; }
            case 'CODE': { if (node.closest('pre')) return inner(); const t = inner(); return t ? '`' + t + '`' : t; }
            default: return inner();
          }
        };
        const block = (node) => {
          if (node.nodeType === 3) return node.textContent.replace(zw, '');
          if (node.nodeType !== 1) return '';
          const tag = node.tagName;
          if (skipTags.has(tag) || !visible(node)) return '';
          const inlineChildren = () => [...node.childNodes].map(inline).join('').trim();
          const blockChildren = () => [...node.childNodes].map(block).join('');
          switch (tag) {
            case 'H1': case 'H2': case 'H3': case 'H4': case 'H5': case 'H6': {
              const t = inlineChildren();
              return t ? '\n\n' + '#'.repeat(Number(tag[1])) + ' ' + t + '\n\n' : '';
            }
            case 'P': { const t = inlineChildren(); return t ? '\n\n' + t + '\n\n' : ''; }
            case 'HR': return '\n\n---\n\n';
            case 'PRE': {
              const code = node.innerText.replace(zw, '').replace(/\n+$/, '');
              const codeEl = node.querySelector('code');
              const cls = codeEl ? [...codeEl.classList].find((c) => c.startsWith('language-')) : '';
              return '\n\n```' + (cls ? cls.slice(9) : '') + '\n' + code + '\n```\n\n';
            }
            case 'UL': case 'OL': {
              const items = [...node.children].filter((c) => c.tagName === 'LI');
              const lines = items.map((li, i) => {
                const marker = tag === 'OL' ? (i + 1) + '. ' : '- ';
                const body = [...li.childNodes].map(block).join('').trim().replace(/\n+/g, '\n' + ' '.repeat(marker.length));
                return (marker + body).replace(/\s+$/, '');
              });
              return lines.length ? '\n\n' + lines.join('\n') + '\n\n' : '';
            }
            case 'TABLE': {
              const rows = [...node.querySelectorAll('tr')].filter((tr) => tr.closest('table') === node);
              const lines = [];
              rows.forEach((tr, idx) => {
                const cells = [...tr.children].filter((c) => c.tagName === 'TH' || c.tagName === 'TD');
                if (!cells.length) return;
                const texts = cells.map((td, ci) => {
                  const raw = [...td.childNodes].map(inline).join('').replace(/\s+/g, ' ').trim().replace(/\|/g, '\\|');
                  // 单元格里带列表时保留第一行之外的内容，以 <br> 连接
                  return (idx === 0 ? raw : raw.split(/\n+/).filter(Boolean).join('<br>')) || ' ';
                });
                lines.push('| ' + texts.join(' | ') + ' |');
                if (idx === 0) lines.push('| ' + texts.map(() => '---').join(' | ') + ' |');
              });
              return lines.length ? '\n\n' + lines.join('\n') + '\n\n' : '';
            }
            case 'BLOCKQUOTE': {
              const t = blockChildren().trim().replace(/\n/g, '\n> ');
              return t ? '\n\n> ' + t + '\n\n' : '';
            }
            case 'DIV': case 'SECTION': case 'ARTICLE': case 'MAIN': {
              const hasBlockChild = [...node.children].some((c) => /^(DIV|P|UL|OL|TABLE|PRE|H[1-6]|BLOCKQUOTE|SECTION|ARTICLE|HR)$/.test(c.tagName));
              if (!hasBlockChild) { const t = inlineChildren(); return t ? '\n\n' + t + '\n\n' : ''; }
              return blockChildren();
            }
            default: return blockChildren();
          }
        };
        const out = [];
        document.querySelectorAll(selector).forEach((el) => {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0 || !visible(el)) return;
          const md = block(el);
          if (md && md.trim()) out.push(md);
        });
        return out;
      }, { selector: sel }).catch(() => []);
      const text = cleanAnswer(parts.join('\n\n'));
      if (text) return text;
    } catch (_) {}
  }
  return '';
}

module.exports = {
  isChatApi,
  cleanAnswer,
  isBaiduCookie,
  normalizeCookies,
  loadCookiesFile,
  launchContext,
  closeContext,
  hasLoginCookie,
  findVisible,
  dismissPopups,
  parsePayloads,
  attachCapture,
  getAnswerText,
};

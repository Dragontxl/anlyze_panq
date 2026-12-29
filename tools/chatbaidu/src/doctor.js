// 体检脚本：打开文心页面，报告登录态、各候选选择器是否命中，并列出页面上可见的输入元素。
// 页面改版后先跑它：npm run doctor（加 --auto 则不等待回车，6 秒后自动关闭）
const fs = require('fs');
const path = require('path');
const cfg = require('./config');
const selectors = require('./selectors');
const { launchContext, hasLoginCookie, findVisible, dismissPopups } = require('./lib/chat');

(async () => {
  const auto = process.argv.includes('--auto') || cfg.headless;
  fs.mkdirSync(cfg.outputDir, { recursive: true });
  const context = await launchContext(cfg);
  const page = context.pages()[0] || (await context.newPage());
  await page.goto(cfg.url, { waitUntil: 'domcontentloaded', timeout: 60000 }).catch((e) => console.log('打开页面失败：' + e.message));
  await page.waitForTimeout(6000);
  await dismissPopups(page).catch(() => {});

  console.log('标题：' + (await page.title()));
  console.log('地址：' + page.url());
  console.log('登录 Cookie(' + cfg.loginCookie + ')：' + ((await hasLoginCookie(context, cfg.loginCookie)) ? '有' : '无'));

  for (const group of ['input', 'send', 'stop', 'answer']) {
    console.log('\n[' + group + ']');
    for (const sel of selectors[group]) {
      let n = 0;
      try { n = await page.locator(sel).count(); } catch (_) {}
      let visible = false;
      if (n) visible = !!(await findVisible(page, [sel]));
      console.log('  ' + (visible ? '命中且可见' : n ? '有匹配但不可见' : '未匹配') + '  ' + String(sel));
    }
  }

  try {
    const cands = await page.evaluate(() => {
      const out = [];
      const els = document.querySelectorAll('textarea, [contenteditable="true"], input[type="text"], input:not([type])');
      for (const el of els) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        out.push({
          tag: el.tagName.toLowerCase(),
          id: el.id || '',
          cls: String(el.className || '').slice(0, 100),
          hint: el.getAttribute('placeholder') || el.getAttribute('aria-label') || el.getAttribute('data-placeholder') || '',
        });
      }
      return out;
    });
    console.log('\n页面上可见的输入元素（用于更新 src/selectors.js）：');
    if (!cands.length) console.log('  （无）');
    for (const c of cands) {
      console.log('  <' + c.tag + (c.id ? ' id="' + c.id + '"' : '') + (c.cls ? ' class="' + c.cls + '"' : '') + '>  ' + (c.hint ? '提示="' + c.hint + '"' : ''));
    }
  } catch (e) {
    console.log('列出输入元素失败：' + e.message);
  }

  try {
    const shot = path.join(cfg.outputDir, 'doctor.png');
    await page.screenshot({ path: shot });
    console.log('\n截图已保存：' + path.relative(cfg.ROOT, shot));
  } catch (_) {}

  if (auto) {
    await page.waitForTimeout(1000);
  } else {
    console.log('\n查看完毕后按回车关闭浏览器...');
    await new Promise((resolve) => {
      process.stdin.resume();
      process.stdin.once('data', resolve);
    });
  }
  await context.close();
})().catch((e) => {
  console.error('体检出错：' + e.message);
  process.exit(1);
});

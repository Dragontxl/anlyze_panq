// 一次性登录：打开可见的浏览器窗口，手动扫码登录后把登录态保存到 data/baidu-profile。
const cfg = require('./config');
const selectors = require('./selectors');
const { launchContext, hasLoginCookie, findVisible, dismissPopups } = require('./lib/chat');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  if (!cfg.headless) console.log('正在打开浏览器，请在弹出的窗口中完成登录（扫码或账号密码）...');
  const context = await launchContext({ ...cfg, headless: false });
  const page = context.pages()[0] || (await context.newPage());
  await page.goto(cfg.url, { waitUntil: 'domcontentloaded', timeout: 60000 }).catch((e) => {
    console.log('页面打开较慢：' + e.message);
  });
  await sleep(3000);
  await dismissPopups(page);

  if (await hasLoginCookie(context, cfg.loginCookie)) {
    console.log('检测到已有登录态，检查页面是否可用...');
  }

  const deadline = Date.now() + cfg.loginTimeoutMs;
  let lastHint = 0;
  let success = false;
  while (Date.now() < deadline) {
    const cookie = await hasLoginCookie(context, cfg.loginCookie);
    let ready = false;
    if (cookie) {
      await dismissPopups(page).catch(() => {});
      const input = await findVisible(page, selectors.input);
      ready = !!input;
    }
    if (ready) { success = true; break; }
    if (Date.now() - lastHint > 15000) {
      console.log(cookie ? '已检测到登录 Cookie，等待页面加载出输入框...' : '等待登录中（在浏览器窗口里完成扫码/登录）...');
      lastHint = Date.now();
    }
    await sleep(2000);
  }

  if (success) {
    await sleep(2500); // 留时间让 Cookie 落盘
    console.log('登录成功，登录态已保存到 data/baidu-profile，可以运行 npm run ask 了。');
  } else {
    console.log('等待登录超时。请重新运行 npm run login 并完成登录。');
    process.exitCode = 1;
  }
  await context.close();
})().catch((e) => {
  console.error('登录流程出错：' + e.message);
  process.exit(1);
});

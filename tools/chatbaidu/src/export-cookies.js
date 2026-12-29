// 导出本机登录态目录里的百度 Cookie 为 JSON，供流水线（没有本机登录态目录时）注入使用。
// 用法：npm run export-cookies [-- --output=data/baidu-cookies.json]
//       npm run export-cookies -- --check [--output=...]    只校验 Cookie 文件是否包含登录态
// 注意：导出的文件等同于你的百度登录凭据，禁止提交到仓库或放进公开可访问的存储桶。
const fs = require('fs');
const path = require('path');
const cfg = require('./config');
const { launchContext, closeContext, normalizeCookies, hasLoginCookie } = require('./lib/chat');

function parseArgs(argv) {
  let output = path.join(cfg.ROOT, 'data', 'baidu-cookies.json');
  let check = false;
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--check') check = true;
    else if (a.startsWith('--output=')) output = path.resolve(a.slice('--output='.length));
    else if (a === '--output' && argv[i + 1]) output = path.resolve(argv[++i]);
  }
  return { output, check };
}

function describe(cookies) {
  const names = new Set(cookies.map((c) => c.name));
  const marks = ['BDUSS', 'STOKEN', 'BAIDUID', 'PTOKEN']
    .map((n) => n + '=' + (names.has(n) ? '有' : '无'))
    .join('，');
  return '共 ' + cookies.length + ' 个百度 Cookie（' + marks + '）';
}

function checkFile(output) {
  if (!fs.existsSync(output)) {
    console.log('登录态文件不存在：' + output);
    process.exitCode = 1;
    return;
  }
  let raw;
  try {
    raw = JSON.parse(fs.readFileSync(output, 'utf8'));
  } catch (e) {
    console.log('登录态文件不是合法 JSON：' + output + '（' + e.message + '）');
    process.exitCode = 1;
    return;
  }
  const cookies = normalizeCookies(raw);
  const hasLogin = cookies.some((c) => c.name === cfg.loginCookie);
  console.log(describe(cookies) + ' → ' + output);
  if (hasLogin) {
    console.log('登录 Cookie（' + cfg.loginCookie + '）存在，可以用于流水线。');
  } else {
    console.log('缺少登录 Cookie（' + cfg.loginCookie + '），请重新导出。');
    process.exitCode = 1;
  }
}

async function exportFromProfile(output) {
  let hasProfile = false;
  try {
    hasProfile = fs.existsSync(cfg.profileDir) && fs.readdirSync(cfg.profileDir).length > 0;
  } catch (_) {
    hasProfile = false;
  }
  if (!hasProfile) {
    console.log('未找到本机登录态目录：' + cfg.profileDir);
    console.log('请先在 chatbaidu 目录运行 npm run login 完成登录，再导出。');
    process.exitCode = 1;
    return;
  }

  // 始终读持久化目录（忽略 BAIDU_COOKIES_FILE，避免导出到一半又读回旧文件）
  const context = await launchContext({ ...cfg, headless: true, cookiesFile: '' });
  try {
    if (!(await hasLoginCookie(context, cfg.loginCookie))) {
      console.log('未检测到登录 Cookie（' + cfg.loginCookie + '），请先运行 npm run login 完成登录。');
      process.exitCode = 1;
      return;
    }
    const cookies = normalizeCookies(await context.cookies());
    if (!cookies.some((c) => c.name === cfg.loginCookie)) {
      console.log('未导出到登录 Cookie（' + cfg.loginCookie + '），请重试或重新运行 npm run login。');
      process.exitCode = 1;
      return;
    }
    fs.mkdirSync(path.dirname(output), { recursive: true });
    fs.writeFileSync(output, JSON.stringify(cookies, null, 2), { encoding: 'utf8', mode: 0o600 });
    console.log('已导出' + describe(cookies));
    console.log('保存到：' + output);
    console.log('这是你的百度登录凭据，请勿提交到仓库或放到公开可访问的存储桶；Cookie 过期后重新导出即可。');
  } finally {
    await closeContext(context);
  }
}

(async () => {
  const { output, check } = parseArgs(process.argv.slice(2));
  if (check) return checkFile(output);
  return exportFromProfile(output);
})().catch((e) => {
  console.error('导出失败：' + e.message);
  process.exit(1);
});

// JSON 桥接：供其他项目（如 panq）调用本项目向文心网页版提问。
// 用法：node src/bridge.js  < request.json
//   stdin : {"questions":[{"id":1,"question":"..."}],"profileDir":"可选","cookiesFile":"可选","answerTimeoutMs":可选,"maxAttempts":可选}
//           cookiesFile：导出的百度 Cookie JSON（流水线用；设置后不使用本机登录态目录，改为全新上下文注入 Cookie）
//   stdout: 仅一行 JSON {"ok":bool,"fatal":"","error":"","results":[{"id","status","answer","via","durationMs","rules","error"}]}
//   日志  : 全部写到 stderr，stdout 保持干净。
// 任何一步失败（没有登录态 / 不是登录状态 / 页面超时 / 需要登录）都通过 JSON 返回，由调用方回退自己的方法。
const fs = require('fs');
const cfg = require('./config');
const { launchContext, closeContext, loadCookiesFile, hasLoginCookie, attachCapture } = require('./lib/chat');
const { askOnce, enforceQuestionRules } = require('./ask');

function readStdin() {
  return new Promise((resolve, reject) => {
    let buf = '';
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', (c) => { buf += c; });
    process.stdin.on('end', () => resolve(buf));
    process.stdin.on('error', reject);
  });
}

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

async function main() {
  const log = (...a) => process.stderr.write(a.join(' ') + '\n');
  console.log = (...a) => log(...a); // askOnce 内部的日志改走 stderr

  let req;
  try {
    req = JSON.parse(await readStdin());
  } catch (e) {
    emit({ ok: false, fatal: 'bad_request', error: 'stdin 不是合法 JSON: ' + e.message, results: [] });
    return;
  }

  const questions = Array.isArray(req.questions) ? req.questions : [];
  if (req.profileDir) cfg.profileDir = req.profileDir;
  if (req.cookiesFile) cfg.cookiesFile = req.cookiesFile;
  if (req.answerTimeoutMs) cfg.answerTimeoutMs = Number(req.answerTimeoutMs);
  const maxAttempts = Math.max(1, Number(req.maxAttempts || process.env.BRIDGE_MAX_ATTEMPTS || 1));

  const out = { ok: false, fatal: '', error: '', results: [] };
  if (!questions.length) {
    out.ok = true;
    emit(out);
    return;
  }

  if (cfg.cookiesFile) {
    // Cookie 模式：校验文件可读且包含百度 Cookie，不再要求本机登录态目录
    try {
      loadCookiesFile(cfg.cookiesFile);
    } catch (e) {
      out.fatal = 'no_cookies';
      out.error = e.message + '（请重新导出百度登录态并更新流水线的 WENXIN_COOKIES_JSON）';
      emit(out);
      return;
    }
  } else {
    let hasProfile = false;
    try {
      hasProfile = fs.existsSync(cfg.profileDir) && fs.readdirSync(cfg.profileDir).length > 0;
    } catch (_) {
      hasProfile = false;
    }
    if (!hasProfile) {
      out.fatal = 'no_profile';
      out.error = '未找到百度登录态目录：' + cfg.profileDir + '（请先在 chatbaidu 目录运行 npm run login）';
      emit(out);
      return;
    }
  }

  let context = null;
  try {
    context = await launchContext(cfg);
    const page = context.pages()[0] || (await context.newPage());
    const state = { netText: '', netDone: false, via: '' };
    attachCapture(page, state);

    if (!(await hasLoginCookie(context, cfg.loginCookie))) {
      out.fatal = 'not_logged_in';
      out.error = cfg.cookiesFile
        ? '注入的百度登录态里没有有效的登录 Cookie（BDUSS），请重新导出登录态后重试'
        : '未检测到百度登录 Cookie（BDUSS），请先在 chatbaidu 目录运行 npm run login';
      emit(out);
      return;
    }

    let fatal = false;
    for (const q of questions) {
      if (fatal) {
        out.results.push({ id: q.id, status: 'skipped', error: '前一条问题提示需要登录，后续问题未执行' });
        continue;
      }
      log('[bridge] 提问 id=' + q.id + '：' + String(q.question || '').slice(0, 50) + '…');
      let record = null;
      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        try {
          const raw = await askOnce(page, state, q.question);
          const fixed = enforceQuestionRules(q.question, raw.text);
          if (fixed.notes.length) log('  已规整：' + fixed.notes.join('；'));
          record = {
            id: q.id, status: 'ok', answer: fixed.text, via: raw.via,
            durationMs: raw.durationMs,
          };
          if (fixed.notes.length) record.rules = fixed.notes;
          break;
        } catch (e) {
          log('  第 ' + attempt + ' 次失败：' + e.message);
          record = { id: q.id, status: 'failed', error: e.message };
          if (e.fatal) {
            fatal = true;
            out.fatal = 'login_wall';
            out.error = e.message;
            break;
          }
        }
      }
      out.results.push(record);
    }
    out.ok = out.results.some((r) => r.status === 'ok');
  } catch (e) {
    if (!out.fatal) out.fatal = 'bridge_error';
    out.error = out.error || e.message;
  } finally {
    if (context) await closeContext(context);
  }
  emit(out);
}

main().catch((e) => {
  emit({ ok: false, fatal: 'bridge_error', error: e.message, results: [] });
  process.exitCode = 1;
});

// 批量提问：读取 questions.txt，逐条在文心一言网页版提问，等待回答完成后保存。
// 用法：npm run ask            续跑（已完成的问题自动跳过）
//       npm run ask -- --force 全部重跑
//       npm run ask -- --limit=1 只跑前 1 个未完成的问题
const fs = require('fs');
const path = require('path');
const cfg = require('./config');
const selectors = require('./selectors');
const {
  launchContext, closeContext, hasLoginCookie, findVisible, dismissPopups, attachCapture, getAnswerText,
} = require('./lib/chat');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const rand = (min, max) => Math.floor(min + Math.random() * (max - min));
const pad3 = (n) => String(n).padStart(3, '0');

function readQuestions(file) {
  if (!fs.existsSync(file)) throw new Error('找不到问题文件：' + file);
  return fs.readFileSync(file, 'utf8')
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter((s) => s && !s.startsWith('#'))
    .map((question, i) => ({ id: i + 1, question }));
}

function slugify(text, max = 24) {
  const s = String(text).replace(/[\\/:*?"<>|，。、；：！？,.;:!?\r\n\t]/g, ' ').replace(/\s+/g, ' ').trim();
  return s.slice(0, max).replace(/[\s，。、；：！？,.;:!?]+$/g, '') || 'question';
}

// 问题里如果明确写了格式/字数要求，对模型答案做一次确定性规整，保证保存的结果符合要求：
// - 要求“股票名称：关注原因 / 每行一条”时，只保留“名称：原因”条目行，去掉开场白、总结、免责声明等；
// - 要求“不超过 N 字 / N 字以内”时，超长就从末尾整行去掉条目，仍超长才截断。
function enforceQuestionRules(question, answer) {
  let text = String(answer || '').trim();
  const notes = [];

  const wantsItems = /(股票名称|标的名称|名称)\s*[：:]\s*关注原因/.test(question) || /每行一条/.test(question);
  if (wantsItems) {
    const metaWords = /(方向|标的|关注|如下|以下|总结|结论|逻辑|股票|个股|梯队|板块|思路|建议|原因|映射)/;
    const lines = text
      .split(/\r?\n/)
      .map((l) => l.trim().replace(/^(?:[-*•]|\d+[.、)]|>)\s*/, ''))
      .filter(Boolean);
    const items = lines
      .filter((l) => {
        const m = l.match(/^([^：:。！？；，\s]{2,14})[：:]\s*\S/);
        return !!m && !metaWords.test(m[1]);
      })
      .map((l) => l.replace(/\s*[：:]\s*/, '：'));
    if (items.length) {
      const joined = items.join('\n');
      if (joined !== text) notes.push('已去除条目以外的文字');
      text = joined;
    }
  }

  // 题目里可能同时写了“每条原因不超过25字”和“全文不超过200字”，取其中最大的作为总字数上限
  let limit = 0;
  const rx = /(?:不超过|不多于|最多|控制在|限)\s*(\d+)\s*字|(\d+)\s*字(?:以内|以下|内)/g;
  let mm;
  while ((mm = rx.exec(question))) limit = Math.max(limit, Number(mm[1] || mm[2]) || 0);
  if (limit && text.length > limit) {
    const kept = [];
    for (const line of text.split('\n')) {
      if ([...kept, line].join('\n').length <= limit) kept.push(line);
      else break;
    }
    text = kept.length ? kept.join('\n') : text.slice(0, limit);
    notes.push('已按不超过' + limit + '字规整');
  }
  return { text, notes };
}

// 游客状态下，部分问题会被文心用一句“需要登录”的短回复挡回，不能当正常答案保存
function isLoginWall(text) {
  const m = String(text).replace(/\s+/g, '');
  return m.length < 200 && /(未登录|请先登录|登录后|扫码登录|登录状态|登录加载)/.test(m);
}

function loadDone(file) {
  const done = new Set();
  if (!fs.existsSync(file)) return done;
  for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const r = JSON.parse(line);
      if (r.status === 'ok') done.add(r.id + '|' + r.question);
    } catch (_) {}
  }
  return done;
}

function buildMarkdown(q, record) {
  return [
    '# 问题 ' + q.id,
    '',
    q.question,
    '',
    '## 回答',
    '',
    record.answer,
    '',
    '---',
    '',
    '- 状态：成功（答案来源：' + record.via + '）',
    '- 时间：' + record.time,
    '- 耗时：' + Math.round(record.durationMs / 1000) + ' 秒',
    '- 页面：' + cfg.url,
    '',
  ].join('\n');
}

async function waitInput(page, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await dismissPopups(page).catch(() => {});
    const found = await findVisible(page, selectors.input);
    if (found) return found;
    await page.waitForTimeout(500);
  }
  return null;
}

async function isStopVisible(page) {
  return !!(await findVisible(page, selectors.stop));
}

async function askOnce(page, state, question) {
  const started = Date.now();
  await page.goto(cfg.url, { waitUntil: 'domcontentloaded', timeout: 60000 });
  await page.waitForTimeout(cfg.pageSettleMs);
  await dismissPopups(page);

  const input = await waitInput(page, cfg.inputTimeoutMs);
  if (!input) {
    throw new Error('未找到输入框：登录可能已失效，或页面改版（运行 npm run doctor 检查）');
  }

  // 发送前的 DOM 文本基线，避免把历史对话当成新回答
  const baseline = await getAnswerText(page).catch(() => '');

  await input.loc.click({ timeout: 5000 }).catch(() => {});
  try {
    await input.loc.fill(question);
  } catch (_) {
    await page.keyboard.insertText(question); // 富文本编辑器兜底
  }
  await page.waitForTimeout(600);

  // 发送前重置抓取状态
  state.netText = '';
  state.netDone = false;
  state.via = '';

  const send = await findVisible(page, selectors.send);
  if (send) {
    try { await send.loc.click({ timeout: 3000 }); }
    catch (_) { await page.keyboard.press('Enter'); }
  } else {
    await page.keyboard.press('Enter');
  }
  console.log('  已发送，等待回答（最多 ' + Math.round(cfg.answerTimeoutMs / 1000) + ' 秒）...');

  let lastText = '';
  let lastChange = Date.now();
  let finalText = '';
  let via = '';
  let domText = '';
  let stopVisible = false;

  while (Date.now() - started < cfg.answerTimeoutMs) {
    await page.waitForTimeout(cfg.pollMs);

    // 1) 网络拦截已拿到完整答案
    if (state.netDone && state.netText) {
      finalText = state.netText;
      via = 'network';
      break;
    }

    // 2) 文本来源：优先网络累计文本，其次 DOM
    if (!state.netText) {
      const d = await getAnswerText(page).catch(() => '');
      domText = d && d !== baseline ? d : '';
    }
    const text = state.netText || domText;
    if (text !== lastText) {
      lastText = text;
      lastChange = Date.now();
    }
    stopVisible = await isStopVisible(page).catch(() => false);

    // 3) 有内容 + 停止按钮消失 + 文本稳定足够久 => 结束
    if (text && !stopVisible && Date.now() - lastChange >= cfg.stabilizeMs) {
      finalText = text;
      via = state.netText ? 'network' : 'dom';
      break;
    }
  }

  if (!finalText) {
    throw new Error(
      '回答超时：网络文本 ' + state.netText.length + ' 字，DOM 文本 ' + domText.length +
      ' 字，停止按钮可见=' + stopVisible
    );
  }
  if (isLoginWall(finalText)) {
    const err = new Error('文心提示需要登录才能继续（请运行 npm run login 扫码登录后重试）');
    err.fatal = true;
    throw err;
  }
  return { text: finalText, via, durationMs: Date.now() - started };
}

async function main() {
  const args = process.argv.slice(2);
  const force = args.includes('--force');
  const limitArg = args.find((a) => a.startsWith('--limit='));
  const limit = limitArg ? Number(limitArg.split('=')[1]) : Infinity;

  fs.mkdirSync(cfg.answersDir, { recursive: true });
  fs.mkdirSync(cfg.errorsDir, { recursive: true });

  const questions = readQuestions(cfg.questionsFile);
  if (!questions.length) { console.log('questions.txt 里没有问题（每个非空、非 # 开头的行是一条问题）。'); return; }

  const done = force ? new Set() : loadDone(cfg.resultsFile);
  let pending = questions.filter((q) => !done.has(q.id + '|' + q.question));
  const skipped = questions.length - pending.length;
  if (Number.isFinite(limit)) pending = pending.slice(0, limit);
  console.log('问题共 ' + questions.length + ' 条，已完成跳过 ' + skipped + ' 条，本次处理 ' + pending.length + ' 条。');
  if (!pending.length) { console.log('没有待处理的问题（加 --force 可全部重跑）。'); return; }

  const context = await launchContext(cfg);
  const page = context.pages()[0] || (await context.newPage());
  const state = { netText: '', netDone: false, via: '' };
  attachCapture(page, state);

  if (!(await hasLoginCookie(context, cfg.loginCookie))) {
    console.log('未检测到登录 Cookie（BDUSS）：将以游客身份继续；若页面要求登录或回答受限，请先运行 npm run login。');
  }

  let ok = 0;
  let failed = 0;
  let needLogin = false;
  for (let i = 0; i < pending.length; i++) {
    const q = pending[i];
    console.log('[' + q.id + '] ' + q.question.slice(0, 40) + (q.question.length > 40 ? '…' : ''));
    let record = null;
    for (let attempt = 1; attempt <= cfg.maxAttempts; attempt++) {
      try {
        const raw = await askOnce(page, state, q.question);
        const fixed = enforceQuestionRules(q.question, raw.text);
        if (fixed.notes.length) console.log('  已规整：' + fixed.notes.join('；'));
        record = {
          id: q.id, question: q.question, status: 'ok', answer: fixed.text,
          via: raw.via, durationMs: raw.durationMs, time: new Date().toISOString(),
        };
        if (fixed.notes.length) record.rules = fixed.notes;
        break;
      } catch (e) {
        const shot = path.join(cfg.errorsDir, 'q' + pad3(q.id) + '-attempt' + attempt + '.png');
        await page.screenshot({ path: shot }).catch(() => {});
        console.log('  第 ' + attempt + ' 次失败：' + e.message + '（截图 ' + path.relative(cfg.ROOT, shot) + '）');
        if (e.fatal) {
          needLogin = true;
          record = { id: q.id, question: q.question, status: 'failed', error: e.message, time: new Date().toISOString() };
          break;
        }
        if (attempt < cfg.maxAttempts) await sleep(3000);
        else record = {
          id: q.id, question: q.question, status: 'failed', error: e.message,
          time: new Date().toISOString(),
        };
      }
    }

    if (record.status === 'ok') {
      const file = path.join(cfg.answersDir, pad3(q.id) + '-' + slugify(q.question) + '.md');
      fs.writeFileSync(file, buildMarkdown(q, record), 'utf8');
      record.file = path.relative(cfg.ROOT, file).replace(/\\/g, '/');
      ok++;
      console.log('  完成（' + record.via + '，' + record.answer.length + ' 字，' + Math.round(record.durationMs / 1000) + ' 秒）→ ' + record.file);
    } else {
      failed++;
    }
    fs.appendFileSync(cfg.resultsFile, JSON.stringify(record) + '\n', 'utf8');
    if (needLogin) {
      console.log('检测到需要登录：请运行 npm run login 扫码登录后，再执行 npm run ask 续跑。');
      break;
    }
    if (i < pending.length - 1) await sleep(rand(cfg.delayMinMs, cfg.delayMaxMs));
  }

  await closeContext(context);
  console.log('\n结束：成功 ' + ok + '，失败 ' + failed + '。结果在 output/ 目录。');
  if (failed) process.exitCode = 2;
}

// 供 bridge.js 复用（require 时不会执行 main）
module.exports = { readQuestions, enforceQuestionRules, isLoginWall, askOnce, slugify };

if (require.main === module) {
  main().catch((e) => {
    console.error('运行出错：' + e.message);
    process.exit(1);
  });
}

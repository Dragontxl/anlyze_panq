const path = require('path');

const ROOT = path.join(__dirname, '..');

module.exports = {
  ROOT,
  url: process.env.YIYAN_URL || 'https://yiyan.baidu.com/',
  // 登录态目录：默认 data/baidu-profile（已 gitignore）；其他项目调用时可用 BAIDU_PROFILE_DIR 指定
  profileDir: process.env.BAIDU_PROFILE_DIR || path.join(ROOT, 'data', 'baidu-profile'),
  // 登录态 Cookie JSON 文件：设置后不使用持久化目录，改为全新浏览器上下文 + 注入 Cookie（流水线/导出登录态用）
  cookiesFile: process.env.BAIDU_COOKIES_FILE || '',
  questionsFile: process.env.QUESTIONS_FILE || path.join(ROOT, 'questions.txt'),
  outputDir: path.join(ROOT, 'output'),
  answersDir: path.join(ROOT, 'output', 'answers'),
  errorsDir: path.join(ROOT, 'output', 'errors'),
  resultsFile: path.join(ROOT, 'output', 'results.jsonl'),

  // 运行开关：浏览器默认有头（窗口可见），确认稳定后可设 HEADLESS=1 无人值守
  headless: process.env.HEADLESS === '1',

  // 登录
  loginCookie: 'BDUSS',
  loginTimeoutMs: 10 * 60 * 1000,

  // 页面等待
  pageSettleMs: 2500,
  inputTimeoutMs: 30000,
  answerTimeoutMs: Number(process.env.ANSWER_TIMEOUT_MS || 150000),
  stabilizeMs: 3000,      // 文本连续这么久不变才认为生成结束
  pollMs: 500,

  // 批量提问
  delayMinMs: 3000,
  delayMaxMs: 8000,
  maxAttempts: 2,
};

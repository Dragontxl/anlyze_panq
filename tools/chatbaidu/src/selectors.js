// 文心网页版页面结构集中放在这里（2026-12 实测）。
// 说明：yiyan.baidu.com 现在会跳转到 chat.baidu.com 的“文心助手”界面。
// 页面改版导致脚本失效时，先运行 `npm run doctor`，再只改这个文件。
module.exports = {
  // 输入框候选（按优先级）
  input: [
    '#chat-textarea',                 // 当前实测：textarea.ci-textarea
    'textarea.ci-textarea',
    'textarea',
    '#dialogue-input',                // 旧版文心
    'div.yc-editor',
    '[contenteditable="true"]',
  ],

  // 发送按钮候选；都找不到时回退到回车发送
  send: [
    '.ci-submit-button',              // 当前实测：span 包裹的发送图标
    '#ci-submit-button-ai',
    '[class*="send-btn"]',
    '[aria-label="发送"]',
    'button[class*="send"]',
  ],

  // 生成中会出现的“停止/暂停”图标（出现=还在生成，消失=生成结束）
  stop: [
    '.ci-submit-pause',               // 当前实测：生成时发送按钮变成暂停图标
    'img.ci-submit-pause',
    '[aria-label="停止生成"]',
    '[aria-label="停止"]',
    'button:has-text("停止生成")',
    '[class*="stop-btn"]',
  ],

  // 回答容器候选（DOM 兜底用；优先走网络拦截拿 Markdown 原文）
  answer: [
    '.conversation-flow-answer-container .ai-entry-block.ai-markdown',
    '.ai-entry-block.ai-markdown',
    '.cosd-markdown-content',
    '[class*="answer-content"]',
    '[class*="markdown-body"]',
  ],

  // 回答接口（用于拦截完整答案，优先级高于 DOM 文本）
  chatApi: [
    /\/aichat\/api\/conversation/,   // 当前实测：POST SSE，markdown-yiyan 分片 + endTurn
    /\/eb\/chat\/conversation\//,     // 旧版文心
    /\/chat\/conversation\//,
    /\/chat\/completions/i,
  ],

  // 打开页面时可能出现的弹窗/引导按钮文案
  popupTexts: ['接受协议', '开始体验', '我知道了', '同意并继续', '暂不开启', '暂不登录', '以后再说'],

  // 未登录时页面上可能出现的文案（仅用于提示）
  loginHints: ['登录', '立即登录', '加入体验'],
};

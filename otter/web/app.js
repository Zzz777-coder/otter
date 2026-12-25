// otter GUI v8 — 前端桥与渲染。
// 渲染层(2026-09-22 第四次修正):弃用全部手写 markdown
// 解析器(三轮启发式修补均有边界错误),改用 marked(MIT
// 标准库)+ breaks 单换行;代码框为 marked 输出的
// 后处理增强(GitHub 式头部条+复制键)。
// Python 侧通过 evaluate_js 调 window.otterUI.*;JS 通过 window.pywebview.api.* 调 Python。
"use strict";

const $ = (sel) => document.querySelector(sel);
const thread = $("#thread");
const input = $("#input");
const sendBtn = $("#send");
let busy = false;
let currentAssistant = null;
let pendingChars = 0;

// ── "思考中"指示 + 任务级计时 ────────────────────────────────────
// 修正(2026-09-22):submit 后立即显示(此前等首个 MODEL_STARTED,首字延迟期
// 3-10 秒空窗——正是用户盯着看的时候,以为秒表没跳)
let thinkingEl = null;
let taskStartTime = 0;
let thinkingTimer = null;
let rawBuf = "";           // 2026-09-22 流式渲染:当前段的原始 markdown 缓冲
let currentChunk = null;   // 2026-09-29 用户要求"一次回复一个头像":同一轮的多段正文
                           // 各占一个 .md-chunk,合并在同一个 assistant 块里
let streamRenderTimer = null;

function fmtElapsed(ms) {
  const s = Math.floor(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}`;
}
function refreshThinking() {
  // 2026-09-23 用户定版:秒表=chat 内常驻行「otter 正在思考中(已思考 Xs·已生成 N 字)」,
  // 全程显示到任务结束(流式/工具轮期间也不消失);状态栏不再承担计时
  const elapsed = taskStartTime ? fmtElapsed(Date.now() - taskStartTime) : "0s";
  if (thinkingEl) {
    thinkingEl.textContent = `otter 正在思考中(已思考 ${elapsed} · 已生成 ${pendingChars} 字)`;
  }
}
function ensureThinking() {
  // 修复(2026-09-23 #43):thinkingEl 悬空(thread 被整体清空)时自愈重建——
  // 否则"正在思考中"行会写进已分离节点,界面看不到且永不恢复
  if (thinkingEl && thinkingEl.parentNode !== thread) thinkingEl = null;
  if (!thinkingEl) {
    thinkingEl = document.createElement("div");
    thinkingEl.className = "meta system thinking";
    thread.appendChild(thinkingEl);
  }
  if (!thinkingTimer) thinkingTimer = setInterval(refreshThinking, 1000);
  refreshThinking();
  scrollBottom();
}
function showThinking() { ensureThinking(); }
function hideThinkingKeepTimer() {  // 换指示不掐秒表
  if (thinkingEl) { thinkingEl.remove(); thinkingEl = null; }
}
function hideThinking() {
  hideThinkingKeepTimer();
  if (thinkingTimer) { clearInterval(thinkingTimer); thinkingTimer = null; }
  pendingChars = 0;
}
// 2026-09-23:新内容永远插到思考行**上面**——思考行全程钉在对话流底部直到任务结束
// 修复(2026-09-23 #43):onHistory/#newConv 用 innerHTML="" 清空 thread 后 thinkingEl
// 仍指向已分离节点——悬空参照令 insertBefore 抛 NotFoundError,连锁丢掉整批后续事件
// (meta/卡片/气泡全部不上屏,且 pywebview 会静默吞错)。统一走 mountAboveThinking:
// 参照失效即自愈置空并降级 appendChild,任何路径不再抛
function mountAboveThinking(el) {
  if (thinkingEl && thinkingEl.parentNode !== thread) thinkingEl = null;  // 悬空守卫(自愈)
  if (thinkingEl) thread.insertBefore(el, thinkingEl);
  else thread.appendChild(el);
  scrollBottom();
}
function insertAboveThinking(el) { mountAboveThinking(el); }

// 流式渲染:delta 追加进缓冲,防抖后用 marked 增量重渲染当前块(格式渐现,无裸文本期)
function scheduleStreamRender() {
  if (streamRenderTimer) return;
  streamRenderTimer = setTimeout(() => {
    streamRenderTimer = null;
    if (currentAssistant && currentChunk) {
      renderMarkdown(currentChunk, rawBuf);  // 2026-09-29:渲染进当前段,不再整块替换
      scrollBottom();
    }
  }, 120);
}

// ── Python → JS 回调入口 ─────────────────────────────────────────
window.otterUI = {
  onBackendReady(payload) {
    $("#statusbar").textContent = `就绪 · 模型 ${payload.model}`;
    $("#modelBadge").textContent = payload.model;
    renderConvs(payload.conversations || []);
    loadWorkspaces();  // 2026-09-24 最近工作区:后端就绪即拉清单填两个下拉(历史页查看+会话页切换)
  },
  // 2026-09-23 用户要求改版:单键 Act/Plan → 「普通/计划」分段控件;状态单一事实源
  // 仍在 Python(toggle_mode 回推),此处只做渲染——激活段/placeholder/状态栏/chat 提示行
  onMode(payload) {
    const plan = payload.mode === "plan";
    document.querySelectorAll(".seg-btn").forEach((b) =>
      b.classList.toggle("active", plan ? b.dataset.mode === "plan" : b.dataset.mode === "normal"));
    input.placeholder = plan ? "计划模式:只读调查与规划,不修改文件…" : "告诉 Otter 你想完成什么…";
    $("#statusbar").textContent = plan ? "[PLAN] 只读模式" : "就绪";
    meta("system", plan
      ? "── 已切换到 PLAN 只读模式(检索与分析,不写文件)──"
      : "── 已切换到 ACT 执行模式(可写文件)──");
  },
  onDelta(text) {
    pendingChars += text.length;
    // 2026-09-29:惰性建块与段(块=头像单元,段=工具轮间隔的一段正文)——
    // 同轮多段进同一块,用户看到"一次回复一个头像"
    ensureChunk();
    rawBuf += text;
    scheduleStreamRender();
    refreshThinking();
  },
  onEvent(arg0, arg1) {
    // 修复(2026-09-23 #44,产物卡片问题真根因):Python 侧 _js("onEvent", {"type":...,**payload})
    // 只传**一个合并对象**——原签名 (type, p) 里 type 接到的是整个对象,所有字符串比较
    // 恒 false,事件 UI(step/tool/预算/PLAN/ARTIFACT meta+卡片)全部静默死亡且无任何报错。
    // 探针(--gui-artifact-probe)0/15 暴露:handler 正常返回、DOM 零变化。兼容两种调用形态。
    const type = typeof arg0 === "string" ? arg0 : (arg0 && arg0.type);
    const p = (typeof arg0 === "string" ? arg1 : arg0) || {};
    // 修复(2026-09-23 #43):整个分发包 try/catch——任一分支抛错会让本次 evaluate_js
    // 整体失败且被 pywebview 静默吞掉(前端表现为"事件随机丢"),现在至少落 __errLog 可查
    try {
    // 2026-09-23:PLAN 模式的 step 行加徽标(模式已常驻,run 级 mode 随事件携带)
    // 2026-09-29 用户要求"一次回复一个头像":MODEL_STARTED 不再收口开新块——
    // 工具轮只是换一段(currentChunk 置空,下段正文续进同一头像块)
    if (type === "MODEL_STARTED") {
      // 2026-10-26 断段修复(真机截图暴露:"我"字孤立成行):防抖 120ms 窗口内
      // MODEL_STARTED 抢先到达会把 currentChunk 置空,稍后定时器因 chunk 为 null
      // 跳过渲染——缓冲里未上屏的正文被永久丢弃,或半句话被切成两段显示成硬换行。
      // 开新段前先冲刷:缓冲有残留立即终渲染进当前段,任何时序下正文零丢失
      if (rawBuf.trim() && currentChunk) renderMarkdown(currentChunk, rawBuf);
      rawBuf = ""; currentChunk = null; ensureThinking(); meta("system", `${p.via ? "🦦" + p.via + " · " : ""}step ${p.step}${p.mode === "plan" ? " · PLAN" : ""}`);
    }
    // 2026-11-07 空轮兜底可见化:推理模型仅思考未出正文、后端注入重问消息时,
    // 过程日志给一行提示——否则 GUI 长时间静默,用户不知道发生过自动重问
    else if (type === "MODEL_EMPTY_RETRY") { meta("system", `🤔 本轮仅有思考未出正文,已自动重问(step ${p.step})`); }
    // 2026-10-25 子代理三段式卡片(用户要求):派出横幅(任务原文)→ 下方实时
    // "处理中"步骤列表 → 完成后直接给出结论;过程事件按 via+run_id 归组进卡
    else if (type === "SUBAGENT_STARTED") { subCardOpen(p); }
    else if (type === "SUBAGENT_COMPLETED") { subCardClose(p); }
    else if (type === "TOOL_STARTED") {
      const sub = subCardOf(p);
      if (sub) { subCardStep(sub, p); }
      else {
        const args = JSON.stringify(p.arguments || {});
        meta("tool", `${p.via ? "🦦" + p.via + " · " : ""}⚡ ${p.name} ${args.length > 130 ? args.slice(0, 130) + "…" : args}`);
      }
    }
    else if (type === "TOOL_COMPLETED") {
      const sub = subCardOf(p);
      if (sub) { subCardStepDone(sub, p); $("#statusbar").textContent = `🦦 子代理 ${subViaName(p.via)}:工具 ${p.name} 完成`; }
      else { $("#statusbar").textContent = `工具 ${p.name} 完成`; }
    }
    else if (type === "RUN_FINALIZING") { meta("system", "! 达到最大步数,收尾总结中"); }
    // 修正(2026-09-23):DIFF_PREVIEW 不在事件路径建卡——gate(onDiffPreview)路径会建,
    // 双路径导致重复卡片/竞态;此处仅留提示,卡片由 gate 统一创建
    else if (type === "DIFF_PREVIEW") { /* 卡片由 onDiffPreview(gate)创建 */ }
    else if (type === "ARTIFACT") {
      // 2026-09-23 调试:先用已验证的 meta() 显示一行,同时尝试渲染完整卡片
      meta("ok", `📦 产物已创建: ${p.name || p.path || "?"} (${fmtSize(p.size || 0)})`);
      try { showArtifactCard(p); } catch (e) {
        (window.__errLog = window.__errLog || []).push("showArtifactCard error: " + String(e));
      }
      railDot("artifacts", true);  // 2026-09-24 rail 徽标:有新交付物,artifacts 键亮点
    }
    // 2026-09-29 用户终版:过程行中不再散插文件链接——文件变更攒进 runFiles,
    // 任务收口(onDone/onError/onStopped)统一输出「产出文件」卡;胶囊同步更新
    else if (type === "FILE_CHANGED") {
      try {
        runFiles.set(p.path || p.name || "?", p);
        barAdd(p);
      } catch (e) {
        (window.__errLog = window.__errLog || []).push("FILE_CHANGED error: " + String(e));
      }
    }
    else if (type === "RUN_BUDGET_WARNING") { meta("system", `💰 预算提醒 ${p.used}/${p.budget} token`); }
    else if (type === "RUN_BUDGET_FINALIZING") { meta("system", "💰 预算收口:即将耗尽,已注入收口指令"); }
    else if (type === "RUN_BUDGET_EXCEEDED") { meta("err", `💰 预算硬停 ${p.used}/${p.budget} token`); }
    // 2026-11-03 熔断归档卡:EXCEEDED 只是一行红字,归档包在哪、现场长什么样
    // 用户无从知晓——此卡把归档路径+README 现场摘要直接端到眼前(后端 Run 结束
    // 时自动 archive_incident 后推送)
    else if (type === "RUN_BUDGET_ARCHIVED") { budgetArchivedCard(p); }
    // 2026-09-29 用户要求(仿 codex 压缩展示):压缩不再缩成一行横线——渲染摘要卡,
    // 把压缩产物(当前目标/已完成/待办等)直接展示给用户;无 summary 的旧事件退回提示行
    else if (type === "CONTEXT_COMPACTED") { showCompactCard(p); }
    // 2026-11-03 挖掘提示卡(用户需求:回复完自动提示"监测到重复多次,是否形成
    // skill?")——此前该事件无分支,提示静默丢失,用户须主动 /skill cand 才知道
    else if (type === "SKILL_DISTILLED") { skillDistillCard(p); }
    // 2026-09-23 常驻 PLAN 模式:计划产物落盘提示(loop 的 Plan Mode v2 既有事件)
    else if (type === "PLAN_RESULT") {
      if (p.valid && p.plan_file) meta("ok", `📋 计划已存盘:${p.plan_file}(切回 Act 后可要求按它执行)`);
      else meta("err", "⚠ 本次输出未包含'## 步骤'小节,计划格式不完整,未存盘");
    }
    } catch (e) {  // #43 兜底:错误落 __errLog(探针/E2E 可读),不再静默
      (window.__errLog = window.__errLog || []).push(`onEvent(${type}) error: ` + String(e && e.stack || e));
    }
  },
  onDone(payload) {
    // 2026-09-29 用户终版:过程线不断块;任务收口统一输出本任务攒下的文件卡
    hideThinking();
    // 修复(2026-09-23 重复回复):流式期间已有 assistant 块(finalize 会渲染剩余 buffer)
    // 不再另起新块——只在流式没产生块时(如无输出)才建终块
    let doneBlk = null;  // 2026-10-15 新增:留收口块引用——finalize 后置空,用量行要挂气泡尾部
    if (currentAssistant) {
      doneBlk = finalizeAssistant();
    } else if ((payload.final_text || "").trim()) {
      startAssistant();
      const text = payload.final_text;
      renderMarkdown(ensureChunk(), text);  // 2026-09-29:终文本渲染进段(ensureChunk 清缓冲,先存)
      doneBlk = finalizeAssistant();
    }
    rawBuf = "";
    // 2026-10-15 新增:本轮真实 token 用量行(onDone 携带;字段未知显示"—",全未知不显示)
    appendUsageLine(doneBlk, payload.usage_in, payload.usage_out);
    meta("ok", `✔ ${payload.summary}`);
    flushRunFiles();  // 2026-09-29 终版:多个文件统一放在任务最后输出
    setBusy(false);
    retryText = null; setRetryUI();  // 2026-11-13 中断重发:成功收口清重发态
    railDot("runs", true);  // 2026-09-24 rail 徽标:run 落地,runs 键亮点(切页即清)
  },
  onError(text) {
    hideThinking();
    finalizeAssistant();
    meta("err", `❌ 出错:${text}`);
    flushRunFiles();  // 2026-09-29:失败也把已产生的文件如实列出
    setBusy(false);
    retryText = lastUserText || null; setRetryUI();  // 2026-11-13 中断重发:失败后发送键变重发
    railDot("runs", true);  // 2026-09-24 rail 徽标:失败也是新历史
  },
  onStopped() {
    hideThinking();
    finalizeAssistant();
    meta("system", "⏹ 已停止");
    flushRunFiles();  // 2026-09-29:中断也把已产生的文件如实列出
    setBusy(false);
    retryText = lastUserText || null; setRetryUI();  // 2026-11-13 中断重发:手动停止同样可一键重发
    railDot("runs", true);  // 2026-09-24 rail 徽标:中断也是新历史
  },
  onConversations(convs) { renderConvs(convs); },
  // 2026-09-29 用户要求(界面能打开文件):回放补发本会话文件变更链接行——
  // onHistory 只重建消息气泡,实时渲染的 FILE_CHANGED 链接行回放时丢失,
  // 重启后界面上没有文件入口;点击链接内联预览/打开(与实时链路同一函数)
  onHistoryFiles(files) {
    barClear();  // 回放重灌:先丢旧会话数据(胶囊/文件卡随 onHistory 已清)
    for (const p of files || []) {
      try { barAdd(p); } catch (e) {
        (window.__errLog = window.__errLog || []).push("onHistoryFiles error: " + String(e));
      }
    }
    // 2026-09-29 终版:回放同样以「产出文件」卡统一收尾(放会话末尾)
    renderFileCard(files || []);
  },
  onDiffPreview(payload) { return showDiffCard(payload); },  // M3.5:返回 Promise,Python 侧等待采纳/拒绝
  onHistory(messages) {
    thread.innerHTML = "";
    currentAssistant = null;
    procLog = null;  // 2026-09-29 终版:回放重建唯一一条过程线(不再按正文分段)
    subCards.clear();  // 2026-10-25 子代理卡片随清屏重置(旧卡 DOM 已随 thread 清掉)
    barClear();  // 2026-09-29 产物胶囊随清屏重置(数据由 onHistoryFiles 重灌)
    // 修复(2026-09-23 #43):清空 thread 后必须复位 thinkingEl——否则它指向已分离
    // 节点,后续 ensureThinking 不重建、insertBefore 抛 NotFoundError(事件整批丢失)
    hideThinkingKeepTimer();
    for (const m of messages) {
      if (m.role === "user") {
        finalizeAssistant();  // 2026-09-29:用户提问才断块——一次提问的多段回复合并在同一个头像块
        addUser(m.content || "");
      } else if (m.role === "assistant") {
        // 2026-10-15 新增:回放路径同样显示每轮用量——后端把本轮 Run 的用量挂在该轮
        // 最后一条 assistant 消息上;先于空内容跳过(空终稿的 Run 用量也不丢,无块时
        // 退回消息流行)
        appendUsageLine(currentAssistant, m.usage_in, m.usage_out);
        if (!(m.content || "").trim()) continue;
        // 块在则续段(每条 assistant 消息=一段),不在则开块:连续 assistant
        // 消息(工具轮间隔)合并在同一个头像块里
        if (!currentAssistant) startAssistant();
        currentChunk = document.createElement("div");
        currentChunk.className = "md-chunk";
        currentAssistant.querySelector(".body").appendChild(currentChunk);
        renderMarkdown(currentChunk, m.content);
      } else if (m.role === "compact") {
        // 2026-11-03 回放渲染压缩卡:后端把该轮 CONTEXT_COMPACTED 事件按 run 归属
        // 插进回放流(role=compact),与实时同款渲染(run_id 去重防与缓存态重复)
        showCompactCard(m);
      } else if (m.role === "tool") {
        const firstLine = (m.content || "").split("\n").find((l) => l.trim()) || "";
        meta("tool", `⚡ ${m.name || "tool"} ${firstLine.slice(0, 80)}`);
      }
    }
    finalizeAssistant();  // 回放收尾:最后一块落定
    // 2026-11-13 中断重发:回放末尾是未回答的 user 消息(run 失败/被停的现场)→
    // 进会话即置重发态,原文取该条消息(覆盖重启 GUI 后回到中断会话的场景)
    const lastMsg = messages[messages.length - 1];
    if (lastMsg && lastMsg.role === "user" && (lastMsg.content || "").trim()) {
      lastUserText = lastMsg.content;
      retryText = lastUserText;
    } else { retryText = null; }
    setRetryUI();
    scrollBottom();
  },
};

window.addEventListener("pywebviewready", async () => {
  await window.pywebview.api.ready();
});

// ── Markdown 渲染(marked 标准库)──────────────────────────────────
const ICON_COPY = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
const ICON_CHECK = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>';

function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { /* 降级失败 */ }
  ta.remove();
  return Promise.resolve(ok);
}

function enhanceCodeBlocks(container) {
  // marked 输出 <pre><code class="language-java">:包 GitHub 式头部条(语言+复制键)
  container.querySelectorAll("pre").forEach((pre) => {
    if (pre.parentElement && pre.parentElement.classList.contains("code-wrap")) return;
    const code = pre.querySelector("code");
    const lang = ((code ? code.className : "") || "").replace(/^language-/, "");
    const wrap = document.createElement("div");
    wrap.className = "code-wrap";
    const head = document.createElement("div");
    head.className = "code-head";
    const label = document.createElement("span");
    label.className = "code-lang";
    label.textContent = lang || "code";
    const btn = document.createElement("button");
    btn.className = "copy-btn";
    btn.title = "复制代码";
    btn.innerHTML = ICON_COPY + "<i>复制</i>";
    btn.onclick = async () => {
      const ok = await copyText((code || pre).textContent);
      btn.classList.add("ok");
      btn.innerHTML = ICON_CHECK + `<i>${ok ? "已复制" : "失败"}</i>`;
      setTimeout(() => { btn.classList.remove("ok"); btn.innerHTML = ICON_COPY + "<i>复制</i>"; }, 1600);
    };
    head.append(label, btn);
    pre.replaceWith(wrap);
    wrap.append(head, pre);
  });
}

// 修正(2026-09-23):esc 函数在 v8 重写时被误删——diff/产物卡片的 esc(p.name) 抛
// ReferenceError → showDiffCard 崩 → Python 侧瞬时判"拒绝"(真机:diff 框不出现、写盘被拒)
function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

// ── 正文内联文件链接(2026-10-23)──
// 需求:助手正文里提到的产物文件(如 agent-capability-stack-notes.pdf)此前是纯文本,
// 点击无反应;现在点击即用系统默认应用打开。复用后端 open_artifact 两级查找:
// 纯文件名按产物索引 name 命中,带路径走文件系统直连兜底,无需后端改动。
const IFL_EXT = "pdf|png|jpe?g|gif|svg|csv|json|md|txt|html?|xlsx|xls|docx|pptx|zip|log|py|ipynb|toml|yaml";
const IFL_PATH_RE = new RegExp("(\\/?(?:[\\w.\\-\\u4e00-\\u9fff]+\\/)*[\\w.\\-\\u4e00-\\u9fff]+\\.(?:" + IFL_EXT + "))", "i");
// 纯函数:文本 → [{text}] 与 [{path}] 段序列(测试直接覆盖;DOM 桩无文本节点时应用层安全空转)
function splitFilePaths(text) {
  const s = String(text ?? "");
  const out = []; let last = 0, m;
  const re = new RegExp(IFL_PATH_RE.source, "gi");  // 每次新建,避免全局正则 lastIndex 串状态
  while ((m = re.exec(s)) !== null) {
    if (m.index > last) out.push({ text: s.slice(last, m.index) });
    out.push({ path: m[0] });
    last = m.index + m[0].length;
  }
  if (last < s.length) out.push({ text: s.slice(last) });
  return out;
}
// DOM 应用:遍历文本节点(跳过 <a> 与已生成的内联链接),路径段替换为可点击 span
function linkifyFilePaths(el) {
  if (!el) return;
  const targets = [];
  const walk = (node) => {
    const kids = node.childNodes;          // 测试桩无 childNodes → 不收集,空转不崩
    if (!kids) return;
    for (const child of Array.from(kids)) {
      if (child.nodeType === 3) {
        if (IFL_PATH_RE.test(child.nodeValue || "")) targets.push(child);
      } else if (child.nodeType === 1 && child.tagName !== "A" && !(child.classList && child.classList.contains("ifl"))) {
        walk(child);
      }
    }
  };
  walk(el);
  for (const t of targets) {
    const segs = splitFilePaths(t.nodeValue);
    if (segs.length <= 1 || !segs.some((s) => s.path)) continue;
    if (!t.parentNode || typeof t.parentNode.replaceChild !== "function") continue;  // 桩防御
    const frag = document.createDocumentFragment ? document.createDocumentFragment() : document.createElement("span");
    for (const seg of segs) {
      if (seg.path) {
        const span = document.createElement("span");
        span.className = "file-link ifl";   // 样式复用现有 .file-link;ifl 仅作识别标记
        span.textContent = seg.path;
        span.title = "点击用系统默认应用打开";
        const p = seg.path;
        span.addEventListener("click", () => openViaApi({ path: p }));
        frag.appendChild(span);
      } else {
        frag.appendChild(document.createTextNode(seg.text));
      }
    }
    t.parentNode.replaceChild(frag, t);
  }
}

function renderMarkdown(el, text) {
  el.innerHTML = "";
  if (!text) return;
  if (typeof marked === "undefined") {  // 极端兜底:库未加载时纯文本
    el.textContent = text;
    return;
  }
  // gfm=表格/删除线/任务列表;breaks=单换行即 <br>(解决"长文本不换行")
  let html = marked.parse(String(text), { gfm: true, breaks: true });
  html = html.replace(/<script[\s\S]*?<\/script>/gi, "");  // 轻量安全过滤
  el.innerHTML = html;
  enhanceCodeBlocks(el);
  linkifyFilePaths(el);  // 2026-10-23:正文里的文件路径变为可点击,点击调系统默认应用打开
}

// ── 消息组件 ─────────────────────────────────────────────────────
function addUser(text) {
  const div = document.createElement("div");
  div.className = "msg-user";
  const b = document.createElement("div");
  b.className = "bubble";
  b.textContent = text;
  div.appendChild(b);
  insertAboveThinking(div);
}

function startAssistant() {
  finalizeAssistant();
  const div = document.createElement("div");
  div.className = "msg-assistant busy";
  div.innerHTML = `<div class="author"><div class="avatar"></div><span class="name">otter</span></div><div class="body"></div>`;
  insertAboveThinking(div);
  currentAssistant = div;
  currentChunk = null;  // 2026-09-29:新块新段落(currentChunk 由首个 delta 惰性建)
}

// 2026-09-29 用户要求"一次回复一个头像":同一轮 Run 的多段正文(工具调用间隔
// 产生)各建一个 .md-chunk 追加进当前块,不再每段各起一个头像块
function ensureChunk() {
  if (!currentAssistant) startAssistant();
  if (!currentChunk) {
    currentChunk = document.createElement("div");
    currentChunk.className = "md-chunk";
    currentAssistant.querySelector(".body").appendChild(currentChunk);
    rawBuf = "";
  }
  return currentChunk;
}

function finalizeAssistant() {
  // 2026-10-15 新增:返回刚收口的块(onDone 要在其尾部挂本轮用量行,而此处会置空
  // 引用);无块返回 null,原有时序与副作用不变
  if (!currentAssistant) return null;
  const blk = currentAssistant;
  blk.classList.remove("busy");
  if (streamRenderTimer) { clearTimeout(streamRenderTimer); streamRenderTimer = null; }
  if (rawBuf.trim()) {
    const text = rawBuf;                     // ensureChunk 建新段会清缓冲,先存文本
    renderMarkdown(ensureChunk(), text);  // 收尾兜底:缓冲若有残留立即终渲染进当前段
  }
  currentAssistant = null;
  currentChunk = null;
  return blk;
}

// 2026-10-15 新增:本轮真实 token 用量行——挂在助手气泡尾部(空跑无块时退回消息流)。
// 口径与后端记账一致"未知即 None":未知字段显示"—",两者都未知整行不显示(不伪装 0)
function appendUsageLine(blk, uin, uout) {
  if (uin == null && uout == null) return;
  const div = document.createElement("div");
  div.className = "meta system usage";
  div.textContent = `本轮 ${uin == null ? "—" : uin} in / ${uout == null ? "—" : uout} out tokens`;
  if (blk) blk.appendChild(div);
  else mountAboveThinking(div);
}

// ── diff 预览卡片(M3.5):GUI 侧展示变更,采纳后写盘(preview_gate 在 Python 侧)──
let pendingDiffResolve = null;
function showDiffCard(p) {
  hideThinkingKeepTimer();
  const card = document.createElement("div");
  card.className = "msg-assistant diff-card";
  const head = document.createElement("div");
  head.className = "author";
  head.innerHTML = `<div class="avatar"></div><span class="name">📝 变更预览 · ${esc(p.name)} → ${esc(p.path || "")}</span>`;
  const body = document.createElement("div");
  body.className = "body";
  const pre = document.createElement("pre");
  pre.className = "diff-pre";
  pre.textContent = (p.diff || "").split("\n").slice(0, 120).join("\n");
  body.appendChild(pre);
  const actions = document.createElement("div");
  actions.className = "diff-actions";
  const ok = document.createElement("button");
  ok.className = "diff-btn ok"; ok.textContent = "✓ 采纳写入";
  const no = document.createElement("button");
  no.className = "diff-btn no"; no.textContent = "✗ 拒绝";
  actions.append(ok, no);
  card.append(head, body, actions);
  mountAboveThinking(card);  // #43:统一挂载(悬空 thinkingEl 时不再抛 NotFoundError)
  return new Promise((resolve) => {
    pendingDiffResolve = resolve;
    const finish = (v) => {
      card.querySelectorAll("button").forEach((b) => (b.disabled = true));
      actions.remove();
      card.style.opacity = v ? "1" : "0.55";
      if (!v) card.appendChild(Object.assign(document.createElement("div"),
        { className: "meta err", textContent: "已拒绝,文件未改动" }));
      if (pendingDiffResolve === resolve) pendingDiffResolve = null;
      resolve(v);
    };
    ok.onclick = () => finish(true);
    no.onclick = () => finish(false);
  });
}

// ── 产物卡片(类 Codex Desktop):内嵌预览 + 三通道打开 ──
const ICON_FILE = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/></svg>';
function fmtSize(bytes) {
  if (!bytes || bytes < 1024) return (bytes || 0) + "B";
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + "KB";
  return (bytes / 1048576).toFixed(1) + "MB";
}
// 2026-09-24 R5 拆分:buildArtifactCard 只构建返回元素(供 FILE_CHANGED 链接行
// 内联展开复用);showArtifactCard 保持原挂载行为(ARTIFACT 事件路径,探针回归依赖)
function buildArtifactCard(p) {
  const card = document.createElement("div");
  card.className = "artifact-preview-card";

  // 头部:图标 + 文件名 + 大小 + 类型
  const head = document.createElement("div");
  head.className = "apc-head";
  const typeLabel = p.preview_type === "image" ? "图片" :
                    p.preview_type === "pdf" ? "PDF" :
                    p.preview_type === "code" ? (p.lang || "代码") :
                    p.preview_type === "text" ? "文本" : "文件";
  head.innerHTML = `${ICON_FILE} <span class="apc-name">${esc(p.name || "")}</span>
    <span class="apc-meta">${fmtSize(p.size)} · ${esc(typeLabel)}</span>
    ${p.note ? `<span class="apc-note">${esc(p.note)}</span>` : ""}`;

  // 预览区:按类型
  const body = document.createElement("div");
  body.className = "apc-body";
  const t = p.preview_type;

  if (t === "image" && p.data) {
    const img = document.createElement("img");
    img.className = "apc-img";
    img.src = `data:${p.mime || "image/jpeg"};base64,${p.data}`;
    img.onclick = () => window.pywebview.api.open_artifact(p.name, "open");
    body.appendChild(img);
  } else if (t === "pdf" && p.file_url) {
    const emb = document.createElement("embed");
    emb.className = "apc-pdf";
    emb.src = p.file_url;
    emb.type = "application/pdf";
    body.appendChild(emb);
  } else if ((t === "code" || t === "text") && p.content) {
    const pre = document.createElement("pre");
    pre.className = "apc-code";
    pre.textContent = p.content;
    if (p.content.split("\n").length >= 40) pre.textContent += "\n…(截断)";
    body.appendChild(pre);
  } else {
    body.innerHTML = `<div class="apc-binary">📄<br>${esc(p.name || "文件")}<br>${fmtSize(p.size)}</div>`;
  }

  // 操作按钮(2026-09-24 R5:优先用 path 直连——普通写盘文件不在 artifact 索引里,
  // artifact.open_artifact 已加文件系统兜底;artifact_publish 场景 path 同样可解析)
  const actions = document.createElement("div");
  actions.className = "apc-actions";
  for (const [how, label] of [["open", "打开"], ["finder", "Finder"], ["vscode", "VS Code"]]) {
    const b = document.createElement("button");
    b.className = "apc-btn";
    b.textContent = label;
    b.onclick = async () => {
      b.textContent = "…";
      b.textContent = await window.pywebview.api.open_artifact(p.path || p.name, how);
      setTimeout(() => (b.textContent = label), 1800);
    };
    actions.appendChild(b);
  }

  card.append(head, body, actions);
  return card;
}

function showArtifactCard(p) {
  mountAboveThinking(buildArtifactCard(p));  // #43:统一挂载(含悬空守卫)
}

// ── 2026-09-29 用户终版:文件统一收尾输出 + 右侧预览面板 ──
// 多个文件不再散插链接行:任务收口统一输出「产出文件」卡;单击文件在右侧
// 预览栏查看(参照 codex 截图布局),打开系统程序走卡内按钮。
let runFiles = new Map();   // 本 Run 攒的文件变更(path→payload,同 path 覆盖)
function flushRunFiles() {
  if (!runFiles.size) return;
  renderFileCard(Array.from(runFiles.values()));
  runFiles = new Map();  // 输出即清:下一 Run 重新攒
}
function renderFileCard(files) {
  if (!files || !files.length) return;
  const card = document.createElement("div");
  card.className = "fc-card";
  const title = document.createElement("div");
  title.className = "fc-title";
  title.textContent = `📄 产出文件 · ${files.length}`;
  card.appendChild(title);
  for (const p of files) {
    const row = document.createElement("div");
    row.className = "fc-row";
    const ico = document.createElement("span");
    ico.className = "file-ico";
    ico.innerHTML = ICON_FILE;
    const name = document.createElement("span");
    name.className = "fc-name";
    name.textContent = p.name || p.path || "?";
    name.title = p.path || "";
    const act = document.createElement("span");
    act.className = "fc-action";
    act.textContent = (p.action || "") +
      ((p.plus != null || p.minus != null) ? ` (+${p.plus || 0}/-${p.minus || 0})` : "");
    row.append(ico, name, act);
    row.onclick = () => showPreview(p);  // 用户终版:单击=右侧区域预览
    card.appendChild(row);
  }
  mountAboveThinking(card);
}
// 右侧预览栏:点文件展开,现拉磁盘(preview_file),复用产物卡渲染;关闭收起
async function showPreview(p) {
  const pane = $("#previewPane");
  if (!pane) return;
  const q = Object.assign({}, p);
  if (!q.preview_type && (q.path || q.name) && window.pywebview) {
    try { Object.assign(q, await window.pywebview.api.preview_file(q.path || q.name)); } catch (e) {
      /* 拉失败走 binary 兜底卡 */
    }
  }
  pane.innerHTML = "";
  pane.classList.remove("hidden");
  const close = document.createElement("button");
  close.className = "pane-close";
  close.textContent = "✕";
  close.title = "关闭预览";
  close.onclick = () => { pane.classList.add("hidden"); pane.innerHTML = ""; };
  pane.appendChild(close);
  pane.appendChild(buildArtifactCard(q));  // 卡内自带 打开/Finder/VS Code 三通道
}


// 本会话涉及的文件统一收纳在聊天流顶部的胶囊里,点开是文件面板(每行:文件名+
// 预览/打开按钮);消息流中的链接行保留(上下文位置有意义)。数据来源:实时
// FILE_CHANGED + 回放 onHistoryFiles,同 path 覆盖留最新状态;切会话清空。
// ── 2026-09-29 会话产物胶囊(用户要求仿 codex「N artifacts」)──
let artifactsBar = null;   // {el, files: Map<path,payload>, open}
function barEnsure() {
  // 悬空守卫(与 thinkingEl 同款):onHistory/#newConv 清屏后旧节点已分离,重建
  if (artifactsBar && artifactsBar.el.parentNode !== thread) artifactsBar = null;
  if (!artifactsBar) {
    const el = document.createElement("div");
    el.className = "art-bar";
    thread.insertBefore(el, thread.firstChild);
    artifactsBar = { el, files: new Map(), open: false };
  }
  return artifactsBar;
}
function barClear() {
  // 切会话/新建:数据一并丢弃(节点已被 innerHTML="" 移除,这里只清状态)
  artifactsBar = null;
}
function barAdd(p) {
  barEnsure().files.set(p.path || p.name || "?", p);
  barRender();
}
async function openViaApi(p) {
  if (!window.pywebview) return;
  try { await window.pywebview.api.open_artifact(p.path || p.name, "open"); } catch (e) {
    (window.__errLog = window.__errLog || []).push("openViaApi error: " + String(e));
  }
}
function barRender() {
  const bar = artifactsBar;
  if (!bar || bar.el.parentNode !== thread) return;
  const files = Array.from(bar.files.values());
  const el = bar.el;
  el.innerHTML = "";
  if (!files.length) return;
  const pill = document.createElement("button");
  pill.type = "button";
  pill.className = "art-pill";
  pill.textContent = `📄 ${files.length} 个产物`;
  pill.onclick = () => { bar.open = !bar.open; barRender(); };
  const panel = document.createElement("div");
  panel.className = "art-panel";
  if (!bar.open) panel.style.display = "none";
  for (const p of files) {
    const row = document.createElement("div");
    row.className = "art-row";
    const name = document.createElement("span");
    name.className = "art-name";
    name.title = p.path || p.name || "";
    name.textContent = p.name || p.path || "?";
    // 2026-09-29 终版:单击=右侧预览(与文件卡同交互);「打开」按钮=系统程序
    name.onclick = () => showPreview(p);
    const bPrev = document.createElement("button");
    bPrev.type = "button";
    bPrev.className = "art-btn";
    bPrev.textContent = "预览";
    bPrev.onclick = (ev) => { if (ev && ev.stopPropagation) ev.stopPropagation(); showPreview(p); };
    const bOpen = document.createElement("button");
    bOpen.type = "button";
    bOpen.className = "art-btn";
    bOpen.textContent = "打开";
    bOpen.onclick = (ev) => { if (ev && ev.stopPropagation) ev.stopPropagation(); openViaApi(p); };
    row.append(name, bPrev, bOpen);
    panel.appendChild(row);
  }
  el.append(pill, panel);
}

// ── 2026-09-24 R5:文件变更链接行(⚙/📎 行)── 【2026-09-29 终版退役:不再实时
// 插入消息流——多个文件统一在任务收口以「产出文件」卡输出(renderFileCard),
// 单击走右侧预览。函数保留供回溯,无调用点】
function showFileLink(p) {
  const line = document.createElement("div");
  line.className = "meta file-changed";
  // 2026-09-24 R8(用户要求):超链接做成「文件图标+超链接」——图标复用产物卡的
  // 文件 SVG(与 📦 卡片同款),文件名为链接
  const ico = document.createElement("span");
  ico.className = "file-ico";
  ico.innerHTML = ICON_FILE;
  const act = document.createElement("span");
  act.textContent = ` ${p.action || "已修改"} `;
  const a = document.createElement("a");
  a.className = "file-link";
  a.href = "#";
  a.textContent = p.name || p.path || "?";
  a.onclick = (ev) => {
    if (ev && ev.preventDefault) ev.preventDefault();
    if (a.__openTimer) { clearTimeout(a.__openTimer); a.__openTimer = null; }
    a.__openTimer = setTimeout(() => { a.__openTimer = null; openViaApi(p); }, 300);
    return false;
  };
  a.ondblclick = (ev) => {
    if (ev && ev.preventDefault) ev.preventDefault();
    if (a.__openTimer) { clearTimeout(a.__openTimer); a.__openTimer = null; }
    toggleFilePreview(p, line);
    return false;
  };
  line.append(ico, act, a);
  if (p.plus != null || p.minus != null) {
    const st = document.createElement("span");
    st.textContent = ` (+${p.plus || 0}/-${p.minus || 0})`;
    line.appendChild(st);
  }
  mountAboveThinking(line);
}

async function toggleFilePreview(p, anchor) {
  if (anchor.__card) { anchor.__card.remove(); anchor.__card = null; return; }
  // payload 缺预览字段时按需补拉(CLI 场景/预览生成曾失败)
  if (!p.preview_type && p.path && window.pywebview) {
    try { Object.assign(p, await window.pywebview.api.preview_file(p.path)); } catch (e) { /* 走 binary 卡 */ }
  }
  const card = buildArtifactCard(p);
  anchor.__card = card;
  anchor.parentNode.insertBefore(card, anchor.nextSibling);
  scrollBottom();
}

// ── 2026-10-26 子代理卡片(参考 Claude Code 紧凑条形态,用户点名改版)──
// 三要素不变(任务可见/过程可见/答案直出),呈现压成紧凑条:
// head 单行(角色+Run · 右侧实时计数)→ 任务单行截断(hover 看全文)→
// 当前动作单行实时替换(不堆历史步骤——旧版逐行列表是"重"的主因)→
// 完成后 head 收成统计行,结论 markdown 直接上卡。
// 归组 key=via+run_id:orchestrate 的 planner/workerN/reviewer 各自成卡。
const subCards = new Map();
function subCardKey(p) { return `${p.via || "?"}#${p.run_id != null ? p.run_id : "?"}`; }
function subCardOf(p) {
  if (!p || !p.via) return null;
  return subCards.get(subCardKey(p)) || null;
}
function subViaName(via) {
  // 角色名中文化(worker2 → 执行代理 2;未知角色原样透出)
  if (via === "explore") return "探索 agent";
  if (via === "subagent") return "可写子代理";
  if (via === "planner") return "规划器";
  if (via === "reviewer") return "评审员";
  const m = /^worker(\d+)$/.exec(via || "");
  if (m) return `执行代理 ${m[1]}`;
  return via || "子代理";
}
function subCardOpen(p) {
  const card = document.createElement("div");
  card.className = "sub-card";
  const head = document.createElement("div");
  head.className = "sub-head";
  const title = document.createElement("span");
  title.className = "sub-title";
  const tag = p.write && p.write !== "none" ? ` · 权限 ${p.write}` : "";
  title.textContent = `🦦 ${subViaName(p.via)} · Run #${p.run_id != null ? p.run_id : "?"}${tag}`;
  const status = document.createElement("span");
  status.className = "sub-status run";
  status.textContent = "⟳ 运行中";
  head.append(title, status);
  // 任务行:单行截断(Claude 式紧凑),title 带全文供悬停查看;
  // textContent 直写不进 innerHTML,防注入
  const task = document.createElement("div");
  task.className = "sub-task";
  task.textContent = p.task || "";
  task.title = p.task || "";
  // 当前动作行:运行期单行实时替换(新动作覆盖旧动作,不堆列表)
  const now = document.createElement("div");
  now.className = "sub-now";
  now.textContent = "准备中…";
  card._steps = 0;
  card._status = status;
  card._now = now;
  card.append(head, task, now);
  mountAboveThinking(card);
  subCards.set(subCardKey(p), card);
  $("#statusbar").textContent = `🦦 ${subViaName(p.via)} 已派出,处理中…`;
  scrollBottom();
}
function subCardStep(card, p) {
  // 当前动作行实时替换 + head 右侧计数刷新—— Claude 式"一眼看到在干嘛"
  const args = JSON.stringify(p.arguments || {});
  card._now.textContent = `⚡ ${p.name} ${args.length > 90 ? args.slice(0, 90) + "…" : args}`;
  card._now.classList.remove("ok");  // 新动作覆盖时清掉上一动作的打勾态
  card._steps += 1;
  card._status.textContent = `⟳ 运行中 · ${card._steps} 工具`;
  scrollBottom();
}
function subCardStepDone(card, p) {
  // 动作完成:当前行前缀打勾(视觉确认,下一个动作到达时自然覆盖)
  if (card._now) card._now.classList.add("ok");
}
function subCardClose(p) {
  const card = subCardOf(p);
  if (!card) { meta("ok", `🦦 子代理完成:${subViaName(p.via)} · ${p.steps || "?"} 步`); return; }
  card._status.textContent = `✓ ${p.steps || "?"} 步 · ${p.tool_calls || 0} 工具 · ${p.duration || "?"}s`;
  card._status.classList.remove("run");
  card._status.classList.add("done");
  if (card._now) card._now.remove();  // 过程行收口:完成后只留结论,不再占一行
  // 答案区:结论直接渲染给用户(不折叠——用户要求"最后告诉我答案")
  const result = document.createElement("div");
  result.className = "sub-result-title";
  result.textContent = "结论";
  const body = document.createElement("div");
  body.className = "sub-result";
  renderMarkdown(body, p.result || "(无结论)");
  card.append(result, body);
  if (!p.ok) card.classList.add("failed");
  $("#statusbar").textContent = `🦦 ${subViaName(p.via)} 完成,结论已带回`;
  scrollBottom();
}

// ── 2026-09-29 压缩摘要卡(用户要求仿 codex「History from previous session」)──
// 压缩发生时把结构化摘要(当前目标/用户约束/关键决策/已完成/待办/重要事实)
// 做成可展开卡片:默认一行「上下文已压缩」,点击展开分组 bullet(真机反馈:
// 滚动摘要逐次合并、多卡内容重复,全展开会刷屏)。
// 事件缺 summary 字段(旧库回放/异常路径)时退回原一行提示。
const COMPACT_GROUPS = [
  ["user_constraints", "用户约束"], ["key_decisions", "关键决策"],
  ["completed_work", "已完成"], ["pending_work", "待办"], ["important_facts", "重要事实"],
];
function showCompactCard(p) {
  // 2026-11-03 run 级去重:收尾补发/回放与实时事件撞车时只留一张卡
  // (data-run-id 标记;旧事件无 run_id 不去重,行为同前)
  if (p.run_id && document.querySelector(`.compact-card[data-run-id="${p.run_id}"]`)) return;
  if (!p.summary || !p.summary.current_objective) {
    meta("system", `⇩ 上下文已压缩(第 ${p.compressions} 次,已覆盖 ${p.covered} 条)`);  // 旧形态兼容
    return;
  }
  const card = document.createElement("div");
  // 2026-11-03 用户要求:默认展开+左侧高亮条——收起成一行灰字时易被长回复
  // 刷屏错过(低预算实测四轮长文,用户报告"没看到压缩"),压缩必须一眼可见;
  // 点击 head 仍可收起/再展开(交互不变,只翻转默认态)
  card.className = "compact-card open";
  if (p.run_id) card.dataset.runId = String(p.run_id);  // 2026-11-03:run 级去重标记
  const head = document.createElement("div");
  head.className = "compact-head";
  const title = document.createElement("span");
  title.className = "compact-title";
  title.textContent = `⇩ 上下文已压缩(第 ${p.compressions} 次 · 已覆盖 ${p.covered} 条)`;
  const arrow = document.createElement("span");
  arrow.className = "compact-arrow";
  arrow.textContent = "▾";  // 默认展开,箭头随初始态向下
  head.append(title, arrow);
  // 2026-09-29 用户要求(真机反馈:滚动摘要逐次合并,多张卡内容几乎一样刷屏):
  // 点击展开/收起(与过程折叠块同款交互);2026-11-03 起默认态改为展开(见上)
  head.onclick = () => {
    card.classList.toggle("open");
    arrow.textContent = card.classList.contains("open") ? "▾" : "▸";
  };
  const body = document.createElement("div");
  body.className = "compact-body";
  const goal = document.createElement("div");
  goal.className = "compact-goal";
  goal.textContent = `🎯 当前目标:${p.summary.current_objective}`;
  body.appendChild(goal);
  for (const [key, label] of COMPACT_GROUPS) {
    const items = p.summary[key] || [];
    if (!items.length) continue;
    const g = document.createElement("div");
    g.className = "compact-group";
    g.textContent = label;
    body.appendChild(g);
    for (const it of items) {
      const row = document.createElement("div");
      row.className = "compact-item";
      const dot = document.createElement("span");
      dot.className = "compact-dot";
      const txt = document.createElement("span");
      txt.textContent = it;  // textContent 直写:摘要文本不进 innerHTML,天然防注入
      row.append(dot, txt);
      body.appendChild(row);
    }
  }
  card.append(head, body);
  mountAboveThinking(card);  // #43:统一挂载(含悬空守卫)
}


// 2026-09-28 过程折叠块(用户定版:黄色工具行默认折叠,黑色正文保留):
// tool(⚡ 黄)与 system(─ 灰)两类过程行聚合进块,标题可点开合;
// ok/err 等警示行与 assistant 正文不受影响。正文渲染时 procLog 置空断块。
let procLog = null;
function procLogEnsure() {
  // 2026-09-29 根因修复(真机"每行折叠成一条横线"):守卫原写 procLog._parent——
  // 那是 node 测试桩的私有属性,真实 WKWebView 节点上恒 undefined → 守卫恒失效 →
  // 每条过程行都新建一个折叠块(#44 同族:桩与真实 DOM 行为差异,测试全绿测不出)。
  // 改用标准 parentNode;配合移除各处"断块"逻辑,整个会话只有一条过程线(用户终版要求)
  if (procLog && procLog.parentNode) return procLog;
  const box = document.createElement("div");
  box.className = "proc-log";
  const head = document.createElement("div");
  head.className = "proc-log-head";
  const body = document.createElement("div");
  body.className = "proc-log-body";
  box.append(head, body);
  box._steps = 0;
  box._last = "";
  box._head = head;
  head.onclick = () => {
    box.classList.toggle("open");
    procLogHeadText(box);
  };
  mountAboveThinking(box);  // #43:统一挂载(含悬空守卫)
  procLog = box;
  procLogHeadText(box);
  return box;
}
function procLogHeadText(box) {
  const arrow = box.classList.contains("open") ? "▾" : "▸";
  const last = box._last ? ` · 最近 ${box._last}` : "";
  box._head.textContent = `⚡ 执行过程 ${box._steps} 步${last} ${arrow}`;
}
function meta(kind, text) {
  if (kind === "tool" || kind === "system") {  // 过程行进折叠块(默认收起)
    const box = procLogEnsure();
    const div = document.createElement("div");
    div.className = `meta ${kind}`;
    div.textContent = text;
    box.querySelector(".proc-log-body").appendChild(div);
    if (kind === "tool") {
      box._steps += 1;
      box._last = String(text).replace(/^⚡\s*/, "").split(" ")[0] || box._last;
    }
    procLogHeadText(box);
    return;
  }
  const div = document.createElement("div");
  div.className = `meta ${kind}`;
  div.textContent = text;
  mountAboveThinking(div);  // #43:统一挂载(含悬空守卫)
}

function scrollBottom() { thread.scrollTop = thread.scrollHeight; }

function setBusy(b) {
  busy = b;
  sendBtn.innerHTML = b ? ICON_STOP : ICON_SEND;
  sendBtn.title = b ? "停止" : "发送";
  input.disabled = b;
  // 修复(2026-09-23 用户报告"没有思考倒计时"):计时的生命周期绑定 busy 本身——
  // setBusy(true) 即启动秒表(此前依赖 submit/showThinking 的调用链,流式开始后
  // 思考条被移除、状态栏无人续写,看起来像"没有倒计时");setBusy(false) 停表并复位
  if (b) {
    if (!taskStartTime) taskStartTime = Date.now();
    if (!thinkingTimer) thinkingTimer = setInterval(refreshThinking, 1000);
    refreshThinking();
  } else {
    if (thinkingTimer) { clearInterval(thinkingTimer); thinkingTimer = null; }
    taskStartTime = 0;
    $("#statusbar").textContent = "就绪";
    input.focus();
  }
  railDot("chat", b);  // 2026-09-24 rail 徽标:运行中 chat 键亮点(切到别页也可见)
}

// ── rail 徽标(2026-09-24 新增):各 rail 键的小圆点提醒,纯前端 ──
// 点亮:任务运行中→chat;run 结束→runs(有新历史);ARTIFACT 事件→artifacts(有新交付物)。
// 熄灭:切到对应页(拉数据)即清除。实现为按键内增删 .nav-dot span(见 css)。
function railDot(page, on) {
  const btn = document.querySelector(`.rail-item[data-page="${page}"]`);
  if (!btn) return;
  let dot = btn.querySelector(".nav-dot");
  if (on && !dot) {
    dot = document.createElement("span");
    dot.className = "nav-dot";
    btn.appendChild(dot);
  } else if (!on && dot) {
    dot.remove();
  }
}

// ── 交互 ─────────────────────────────────────────────────────────
const ICON_SEND = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.536 21.686a.5.5 0 0 0 .937-.024l6.5-19a.496.496 0 0 0-.635-.635l-19 6.5a.5.5 0 0 0-.024.937l7.93 3.18a2 2 0 0 1 1.112 1.11z"/><path d="m21.854 2.147-10.94 10.939"/></svg>';
const ICON_STOP = '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" stroke="none"><rect width="14" height="14" x="5" y="5" rx="2.5"/></svg>';
// 2026-11-13 中断重发(lucide rotate-ccw,ISC,与现有图标同源):中断态发送键变重发键
const ICON_RETRY = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>';

// 2026-11-13 中断重发:retryText 非空 = 当前会话有未完成的提问(run 失败/被停,
// 或进入历史会话时末尾是未回答的 user 消息)。此时空闲态发送键变「重新发送」;
// 输入框有新内容则优先按新内容发(用户改问),为空则回填原文。纯前端状态机,后端不动。
let retryText = null;
let lastUserText = "";  // 本会话最近一次提交的问题(onHistory 回放时同步)
function setRetryUI() {
  sendBtn.classList.toggle("retry", !!retryText);
  if (!busy) {  // busy 态图标由 setBusy 管,这里只管空闲态外观
    sendBtn.innerHTML = retryText ? ICON_RETRY : ICON_SEND;
    sendBtn.title = retryText ? "重新发送" : "发送";
  }
}
sendBtn.addEventListener("click", () => {
  if (busy) { window.pywebview.api.stop_task(); }
  else {
    // 2026-11-13 中断重发:输入框为空且有待重发原文 → 回填后走常规 submit
    if (retryText && !input.value.trim()) input.value = retryText;
    submit();
  }
});

// 2026-09-23 用户要求改版:「普通/计划」分段控件——点已在激活态的段无操作,
// 点另一段才通知 Python 翻转(单一事实源仍在 Python,onMode 回推渲染;运行中切换不影响当前 run)
document.querySelectorAll(".seg-btn").forEach((b) => {
  b.addEventListener("click", () => {
    if (!b.classList.contains("active")) window.pywebview.api.toggle_mode();
  });
});

async function submit() {
  const text = input.value.trim();
  if (!text || busy) return;
  lastUserText = text;  // 2026-11-13 中断重发:记住本轮问题,失败/停止时作为重发原文
  retryText = null;  // 2026-11-13 中断重发:新提交即清旧中断态
  setRetryUI();
  input.value = "";
  input.style.height = "auto";
  addUser(text);
  // 2026-09-23 E2E 暴露:气泡出现后任务未达 Python——async 异常 window.onerror 抓不到,
  // 此处显式 try/catch 记录到 __errLog(异步拒绝另由 unhandledrejection 捕获)
  try {
    taskStartTime = 0;  // 交给 setBusy(true) 统一起表(2026-09-23:计时生命周期归 busy)
    setBusy(true);
    showThinking();  // 聊天流内的思考条(状态栏⏱由 setBusy 驱动,双保险)
    await window.pywebview.api.submit(text);
  } catch (err) {
    (window.__errLog = window.__errLog || []).push("submit: " + String(err && err.stack || err));
    setBusy(false);
    hideThinking();
    retryText = lastUserText || null;  // 2026-11-13 中断重发:任务未达后端也算中断,给重发
    setRetryUI();
  }
}

input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 160) + "px";
});

// 页面切换
document.querySelectorAll(".rail-item").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".rail-item").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    document.querySelectorAll(".page").forEach((p) => p.classList.remove("active"));
    $(`#page-${btn.dataset.page}`).classList.add("active");
    if (btn.dataset.page === "runs") loadRuns();
    if (btn.dataset.page === "memory") loadMemory();  // 2026-09-24 长期记忆页:切页即拉快照
    if (btn.dataset.page === "artifacts") loadArtifacts();  // 2026-09-24 交付物页:切页即拉索引
    if (btn.dataset.page === "skills") loadSkills();  // 2026-10-26 技能页:切页即拉快照
    if (btn.dataset.page === "settings") loadSettings();
  });
});

// 会话列表(2026-09-23 历史排版要求:两行卡片+搜索过滤;
// 副行 sub 由 Python 侧 _conv_payload 生成「9月23日 19:35 · 3 轮对话」)
let lastConvs = [];
function renderConvs(convs) {
  lastConvs = convs || [];
  const list = $("#convList");
  list.innerHTML = "";
  const q = ($("#convSearch") ? $("#convSearch").value : "").trim().toLowerCase();
  let shown = 0;
  for (const c of lastConvs) {
    if (q && !(c.title || "").toLowerCase().includes(q)) continue;  // 标题不匹配即滤掉
    shown++;
    const div = document.createElement("div");
    div.className = "conv-item" + (c.active ? " active" : "");
    const t = document.createElement("div");
    t.className = "conv-title";
    t.textContent = (c.pinned ? "📌 " : "") + (c.title || `会话 #${c.id}`);  // 2026-09-28 置顶标记
    const sub = document.createElement("div");
    sub.className = "conv-sub";
    sub.textContent = c.sub || "";
    // 2026-09-28 会话操作入口:右侧 ⋯(悬停显示),菜单先只有"删除会话"
    // (2026-09-28 二次改版:✕ 直删 → ⋯ 菜单收编,后续功能都进这个菜单)
    const menuBtn = document.createElement("div");
    menuBtn.className = "conv-menu-btn";
    menuBtn.textContent = "⋯";
    menuBtn.title = "会话操作";
    menuBtn.onclick = (e) => e.stopPropagation();  // 点击 ⋯ 本身不切会话;菜单由 CSS 悬停呈现
    const menu = document.createElement("div");
    menu.className = "conv-menu";
    // 2026-09-28 菜单扩容:置顶(切换)/重命名(内联编辑)/删除
    const pinItem = document.createElement("div");
    pinItem.className = "conv-menu-item";
    pinItem.textContent = c.pinned ? "取消置顶" : "置顶";
    pinItem.onclick = async (e) => {
      e.stopPropagation();
      await window.pywebview.api.pin_conversation(c.id, !c.pinned);  // 排序由服务端回推
    };
    const renameItem = document.createElement("div");
    renameItem.className = "conv-menu-item";
    renameItem.textContent = "重命名";
    renameItem.onclick = (e) => { e.stopPropagation(); beginRename(div, t, c); };
    const delItem = document.createElement("div");
    delItem.className = "conv-menu-item danger";
    delItem.textContent = "删除会话";
    delItem.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`删除会话「${c.title || "会话 #" + c.id}」?此操作不可恢复。`)) return;
      await window.pywebview.api.delete_conversation(c.id);
    };
    menu.append(pinItem, renameItem, delItem);
    div.append(t, sub, menuBtn, menu);
    div.onclick = () => window.pywebview.api.switch_conversation(c.id);
    list.appendChild(div);
  }
  if (!shown) {
    const empty = document.createElement("div");
    empty.className = "conv-empty";
    empty.textContent = q ? "无匹配会话" : "暂无会话";
    list.appendChild(empty);
  }
}
// 2026-09-28 内联重命名(会话⋯菜单):标题换成输入框,回车/失焦提交、Esc 取消
function beginRename(div, titleEl, c) {
  if (div.querySelector(".conv-rename")) return;
  const input = document.createElement("input");
  input.className = "conv-rename";
  input.value = c.title || "";
  titleEl.replaceWith(input);
  input.focus && input.focus();
  input.select && input.select();
  let done = false;
  const commit = async () => {
    if (done) return;
    done = true;
    const v = (input.value || "").trim();
    if (v && v !== c.title) await window.pywebview.api.rename_conversation(c.id, v);
    else renderConvs(lastConvs);  // 未变化/空:还原(列表回推由 rename 成功路径负责)
  };
  input.onblur = commit;
  input.onkeydown = (ev) => {
    if (ev && ev.key === "Enter") commit();
    else if (ev && ev.key === "Escape") { done = true; renderConvs(lastConvs); }
  };
}

// 搜索框:输入即从缓存重渲染(不跨桥,纯前端过滤)
$("#convSearch").addEventListener("input", () => renderConvs(lastConvs));

$("#newConv").addEventListener("click", async () => {
  await window.pywebview.api.new_conversation();
  retryText = null; lastUserText = ""; setRetryUI();  // 2026-11-13 中断重发:新会话清中断态
  thread.innerHTML = "";
  currentAssistant = null;
  procLog = null;  // 2026-10-25 同 onHistory:清屏同步断过程线与子代理卡片
  subCards.clear();
  barClear();  // 2026-09-29 产物胶囊:新会话不残留旧会话文件
  hideThinkingKeepTimer();  // 修复(2026-09-23 #43):同 onHistory,清屏必须复位 thinkingEl
  $("#statusbar").textContent = "新会话(发送第一条消息时创建)";
});

// 运行历史(2026-09-24 用户要求:整屏行分布的历史记录块,不再左右分栏;
// 块内=完成标志/会话id/内容摘要/模式/最后会话时间,中断如实标注——字段由 gui.py _runs_rows 生成)
async function loadRuns() {
  railDot("runs", false);  // 2026-09-24 rail 徽标:进页查看即熄灭
  const runs = await window.pywebview.api.get_runs();
  const list = $("#runsList");
  list.innerHTML = "";
  for (const r of runs) {
    const item = document.createElement("div");
    item.className = "run-item";
    // 2026-09-24 用户反馈第四轮:已完成放最左,会话id缩小垫在其下方(左侧两行小栏);
    // 行与行之间加灰色横线(见 css border-bottom)
    const left = document.createElement("div");
    left.className = "run-left";
    const flag = document.createElement("div");
    flag.className = "run-flag " + (r.done ? "ok" : "no");
    flag.textContent = r.done ? "已完成" : "未完成";
    const ids = document.createElement("div");
    ids.className = "run-ids";
    // 2026-09-24 R8(用户要求):一整个 chat 一条历史记录——行=会话,副列带运行次数;
    // 无会话归属的旧 run 保留单条兜底
    ids.textContent = r.conv
      ? `会话 #${r.conv}` + (r.count > 1 ? ` · ${r.count} 次运行` : "")
      : `Run #${r.id}`;
    left.append(flag, ids);
    const title = document.createElement("div");
    title.className = "run-title";
    title.textContent = r.summary || `Run #${r.id}`;
    const mode = document.createElement("div");
    mode.className = "run-mode";
    mode.textContent = r.mode;
    // 2026-09-24 用户反馈第五轮:普通/计划字样居中(绝对定位到行正中,见 css);
    // 时间下方加「会话详情」按钮 → 跳到对话页打开该会话
    const tm = document.createElement("div");
    tm.className = "run-time";
    tm.textContent = r.time;
    const right = document.createElement("div");
    right.className = "run-right";
    right.appendChild(tm);
    if (r.conv) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "run-detail-btn";
      btn.textContent = "会话详情";
      btn.onclick = async (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();  // 不触发所在行的 Trace 展开
        await window.pywebview.api.switch_conversation(r.conv);
        // 切到对话页(直接改类,不依赖合成 .click()——WKWebView 里合成点击会悬死)
        document.querySelectorAll(".rail-item").forEach((b) =>
          b.classList.toggle("active", b.dataset.page === "chat"));
        document.querySelectorAll(".page").forEach((p) =>
          p.classList.toggle("active", p.id === "page-chat"));
      };
      right.appendChild(btn);
    }
    item.append(left, title, mode, right);
    // 状态胶囊只在非正常完成时出现(正常完成已由左侧「已完成」表达;
    // 中断/失败/进行中仍如实标注在右侧)
    if (r.label && r.label !== "完成") {
      const pill = document.createElement("div");
      pill.className = "run-pill " + r.kind;
      pill.textContent = r.label;
      item.appendChild(pill);
    }
    // 2026-09-24 R8(用户要求:一整个 chat 一条历史记录):行=会话,点击整行直接
    // 跳到对话页打开;无会话归属的旧 run 保留原「行内展开 Trace」兜底
    if (r.conv) {
      item.onclick = async () => {
        await window.pywebview.api.switch_conversation(r.conv);
        document.querySelectorAll(".rail-item").forEach((b) =>
          b.classList.toggle("active", b.dataset.page === "chat"));
        document.querySelectorAll(".page").forEach((p) =>
          p.classList.toggle("active", p.id === "page-chat"));
      };
    } else {
      item.onclick = async () => {
        if (item.__detail) { item.__detail.remove(); item.__detail = null; return; }
        const det = document.createElement("pre");
        det.className = "run-detail";
        det.textContent = "加载 Trace…";
        item.appendChild(det);
        item.__detail = det;
        det.textContent = await window.pywebview.api.get_run_detail(r.id);
      };
    }
    list.appendChild(item);
  }
  if (!runs.length) {
    const empty = document.createElement("div");
    empty.className = "conv-empty";
    empty.textContent = "暂无运行记录";
    list.appendChild(empty);
  }
}
$("#reloadRuns").addEventListener("click", loadRuns);

// ── 最近工作区(2026-09-24 新增,用户要求:GUI 跨工作区查看历史)──────────────
// 两个下拉同一数据源:
// - 历史页 #wsSelect:切换"查看根"(只换历史/记忆/交付物三页数据源,只读);
// - 会话页 #wsSelectChat(2026-09-24 用户要求"像历史记录一样"):真切换工作区,
//   切过去后新会话/发消息/写文件都属那个区(单一事实源在 Python,前端只渲染)。
let lastWorkspaces = null;
function _wsOptions(sel, selectedKey, withPicker) {
  // 填充一个工作区下拉:selectedKey(w.viewing/w.current)为真值的项选中;
  // withPicker(会话页):末尾固定「打开其他工作区…」入口(2026-09-24 用户要求新建工作区)
  sel.innerHTML = "";
  for (const w of lastWorkspaces || []) {
    const opt = document.createElement("option");
    opt.value = w.path;
    opt.textContent = w.name + (w.current ? "(本工作区)" : "");
    opt.selected = !!w[selectedKey];
    sel.appendChild(opt);
  }
  if (withPicker) {
    const opt = document.createElement("option");
    opt.value = "__pick__";
    opt.textContent = "＋ 打开其他工作区…";
    sel.appendChild(opt);
  }
}
async function loadWorkspaces() {
  if (!window.pywebview || !window.pywebview.api.get_workspaces) return;
  lastWorkspaces = await window.pywebview.api.get_workspaces();
  _wsOptions($("#wsSelect"), "viewing");        // 历史页:查看根
  _wsOptions($("#wsSelectChat"), "current", true);  // 会话页:当前工作区+打开其他入口
  // 查看≠当前工作区时,记忆/交付物页头部亮出查看来源(是本工作区则不占位)
  const viewing = (lastWorkspaces || []).find((w) => w.viewing);
  const tag = viewing && !viewing.current ? `查看:${viewing.name}` : "";
  $("#wsTagMemory").textContent = tag;
  $("#wsTagArt").textContent = tag;
  $("#wsTagSkills").textContent = tag;  // 2026-10-26 技能页同款工作区标签
}
// 具名导出供 node 冒烟测试直调(与 loadRuns 同法,addEventListener 桩无法合成 change 事件)
async function onWorkspaceChange() {
  const r = await window.pywebview.api.set_view_workspace($("#wsSelect").value);
  if (!r || !r.ok) {
    $("#statusbar").textContent = "切换失败:该目录没有 .otter 库";
    loadWorkspaces();  // 拒绝后恢复下拉原选中态
    return;
  }
  // 切换成功:三页数据联动刷新(缓存与 DOM 一起换),下拉/标签随之更新
  loadWorkspaces();
  loadRuns();
  loadMemory();
  loadArtifacts();
  $("#statusbar").textContent = "已切换查看工作区(对话与新任务仍属启动目录)";
}
$("#wsSelect").addEventListener("change", onWorkspaceChange);

// ── 会话页工作区切换(2026-09-24 用户要求:会话列表正上方下拉,真切换)──
// 切过去=在那个区干活:后端 chdir+Store 重开+会话状态清空,推 onBackendReady
// 带新区会话列表;此处再联动刷新三个只读页。
async function onChatWorkspaceChange() {
  const v = $("#wsSelectChat").value;
  // 2026-09-24 新建/打开工作区:固定项走系统目录选择框(FOLDER_DIALOG 可新建文件夹)
  const r = v === "__pick__"
    ? await window.pywebview.api.pick_workspace()
    : await window.pywebview.api.switch_workspace(v);
  if (!r || !r.ok) {
    // 已取消/拒绝:恢复下拉选中态(取消不是错误,状态栏不吓人)
    const msg = r && r.reason === "已取消" ? "已取消选择" : "切换失败:" + ((r && r.reason) || "未知");
    $("#statusbar").textContent = msg;
    loadWorkspaces();
    return;
  }
  loadWorkspaces();
  loadRuns();
  loadMemory();
  loadArtifacts();
  $("#statusbar").textContent = "已切换工作区,会话与文件操作现属:" + r.path;
}
$("#wsSelectChat").addEventListener("change", onChatWorkspaceChange);

// ── 长期记忆页(2026-09-24 新增):查看+搜索,只读;编辑能力留待后续轮次 ──
// 数据快照经 gui.py _memory_payload 纯读生成(Core=JSON 条目,Ordinary=front matter 解析);
// 搜索为纯前端过滤(从缓存重渲染,不跨桥),与历史页 convSearch 同一模式
let lastMemory = null;
function _memEmpty(list, text) {
  const empty = document.createElement("div");
  empty.className = "conv-empty";
  empty.textContent = text;
  list.appendChild(empty);
}
function renderMemory(mem, q = "") {
  const ql = (q || "").toLowerCase();
  const match = (...fields) =>
    !ql || fields.some((f) => (f || "").toLowerCase().includes(ql));
  // Core 区:key: value 主行 + 依据/日期副行,点击展开出处原话
  const coreList = $("#coreList");
  coreList.innerHTML = "";
  let shownCore = 0;
  for (const c of mem.core || []) {
    if (!match(c.key, c.value, c.reason)) continue;
    shownCore++;
    const item = document.createElement("div");
    item.className = "mem-item";
    const title = document.createElement("div");
    title.className = "mem-title";
    title.textContent = `${c.key}:${c.value}`;
    const meta = document.createElement("div");
    meta.className = "mem-meta";
    meta.textContent = `依据:${c.reason || "—"} · ${c.updated_at || ""}`;
    const body = document.createElement("div");
    body.className = "mem-body";
    body.textContent = c.source_quote || "(无出处原话)";
    item.append(title, meta, body);
    item.onclick = () => item.classList.toggle("open");
    coreList.appendChild(item);
  }
  if (!shownCore) _memEmpty(coreList, "无 Core 记忆");
  // 普通记忆区:M### 标题 + 摘要 + rev/访问/时间副行,点击展开正文
  const list = $("#memList");
  list.innerHTML = "";
  let shown = 0;
  for (const e of mem.entries || []) {
    if (!match(e.mid, e.title, e.summary, e.content)) continue;
    shown++;
    const item = document.createElement("div");
    item.className = "mem-item";
    const title = document.createElement("div");
    title.className = "mem-title";
    const id = document.createElement("span");
    id.className = "mem-id";
    id.textContent = e.mid;
    title.append(id, document.createTextNode(e.title || ""));
    const sub = document.createElement("div");
    sub.className = "mem-sub";
    sub.textContent = e.summary || "";
    const meta = document.createElement("div");
    meta.className = "mem-meta";
    meta.textContent = `rev ${e.revision} · 访问 ${e.access_count} · ${e.mtime || ""}`;
    const body = document.createElement("div");
    body.className = "mem-body";
    body.textContent = e.content || "";
    item.append(title, sub, meta, body);
    item.onclick = () => item.classList.toggle("open");
    list.appendChild(item);
  }
  if (!shown) _memEmpty(list, "无普通记忆");
}
async function loadMemory() {
  lastMemory = await window.pywebview.api.get_memory();
  renderMemory(lastMemory, $("#memSearch").value || "");
}
$("#memSearch").addEventListener("input", () =>
  renderMemory(lastMemory || { core: [], entries: [] }, $("#memSearch").value));
$("#reloadMemory").addEventListener("click", loadMemory);

// ── 交付物页(2026-09-24 新增):artifact_publish 发布历史,最新在前 ──
// 预览/打开全复用产物卡链路(buildArtifactCard 内含三通道按钮,preview_file 按需补拉)
let lastArtifacts = null;
function renderArtifacts(arts, q = "") {
  const ql = (q || "").toLowerCase();
  const list = $("#artList");
  list.innerHTML = "";
  let shown = 0;
  for (const a of arts || []) {
    if (ql && ![a.name, a.note, a.id].some((f) => (f || "").toLowerCase().includes(ql))) continue;
    shown++;
    const item = document.createElement("div");
    item.className = "mem-item";  // 复用记忆页条目排版(同族观感)
    const title = document.createElement("div");
    title.className = "mem-title";
    title.textContent = a.name || a.id;
    const sub = document.createElement("div");
    sub.className = "mem-sub";
    sub.textContent = a.note || "";
    const meta = document.createElement("div");
    meta.className = "mem-meta";
    meta.textContent = `${fmtSize(a.size)} · ${a.created || ""}`
      + (a.run_id ? ` · Run #${a.run_id}` : "")
      + (a.sha256 ? ` · sha ${a.sha256}` : "");
    item.append(title, sub, meta);
    item.onclick = async () => {
      if (item.__card) { item.__card.remove(); item.__card = null; return; }
      // 与 R5 链接行同法:payload 无预览字段,点击时按需补拉(失败走 binary 卡兜底)
      const p = { name: a.name, path: a.path, size: a.size, note: a.note };
      if (window.pywebview) {
        try { Object.assign(p, await window.pywebview.api.preview_file(a.path)); } catch (e) { /* binary 卡 */ }
      }
      const card = buildArtifactCard(p);
      card.onclick = (ev) => { if (ev && ev.stopPropagation) ev.stopPropagation(); };  // 卡内按钮不触发行的收起
      item.__card = card;
      item.appendChild(card);
    };
    list.appendChild(item);
  }
  if (!shown) _memEmpty(list, "暂无交付物");
}
async function loadArtifacts() {
  railDot("artifacts", false);  // 2026-09-24 rail 徽标:进页查看即熄灭
  lastArtifacts = await window.pywebview.api.get_artifacts();
  renderArtifacts(lastArtifacts, $("#artSearch").value || "");
}
$("#artSearch").addEventListener("input", () => renderArtifacts(lastArtifacts || [], $("#artSearch").value));
$("#reloadArtifacts").addEventListener("click", loadArtifacts);

// ── 2026-11-03 挖掘提示卡 + 候选就地审阅(用户需求:otter 在回复后自动说
// "监测到已经重复多次该任务,是否形成 skill?",当场点按钮决定,不再绕 CLI)──
// 调后端 review_skill_candidate(与 CLI /skill accept|reject 同一 Human Gate,
// 前端只做入口);按钮点击后就地变结果态并刷新技能页。
async function reviewSkillCand(candId, accept, setStatus) {
  let msg;
  try {
    msg = await window.pywebview.api.review_skill_candidate(candId, !!accept);
  } catch (e) {
    msg = "调用失败:" + String(e);
  }
  setStatus(msg);
  try { await loadSkills(); } catch (e) { /* 技能页未初始化等不致命 */ }
}
function skillDistillCard(p) {
  const cands = p.candidates || [];
  // 旧形态兼容:只有 note 无结构化候选 → 退回一行提示(不炸)
  if (!cands.length) { meta("ok", p.note || "Skill Learning:有新候选(技能页查看)"); return; }
  for (const c of cands) {
    const card = document.createElement("div");
    card.className = "compact-card open";  // 复用压缩卡观感,默认展开(审阅件不折叠)
    const title = document.createElement("div");
    title.className = "compact-title";
    title.textContent = `♻ 监测到重复任务模式(${c.source_count || "?"} 个同类任务)`;
    const body = document.createElement("div");
    body.className = "compact-body";
    const name = document.createElement("div");
    name.className = "compact-goal";
    name.textContent = `候选技能:${c.name || "?"}`;
    const desc = document.createElement("div");
    desc.className = "compact-item";
    desc.textContent = c.description || "";
    body.append(name, desc);
    const actions = document.createElement("div");
    actions.style.cssText = "margin-top:10px;display:flex;gap:8px;align-items:center;";
    const status = document.createElement("span");
    status.style.cssText = "font-size:11.5px;color:var(--muted);";
    const setStatus = (t) => { status.textContent = t; };
    const mkBtn = (label, accept) => {
      const b = document.createElement("button");
      b.className = "art-btn";
      b.textContent = label;
      b.onclick = async () => {
        b.disabled = true;
        setStatus("处理中…");
        await reviewSkillCand(c.id, accept, setStatus);
        actions.querySelectorAll("button").forEach((x) => (x.disabled = true));
      };
      return b;
    };
    actions.append(mkBtn("✓ 形成 skill", true), mkBtn("✗ 跳过", false), status);
    body.appendChild(actions);
    card.append(title, body);
    mountAboveThinking(card);
  }
  railDot("skills", true);  // rail 技能键亮标:有待审候选(同产物键口径)
}

// 2026-11-03 预算熔断自动归档卡:标题+token/路径 meta+README 现场摘要(只读展示,
// 无动作按钮——复核走 .otter/incidents/run-N/ 原始档案);亮 runs 键提示可去历史页
function budgetArchivedCard(p) {
  const card = document.createElement("div");
  card.className = "compact-card open";  // 复用压缩卡观感,默认展开(现场件不折叠)
  const title = document.createElement("div");
  title.className = "compact-title";
  title.textContent = `⚠ 预算熔断 · Run #${p.run_id ?? "?"}(现场已自动归档)`;
  const body = document.createElement("div");
  body.className = "compact-body";
  const metaLine = document.createElement("div");
  metaLine.className = "compact-item";
  metaLine.textContent = `token ${p.usage_in ?? "?"}in / ${p.usage_out ?? "?"}out · 归档:${p.path || "?"}`;
  body.appendChild(metaLine);
  if (p.readme) {  // 后端截断过的 README 摘要;缺字段(旧形态)只显示 meta 行不炸
    const pre = document.createElement("pre");
    pre.style.cssText = "max-height:240px;overflow:auto;font-size:11px;white-space:pre-wrap;";
    pre.textContent = p.readme;
    body.appendChild(pre);
  }
  card.append(title, body);
  mountAboveThinking(card);
  railDot("runs", true);  // rail 历史键亮标:熔断 Run 可回查
}

// ── 技能页(2026-10-26 新增):.otter/skills 快照,转正/候选两区 ──
// 条目复用记忆页 mem-item 观感:标题+描述副行+来源/时间 meta,点击展开正文;
// 候选只读(审批动作不进只读页,确认转正走 CLI /skill accept)
let lastSkills = null;
function renderSkills(sk, q = "") {
  const ql = (q || "").toLowerCase();
  // 2026-10-26 真机反馈修正:过滤只匹配可见行(名称+描述)——此前正文也参与,
  // 搜"front"时 release-flow 因正文里引用了 otter-frontend-change 而误显示
  // (命中了看不见的字段)。所见即所搜,正文不进过滤面。
  const match = (...fields) =>
    !ql || fields.some((f) => (f || "").toLowerCase().includes(ql));
  const list = $("#skillList");
  list.innerHTML = "";
  let shown = 0;
  for (const s of (sk && sk.confirmed) || []) {
    if (!match(s.name, s.description)) continue;
    shown++;
    const item = document.createElement("div");
    item.className = "mem-item";
    const title = document.createElement("div");
    title.className = "mem-title";
    title.textContent = s.name;
    const sub = document.createElement("div");
    sub.className = "mem-sub";
    sub.textContent = s.description || "";
    const meta = document.createElement("div");
    meta.className = "mem-meta";
    meta.textContent = `${s.created_from || "人工提炼"} · ${s.created || ""}`;
    const body = document.createElement("div");
    body.className = "mem-body";
    renderMarkdown(body, s.body || "");  // SKILL.md 正文是 markdown,渲染后展示
    item.append(title, sub, meta, body);
    item.onclick = () => item.classList.toggle("open");
    list.appendChild(item);
  }
  if (!shown) _memEmpty(list, "暂无已转正技能");
  const clist = $("#skillCandList");
  clist.innerHTML = "";
  let shownC = 0;
  for (const c of (sk && sk.candidates) || []) {
    if (!match(c.name, c.description)) continue;  // 同上:正文(procedure)不进过滤面
    shownC++;
    const item = document.createElement("div");
    item.className = "mem-item skill-cand";  // skill-cand 标候选描边(与转正区分)
    const title = document.createElement("div");
    title.className = "mem-title";
    title.textContent = c.name;
    const sub = document.createElement("div");
    sub.className = "mem-sub";
    sub.textContent = c.description || "";
    const meta = document.createElement("div");
    meta.className = "mem-meta";
    // 2026-11-03 对齐簇挖掘候选真实字段(action/status;旧 run_id 已不存在)
    meta.textContent = `候选 · ${c.action || "?"} · ${c.status || "?"} · ${c.created || ""}`;
    // 2026-11-03 就地审阅按钮(与挖掘提示卡同入口),替代"确认转正走 CLI"
    if (c.status === "pending" && c.id) {
      const stat = document.createElement("span");
      stat.style.cssText = "margin-left:8px;";
      const mk = (label, accept) => {
        const b = document.createElement("button");
        b.className = "art-btn";
        b.style.cssText = "padding:2px 8px;font-size:11px;margin-left:6px;";
        b.textContent = label;
        // stopPropagation:防按钮点击冒泡触发条目折叠(toggle open)
        b.onclick = async (e) => {
          e.stopPropagation();
          b.disabled = true;
          stat.textContent = "处理中…";
          await reviewSkillCand(c.id, accept, (t) => { stat.textContent = t || ""; });
        };
        return b;
      };
      meta.append(mk("✓ 转正", true), mk("✗ 跳过", false), stat);
    }
    const body = document.createElement("div");
    body.className = "mem-body";
    body.textContent = c.procedure || "";
    item.append(title, sub, meta, body);
    item.onclick = () => item.classList.toggle("open");
    clist.appendChild(item);
  }
  if (!shownC) _memEmpty(clist, "暂无候选");
}
async function loadSkills() {
  lastSkills = await window.pywebview.api.get_skills();
  renderSkills(lastSkills, $("#skillSearch").value || "");
}
$("#skillSearch").addEventListener("input", () =>
  renderSkills(lastSkills || { confirmed: [], candidates: [] }, $("#skillSearch").value));
$("#reloadSkills").addEventListener("click", loadSkills);

async function loadSettings() {
  $("#settingsBox").textContent = await window.pywebview.api.get_settings();
  // 2026-12-22 新增:同步设置页外部评测写入桌面版开关状态
  const toggle = $("#evalRecordToggle");
  if (toggle && window.pywebview && window.pywebview.api.get_eval_prefs) {
    try {
      const prefs = await window.pywebview.api.get_eval_prefs();
      toggle.checked = !!(prefs && prefs.record_eval_to_gui);
    } catch (e) { /* 兼容旧后端桩 */ }
  }
}
// 2026-12-22 新增:点击设置页开关时实时持久化到 ~/.otter/eval_prefs.json 并刷新设置文本
const _evalToggleEl = $("#evalRecordToggle");
if (_evalToggleEl) {
  _evalToggleEl.addEventListener("change", async () => {
    if (!window.pywebview || !window.pywebview.api.set_eval_record_gui) return;
    const on = !!_evalToggleEl.checked;
    await window.pywebview.api.set_eval_record_gui(on);
    $("#settingsBox").textContent = await window.pywebview.api.get_settings();
    $("#statusbar").textContent = on
      ? "已开启：外部评测调用 otter 时将自动写入对应项目桌面版历史（仍关闭记忆）"
      : "已关闭：外部评测调用 otter 将在临时目录纯隔离运行";
  });
}

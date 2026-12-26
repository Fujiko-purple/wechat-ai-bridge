/* ==========================================================================
   core/60-heartbeat.js —— 心跳 beat()（页面存活 → 后端看门狗）
   来源：原 admin/web/app.js 第 6639-6650 行（共 12 行），按原文件顺序原样切出，逻辑零改动。
   加载顺序见 admin/web/index.html；经典 script（非 ES module / 无构建）。
   ⚠️ 文件头这条 'use strict' 是拆分为多文件后补的：原单文件的 directive 只作用于单个 script，
      拆开后每个文件各声明一次，才能保持与原来一致的严格模式（行为不变）。
   ========================================================================== */
'use strict';

/* ------------------------------------------------------------------ 心跳 */
function beat() {
  /* 2026-12-06：改走 api()（原来裸 fetch + r.json()，后端返回非 JSON 时会抛在 catch 里，
     看不见也就不管了 —— 审计 D-12；现在至少有超时与统一错误语义）。
     ⚠️ 心跳只负责「告诉后端页面还在」+ 顺手更新提示条：**不要再 renderSettings()**
     （每 3 秒心跳 + 每 5 秒轮询各渲染一次设置页 = 一拍两次，审计 D-22）。 */
  return api('/api/heartbeat', { method: 'POST' }).then(function (d) {
    if (d && d.watchdog) {
      if (S.status) S.status.watchdog = d.watchdog;
      renderBanner(d.watchdog);
    }
  }).catch(function () { /* 机器人已经没了，正常 */ });
}


function statusPollTick() {
  if (document.hidden) { return; }        /* 后台标签页：一拍都不打 */
  if (typeof refreshStatus !== 'function') { return; }   /* 脚本还没加载完（首屏 5 秒内到不了） */
  refreshStatus().then(function (s) {
    if (S.tab === 'dash') { renderIfIdle(function () { loadDash(false, s); }); }
    if (S.tab === 'settings') { renderIfIdle(function () { renderSettings(); }); }
    if (S.tab === 'kb' || S.tab === 'dash') { try { loadForge(); } catch (e) { /* 炼库心跳失败不影响页面 */ } }
    try { navAuxLoad(false); } catch (e) { /* 徽标少个数字，不影响主流程 */ }
    if (S.tab === 'game' && typeof gameTick === 'function') { try { gameTick(); } catch (e) { /* 同上 */ } }
    if (S.tab === 'prompts' && typeof prTick === 'function') { try { prTick(); } catch (e) { /* 同上 */ } }
  }).catch(function () { /* 状态读取失败由 refreshStatus 自己提示 */ });
}
/* 2026-12-07（技术债 TD）：定时器与 visibilitychange 的注册从加载时搬到 boot.js 的
   startStatusPoll()。⚠️ 幂等守卫（window.__statusPollTimer）保留 —— 重复调用不会开第二个轮询。 */
function startStatusPoll() {
  if (window.__statusPollTimer) { return; }
  window.__statusPollTimer = setInterval(statusPollTick, POLL_STATUS_MS);
  /* 从后台切回前台：立刻补一拍（否则要等最多 5 秒，数字看着像卡住） */
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { statusPollTick(); }
  });
}

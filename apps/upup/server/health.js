"use strict"
/**
 * health.js —— 组合健康检查
 *
 * study 与 wiki 都随 upup 一同运行：study 是同进程路由，wiki 是内部子进程。
 * 这里直接用传入的 wikiState 汇报状态，不再探测独立端口。
 */

/**
 * @param {{ready: boolean, error?: string|null}} [wikiState] wiki 子进程状态
 * @returns {Promise<{wiki: object, study: object}>}
 */
function checkBackends (wikiState) {
  const state = wikiState || { ready: false, error: "未启动" }
  return Promise.resolve({
    wiki: { ok: state.ready, error: state.error || null, url: "/wiki/" },
    study: { ok: true, url: "/study/" }
  })
}

module.exports = { checkBackends }

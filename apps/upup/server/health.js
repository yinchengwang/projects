"use strict"
/**
 * health.js —— 组合健康检查
 *
 * study 与 wiki 都随 upup 一同运行：study 是同进程路由，wiki 是内部子进程。
 * checkRuntime 在 checkBackends 之上补充版本与数据目录可写性，供 P2 验收使用。
 */
const fs = require("node:fs")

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

/**
 * 运行时健康检查：版本、数据目录、可写性、wiki / study 状态。
 * @param {object} config loadConfig() 的产出（至少含 dataDir）
 * @param {object} [wikiState] wiki 子进程状态
 */
function checkRuntime (config, wikiState) {
  const state = wikiState || { ready: false, error: null }
  let dataWritable = false
  try {
    fs.accessSync(config.dataDir, fs.constants.W_OK)
    dataWritable = true
  } catch (e) {}
  return checkBackends(state).then(function (result) {
    return {
      version: require("../package.json").version,
      dataDir: config.dataDir,
      dataWritable: dataWritable,
      wiki: { ok: !!state.ready, error: state.error || null },
      study: { ok: true }
    }
  })
}

module.exports = { checkBackends, checkRuntime }

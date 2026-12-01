"use strict"
/**
 * health.js —— 组合健康检查
 *
 * study 与 wiki 都随 upup 一同运行：study 是同进程路由，wiki 是内部子进程。
 * checkRuntime 补充版本与数据目录真实可写性，供 P2 验收使用。
 */
const fs = require("node:fs")
const path = require("node:path")

/** 把传入的 wikiState 归一成 {ready, error}，未传时给默认值。 */
function normalizeWikiState (wikiState, defaultError) {
  const state = wikiState || {}
  return { ready: !!state.ready, error: state.error || defaultError || null }
}

/**
 * 检查目录是否真的可写：写一个探针文件再删掉，避免 accessSync 只看权限位的误判。
 * 目录不存在、无权限、写入失败都视为不可写；探针文件一定尝试清理。
 * @param {string} dir
 * @returns {boolean}
 */
function isDataWritable (dir) {
  const probe = path.join(dir, ".upup-write-probe-" + process.pid + "-" + Date.now() + "-" + require("node:crypto").randomUUID())
  try {
    fs.writeFileSync(probe, "ok")
    fs.unlinkSync(probe)
    return true
  } catch (e) {
    try { fs.unlinkSync(probe) } catch (ignored) {}
    return false
  }
}

/**
 * @param {{ready: boolean, error?: string|null}} [wikiState] wiki 子进程状态
 * @returns {Promise<{wiki: object, study: object}>}
 */
function checkBackends (wikiState) {
  const state = normalizeWikiState(wikiState, "未启动")
  return Promise.resolve({
    wiki: { ok: state.ready, error: state.error, url: "/wiki/" },
    study: { ok: true, url: "/study/" }
  })
}

/**
 * 运行时健康检查：版本、数据目录、真实可写性、wiki / study 状态。
 * @param {object} config loadConfig() 的产出（至少含 dataDir）
 * @param {object} [wikiState] wiki 子进程状态
 */
function checkRuntime (config, wikiState) {
  const state = normalizeWikiState(wikiState, null)
  return Promise.resolve({
    version: require("../package.json").version,
    dataDir: config.dataDir,
    dataWritable: isDataWritable(config.dataDir),
    wiki: { ok: state.ready, error: state.error },
    study: { ok: true }
  })
}

module.exports = { checkBackends, checkRuntime }

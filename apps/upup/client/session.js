"use strict"
/**
 * session.js —— 会话引导
 *
 * 脚本加载即开始探测会话（GET /api/data/db 返回 200 即已登录）。
 * 已登录则建立远端存储并挂到 window.UPUP_REMOTE_STORAGE，
 * 未登录什么都不做 —— storage.js 继续走 localStorage，行为不变。
 *
 * 暴露 `window.UPUP_SESSION.ready`（Promise），各模块的 browser.js 在渲染第一页前
 * 等它完成，避免页面先按 localStorage 渲染、再被远端快照覆盖。
 * 依赖 /cjs-loader.js 已先加载。
 */
;(function (root) {
  "use strict"

  /**
   * 建立远端存储并完成首次快照拉取。
   * @returns {Promise<object>} 远端存储实例（已挂到 window）
   */
  function enableRemoteStorage () {
    if (!root.CJS) return Promise.reject(new Error("cjs-loader 未加载"))
    return root.CJS.load("/shared/core/remote-storage.js").then(function (mod) {
      const remote = mod.createRemoteStorage(function (url, opts) { return root.fetch(url, opts) }, "db")
      return remote.hydrate().then(function () {
        root.UPUP_REMOTE_STORAGE = remote
        try { root.dispatchEvent(new root.Event("upup:remote-ready")) } catch (e) {}
        return remote
      })
    })
  }

  /** 关闭远端模式，回到 localStorage。 */
  function disableRemoteStorage () {
    root.UPUP_REMOTE_STORAGE = undefined
  }

  /** 探测会话：已登录则启用远端存储；任何失败都退化为本地模式，不阻断页面。 */
  function bootstrap () {
    if (!root.CJS || typeof root.fetch !== "function") return Promise.resolve(false)
    return root.fetch("/api/data/db", { method: "GET", credentials: "same-origin" }).then(function (res) {
      if (!res.ok) return false
      return enableRemoteStorage().then(function () { return true }, function (err) {
        root.console.warn("[upup] 云端数据加载失败，已回到本机存储模式：" + ((err && err.message) || err))
        return false
      })
    }).catch(function () { return false })
  }

  const api = {
    bootstrap: bootstrap,
    enableRemoteStorage: enableRemoteStorage,
    disableRemoteStorage: disableRemoteStorage,
    ready: null
  }
  api.ready = bootstrap()
  root.UPUP_SESSION = api
})(typeof window !== "undefined" ? window : globalThis)

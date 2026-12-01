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
 * 探测带 4 秒超时：挂起也不会让 boot 永久阻塞（白屏）。
 * 依赖 /cjs-loader.js 已先加载。
 */
;(function (root) {
  "use strict"

  const PROBE_TIMEOUT_MS = 4000

  /** 探测当前用户身份（从 /api/health 拿不到 userId，用 /api/data/db 的 200/401 判定）。 */
  function probe () {
    if (typeof root.AbortController === "function") {
      const controller = new root.AbortController()
      const timer = setTimeout(function () { controller.abort() }, PROBE_TIMEOUT_MS)
      return root.fetch("/api/data/db", {
        method: "GET", credentials: "same-origin", signal: controller.signal
      }).then(function (res) {
        clearTimeout(timer)
        return res
      }, function (err) {
        clearTimeout(timer)
        if (err && err.name === "AbortError") {
          root.console.warn("[upup] 会话探测超时（" + PROBE_TIMEOUT_MS + "ms），已按未登录继续加载本机模式")
        }
        throw err
      })
    }
    return root.fetch("/api/data/db", { method: "GET", credentials: "same-origin" })
  }

  /** 当前登录用户 id：从 /api/login 响应拿不到时，用一次性 GET /api/session 读取。 */
  function fetchUserId () {
    return root.fetch("/api/session", { method: "GET", credentials: "same-origin" }).then(function (res) {
      if (!res.ok) return null
      return res.json().then(function (body) { return body.userId || null })
    }).catch(function () { return null })
  }

  /**
   * 销毁当前远端实例并把未同步写冲刷到服务端（切换账号前调用）。
   *
   * 时机至关重要：必须在 POST /api/login 之前、cookie 仍是旧账号时执行，
   * 否则旧实例的脏数据会带着新账号 cookie 写进新桶。
   * 用 keepalive=true 冲涮：失败路径 remote-storage 内部已写镜像，
   * 此时 dispose(false) 保留镜像；成功才 dispose(true) 清镜像。
   * @returns {Promise<void>}
   */
  function retireRemoteStorage () {
    const previous = root.UPUP_REMOTE_STORAGE
    if (!previous || typeof previous.dispose !== "function") return Promise.resolve()
    return Promise.resolve(previous.flush({ keepalive: true }))
      .then(function (ok) {
        // flush 成功（true）→ 服务端已收到且内部已清镜像；失败（false）→ 内部已写镜像，必须保留。
        previous.dispose(ok === true)
      }, function () {
        // 异常也按失败处理：宁可留镜像，也不能丢用户数据。
        previous.dispose(false)
      })
      .then(function () {
        if (root.UPUP_REMOTE_STORAGE === previous) root.UPUP_REMOTE_STORAGE = undefined
      })
  }

  /**
   * 建立远端存储并完成首次快照拉取。
   * 调用方在切换账号前必须先 retireRemoteStorage()（见 login.js）；
   * 这里只负责建立新实例并 hydrate，不再隐式销毁旧实例。
   * @returns {Promise<object>} 远端存储实例（已挂到 window）
   */
  function enableRemoteStorage () {
    if (!root.CJS) return Promise.reject(new Error("cjs-loader 未加载"))
    return root.CJS.load("/shared/core/remote-storage.js").then(function (mod) {
      return fetchUserId().then(function (userId) {
        const remote = mod.createRemoteStorage(function (url, opts) {
          return root.fetch(url, opts)
        }, "db", { userId: userId })
        return remote.hydrate().then(function () {
          root.UPUP_REMOTE_STORAGE = remote
          try { root.dispatchEvent(new root.Event("upup:remote-ready")) } catch (e) {}
          return remote
        })
      })
    })
  }

  /** 关闭远端模式：先销毁实例（摘监听/停定时器/清该用户镜像），再清全局引用。 */
  function disableRemoteStorage () {
    const current = root.UPUP_REMOTE_STORAGE
    if (current && typeof current.dispose === "function") current.dispose(true)
    root.UPUP_REMOTE_STORAGE = undefined
  }

  /** 探测会话：已登录则启用远端存储；任何失败都退化为本地模式，不阻断页面。 */
  function bootstrap () {
    if (!root.CJS || typeof root.fetch !== "function") return Promise.resolve(false)
    return probe().then(function (res) {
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
    retireRemoteStorage: retireRemoteStorage,
    disableRemoteStorage: disableRemoteStorage,
    fetchUserId: fetchUserId,
    ready: null
  }
  api.ready = bootstrap()
  root.UPUP_SESSION = api
})(typeof window !== "undefined" ? window : globalThis)

"use strict"
/**
 * remote-storage.js —— 服务端权威存储的浏览器适配层
 *
 * 保持 storage.js 的同步签名：登录时 hydrate() 拉快照，写入 debounce 500ms
 * 批量 PATCH。409 冲突时重新拉快照、合并未同步键并重试；关页时用 pagehide /
 * visibilitychange + keepalive 尽量把最后一次改动送出去。
 * 未登录时 window.UPUP_REMOTE_STORAGE 不存在，storage.js 照旧走 localStorage。
 */
const DEBOUNCE_MS = 500

function createRemoteStorage (fetchFn, bucket) {
  let data = Object.create(null)
  let version = 0
  let timer = null
  let dirty = false
  let inFlight = null
  let retries = 0

  function url () { return "/api/data/" + bucket }
  /** 本地未同步键覆盖远端同名键。 */
  function merge (remote, local) {
    const out = Object.create(null)
    Object.keys(remote || {}).forEach(function (k) { out[k] = remote[k] })
    Object.keys(local || {}).forEach(function (k) { out[k] = local[k] })
    return out
  }

  function fetchSnapshot (opts) {
    return fetchFn(url(), opts).then(function (r) {
      if (!r.ok) throw new Error("拉取数据失败：" + r.status)
      return r.json()
    }).then(function (body) {
      if (body.error) throw new Error(body.error)
      return body
    })
  }

  /**
   * hydrate：若本地有未同步写（dirty / inFlight）先 flush；成功后拉快照，
   * 并把仍在本地脏集合里的键覆盖到远端快照上，避免冲掉刚刚的改动。
   */
  function hydrate () {
    const pending = dirty ? Object.assign(Object.create(null), data) : null
    return Promise.resolve()
      .then(function () { return inFlight || (dirty ? patchWithConflict() : null) })
      .then(function () { return fetchSnapshot() })
      .then(function (body) {
        data = merge(body.data, pending && dirty ? pending : null)
        version = typeof body.version === "number" ? body.version : 0
        dirty = pending ? true : dirty
        if (pending) schedule()
      })
  }

  function markFailed (msg) {
    dirty = true
    console.warn("[upup] " + msg)
  }

  /** 409 冲突：拉最新快照 → 合并本地未同步键 → 更新 version → 重排一次重试。 */
  function handleConflict () {
    return fetchSnapshot().then(function (body) {
      version = typeof body.version === "number" ? body.version : 0
      data = merge(body.data, data)
      dirty = true
      retries += 1
      if (retries > 3) {
        console.warn("[upup] 连续 " + retries + " 次版本冲突，请刷新页面后重试；本地改动已保留")
        retries = 0
      }
      schedule()
    }).catch(function (err) {
      markFailed("冲突后刷新快照失败：" + (err && err.message || err))
    })
  }

  // flush 内部统一处理 409：监听 fetch 结果不便（fetchFn 已消耗 Response），
  // 因此在 schedule 前用带状态检查的 patch 版本替代。
  function patchWithConflict () {
    clearTimeout(timer)
    timer = null
    if (inFlight) return inFlight
    if (!dirty) return Promise.resolve(true)
    dirty = false
    const local = Object.assign(Object.create(null), data)
    const sentVersion = version
    inFlight = fetchFn(url(), {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ data: local, version: sentVersion }),
      keepalive: true
    }).then(function (r) {
      if (r.status === 409) return r.json().then(function () { return "conflict" })
      return r.json().then(function (body) {
        if (typeof body.version === "number") version = body.version
        if (body.error) { markFailed("同步失败：" + body.error); return false }
        retries = 0
        return true
      })
    }).catch(function (err) {
      markFailed("同步请求失败：" + (err && err.message || err))
      return false
    }).then(function (result) {
      inFlight = null
      if (result === "conflict") return handleConflict().then(function () { return false })
      return result
    })
    return inFlight
  }

  function schedule () {
    dirty = true
    clearTimeout(timer)
    timer = setTimeout(patchWithConflict, DEBOUNCE_MS)
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", function () { patchWithConflict() })
    window.addEventListener("visibilitychange", function () {
      if (window.document && window.document.visibilityState === "hidden") patchWithConflict()
    })
  }

  return {
    get: function (k, d) { return k in data ? data[k] : d },
    set: function (k, v) { data[k] = v; schedule() },
    remove: function (k) { delete data[k]; schedule() },
    keys: function () { return Object.keys(data) },
    clearAll: function () { data = Object.create(null); schedule() },
    hydrate: hydrate,
    flush: patchWithConflict
  }
}

module.exports = { createRemoteStorage, DEBOUNCE_MS }

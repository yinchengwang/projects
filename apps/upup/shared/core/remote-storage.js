"use strict"
/**
 * remote-storage.js —— 服务端权威存储的浏览器适配层
 *
 * 保持 storage.js 的同步签名：登录时 hydrate() 拉快照，写入 debounce 500ms
 * 批量 PATCH。409 冲突时重新拉快照、合并未同步键并重试；只有卸载路径
 * （pagehide / visibilitychange）才带 keepalive，且大 body 放弃卸载发送。
 * 未登录时 window.UPUP_REMOTE_STORAGE 不存在，storage.js 照旧走 localStorage。
 */
const DEBOUNCE_MS = 500
const MAX_KEEPALIVE_BYTES = 60 * 1024   // Fetch keepalive 的 body 配额约 64KiB
const MAX_RETRIES = 3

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

  function fetchSnapshot () {
    return fetchFn(url()).then(function (r) {
      if (!r.ok) throw new Error("拉取数据失败：" + r.status)
      return r.json()
    }).then(function (body) {
      if (body.error) throw new Error(body.error)
      return body
    })
  }

  /**
   * hydrate：若本地有未同步写（dirty / inFlight）先冲刷；只有冲刷确实失败才保留
   * pending 覆盖快照，否则直接用远端快照，避免成功后又重复写一次。
   */
  function hydrate () {
    const pending = dirty ? Object.assign(Object.create(null), data) : null
    function apply (flushOk) {
      return fetchSnapshot().then(function (body) {
        data = merge(body.data, flushOk || !pending ? null : pending)
        version = typeof body.version === "number" ? body.version : 0
        if (!flushOk && pending) schedule()
      })
    }
    return Promise.resolve()
      .then(function () {
        if (inFlight) return inFlight.then(function (ok) { return ok !== false })
        if (dirty) return patchWithConflict()
        return true
      })
      .then(apply)
      .catch(function (err) {
        if (pending) {
          data = pending
          dirty = true
          schedule()
        }
        console.warn("[upup] 拉取快照失败：" + (err && err.message || err))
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
      if (retries > MAX_RETRIES) {
        console.warn("[upup] 连续 " + retries + " 次版本冲突，请刷新页面后重试；本地改动已保留")
        retries = 0
      }
      schedule()
    }).catch(function (err) {
      markFailed("冲突后刷新快照失败：" + (err && err.message || err))
      schedule()
    })
  }

  /**
   * 冲刷一次写。opts.keepalive 仅供卸载路径使用；常规写入不带 keepalive，
   * 避免 2MB 整桶快照超过 Fetch keepalive 的 64KiB 配额。
   */
  function patchWithConflict (opts) {
    clearTimeout(timer)
    timer = null
    if (inFlight) {
      // inFlight 期间又有写入：等当前请求完成后由收尾处重排，不能把新写入丢掉。
      if (dirty) schedule()
      return inFlight
    }
    if (!dirty) return Promise.resolve(true)
    dirty = false
    const local = Object.assign(Object.create(null), data)
    const sentVersion = version
    const payload = JSON.stringify({ data: local, version: sentVersion })
    const keepalive = !!(opts && opts.keepalive)
    if (keepalive && payload.length > MAX_KEEPALIVE_BYTES) {
      console.warn("[upup] 卸载时待同步数据超过 60KB，keepalive 无法发送；数据已保留在本地镜像，下次进来自动重试")
      dirty = true
      return Promise.resolve(false)
    }
    const requestOpts = {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: payload
    }
    if (keepalive) requestOpts.keepalive = true
    inFlight = fetchFn(url(), requestOpts).then(function (r) {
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
      // 请求在途期间的新写入必须重排，否则永远停在本地。
      if (dirty) schedule()
      if (result === "conflict") return handleConflict().then(function () { return false })
      if (result === false && !keepalive) {
        // 普通网络/服务端失败：有限次退避重试，避免短暂断网导致永久挂起。
        retries += 1
        if (retries <= MAX_RETRIES) schedule()
        else {
          console.warn("[upup] 已重试 " + retries + " 次仍失败，数据保留在本地镜像")
          retries = 0
        }
      }
      return result
    })
    return inFlight
  }

  function schedule () {
    dirty = true
    clearTimeout(timer)
    timer = setTimeout(function () { patchWithConflict() }, DEBOUNCE_MS)
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    const unload = function () { patchWithConflict({ keepalive: true }) }
    window.addEventListener("pagehide", unload)
    window.addEventListener("visibilitychange", function () {
      if (window.document && window.document.visibilityState === "hidden") unload()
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

module.exports = { createRemoteStorage, DEBOUNCE_MS, MAX_KEEPALIVE_BYTES }

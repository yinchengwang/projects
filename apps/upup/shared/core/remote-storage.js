"use strict"
/**
 * remote-storage.js —— 服务端权威存储的浏览器适配层
 *
 * 保持 storage.js 的同步签名：登录时 hydrate() 拉快照，写入 debounce 500ms
 * 批量 PATCH。409 冲突重拉快照合并后重试；网络失败走独立 retryTimer 指数退避，
 * 次数耗尽后暂停自动重试（等下一次用户修改再试）。只有卸载路径
 * （pagehide / visibilitychange）才带 keepalive；超出配额或卸载放弃时把数据
 * 落到 localStorage 待同步镜像，下次 hydrate 自动补传。
 *
 * 未登录时 window.UPUP_REMOTE_STORAGE 不存在，storage.js 照旧走 localStorage。
 */
const DEBOUNCE_MS = 500
/** Fetch keepalive 的 body 配额约 64KiB，留余量取 48KiB。 */
const MAX_KEEPALIVE_BYTES = 48 * 1024
/** 失败重试的指数退避间隔（毫秒）。 */
const RETRY_DELAYS = [500, 2000, 8000]
/** 待同步镜像的 localStorage 键前缀。 */
const MIRROR_PREFIX = "upup:pending:"

/** 字符串的真实 UTF-8 字节数（中文一个字 3 字节，不能用 .length）。 */
function byteLength (text) {
  const s = String(text)
  if (typeof TextEncoder !== "undefined") return new TextEncoder().encode(s).length
  if (typeof Buffer !== "undefined") return Buffer.byteLength(s, "utf8")
  return unescape(encodeURIComponent(s)).length
}

function createRemoteStorage (fetchFn, bucket, options) {
  const opts = options || {}
  const retryDelays = Array.isArray(opts.retryDelays) ? opts.retryDelays : RETRY_DELAYS
  // 镜像必须按用户隔离：否则 A 的离线数据会在 B 登录后被补传到 B 的账户。
  const userId = opts.userId == null ? "anonymous" : String(opts.userId)
  let disposed = false

  let data = Object.create(null)
  let version = 0
  let timer = null
  let retryTimer = null
  let dirty = false
  let inFlight = null
  let wroteDuringFlight = false
  let retryIndex = 0
  let retryPaused = false

  function url () { return "/api/data/" + bucket }
  function mirrorKey () { return MIRROR_PREFIX + userId + ":" + bucket }
  /** 老版本镜像键（不含 userId），升级时一次性清理，避免残留数据被误补传。 */
  function legacyMirrorKey () { return MIRROR_PREFIX + bucket }

  /** 本地未同步键覆盖远端同名键。 */
  function merge (remote, local) {
    const out = Object.create(null)
    Object.keys(remote || {}).forEach(function (k) { out[k] = remote[k] })
    Object.keys(local || {}).forEach(function (k) { out[k] = local[k] })
    return out
  }

  function storage () {
    try {
      return typeof localStorage === "undefined" ? null : localStorage
    } catch (e) {
      return null
    }
  }

  /** 卸载放弃同步时把镜像落到 localStorage，下次 hydrate 补传。 */
  function saveMirror (reason) {
    const store = storage()
    if (!store) {
      console.warn("[upup] " + reason + "；本次改动未能上传，请留意")
      return false
    }
    try {
      store.setItem(mirrorKey(), JSON.stringify({ data: data, version: version }))
      console.warn("[upup] " + reason + "；改动已存入本地待同步镜像，下次进入会自动补传")
      return true
    } catch (e) {
      console.warn("[upup] " + reason + "；写本地镜像失败，本次改动未能上传，请留意")
      return false
    }
  }

  function readMirror () {
    const store = storage()
    if (!store) return null
    // 迁移：老键没有 userId，无法判断归属，直接丢弃（不读取、不补传）。
    try { store.removeItem(legacyMirrorKey()) } catch (e) {}
    try {
      const raw = store.getItem(mirrorKey())
      if (!raw) return null
      const parsed = JSON.parse(raw)
      if (!parsed || typeof parsed !== "object") return null
      return parsed
    } catch (e) {
      return null
    }
  }

  function clearMirror () {
    const store = storage()
    if (!store) return
    try { store.removeItem(mirrorKey()) } catch (e) {}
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
   * hydrate：先补传本地待同步镜像，再冲刷未同步写，最后拉远端快照。
   * 快照合并用「当前 data」而不是入口快照，避免把 hydrate 期间的新写入回滚成旧值。
   */
  function hydrate () {
    if (disposed) return Promise.reject(new Error("远端存储实例已销毁"))
    return Promise.resolve()
      .then(function () {
        const mirror = readMirror()
        if (mirror) {
          data = merge(mirror.data, data)
          if (typeof mirror.version === "number") version = mirror.version
          dirty = true
          schedule()
        }
        if (inFlight) return inFlight
        if (dirty) return patchWithConflict()
        return true
      })
      .then(function (flushResult) {
        const flushOk = flushResult !== false
        return fetchSnapshot().then(function (body) {
          const localDirty = dirty || wroteDuringFlight
          data = merge(body.data, (flushOk && !localDirty) ? null : data)
          version = typeof body.version === "number" ? body.version : 0
          if (localDirty || !flushOk) schedule()
        })
      })
      .catch(function (err) {
        dirty = true
        console.warn("[upup] 拉取快照失败：" + (err && err.message || err))
        schedule()
      })
  }

  function markFailed (msg) {
    dirty = true
    console.warn("[upup] " + msg)
  }

  /** 409 冲突：拉最新快照 → 合并本地未同步键 → 更新 version → 重排重试。 */
  function handleConflict () {
    return fetchSnapshot().then(function (body) {
      version = typeof body.version === "number" ? body.version : 0
      data = merge(body.data, data)
      dirty = true
      schedule()
    }).catch(function (err) {
      markFailed("冲突后刷新快照失败：" + (err && err.message || err))
      schedule()
    })
  }

  /** 失败重试：独立 retryTimer + 指数退避；次数耗尽后暂停自动重试。 */
  function scheduleRetry () {
    if (retryIndex >= retryDelays.length) {
      dirty = true
      if (!retryPaused) {
        retryPaused = true
        console.warn("[upup] 已暂停自动重试，下次修改时重试（本地改动已保留在镜像）")
      }
      return
    }
    const delay = retryDelays[retryIndex]
    retryIndex += 1
    clearTimeout(retryTimer)
    retryTimer = setTimeout(function () {
      retryTimer = null
      patchWithConflict()
    }, delay)
  }

  /**
   * 冲刷一次写。opts.keepalive 仅供卸载路径使用；常规写入不带 keepalive，
   * 避免整桶快照超过 Fetch keepalive 的 64KiB 配额。
   */
  function patchWithConflict (opts) {
    clearTimeout(timer)
    timer = null
    if (inFlight) {
      // 已在途：不新建任何定时器，交给收尾统一重排（dirty 由新写入置位）。
      return inFlight
    }
    if (!dirty) return Promise.resolve(true)
    dirty = false
    wroteDuringFlight = false
    const local = Object.assign(Object.create(null), data)
    const sentVersion = version
    const payload = JSON.stringify({ data: local, version: sentVersion })
    const keepalive = !!(opts && opts.keepalive)
    if (keepalive && byteLength(payload) > MAX_KEEPALIVE_BYTES) {
      // 卸载路径无法发送：真正落盘到镜像，不谎报「已保留在内存」。
      dirty = true
      saveMirror("卸载时待同步数据超过 keepalive 配额（" + MAX_KEEPALIVE_BYTES + " 字节）")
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
        return true
      })
    }).catch(function (err) {
      return { failed: true, error: err }
    }).then(function (result) {
      inFlight = null
      const hadNewWrites = wroteDuringFlight || dirty
      wroteDuringFlight = false

      if (result && result.failed) {
        markFailed("同步请求失败：" + (result.error && result.error.message || result.error))
        if (keepalive) {
          saveMirror("页面卸载时同步请求失败")
          return false
        }
        if (hadNewWrites) schedule()
        else scheduleRetry()
        return false
      }
      if (result === "conflict") {
        return handleConflict().then(function () { return false })
      }
      if (result === false) {
        if (keepalive) {
          saveMirror("页面卸载时服务端拒绝写入")
          return false
        }
        if (hadNewWrites) schedule()
        else scheduleRetry()
        return false
      }
      // 成功
      retryIndex = 0
      retryPaused = false
      clearMirror()
      if (hadNewWrites) schedule()
      return true
    })
    return inFlight
  }

  /** 新写入：正常 debounce，并重置重试状态（用户主动修改后恢复自动重试）。 */
  function schedule () {
    if (disposed) return
    dirty = true
    retryIndex = 0
    retryPaused = false
    clearTimeout(retryTimer)
    retryTimer = null
    if (inFlight) {
      wroteDuringFlight = true
      return
    }
    clearTimeout(timer)
    timer = setTimeout(function () {
      timer = null
      patchWithConflict()
    }, DEBOUNCE_MS)
  }

  let unloadHandler = null
  let visibilityHandler = null
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    const unload = function () {
      if (disposed || !dirty) return
      const payload = JSON.stringify({ data: data, version: version })
      if (byteLength(payload) > MAX_KEEPALIVE_BYTES) {
        saveMirror("卸载时待同步数据超过 keepalive 配额（" + MAX_KEEPALIVE_BYTES + " 字节）")
        return
      }
      patchWithConflict({ keepalive: true })
    }
    unloadHandler = unload
    visibilityHandler = function () {
      if (window.document && window.document.visibilityState === "hidden") unload()
    }
    window.addEventListener("pagehide", unloadHandler)
    window.addEventListener("visibilitychange", visibilityHandler)
  }

  /** 销毁实例：摘掉卸载监听、停掉定时器，可选清掉本用户镜像（登出时调用）。 */
  function dispose (clearSavedMirror) {
    disposed = true
    if (unloadHandler && typeof window !== "undefined" && window.removeEventListener) {
      window.removeEventListener("pagehide", unloadHandler)
      window.removeEventListener("visibilitychange", visibilityHandler)
    }
    unloadHandler = null
    visibilityHandler = null
    clearTimeout(timer)
    clearTimeout(retryTimer)
    timer = null
    retryTimer = null
    dirty = false
    if (clearSavedMirror) clearMirror()
  }

  return {
    get: function (k, d) { return k in data ? data[k] : d },
    set: function (k, v) { data[k] = v; schedule() },
    remove: function (k) { delete data[k]; schedule() },
    keys: function () { return Object.keys(data) },
    clearAll: function () { data = Object.create(null); schedule() },
    hydrate: hydrate,
    flush: patchWithConflict,
    dispose: dispose,
    mirrorKey: mirrorKey,
    userId: userId
  }
}

module.exports = { createRemoteStorage, DEBOUNCE_MS, MAX_KEEPALIVE_BYTES, RETRY_DELAYS, byteLength, MIRROR_PREFIX }

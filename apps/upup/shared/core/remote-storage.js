"use strict"
/**
 * remote-storage.js —— 服务端权威存储的浏览器适配层
 *
 * 保持 storage.js 的同步签名：登录时 hydrate() 拉快照，写入 debounce 500ms
 * 批量 PATCH。未登录时 window.UPUP_REMOTE_STORAGE 不存在，storage.js 照旧走 localStorage。
 */
function createRemoteStorage (fetchFn, bucket) {
  let data = Object.create(null)
  let version = 0
  let timer = null
  let dirty = false

  function hydrate () {
    return fetchFn("/api/data/" + bucket).then(function (r) {
      if (!r.ok) throw new Error("拉取数据失败：" + r.status)
      return r.json()
    }).then(function (body) {
      if (body.error) throw new Error(body.error)
      data = Object.create(null)
      Object.keys(body.data || {}).forEach(function (k) { data[k] = body.data[k] })
      version = body.version || 0
      dirty = false
    })
  }

  function flush () {
    clearTimeout(timer)
    timer = null
    if (!dirty) return Promise.resolve(true)
    dirty = false
    return fetchFn("/api/data/" + bucket, {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ data: data, version: version })
    }).then(function (r) { return r.json() }).then(function (body) {
      if (body.version) version = body.version
      if (body.error) {
        dirty = true
        console.warn("[upup] 同步失败：" + body.error)
        return false
      }
      return true
    }).catch(function () {
      dirty = true
      return false
    })
  }

  function schedule () {
    dirty = true
    clearTimeout(timer)
    timer = setTimeout(flush, 500)
  }

  return {
    get: function (k, d) { return k in data ? data[k] : d },
    set: function (k, v) { data[k] = v; schedule() },
    remove: function (k) { delete data[k]; schedule() },
    keys: function () { return Object.keys(data) },
    clearAll: function () { data = Object.create(null); schedule() },
    hydrate: hydrate,
    flush: flush
  }
}

module.exports = { createRemoteStorage }

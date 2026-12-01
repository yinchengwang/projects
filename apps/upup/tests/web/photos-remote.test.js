"use strict"
/**
 * photos-remote.test.js —— 登录态照片走 /api/uploads 的行为
 */
const test = require("node:test")
const assert = require("node:assert/strict")

function withWindow (map) {
  const previous = global.window
  const store = {
    data: Object.create(null),
    get (k, d) { return k in this.data ? this.data[k] : d },
    set (k, v) { this.data[k] = v },
    remove (k) { delete this.data[k] },
    keys () { return Object.keys(this.data) },
    clearAll () { this.data = Object.create(null) }
  }
  const requests = []
  global.window = { UPUP_REMOTE_STORAGE: store }
  global.fetch = function (url, opts) {
    requests.push({ url: url, opts: opts || {} })
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({
        ok: true, status: 200,
        headers: { get: function (k) { return k === "content-type" ? "image/png" : null } },
        arrayBuffer: function () { return Promise.resolve(new Uint8Array([137, 80, 78, 71]).buffer) }
      })
    }
    return Promise.resolve({ ok: true, status: 200, json: function () { return Promise.resolve({ url: "/api/uploads/1/x.png" }) } })
  }
  global.FileReader = function () {
    this.readAsDataURL = function () {
      this.result = "data:image/png;base64,iVBORw0K"
      if (this.onload) this.onload()
    }
  }
  try { return { store: store, requests: requests, run: function (fn) { return fn() } } } finally {}
}

test("远端模式 put 走 HTTP 上传，URL 存进 db 桶", async function () {
  const previous = global.window
  const previousFetch = global.fetch
  const previousFR = global.FileReader
  const env = withWindow()
  try {
    const photos = require("../../shared/photos.js")
    await photos.put("t1", "p1", { fake: "blob" })
    assert.equal(env.requests.length, 1)
    assert.equal(env.requests[0].url, "/api/uploads")
    assert.equal(env.requests[0].opts.method, "POST")
    assert.equal(env.store.get("photo:t1:p1", null), "/api/uploads/1/x.png")
    assert.equal(await photos.count(), 1)
    assert.deepEqual(await photos.list("t1"), ["p1"])

    const row = await photos.get("t1", "p1")
    assert.ok(row.blob instanceof global.Blob, "远端返回的 blob 必须是 Blob，不是 ArrayBuffer")
    assert.equal(row.blob.type, "image/png")

    await photos.clear()
    assert.equal(await photos.count(), 0)
    await photos.delete("t1", "p1")
    assert.deepEqual(await photos.list("t1"), [])
  } finally {
    global.window = previous
    global.fetch = previousFetch
    global.FileReader = previousFR
  }
})

test("未登录（无 UPUP_REMOTE_STORAGE）时 isRemoteMode=false", function () {
  const previous = global.window
  global.window = {}
  try {
    const photos = require("../../shared/photos.js")
    assert.equal(photos.isRemoteMode(), false)
  } finally {
    global.window = previous
  }
})

"use strict"
/**
 * remote-storage 单元测试：冲突合并重试、hydrate 合并、卸载镜像、重试上限。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const {
  createRemoteStorage,
  DEBOUNCE_MS,
  MAX_KEEPALIVE_BYTES,
  byteLength
} = require("../../shared/core/remote-storage.js")

function wait (ms) { return new Promise(function (r) { setTimeout(r, ms) }) }

/** 极简假 fetch：按 state 校验 version，GET 返回快照。 */
function fakeFetch (state) {
  return function (url, opts) {
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({
        ok: true, status: 200,
        json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version })
      })
    }
    const payload = JSON.parse(opts.body)
    if (payload.version !== state.version) {
      return Promise.resolve({ ok: false, status: 409, json: () => Promise.resolve({ error: "数据版本冲突，请刷新后重试" }) })
    }
    state.data = Object.assign({}, payload.data)
    state.version += 1
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
  }
}

/** 简易 localStorage 替身。 */
function withLocalStorage (fn) {
  const previous = global.localStorage
  const map = new Map()
  global.localStorage = {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)) },
    removeItem: (k) => { map.delete(k) },
    key: (i) => Array.from(map.keys())[i] || null,
    get length () { return map.size }
  }
  return Promise.resolve(fn(global.localStorage)).finally(function () {
    if (previous === undefined) delete global.localStorage
    else global.localStorage = previous
  })
}

test("byteLength 按 UTF-8 算字节而不是字符数", () => {
  assert.equal(byteLength("abc"), 3)
  assert.equal(byteLength("中文"), 6)
  assert.equal("中".length, 1)
  assert.ok(byteLength("中".repeat(30000)) > MAX_KEEPALIVE_BYTES)
})

test("409 冲突后重新拉快照、合并本地改动并重试成功", async function () {
  const state = { data: { remoteKey: 1 }, version: 1 }
  const remote = createRemoteStorage(fakeFetch(state), "db")
  await remote.hydrate()
  assert.equal(remote.get("remoteKey", null), 1)

  state.version = 2   // 外部写入让 version 前进
  remote.set("localKey", 42)
  await wait(DEBOUNCE_MS * 2 + 300)

  assert.equal(state.version, 3, "重试应成功写入")
  assert.equal(state.data.localKey, 42)
  assert.equal(state.data.remoteKey, 1, "远端快照键应保留")
})

test("hydrate 前先 flush 未同步写，避免本地改动被快照覆盖", async function () {
  const state = { data: {}, version: 0 }
  const remote = createRemoteStorage(fakeFetch(state), "db")
  remote.set("pending", 7)
  await remote.hydrate()
  assert.equal(state.data.pending, 7, "hydrate 前应把 pending 写落库")
  assert.equal(remote.get("pending", null), 7)
})

test("常规 PATCH 不带 keepalive（避开 64KiB 配额）", async function () {
  const state = { data: {}, version: 0 }
  let seenOpts = null
  const fetchFn = function (url, opts) {
    if (opts) seenOpts = opts
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: 1 }) })
  }
  const remote = createRemoteStorage(fetchFn, "db")
  remote.set("a", 1)
  await remote.flush()
  assert.equal(seenOpts.keepalive, undefined)
})

test("in-flight 期间的写入在请求完成后自动重排（定时器在挂起期间已触发）", async function () {
  const state = { data: {}, version: 0 }
  let releaseFirst = null
  let patches = 0
  const seen = []
  const fetchFn = function (url, opts) {
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
    }
    patches += 1
    const payload = JSON.parse(opts.body)
    seen.push(payload.data)
    if (patches === 1) {
      return new Promise(function (resolve) {
        releaseFirst = function () {
          state.data = Object.assign({}, payload.data)
          state.version += 1
          resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
        }
      })
    }
    state.data = Object.assign({}, payload.data)
    state.version += 1
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
  }
  const remote = createRemoteStorage(fetchFn, "db")
  remote.set("first", 1)
  const firstCall = remote.flush()
  await wait(50)
  assert.equal(typeof releaseFirst, "function", "第一个 PATCH 应已发出并挂起")

  // 请求挂起期间再写，并等到 debounce 定时器真的触发（变异：不重排时这里会丢写）。
  remote.set("second", 2)
  await wait(DEBOUNCE_MS + 150)
  assert.equal(patches, 1, "在途期间不得并发第二个请求")
  assert.equal(state.data.second, undefined, "此时服务端还只有 first")

  releaseFirst()
  await firstCall
  await wait(DEBOUNCE_MS * 2 + 300)

  assert.equal(patches, 2, "在途期间的写入必须触发第二次 PATCH")
  assert.equal(state.data.second, 2, "第二次写入必须落库")
  assert.equal(seen[1].first, 1)
})

test("持续失败时总尝试次数有限，耗尽后暂停并只告警一次", async function () {
  const state = { data: {}, version: 0 }
  let attempts = 0
  const warns = []
  const original = console.warn
  console.warn = function (msg) { warns.push(String(msg)) }
  const fetchFn = function (url, opts) {
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: {}, version: 0 }) })
    }
    attempts += 1
    return Promise.reject(new Error("断网"))
  }
  try {
    // 用极短退避把 3 次重试压缩到 300ms 内
    const remote = createRemoteStorage(fetchFn, "db", { retryDelays: [10, 20, 30] })
    remote.set("k", 1)
    // 首次请求要等 debounce（500ms），之后 10+20+30ms 三次重试
    await wait(DEBOUNCE_MS + 400)
    const settled = attempts
    assert.equal(settled, 4, "初始 1 次 + 3 次重试，共 4 次，实际 " + settled)
    await wait(500)
    assert.equal(attempts, settled, "重试耗尽后不得继续自动重排（实际又发了 " + attempts + " 次）")
    const pauseWarns = warns.filter(function (m) { return m.indexOf("已暂停自动重试") >= 0 })
    assert.equal(pauseWarns.length, 1, "暂停告警只应出现一次，实际 " + pauseWarns.length)
    // 用户再次修改后恢复自动重试
    remote.set("k2", 2)
    await wait(DEBOUNCE_MS + 300)
    assert.ok(attempts > settled, "下次修改应重新尝试同步")
  } finally {
    console.warn = original
  }
})

test("卸载时超 keepalive 配额：真实落 localStorage 镜像，hydrate 自动补传", async function () {
  await withLocalStorage(async function () {
    const state = { data: {}, version: 0 }
    const big = "中".repeat(20000)   // 60000 UTF-8 字节，超过 48KiB 但 length 只有 20000
    assert.ok(byteLength(JSON.stringify({ data: { big: big }, version: 0 })) > MAX_KEEPALIVE_BYTES)
    let patches = 0
    const fetchFn = function (url, opts) {
      if (!opts || !opts.method || opts.method === "GET") {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
      }
      patches += 1
      const payload = JSON.parse(opts.body)
      state.data = Object.assign({}, payload.data)
      state.version += 1
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
    }
    const remote = createRemoteStorage(fetchFn, "db", { userId: "u1" })
    remote.set("big", big)
    const ok = await remote.flush({ keepalive: true })
    assert.equal(ok, false)
    assert.equal(patches, 0, "超配额不得尝试 keepalive 请求")
    assert.equal(remote.mirrorKey(), "upup:pending:u1:db", "镜像键必须含 userId")
    assert.ok(global.localStorage.getItem("upup:pending:u1:db"), "应写入本地待同步镜像")

    // 新实例模拟「下次进入」：hydrate 应先把镜像补传上去
    const again = createRemoteStorage(fetchFn, "db", { userId: "u1" })
    await again.hydrate()
    assert.equal(patches, 1, "hydrate 应补传镜像数据")
    assert.equal(state.data.big, big)
    assert.equal(global.localStorage.getItem("upup:pending:u1:db"), null, "补传成功后应清掉镜像")
  })
})

test("userId 隔离镜像：A 写镜像 → dispose → B 的 hydrate 读不到 A 的数据", async function () {
  await withLocalStorage(async function () {
    const state = { data: {}, version: 0 }
    let aPatches = 0
    const fetchFn = function (url, opts) {
      if (!opts || !opts.method || opts.method === "GET") {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
      }
      // A 的卸载路径（keepalive）故意失败，触发 saveMirror
      if (opts.keepalive) {
        aPatches += 1
        return Promise.reject(new Error("离线，无法发送"))
      }
      const payload = JSON.parse(opts.body)
      state.data = Object.assign({}, payload.data)
      state.version += 1
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
    }
    const warnings = []
    const origWarn = console.warn
    console.warn = function (m) { warnings.push(String(m)) }
    try {
      const a = createRemoteStorage(fetchFn, "db", { userId: "A" })
      a.set("secret", "A-only")
      await a.flush({ keepalive: true })
      assert.equal(aPatches, 1, "卸载路径应尝试过 keepalive 请求")
      assert.ok(global.localStorage.getItem("upup:pending:A:db"), "失败后应写入含 userId 的镜像键")

      // 另一种情况：dispose(false) 保留镜像，但 B 的 hydrate 也绝不读 A 的键
      const b = createRemoteStorage(fetchFn, "db", { userId: "B" })
      await b.hydrate()
      assert.equal(state.data.secret, undefined, "B 不应补传 A 的镜像数据")
      assert.equal(b.get("secret", null), null)
      assert.ok(global.localStorage.getItem("upup:pending:A:db"), "A 的镜像仍原封不动，等待 A 自己回来处理")

      // dispose(true) 清掉自己用户的镜像
      const a2 = createRemoteStorage(fetchFn, "db", { userId: "A" })
      a2.dispose(true)
      assert.equal(global.localStorage.getItem("upup:pending:A:db"), null, "dispose 应清 A 的镜像")
    } finally {
      console.warn = origWarn
    }
  })
})

test("旧镜像键 upup:pending:db 升级后被丢弃，不会被任何用户补传", async function () {
  await withLocalStorage(async function () {
    global.localStorage.setItem("upup:pending:db", JSON.stringify({ data: { legacy: 1 }, version: 1 }))
    let patches = 0
    const fetchFn = function (url, opts) {
      if (!opts || !opts.method || opts.method === "GET") {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: {}, version: 0 }) })
      }
      patches += 1
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: 1 }) })
    }
    const remote = createRemoteStorage(fetchFn, "db", { userId: "C" })
    await remote.hydrate()
    assert.equal(patches, 0, "旧键无 userId，不应补传")
    assert.equal(global.localStorage.getItem("upup:pending:db"), null, "旧键应被清理")
  })
})

test("hydrate 期间的新写入不会被入口旧快照回滚", async function () {
  const state = { data: { serverKey: "v1" }, version: 1 }
  let releaseGet = null
  const fetchFn = function (url, opts) {
    if (!opts || !opts.method || opts.method === "GET") {
      return new Promise(function (resolve) {
        releaseGet = function () {
          resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
        }
      })
    }
    const payload = JSON.parse(opts.body)
    state.data = Object.assign({}, payload.data)
    state.version += 1
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
  }
  const remote = createRemoteStorage(fetchFn, "db")
  const hydrating = remote.hydrate()
  await wait(50)
  assert.equal(typeof releaseGet, "function", "hydrate 应在等快照")
  remote.set("lateWrite", "keep-me")
  releaseGet()
  await hydrating
  assert.equal(remote.get("lateWrite", null), "keep-me", "hydrate 期间的新写入不能被回滚")
})

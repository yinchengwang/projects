"use strict"
/**
 * remote-storage 单元测试：冲突合并重试、hydrate 合并、卸载兜底。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const { createRemoteStorage, DEBOUNCE_MS } = require("../../shared/core/remote-storage.js")

/** 极简假 fetch：PATCH 第一次 409，GET 返回最新快照；记录请求。 */
function fakeFetch (state, hooks) {
  const calls = []
  return function (url, opts) {
    calls.push({ url: url, opts: opts || {} })
    if (hooks && hooks.onCall) hooks.onCall(calls.length, url, opts)
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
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

function wait (ms) { return new Promise(function (r) { setTimeout(r, ms) }) }

test("409 冲突后重新拉快照、合并本地改动并重试成功", async function () {
  const state = { data: { remoteKey: 1 }, version: 1 }
  const fetchFn = fakeFetch(state)
  const remote = createRemoteStorage(fetchFn, "db")
  await remote.hydrate()
  assert.equal(remote.get("remoteKey", null), 1)

  // 外部写入让服务端 version 前进，本地随后写 localKey
  state.version = 2  // 外部写入让服务端 version 前进，但快照内容与本地镜像不同
  remote.set("localKey", 42)
  await wait(DEBOUNCE_MS * 3 + 300)

  assert.equal(state.version, 3, "重试应成功写入")
  assert.equal(state.data.localKey, 42, "本地未同步键应覆盖合并")
  assert.equal(state.data.remoteKey, 1, "远端快照键应保留，不被本地旧镜像覆盖")
})

test("hydrate 前先 flush 未同步写，避免本地改动被快照覆盖", async function () {
  const state = { data: {}, version: 0 }
  const fetchFn = fakeFetch(state)
  const remote = createRemoteStorage(fetchFn, "db")
  remote.set("pending", 7)
  await remote.hydrate()
  assert.equal(state.data.pending, 7, "hydrate 前应把 pending 写落库")
  assert.equal(remote.get("pending", null), 7)
})

test("flush 常规 PATCH 不带 keepalive（避免 2MB body 超过配额）", async function () {
  const state = { data: {}, version: 0 }
  let seenOpts = null
  const fetchFn = function (url, opts) {
    if (opts) seenOpts = opts
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: 1 }) })
  }
  const remote = createRemoteStorage(fetchFn, "db")
  remote.set("a", 1)
  await remote.flush()
  assert.equal(seenOpts.keepalive, undefined, "常规写入不应带 keepalive")
  assert.equal(typeof window, "undefined", "Node 测试环境不应有 window")
})

test("in-flight PATCH 期间的新写入会在请求完成后自动重排", async function () {
  const state = { data: {}, version: 0 }
  let resolveFirst = null
  let call = 0
  const fetchFn = function (url, opts) {
    call += 1
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
    }
    const payload = JSON.parse(opts.body)
    if (call === 1) {
      // 第一个请求挂起，等测试放行；放行后写入旧快照（模拟迟到响应）。
      return new Promise(function (resolve) {
        resolveFirst = function () {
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
  const first = remote.flush()
  assert.ok(typeof resolveFirst === "function", "flush 应已发起第一个请求并挂起")
  // 请求在途时再写：不应丢失。
  remote.set("second", 2)
  resolveFirst()
  await first
  await wait(DEBOUNCE_MS * 2 + 200)
  assert.equal(state.data.second, 2, "in-flight 期间的写入必须被重排并落库")
  assert.equal(state.version, 2)
})

test("普通网络失败按有限次数退避重试", async function () {
  const state = { data: {}, version: 0 }
  let attempt = 0
  const fetchFn = function (url, opts) {
    if (!opts || !opts.method || opts.method === "GET") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: Object.assign({}, state.data), version: state.version }) })
    }
    attempt += 1
    if (attempt <= 2) return Promise.reject(new Error("断网"))
    const payload = JSON.parse(opts.body)
    state.data = Object.assign({}, payload.data)
    state.version += 1
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: state.version }) })
  }
  const remote = createRemoteStorage(fetchFn, "db")
  remote.set("k", 1)
  await wait(DEBOUNCE_MS * 4 + 400)
  assert.equal(attempt, 3, "失败两次后第三次应成功")
  assert.equal(state.data.k, 1)
})

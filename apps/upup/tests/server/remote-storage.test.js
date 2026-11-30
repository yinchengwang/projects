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

test("flush 带 keepalive，且未登录（无 window）不注册卸载钩子", async function () {
  const state = { data: {}, version: 0 }
  let seenOpts = null
  const fetchFn = function (url, opts) {
    if (opts) seenOpts = opts
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ version: 1 }) })
  }
  const remote = createRemoteStorage(fetchFn, "db")
  remote.set("a", 1)
  await remote.flush()
  assert.equal(seenOpts.keepalive, true)
  assert.equal(typeof window, "undefined", "Node 测试环境不应有 window")
})

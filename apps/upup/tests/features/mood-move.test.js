"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")

function fakeMood () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    getByDate: function (date) { return rows.find(function (r) { return r.date === date }) || null },
    upsertToday: function (payload) {
      const today = require("../../shared/core/date.js").todayStr()
      const found = rows.find(function (r) { return r.date === today })
      if (found) Object.assign(found, payload)
      else rows.push(Object.assign({ date: today }, payload))
    }
  }
}

test("同一 store 挂两个容器：一处选心情，另一处 refresh 后同一级 active", function () {
  const store = fakeMood()
  const bridge = harness.loadBrowser("shared/features/mood")
  const c1 = global.document.createElement("div")
  const c2 = global.document.createElement("div")
  const h1 = bridge.mount(c1, { store: store })
  const h2 = bridge.mount(c2, { store: store })

  const btn = collect(c1, "wb-mood")[2]
  btn.fire("click", { currentTarget: { dataset: { level: "3" } } })
  h2.refresh()
  const active = collect(c2, "wb-mood").filter(function (b) { return b.className.indexOf("is-active") >= 0 })
  assert.equal(active.length, 1)
  assert.equal(active[0].getAttribute("data-level"), "3")
})

function collect (node, cls) {
  const out = []
  ;(function walk (n) {
    const tokens = String(n.className || "").split(/\s+/)
    if (tokens.indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  })(node)
  return out
}

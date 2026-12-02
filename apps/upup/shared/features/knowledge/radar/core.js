"use strict"
/**
 * knowledge/radar/core.js —— 技术雷达逻辑核（零 DOM）
 *
 * 知识点来自 seed-data.RADAR_ITEMS，栈进度来自 quizzes.getProgress，
 * 差距来自 knowledge.getGaps；坐标算法调用 radar-layout.js 的纯函数
 * quadrantBubbles / stackPolygon / resolveCollisions。
 * 绘制组件在 client/ 下，core 不引用；browser.mount 注入 createRadar 工厂。
 */

const khStores = require("../../../knowledge/stores.js")
const seed = require("../../../knowledge/seed-data.js")
const khc = require("../../../knowledge/kh-constants.js")
const radarLayout = require("../../../knowledge/radar-layout.js")

/**
 * @param {{seedData?: object, quizStore?: object, knowledgeStore?: object,
 *          radarModule?: object, box?: object, mode?: string}} [opts]
 * @returns {{view: Function, mode: Function, pickQuadrant: Function, pickRing: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const seedData = options.seedData || seed
  const quizStore = options.quizStore || khStores.quizzes
  const knowledgeStore = options.knowledgeStore || khStores.knowledge
  const layout = options.radarModule || radarLayout
  const box = options.box || { width: 320, height: 320 }
  const state = {
    mode: options.mode || "quadrant",
    activeQuadrant: "",
    activeRing: ""
  }

  function buildItems () {
    return seedData.RADAR_ITEMS.map(function (it, i) {
      return {
        id: it.id,
        title: it.title,
        quadrant: it.quadrant,
        ring: it.ring,
        tags: (it.tags || []).slice(),
        recommend: (i % 4) + 1,
        desc: it.desc
      }
    })
  }

  function buildRows (items) {
    return khc.STACK_META.map(function (s) {
      const prog = quizStore.getProgress(s.key)
      const tagged = items.filter(function (it) { return (it.tags || []).indexOf(s.key) >= 0 })
      const percent = prog.total ? Math.round(prog.answered / prog.total * 100) : (tagged.length ? 20 : 0)
      return { key: s.key, label: s.label, color: s.color, percent: percent, total: prog.total, answered: prog.answered }
    })
  }

  function buildGaps () {
    const raw = knowledgeStore.getGaps()
    return Object.keys(raw).map(function (k) {
      const g = raw[k]
      const meta = khc.KNOWLEDGE_DOMAINS.filter(function (d) { return d.key === k })[0]
      const gap = Math.max(0, g.target - g.level)
      return {
        key: k,
        label: meta ? meta.label : k,
        color: meta ? meta.color : "#64748B",
        level: g.level,
        target: g.target,
        gap: gap,
        percent: g.target ? Math.min(100, Math.round(g.level / g.target * 100)) : 0,
        urgent: gap > 20,
        advice: gap > 20 ? "建议优先安排专项练习" : (gap > 0 ? "持续积累中" : "已达标")
      }
    }).sort(function (a, b) { return b.gap - a.gap })
  }

  function view () {
    const items = buildItems()
    const rows = buildRows(items)
    const gaps = buildGaps()
    let list = items
    if (state.activeQuadrant) list = list.filter(function (it) { return it.quadrant === state.activeQuadrant })
    if (state.activeRing) list = list.filter(function (it) { return it.ring === state.activeRing })
    const bubbles = layout.quadrantBubbles(items, box)
    const resolved = layout.resolveCollisions(bubbles.points, box)
    const polygon = layout.stackPolygon(rows, box)
    const chart = state.mode === "stack" ? polygon : bubbles
    const listRows = list.map(function (it) {
      const qm = layout.QUADRANT_META[it.quadrant]
      const rm = layout.RING_META[it.ring]
      return {
        id: it.id, title: it.title, desc: it.desc,
        quadrant: it.quadrant, quadrantLabel: qm.label, color: qm.color, ringLabel: rm.label
      }
    })

    return {
      mode: state.mode,
      items: items,
      rows: rows,
      gaps: gaps,
      list: listRows,
      quadrants: layout.QUADRANT_ORDER.slice(),
      rings: layout.RING_ORDER.slice(),
      activeQuadrant: state.activeQuadrant,
      activeRing: state.activeRing,
      stats: {
        items: items.length,
        stacks: rows.length,
        avgPercent: Math.round(rows.reduce(function (a, b) { return a + b.percent }, 0) / (rows.length || 1))
      },
      layout: Object.assign({}, chart, { points: state.mode === "stack" ? polygon.points : resolved })
    }
  }

  function mode (value) { state.mode = String(value || "quadrant"); return view() }
  function pickQuadrant (key) {
    state.activeQuadrant = state.activeQuadrant === key ? "" : String(key || "")
    return view()
  }
  function pickRing (key) {
    state.activeRing = state.activeRing === key ? "" : String(key || "")
    return view()
  }

  return { view: view, mode: mode, pickQuadrant: pickQuadrant, pickRing: pickRing, state: state }
}

module.exports = { create: create }

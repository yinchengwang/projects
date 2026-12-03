"use strict"
/**
 * 技术雷达 —— 知识点气泡图 / 技术栈雷达 / 能力差距
 */

const { withTheme } = require("../../../../../shared/core/with-theme.js")
const stores = require("../../../../../shared/knowledge/stores.js")
const khc = require("../../../../../shared/knowledge/kh-constants.js")
const seedData = require("../../../../../shared/knowledge/seed-data.js")
const radarLayout = require("../../../../../shared/knowledge/radar-layout.js")
const createRadar = require("../../../components/radar-chart.js")
const ui = require("../../../../../shared/ui.js")
const radarFeature = require("../../../../../shared/features/knowledge/radar/browser.js")
const syncTheme = require("../../../theme-bridge.js").syncTheme

const MODES = [
  { key: "quadrant", label: "知识点" },
  { key: "stack", label: "技术栈" },
  { key: "gap", label: "能力差距" }
]

module.exports = withTheme({
  data: {
    title: "技术雷达",
    mode: "quadrant",
    modes: MODES,
    items: [],
    rows: [],
    gaps: [],
    quadrants: radarLayout.QUADRANT_ORDER,
    rings: radarLayout.RING_ORDER,
    activeQuadrant: "",
    activeRing: "",
    list: [],
    stats: null
  },

  render: function (state) {
    // 三模式内容由 radar 功能类接管；页面只留容器节点。
    return ui.el("div", { class: "kh-page" }, [
      ui.el("div", { class: "kh-page-section", id: "kh-radar" })
    ])
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#kh-radar")
  },

  __assignData: function (patch) {
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({
      mode: vm.mode,
      items: vm.items,
      rows: vm.rows,
      gaps: vm.gaps,
      list: vm.list,
      activeQuadrant: vm.activeQuadrant,
      activeRing: vm.activeRing,
      stats: vm.stats
    })
  },

  /** 挂功能类；注入真实 Canvas 组件工厂 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = radarFeature.mount(box, {
      createRadar: createRadar.create,
      radarModule: radarLayout,
      isDark: !!this.data.isDark,
      onChanged: function () { /* 快照由事件薄包装或下轮 refresh 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === "function") f.unmount()
    })
    this.features = []
  },

  onMount: function (rootElement) {
    this.rootElement = rootElement || this.rootElement
    this.refresh()
    syncTheme(this)

    const originalSetData = this.setData
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      const self = this
      let remounting = false
      this.setData = function (patch) {
        originalSetData.call(self, patch)
        if (remounting) return
        if (self.features && self.features.length) {
          remounting = true
          try {
            self.__unmountFeatures()
            self.__mountFeatures(self.rootElement)
          } finally {
            remounting = false
          }
        }
      }
      this.__wrappedSetData = this.setData
      this.__wrappedOriginalSetData = originalSetData
    }
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
    if (this.__radar) {
      this.__radar.destroy()
      this.__radar = null
    }
  },

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const items = seedData.RADAR_ITEMS.map(function (it, i) {
      return {
        id: it.id,
        title: it.title,
        quadrant: it.quadrant,
        ring: it.ring,
        tags: it.tags || [],
        recommend: (i % 4) + 1,
        desc: it.desc
      }
    })

    const rows = khc.STACK_META.map(function (s) {
      const prog = stores.quizzes.getProgress(s.key)
      const items2 = items.filter(function (it) {
        return (it.tags || []).indexOf(s.key) >= 0
      })
      // 掌握度 = 已答题比例；若该栈无标签知识点，则用题库进度兜底
      const percent = prog.total ? Math.round(prog.answered / prog.total * 100) : (items2.length ? 20 : 0)
      return {
        key: s.key,
        label: s.label,
        color: s.color,
        percent: percent,
        total: prog.total,
        answered: prog.answered
      }
    })

    const gapRaw = stores.knowledge.getGaps()
    const gaps = Object.keys(gapRaw).map(function (k) {
      const g = gapRaw[k]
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

    const q = this.data.activeQuadrant
    const r = this.data.activeRing
    let list = items
    if (q) list = list.filter(function (it) { return it.quadrant === q })
    if (r) list = list.filter(function (it) { return it.ring === r })

    this.setData({
      items: items,
      rows: rows,
      gaps: gaps,
      stats: {
        items: items.length,
        stacks: rows.length,
        avgPercent: Math.round(rows.reduce(function (a, b) { return a + b.percent }, 0) / (rows.length || 1))
      },
      list: list.map(function (it) {
        const qm = radarLayout.QUADRANT_META[it.quadrant]
        const rm = radarLayout.RING_META[it.ring]
        return {
          id: it.id,
          title: it.title,
          desc: it.desc,
          quadrant: it.quadrant,
          quadrantLabel: qm.label,
          color: qm.color,
          ringLabel: rm.label
        }
      })
    })
  },

  onMode (e) {
    this.setData({ mode: e.currentTarget.dataset.mode })
  },

  onPickQuadrant (e) {
    const q = e.currentTarget.dataset.key
    this.setData({ activeQuadrant: this.data.activeQuadrant === q ? "" : q })
    this.refresh()
  },

  onPickRing (e) {
    const r = e.currentTarget.dataset.key
    this.setData({ activeRing: this.data.activeRing === r ? "" : r })
    this.refresh()
  },

  /** 画布挂进 DOM 后由 browser.js 调用 */
  attachCanvas () {
    if (this.__radar && this.__canvas) this.__radar.attachCanvas(this.__canvas)
  },

  onUnmount () {
    if (this.__radar) {
      this.__radar.destroy()
      this.__radar = null
    }
  },

  onShareAppMessage () {
    return { title: "Reading Radar · 技术雷达", path: "/knowledge/pages/knowledge/radar/index" }
  }
})

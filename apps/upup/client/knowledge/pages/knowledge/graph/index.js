"use strict"
/**
 * 知识图谱 —— Canvas 关系图 + 节点列表（点选 / 调级）
 *
 * 坐标算法在 shared/knowledge/graph-layout.js（纯函数，已有单测），
 * 本页只负责取数、把 canvas 交给组件、以及渲染节点列表与详情。
 */

const { withTheme } = require("../../../../../shared/core/with-theme.js")
const stores = require("../../../../../shared/knowledge/stores.js")
const khc = require("../../../../../shared/knowledge/kh-constants.js")
const graphLayout = require("../../../../../shared/knowledge/graph-layout.js")
const createGraph = require("../../../components/knowledge-graph.js")
const ui = require("../../../../../shared/ui.js")
const platform = require("../../../../../shared/platform.js")
const graphFeature = require("../../../../../shared/features/knowledge/graph/browser.js")
const syncTheme = require("../../../theme-bridge.js").syncTheme

module.exports = withTheme({
  data: {
    title: "知识图谱",
    nodes: [],
    links: [],
    list: [],
    domains: khc.KNOWLEDGE_DOMAINS,
    activeDomain: "",
    selectedId: "",
    selected: null,
    related: []
  },

  render: function (state) {
    // 关系图与节点列表由 graph 功能类接管；页面只留容器节点。
    // 原 render/renderDetail 保留为兼容旧断言的只读渲染方法。
    return ui.el("div", { class: "kh-page" }, [
      ui.el("div", { class: "kh-page-section", id: "kh-graph" })
    ])
  },

  /** 选中节点详情 */
  renderDetail: function (state) {
    const sel = state.selected
    const relatedRows = (state.related || []).map(function (r) {
      return ui.el("div", { class: "kh-list-row" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: r.name }),
          ui.el("div", { class: "kh-list-sub", text: r.dir + " · " + r.domain })
        ])
      ])
    })

    const plus = ui.el("button", { class: "kh-btn", text: "掌握度 +1", onclick: function () { this.onAdjust({ currentTarget: { dataset: { delta: "1" } } }) }.bind(this) })
    const minus = ui.el("button", { class: "kh-btn", text: "掌握度 -1", onclick: function () { this.onAdjust({ currentTarget: { dataset: { delta: "-1" } } }) }.bind(this) })
    const close = ui.el("button", { class: "kh-btn", text: "取消选中", onclick: function () { this.onClose() }.bind(this) })

    return ui.panel({
      title: sel.name + " · " + sel.domain,
      children: [
        ui.progressBar(sel.level * 25, { color: sel.color, label: "掌握度 " + sel.level + " / 4" }),
        ui.el("div", { class: "kh-list" }, relatedRows.length ? relatedRows : [ui.empty("没有关联节点", "这个节点是孤立的")]),
        ui.el("div", { class: "kh-actions" }, [minus, plus, close])
      ]
    })
  },

  /** 测试桩无 querySelector，取不到容器则返回 null */
  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#kh-graph")
  },

  /** 只写 data / state，不触发整树重绘 */
  __assignData: function (patch) {
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  /** 从功能核写回页面兼容快照 */
  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({
      nodes: stores.knowledge.getAll(),
      links: stores.knowledge.links,
      list: vm.list,
      selectedId: vm.selectedId,
      selected: vm.selected,
      related: vm.related
    })
  },

  /** 挂功能类；注入真实 Canvas 组件工厂 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = graphFeature.mount(box, {
      store: stores.knowledge,
      links: stores.knowledge.links,
      createGraph: createGraph.create,
      brand: this.data.brand || "#6366F1",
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
    if (this.__graph) {
      this.__graph.destroy()
      this.__graph = null
    }
  },

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const nodes = stores.knowledge.getAll()
    const links = stores.knowledge.links
    const domain = this.data.activeDomain
    const filtered = domain ? nodes.filter(function (n) { return n.domain === domain }) : nodes

    const rows = filtered.map(function (n) {
      return {
        id: n.id,
        name: n.name,
        domain: n.domain,
        level: n.level,
        color: graphLayout.domainColor(n.domain)
      }
    })

    this.setData({
      nodes: nodes,
      links: links,
      selectedId: this.data.selectedId,
      list: rows,
      selected: this.data.selectedId
        ? rows.filter(function (n) { return n.id === this.data.selectedId }, this)[0] || null
        : null
    })

    this.syncRelated()
  },

  /** 找出与选中节点有前置关系（双向）的节点 */
  syncRelated () {
    const id = this.data.selectedId
    if (!id) {
      this.setData({ related: [] })
      return
    }
    const related = []
    this.data.links.forEach(function (l) {
      if (l.source === id && l.target) related.push({ id: l.target, dir: "后续" })
      if (l.target === id && l.source) related.push({ id: l.source, dir: "前置" })
    })
    const nodes = this.data.nodes
    this.setData({
      related: related.map(function (r) {
        const n = nodes.filter(function (x) { return x.id === r.id })[0]
        return {
          id: r.id,
          name: n ? n.name : r.id,
          domain: n ? n.domain : "",
          dir: r.dir,
          color: n ? graphLayout.domainColor(n.domain) : "#64748B"
        }
      })
    })
  },

  onPickDomain (e) {
    const key = e.currentTarget.dataset.key
    this.setData({ activeDomain: this.data.activeDomain === key ? "" : key })
    this.refresh()
  },

  onSelect (e) {
    this.setData({ selectedId: e.currentTarget.dataset.id })
    this.refresh()
  },

  onAdjust (e) {
    const delta = Number(e.currentTarget.dataset.delta)
    const id = this.data.selectedId
    if (!id) return
    const n = stores.knowledge.find(id)
    if (!n) return
    stores.knowledge.updateNodeLevel(id, n.level + delta)
    this.refresh()
    platform.showToast({ title: "掌握度 " + stores.knowledge.find(id).level, icon: "none" })
  },

  onClose () {
    this.setData({ selectedId: "" })
    this.refresh()
  },

  /**
   * 画布挂进 DOM 后由 browser.js 调用 —— getBoundingClientRect 需要元素已在文档流中。
   */
  attachCanvas () {
    if (this.__graph && this.__canvas) this.__graph.attachCanvas(this.__canvas)
  },

  onUnmount () {
    if (this.__graph) {
      this.__graph.destroy()
      this.__graph = null
    }
  },

  onShareAppMessage () {
    return { title: "Reading Radar · 知识图谱", path: "/knowledge/pages/knowledge/graph/index" }
  }
})

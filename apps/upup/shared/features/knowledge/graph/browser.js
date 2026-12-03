"use strict"
/**
 * knowledge/graph/browser.js —— 知识图谱浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/knowledge/graph/index.js:31-108，
 * class 名逐字保留（kh-page / kh-chip / kh-canvas / kh-canvas-wrap /
 * kh-list-row / kh-row-btn / kh-dot / kh-list-main / kh-list-title / kh-list-sub /
 * kh-actions / kh-btn / progress）。
 *
 * 绘制组件 client/knowledge/components/knowledge-graph.js 在 client/ 下，
 * 功能类不能 require；mount 通过 opts.createGraph 注入工厂（浏览器侧由页面传入）。
 * 工厂只需 .create(config) → {attachCanvas, destroy}。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const khStores = require("../../../knowledge/stores.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, links?: Array, layout?: object, createGraph?: Function,
 *          brand?: string, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const store = options.store || khStores.knowledge
  const links = options.links || store.links || khStores.knowledge.links || []
  const core = createCore({ store: store, links: links, layout: options.layout })
  let destroyed = false
  let graph = null

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    const domainChips = vm.domains.map(function (d) {
      const button = ui.el("button", {
        class: "kh-chip" + (vm.activeDomain === d.key ? " is-active" : ""),
        text: d.label,
        "data-color": d.color,
        onclick: function () {
          core.filter(vm.activeDomain === d.key ? "" : d.key)
          commit(core.view())
        }
      })
      return button
    })

    const canvas = ui.el("canvas", { class: "kh-canvas" })
    if (options.createGraph) {
      if (graph && graph.destroy) graph.destroy()
      graph = options.createGraph({
        // 真实 knowledge-graph 组件会再调 graph-layout.layout()，只认 {source,target}。
        // 因此 nodes/links 必须传原始节点与边；points/edges 仅供测试与调试。
        nodes: store.getAll(),
        links: links,
        points: vm.layout.points,
        edges: vm.layout.edges,
        selectedId: vm.selectedId,
        brand: options.brand || "#6366F1"
      })
      // attachCanvas 不能在这里调：组件第一步 getBoundingClientRect()，
      // 画布还没进 DOM 时宽高为 0，它会直接 return —— 之后也不会重试。
      // 统一放到 container.appendChild(page) 之后（见函数末尾）。
    }

    const rows = vm.list.map(function (n) {
      const button = ui.el("button", { class: "kh-list-row kh-row-btn" }, [
        ui.el("span", { class: "kh-dot", "data-color": n.color }),
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: n.name }),
          ui.el("div", { class: "kh-list-sub", text: n.domain + " · 掌握度 " + n.level })
        ])
      ])
      button.addEventListener("click", function () { commit(core.select(n.id)) })
      return button
    })

    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "知识图谱", sub: "点节点看前置与后续，可调掌握度" }))
    page.appendChild(ui.panel({
      title: "关系图",
      children: [ui.el("div", { class: "kh-canvas-wrap" }, [canvas])]
    }))
    page.appendChild(ui.panel({
      title: "节点 · " + vm.list.length + " 个",
      children: [ui.el("div", { class: "kh-chips" }, domainChips), ui.el("div", { class: "kh-list" }, rows)]
    }))

    if (vm.selected) {
      const relatedRows = vm.related.map(function (r) {
        return ui.el("div", { class: "kh-list-row" }, [
          ui.el("div", { class: "kh-list-main" }, [
            ui.el("div", { class: "kh-list-title", text: r.name }),
            ui.el("div", { class: "kh-list-sub", text: r.dir + " · " + r.domain })
          ])
        ])
      })
      page.appendChild(ui.panel({
        title: vm.selected.name + " · " + vm.selected.domain,
        children: [
          ui.progressBar(vm.selected.level * 25, { color: vm.selected.color, label: "掌握度 " + vm.selected.level + " / 4" }),
          ui.el("div", { class: "kh-list" }, relatedRows.length ? relatedRows : [ui.empty("没有关联节点", "这个节点是孤立的")]),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", {
              class: "kh-btn", text: "掌握度 -1",
              onclick: function () { commit(core.adjust(-1)) }
            }),
            ui.el("button", {
              class: "kh-btn", text: "掌握度 +1",
              onclick: function () { commit(core.adjust(1)) }
            }),
            ui.el("button", { class: "kh-btn", text: "取消选中", onclick: function () { commit(core.close()) } })
          ])
        ]
      }))
    }

    container.appendChild(page)
    // 画布进 DOM 后再绑定 —— 组件 attachCanvas 第一步量尺寸，元素不在文档流里就是 0
    if (graph && graph.attachCanvas) graph.attachCanvas(canvas)
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () {
      destroyed = true
      if (graph && graph.destroy) graph.destroy()
      graph = null
      clearChildren(container)
    },
    core: core
  }
}

module.exports = { mount: mount }

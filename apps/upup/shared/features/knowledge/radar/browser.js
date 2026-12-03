"use strict"
/**
 * knowledge/radar/browser.js —— 技术雷达浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/knowledge/radar/index.js:37-125，
 * class 名逐字保留（kh-page / kh-tabs / kh-tab / kh-canvas / kh-canvas-wrap /
 * kh-list-row / kh-list-main / kh-list-title / kh-list-sub / kh-chip / progress / stat-grid）。
 *
 * 绘制组件 client/knowledge/components/radar-chart.js 在 client/ 下不能 require，
 * mount 通过 opts.createRadar 注入工厂：.create(config) → {attachCanvas, destroy}。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
// QUADRANT_META 是 shared/ 下的常量层：browser 直接取，不从注入的布局模块读。
// core 的 radarModule 注入语义保持不变（仅用于控制布局算法）。
const radarLayoutMeta = require("../../../knowledge/radar-layout.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{seedData?: object, quizStore?: object, knowledgeStore?: object, radarModule?: object,
 *          box?: object, createRadar?: Function, isDark?: boolean, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    seedData: options.seedData, quizStore: options.quizStore, knowledgeStore: options.knowledgeStore,
    radarModule: options.radarModule, box: options.box
  })
  let destroyed = false
  let chart = null

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  /**
   * 画布进 DOM 后再交给组件 —— 组件 attachCanvas 第一步 getBoundingClientRect()，
   * 元素不在文档流里时宽高为 0，它会直接 return 且不会重试。
   * @param {object} canvas 已挂进容器的 canvas 节点
   */
  function attachChart (canvas) {
    if (chart && chart.attachCanvas) chart.attachCanvas(canvas)
  }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    const tabs = [
      { key: "quadrant", label: "知识点" },
      { key: "stack", label: "技术栈" },
      { key: "gap", label: "能力差距" }
    ].map(function (m) {
      return ui.el("button", {
        class: "kh-tab" + (vm.mode === m.key ? " is-active" : ""), text: m.label,
        onclick: function () { commit(core.mode(m.key)) }
      })
    })
    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "技术雷达", sub: "知识点分布、技术栈掌握度与能力差距" }))
    page.appendChild(ui.el("div", { class: "kh-tabs" }, tabs))

    if (vm.mode === "gap") {
      const gapRows = vm.gaps.map(function (g) {
        return ui.el("div", { class: "kh-list-row" }, [
          ui.el("div", { class: "kh-list-main" }, [
            ui.el("div", { class: "kh-list-title", text: g.label }),
            ui.progressBar(g.percent, { color: g.color })
          ]),
          ui.el("span", { class: "kh-list-sub", text: g.level + " / " + g.target + " · " + g.advice })
        ])
      })
      page.appendChild(ui.panel({ title: "能力差距", children: gapRows.length ? gapRows : [ui.empty("暂无差距数据", "先去知识图谱打分")] }))
      container.appendChild(page)
      return
    }

    const canvas = ui.el("canvas", { class: "kh-canvas" })
    if (options.createRadar) {
      if (chart && chart.destroy) chart.destroy()
      chart = options.createRadar({
        mode: vm.mode === "stack" ? "stack" : "quadrant",
        items: vm.items,
        rows: vm.rows,
        isDark: !!options.isDark,
        layout: vm.layout
      })
      // attachCanvas 必须等画布进 DOM —— 组件第一步量尺寸，宽高为 0 就直接 return。
    }
    page.appendChild(ui.panel({
      title: vm.mode === "stack" ? "技术栈掌握度" : "知识点分布",
      children: [ui.el("div", { class: "kh-canvas-wrap" }, [canvas])]
    }))

    if (vm.mode === "stack") {
      page.appendChild(ui.panel({
        title: "7 个技术栈",
        children: vm.rows.map(function (r) {
          return ui.el("div", { class: "kh-list-row" }, [
            ui.el("div", { class: "kh-list-main" }, [
              ui.el("div", { class: "kh-list-title", text: r.label }),
              ui.progressBar(r.percent, { color: r.color })
            ]),
            ui.el("span", { class: "kh-list-sub", text: r.answered + " / " + r.total })
          ])
        })
      }))
      container.appendChild(page)
      attachChart(canvas)
      return
    }

    const quadrantChips = vm.quadrants.map(function (key) {
      const meta = radarLayoutMeta.QUADRANT_META[key]
      const button = ui.el("button", {
        class: "kh-chip" + (vm.activeQuadrant === key ? " is-active" : ""),
        text: meta.label,
        "data-color": meta.color,
        onclick: function () { commit(core.pickQuadrant(key)) }
      })
      return button
    })
    const listRows = vm.list.map(function (it) {
      return ui.el("div", { class: "kh-list-row" }, [
        ui.el("span", { class: "kh-dot", "data-color": it.color }),
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: it.title }),
          ui.el("div", { class: "kh-list-sub", text: it.quadrantLabel + " · " + it.ringLabel + " · " + it.desc })
        ])
      ])
    })
    page.appendChild(ui.panel({
      title: "知识点 · " + vm.list.length + " 个",
      children: [ui.el("div", { class: "kh-chips" }, quadrantChips), ui.el("div", { class: "kh-list" }, listRows)]
    }))
    container.appendChild(page)
    attachChart(canvas)
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () {
      destroyed = true
      if (chart && chart.destroy) chart.destroy()
      chart = null
      clearChildren(container)
    },
    core: core
  }
}

module.exports = { mount: mount }

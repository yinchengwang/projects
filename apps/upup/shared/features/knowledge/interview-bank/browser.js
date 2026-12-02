"use strict"
/**
 * knowledge/interview-bank/browser.js —— 面试题库浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/interview/bank/index.js:35-125，
 * class 名逐字保留（kh-page / kh-tabs / kh-tab / kh-chip / kh-input /
 * kh-list-row / kh-row-btn / kh-list-main / kh-list-title / kh-list-sub /
 * kh-quiz-meta / kh-actions / kh-btn / empty / pill）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, seedData?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, seedData: options.seedData })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    const bankTabs = vm.banks.map(function (b) {
      return ui.el("button", {
        class: "kh-tab" + (vm.bank === b.key ? " is-active" : ""), text: b.label,
        onclick: function () { commit(core.switchBank(b.key)) }
      })
    })
    page.appendChild(ui.pageHead({
      eyebrow: "Reading Radar", title: "面试题库", sub: "算法与后端两类，共 " + vm.list.length + " 题"
    }))
    page.appendChild(ui.el("div", { class: "kh-tabs" }, bankTabs))

    const categoryChips = vm.categories.map(function (cat) {
      return ui.el("button", {
        class: "kh-chip" + (vm.category === cat ? " is-active" : ""), text: cat,
        onclick: function () { commit(core.pickCategory(cat)) }
      })
    })
    const search = ui.el("input", { class: "kh-input", type: "search", placeholder: "搜索题目" })
    search.value = vm.query
    search.addEventListener("input", function (e) { commit(core.search(e.target.value)) })
    const bookmarkToggle = ui.el("button", {
      class: "kh-btn" + (vm.showBookmarks ? " primary" : ""),
      text: "只看收藏（" + vm.bookmarkCount + "）",
      onclick: function () { commit(core.showBookmarks(!vm.showBookmarks)) }
    })
    const rows = vm.list.map(function (q) {
      const button = ui.el("button", { class: "kh-list-row kh-row-btn" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: q.question }),
          ui.el("div", { class: "kh-list-sub", text: q.category + " · " + q.difficulty + (q.viewed ? " · 已读" : "") })
        ]),
        q.bookmarked ? ui.pill("已收藏", "warn") : ui.pill("未收藏")
      ])
      button.addEventListener("click", function () { commit(core.open(q.id)) })
      return button
    })
    page.appendChild(ui.panel({
      title: "题目列表 · 已浏览 " + vm.viewedCount + " 题",
      children: [
        ui.el("div", { class: "kh-chips" }, categoryChips),
        search,
        ui.el("div", { class: "kh-actions" }, [bookmarkToggle]),
        ui.el("div", { class: "kh-list" }, rows.length ? rows : [ui.empty("没有匹配的题目", "清空搜索或切换分类")])
      ]
    }))

    if (vm.current) {
      const cur = vm.current
      page.appendChild(ui.panel({
        title: cur.question,
        children: [
          ui.el("div", { class: "kh-quiz-meta" }, [
            ui.pill(cur.category, "accent"),
            ui.pill(cur.difficulty, "warn")
          ]),
          ui.el("p", { class: "kh-list-sub", text: "答案见页面 Markdown 渲染" }),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", {
              class: "kh-btn" + (cur.bookmarked ? " primary" : ""),
              text: cur.bookmarked ? "取消收藏" : "收藏",
              onclick: function () { commit(core.toggleBookmark(cur.id)) }
            }),
            ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { commit(core.close()) } })
          ])
        ]
      }))
    }

    container.appendChild(page)
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }

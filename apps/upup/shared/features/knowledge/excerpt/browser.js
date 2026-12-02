"use strict"
/**
 * knowledge/excerpt/browser.js —— 摘抄管理浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/knowledge/excerpt/index.js:30-144，
 * class 名逐字保留（kh-page / kh-chip / kh-input / kh-list-row / kh-row-btn /
 * kh-list-main / kh-list-title / kh-list-sub / kh-quiz-stem / reason / kh-form /
 * kh-actions / kh-btn / kh-textarea / stat-grid / empty / pill）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const platform = require("../../../platform.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false
  let selectedId = ""
  let showAdd = false
  const form = { content: "", book: "", tags: "", note: "" }

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    const stats = vm.stats
    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "摘抄管理", sub: "书籍摘录、收藏与状态流转" }))
    page.appendChild(ui.statGrid([
      { label: "全部", value: String(stats.total) },
      { label: "已收藏", value: String(stats.favorites) },
      { label: "在读", value: String(stats.reading) },
      { label: "精读", value: String(stats.mastered) }
    ]))

    const bookChips = vm.books.map(function (book) {
      const button = ui.el("button", {
        class: "kh-chip" + (vm.filterBook === book ? " is-active" : ""), text: book,
        onclick: function () {
          core.filterBook(vm.filterBook === book ? "" : book)
          commit(core.view())
        }
      })
      return button
    })
    const search = ui.el("input", { class: "kh-input", type: "search", placeholder: "搜索内容或书名" })
    search.value = vm.query
    search.addEventListener("input", function (event) {
      core.search(event && event.target ? event.target.value : "")
      commit(core.view())
    })

    const rows = vm.items.map(function (item) {
      const button = ui.el("button", { class: "kh-list-row kh-row-btn" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: item.content }),
          ui.el("div", { class: "kh-list-sub", text: (item.book || "未归类") + " · " + item.statusLabel + " · " + item.date })
        ]),
        item.favorite ? ui.pill("已收藏", "warn") : ui.pill(item.statusLabel, "accent")
      ])
      button.addEventListener("click", function () { selectedId = item.id; refresh() })
      return button
    })
    page.appendChild(ui.panel({
      title: "摘抄 · " + vm.items.length + " 条",
      children: [
        ui.el("div", { class: "kh-chips" }, bookChips),
        search,
        ui.el("div", { class: "kh-list" }, rows.length ? rows : [ui.empty("没有匹配的摘抄", "换个书名或清空搜索")]),
        ui.el("div", { class: "kh-actions" }, [
          ui.el("button", {
            class: "kh-btn primary", text: "新增摘抄",
            onclick: function () { showAdd = true; refresh() }
          })
        ])
      ]
    }))

    // 详情：找到当前选中记录（core 不持有 selected，这里用 vm.items 里 favorite/status 变化后的同名项）
    if (selectedId) {
      const found = vm.items.filter(function (i) { return i.id === selectedId })[0]
      if (found) {
        const fav = ui.el("button", {
          class: "kh-btn" + (found.favorite ? " primary" : ""),
          text: found.favorite ? "取消收藏" : "收藏",
          onclick: function () { commit(core.toggleFavorite(found.id)) }
        })
        const cycle = ui.el("button", {
          class: "kh-btn", text: "切换状态（当前：" + found.statusLabel + "）",
          onclick: function () { commit(core.cycleStatus(found.id)) }
        })
        const copy = ui.el("button", {
          class: "kh-btn", text: "复制",
          onclick: function () {
            platform.setClipboardData({ data: found.content }).then(function () {
              platform.showToast({ title: "已复制", icon: "none" })
            })
          }
        })
        const del = ui.el("button", {
          class: "kh-btn danger", text: "删除",
          onclick: function () {
            platform.showModal({ title: "删除摘抄", content: "确定删除这条摘抄？" }).then(function (res) {
              if (!res || !res.confirm) return
              selectedId = ""
              commit(core.remove(found.id))
            })
          }
        })
        const close = ui.el("button", {
          class: "kh-btn", text: "关闭",
          onclick: function () { selectedId = ""; refresh() }
        })
        const detailChildren = [
          ui.el("p", { class: "kh-quiz-stem", text: found.content })
        ]
        if (found.note) detailChildren.push(ui.el("p", { class: "reason", text: "笔记：" + found.note }))
        detailChildren.push(ui.el("div", { class: "kh-actions" }, [fav, cycle, copy, del, close]))
        page.appendChild(ui.panel({ title: found.book || "未归类", children: detailChildren }))
      }
    }

    if (showAdd) {
      const fields = [
        { key: "content", label: "摘抄内容", long: true },
        { key: "book", label: "书名" },
        { key: "tags", label: "标签（逗号分隔）" },
        { key: "note", label: "笔记" }
      ]
      const inputs = fields.map(function (f) {
        const node = f.long
          ? ui.el("textarea", { class: "kh-textarea", placeholder: f.label })
          : ui.el("input", { class: "kh-input", placeholder: f.label })
        node.value = form[f.key]
        node.addEventListener("input", function (event) { form[f.key] = event && event.target ? event.target.value : "" })
        return node
      })
      page.appendChild(ui.panel({
        title: "新增摘抄",
        children: [
          ui.el("div", { class: "kh-form" }, inputs),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "取消", onclick: function () { showAdd = false; refresh() } }),
            ui.el("button", {
              class: "kh-btn primary", text: "保存",
              onclick: function () {
                if (!form.content.trim()) {
                  platform.showToast({ title: "请填写摘抄内容", icon: "none" })
                  return
                }
                showAdd = false
                commit(core.add({
                  content: form.content, book: form.book,
                  tags: form.tags.split(",").map(function (t) { return t.trim() }).filter(Boolean),
                  note: form.note
                }))
                form.content = ""; form.book = ""; form.tags = ""; form.note = ""
              }
            })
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

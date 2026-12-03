"use strict"
/**
 * 摘抄管理 —— 搜索 / 按书籍·标签筛选 / 收藏 / 状态流转
 */

const { withTheme } = require("../../../../../shared/core/with-theme.js")
const stores = require("../../../../../shared/knowledge/stores.js")
const khc = require("../../../../../shared/knowledge/kh-constants.js")
const date = require("../../../../../shared/core/date.js")
const ui = require("../../../../../shared/ui.js")
const platform = require("../../../../../shared/platform.js")
const syncTheme = require("../../../theme-bridge.js").syncTheme
const excerptFeature = require("../../../../../shared/features/knowledge/excerpt/browser.js")

module.exports = withTheme({
  data: {
    title: "摘抄管理",
    statuses: khc.EXCERPT_STATUS,
    query: "",
    filterBook: "",
    filterTag: "",
    books: [],
    tags: [],
    list: [],
    stats: null,
    current: null,
    showAdd: false,
    form: { content: "", book: "", tags: "", note: "" }
  },

  render: function (state) {
    // 摘抄列表与表单由 excerpt 功能类接管；页面只留容器节点。
    return ui.el("div", { class: "kh-page" }, [
      ui.el("div", { class: "kh-page-section", id: "kh-excerpt" })
    ])
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#kh-excerpt")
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
      books: vm.books,
      tags: vm.tags,
      stats: vm.stats,
      query: vm.query,
      filterBook: vm.filterBook,
      filterTag: vm.filterTag,
      list: vm.items
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = excerptFeature.mount(box, {
      store: stores.excerpts,
      onChanged: function () { /* 快照由薄包装或下轮 refresh 同步 */ }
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
  },

  /** 详情 */
  renderDetail: function (state) {
    const c = state.current
    const fav = ui.el("button", {
      class: "kh-btn" + (c.favorite ? " primary" : ""),
      text: c.favorite ? "取消收藏" : "收藏",
      onclick: function () { this.onToggleFav({ currentTarget: { dataset: { id: c.id } } }) }.bind(this)
    })
    const cycle = ui.el("button", {
      class: "kh-btn",
      text: "切换状态（当前：" + c.statusLabel + "）",
      onclick: function () { this.onCycleStatus({ currentTarget: { dataset: { id: c.id } } }) }.bind(this)
    })
    const copy = ui.el("button", { class: "kh-btn", text: "复制", onclick: function () { this.onCopy() }.bind(this) })
    const del = ui.el("button", { class: "kh-btn danger", text: "删除", onclick: function () { this.onDelete({ currentTarget: { dataset: { id: c.id } } }) }.bind(this) })
    const close = ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { this.onClose() }.bind(this) })

    return ui.panel({
      title: c.book || "未归类",
      children: [
        ui.el("p", { class: "kh-quiz-stem", text: c.content }),
        c.note ? ui.el("p", { class: "reason", text: "笔记：" + c.note }) : null,
        ui.el("div", { class: "kh-actions" }, [fav, cycle, copy, del, close])
      ].filter(Boolean)
    })
  },

  /** 新增表单 */
  renderAddForm: function (state) {
    const form = state.form || { content: "", book: "", tags: "", note: "" }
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
      node.value = form[f.key] || ""
      node.addEventListener("input", function (event) {
        this.onAddInput({ currentTarget: { dataset: { field: f.key } }, detail: { value: event.target.value } })
      }.bind(this))
      return node
    })

    const actions = [
      ui.el("button", { class: "kh-btn", text: "取消", onclick: function () { this.onCloseAdd() }.bind(this) }),
      ui.el("button", { class: "kh-btn primary", text: "保存", onclick: function () { this.onSave() }.bind(this) })
    ]

    return ui.panel({ title: "新增摘抄", children: [ui.el("div", { class: "kh-form" }, inputs), ui.el("div", { class: "kh-actions" }, actions)] })
  },

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const der = stores.excerpts.derive()
    const all = stores.excerpts.getAll()
    const q = (this.data.query || "").trim().toLowerCase()
    const fb = this.data.filterBook
    const ft = this.data.filterTag

    let list = all
    if (fb) list = list.filter(function (e) { return e.book === fb })
    if (ft) list = list.filter(function (e) { return (e.tags || []).indexOf(ft) >= 0 })
    if (q) {
      list = list.filter(function (e) {
        return (e.content || "").toLowerCase().indexOf(q) >= 0 ||
          (e.book || "").toLowerCase().indexOf(q) >= 0
      })
    }

    const keep = this.data.current ? stores.excerpts.find(this.data.current.id) : null

    this.setData({
      books: der.books,
      tags: der.tags,
      stats: der.stats,
      list: list.map(function (e) {
        const meta = khc.excerptStatus(e.status)
        return {
          id: e.id,
          content: e.content,
          book: e.book,
          note: e.note,
          favorite: e.favorite,
          status: e.status,
          statusLabel: meta.label,
          statusColor: meta.color,
          tags: e.tags || [],
          date: date.formatRelative(e.createdAt)
        }
      }),
      current: keep ? this.toDetail(keep) : null
    })
  },

  toDetail (e) {
    const meta = khc.excerptStatus(e.status)
    return {
      id: e.id,
      content: e.content,
      book: e.book,
      note: e.note,
      favorite: e.favorite,
      status: e.status,
      statusLabel: meta.label,
      statusColor: meta.color,
      tags: e.tags || [],
      date: e.createdAt ? e.createdAt.slice(0, 10) : ""
    }
  },

  onSearch (e) {
    this.setData({ query: e.detail.value })
    this.refresh()
  },

  onPickBook (e) {
    const b = e.currentTarget.dataset.book
    this.setData({ filterBook: this.data.filterBook === b ? "" : b })
    this.refresh()
  },

  onPickTag (e) {
    const t = e.currentTarget.dataset.tag
    this.setData({ filterTag: this.data.filterTag === t ? "" : t })
    this.refresh()
  },

  onOpen (e) {
    const ex = stores.excerpts.find(e.currentTarget.dataset.id)
    if (ex) this.setData({ current: this.toDetail(ex) })
  },

  onClose () {
    this.setData({ current: null })
  },

  onToggleFav (e) {
    const id = (e.currentTarget.dataset.id) || (this.data.current && this.data.current.id)
    if (!id) return
    stores.excerpts.toggleFavorite(id)
    this.refresh()
  },

  onCycleStatus (e) {
    const id = (e.currentTarget.dataset.id) || (this.data.current && this.data.current.id)
    if (!id) return
    const cur = stores.excerpts.find(id)
    const keys = khc.EXCERPT_STATUS.map(function (s) { return s.key })
    const next = keys[(keys.indexOf(cur.status) + 1) % keys.length]
    stores.excerpts.setStatus(id, next)
    this.refresh()
  },

  onCopy () {
    const c = this.data.current
    if (!c) return
    platform.setClipboardData({ data: c.content }).then(function () {
      platform.showToast({ title: "已复制", icon: "none" })
    })
  },

  onDelete (e) {
    const id = (e.currentTarget.dataset.id) || (this.data.current && this.data.current.id)
    if (!id) return
    const self = this
    platform.showModal({
      title: "删除摘抄",
      content: "确定删除这条摘抄？"
    }).then(function (res) {
      if (!res.confirm) return
      stores.excerpts.remove(id)
      self.setData({ current: null })
      self.refresh()
    })
  },

  // ---- 新增 ----
  onOpenAdd () {
    this.setData({ showAdd: true, form: { content: "", book: "", tags: "", note: "" } })
  },

  onCloseAdd () {
    this.setData({ showAdd: false })
  },

  onAddInput (e) {
    const patch = {}
    patch["form." + e.currentTarget.dataset.field] = e.detail.value
    this.setData(patch)
  },

  onSave () {
    const f = this.data.form
    if (!f.content.trim()) {
      platform.showToast({ title: "请填写摘抄内容", icon: "none" })
      return
    }
    stores.excerpts.addExcerpt({
      content: f.content.trim(),
      book: f.book.trim(),
      tags: f.tags.split(",").map(function (t) { return t.trim() }).filter(Boolean),
      note: f.note.trim(),
      status: "reading"
    })
    this.setData({ showAdd: false })
    this.refresh()
    platform.showToast({ title: "已添加", icon: "none" })
  },

  onShareAppMessage () {
    return { title: "Reading Radar · 摘抄管理", path: "/knowledge/pages/knowledge/excerpt/index" }
  }
})

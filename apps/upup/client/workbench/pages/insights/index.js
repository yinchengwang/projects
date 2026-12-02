/**
 * 闪念
 *
 * 顶部一行快速输入（回车即存），下方时间线。
 * 排序：置顶优先 → 未归档优先 → 创建时间倒序。
 *
 * B1 Task 10：列表渲染交给 shared/features/insights/browser.js；页面保留
 * 编辑面板与全部事件方法（兼容薄包装），继续产出 setData 快照字段。
 */

const { withTheme } = require('../../../../shared/core/with-theme.js')
const stores = require('../../../../shared/workbench/stores.js')
const dateUtil = require('../../../../shared/core/date.js')
const ui = require('../../../../shared/ui.js')
const platform = require('../../../../shared/platform.js')
const insightsCore = require('../../../../shared/features/insights/core.js')
const insightsFeature = require('../../../../shared/features/insights/browser.js')

module.exports = withTheme({
  data: {
    title: '闪念',
    quickText: '',
    items: [],
    count: 0,
    pinnedCount: 0,

    editing: false,
    insightId: '',
    formContent: '',
    formTags: '',
    formPinned: false,
    formArchived: false
  },

  render: function (state) {
    const children = [ui.el('div', { class: 'wb-page-section', id: 'wb-insights' })]
    if (state.editing) {
      const textarea = ui.el('textarea', { class: 'wb-textarea' })
      textarea.value = state.formContent || ''
      textarea.addEventListener('input', function (e) { this.onFormContent({ detail: { value: e.target.value } }) }.bind(this))
      const tagInput = ui.el('input', { class: 'wb-input', value: state.formTags || '', placeholder: '标签，逗号分隔' })
      tagInput.addEventListener('input', function (e) { this.onFormTags({ detail: { value: e.target.value } }) }.bind(this))
      children.push(ui.panel({ title: '编辑闪念', children: [textarea, tagInput,
        ui.el('button', { class: 'btn primary', text: '保存', onclick: this.onSave.bind(this) }),
        ui.el('button', { class: 'btn danger', text: '删除', onclick: this.onDelete.bind(this) }),
        ui.el('button', { class: 'btn', text: '关闭', onclick: this.onClosePanel.bind(this) })
      ] }))
    }
    return ui.el('div', { class: 'wb-page wb-insights' }, children)
  },

  __insightsCore: function () {
    if (!this.__core) this.__core = insightsCore.create({ store: stores.insights })
    return this.__core
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return root.querySelector('#wb-insights')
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
      items: vm.items.map(function (item) {
        return {
          id: item.id,
          content: item.content,
          tags: item.tags,
          pinned: item.pinned,
          archived: item.archived,
          time: item.time
        }
      }),
      count: vm.count,
      pinnedCount: vm.pinnedCount
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = insightsFeature.mount(box, {
      onChanged: function () { /* 兼容快照由薄包装或下轮 refresh 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === 'function') f.unmount()
    })
    this.features = []
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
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
    this.refresh()
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const list = stores.insights.getAll().slice()

    list.sort(function (a, b) {
      if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1
      if (!!a.archived !== !!b.archived) return a.archived ? 1 : -1
      return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
    })

    const items = list.map(function (i) {
      return {
        id: i.id,
        content: i.content,
        tags: i.tags || [],
        pinned: !!i.pinned,
        archived: !!i.archived,
        time: dateUtil.formatRelative(i.createdAt)
      }
    })

    this.setData({
      items: items,
      count: items.length,
      pinnedCount: items.filter(function (i) { return i.pinned }).length
    })
  },

  // ==================== 快速输入 ====================

  onQuickInput (e) {
    this.setData({ quickText: e.detail.value })
  },

  onQuickAdd () {
    const text = String(this.data.quickText || '').trim()
    if (!text) {
      platform.showToast({ title: '写点什么', icon: 'none' })
      return
    }
    this.__insightsCore().add({ content: text, tags: [] })
    this.setData({ quickText: '' })
    this.refresh()
    platform.showToast({ title: '已记下', icon: 'success' })
  },

  // ==================== 长按操作 ====================

  onLongPress (e) {
    const id = e.currentTarget.dataset.id
    const item = this.__insightsCore().find(id)
    if (!item) return Promise.resolve(null)

    const self = this
    return platform.showActionSheet({
      itemList: [
        item.pinned ? '取消置顶' : '置顶',
        item.archived ? '取消归档' : '归档',
        '删除'
      ]
    }).then(function (res) {
      if (!res) return null
      if (res.tapIndex === 0) {
        stores.insights.update(id, { pinned: !item.pinned })
        self.refresh()
        return null
      }
      if (res.tapIndex === 1) {
        stores.insights.update(id, { archived: !item.archived })
        self.refresh()
        return null
      }
      if (res.tapIndex !== 2) return null
      return platform.showModal({
        title: '删除这条闪念？',
        content: '删除后无法恢复。',
        confirmText: '删除',
        confirmColor: '#E5484D'
      }).then(function (m) {
        if (!m || !m.confirm) return null
        self.__insightsCore().remove(id)
        self.refresh()
        platform.showToast({ title: '已删除', icon: 'success' })
        return null
      })
    })
  },

  // ==================== 编辑面板 ====================

  onOpen (e) {
    const item = this.__insightsCore().find(e.currentTarget.dataset.id)
    if (!item) return
    this.setData({
      editing: true,
      insightId: item.id,
      formContent: item.content,
      formTags: (item.tags || []).join(', '),
      formPinned: !!item.pinned,
      formArchived: !!item.archived
    })
  },

  onClosePanel () {
    this.setData({ editing: false })
  },

  onFormContent (e) { this.setData({ formContent: e.detail.value }) },
  onFormTags (e) { this.setData({ formTags: e.detail.value }) },

  onTogglePinned () {
    this.setData({ formPinned: !this.data.formPinned })
  },

  onToggleArchived () {
    this.setData({ formArchived: !this.data.formArchived })
  },

  onSave () {
    const content = String(this.data.formContent || '').trim()
    if (!content) {
      platform.showToast({ title: '内容不能为空', icon: 'none' })
      return
    }

    const tags = String(this.data.formTags || '')
      .split(/[,，、\s]+/)
      .map(function (t) { return t.trim().replace(/^#/, '') })
      .filter(function (t) { return !!t })

    stores.insights.update(this.data.insightId, {
      content: content,
      tags: tags,
      pinned: this.data.formPinned,
      archived: this.data.formArchived
    })

    this.setData({ editing: false })
    this.refresh()
    platform.showToast({ title: '已保存', icon: 'success' })
  },

  onDelete () {
    const self = this
    platform.showModal({
      title: '删除这条闪念？',
      content: '删除后无法恢复。',
      confirmText: '删除',
      confirmColor: '#E5484D'
    }).then(function (res) {
      if (!res.confirm) return
      self.__insightsCore().remove(self.data.insightId)
      self.setData({ editing: false })
      self.refresh()
      platform.showToast({ title: '已删除', icon: 'success' })
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 闪念', path: '/pages/insights/index' }
  }
})

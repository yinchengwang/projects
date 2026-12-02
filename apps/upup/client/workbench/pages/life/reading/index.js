/**
 * 读书
 *
 * 排序：在读 → 想读 → 搁置 → 已读。
 * 点卡片打开编辑面板，可直接改当前页码（读完自动转已读）。
 *
 * B1 Task 10：列表渲染交给 shared/features/reading/browser.js；页面保留
 * 编辑面板与全部事件方法（兼容薄包装），继续产出 setData 快照字段。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const fmt = require('../../../../../shared/core/format.js')
const readingCore = require('../../../../../shared/features/reading/core.js')
const readingFeature = require('../../../../../shared/features/reading/browser.js')

const STATUS_ORDER = { reading: 0, wishlist: 1, paused: 2, finished: 3 }

module.exports = withTheme({
  data: {
    title: '读书',
    items: [],
    count: 0,
    readingCount: 0,
    finishedCount: 0,

    editing: false,
    isEdit: false,
    bookId: '',
    formTitle: '',
    formAuthor: '',
    formTotal: '',
    formCurrent: '',
    formStatus: 'reading',
    formRating: 0,
    formNotes: '',
    statuses: [],
    ratingOptions: [1, 2, 3, 4, 5]
  },

  render: function (state) {
    const children = [ui.el('div', { class: 'wb-page-section', id: 'wb-life-reading' })]
    if (state.editing || state.open || state.showForm) {
      children.push(ui.panel({ title: '编辑内容', children: [ui.el('p', { class: 'wb-muted', text: '表单字段可通过下方详情页操作。' })] }))
    }
    return ui.el('div', { class: 'wb-page wb-' }, children)
  },

  __readingCore: function () {
    if (!this.__core) this.__core = readingCore.create({ store: stores.reading })
    return this.__core
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return root.querySelector('#wb-life-reading')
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
          title: item.title,
          author: item.author,
          color: item.color,
          statusLabel: item.statusLabel,
          status: item.status,
          current: item.current,
          total: item.total,
          percent: item.percent,
          rating: item.rating,
          progressText: item.progressText
        }
      }),
      count: vm.count,
      readingCount: vm.readingCount,
      finishedCount: vm.finishedCount
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = readingFeature.mount(box, {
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
    const list = stores.reading.getAll().slice()

    list.sort(function (a, b) {
      const oa = STATUS_ORDER[a.status] === undefined ? 9 : STATUS_ORDER[a.status]
      const ob = STATUS_ORDER[b.status] === undefined ? 9 : STATUS_ORDER[b.status]
      if (oa !== ob) return oa - ob
      return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
    })

    const items = list.map(function (r) {
      const status = constants.readingStatus(r.status)
      const total = r.totalPages || 0
      const current = r.currentPage || 0
      return {
        id: r.id,
        title: r.title,
        author: r.author || '',
        color: status.color,
        statusLabel: status.label,
        status: r.status,
        current: current,
        total: total,
        percent: fmt.percent(current, total),
        rating: r.rating || 0,
        progressText: total > 0 ? current + ' / ' + total + ' 页' : '未设总页数'
      }
    })

    this.setData({
      items: items,
      count: items.length,
      readingCount: items.filter(function (i) { return i.status === 'reading' }).length,
      finishedCount: items.filter(function (i) { return i.status === 'finished' }).length
    })
  },

  // ==================== 面板 ====================

  onCreate () {
    this.openPanel(null)
  },

  onOpen (e) {
    const item = this.__readingCore().find(e.currentTarget.dataset.id)
    if (item) this.openPanel(item)
  },

  openPanel (item) {
    const isEdit = !!item
    const status = item ? item.status : 'reading'

    this.setData({
      editing: true,
      isEdit: isEdit,
      bookId: isEdit ? item.id : '',
      formTitle: isEdit ? item.title : '',
      formAuthor: isEdit ? (item.author || '') : '',
      formTotal: isEdit && item.totalPages ? String(item.totalPages) : '',
      formCurrent: isEdit ? String(item.currentPage || 0) : '0',
      formStatus: status,
      formRating: isEdit ? (item.rating || 0) : 0,
      formNotes: isEdit ? (item.notes || '') : '',
      statuses: this.buildStatuses(status)
    })
  },

  onClosePanel () {
    this.setData({ editing: false })
  },

  buildStatuses (activeKey) {
    return constants.READING_STATUS.map(function (s) {
      return { key: s.key, label: s.label, color: s.color, active: s.key === activeKey }
    })
  },

  onFormTitle (e) { this.setData({ formTitle: e.detail.value }) },
  onFormAuthor (e) { this.setData({ formAuthor: e.detail.value }) },
  onFormTotal (e) { this.setData({ formTotal: e.detail.value }) },
  onFormCurrent (e) { this.setData({ formCurrent: e.detail.value }) },
  onFormNotes (e) { this.setData({ formNotes: e.detail.value }) },

  onFormStatus (e) {
    const key = e.currentTarget.dataset.key
    this.setData({ formStatus: key, statuses: this.buildStatuses(key) })
  },

  onFormRating (e) {
    this.setData({ formRating: Number(e.currentTarget.dataset.star) })
  },

  onSave () {
    const title = String(this.data.formTitle || '').trim()
    if (!title) {
      platform.showToast({ title: '请输入书名', icon: 'none' })
      return
    }

    const total = Number(this.data.formTotal) || 0
    let current = Number(this.data.formCurrent) || 0
    if (total > 0) current = Math.min(current, total)
    if (current < 0) current = 0

    let status = this.data.formStatus
    // 页数读满自动转已读
    if (total > 0 && current >= total) status = 'finished'

    const payload = {
      title: title,
      author: String(this.data.formAuthor || '').trim(),
      totalPages: total,
      currentPage: current,
      status: status,
      rating: this.data.formRating,
      notes: String(this.data.formNotes || '').trim()
    }

    // 读满即视为完成，无论新建还是编辑都要记完成时间
    if (status === 'finished') payload.finishedAt = new Date().toISOString()

    if (this.data.isEdit) {
      this.__readingCore().update(this.data.bookId, payload)
    } else {
      stores.reading.add(payload)
    }

    this.setData({ editing: false })
    this.refresh()
    platform.showToast({ title: '已保存', icon: 'success' })
  },

  onDelete () {
    if (!this.data.isEdit) return
    const self = this
    platform.showModal({
      title: '删除这本书？',
      content: '删除后无法恢复。',
      confirmText: '删除',
      confirmColor: '#E5484D',
      success: function (res) {
        if (!res.confirm) return
        self.__readingCore().remove(self.data.bookId)
        self.setData({ editing: false })
        self.refresh()
        platform.showToast({ title: '已删除', icon: 'success' })
      }
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 读书', path: '/pages/life/reading/index' }
  }
})

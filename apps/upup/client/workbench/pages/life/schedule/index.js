/**
 * 日程
 *
 * 排序：未完成在前，其次按开始时间升序。
 * 点卡片编辑，点左侧圆圈切换完成，长按删除。
 *
 * B1 Task 10：列表渲染交给 shared/features/schedule/browser.js；页面保留
 * 编辑面板与全部事件方法（兼容薄包装），继续产出 setData 快照字段。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const dateUtil = require('../../../../../shared/core/date.js')
const scheduleCore = require('../../../../../shared/features/schedule/core.js')
const scheduleFeature = require('../../../../../shared/features/schedule/browser.js')

module.exports = withTheme({
  data: {
    title: '日程',
    items: [],
    count: 0,
    todayCount: 0,
    openCount: 0,

    editing: false,
    isEdit: false,
    eventId: '',
    formTitle: '',
    formDate: '',
    formTime: '10:00',
    formLocation: '',
    formNote: '',
    formReminder: true
  },

  render: function (state) {
    const children = [ui.el('div', { class: 'wb-page-section', id: 'wb-life-schedule' })]
    if (state.editing || state.open || state.showForm) {
      children.push(ui.panel({ title: '编辑内容', children: [ui.el('p', { class: 'wb-muted', text: '表单字段可通过下方详情页操作。' })] }))
    }
    return ui.el('div', { class: 'wb-page wb-' }, children)
  },

  __scheduleCore: function () {
    if (!this.__core) this.__core = scheduleCore.create({ store: stores.schedule })
    return this.__core
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return root.querySelector('#wb-life-schedule')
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
          done: item.done,
          dateLabel: item.dateLabel,
          timeLabel: item.timeLabel,
          location: item.location,
          note: item.note,
          reminder: item.reminder,
          isToday: item.isToday
        }
      }),
      count: vm.count,
      todayCount: vm.todayCount,
      openCount: vm.openCount
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = scheduleFeature.mount(box, {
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
    const list = stores.schedule.getAll().slice()

    list.sort(function (a, b) {
      if (!!a.done !== !!b.done) return a.done ? 1 : -1
      return String(a.startAt || '').localeCompare(String(b.startAt || ''))
    })

    const today = dateUtil.todayStr()

    const items = list.map(function (e) {
      const start = String(e.startAt || '')
      const datePart = start.slice(0, 10)
      const timePart = start.length >= 16 ? start.slice(11, 16) : ''
      return {
        id: e.id,
        title: e.title,
        done: !!e.done,
        dateLabel: dateUtil.humanDay(datePart),
        timeLabel: timePart,
        location: e.location || '',
        note: e.note || '',
        reminder: !!e.reminder,
        isToday: datePart === today
      }
    })

    this.setData({
      items: items,
      count: items.length,
      todayCount: items.filter(function (i) { return i.isToday && !i.done }).length,
      openCount: items.filter(function (i) { return !i.done }).length
    })
  },

  onToggleDone (e) {
    const id = e.currentTarget.dataset.id
    const item = stores.schedule.find(id)
    if (!item) return
    this.__scheduleCore().toggle(id)
    this.refresh()
    wx.vibrateShort({ type: 'light' })
  },

  // ==================== 面板 ====================

  onCreate () {
    this.openPanel(null)
  },

  onOpen (e) {
    const item = this.__scheduleCore().find(e.currentTarget.dataset.id)
    if (item) this.openPanel(item)
  },

  openPanel (item) {
    const isEdit = !!item
    let date = dateUtil.todayStr()
    let time = '10:00'

    if (isEdit && item.startAt) {
      const s = String(item.startAt)
      date = s.slice(0, 10)
      if (s.length >= 16) time = s.slice(11, 16)
    }

    this.setData({
      editing: true,
      isEdit: isEdit,
      eventId: isEdit ? item.id : '',
      formTitle: isEdit ? item.title : '',
      formDate: date,
      formTime: time,
      formLocation: isEdit ? (item.location || '') : '',
      formNote: isEdit ? (item.note || '') : '',
      formReminder: isEdit ? !!item.reminder : true
    })
  },

  onClosePanel () {
    this.setData({ editing: false })
  },

  onFormTitle (e) { this.setData({ formTitle: e.detail.value }) },
  onFormLocation (e) { this.setData({ formLocation: e.detail.value }) },
  onFormNote (e) { this.setData({ formNote: e.detail.value }) },

  onFormDate (e) {
    this.setData({ formDate: e.detail.value })
  },

  onFormTime (e) {
    this.setData({ formTime: e.detail.value })
  },

  onToggleReminder () {
    this.setData({ formReminder: !this.data.formReminder })
  },

  onSave () {
    const title = String(this.data.formTitle || '').trim()
    if (!title) {
      platform.showToast({ title: '请输入日程标题', icon: 'none' })
      return
    }

    const date = this.data.formDate || dateUtil.todayStr()
    const time = this.data.formTime || '00:00'
    const startAt = date + 'T' + time + ':00'

    const payload = {
      title: title,
      startAt: startAt,
      location: String(this.data.formLocation || '').trim(),
      note: String(this.data.formNote || '').trim(),
      reminder: this.data.formReminder
    }

    if (this.data.isEdit) {
      stores.schedule.update(this.data.eventId, payload)
    } else {
      stores.schedule.add(Object.assign({ done: false }, payload))
    }

    this.setData({ editing: false })
    this.refresh()
    platform.showToast({ title: '已保存', icon: 'success' })
  },

  onDelete () {
    if (!this.data.isEdit) return
    const self = this
    platform.showModal({
      title: '删除这条日程？',
      content: '删除后无法恢复。',
      confirmText: '删除',
      confirmColor: '#E5484D',
      success: function (res) {
        if (!res.confirm) return
        self.__scheduleCore().remove(self.data.eventId)
        self.setData({ editing: false })
        self.refresh()
        platform.showToast({ title: '已删除', icon: 'success' })
      }
    })
  },

  onLongPress (e) {
    const id = e.currentTarget.dataset.id
    const item = this.__scheduleCore().find(id)
    if (!item) return
    const self = this
    platform.showModal({
      title: '删除这条日程？',
      content: item.title,
      confirmText: '删除',
      confirmColor: '#E5484D',
      success: function (res) {
        if (!res.confirm) return
        self.__scheduleCore().remove(id)
        self.refresh()
        platform.showToast({ title: '已删除', icon: 'success' })
      }
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 日程', path: '/pages/life/schedule/index' }
  }
})

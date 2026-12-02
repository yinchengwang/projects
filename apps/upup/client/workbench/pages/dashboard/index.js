/**
 * 今日 —— 首屏
 *
 * 结构（自上而下，拇指热区优先）：
 *   日期 + 问候 / 今日待办（可勾选、可加、优先级可循环）/ 4 指标带 / 心情打卡 / 快捷入口
 *
 * 设计要点：无装饰性大卡，待办直接置顶；一屏内回答"今天什么状态"。
 */

const { withTheme } = require('../../../../shared/core/with-theme.js')
const stores = require('../../../../shared/workbench/stores.js')
const dateUtil = require('../../../../shared/core/date.js')
const constants = require('../../../../shared/core/constants.js')
const platform = require('../../../../shared/platform.js')
const keys = require('../../../../shared/workbench/keys.js')
const ui = require('../../../../shared/ui.js')
const todoFeature = require('../../../../shared/features/todo/browser.js')
const moodFeature = require('../../../../shared/features/mood/browser.js')

const VISIBLE_TODOS = 3

const SHORTCUTS = [
  { key: 'notes', label: '笔记', path: '/pages/tech/notes/index' },
  { key: 'snippets', label: '片段', path: '/pages/tech/snippets/index' },
  { key: 'insights', label: '闪念', path: '/pages/insights/index' },
  { key: 'schedule', label: '日程', path: '/pages/life/schedule/index' },
  { key: 'projects', label: '项目', path: '/pages/projects/index' }
]

module.exports = withTheme({
  data: {
    title: '今日',

    dateLabel: '',
    greeting: '',
    nickname: '',

    todoItems: [],
    todoOpenCount: 0,
    todoTotal: 0,
    todoMoreCount: 0,
    showAllTodos: false,
    hasTodos: false,

    stats: [],
    moodLevels: [],
    moodToday: 0,
    moodLabel: '',

    shortcuts: SHORTCUTS,
    captureVisible: false
  },

  render: function (state) {
    const children = []
    children.push(ui.pageHead({ eyebrow: state.dateLabel, title: state.greeting + '，' + (state.nickname || '开发者'), sub: '今天的工作与生活，一眼掌握。' }))
    children.push(ui.statGrid((state.stats || []).map(function (item) {
      return { label: item.label, value: item.value, tone: item.highlight ? 'accent' : '' }
    })))

    // 待办与心情由 shared/features 挂载，页面只留容器
    children.push(ui.el('div', { class: 'wb-page-section', id: 'wb-todos' }))
    children.push(ui.el('div', { class: 'wb-page-section', id: 'wb-moods' }))

    const shortcutNodes = (state.shortcuts || []).map(function (item) {
      const button = ui.el('button', { class: 'wb-shortcut', text: item.label })
      button.addEventListener('click', function () { this.onGoShortcut({ currentTarget: { dataset: { path: item.path } } }) }.bind(this))
      return button
    }.bind(this))
    children.push(ui.panel({ title: '快捷入口', children: [ui.el('div', { class: 'wb-shortcuts' }, shortcutNodes)] }))
    return ui.el('div', { class: 'wb-page wb-dashboard' }, children)
  },

  /**
   * 在根目录（或桩里的 root）找功能容器；root 无 querySelector 时返回 null。
   * 测试桩的 document.body 只有 document 全局带 querySelector，节点本身没有。
   */
  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return {
      todos: root.querySelector('#wb-todos'),
      moods: root.querySelector('#wb-moods')
    }
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root, preferredShowAll) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box || (!box.todos && !box.moods)) {
      this.__syncSnapshotFromStores()
      return
    }
    if (box.todos) {
      const handle = todoFeature.mount(box.todos, {
        visible: VISIBLE_TODOS,
        onChanged: function () { /* 指标带刷新由 refresh() 负责，此处留空 */ }
      })
      // 重挂时用上层保存的「展开全部」状态写回新核，
      // 不能读 this.features —— 此时旧实例已被卸载，features 是空的。
      if (typeof preferredShowAll === 'boolean') {
        handle.core.state.showAll = preferredShowAll
        handle.refresh()
      }
      this.features.push(handle)
    }
    if (box.moods) {
      this.features.push(moodFeature.mount(box.moods, {
        onChanged: function () { /* 同上 */ }
      }))
    }
    this.__writeFeatureSnapshot(this.features[0] || null, this.features[1] || null)
  },

  /**
   * 页面 data 的兼容快照：harness 下（features 为空）从 stores 直接读，
   * 真实浏览器下由已挂载的功能核心提供（见 __writeFeatureSnapshot）。
   * 简报 Step 5 只给了 todo 部分，这里补齐 mood 部分让旧断言全绿。
   */
  __syncSnapshotFromStores: function () {
    const all = stores.todos.getAll()
    const open = stores.todos.getOpen()
    this.setData({
      todoItems: open.slice(0, this.data.showAllTodos ? open.length : VISIBLE_TODOS).map(function (t) {
        const p = constants.priority(t.priority)
        return {
          id: t.id,
          title: t.title,
          done: !!t.done,
          barColor: p.color,
          priorityLabel: p.label,
          priorityKey: t.priority,
          categoryLabel: t.category ? constants.todoCategory(t.category).label : ''
        }
      }),
      todoOpenCount: open.length,
      todoTotal: all.length,
      todoMoreCount: Math.max(0, open.length - VISIBLE_TODOS)
    })
    const entries = stores.mood.getAll()
    const today = dateUtil.todayStr()
    let moodToday = 0
    for (let i = 0; i < entries.length; i++) {
      if (entries[i].date === today) moodToday = Number(entries[i].level)
    }
    this.setData({
      moodLevels: this.buildMoodLevels(moodToday),
      moodToday: moodToday,
      moodLabel: moodToday ? constants.moodLevel(moodToday).label : '未记录'
    })
  },

  /**
   * 只写页面数据、不触发重绘。
   * 功能快照在重挂流程里写回，若走 setData 会再次清空容器，
   * 让刚挂上去的功能节点脱离 DOM；这里直接写 data / state。
   */
  __assignData: function (patch) {
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  /** 从逻辑核取快照写回页面 data */
  __writeFeatureSnapshot: function (todoHandle, moodHandle) {
    const todoVm = todoHandle ? todoHandle.core.view() : null
    if (todoVm) {
      // 兼容字段统一：与 refresh() 从 stores 生成的 todoItems 形状对齐。
      // 逻辑核的 vm 用 priorityColor 表示颜色，页面数据统一写 barColor；
      // 分类标签逻辑核没有，按 store 里的原始数据补上。
      const items = todoVm.items.map(function (item) {
        const raw = stores.todos.find(item.id)
        return {
          id: item.id,
          title: item.title,
          done: !!item.done,
          barColor: item.priorityColor,
          priorityLabel: item.priorityLabel,
          priorityKey: item.priorityKey,
          categoryLabel: raw && raw.category ? constants.todoCategory(raw.category).label : ''
        }
      })
      this.__assignData({
        todoItems: items,
        todoOpenCount: todoVm.openCount,
        todoTotal: todoVm.totalCount,
        todoMoreCount: todoVm.moreCount
      })
    }
    const moodVm = moodHandle ? moodHandle.core.view() : null
    if (moodVm) {
      const today = dateUtil.todayStr()
      const entries = stores.mood.getAll()
      let moodToday = 0
      for (let i = 0; i < entries.length; i++) {
        if (entries[i].date === today) moodToday = Number(entries[i].level)
      }
      this.__assignData({
        moodLevels: moodVm.levels,
        moodToday: moodToday,
        moodLabel: moodToday ? constants.moodLevel(moodToday).label : '未记录'
      })
    }
  },

  /** 卸载功能实例 */
  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === 'function') f.unmount()
    })
    this.features = []
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    const originalSetData = this.setData

    // browser.js 的 setData 会重绘整棵 DOM（清空 #app-main 后重新 render），
    // 旧容器会被摘除，功能类必须跟着重新挂到新容器上。
    // CJS 缓存让页面对象成为单例，每次 loadPage 都会 attach 一个新的 setData，
    // 因此用「当前 setData 引用是否等于上次包装的源函数」判定，二次进入也能重包。
    // 若调用方没有重新 attach（直接二次 onMount），当前引用就是上次的包装函数，
    // 此时不再包一层，避免 wrap 链越来越长。
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      const self = this
      let remounting = false
      this.setData = function (patch) {
        originalSetData.call(self, patch)
        // 重入守卫：写快照、showAll 写回等页面内部 setData 也会走到这里，
        // 它们只写数据，不应再次触发卸载/重挂，否则写快照 → 重挂 → 写快照会无限递归。
        if (remounting) return
        if (self.features && self.features.length) {
          // 在卸载前保存旧核的展开状态，否则 __unmountFeatures 会把 features 清空，
          // 重挂时再也读不到原来的 showAll。
          const prevShowAll = self.features[0] && self.features[0].core
            ? self.features[0].core.state.showAll : undefined
          remounting = true
          try {
            self.__unmountFeatures()
            self.__mountFeatures(self.rootElement, prevShowAll)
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

  /** 汇总所有首屏数据 */
  refresh () {
    const settings = stores.settings.get()
    const openTodos = stores.todos.getOpen()
    const allTodos = stores.todos.getAll()

    const moodEntries = stores.mood.getAll()
    const today = dateUtil.todayStr()
    let moodToday = 0
    for (let i = 0; i < moodEntries.length; i++) {
      if (moodEntries[i].date === today) moodToday = moodEntries[i].level
    }

    this.setData({
      dateLabel: dateUtil.todayLabel(),
      greeting: dateUtil.greeting(),
      nickname: settings.profile.nickname || 'DevBencHer',

      todoItems: openTodos.slice(0, this.data.showAllTodos ? openTodos.length : VISIBLE_TODOS).map(function (t) {
        const p = constants.priority(t.priority)
        return {
          id: t.id,
          title: t.title,
          done: !!t.done,
          barColor: p.color,
          priorityLabel: p.label,
          priorityKey: t.priority,
          categoryLabel: t.category ? constants.todoCategory(t.category).label : ''
        }
      }),
      todoOpenCount: openTodos.length,
      todoTotal: allTodos.length,
      todoMoreCount: Math.max(0, openTodos.length - VISIBLE_TODOS),
      hasTodos: allTodos.length > 0,

      stats: this.buildStats(),
      moodLevels: this.buildMoodLevels(moodToday),
      moodToday: moodToday,
      moodLabel: moodToday ? constants.moodLevel(moodToday).label : '未记录'
    })
  },

  /** 4 个状态指标 */
  buildStats () {
    const notes = stores.techNotes.getAll().length
    const readingNow = stores.reading.count(function (r) { return r.status === 'reading' })
    const week = dateUtil.weekRange()
    const fitness = stores.fitness.getAll()
    const days = {}
    fitness.forEach(function (r) {
      if (r.date >= week.start && r.date <= week.end) days[r.date] = true
    })

    return [
      { key: 'notes', value: String(notes), label: '笔记', highlight: false },
      { key: 'reading', value: String(readingNow), label: '在读书', highlight: false },
      { key: 'fitness', value: String(Object.keys(days).length), label: '本周运动', highlight: false },
      { key: 'streak', value: String(this.calcStreak()), label: '连续天', highlight: true }
    ]
  },

  /**
   * 连续记录天数：从今天（或昨天）往前数有心情记录的连续天数
   * 今天未记录不算断，从昨天开始算
   */
  calcStreak () {
    const entries = stores.mood.getAll()
    const set = {}
    entries.forEach(function (e) { set[e.date] = true })

    const cursor = new Date()
    if (!set[dateUtil.todayStr()]) {
      cursor.setDate(cursor.getDate() - 1)
    }

    let streak = 0
    // 上限 3650 天，防止脏数据导致死循环
    for (let i = 0; i < 3650; i++) {
      const d = dateUtil.formatYMD(cursor)
      if (!set[d]) break
      streak += 1
      cursor.setDate(cursor.getDate() - 1)
    }
    return streak
  },

  /** 5 级心情圆点 */
  buildMoodLevels (current) {
    return constants.MOOD_LEVELS.map(function (m) {
      return {
        level: m.level,
        // 带表情：MOOD_LEVELS 里本来就有 emoji，之前谁都没渲染出来
        label: m.emoji + " " + m.label,
        color: m.color,
        active: m.level === current
      }
    })
  },

  // ==================== 待办（兼容薄包装，harness 下使用） ====================

  /** 当前待办核：真实浏览器里功能类按钮自己绑事件，这些包装不会被直接触发 */
  __todoCore: function () {
    return this.features && this.features[0] ? this.features[0].core : null
  },

  onToggleTodo (e) {
    const id = e.currentTarget.dataset.id
    const core = this.__todoCore()
    if (core) {
      core.toggle(id)
      this.setData({ todoOpenCount: core.view().openCount })
    } else {
      stores.todos.toggle(id)
      this.refresh()
    }
    platform.vibrateShort({ type: 'light' })
  },

  /** 点优先级圆点循环切换 高 → 中 → 低 */
  onCyclePriority (e) {
    const id = e.currentTarget.dataset.id
    const item = stores.todos.find(id)
    if (!item) return
    const order = ['high', 'med', 'low']
    const next = order[(order.indexOf(item.priority) + 1) % order.length]
    const core = this.__todoCore()
    if (core) {
      core.cyclePriority(id)
      this.setData({ todoOpenCount: core.view().openCount })
    } else {
      stores.todos.update(id, { priority: next })
      this.refresh()
    }
    platform.showToast({ title: '优先级：' + constants.priority(next).label, icon: 'none' })
  },

  onAddTodo () {
    const self = this
    platform.showModal({
      title: '添加待办',
      editable: true,
      placeholderText: '要做什么？'
    }).then(function (res) {
      if (!res || !res.confirm) return
      const title = String(res.content || '').trim()
      if (!title) return
      const core = self.__todoCore()
      if (core) {
        core.add(title)
        core.state.showAll = true
        self.setData({ showAllTodos: true })
      } else {
        stores.todos.add({
          title: title,
          done: false,
          priority: 'med',
          category: 'work',
          dueDate: dateUtil.todayStr()
        })
        self.setData({ showAllTodos: true })
        self.refresh()
      }
    })
  },

  onToggleAllTodos () {
    const core = this.__todoCore()
    if (core) {
      core.toggleAll()
      this.setData({ showAllTodos: core.state.showAll })
      return
    }
    this.setData({ showAllTodos: !this.data.showAllTodos })
    this.refresh()
  },

  // ==================== 心情（兼容薄包装，harness 下使用） ====================

  onSetMood (e) {
    const level = Number(e.currentTarget.dataset.level)
    const handle = this.features && this.features[1]
    if (handle) {
      handle.core.set(level)
      this.setData({ moodToday: handle.core.view().current, moodLabel: handle.core.view().title.split(' · ')[1] })
      this.setData({ stats: this.buildStats() })
    } else {
      stores.mood.upsertToday({ level: level, tags: [] })
      this.refresh()
    }
    platform.vibrateShort({ type: 'light' })
    platform.showToast({ title: '已记录：' + constants.moodLevel(level).label, icon: 'none' })
  },

  // ==================== 导航 ====================

  onGoShortcut (e) {
    const path = e.currentTarget.dataset.path
    if (path) platform.navigateTo(path)
  },

  onGoProfile () {
    platform.switchTab('/workbench/pages/profile/index')
  },

  // ==================== 捕获浮层 ====================

  onOpenCapture () {
    this.setData({ captureVisible: true })
  },

  onCloseCapture () {
    this.setData({ captureVisible: false })
  },

  onCaptured () {
    this.refresh()
  },

  onShareAppMessage () {
    return { title: 'DevBench · 程序员个人工作台', path: '/pages/dashboard/index' }
  }
}, require('../../../../shared/workbench/keys.js').KEYS.settings)

/**
 * 面试题库 · 详情 / 编辑
 *
 * 复习计数：点「标记已复习」把 reviewCount +1 并记录日期。
 *
 * B1 Task 10：详情读取、复习计数与保存交给 shared/features/interview/core.js；
 * 页面保留表单渲染与全部事件方法（兼容薄包装），继续产出 setData 快照字段。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const dateUtil = require('../../../../../shared/core/date.js')
const interviewCore = require('../../../../../shared/features/interview/core.js')

module.exports = withTheme({
  data: {
    title: '题目',
    isEdit: false,
    questionId: '',

    question: '',
    answer: '',
    category: 'frontend',
    difficulty: 'med',
    starred: false,
    reviewCount: 0,
    lastReviewedText: '',

    categories: [],
    difficulties: []
  },

  render: function (state) {
    const self = this
    const children = [ui.pageHead({
      title: state.isEdit ? '编辑题目' : '新建题目',
      sub: '记录问题、答案与复习状态。'
    })]

    // 题目（onQuestion）
    const questionInput = ui.el('input', {
      class: 'wb-input', value: state.question || '', placeholder: '题目'
    })
    questionInput.addEventListener('input', function (e) {
      self.onQuestion({ detail: { value: e.target.value } })
    })
    children.push(ui.el('label', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '题目' }), questionInput
    ]))

    // 分类（onCategory）：沿用页面 categories 的 key / label 字段
    const categoryRow = ui.el('div', { class: 'wb-choice-row' })
    ;(state.categories || []).forEach(function (c) {
      const btn = ui.el('button', {
        class: 'btn' + (c.active ? ' is-active' : ''), text: c.label
      })
      btn.addEventListener('click', function () {
        self.onCategory({ currentTarget: { dataset: { key: c.key } } })
      })
      categoryRow.appendChild(btn)
    })
    children.push(ui.el('div', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '分类' }), categoryRow
    ]))

    // 难度（onDifficulty）：沿用页面 difficulties 的 key / label 字段
    const difficultyRow = ui.el('div', { class: 'wb-choice-row' })
    ;(state.difficulties || []).forEach(function (d) {
      const btn = ui.el('button', {
        class: 'btn' + (d.active ? ' is-active' : ''), text: d.label
      })
      btn.addEventListener('click', function () {
        self.onDifficulty({ currentTarget: { dataset: { key: d.key } } })
      })
      difficultyRow.appendChild(btn)
    })
    children.push(ui.el('div', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '难度' }), difficultyRow
    ]))

    // 答案（onAnswer）
    const answerArea = ui.el('textarea', { class: 'wb-textarea', placeholder: '输入答案…' })
    answerArea.value = state.answer || ''
    answerArea.addEventListener('input', function (e) {
      self.onAnswer({ detail: { value: e.target.value } })
    })
    children.push(ui.el('div', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '答案' }), answerArea
    ]))

    children.push(ui.el('div', { class: 'wb-actions' }, [
      ui.el('button', {
        class: 'btn', text: state.starred ? '取消收藏' : '收藏',
        onclick: function () { self.onToggleStar() }
      }),
      ui.el('button', { class: 'btn', text: '标记已复习', onclick: function () { self.onMarkReviewed() } }),
      ui.el('button', { class: 'btn primary', text: '保存', onclick: function () { self.onSave() } })
    ]))
    children.push(ui.el('p', {
      class: 'wb-muted', text: '复习 ' + (state.reviewCount || 0) + ' 次 · ' + (state.lastReviewedText || '尚未复习')
    }))
    if (state.isEdit) {
      children.push(ui.el('div', { class: 'wb-actions' }, [
        ui.el('button', { class: 'btn danger', text: '删除题目', onclick: function () { self.onDelete() } })
      ]))
    }
    return ui.el('div', { class: 'wb-page wb-' }, children)
  },

  __interviewCore: function () {
    if (!this.__core) this.__core = interviewCore.create({ store: stores.interview })
    return this.__core
  },

  onLoad (query) {
    const id = (query && query.id) || ''
    const isEdit = !!id
    const item = isEdit ? this.__interviewCore().find(id) : null

    const category = item ? item.category : 'frontend'
    const difficulty = item ? item.difficulty : 'med'

    this.setData({
      isEdit: isEdit,
      questionId: id,
      question: item ? item.question : '',
      answer: item ? item.answer : '',
      category: category,
      difficulty: difficulty,
      starred: item ? !!item.starred : false,
      reviewCount: item ? (item.reviewCount || 0) : 0,
      lastReviewedText: item && item.lastReviewed
        ? dateUtil.formatRelative(item.lastReviewed)
        : '尚未复习',
      categories: this.buildCategories(category),
      difficulties: this.buildDifficulties(difficulty)
    })
  },

  buildCategories (activeKey) {
    return constants.TECH_CATEGORIES.map(function (c) {
      return { key: c.key, label: c.label, color: c.color, active: c.key === activeKey }
    })
  },

  buildDifficulties (activeKey) {
    return constants.DIFFICULTIES.map(function (d) {
      return { key: d.key, label: d.label, color: d.color, active: d.key === activeKey }
    })
  },

  onQuestion (e) {
    this.setData({ question: e.detail.value })
  },

  onAnswer (e) {
    this.setData({ answer: e.detail.value })
  },

  onCategory (e) {
    const key = e.currentTarget.dataset.key
    this.setData({ category: key, categories: this.buildCategories(key) })
  },

  onDifficulty (e) {
    const key = e.currentTarget.dataset.key
    this.setData({ difficulty: key, difficulties: this.buildDifficulties(key) })
  },

  onToggleStar () {
    this.setData({ starred: !this.data.starred })
  },

  /** 标记已复习：计数 +1，记录日期（需先保存过） */
  onMarkReviewed () {
    if (!this.data.isEdit) {
      platform.showToast({ title: '请先保存题目', icon: 'none' })
      return
    }
    this.__interviewCore().toggleReview(this.data.questionId)
    const item = stores.interview.find(this.data.questionId)
    this.setData({
      reviewCount: item ? (item.reviewCount || 0) : 0,
      lastReviewedText: '刚刚'
    })
    platform.showToast({ title: '已记录复习', icon: 'success' })
  },

  onSave () {
    const question = String(this.data.question || '').trim()
    const answer = String(this.data.answer || '').trim()

    if (!question) {
      platform.showToast({ title: '请输入题目', icon: 'none' })
      return
    }
    if (!answer) {
      platform.showToast({ title: '请输入答案', icon: 'none' })
      return
    }

    const payload = {
      question: question,
      answer: answer,
      category: this.data.category,
      difficulty: this.data.difficulty,
      starred: this.data.starred
    }

    if (this.data.isEdit) {
      stores.interview.update(this.data.questionId, payload)
    } else {
      stores.interview.add(Object.assign({ reviewCount: 0 }, payload))
    }

    platform.showToast({ title: '已保存', icon: 'success' })
    setTimeout(function () { platform.navigateBack() }, 400)
  },

  onDelete () {
    if (!this.data.isEdit) return
    const self = this
    platform.showModal({
      title: '删除题目？',
      content: '删除后无法恢复。',
      confirmText: '删除',
      confirmColor: '#E5484D',
      success: function (res) {
        if (!res.confirm) return
        self.__interviewCore().remove(self.data.questionId)
        platform.showToast({ title: '已删除', icon: 'success' })
        setTimeout(function () { platform.navigateBack() }, 300)
      }
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 面试题库', path: '/pages/tech/interview/index' }
  }
})

"use strict"
/**
 * knowledge/quiz/core.js —— 题库练习逻辑核（零 DOM）
 *
 * 数据来自 shared/knowledge/stores.js 的 quizzes 对象域（answers + plans），
 * 题库来自 seed-data.QUIZ_BANK（静态，注入以便测试）。
 * core 负责出题、判分、错题本与进度；渲染在 browser.js。
 *
 * 对外 vm 按简报口径用 question/options/answer，源页面真实字段是 stem/options/answer
 * （选项以 "A. xxx" 形式存储），这里保留 letter/text 结构供渲染使用。
 */

const khStores = require("../../../knowledge/stores.js")
const seedData = require("../../../knowledge/seed-data.js")
const khc = require("../../../knowledge/kh-constants.js")

/** 4 个视图模式（同源页面 MODES，位置与文案逐字一致） */
const MODES = [
  { key: "plan", label: "今日计划" },
  { key: "list", label: "题目列表" },
  { key: "wrong", label: "错题本" },
  { key: "stats", label: "统计" }
]

/** 选择题把 "A. xxx" 拆成 letter/text；判断题固定 T/F */
function optionsOf (q) {
  if (q.type === "判断题") {
    return [{ letter: "T", text: "正确" }, { letter: "F", text: "错误" }]
  }
  if (!Array.isArray(q.options)) return []
  return q.options.map(function (raw, i) {
    const text = String(raw == null ? "" : raw)
    const matched = text.match(/^([A-Z])[.、]\s*/)
    return {
      letter: matched ? matched[1] : String.fromCharCode(65 + i),
      text: matched ? text.slice(matched[0].length) : text
    }
  })
}

/** 与 stores.js 的 judge 同口径：选择题认字母或整串，判断题认 true/false 字符串 */
function judge (q, user) {
  const correct = String(q.answer == null ? "" : q.answer).trim()
  const pick = String(user == null ? "" : user).trim()
  if (q.type === "判断题") return (q.answer ? "T" : "F") === pick || correct === pick
  if (Array.isArray(q.options) && q.options.length) {
    return pick === correct || pick === correct.charAt(0)
  }
  return pick === correct
}

/**
 * @param {{store?: object, bank?: Array, questionIds?: Array}} [opts]
 * @returns {{view: Function, pick: Function, answer: Function, next: Function,
 *            reset: Function, setMode: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.quizzes
  const all = options.bank || seedData.QUIZ_BANK
  const session = (options.questionIds || all.map(function (q) { return q.id }))
    .map(function (id) { return all.filter(function (q) { return q.id === id })[0] })
    .filter(Boolean)
  const state = { index: 0, answered: 0, correct: 0, picked: "", result: null, wrongBook: [], mode: "plan" }

  function current () { return session[state.index] || null }

  /**
   * 切视图模式（同源页面 onMode）。
   * tab 渲染需要 vm.mode 与 4 个 tab 的 active 状态；没有它 tab 只是装饰。
   * @param {string} mode plan|list|wrong|stats
   */
  function setMode (mode) {
    const key = String(mode || "")
    if (!MODES.some(function (m) { return m.key === key })) return view()
    state.mode = key
    return view()
  }

  /** 纯数据 → 视图模型（每次返回全新对象） */
  function view () {
    const q = current()
    const meta = q ? khc.stackMeta(q.stack) : null
    const diff = q ? khc.quizDifficulty(q.difficulty) : null
    const answers = (store.get && store.get().answers) || []
    const wrongIds = {}
    const wrongDetail = {}
    answers.forEach(function (a) {
      if (!a.correct) {
        wrongIds[a.questionId] = true
        // 保留最后一次答错的选项与时间，与源页面错题库语义一致
        wrongDetail[a.questionId] = { lastAnswer: a.userAnswer, wrongAt: a.wrongAt || a.date || "" }
      }
    })

    return {
      quiz: q ? {
        id: q.id,
        question: q.stem,
        options: optionsOf(q),
        stackLabel: meta.label,
        difficulty: diff.label,
        type: q.type,
        explain: q.explanation || "",
        position: (state.index + 1) + " / " + session.length
      } : null,
      picked: state.picked,
      progress: {
        answered: state.answered,
        total: session.length,
        correct: state.correct,
        rate: state.answered ? Math.round((state.correct / state.answered) * 100) : 0
      },
      wrongBook: Object.keys(wrongIds).map(function (id) {
        const item = all.filter(function (q2) { return q2.id === id })[0]
        const detail = wrongDetail[id] || {}
        return {
          id: id,
          question: item ? item.stem : id,
          lastAnswer: detail.lastAnswer || "",
          wrongAt: detail.wrongAt || ""
        }
      }),
      lastResult: state.result ? Object.assign({}, state.result) : null,
      mode: state.mode,
      modes: MODES.map(function (m) {
        return { key: m.key, label: m.label, active: m.key === state.mode }
      }),
      finished: state.index >= session.length
    }
  }

  function pick (letter) { state.picked = String(letter == null ? "" : letter); return view() }

  function answer (choice) {
    const q = current()
    if (!q) return view()
    const letter = choice == null ? state.picked : String(choice)
    if (!letter) return view()
    const correct = judge(q, letter)
    const s = store.get()
    const answeredAt = new Date().toISOString()
    const answers = (s.answers || []).concat([{
      questionId: q.id, userAnswer: letter, correct: correct,
      date: answeredAt.slice(0, 10), wrongAt: answeredAt
    }])
    if (store.patch) store.patch({ answers: answers })
    else store.update({ answers: answers })
    state.answered += 1
    if (correct) state.correct += 1
    state.result = {
      correct: correct,
      choice: letter,
      answer: q.type === "判断题" ? (q.answer ? "正确" : "错误") : String(q.answer),
      explain: q.explanation || ""
    }
    return view()
  }

  function next () { state.index += 1; state.picked = ""; state.result = null; return view() }

  function reset () {
    state.index = 0; state.answered = 0; state.correct = 0
    state.picked = ""; state.result = null; state.wrongBook = []
    return view()
  }

  return { view: view, pick: pick, answer: answer, next: next, reset: reset, setMode: setMode, MODES: MODES, state: state }
}

module.exports = { create: create }

"use strict"
/**
 * knowledge/interview-mock/core.js —— 模拟面试逻辑核（零 DOM）
 *
 * 配置 → 抽题 → 答题 → 本地规则评分 → 历史，流程状态在此；
 * 记录写入 stores.mockInterviews 列表域。评分规则逐字照搬源页面 evaluate()
 * （client/knowledge/pages/interview/mock/index.js:20-51）。
 * 倒计时由 browser 层驱动（core 只维护 remaining 数值，不注册定时器）。
 */

const khStores = require("../../../knowledge/stores.js")
const seedData = require("../../../knowledge/seed-data.js")

const ROLES = ["后端开发", "前端开发", "算法工程师", "全栈工程师"]
const LEVELS = ["初级", "中级", "高级"]

/** 本地规则评分（逐字对齐源页面 evaluate） */
function evaluate (answer) {
  const text = String(answer || "").trim()
  let score = 100
  const suggestions = []
  if (text.length < 20) {
    score -= 20
    suggestions.push("回答过于简短，补充具体细节")
  }
  const hasStructure = /\d+[.、)]|[•\-*]|首先|其次|然后|最后|综上/.test(text)
  if (!hasStructure) {
    score -= 10
    suggestions.push("建议分点作答，结构更清晰")
  }
  if (score >= 90) score = 90
  else if (score >= 75) score = 75
  else if (score >= 60) score = 60
  else score = Math.max(score, 40)
  const feedback = score >= 90
    ? "要点完整，条理清晰。"
    : (score >= 75 ? "主体正确，可再补充边界情况。" : "存在明显缺失，建议重新组织。")
  return { score: score, feedback: feedback, suggestions: suggestions }
}

/**
 * @param {{store?: object, seedData?: object}} [opts]
 * @returns {{view: Function, pick: Function, start: Function, answer: Function, next: Function,
 *            prev: Function, finish: Function, backConfig: Function, tick: Function,
 *            openHistory: Function, deleteHistory: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.mockInterviews
  const seed = options.seedData || seedData
  const state = {
    step: "config",
    config: { role: ROLES[0], difficulty: LEVELS[1], minutes: 20, count: 3 },
    questions: [],
    index: 0,
    answers: [],
    remaining: 0,
    result: null
  }

  function history () { return store.getAll() }

  function buildQuestions () {
    const banks = seed.INTERVIEW_BANK || {}
    const pool = (banks.interview || []).concat(banks.algorithm || [])
    const levelIdx = LEVELS.indexOf(state.config.difficulty)
    const ordered = pool.slice().sort(function (a, b) {
      const ai = LEVELS.indexOf(a.difficulty)
      const bi = LEVELS.indexOf(b.difficulty)
      return (ai >= levelIdx ? 1 : 0) - (bi >= levelIdx ? 1 : 0)
    })
    return ordered.slice(0, state.config.count).map(function (q) {
      return { id: q.id, question: q.question, reference: q.answer, answer: "" }
    })
  }

  function view () {
    return {
      step: state.step,
      roles: ROLES.slice(),
      levels: LEVELS.slice(),
      config: Object.assign({}, state.config),
      questions: state.questions.map(function (q) { return Object.assign({}, q) }),
      index: state.index,
      answers: state.answers.slice(),
      remaining: state.remaining,
      result: state.result,
      history: history()
    }
  }

  function pick (field, value) {
    state.config[field] = field === "count" || field === "minutes" ? Number(value) : value
    return view()
  }

  function start () {
    const questions = buildQuestions()
    if (!questions.length) return view()
    state.step = "interview"
    state.questions = questions
    state.index = 0
    state.answers = questions.map(function () { return "" })
    state.remaining = state.config.minutes * 60
    state.result = null
    return view()
  }

  function answer (text) {
    const answers = state.answers.slice()
    answers[state.index] = String(text == null ? "" : text)
    state.answers = answers
    return view()
  }

  function next () {
    if (state.index < state.questions.length - 1) state.index += 1
    else return finish()
    return view()
  }
  function prev () { if (state.index > 0) state.index -= 1; return view() }
  function tick () {
    if (state.remaining > 0) state.remaining -= 1
    return view()
  }

  function finish () {
    let total = 0
    const evaluated = state.questions.map(function (q, i) {
      const ev = evaluate(state.answers[i])
      total += ev.score
      return { question: q.question, answer: state.answers[i] || "", evaluation: ev }
    })
    const avg = Math.round(total / (state.questions.length || 1))
    store.addSession({
      role: state.config.role,
      difficulty: state.config.difficulty,
      questions: evaluated,
      totalScore: avg,
      duration: state.config.minutes,
      date: new Date().toISOString().slice(0, 10)
    })
    state.step = "result"
    state.result = { score: avg, questions: evaluated }
    state.remaining = 0
    return view()
  }

  function backConfig () { state.step = "config"; state.result = null; return view() }

  function openHistory (id) {
    const s = store.getSessionById ? store.getSessionById(id) : store.find(id)
    if (!s) return view()
    state.step = "result"
    state.result = { score: s.totalScore, questions: s.questions, past: true }
    return view()
  }
  function deleteHistory (id) {
    if (store.deleteSession) store.deleteSession(id)
    else store.remove(id)
    return view()
  }

  return {
    view: view, pick: pick, start: start, answer: answer, next: next, prev: prev,
    tick: tick, finish: finish, backConfig: backConfig, openHistory: openHistory,
    deleteHistory: deleteHistory, state: state, evaluate: evaluate
  }
}

module.exports = { create: create, evaluate: evaluate }

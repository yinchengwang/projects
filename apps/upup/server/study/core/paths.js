"use strict"
/**
 * paths.js —— learning 仓根路径解析
 *
 * 不硬编码 learning 仓位置。优先 UPUP_STUDY_LEARNING_ROOT，旧名 STUDY_HUB_LEARNING_ROOT 兜底一个版本。
 * 取不到就降级为「纯本地模式」：只有 SQLite，不与 learning 仓同步。
 *
 * 环境变量改名第二轮（P3b）：UPUP_STUDY_* 为新名，STUDY_HUB_* 为兼容旧名；
 * 更早的 ALGO_PLAN_* 在 P0 已一次性下线。
 * 启动时「旧名字还在」的提示放在 server/main.js 的 checkLegacyEnvNames()。
 */

const fs = require("node:fs")
const path = require("node:path")

/**
 * 解析 learning 仓根目录。
 * @param {object} env 进程环境变量对象
 * @param {string} [override] 显式指定路径（优先于环境变量，测试用）
 * @returns {{root: string|null, ok: boolean, reason: string}}
 */
function resolveLearningRoot(env, override) {
  const raw =
    override !== undefined && override !== null
      ? override
      : (env || process.env).UPUP_STUDY_LEARNING_ROOT || (env || process.env).STUDY_HUB_LEARNING_ROOT

  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return {
      root: null,
      ok: false,
      reason: "未设置 UPUP_STUDY_LEARNING_ROOT / STUDY_HUB_LEARNING_ROOT，进入纯本地模式（不与 learning 仓同步）",
    }
  }

  const abs = path.resolve(String(raw).trim())
  if (!fs.existsSync(abs)) {
    return { root: null, ok: false, reason: "UPUP_STUDY_LEARNING_ROOT / STUDY_HUB_LEARNING_ROOT 指向的目录不存在：" + abs }
  }
  if (!fs.statSync(abs).isDirectory()) {
    return { root: null, ok: false, reason: "UPUP_STUDY_LEARNING_ROOT / STUDY_HUB_LEARNING_ROOT 不是目录：" + abs }
  }
  return { root: abs, ok: true, reason: "" }
}

/**
 * 判题用的 Python 解释器（选填）。
 *
 * 默认空着，由 judge/sandbox.js 按 python3 → python → py -3 自动探测（G17）。
 * 但本机装了多个解释器、而 numpy 只装在其中一个时，自动探测可能选到没有 numpy 的那个，
 * 于是 AI 卡与 clustering 卡全都降级成「暂时跑不了」。这时用 UPUP_STUDY_PYTHON 指定：
 *   UPUP_STUDY_PYTHON="py -3"（旧名 STUDY_HUB_PYTHON 仍兼容一个版本）
 * @param {object} env 进程环境变量对象
 * @param {string} [override] 显式指定（优先于环境变量，测试用）
 * @returns {string} 空串 = 没指定，走自动探测
 */
function resolvePythonOverride(env, override) {
  const raw =
    override !== undefined && override !== null
      ? override
      : (env || process.env).UPUP_STUDY_PYTHON || (env || process.env).STUDY_HUB_PYTHON
  if (raw === undefined || raw === null) return ""
  return String(raw).trim()
}

/**
 * 题库目录：learning 仓下的 bank/（loader A 的源之一）。
 * @param {string|null} learningRoot
 * @returns {string|null}
 */
function bankDir(learningRoot) {
  if (!learningRoot) return null
  return path.join(learningRoot, "bank")
}

/**
 * 新单元目录：learning 仓下的 units/（loader C 的唯一落点，P4 起由供给流水线写入）。
 * @param {string|null} learningRoot
 * @returns {string|null}
 */
function unitsDir(learningRoot) {
  if (!learningRoot) return null
  return path.join(learningRoot, "units")
}

/**
 * grokking 卡目录：learning 仓下的 scaffold/grokking/（loader B 的源）。
 * @param {string|null} learningRoot
 * @returns {string|null}
 */
function grokkingDir(learningRoot) {
  if (!learningRoot) return null
  return path.join(learningRoot, "scaffold", "grokking")
}

/**
 * 工程仓内置题库根：apps/study-hub/bank/。
 *
 * 为什么要有第二套题库：
 *   learning/bank 放人审内容（题解、译文），改动要进 git；
 *   而 Codeforces 这类「机器抓来的原题」不适合塞进人审仓——
 *   51 个文件一次性涌入，人审仓的 diff 全是噪音。
 *   所以机器题单独放工程仓，跟代码一起走版本控制，两边都能取到。
 *
 * 环境变量 UPUP_STUDY_LOCAL_BANK（旧名 STUDY_HUB_LOCAL_BANK 兼容）可以把它指到别处。
 * @param {object} env 进程环境变量对象
 * @param {string} [override] 显式指定路径（优先于环境变量，测试用）
 * @returns {string}
 */
function localBankDir(env, override) {
  const raw =
    override !== undefined && override !== null
      ? override
      : (env || process.env).UPUP_STUDY_LOCAL_BANK || (env || process.env).STUDY_HUB_LOCAL_BANK
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return path.join(__dirname, "..", "bank")
  }
  return path.resolve(String(raw).trim())
}

module.exports = {
  resolveLearningRoot: resolveLearningRoot,
  resolvePythonOverride: resolvePythonOverride,
  bankDir: bankDir,
  unitsDir: unitsDir,
  grokkingDir: grokkingDir,
  localBankDir: localBankDir,
}

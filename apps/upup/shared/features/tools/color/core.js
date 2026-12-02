"use strict"
/**
 * tools/color/core.js —— 颜色转换工具逻辑核（零 DOM）
 *
 * 复用 codetools.js 的 hexToRgb / rgbToHex。真实签名：
 *   hexToRgb(hex) → {r,g,b,a?}|null（支持 3/6/8 位 HEX）
 *   rgbToHex(rgb) → "#rrggbb[aa]"（rgb 为 {r,g,b,a?} 对象，自动裁剪 0-255）
 * toRgb 输出 rgb(...)/rgba(...) 文本；toHex 接受 HEX 或 rgb(...)/rgba(...) 文本。
 */

const codetools = require("../../../workbench/codetools.js")

/** 解析 "rgb(2, 132, 199)" / "2,132,199" / "#0284C7" → {r,g,b,a?}|null */
function parseInput (text) {
  const src = String(text || "").trim()
  if (src.charAt(0) === "#" || /^[0-9a-fA-F]{3,8}$/.test(src)) {
    return codetools.hexToRgb(src)
  }
  const m = src.match(/(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([\d.]+))?/)
  if (!m) return null
  const rgb = { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]) }
  if (m[4] !== undefined) rgb.a = Number(m[4])
  return rgb
}

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input HEX 或 rgb(...) 文本
   * @param {string} mode "toRgb" | "toHex"
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input, mode) {
    const text = String(input === undefined || input === null ? "" : input).trim()
    if (!text) return { ok: false, output: "", error: "请输入颜色值" }
    const rgb = parseInput(text)
    if (!rgb) return { ok: false, output: "", error: "无法识别颜色：" + text }
    try {
      if (mode === "toRgb") {
        const base = "rgb(" + rgb.r + ", " + rgb.g + ", " + rgb.b + ")"
        return {
          ok: true,
          output: rgb.a === undefined ? base : base.replace("rgb(", "rgba(") + ", " + rgb.a + ")",
          error: ""
        }
      }
      if (mode === "toHex") {
        return { ok: true, output: codetools.rgbToHex(rgb), error: "" }
      }
      return { ok: false, output: "", error: "未知模式：" + mode }
    } catch (e) {
      return { ok: false, output: "", error: "颜色转换失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }

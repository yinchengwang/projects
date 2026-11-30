"use strict"
/**
 * unit-loader-c.test.js —— core/unit/loader-c.js
 *
 * loader C 读 learning/units/<track>/*.md，产出 Unit。契约 §3.3 冻结了行为与校验文案。
 */

const test = require("node:test")
const assert = require("node:assert/strict")

const loaderC = require("../../server/study/core/unit/loader-c.js")

/** 造一份单元文件。 */
function makeUnitFile(front, body) {
  return "---\n" + front + "\n---\n\n" + (body || "")
}

const GOOD_FRONT = [
  "id: db:mvcc",
  "track: database",
  "kind: card",
  "title: MVCC：版本链与 ReadView",
  "difficulty: medium",
  "topics: [事务, 并发]",
  "source: grokking",
  "language: python",
  "demo: scaffold/grokking/mvcc/main.py",
  "graded: script",
  "script: units/database/mvcc.assert.py",
  "status: verified",
  "reviewed: true",
  "reviewed_at: 2026-11-20",
].join("\n")

const GOOD_BODY = [
  "## 讲解",
  "",
  "MVCC 是多版本并发控制。",
  "",
  "## 关联",
  "",
  "- 轮次：R37 Grokking 数据库",
  "- 上游单元：`db:transaction`",
  "",
].join("\n")

test("正常单元解析成 Unit", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), { path: "database/mvcc.md" })
  assert.ok(res.unit)
  assert.equal(res.unit.id, "db:mvcc")
  assert.equal(res.unit.track, "database")
  assert.equal(res.unit.kind, "card")
  assert.equal(res.unit.title, "MVCC：版本链与 ReadView")
  assert.equal(res.unit.status, "verified")
  assert.equal(res.unit.difficulty, "medium")
  assert.equal(res.unit.source, "grokking")
  assert.deepEqual(res.unit.topics, ["事务", "并发"])
})

test("入口字段照 frontmatter 走", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), { path: "database/mvcc.md" })
  assert.deepEqual(res.unit.entry, {
    demo: "scaffold/grokking/mvcc/main.py",
    reference: "",
    graded: "script",
    script: "units/database/mvcc.assert.py",
    language: "python",
  })
})

test("reviewed / reviewed_at 读成布尔与字符串", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit.reviewed, true)
  assert.equal(res.unit.reviewed_at, "2026-11-20")
})

test("讲解进 statement，关联进 related", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit.statement, "MVCC 是多版本并发控制。")
  assert.ok(res.unit.related.indexOf("R37 Grokking 数据库") !== -1)
})

test("path 取 opts.path", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit.path, "units/database/mvcc.md")
})

test("id 非法 → unit 为 null 且警告文案固定", function () {
  const front = GOOD_FRONT.replace("id: db:mvcc", "id: 非法 ID")
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(res.warnings.indexOf("单元 id 非法：非法 ID") !== -1, JSON.stringify(res.warnings))
})

test("id 前缀与 track 不一致 → unit 为 null", function () {
  const front = GOOD_FRONT.replace("id: db:mvcc", "id: algo:mvcc")
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.indexOf("单元 id 前缀与 track 不一致：algo:mvcc / database") !== -1,
    JSON.stringify(res.warnings)
  )
})

test("kind 非法 → unit 为 null", function () {
  const front = GOOD_FRONT.replace("kind: card", "kind: 卡片")
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(res.warnings.indexOf("单元 db:mvcc 的 kind 非法：卡片") !== -1, JSON.stringify(res.warnings))
})

test("graded 非法 → unit 为 null", function () {
  const front = GOOD_FRONT.replace("graded: script", "graded: 随机")
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.indexOf("单元 db:mvcc 的 graded 非法：随机") !== -1,
    JSON.stringify(res.warnings)
  )
})

test("status 非法 → unit 为 null", function () {
  const front = GOOD_FRONT.replace("status: verified", "status: 差不多")
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.indexOf("单元 db:mvcc 的 status 非法：差不多") !== -1,
    JSON.stringify(res.warnings)
  )
})

test("graded: script 却没写 script → unit 为 null", function () {
  const front = GOOD_FRONT.replace("script: units/database/mvcc.assert.py", "script: \"\"")
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.indexOf("单元 db:mvcc 声明 graded: script 但没写 script 路径") !== -1,
    JSON.stringify(res.warnings)
  )
})

test("放在与 track 不符的目录下 → unit 为 null", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), { path: "ai/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.indexOf("单元 db:mvcc 放在 units/ai/ 下，与 track 不符") !== -1,
    JSON.stringify(res.warnings)
  )
})

test("缺 frontmatter → unit 为 null", function () {
  const res = loaderC.parseUnitFile("## 讲解\n\n没有 frontmatter。\n", { path: "database/x.md" })
  assert.equal(res.unit, null)
  assert.ok(res.warnings.indexOf("缺少 frontmatter") !== -1, JSON.stringify(res.warnings))
})

test("文件带 BOM → 中文提示点名 BOM", function () {
  // P4 的供给流水线会自动写单元文件，BOM 出现概率不低。
  // 以前只给一句「缺少 frontmatter」，看不出真实原因（变异体 J2 存活）。
  const res = loaderC.parseUnitFile("\uFEFF" + makeUnitFile(GOOD_FRONT, GOOD_BODY), {
    path: "database/mvcc.md",
  })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.some(function (w) {
      return w.indexOf("BOM") !== -1
    }),
    JSON.stringify(res.warnings)
  )
})

test("frontmatter 不在文件开头 → 中文提示点名「顶格」", function () {
  // 前面多一个空行，frontmatter 就整段被忽略。以前也只给「缺少 frontmatter」（变异体 J1 存活）。
  const res = loaderC.parseUnitFile("\n" + makeUnitFile(GOOD_FRONT, GOOD_BODY), {
    path: "database/mvcc.md",
  })
  assert.equal(res.unit, null)
  assert.ok(
    res.warnings.some(function (w) {
      return w.indexOf("顶格") !== -1
    }),
    JSON.stringify(res.warnings)
  )
})

test("分隔行带尾随空白 → 提示点名「减号」，不是「缺少 frontmatter」", function () {
  // `--- ` 这种手感错误很常见（编辑器自动补空格）。以前主正则匹配不上、
  // 主正则匹配不上、诊断又只认「文件开头」时 → 误报「缺少 frontmatter」，指错了方向。
  const text = "--- \n" + GOOD_FRONT + "\n---\n" + GOOD_BODY
  const res = loaderC.parseUnitFile(text, { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  const joined = res.warnings.join("｜")
  assert.ok(joined.indexOf("减号") !== -1, joined)
  assert.ok(joined.indexOf("缺少 frontmatter") === -1, joined)
})

test("正文里的 --- 加 ASCII key: value → 判「不在最前面」，但不断言前面有空行", function () {
  // 这条守的是 M-e 的核心诉求：诊断可以说「不在最前面」，但**不能**断言
  // 「前面有空行」——前面到底是什么，我们并没有证据。
  // 旧实现（hasFrontmatterLater）在这里给的是「frontmatter 必须顶格，前面不能有空行」，
  // 所以这条用例在旧实现上会红。
  // 注意 key 必须是 ASCII：旧实现的 YAML 探测正则是 `[A-Za-z_]`，中文 key 探不出来。
  const text = "# 讲解\n\n---\n\nnote: x\n\n---\n"
  const res = loaderC.parseUnitFile(text, { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  const joined = res.warnings.join("｜")
  assert.ok(joined.indexOf("顶格") !== -1, joined)
  assert.ok(joined.indexOf("前面不能有空行") === -1, joined)
})

test("开头与收尾两行 --- 紧挨着 → 提示「内容为空」，不说「没有收尾」", function () {
  // `---\n---\n` 这种空壳：收尾行**明明在**，但主正则要求收尾的 --- 前有一个换行
  // （即中间至少一行），两行紧挨时匹配不上。
  // 以前这种会被诊断成「没有收尾」，让用户去补一行本来就已经存在的行。
  const res = loaderC.parseUnitFile("---\n---\n", { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  const joined = res.warnings.join("｜")
  assert.ok(joined.indexOf("内容为空") !== -1, joined)
  assert.ok(joined.indexOf("没有收尾") === -1, joined)
})

test("只有开头没有收尾的 --- → 提示点名「没有收尾」", function () {
  // 手工写单元文件时最容易漏收尾那一行。以前这里落到「缺少 frontmatter」，
  // 而文件明明有 frontmatter 的开头——指错了方向。
  const res = loaderC.parseUnitFile("---\nid: db:mvcc\n", { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  const joined = res.warnings.join("｜")
  assert.ok(joined.indexOf("没有收尾") !== -1, joined)
  assert.ok(joined.indexOf("缺少 frontmatter") === -1, joined)
})

test("正文里成对的 --- 夹着散文 → 仍是「缺少 frontmatter」", function () {
  // `---` 在 Markdown 里是水平线，一篇正文里出现两三次很常见。
  // 如果诊断只看「有没有成对的 ---」，就会把所有带水平线的文件都误报成
  // 「frontmatter 没顶格」——所以内容必须像 YAML（key: value）才算数。
  const text = "# 讲解\n\n第一段\n\n---\n\n第二段\n\n---\n\n第三段\n"
  const res = loaderC.parseUnitFile(text, { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  assert.ok(res.warnings.indexOf("缺少 frontmatter") !== -1, JSON.stringify(res.warnings))
})

test("不顶格但内容合法的 frontmatter 仍能被认出来（不因收紧判定而误杀）", function () {
  // M-e 收紧诊断判定后必须保证：真正「只是位置靠后」的 frontmatter 依旧被认出，
  // 不能被降级成「缺少 frontmatter」。
  const text = "前言一段\n\n" + makeUnitFile(GOOD_FRONT, GOOD_BODY)
  const res = loaderC.parseUnitFile(text, { path: "database/mvcc.md" })
  assert.equal(res.unit, null)
  const joined = res.warnings.join("｜")
  assert.ok(joined.indexOf("顶格") !== -1, joined)
  // 「前面不能有空行」这句是没证据的断言，已不再使用
  assert.ok(joined.indexOf("前面不能有空行") === -1, joined)
})

test("算法轨分支：题面进 statement，测试用例转断言", function () {
  const front = [
    "id: algo:lc-00007",
    "track: algorithm",
    "kind: problem",
    "title: 反转整数",
    "graded: user",
    "status: draft",
  ].join("\n")
  const body = [
    "## 题面",
    "",
    "给你一个整数 x，返回它反转后的整数。",
    "",
    "## 测试用例",
    "",
    "| input | expect |",
    "|---|---|",
    "| 123 | 321 |",
    "",
    "## 参考解法",
    "",
    "```cpp",
    "int reverse(int x) { return 0; }",
    "```",
    "",
  ].join("\n")
  const res = loaderC.parseUnitFile(makeUnitFile(front, body), { path: "algorithm/lc-00007.md" })
  assert.ok(res.unit)
  assert.equal(res.unit.statement, "给你一个整数 x，返回它反转后的整数。")
  assert.equal(res.unit.asserts.length, 1)
  assert.deepEqual(res.unit.asserts[0], { type: "output", input: "123", expect: "321", cmp: "exact" })
  // 算法轨的入口恒为 user + cpp，script 恒空
  assert.equal(res.unit.entry.graded, "user")
  assert.equal(res.unit.entry.script, "")
  assert.equal(res.unit.entry.language, "cpp")
})

test("未知小节被忽略，不报错", function () {
  const body = ["## 讲解", "", "正文", "", "## 某个没听过的小节", "", "随便写点。", ""].join("\n")
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, body), { path: "database/mvcc.md" })
  assert.ok(res.unit)
  assert.equal(res.unit.statement, "正文")
})

test("不传 path → 不产出单元，只给一条中文警告（G42）", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), {})
  assert.equal(res.unit, null)
  assert.equal(res.warnings.length, 1)
  assert.ok(res.warnings[0].indexOf("path") !== -1, res.warnings[0])
})

test("loader C：附加字段装进 unit.extra", function () {
  const front = [
    "id: ai:kv-cache-formula",
    "track: ai",
    "kind: card",
    "title: KV Cache 公式",
    "difficulty: medium",
    "topics: [infra:显存]",
    "source: generated",
    "language: python",
    "demo: units/ai/kv-cache-formula.demo.py",
    "graded: script",
    "script: units/ai/kv-cache-formula.assert.py",
    "status: draft",
    "reviewed: false",
    "reviewed_at:",
    "runs_local: yes",
    "needs: [vram, nvcc]",
    "fallback: 读文档代替",
    "timeout_s: 120",
  ].join("\n")
  const res = loaderC.parseUnitFile(makeUnitFile(front, "## 讲解\n\n正文\n"), {
    path: "ai/kv-cache-formula.md",
  })
  assert.ok(res.unit, JSON.stringify(res.warnings))
  assert.strictEqual(res.unit.extra.runs_local, "yes")
  assert.deepStrictEqual(res.unit.extra.needs, ["vram", "nvcc"])
  assert.strictEqual(res.unit.extra.fallback, "读文档代替")
  assert.strictEqual(res.unit.extra.timeout_s, 120)
})

test("loader C：runs_local 的四档原样透传，no 不被降级成空串", function () {
  // 这一条钉住的是「四档裁决」在 loader 接缝上的落地。
  // 把 fm.runs_local 改成 `fm.runs_local === "no" ? "" : fm.runs_local` 这类"顺手归一"，
  // 会让「明确断言跑不了」的单元静默变成「未标注」——两个语义混了，验收时筛不出来。
  const cases = [
    { raw: "yes", label: "yes" },
    { raw: "partial", label: "partial" },
    { raw: "no", label: "no" },
  ]
  cases.forEach(function (item) {
    const front =
      GOOD_FRONT +
      "\nruns_local: " +
      item.raw
    const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), {
      path: "database/mvcc.md",
    })
    assert.ok(res.unit, item.raw + "：" + JSON.stringify(res.warnings))
    assert.strictEqual(res.unit.extra.runs_local, item.raw, item.label + " 必须原样透传")
  })
})

test("loader C：needs 的块列表形式也能读进来", function () {
  // mini-YAML 两种数组写法都合法：行内 [a, b] 与块列表。- item 逐行那条
  // 由 core/bank/parse.js:63-72 处理，这里钉住它在 loader 接缝上确实能到 unit.extra。
  const front = GOOD_FRONT + "\nruns_local: partial\nneeds:\n  - vram\n  - nvcc"
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), {
    path: "database/mvcc.md",
  })
  assert.ok(res.unit, JSON.stringify(res.warnings))
  assert.deepStrictEqual(res.unit.extra.needs, ["vram", "nvcc"])
})

test("loader C：没有附加字段时 extra 落缺省（runs_local = 空串，未标注）", function () {
  const res = loaderC.parseUnitFile(makeUnitFile(GOOD_FRONT, GOOD_BODY), {
    path: "database/mvcc.md",
  })
  assert.ok(res.unit)
  // 缺省是「未标注」的空串，不是 "no"——"no" 是「明确断言本机跑不了」。
  // 算法轨与数据库轨的存量单元从未声明过本机可跑性，落 "no" 等于替它们做了断言。
  assert.strictEqual(res.unit.extra.runs_local, "")
  assert.deepStrictEqual(res.unit.extra.needs, [])
  assert.strictEqual(res.unit.extra.fallback, "")
  assert.strictEqual(res.unit.extra.timeout_s, 30)
})

test("loader C：附加字段的脏值被归一，不让单元整个报废", function () {
  const front = GOOD_FRONT + "\nruns_local: 胡说\nneeds: [vram, 外星]\ntimeout_s: abc"
  const res = loaderC.parseUnitFile(makeUnitFile(front, GOOD_BODY), {
    path: "database/mvcc.md",
  })
  assert.ok(res.unit, JSON.stringify(res.warnings))
  // 脏值不是「断言跑不了」，归回未标注的空串。
  assert.strictEqual(res.unit.extra.runs_local, "")
  assert.deepStrictEqual(res.unit.extra.needs, ["vram"])
  assert.strictEqual(res.unit.extra.timeout_s, 30)
})

test("带 tol 的用例：丢弃 tol 并留中文警告", function () {
  const front = [
    "id: algo:lc-00007",
    "track: algorithm",
    "kind: problem",
    "title: 反转整数",
    "graded: user",
    "status: draft",
  ].join("\n")
  const body = [
    "## 题面",
    "",
    "题面",
    "",
    "## 测试用例",
    "",
    "| input | expect | tol |",
    "|---|---|---|",
    "| 1.5 | 1.5 | tol=1e-6 |",
    "",
  ].join("\n")
  const res = loaderC.parseUnitFile(makeUnitFile(front, body), { path: "algorithm/lc-00007.md" })
  assert.ok(res.unit)
  assert.equal(res.unit.asserts.length, 1)
  assert.equal(res.unit.asserts[0].cmp, "exact")
  assert.ok(
    res.warnings.some(function (w) {
      return w.indexOf("用例 1 带 tol 参数，v1 按精确比对处理") !== -1
    }),
    JSON.stringify(res.warnings)
  )
})

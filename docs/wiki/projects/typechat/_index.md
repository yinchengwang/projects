---
project: typechat
page_type: overview
display_name: typechat
repo: https://github.com/microsoft/TypeChat
license: MIT
language: JavaScript
stars: 8695
stars_as_of: 2026-11-29
refs:
  - path: typescript/src/typechat.ts
    symbols: [stripNulls]
  - path: typescript/src/model.ts
    symbols: [getTemperatureOptions]
  - path: typescript/src/ts/validate.ts
    symbols: [projectView]
  - path: typescript/src/ts/compiler.ts
    symbols: [findDiagnostic]
---

# typechat

## 一句话职责

typechat 的机制参考页：覆盖它在 6 个机制分组里的 32 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（32 篇 / 6 组）

### A 类型到 prompt 的翻译入口

- [createJsonTranslator 把模型与校验器绑成一个翻译器](a01-create-json-translator.md)
- [schema-first prompt 与 system/user 分层](a02-schema-first.md)
- [createSystemPrompt 与 getSchemaText 的类型注入](a03-create-system-prompt-get-schema-text.md)
- [legacy 布局与 getLegacyPromptParts 迁移钩子](a04-legacy-get-legacy-prompt-parts.md)

### B 回复解析、校验与修复

- [花括号截取与 JSON 解析失败出口](a05-j-s-o-n.md)
- [stripNulls 的可选属性清理](a06-strip-nulls.md)
- [schema 校验与 validateInstance 的串联](a07-schema-validate-instance.md)
- [一次修复循环与诊断回填](a08-topic08.md)
- [attemptRepair=false 与一次性失败](a09-attempt-repair-false.md)
- [failure 结果里的 rejected data 与 responseText](a10-failure-rejected.md)

### C 校验器家族

- [TypeScript 虚拟编译器上的 JSON 校验链](a11-type-script-j-s-o-n.md)
- [schema-only preflight 与唯一符号](a12-schema-only.md)
- [字符串枚举的 wire 类型回填](a13-wire.md)
- [Zod schema 到 TypeScript 文本的转换](a14-zod-schema.md)
- [Zod safeParse 校验与诊断路径](a15-zod-safe-parse.md)

### D 程序翻译与安全求值

- [Program/@steps 的数据驱动程序表示](a16-program-steps.md)
- [createModuleTextFromProgram 到类型检查](a17-create-module-text-from-program.md)
- [evaluateJsonProgram 的安全求值](a18-evaluate-json-program.md)
- [createProgramTranslator 的 prompt 覆写](a19-create-program-translator-prompt.md)
- [本地解析器与模型路径的分流](a20-topic20.md)

### E 模型接入、传输与元数据

- [createLanguageModel 按环境变量选 OpenAI/Azure](a21-create-language-model-open-a-i.md)
- [Chat Completions 与 Responses API 双协议](a22-chat-completions.md)
- [configured-client 适配与 temperature 约定](a23-configured-client.md)
- [模型请求的重试、超时与响应上限](a24-topic24.md)
- [代理配置与 token provider](a25-token-provider.md)
- [响应元数据与 token 用量聚合](a26-token.md)

### F Python 侧实现与迁移

- [Python 类型到 TypeScript 声明的转换](b01-python-type-script.md)
- [Python 翻译器的循环与 legacy 检测](b02-python-legacy.md)
- [pydantic 严格校验与诊断格式化](b03-pydantic.md)
- [httpx 模型的重试、限流与取消](b04-httpx.md)
- [多 schema 路由与分类翻译器](b05-schema.md)
- [TS 与 Python 双实现的能力对齐与差异](b06-python.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/microsoft/TypeChat`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [typechat 源码仓库](https://github.com/microsoft/TypeChat)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。typechat 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。

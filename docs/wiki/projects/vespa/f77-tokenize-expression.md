---
project: vespa
feature: tokenize-expression
title: TokenizeExpression：把语言分析写进标注，让原文继续可展示
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/TokenizeExpression.java
    symbols: [TokenizeExpression, linguistics, config, doExecute, setInputType, setOutputType, toString, equals]
  - path: indexingslanguage/src/main/javacc/IndexingParser.jj
    symbols: [tokenizeExp]
---

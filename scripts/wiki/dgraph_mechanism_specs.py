# -*- coding: utf-8 -*-
"""Dgraph 机制清单：一个条目 = 一个机制单元 = 一页。refs 已逐符号词边界验证。"""

GROUP_ORDER = [
    'A-解析与规划',
    'B-存储与索引',
    'C-事务与共识',
    'D-Schema与导入',
    'E-GraphQL层',
]

MECHANISM_SPECS = [
    {
        "feature_group": 'A-解析与规划',
        "feature": 'dql-lex-parse',
        "title": 'DQL 词法状态机与查询解析',
        "page_file": 'a01-dql-lex-parse.md',
        "boundary": 'DQL 文本到 api.Request/GraphQuery 的解析、变量替换与依赖检查；不含执行',
        "refs": [
            {"path": 'dql/dql.go', "symbols": ['ParseDQL']},
            {"path": 'dql/state.go', "symbols": ['lexQuery']},
            {"path": 'dql/parser.go', "symbols": ['ParseWithNeedVars', 'checkDependency', 'getQuery']},
        ],
    },
    {
        "feature_group": 'A-解析与规划',
        "feature": 'subgraph-join',
        "title": 'SubGraph 展开、过滤与递归遍历',
        "page_file": 'a02-subgraph-join.md',
        "boundary": '把 GraphQuery 树翻译为 SubGraph 并展开执行；含 expand/recurse/shortest；不含词法',
        "refs": [
            {"path": 'query/query.go', "symbols": ['ToSubGraph', 'ProcessGraph', 'expandSubgraph']},
            {"path": 'query/recurse.go', "symbols": ['expandRecurse']},
            {"path": 'query/shortest.go', "symbols": ['priorityQueue']},
        ],
    },
    {
        "feature_group": 'B-存储与索引',
        "feature": 'posting-list',
        "title": 'Posting List 分层与倒排读取',
        "page_file": 'b01-posting-list.md',
        "boundary": 'posting.List 的可变层/提交层、Badger 多版本读取与拆分；不含 token 生成',
        "refs": [
            {"path": 'posting/list.go', "symbols": ['NewList', 'Iterate', 'setMutationAfterCommit']},
            {"path": 'posting/mvcc.go', "symbols": ['ReadPostingList', 'GetNew']},
        ],
    },
    {
        "feature_group": 'B-存储与索引',
        "feature": 'tokenizer-index',
        "title": 'Tokenizer 谓词索引与键布局',
        "page_file": 'b02-tokenizer-index.md',
        "boundary": 'tokenizer 注册/生成与索引边维护、x 键前缀布局；不含 posting 层读取',
        "refs": [
            {"path": 'posting/index.go', "symbols": ['indexTokens', 'addIndexMutations']},
            {"path": 'tok/tok.go', "symbols": ['BuildTokens', 'GetTokenizer']},
            {"path": 'tok/bleve.go', "symbols": ['setupBleve', 'uniqueTerms']},
            {"path": 'x/keys.go', "symbols": ['DataKey', 'IndexKey']},
        ],
    },
    {
        "feature_group": 'C-事务与共识',
        "feature": 'oracle-txn',
        "title": 'startTs/commitTs 与 Oracle 冲突裁决',
        "page_file": 'c01-oracle-txn.md',
        "boundary": 'posting.Txn、pendingTxns、waiters 与提交落盘；不含 Raft 提案流程',
        "refs": [
            {"path": 'posting/oracle.go', "symbols": ['NewTxn', 'RegisterStartTs', 'ProcessDelta']},
            {"path": 'worker/mutation.go', "symbols": ['CommitOverNetwork']},
        ],
    },
    {
        "feature_group": 'C-事务与共识',
        "feature": 'raft-apply',
        "title": 'Raft 提案、Apply 通道与 WAL',
        "page_file": 'c02-raft-apply.md',
        "boundary": 'alpha 节点提案串行化、applyCommitted 分派与 raftwal 持久化；zero 仅职责边界',
        "refs": [
            {"path": 'worker/proposal.go', "symbols": ['proposeAndWait']},
            {"path": 'worker/draft.go', "symbols": ['applyCommitted', 'applyMutations']},
            {"path": 'raftwal/storage.go', "symbols": ['InitEncrypted']},
        ],
    },
    {
        "feature_group": 'D-Schema与导入',
        "feature": 'schema-types',
        "title": '谓词 Schema、类型与指令解析',
        "page_file": 'd01-schema-types.md',
        "boundary": '谓词/类型的文本解析、指令约束与内存 schema 状态装载；不含数据导入',
        "refs": [
            {"path": 'schema/parse.go', "symbols": ['Parse', 'parseDirective', 'parseScalarPair']},
            {"path": 'schema/schema.go', "symbols": ['State', 'LoadFromDb']},
        ],
    },
    {
        "feature_group": 'D-Schema与导入',
        "feature": 'upsert-nquads',
        "title": 'upsert 块与 N-Quads 边展开',
        "page_file": 'd02-upsert-nquads.md',
        "boundary": 'upsert 文本解析、N-Quads 值转换与通配符边展开；不含 schema 解析',
        "refs": [
            {"path": 'dql/parser_mutation.go', "symbols": ['ParseMutation', 'parseUpsertBlock']},
            {"path": 'dql/mutation.go', "symbols": ['TypeValFrom', 'ParseUid']},
            {"path": 'query/mutation.go', "symbols": ['ApplyMutations', 'ExpandEdges']},
        ],
    },
    {
        "feature_group": 'E-GraphQL层',
        "feature": 'graphql-schema-gen',
        "title": 'GraphQL 模式生成与校验',
        "page_file": 'e01-graphql-schema-gen.md',
        "boundary": 'GraphQL SDL 到生成式查询/变更字段的展开与校验；不含 DQL 解析',
        "refs": [
            {"path": 'graphql/schema/schemagen.go', "symbols": ['FromString', 'NewHandler', 'genDgSchema']},
        ],
    },
    {
        "feature_group": 'E-GraphQL层',
        "feature": 'graphql-rewrite',
        "title": 'GraphQL 到 DQL 的查询与变更重写',
        "page_file": 'e02-graphql-rewrite.md',
        "boundary": 'GraphQL 解析器把字段/过滤/鉴权规则重写为 DQL；不含 schema 生成',
        "refs": [
            {"path": 'graphql/resolve/query_rewriter.go', "symbols": ['NewQueryRewriter', 'rewriteAsGet']},
            {"path": 'graphql/resolve/mutation_rewriter.go', "symbols": ['NewAddRewriter', 'NewUpdateRewriter']},
        ],
    },
]

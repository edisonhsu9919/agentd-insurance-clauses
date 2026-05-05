保险条款库扩展提供结构化条款召回能力。

主入口是 `clause_search`：

- 支持单条 `query` 或最多 3 条 `queries`。
- 兼容旧参数 `q`。
- 每条查询最多返回 10 个候选。
- 候选直接包含完整条款原文、置信度、排序和 match reasons。
- 你应基于候选原文判断保障范围、除外责任、赔付条件和适用条件，不要把召回排序直接当最终结论。

批量条款比对应由 skill 分批调用 `clause_search`，每批最多 3 条待匹配条款。不要一次性把几十条或几百条条款塞进工具。

辅助工具保留但不作为常规召回链路：

- `clause_catalog`：只用于概览条款库类型和分类。
- `clause_read`：通常不需要调用，因为 `clause_search` 已返回原文。
- `clause_match_batch`：不再推荐；多条查询请使用 `clause_search.queries`。

这些工具只用于已审核入库条款的召回与比对，不用于导入审核 commit。

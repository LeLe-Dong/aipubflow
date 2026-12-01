# 写作前联网检索

平台在拉起写作 agent 之前，先用 MiniMax M Plan 官方联网搜索抓一轮公开资料，
整理成 `research.md` 交给 agent。

模型、Provider 和搜索统一使用：

```text
provider: minimax-cn
model: MiniMax-M3.1-Flash
credential: MINIMAX_CN_API_KEY
```

## 它怎么工作

1. 从主题和 brief 里生成 3 条查询；
2. 并发调用 MiniMax M Plan 的 `/v1/coding_plan/search`；
3. 按 URL 去重，取标题、摘要、日期和链接写成 `research.md`；
4. 写作提示词要求 agent 优先引用资料卡里的来源，资料卡里没有的数字不要猜；
5. 结果和耗时写进 `research.json`，任务详情的工作流里会多一个「查资料」节点。

没有配置 MiniMax M Plan 凭据、凭据失效、超时或搜索无结果时，平台会跳过这一步，
agent 仍然按原来的方式自己搜索，任务不会因此失败。

## 配置

不需要额外搜索 Key。设置页只显示当前统一模型，并提供“测试联网检索”。
使用服务器已有的 `MINIMAX_CN_API_KEY`，与写作、压缩、图像理解和辅助任务共用。

## 检索约束

- 必须实际调用 MiniMax 官方搜索，不接受模型凭记忆生成的链接；
- 优先官方文件、政府部门、研究机构和原始报道；
- 不凭模型记忆补链接、日期或摘要；
- 最多 3 条查询、合计返回 15 条，重复 URL 自动删除。

## 代码位置

- `console/research.py`：并发检索、解析结果、去重、资料卡渲染；
- `console/app.py`：`pre_research()`、`/api/research/config`、`/api/research/test`；
- 部署时 `deploy.sh --server` 会把 `research.py` 一起推到服务器。

只想验证链路是否通，可以在服务器上执行：

```bash
python3 - <<'PY'
import sys
sys.path.insert(0, "/root/content-console")
import research
print(research.probe())
PY
```

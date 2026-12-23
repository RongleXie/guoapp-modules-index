# 糖果模块公开索引

本仓库通过 GitHub Actions 直接抓取三个公开索引，校验条目并发布合并结果。应用接入地址如下。

https://raw.githubusercontent.com/RongleXie/guoapp-modules-index/main/index.json

## 每日同步

工作流 [Sync public module index](.github/workflows/sync.yml) 在 `main` 分支执行。计划时间为每天 UTC 03:17（北京时间 11:17），实际启动可能延迟。也可在 Actions 中选择 **Run workflow** 手动执行。正常同步时将 `approval` 留空。

工作流先运行离线测试，再抓取、合并和复核输出。索引和报告均无变化时，任务成功结束并显示 `No changes`。只有文件发生变化才创建提交。请在 Actions 运行摘要查看触发方式、各来源地址和条目数、镜像回退、增删数量及发布结果。

## 来源和合并规则

优先顺序为 `guoapp-official`、`jqk4388-private`、`zhao-zg`。各源的 GitHub Raw、jsDelivr 和 GitHub API 地址见 [合并脚本](scripts/merge_indexes.py)。每个地址最多尝试三次。连接中断、超时、HTTP 408、429 或服务端错误会重试，耗尽后记录原因并尝试下一个地址。已返回的内容损坏、格式错误或超过 2 MiB 时停止同步。

- 输入必须为整数 `format = 1` 且 `modules` 为非空数组。ID、名称、版本、仓库和标签必须是非空字符串，`api` 为非负整数，`adult` 为布尔值。根目录模块可省略 `path` 或使用空字符串。
- 版本仅支持数字点分形式，可带小写 `v` 前缀，最多 128 个字符。按数字逐段比较并忽略末尾零，`1.10` 高于 `1.9`，`v1.0` 等于 `1`。预发布和其他后缀按无效版本处理。
- 同一 ID 依次比较版本、API、来源优先级。完全相同时保留该来源中靠前的条目。结果按 ID 排序，`sources` 列出所有提供该 ID 的有效来源。
- 脚本检查 `manifest.json` 和 `main.js` 的 SHA-256 字段格式，并比较前后摘要。模块文件由上游提供，客户端仍需校验实际下载内容，更新缓存时应同时检查仓库和摘要。

## 发布保护和人工核对

任一来源抓取失败、索引格式错误、源为空或没有有效条目时，工作流失败并保留上一次发布。确认码无法跳过这些检查。

以下变化会暂停发布，等待维护者核对。

- 合并索引或任一来源丢失至少 20% 的原有有效 ID。按 ID 集合计算，新增条目不能抵消移除数量。
- 某来源存在无效条目，同时丢失了原有有效 ID。
- 原有模块切换获选来源或仓库、版本回退，或版本相同但任一文件的 SHA-256 变化。

1. 查看失败运行的摘要和合并日志，核对 `Review` 行列出的变化、上游发布记录及对应文件。发现上游异常时等待修复，重新执行普通同步。
2. 若确认所有变化均符合预期，复制该次运行 `manual approval` 后的 64 位确认码。在 **Run workflow** 选择 `main`，将其填入 `approval` 并执行。
3. 工作流重新拉取数据。确认码绑定上次发布的索引、本次三个来源的快照摘要及待核对事项。数据变化后旧码失效，需要重新核对。确认码公开可见，手动执行权限由 GitHub 仓库控制。

## 报告和本地验证

[`sync-report/`](sync-report/) 公开保存各源原始快照、来源地址和原始字节摘要（`sources.json`）、无效条目及原因（`invalid.json`）。`conflicts.json` 按冲突 ID 记录所有候选、唯一胜出项、胜出原因及同版本摘要差异。摘要中的 `conflicts` 按 ID 计数，`comparisons` 按每组候选数减一后求和。

在仓库根目录使用 Python 3.10 或以上版本运行，无需第三方依赖。Actions 使用 Python 3.12。

```sh
# 离线运行回归测试并复算当前快照，不修改发布文件
python -B -m unittest discover -s tests -v

# 联网更新本地 index.json 和 sync-report，检查通过后写入，不执行 Git 推送
python scripts/merge_indexes.py
```

本地核对通过后可使用 `python scripts/merge_indexes.py --approve <确认码>` 重试。请勿在未核对变更的情况下自动填入确认码。

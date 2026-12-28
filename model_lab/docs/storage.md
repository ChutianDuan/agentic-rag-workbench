# 上传文件与业务数据迁移

[技术手册](README.md) · [本地模型资产](../assets/README.md) · [数据库与状态](数据库关系.md) · [验收步骤](validation.md)

## 先分清三类文件

| 数据 | 默认位置 | 迁移原则 |
| --- | --- | --- |
| 模型、语料、适配器和实验报告 | `assets/` | 目录结构见[资源清单](../assets/README.md)，运行时读取 `MODEL_ASSETS_DIR` |
| 业务原件与 MySQL 记录 | `data/uploads/`、`documents` | 保留文件名、内容、所有者和文档编号。路径单独校验 |
| 向量与索引状态 | `data/lancedb/`、`document_indexes`、`doc_chunks` | 同步版本、维度和归一化策略。必要时用原件重新建库 |

[网关上传](../application/gateway/src/handlers/DocumentHandler.cc)与 [Python 文件存储](../application/rag/infra/storage.py)对工程内的文件写入相对路径。例如 `data/uploads/a.md` 由当前工程根定位。显式挂载到工程外的目录记录绝对路径，API、Worker 与网关都必须能访问。`STORAGE_ROOT`、`UPLOAD_DIR`、`LANCEDB_PATH` 分开配置，更换其一时逐项检查。开发与压测建议使用独立的上传目录、数据库、队列和向量表。

## 一次性核对迁移记录

新环境没有历史文档时跳过本节。历史表中的绝对路径不会随目录移动而改变。对已搬到本工程 `data/uploads/` 的原件，使用 [relocate_uploads.py](../scripts/relocate_uploads.py) 逐条对照。

1. 切换到应用 Python 环境。确认连接的是预期 MySQL 实例。请核对目标主机、端口和库名，连接配置从当前工程的 `.env` 或导出的环境变量加载，需提供目标库凭据。
2. 先做只读预演。`--previous-root` 用于解释记录里的原绝对路径。原工程就在本目录上一级时传 `..`。传入其他位置时要用原来的绝对路径。
3. 工具仅考虑原根的 `data/uploads/<文件名>` 绝对路径和早期 `uploads/<文件名>` 相对路径。新位置要有同名普通文件，通过长度和完整 SHA-256 校验。若多个候选指向同一路径，或已有文档使用目标路径，整组跳过，避免删除一条文档误删另一条的原件。缺失文件、哈希不符、符号链接和其他目录也不会被自动重绑定。
4. 对照总数与拟更新的文档 ID。未变化的行可能已正确、位于外部存储或缺少可核对的原件，需按实际情况判断。

```bash
python -c 'from application.rag.core.config import MYSQL_HOST, MYSQL_PORT, MYSQL_DATABASE; print(MYSQL_HOST, MYSQL_PORT, MYSQL_DATABASE)'
python -m scripts.relocate_uploads --previous-root ..
```

**以下操作会修改目标库。** 先停止对相关记录的并发写入，留存一致的数据库和文件备份，确认预演输出。备份文件包含文档 ID、哈希和路径，选择持久、私有、未被版本控制的目录。只对已授权的目标执行。

```bash
mkdir -p .run
backup_dir=$(mktemp -d .run/paths-XXXXXXXX)
python -m scripts.relocate_uploads --previous-root .. \
  --apply --backup "$backup_dir/documents.json"
python -m scripts.relocate_uploads --previous-root ..
```

写入前，工具以专有权限独占创建备份文件，已存在则拒绝覆盖。事务内先用 `SELECT … FOR UPDATE` 重读全部文档的编号、路径、摘要及长度，与预演快照不一致就停止。该检查会短暂锁住文档表内记录，请在维护窗口执行。每条更新都校验文档 ID、原路径、摘要及字节数。并发修改导致匹配数异常时回滚整批。仅更新 `storage_path`，保留 `updated_at`。相同输入再次预演时应无待更新记录。工具不复制文件、不改正文或索引，也不把两个同内容的文档合用一个文件。

## 验证和恢复

- 用文档详情核对编号、文件名、存储位置和索引状态。用原用户的会话按文档检索，点击引用并对照片段。已有索引命中不能单独证明原文件可读。
- 如果原件缺失，从可信备份恢复到对应文件名，再核对字节数和 SHA-256。已有片段或同内容文件不足以确认文件所有权。不要批量按文件名后缀或哈希合并记录。
- 如需撤销路径调整，先暂停写入。由数据库维护者对照备份中的 `id`、`new_path`、`sha256` 和 `size_bytes` 确认记录未再次变化，再在事务内恢复备份中的 `storage_path`。恢复旧值前确认相应文件可读。
- LanceDB 备份只覆盖向量目录。恢复需要维护窗口，先复制到目标同级的临时目录再切换。保留原库的 `.pre_restore_` 副本直到查询验收完成。内部维护接口见[接口与联调](api.md#7-内网接口和实现入口)。

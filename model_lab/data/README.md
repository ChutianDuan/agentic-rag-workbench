# 本地业务数据

此目录只提交本说明。上传文档、用户数据、向量库及历史索引保留在部署环境。新建环境时可由应用写入测试文档并建立索引。

| 默认位置 | 用途 |
| --- | --- |
| `uploads/` | 网关或 Python 服务保存的上传原件 |
| `lancedb/` | 当前检索服务使用的向量表 |
| `indexes/` | 已有的离线 FAISS 索引与映射文件 |

在 [工程配置](../.env.example) 中分别设置 `STORAGE_ROOT`、`UPLOAD_DIR` 和 `LANCEDB_PATH`。网关、API 和 Worker 需要访问相同的上传目录，API 和 Worker 应指向同一份向量数据。恢复已有环境前，按[业务数据迁移说明](../docs/storage.md)核对数据库、文件路径及索引版本。

模型权重、训练语料和实验报告的位置见[本地资源清单](../assets/README.md)。

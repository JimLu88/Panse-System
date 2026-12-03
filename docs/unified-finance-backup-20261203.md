# 新并行财务的备份与恢复

新财务库位于 `storage/unified-finance-shadow`，与 PostgreSQL 旧账独立。原有 PostgreSQL 备份继续运行；新服务每天北京时间 03:30 备份新财务库，启动时补当天缺失的备份，每天最多尝试三次。已完成的同日备份不重复生成，旧备份不自动删除。

唯一正式发布入口在 API/Web 同版验收后，持原 NAS 发布锁安装独立 `finance-backup.nas.yml` 并启动 `finance-backup`。服务使用同版 API 镜像，覆盖默认启动命令，不运行数据库迁移、API、财务计算或通知；无网络、无 PostgreSQL 和飞书凭据。只挂载新财务状态和既有备份目录。

NAS 内核不支持 CFS CPU 配额，备份服务使用 `cpu_shares: 128` 降低竞争时的调度权重，并保留 256 MiB 内存限制；CPU 权重不是半核硬上限。

备份包含：两份 SQLite 数据库、人工备注及处理记录、月结资料、固定费用规则、当前及保留检查点、所有财务批次归档、运行状态历史和变更队列。按照运行程序的锁顺序取得单写锁，并用 SQLite 在线备份读取完整已提交事务，不能只复制正在使用的主数据库文件。所有文件具有 SHA256 清单；归档另按原财务摘要核验。完成后原子改名，半成品保留为未完成状态。

备份保存在 NAS `backups/unified-finance`。恢复必须给一个不存在的新目录，程序拒绝覆盖原目录。恢复后自动运行关闭，并增加一次“需要重新核对来源”的事件；不会直接恢复飞书写入或自动切换旧账。

容器内命令：

```text
python -m app.cli.unified_finance_backup backup
python -m app.cli.unified_finance_backup verify /backups/unified-finance/<备份编号>
python -m app.cli.unified_finance_backup restore /backups/unified-finance/<备份编号> --destination /backups/finance-restore-check-<编号>
python -m app.cli.unified_finance_backup health
```

镜像回滚不代替数据恢复。恢复演练的文件数、SQLite 完整性、原备注及规则对比、归档摘要、恢复后停用状态须分别核验；服务运行不等于备份已成功完成。

明确拒绝的创建请求，其原始写入意图、零创建回读和恢复依据保存在 `rejected-creates`，随检查点一起备份并校验；恢复后不能丢失这些处理依据。

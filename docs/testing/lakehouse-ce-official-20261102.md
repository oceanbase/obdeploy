# 开源湖库与日志服务：指定构建 RPM 验收

日期：2026-11-02。测试代码提交：`aac76909abc3d42f8bd785e296eb53c688ee19e6`，基于 `dev_4.8.0` 的 `3ce9fa403822546e7fe6e98df8d2d2c554f6aec9`。后续文档提交不改变已测试的产品代码。

## 原始制品

- Observer 与 libs：[oceanbase.ai-ce，构建 8](https://work.oceanbase-dev.com/obartifact/project/plan/builds/detail?projectName=oceanbase.ai-ce&projectType=rpm&planTag=990000001&buildNum=8)。
- 日志服务：[oblogservice-ce，构建 4](https://work.oceanbase-dev.com/obartifact/project/plan/builds/detail?projectName=oblogservice-ce&projectType=rpm&planTag=991000001&buildNum=4)。

| RPM 文件 | SHA256 |
| --- | --- |
| `oceanbase.ai-ce-4.6.3.0-82026110121.al8.x86_64.rpm` | `88376e46812cc0b33fe7db31c3b580130fcbef1a080794a80c3b9e8b5c28f242` |
| `oceanbase.ai-ce-libs-4.6.3.0-82026110121.al8.x86_64.rpm` | `a8c19bb3efce2fa9ab73d71b13a37506224ee71080c20f4b5b0b00cf6e638fa9` |
| `oblogservice-ce-1.3.3-42026110118.al8.x86_64.rpm` | `fa5beef4c8c75ed01799552ba2bed2942acb3b0eafd20652544fb9d51494e176` |

测试直接导入上述原始 RPM，包的名称、版本、release、架构和 SHA256 与构建页面一致。运行库来自同次构建的 libs 包；运行时依赖闭包不需要另装 `libpalf`。

包头 `RSAHEADER:pgpsig` 均为 `(none)`；本轮完成来源和完整性核验，没有签名链验证结论。

## 环境与边界

- 真实测试机：`11.161.204.52`，控制器用户 `gaoyunshan.gys`。
- 专用 Docker 内网、独立 OBD_HOME、独立 MinIO 及数据目录，无宿主机端口映射。
- x86_64、Debian 13 / GLIBC 2.41；从上述代码编译的 PyInstaller 冻结 `obd` 可执行文件，Python 3.11 构建。部署及生命周期均执行该二进制，不使用开发入口代替。
- 1 个 Observer、3 个同机日志服务实例；独立 MinIO 的 `ce-data`、`ce-log` 桶。`minio`、`ce-data.minio`、`ce-log.minio` 同时解析到本轮 MinIO。
- 运行容器上限 8 CPU / 32 GiB；Observer memory_limit 12 GiB、system_memory 2 GiB、datafile_size 最终 128 GiB；每个日志服务 memory_limit 2 GiB、log_disk_size 2 GiB。路径和端口均为本轮专用。
- SQL 使用 OBD 默认 MySQL `test` 租户，默认空密码、`%` 白名单，仅用于这个隔离测试环境；集群 SYS 密码由 OBD 生成，未写入报告。

三个同机日志服务实例用于验证部署编排及生命周期，不构成跨主机高可用测试。ARM、原生 EL8、OBD 整包 RPM 构建、升级、备份恢复及长时间压力测试不在本轮结论范围。

这些 `.al8` RPM 声明了 GLIBC 2.32 依赖，因此不能由本轮结果推导它们兼容仅有 GLIBC 2.28 的 EL8 环境；这属于制品运行环境约束。

## 验收结果

| 验收项 | 结果 |
| --- | --- |
| `python3 -m pytest -q tests service/tests` | 801 passed，8 warnings |
| 实际 `obd mirror clone` / 本地制品选择 | 通过；导入原始 Observer、libs、logservice 三个 RPM，配置固定版本和 release |
| `obd cluster deploy` / `start --strict-check` | 通过 |
| 湖库运行模式 | SQL 确认 `ob_startup_mode=shared_storage` |
| OBShell | 包内版本 `4.3.2.0-52025092411`；SDK 身份 `CLUSTER AGENT`；白屏 HTTP 200 |
| 独立 OBClient | 从宿主机直连测试容器 SQL 端口成功，返回 CE 4.6.3.0 及 shared_storage |
| 默认租户及业务读写 | 通过；写入 128 行确定性数据并逐行校验 |
| 3 轮连续 `obd cluster restart` | 通过；每轮进程更新、全量数据校验及恢复后追加写入均通过 |
| `obd cluster stop` → `start --strict-check` | 通过；131 行数据全量比对一致 |
| 最终停止与端口关闭 | 通过；Observer、OBShell、三个日志服务均退出，9 个端口均关闭 |
| 对象存储 | ce-log 8 个对象、268474080 字节；ce-data 8178 个对象、206071406 字节 |

每轮重启检查 Observer、OBShell 守护/服务进程及三个日志服务的 PID 更新；检查 SQL、OBShell 接管、Dashboard、九个服务端口以及全量业务数据。每轮恢复后追加一行并重新校验，最终为 131 行，内容 SHA256 为 `d9cadd7d6d104cdc4a309cae95b02852d33ebe466e86c6be09c20795c5860aef`。

## 执行中发现和处理

1. 预检对解压目录执行 `ldd` 时，需要显式加入配套 libs 的目录；实际部署由 OBD 按安装映射安装运行库并设置启动环境。此处修正了测试脚本的预检环境。
2. OBShell 正常包含守护进程和服务子进程。测试脚本改为检查两个进程的父子关系、PID 文件、API 与端口，修正原来的单进程假设。
3. 初始 20 GiB 数据文件不足以容纳默认租户资源，内核拒绝创建资源池并返回 DATA_DISK 不足。失败后查询确认 `test` 租户、`test_pool` 和 `test_unit` 均无残留。通过真实 PTY 编辑器执行 `obd cluster edit-config`，仅把 `datafile_size` 改为 128G，再执行 `obd cluster reload`；Observer PID 保持不变，期间 10 次 SQL 探测无错误。查询确认持久配置和数据库有效值均为 128G，再次创建租户成功。

4. 首次在重启命令返回后立即连接业务租户，出现 `8001 Server is initializing`。后续验收增加最多 120 秒的租户恢复等待，仅重试该初始化错误；数据不符及其他 SQL 错误立即失败，逐轮记录恢复时间和初始化响应次数。SYS 就绪、业务租户就绪、数据一致是三个分别验证的结果。三轮重启的就绪检查分别耗时 2.104、2.114、0.104 秒，停启后为 0.097 秒；前两轮分别观测到两次初始化响应，其余两次没有。

上述处理没有改变本次适配的产品代码，也未更换或重打 RPM。数据库、对象存储和控制器证据保留在测试机专用目录，最终停止了本轮服务和两个专用容器，保留数据及证据，机器上已有部署未改动。

冻结 OBD 二进制 SHA256：`51cbf7076bcd01a8e6ab58aefa13d1b7fe61c6fd1b484024b12db713ec55f753`。测试机证据目录为 `/home/gaoyunshan.gys/codex-tests/lakehouse-ce-official-20261102/evidence`；配置和凭据位于独立受限目录，未包含在脱敏证据中。

## 复验入口

按[开源湖库使用说明](../lakehouse-ce.md)及[配置示例](../../example/oblogservice/oceanbase-ai-ce-with-oblogservice-ce-example.yaml)准备环境，逐个导入本页列出的三个 RPM，固定版本和 release。使用不同的部署名、数据目录、对象存储桶及控制器目录，完成主机预检后执行：

```bash
obd cluster deploy <deployment> --config <reviewed-complete-config.yaml>
obd cluster start <deployment> --strict-check
obd cluster display <deployment>
obd cluster tenant create <deployment>
obd cluster tenant show <deployment>
obd cluster restart <deployment>
obd cluster stop <deployment>
obd cluster start <deployment> --strict-check
obd cluster stop <deployment>
```

复验时同时检查真实 SQL 数据、运行模式、OBShell API、进程和监听端口，不能只用命令退出码判定成功。原始配置和凭据只保存在权限受限的测试目录中。

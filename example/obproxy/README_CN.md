# 商业版 OBProxy：使用与测试验收说明

## 1. 本次变更与测试范围

- 目标分支：`dev_4.8.0`；开发分支：`codex/support-commercial-obproxy-4.8`。
- 使用商业版组件名 **`obproxy`**，不是 `obproxy-ce`。
- 现有插件已匹配本次商业 RPM，无需创建软链，也没有修改运行时逻辑。本次补齐配置示例、使用说明及回归测试。
- 本文只部署 OBProxy，连接已有 OceanBase 集群；不会创建数据库集群、租户或用户。
- 开发侧已验证本地包导入、部署、启动、查看、重启、停止、停止后再启动，以及 `root@proxysys` 管理端登录。完整测试集 145 项通过，其中本次新增 20 项。
- **待测试侧补齐**：基于实际 OBD 构建产物验证、后端租户 SQL 路由、与目标 OceanBase 版本的兼容性，以及社区版部署回归。跨版本升级、其他架构未验证，不包含在已有通过结论中。

## 2. 环境与安装包

准备一套独立测试环境：Linux x86_64、可用的非回环网卡、空闲的部署路径和端口、到目标 OBProxy 节点的 SSH 通道，以及到已有 OceanBase 集群的网络通道。不要覆盖现有部署。容器不能只使用 loopback 网络。

使用包含本分支的 OBD 测试构建，记录 `obd --version` 输出。当前变更未发布，不能仅凭本说明认定任意已安装版本包含新示例。开发验证使用的是 `dev_4.8.0` 基线 `bc459a36b` 的源码运行方式，不是已发布 OBD RPM。

准备兼容的 SQL 客户端（下文使用 `obclient`）及其依赖。所有 OBD 操作使用同一个控制机用户，避免混用不同用户的本地镜像和部署记录。

本次开发验证所用商业包：

```text
obproxy-4.4.2.0-142026093010.el7.x86_64.rpm
SHA-256: 335073523cf542d3b9ee5ce54cc8ea36687bbf65539ab2ee4f3e57b701aeb00d
OBD package_hash: 1425e05e1652df2555c97882805ba9e0ce30ca60
```

SHA-256 是开发侧下载文件的计算值，用于核对是否为同一文件，不代替发布方签名或授权校验。换包后应重新核对版本、release、架构和哈希，不能复用上述值。商业包从授权渠道获取，不使用 CE 包替代。

## 3. 导入本地 RPM

将 RPM 放到控制机当前目录，执行：

```bash
sha256sum obproxy-4.4.2.0-142026093010.el7.x86_64.rpm
obd mirror clone ./obproxy-4.4.2.0-142026093010.el7.x86_64.rpm
obd mirror list local
```

核对列表中的 `name=obproxy`、版本、release、架构；YAML 的 `package_hash` 使用列表 **md5 列**的值，不是 `sha256sum` 的值。

本次按本地包模式测试。在独立控制机上用 `obd mirror list` 记录远程源的启用状态，在部署选包期间对原先启用的源执行 `obd mirror disable <源名>`；导入、锁定本地包后部署，完成后仅对原先启用的源执行 `obd mirror enable <源名>` 恢复。不要改变共享控制机的源配置或把原本禁用的源打开。远程源的配置操作不需要修改商业插件。

## 4. 配置 YAML

从源码目录复制 `example/obproxy/obproxy-commercial-only-example.yaml`，或在包含本次变更的 OBD 安装中复制 `/usr/obd/example/obproxy/obproxy-commercial-only-example.yaml`。保存为 `commercial-obproxy.yaml` 并设置 `chmod 600 commercial-obproxy.yaml`。

下面是本次 RPM 的配置示意；**IP、SSH 用户与密钥、路径、集群名和密码必须按测试环境修改，不能直接照抄执行**：

```yaml
user:
  username: admin
  key_file: /home/admin/.ssh/id_rsa
  port: 22
obproxy:
  version: 4.4.2.0
  package_hash: 1425e05e1652df2555c97882805ba9e0ce30ca60
  servers:
    - 192.168.1.5
  global:
    home_path: /home/admin/obproxy-commercial-test
    listen_port: 2883
    prometheus_listen_port: 2884
    rpc_listen_port: 2885
    rs_list: 192.168.1.2:2881;192.168.1.3:2881;192.168.1.4:2881
    cluster_name: obcluster
    enable_cluster_checkout: false
    skip_proxy_sys_private_check: true
    enable_strict_kernel_release: false
    obproxy_sys_password: "替换为本次测试专用的强密码"
    observer_sys_password: "替换为已有集群的proxyro密码"
```

- `servers` 是 OBProxy 部署节点；`rs_list` 是已有数据库的 root server **SQL 端口**，不是 RPC 端口。
- `cluster_name` 与已有 OceanBase 集群名一致。`home_path` 必须是部署用户可写的新路径。
- `obproxy_sys_password` 用于 **OBProxy 的 `root@proxysys`**。
- `observer_sys_password` 是 **已有数据库的 `proxyro@sys`** 密码，不是数据库 `root@sys` 密码。该用户需具备当前 OB/ODP 版本要求的权限，由测试环境负责人提前准备。
- 三个兼容开关沿用现有 CE 独立部署示例，会关闭相应检查，并非商业版特有要求；需按环境安全策略确认。不要把 SQL、RPC 或 metrics 端口开放给无关网络。
- 密码只写入受保护的测试配置；不要粘贴到 Dima、聊天、命令行参数或未脱敏日志中。

## 5. 部署与管理端验证

先确认部署名 `commercial-proxy-test` 未被使用；如有同名部署，改用新的部署名并同步替换后续命令。

```bash
obd cluster list
obd cluster deploy commercial-proxy-test -c ./commercial-obproxy.yaml
obd cluster start commercial-proxy-test
obd cluster display commercial-proxy-test
```

预期：选中指定 `obproxy` 包，部署和启动成功；目标节点的进程、SQL 2883、metrics 2884、RPC 2885 监听与配置一致。OBD 启动成功不等于后端路由通过。

以下示例中的地址按配置替换，`-p` 后不写密码，在提示时输入 `obproxy_sys_password`：

```bash
obclient -h 192.168.1.5 -P 2883 -u 'root@proxysys' -p
```

进入管理端后执行：

```sql
SHOW PROXYCONFIG LIKE 'listen_port';
SHOW PROXYCONFIG LIKE 'prometheus_listen_port';
SHOW PROXYCONFIG LIKE 'rpc_listen_port';
SHOW PROXYCONFIG LIKE 'rootservice_cluster_name';
```

预期分别为 2883、2884、2885、配置的数据库集群名。查询的是 `rootservice_cluster_name`，不是 `cluster_name`。记录必要字段即可，不要上传整份可能含凭据的配置。

## 6. 后端路由与生命周期验收

使用已有的测试租户及用户，替换下例中的 `test_user`、`test_tenant`、`obcluster`，输入该**租户用户的密码**：

```bash
obclient -h 192.168.1.5 -P 2883 -u 'test_user@test_tenant#obcluster' -p
```

```sql
SELECT 1;
SELECT USER(), CURRENT_USER(), DATABASE();
```

核对返回的账号与预期测试租户，保留成功证据；不能用 `root@proxysys` 的成功结果替代本项。

仅在本次独立测试代理上验证启停，注意会中断经由它的连接：

```bash
obd cluster restart commercial-proxy-test
# 重启后重新执行管理端查询和租户 SELECT 1。
obd cluster stop commercial-proxy-test
# 核实代理进程退出、三个监听端口关闭，不只看 OBD 缓存状态。
obd cluster start commercial-proxy-test
# 再次验证管理端查询和租户 SELECT 1。
```

验收结果按以下项目逐项记录：

| 项目 | 通过标准 |
| --- | --- |
| 包身份 | 注册的组件、版本、release、架构及 package_hash 与输入一致 |
| 部署和启动 | 安装路径正确，进程存活，三个端口按配置监听 |
| 管理端 | 正确密码可登录，端口及 rootservice_cluster_name 生效 |
| 后端租户 | 正确租户凭据可经代理执行 SQL，账号和租户符合预期 |
| 重启与再次启动 | 新连接可恢复，管理端及后端 SQL 都成功 |
| 停止 | 本次实例的进程退出、监听关闭，未影响其他部署 |
| CE 回归 | 另用 obproxy-ce 包、独立名称/目录/端口验证原有 CE 流程，不混用商业映射 |

交付证据应包含 OBD 版本/构建 revision、商业包身份、脱敏 YAML、每步结果和 Trace ID。失败时先保留日志，通过 `obd display-trace <Trace ID>` 排查，不要直接删除目录或 redeploy/destroy。升级需要另行提供两个兼容版本和测试方案；本轮不以单版本启停通过推断升级可用。

# 开源湖库与 obshell

## 组件身份

| 组件 | 配置键 / RPM Name |
| --- | --- |
| 开源湖库 Observer | `oceanbase.ai-ce` |
| 配套运行库 | `oceanbase.ai-ce-libs`（按安装映射的 `$name-libs` 规则） |
| 开源日志服务 | `oblogservice-ce` |

`oceanbase.ai`、`oblogservice` 保留为原有商业版组件，不转换已有部署的身份。
新建开源湖库使用 `oceanbase.ai-ce` 依赖 `oblogservice-ce`；不同版本类型不能混配。
日志服务与湖库组合仍执行既有最低内核版本检查。

RPM 的文件名不是组件身份。导入前检查内部名称：

```bash
rpm -qp --qf '%{NAME} %{VERSION} %{RELEASE} %{ARCH}\n' /path/to/package.rpm
```

不能把普通 `oceanbase-ce` 的包直接当作湖库，也不能仅重命名 `.rpm` 文件。
应使用构建平台提供的规范名称原始 RPM，核对内部元数据及依赖闭包。

指定构建的原始 RPM 部署、OBShell 接管、业务读写和重启验收见[正式包验收记录](testing/lakehouse-ce-official-20261102.md)，其中列明了测试环境及尚未覆盖的范围。

## 使用步骤

1. 准备同架构、兼容版本的三个正式名称 RPM，并核对来源、校验和及运行库依赖。
2. 使用 `obd mirror clone /path/to/package.rpm` 分别导入；通过 `obd mirror list local` 确认名称、版本、release、hash。
3. 复制 [三节点配置示例](../example/oblogservice/oceanbase-ai-ce-with-oblogservice-ce-example.yaml)，替换主机、路径、对象存储和资源配置。示例使用 Observer 4.6.3.0、日志服务 1.3.3，不是已经填好参数的生产配置。
4. 确认 OBD 只会选中上述已核验的本地包，完成主机及端口预检查后执行：

```bash
obd cluster deploy lakehouse-ce --config=/path/to/reviewed-lakehouse-ce.yaml
obd cluster start lakehouse-ce --strict-check
obd cluster display lakehouse-ce
```

资源配置须与每台机器的实际可用容量相符；同机多个日志服务实例必须使用不同的 `home_path`、RPC 和 HTTP 端口。三个同机实例只用于研发联调，不构成三个物理故障域。

使用 S3 兼容对象存储时，还须确认桶域名的解析和服务端路由。该测试包的日志服务使用 `<bucket>.<endpoint-host>` 访问对象；不能只验证 endpoint 主机自身可达。

## obshell 行为

- 开源 Observer 包需包含可运行的 `bin/obshell`；不会额外下载安装另一套 obshell。
- OBD 先完成日志服务及湖库 bootstrap、root 凭据初始化，再启动 obshell、等待接管。
- 启动前检查 `obshell_port`，默认值继承 OceanBase 插件（2886）；可在 `global` 或各服务器配置中显式设置。
- 重启和停止同步处理 obshell；配置重载包含密码同步；`display` 展示 Dashboard。
- Dashboard 使用部署主机与实际 obshell 端口，登录用户为 `root`，密码沿用该集群的 root 凭据。默认让 OBD 生成密码，不在共享文档中保存明文。
- 如存在容器或防火墙，须单独规划访问入口；启动进程不等于已经对外开放端口。

本适配不改变商业版是否随包携带 obshell 的约定，不让 obshell 代替 OBD 执行湖库初始化，也不代表湖库升级、备份恢复或跨故障域高可用已经完成验收。

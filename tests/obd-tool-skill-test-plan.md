# `obd tool install skill` 测试方案

## 1. 测试目标

验证 OBD 4.8.0 新增的 Skill 管理能力：

- 用户可直接执行 `obd tool install skill` 安装 OceanBase Skill。
- 默认优先调用 skills.sh 官方 CLI；官方 CLI 不可用时，回退到 OceanBase 镜像仓库中的 `oceanbase-deploy-skill` RPM。
- 支持项目级和用户级安装，并支持 Codex、Claude Code、Cursor、Gemini CLI 和 Windsurf。
- `obd tool update skill` 能检查并安装新版本；无新版本时明确提示。
- 安装、更新和卸载不会静默覆盖用户修改，失败时保留原有 Skill。
- Skill 不打进 `ob-deploy` RPM，兜底内容只来自镜像仓库中的独立 Skill RPM。

## 2. 测试代码和制品

| 项目 | 地址或值 |
|---|---|
| OBD 仓库 | `git@gitlab.oceanbase-dev.com:oceanbase/ob-deploy.git` |
| OBD 基线分支 | `dev_4.8.0` |
| OBD 测试分支 | `codex/obd-tool-skill` |
| OBD MR | `https://gitlab.oceanbase-dev.com/oceanbase/ob-deploy/-/merge_requests/994` |
| Skill 仓库 | `git@gitlab.oceanbase-dev.com:oceanbase/oceanbase-ce-skills.git` |
| Skill RPM 测试分支 | `codex/skill-rpm-packaging` |
| Skill RPM MR | `https://gitlab.oceanbase-dev.com/oceanbase/oceanbase-ce-skills/-/merge_requests/24` |
| 已验证 Skill RPM | `oceanbase-deploy-skill-2.0.3-1.noarch.rpm` |
| 已验证 RPM SHA256 | `e0f54a0b88e8c58bfbe8cdf1b097c3debbd1fc3d6e12d0ce32dfca670a4622a9` |

测试时必须确认执行的是测试分支构建出的真实 `obd` 可执行文件：

```bash
command -v obd
file "$(command -v obd)"
obd --version
```

`obd --version` 中的 revision 应属于 `codex/obd-tool-skill` 分支。不要使用 `python _cmd.py` 代替二进制测试。

## 3. 环境准备

### 3.1 构建并安装 OBD

```bash
git clone git@gitlab.oceanbase-dev.com:oceanbase/ob-deploy.git
cd ob-deploy
git checkout codex/obd-tool-skill
sh rpm/build.sh build_obd
source /etc/profile.d/obd.sh
obd --version
```

`build_obd` 会替换系统中的 OBD。共享测试机上建议使用独立容器或专用测试机；若必须与已有 OBD 共存，应把测试二进制、`OBD_HOME`、`HOME` 和项目目录全部隔离。

### 3.2 官方 CLI 路径的前置条件

```bash
command -v npx
command -v git
npx --version
git --version
```

官方路径要求 `npx`、`git` 和访问 Skill 官方仓库的网络。OBD 固定调用 `skills@1.7.0`。

### 3.3 构建 Skill RPM

```bash
git clone git@gitlab.oceanbase-dev.com:oceanbase/oceanbase-ce-skills.git
cd oceanbase-ce-skills
git checkout codex/skill-rpm-packaging
./rpm/build.sh
```

检查制品：

```bash
rpm -qpi dist/rpm/oceanbase-deploy-skill-*.noarch.rpm
rpm -qpl dist/rpm/oceanbase-deploy-skill-*.noarch.rpm
sha256sum dist/rpm/oceanbase-deploy-skill-*.noarch.rpm
```

验收要求：包名为 `oceanbase-deploy-skill`，架构为 `noarch`，包内包含完整 Skill、`package.json` 和 `release-manifest.json`。

## 4. 核心测试用例

### TC01：默认命令通过官方 CLI 安装

在一个没有安装过 OceanBase Skill 的项目目录执行：

```bash
mkdir -p /tmp/obd-skill-test/project
cd /tmp/obd-skill-test/project
obd tool install skill
obd tool list
```

预期结果：

- 安装命令退出码为 0。
- 输出包含 `from skills.sh official CLI`。
- `obd tool list` 中 `Name=skill`、`Source=skills-cli`、`Scope=project`。
- Skill 位于 `.agents/skills/oceanbase-deploy`；检测到其他 Agent 时，相应目录也应生成。
- 项目下生成或更新 `skills-lock.json`。

### TC02：明确指定 Agent 和项目目录

```bash
obd tool install skill \
  --agent codex \
  --project-dir /tmp/obd-skill-test/project
```

预期只安装到：

```text
/tmp/obd-skill-test/project/.agents/skills/oceanbase-deploy
```

多 Agent 场景：

```bash
obd tool install skill \
  --agent codex \
  --agent claude-code \
  --project-dir /tmp/obd-skill-test/multi-agent
```

预期 Codex 和 Claude Code 的项目级目录均安装成功，并在 `obd tool list` 中记录两个 Agent 和两个目标路径。

### TC03：用户级安装

```bash
obd tool install skill --agent codex --global
obd tool list
```

预期结果：

- `Scope=global`。
- Codex、Cursor 和 Gemini CLI 默认安装到 `$HOME/.agents/skills/oceanbase-deploy`，与固定版本的 skills.sh CLI 保持一致。
- Claude Code 安装到 `$CLAUDE_CONFIG_DIR/skills/oceanbase-deploy`；未设置时使用 `$HOME/.claude/skills/oceanbase-deploy`。
- Windsurf 安装到 `$HOME/.codeium/windsurf/skills/oceanbase-deploy`。

### TC04：使用指定的本地 Skill RPM

```bash
obd tool install skill \
  --skill-rpm /path/to/oceanbase-deploy-skill-2.0.3-1.noarch.rpm \
  --agent codex \
  --project-dir /tmp/obd-skill-test/local-rpm \
  -y
obd tool list
```

预期结果：

- 安装命令退出码为 0。
- 输出包含 `Installed Skill 2.0.3-1 from local RPM`。
- `obd tool list` 中 `Source=local-rpm`、`Version=2.0.3`、`Release=1`。
- `Source Ref` 等于 RPM 中 `release-manifest.json` 记录的源码提交。
- `Package Hash` 或安装元数据中记录本地 RPM 的校验值。

### TC05：官方 CLI 不可用时回退镜像 RPM

前置条件：OceanBase 镜像仓库已发布 `oceanbase-deploy-skill` 的 `noarch` RPM，并能被当前 OBD 远程仓库检索到。

在仅对当前测试进程隐藏 `npx` 或 `git` 后执行：

```bash
obd tool install skill --agent codex --project-dir /tmp/obd-skill-test/mirror
obd tool list
```

预期结果：

- 先提示官方 CLI 不可用及具体原因。
- 随后从 OceanBase 镜像 RPM 安装成功。
- `obd tool list` 中 `Source=mirror-rpm`，版本、release 和来源提交正确。
- 不会尝试从 `ob-deploy` RPM 中读取内置 Skill。

### TC06：两个安装渠道都不可用

前置条件：隐藏 `npx` 或 `git`，并使用不包含 Skill RPM 的隔离镜像配置。

```bash
obd tool install skill --agent codex --project-dir /tmp/obd-skill-test/no-source
echo $?
```

预期结果：

- 命令失败并返回非零退出码。
- 错误同时说明官方 CLI 和镜像 RPM 不可用的原因。
- 不生成不完整的 Skill 目录和 OBD 工具元数据。

### TC07：目标目录冲突和强制安装

```bash
mkdir -p /tmp/obd-skill-test/conflict/.agents/skills/oceanbase-deploy
echo user-data > /tmp/obd-skill-test/conflict/.agents/skills/oceanbase-deploy/user.txt
obd tool install skill --agent codex --project-dir /tmp/obd-skill-test/conflict
```

预期拒绝覆盖，并保留 `user.txt`。随后测试：

```bash
obd tool install skill \
  --agent codex \
  --project-dir /tmp/obd-skill-test/conflict \
  --force
```

预期安装成功，OBD 记录新的文件校验信息。

### TC08：重复安装提示更新

成功安装后再次执行：

```bash
obd tool install skill
```

预期拒绝重复安装，并明确提示：

```text
Use 'obd tool update skill' to check for an update.
```

### TC09：检查和执行升级

```bash
obd tool update skill
obd tool list
```

预期行为：

- 先从 skills.sh 官方 CLI 获取最新内容。
- 官方 CLI 不可用时，再检查镜像仓库的最新 RPM。
- 有更高版本、更新的官方提交或允许的更高 RPM release 时完成更新，并显示更新前后版本。
- 没有更新时退出码为 0，并输出 `No Skill update is available` 和当前版本。
- 两个渠道都无法完成检查时返回失败，保留当前安装，不把“无法检查”报告成“已是最新版”。

### TC10：用户修改保护

成功安装后修改受管文件：

```bash
echo '# local change' >> .agents/skills/oceanbase-deploy/SKILL.md
obd tool update skill
obd tool uninstall skill
```

预期更新和卸载均被拒绝，用户修改仍然存在，并提示使用 `--force`。分别验证：

```bash
obd tool update skill --force
obd tool uninstall skill --force -y
```

预期仅对 OBD 记录的 Skill 路径执行替换或删除。

### TC11：正常卸载

```bash
obd tool uninstall skill -y
obd tool list
```

预期结果：

- 删除 OBD 记录的所有 Agent Skill 目录。
- 删除 OBD 的 `skill` 工具记录。
- 只删除 `skills-lock.json` 中 `oceanbase-deploy` 的条目，保留其他 Skill 条目。
- 不删除无关 Agent 配置、其他工具或项目文件。

### TC12：RPM 校验失败

分别构造或准备以下错误包，通过 `--skill-rpm` 安装：

- 包名不是 `oceanbase-deploy-skill`。
- 架构不是 `noarch`。
- RPM 版本与 `package.json` 版本不一致。
- 缺少 `SKILL.md`、子 Skill、`package.json` 或 `release-manifest.json`。
- `release-manifest.json` 缺少 `source_commit`，或其版本与 `package.json` 不一致。

预期全部拒绝安装，错误指出具体校验项，不留下目标目录和 OBD 工具记录。

### TC13：失败回滚

准备一个已安装版本，然后分别模拟以下失败：

- 官方 CLI 执行失败或超时。
- 官方 CLI 只生成部分目标目录。
- RPM 解包或内容校验失败。
- 多 Agent 安装过程中第二个目标写入失败。
- 安装完成但 OBD 元数据保存失败。

预期 Skill 目录、lock 文件和 OBD 工具元数据恢复到操作前状态，不留下 `.obd-skill-*` 或 `skill-backup-*` 临时目录。

### TC14：环境变量透传

设置以下变量后执行官方 CLI 安装：

```bash
export DISABLE_TELEMETRY=1
export DO_NOT_TRACK=1
obd tool install skill --agent codex --project-dir /tmp/obd-skill-test/env
```

通过包装 `npx` 记录子进程环境，确认两个变量的原值被保留。还应验证 `HOME`、`CODEX_HOME`、`CLAUDE_CONFIG_DIR` 和 `XDG_STATE_HOME` 在更新时使用安装时记录的值，避免环境变化后操作错误目录。

## 5. 自动化回归

在 OBD 仓库根目录执行：

```bash
python3 -m pytest -q tests/test_skill_tool.py
```

该测试文件覆盖目标路径解析、官方 CLI 命令和环境、镜像与本地 RPM 校验、安装事务、更新判定、lock 文件处理、卸载、用户修改保护及失败回滚。

## 6. 已完成的真实二进制测试

测试日期：2026-09-24

测试机：`gaoyunshan.gys@11.161.204.52`

OBD 信息：

```text
OceanBase Deploy: 4.8.0.1790235000
REVISION: 9de785762cb7bd366114018725624f8665281f77
BUILD_BRANCH: codex/obd-tool-skill
```

OBD 二进制 SHA256：

```text
f456bcbb76652d07d9c64dd2d7457a5d588a677306fdf2ec05a631f45a2c841d
```

已通过：

1. 使用真实 `obd` ELF 执行 `obd tool install skill --skill-rpm ...`，退出码为 0；`obd tool list` 显示 `Source=local-rpm`、版本 `2.0.3-1`。
2. 使用同一真实二进制执行联网的 `obd tool install skill`，退出码为 0；输出显示通过 skills.sh 官方 CLI 安装，`obd tool list` 显示 `Source=skills-cli`。
3. 两种安装均验证了目标 `SKILL.md`、`package.json`、清单或 lock 文件以及 OBD 工具记录。

测试机日志：

```text
/home/gaoyunshan.gys/codex-tests/skill-rpm-build/real-obd-binary-9de7857-01/runtime-local-rpm/real-obd-test.log
/home/gaoyunshan.gys/codex-tests/skill-rpm-build/real-obd-binary-9de7857-01/runtime-official-cli/real-obd-official-cli-test.log
```

上述测试未调用 `python _cmd.py`，也未覆盖测试机原有的 `/usr/bin/obd`。

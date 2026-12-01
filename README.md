# build-queue

给 Claude Code 和 Codex 用的全机编译队列。

多个 agent 会话同时全量编译、同时开新模拟器时，CPU 会被打满，机器卡到只能强制重启。装上之后，编译、测试、模拟器开机这类重任务会自动排队，按任务权重和 CPU 占用放行，先来先到。

- 不用改你的 CLAUDE.md / AGENTS.md。agent 的编译命令被拦下时，提示里会告诉它怎么改成排队执行。
- 同一台机器上的 Claude Code 和 Codex 共用一个队列。
- 队列自身出错时一律放行，不会卡住会话。

## 三步装好

**需要**：macOS（Apple 芯片和 Intel 都行），装了 Xcode 命令行工具（没装的话先运行 `xcode-select --install`）。不需要装其他依赖。

### 1. 运行安装命令

在终端执行：

```bash
curl -fsSL https://raw.githubusercontent.com/buildq-dev/build-queue/main/install.sh | bash
```

它会装好 buildq，并给本机已有的 Claude Code、Codex 装上插件（只装了 Codex 桌面版也可以）。重复运行是安全的，已装好的部分会跳过。

### 2. 用 Codex 的：信任一次钩子

只用 Claude Code 的跳过这一步，新开的会话就生效。

没信任前钩子不执行，桌面版里也不会有任何提示。下面两处任选一处，做一次即可：

- **Codex 桌面版**：打开「设置 → 钩子」，在「来自插件」下找到 Build Queue，点进去，点「全部信任」。列表里没有 Build Queue 的话，点页面右上角的刷新按钮。
- **只用命令行**：运行 `codex` 进入交互界面，输入 `/hooks`，信任 Build Queue 的钩子。

以后升级 buildq 不用再信任。

### 3. 确认生效

新开一个会话，让 agent 在任意空目录里执行 `swift build`。它应该被拦下，提示以「全机编译队列（buildq）」开头。

## 安装遇到问题

- **终端提示找不到 `buildq`**：`~/.local/bin` 不在 PATH 里。用完整路径 `~/.local/bin/buildq`，或者把 `export PATH="$HOME/.local/bin:$PATH"` 加进 `~/.zshrc` 后新开终端。
- **Codex 钩子页面的提示**：只列出 3 个钩子（调用前、调用后、一轮结束）是正常的。顶部的「Hook 在沙盒外运行」是 Codex 对所有命令钩子的统一提示。如果还有「此源有 1 个钩子加载问题」，展开看原文：提到 `~/.codex/hooks.json` 和 `config.toml` 同时有钩子的，是你本机 Codex 配置的问题，与本插件无关。
- **自动装插件失败**：安装命令会打印手动命令，也可以直接手动装。只装插件、没运行安装命令时队列不起作用，所以手动装插件前，先确保上面的安装命令跑成功过。

  Claude Code 里：

  ```
  /plugin marketplace add buildq-dev/build-queue
  /plugin install build-queue@build-queue
  ```

  终端里（Codex）：

  ```bash
  codex plugin marketplace add buildq-dev/build-queue
  codex plugin add build-queue@build-queue
  ```

  只装了 Codex 桌面版、终端里没有 `codex` 命令的，把 `codex` 换成桌面版自带的命令，例如 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`（App 名称也可能是 Codex.app）。

## 什么算重任务、权重多少

| 任务 | 默认权重 |
|---|---|
| `xcodebuild` / `gradlew` 全量编译（找不到已有编译产物就按全量） | 4 |
| 测试（`xcodebuild test`、`gradlew test…`、Xcode MCP 测试） | 3，编译按全量时取 4 |
| 模拟器首次开机 | 3 |
| 增量编译 | 2 |
| 普通模拟器开机、`swift build` / `swift test` | 1 |
| Xcode MCP 编译 / 运行 | 4（钩子拿不到工程路径，一律按全量） |

放行条件：

- 有任务在跑时：正在跑的任务权重之和 + 新任务权重 ≤ 权重上限（默认核数 × 0.6），并且全机 CPU 占用 ≤ CPU 上限（默认 90%）。
- 什么都没在跑时直接放行。机器上其他程序（模拟器、IDE、浏览器）的占用不会让队列一直放不进。

不看内存压力：系统内存压力可以长时间停在「警告」级，按它放行时，CPU 很闲、队列里什么都没在跑，任务也会一直排着（2.2.0 起去掉）。

不看 1 分钟平均负载：macOS 把等待磁盘等不可中断状态的进程也算进负载，开着模拟器时空闲机器的负载就能过百，代表不了 CPU 忙不忙。想继续按负载限制的，在配置里写 `load_max`，它和 CPU 一样只在有任务在跑时检查。

只排 agent 发起的任务：你在 Xcode 里手动点编译时队列里没有任务，agent 的编译会直接放行。

## 配置

`~/.config/buildq/config.json`，所有字段可选：

```json
{
  "cap": 6,
  "cpu_max": 90,
  "weights": {"full": 4, "test": 3, "sim_first_boot": 3, "incremental": 2, "light": 1},
  "extra_scripts": [
    {"name": "boot_sim.sh", "type": "sim_boot"},
    {"name": "build_all.sh", "weight": 4}
  ]
}
```

- `cpu_max`：有任务在跑时全机 CPU 占用上限（百分比，1 到 100）。
- `load_max`：可选，1 分钟平均负载上限。不写就不检查负载；2.0 及以前的配置里写了的照样生效。
- `extra_scripts`：项目里自己写的编译 / 开模拟器脚本，钩子看不到脚本内部，要在这里按文件名登记。`"type": "sim_boot"` 表示第一个位置参数是模拟器 UDID 或名字，按开机算；否则写固定 `weight`。
- 配置写坏了会改用默认值，`buildq status` 会显示哪里写错。

## 常用命令

```
buildq status                  正在跑的、排队的任务，当前 CPU 占用，生效的配置
buildq history [条数]          已结束任务和运行期间全机 CPU 占用
buildq history 50 --json       导出给维护者调权重（不含命令原文和目录）
buildq priority <编号>         把一个排队任务挪到下一位
buildq classify -- <命令…>     看一条命令算不算重任务
```

Codex 里 `buildq` 不在 PATH 上，用拦截提示里给出的完整路径。

## 升级与卸载

```bash
buildq upgrade            # 升到最新版本
buildq upgrade --check    # 只看有没有新版本
buildq upgrade --rollback # 退回上一个版本
buildq version            # 当前版本和安装位置
```

终端提示找不到 `buildq` 时，是 `~/.local/bin` 不在 PATH 里：用完整路径 `~/.local/bin/buildq`，或者把 `export PATH="$HOME/.local/bin:$PATH"` 加进 `~/.zshrc`。

`buildq status` 每天最多联网查一次新版本，有新版本时在末尾提示，不会自动安装。

为什么升级不经过插件：Codex 按插件目录的内容记钩子信任，插件里任何文件变了都会变回「待审核」，必须重新点信任，没点之前钩子静默失效。所以插件里只放钩子登记、技能和两个转发脚本，排队逻辑装在 `~/.local/share/buildq/`，升级只换这里的代码，插件不变，信任一直有效。

这也意味着：**Codex 信任过一次之后，buildq 的代码再怎么升级，Codex 都不会再提示审核**。升级内容以本仓库的版本 tag 为准，介意的话升级前先看更新记录（CHANGELOG.md）。插件本身（`plugin/` 目录）变化时仍需要重新信任，这种情况会在更新记录里写明；这时重新运行一次安装脚本更新两边的插件，再去 Codex 点一次信任。

卸载：

1. Claude Code：`/plugin uninstall build-queue@build-queue`；Codex：`codex plugin remove build-queue@build-queue`
2. 删掉本体和命令链接：`rm -rf ~/.local/share/buildq ~/.local/bin/buildq`
3. 排队记录在 `~/.local/state/buildq/`，配置在 `~/.config/buildq/`，不需要可以手动删。

想临时绕过队列：停用插件。插件不提供其他绕过开关。

## 排查

- `touch ~/.local/state/buildq/debug-hook` 打开钩子调试日志，每次调用的事件名和工具名记在 `~/.local/state/buildq/debug-hook.log`（不记参数）。用完删掉这个文件。
- 有问题在本仓库提 issue，附上 `buildq status` 的输出和相关的 `buildq history`。

## 开发

```bash
/usr/bin/python3 -m unittest discover -s tests
```

目录分工：

- `core/`：buildq 本体（命令、钩子逻辑、安装升级）。发版就是打 `vX.Y.Z` tag，tag 里的 `core/VERSION` 必须和 tag 一致，否则 `buildq upgrade` 拒绝安装。
- `plugin/`：插件，只放钩子登记、技能和转发脚本。这里任何文件的改动都会让 Codex 用户重新信任，非必要不改。改了要同时升 `plugin/.claude-plugin/plugin.json` 和 `plugin/.codex-plugin/plugin.json` 里的版本号，否则 Claude Code 按旧版本号用缓存，拿不到改动。
- `install.sh`：安装入口。

本地调试未发布的改动：`BUILDQ_REPO=<本地仓库路径> bash install.sh` 从本地仓库安装（要先在本地打 tag）；插件部分把本仓库检出目录加成本地插件市场。

## 许可证

MIT

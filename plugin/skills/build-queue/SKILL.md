---
name: build-queue
description: 全机编译队列 buildq 的用法。当命令被「全机编译队列（buildq）」钩子拦下、要跑 xcodebuild / gradlew / swift build / swift test / simctl boot、要用 Xcode MCP 编译或测试、要查看或调整编译排队时读这个 skill。
---

# build-queue（命令 buildq）

这台机器上装了全机编译队列。多个 Claude Code / Codex 会话同时编译、同时开模拟器会把 CPU 和内存打满、卡死整台机器，所以重任务要排队执行：按权重总分和实时负载放行，先来先到。

## 什么算重任务

- `xcodebuild` 编译、测试、归档（`-list`、`-showBuildSettings`、`clean` 这类只读或清理命令不算）
- `gradlew` / `gradle` 编译、测试（`tasks`、`dependencies`、`--stop` 不算）
- `swift build`、`swift test`
- `xcrun simctl boot`（已经开着的模拟器不算）
- 用户在配置文件里登记的脚本
- Xcode MCP 的编译、测试、运行，模拟器工具的编译和开机

## 命令行重任务

被拦下时，提示里会给出改写后的命令，照着做：

1. 只把重任务那一段改成 `<提示里的 buildq 完整路径> run -- <原命令>`，命令其他部分（`cd`、管道、重定向）不变。
2. 用后台方式运行：Claude Code 用 `run_in_background: true`，Codex 用后台执行。轮到后自动开始，退出码与原命令一致。
3. 等任务结束的通知，不要自己轮询。

不要绕过队列：改用绝对路径、`xcrun` 包一层、写进临时脚本、`bash -c` 包一层，都会被认出来或者算违规。

## MCP 重任务

钩子会在调用前最多等 45 秒拿名额。等不到时调用会被拒绝，提示里有任务编号：

1. 用后台方式运行 `<buildq 完整路径> wait <编号>`，必须在 2 分钟内开始等，否则排队作废。
2. 它以退出码 0 返回后，3 分钟内重新发起原来那次调用，会直接执行。

## 查看和调整

- `buildq status`：正在跑的、排队的任务，当前负载，生效的配置
- `buildq history [条数]`：已结束任务和运行期间全机 CPU 占用；`--json` 导出给维护者调权重，不含命令原文和目录
- `buildq priority <编号>`：把一个排队任务挪到下一位（用户急着要时用）
- `buildq classify -- <命令…>`：看一条命令算不算重任务、权重多少
- `buildq upgrade`：升级 buildq；只有用户要求时才升级
- 运行 buildq 提示「还没安装」时，告诉用户按 https://github.com/buildq-dev/build-queue 的说明运行安装脚本，不要自己去装

## 配置

`~/.config/buildq/config.json`，所有字段可选：

```json
{
  "cap": 6,
  "load_max": 16,
  "weights": {"full": 4, "test": 3, "sim_first_boot": 3, "incremental": 2, "light": 1},
  "extra_scripts": [
    {"name": "boot_sim.sh", "type": "sim_boot"},
    {"name": "build_all.sh", "weight": 4}
  ]
}
```

- `cap` 默认核数 × 0.6，`load_max` 默认核数 × 1.6
- 配置文件写坏了会改用默认值，`buildq status` 会提示哪里写错
- 只有用户要求时才改配置文件，不要为了让自己的任务早点跑去调大上限

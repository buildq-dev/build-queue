# 更新记录

## 2.0.0

安装方式改变，从 1.x 升级要先卸载旧插件，再按 README 运行安装脚本。

- buildq 本体装到 `~/.local/share/buildq/`，插件只留钩子登记、技能和转发脚本。Codex 按插件目录的内容记钩子信任，插件里任何文件变了都要重新信任；现在升级只换本体，Codex 信任一次之后不用再点
- 新增 `buildq upgrade`（`--check` / `--version` / `--rollback`）和 `buildq version`。版本 tag 里的 `core/VERSION` 和 tag 不一致、或自检失败时，不安装也不切换
- `buildq status` 每天最多联网查一次新版本，有新版本时在末尾提示，不自动安装
- 新增 `install.sh`：装本体，并给本机的 Claude Code / Codex 装插件
- 只装了插件、没装本体时，钩子一律放行，`buildq` 命令提示安装方法
- 拦截提示里的 buildq 路径改成 `~/.local/share/buildq/current/bin/buildq`，升级后不变

已知限制（少见，暂不处理）：在启动 Claude Code / Codex 的终端里设了 `BUILDQ_ROOT`（仅供测试）时，钩子会去那个目录找本体；仓库里出现比当前新、但不带 `core/` 的版本 tag 时，`buildq status` 会提示一个装不上的新版本。

## 1.0.0

首个正式版本，代码与 0.1.3 相同。0.1.x 期间的修复见下面各节，已知限制见 0.1.3 一节末尾。

## 0.1.3

又一轮审查修复（GPT 一轮、Codex 三轮），每条都补了测试。

- 漏拦：`if … then` / `while … do` / `!` 里的编译、反斜杠续行、引号拼起来的命令名、`$(…)` 和反引号里的命令、`bash -ec` / `bash -eo pipefail -c`、`bash <<< '…'`、`bash -s -- 参数 <<< '…'`；here-string 后另起一行的编译不再被吞掉
- 误拦：注释和 heredoc 正文里写的 `$(…)` 示例；Codex 给的普通 argv 数组按参数判断，不再拼成字符串切分
- 权重：`simctl --set <目录>` 到指定设备集里查设备；Gradle 写明模块的任务按目标模块判断有没有编过、带值选项（`-p`、`-x`、`--tests` 等）的值不当任务、`--version` 等查询选项放行、不写任务按全量
- `buildq run`：`command -v` 只查询不执行，`command -p` 按系统默认路径找命令；参数和环境变量原样传给命令；`buildq run -- bash -c '…'` 里的重任务也排队；命令自己退出、它在后台起的进程还在跑时名额继续占着（最多 30 分钟）；子进程登记进程组号后才开始执行，登记前包装进程被杀不会漏掉在跑的编译
- 终端：前台运行时 Ctrl-Z 能回到提示符，fg / bg 后终端交还给命令，后台启动的任务 fg 后也能读终端
- MCP：参数指纹用完整参数的 sha256；同会话参数不同的预留不再作废；调用 ID 和放行在同一个事务里写入，结束事件带 ID 时只按 ID 归还；同参数的两笔调用不会共用一张工单；宿主不给调用 ID 时按参数归还；升级前已轮到的预留升级后还能认领

已知限制（少见，暂不处理）：同一个 shell 里用 `&` 并行的多个编译只按最重的一条计；`bash -c` 里先编译再开模拟器时，开机保留时间从整个 shell 开始算；后台任务 fg 后再按 Ctrl-Z，子进程不会停；`command -p` 在系统路径里找不到时退回用户路径；宿主不给调用 ID 时，同参数并发调用乱序结束可能还错名额；不带引号的 heredoc 正文里写的 `$(编译)` 不检查；`cd` 之后的命令替换按切目录前的位置算权重。

## 0.1.2

审查修复，每条都补了测试。

- 漏拦：`xcodebuild build -showBuildTimingSummary` 不再当只读放行；`caffeinate -i`、`nice -n 10`、`sudo -u x`、`time -p` 这类带选项的前缀能认出后面的编译；`simctl --set <目录> boot` 按开机算
- 权重：`xcodebuild clean build`、`gradlew clean assembleDebug` 先删中间产物，一律按全量
- 误拦：注释里的命令、heredoc 正文不再当成要执行的命令；`bash <<EOF` 的正文照样检查
- `buildq run`：开头的 `FOO=bar` 当环境变量，`noglob` / `builtin` / `exec` / `command` 前缀去掉，照拦截提示改写后能直接执行；`--weight` 只收正整数
- 取消：信号发给整个进程组，脚本先退出、它起的编译还在跑时不提前归还名额；被信号终止时退出码报 128+信号（原来是 241 这类值）
- MCP：轮到后的预留按调用参数认领，换了设备或工程的重试不会拿走别的调用的名额；调用结束只归还这次调用的名额
- `buildq wait`：过期的预留、没人等的排队不再报「已轮到」；命令行排队任务只看排队进程在不在，机器休眠醒来不会被作废

## 0.1.1

- 修正模拟器首次开机判定：新版 Xcode 建模拟器时就会生成偏好设置目录，改为按是否有 App 数据目录判断，新建未开过的模拟器重新按首次开机（权重 3）算
- README 补充 Codex 钩子页只显示 3 个钩子、两条警告的含义

## 0.1.0

- 首个插件版本：从本机手动安装的 buildq 改成 Claude Code / Codex 通用插件
- 阈值按核数计算，可用 ~/.config/buildq/config.json 覆盖上限、权重和额外脚本
- 拦截提示写 buildq 的完整路径（Codex 不把插件 bin 加进 PATH）
- 命令切分识别引号；bash -c 里的命令单独检查
- buildq history --json 导出用量数据，不含命令原文和目录

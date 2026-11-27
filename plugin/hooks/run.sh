#!/bin/sh
# 插件钩子只转发到固定目录里装好的 buildq，逻辑代码不放在插件里：
# Codex 按插件目录的内容记钩子信任，插件里任何文件变了都要重新信任，
# 逻辑放在插件外，升级 buildq 时插件不变，信任一直有效。
f="${BUILDQ_ROOT:-$HOME/.local/share/buildq}/current/lib/hook.py"
if [ ! -f "$f" ]; then
  # 本体没装（没跑过 install.sh）：放行，不能因为队列不在卡住会话；
  # 但每天最多提示一次，免得用户以为队列在工作
  if [ "$1" = "pre" ]; then
    m="${BUILDQ_HOME:-$HOME/.local/state/buildq}/missing-notice"
    if [ -z "$(find "$m" -mtime -1 2>/dev/null)" ]; then
      mkdir -p "$(dirname "$m")" 2>/dev/null && touch "$m" 2>/dev/null
      printf '%s\n' '{"systemMessage": "build-queue 插件已装，但 buildq 本体没装，编译队列没有生效。安装方法见 https://github.com/buildq-dev/build-queue"}'
    fi
  fi
  exit 0
fi
exec /usr/bin/python3 "$f" "$@"

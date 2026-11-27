#!/bin/bash
# build-queue 安装脚本：装 buildq 本体到固定目录，再给本机的 Claude Code / Codex 装插件。
#   curl -fsSL https://raw.githubusercontent.com/buildq-dev/build-queue/main/install.sh | bash
# 重复执行是安全的：已装好的部分会跳过，buildq 会升到最新版本。
# 环境变量（一般不用设）：BUILDQ_REPO 仓库地址（装 fork 用），BUILDQ_MARKETPLACE 插件市场来源，
# BUILDQ_SKIP_PLUGINS=1 只装 buildq 本体、不动 Claude Code / Codex。
# 安装目录固定为 ~/.local/share/buildq：插件钩子由 Claude Code / Codex 启动，读不到你终端里的环境变量，
# 所以不支持改安装目录。
set -euo pipefail
# 仓库连不上时让 git 直接报错，不要弹出 GitHub 用户名输入
export GIT_TERMINAL_PROMPT=0

REPO="${BUILDQ_REPO:-https://github.com/buildq-dev/build-queue.git}"
[ -z "${BUILDQ_ROOT:-}" ] || { printf '%s\n' "build-queue 安装失败：不支持 BUILDQ_ROOT。插件钩子读不到你终端里的环境变量，安装目录固定为 ~/.local/share/buildq" >&2; exit 1; }
ROOT="$HOME/.local/share/buildq"
MARKETPLACE="${BUILDQ_MARKETPLACE:-buildq-dev/build-queue}"
PLUGIN="build-queue@build-queue"

say() { printf '%s\n' "$*"; }
die() { printf 'build-queue 安装失败：%s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || die "只支持 macOS"
xcode-select -p >/dev/null 2>&1 || die "没有 Xcode 命令行工具，先运行 xcode-select --install"
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null || die "需要系统自带的 /usr/bin/python3（3.9 及以上）"
command -v git >/dev/null 2>&1 || die "找不到 git"

mkdir -p "${ROOT}"
NET_ERR="连不上仓库 ${REPO}，见上面 git 的报错；检查网络（能否访问 GitHub）后重新运行本脚本"
if [ -d "${ROOT}/repo/.git" ]; then
  git -C "${ROOT}/repo" remote set-url origin "${REPO}"
  git -C "${ROOT}/repo" fetch --quiet --force --prune --tags origin || die "${NET_ERR}"
else
  rm -rf "${ROOT}/repo"
  git clone --quiet --no-checkout "${REPO}" "${ROOT}/repo" || die "${NET_ERR}"
fi
# 用默认分支最新的安装逻辑去装最新的版本 tag
git -C "${ROOT}/repo" fetch --quiet origin HEAD || die "${NET_ERR}"
git -C "${ROOT}/repo" -c advice.detachedHead=false checkout --quiet --force --detach FETCH_HEAD \
  || die "取不到安装脚本所需的文件，重新运行本脚本试试"
BUILDQ_NO_PATH_HINT=1 /usr/bin/python3 "${ROOT}/repo/core/lib/upgrade.py" upgrade || die "buildq 本体没装上，见上面的错误"

path_hint() {
  case ":${PATH}:" in
    *":${HOME}/.local/bin:"*) ;;
    *)
      say ""
      say "注意：~/.local/bin 不在 PATH 里，终端里直接敲 buildq 会提示找不到命令。把下面这行加进 ~/.zshrc，再新开一个终端："
      say '  export PATH="$HOME/.local/bin:$PATH"'
      say "  不想改的话，每次用完整路径 ~/.local/bin/buildq"
      ;;
  esac
}

if [ "${BUILDQ_SKIP_PLUGINS:-}" = "1" ]; then
  say "已跳过插件安装（BUILDQ_SKIP_PLUGINS=1）"
  path_hint
  exit 0
fi

installed_any=0
if command -v claude >/dev/null 2>&1; then
  installed_any=1
  # 同名市场来自别的地址时（例如以前从本地目录或 fork 装过），marketplace add 不会改地址也不报错，
  # 要先卸掉旧插件、删掉旧市场
  mp_state=$(claude plugin marketplace list --json 2>/dev/null | /usr/bin/python3 -c '
import json, os, sys
want = sys.argv[1]
norm = lambda v: os.path.realpath(v) if v.startswith("/") else v.rstrip("/")
try:
    items = json.load(sys.stdin)
except Exception:
    print("unknown"); sys.exit()
for m in items:
    if m.get("name") == "build-queue":
        have = [norm(m[k]) for k in ("repo", "url", "path") if isinstance(m.get(k), str)]
        print("same" if norm(want) in have else "different"); break
else:
    print("absent")' "${MARKETPLACE}" 2>/dev/null || echo unknown)
  if [ "${mp_state}" = "different" ]; then
    claude plugin uninstall "${PLUGIN}" >/dev/null 2>&1 || true
    claude plugin marketplace remove build-queue >/dev/null 2>&1 || true
  fi
  # 重复执行时也要刷新市场、更新插件，否则插件部分有改动时拿不到新版
  claude plugin marketplace add "${MARKETPLACE}" >/dev/null 2>&1 || true
  claude plugin marketplace update build-queue >/dev/null 2>&1 || true
  out=$(claude plugin install "${PLUGIN}" 2>&1) || true
  case "${out}" in
    *"different repository"*|*"Uninstall it first"*)
      # 以前从别的地址装过同名插件：先卸载，再从现在的来源装
      claude plugin uninstall "${PLUGIN}" >/dev/null 2>&1 || true
      ;;
  esac
  if out=$(claude plugin install "${PLUGIN}" 2>&1); then
    if out=$(claude plugin update "${PLUGIN}" 2>&1); then
      say "Claude Code：插件 ${PLUGIN} 已是最新，新开的会话生效"
    else
      # 插件已经装好，只是这次没更新成功：不要让用户卸载重装
      say "Claude Code：插件已安装，但这次更新没成功，稍后重新运行本脚本即可。原因："
      printf '%s\n' "${out}" | tail -5 | sed 's/^/  /'
    fi
  else
    say "Claude Code：插件没装上，原因："
    printf '%s\n' "${out}" | tail -5 | sed 's/^/  /'
    say "  请在 Claude Code 里手动执行（以前装过同名插件的，先执行第一条）："
    say "  /plugin uninstall ${PLUGIN}"
    say "  /plugin marketplace add ${MARKETPLACE}"
    say "  /plugin install ${PLUGIN}"
  fi
fi
# 只装了 Codex 桌面版的机器上 PATH 里没有 codex 命令，用桌面版自带的那个（读写同一个 ~/.codex）
find_codex() {
  if type -P codex >/dev/null 2>&1; then
    type -P codex; return
  fi
  local app bin
  for app in "$HOME/Applications/Codex.app" "$HOME/Applications/ChatGPT.app" \
             "/Applications/Codex.app" "/Applications/ChatGPT.app" \
             "$(mdfind "kMDItemCFBundleIdentifier == 'com.openai.codex'" 2>/dev/null | head -1)"; do
    bin="${app}/Contents/Resources/codex-cli/bin/codex"
    if [ -n "${app}" ] && [ -x "${bin}" ]; then
      printf '%s\n' "${bin}"; return
    fi
  done
}
CODEX_BIN=$(find_codex || true)
codex() { "${CODEX_BIN}" "$@"; }
# 给用户看的手动命令：PATH 里有 codex 就写 codex，否则写桌面版自带命令的完整路径
if [ -n "${CODEX_BIN}" ] && [ "$(type -P codex 2>/dev/null)" = "${CODEX_BIN}" ]; then
  CODEX_SHOW=codex
else
  CODEX_SHOW="\"${CODEX_BIN}\""
fi
if [ -n "${CODEX_BIN}" ]; then
  installed_any=1
  if ! out=$(codex plugin marketplace add "${MARKETPLACE}" 2>&1); then
    case "${out}" in
      *"different source"*)
        # 同名市场来自别的地址（例如以前从别处装过 build-queue）：换成现在的来源
        codex plugin remove "${PLUGIN}" >/dev/null 2>&1 || true
        codex plugin marketplace remove build-queue >/dev/null 2>&1 || true
        codex plugin marketplace add "${MARKETPLACE}" >/dev/null 2>&1 || true
        ;;
    esac
  fi
  codex plugin marketplace upgrade build-queue >/dev/null 2>&1 || true
  if out=$(codex plugin add "${PLUGIN}" 2>&1); then
    say "Codex：插件 ${PLUGIN} 已是最新"
    say "Codex 还差一步：打开 Codex 桌面版「设置 → 钩子」，找到 Build Queue，点「全部信任」；"
    say "  只用命令行的，运行 codex 进入交互界面，输入 /hooks 信任 Build Queue 的钩子。"
    say "  没信任前钩子不执行。两处任选一处，只需要做一次，以后 buildq upgrade 不用再做。"
  else
    say "Codex：插件没装上，原因："
    printf '%s\n' "${out}" | tail -5 | sed 's/^/  /'
    say "  请手动执行（以前装过同名插件的，先执行前两条）："
    say "  ${CODEX_SHOW} plugin remove ${PLUGIN}"
    say "  ${CODEX_SHOW} plugin marketplace remove build-queue"
    say "  ${CODEX_SHOW} plugin marketplace add ${MARKETPLACE}"
    say "  ${CODEX_SHOW} plugin add ${PLUGIN}"
  fi
fi
if [ "${installed_any}" = "0" ]; then
  say "没找到 Claude Code 或 Codex（claude、codex 命令和 Codex 桌面版都没有）：buildq 本体已装好，装完 Claude Code / Codex 后再运行一次本脚本即可装插件。"
fi
path_hint

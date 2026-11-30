#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""buildq：全机 iOS / 安卓重任务队列。

目的：多个 Claude Code / Codex 会话同时全量编译、同时开新模拟器时，CPU 和内存被打满、
界面卡死只能强制重启（2026-11-25）。这里按「权重总分 + CPU 占用」放行重任务。

- 权重总分：正在跑的任务权重之和加上新任务不超过 CAP（默认核数 × 0.6）。
  什么都没在跑时，单个任务权重超过 CAP 也放行，免得小核数机器上全量编译永远排不上。
- 实时状态：内存压力处于正常级；有任务在跑时，全机 CPU 占用不超过 CPU_MAX（默认 90%）。
  什么都没在跑时不看 CPU：机器上其他程序的常驻占用不该让队列一直放不进。
  不用 1 分钟平均负载：macOS 上它把不可中断等待的进程也算进去，开一台模拟器、几个常驻 App
  就能在 CPU 空闲一半以上时到 100（2026-11-30 M1 Max 10 核实测），代表不了 CPU 忙不忙。
  配置里写了 load_max 时才额外检查负载，同样只在有任务在跑时检查。
- 两个都满足才放行；排队严格按先来后到，priority 命令可把一个任务挪到下一位。
- 上限、每类任务的权重、额外算重任务的脚本，都可以在 ~/.config/buildq/config.json 里改。

入口：
- 命令行类重任务：agent 写成 `buildq run -- <原命令>` 放后台跑。进程退出即归还名额。
- MCP 类重任务：由 hook.py 在调用前拿名额、调用后归还（见 hook.py）。

状态目录 ~/.local/state/buildq（可用 BUILDQ_HOME 覆盖，测试用）。Claude Code 和 Codex 各装一份插件，
但必须共用这一个目录，否则同一台机器上会有两个互不知道的队列。不需要常驻服务：
所有状态改动都在一把文件锁里完成，每个排队进程自己检查能否放行。
"""

from __future__ import annotations

import fcntl
import glob
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

PRESSURE_MAX = 1          # kern.memorystatus_vm_pressure_level：1 正常，2 警告，4 严重
HEARTBEAT_TTL = 120       # 排队任务多久没心跳就作废（等待进程已经不在）
RESERVE_TTL = 180         # MCP 任务轮到后，多久内必须重新发起调用
MCP_RECLAIM_AFTER = 40 * 60   # MCP 名额占用超过这么久且会话进程已不在，自动收回
POLL_INTERVAL = 3.0
SAMPLE_INTERVAL = 10.0
HOLD_SIM_FIRST = 300      # 模拟器开机命令很快返回，但开机负载持续几分钟：名额按时间占住
HOLD_SIM = 120
# 命令已退出、它的进程组里还有进程（脚本里 & 起的编译）时名额继续占着，最多这么久，免得常驻进程永远占着。
# 包装进程被 kill -9、命令也退出、只剩组内进程时，从发现这种情况起同样算
GROUP_LINGER_MAX = 30 * 60

# 按核数算权重上限的系数，10 核机器上是 6
CAP_PER_CORE = 0.6
CPU_MAX_DEFAULT = 90      # 有任务在跑时，全机 CPU 占用（%）超过这个值就不放行下一个
CPU_SAMPLE_SECS = 1.0     # 进程里没有可用的上一次采样时，现采这么久
CPU_SAMPLE_MAX_AGE = 15.0 # 上一次采样超过这么久就不用它做差，重新现采

DEFAULT_WEIGHTS = {
    "full": 4,              # 全量编译（iOS / 安卓）
    "test": 3,              # 测试（编译按全量时取全量的权重）
    "sim_first_boot": 3,    # 模拟器首次开机
    "incremental": 2,       # 增量编译
    "light": 1,             # 普通模拟器开机、swift build / swift test
}

DERIVED_DATA = os.path.expanduser("~/Library/Developer/Xcode/DerivedData")
SIM_DEVICES = os.path.expanduser("~/Library/Developer/CoreSimulator/Devices")


def home() -> str:
    return os.environ.get("BUILDQ_HOME") or os.path.expanduser("~/.local/state/buildq")


def config_path() -> str:
    return os.environ.get("BUILDQ_CONFIG") or os.path.expanduser("~/.config/buildq/config.json")


CONFIG_ERROR = None


def apply_config(cfg):
    """把配置（dict）应用到模块级参数上。字段不合法就报错，由调用方决定用不用默认值。

    {
      "cap": 6,                     # 权重上限，默认 核数 × 0.6
      "cpu_max": 90,                # 有任务在跑时全机 CPU 占用上限（%），默认 90
      "load_max": 16,               # 可选：1 分钟平均负载上限，不写就不检查负载
      "weights": {"full": 4, ...},  # 覆盖 DEFAULT_WEIGHTS 里的任意几项
      "extra_scripts": [            # 额外算重任务的脚本，按文件名匹配
        {"name": "boot_sim.sh", "type": "sim_boot"},   # 第一个位置参数是模拟器 UDID / 名字
        {"name": "build_all.sh", "weight": 4}
      ]
    }
    """
    global CAP, CPU_MAX, LOAD_MAX, W_FULL, W_TEST, W_SIM_FIRST, W_INCR, W_LIGHT, EXTRA_SCRIPTS
    if not isinstance(cfg, dict):
        raise ValueError("配置文件顶层必须是对象")
    cores = os.cpu_count() or 4
    weights = dict(DEFAULT_WEIGHTS)
    w = cfg.get("weights") or {}
    if not isinstance(w, dict):
        raise ValueError("weights 必须是对象")
    for k, v in w.items():
        if k not in DEFAULT_WEIGHTS:
            raise ValueError("weights 里不认识的任务类型：%s（可用：%s）" % (k, "、".join(DEFAULT_WEIGHTS)))
        if not isinstance(v, int) or v < 0:
            raise ValueError("weights.%s 必须是非负整数" % k)
        weights[k] = v
    cap = cfg.get("cap", max(1, round(cores * CAP_PER_CORE)))
    cpu_max = cfg.get("cpu_max", CPU_MAX_DEFAULT)
    load_max = cfg.get("load_max")
    if not isinstance(cap, int) or cap < 1:
        raise ValueError("cap 必须是正整数")
    if isinstance(cpu_max, bool) or not isinstance(cpu_max, (int, float)) or not 0 < cpu_max <= 100:
        raise ValueError("cpu_max 必须是 1 到 100 之间的数（百分比）")
    if load_max is not None and (isinstance(load_max, bool) or not isinstance(load_max, (int, float))
                                 or load_max <= 0):
        raise ValueError("load_max 必须是正数，不想检查负载就不写这一项")
    scripts = cfg.get("extra_scripts") or []
    if not isinstance(scripts, list):
        raise ValueError("extra_scripts 必须是数组")
    parsed = {}
    for s in scripts:
        if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not s["name"]:
            raise ValueError("extra_scripts 每一项都要有 name")
        if s.get("type") == "sim_boot":
            parsed[s["name"]] = ("sim_boot", None)
        elif isinstance(s.get("weight"), int) and s["weight"] > 0:
            parsed[s["name"]] = ("fixed", s["weight"])
        else:
            raise ValueError("extra_scripts 里 %s 要么写 \"type\": \"sim_boot\"，要么写正整数 weight" % s["name"])
    CAP, CPU_MAX = cap, float(cpu_max)
    LOAD_MAX = None if load_max is None else float(load_max)
    W_FULL, W_TEST, W_SIM_FIRST = weights["full"], weights["test"], weights["sim_first_boot"]
    W_INCR, W_LIGHT = weights["incremental"], weights["light"]
    EXTRA_SCRIPTS = parsed


def load_config():
    """读配置文件。文件不存在用默认值；读坏了也用默认值，原因记在 CONFIG_ERROR 里由 status 显示。"""
    global CONFIG_ERROR
    CONFIG_ERROR = None
    apply_config({})
    p = config_path()
    if not os.path.exists(p):
        return
    try:
        with open(p, encoding="utf-8") as f:
            apply_config(json.load(f))
    except Exception as e:
        CONFIG_ERROR = "%s：%s" % (p, e)
        apply_config({})


load_config()


# ---------------------------------------------------------------- 分类


@dataclass
class Job:
    kind: str
    weight: int
    hold: int = 0
    detail: str = ""


XCODEBUILD_READONLY = {
    "-list", "-showBuildSettings", "-version", "-showsdks", "-showdestinations",
    "-showTestPlans", "-help", "-usage", "-checkFirstLaunchStatus", "-runFirstLaunch",
    "-showComponent", "-exportArchive", "-exportLocalizations", "-importLocalizations",
    "-downloadPlatform", "-downloadAllPlatforms", "-find-executable", "-find-library",
    "-resolvePackageDependencies",
}
XCODEBUILD_TEST_ACTIONS = {"test", "test-without-building", "build-for-testing"}
XCODEBUILD_ACTIONS = {"build", "archive", "analyze", "install", "installsrc", "clean",
                      "docbuild"} | XCODEBUILD_TEST_ACTIONS
GRADLE_READONLY = {"tasks", "help", "dependencies", "properties", "projects", "wrapper",
                   "buildEnvironment", "outgoingVariants", "javaToolchains", "clean"}
GRADLE_QUERY_FLAGS = {"--stop", "--status", "--version", "-v", "-h", "--help", "-?"}
# 带值的 gradle 选项（--opt=值 是一个词，不在这里）
GRADLE_VALUE_OPTS = {"-p", "--project-dir", "-b", "--build-file", "-c", "--settings-file", "-g",
                     "--gradle-user-home", "-x", "--exclude-task", "-I", "--init-script", "--include-build",
                     "--console", "--warning-mode", "--max-workers", "--priority", "--project-cache-dir",
                     "-D", "-P", "--system-prop", "--project-prop", "-M", "--write-verification-metadata",
                     "--dependency-verification", "-F", "--update-locks", "--tests"}
SKIP_PREFIX = {"command", "exec", "time", "nohup", "env", "caffeinate", "nice", "noglob",
               "builtin", "sudo"}
# 这些前缀不是可执行文件，只有 shell 认识：buildq run 自己执行命令时要去掉
SHELL_ONLY_PREFIX = {"command", "exec", "noglob", "builtin"}
# 前缀命令后面带值的选项（选项本身以 - 开头直接跳过，这些还要多跳一个值）
PREFIX_VALUE_OPTS = {
    "env": {"-u", "-P", "-S"},
    "caffeinate": {"-t", "-w"},
    "nice": {"-n"},
    "sudo": {"-u", "-g", "-C", "-p", "-U", "-r", "-t", "-D", "-R", "-T"},
    "exec": {"-a"},
}
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 切分后片段开头的 shell 关键字：if true; then swift build; fi 切出来是「then swift build」
SHELL_KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!"}
LEADING_KEYWORDS = re.compile(r"^(?:(?:if|then|else|elif|while|until|do|!)(?:\s+|$))+")


def _arg_value(args, flag):
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def _derived_data_has_build(workspace):
    """默认 DerivedData 里这个工程有没有编译中间产物。"""
    for info in glob.glob(os.path.join(DERIVED_DATA, "*", "info.plist")):
        try:
            with open(info, "rb") as f:
                wp = plistlib.load(f).get("WorkspacePath")
        except Exception:
            continue
        if wp and os.path.realpath(wp) == os.path.realpath(workspace):
            if os.path.isdir(os.path.join(os.path.dirname(info), "Build", "Intermediates.noindex")):
                return True
    return False


def _xcode_build_is_incremental(args, cwd):
    ddp = _arg_value(args, "-derivedDataPath")
    if ddp:
        ddp = os.path.join(cwd, os.path.expanduser(ddp))
        return os.path.isdir(os.path.join(ddp, "Build", "Intermediates.noindex"))
    target = _arg_value(args, "-workspace") or _arg_value(args, "-project")
    if target:
        target = os.path.join(cwd, os.path.expanduser(target))
    else:
        found = sorted(glob.glob(os.path.join(cwd, "*.xcworkspace"))) or \
            sorted(glob.glob(os.path.join(cwd, "*.xcodeproj")))
        if not found:
            return False
        target = found[0]
    return _derived_data_has_build(target.rstrip("/"))


def classify_xcodebuild(args, cwd):
    if any(a in XCODEBUILD_READONLY for a in args):
        return None
    actions = [a for a in args if a in XCODEBUILD_ACTIONS]
    if actions and all(a == "clean" for a in actions):
        return None
    # clean build 先删掉中间产物再编，旧产物在也是全量
    incr = "clean" not in actions and _xcode_build_is_incremental(args, cwd)
    build_w = W_INCR if incr else W_FULL
    label = "增量" if incr else "全量"
    if any(a in XCODEBUILD_TEST_ACTIONS for a in actions):
        return Job("xcode_test", max(W_TEST, build_w), detail="xcodebuild 测试（编译按%s）" % label)
    return Job("xcode_build", build_w, detail="xcodebuild %s编译" % label)


def classify_gradle(prog, args, cwd):
    tasks, flags, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            flags.append(a)
            if a in GRADLE_VALUE_OPTS:
                i += 1          # -p <目录>、-x <任务> 这类的值不是要跑的任务
        else:
            tasks.append(a)
        i += 1
    # --version / --help / --status / --stop 只打印信息或管守护进程，带了就不跑任务
    if any(f in GRADLE_QUERY_FLAGS for f in flags):
        return None
    if tasks and all(t.split(":")[-1] in GRADLE_READONLY for t in tasks):
        return None
    if not tasks:
        # 没写任务时跑工程配置的默认任务，不知道是什么，按全量
        return Job("gradle_build", W_FULL, detail="gradle 默认任务（按全量）")
    root = _arg_value(args, "-p") or _arg_value(args, "--project-dir")
    if root:
        root = os.path.join(cwd, os.path.expanduser(root))
    elif "/" in prog:
        root = os.path.join(cwd, os.path.dirname(prog))
    else:
        root = cwd
    cleans = any(t.split(":")[-1] == "clean" for t in tasks)
    # 写了模块的任务（:feature:assembleDebug）看这个模块有没有中间产物，别的模块编过不算；
    # 有一个没编过就按全量。没写模块的任务还按「有没有任何模块编过」算
    modules = [[p for p in t.split(":")[:-1] if p] for t in tasks]
    explicit = [m for m in modules if m]
    if not all(os.path.isdir(os.path.join(root, *m, "build", "intermediates")) for m in explicit):
        has_build = False
    elif len(explicit) < len(modules):
        has_build = bool(glob.glob(os.path.join(root, "*", "build", "intermediates")))
    else:
        has_build = True
    incr = not cleans and has_build
    build_w = W_INCR if incr else W_FULL
    label = "增量" if incr else "全量"
    names = " ".join(t.split(":")[-1].lower() for t in tasks)
    if "test" in names or "connected" in names:
        return Job("gradle_test", max(W_TEST, build_w), detail="gradle 测试（编译按%s）" % label)
    return Job("gradle_build", build_w, detail="gradle %s编译" % label)


def simctl_devices(device_set=None):
    """device_set：simctl --set 指定的设备集目录，None 为默认设备集。"""
    cmd = ["xcrun", "simctl"] + (["--set", device_set] if device_set else []) + ["list", "devices", "-j"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout
        data = json.loads(out)
    except Exception:
        return []
    return [d for devs in data.get("devices", {}).values() for d in devs]


def _device_set_dir(value, cwd):
    """simctl --set 的值换成设备集目录；testing 是 Xcode 测试用的设备集。"""
    if value == "testing":
        return os.path.expanduser("~/Library/Developer/XCTestDevices")
    return os.path.join(cwd, os.path.expanduser(value))


def sim_boot_job(device, devices=None, device_set=None):
    """开一台模拟器要占多少。已经开着的返回 None。device_set 为 None 时查默认设备集。"""
    devices = simctl_devices(device_set) if devices is None else devices
    booted = [d for d in devices if d.get("state") == "Booted"]
    if device is None:
        if booted:
            return None
        return Job("sim_boot", W_LIGHT, HOLD_SIM, "模拟器开机（未指定设备）")
    if device == "booted":
        return None
    matches = [d for d in devices if d.get("udid") == device] or \
        [d for d in devices if d.get("name") == device]
    if len(matches) == 1:
        d = matches[0]
        if d.get("state") == "Booted":
            return None
        # 第一次开机才会建 data/Containers/Data；data/Library/Preferences 在 simctl create 时就有，不能用来判断
        containers = os.path.join(device_set or SIM_DEVICES, d["udid"], "data", "Containers", "Data")
        if os.path.isdir(containers):
            return Job("sim_boot", W_LIGHT, HOLD_SIM, "模拟器开机 %s" % d.get("name"))
        return Job("sim_boot_first", W_SIM_FIRST, HOLD_SIM_FIRST, "模拟器首次开机 %s" % d.get("name"))
    return Job("sim_boot_first", W_SIM_FIRST, HOLD_SIM_FIRST, "模拟器开机 %s（设备无法确定，按首次算）" % device)


def _skip_prefix_options(prefix, words, i):
    """跳过前缀命令自己的选项（caffeinate -i、nice -n 10、sudo -u x），返回真正命令的下标。"""
    value_opts = PREFIX_VALUE_OPTS.get(prefix, set())
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        if words[i] == "--":
            return i + 1
        i += 2 if words[i] in value_opts else 1
    return i


def _command_is_query(words, i):
    """words[i] 是 command：带 -v / -V（含 -p -v、-pv 这类写法）只是查命令在哪，不执行。"""
    j = i + 1
    while j < len(words) and words[j].startswith("-") and words[j] not in ("-", "--"):
        if set(words[j][1:]) & {"v", "V"}:
            return True
        j += 1
    return False


def strip_prefix(words):
    i = 0
    while i < len(words):
        w = words[i]
        if ENV_ASSIGN.match(w) or w in SHELL_KEYWORDS:
            i += 1
        elif w in SKIP_PREFIX:
            if w == "command" and _command_is_query(words, i):
                return []
            i = _skip_prefix_options(w, words, i + 1)
        else:
            break
    return words[i:]


def exec_argv(cmd):
    """buildq run 自己执行命令时，去掉只有 shell 认识的写法：开头的 FOO=bar 放进环境变量，
    noglob / builtin / exec / command 这类前缀连同选项去掉。返回（argv, 环境变量）。"""
    env = dict(os.environ)
    cmd = list(cmd)
    default_path = False
    i = 0
    while i < len(cmd):
        if ENV_ASSIGN.match(cmd[i]):
            k, v = cmd[i].split("=", 1)
            env[k] = v
            i += 1
        elif cmd[i] == "command" and _command_is_query(cmd, i):
            # command -v 只查命令在哪，交给 shell 照原样执行，不能去掉前缀变成执行
            return ["/bin/sh", "-c", " ".join(shlex.quote(w) for w in cmd[i:])], env
        elif cmd[i] in SHELL_ONLY_PREFIX:
            if cmd[i] == "command":
                j = i + 1
                while j < len(cmd) and cmd[j].startswith("-") and cmd[j] not in ("-", "--"):
                    default_path = default_path or "p" in cmd[j][1:]
                    j += 1
            i = _skip_prefix_options(cmd[i], cmd, i + 1)
        else:
            break
    argv = cmd[i:]
    if default_path and argv and "/" not in argv[0]:
        # command -p：按系统默认路径找命令（传给命令的 PATH 不变）
        found = shutil.which(argv[0], path=os.confstr("CS_PATH"))
        if found:
            argv[0] = found
    return argv, env


def classify_argv(argv, cwd, devices=None):
    """一条简单命令（已切好词）是不是重任务。"""
    argv = strip_prefix(argv)
    if not argv:
        return None
    prog, args = argv[0], argv[1:]
    base = os.path.basename(prog)
    if base == "xcrun" and args:
        while args and args[0].startswith("-"):
            args = args[2:] if args[0] in ("--sdk", "-sdk", "--toolchain", "-toolchain") else args[1:]
        if not args:
            return None
        prog, args = args[0], args[1:]
        base = os.path.basename(prog)
    if base == "xcodebuild":
        return classify_xcodebuild(args, cwd)
    if base in ("gradlew", "gradle"):
        return classify_gradle(prog, args, cwd)
    if base == "swift" and args and args[0] in ("build", "test"):
        return Job("swift", W_LIGHT, detail="swift %s" % args[0])
    if base == "simctl":
        # 全局选项写在子命令前：simctl --set <目录> boot <设备>，设备要到这个设备集里查
        device_set = None
        while args and args[0] in ("--set", "--profiles"):
            if args[0] == "--set" and len(args) > 1:
                device_set = _device_set_dir(args[1], cwd)
            args = args[2:]
        if args and args[0] == "boot":
            return sim_boot_job(args[1] if len(args) > 1 else None, devices, device_set)
        return None
    # 配置文件里登记的脚本：直接执行或 bash / sh / zsh <脚本> 都算
    if base in ("bash", "sh", "zsh") and args and os.path.basename(args[0]) in EXTRA_SCRIPTS:
        base, args = os.path.basename(args[0]), args[1:]
    if base in EXTRA_SCRIPTS:
        how, weight = EXTRA_SCRIPTS[base]
        if how == "sim_boot":
            positional = [a for a in args if not a.startswith("-")]
            return sim_boot_job(positional[0] if positional else None, devices)
        return Job("script", weight, detail="脚本 %s" % base)
    return None


PREFILTER = re.compile(r"xcodebuild|gradle|swift|simctl")
REDIRECT = re.compile(r"^(\d*|&)(>>?|<)(&\d+|.+)?$")
SHELLS = ("bash", "sh", "zsh")


def _strip_redirects(words, herestrings=None):
    """去掉重定向。here-string（<<< 文本）的文本收进 herestrings：交给 shell 执行时它就是命令。"""
    out = []
    skip = False
    for i, w in enumerate(words):
        if skip:
            skip = False
            continue
        if w.startswith("<<<"):
            text = w[3:] if len(w) > 3 else (words[i + 1] if i + 1 < len(words) else "")
            skip = len(w) == 3
            if herestrings is not None:
                herestrings.append(text)
            continue
        if w in ("<<", "<<-"):
            skip = True          # heredoc 的结束标记单独成词
            continue
        m = REDIRECT.match(w)
        if m:
            if not m.group(3):
                skip = True      # 「> 文件」分成了两个词
            continue
        out.append(w)
    return out


HEREDOC = re.compile(r"""<<(-?)[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|\\?([^\s;&|<>()]+))""")


def _split_raw(command):
    """按 || && ; | |& 换行 和后台 & 切开，引号和反斜杠转义里的不切；2>&1、&>file 里的 & 不切。

    词首的 # 到行尾是注释，跳过；heredoc 的正文不当命令切，挂在写 << 的那一段上。
    返回 [[片段原文, [heredoc 正文…]]]。
    """
    parts, buf, i, n = [], [], 0, len(command)
    pending = []     # 本行出现、正文还没读的 heredoc：(结束标记, 是否 <<-, 所在片段下标)
    quote = None

    def flush():
        parts.append(["".join(buf), []])
        buf.clear()

    while i < n:
        c = command[i]
        # 反斜杠续行：shell 把「\ + 换行」整个删掉，前后接成一行（单引号里不算）
        if c == "\\" and command.startswith("\n", i + 1) and quote != "'":
            i += 2
            continue
        if quote:
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            buf.append(c + command[i + 1])
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
            buf.append(c)
            i += 1
            continue
        if c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            while i < n and command[i] != "\n":
                i += 1
            continue
        if command.startswith("<<<", i):
            # here-string 整个吃掉，不能让后两个字符再被当成 heredoc；前后补空格，bash<<<'…' 也能切开
            buf.append(" <<< ")
            i += 3
            continue
        if command.startswith("<<", i):
            m = HEREDOC.match(command, i)
            if m:
                delim = next(g for g in m.groups()[1:] if g is not None)
                pending.append((delim, m.group(1) == "-", len(parts)))
                buf.append(m.group(0))
                i = m.end()
                continue
        two = command[i:i + 2]
        if two in ("&&", "||", "|&"):
            flush()
            i += 2
            continue
        if c == "\n" and pending:
            flush()
            i += 1
            for delim, dash, idx in pending:
                body = []
                while i < n:
                    j = command.find("\n", i)
                    j = n if j < 0 else j
                    line = command[i:j]
                    i = j + 1
                    if (line.lstrip("\t") if dash else line) == delim:
                        break
                    body.append(line)
                parts[idx][1].append("\n".join(body))
            pending = []
            continue
        if c in ";\n|":
            flush()
            i += 1
            continue
        if c == "&":
            prev = buf[-1][-1:] if buf else ""
            nxt = command[i + 1] if i + 1 < n else ""
            if prev in ("<", ">") or nxt == ">":
                buf.append(c)
                i += 1
                continue
            flush()
            i += 1
            continue
        buf.append(c)
        i += 1
    flush()
    for delim, dash, idx in pending:      # 写了 << 但命令里没有正文
        parts[idx][1].append("")
    return parts


def shell_c_script(words):
    """bash / sh / zsh 带 -c 时要执行的脚本文本，不是这种调用返回 None。
    认得组合短选项（-ec、-lc、-euxc）和带值的 -o / +o（-eo pipefail -c）。"""
    if not words or os.path.basename(words[0]) not in SHELLS:
        return None
    has_c, i = False, 1
    while i < len(words) and words[i][:1] in ("-", "+") and words[i] not in ("-", "+"):
        w = words[i]
        if w == "--":
            i += 1
            break
        if not w.startswith("--") and "c" in w[1:]:
            has_c = True
        # -o / +o 以及以 o 结尾的组合（-eo、-euxo）后面跟一个选项名（pipefail）
        i += 2 if not w.startswith("--") and w.endswith("o") else 1
    return words[i] if has_c and i < len(words) else None


def _command_substitutions(command):
    """命令里 $(…) 和 `…` 的内容（单引号里的不算，$((…)) 是算术不算）。嵌套的由递归 classify_shell 处理。"""
    out, i, n, quote = [], 0, len(command), None
    while i < n:
        c = command[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            if c == "'":
                quote = None
            i += 1
            continue
        if c == "'" and quote is None:
            quote = "'"
            i += 1
            continue
        if c == '"':
            quote = None if quote == '"' else '"'
            i += 1
            continue
        if command.startswith("$(", i) and not command.startswith("$((", i):
            depth, j, q = 1, i + 2, None
            while j < n and depth:
                d = command[j]
                if d == "\\" and q != "'":
                    j += 2
                    continue
                if q:
                    if d == q:
                        q = None
                elif d in ("'", '"'):
                    q = d
                elif d == "(":
                    depth += 1
                elif d == ")":
                    depth -= 1
                j += 1
            out.append(command[i + 2:j - 1] if depth == 0 else command[i + 2:])
            i = j
            continue
        if c == "`":
            j = command.find("`", i + 1)
            while j > 0 and command[j - 1] == "\\":
                j = command.find("`", j + 1)
            end = n if j < 0 else j
            out.append(command[i + 1:end])
            i = end + 1
            continue
        i += 1
    return out


def split_segments(command):
    """把 shell 命令粗切成简单命令，返回 [(原文, 去掉重定向后的词, heredoc 正文列表)]。
    切不动（引号不配对）时按空白切。"""
    segs = []
    for part, bodies in _split_raw(command):
        part = part.strip().lstrip("({").rstrip(")}").strip()
        # 开头的 then / do / ! 这类关键字从原文里也去掉：拒绝提示要拿原文改写成 buildq run -- <原文>
        part = LEADING_KEYWORDS.sub("", part)
        if not part:
            continue
        try:
            words = shlex.split(part, comments=True)
        except ValueError:
            words = part.split()
        bodies = list(bodies)
        words = _strip_redirects(words, bodies)
        if words:
            segs.append((part, words, bodies))
    return segs


def is_buildq(word):
    return os.path.basename(word) in ("buildq", "buildq.py")


def classify_shell(command, cwd, devices=None):
    """一条 shell 命令里所有没包 buildq 的重任务，返回 [(原文片段, 任务)]。"""
    # 预筛选前先去掉反斜杠续行和引号：sw\<换行>ift build、sw"ift" build 照样是 swift build
    flat = command.replace("\\\n", "").replace('"', "").replace("'", "")
    if not PREFILTER.search(flat) and not any(name in flat for name in EXTRA_SCRIPTS):
        return []
    found = []
    # $(…) 和 `…` 里的命令照样执行：RESULT=$(xcodebuild … 2>&1 | tail)
    # 注释和 heredoc 正文里写的 $(…) 只是文字（文档、示例），先去掉再找
    code = "\n".join(part for part, _ in _split_raw(command))
    for inner in _command_substitutions(code):
        found.extend(classify_shell(inner, cwd, devices))
    cur = cwd
    for raw, words, bodies in split_segments(command):
        if words[0] == "cd" and len(words) > 1:
            cur = os.path.join(cur, os.path.expanduser(words[1]))
            continue
        rest = strip_prefix(words)
        if rest and is_buildq(rest[0]):
            continue
        # bash -c "…" / zsh -lc "…"：引号里的命令单独再查一遍，不能靠包一层 shell 绕过
        script = shell_c_script(rest)
        if script is not None:
            found.extend(classify_shell(script, cur, devices))
            continue
        # bash <<EOF … EOF、bash <<< '…'、bash -s -- 参数 <<< '…'：标准输入就是要执行的命令
        opts = []
        for a in rest[1:]:
            if not a.startswith("-") or a == "--":
                break
            opts.append(a)
        reads_stdin = len(opts) == len(rest) - 1 or "-s" in opts
        if rest and os.path.basename(rest[0]) in SHELLS and bodies and reads_stdin:
            for body in bodies:
                found.extend(classify_shell(body, cur, devices))
            continue
        job = classify_argv(words, cur, devices)
        if job:
            found.append((raw, job))
    # 命令替换里的命令和切分出的片段可能是同一条（R=$(a; swift build) 两边都会找到 swift build）；
    # 同一句在不同目录跑（权重可能不同）只留一条，取最重的
    best = {}
    for raw, job in found:
        if raw not in best or job.weight > best[raw].weight:
            best[raw] = job
    return list(best.items())


def classify_run(cmd, cwd):
    """buildq run / classify 收到的命令算多重。bash -c '…' 里的重任务也算：包一层 shell 交给 buildq，
    钩子不再查里面（见 classify_shell 跳过 buildq 那段），这里不算就直接执行了。"""
    job = classify_argv(cmd, cwd)
    if job:
        return job
    rest = strip_prefix(cmd)
    script = shell_c_script(rest)
    if script is not None:
        found = classify_shell(script, cwd)
        if found:
            # 脚本里的命令一条接一条跑，取最重的一条
            return Job("shell", max(j.weight for _, j in found), max(j.hold for _, j in found),
                       "shell 里的重任务：" + "、".join(j.detail for _, j in found))
    return None


# ---------------------------------------------------------------- 状态


SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  state TEXT NOT NULL,            -- queued / reserved / running / done / dropped
  kind TEXT, weight INTEGER, hold INTEGER DEFAULT 0, detail TEXT,
  source TEXT,                    -- cli / mcp
  priority INTEGER DEFAULT 0,
  created REAL, heartbeat REAL, started REAL, finished REAL, hold_until REAL,
  owner_pid INTEGER, child_pid INTEGER, session TEXT, tool_name TEXT, tool_use_id TEXT,
  cwd TEXT, cmd TEXT, exit_code INTEGER,
  cpu_avg REAL, cpu_peak REAL, load_peak REAL, samples INTEGER, note TEXT
);
"""


@contextmanager
def locked_db():
    d = home()
    os.makedirs(d, mode=0o700, exist_ok=True)
    with open(os.path.join(d, "lock"), "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        db = sqlite3.connect(os.path.join(d, "queue.sqlite3"), timeout=30)
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        try:
            yield db
            db.commit()
        finally:
            db.close()


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def group_alive(pgid):
    if not pgid:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def load1():
    return os.getloadavg()[0]


_HOST_PORT = None
_CPU_LAST = None    # (采样时刻, 累计时钟, 上次算出的占用率)


def _cpu_ticks():
    """全机累计 CPU 时钟：(user, system, idle, nice)。取 HOST_CPU_LOAD_INFO，和 top 的口径一致。"""
    global _HOST_PORT
    import ctypes
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    if _HOST_PORT is None:
        libc.mach_host_self.restype = ctypes.c_uint
        _HOST_PORT = libc.mach_host_self()
    info, count = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
    if libc.host_statistics(_HOST_PORT, 3, info, ctypes.byref(count)) != 0:   # 3 = HOST_CPU_LOAD_INFO
        raise OSError("host_statistics 失败")
    return tuple(info)


def cpu_busy():
    """全机 CPU 占用百分比（100 - 空闲）。取不到返回 None，调用方按放行处理。

    排队进程每轮轮询都会调用，用上一次采样做差；一次性进程（钩子、status）没有上一次采样，现采 CPU_SAMPLE_SECS 秒。
    """
    global _CPU_LAST
    try:
        now = time.time()
        if _CPU_LAST and now - _CPU_LAST[0] < 0.5 and _CPU_LAST[2] is not None:
            return _CPU_LAST[2]
        if not _CPU_LAST or now - _CPU_LAST[0] > CPU_SAMPLE_MAX_AGE:
            _CPU_LAST = (now, _cpu_ticks(), None)
            time.sleep(CPU_SAMPLE_SECS)
            now = time.time()
        ticks = _cpu_ticks()
        delta = [b - a for a, b in zip(_CPU_LAST[1], ticks)]
        total = sum(delta)
        value = 100.0 * (total - delta[2]) / total if total > 0 else None
        _CPU_LAST = (now, ticks, value)
        return value
    except Exception:
        return None


def mem_pressure():
    try:
        out = subprocess.run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return int(out)
    except Exception:
        return 1


# 测试用：BUILDQ_TEST_LOAD 固定负载值、BUILDQ_TEST_CPU 固定 CPU 占用（默认 0），同时视内存压力为正常；
# BUILDQ_POLL 改轮询间隔
if os.environ.get("BUILDQ_TEST_LOAD"):
    LOAD_FN = lambda: float(os.environ["BUILDQ_TEST_LOAD"])  # noqa: E731
    CPU_FN = lambda: float(os.environ.get("BUILDQ_TEST_CPU") or 0)  # noqa: E731
    PRESSURE_FN = lambda: 1  # noqa: E731
else:
    LOAD_FN = load1
    CPU_FN = cpu_busy
    PRESSURE_FN = mem_pressure
if os.environ.get("BUILDQ_POLL"):
    POLL_INTERVAL = float(os.environ["BUILDQ_POLL"])
# 测试用：子进程启动后、登记进程组号前停这么多秒，用来复现这段时间里包装进程被杀
GATE_DELAY = float(os.environ.get("BUILDQ_TEST_GATE_DELAY") or 0)


def cleanup(db, now):
    for t in db.execute("SELECT * FROM tickets WHERE state IN ('queued','reserved','running')").fetchall():
        if t["state"] == "queued":
            # 命令行任务的排队进程就是 owner_pid，只看它在不在（机器休眠醒来时心跳会断，不能据此作废）
            if t["source"] == "cli":
                if not pid_alive(t["owner_pid"]):
                    db.execute("UPDATE tickets SET state='dropped', finished=?, note='排队进程已退出' WHERE id=?",
                               (now, t["id"]))
            elif now - (t["heartbeat"] or t["created"]) > HEARTBEAT_TTL:
                db.execute("UPDATE tickets SET state='dropped', finished=?, note='排队进程已不在' WHERE id=?",
                           (now, t["id"]))
        elif t["state"] == "reserved":
            if now - t["started"] > RESERVE_TTL:
                db.execute("UPDATE tickets SET state='done', finished=?, note='轮到后未在时限内重新调用' WHERE id=?",
                           (now, t["id"]))
        else:
            held = (t["hold_until"] or 0) > now
            if held:
                continue
            if t["source"] == "cli":
                group = t["child_pid"]     # 子进程自成一组，组号就是子进程号
                if t["finished"] is not None:
                    # 命令退出了，组里还有进程在跑（脚本里 & 起的编译）：继续占，最多 GROUP_LINGER_MAX
                    if group and group_alive(group) and now - t["finished"] < GROUP_LINGER_MAX:
                        continue
                    db.execute("UPDATE tickets SET state='done' WHERE id=?", (t["id"],))
                    continue
                # 包装进程被 kill -9 时子进程（真正的编译）可能还活着：两个都不在才算结束
                if pid_alive(t["owner_pid"]) or pid_alive(group):
                    continue
                if group and group_alive(group):
                    # 只剩组里的进程：从现在起按「命令已退出」算，最多再占 GROUP_LINGER_MAX
                    db.execute("UPDATE tickets SET finished=?, note=? WHERE id=?",
                               (now, t["note"] or "包装进程和命令都已退出，组里还有进程", t["id"]))
                    continue
                db.execute("UPDATE tickets SET state='done', finished=?, note=? WHERE id=?",
                           (now, t["note"] or "进程已退出，未记录结果", t["id"]))
            else:
                if t["finished"] is not None:
                    db.execute("UPDATE tickets SET state='done' WHERE id=?", (t["id"],))
                elif now - t["started"] > MCP_RECLAIM_AFTER and not pid_alive(t["owner_pid"]):
                    db.execute("UPDATE tickets SET state='done', finished=?, note='超时且会话进程已不在，自动收回' WHERE id=?",
                               (now, t["id"]))


def active_weight(db):
    r = db.execute("SELECT COALESCE(SUM(weight),0) FROM tickets WHERE state IN ('reserved','running')").fetchone()
    return int(r[0])


def queue_order(db):
    return db.execute("SELECT * FROM tickets WHERE state='queued' ORDER BY priority DESC, id ASC").fetchall()


def head_blocker(db, weight):
    """排第一位、权重为 weight 的任务现在能不能放行；能放行返回 None，否则返回原因。"""
    used = active_weight(db)
    # 什么都没在跑时不看权重：小核数机器上 CAP 可能比一次全量编译的权重还小
    if used > 0 and used + weight > CAP:
        return "权重已用 %d/%d，本任务需要 %d" % (used, CAP, weight)
    pr = PRESSURE_FN()
    if pr > PRESSURE_MAX:
        return "内存压力 %d，高于正常" % pr
    # 什么都没在跑时不看 CPU 和负载：其他程序的常驻占用不能让队列一直放不进
    if used == 0:
        return None
    cpu = CPU_FN()
    if cpu is not None and cpu > CPU_MAX:
        return "全机 CPU 占用 %.0f%% 超过 %g%%" % (cpu, CPU_MAX)
    if LOAD_MAX is not None:
        ld = LOAD_FN()
        if ld > LOAD_MAX:
            return "1 分钟平均负载 %.1f 超过 %g（配置里的 load_max）" % (ld, LOAD_MAX)
    return None


def try_admit(db, ticket_id, now):
    """只放行排在第一位的任务。返回（是否放行, 原因）。

    排第一的如果是别人的 MCP 任务且已经能放行，顺手把它转成「已轮到」：MCP 任务的等待进程
    可能还没起来，不能让它挡住后面的人。
    """
    cleanup(db, now)
    while True:
        order = queue_order(db)
        pos = next((i for i, t in enumerate(order) if t["id"] == ticket_id), None)
        if pos is None:
            return False, "任务不在队列里"
        head = order[0]
        why = head_blocker(db, head["weight"])
        if pos == 0:
            return (True, "放行") if why is None else (False, why)
        if why is None and head["source"] == "mcp":
            mark_started(db, head["id"], "reserved", now)
            continue
        return False, "排在第 %d 位" % (pos + 1)


def new_ticket(db, job, source, now, owner_pid=None, session=None, tool_name=None, cwd=None, cmd=None):
    cur = db.execute(
        "INSERT INTO tickets (state, kind, weight, hold, detail, source, created, heartbeat,"
        " owner_pid, session, tool_name, cwd, cmd) VALUES ('queued',?,?,?,?,?,?,?,?,?,?,?,?)",
        (job.kind, job.weight, job.hold, job.detail, source, now, now, owner_pid, session, tool_name, cwd, cmd))
    return int(cur.lastrowid)


def mark_started(db, ticket_id, state, now, owner_pid=None, tool_use_id=None):
    hold = db.execute("SELECT hold FROM tickets WHERE id=?", (ticket_id,)).fetchone()["hold"] or 0
    db.execute("UPDATE tickets SET state=?, started=?, hold_until=?, owner_pid=COALESCE(?, owner_pid),"
               " tool_use_id=COALESCE(?, tool_use_id) WHERE id=?",
               (state, now, now + hold if hold else None, owner_pid, tool_use_id, ticket_id))


def queue_position(db, ticket_id):
    order = queue_order(db)
    return next((i + 1 for i, t in enumerate(order) if t["id"] == ticket_id), None)


def log(msg):
    print("[buildq] %s" % msg, file=sys.stderr, flush=True)


class _Taken:
    """wait_admitted 的结果：工单被另一笔调用认领走了（按假值处理，调用方要重新排队）。"""

    def __bool__(self):
        return False


TAKEN = _Taken()


def wait_admitted(ticket_id, admitted_state, deadline=None, owner_pid=None, quiet=False, tool_use_id=None):
    """等到工单放行，返回 True / False / TAKEN。

    tool_use_id 和放行写在同一个事务里，并用它确认工单没被另一笔调用认领走（认领走了返回 TAKEN）。
    """
    last = ""
    while True:
        now = time.time()
        with locked_db() as db:
            # 先清理再续心跳：等待进程起晚了（MCP 任务超过 HEARTBEAT_TTL 才开始等），排队已经作废
            cleanup(db, now)
            row = db.execute("SELECT state, tool_use_id FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if row is None or row["state"] != "queued":
                if row is not None and row["state"] == admitted_state:
                    # 同会话另一笔同参数的调用先认领了这张工单：不是自己的，不能算放行
                    if tool_use_id is not None and row["tool_use_id"] not in (None, tool_use_id):
                        return TAKEN
                    return True
                if row is not None and tool_use_id is not None and row["tool_use_id"] not in (None, tool_use_id):
                    return TAKEN     # 被别人认领后已经跑完了
                if not quiet:
                    log("任务 %d 已不在队列（%s）" % (ticket_id, row["state"] if row else "不存在"))
                return False
            db.execute("UPDATE tickets SET heartbeat=? WHERE id=?", (now, ticket_id))
            ok, why = try_admit(db, ticket_id, now)
            if ok:
                mark_started(db, ticket_id, admitted_state, now, owner_pid=owner_pid, tool_use_id=tool_use_id)
                if not quiet and admitted_state == "running":
                    log("任务 %d 开始执行" % ticket_id)
                return True
        if why != last and not quiet:
            log("任务 %d 等待中：%s" % (ticket_id, why))
            last = why
        if deadline is not None and time.time() >= deadline:
            return False
        time.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------- 采样


def system_cpu_cores():
    try:
        out = subprocess.run(["ps", "-A", "-o", "%cpu="], capture_output=True, text=True, timeout=10).stdout
        return sum(float(x) for x in out.split()) / 100.0
    except Exception:
        return -1.0


class Sampler(threading.Thread):
    """任务运行期间每 10 秒记一次全机 CPU 占用（核数）和负载，供以后按真实数据调权重。

    编译的大头在 XCBBuildService / gradle daemon 这类不是子进程的服务里，只统计子进程会严重偏低，
    所以记全机数据；同一时段还有哪些任务在跑，history 里按时间能对出来。
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.cpu = []
        self.load = []

    def run(self):
        while not self.stop.wait(SAMPLE_INTERVAL):
            c = system_cpu_cores()
            if c >= 0:
                self.cpu.append(c)
            self.load.append(load1())


# ---------------------------------------------------------------- 子进程


CANCEL_GRACE = 30     # 取消后最多等进程组里剩下的进程退出这么久，再归还名额


def _controlling_tty():
    """stdin 是 buildq 的控制终端时返回它的 fd，否则 None（agent 后台运行时 stdin 不是终端，都是 None）。

    在后台启动（cmd &）也返回 fd：之后被 fg 切到前台时还要把终端交给子进程组。
    每次交接前都先看终端当前在谁手里，不在 buildq 或子进程组手里时不动它。
    """
    try:
        fd = sys.stdin.fileno()
        if os.isatty(fd):
            os.tcgetpgrp(fd)       # 不是控制终端时报错
            return fd
    except OSError:
        pass
    return None


def _set_foreground(fd, pgid):
    old = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    try:
        os.tcsetpgrp(fd, pgid)
    except OSError:
        pass
    finally:
        signal.signal(signal.SIGTTOU, old)


def _start_child(argv, env, tty):
    """fork 出子进程，返回（进程号, 闸门写端）。

    子进程自成一个进程组（取消时整组发信号），终端在 buildq 所在的组手里时把前台交给它（Ctrl-C、读终端照常），
    然后停在闸门上，等父进程把进程组号写进工单后 _open_gate 放行，再原样 exec 命令（argv 和环境变量不经过 shell）。
    闸门是为了：登记前包装进程被 kill -9，清理时查不到子进程会提前还名额；包装进程在放行前退出，
    写端关闭，子进程读到文件结束就退出，不执行命令。
    """
    gate_r, gate_w = os.pipe()
    parent_pgrp = os.getpgrp()
    pid = os.fork()
    if pid == 0:
        try:
            # SIGPIPE / SIGXFSZ：Python 启动时设成了忽略，exec 会继承，下游管道关了命令就不会像原来那样被终止
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGCONT, signal.SIGPIPE, signal.SIGXFSZ):
                signal.signal(s, signal.SIG_DFL)
            os.close(gate_w)
            os.setpgid(0, 0)
            if tty is not None:
                signal.signal(signal.SIGTTOU, signal.SIG_IGN)
                try:
                    # 终端还在 buildq 所在的组手里才接过来：在后台启动、或刚启动就被 Ctrl-Z / bg 时终端归 shell，不能抢
                    if os.tcgetpgrp(tty) == parent_pgrp:
                        os.tcsetpgrp(tty, os.getpid())
                except OSError:
                    pass
                signal.signal(signal.SIGTTOU, signal.SIG_DFL)
            if not os.read(gate_r, 1):
                os._exit(125)
            os.close(gate_r)
            os.execvpe(argv[0], argv, env)
        except FileNotFoundError:
            os.write(2, ("[buildq] 找不到命令 %s\n" % argv[0]).encode())
            os._exit(127)
        except PermissionError:
            os.write(2, ("[buildq] 没有权限执行 %s\n" % argv[0]).encode())
            os._exit(126)
        except BaseException:
            os._exit(126)
    os.close(gate_r)
    try:
        os.setpgid(pid, pid)       # 父子都设一遍，谁先跑都行
    except OSError:
        pass
    return pid, gate_w


def _open_gate(gate_w):
    try:
        os.write(gate_w, b"\n")
    except BrokenPipeError:
        pass        # 放行前子进程已经没了（比如启动时就按了 Ctrl-C），按它的退出状态收尾
    finally:
        os.close(gate_w)


def _wait_group_gone(pgid, timeout):
    deadline = time.time() + timeout
    while group_alive(pgid) and time.time() < deadline:
        time.sleep(0.2)


def _tty_owner(tty):
    try:
        return os.tcgetpgrp(tty)
    except OSError:
        return None


def _resume_child(tty, pid):
    """buildq 被 fg / bg 恢复（收到 SIGCONT）时调用：fg 时 shell 把终端交给了 buildq 所在的组，
    转交给子进程组；然后让子进程组继续。bg 时终端在 shell 手里，只让子进程组继续。"""
    if _tty_owner(tty) == os.getpgrp():
        _set_foreground(tty, pid)
    try:
        os.killpg(pid, signal.SIGCONT)
    except OSError:
        pass


def _wait_child(pid, tty):
    """等子进程退出，返回 waitpid 状态。

    在交互终端前台时，Ctrl-Z 只停住子进程组（终端前台在它那里），shell 还在等 buildq，提示符回不来。
    所以子进程停住时：终端还给 buildq 所在的组，buildq 整组停住，shell 就能拿回提示符。
    之后 fg / bg 恢复 buildq 时由 SIGCONT 处理函数 _resume_child 接上（先 bg 后 fg 也会再收到一次）。
    """
    while True:
        _, status = os.waitpid(pid, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            return status
        if tty is None:
            continue          # 不在终端前台：谁停的谁负责恢复
        owner = _tty_owner(tty)
        if owner == os.getpgrp():
            # 终端在 buildq 手里：后台运行中被 fg 切回前台（bash 对没停的作业 fg 时只交终端、不发 SIGCONT），
            # 子进程读终端时被 SIGTTIN 停住。把终端转给它，让它接着跑
            _resume_child(tty, pid)
            continue
        if owner == pid:
            _set_foreground(tty, os.getpgrp())
        os.killpg(os.getpgrp(), signal.SIGSTOP)


# ---------------------------------------------------------------- 命令


def cmd_run(argv):
    weight = None
    kind = None
    argv = list(argv)
    while argv and argv[0] != "--":
        a = argv.pop(0)
        if a == "--weight" and argv:
            v = argv.pop(0)
            if not v.isdigit() or int(v) < 1:
                log("--weight 必须是正整数，收到 %s" % v)
                return 2
            weight = int(v)
        elif a == "--kind" and argv:
            kind = argv.pop(0)
        else:
            log("不认识的参数 %s" % a)
            return 2
    if len(argv) < 2:
        log("用法：buildq run [--weight N] -- <命令…>")
        return 2
    cmd = argv[1:]
    cwd = os.getcwd()
    job = classify_run(cmd, cwd)
    if weight is not None:
        job = Job(kind or "manual", weight, 0, "手动指定权重")
    argv_exec, env = exec_argv(cmd)
    if not argv_exec:
        log("没有要执行的命令")
        return 2
    if job is None:
        # 不算重任务（如 xcodebuild -list、已开机的模拟器）：直接执行，不排队
        try:
            os.execvpe(argv_exec[0], argv_exec, env)
        except FileNotFoundError:
            log("找不到命令 %s" % argv_exec[0])
            return 127
    now = time.time()
    with locked_db() as db:
        tid = new_ticket(db, job, "cli", now, owner_pid=os.getpid(), cwd=cwd,
                         cmd=" ".join(shlex.quote(w) for w in cmd))
    log("任务 %d：%s，权重 %d" % (tid, job.detail, job.weight))

    state = {"child": None, "signaled": False, "exited": False}

    def forward(sig, _frame):
        pid = state["child"]
        if pid is not None and not state["exited"]:
            # 发给整个进程组：脚本先退出、它起的编译还在跑时，名额不能提前还
            state["signaled"] = True
            try:
                os.killpg(pid, sig)
            except OSError:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        else:
            sys.exit(128 + sig)

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, forward)

    if not wait_admitted(tid, "running", owner_pid=os.getpid()):
        return 1
    tty = _controlling_tty()
    pid, gate_w = _start_child(argv_exec, env, tty)
    state["child"] = pid
    sampler = Sampler()
    if tty is not None:
        signal.signal(signal.SIGCONT, lambda *_: _resume_child(tty, pid))
        if _tty_owner(tty) == os.getpgrp():
            _set_foreground(tty, pid)
    if GATE_DELAY:
        time.sleep(GATE_DELAY)
    with locked_db() as db:
        db.execute("UPDATE tickets SET child_pid=? WHERE id=?", (pid, tid))
    _open_gate(gate_w)
    sampler.start()
    status = _wait_child(pid, tty)
    state["exited"] = True
    code = os.waitstatus_to_exitcode(status)
    if tty is not None:
        signal.signal(signal.SIGCONT, signal.SIG_DFL)
        # 终端还在子进程组手里才收回：被 bg 放到后台时终端已归 shell，不能抢
        if _tty_owner(tty) == pid:
            _set_foreground(tty, os.getpgrp())
    if state["signaled"]:
        _wait_group_gone(pid, CANCEL_GRACE)
    if code < 0:
        code = 128 - code      # 被信号终止：按 shell 的习惯报 128+信号
    sampler.stop.set()
    lingering = group_alive(pid)
    if lingering:
        log("任务 %d：命令已退出，但它起的进程还在跑，名额继续占着，等它们结束（最多 %d 分钟）"
            % (tid, GROUP_LINGER_MAX // 60))
    now = time.time()
    cpu = sampler.cpu
    with locked_db() as db:
        db.execute("UPDATE tickets SET finished=?, exit_code=?, cpu_avg=?, cpu_peak=?, load_peak=?, samples=?,"
                   " note=? WHERE id=?",
                   (now, code, sum(cpu) / len(cpu) if cpu else None, max(cpu) if cpu else None,
                    max(sampler.load) if sampler.load else None, len(cpu),
                    "命令退出时进程组里还有进程" if lingering else None, tid))
        row = db.execute("SELECT hold_until FROM tickets WHERE id=?", (tid,)).fetchone()
        if (not row["hold_until"] or row["hold_until"] <= now) and not lingering:
            db.execute("UPDATE tickets SET state='done' WHERE id=?", (tid,))
        # 开机类：命令很快返回，名额按时间占到 hold_until；组里还有进程的占到它们结束。都由 cleanup 收回
    return code


def cmd_wait(argv):
    if len(argv) != 1 or not argv[0].isdigit():
        log("用法：buildq wait <任务编号>")
        return 2
    tid = int(argv[0])
    with locked_db() as db:
        cleanup(db, time.time())     # 过期的预留、没人等的排队先作废，不能再报「已轮到」
        row = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if row is None:
        log("没有任务 %d" % tid)
        return 1
    if row["source"] != "mcp":
        log("任务 %d 不是 MCP 任务，命令行任务用 buildq run 排队" % tid)
        return 2
    if row["state"] == "reserved":
        log("任务 %d 已轮到，请在 %d 分钟内重新发起原来的调用" % (tid, RESERVE_TTL // 60))
        return 0
    ok = wait_admitted(tid, "reserved")
    if ok:
        log("任务 %d 已轮到，请在 %d 分钟内重新发起原来的调用" % (tid, RESERVE_TTL // 60))
    return 0 if ok else 1


def fmt_age(t, now):
    if not t:
        return "-"
    s = int(now - t)
    return "%d分%02d秒" % (s // 60, s % 60)


def show_cmd(t):
    """status 里显示的命令。MCP 任务的 cmd 是「参数摘要 + 空格 + 参数开头」，只显示工具名和参数开头。"""
    if t["source"] == "mcp":
        preview = (t["cmd"] or "").split(" ", 1)[1:] or [""]
        return ("%s %s" % (t["tool_name"] or "", preview[0])).strip()
    return t["cmd"] or ""


def cmd_status(_argv):
    now = time.time()
    with locked_db() as db:
        cleanup(db, now)
        active = db.execute("SELECT * FROM tickets WHERE state IN ('reserved','running') ORDER BY id").fetchall()
        queued = queue_order(db)
        used = active_weight(db)
    cpu = CPU_FN()
    load_part = ("  1 分钟负载 %.1f（上限 %g）" % (LOAD_FN(), LOAD_MAX)) if LOAD_MAX is not None else ""
    print("权重 %d/%d  CPU 占用 %s（有任务在跑时上限 %g%%）%s  内存压力 %d（1 为正常）"
          % (used, CAP, "取不到" if cpu is None else "%.0f%%" % cpu, CPU_MAX, load_part, PRESSURE_FN()))
    src = config_path() if os.path.exists(config_path()) else "无配置文件，按 %d 核的默认值" % (os.cpu_count() or 4)
    print("配置：%s" % src)
    if CONFIG_ERROR:
        print("⚠ 配置文件读取失败，已改用默认值：%s" % CONFIG_ERROR)
    print("运行中：" if active else "运行中：无")
    for t in active:
        extra = "（已轮到，等重新调用）" if t["state"] == "reserved" else ""
        if t["finished"] and t["hold_until"] and t["hold_until"] > now:
            extra = "（开机负载按时间占用到 %s）" % time.strftime("%H:%M:%S", time.localtime(t["hold_until"]))
        elif t["finished"]:
            extra = "（命令已退出，它起的进程还在跑）"
        print("  #%d 权重%d %s 已 %s %s\n      %s  [%s]" % (
            t["id"], t["weight"], t["detail"], fmt_age(t["started"], now), extra,
            show_cmd(t), t["cwd"] or t["session"] or ""))
    print("排队：" if queued else "排队：无")
    for i, t in enumerate(queued):
        print("  %d. #%d 权重%d %s 已等 %s\n      %s  [%s]" % (
            i + 1, t["id"], t["weight"], t["detail"], fmt_age(t["created"], now),
            show_cmd(t), t["cwd"] or t["session"] or ""))
    try:
        hint = _upgrade_module().update_hint()
    except Exception:       # 查新版本出任何问题都不影响 status
        hint = None
    if hint:
        print(hint)
    return 0


def cmd_priority(argv):
    if len(argv) != 1 or not argv[0].isdigit():
        log("用法：buildq priority <任务编号>")
        return 2
    tid = int(argv[0])
    with locked_db() as db:
        row = db.execute("SELECT state FROM tickets WHERE id=?", (tid,)).fetchone()
        if row is None or row["state"] != "queued":
            log("任务 %d 不在排队中" % tid)
            return 1
        top = db.execute("SELECT COALESCE(MAX(priority),0) FROM tickets WHERE state='queued'").fetchone()[0]
        db.execute("UPDATE tickets SET priority=? WHERE id=?", (top + 1, tid))
    log("任务 %d 已挪到下一位" % tid)
    return 0


def cmd_history(argv):
    as_json = "--json" in argv
    nums = [a for a in argv if a.isdigit()]
    n = int(nums[0]) if nums else 20
    with locked_db() as db:
        rows = db.execute("SELECT * FROM tickets WHERE state IN ('done','dropped') ORDER BY id DESC LIMIT ?",
                          (n,)).fetchall()
    if as_json:
        # 导出给维护者调权重用：只带任务类型、时间和资源数据，不带命令原文、目录和会话编号
        keep = ("id", "state", "kind", "weight", "source", "created", "started", "finished", "exit_code",
                "cpu_avg", "cpu_peak", "load_peak", "samples", "note")
        out = {"cores": os.cpu_count(), "cap": CAP, "cpu_max": CPU_MAX, "load_max": LOAD_MAX,
               "tickets": [{k: t[k] for k in keep} for t in reversed(rows)]}
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    for t in reversed(rows):
        dur = (t["finished"] - t["started"]) if t["finished"] and t["started"] else 0
        waited = (t["started"] - t["created"]) if t["started"] else 0
        cpu = ("全机CPU 均%.1f核 峰%.1f核" % (t["cpu_avg"], t["cpu_peak"])) if t["cpu_avg"] is not None else "无CPU采样"
        print("#%d %s %s 权重%d %s 排队%d秒 运行%d秒 退出码%s %s %s" % (
            t["id"], time.strftime("%m-%d %H:%M", time.localtime(t["created"])), t["state"], t["weight"],
            t["detail"], waited, dur, t["exit_code"], cpu, t["note"] or ""))
    return 0


def cmd_classify(argv):
    if argv and argv[0] == "--":
        argv = argv[1:]
    job = classify_run(argv, os.getcwd())
    print("不是重任务" if job is None else "%s 权重%d 占用时长%d秒 %s" % (job.kind, job.weight, job.hold, job.detail))
    return 0


USAGE = """buildq：全机 iOS / 安卓重任务队列（插件名 build-queue）
  buildq run -- <命令…>              排队后执行（放后台跑；不是重任务就直接执行）
  buildq run --weight N -- <命令…>   手动指定权重
  buildq wait <编号>                 等 MCP 任务轮到（放后台跑），轮到后重新发起原来的调用
  buildq status                      当前运行、排队和生效的配置
  buildq priority <编号>             把排队任务挪到下一位
  buildq history [条数] [--json]     已结束任务，含运行期间全机 CPU 占用；--json 导出（不含命令原文和目录）
  buildq classify -- <命令…>         看一条命令算不算重任务、权重多少
  buildq version                     当前版本和安装位置
  buildq upgrade [--check | --version X.Y.Z | --rollback]   升级 / 退回
配置文件：~/.config/buildq/config.json（可改 cap、cpu_max、load_max、weights、extra_scripts，见 README）
"""


def _upgrade_module():
    # 安装 / 升级只在这两个命令里用到，钩子每次调用不必加载
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import upgrade
    return upgrade


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    cmds = {"run": cmd_run, "wait": cmd_wait, "status": cmd_status, "priority": cmd_priority,
            "history": cmd_history, "classify": cmd_classify,
            "version": lambda a: _upgrade_module().cmd_version(a),
            "upgrade": lambda a: _upgrade_module().cmd_upgrade(a)}
    fn = cmds.get(argv[0])
    if fn is None:
        print(USAGE, file=sys.stderr)
        return 2
    return fn(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

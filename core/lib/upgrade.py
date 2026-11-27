# -*- coding: utf-8 -*-
"""buildq 的安装与升级。

安装目录（默认 ~/.local/share/buildq，可用 BUILDQ_ROOT 覆盖）：
  repo/                         仓库的 git clone，只用来取版本 tag，不要手改
  versions/<版本>/              各版本的 core 目录（bin、lib、VERSION）
  current -> versions/<版本>    插件钩子和 buildq 命令都经这个链接找代码
  previous -> versions/<版本>   上一个版本，upgrade --rollback 用
  upgrade.lock                  安装 / 升级互斥
  update-check.json             最近一次检查新版本的结果，status 用

为什么逻辑不放在插件里：Codex 按插件目录的内容记钩子信任，插件里任何文件变了都要重新信任；
插件只转发到 current，升级时插件不变，信任一直有效。

只认 vX.Y.Z 形式的 tag，且 tag 里 core/VERSION 必须和 tag 一致、能执行 `buildq version --short`，
否则不安装、不切换。切换用 os.replace 原子替换 current 链接；正在执行的钩子已经加载完代码，不受影响。
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

REPO_URL = "https://github.com/buildq-dev/build-queue.git"
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
CHECK_INTERVAL = 24 * 3600    # status 最多每天联网查一次新版本
CHECK_TIMEOUT = 5             # status 里查新版本的联网超时，查不到就不提示
GIT_TIMEOUT = 300


class UpgradeError(Exception):
    pass


def root():
    return os.environ.get("BUILDQ_ROOT") or os.path.expanduser("~/.local/share/buildq")


def repo_url():
    return os.environ.get("BUILDQ_REPO") or REPO_URL


def bin_dir():
    return os.environ.get("BUILDQ_BIN_DIR") or os.path.expanduser("~/.local/bin")


def own_core():
    """正在运行的这份代码所在的 core 目录。用 abspath：经 current 调用时保留 current 这一层。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def code_version(core_dir):
    try:
        with open(os.path.join(core_dir, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def parse_version(s):
    m = TAG_RE.match("v" + s.lstrip("v")) if s else None
    return tuple(int(x) for x in m.groups()) if m else None


def fmt_version(t):
    return "%d.%d.%d" % t


def _link_version(name):
    link = os.path.join(root(), name)
    if not os.path.islink(link):
        return None
    return os.path.basename(os.readlink(link).rstrip("/"))


def installed_version():
    return _link_version("current")


def previous_version():
    return _link_version("previous")


def git(*args, timeout=GIT_TIMEOUT):
    sub = list(args[2:] if args[:1] == ("-C",) else args)[:1] or ["git"]
    # 仓库连不上时直接报错，不要弹出用户名输入
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(["git"] + list(args), capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise UpgradeError("找不到 git：先装 Xcode 命令行工具（xcode-select --install）")
    except subprocess.TimeoutExpired:
        raise UpgradeError("git %s 超时，检查网络后重试" % sub[0])
    if p.returncode != 0:
        raise UpgradeError("git %s 失败：%s" % (sub[0], (p.stderr or p.stdout).strip()))
    return p.stdout


def ensure_repo():
    r = os.path.join(root(), "repo")
    if not os.path.isdir(os.path.join(r, ".git")):
        if os.path.lexists(r):
            shutil.rmtree(r)
        os.makedirs(root(), exist_ok=True)
        git("clone", "--quiet", "--no-checkout", repo_url(), r)
    elif os.environ.get("BUILDQ_REPO"):
        # 只有显式指定时才改地址；平时沿用安装时的地址，从 fork 装的不会被切回原仓库
        git("-C", r, "remote", "set-url", "origin", repo_url())
    git("-C", r, "fetch", "--quiet", "--force", "--prune", "--prune-tags", "--tags", "origin")
    return r


def repo_versions(r):
    """仓库里能装的版本：vX.Y.Z 形式、且带 core/VERSION 的 tag（1.x 的 tag 没有 core 目录，跳过）。"""
    out = git("-C", r, "tag", "--list", "v*")
    found = []
    for v in (parse_version(t.strip()) for t in out.splitlines()):
        if v and subprocess.run(["git", "-C", r, "cat-file", "-e", "v%s:core/VERSION" % fmt_version(v)],
                                capture_output=True).returncode == 0:
            found.append(v)
    return sorted(found)


def _extract(r, version, dest_parent):
    """把 tag v<version> 的 core 目录解到 dest_parent/core，返回该路径。"""
    archive = subprocess.Popen(["git", "-C", r, "archive", "v" + version, "core"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tar = subprocess.run(["tar", "-x", "-C", dest_parent], stdin=archive.stdout, capture_output=True)
    archive.stdout.close()
    err = archive.stderr.read().decode("utf-8", "replace").strip()
    archive.wait()
    if archive.returncode != 0 or tar.returncode != 0:
        raise UpgradeError("解出 v%s 失败：%s" % (version, err or tar.stderr.decode("utf-8", "replace").strip()))
    return os.path.join(dest_parent, "core")


def install(r, version):
    """把 v<version> 装进 versions/<version>，先自检再落位。已装好的直接复用。"""
    vroot = os.path.join(root(), "versions")
    os.makedirs(vroot, exist_ok=True)
    dest = os.path.join(vroot, version)
    if os.path.isdir(dest) and code_version(dest) == version:
        return dest
    tmp = tempfile.mkdtemp(prefix=".tmp-", dir=vroot)
    try:
        core = _extract(r, version, tmp)
        got = code_version(core)
        if got != version:
            raise UpgradeError("v%s 里的 core/VERSION 是 %s，和版本号不一致，没有安装" % (version, got))
        try:
            p = subprocess.run(["/usr/bin/python3", os.path.join(core, "bin", "buildq"), "version", "--short"],
                               capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise UpgradeError("v%s 自检超时，没有安装" % version)
        if p.returncode != 0 or p.stdout.strip() != version:
            raise UpgradeError("v%s 自检失败，没有安装：%s" % (version, (p.stderr or p.stdout).strip()))
        # 钩子代码也要能加载，否则装上后每次钩子都出错、队列静默失效
        lib = os.path.join(core, "lib")
        p = subprocess.run(["/usr/bin/python3", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import hook", lib],
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise UpgradeError("v%s 的钩子代码加载失败，没有安装：%s" % (version, p.stderr.strip()[-500:]))
        if os.path.lexists(dest):
            shutil.rmtree(dest)
        os.rename(core, dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dest


def _set_link(name, target):
    link = os.path.join(root(), name)
    tmp = "%s.tmp-%d" % (link, os.getpid())
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(target, tmp)
    os.replace(tmp, link)


def switch(version):
    cur = installed_version()
    _set_link("current", os.path.join("versions", version))
    if cur and cur != version:
        _set_link("previous", os.path.join("versions", cur))
    prune()


def prune():
    """只留 current 和 previous 指向的版本。调用方持有 upgrade.lock，此时的 .tmp- 目录都是中断留下的。"""
    keep = {installed_version(), previous_version()}
    vroot = os.path.join(root(), "versions")
    for name in os.listdir(vroot):
        if name not in keep:
            shutil.rmtree(os.path.join(vroot, name), ignore_errors=True)


def link_bin():
    """让 ~/.local/bin/buildq 指向 current。返回给用户的提示，没有就返回 None。"""
    d = bin_dir()
    target = os.path.join(root(), "current", "bin", "buildq")
    link = os.path.join(d, "buildq")
    if os.path.lexists(link) and not os.path.islink(link):
        return "%s 已存在且不是符号链接，没有覆盖；buildq 命令请用 %s" % (link, target)
    if not (os.path.islink(link) and os.readlink(link) == target):
        os.makedirs(d, exist_ok=True)
        tmp = "%s.tmp-%d" % (link, os.getpid())
        if os.path.lexists(tmp):
            os.remove(tmp)
        os.symlink(target, tmp)
        os.replace(tmp, link)
    path = [os.path.realpath(p) for p in os.environ.get("PATH", "").split(":") if p]
    if os.path.realpath(d) not in path and not os.environ.get("BUILDQ_NO_PATH_HINT"):
        return "%s 不在 PATH 里：要直接敲 buildq，把它加进 PATH；否则用完整路径 %s" % (d, link)
    return None


@contextmanager
def upgrade_lock():
    os.makedirs(root(), exist_ok=True)
    with open(os.path.join(root(), "upgrade.lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UpgradeError("另一个安装或升级正在进行，等它结束再试")
        yield


def _write_check(latest):
    try:
        path = os.path.join(root(), "update-check.json")
        tmp = path + ".tmp-%d" % os.getpid()
        with open(tmp, "w") as f:
            json.dump({"checked": time.time(), "latest": latest}, f)
        os.replace(tmp, path)
    except OSError:
        pass


def update_hint(now=None):
    """status 用：装好的版本落后于仓库最新版时返回一句提示。联网最多每天一次、5 秒超时，失败不提示。"""
    cur = parse_version(installed_version())
    if not cur:
        return None
    now = time.time() if now is None else now
    latest = None
    try:
        with open(os.path.join(root(), "update-check.json")) as f:
            data = json.load(f)
        if now - float(data.get("checked", 0)) < CHECK_INTERVAL:
            latest = parse_version(data.get("latest"))
        else:
            data = None
    except (OSError, ValueError, TypeError):
        data = None
    if data is None:
        r = os.path.join(root(), "repo")
        try:
            out = git("-C", r, "ls-remote", "--tags", "--refs", "origin", timeout=CHECK_TIMEOUT)
            tags = [parse_version(line.split("refs/tags/")[-1]) for line in out.splitlines()]
            tags = [t for t in tags if t]
            latest = max(tags) if tags else None
        except UpgradeError:
            latest = None
        _write_check(fmt_version(latest) if latest else None)
    if latest and latest > cur:
        return "有新版本 %s（当前 %s），运行 buildq upgrade 升级" % (fmt_version(latest), fmt_version(cur))
    return None


UPGRADE_USAGE = """用法：buildq upgrade [--check | --version X.Y.Z | --rollback]
  不带参数        升到仓库里最新的版本
  --check         只查最新版本，不安装
  --version X     装指定版本（可以降级）
  --rollback      切回上一个版本"""


def cmd_upgrade(argv):
    check = rollback = False
    want = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--check":
            check = True
        elif a == "--rollback":
            rollback = True
        elif a == "--version" and i + 1 < len(argv):
            i += 1
            want = parse_version(argv[i])
            if not want:
                print("版本号要写成 X.Y.Z：%s" % argv[i], file=sys.stderr)
                return 2
        elif a in ("-h", "--help"):
            print(UPGRADE_USAGE)
            return 0
        else:
            print(UPGRADE_USAGE, file=sys.stderr)
            return 2
        i += 1
    if sum((check, rollback, want is not None)) > 1:
        print(UPGRADE_USAGE, file=sys.stderr)
        return 2
    try:
        with upgrade_lock():
            return _upgrade(check, rollback, want)
    except UpgradeError as e:
        print("buildq upgrade：%s" % e, file=sys.stderr)
        return 1
    except OSError as e:
        # 常见于在 agent 的沙盒里运行：安装目录不让写
        print("buildq upgrade：写不进安装目录 %s（%s）。在 agent 沙盒里运行时会这样，"
              "请在自己的终端里运行 ~/.local/bin/buildq upgrade" % (root(), e), file=sys.stderr)
        return 1


def _upgrade(check, rollback, want):
    cur = installed_version()
    if rollback:
        prev = previous_version()
        if not prev or not os.path.isdir(os.path.join(root(), "versions", prev)):
            raise UpgradeError("没有可以退回的上一个版本")
        switch(prev)
        print("已退回 %s（原来是 %s）" % (prev, cur))
        return 0
    r = ensure_repo()
    versions = repo_versions(r)
    if not versions:
        raise UpgradeError("仓库里没有 vX.Y.Z 形式的版本")
    latest = versions[-1]
    _write_check(fmt_version(latest))
    if check:
        print("当前 %s，最新 %s" % (cur or "未安装", fmt_version(latest)))
        return 0
    if want is not None:
        if want not in versions:
            raise UpgradeError("仓库里没有可安装的 v%s（2.0.0 以前的版本不能用 buildq upgrade 安装）" % fmt_version(want))
        target = want
    else:
        target = latest
        if parse_version(cur) and parse_version(cur) > latest:
            print("当前 %s 比仓库最新的 %s 还新，不动" % (cur, fmt_version(latest)))
            return 0
    target = fmt_version(target)
    if target != cur:
        install(r, target)
        switch(target)
        if cur:
            print("已从 %s 升到 %s；有问题可以 buildq upgrade --rollback 退回" % (cur, target))
        else:
            print("已安装 buildq %s" % target)
    else:
        print("已经是 %s" % target)
    hint = link_bin()
    if hint:
        print(hint)
    return 0


def cmd_version(argv):
    core = own_core()
    v = code_version(core)
    if argv == ["--short"]:
        print(v)
        return 0
    print("buildq %s" % v)
    print("代码位置：%s" % core)
    print("安装目录：%s（当前版本 %s）" % (root(), installed_version() or "未安装"))
    return 0


if __name__ == "__main__":
    # install.sh 从仓库 clone 里直接调这个文件：python3 core/lib/upgrade.py upgrade
    cmds = {"upgrade": cmd_upgrade, "version": cmd_version}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        print(UPGRADE_USAGE, file=sys.stderr)
        sys.exit(2)
    sys.exit(cmds[sys.argv[1]](sys.argv[2:]))

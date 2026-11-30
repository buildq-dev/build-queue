# -*- coding: utf-8 -*-
"""安装 / 升级 / 插件转发脚本的测试。用临时 git 仓库代替 GitHub，打 tag 模拟发版。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
CORE = os.path.join(REPO_ROOT, "core")
sys.path.insert(0, os.path.join(CORE, "lib"))
import upgrade  # noqa: E402

PY = "/usr/bin/python3"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
       "-c", "tag.gpgsign=false"]
HEAVY = json.dumps({"tool_name": "Bash", "tool_input": {"command": "xcodebuild -scheme A build"},
                    "session_id": "s", "cwd": "/tmp"})


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "src")
        shutil.copytree(CORE, os.path.join(self.src, "core"),
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.git("init", "-q")
        self.release("2.0.0")
        self.release("2.0.1")
        self.root = os.path.join(self.tmp, "share", "buildq")
        self.bin = os.path.join(self.tmp, "bin")
        self.env = dict(os.environ, BUILDQ_ROOT=self.root, BUILDQ_REPO=self.src, BUILDQ_BIN_DIR=self.bin,
                        BUILDQ_HOME=os.path.join(self.tmp, "state"),
                        BUILDQ_CONFIG=os.path.join(self.tmp, "none.json"))
        self.old_env = dict(os.environ)
        os.environ.update(BUILDQ_ROOT=self.root, BUILDQ_REPO=self.src)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args):
        subprocess.run(GIT + ["-C", self.src] + list(args), check=True, capture_output=True)

    def release(self, version, file_version=None):
        with open(os.path.join(self.src, "core", "VERSION"), "w") as f:
            f.write((file_version or version) + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", version)
        self.git("tag", "v" + version)

    def run_upgrade(self, *args, env=None):
        return subprocess.run([PY, os.path.join(CORE, "lib", "upgrade.py"), "upgrade"] + list(args),
                              capture_output=True, text=True, env=env or self.env, timeout=120)

    def current(self):
        return upgrade.installed_version()

    def versions(self):
        return sorted(os.listdir(os.path.join(self.root, "versions")))

    def test_install_latest_links_command(self):
        p = self.run_upgrade()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.current(), "2.0.1")
        link = os.path.join(self.bin, "buildq")
        self.assertEqual(os.readlink(link), os.path.join(self.root, "current", "bin", "buildq"))
        out = subprocess.run([link, "version", "--short"], capture_output=True, text=True, env=self.env)
        self.assertEqual(out.stdout.strip(), "2.0.1")
        self.assertIn("不在 PATH 里", p.stdout)
        again = self.run_upgrade()
        self.assertEqual(again.returncode, 0)
        self.assertIn("已经是 2.0.1", again.stdout)

    def test_explicit_version_upgrade_and_rollback(self):
        self.assertEqual(self.run_upgrade("--version", "2.0.0").returncode, 0)
        self.assertEqual(self.current(), "2.0.0")
        self.assertEqual(self.run_upgrade().returncode, 0)
        self.assertEqual((self.current(), upgrade.previous_version()), ("2.0.1", "2.0.0"))
        p = self.run_upgrade("--rollback")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.current(), upgrade.previous_version()), ("2.0.0", "2.0.1"))
        self.assertEqual(self.versions(), ["2.0.0", "2.0.1"])

    def test_old_versions_pruned(self):
        self.run_upgrade("--version", "2.0.0")
        self.run_upgrade("--version", "2.0.1")
        self.release("2.0.2")
        self.assertEqual(self.run_upgrade().returncode, 0)
        self.assertEqual(self.versions(), ["2.0.1", "2.0.2"])

    def test_bad_release_keeps_current(self):
        self.run_upgrade()
        self.release("2.0.2", file_version="2.0.1")     # tag 和 core/VERSION 不一致
        p = self.run_upgrade()
        self.assertEqual(p.returncode, 1)
        self.assertIn("不一致", p.stderr)
        self.assertEqual(self.current(), "2.0.1")
        self.assertEqual(self.versions(), ["2.0.1"])

    def test_broken_release_keeps_current(self):
        self.run_upgrade()
        with open(os.path.join(self.src, "core", "lib", "buildq.py"), "a") as f:
            f.write("\nthis is not python\n")
        self.release("2.0.2")
        p = self.run_upgrade()
        self.assertEqual(p.returncode, 1)
        self.assertIn("自检失败", p.stderr)
        self.assertEqual(self.current(), "2.0.1")
        self.assertEqual(self.versions(), ["2.0.1"])

    def test_unreachable_repo_keeps_current(self):
        self.run_upgrade("--version", "2.0.0")
        p = self.run_upgrade(env=dict(self.env, BUILDQ_REPO=os.path.join(self.tmp, "missing")))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.current(), "2.0.0")

    def test_upgrade_keeps_install_time_repo(self):
        self.run_upgrade("--version", "2.0.0")
        env = dict(self.env)
        del env["BUILDQ_REPO"]
        p = self.run_upgrade(env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.current(), "2.0.1", "没指定仓库时沿用安装时的地址，不切回默认地址")

    def test_tags_without_core_are_skipped(self):
        self.git("rm", "-rq", "core")
        self.git("commit", "-qm", "no core")
        self.git("tag", "v3.0.0")
        p = self.run_upgrade()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.current(), "2.0.1", "没有 core 的 tag 不算可安装版本")
        p = self.run_upgrade("--version", "3.0.0")
        self.assertEqual(p.returncode, 1)
        self.assertIn("没有可安装的 v3.0.0", p.stderr)

    def test_broken_hook_release_keeps_current(self):
        self.run_upgrade()
        with open(os.path.join(self.src, "core", "lib", "hook.py"), "a") as f:
            f.write("\nthis is not python\n")
        self.release("2.0.2")
        p = self.run_upgrade()
        self.assertEqual(p.returncode, 1)
        self.assertIn("钩子代码加载失败", p.stderr)
        self.assertEqual(self.current(), "2.0.1")

    def test_install_script(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        script = os.path.join(REPO_ROOT, "install.sh")
        shutil.copy(script, os.path.join(self.src, "install.sh"))
        env = {k: v for k, v in self.env.items() if k not in ("BUILDQ_ROOT", "BUILDQ_BIN_DIR")}
        env.update(HOME=home, BUILDQ_SKIP_PLUGINS="1", PATH="/usr/bin:/bin:/usr/sbin:/sbin")
        p = subprocess.run(["/bin/bash", script], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("已安装 buildq 2.0.1", p.stdout)
        self.assertEqual(p.stdout.count("不在 PATH 里"), 1, "PATH 提示只在最后出现一次")
        self.assertTrue(p.stdout.rstrip().endswith("~/.local/bin/buildq"), "PATH 提示放在最后")
        link = os.path.join(home, ".local", "bin", "buildq")
        out = subprocess.run([link, "version", "--short"], capture_output=True, text=True, env=env)
        self.assertEqual(out.stdout.strip(), "2.0.1")
        again = subprocess.run(["/bin/bash", script], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("已经是 2.0.1", again.stdout)
        bad = subprocess.run(["/bin/bash", script], capture_output=True, text=True,
                             env=dict(env, BUILDQ_ROOT="/tmp/x"), timeout=60)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("不支持 BUILDQ_ROOT", bad.stderr)
        down = subprocess.run(["/bin/bash", script], capture_output=True, text=True,
                              env=dict(env, BUILDQ_REPO=os.path.join(self.tmp, "missing")), timeout=60)
        self.assertEqual(down.returncode, 1)
        self.assertIn("连不上仓库", down.stderr)

    def _fake_hosts(self, home):
        fake = os.path.join(self.tmp, "fakebin")
        os.makedirs(fake, exist_ok=True)
        claude = """#!/bin/sh
echo "claude $*" >> "$FAKE_LOG"
case "$*" in
  "plugin marketplace list --json")
    [ -n "$FAKE_CLAUDE_MP_FAIL" ] && { echo "list boom" >&2; exit 3; }
    printf '%s' "${FAKE_CLAUDE_MP_JSON:-[]}"; exit 0;;
  "plugin install"*) [ "${FAKE_CLAUDE_INSTALL:-ok}" = ok ] && exit 0; echo "install boom"; exit 1;;
  "plugin update"*) [ "${FAKE_CLAUDE_UPDATE:-ok}" = ok ] && exit 0; echo "network down"; exit 1;;
esac
exit 0
"""
        codex = """#!/bin/sh
echo "codex $*" >> "$FAKE_LOG"
case "$*" in
  "plugin marketplace add"*)
    if [ -n "$FAKE_CODEX_DIFF" ] && [ ! -f "$FAKE_LOG.removed" ]; then
      echo "marketplace already added from a different source"; exit 1
    fi;;
  "plugin marketplace remove"*) touch "$FAKE_LOG.removed";;
  "plugin add"*) [ -n "$FAKE_CODEX_ADD_FAIL" ] && { echo "add boom"; exit 1; };;
esac
exit 0
"""
        for name, body in (("claude", claude), ("codex", codex)):
            path = os.path.join(fake, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        env = {k: v for k, v in self.env.items() if k not in ("BUILDQ_ROOT", "BUILDQ_BIN_DIR")}
        env.update(HOME=home, PATH=fake + ":/usr/bin:/bin:/usr/sbin:/sbin",
                   FAKE_LOG=os.path.join(self.tmp, "calls.log"))
        return env

    def run_install(self, env):
        return subprocess.run(["/bin/bash", os.path.join(REPO_ROOT, "install.sh")],
                              capture_output=True, text=True, env=env, timeout=120)

    def test_install_script_plugin_branches(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        env = self._fake_hosts(home)
        p = self.run_install(env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Claude Code：插件 build-queue@build-queue 已是最新", p.stdout)
        self.assertIn("Codex：插件 build-queue@build-queue 已是最新", p.stdout)
        self.assertIn("全部信任", p.stdout)
        with open(env["FAKE_LOG"]) as f:
            calls = f.read()
        self.assertIn("claude plugin update build-queue@build-queue", calls)
        self.assertIn("codex plugin marketplace upgrade build-queue", calls)

        p = self.run_install(dict(env, FAKE_CLAUDE_UPDATE="fail"))
        self.assertIn("插件已安装，但这次更新没成功", p.stdout)
        self.assertIn("network down", p.stdout)
        self.assertNotIn("/plugin uninstall", p.stdout, "只是更新失败时不要让用户卸载")

        p = self.run_install(dict(env, FAKE_CLAUDE_INSTALL="fail"))
        self.assertIn("Claude Code：插件没装上", p.stdout)
        self.assertIn("install boom", p.stdout)

        os.remove(env["FAKE_LOG"])
        other = json.dumps([{"name": "build-queue", "source": "directory", "path": "/somewhere/else"}])
        p = self.run_install(dict(env, FAKE_CLAUDE_MP_JSON=other))
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(env["FAKE_LOG"]) as f:
            calls = f.read()
        self.assertIn("claude plugin uninstall build-queue@build-queue", calls)
        self.assertIn("claude plugin marketplace remove build-queue", calls)
        self.assertLess(calls.index("claude plugin marketplace remove"), calls.index("claude plugin marketplace add"))

        os.remove(env["FAKE_LOG"])
        same = json.dumps([{"name": "build-queue", "source": "github", "repo": "buildq-dev/build-queue"}])
        p = self.run_install(dict(env, FAKE_CLAUDE_MP_JSON=same))
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(env["FAKE_LOG"]) as f:
            calls = f.read()
        self.assertNotIn("claude plugin marketplace remove", calls, "来源相同时不要删市场")

        os.remove(env["FAKE_LOG"])
        for bad in ({"FAKE_CLAUDE_MP_FAIL": "1"}, {"FAKE_CLAUDE_MP_JSON": "not json"}):
            p = self.run_install(dict(env, **bad))
            self.assertEqual(p.returncode, 0, "读不到市场列表时不能中断安装：%s" % p.stderr)
            self.assertIn("Claude Code：插件 build-queue@build-queue 已是最新", p.stdout)
        with open(env["FAKE_LOG"]) as f:
            self.assertNotIn("claude plugin marketplace remove", f.read(), "判断不了来源时不删市场")

        os.remove(env["FAKE_LOG"])
        p = self.run_install(dict(env, FAKE_CODEX_DIFF="1"))
        with open(env["FAKE_LOG"]) as f:
            calls = f.read()
        self.assertIn("codex plugin remove build-queue@build-queue", calls)
        self.assertIn("codex plugin marketplace remove build-queue", calls)
        self.assertIn("Codex：插件 build-queue@build-queue 已是最新", p.stdout)

    def test_install_script_uses_codex_bundled_in_desktop_app(self):
        # 只装了 Codex 桌面版：PATH 里没有 codex，用 App 里自带的命令
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        env = self._fake_hosts(home)
        fake = os.path.join(self.tmp, "fakebin")
        bundled_dir = os.path.join(home, "Applications", "ChatGPT.app", "Contents", "Resources", "codex-cli", "bin")
        os.makedirs(bundled_dir)
        bundled = os.path.join(bundled_dir, "codex")
        os.rename(os.path.join(fake, "codex"), bundled)
        p = self.run_install(env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Codex：插件 build-queue@build-queue 已是最新", p.stdout)
        self.assertIn("/hooks", p.stdout)
        with open(env["FAKE_LOG"]) as f:
            self.assertIn("codex plugin add build-queue@build-queue", f.read())

        p = self.run_install(dict(env, FAKE_CODEX_ADD_FAIL="1"))
        self.assertIn("add boom", p.stdout)
        self.assertIn('"%s" plugin add build-queue@build-queue' % bundled, p.stdout,
                      "手动命令要写 App 里命令的完整路径")

        # PATH 里有 codex 时优先用它，手动命令直接写 codex
        os.rename(bundled, os.path.join(fake, "codex"))
        os.remove(env["FAKE_LOG"])
        p = self.run_install(dict(env, FAKE_CODEX_ADD_FAIL="1"))
        self.assertIn("\n  codex plugin add build-queue@build-queue", p.stdout)

    def test_unreachable_repo_on_first_install_names_step(self):
        p = self.run_upgrade(env=dict(self.env, BUILDQ_REPO=os.path.join(self.tmp, "missing")))
        self.assertEqual(p.returncode, 1)
        self.assertIn("git clone 失败", p.stderr)

    def test_unwritable_root_gives_hint_not_traceback(self):
        ro = os.path.join(self.tmp, "ro")
        os.makedirs(ro)
        os.chmod(ro, 0o555)
        try:
            p = self.run_upgrade(env=dict(self.env, BUILDQ_ROOT=os.path.join(ro, "buildq")))
        finally:
            os.chmod(ro, 0o755)
        self.assertEqual(p.returncode, 1)
        self.assertIn("写不进安装目录", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_check_does_not_install(self):
        p = self.run_upgrade("--check")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("当前 未安装，最新 2.0.1", p.stdout)
        self.assertIsNone(self.current())

    def test_unknown_version_and_bad_args(self):
        self.assertEqual(self.run_upgrade("--version", "9.9.9").returncode, 1)
        self.assertEqual(self.run_upgrade("--version", "abc").returncode, 2)
        self.assertEqual(self.run_upgrade("--check", "--rollback").returncode, 2)
        self.assertEqual(self.run_upgrade("--rollback").returncode, 1)

    def test_existing_regular_file_not_overwritten(self):
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "buildq"), "w") as f:
            f.write("mine")
        p = self.run_upgrade()
        self.assertEqual(p.returncode, 0)
        self.assertIn("不是符号链接，没有覆盖", p.stdout)
        with open(os.path.join(self.bin, "buildq")) as f:
            self.assertEqual(f.read(), "mine")

    def test_update_hint(self):
        self.run_upgrade("--version", "2.0.0")
        self.assertIn("有新版本 2.0.1", upgrade.update_hint() or "")
        cache = os.path.join(self.root, "update-check.json")
        with open(cache, "w") as f:
            json.dump({"checked": time.time(), "latest": "2.0.0"}, f)
        self.assertIsNone(upgrade.update_hint(), "缓存没过期时不联网，按缓存判断")
        with open(cache, "w") as f:
            json.dump({"checked": time.time() - 2 * 86400, "latest": "2.0.0"}, f)
        self.assertIn("有新版本 2.0.1", upgrade.update_hint() or "", "缓存过期后重新查")
        os.environ["BUILDQ_ROOT"] = os.path.join(self.tmp, "empty")
        self.assertIsNone(upgrade.update_hint(), "没安装时不提示")


class PluginShimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = dict(os.environ, BUILDQ_ROOT=os.path.join(self.tmp, "root"),
                        BUILDQ_HOME=os.path.join(self.tmp, "state"),
                        BUILDQ_CONFIG=os.path.join(self.tmp, "none.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def shim(self, stdin, *args):
        return subprocess.run(["/bin/sh", os.path.join(REPO_ROOT, "plugin", "hooks", "run.sh")] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=60)

    def install_fake(self):
        root = self.env["BUILDQ_ROOT"]
        os.makedirs(os.path.join(root, "versions"))
        shutil.copytree(CORE, os.path.join(root, "versions", "2.0.0"),
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        os.symlink(os.path.join("versions", "2.0.0"), os.path.join(root, "current"))

    def test_hook_allows_when_not_installed_and_notices_once(self):
        p = self.shim(HEAVY, "pre")
        self.assertEqual(p.returncode, 0)
        self.assertIn("本体没装", json.loads(p.stdout)["systemMessage"])
        self.assertNotIn("permissionDecision", p.stdout, "没装本体时只提示、不拦")
        again = self.shim(HEAVY, "pre")
        self.assertEqual((again.returncode, again.stdout), (0, ""), "一天内只提示一次")
        self.assertEqual(self.shim("{}", "stop").stdout, "", "只在调用前提示")

    def test_hook_forwards_to_current_and_points_at_current(self):
        self.install_fake()
        p = self.shim(HEAVY, "pre")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        want = os.path.join(self.env["BUILDQ_ROOT"], "current", "bin", "buildq")
        self.assertIn(want, out["permissionDecisionReason"], "提示里的路径要经过 current，升级后仍然有效")

    def test_plugin_command_without_install(self):
        p = subprocess.run([os.path.join(REPO_ROOT, "plugin", "bin", "buildq"), "status"],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 1)
        self.assertIn("还没安装", p.stderr)

    def test_plugin_command_forwards(self):
        self.install_fake()
        p = subprocess.run([os.path.join(REPO_ROOT, "plugin", "bin", "buildq"), "version", "--short"],
                           capture_output=True, text=True, env=self.env)
        with open(os.path.join(REPO_ROOT, "core", "VERSION")) as f:
            want = f.read().strip()
        self.assertEqual((p.returncode, p.stdout.strip()), (0, want), p.stderr)


if __name__ == "__main__":
    unittest.main()

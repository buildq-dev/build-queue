# -*- coding: utf-8 -*-
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "lib")
sys.path.insert(0, ROOT)
import buildq  # noqa: E402
import hook  # noqa: E402

PY = "/usr/bin/python3"
BOOTED = {"udid": "B-1", "name": "Booted Phone", "state": "Booted"}
OFF_USED = {"udid": "O-1", "name": "Used Phone", "state": "Shutdown"}
OFF_NEW = {"udid": "N-1", "name": "New Phone", "state": "Shutdown"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BUILDQ_HOME"] = os.path.join(self.tmp.name, "state")
        # 测试按 10 核机器的默认值写（权重上限 6），不受跑测试的机器核数影响
        self.cfg = os.path.join(self.tmp.name, "config.json")
        with open(self.cfg, "w") as f:
            json.dump({"cap": 6}, f)
        os.environ["BUILDQ_CONFIG"] = self.cfg
        buildq.load_config()
        self.load = 1.0
        self.cpu = 10.0
        buildq.LOAD_FN = lambda: self.load
        buildq.CPU_FN = lambda: self.cpu
        buildq.DERIVED_DATA = os.path.join(self.tmp.name, "dd")
        buildq.SIM_DEVICES = os.path.join(self.tmp.name, "sims")
        # 开过的模拟器才有 data/Containers/Data；新建未开过的（Xcode 27 实测）已有 data/Library/Preferences
        os.makedirs(os.path.join(buildq.SIM_DEVICES, "O-1", "data", "Containers", "Data"))
        os.makedirs(os.path.join(buildq.SIM_DEVICES, "O-1", "data", "Library", "Preferences"))
        os.makedirs(os.path.join(buildq.SIM_DEVICES, "N-1", "data", "Library", "Preferences"))

    def tearDown(self):
        self.tmp.cleanup()

    def mkdir(self, *parts):
        p = os.path.join(self.tmp.name, *parts)
        os.makedirs(p, exist_ok=True)
        return p


class ClassifyTests(Base):
    def test_xcodebuild_readonly_is_not_heavy(self):
        for args in (["-list"], ["-showBuildSettings", "-scheme", "A"], ["-version"], ["clean"]):
            self.assertIsNone(buildq.classify_argv(["xcodebuild"] + args, self.tmp.name), args)

    def test_xcodebuild_full_vs_incremental_by_derived_data_path(self):
        cwd = self.mkdir("proj")
        job = buildq.classify_argv(["xcodebuild", "-derivedDataPath", "dd1", "build"], cwd)
        self.assertEqual((job.kind, job.weight), ("xcode_build", 4))
        self.mkdir("proj", "dd1", "Build", "Intermediates.noindex")
        job = buildq.classify_argv(["xcodebuild", "-derivedDataPath", "dd1", "build"], cwd)
        self.assertEqual(job.weight, 2)

    def test_xcodebuild_incremental_by_default_derived_data(self):
        import plistlib
        cwd = self.mkdir("app")
        ws = self.mkdir("app", "App.xcworkspace")
        job = buildq.classify_argv(["xcodebuild", "-workspace", "App.xcworkspace", "-scheme", "A"], cwd)
        self.assertEqual(job.weight, 4)
        dd = self.mkdir("dd", "App-abc", "Build", "Intermediates.noindex")
        with open(os.path.join(os.path.dirname(os.path.dirname(dd)), "info.plist"), "wb") as f:
            plistlib.dump({"WorkspacePath": ws}, f)
        job = buildq.classify_argv(["xcodebuild", "-workspace", "App.xcworkspace", "-scheme", "A"], cwd)
        self.assertEqual(job.weight, 2)
        # 不写 -workspace 时用 cwd 里的 xcworkspace
        self.assertEqual(buildq.classify_argv(["xcodebuild", "build"], cwd).weight, 2)

    def test_xcodebuild_test_weight(self):
        cwd = self.mkdir("p2")
        self.assertEqual(buildq.classify_argv(["xcodebuild", "test", "-derivedDataPath", "d"], cwd).weight, 4)
        self.mkdir("p2", "d", "Build", "Intermediates.noindex")
        job = buildq.classify_argv(["xcodebuild", "test", "-derivedDataPath", "d"], cwd)
        self.assertEqual((job.kind, job.weight), ("xcode_test", 3))

    def test_xcrun_xcodebuild_and_env_prefix(self):
        cwd = self.mkdir("p3")
        self.assertIsNotNone(buildq.classify_argv(["xcrun", "xcodebuild", "build"], cwd))
        self.assertIsNotNone(buildq.classify_argv(["FOO=1", "command", "/usr/bin/xcodebuild", "build"], cwd))

    def test_gradle(self):
        cwd = self.mkdir("android")
        self.assertIsNone(buildq.classify_argv(["./gradlew", "--stop"], cwd))
        self.assertIsNone(buildq.classify_argv(["./gradlew", "tasks"], cwd))
        self.assertIsNone(buildq.classify_argv(["./gradlew", ":app:dependencies"], cwd))
        # 不写任务时跑工程配置的默认任务（可能是 assembleDebug），不知道是什么，按全量
        self.assertEqual(buildq.classify_argv(["./gradlew"], cwd).weight, 4)
        job = buildq.classify_argv(["./gradlew", ":app:assembleDebug"], cwd)
        self.assertEqual((job.kind, job.weight), ("gradle_build", 4))
        self.mkdir("android", "app", "build", "intermediates")
        self.assertEqual(buildq.classify_argv(["./gradlew", "assembleDebug"], cwd).weight, 2)
        job = buildq.classify_argv(["./gradlew", "testDebugUnitTest"], cwd)
        self.assertEqual((job.kind, job.weight), ("gradle_test", 3))

    def test_swift(self):
        self.assertEqual(buildq.classify_argv(["swift", "build"], self.tmp.name).weight, 1)
        self.assertEqual(buildq.classify_argv(["swift", "test"], self.tmp.name).weight, 1)
        self.assertIsNone(buildq.classify_argv(["swift", "--version"], self.tmp.name))

    def test_sim_boot(self):
        devs = [BOOTED, OFF_USED, OFF_NEW]
        c = lambda *a: buildq.classify_argv(list(a), self.tmp.name, devs)  # noqa: E731
        self.assertIsNone(c("xcrun", "simctl", "boot", "B-1"))
        j = c("xcrun", "simctl", "boot", "O-1")
        self.assertEqual((j.kind, j.weight, j.hold), ("sim_boot", 1, buildq.HOLD_SIM))
        j = c("xcrun", "simctl", "boot", "New Phone")
        self.assertEqual((j.kind, j.weight, j.hold), ("sim_boot_first", 3, buildq.HOLD_SIM_FIRST))
        self.assertEqual(c("xcrun", "simctl", "boot", "nope").weight, 3)
        # 没在配置里登记的脚本不算重任务
        self.assertIsNone(c("bash", "tools/boot_sim.sh", "N-1"))
        buildq.apply_config({"cap": 6, "load_max": 16,
                             "extra_scripts": [{"name": "boot_sim.sh", "type": "sim_boot"}]})
        self.assertEqual(c("bash", "tools/boot_sim.sh", "N-1", "--slim").weight, 3)
        self.assertIsNone(c("bash", "tools/boot_sim.sh", "B-1"))

    def test_classify_shell(self):
        cwd = self.mkdir("p4")
        f = lambda c: buildq.classify_shell(c, cwd)  # noqa: E731
        self.assertEqual(f("git status && ls"), [])
        self.assertEqual(f('git commit -m "fix xcodebuild flag"'), [])
        self.assertEqual(f("echo xcodebuild"), [])
        self.assertEqual(f("buildq run -- xcodebuild -scheme A build"), [])
        self.assertEqual(f("cd sub && ~/.local/bin/buildq run -- ./gradlew assembleDebug | tail -5"), [])
        self.assertEqual(f("xcodebuild -list"), [])
        hits = f("cd sub && xcodebuild -scheme A build 2>&1 | tail -20")
        self.assertEqual(len(hits), 1)
        self.assertIn("xcodebuild -scheme A build", hits[0][0])
        self.assertEqual(len(f("set -o pipefail; ./gradlew assembleDebug")), 1)
        self.assertEqual(len(f("swift test --filter X")), 1)
        hits = f("swift build 2>&1 | head -3")
        self.assertEqual(hits[0][0], "swift build 2>&1")
        self.assertEqual(f("swift build &> log.txt")[0][0], "swift build &> log.txt")
        self.assertEqual(len(f("xcodebuild -list > out.txt 2>&1")), 0)
        self.assertEqual(len(f("echo hi > x & swift build")), 1)
        # 引号里的 && 不切：提示词、commit message 里提到命令不算
        self.assertEqual(f('codex exec "先 cd a && swift build 再说"'), [])
        self.assertEqual(f("git commit -m 'run: xcodebuild build; done'"), [])
        self.assertEqual(f('echo "a\\"b && swift build"'), [])
        # bash -c 里的命令照样拦
        hits = f('bash -c "cd x && xcodebuild -scheme A build"')
        self.assertEqual(len(hits), 1)
        self.assertIn("xcodebuild -scheme A build", hits[0][0])
        self.assertEqual(len(f("zsh -lc 'swift test'")), 1)
        self.assertEqual(len(f("cd a\nswift build")), 1)
        # 包了 buildq 的那段放行，没包的另一段照样拦
        self.assertEqual(len(f("buildq run -- swift build && swift test")), 1)


    def test_build_options_and_clean_rebuild(self):
        cwd = self.mkdir("p5")
        self.mkdir("p5", "dd", "Build", "Intermediates.noindex")
        c = lambda *a: buildq.classify_argv(list(a), cwd)  # noqa: E731
        # 耗时统计选项照样编译
        self.assertEqual(c("xcodebuild", "build", "-showBuildTimingSummary").weight, 4)
        self.assertEqual(c("xcodebuild", "-derivedDataPath", "dd", "build").weight, 2)
        # clean build 先删中间产物，旧产物在也按全量
        self.assertEqual(c("xcodebuild", "-derivedDataPath", "dd", "clean", "build").weight, 4)
        g = self.mkdir("g5")
        self.mkdir("g5", "app", "build", "intermediates")
        self.assertEqual(buildq.classify_argv(["./gradlew", "assembleDebug"], g).weight, 2)
        self.assertEqual(buildq.classify_argv(["./gradlew", "clean", "assembleDebug"], g).weight, 4)
        self.assertEqual(buildq.classify_argv(["./gradlew", ":app:clean", ":app:assembleDebug"], g).weight, 4)
        self.assertIsNone(buildq.classify_argv(["./gradlew", "clean"], g))

    def test_prefix_options(self):
        cwd = self.mkdir("p6")
        for argv in (["caffeinate", "-i", "xcodebuild", "build"], ["caffeinate", "-t", "600", "xcodebuild", "build"],
                     ["nice", "-n", "10", "xcodebuild", "build"], ["nice", "-10", "xcodebuild", "build"],
                     ["sudo", "-u", "me", "xcodebuild", "build"], ["env", "-i", "A=1", "xcodebuild", "build"],
                     ["time", "-p", "xcodebuild", "build"], ["nohup", "caffeinate", "-dims", "xcodebuild", "build"],
                     ["env", "--", "xcodebuild", "build"]):
            job = buildq.classify_argv(argv, cwd)
            self.assertIsNotNone(job, argv)
            self.assertEqual(job.kind, "xcode_build", argv)
        self.assertIsNone(buildq.classify_argv(["command", "-v", "xcodebuild"], cwd))

    def test_simctl_global_options(self):
        devs = [BOOTED, OFF_USED, OFF_NEW]
        self.assertEqual(buildq.classify_argv(["xcrun", "simctl", "--set", "/tmp/x", "boot", "N-1"],
                                              self.tmp.name, devs).weight, 3)
        # O-1 在默认设备集里开过，但 /tmp/x 这个设备集里没有它的数据目录：按首次开机
        self.assertEqual(buildq.classify_argv(["simctl", "--set", "/tmp/x", "boot", "O-1"],
                                              self.tmp.name, devs).weight, 3)
        self.assertIsNone(buildq.classify_argv(["xcrun", "simctl", "--set", "/tmp/x", "list"], self.tmp.name, devs))

    def test_comments_and_heredoc(self):
        cwd = self.mkdir("p7")
        f = lambda c: buildq.classify_shell(c, cwd)  # noqa: E731
        self.assertEqual(f("echo hi # note; swift build"), [])
        self.assertEqual(f("# swift build && xcodebuild build\nls"), [])
        self.assertEqual(f("echo ${#x}; swift build")[0][0], "swift build")
        self.assertEqual(f("cat > a.md <<'EOF'\nswift build\nxcodebuild build\nEOF"), [])
        self.assertEqual(f("cat > a.sh << EOF\nswift build\nEOF\nls"), [])
        self.assertEqual(f("cat <<-EOF > a\n\tswift build\n\tEOF"), [])
        # 正文后面的命令照样查
        hits = f("cat > a.md <<EOF\nswift build\nEOF\nswift test")
        self.assertEqual([h[0] for h in hits], ["swift test"])
        # 正文交给 shell 执行的要查
        self.assertEqual(len(f("bash <<'EOF'\ncd x\nswift build\nEOF")), 1)
        self.assertEqual(len(f("bash -s <<EOF\nxcodebuild build\nEOF")), 1)
        # here-string 不是 heredoc
        self.assertEqual(f("cat <<< 'x'; swift build")[0][0], "swift build")

    def test_here_string_keywords_and_continuation(self):
        cwd = self.mkdir("p8")
        f = lambda c: [h[0] for h in buildq.classify_shell(c, cwd)]  # noqa: E731
        # here-string 后另起一行的编译照样查，不能被当成 heredoc 正文吞掉
        self.assertEqual(f("cat <<< 'input'\nswift build"), ["swift build"])
        self.assertEqual(f('cat <<<"$x"\nxcodebuild build'), ["xcodebuild build"])
        # if / while / ! 后面的命令照样查
        self.assertEqual(f("if true; then swift build; fi"), ["swift build"], "原文不带关键字，拒绝提示才能照着改写")
        self.assertEqual(f("! swift build"), ["swift build"])
        self.assertEqual(f("then"), [])
        self.assertEqual(len(f("if swift build; then echo ok; fi")), 1)
        self.assertEqual(len(f("if false; then :; else xcodebuild build; fi")), 1)
        self.assertEqual(len(f("while false; do swift test; done")), 1)
        self.assertEqual(len(f("for i in 1 2; do ./gradlew assembleDebug; done")), 1)
        self.assertEqual(len(f("! swift build")), 1)
        self.assertEqual(f("if [ -f x ]; then echo ok; else ls; fi"), [])
        # 反斜杠续行接成一行
        self.assertEqual(len(f("swift \\\nbuild")), 1)
        self.assertEqual(len(f("xcodebuild -scheme A \\\n  build")), 1)
        self.assertEqual(f("echo 'swift \\\nbuild'"), [], "单引号里的反斜杠换行不是续行，也不是命令")

    def test_simctl_set_uses_that_device_set(self):
        devs = [BOOTED, OFF_USED, OFF_NEW]
        custom = self.mkdir("set1")      # 自定义设备集里 O-1 从没开过
        c = lambda *a: buildq.classify_argv(list(a), self.tmp.name, devs)  # noqa: E731
        self.assertEqual(c("xcrun", "simctl", "boot", "O-1").weight, 1)
        self.assertEqual(c("xcrun", "simctl", "--set", custom, "boot", "O-1").weight, 3)
        self.assertEqual(c("xcrun", "simctl", "--set", "set1", "boot", "O-1").weight, 3, "相对路径按 cwd 算")
        # 没传设备列表时到 --set 指定的设备集里查：那里的同名设备没开机，默认设备集里的开着
        seen = []
        real = buildq.simctl_devices

        def fake(device_set=None):
            seen.append(device_set)
            state = "Shutdown" if device_set else "Booted"
            return [{"udid": "X-1", "name": "Same Name", "state": state}]
        buildq.simctl_devices = fake
        try:
            self.assertIsNone(buildq.classify_argv(["xcrun", "simctl", "boot", "Same Name"], self.tmp.name))
            job = buildq.classify_argv(["xcrun", "simctl", "--set", custom, "boot", "Same Name"], self.tmp.name)
            self.assertIsNotNone(job)
            self.assertEqual(seen, [None, custom])
            self.assertEqual(len(buildq.classify_shell("xcrun simctl --set %s boot 'Same Name'" % custom,
                                                       self.tmp.name)), 1)
        finally:
            buildq.simctl_devices = real

    def test_gradle_cache_by_target_module(self):
        g = self.mkdir("g9")
        self.mkdir("g9", "app", "build", "intermediates")
        self.mkdir("g9", "new-feature")
        c = lambda *t: buildq.classify_argv(["./gradlew"] + list(t), g).weight  # noqa: E731
        self.assertEqual(c(":new-feature:assembleDebug"), 4, "只有别的模块编过，目标模块是首次编译")
        self.assertEqual(c(":app:assembleDebug"), 2)
        self.assertEqual(c("app:assembleDebug"), 2)
        self.assertEqual(c(":app:assembleDebug", ":new-feature:assembleDebug"), 4)
        self.assertEqual(c("assembleDebug"), 2, "不写模块时还按有没有任何模块编过算")
        self.mkdir("g9", "libs", "core", "build", "intermediates")
        self.assertEqual(c(":libs:core:assembleDebug"), 2)

    def test_review2_classify(self):
        cwd = self.mkdir("p10")
        f = lambda c: [h[0] for h in buildq.classify_shell(c, cwd)]  # noqa: E731
        # 命令名本身跨行
        self.assertEqual(len(f("sw\\\nift build")), 1)
        # here-string 交给 shell 执行；here-string 的文本不是参数
        self.assertEqual(f("bash <<< 'swift build'"), ["swift build"])
        self.assertEqual(f("bash -s <<<'xcodebuild build'"), ["xcodebuild build"])
        self.assertEqual(len(f("xcodebuild <<< '-list'")), 1)
        self.assertEqual(f("cat <<< 'swift build'"), [])
        # command 的查询选项各种写法
        for argv in (["command", "-p", "-v", "xcodebuild"], ["command", "-pv", "xcodebuild"],
                     ["command", "-Vp", "swift", "build"]):
            self.assertIsNone(buildq.classify_argv(argv, cwd), argv)
        self.assertEqual(buildq.classify_argv(["command", "-p", "swift", "build"], cwd).kind, "swift")
        # gradle 带值选项的值不是任务；写明的模块有一个没编过就是全量
        g = self.mkdir("g10")
        self.mkdir("g10", "app", "build", "intermediates")
        w = lambda *a: buildq.classify_argv(["./gradlew"] + list(a), cwd).weight  # noqa: E731
        self.assertEqual(w("-p", g, ":feature:assembleDebug"), 4)
        self.assertEqual(w("-p", g, ":app:assembleDebug"), 2)
        self.assertEqual(w("-p", g, "-x", "lint", ":app:assembleDebug"), 2)
        self.assertEqual(w("-p", g, ":feature:assembleDebug", "assembleDebug"), 4)
        self.assertEqual(w("-p", g, ":app:assembleDebug", "assembleDebug"), 2)

    def test_exec_argv_keeps_command_query(self):
        argv, _ = buildq.exec_argv(["command", "-v", "swift"])
        self.assertEqual(argv, ["/bin/sh", "-c", "command -v swift"])
        argv, _ = buildq.exec_argv(["command", "-p", "-v", "swift"])
        self.assertEqual(argv, ["/bin/sh", "-c", "command -p -v swift"])
        argv, _ = buildq.exec_argv(["command", "-pv", "swift"])
        self.assertEqual(argv[0], "/bin/sh")
        argv, env = buildq.exec_argv(["A=1", "command", "-V", "swift"])
        self.assertEqual((argv[0], env["A"]), ("/bin/sh", "1"))

    def test_review3_classify(self):
        cwd = self.mkdir("p11")
        f = lambda c: [h[0] for h in buildq.classify_shell(c, cwd)]  # noqa: E731
        # 命令替换里的命令照样执行
        self.assertEqual(f("R=$(xcodebuild -scheme A build 2>&1)"), ["xcodebuild -scheme A build 2>&1"])
        self.assertEqual(f('echo "$(swift build)"'), ["swift build"])
        self.assertEqual(f("echo `swift test`"), ["swift test"])
        self.assertEqual(f("echo $(echo $(swift build))"), ["swift build"])
        self.assertEqual(f("echo '$(swift build)'"), [], "单引号里不是命令替换")
        self.assertEqual(f("echo $((1 + 2)) xcodebuild"), [])
        # 引号拼起来的命令名
        self.assertEqual(len(f('sw"ift" build')), 1)
        # here-string 紧贴命令名、bash -s 带位置参数
        self.assertEqual(f("bash<<<'swift build'"), ["swift build"])
        self.assertEqual(f("bash -s -- arg <<< 'swift build'"), ["swift build"])
        self.assertEqual(f("cat<<<x; swift build"), ["swift build"])
        # gradle：查询选项带了就不跑任务；--tests 的值不是任务
        g = self.mkdir("g11")
        self.mkdir("g11", "libs", "core", "build", "intermediates")
        w = lambda *a: buildq.classify_argv(["./gradlew"] + list(a), g)  # noqa: E731
        self.assertIsNone(w("--project-dir", "android", "--version"))
        self.assertIsNone(w("-p", "x", "--status"))
        self.assertEqual(w("--no-daemon").weight, 4, "默认任务按全量")
        self.assertEqual(w(":libs:core:testDebugUnitTest", "--tests", "com.example.ExampleTest").weight, 3)
        # buildq run / classify 包一层 shell 时，里面的重任务也算
        job = buildq.classify_run(["bash", "-c", "cd x && swift build"], cwd)
        self.assertEqual((job.kind, job.weight), ("shell", 1))
        job = buildq.classify_run(["zsh", "-lc", "swift build; xcodebuild -derivedDataPath d build"], cwd)
        self.assertEqual(job.weight, 4, "取最重的一条")
        self.assertIsNone(buildq.classify_run(["bash", "-c", "ls"], cwd))

    def test_review4_shell_options_and_text(self):
        cwd = self.mkdir("p12")
        f = lambda c: [h[0] for h in buildq.classify_shell(c, cwd)]  # noqa: E731
        for c in ("bash -e -c 'swift build'", "bash -ec 'swift build'", "bash -eo pipefail -c 'swift build'",
                  "bash -euxo pipefail -c 'swift build'", "sh -c -- 'swift build'"):
            self.assertEqual(f(c), ["swift build"], c)
        self.assertEqual(buildq.classify_run(["bash", "-eo", "pipefail", "-c", "swift build"], cwd).kind, "shell")
        self.assertIsNone(buildq.shell_c_script(["bash", "-o", "pipefail", "script.sh"]))
        # 注释、带引号的 heredoc 正文里写的 $(…) 只是文字
        self.assertEqual(f("# 示例：RESULT=$(swift build)\necho OK"), [])
        self.assertEqual(f("cat > a.md <<'EOF'\nRESULT=$(swift build)\nEOF"), [])
        self.assertEqual(f("echo ok # $(swift build)"), [])
        self.assertEqual(f("R=$(a; swift build)"), ["swift build"])
        # 同一句在两个目录各跑一次：只留一条，按较重的算
        self.mkdir("p12", "warm", "d", "Build", "Intermediates.noindex")
        self.mkdir("p12", "cold")
        hits = buildq.classify_shell("cd warm && xcodebuild -derivedDataPath d build; "
                                     "cd ../cold && xcodebuild -derivedDataPath d build", cwd)
        self.assertEqual([(r, j.weight) for r, j in hits], [("xcodebuild -derivedDataPath d build", 4)])

    def test_exec_argv_command_p_uses_default_path(self):
        argv, env = buildq.exec_argv(["PATH=/bogus", "command", "-p", "uname", "-s"])
        self.assertEqual(argv, ["/usr/bin/uname", "-s"])
        self.assertEqual(env["PATH"], "/bogus", "传给命令的 PATH 不变")

    def test_exec_argv(self):
        argv, env = buildq.exec_argv(["FOO=bar", "noglob", "xcodebuild", "build"])
        self.assertEqual((argv, env["FOO"]), (["xcodebuild", "build"], "bar"))
        argv, _ = buildq.exec_argv(["exec", "-a", "x", "command", "swift", "build"])
        self.assertEqual(argv, ["swift", "build"])
        argv, _ = buildq.exec_argv(["env", "A=1", "swift", "build"])
        self.assertEqual(argv, ["env", "A=1", "swift", "build"], "env 是可执行文件，原样交给它")


class ConfigTests(Base):
    def test_defaults_follow_core_count(self):
        os.environ["BUILDQ_CONFIG"] = os.path.join(self.tmp.name, "nope.json")
        real = os.cpu_count
        try:
            for cores, cap in ((10, 6), (8, 5), (4, 2), (16, 10)):
                os.cpu_count = lambda c=cores: c
                buildq.load_config()
                self.assertEqual((buildq.CAP, buildq.CPU_MAX, buildq.LOAD_MAX), (cap, 90.0, None), cores)
        finally:
            os.cpu_count = real
        self.assertIsNone(buildq.CONFIG_ERROR)

    def test_override_weights_and_scripts(self):
        with open(self.cfg, "w") as f:
            json.dump({"cap": 8, "weights": {"full": 3, "light": 2},
                       "extra_scripts": [{"name": "build_all.sh", "weight": 5}]}, f)
        buildq.load_config()
        self.assertEqual((buildq.CAP, buildq.W_FULL, buildq.W_LIGHT, buildq.W_INCR), (8, 3, 2, 2))
        cwd = self.mkdir("p")
        self.assertEqual(buildq.classify_argv(["xcodebuild", "build"], cwd).weight, 3)
        self.assertEqual(buildq.classify_argv(["swift", "build"], cwd).weight, 2)
        job = buildq.classify_argv(["./tools/build_all.sh", "x"], cwd)
        self.assertEqual((job.kind, job.weight), ("script", 5))
        self.assertEqual(buildq.classify_argv(["zsh", "build_all.sh"], cwd).weight, 5)
        self.assertEqual(len(buildq.classify_shell("cd a && ./build_all.sh", cwd)), 1)

    def test_bad_config_falls_back_to_defaults(self):
        for bad in ('{"weights": {"huge": 9}}', '{"cap": 0}', '{"extra_scripts": [{"name": "a.sh"}]}', "not json",
                    '{"cpu_max": 0}', '{"cpu_max": 120}', '{"cpu_max": "90"}', '{"load_max": 0}', '{"load_max": true}'):
            with open(self.cfg, "w") as f:
                f.write(bad)
            buildq.load_config()
            self.assertIsNotNone(buildq.CONFIG_ERROR, bad)
            self.assertEqual(buildq.W_FULL, 4)
            self.assertEqual(buildq.EXTRA_SCRIPTS, {})


class QueueTests(Base):
    def ticket(self, weight, source="cli", pid=None, **kw):
        with buildq.locked_db() as db:
            return buildq.new_ticket(db, buildq.Job("k", weight, kw.pop("hold", 0), "d"), source, time.time(),
                                     owner_pid=pid if pid is not None else os.getpid(), **kw)

    def admit(self, tid, state="running"):
        with buildq.locked_db() as db:
            ok, why = buildq.try_admit(db, tid, time.time())
            if ok:
                buildq.mark_started(db, tid, state, time.time())
            return ok, why

    def state(self, tid):
        with buildq.locked_db() as db:
            return db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()

    def test_weight_cap(self):
        a, b = self.ticket(4), self.ticket(4)
        self.assertTrue(self.admit(a)[0])
        ok, why = self.admit(b)
        self.assertFalse(ok)
        self.assertIn("权重已用 4/6", why)
        c = self.ticket(2)
        self.assertFalse(self.admit(c)[0], "严格先来后到：前面的 4 没放行，后面的 2 也不放")

    def test_single_job_over_cap_runs_when_idle(self):
        buildq.apply_config({"cap": 2, "load_max": 16})
        a, b = self.ticket(4), self.ticket(1)
        self.assertTrue(self.admit(a)[0], "什么都没在跑时，权重超过上限的任务也要放行")
        self.assertFalse(self.admit(b)[0])

    def test_history_json_has_no_command_text(self):
        a = self.ticket(4, cwd="/secret/dir", cmd="xcodebuild -scheme Secret")
        with buildq.locked_db() as db:
            buildq.mark_started(db, a, "running", time.time())
            db.execute("UPDATE tickets SET state='done', finished=? WHERE id=?", (time.time(), a))
        import io as _io
        from contextlib import redirect_stdout
        buf = _io.StringIO()
        with redirect_stdout(buf):
            buildq.cmd_history(["--json"])
        out = buf.getvalue()
        self.assertNotIn("Secret", out)
        self.assertNotIn("/secret/dir", out)
        self.assertEqual(json.loads(out)["tickets"][0]["weight"], 4)

    def test_full_plus_incremental_fits(self):
        a, b = self.ticket(4), self.ticket(2)
        self.assertTrue(self.admit(a)[0])
        self.assertTrue(self.admit(b)[0])

    def test_idle_ignores_cpu_and_load(self):
        # 2026-11-30 实测：开着模拟器、什么都没编译时 1 分钟负载过百，CPU 也可能被别的程序占满；
        # 队列里没有任务在跑时这些都不该挡住
        buildq.apply_config({"cap": 6, "load_max": 16})
        self.load, self.cpu = 120.0, 99.0
        self.assertTrue(self.admit(self.ticket(4))[0])

    def test_memory_pressure_ignored(self):
        # 2026-12-01 实测：内存压力一直是 2（警告）、CPU 22%、队列空着，swift test 和 Xcode MCP 编译都排了 5 分钟以上。
        # 放行和 status 都不看内存压力：系统命令查内存压力时返回 2，并记下有没有被查过
        from unittest import mock
        import io as _io
        from contextlib import redirect_stdout
        real_run = subprocess.run
        asked = []

        def fake_run(cmd, *a, **k):
            if any("memorystatus_vm_pressure_level" in str(x) for x in cmd):
                asked.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "2\n", "")
            return real_run(cmd, *a, **k)

        self.cpu = 22.0
        with mock.patch.object(buildq.subprocess, "run", fake_run):
            a, b = self.ticket(1), self.ticket(4)
            self.assertTrue(self.admit(a)[0], "队列空着时内存压力高也放行")
            self.assertTrue(self.admit(b)[0], "有任务在跑、CPU 低于上限时内存压力高也放行")
            buf = _io.StringIO()
            with redirect_stdout(buf):
                buildq.cmd_status([])
        self.assertNotIn("内存压力", buf.getvalue())
        self.assertEqual(asked, [])

    def test_cpu_blocks_when_something_runs(self):
        a, b = self.ticket(2), self.ticket(2)
        self.assertTrue(self.admit(a)[0])
        self.cpu = 95.0
        ok, why = self.admit(b)
        self.assertFalse(ok)
        self.assertIn("CPU 占用 95%", why)
        self.cpu = 60.0
        self.load = 200.0
        self.assertTrue(self.admit(b)[0], "没配置 load_max 时不看负载")

    def test_cpu_unavailable_admits(self):
        a, b = self.ticket(2), self.ticket(2)
        self.assertTrue(self.admit(a)[0])
        self.cpu = None
        self.assertTrue(self.admit(b)[0], "取不到 CPU 占用时放行")

    def test_load_max_only_when_configured(self):
        buildq.apply_config({"cap": 6, "load_max": 16})
        a, b = self.ticket(2), self.ticket(2)
        self.assertTrue(self.admit(a)[0])
        self.load = 17.5
        ok, why = self.admit(b)
        self.assertFalse(ok)
        self.assertIn("负载 17.5", why)
        self.load = 2.0
        self.assertTrue(self.admit(b)[0])

    def test_cpu_max_configurable(self):
        buildq.apply_config({"cap": 6, "cpu_max": 70})
        a, b = self.ticket(2), self.ticket(2)
        self.assertTrue(self.admit(a)[0])
        self.cpu = 75.0
        self.assertFalse(self.admit(b)[0])


    def test_priority(self):
        a, b, c = self.ticket(4), self.ticket(4), self.ticket(4)
        self.assertEqual(buildq.cmd_priority([str(c)]), 0)
        with buildq.locked_db() as db:
            order = [t["id"] for t in buildq.queue_order(db)]
        self.assertEqual(order, [c, a, b])

    def test_cleanup_dead_cli(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        a = self.ticket(4, pid=dead.pid)
        b = self.ticket(4, pid=dead.pid)
        with buildq.locked_db() as db:
            buildq.mark_started(db, a, "running", time.time())
            buildq.cleanup(db, time.time())
        self.assertEqual(self.state(a)["state"], "done")
        self.assertEqual(self.state(b)["state"], "dropped")

    def test_cleanup_stale_heartbeat_and_reservation(self):
        a = self.ticket(1, source="mcp")
        b = self.ticket(1, source="mcp")
        now = time.time()
        with buildq.locked_db() as db:
            buildq.mark_started(db, b, "reserved", now - buildq.RESERVE_TTL - 1)
            buildq.cleanup(db, now + buildq.HEARTBEAT_TTL + 1)
        self.assertEqual(self.state(a)["state"], "dropped")
        self.assertEqual(self.state(b)["state"], "done")

    def test_cli_waiter_alive_survives_stale_heartbeat(self):
        a = self.ticket(4, source="cli", pid=os.getpid())
        with buildq.locked_db() as db:
            buildq.cleanup(db, time.time() + buildq.HEARTBEAT_TTL + 60)
        self.assertEqual(self.state(a)["state"], "queued", "机器休眠醒来后排队进程还在，不能作废")

    def test_wait_rejects_expired(self):
        busy = self.ticket(4)
        self.admit(busy)
        stale = self.ticket(4, source="mcp")
        with buildq.locked_db() as db:
            db.execute("UPDATE tickets SET heartbeat=?, created=? WHERE id=?",
                       (time.time() - buildq.HEARTBEAT_TTL - 5, time.time() - buildq.HEARTBEAT_TTL - 5, stale))
        self.assertEqual(buildq.cmd_wait([str(stale)]), 1)
        self.assertEqual(self.state(stale)["state"], "dropped")
        old = self.ticket(1, source="mcp")
        with buildq.locked_db() as db:
            buildq.mark_started(db, old, "reserved", time.time() - buildq.RESERVE_TTL - 5)
        self.assertEqual(buildq.cmd_wait([str(old)]), 1)
        self.assertEqual(self.state(old)["state"], "done")

    def test_mcp_reclaim_only_when_old_and_owner_dead(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        alive = self.ticket(4, source="mcp", pid=os.getpid())
        gone = self.ticket(2, source="mcp", pid=dead.pid)
        young = self.ticket(0, source="mcp", pid=dead.pid)
        now = time.time()
        with buildq.locked_db() as db:
            buildq.mark_started(db, alive, "running", now - buildq.MCP_RECLAIM_AFTER - 5)
            buildq.mark_started(db, gone, "running", now - buildq.MCP_RECLAIM_AFTER - 5)
            buildq.mark_started(db, young, "running", now - 60)
            buildq.cleanup(db, now)
        self.assertEqual(self.state(alive)["state"], "running")
        self.assertEqual(self.state(gone)["state"], "done")
        self.assertEqual(self.state(young)["state"], "running")

    def test_hold_keeps_weight_after_exit(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        a = self.ticket(3, pid=dead.pid, hold=300)
        now = time.time()
        with buildq.locked_db() as db:
            buildq.mark_started(db, a, "running", now)
            db.execute("UPDATE tickets SET finished=? WHERE id=?", (now, a))
            buildq.cleanup(db, now + 10)
            self.assertEqual(buildq.active_weight(db), 3)
            buildq.cleanup(db, now + 301)
            self.assertEqual(buildq.active_weight(db), 0)

    def orphan_group(self, secs):
        """起一个进程组：组长马上退出，组里留一个 sleep。返回组号。"""
        p = subprocess.Popen(["sh", "-c", "sleep %s >/dev/null 2>&1 & exit 0" % secs], start_new_session=True)
        p.wait()
        self.addCleanup(lambda: buildq.group_alive(p.pid) and os.killpg(p.pid, 9))
        self.assertTrue(buildq.group_alive(p.pid))
        return p.pid

    def test_lingering_group_keeps_slot_with_cap(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        group = self.orphan_group(30)
        recent, old, orphan = self.ticket(4, pid=dead.pid), self.ticket(2, pid=dead.pid), self.ticket(1, pid=dead.pid)
        now = time.time()
        with buildq.locked_db() as db:
            for t in (recent, old, orphan):
                buildq.mark_started(db, t, "running", now)
                db.execute("UPDATE tickets SET child_pid=? WHERE id=?", (group, t))
            db.execute("UPDATE tickets SET finished=? WHERE id=?", (now - 5, recent))
            db.execute("UPDATE tickets SET finished=? WHERE id=?", (now - buildq.GROUP_LINGER_MAX - 1, old))
            # 包装进程被杀、命令也退出了，只剩组里的进程：已经跑了很久也不能马上收
            db.execute("UPDATE tickets SET started=? WHERE id=?", (now - 5 * 3600, orphan))
            buildq.cleanup(db, now)
        self.assertEqual(self.state(recent)["state"], "running", "命令退出了但组里还有进程，名额继续占")
        self.assertEqual(self.state(old)["state"], "done", "超过上限强制收回")
        self.assertEqual(self.state(orphan)["state"], "running", "包装进程和子进程都没了，组里还有进程")
        self.assertAlmostEqual(self.state(orphan)["finished"], now, delta=1, msg="从发现只剩组内进程时开始计时")
        with buildq.locked_db() as db:
            buildq.cleanup(db, now + buildq.GROUP_LINGER_MAX + 1)
        self.assertEqual(self.state(orphan)["state"], "done")
        self.assertEqual(self.state(recent)["state"], "done")
        recent2 = self.ticket(4, pid=dead.pid)
        with buildq.locked_db() as db:
            buildq.mark_started(db, recent2, "running", now)
            db.execute("UPDATE tickets SET child_pid=?, finished=? WHERE id=?", (group, now, recent2))
        os.killpg(group, 9)
        time.sleep(0.2)
        with buildq.locked_db() as db:
            buildq.cleanup(db, time.time())
        self.assertEqual(self.state(recent2)["state"], "done", "组里的进程都结束后收回")

    def test_head_mcp_promoted_by_waiter(self):
        m = self.ticket(2, source="mcp")
        c = self.ticket(2)
        ok, _ = self.admit(c)
        self.assertTrue(ok, "排第一的 MCP 任务能放行时，转成已轮到，后面的人继续")
        self.assertEqual(self.state(m)["state"], "reserved")


class RunCliTests(Base):
    def run_q(self, *args, env_extra=None, **kw):
        env = dict(os.environ, BUILDQ_TEST_LOAD="1", BUILDQ_POLL="0.2", BUILDQ_CONFIG=self.cfg)
        env.update(env_extra or {})
        return subprocess.Popen([PY, os.path.join(ROOT, "buildq.py")] + list(args), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kw)

    def test_two_heavy_jobs_serialize(self):
        t0 = time.time()
        a = self.run_q("run", "--weight", "4", "--", "sleep", "1.5")
        time.sleep(0.5)
        b = self.run_q("run", "--weight", "4", "--", "sh", "-c", "exit 7")
        _, ea = a.communicate(timeout=20)
        _, eb = b.communicate(timeout=20)
        self.assertEqual(a.returncode, 0, ea)
        self.assertEqual(b.returncode, 7, eb)
        self.assertIn("等待中：权重已用 4/6", eb)
        self.assertGreater(time.time() - t0, 1.4)
        with buildq.locked_db() as db:
            rows = db.execute("SELECT id, state, exit_code, started, finished FROM tickets ORDER BY id").fetchall()
        self.assertEqual([r["state"] for r in rows], ["done", "done"])
        self.assertGreaterEqual(rows[1]["started"], rows[0]["finished"] - 0.01)

    def test_non_heavy_runs_directly(self):
        p = self.run_q("run", "--", "echo", "hi")
        out, err = p.communicate(timeout=10)
        self.assertEqual((p.returncode, out.strip()), (0, "hi"))
        with buildq.locked_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)

    def test_killed_wrapper_keeps_slot_until_child_exits(self):
        a = self.run_q("run", "--weight", "4", "--", "sleep", "3")
        time.sleep(0.8)
        a.kill()
        a.wait()  # 不能 communicate：孤儿 sleep 还拿着输出管道，会一直等到它结束
        t0 = time.time()
        b = self.run_q("run", "--weight", "4", "--", "true")
        _, eb = b.communicate(timeout=15)
        self.assertEqual(b.returncode, 0, eb)
        self.assertGreater(time.time() - t0, 1.5, "被 kill -9 的包装进程留下的编译还在跑，名额不能提前还")

    def test_killed_waiter_leaves_queue(self):
        a = self.run_q("run", "--weight", "4", "--", "sleep", "2")
        time.sleep(0.6)
        w = self.run_q("run", "--weight", "4", "--", "true")
        time.sleep(0.6)
        w.kill()
        w.communicate()
        a.communicate(timeout=10)
        c = self.run_q("run", "--weight", "4", "--", "true")
        _, ec = c.communicate(timeout=10)
        self.assertEqual(c.returncode, 0, ec)


    def test_env_prefix_and_shell_only_prefix(self):
        p = self.run_q("run", "--", "FOO=bar", "noglob", "sh", "-c", "echo $FOO")
        out, err = p.communicate(timeout=10)
        self.assertEqual((p.returncode, out.strip()), (0, "bar"), err)
        p = self.run_q("run", "--weight", "1", "--", "FOO=baz", "sh", "-c", "echo $FOO")
        out, err = p.communicate(timeout=10)
        self.assertEqual((p.returncode, out.strip()), (0, "baz"), err)

    def test_bad_weight_rejected(self):
        for w in ("-4", "0", "x"):
            p = self.run_q("run", "--weight", w, "--", "true")
            _, err = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 2, (w, err))
        with buildq.locked_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)

    def test_command_v_is_query_not_exec(self):
        p = self.run_q("run", "--", "command", "-v", "sh", stdin=subprocess.DEVNULL)
        out, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assertTrue(out.strip().endswith("/sh"), "command -v 只打印路径，不能把 sh 启动起来：%r" % out)

    def test_script_exits_but_its_job_keeps_slot(self):
        t0 = time.time()
        a = self.run_q("run", "--weight", "4", "--", "sh", "-c", "sleep 2 >/dev/null 2>&1 & exit 0")
        _, ea = a.communicate(timeout=10)
        self.assertEqual(a.returncode, 0, ea)
        self.assertLess(time.time() - t0, 1.8, "命令自己退出了就返回，不等组里的进程")
        self.assertIn("名额继续占着", ea)
        b = self.run_q("run", "--weight", "4", "--", "true")
        _, eb = b.communicate(timeout=20)
        self.assertEqual(b.returncode, 0, eb)
        self.assertGreater(time.time() - t0, 1.9, "组里的编译还在跑，第二个权重 4 的任务不能进")
        with buildq.locked_db() as db:
            rows = db.execute("SELECT state FROM tickets ORDER BY id").fetchall()
        self.assertEqual([r["state"] for r in rows], ["done", "done"])

    def pty_bash(self):
        """在伪终端里起一个交互 bash，返回（进程号, 主端, read_until）。用完由 addCleanup 收尾。"""
        import pty
        import select
        env = dict(os.environ, BUILDQ_TEST_LOAD="1", BUILDQ_POLL="0.2", BUILDQ_CONFIG=self.cfg, PS1="PROMPT> ")
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe("bash", ["bash", "--norc", "--noprofile", "-i"], env)

        def read_until(text, timeout):
            out, end = "", time.time() + timeout
            while time.time() < end and text not in out:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try:
                        out += os.read(fd, 4096).decode(errors="replace")
                    except OSError:
                        break
            return out

        def finish():
            # 先关主端再收尸：没人读主端时 bash 退出会卡在刷终端输出上
            os.kill(pid, 9)
            os.close(fd)
            os.waitpid(pid, 0)
        self.addCleanup(finish)
        read_until("PROMPT> ", 5)
        return pid, fd, read_until

    def test_ctrl_z_bg_then_fg_gets_terminal(self):
        _, fd, read_until = self.pty_bash()
        got = os.path.join(self.tmp.name, "got.txt")
        # 读到的内容写文件来核对：这种先停后切回前台的作业，伪终端里收不到它往终端打印的内容（不经过 buildq 也一样）
        os.write(fd, ("%s %s run --weight 1 -- bash -c 'sleep 1.5; read x; echo GOT=$x > %s'\n"
                      % (PY, os.path.join(ROOT, "buildq.py"), got)).encode())
        self.assertIn("开始执行", read_until("开始执行", 10))
        time.sleep(0.3)
        os.write(fd, b"\x1a")
        self.assertIn("PROMPT> ", read_until("PROMPT> ", 5))
        os.write(fd, b"bg\n")
        read_until("PROMPT> ", 5)
        os.write(fd, b"fg\n")
        time.sleep(2)
        os.write(fd, b"hello\n")
        for _ in range(40):
            if os.path.exists(got):
                break
            time.sleep(0.2)
        self.assertTrue(os.path.exists(got), "先 bg 再 fg，子进程要能读到终端输入")
        with open(got) as f:
            self.assertEqual(f.read().strip(), "GOT=hello")

    def test_ctrl_z_gives_prompt_back(self):
        pid, fd, read_until = self.pty_bash()
        os.write(fd, ("%s %s run --weight 1 -- sleep 3\n" % (PY, os.path.join(ROOT, "buildq.py"))).encode())
        self.assertIn("开始执行", read_until("开始执行", 10))
        time.sleep(0.5)
        os.write(fd, b"\x1a")
        self.assertIn("PROMPT> ", read_until("PROMPT> ", 5), "Ctrl-Z 后要回到提示符")
        os.write(fd, b"echo BA''CK\n")
        out = read_until("BACK", 5)
        self.assertIn("BACK", out)
        if "PROMPT> " not in out.split("BACK", 1)[1]:
            read_until("PROMPT> ", 5)
        t0 = time.time()
        os.write(fd, b"fg; echo EXIT=$?\n")
        self.assertIn("EXIT=0", read_until("EXIT=0", 15), "fg 之后命令跑完，退出码照常")
        self.assertGreater(time.time() - t0, 1.0, "fg 后子进程接着跑，不是一恢复就结束")
        with buildq.locked_db() as db:
            row = db.execute("SELECT state, exit_code FROM tickets").fetchone()
        self.assertEqual((row["state"], row["exit_code"]), ("done", 0))

    def test_wrapper_killed_before_register_does_not_leak_job(self):
        marker = os.path.join(self.tmp.name, "started")
        a = self.run_q("run", "--weight", "4", "--", "sh", "-c", "touch %s; sleep 5" % marker,
                       env_extra={"BUILDQ_TEST_GATE_DELAY": "1.5"})
        for _ in range(50):
            with buildq.locked_db() as db:
                row = db.execute("SELECT state FROM tickets").fetchone()
            if row and row["state"] == "running":
                break
            time.sleep(0.1)
        time.sleep(0.3)
        self.assertFalse(os.path.exists(marker), "进程组号登记前，真正的命令还不能开始")
        a.kill()
        a.wait()
        time.sleep(0.8)
        self.assertFalse(os.path.exists(marker), "包装进程在登记前被杀，命令就不执行，免得编译在跑名额却还了")
        with buildq.locked_db() as db:
            buildq.cleanup(db, time.time())
            self.assertEqual(buildq.active_weight(db), 0)

    def test_env_passed_unchanged(self):
        p = self.run_q("run", "--weight", "1", "--", "PWD=/sentinel", "/usr/bin/printenv", "PWD")
        out, err = p.communicate(timeout=10)
        self.assertEqual((p.returncode, out.strip()), (0, "/sentinel"), err)

    def test_child_gets_default_sigpipe(self):
        # 下游管道关闭时命令照常被 SIGPIPE 终止（141），不能继承 Python 的忽略设置
        p = self.run_q("run", "--weight", "1", "--", "yes", stdin=subprocess.DEVNULL)
        p.stdout.readline()
        p.stdout.close()
        p.wait(timeout=10)
        _, err = p.communicate(timeout=5)
        self.assertEqual(p.returncode, 141, err)

    def test_missing_command_reports_127(self):
        p = self.run_q("run", "--weight", "1", "--", "no-such-command-xyz")
        _, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 127, err)
        self.assertIn("找不到命令", err)
        with buildq.locked_db() as db:
            self.assertEqual(db.execute("SELECT state, exit_code FROM tickets").fetchone()[:], ("done", 127))

    def test_ctrl_c_before_gate_opens(self):
        _, fd, read_until = self.pty_bash()
        os.write(fd, ("BUILDQ_TEST_GATE_DELAY=2 %s %s run --weight 1 -- sleep 5\n"
                      % (PY, os.path.join(ROOT, "buildq.py"))).encode())
        self.assertIn("开始执行", read_until("开始执行", 10))
        time.sleep(0.5)
        os.write(fd, b"\x03")
        out = read_until("PROMPT> ", 8)
        self.assertNotIn("Traceback", out)
        os.write(fd, b"echo EXIT=$?\n")
        self.assertIn("EXIT=130", read_until("EXIT=1", 5), "启动闸门期间按 Ctrl-C，按被 SIGINT 终止报 130")
        with buildq.locked_db() as db:
            self.assertEqual(db.execute("SELECT state, exit_code FROM tickets").fetchone()[:], ("done", 130))

    def test_started_in_background_then_fg_gets_terminal(self):
        _, fd, read_until = self.pty_bash()
        got = os.path.join(self.tmp.name, "got_bg.txt")
        os.write(fd, ("%s %s run --weight 1 -- bash -c 'sleep 1; read x; echo GOT=$x > %s' &\n"
                      % (PY, os.path.join(ROOT, "buildq.py"), got)).encode())
        read_until("开始执行", 10)
        time.sleep(2.5)          # 子进程在后台读终端，被 SIGTTIN 停住
        os.write(fd, b"fg\n")
        time.sleep(1)
        os.write(fd, b"hello\n")
        for _ in range(40):
            if os.path.exists(got):
                break
            time.sleep(0.2)
        self.assertTrue(os.path.exists(got), "在后台启动、之后 fg 的任务，子进程要能读到终端输入")
        with open(got) as f:
            self.assertEqual(f.read().strip(), "GOT=hello")

    def test_sigterm_stops_whole_group_before_release(self):
        a = self.run_q("run", "--weight", "4", "--", "sh", "-c", "sleep 30; echo 不该执行到")
        child = None
        for _ in range(50):
            with buildq.locked_db() as db:
                row = db.execute("SELECT child_pid FROM tickets").fetchone()
            child = row["child_pid"] if row else None
            if child:
                break
            time.sleep(0.1)
        self.assertTrue(child)
        time.sleep(0.3)
        a.terminate()
        out, err = a.communicate(timeout=20)
        self.assertEqual(a.returncode, 143, err)
        self.assertNotIn("不该执行到", out)
        with self.assertRaises(ProcessLookupError, msg="脚本里起的 sleep 也要一起结束"):
            os.killpg(child, 0)
        with buildq.locked_db() as db:
            row = db.execute("SELECT state, exit_code FROM tickets").fetchone()
        self.assertEqual((row["state"], row["exit_code"]), ("done", 143))


class HookTests(Base):
    def call(self, mode, data):
        import io
        from contextlib import redirect_stdout
        sys.argv = ["hook.py", mode]
        sys.stdin = io.StringIO(json.dumps(data))
        buf = io.StringIO()
        with redirect_stdout(buf):
            hook.main()
        out = buf.getvalue().strip()
        return json.loads(out) if out else None

    def test_bash_heavy_denied_wrapped_allowed(self):
        cwd = self.mkdir("w")
        r = self.call("pre", {"tool_name": "Bash", "cwd": cwd,
                              "tool_input": {"command": "xcodebuild -scheme A build | tail"}})
        self.assertEqual(r["hookSpecificOutput"]["permissionDecision"], "deny")
        reason = r["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("buildq run -- xcodebuild -scheme A build", reason)
        self.assertIn(os.path.join("core", "bin", "buildq"), reason, "提示里要写完整路径，Codex 的 PATH 里没有 buildq")
        self.assertIsNone(self.call("pre", {"tool_name": "Bash", "cwd": cwd, "tool_input": {
            "command": "buildq run -- xcodebuild -scheme A build | tail"}}))
        self.assertIsNone(self.call("pre", {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": "ls"}}))

    def test_codex_list_command(self):
        cwd = self.mkdir("w2")
        r = self.call("pre", {"tool_name": "shell", "cwd": cwd,
                              "tool_input": {"command": ["bash", "-lc", "./gradlew assembleDebug"]}})
        self.assertEqual(r["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_mcp_flow(self):
        hook.WAIT_BUDGET = 0.5
        buildq.POLL_INTERVAL = 0.1
        base = {"tool_name": "mcp__xcode__BuildProject", "tool_input": {"tabIdentifier": "w1"}, "cwd": self.tmp.name}
        self.assertIsNone(self.call("pre", dict(base, session_id="s1", tool_use_id="u1")))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 4)
        r = self.call("pre", dict(base, session_id="s2", tool_use_id="u2"))
        reason = r["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("wait", reason)
        tid = int(reason.split(" wait ")[1].split("`")[0])
        self.call("post", dict(base, session_id="s1", tool_use_id="u1"))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 0)
        self.assertEqual(buildq.cmd_wait([str(tid)]), 0)
        self.assertIsNone(self.call("pre", dict(base, session_id="s2", tool_use_id="u3")))
        with buildq.locked_db() as db:
            row = db.execute("SELECT state, tool_use_id FROM tickets WHERE id=?", (tid,)).fetchone()
        self.assertEqual((row["state"], row["tool_use_id"]), ("running", "u3"))
        self.call("stop", {"session_id": "s2"})
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 0)

    def test_post_only_releases_own_call(self):
        base = {"tool_name": "mcp__xcode__BuildProject", "tool_input": {}, "cwd": self.tmp.name, "session_id": "s1"}
        self.assertIsNone(self.call("pre", dict(base, tool_use_id="A")))
        self.call("post", dict(base, tool_use_id="B"))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 4, "另一笔调用结束不能还掉 A 的名额")
        self.call("post", dict(base, tool_use_id="A"))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 0)

    def test_reservation_bound_to_call_args(self):
        hook.WAIT_BUDGET = 0.3
        buildq.POLL_INTERVAL = 0.1
        mk = lambda tab, sid, uid: {"tool_name": "mcp__xcode__BuildProject", "cwd": self.tmp.name,  # noqa: E731
                                    "tool_input": {"tabIdentifier": tab}, "session_id": sid, "tool_use_id": uid}
        self.assertIsNone(self.call("pre", mk("w0", "s0", "u0")))
        r = self.call("pre", mk("w1", "s1", "u1"))
        tid = int(r["hookSpecificOutput"]["permissionDecisionReason"].split(" wait ")[1].split("`")[0])
        self.call("post", mk("w0", "s0", "u0"))
        self.assertEqual(buildq.cmd_wait([str(tid)]), 0)
        # 换了参数的调用：不认领 w1 的预留，也不作废它（可能是另一笔调用的），自己排队
        r = self.call("pre", mk("w2", "s1", "u2"))
        self.assertEqual(r["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.row(tid)["state"], "reserved")
        # w1 的调用回来照样认领
        self.assertIsNone(self.call("pre", mk("w1", "s1", "u3")))
        self.assertEqual((self.row(tid)["state"], self.row(tid)["tool_use_id"]), ("running", "u3"))

    def row(self, tid):
        with buildq.locked_db() as db:
            return db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()

    def test_call_key_covers_full_args(self):
        a = {"tabIdentifier": "w1", "pad": "x" * 400 + "A"}
        self.assertNotEqual(hook.call_key(a), hook.call_key(dict(a, pad="x" * 400 + "B")))
        self.assertEqual(hook.call_key({"b": 1, "a": 2}), hook.call_key({"a": 2, "b": 1}))

    def test_tool_use_id_written_with_admission(self):
        base = {"tool_name": "mcp__xcode__BuildProject", "tool_input": {}, "cwd": self.tmp.name, "session_id": "s1"}
        real = buildq.wait_admitted

        def racy(*a, **k):
            ok = real(*a, **k)
            # 放行之后、pre 返回之前，同会话另一笔调用结束
            self.call("post", dict(base, tool_use_id="OTHER"))
            return ok
        buildq.wait_admitted = racy
        try:
            self.assertIsNone(self.call("pre", dict(base, tool_use_id="A")))
        finally:
            buildq.wait_admitted = real
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 4, "另一笔调用的结束事件不能还掉 A 的名额")
        self.call("post", dict(base, tool_use_id="A"))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 0)

    def test_post_without_call_id(self):
        base = {"tool_name": "mcp__xcode__BuildProject", "cwd": self.tmp.name, "session_id": "s1"}
        self.assertIsNone(self.call("pre", dict(base, tool_input={"tab": "w1"})))
        self.call("post", dict(base, tool_input={"tab": "w1"}, tool_use_id="X"))
        self.call("post", dict(base, tool_input={"tab": "w2"}))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 4, "别的调用（参数不同）结束不能还掉这笔的名额")
        self.call("post", dict(base, tool_input={"tab": "w1"}))
        with buildq.locked_db() as db:
            self.assertEqual(buildq.active_weight(db), 0, "宿主没给调用 ID 时按会话、工具和参数归还")

    def overlap(self, with_ids, b_finishes):
        """A 还在等时，它的工单被别人顺手转成已轮到，同会话、同参数的 B 先认领。返回（A 的钩子输出, A 原来的工单）。"""
        hook.WAIT_BUDGET = 0.3
        buildq.POLL_INTERVAL = 0.1
        base = {"tool_name": "mcp__xcode__BuildProject", "tool_input": {"tabIdentifier": "w1"},
                "cwd": self.tmp.name, "session_id": "s1"}
        a, b = (dict(base, tool_use_id="A"), dict(base, tool_use_id="B")) if with_ids else (base, base)
        real = buildq.wait_admitted
        done = []

        def interleave(tid, *args, **kw):
            if not done:
                done.append(tid)
                with buildq.locked_db() as db:
                    buildq.mark_started(db, tid, "reserved", time.time())
                buildq.wait_admitted = real
                self.assertIsNone(self.call("pre", b))
                if b_finishes:
                    self.call("post", b)
                buildq.wait_admitted = interleave
            return real(tid, *args, **kw)
        buildq.wait_admitted = interleave
        try:
            r = self.call("pre", a)
        finally:
            buildq.wait_admitted = real
        return r, done[0]

    def test_overlapping_same_args_calls_get_own_tickets(self):
        for with_ids in (True, False):
            with self.subTest(with_ids=with_ids):
                with buildq.locked_db() as db:
                    db.execute("DELETE FROM tickets")
                r, first = self.overlap(with_ids, b_finishes=False)
                owner = self.row(first)["tool_use_id"]
                self.assertTrue(owner == "B" if with_ids else owner.startswith(hook.LOCAL_ID_PREFIX), owner)
                self.assertIsNotNone(r, "A 不能借 B 的工单放行")
                new = int(r["hookSpecificOutput"]["permissionDecisionReason"].split(" wait ")[1].split("`")[0])
                self.assertNotEqual(new, first)
                self.assertEqual(self.row(new)["state"], "queued")
                with buildq.locked_db() as db:
                    self.assertEqual(buildq.active_weight(db), 4)

    def test_taken_ticket_finished_before_recheck(self):
        r, first = self.overlap(with_ids=True, b_finishes=True)
        self.assertEqual(self.row(first)["state"], "done")
        self.assertIsNone(r, "B 已经结束，A 重新排队后直接轮到，不能拿着 B 的旧编号被拒")
        with buildq.locked_db() as db:
            mine = db.execute("SELECT * FROM tickets WHERE state='running'").fetchall()
        self.assertEqual([(m["tool_use_id"], m["id"] != first) for m in mine], [("A", True)])

    def test_reservation_from_previous_version_still_claimed(self):
        tool_input = {"tabIdentifier": "w1"}
        with buildq.locked_db() as db:
            tid = buildq.new_ticket(db, hook.mcp_job("mcp__xcode__BuildProject", tool_input), "mcp", time.time(),
                                    session="s1", tool_name="mcp__xcode__BuildProject",
                                    cmd=json.dumps(tool_input, sort_keys=True)[:300])
            buildq.mark_started(db, tid, "reserved", time.time())
        self.assertIsNone(self.call("pre", {"tool_name": "mcp__xcode__BuildProject", "tool_input": tool_input,
                                            "cwd": self.tmp.name, "session_id": "s1", "tool_use_id": "u"}))
        self.assertEqual((self.row(tid)["state"], self.row(tid)["tool_use_id"]), ("running", "u"))

    def test_codex_argv_list_keeps_boundaries(self):
        cwd = self.mkdir("w3")
        call = lambda argv: self.call("pre", {"tool_name": "shell", "cwd": cwd,  # noqa: E731
                                              "tool_input": {"command": argv}})
        self.assertIsNone(call(["/usr/bin/printf", "%s", "; swift build"]), "参数里的文字不是命令")
        r = call(["xcodebuild", "-scheme", "Alpha -list", "build"])
        self.assertEqual(r["hookSpecificOutput"]["permissionDecision"], "deny", "scheme 名里的 -list 不是查询选项")
        r = call(["bash", "-c", "swift build"])
        self.assertEqual(r["hookSpecificOutput"]["permissionDecision"], "deny")
        r = call(["sh", "-c", "--", "swift build"])
        self.assertEqual(r["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_timeout_then_claimed_gets_new_ticket(self):
        hook.WAIT_BUDGET = 0.3
        buildq.POLL_INTERVAL = 0.1
        base = {"tool_name": "mcp__xcode__BuildProject", "tool_input": {"tabIdentifier": "w1"},
                "cwd": self.tmp.name, "session_id": "s1"}
        real = buildq.wait_admitted
        first = []

        def timeout_then_claimed(tid, *args, **kw):
            if first:
                return real(tid, *args, **kw)
            first.append(tid)
            # A 等待超时返回后、重新加锁前：工单被转成已轮到，同参数的 B 认领
            with buildq.locked_db() as db:
                buildq.mark_started(db, tid, "reserved", time.time())
            buildq.wait_admitted = real
            self.assertIsNone(self.call("pre", dict(base, tool_use_id="B")))
            buildq.wait_admitted = timeout_then_claimed
            return False
        buildq.wait_admitted = timeout_then_claimed
        try:
            r = self.call("pre", dict(base, tool_use_id="A"))
        finally:
            buildq.wait_admitted = real
        new = int(r["hookSpecificOutput"]["permissionDecisionReason"].split(" wait ")[1].split("`")[0])
        self.assertNotEqual(new, first[0], "不能把已被 B 认领的工单编号给 A")
        self.assertEqual(self.row(new)["state"], "queued")

    def test_truncated_legacy_key_not_matched(self):
        long_a = {"a": "x" * 400, "tabIdentifier": "w1"}
        long_b = {"a": "x" * 400, "tabIdentifier": "w2"}
        self.assertIsNone(hook.legacy_call_key(long_a))
        with buildq.locked_db() as db:
            tid = buildq.new_ticket(db, hook.mcp_job("mcp__xcode__BuildProject", long_a), "mcp", time.time(),
                                    session="s1", tool_name="mcp__xcode__BuildProject",
                                    cmd=json.dumps(long_a, sort_keys=True)[:300])
            buildq.mark_started(db, tid, "reserved", time.time())
        hook.WAIT_BUDGET = 0.2
        buildq.POLL_INTERVAL = 0.1
        self.call("pre", {"tool_name": "mcp__xcode__BuildProject", "tool_input": long_b,
                          "cwd": self.tmp.name, "session_id": "s1", "tool_use_id": "u"})
        self.assertEqual(self.row(tid)["state"], "reserved", "截断的旧指纹不能拿来认领别的调用")

    def test_hook_errors_fail_open(self):
        os.environ["BUILDQ_HOME"] = "/dev/null/nope"
        r = self.call("pre", {"tool_name": "mcp__xcode__BuildProject", "tool_input": {}})
        self.assertIsNone(r)


class CpuSampleTests(unittest.TestCase):
    def test_real_sample_in_range(self):
        buildq._CPU_LAST = None
        v = buildq.cpu_busy()
        self.assertIsNotNone(v)
        self.assertTrue(0.0 <= v <= 100.0, v)
        # 0.5 秒内再取直接用上次结果，不再等待
        t = time.time()
        self.assertEqual(buildq.cpu_busy(), v)
        self.assertLess(time.time() - t, 0.2)

    def test_failure_returns_none(self):
        real = buildq._cpu_ticks
        buildq._CPU_LAST = None
        def boom():
            raise OSError("x")
        buildq._cpu_ticks = boom
        try:
            self.assertIsNone(buildq.cpu_busy())
        finally:
            buildq._cpu_ticks = real
            buildq._CPU_LAST = None


if __name__ == "__main__":
    unittest.main()

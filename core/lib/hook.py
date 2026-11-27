#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""buildq 的 Claude Code / Codex 钩子。

  hook.py pre    调用前：命令行重任务没包 buildq 就拒绝；MCP 重任务在这里拿名额，最多等 WAIT_BUDGET 秒
  hook.py post   调用后（含失败）：归还 MCP 任务的名额
  hook.py stop   一轮结束：归还这个会话还没还的 MCP 名额（MCP 调用不会跨轮）

两边的钩子输入都是 stdin 一段 JSON（tool_name / tool_input / session_id / tool_use_id / cwd），
拒绝时输出 hookSpecificOutput.permissionDecision=deny。钩子自身出错一律放行，不能因为队列坏了卡住所有会话。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import buildq  # noqa: E402

WAIT_BUDGET = 45
LOCAL_ID_PREFIX = "buildq-local-"     # 宿主没给调用 ID 时自己生成的调用标识
# 提示里写完整路径：Claude Code 会把插件的 bin/ 加进 PATH，Codex 不会。
# 用 abspath 不用 realpath：经插件转发时路径是 <安装目录>/current/lib/hook.py，
# 提示里保留 current 这一层，升级切换版本后提示里的路径仍然有效
BUILDQ = shlex.quote(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "buildq"))

MCP_XCODE = re.compile(r"(^|__)(BuildProject|RunAllTests|RunSomeTests|RunProject)$")
MCP_SIM = re.compile(r"(^|__)(?:Claude_Code_iOS_Simulator|ios[-_]?simulator)__(build|control)$", re.I)


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}, ensure_ascii=False))


def shell_command(tool_input):
    """返回（shell 源码, None）或（None, argv 数组）；都不是返回（None, None）。

    Codex 有时给 ["bash", "-lc", "<命令>"]，第三项按 shell 源码解析；其他数组是直接执行的 argv，
    不能拼成字符串再按 shell 切，否则参数里的「; swift build」会被当成命令，参数边界也会变。
    """
    if not isinstance(tool_input, dict):
        return None, None
    c = tool_input.get("command", tool_input.get("cmd"))
    if isinstance(c, list):
        c = [str(x) for x in c]
        script = buildq.shell_c_script(c)      # 和字符串命令共用 -c / -lc / -ec / -c -- 的解析
        if script is not None:
            return script, None
        return None, c
    return (c, None) if isinstance(c, str) else (None, None)


def mcp_job(tool_name, tool_input):
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    m = MCP_XCODE.search(tool_name)
    if m:
        name = m.group(2)
        if name == "BuildProject":
            return buildq.Job("xcode_mcp_build", buildq.W_FULL, detail="Xcode MCP 编译（一律按全量）")
        if name == "RunProject":
            return buildq.Job("xcode_mcp_run", buildq.W_FULL, detail="Xcode MCP 编译并运行（一律按全量）")
        return buildq.Job("xcode_mcp_test", max(buildq.W_TEST, buildq.W_FULL), detail="Xcode MCP 测试（编译按全量）")
    m = MCP_SIM.search(tool_name)
    if m:
        if m.group(1).lower() == "build":
            return buildq.Job("sim_mcp_build", buildq.W_FULL, detail="模拟器工具编译（按全量）")
        action = tool_input.get("action")
        if action in ("attach", "launch"):
            device = tool_input.get("device") or tool_input.get("udid")
            return buildq.sim_boot_job(device)
    return None


def call_key(tool_input):
    """同一次调用的参数指纹：轮到后重试时按它认领预留，换了设备 / 工程的调用不能拿别人的名额。
    前面是完整参数的 sha256（比较用），后面带参数开头给 status 显示。"""
    text = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
    return "%s %s" % (hashlib.sha256(text.encode("utf-8")).hexdigest(), text[:200])


def legacy_call_key(tool_input):
    """0.1.2 写进工单的参数指纹（参数 JSON 前 300 字）。升级前已轮到的预留，升级后重试还能认领。
    参数超过 300 字时旧指纹是截断的，可能和别的调用相同，不用（返回 None，SQL 里 IN 不会匹配 NULL）。"""
    text = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 300 else None


def agent_pid():
    """沿父进程往上找 claude / codex 进程，用来判断会话还在不在。"""
    pid = os.getppid()
    for _ in range(8):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
        except Exception:
            return None
        if not out:
            return None
        ppid, comm = out.split(None, 1)
        name = os.path.basename(comm).lower()
        if "claude" in name or "codex" in name or re.match(r"^\d+\.\d+\.\d+$", name):
            return pid
        pid = int(ppid)
        if pid <= 1:
            return None
    return None


def claim(db, tid, now, owner, tool_use_id):
    """把已轮到的工单记成这次调用在跑，调用 ID 在同一个事务里写进去。"""
    db.execute("UPDATE tickets SET state='running', started=?, owner_pid=COALESCE(?, owner_pid), tool_use_id=?,"
               " hold_until=CASE WHEN hold>0 THEN ?+hold ELSE NULL END WHERE id=?",
               (now, owner, tool_use_id, now, tid))


def pre(data):
    tool_name = data.get("tool_name") or ""
    tool_input = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()

    cmd, argv = shell_command(tool_input)
    if (cmd is not None or argv) and not tool_name.startswith("mcp__"):
        if cmd is not None:
            found = buildq.classify_shell(cmd, cwd)
        else:
            job = buildq.classify_run(argv, cwd)
            found = [(" ".join(shlex.quote(w) for w in argv), job)] if job else []
        if not found:
            return
        seg, job = found[0]
        deny(
            "全机编译队列（buildq）：这条命令含重任务「%s」，权重 %d，需要排队后执行，以免多个会话同时编译把 CPU 打满。\n"
            "改法：把重任务那一段写成 `%s run -- %s`（命令其他部分不变），并用后台方式运行"
            "（Claude Code 用 run_in_background: true；Codex 用后台执行）。轮到后自动开始，退出码与原命令一致。\n"
            "不要绕过队列（改用绝对路径、xcrun 包一层、写进脚本都算绕过）。看队列：`%s status`。"
            % (job.detail, job.weight, BUILDQ, seg, BUILDQ))
        return

    job = mcp_job(tool_name, tool_input)
    if job is None:
        return
    session = data.get("session_id")
    # 每次调用一个标识，写进工单的 tool_use_id：认领、确认归属、结束时归还都靠它。
    # 宿主没给调用 ID 时自己生成一个，结束事件再按参数找回来（见 post）
    call_id = data.get("tool_use_id") or LOCAL_ID_PREFIX + uuid.uuid4().hex
    owner = agent_pid()
    key = call_key(tool_input)
    deadline = time.time() + WAIT_BUDGET
    while True:
        now = time.time()
        with buildq.locked_db() as db:
            buildq.cleanup(db, now)
            # 轮到后重试：认领同会话、同工具、同参数的预留。参数不同的预留不动，可能是另一笔调用的，
            # 真没人要了会在 RESERVE_TTL 后过期
            mine = db.execute("SELECT id FROM tickets WHERE state='reserved' AND source='mcp' AND session IS ?"
                              " AND tool_name=? AND cmd IN (?, ?) ORDER BY id LIMIT 1",
                              (session, tool_name, key, legacy_call_key(tool_input))).fetchone()
            if mine:
                claim(db, mine["id"], now, owner, call_id)
                return
            tid = buildq.new_ticket(db, job, "mcp", now, owner_pid=owner, session=session, tool_name=tool_name,
                                    cwd=cwd, cmd=key)
        result = buildq.wait_admitted(tid, "running", deadline=deadline, owner_pid=owner, quiet=True,
                                      tool_use_id=call_id)
        if result is True:
            return
        if result is buildq.TAKEN:
            # 工单被同会话另一笔同参数的调用认领了：这笔重新排一张（过了等待时限也要排，拒绝提示里给的是新编号）
            continue
        taken = False
        with buildq.locked_db() as db:
            row = db.execute("SELECT state, tool_use_id FROM tickets WHERE id=?", (tid,)).fetchone()
            if row and row["state"] == "reserved":
                # 等待期间被别人顺手转成了「已轮到」：直接用
                claim(db, tid, time.time(), owner, call_id)
                return
            if row and row["tool_use_id"] not in (None, call_id):
                # 等待超时后、这次加锁前，工单被同会话另一笔同参数的调用认领了：不能把它的编号给出去
                taken = True
            else:
                pos = buildq.queue_position(db, tid)
                ok, why = buildq.try_admit(db, tid, time.time())
        if taken:
            continue
        break
    deny(
        "全机编译队列（buildq）：这次调用是重任务「%s」，权重 %d。已等 %d 秒仍未轮到（排第 %s 位，%s）。\n"
        "请用后台方式运行 `%s wait %d`（Claude Code 用 run_in_background: true），它在轮到时以退出码 0 返回；"
        "返回后 %d 分钟内重新发起这次调用即可直接执行。需在 %d 秒内开始等待，否则排队作废。看队列：`%s status`。"
        % (job.detail, job.weight, WAIT_BUDGET, pos or "?", why, BUILDQ, tid,
           buildq.RESERVE_TTL // 60, buildq.HEARTBEAT_TTL, BUILDQ))


def finish_rows(db, rows, now):
    for r in rows:
        if r["hold_until"] and r["hold_until"] > now:
            db.execute("UPDATE tickets SET finished=? WHERE id=?", (now, r["id"]))
        else:
            db.execute("UPDATE tickets SET finished=?, state='done' WHERE id=?", (now, r["id"]))


def post(data):
    tool_name = data.get("tool_name") or ""
    if not (MCP_XCODE.search(tool_name) or MCP_SIM.search(tool_name)):
        return
    now = time.time()
    with buildq.locked_db() as db:
        if data.get("tool_use_id"):
            # 带调用 ID 的结束事件只认这个 ID：同会话另一笔调用（比如模拟器 tap）结束，不能把开机那笔标成结束
            rows = db.execute("SELECT * FROM tickets WHERE state='running' AND source='mcp' AND finished IS NULL"
                              " AND tool_use_id=?", (data["tool_use_id"],)).fetchall()
        else:
            # 宿主没给调用 ID：只认同样没给 ID 的调用，并且参数要相同。同会话的 tap 这类不排队的调用结束，
            # 参数和开机那笔不同，不会把它标成结束
            tool_input = data.get("tool_input") or {}
            rows = db.execute("SELECT * FROM tickets WHERE state='running' AND source='mcp' AND finished IS NULL"
                              " AND session IS ? AND tool_name=? AND (tool_use_id IS NULL OR tool_use_id LIKE ?)"
                              " AND cmd IN (?, ?) ORDER BY id LIMIT 1",
                              (data.get("session_id"), tool_name, LOCAL_ID_PREFIX + "%",
                               call_key(tool_input), legacy_call_key(tool_input))).fetchall()
        finish_rows(db, rows, now)


def stop(data):
    session = data.get("session_id")
    if not session:
        return
    now = time.time()
    with buildq.locked_db() as db:
        rows = db.execute("SELECT * FROM tickets WHERE state='running' AND source='mcp' AND finished IS NULL"
                          " AND session=?", (session,)).fetchall()
        finish_rows(db, rows, now)


def debug_log(mode, data):
    """状态目录里有 debug-hook 文件时，记下每次钩子收到的事件和工具名（不记参数），排查用。"""
    flag = os.path.join(buildq.home(), "debug-hook")
    if not os.path.exists(flag):
        return
    with open(os.path.join(buildq.home(), "debug-hook.log"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "mode": mode, "event": data.get("hook_event_name"),
                            "tool_name": data.get("tool_name"),
                            "input_keys": sorted((data.get("tool_input") or {}).keys())
                            if isinstance(data.get("tool_input"), dict) else None},
                           ensure_ascii=False) + "\n")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        debug_log(mode, data)
        {"pre": pre, "post": post, "stop": stop}[mode](data)
    except Exception as e:  # 钩子出错一律放行
        print("[buildq hook] %s 出错，已放行：%r" % (mode, e), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

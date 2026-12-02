#!/usr/bin/env python3
# wash 作业控制「PTY-only 边界」端到端用例（进程级断言 + 逐字节文本对齐）。
#
# docs/compatibility.md 登记的 PTY-only 例外（stopped 状态、后台独立进程组、
# fg 的 tcsetpgrp 前台交接）声称由 `tests/e2e/` PTY 套件验证。本文件即为该
# 覆盖：每条用例都在 MSYS2 bash 5.3（唯一 oracle）与 wash 上各跑一遍，断言
#   1) 真实进程状态（WIFEXITED/WEXITSTATUS、WIFSIGNALED/WTERMSIG、TIMEOUT 三态）
#      一致——超时 / 信号致死绝不当成 PASS；
#   2) 会话存活（alive_after）——错误的 fg 不得杀死 shell；
#   3) 结构化输出行逐字节对齐：先做「有原则的归一化」（剥 ANSI、CRLF→LF、
#      剥 shell 提示符前缀、剥 stderr 的 shell 名前缀、把 `[N] <pid>` 通报行
#      的 pid 归一成占位符），再对整条**输出行序列**做逐字节相等比较，
#      而不是 `in text` 子串弱断言。
#
# 运行（必须在 MSYS2 bash -lc 内，禁止 Git Bash 跨运行时 spawn oracle）：
#   MSYSTEM=MSYS /d/msys2/usr/bin/bash.exe -lc \
#     'cd /d/project/WorkBuddy/wash && python3 tests/e2e/job_control_e2e.py'
#
# 退出码：全部通过 0；有 FAIL 则 1（FAIL 为真实断言结果，不 skip / 不 xfail）。

import os
import re
import sys
import tempfile

# 导入同目录 helper 时不要生成 tests/e2e/__pycache__/（仓库内不留垃圾）。
sys.dont_write_bytecode = True

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

from proc_assert import base_env, run_pty, compare  # noqa: E402
from ansi_screen import strip_ansi  # noqa: E402

WASH = os.path.normpath(
    os.path.join(_HERE, "..", "..", "target", "debug", "wash.exe"))
BASH = "/usr/bin/bash.exe"

ORACLE_ARGV = [BASH, "--noprofile", "--norc", "-i"]
WASH_ARGV = [WASH, "-i"]

# 提示符：bash 默认 `\s-\v\$ `（如 `bash-5.3$ `），wash 为 `wash$ `。
# 只用于丢弃「按键回显 / 提示符重绘」行，不参与输出行内容比较。
PROMPT_RE = re.compile(r"^(?:bash[^$\n]*\$|wash\$)\s?")
# 后台作业启动通报行 `[1] 1897`：pid 两侧运行必然不同，归一为占位符。
JOB_PID_LINE_RE = re.compile(r"^(\[\d+\]) (\d+)$")
# jobs 视图行 `[1]+  Running ...`（marker + 两个空格 + 状态），用于区分
# 「作业表条目」与 `[N] <pid>` 通报行。
JOB_STATE_LINE_RE = re.compile(r"^\[\d+\][+\- ] {2}\S")
# stderr 诊断的 shell 名前缀：oracle `bash: ...`、wash `wash: ...`。
SHELL_NAME_RE = re.compile(r"^(?:bash|wash): ")


def normalize_output_lines(text, commands=()):
    """把 pty 合并流归一成「独立输出行」列表（逐字节可比的序列）。

    归一化步骤（两侧完全一致，无一方特判）：
      1. 剥 ANSI / CSI / OSC；
      2. `\\r\\n` 与 `\\r` 统一成 `\\n`，逐行 strip；
      3. 丢弃空行与「提示符 + 按键回显 / 重绘」行（这些不是命令输出）；
      4. 丢弃「无提示符的裸命令回显」行——测试驱动一次性写整行命令，tty 行
         规程有时在提示符打印前就回显，出现不带前缀的 `jobs` / `exit 0`，
         这是 harness 伪影（两侧时序不同），不是 shell 输出；
      5. 剥 stderr 诊断的 shell 名前缀（`bash: ` / `wash: `）；
      6. `[N] <pid>` 通报行的 pid 换为 `<PID>`（pid 是运行时值，非语义）；
      7. 丢弃 bash 交互式退出时打印的独立一行 `exit`（shell 特有的结束回显）。
    余下行的内容逐字节保留，不做任何子串 / 模糊匹配。
    """
    s = strip_ansi(text).replace("\r\n", "\n").replace("\r", "\n")
    echo_set = set(commands)
    lines = []
    for raw in s.split("\n"):
        ln = raw.strip()
        if not ln:
            continue
        if PROMPT_RE.match(ln):
            continue
        if ln in echo_set:
            continue
        ln = SHELL_NAME_RE.sub("", ln)
        m = JOB_PID_LINE_RE.match(ln)
        if m:
            ln = "%s <PID>" % m.group(1)
        if ln == "exit":
            continue
        lines.append(ln)
    return lines


def job_state_lines(lines):
    """只取 jobs 视图行（`[N]+  State ...`），不含 `[N] <pid>` 通报行。"""
    return [ln for ln in lines if JOB_STATE_LINE_RE.match(ln)]


# ---------------------------------------------------------------------------
# 用例定义
#
# 每条都用「慢作业 + 明确收尾」：stopped 作业后续用 fg/bg 续跑并 reap，
# Running 作业用 wait 收尸，绝不留下挂死的 SIGSTOP 进程。
# 说明：不用 Ctrl-Z（受 cooked/raw 时序影响，oracle 侧会 flake），改用确定性的
#       `kill -STOP %1`（bash 按 jobspec 投递到作业进程组，wash 按 jobspec
#       解析成真实 pid 投递）——两侧输入文本完全相同。
# ---------------------------------------------------------------------------


def build_cases():
    cases = []

    def add(**kw):
        cases.append(kw)

    # 1) 后台作业建立：jobs 时 sleep 仍在跑，显示 Running 且带尾部 ` &`。
    add(
        name="background job: jobs shows [1]+ Running sleep N &",
        steps=[
            ("sleep 8 &\r", 0.9),
            ("jobs\r", 0.7),
            ("kill -9 %1\r", 0.8),    # 收尾：长 sleep 保证此时仍活着，无 Done 通报
            ("exit 0\r", 0.7),
        ],
        timeout=9.0,
        expect_lines=["[1]+  Running                    sleep 8 &"],
        note="oracle PTY 后台作业 jobs 文本；kill -9 收尸，无残留",
    )

    # 2) stopped 状态：SIGSTOP 后 jobs 显示 Stopped（非交互 -c 下不显示，
    #    正是 PTY-only 边界）。以 fg 续跑完成收尾。
    add(
        name="stopped job: SIGSTOP then jobs shows [1]+ Stopped",
        steps=[
            ("sleep 5 &\r", 0.9),
            ("kill -STOP %1\r", 0.9),
            ("jobs\r", 0.7),
            ("fg %1\r", 3.0),          # 收尾：fg 续跑并 reap（同时覆盖 fg 路径）
            ("exit 0\r", 0.7),
        ],
        timeout=12.0,
        expect_lines=["[1]+  Stopped                    sleep 5"],
        note="PTY-only：交互下 Stopped 可观测；fg 续跑收尾",
    )

    # 3) fg 前台交接：stopped 作业 fg → tcsetpgrp 交还终端 + SIGCONT 续跑 +
    #    wait 收尸 + 恢复 shell 前台组。断言双方最终进程状态 WIFEXITED rc=0，
    #    stdout 回显命令文本一致，且 fg 后作业表为空。
    add(
        name="fg handoff: stopped job resumes to EXIT(0), shell survives",
        steps=[
            ("sleep 5 &\r", 0.9),
            ("kill -STOP %1\r", 0.9),
            ("fg %1\r", 3.0),
            ("jobs\r", 0.7),           # fg 后作业表应为空
            ("exit 0\r", 0.7),
        ],
        timeout=12.0,
        expect_rc=0,
        expect_alive={2: True, 3: True},
        expect_lines=["sleep 5"],      # fg 回显命令文本（独立输出行）
        expect_no_job_lines=True,
        note="tcsetpgrp 前台交接 + SIGCONT + wait 收尸；双方 EXIT(0) 非超时/非信号",
    )

    # 4) fg 无任务错误路径：双方 stderr 归一后逐字节一致，fg 命令 rc=1，
    #    shell 不退出（后续 echo 仍执行）。
    add(
        name="fg %99: error rc=1 on stderr, shell stays alive",
        steps=[
            ("fg %99; echo RC=$?\r", 1.0),
            ("echo ALIVE\r", 0.8),
            ("exit 0\r", 0.7),
        ],
        timeout=7.0,
        expect_alive={0: True, 1: True},
        expect_lines=["fg: %99: no such job", "RC=1", "ALIVE"],
        note="错误诊断剥 bash:/wash: 前缀后逐字节对齐；rc=1 且 shell 存活",
    )

    # 6) 后台作业完成通报（PTY-only 边界的另一半）：作业在提示符空闲期结束，
    #    下一条命令提交时 bash 在提示符前通报一次 `[N]+  Done ...`（无尾部 &），
    #    通报后 jobs 表清空。用 echo 作触发命令、jobs 作清空验证。
    add(
        name="async Done notification: finished bg job reported once, jobs cleared",
        steps=[
            ("sleep 0.2 &\r", 0.7),
            ("echo MARK\r", 0.6),
            ("jobs\r", 0.5),
            ("exit 0\r", 0.5),
        ],
        timeout=8.0,
        expect_lines=["[1]+  Done                       sleep 0.2", "MARK"],
        expect_job_line_count=1,
        note="PTY-only：空闲期结束的后台作业在下一条命令前通报一次；jobs 表清空",
    )

    # 7) 非零退出的通报形态（按 JobInfo.status 区分）。
    add(
        name="notification shape: Exit 7",
        steps=[
            ("bash -c 'exit 7' &\r", 0.8),
            ("echo MARK\r", 0.7),
            ("jobs\r", 0.5),
            ("exit 0\r", 0.5),
        ],
        timeout=8.0,
        expect_lines=["[1]+  Exit 7                     bash -c 'exit 7'"],
        expect_job_line_count=1,
        note="非零退出按 JobInfo.status 渲染 Exit 7（无尾部 &）",
    )

    # 8) 信号终止的通报形态。
    add(
        name="notification shape: Terminated",
        steps=[
            ("sleep 8 &\r", 0.8),
            ("kill -TERM %%\r", 0.8),
            ("echo MARK\r", 0.7),
            ("jobs\r", 0.5),
            ("exit 0\r", 0.5),
        ],
        timeout=8.0,
        expect_lines=["[1]+  Terminated                 sleep 8"],
        expect_job_line_count=1,
        note="128+sig 按 JobInfo.status 渲染 Terminated",
    )

    # 5) bg 续跑：stopped 作业 bg → 转后台 Running，双方文本一致。
    add(
        name="bg resume: stopped job becomes background Running",
        steps=[
            ("sleep 8 &\r", 0.9),
            ("kill -STOP %1\r", 0.9),
            ("jobs\r", 0.7),
            ("bg %1\r", 0.8),
            ("jobs\r", 0.7),
            ("kill -9 %1\r", 0.8),     # 收尾：长 sleep 保证此时仍活着，无 Done 通报
            ("exit 0\r", 0.7),
        ],
        timeout=12.0,
        expect_lines=[
            "[1]+  Stopped                    sleep 8",
            "[1]+ sleep 8 &",
            "[1]+  Running                    sleep 8 &",
        ],
        note="bg 续跑转 Running；kill -9 收尸，无残留",
    )
    return cases


# ---------------------------------------------------------------------------
# 执行与断言
# ---------------------------------------------------------------------------


def evaluate(case):
    env_o = base_env(tempfile.mkdtemp(prefix="wash_e2e_jc_oracle_"))
    env_w = base_env(tempfile.mkdtemp(prefix="wash_e2e_jc_subject_"))
    steps = case["steps"]
    timeout = case.get("timeout", 10.0)
    o = run_pty(ORACLE_ARGV, steps, env_o, timeout=timeout)
    w = run_pty(WASH_ARGV, steps, env_w, timeout=timeout)

    echo_commands = tuple(s.rstrip("\r") for s, _ in steps)
    o_lines = normalize_output_lines(o.text, echo_commands)
    w_lines = normalize_output_lines(w.text, echo_commands)

    checks = []

    # 1) 进程状态三元组（WIFEXITED rc / WIFSIGNALED sig / TIMEOUT）必须与 oracle 一致。
    ok, detail = compare(o, w)
    checks.append(("进程状态与 oracle 一致", ok, detail))

    # 2) wash 必须自行正常退出（非超时 / 非信号致死）。
    checks.append((
        "wash 自行终止且正常退出（非超时/非信号致死）",
        (not w.timed_out) and w.exited_normally,
        w.describe(),
    ))

    # 3) 显式 rc 期望（fg 交接成功必须 rc=0）。
    if "expect_rc" in case:
        checks.append((
            "oracle 与 wash 均 WIFEXITED rc=%d" % case["expect_rc"],
            o.exited_normally and w.exited_normally
            and o.rc == case["expect_rc"] and w.rc == case["expect_rc"],
            "oracle=%s wash=%s" % (o.describe(), w.describe()),
        ))

    # 4) 会话存活（进程级，不看屏幕文本）。
    for i, expected in case.get("expect_alive", {}).items():
        actual = w.alive_after[i] if i < len(w.alive_after) else None
        checks.append((
            "wash.alive_after[%d] == %s" % (i, expected),
            actual == expected,
            "actual=%s (alive_after=%s)" % (actual, w.alive_after),
        ))

    # 5) 核心文本判据：两侧「独立输出行序列」逐字节相等（不是子串 `in text`）。
    checks.append((
        "stdout/stderr 独立输出行序列逐字节对齐（oracle == wash）",
        o_lines == w_lines,
        "oracle=%r wash=%r" % (o_lines, w_lines),
    ))

    # 6) 期望输出行必须作为独立行出现（且已通过上面的双向逐字节对齐）。
    for line in case.get("expect_lines", []):
        checks.append((
            "独立输出行 %r（oracle 与 wash 均逐字节命中）" % line,
            (line in o_lines) and (line in w_lines),
            "oracle=%s wash=%s" % (line in o_lines, line in w_lines),
        ))

    # 7) fg 之后作业表为空。
    if case.get("expect_no_job_lines"):
        checks.append((
            "fg 后双方作业表为空（无 `[N]` 作业视图行）",
            not job_state_lines(o_lines) and not job_state_lines(w_lines),
            "oracle=%r wash=%r" % (
                job_state_lines(o_lines), job_state_lines(w_lines)),
        ))

    # 8) 通报行计数：Done 通报恰好一次，jobs 视图无额外作业行（表已清空）。
    if "expect_job_line_count" in case:
        want = case["expect_job_line_count"]
        o_jobs = job_state_lines(o_lines)
        w_jobs = job_state_lines(w_lines)
        checks.append((
            "双方各有且仅有 %d 条作业视图/通报行（通报一次、jobs 已清空）" % want,
            len(o_jobs) == want and len(w_jobs) == want,
            "oracle=%r wash=%r" % (o_jobs, w_jobs),
        ))

    return o, w, o_lines, w_lines, checks


def main():
    if not os.path.exists(WASH):
        print("FATAL: wash binary not found at %s; build first." % WASH,
              file=sys.stderr)
        return 2

    cases = build_cases()
    results = []
    for case in cases:
        name = case["name"]
        try:
            o, w, o_lines, w_lines, checks = evaluate(case)
        except Exception as e:  # noqa: BLE001
            print("ERROR [%s]: %s" % (name, e))
            results.append(False)
            continue

        passed = all(c[1] for c in checks)
        print("[%s] %s" % ("PASS" if passed else "FAIL", name))
        print("    oracle(bash) : %-12s timed_out=%s alive_after=%s"
              % (o.describe(), o.timed_out, o.alive_after))
        print("    subject(wash): %-12s timed_out=%s alive_after=%s"
              % (w.describe(), w.timed_out, w.alive_after))
        print("    oracle lines : %r" % o_lines)
        print("    wash   lines : %r" % w_lines)
        for label, ok, detail in checks:
            print("      - %s %s  | %s" % ("ok " if ok else "NO ", label, detail))
        print("    note: %s" % case.get("note", ""))
        print()
        results.append(passed)

    passed = sum(1 for r in results if r)
    total = len(results)
    print("SUMMARY: %d/%d cases passed" % (passed, total))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

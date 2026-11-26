#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""batchcc —— 接入 GNU Make 4.3 管道 jobserver 的批编译助手。

工作模型（与 GNU make 手册 "POSIX Jobserver Interaction" 一致）
------------------------------------------------------------------
1. Make 4.3 创建管道 jobserver，并把 ``--jobserver-auth=R,W`` 放进
   ``MAKEFLAGS``。但它给管道 fd 设置了 ``O_CLOEXEC``，且只对被判定为
   “递归”的配方行（``+`` 前缀，或命令行含 ``$(MAKE)``）调用
   ``fd_inherit()``。因此调用本助手的 make 配方**必须**写成（见
   sample/Makefile）::

       batch-xxx:
       	+python3 tools/batchcc.py --group xxx -- src1.c src2.c ...

   否则本进程能在 MAKEFLAGS 里看到 fd 号，却会拿到 EBADF。

2. Make 为每条启动的命令预留了 **1 个隐式名额（implicit token）**。
   所以即使管道已空 / jobserver 不可用，本助手也始终可以直接运行
   1 个 GCC，而无需从管道读令牌 —— 这就是“令牌用完时，每批仍能用
   make 已分给它的名额开工”。

3. 想让批内更多文件并行编译时，每多开 1 个 GCC，就从读端非阻塞地
   读取 1 个字节作为“借用令牌”。

4. 某个 GCC 退出并被 ``waitpid`` 回收后，才把**当初读到的同一个字节**
   原样写回写端；编译失败、被信号中断、助手自身异常时也保证归还。
   隐式名额对应的令牌**绝不**由本助手写回（它属于 make）。

5. 任意时刻：运行中的 GCC 数 = 隐式 GCC(≤1) + 已借未还令牌数，而全
   机构的名额总数就是 ``-j``，故整个构建的 GCC 并发数不会超过 ``-j``。

本文件既可作为 CLI 被 Makefile/Flask 调用，也可被测试直接 import。
"""

from __future__ import annotations

# 进程一起手就接管 SIGINT/SIGTERM。Python 解释器启动 + 模块导入要几十毫秒，
# 若这期间到达的 SIGTERM 仍按默认动作处理，进程会立刻死掉、连 summary 都
# 来不及写（实测启动后 0–50ms 被取消会 rc=-15）。这里紧跟 ``import signal``
# 就安装一个最早的守卫：仅累积信号，不抛异常；等 CancelGuard 装好后把已
# 累积的信号转交过去，由正常取消流程决定退出码。
import signal as _signal_early

_EARLY_SIGNUMS: list[int] = []


def _early_on_cancel(signum, _frame):  # noqa: ANN001
    _EARLY_SIGNUMS.append(signum)


_EARLY_HANDLERS: dict[int, object] = {}
if __name__ == "__main__":
    # 仅作为 CLI 进程运行时抢占早到信号；被 import 时不得改动宿主进程。
    for _sig in (_signal_early.SIGINT, _signal_early.SIGTERM):
        try:
            _EARLY_HANDLERS[_sig] = _signal_early.signal(_sig, _early_on_cancel)
        except (ValueError, OSError):
            pass

import argparse
import errno
import fcntl
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

# GNU make 4.3 在管道里放的令牌字节通常是 '+'，但协议要求原样借还，
# 不能假设所有令牌都相同（手册明确警告 different characters）。
_AUTH_RE = re.compile(r"--jobserver-auth=(\d+),(\d+)")
# 兼容更老的 --jobserver-fds=R,W 写法。
_FDS_RE = re.compile(r"--jobserver-fds=(\d+),(\d+)")


class JobserverUnavailable(Exception):
    """MAKEFLAGS 声称有 jobserver，但 fd 不可用（典型：配方漏了 '+'）。"""


class Jobserver:
    """对 GNU make 管道 jobserver 的极简客户端封装。

    读端在 Make 4.3(Linux/HAVE_PSELECT) 下实际是 O_NONBLOCK 的；
    为兼容手册描述的 blocking 版本，读取前先 select(0 超时)，并额外
    捕获 EAGAIN。我们**不**修改 fd 的 O_NONBLOCK —— 该状态属于内核
    “打开文件描述”，与父 make 共享，乱改会影响 make 自身的事件循环。
    """

    def __init__(self, rfd: int, wfd: int, source: str):
        self.r = rfd
        self.w = wfd
        self.source = source
        self.broken = False

    # ---------- 构造 / 解析 ----------
    @staticmethod
    def _fd_ok(fd: int) -> bool:
        try:
            fcntl.fcntl(fd, fcntl.F_GETFD)
            return True
        except OSError:
            return False

    @classmethod
    def from_makeflags(
        cls, makeflags: Optional[str] = None, explicit: Optional[str] = None
    ) -> tuple[Optional["Jobserver"], Optional[str]]:
        """返回 (jobserver, warning)。

        找不到 auth 时返回 (None, None)：视为“不在 make jobserver 下”，
        退化为只用隐式名额（串行），这本身仍是合法且安全的。
        找到 auth 但 fd 已关闭时返回 (None, warning)：对应手册说的
        “调用方没用 '+' 标记递归配方”，调用者应把警告展示给用户。
        """
        if explicit:
            m = re.match(r"^\s*(\d+)\s*,\s*(\d+)\s*$", explicit)
            if not m:
                return None, f"无法解析 --jobserver-auth={explicit!r}（应为 R,W）"
            rfd, wfd = int(m.group(1)), int(m.group(2))
            source = "cli"
        else:
            flags = makeflags if makeflags is not None else os.environ.get("MAKEFLAGS", "")
            if not flags:
                return None, None
            m = _AUTH_RE.search(flags) or _FDS_RE.search(flags)
            if not m:
                # 可能是 4.4 风格的 fifo:PATH / Windows 命名信号量，本演练不支持。
                if "--jobserver-auth=fifo:" in flags:
                    return None, "检测到 fifo 风格 jobserver；本助手按题目要求只支持 Make 4.3 管道风格"
                return None, None
            rfd, wfd = int(m.group(1)), int(m.group(2))
            source = "MAKEFLAGS"

        if not cls._fd_ok(rfd) or not cls._fd_ok(wfd):
            return None, (
                f"{source} 给出 --jobserver-auth={rfd},{wfd}，但 fd 已关闭；"
                "GNU Make 4.3 默认对 jobserver fd 设置 O_CLOEXEC，"
                "请在调用 batchcc 的配方行加 '+' 前缀"
            )

        js = cls(rfd, wfd, source)
        # 我们自己 spawn GCC 时绝不能把管道 fd 带过去（subprocess 默认
        # close_fds=True 已会关闭；这里再给本进程持有的副本加 CLOEXEC，
        # 双保险）。FD_CLOEXEC 是本进程 fd 表项属性，不影响父 make。
        for fd in (rfd, wfd):
            try:
                fl = fcntl.fcntl(fd, fcntl.F_GETFD)
                fcntl.fcntl(fd, fcntl.F_SETFD, fl | fcntl.FD_CLOEXEC)
            except OSError:
                pass
        return js, None

    # ---------- 令牌借 / 还 ----------
    def try_acquire(self) -> Optional[bytes]:
        """非阻塞借 1 个令牌；管道空闲（暂无空闲名额）时返回 None。"""
        if self.broken:
            return None
        try:
            ready, _, _ = select.select([self.r], [], [], 0)
        except (OSError, ValueError):
            self.broken = True
            return None
        if not ready:
            return None
        try:
            token = os.read(self.r, 1)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                # select 可读后被父 make 抢走了令牌 —— 正常竞争。
                return None
            self.broken = True
            return None
        if token == b"":
            # 写端全部关闭，理论上构建结束时才会发生。
            self.broken = True
            return None
        return token

    def release(self, token: bytes) -> bool:
        """把借到的*同一个*令牌字节写回管道。返回是否成功。

        写端与父 make 共享，正常情况下绝不会满（管道里最多就是 ``-j``
        个字节）；但若短暂 ``EAGAIN``（容量异常 / 被设为非阻塞），我们
        短暂重试而不是直接丢弃，避免“少还”触发 make 的 INTERNAL 校验。
        ``EINTR``（取消信号打断 write）同样重试。
        """
        if self.w < 0:
            return False
        deadline = time.monotonic() + 2.0
        while True:
            try:
                written = os.write(self.w, token)
                return written == len(token)
            except InterruptedError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.002)
                    continue
                return False


def makeflags_dry_run(makeflags: Optional[str] = None) -> bool:
    """按手册建议识别 MAKEFLAGS 首段短选项束里的 n（make -n）。"""
    flags = makeflags if makeflags is not None else os.environ.get("MAKEFLAGS", "")
    if not flags:
        return False
    stripped = flags.lstrip()
    first_word = stripped.split()[0] if stripped.split() else ""
    # 首词若不含 '-' 前缀，就是短选项束（如 "wn"）。
    if first_word and not first_word.startswith("-") and "n" in first_word:
        return True
    return bool(re.search(r"(?:^|\s)(?:-[A-Za-z]*n|--dry-run|--just-print)\b", flags))


class Reporter:
    """向构建日志打印人类可读行，并向 JSONL 事件文件追加结构化事件。"""

    def __init__(self, group: str, event_log: Optional[Path] = None):
        self.group = group
        self.event_log = Path(event_log) if event_log else None
        if self.event_log:
            self.event_log.parent.mkdir(parents=True, exist_ok=True)

    def log(self, message: str) -> None:
        print(f"[batchcc:{self.group}] {message}", flush=True)

    def event(self, etype: str, **fields) -> None:
        record = {"ts": round(time.time(), 6), "type": etype, "group": self.group}
        record.update(fields)
        if self.event_log:
            try:
                line = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
                # O_APPEND：两个批目标是不同进程，各自单行小写入，追加不会互相覆盖。
                fd = os.open(str(self.event_log), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                try:
                    os.write(fd, line.encode("utf-8"))
                finally:
                    os.close(fd)
            except OSError:
                # 事件记录失败不能影响编译 / 令牌归还主流程。
                pass


class _TokenLease:
    """一次 jobserver 令牌借用的租约。

    每个租约绑定“借到的原始字节”，并保证 ``release`` 最多成功执行一次：
    即使取消清理、spawn 失败、重复信号等多条路径同时走到，也不会重复
    写回（多还）或漏还（少还）。``pid`` 为 None 表示令牌已借到但还没有
    对应 GCC 开工 —— 取消时这类“没用上的令牌”必须原样归还。
    """

    __slots__ = ("token", "pid", "released", "acquired_at")

    def __init__(self, token: bytes):
        self.token = token
        self.pid: Optional[int] = None
        self.released = False
        self.acquired_at = time.monotonic()


class _SignalState:
    """取消信号共享状态。

    信号处理器只调用 :meth:`note` 记录信号，**绝不**抛异常：
    * 处理函数运行在任意字节码边界，抛异常会把 ``Popen`` / ``waitpid`` /
      令牌归还等关键区打断，正是“提前退出、GCC 还在跑”的根因；
    * 清理期间再次收到 SIGTERM 也只记录，清理流程会完整走完。
    """

    def __init__(self) -> None:
        self.signum = 0
        self.signals: list[int] = []
        self.cleaning = False

    def note(self, signum: int) -> None:
        self.signals.append(signum)
        if self.signum == 0:
            self.signum = signum


class CancelGuard:
    """尽早安装的取消信号守卫：只置标志，不自唤醒管道之外做任何事。

    ``main()`` 在解析参数前就 ``install()``，把“进程已启动、但还没开始
    编译”的窗口也纳入取消语义：此时收到 SIGTERM 不再被默认动作直接杀死，
    而是记录后由 ``compile_batch`` 收尾并以 ``128+signum`` 退出。

    信号处理器**绝不**抛异常：它可能运行在 ``Popen`` / ``waitpid`` /
    令牌写回等关键字节码之间，抛异常正是“提前退出、GCC 还在跑”的根因。
    清理期间重复收到 SIGTERM 也只追加记录，清理流程会完整走完。
    """

    def __init__(self) -> None:
        self.state = _SignalState()
        self.wake_r = -1
        self.wake_w = -1
        self._old_handlers: dict[int, object] = {}
        self._old_wakeup_fd = -1
        self.installed = False
        # 导入期最早期守卫已经收下的信号（若有）。
        if _EARLY_SIGNUMS:
            for signum in _EARLY_SIGNUMS:
                self.state.note(signum)
            _EARLY_SIGNUMS.clear()

    def install(self) -> None:
        if self.installed or not threading_current_is_main():
            return
        self.wake_r, self.wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            self._old_wakeup_fd = signal.set_wakeup_fd(self.wake_w)
        except (ValueError, OSError):
            self._old_wakeup_fd = -1

        def _on_cancel(signum, _frame):  # noqa: ANN001
            self.state.note(signum)

        def _on_child(_signum, _frame):  # noqa: ANN001
            # wakeup fd 已由解释器写入；这里无需做事。
            return

        for sig, handler in (
            (signal.SIGINT, _on_cancel),
            (signal.SIGTERM, _on_cancel),
            (signal.SIGCHLD, _on_child),
        ):
            try:
                self._old_handlers[sig] = signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        self.installed = True

    def drain(self) -> None:
        if self.wake_r < 0:
            return
        while True:
            try:
                if not os.read(self.wake_r, 4096):
                    return
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return

    def wait(self, timeout: float) -> None:
        if self.wake_r < 0:
            time.sleep(timeout)
            return
        try:
            select.select([self.wake_r], [], [], timeout)
        except InterruptedError:
            pass
        except (OSError, ValueError):
            time.sleep(min(timeout, 0.05))
        self.drain()

    def restore(self) -> None:
        if not self.installed:
            return
        # 被取消时先屏蔽 SIGINT/SIGTERM 再恢复默认处置：清理完成到进程
        # 退出之间若再来一个 SIGTERM，默认动作会改成“被信号杀死”，
        # 覆盖我们想要的确定 128+signum 退出码。屏蔽后信号保持 pending，
        # 进程退出时丢弃。
        if self.state.signum:
            try:
                signal.pthread_sigmask(
                    signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM}
                )
            except (AttributeError, ValueError, OSError):
                pass
        for sig, old in self._old_handlers.items():
            # 若旧处理器是导入期守卫，恢复成它之前真正的原始处置（通常是
            # SIG_DFL），而不是那个只会静默累积信号的守卫。
            if old is _early_on_cancel:
                old = _EARLY_HANDLERS.get(sig, signal.SIG_DFL)
            try:
                signal.signal(sig, old)  # type: ignore[arg-type]
            except (ValueError, OSError):
                pass
        try:
            signal.set_wakeup_fd(self._old_wakeup_fd)
        except (ValueError, OSError):
            pass
        for fd in (self.wake_r, self.wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self.wake_r = self.wake_w = -1
        self.installed = False


def compile_batch(
    group: str,
    sources: list[str | Path],
    output_dir: str | Path,
    cc: str = "gcc",
    cflags: str = "",
    event_log: Optional[str | Path] = None,
    js: Optional[Jobserver] = None,
    jobserver_warning: Optional[str] = None,
    max_parallel: int = 0,
    guard: Optional[CancelGuard] = None,
) -> int:
    """编译一批源文件。返回进程退出码（0 成功，非 0 有编译失败）。

    并发模型：1 个始终保留的隐式槽 + 每个借来的管道令牌 1 个槽。

    取消契约（SIGINT/SIGTERM）：

    * 立即停止派发新任务；
    * 已借到但尚未开工的令牌**原样归还**；
    * 终止并 ``waitpid`` 回收所有已启动的 GCC（先 SIGTERM 进程组，
      宽限期后 SIGKILL），每个用掉的令牌在对应进程回收后才原样归还；
    * 每个借来的令牌字节恰好归还一次；
    * 清理期间重复收到信号不打断清理；
    * 清理完成后以 ``128 + signum`` 退出；正常构建 / 编译失败路径不变。
    """
    rep = Reporter(group, event_log)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    if jobserver_warning:
        rep.log("WARNING: " + jobserver_warning)
        rep.event("warning", message=jobserver_warning)

    if js is not None:
        rep.log(
            f"已接入 GNU make 管道 jobserver ({js.source} r={js.r},w={js.w})；"
            "本批保留 1 个隐式名额，额外并发逐个从管道借令牌"
        )
        rep.event("jobserver", connected=True, r=js.r, w=js.w, source=js.source)
    else:
        rep.log("未发现可用管道 jobserver；只使用 make 分给本配方的 1 个隐式名额（批内串行）")
        rep.event("jobserver", connected=False)

    if makeflags_dry_run():
        rep.log("MAKEFLAGS 含 -n/dry-run 标记：按 jobserver 工具约定只预演不编译")
        for src in sources:
            obj = out / (Path(src).stem + ".o")
            rep.log(f"(dry-run) {cc} {cflags} -c {src} -o {obj}")
        return 0

    cc_argv = shlex.split(cc)
    flag_argv = shlex.split(cflags) if cflags else []

    total = len(sources)
    pos = 0
    # pid -> dict(proc, src, obj, lease(_TokenLease|None), start)
    running: dict[int, dict] = {}
    implicit_busy = False
    peak = 0
    started = 0
    succeeded = 0
    failed = 0
    borrowed = 0          # 成功从管道读到的令牌数（租约数）
    returned = 0          # 已原样写回管道的令牌数
    used_tokens = 0       # 确实用于启动过 GCC 的令牌数
    unused_tokens = 0     # 借到但未开工就已归还的令牌数
    terminated = 0        # 因取消被终止的 GCC 数（不算“编译失败”）
    failure_messages: list[str] = []
    cancel_signum = 0
    guard = guard or CancelGuard()
    guard.install()
    sig_state = guard.state
    leases: set[_TokenLease] = set()   # 尚未归还的租约（含已开工 / 未开工）

    def _restore_signals() -> None:
        guard.restore()

    def _wait_wake(timeout: float) -> None:
        guard.wait(timeout)

    # ---- 令牌租约：借到即记账，归还严格一次 ----
    def acquire_lease() -> Optional[_TokenLease]:
        nonlocal borrowed
        if js is None:
            return None
        token = js.try_acquire()
        if token is None:
            return None
        lease = _TokenLease(token)
        leases.add(lease)
        borrowed += 1
        rep.event(
            "borrow",
            token=token.decode("latin-1"),
            token_hex=token.hex(),
            outstanding=len(leases),
        )
        return lease

    def release_lease(lease: _TokenLease, reason: str) -> bool:
        """按原字节归还一次。重复调用直接返回 False，不产生第二次写入。"""
        nonlocal returned, unused_tokens
        if lease.released:
            return False
        lease.released = True
        leases.discard(lease)
        ok = js.release(lease.token) if js is not None else False
        if ok:
            returned += 1
        if lease.pid is None:
            unused_tokens += 1
        rep.event(
            "return",
            token=lease.token.decode("latin-1"),
            token_hex=lease.token.hex(),
            ok=ok,
            pid=lease.pid,
            used=lease.pid is not None,
            reason=reason,
            outstanding=len(leases),
        )
        return ok

    # ---- 启动 / 回收 ----
    def spawn_one(src: str | Path, lease: Optional[_TokenLease]) -> bool:
        nonlocal implicit_busy, started, used_tokens, failed
        obj = out / (Path(src).stem + ".o")
        argv = cc_argv + flag_argv + ["-c", str(src), "-o", str(obj)]
        slot = "implicit" if lease is None else "token"
        token = lease.token if lease is not None else None
        try:
            proc = subprocess.Popen(  # noqa: S603 - 参数为列表，无 shell 注入
                argv,
                stdin=subprocess.DEVNULL,
                stdout=None,
                stderr=None,
                close_fds=True,          # GCC 不继承 jobserver 管道 fd
                start_new_session=True,  # 取消时可整组终止 cc1/as 等子进程
            )
        except OSError as exc:
            rep.log(f"无法启动编译器 {argv[0]!r}: {exc}")
            failure_messages.append(f"spawn failed: {exc}")
            # 启动失败：令牌没有对应进程，立刻原样归还（只还一次）。
            if lease is not None:
                ok = release_lease(lease, "spawn-failed")
                rep.log(
                    f"RETURN spawn-failed 原字节归还令牌 {token.decode('latin-1')!r}"
                    + ("" if ok else "（写入失败！）")
                )
            failed += 1
            return False

        if lease is None:
            implicit_busy = True
        else:
            lease.pid = proc.pid
            used_tokens += 1
        started += 1
        running[proc.pid] = {
            "proc": proc,
            "src": str(src),
            "obj": str(obj),
            "lease": lease,
            "start": time.monotonic(),
            "cancelled": False,
        }
        _log_start(proc.pid, src, slot, lease, len(running))
        return True

    def _log_start(pid: int, src: str | Path, slot: str, lease, run_count: int) -> None:
        if lease is None:
            rep.log(f"START pid={pid} {Path(src).name} slot={slot}（make 已分配的隐式名额） running={run_count}")
            rep.event("start", pid=pid, src=str(src), name=Path(src).name,
                      slot=slot, running=run_count)
        else:
            token_char = lease.token.decode("latin-1")
            rep.log(
                f"START pid={pid} {Path(src).name} slot={slot}"
                f" token={token_char!r}(hex {lease.token.hex()}) running={run_count}"
            )
            rep.event("start", pid=pid, src=str(src), name=Path(src).name,
                      slot=slot, token=token_char, token_hex=lease.token.hex(),
                      running=run_count)

    def reap_one(pid: int, status: Optional[int]) -> None:
        nonlocal implicit_busy, succeeded, failed, terminated
        handle = running.pop(pid, None)
        if handle is None:
            return
        proc = handle["proc"]
        if status is None:
            rc = -1
        elif os.WIFEXITED(status):
            rc = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            rc = 128 + os.WTERMSIG(status)
        else:
            rc = -1
        try:
            proc.returncode = rc  # 防止 Popen 析构时重复 waitpid / 告警
        except Exception:  # noqa: BLE001
            pass

        elapsed_ms = int((time.monotonic() - handle["start"]) * 1000)
        lease: Optional[_TokenLease] = handle["lease"]
        cancelled_kill = handle.get("cancelled", False) and rc != 0

        # —— 核心契约：GCC 退出并回收后，才原样归还它对应的令牌 ——
        if lease is not None:
            ok = release_lease(lease, "gcc-reaped")
            token_char = lease.token.decode("latin-1")
            rep.log(
                f"FINISH pid={pid} {Path(handle['src']).name} rc={rc} {elapsed_ms}ms"
                f" -> 原样归还令牌 {token_char!r}" + ("" if ok else "（写入失败！）")
            )
            rep.event(
                "finish", pid=pid, src=handle["src"], name=Path(handle["src"]).name,
                rc=rc, ms=elapsed_ms, slot="token", token=token_char,
                token_hex=lease.token.hex(), token_returned=ok,
                cancelled=bool(sig_state.cleaning),
            )
        else:
            implicit_busy = False
            rep.log(
                f"FINISH pid={pid} {Path(handle['src']).name} rc={rc} {elapsed_ms}ms"
                " -> 释放隐式名额（不向管道写令牌）"
            )
            rep.event(
                "finish", pid=pid, src=handle["src"], name=Path(handle["src"]).name,
                rc=rc, ms=elapsed_ms, slot="implicit", token_returned=False,
                cancelled=bool(sig_state.cleaning),
            )

        if cancelled_kill:
            # 取消清理期间被杀：已记录为“被终止”，不计入编译失败，也
            # 不让“失败”污染正常构建语义。
            terminated += 1
            rep.log(
                f"已按取消要求终止 pid={pid} {Path(handle['src']).name}"
                f"（rc={rc}，对应的令牌已归还/隐式名额已释放）"
            )
        elif rc == 0:
            succeeded += 1
        else:
            failed += 1
            failure_messages.append(f"{handle['src']} exited {rc}")
            rep.log(f"编译失败（rc={rc}）：{handle['src']}；仍会回收在跑进程并还清全部令牌")

    def reap_ready() -> int:
        """对每个在跑子进程做非阻塞 waitpid；返回本次回收到数量。"""
        reaped = 0
        for pid in list(running):
            try:
                wpid, status = os.waitpid(pid, os.WNOHANG)
            except InterruptedError:
                continue
            except ChildProcessError:
                # 已被别处回收（正常 CLI 不会发生）：按未知状态收尾并还令牌。
                reap_one(pid, None)
                reaped += 1
                continue
            if wpid == pid:
                reap_one(pid, status)
                reaped += 1
        return reaped

    def _signal_group(pid: int, sig: int) -> None:
        handle = running.get(pid)
        if handle is not None:
            handle["cancelled"] = True
        try:
            os.killpg(pid, sig)  # start_new_session=True => pgid == pid
        except (ProcessLookupError, PermissionError):
            pass
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                pass

    def cleanup(cause: str) -> None:
        """取消收尾：停派发 → 还空闲令牌 → 杀并回收全部 GCC → 还已用令牌。"""
        sig_state.cleaning = True
        rep.log(
            f"取消清理开始（{cause}）：停止派发；在跑 GCC {len(running)} 个，"
            f"未归还令牌 {len(leases)} 个"
        )
        rep.event(
            "cleanup_start",
            cause=cause,
            signal=sig_state.signum,
            running=len(running),
            outstanding=len(leases),
        )

        # 1) 尚未开工的令牌立刻原样归还（借到但没来得及 spawn / spawn 失败）。
        for lease in list(leases):
            if lease.pid is None:
                ok = release_lease(lease, "unused-on-cancel")
                rep.log(
                    f"RETURN unused 原字节归还未开工令牌 "
                    f"{lease.token.decode('latin-1')!r}" + ("" if ok else "（写入失败！）")
                )

        # 2) 终止所有已启动 GCC 的整个进程组（含 cc1/as），然后回收。
        for pid in list(running):
            _signal_group(pid, signal.SIGTERM)

        grace_deadline = time.monotonic() + 4.0
        while running and time.monotonic() < grace_deadline:
            _wait_wake(0.03)
            reap_ready()

        if running:
            rep.log(f"宽限期结束仍有 {len(running)} 个 GCC：发送 SIGKILL")
            for pid in list(running):
                _signal_group(pid, signal.SIGKILL)
            hard_deadline = time.monotonic() + 10.0
            while running and time.monotonic() < hard_deadline:
                _wait_wake(0.02)
                reap_ready()
                # 极少数情况下SIGKILL 与进程组创建存在时序差，补发一次。
                for pid in list(running):
                    _signal_group(pid, signal.SIGKILL)

        # 3) 兜底：若仍有“已记录 pid 但已不在 running 表”的租约，其对应进程
        #    在别处被回收 / 丢失（正常路径不会发生），绝不让令牌卡在账外——
        #    原字节归还并记录。仍存活（在 running 里）的进程不在此列，它们的
        #    令牌必须等真正回收后才归还。
        for lease in list(leases):
            if lease.pid is not None and lease.pid not in running:
                ok = release_lease(lease, "orphaned-on-cleanup")
                rep.log(
                    f"RETURN orphaned pid={lease.pid} 原字节归还失去跟踪的令牌 "
                    f"{lease.token.decode('latin-1')!r}" + ("" if ok else "（写入失败！）")
                )

        if running:
            # 不再伪造归还：进程未回收就不算“用过的令牌已归还”，如实记录。
            rep.log(
                f"ERROR: 仍有 {len(running)} 个 GCC 未能回收，"
                f"{len(leases)} 个令牌无法归还；请检查系统进程状态"
            )
            rep.event("cleanup_error", running=len(running), outstanding=len(leases))
        else:
            rep.log(
                f"清理完成：全部 GCC 已回收，令牌已归还 {returned}/{borrowed}"
                f"（其中未开工归还 {unused_tokens}）"
            )
        rep.event(
            "cleanup_done",
            running=len(running),
            outstanding=len(leases),
            borrowed=borrowed,
            returned=returned,
            unused=unused_tokens,
        )

    exit_code = 0
    try:
        while True:
            # ---- 尽量开满当前可用槽位；一旦有取消信号立即停止派发 ----
            while (
                pos < total
                and failed == 0
                and sig_state.signum == 0
                and cancel_signum == 0
            ):
                if max_parallel and len(running) >= max_parallel:
                    break
                src = sources[pos]
                lease: Optional[_TokenLease] = None
                if implicit_busy:
                    # 隐式槽正忙：想再并行，只能借管道里的空闲令牌。
                    if js is None:
                        break
                    lease = acquire_lease()
                    if lease is None:
                        break  # 管道暂无空闲名额，等某个 GCC 退出后再说
                    if sig_state.signum:
                        # 借到令牌的同一瞬间收到取消：这块令牌还没开工，归还。
                        ok = release_lease(lease, "cancelled-before-spawn")
                        rep.log(
                            "RETURN cancelled 原字节归还刚借到、尚未开工的令牌 "
                            f"{lease.token.decode('latin-1')!r}"
                            + ("" if ok else "（写入失败！）")
                        )
                        break
                # implicit 空闲 -> lease 保持 None，使用 make 分配的隐式名额
                pos += 1
                if not spawn_one(src, lease):
                    # spawn 失败会令 failed>0；对应令牌已在 spawn_one 内归还
                    break

            peak = max(peak, len(running))

            if sig_state.signum and cancel_signum == 0:
                cancel_signum = sig_state.signum
                rec = sig_state.signals
                rep.log(
                    f"收到信号 {cancel_signum}（累计 {len(rec)} 个）：停止派发，"
                    "终止并回收所有在跑 GCC，归还全部已借令牌"
                )
                rep.event("cancel", signal=cancel_signum, signals=list(rec),
                          running=len(running), outstanding=len(leases))
                break

            if not running:
                if pos >= total:
                    break
                # 没有在跑的 GCC 却还有任务（通常是 spawn 持续失败），避免空转。
                if failed:
                    break
                continue

            # ---- 等 SIGCHLD / 取消信号（自唤醒管道），再回收 ----
            if guard.installed:
                _wait_wake(0.5)
            else:
                # 非主线程等场景无法装信号处理器：退化为短轮询，避免空等。
                time.sleep(0.02)
            reap_ready()

        if cancel_signum:
            try:
                cleanup(f"signal {cancel_signum}")
            except Exception as exc:  # noqa: BLE001 - 清理异常不能掩盖取消语义
                rep.log(f"取消清理异常：{exc!r}")
            exit_code = 128 + cancel_signum

    except Exception as exc:  # noqa: BLE001 - 任何意外也要先清理再退出
        rep.log(f"助手内部异常：{exc!r}；清理在跑 GCC 并归还令牌")
        exit_code = 1
        try:
            cleanup("internal-error")
        except Exception as exc2:  # noqa: BLE001
            rep.log(f"内部错误清理异常：{exc2!r}")
    finally:
        # 最终保险：只要还有子进程或未归还租约，再清理一次（cleanup 幂等：
        # 已 released 的租约不会二次写回，running 为空时是空操作）。
        if running or leases:
            try:
                cleanup("finalize")
            except Exception as exc:  # noqa: BLE001 - 清理本身绝不向外抛
                rep.log(f"最终清理异常：{exc!r}")
        _restore_signals()

    abandoned = total - started
    if failed and exit_code == 0:
        exit_code = 1

    summary = {
        "total": total,
        "started": started,
        "succeeded": succeeded,
        "failed": failed,
        "abandoned": abandoned,
        "peak_concurrency": peak,
        "borrowed_tokens": borrowed,
        "returned_tokens": returned,
        "used_tokens": used_tokens,
        "unused_tokens": unused_tokens,
        "terminated_tokens": terminated,
        "outstanding_tokens": len(leases),
        "implicit_slots": 1,
        "cancelled": bool(cancel_signum),
        "cancel_signal": cancel_signum,
        "cancel_signals": list(sig_state.signals),
        "exit_code": exit_code,
        "failure_messages": failure_messages[:5],
    }
    rep.event("summary", **summary)
    rep.log(
        "SUMMARY "
        f"total={total} ok={succeeded} failed={failed} abandoned={abandoned} "
        f"peak_gcc={peak} borrowed={borrowed} returned={returned} "
        f"used={used_tokens} unused={unused_tokens} "
        f"cancelled={int(bool(cancel_signum))} rc={exit_code}"
    )
    if js is not None and borrowed != returned:
        rep.log(
            f"WARNING: 借令牌数 {borrowed} 与归还数 {returned} 不一致，"
            "请检查归还路径！"
        )
    return exit_code


def threading_current_is_main() -> bool:
    import threading

    return threading.current_thread() is threading.main_thread()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="batchcc",
        description="GNU Make 4.3 pipe-jobserver aware batch C compiler helper",
    )
    p.add_argument("--group", default="batch", help="批/组名，用于日志与事件分组")
    p.add_argument("--output-dir", required=True, help=".o 输出目录")
    p.add_argument("--cc", default=os.environ.get("CC", "gcc"), help="编译器（可含参数，按 shell 分词）")
    p.add_argument("--cflags", default=os.environ.get("CFLAGS", ""), help="编译参数串（shlex 分词）")
    p.add_argument("--event-log", default=os.environ.get("BATCHCC_EVENT_LOG"), help="JSONL 事件文件")
    p.add_argument("--jobserver-auth", default=None, help="显式指定 R,W（通常留空，从 MAKEFLAGS 解析）")
    p.add_argument("--max-parallel", type=int, default=0, help=">0 时额外限制本批总并发（默认只受令牌约束）")
    p.add_argument("sources", nargs="+", help="待编译的 C 源文件")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    # 尽早接管 SIGINT/SIGTERM：从进程启动到开始编译之间也可能收到取消，
    # 这时默认动作会立刻杀进程（虽尚无 GCC 要清理，但会丢失 summary 与
    # 确定的 128+signum 退出码）。guard 在 compile_batch 内沿用。
    guard = CancelGuard()
    guard.install()
    try:
        args = build_arg_parser().parse_args(argv)
        js, warning = Jobserver.from_makeflags(explicit=args.jobserver_auth)
        return compile_batch(
            group=args.group,
            sources=args.sources,
            output_dir=args.output_dir,
            cc=args.cc,
            cflags=args.cflags,
            event_log=args.event_log,
            js=js,
            jobserver_warning=warning,
            max_parallel=args.max_parallel,
            guard=guard,
        )
    finally:
        guard.restore()


if __name__ == "__main__":
    sys.exit(main())

"""作业进程组管理：启动、暂停(SIGSTOP)、继续(SIGCONT)、缩容(SIGTERM)、超时强杀、进度统计。

关键设计：
- 样例整体以 start_new_session=True 启动，自成一个会话/进程组，pgid == 主进程 pid。
  主进程退出后，残留的子进程仍在这个进程组里，信号按组投递即可全部管住。
- 暂停 = 向进程组发 SIGSTOP，然后轮询 /proc 确认全部存活进程进入 T/t 状态，
  才置为 PAUSED 并冻结剩余时限（停止计时）。
- 继续 = 向进程组发 SIGCONT，并用冻结的剩余时限重设截止时间，原进程接着跑。
- 缩容 = 选定多余的 worker 逐个发 SIGTERM；worker 只写完手头已领的图就退出，
  尚未领取的编号由留下的 worker 接手（编号认领在样例侧用 O_CREAT|O_EXCL 原子保证）。
  缩容期间可以照常暂停/继续，沿用原时限；重复点击沿用同一次缩容。
- 运行中(RUNNING)、暂停确认中(PAUSING)、缩容中(SHRINKING)、缩容暂停确认中
  (SHRINK_PAUSING)都按截止时间判超时：到点 SIGKILL 整组。
- 已暂停(PAUSED)与缩容暂停(SHRINK_PAUSED)期间计时冻结，不判超时。
- 终态（已完成/已超时/失败）下，迟到的暂停/继续/缩容请求一律拒绝且不改动任何状态。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid

STATE_RUNNING = "RUNNING"
STATE_PAUSING = "PAUSING"
STATE_PAUSED = "PAUSED"
STATE_SHRINKING = "SHRINKING"
STATE_SHRINK_PAUSING = "SHRINK_PAUSING"
STATE_SHRINK_PAUSED = "SHRINK_PAUSED"
STATE_COMPLETED = "COMPLETED"
STATE_TIMEOUT = "TIMEOUT"
STATE_FAILED = "FAILED"

TERMINAL_STATES = {STATE_COMPLETED, STATE_TIMEOUT, STATE_FAILED}

# 时限仍在走的状态（到点即判超时）
ACTIVE_STATES = {STATE_RUNNING, STATE_PAUSING,
                 STATE_SHRINKING, STATE_SHRINK_PAUSING}
# 计时冻结的状态
FROZEN_STATES = {STATE_PAUSED, STATE_SHRINK_PAUSED}

STATE_LABELS = {
    STATE_RUNNING: "运行中",
    STATE_PAUSING: "暂停确认中",
    STATE_PAUSED: "已暂停",
    STATE_SHRINKING: "缩容中",
    STATE_SHRINK_PAUSING: "缩容暂停确认中",
    STATE_SHRINK_PAUSED: "缩容已暂停",
    STATE_COMPLETED: "已完成",
    STATE_TIMEOUT: "已超时",
    STATE_FAILED: "失败",
}

_SAMPLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample.py")


def group_processes(pgid):
    """扫描 /proc，返回进程组 pgid 内的 [(pid, state)]，state 取自 /proc/<pid>/stat。"""
    result = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name, "r") as fh:
                data = fh.read()
        except OSError:
            continue
        rparen = data.rfind(")")
        if rparen < 0:
            continue
        fields = data[rparen + 2:].split()
        if len(fields) < 3:
            continue
        try:
            pgrp = int(fields[2])
        except ValueError:
            continue
        if pgrp == pgid:
            result.append((int(name), fields[0]))
    return result


def live_processes(pgid):
    """组内存活进程（排除僵尸 Z / 已销毁 X）。"""
    return [(pid, st) for pid, st in group_processes(pgid) if st not in ("Z", "X")]


def live_worker_pids(job):
    """组内实际存活的工作进程 PID（排除样例主进程 pgid，主进程通常早已退出）。"""
    return sorted(pid for pid, _st in live_processes(job.pgid) if pid != job.pgid)


def count_outputs(out_dir):
    """已完成的缩略图数（样例先写 .tmp 再 rename，只数正式 .png）。"""
    try:
        return sum(1 for f in os.listdir(out_dir) if f.endswith(".png"))
    except OSError:
        return 0


class Job:
    def __init__(self, limit, total, workers, delay, out_root, pause_confirm_delay=0.0):
        self.id = uuid.uuid4().hex[:8]
        self.limit = float(limit)
        self.total = int(total)
        self.workers = int(workers)
        self.delay = float(delay)
        # 测试钩子：模拟"停止确认"耗时，便于复现"暂停确认期间超时"的场景
        self.pause_confirm_delay = max(0.0, float(pause_confirm_delay))
        self.out_dir = os.path.join(out_root, self.id)
        self.state = STATE_RUNNING
        self.message = "作业已创建"
        self.popen = None
        self.pgid = None
        self.created_at = time.time()
        self.ended_at = None
        now = time.monotonic()
        self.deadline = now + self.limit   # 冻结态时置 None
        self.remaining = None              # 冻结态时保存的剩余秒数
        self.pause_confirm_after = None    # pause_confirm_delay 生效的时刻
        self.run_started = now             # 最近一次进入运行态的单调时刻
        self.run_accum = 0.0               # 已累计的运行时长（不含暂停）
        self.pause_count = 0
        self.resume_count = 0
        # ---- 缩容相关 ----
        self.shrink_count = 0              # 受理过的缩容请求次数（重复点击不增加）
        self.target_workers = None         # 本次缩容目标存活 worker 数
        self.shrinking_pids = []           # 本次缩容被要求退出的 worker PID
        self.shrink_finished_at = None     # 最近一次缩容完成的墙钟时刻

    @property
    def ended(self):
        return self.state in TERMINAL_STATES

    def elapsed_active(self):
        acc = self.run_accum
        if self.run_started is not None:
            acc += time.monotonic() - self.run_started
        return acc


class JobManager:
    def __init__(self, out_root, monitor_interval=0.2):
        self.out_root = os.path.abspath(out_root)
        self.monitor_interval = max(0.05, float(monitor_interval))
        self.jobs = {}
        self.lock = threading.RLock()
        os.makedirs(self.out_root, exist_ok=True)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._monitor_loop, name="job-monitor", daemon=True)
        self._thread.start()

    # ---------------- 对外操作 ----------------
    def start_job(self, limit, total, workers, delay, pause_confirm_delay=0.0):
        with self.lock:
            job = Job(limit, total, workers, delay, self.out_root, pause_confirm_delay)
            self.jobs[job.id] = job
            os.makedirs(job.out_dir, exist_ok=True)
            cmd = [sys.executable, _SAMPLE,
                   "--out", job.out_dir,
                   "--total", str(job.total),
                   "--workers", str(job.workers),
                   "--delay", str(job.delay)]
            try:
                log = open(os.path.join(job.out_dir, "sample.log"), "ab")
                # start_new_session=True：样例整体成为新会话/新进程组，pgid == 主进程 pid
                popen = subprocess.Popen(
                    cmd, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True)
                log.close()
            except OSError as exc:
                job.state = STATE_FAILED
                job.message = "启动失败：%s" % exc
                job.ended_at = time.time()
                job.deadline = None
                job.run_started = None
                return job
            job.popen = popen
            job.pgid = popen.pid
            job.state = STATE_RUNNING
            job.message = "运行中（主进程 pid=%d，进程组 pgid=%d）" % (popen.pid, popen.pid)
            return job

    def pause(self, job_id):
        """请求暂停。RUNNING/SHRINKING 受理；终态/其他状态一律不改动结果。"""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None, False, "作业不存在"
            if job.ended:
                return job, False, "作业已结束（%s），迟到的暂停请求已忽略" % STATE_LABELS[job.state]
            if job.state not in (STATE_RUNNING, STATE_SHRINKING):
                return job, False, "当前状态为「%s」，暂停请求已忽略" % STATE_LABELS[job.state]
            if job.deadline is not None and time.monotonic() >= job.deadline:
                self._timeout(job)
                return job, False, "暂停请求到达时时限已到，作业按超时处理"
            try:
                os.killpg(job.pgid, signal.SIGSTOP)
            except ProcessLookupError:
                self._finalize_natural(job)
                return job, False, "进程组已退出，按结束处理"
            job.pause_confirm_after = time.monotonic() + job.pause_confirm_delay
            if job.state == STATE_RUNNING:
                job.state = STATE_PAUSING
                job.message = "已向进程组发送 SIGSTOP，等待全部存活进程停住…"
            else:
                job.state = STATE_SHRINK_PAUSING
                job.message = "缩容中暂停：已发送 SIGSTOP，等待全部存活进程停住…"
            return job, True, "暂停请求已受理，等待进程停住"

    def resume(self, job_id):
        """请求继续。PAUSED/SHRINK_PAUSED 受理；用冻结的剩余时限重设截止时间，原进程接着跑。"""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None, False, "作业不存在"
            if job.ended:
                return job, False, "作业已结束（%s），迟到的继续请求已忽略" % STATE_LABELS[job.state]
            if job.state not in (STATE_PAUSED, STATE_SHRINK_PAUSED):
                return job, False, "当前状态为「%s」，继续请求已忽略" % STATE_LABELS[job.state]
            try:
                os.killpg(job.pgid, signal.SIGCONT)
            except ProcessLookupError:
                self._finalize_natural(job)
                return job, False, "进程组已退出，按结束处理"
            now = time.monotonic()
            job.deadline = now + (job.remaining or 0.0)
            job.remaining = None
            job.run_started = now
            job.resume_count += 1
            if job.state == STATE_PAUSED:
                job.state = STATE_RUNNING
            else:
                # 缩容暂停后续跑：回到缩容中，被 SIGTERM 标记的 worker 此刻才真正退出
                job.state = STATE_SHRINKING
            job.message = "已继续，按剩余时限 %.1fs 接着跑" % (job.deadline - now)
            return job, True, "已继续"

    def shrink(self, job_id, target=1):
        """请求缩容到 target 个存活 worker。

        - RUNNING：向多余 worker 发 SIGTERM，进入 SHRINKING；
        - PAUSED：同样发 SIGTERM（信号排队，续跑时生效），进入 SHRINK_PAUSED，计时保持冻结；
        - 已在缩容流程中：沿用同一次缩容，不重复发信号、不重复计数；
        - 终态/暂停确认中/其他状态：拒绝且不改动。
        """
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None, False, "作业不存在"
            if job.ended:
                return job, False, "作业已结束（%s），迟到的缩容请求已忽略" % STATE_LABELS[job.state]
            try:
                target = int(target)
            except (TypeError, ValueError):
                return job, False, "目标进程数必须是整数"
            if target < 1 or target > 8:
                return job, False, "目标进程数必须在 1 ~ 8 之间"

            # 重复点击：同一次缩容尚未结束，直接沿用
            if job.state in (STATE_SHRINKING, STATE_SHRINK_PAUSING, STATE_SHRINK_PAUSED):
                return job, True, "同一次缩容仍在进行（目标 %d 个），重复请求已忽略" % job.target_workers
            if job.state in (STATE_PAUSING,):
                return job, False, "暂停确认中，请稍候再试缩容"
            if job.state not in (STATE_RUNNING, STATE_PAUSED):
                return job, False, "当前状态为「%s」，缩容请求已忽略" % STATE_LABELS[job.state]

            # 样例主进程拉起 worker 后立即退出；作业刚创建的瞬间可能出现"主进程已退、
            # worker 尚未被 /proc 扫到"的空窗，短暂轮询等 worker 露面，避免误判进程组退出。
            # 窗口刻意取小（≤1s）：本方法持管理器锁，等太久会卡住监控线程与其他请求。
            worker_pids = []
            for _ in range(20):
                worker_pids = live_worker_pids(job)
                if worker_pids:
                    break
                if not group_processes(job.pgid) and job.popen.poll() is not None:
                    break  # 主进程已回收且组内确无进程，是真退出
                time.sleep(0.05)
            if not worker_pids:
                self._finalize_natural(job)
                return job, False, "进程组已退出，按结束处理"
            alive_n = len(worker_pids)
            if alive_n <= target:
                # 幂等：已不超过目标，无需再发信号，记一次零动作缩容
                job.shrink_count += 1
                job.target_workers = target
                job.shrinking_pids = []
                job.shrink_finished_at = time.time()
                return job, True, "当前存活工作进程仅 %d 个，已满足目标 %d，无需缩容" % (alive_n, target)

            # 确定性选pid：按 PID 排序取多余的，复测时行为稳定可预期
            chosen = sorted(worker_pids)[: alive_n - target]
            missed = []
            for pid in chosen:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    missed.append(pid)
            job.shrink_count += 1
            job.target_workers = target
            job.shrinking_pids = chosen
            job.shrink_finished_at = None
            if job.state == STATE_RUNNING:
                job.state = STATE_SHRINKING
                job.message = "缩容受理：要求 %s 写完手头图片后退出，留 %d 个 worker 接手未领编号" % (
                    ",".join(str(p) for p in chosen), target)
            else:
                # 暂停态：SIGTERM 对停止进程排队，续跑 SIGCONT 后才生效，计时继续冻结
                job.state = STATE_SHRINK_PAUSED
                job.message = "暂停中受理缩容：%s 将在续跑后写完手头图片退出" % (
                    ",".join(str(p) for p in chosen),)
            note = "缩容请求已受理，目标存活 worker=%d" % target
            if missed:
                note += "（%s 已自行退出）" % ",".join(str(p) for p in missed)
            return job, True, note

    def get(self, job_id):
        with self.lock:
            return self.jobs.get(job_id)

    def all_jobs(self):
        with self.lock:
            return sorted(self.jobs.values(), key=lambda j: j.created_at)

    # ---------------- 监控线程 ----------------
    def _monitor_loop(self):
        while not self._stop.is_set():
            self._reap_zombies()
            with self.lock:
                for job in list(self.jobs.values()):
                    try:
                        self._tick(job)
                    except Exception:
                        traceback.print_exc()
            time.sleep(self.monitor_interval)

    def _reap_zombies(self):
        """回收被 reparent 到本进程的孤儿。

        样例主进程先退出后，它的 worker 子进程会被 reparent 到 PID 1；
        容器里若本进程就是 PID 1，这些孤儿最终要由我们 wait 掉，否则积累僵尸。
        """
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except (ChildProcessError, OSError):
                return
            if pid <= 0:
                return

    def _tick(self, job):
        now = time.monotonic()
        # 时限仍在走的状态：一到截止时间就结束整组并报超时（冻结态不判超时）
        if job.state in ACTIVE_STATES and job.deadline is not None and now >= job.deadline:
            self._timeout(job)
            return

        if job.state == STATE_RUNNING:
            if not live_processes(job.pgid):
                self._finalize_natural(job)
            return

        if job.state == STATE_SHRINKING:
            live = live_processes(job.pgid)
            if not live:
                # 缩容期间作业自然结束（图全部做完，所有 worker 退出）
                self._finalize_natural(job)
                return
            self._check_shrink_done(job)
            return

        if job.state in (STATE_PAUSING, STATE_SHRINK_PAUSING):
            live = live_processes(job.pgid)
            if not live:
                # 暂停确认期间进程组自己退出了，按自然结束处理
                self._finalize_natural(job)
                return
            all_stopped = all(st in ("T", "t") for _, st in live)
            if all_stopped and now >= (job.pause_confirm_after or 0):
                # 全部存活进程都停住了：置冻结态并停止计时
                job.remaining = max(0.0, job.deadline - now)
                job.deadline = None
                job.run_accum += now - job.run_started
                job.run_started = None
                job.pause_count += 1
                if job.state == STATE_PAUSING:
                    job.state = STATE_PAUSED
                    job.message = "全部存活进程已停住，计时已暂停（剩余 %.1fs）" % job.remaining
                else:
                    job.state = STATE_SHRINK_PAUSED
                    job.message = "缩容中已暂停，计时冻结（剩余 %.1fs）；续跑后缩容继续" % job.remaining
            return

        if job.state == STATE_SHRINK_PAUSED:
            # 停止态下被 SIGTERM 的 worker 不会消亡，等续跑后在 SHRINKING 里收尾
            return

    def _check_shrink_done(self, job):
        """本次缩容点名的 worker 全部退出后，回到普通运行态并报缩容完成。"""
        if not job.shrinking_pids:
            return
        alive = set(live_worker_pids(job))
        if any(pid in alive for pid in job.shrinking_pids):
            return
        n_alive = len(alive)
        job.shrinking_pids = []
        job.shrink_finished_at = time.time()
        job.target_workers = None
        job.state = STATE_RUNNING
        job.message = "缩容完成：实际存活工作进程 %d 个，未领编号已由留下的进程接手" % n_alive

    def _timeout(self, job):
        try:
            os.killpg(job.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self._close(job, STATE_TIMEOUT,
                    "运行时限 %.0fs 已到，已强杀整个进程组" % job.limit)

    def _finalize_natural(self, job):
        done = count_outputs(job.out_dir)
        if done >= job.total:
            self._close(job, STATE_COMPLETED, "全部 %d 张缩略图已生成" % done)
        else:
            self._close(job, STATE_FAILED,
                        "进程组提前退出，仅完成 %d/%d" % (done, job.total))

    def _close(self, job, state, message):
        if job.run_started is not None:
            job.run_accum += time.monotonic() - job.run_started
            job.run_started = None
        job.deadline = None
        job.state = state
        job.message = message
        job.ended_at = time.time()


def snapshot(job):
    """给 API/页面用的作业状态快照。"""
    if job.state in ACTIVE_STATES and job.deadline is not None:
        remaining = max(0.0, job.deadline - time.monotonic())
    elif job.state in FROZEN_STATES:
        remaining = job.remaining
    else:
        remaining = None
    # 终态作业不再扫 /proc，避免 pid 复用后误报"存活进程"
    procs = [] if job.ended or not job.pgid else group_processes(job.pgid)
    workers_alive = 0 if job.ended or not job.pgid else len(live_worker_pids(job))
    return {
        "id": job.id,
        "state": job.state,
        "state_label": STATE_LABELS[job.state],
        "ended": job.ended,
        "done": count_outputs(job.out_dir),
        "total": job.total,
        "limit": job.limit,
        "remaining": remaining,
        "elapsed_active": round(job.elapsed_active(), 2),
        "workers": job.workers,
        "workers_alive": workers_alive,
        "delay": job.delay,
        "pgid": job.pgid,
        "processes": [{"pid": p, "state": s} for p, s in sorted(procs)],
        "message": job.message,
        "created_at": job.created_at,
        "ended_at": job.ended_at,
        "pause_count": job.pause_count,
        "resume_count": job.resume_count,
        "shrink_count": job.shrink_count,
        "shrink_target": job.target_workers,
        "shrinking_pids": list(job.shrinking_pids),
        "shrink_finished_at": job.shrink_finished_at,
        "out_dir": job.out_dir,
    }

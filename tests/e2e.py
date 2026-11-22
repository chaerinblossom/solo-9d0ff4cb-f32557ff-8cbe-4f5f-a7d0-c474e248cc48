#!/usr/bin/env python3
"""端到端实测脚本：主进程先退后的完成 / 暂停 / 续跑 / 超时 / 缩容 / 迟到操作。

仅依赖标准库。用法：
  python3 tests/e2e.py --base http://127.0.0.1:8000
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

FAILURES = []


def api(base, method, path, payload=None):
    data = headers = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def check(name, cond, detail=""):
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name,
                         (" | " + detail) if detail else ""))
    if not cond:
        FAILURES.append(name)


def wait_for(base, jid, pred, timeout_s, interval=0.2):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        st, body = api(base, "GET", "/api/jobs/" + jid)
        assert st == 200, body
        last = body
        if pred(body):
            return body
        time.sleep(interval)
    return last


def output_names(out_dir):
    """从作业产物目录列出正式缩略图文件名（需要服务在同一台机器上）。"""
    try:
        return sorted(f for f in os.listdir(out_dir) if f.endswith(".png"))
    except OSError:
        return None


def test_a(base):
    """主进程先退、子进程继续、自然完成。"""
    print("== A. 主进程先退、子进程继续、自然完成 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 30, "total": 9, "workers": 3, "delay": 1.0})
    check("A1 创建作业", st == 201, "state=%s pgid=%s" % (j.get("state"), j.get("pgid")))
    jid, pgid = j["id"], j["pgid"]
    saw_main_gone_children_alive = False
    t0 = time.time()
    final = None
    while time.time() - t0 < 25:
        _, b = api(base, "GET", "/api/jobs/" + jid)
        pids = [p["pid"] for p in b["processes"]]
        if pids and pgid not in pids:
            saw_main_gone_children_alive = True
        if b["ended"]:
            final = b
            break
        time.sleep(0.2)
    check("A2 主进程已退出但子进程仍在跑", saw_main_gone_children_alive)
    check("A3 作业自然完成", bool(final) and final["state"] == "COMPLETED",
          "state=%s" % (final and final["state"]))
    check("A4 进度 9/9", bool(final) and final["done"] == 9,
          "done=%s" % (final and final["done"]))
    return jid


def test_b(base):
    """暂停 → 冻结计时 → 原进程续跑 → 按剩余时限超时。"""
    print("== B. 暂停→冻结→原进程续跑→按剩余时限超时 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 8, "total": 200, "workers": 2, "delay": 1.0})
    jid, pgid = j["id"], j["pgid"]
    time.sleep(3.0)

    _, run = api(base, "GET", "/api/jobs/" + jid)
    pids_now = [p["pid"] for p in run["processes"]]
    check("B0 暂停时主进程已退出、子进程仍在", pgid not in pids_now and len(pids_now) > 0,
          "pgid=%d pids=%s" % (pgid, pids_now))

    st, rj = api(base, "POST", "/api/jobs/%s/resume" % jid)
    check("B1 运行中请求继续被拒绝且不改动", st == 409 and rj["state"] == "RUNNING")

    st, pj = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("B2 暂停受理，进入暂停确认中", st == 200 and pj["state"] == "PAUSING")

    paused = wait_for(base, jid, lambda b: b["state"] == "PAUSED", 6)
    check("B3 全部进程停住后显示已暂停", paused["state"] == "PAUSED")
    check("B4 确认时组内进程均为停止态",
          len(paused["processes"]) > 0
          and all(p["state"] in ("T", "t") for p in paused["processes"]),
          "procs=%s" % paused["processes"])
    r1, d1 = paused["remaining"], paused["done"]
    pids1 = sorted(p["pid"] for p in paused["processes"])

    st, again = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("B5 已暂停时重复暂停不改动", st == 409 and again["state"] == "PAUSED")

    time.sleep(2.5)
    _, p2 = api(base, "GET", "/api/jobs/" + jid)
    check("B6 暂停中计时停止", abs(p2["remaining"] - r1) < 0.3,
          "remaining %.2f -> %.2f" % (r1, p2["remaining"]))
    check("B7 暂停中写盘停住", p2["done"] == d1, "done %d -> %d" % (d1, p2["done"]))

    t_resume = time.time()
    st, rj2 = api(base, "POST", "/api/jobs/%s/resume" % jid)
    check("B8 继续受理，恢复运行", st == 200 and rj2["state"] == "RUNNING")
    _, run2 = api(base, "GET", "/api/jobs/" + jid)
    check("B9 原进程接着跑（PID 不变）",
          sorted(p["pid"] for p in run2["processes"]) == pids1,
          "before=%s after=%s" % (pids1, sorted(p["pid"] for p in run2["processes"])))

    final = wait_for(base, jid, lambda b: b["ended"], r1 + 8)
    dt = final["ended_at"] - t_resume
    check("B10 按剩余时限超时", final["state"] == "TIMEOUT", "state=%s" % final["state"])
    check("B11 超时时刻≈冻结的剩余时限", abs(dt - r1) < 1.2,
          "resume->timeout %.2fs，冻结剩余 %.2fs" % (dt, r1))
    check("B12 超时后进程组清空", len(final["processes"]) == 0)
    check("B13 被时限打断，未完成全部", final["done"] < 200, "done=%d" % final["done"])
    return jid


def test_c(base):
    """运行中时限到 → 强杀整组报超时。"""
    print("== C. 运行中超时强杀整组 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 3, "total": 200, "workers": 2, "delay": 1.0})
    jid = j["id"]
    t0 = time.time()
    final = wait_for(base, jid, lambda b: b["ended"], 10)
    dt = final["ended_at"] - t0
    check("C1 超时终止", final["state"] == "TIMEOUT", "state=%s" % final["state"])
    check("C2 超时时刻≈3s", abs(dt - 3) < 1.0, "%.2fs" % dt)
    check("C3 进程组清空", len(final["processes"]) == 0)
    return jid


def test_d(base):
    """暂停确认期间时限到 → 强杀整组报超时（用 pause_confirm_delay 拉开确认窗口）。"""
    print("== D. 暂停确认期间超时 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 2, "total": 200, "workers": 2, "delay": 1.0,
                 "pause_confirm_delay": 4})
    jid = j["id"]
    time.sleep(0.3)
    st, pj = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("D1 暂停受理，进入暂停确认中", st == 200 and pj["state"] == "PAUSING")
    final = wait_for(base, jid, lambda b: b["ended"], 8)
    check("D2 确认暂停期间时限到，按超时处理", final["state"] == "TIMEOUT",
          "state=%s" % final["state"])
    check("D3 进程组清空", len(final["processes"]) == 0)
    return jid


def test_f(base):
    """运行中缩容为单进程：多 worker → 1 个，批次号/产物保留，每张只生成一次，最终做完。"""
    print("== F. 运行中缩容为单进程并跑完 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 60, "total": 12, "workers": 3, "delay": 1.0})
    check("F0 创建作业", st == 201 and j["state"] == "RUNNING", "state=%s" % j.get("state"))
    jid, batch_id = j["id"], j["id"]
    wait_for(base, jid, lambda b: b["workers_alive"] == 3, 6)
    _, before = api(base, "GET", "/api/jobs/" + jid)
    check("F1 缩容前实际存活 3 个工作进程", before["workers_alive"] == 3,
          "alive=%s" % before["workers_alive"])
    pids_before = sorted(p["pid"] for p in before["processes"])

    st, sj = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("F2 缩容受理进入缩容中", st == 200 and sj["state"] == "SHRINKING",
          "state=%s target=%s pids=%s" % (sj.get("state"), sj.get("shrink_target"),
                                          sj.get("shrinking_pids")))
    check("F3 点名 2 个多余 worker 退出", len(sj.get("shrinking_pids", [])) == 2,
          "shrinking_pids=%s" % sj.get("shrinking_pids"))

    done_state = wait_for(base, jid,
                          lambda b: b["state"] == "RUNNING" and b["shrink_finished_at"],
                          12)
    check("F4 多余进程退出后报缩容完成并回到运行中",
          done_state["state"] == "RUNNING" and done_state["workers_alive"] == 1,
          "state=%s alive=%s" % (done_state["state"], done_state["workers_alive"]))
    check("F5 批次号不变、已出的图保留",
          done_state["id"] == batch_id and done_state["done"] >= before["done"],
          "batch=%s done %s->%s" % (done_state["id"], before["done"], done_state["done"]))
    survivor = sorted(p["pid"] for p in done_state["processes"])
    check("F6 留下的是原进程之一（PID 未重建）",
          len(survivor) == 1 and survivor[0] in pids_before,
          "before=%s after=%s" % (pids_before, survivor))

    final = wait_for(base, jid, lambda b: b["ended"], 40)
    check("F7 缩容后作业自然完成", final["state"] == "COMPLETED",
          "state=%s" % final["state"])
    check("F8 实际存活工作进程终态为 0（全部正常退出）", final["workers_alive"] == 0)
    files = output_names(final["out_dir"])
    if files is not None:
        check("F9 每张图只生成一次：12 张且编号 000..011 无重复",
              len(files) == 12 and files == ["thumb-%03d.png" % i for i in range(12)],
              "files=%s" % files)
    else:
        check("F9 每张图只生成一次（产物目录不可见，改按 done 计数）", final["done"] == 12)
    return jid


def test_g(base):
    """缩容中暂停 → 计时冻结 → 续跑后同一次缩容收尾。"""
    print("== G. 缩容中暂停/续跑，沿用同一次缩容与原时限 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 60, "total": 30, "workers": 3, "delay": 1.0})
    jid = j["id"]
    wait_for(base, jid, lambda b: b["workers_alive"] == 3, 6)

    st, sj = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("G1 缩容受理", st == 200 and sj["state"] == "SHRINKING")
    named = sorted(sj["shrinking_pids"])

    st, pj = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("G2 缩容中暂停受理", st == 200 and pj["state"] == "SHRINK_PAUSING",
          "state=%s" % pj.get("state"))
    paused = wait_for(base, jid, lambda b: b["state"] == "SHRINK_PAUSED", 8)
    check("G3 进入缩容已暂停且全部进程停止",
          paused["state"] == "SHRINK_PAUSED"
          and all(p["state"] in ("T", "t") for p in paused["processes"]),
          "procs=%s" % paused["processes"])
    check("G4 被点名的 worker 暂停期间仍存活（写完手头图要等续跑）",
          set(named).issubset(set(p["pid"] for p in paused["processes"])),
          "named=%s procs=%s" % (named, [p["pid"] for p in paused["processes"]]))
    frozen_remaining, frozen_done = paused["remaining"], paused["done"]
    time.sleep(2.0)
    _, p2 = api(base, "GET", "/api/jobs/" + jid)
    check("G5 缩容暂停期间计时冻结、写盘停住",
          abs(p2["remaining"] - frozen_remaining) < 0.3 and p2["done"] == frozen_done,
          "remaining %.2f->%.2f done %d->%d"
          % (frozen_remaining, p2["remaining"], frozen_done, p2["done"]))

    st, rj = api(base, "POST", "/api/jobs/%s/resume" % jid)
    check("G6 续跑受理并回到缩容中", st == 200 and rj["state"] == "SHRINKING",
          "state=%s" % rj.get("state"))
    settled = wait_for(base, jid,
                       lambda b: b["state"] == "RUNNING" and b["shrink_finished_at"], 12)
    check("G7 同一次缩容收尾，仅剩 1 个存活 worker",
          settled["state"] == "RUNNING" and settled["workers_alive"] == 1
          and settled["shrink_count"] == 1,
          "state=%s alive=%s shrink_count=%s"
          % (settled["state"], settled["workers_alive"], settled["shrink_count"]))
    check("G8 被点名 worker 均已退出",
          not set(named) & set(p["pid"] for p in settled["processes"]),
          "named=%s procs=%s" % (named, [p["pid"] for p in settled["processes"]]))
    return jid


def test_h(base):
    """已暂停状态下受理缩容：计时保持冻结，续跑后才退出。"""
    print("== H. 暂停中受理缩容，续跑后生效 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 60, "total": 30, "workers": 3, "delay": 1.0})
    jid = j["id"]
    wait_for(base, jid, lambda b: b["workers_alive"] == 3, 6)
    st, pj = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("H1 先暂停受理", st == 200 and pj["state"] == "PAUSING")
    paused = wait_for(base, jid, lambda b: b["state"] == "PAUSED", 8)
    remaining0 = paused["remaining"]

    st, sj = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("H2 暂停态受理缩容，进入缩容已暂停（不恢复计时）",
          st == 200 and sj["state"] == "SHRINK_PAUSED" and sj["remaining"] is not None,
          "state=%s remaining=%s" % (sj.get("state"), sj.get("remaining")))
    time.sleep(1.5)
    _, p2 = api(base, "GET", "/api/jobs/" + jid)
    check("H3 缩容受理后计时仍冻结",
          p2["state"] == "SHRINK_PAUSED" and abs(p2["remaining"] - remaining0) < 0.3,
          "remaining %.2f->%.2f" % (remaining0, p2["remaining"]))
    check("H4 停止态下被点名 worker 暂不退出，仍为 3 个",
          p2["workers_alive"] == 3, "alive=%s" % p2["workers_alive"])

    st, rj = api(base, "POST", "/api/jobs/%s/resume" % jid)
    check("H5 续跑后进入缩容中", st == 200 and rj["state"] == "SHRINKING")
    settled = wait_for(base, jid,
                       lambda b: b["state"] == "RUNNING" and b["shrink_finished_at"], 12)
    check("H6 缩容完成，存活 worker=1",
          settled["workers_alive"] == 1, "alive=%s" % settled["workers_alive"])
    return jid


def test_i(base):
    """缩容期间时限到 → 沿用原时限强杀整组报超时。"""
    print("== I. 缩容中超时 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 4, "total": 200, "workers": 3, "delay": 1.0})
    jid = j["id"]
    wait_for(base, jid, lambda b: b["workers_alive"] == 3, 6)
    t0 = time.time()
    st, sj = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("I1 缩容受理", st == 200 and sj["state"] == "SHRINKING")
    final = wait_for(base, jid, lambda b: b["ended"], 12)
    dt = final["ended_at"] - t0 - 0.0  # 缩容在作业创建后约 1~2s 发起，按作业总时限校验
    check("I2 缩容中时限到按超时处理", final["state"] == "TIMEOUT",
          "state=%s" % final["state"])
    check("I3 超时时刻仍沿用原 4s 时限", 2.5 < dt < 5.5, "%.2fs" % dt)
    check("I4 超时后进程组清空", len(final["processes"]) == 0
          and final["workers_alive"] == 0)
    return jid


def test_j(base):
    """重复点击缩容沿用同一次；终态/非法目标被拒绝。"""
    print("== J. 缩容幂等与非法操作 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 60, "total": 30, "workers": 3, "delay": 1.0})
    jid = j["id"]
    wait_for(base, jid, lambda b: b["workers_alive"] == 3, 6)
    st, s1 = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("J1 首次缩容受理", st == 200 and s1["state"] == "SHRINKING"
          and s1["shrink_count"] == 1, "shrink_count=%s" % s1.get("shrink_count"))
    named1 = sorted(s1["shrinking_pids"])
    st, s2 = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("J2 缩容中重复点击沿用同一次（200，不重复计数、不换名单）",
          st == 200 and s2["state"] == "SHRINKING" and s2["shrink_count"] == 1
          and sorted(s2["shrinking_pids"]) == named1,
          "state=%s count=%s pids=%s"
          % (s2.get("state"), s2.get("shrink_count"), s2.get("shrinking_pids")))
    st, s3 = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 0})
    check("J3 非法目标被拒绝", st == 409 or st == 400, "status=%s" % st)

    settled = wait_for(base, jid,
                       lambda b: b["state"] == "RUNNING" and b["shrink_finished_at"], 12)
    check("J4 同一次缩容完成，存活 1 个", settled["workers_alive"] == 1)
    st, s4 = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("J5 已是单进程，再点缩容为零动作受理且不发信号",
          st == 200 and s4["workers_alive"] == 1 and s4["shrink_count"] == 2,
          "count=%s alive=%s" % (s4.get("shrink_count"), s4.get("workers_alive")))

    final = wait_for(base, jid, lambda b: b["ended"], 40)
    check("J6 作业最终完成", final["state"] == "COMPLETED")
    st, s5 = api(base, "POST", "/api/jobs/%s/shrink" % jid, {"target": 1})
    check("J7 终态后缩容被拒绝且不改动", st == 409 and s5["state"] == "COMPLETED")
    files = output_names(final["out_dir"])
    if files is not None:
        check("J8 30 张图编号齐全、无重复无缺失",
              len(files) == 30 and files == ["thumb-%03d.png" % i for i in range(30)],
              "n=%d" % len(files))
    else:
        check("J8 完成数 30/30", final["done"] == 30)
    return jid


def test_e(base, completed_id, timeout_id):
    """作业结束后，迟到的暂停/继续/缩容不能改动结果。"""
    print("== E. 迟到操作不改动结果 ==")
    _, before = api(base, "GET", "/api/jobs/" + completed_id)
    st1, _ = api(base, "POST", "/api/jobs/%s/pause" % completed_id)
    st2, _ = api(base, "POST", "/api/jobs/%s/resume" % completed_id)
    st3, _ = api(base, "POST", "/api/jobs/%s/shrink" % completed_id, {"target": 1})
    _, after = api(base, "GET", "/api/jobs/" + completed_id)
    check("E1 已完成作业拒绝暂停/继续/缩容", st1 == 409 and st2 == 409 and st3 == 409,
          "pause=%s resume=%s shrink=%s" % (st1, st2, st3))
    check("E2 已完成结果未被改动",
          after["state"] == before["state"] == "COMPLETED"
          and after["done"] == before["done"],
          "state=%s done=%s" % (after["state"], after["done"]))

    st4, _ = api(base, "POST", "/api/jobs/%s/pause" % timeout_id)
    st5, _ = api(base, "POST", "/api/jobs/%s/resume" % timeout_id)
    st6, _ = api(base, "POST", "/api/jobs/%s/shrink" % timeout_id, {"target": 1})
    _, t_after = api(base, "GET", "/api/jobs/" + timeout_id)
    check("E3 超时作业拒绝暂停/继续/缩容", st4 == 409 and st5 == 409 and st6 == 409)
    check("E4 超时结果未被改动",
          t_after["state"] == "TIMEOUT" and len(t_after["processes"]) == 0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base.rstrip("/")

    completed_id = test_a(base)
    test_b(base)
    timeout_id = test_c(base)
    test_d(base)
    test_f(base)
    test_g(base)
    test_h(base)
    test_i(base)
    test_j(base)
    test_e(base, completed_id, timeout_id)

    print("=" * 50)
    if FAILURES:
        print("失败 %d 项：%s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

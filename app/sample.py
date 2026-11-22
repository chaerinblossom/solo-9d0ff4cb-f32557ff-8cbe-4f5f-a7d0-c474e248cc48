"""内置缩略图转换样例。

主进程负责拉起若干 worker 子进程，然后自己立即退出；
worker 子进程留在同一个进程组里继续生成缩略图——
模拟真实批作业中"主进程先退、子进程还在写盘"的场景。

编号领取（支持缩容）：
- 不再按 start/step 固定分片，每个 worker 用原子创建 claim-XXX 文件的方式领取编号；
- 准备退出的 worker 只写完手头已领的图，尚未领取的编号由留下的 worker 接手；
- 领取记录落盘，每张图有且仅有一个 worker 认领，只生成一次。

用法：
  主进程: python sample.py --out DIR --total N --workers K --delay S
  worker: python sample.py --worker --out DIR --total N --delay S
"""
import argparse
import errno
import os
import signal
import subprocess
import sys
import time

from PIL import Image, ImageDraw

THUMB_SIZE = (128, 128)

# SIGTERM 到达后置位：写完手头这张就退出，不再领取新编号
_terminating = False


def _handle_sigterm(signum, frame):
    global _terminating
    _terminating = True
    print("[worker %d] received SIGTERM, will exit after the current image"
          % os.getpid(), flush=True)


def make_thumbnail(path, index):
    """生成一张"转换而来"的缩略图：先造 512x512 源图，再缩到 128x128。

    先写 .tmp 再 rename，保证进度里数到的 .png 都是写完整的。
    """
    src = Image.new("RGB", (512, 512))
    draw = ImageDraw.Draw(src)
    for y in range(0, 512, 32):
        color = ((index * 37 + y) % 256,
                 (index * 91 + y * 2) % 256,
                 (index * 53 + y * 3) % 256)
        draw.rectangle([0, y, 512, y + 31], fill=color)
    draw.text((20, 240), "SRC %03d" % index, fill=(255, 255, 255))
    thumb = src.resize(THUMB_SIZE, Image.LANCZOS)
    tmp = path + ".tmp"
    thumb.save(tmp, "PNG")
    os.replace(tmp, path)


def claim_next(out_dir, total):
    """原子领取下一个未被认领的编号，返回编号；全部领完返回 None。

    用 O_CREAT|O_EXCL 原子创建 claim-XXX 文件：同一编号只有一个 worker 能创建成功，
    因此每张图有且仅有一个 worker 认领、只生成一次。退出的 worker 不再参与领取，
    它没领过的编号自然由留下的 worker 接手。
    """
    for i in range(total):
        claim = os.path.join(out_dir, "claim-%03d" % i)
        try:
            fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                continue  # 已被其他 worker 领走，试下一个
            raise
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return i
    return None


def run_worker(args):
    pid = os.getpid()
    signal.signal(signal.SIGTERM, _handle_sigterm)
    print("[worker %d] start, claim indices from 0..%d" % (pid, args.total - 1),
          flush=True)
    while not _terminating:
        i = claim_next(args.out, args.total)
        if i is None:
            print("[worker %d] all indices claimed, finished" % pid, flush=True)
            return
        print("[worker %d] claimed %03d" % (pid, i), flush=True)
        try:
            make_thumbnail(os.path.join(args.out, "thumb-%03d.png" % i), i)
        except Exception as exc:  # 单张失败不拖垮整批，记录后继续领下一张
            print("[worker %d] thumbnail %03d failed: %r" % (pid, i, exc),
                  flush=True)
            continue
        print("[worker %d] thumbnail %03d done" % (pid, i), flush=True)
        if _terminating:
            print("[worker %d] terminating after %03d, %d images left to others"
                  % (pid, i, max(0, args.total - i - 1)), flush=True)
            return
        time.sleep(args.delay)
    print("[worker %d] exiting without claiming new indices" % pid, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--total", type=int, default=12)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--worker", action="store_true")
    args = parser.parse_args()

    if args.worker:
        run_worker(args)
        return

    os.makedirs(args.out, exist_ok=True)
    kids = []
    for w in range(args.workers):
        logf = open(os.path.join(args.out, "worker-%d.log" % w), "ab")
        # 不 setsid：worker 留在主进程的进程组里，便于作业台按组管控
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--worker",
             "--out", args.out, "--total", str(args.total),
             "--delay", str(args.delay)],
            stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT)
        logf.close()
        kids.append(proc.pid)
    # 主进程到此就退出，worker 子进程继续在后台生成缩略图
    print("[main %d] spawned workers %s; main exits now, workers keep converting"
          % (os.getpid(), kids), flush=True)


if __name__ == "__main__":
    main()

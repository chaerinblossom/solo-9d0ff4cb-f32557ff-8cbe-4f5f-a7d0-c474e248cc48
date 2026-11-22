# 缩略图批作业台

Flask 实现的 Linux 作业台：网页设置运行时限、启动内置缩略图转换样例、查看进度、暂停/继续、
**把正在运行的多进程批次缩容为单进程**。
样例中**主进程拉起 worker 子进程后立即退出，子进程留在原进程组里继续生成缩略图**，
作业台按**进程组**管控，因此主进程先退也不影响暂停、续跑、缩容和超时强杀。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

本地直跑（开发/排障）：

```bash
pip install -r requirements.txt
JOB_OUT_DIR=/tmp/jobdata python app/app.py
```

端到端实测（需服务已启动，仅依赖标准库）：

```bash
python3 tests/e2e.py --base http://127.0.0.1:8000
```

## 值班操作流程

1. 网页填「运行时限」等参数，启动转换样例；
2. 有别的任务等 CPU 时，点「缩容为单进程」——作业台向多余 worker 逐个发 `SIGTERM`，
   **被点名的 worker 只写完手头已领的图就退出，尚未领取的编号由留下的 worker 接手**，
   批次号与已出的图均保留，每张图只生成一次；页面显示**实际存活的工作进程数**，
   确认只剩 1 个即报「缩容完成」；重复点击沿用同一次缩容；
3. 需要核对时先点「暂停」——作业台向整个进程组发 `SIGSTOP` 停住写盘，
   **等全部存活进程都进入停止态后才显示「已暂停」并冻结剩余时限**（缩容中同样可暂停）；
4. 核对进度（进度条 / `GET /api/jobs/<id>`）；
5. 点「继续」——向进程组发 `SIGCONT`，**原进程（PID 不变）按冻结的剩余时限接着跑**，
   若处于缩容流程中，续跑后被点名的 worker 才真正退出，同一次缩容继续收尾。

## 缩容是怎么保证不重不漏的

- **编号领取制**（`app/sample.py`）：worker 不再按固定分片干活，而是循环用
  `os.open(claim-XXX, O_CREAT|O_EXCL)` **原子领取**编号——同一编号只有一个 worker 能创建
  claim 文件成功，因此每张图有且仅有一个 worker 认领、只生成一次。
- **优雅退出**：worker 注册 `SIGTERM` 处理函数，收到信号后只置“收尾标记”，
  把**手头已领的那张图写完**再退出，不再领取新编号；没领过的编号自然由留下的 worker 接手。
- **暂停态缩容**：对已停止（`T` 态）的进程发 `SIGTERM` 信号会排队，worker 不会立刻消亡；
  续跑 `SIGCONT` 后信号才送达，因此暂停中受理缩容不会破坏“写完手头图再退”，计时也保持冻结。
- **状态机**（`app/jobs.py`）：`RUNNING → SHRINKING → RUNNING`；
  缩容中暂停走 `SHRINKING → SHRINK_PAUSING → SHRINK_PAUSED →（继续）→ SHRINKING`；
  暂停中受理缩容走 `PAUSED → SHRINK_PAUSED →（继续）→ SHRINKING`。
  缩容全程**沿用原时限**，时限在 `SHRINKING/SHRINK_PAUSING` 等运行态照常流逝，到点仍
  `SIGKILL` 整组报超时；冻结态不计时。
- **幂等**：缩容流程未结束时重复请求直接返回同一次缩容（同一名单、不重复发信号、
  `shrink_count` 不增加）；作业已结束后再点返回 `409`，结果与产物不变。

## 已实现

- **网页作业台**：设置运行时限（另有总数/工作进程数/单张耗时参数）、启动内置转换样例、
  每秒自动刷新进度（完成数/总数、剩余时限、已运行时长、**实际存活工作进程数**、组内进程列表）、
  暂停/继续/**缩容为单进程**按钮。
- **内置转换样例**（`app/sample.py`）：主进程用 `subprocess` 拉起 K 个 worker 后**立即退出**；
  worker 用 Pillow 生成 512×512 源图并缩成 128×128 PNG，先写 `.tmp` 再 `rename`，
  进度只数完整落盘的 `.png`；编号通过 claim 文件原子领取，支持缩容交接。
- **进程组级管控**（`app/jobs.py`）：
  - 样例整体 `start_new_session=True` 启动，自成会话/进程组（pgid = 主进程 pid），
    主进程退出后残留子进程仍在组内，信号按组投递；
  - 暂停：`SIGSTOP` 整组 → 轮询 `/proc` 确认全部存活进程（排除僵尸）为 `T/t` →
    才置「已暂停/缩容已暂停」并冻结剩余时限（停止计时）；
  - 继续：`SIGCONT` 整组，用冻结的剩余时限重设截止时间，原 PID 接着跑；
  - 缩容：对多余 worker 逐个 `SIGTERM`，监控线程确认点名 PID 全部退出、存活 worker 降到
    目标数后报缩容完成；作业若先做完则直接进入「已完成」，页面直接显示作业结果；
  - 超时：监控线程在所有计时运行态检查截止时间，到点 `SIGKILL` 整组并标记「已超时」；
    暂停/缩容暂停冻结期间不判超时；
  - 终态保护：已完成/已超时/失败后，迟到的暂停/继续/缩容返回 `409`，不改动状态与产物；
  - 僵尸回收：监控线程 `waitpid(-1, WNOHANG)` 回收被 reparent 过来的孤儿，
    Compose 侧 `init: true`（tini）双保险；
  - 自然结束判定：组内存活进程清零时按产物数判定「已完成」或「失败（提前退出）」。
- **API**：`POST /api/jobs`、`GET /api/jobs`、`GET /api/jobs/<id>`、
  `POST /api/jobs/<id>/pause`、`POST /api/jobs/<id>/resume`、
  `POST /api/jobs/<id>/shrink`（body `{"target": 1}`）。
- **Docker Compose 一键启动**（`Dockerfile` + `docker-compose.yml`，产物卷 `jobs-data`）。
- **测试钩子**：创建作业时可传 `pause_confirm_delay`（秒，默认 0，页面不展示），
  人为拉长停止确认窗口，用于复现「暂停确认期间超时」。

## 实测结果

环境说明：本开发机无 Docker，`docker compose up` 未能在本机执行；
已用与容器相同的入口命令（`python app/app.py`，Python 3.11 + Flask 3.1.3 + Pillow 13.0.0）实测，
`docker-compose.yml` 通过 YAML 解析校验，页面内联脚本通过 `node --check` 语法校验。
`tests/e2e.py` 共 **64 项断言全部通过**（含 A~E 原有场景与 F~J 缩容场景，连续两轮结果一致）：

```
== A. 主进程先退、子进程继续、自然完成 ==
[PASS] A1 创建作业 | state=RUNNING pgid=1227
[PASS] A2 主进程已退出但子进程仍在跑
[PASS] A3 作业自然完成 | state=COMPLETED
[PASS] A4 进度 9/9 | done=9
== B. 暂停→冻结→原进程续跑→按剩余时限超时 ==
[PASS] B0 暂停时主进程已退出、子进程仍在 | pgid=1250 pids=[1251, 1252]
[PASS] B1 运行中请求继续被拒绝且不改动
[PASS] B2 暂停受理，进入暂停确认中
[PASS] B3 全部进程停住后显示已暂停
[PASS] B4 确认时组内进程均为停止态 | procs=[{'pid': 1251, 'state': 'T'}, {'pid': 1252, 'state': 'T'}]
[PASS] B5 已暂停时重复暂停不改动
[PASS] B6 暂停中计时停止 | remaining 4.89 -> 4.89
[PASS] B7 暂停中写盘停住 | done 6 -> 6
[PASS] B8 继续受理，恢复运行
[PASS] B9 原进程接着跑（PID 不变） | before=[1251, 1252] after=[1251, 1252]
[PASS] B10 按剩余时限超时 | state=TIMEOUT
[PASS] B11 超时时刻≈冻结的剩余时限 | resume->timeout 5.01s，冻结剩余 4.89s
[PASS] B12 超时后进程组清空
[PASS] B13 被时限打断，未完成全部 | done=16
== C. 运行中超时强杀整组 ==
[PASS] C1 超时终止 | state=TIMEOUT
[PASS] C2 超时时刻≈3s | 3.12s
[PASS] C3 进程组清空
== D. 暂停确认期间超时 ==
[PASS] D1 暂停受理，进入暂停确认中
[PASS] D2 确认暂停期间时限到，按超时处理 | state=TIMEOUT
[PASS] D3 进程组清空
== F. 运行中缩容为单进程并跑完 ==
[PASS] F0 创建作业 | state=RUNNING
[PASS] F1 缩容前实际存活 3 个工作进程 | alive=3
[PASS] F2 缩容受理进入缩容中 | state=SHRINKING target=1 pids=[1333, 1334]
[PASS] F3 点名 2 个多余 worker 退出 | shrinking_pids=[1333, 1334]
[PASS] F4 多余进程退出后报缩容完成并回到运行中 | state=RUNNING alive=1
[PASS] F5 批次号不变、已出的图保留 | batch=b1cbaad9 done 0->4
[PASS] F6 留下的是原进程之一（PID 未重建） | before=[1333, 1334, 1335] after=[1335]
[PASS] F7 缩容后作业自然完成 | state=COMPLETED
[PASS] F8 实际存活工作进程终态为 0（全部正常退出）
[PASS] F9 每张图只生成一次：12 张且编号 000..011 无重复
== G. 缩容中暂停/续跑，沿用同一次缩容与原时限 ==
[PASS] G1 缩容受理
[PASS] G2 缩容中暂停受理 | state=SHRINK_PAUSING
[PASS] G3 进入缩容已暂停且全部进程停止 | procs=[{'pid': 1406, 'state': 'T'}, {'pid': 1407, 'state': 'T'}, {'pid': 1408, 'state': 'T'}]
[PASS] G4 被点名的 worker 暂停期间仍存活（写完手头图要等续跑） | named=[1406, 1407] procs=[1406, 1407, 1408]
[PASS] G5 缩容暂停期间计时冻结、写盘停住 | remaining 59.64->59.64 done 3->3
[PASS] G6 续跑受理并回到缩容中 | state=SHRINKING
[PASS] G7 同一次缩容收尾，仅剩 1 个存活 worker | state=RUNNING alive=1 shrink_count=1
[PASS] G8 被点名 worker 均已退出 | named=[1406, 1407] procs=[1408]
== H. 暂停中受理缩容，续跑后生效 ==
[PASS] H1 先暂停受理
[PASS] H2 暂停态受理缩容，进入缩容已暂停（不恢复计时） | state=SHRINK_PAUSED remaining=59.68
[PASS] H3 缩容受理后计时仍冻结 | remaining 59.68->59.68
[PASS] H4 停止态下被点名 worker 暂不退出，仍为 3 个 | alive=3
[PASS] H5 续跑后进入缩容中
[PASS] H6 缩容完成，存活 worker=1 | alive=1
== I. 缩容中超时 ==
[PASS] I1 缩容受理
[PASS] I2 缩容中时限到按超时处理 | state=TIMEOUT
[PASS] I3 超时时刻仍沿用原 4s 时限 | 3.84s
[PASS] I4 超时后进程组清空
== J. 缩容幂等与非法操作 ==
[PASS] J1 首次缩容受理 | shrink_count=1
[PASS] J2 缩容中重复点击沿用同一次（200，不重复计数、不换名单） | state=SHRINKING count=1 pids=[1468, 1469]
[PASS] J3 非法目标被拒绝 | status=409
[PASS] J4 同一次缩容完成，存活 1 个
[PASS] J5 已是单进程，再点缩容为零动作受理且不发信号 | count=2 alive=1
[PASS] J6 作业最终完成
[PASS] J7 终态后缩容被拒绝且不改动
[PASS] J8 30 张图编号齐全、无重复无缺失 | n=30
== E. 迟到操作不改动结果 ==
[PASS] E1 已完成作业拒绝暂停/继续/缩容 | pause=409 resume=409 shrink=409
[PASS] E2 已完成结果未被改动 | state=COMPLETED done=9
[PASS] E3 超时作业拒绝暂停/继续/缩容
[PASS] E4 超时结果未被改动
==================================================
全部通过
```

另跑了一组接口级边界实测（脚本 `tests/` 外的临时用例），全部符合预期：

- 单 worker 作业点缩容：零动作受理（200），不发信号、存活仍为 1；
- `target=9` 返回 409、`target="abc"` 返回 400、不存在的作业返回 404；
- **作业创建后立刻点缩容的竞态**：首版会在“主进程已退、worker 尚未被 `/proc` 扫到”的
  空窗误判进程组退出（409/FAILED）；修复为 `shrink()` 内先轮询等待 worker 露面（≤1s，
  且确认主进程已回收、组内确无进程才认定真退出），修复后该场景正常受理并跑完 8/8；
- 修复后全量 e2e 再跑一轮，64 项仍全部通过。

缩容交接佐证（作业 F，目录 `JOB_OUT_DIR/b1cbaad9/`）：

- `sample.log`：`[main 1331] spawned workers [1333, 1334, 1335]; main exits now,
  workers keep converting`，主进程先退；
- `worker-0.log`：`received SIGTERM, will exit after the current image` →
  写完 `thumb-002` 后 `terminating after 002, 9 images left to others`；
- `worker-1.log`：手头 `thumb-000` 写完后 `exiting without claiming new indices`；
- `worker-2.log`（唯一幸存者，PID 1335）：从 `thumb-001` 一路领取到 `thumb-011`，
  `all indices claimed, finished`，未领编号确实由留下的进程接手；
- 12 个 `claim-000..011` 与 12 张 `thumb-000..011.png` 一一对应，
  `file` 确认为合法 128×128 PNG，无重复无缺失；
- 测试结束后系统僵尸进程数为 0，无残留 `sample.py` 进程，服务日志无异常。

## 遗留事项

- 本机无 Docker，`docker compose up` 未实际执行过；镜像构建与容器内运行建议在有
  Docker 的环境复核一次（入口命令与本地实测一致，风险低）。
- 页面交互通过 HTTP API + HTML/内联 JS 校验覆盖（`node --check` 通过）；
  本机无法下载无头浏览器（Playwright CDN 连接被卡住），按钮的真人点击观感未做
  浏览器自动化复核，建议有浏览器环境时走查一遍缩容/暂停/继续按钮的禁用与提示。
- 暂停确认依赖轮询 `/proc`（默认 0.2s 一档），停止确认存在亚秒级延迟；
  超时判定精度同为监控周期量级。
- 作业表在内存中，服务重启后历史作业状态丢失（产物文件与 claim 文件仍在）；
  仅支持单进程部署，多副本/多 worker 部署需要外置状态存储。
- 未做鉴权与操作审计，仅限内网值班使用；暂停/继续/缩容/启动接口无幂等键，
  依赖状态机拒绝非法操作（缩容在流程内自带去重）。
- 缩容目标固定为单进程（页面按钮），API 支持 1~8 的任意目标；
  目前只做“减员”，不支持重新拉起 worker 的“扩容”。
- `SIGTERM` 对停止态进程排队依赖 Linux 标准信号语义；若 worker 正在写图时收到信号，
  会先把当前 `.tmp → .png` 走完再退出，最坏退出延迟约为单张图片的生成耗时。
- `shrink()` 为避开“主进程刚退、worker 未在 `/proc` 露面”的空窗，持锁轮询最多 1s；
  极端情况下该请求会让监控线程与其他接口多等一个亚秒~1s 的窗口。
- 进度按产物文件数统计，未校验图片内容完整性；失败作业的产物目录（含 claim 文件）保留，
  需人工清理。

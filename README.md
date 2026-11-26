# 采集插件 CI · 批编译助手（GNU Make 4.3 管道 jobserver 演练）

给采集插件的 CI 构建加一个用 Python 写的**批编译助手 `batchcc`**。它接入
GNU Make 4.3 的**管道 jobserver**：每个批目标先用 make 已分给该配方的
**1 个隐式名额**开工；批内还有文件时，再从 jobserver 管道**借空闲令牌**
并行开更多 GCC。某个 GCC 退出并被回收后，才把**借到的同一个令牌字节原样
写回**；编译失败 / 被信号中断也保证归还。因此整个构建同时存活的 GCC 进程数
恒不超过网页选择的 `-j2` / `-j4`。

仓库里还带一个 Flask 演练页：选 `-j2` 或 `-j4`、可勾选**注入真实编译失败**、
在线看 GCC 并发曲线 / 各批令牌账 / 完整构建日志；并用 Docker Compose 一键启动。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐演练）

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000
```
页面上选择 `-j2` / `-j4`，点“开始构建”；勾选“注入样例编译失败”可触发
`#error`。构建详情页每秒轮询，展示 GCC 峰值、并发曲线、各批借还令牌数和日志，
运行中可点“**中断构建（SIGTERM）**”演示取消收尾（详见第 3 节）；也可在
`/runs/<id>/log` 查看原始日志。`./runs` 以 bind mount 挂到容器，
构建日志 / `meta.json` / `events.jsonl` 都落在宿主机 `runs/`。

> 镜像固定 `python:3.11-slim-bookworm`，其中 apt 的 `make` 正是 GNU Make
> **4.3**（更新的发行版可能带 4.4，jobserver 默认风格有变化）。

### 方式 B：本机直接跑

环境需要 `make`（4.3）、`gcc`、`python3`、Flask：

```bash
pip install -r requirements.txt          # 或系统已装 Flask 可跳过
python3 web/server.py                    # 默认 0.0.0.0:8000，可用 PORT 改端口
```

不用网页，也可以直接命令行构建样例：

```bash
python3 tools/gen_sample.py              # 生成内置 C 样例（Makefile 也会兜底）
make -C sample -j4 all                   # 成功构建
make -C sample -j2 FAIL=1 all            # 注入失败，观察令牌仍如数归还
```

取消 / 中断演示（对运行中的批编译助手发 SIGTERM）：

```bash
# 终端 A：跑一次 -j4 构建
make -C sample -j4 all

# 终端 B：向正在跑的批编译助手发 SIGTERM（只打 batchcc，不动 make）
#   [.] 让 pkill 的正则不匹配它自己的命令行；也可用 pgrep 先确认 pid：
#   pgrep -af 'tools/batchcc[.]py'
pkill -TERM -f 'tools/batchcc[.]py'

# 观察：日志出现“取消清理开始 … 清理完成”，两批各打出
# SUMMARY ... cancelled=1 rc=143，借/还令牌数相等；make 退出码 2 且
# 收尾没有 INTERNAL 令牌错误，全机不再有本次构建的 GCC。
```

> 注意：不要写成 `pkill -TERM -f 'tools/batchcc.py'` 并在同一行/同一脚本里
> 执行——`-f` 会匹配到承载该字符串的 shell 自身。交互终端里通常没事，但
> 用 `[.]` 更稳妥。

网页上等价操作：构建详情页点“**中断构建（SIGTERM）**”，或
`curl -X POST http://127.0.0.1:8000/runs/<id>/cancel`。

### CI 自检（单元测试 + Web 取消 + 真 make 六场演练）

```bash
./ci.sh
# 或：
python3 tests/test_batchcc.py             # 令牌协议 + 取消收尾确定性单测（假编译器）
python3 tests/test_web_cancel.py          # Web 中断构建端到端（Flask + 真 make）
python3 tests/drill.py                    # 真 make -j2/-j4 × 成功/失败 + 两场 SIGTERM 取消
```

---

## 2. 内置 C 样例（两个批目标 + 一个普通 GCC 目标）

```
sample/
├── Makefile
└── src/
    ├── alpha/modbus_channel_01..06.c   # 批目标 batch-modbus（6 个编译单元）
    ├── beta/mqtt_parser_01..06.c       # 批目标 batch-mqtt（6 个编译单元）
    ├── normal/loader.c + workload.inc  # 普通 GCC 目标 loader.o（一条普通规则）
    └── plugin_sdk.h
```

- `batch-modbus`、`batch-mqtt`：配方调用 `tools/batchcc.py` 批量并行编译。
- `$(LOADER_OBJ)`：**普通 GCC 目标**，一条没有 `+` 的最普通 `$(CC) -c` 规则，
  只占 make 给它的一个 `-j` 名额，不直接碰 jobserver。
- 最后 `$(CC) -shared ...` 链出 `sample/build/collector-plugin.so`。
- 每个单元含数百个数值函数，让真实 GCC 存活约 0.3–1.3s，便于 `/proc`
  采样稳定看到并行重叠（上限正确性不依赖编译耗时）。
- `modbus_channel_03.c` 内有
  `#ifdef DRILL_INJECT_FAILURE / #error "DRILL FAILURE ..."`；
  网页勾选后 Makefile 传 `-DDRILL_INJECT_FAILURE=1`，产生**真实的 GCC 失败**。

---

## 3. 工作原理与 Make 4.3 的关键“机关”

GNU Make 手册 “POSIX Jobserver Interaction” 的要求这里全部落实。但在
**Make 4.3** 上有一个容易踩的版本细节（读 `make-4.3/src/posixos.c` 与
`commands.c` 并实测确认）：

1. make 创建管道，把 `--jobserver-auth=3,4` 放进 `MAKEFLAGS`；
2. 但它给两个 fd 设置了 `O_CLOEXEC`，且默认**不**让配方子进程继承，
   只在 `jobserver_pre_child(recursive=1)` 时临时 `fd_inherit()`；
3. `recursive` 仅当配方行带 **`+` 前缀**（或命令行含 `$(MAKE)` 字样）。

所以两个批目标的配方**必须**以 `+` 开头：

```make
batch-modbus:
	+$(PYTHON) $(TOOLS)/batchcc.py --group modbus \
	    --cc "$(CC)" --cflags "$(PIC_CFLAGS)" \
	    --output-dir $(BUILD)/modbus -- $(ALPHA_SRCS)
```

若漏写 `+`，batchcc 仍能从 `MAKEFLAGS` 看到 `3,4`，但 `fcntl(F_GETFD)`
会拿到 `EBADF`。此时它按手册提示打印 WARNING，并**退化为只用隐式名额**
（批内串行），不会卡死：

```
[batchcc:noplus] WARNING: MAKEFLAGS 给出 --jobserver-auth=3,4，但 fd 已关闭；
GNU Make 4.3 默认对 jobserver fd 设置 O_CLOEXEC，请在调用 batchcc 的配方行加 '+' 前缀
[batchcc:noplus] SUMMARY ... peak_gcc=1 borrowed=0 returned=0 rc=0
```

### 并发 / 令牌不变量

`-jN` 时 make 预放 `N-1` 个令牌，自己保留 1 个自由名额。对任意时刻：

- 每个运行中的批助手有 **≤1 个隐式 GCC**（对应 make 为该配方保留的槽）；
- 批内每个额外 GCC 都严格对应一次成功的管道 `read(...,1)`；
- 每个这样的令牌在对应 GCC 被 `waitpid` 回收后，用**当初读到的同一字节**
  `write` 回 fd4（不假设令牌都是 `+`，单测用 `X/Y/Z` 不同字节验证）；
- 隐式名额**不**写回。

因此全部 N 个名额恰好覆盖：make 配方槽（含普通 GCC）+ 各批隐式 GCC +
各批借来的 GCC，**全机构 GCC 数 ≤ N**。make 收尾还会执行
`1 + jobserver_acquire_all() == master_job_slots` 自检：泄漏（少还）或
多还都会打出 `INTERNAL: Exiting with ... jobserver tokens ... should be N!`。

读端在 Linux/Make4.3 下实际是 `O_NONBLOCK`；助手用 `select(0 超时)` +
捕获 `EAGAIN` 非阻塞借令牌，且**不**改 `O_NONBLOCK`（该文件状态与父 make
共享），避免影响 make 自身的 pselect 循环。调度为单线程事件循环：先填满
隐式槽，再尽量借空闲令牌，随后阻塞 `waitpid` 等任一 GCC 退出并回收、还令牌，
再用 `WNOHANG` 排空僵尸进程。

### 取消 / 中断收尾（SIGINT / SIGTERM）

旧实现把取消做成“信号处理器里 `raise BuildInterrupted`”，有两个真实缺陷：
信号可能落在 `Popen` 与子进程登记之间，把已借到的令牌“丢”在账外；清理期间
再来一个 SIGTERM 会从 `terminate_all()` 里再次抛出，栈回溯直接退出、连
summary 都写不出。现在改为**信号只置标志 + 自唤醒管道**：

1. 进程一起手（`import signal` 之后、其余导入之前）就抢装最早的守卫；解释器
   启动 / 导入期间到达的 SIGTERM 也不会按默认动作立刻杀进程。`main()` 再用
   `CancelGuard` 接管，收到的信号转交到同一状态里。
2. 信号处理器**绝不**抛异常，只记 `signum` 并让 `signal.set_wakeup_fd` 写入
   自唤醒管道；主循环 `select` 被叫醒后进入取消分支。重复 SIGTERM（含清理
   期间）只追加记录，清理照常走完。
3. 取消分支立即**停止派发**（不再 `Popen` 新 GCC），然后：
   - 已借到、但还没开工的令牌（`lease.pid is None`，含“借用瞬间被取消”的
     窗口）**原样归还**；
   - 对所有已启动 GCC 的**进程组**（`start_new_session=True`，含 `cc1/as`）
     先 SIGTERM，4s 宽限后仍未回收则 SIGKILL；
   - 每个用过的令牌在对应 GCC 被 `waitpid` 回收后才原样写回；
   - 每个令牌用 `_TokenLease` 记账，`release` 最多成功一次，杜绝少还 / 多还。
4. 清理完成后以 **`128 + signum`**（SIGTERM=143、SIGINT=130）退出；正常构建
   与编译失败路径的退出码不变（失败仍为 1）。
5. 写回令牌遇 `EINTR` / 短暂 `EAGAIN` 会重试而不是丢弃，避免偶发少还触发
   make 收尾的 `INTERNAL ... jobserver tokens` 校验。

Web 演练台在构建详情页提供“**中断构建（SIGTERM）**”按钮（`POST
/runs/<id>/cancel`），只向真正的 `python … batchcc.py` 进程发信号（不误伤
`sh -c` 包装层，也不直接打 make），因此日志里看到的是助手自己打印的
“取消清理开始 / 清理完成 / SUMMARY”，而不是笼统的 `Terminated`。

---

## 4. 实测结果

环境：Debian 12（容器/本机同一用户态）、GNU Make **4.3**、gcc 12.2、
Python 3.11。采样器每 20ms 扫一次 `/proc/*/exe`，按 `gcc` / `gcc-NN`
匹配 GCC **驱动进程**（不含 `cc1/as/ld`），只统计 ppid 链能回溯到本次
`make` 根进程的子树、跳过 `Z` 僵尸态，并排除“父进程也是 gcc”的 fork→exec
残影（高频狩猎证实：极偶尔会抓到 gcc 刚 fork、尚未 exec 成 `cc1` 的子进程，
其 cmdline 往往已经是 cc1；它不是额外编译槽）。因此采样数与编译槽 1:1。
开发期用“全机 + 不过滤嵌套”的粗采样曾偶发读到一次 `5/4`，分别定位为宿主
外部 gcc 与上述 fork 残影；加了子树归属和顶层过滤后，连续多轮每场都稳定
等于或小于 `-j`。

### `python3 tests/test_batchcc.py`：9/9 通过

```
# 令牌协议（原 5 项）
test_no_jobserver_runs_serial_on_implicit_slot  ... ok
test_empty_pipe_still_compiles_one_at_a_time    ... ok   # 管道空：隐式名额串行
test_two_borrowed_tokens_..._to_three           ... ok   # 1 隐式 + 2 令牌 => 峰值 3，原字节 XY 如数归还
test_failure_still_returns_exact_tokens         ... ok   # 失败后 A/B/C 原字节全部回管
test_closed_auth_warns_and_falls_back_...       ... ok   # 漏 '+' 的 EBADF 场景
# 取消（新增 4 项）
test_sigterm_stops_dispatch_and_returns_every_token ...... ok  # rc=143；停派发、GCC 全回收、令牌全还
test_repeated_sigterm_during_cleanup_still_finishes ...... ok  # 清理期间连发 25 个 SIGTERM，仍完整收尾
test_sigint_uses_130_and_cleans_up ...................... ok  # SIGINT => rc=130，同样还清令牌
test_cancel_while_token_borrowed_but_before_spawn ....... ok  # “借到令牌、尚未开工”的窗口 => 该令牌原字节归还
Ran 9 tests ... OK
```

取消单测的硬断言：退出码 `128+signum`；恰好一条 `summary` 且
`cancelled=true`；`borrowed_tokens == returned_tokens`、`outstanding_tokens == 0`；
管道里**恰好**剩下原来那几个字节；每个 `start` 都有配对的 `finish`（即全部
`waitpid` 回收）；`borrow`/`return` 事件数等于 summary 的借 / 还计数；“借到
未开工”用例还要求 `unused_tokens >= 1` 且日志里恰有一条 `unused-on-cancel`
（或 `cancelled-before-spawn`）归还事件。

### `python3 tests/test_web_cancel.py`：1/1 通过

用 Flask test client 走真实链路：`POST /build` 起 `-j4` 构建 → 800ms 后
`POST /runs/<id>/cancel` 向运行中的 batchcc 发 SIGTERM → 轮询 API 直到结束。
实测最终 `verdict=cancelled_ok`、`cancelled=true`、`borrow_return_ok=true`、
`outstanding_tokens=0`、`leftover_gcc=[]`、`token_sanity_ok=true`；日志含
“取消清理”“SUMMARY”且无 `INTERNAL`。

### `python3 tests/drill.py`：DRILL PASS（含取消两场）

| 档位 | 注入失败 | make rc | /proc GCC 峰值/上限 | 令牌 sanity | 各批 peak / 借=还 |
|---|---|---:|---:|---|---|
| `-j2` | 否 | 0（链出 .so） | **2 / 2** | 无 INTERNAL | modbus 1、mqtt 1；borrowed 全 0 |
| `-j4` | 否 | 0（链出 .so） | **4 / 4** | 无 INTERNAL | 两批 peak 2~3；借/还 2=2、4=4 |
| `-j2` | 是 | 2 | **2 / 2** | 无 INTERNAL | modbus 1（1 失败 3 未开工）；mqtt 借 2 还 2 |
| `-j4` | 是 | 2 | **4 / 4** | 无 INTERNAL | mqtt peak 3、借 3 还 3；失败批借 0 还 0 |
| `-j4` | **SIGTERM 取消** | 2 | **4 / 4** | 无 INTERNAL | 两批 `cancelled`、started<12、借=还、outstanding 0、无残留 GCC |
| `-j2` | **SIGTERM 取消** | 2 | **2 / 2** | 无 INTERNAL | 同上 |

取消两场是向运行中的 **batchcc**（而非 make）发 SIGTERM 连发 3 次；硬校验
包括：找到了运行中的 batchcc、各批 `cancelled=true`、`borrowed==returned`、
`outstanding==0`、make 无 `INTERNAL`、取消后全机无本样例 GCC 存活、峰值未越界。

要点：

- `-j2` 成功时两个批各占隐式名额，管道里没有空闲令牌，所以两批都串行，
  全局峰值正好 2；
- `-j4` 成功时除初始空闲令牌外，先完成的普通目标 / 批会让 make 把名额
  放回管道，仍在编译的批随即“借空闲名额”把批内并发提到 2–3，全局峰值 4；
- 失败场 make rc=2、日志含 `DRILL FAILURE`，失败批停止开新文件，但在跑的
  GCC 全部回收、令牌全部归还；存活的另一批还能借到 make 释放的名额；
- 四场日志均无 `INTERNAL ... jobserver tokens` / `jobserver unavailable`，
  即 make 主进程收尾令牌总账正确。

Flask 链路也用 test client 与真实 HTTP（`POST /build`、轮询
`/api/runs/<id>`、`/runs/<id>/log`）各跑过 `-j2/-j4` 成功与失败，
判定分别为 `success` / `injected_failure_ok`，峰值与令牌字段同上。

### 网页“中断构建”实测（本机 `python3 web/server.py` + 真实 HTTP）

本环境无 Docker（见第 6 节），故用与 `docker compose up` 等价的入口实测：

```
$ curl -X POST -d jobs=4 http://127.0.0.1:8000/build        # 302 → /runs/<id>
$ curl -X POST http://127.0.0.1:8000/runs/<id>/cancel
  {"ok":true,"run_id":"…","signalled":[2891,2889]}
$ curl http://127.0.0.1:8000/api/runs/<id>
  status done  verdict cancelled_ok  rc 2  cancelled True
  peak 4  cap_violated False  token_sanity_ok True  borrow_return_ok True
  outstanding 0  leftover_gcc []
  batch mqtt   started=5 ok=2 terminated=3 borrowed=3 returned=3 unused=0 outstanding=0 cancelled=True exit_code=143
  batch modbus started=2 ok=1 terminated=1 borrowed=0 returned=0 unused=0 outstanding=0 cancelled=True exit_code=143
```

`/runs/<id>/log` 中可见（节选）：

```
[batchcc:mqtt] 取消清理开始（signal 15）：停止派发；在跑 GCC 3 个，未归还令牌 2 个
[batchcc:mqtt] FINISH pid=2904 mqtt_parser_03.c rc=143 157ms -> 原样归还令牌 '+'
[batchcc:mqtt] 清理完成：全部 GCC 已回收，令牌已归还 3/3（其中未开工归还 0）
[batchcc:mqtt] SUMMARY total=6 ok=2 failed=0 abandoned=1 peak_gcc=3 borrowed=3 returned=3 used=3 unused=0 cancelled=1 rc=143
[batchcc:modbus] SUMMARY total=6 ok=1 failed=0 abandoned=4 peak_gcc=1 borrowed=0 returned=0 used=0 unused=0 cancelled=1 rc=143
make: *** [Makefile:59: batch-mqtt] Error 143
make: *** Waiting for unfinished jobs....
make: *** [Makefile:55: batch-modbus] Error 143
```

`events.jsonl` 的令牌账逐笔可核（mqtt 批）：`borrow`×3 → `return`×3（每条
`used=true, ok=true, reason=gcc-reaped`），`cleanup_done{outstanding:0,
borrowed:3, returned:3}`；日志无 `INTERNAL`。

`pkill -TERM -f 'tools/batchcc[.]py'` 直接对运行中助手发信号的演示同样实测：
`verdict=cancelled_ok rc=2 outstanding=0 leftover=[]`，两批 `cancelled=True` 且
`borrowed==returned`。

---

## 5. 目录说明

```
tools/batchcc.py       核心：jobserver 客户端 + 批调度器 + CLI + JSONL 事件
tools/procsampler.py   /proc GCC 并发采样器（Web 与 drill 共用的独立旁证）
tools/gen_sample.py    内置 C 样例工作负载生成器
sample/Makefile        两个 '+' 批目标 + 一个普通 GCC 目标 + 链接
web/server.py          Flask：构建管理、meta/日志、API、采样
web/templates/         演练台页面（档位选择 / 并发曲线 / 令牌账 / 日志）
tests/test_batchcc.py  令牌协议 + 取消收尾的确定性单测（自控管道 / 不同字节 / 假慢编译器）
tests/test_web_cancel.py Web 端“中断构建”端到端测试（Flask test client + 真 make）
tests/fakecc.py        可设睡眠 / 失败的假编译器
tests/drill.py         真 make 四场演练 + 两场 SIGTERM 取消 + 硬校验
Dockerfile             python:3.11-slim-bookworm + make4.3 + gcc
docker-compose.yml     http://127.0.0.1:8000，挂载 ./runs
ci.sh                  CI 入口：单测 + Web 取消 + drill
```

每次网页构建产物：`runs/<时间-id>/{meta.json,build.log,events.jsonl}`。

---

## 6. 已知限制 / 未完成项（如实说明）

1. **本环境没有 docker / docker compose 可执行文件或守护进程**（`docker`、
   `podman`、`buildah` 均不存在，也没有 `/var/run/docker.sock`），因此
   `docker compose up --build` 没能在交付环境里实际 build/up 验证。
   `docker-compose.yml` 已用 PyYAML 解析核对；Dockerfile 用的是与本机一致的
   bookworm + Make 4.3 + gcc12。**本次演练用等价的本机路径完成**：实际启动
   `python3 web/server.py`，用真实 HTTP（`curl`）`POST /build` 起 `-j4` 构建、
   `POST /runs/<id>/cancel` 中断，并从 `/runs/<id>/log` 与 `api/runs` 核对
   中断日志与令牌账（结果见第 4 节）。容器实跑仍需在有 Docker 的机器上确认。
2. 没有浏览器 / 截图环境，页面只验证到模板渲染、HTTP 200、接口数据正确；
   前端 JS（轮询、SVG 曲线、中断按钮）未做真实浏览器点击验证——中断按钮
   对应的后端路由已用 `curl` 与 Flask test client 实测（见第 4 节）。
3. `/proc` 20ms 采样是**外部旁证**（已按 make 进程子树过滤、排除僵尸），
   可能漏掉极短命的越界；并发上限的严格保证来自第 3 节的令牌协议，而非采样。
   样例负载下多轮四场都稳定采到峰值恰为 `-j`，但不保证任意机器 / 调度时序
   都能采样到满额（只保证永不超 `-j`）。
4. SIGINT/SIGTERM 的取消路径现在有确定性单测（4 项）、Web 端到端（1 项）和
   真 make 两场取消演练。一个**已知边界**：Python 解释器启动最初 ~10–20ms
   （还没执行到本文件 `import signal`）内到达的 SIGTERM 仍按默认动作处理，
   进程会以 `-15` 退出。此时尚未 spawn 任何 GCC、也没借任何令牌，因此**不会**
   泄漏进程或令牌，只是没有本助手的 summary；从 `batchcc.py` 导入起往后
   （含全部借/还令牌、Popen、清理阶段）都在守卫覆盖内。
5. 目前只支持 Make 4.3 的**管道**风格 `--jobserver-auth=R,W`；检测到 4.4 的
   `fifo:PATH` 会提示并退化为隐式串行，未实现 FIFO 客户端。
6. 按约定**未创建 git commit**；所有改动都在工作区，可用 `git status` /
   `git diff --no-index /dev/null <file>` 核对。`sample/build/`、
   `runs/*`（保留 `.gitkeep`）、`__pycache__` 已加入 `.gitignore`。

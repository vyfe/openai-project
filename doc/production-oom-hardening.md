# 生产环境 OOM 崩溃加固（openai-project 后端）

> 适用：新加坡原服务器 `43.134.239.126`（`lighthouse`），后端 uWSGI 监听 `127.0.0.1:39997`，
> nginx 反代到 `api.chat-h.cc`。

## 1. 事故背景

2026-11-26 21:18，openai-project 后端 uWSGI 被 OOM Killer 杀掉，**服务离线 37 小时**，
期间没有任何自动恢复（服务器上没有 systemd unit、`lighthouse` 用户 crontab 为空）。

### 1.1 直接证据

```bash
# 内核日志
sudo journalctl --since "30 days ago" | grep "Out of memory: Killed process"
# → 30 天 63 次 OOM，其中 60 次杀的是 uwsgi

# uWSGI 日志（cyf/project/server/logs/platform/uwsgi.log）
grep -c DAMN uwsgi.log
# → 152 次 "DAMN ! worker N died, killed by signal 9"

# 最后一次崩溃
Thu Nov 26 21:18:31 2026 - uWSGI worker 2 error: the master disconnected from this worker.
```

### 1.2 根因链

| 环节 | 事实 |
| --- | --- |
| 机器内存 | 1713MB RAM + 1024MB swap（长期 100% 占满）；同机还有 6 个 docker 容器（grafana 208MB / postgres 93MB / teslamate …） |
| uWSGI 常驻内存 | 单 worker RSS 从 130MB 单调涨到 300~500MB，**永不回收** |
| 触发点 | 每小时 :40 的量化 `data_sync` → Agent 回传 bundle → `POST /quant/client/tasks/report` 耗时 **117 秒 CPU**、内存 +114MB |
| 最后一根稻草 | 21:17 部署 tesla-dashboard 跑 `docker build`，`docker-buildx invoked oom-killer` → master 21:18 被杀 → worker 报 "master disconnected" → 整体下线 |
| 放大器 | 无 systemd / 无 crontab 看门狗，master 一死就再没起来 |

### 1.3 内存去哪了

| 来源 | 量级 | 说明 |
| --- | --- | --- |
| `upsert_daily_indicators` 全量重算 | ~114MB / 次 | 每次日线导入都把 22 只标的的**全历史**指标重算，约 13.7 万条 record 全部堆在 `all_records` 列表里再分批写库 |
| `quant/db.py` 的 SQLite `cache_size = -64*1024` | 64MB / 连接 | 每条连接 64MB 页缓存，master + 2 worker × 多线程叠加 |
| `conf/uwsgi.ini` 的 `buffer-size=52428800` | 50MB | uWSGI 日志缓冲 |
| `exchange_calendars`（依赖 pandas + scipy/OpenBLAS） | ~66MB / 进程 | `service/quant/trade_calendar_service.py` 模块级 import，拖 pandas 进每个 uWSGI 进程 |

---

## 2. 已落地的加固

### 2.1 `cyf/project/server/conf/uwsgi.ini`

```ini
buffer-size=8388608        ; 50MB → 8MB
max-requests=300           ; 到量后 respawn worker
max-requests-jitter=50
env = OPENBLAS_NUM_THREADS=1
env = OMP_NUM_THREADS=1
env = MKL_NUM_THREADS=1
```

- `max-requests` 是**关键**：uWSGI 不会主动释放 SQLite 页缓存 / 内存碎片，
  进程 RSS 只涨不跌；respawn（fork 自 master，不重新 import app，几乎无开销）能把它压回基线。
- BLAS 线程数限制：OpenBLAS 默认按核数开线程、各占一块缓冲区，小内存机器上会额外吃掉几百 MB 虚拟内存。

### 2.2 `cyf/project/server/quant/db.py`

```python
"cache_size": -8 * 1024,   # 原 -64 * 1024（64MB/连接）
```

### 2.3 `cyf/project/server/service/quant/trade_calendar_service.py`

`exchange_calendars` 改成**懒加载**（`_get_calendars()` + 模块级缓存）。
该库依赖 pandas + scipy/OpenBLAS，import 一次实测吃掉 **66MB RSS**；
模块级导入会让每个 uWSGI 进程都背这份常驻内存。改后 pandas 不再出现在 worker 的 `/proc/<pid>/maps` 里。

### 2.4 看门狗 `keepalive-server.sh`

仓库根目录 `keepalive-server.sh`，挂到**宝塔「计划任务」**（每 1 分钟，`flock` 防重入）：

- 探活 `http://127.0.0.1:39997/health`，异常则拉起 uWSGI；
- 残留进程先 `pkill` 再拉起；
- **冷却语义**：只对「拉起后仍未就绪」的失败重试退避 180s；
  「服务正常跑着之后又被杀掉」属于必须立刻恢复的场景，不受冷却限制。
  （初版把冷却做成了"距上次启动 180s 内一律跳过"，导致崩溃后恢复要等 2 分钟以上，已修正。）

实测：`kill -9` 掉全部 uWSGI 进程后，**35 秒**内被自动拉起并恢复 `/health` 200。

宝塔任务由面板自身的 `AddCrontab` API 创建（`/www/server/panel/class/crontab.py`），
脚本落在 `/www/server/cron/<md5>`，crontab 行落在 root 的 `/var/spool/cron/root`，
面板「计划任务」列表可见可管理（本机任务 id=22，名称 `openai-server后端守护`）。

> **部署时必须先暂停这个看门狗**：`start-prod.sh --backend-only --rest` 会先 kill 旧 uWSGI
> 再解压 `server.tar.gz`，看门狗如果在这期间抢先拉起 uWSGI，进程会读到解压到一半的代码。
> 用 `bt_task.sh pause/resume` 控制。

> **踩坑 1**：`pkill -f "uwsgi.*--ini"` 会连**自己这条 ssh 命令行**一起匹配并杀掉（命令行里含该字符串），
> 表现为命令执行到一半没输出。正确写法是用 PID 或字符类规避自匹配：
> ```bash
> PIDS=$(pgrep -f "[u]wsgi --ini"); for p in $PIDS; do kill $p; done
> ```

> **踩坑 2**：`tar` 会原样保留权限。本地 `keepalive-server.sh` 若是 600，
> 部署到服务器后看门狗就没了可执行位，宝塔任务会静默报 Permission denied。
> 部署脚本已内置 `chmod +x` 兜底。

> **踩坑 3（安全）**：`worker/quant_data_agent.py` 由 `start-prod-quant` 以
> `--password <明文密码>` 方式拉起，每 15 秒一次，`ps` 对同机任何用户可见
> （本次排查中在 `pgrep -af` 输出里直接看到了密码）。后续应改为从
> `$HOME/openai-project/.quant-credentials`（600）或环境变量读取，不走命令行参数。

### 2.5 生产机不要跑 `docker build`

2026-11-26 21:17 的看板重建直接吃掉了最后一点内存余量，把 uWSGI master 挤爆。
构建应在本地完成，或先临时加 swap / 给 docker build 限内存。

---

## 3. 根治：指标全量重算（已修复）

### 3.1 问题

`cyf/project/server/service/quant/indicator_service.py` 的 `upsert_daily_indicators`：

```python
all_records: list[dict] = []
for symbol in symbols:
    bars = _load_bars(symbol, adjust_flag, target_date)   # 全历史
    all_records.extend(_indicator_records_for_symbol(...))   # 全历史指标
```

- 27 只标的 × 约 477 根日线 × 13 个指标 ≈ **13.4 万条 record**，
  全部驻留内存后才分批写库 → 单次导入 **+114MB**；
- `_compute_indicator_snapshot` 是 **O(N²)**（每根 bar 重建整个前缀并重算 MACD EMA），
  且同一份全历史被算 **3 遍**（主快照 / 底结构 / 顶结构各算一次）→ 单次导入 **126~136 秒 CPU**；
- `params_json` 是常量却在循环里逐条 `json.dumps`（13 万次序列化）。

### 3.2 修法

1. **增量重算**：`upsert_daily_indicators(..., since_date=None)` 新增入参，
   按 `trade_date >= since_date` 过滤输出；`import_bundle` 用本次导入的最小 `trade_date` 传入。
2. **快照复用**：一次 `_compute_indicator_snapshot` 后，把 `macd_dif` 序列
   （`_macd_dif_series`，与 bars 等长对齐）复用给底/顶结构函数——
   底/顶结构只需要 macd_dif，而 macd 参数不受 `{"ma_windows": [], "boll_window": 20}`
   这类 override 影响，DIF 值与主快照完全一致。
   这与读路径 `compute_indicators` 的既有做法一致（那里早就这么干了，写路径漏了）。
3. **常量外提**：`params_json` 提到模块级预序列化；`created_at/updated_at` 每次调用只取一次。

### 3.3 为什么等价

所有指标都是**因果**的：

| 指标 | 依赖窗口 |
|---|---|
| MA / BOLL | `[i-window, i]` |
| MACD | `[i, i]` 起的 EMA 递推（只向后） |
| KDJ | `[i-n, i]` |
| 九转（TD） | `[i-lookback, i]` |
| 底/顶背离 | `[i-lookback, i)` |

某日指标只依赖**不晚于该日**的 bar。而导入的 bundle 只覆盖 `[start_date, end_date]`，
更早的 bar 根本没被改动 → 更早日期的指标值不可能变化，跳过重写是等价变换。

唯一副作用：历史缺失行不再被"顺带修复"（原本全量重写会补齐它们）。

**实测等价性校验**（27 只标的真实数据，副本库上跑）：

```
旧实现（全量）行数: 134180
新实现（增量 since=2026-11-16）行数: 2902
两边都有的行: 2902，值不一致: 0
只在新实现出现的行: 0
旧实现落在窗口内的行: 2902  新实现: 2902  一致: True
结论: ✅ 完全等价
```

### 3.4 效果

| 指标 | 改造前 | 改造后 |
|---|---|---|
| 日线导入耗时 | 126~136 秒 | **30.1 秒**（↓4.3×） |
| 导入时 worker 内存增量 | **+114MB** | **+15MB**（↓7.6×） |
| 单次写入行数 | 134,180 | **2,902**（↓46×） |
| 全量重算路径内存 | +38MB | 0（增量路径实测 -3MB） |

线上实测（2026-11-28 11:00:18 部署后首次日线导入）：
`POST /never_guess_my_usage/quant/client/tasks/report => generated 1487 bytes in 30123 msecs`，
处理该请求的 worker RSS 198MB → 214MB，全程无内存尖峰。

### 3.5 仍未做的优化（可选）

`_compute_indicator_snapshot` 本身仍是 O(N²)。可以改成增量维护 EMA/KDJ 状态，
但必须逐位复刻现有递推的初始化与运算顺序，否则 MACD/KDJ 的数值会变——
而指标是量化策略的输入，会影响交易信号。**当前 30 秒可接受，暂不动。**

---

## 4. 其它发现

- **量化 agent 用命令行传明文密码**：`worker/quant_data_agent.py` 被
  `start-prod-quant` 以 `--password <明文>` 拉起，每 15 秒一次，
  `ps` 对同机任何用户可见。应改为从 `$HOME/openai-project/.quant-credentials`（600）或环境变量读取。
- **日志体积大**：`logs/platform/uwsgi.log` 已 181MB、`logs/quant/` 整个目录 586MB，
  `logs/quant/agent.log` 72MB（服务停机期间全是 ConnectionRefused 堆栈）。
  宝塔有「llm site--日志归档」任务（id=11，每 5 分钟）跑 `archive_logs.py`，可关注其覆盖范围。

---

## 5. 排查速查

```bash
# 1) 进程与内存
ps -eo pid,rss,vsz,etime,cmd | grep "[u]wsgi --ini"
free -m

# 2) 内存构成（匿名内存=Python 堆；文件映射=可回收页缓存）
grep -E "RssAnon|RssFile" /proc/<pid>/status

# 3) 是否加载了重量级库
grep -c "pandas" /proc/<pid>/maps

# 4) OOM 记录
sudo journalctl --since "7 days ago" | grep "Out of memory: Killed process"

# 5) uWSGI 崩溃/耗时
grep -c DAMN logs/platform/uwsgi.log
grep "tasks/report" logs/platform/uwsgi.log | tail -5   # 耗时 100s+ 即命中全量重算

# 6) 服务探活
curl -s http://127.0.0.1:39997/health
curl -sk https://api.chat-h.cc/health
```

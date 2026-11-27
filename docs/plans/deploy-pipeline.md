# Deploy & release pipeline — `octo-deploy`

> **Status:** in-progress — 设计已定、尚未实现：不可变 release + 脱离 cgroup 的部署 run、canary、drain、自动回滚，以及给 Octopus 自己用的 `octo-deploy` CLI。
>
> **已定（2026-11-27）：** ① 去 sudo 用 user unit + `enable-linger`（§9）；② bak 跑最新正式版本 tag，octo 跑 main（§8）；③ 门禁默认 hermetic pytest + vitest + tsc；④ drain 默认 10 分钟，超时就放弃这次部署（不强制）；⑤ 只有实例 owner 能部署，agent 调 `deploy`/`rollback` 要先经人确认。

## 1. 现状和真正的问题

| 实例 | 域名 | 端口 | 代码从哪跑 | 数据 |
|---|---|---|---|---|
| `octopus-next.service` | octo.endlex.ai（日常） | 8090 | `~/octopus-user-1.0`（**就是开发 worktree，main 分支**） | `~/.octopus-dev/`（serve.env 里全是绝对路径） |
| `octopus.service` | bak.endlex.ai（退路） | 8080 | `~/Octopus`（detached 在 `app-1.2`） | `~/octopus.db` + `~/.octopus/`（相对路径，CWD=`~`） |

部署今天 = 在机器上 `git pull && bun run build && sudo systemctl restart`。具体的毛病：

1. **生产跑在开发目录里。** 在 `~/octopus-user-1.0` 里改一行 Python，下次重启就上线了；`bun run build` 一跑，`web/dist/` 当场就换了（SPA 是直接从磁盘读的）。没有"版本"这个概念，也就没法回滚。
2. **重启要 sudo**，而且必须有人在终端里输密码，所以不可能从网页上触发。
3. **重启会杀掉正在跑的 turn。** `session_manager` 不会恢复被打断的 turn（只有 research 有 `recover_interrupted`）。今天唯一的保护就是"别在 agent 干活时重启"。
4. **它在自己身上动刀。** 一个 Octopus Application 的 backend 是 `octopus serve` 的子进程；如果它直接跑 `systemctl restart`，执行部署的那个进程也会被一起杀掉，跑到一半停住。
5. **构建不可复现。** 没有 `uv.lock`，每次 `pip install` 可能装出不一样的依赖树。
6. **没有发布纪律。** 现在的 tag（`agent-0.x`、`app-1.x`、`session-1.0`、`user-1.0`）都是手打的，没有 release notes，也看不出哪个 tag 测过、哪个上过线。

## 2. 目标

- 从网页（一个 Octopus Application）对任意一个实例执行一次部署，能实时看到每一步、每一行日志，**看着自己的服务器重启也不断线**。
- 每次部署都是一个**不可变的 release**，可以一条命令回滚（数据库也能回滚）。
- 测试没过、新版本起不来、上线后健康检查失败——这些都**不会**让实例停在坏掉的状态。
- 提供 CLI，第一使用方是 Octopus 本身（app backend，也包括 agent），所以输出以 JSON 为主，人读是第二位。
- 不需要手输 sudo。

非目标见 §10。

## 3. 总体结构

```
  Octopus Application "Deploy"  ──(app backend 调用)──►  octo-deploy CLI  ──►  runs/<id>/  (状态 + 日志)
        ▲  轮询 / SSE 读取 runs/                               │
        │                                                     │ systemd-run --user（脱离 octopus 的 cgroup）
        │                                                     ▼
        │                                         octo-deploy _exec <run-id>   ← 真正干活的进程
        │                                                     │
        └──────────── 重启后重新连上，从 runs/ 接着读 ◄────────┘ restart octopus-next / octopus
```

关键：**CLI 只负责"发起 + 查询"，干活的进程是一个 transient systemd unit**，和 octopus 不在同一个 cgroup，所以 octopus 重启时它还活着，自己做完验证，必要时自己回滚。UI 只是 `runs/` 目录的一个视图——页面断开、服务重启、浏览器关掉，都不影响 run 本身。

### 3.1 CLI 住在哪

放在 Octopus 仓库里，单独做成一个包 `tools/octo-deploy/`（自己的 `pyproject.toml`，**零依赖 `server/`**，只用标准库）。但它**装在自己的稳定 venv 里**（`~/.octopus-deploy/venv`），不从正在被部署的那个 release 里运行。

原因：部署器绝不能被它正在部署的东西搞坏。一个坏 release 可以把 server 弄崩，但不能顺手把回滚它的工具也弄崩。部署器升级是显式操作（`octo-deploy self-update --ref <sha>`），本身也有回滚。

## 4. 磁盘布局

```
~/.octopus-deploy/
  config.toml                 # 实例定义（§4.1）
  venv/                       # 部署器自己
  repo.git/                   # GitHub 的 bare mirror，fetch 只动这里
  releases/
    20261127T1530-6d6ba0b/    # release id = 时间 + 短 sha；建好之后只读
      src/                    #   git archive 导出的源码（不是 worktree，没有 .git）
      .venv/                  #   这个 release 自己的 venv（uv，按 uv.lock）
      web/dist/               #   构建产物（构建完删掉 node_modules）
      release.json            #   sha、ref、构建时间、门禁结果、schema 指纹
  instances/
    octo/current -> ../../releases/20261127T1530-6d6ba0b
    octo/history.ndjson       # 每次切换一行：from、to、run_id、时间
    bak/current  -> ...
  snapshots/octo/<run-id>/    # 切换前的数据库快照
  runs/<run-id>/
    run.json                  # 状态机当前状态（原子写：先写 tmp 再 rename）
    events.ndjson             # 只追加的事件流
    steps/<step>.log          # 每一步的完整 stdout/stderr
  lock                        # flock：同一时间每个实例只允许一个 run
```

systemd unit 改成指向 `current`：

```ini
WorkingDirectory=/home/start-up/.octopus-dev        # 数据目录，不再是代码目录
ExecStart=/home/start-up/.octopus-deploy/instances/octo/current/.venv/bin/octopus serve
```

切换 = 原子地换一下 symlink（`ln -sfn` 到临时名，再 `rename`）+ 重启。回滚 = 把 symlink 换回去 + 重启。release 是共享的：同一个 sha 只构建一次，两个实例都能用。

磁盘占用：每个 release 约 200 MB（venv 185 MB + dist）。默认保留每个实例最近 5 个、外加当前和上一个指向的 release；`gc` 负责清理。磁盘剩 789 GB，不是约束。

### 4.1 `config.toml`

```toml
[instances.octo]
unit        = "octopus-next.service"
port        = 8090
env_file    = "/home/start-up/.octopus-dev/serve.env"
data_dir    = "/home/start-up/.octopus-dev"
databases   = ["octopus.db", "octopus-metrics.db"]   # 相对 data_dir
track       = "main"                                  # 默认部署的 ref
gates       = ["pytest-hermetic", "vitest", "tsc"]    # 必须过的测试门禁
public_url  = "https://octo.endlex.ai"

[instances.bak]
unit        = "octopus.service"
port        = 8080
...
track       = "app-1.2"
```

## 5. 一次部署 run：状态机

```
queued → fetch → build → test → snapshot → canary → drain → switch → verify → done
                   │       │                  │        │               │
                   └───────┴──── 失败 ─────────┴────────┘              └─ 失败 → rollback → rolled_back
                        （此前线上一点没动：直接 failed）            （线上已经切了：自动回滚）
```

**关键不变量：`switch` 之前的任何失败，线上实例一个字节都没动过。** 只有 `switch` 和 `verify` 会碰线上，而这两步失败都会自动回滚。

| 步骤 | 做什么 | 失败时 |
|---|---|---|
| `fetch` | `git fetch` 到 `repo.git`，把 ref 解析成 sha；sha 已经有 release 就跳过 build/test（门禁结果复用 `release.json`） | failed |
| `build` | `git archive` 导出 → `uv sync --frozen`（需要先在仓库里加 `uv.lock`）→ `bun install --frozen-lockfile && bun run build` → 删 `node_modules` → 写 `release.json` | failed，删掉半成品目录 |
| `test` | 跑实例配置的门禁：`pytest -m "not real"`（~34 s）、`bun run test`、`tsc --noEmit`；可选 `e2e:fast`。real-LLM 那一层不作为门禁（要登录态、慢、花钱） | failed |
| `snapshot` | 用 SQLite **online backup API** 备份 `databases` 里的每个库（WAL 模式下运行中也安全，不是 `cp`）；记下 schema 指纹（`sqlite_master` 的哈希） | failed |
| `canary` | 新 release 在临时端口上启动，**连的是快照的副本**，开 `OCTOPUS_CANARY=1`（§7.2）：验证它能起来、迁移能在真实数据上跑通、`/health` 返回新 sha、首页和几个只读 API 正常。然后关掉、删副本 | failed |
| `drain` | 轮询 `GET /api/admin/activity`，等正在跑的 turn / bg task / research / delegation 归零。期间服务进入 drain 模式：新 turn 返回 503 "正在更新，约 30 秒"，UI 显示横幅。超时（默认 10 分钟）就 failed 并退出 drain，**除非** 传了 `--force` | failed（退出 drain） |
| `switch` | 换 symlink，`systemctl --user restart <unit>` | rollback |
| `verify` | 60 秒内 `/health` 必须返回 200，且 `sha` 等于目标 sha；之后连续 30 秒保持健康；`journalctl` 里这段时间没有 traceback；`public_url` 经隧道可达 | rollback |
| `rollback` | symlink 换回去 + 重启 + 再 verify 一遍旧版本。**数据库默认不回滚**（见下） | 极端情况：rollback 之后也不健康 → `broken`，最高级别通知 |

**数据库回滚策略。** 迁移都是只加不减的（`ADD COLUMN`），所以旧代码通常能直接跑在新 schema 上，回滚代码就够了，而且不会丢掉切换之后写入的数据。只有当 schema 指纹变了**并且**旧版本在 verify 中起不来时，自动回滚才会恢复快照——这时快照只有几分钟前的，代价可以接受。手动的 `rollback --restore-db` 一律要求显式确认，并且在 `plan` 里明确告诉你会丢掉哪个时间点之后的数据。

**取消。** `cancel` 在 `switch` 之前都能立即生效（杀掉当前步骤，清理现场）。到了 `switch` 之后就不接受取消了——想撤就等它完成，再 `rollback`。

## 6. CLI

所有命令都支持 `--json`；app 只用 `--json`，人用默认的表格输出。JSON 带 `"schema": 1`，以后改格式要升版本号。

```
octo-deploy instances                          # 每个实例：current release、sha、健康状态、uptime、正在跑的 run
octo-deploy status <instance>

octo-deploy plan <instance> [--ref <ref>]      # 演练：要上线哪些 commit、改了哪些文件、schema 有没有变、
                                               #   要跑哪些门禁、当前有多少活跃 turn。不动任何东西
octo-deploy deploy <instance> [--ref <ref>] [--gates a,b] [--skip-tests] [--no-canary]
                              [--drain-timeout 10m] [--force]
                                               # 立即返回 {"run_id": ...}；真正的 run 在 transient unit 里跑
octo-deploy rollback <instance> [--to <release-id>] [--restore-db]
                                               # 本身也是一个 run，走 snapshot→switch→verify

octo-deploy runs [--instance x] [--limit n]
octo-deploy run <run-id>                       # run.json：状态、每一步的起止时间和结果
octo-deploy events <run-id> [--follow] [--since <seq>]   # NDJSON 事件流，app 用它做实时视图
octo-deploy logs <run-id> [--step build] [--follow]
octo-deploy cancel <run-id>

octo-deploy releases [--instance x]            # 已构建的 release、各自的门禁结果、在哪些实例上跑过
octo-deploy release cut <version> [--ref <sha>] [--notes-file f]   # 发布，见 §8
octo-deploy release list

octo-deploy adopt <instance> --from <dir>      # 一次性：把现在手动部署的目录收编成第一个 release（§11）
octo-deploy gc [--keep 5]
octo-deploy doctor                             # 检查 linger、unit、权限、磁盘、uv/bun 在不在、配置是否合法
octo-deploy self-update [--ref <ref>]
```

**事件格式**（`events.ndjson`，每行一个，`seq` 单调递增，方便断线续读）：

```json
{"seq": 41, "ts": "2026-11-27T15:31:02Z", "run_id": "r_…", "type": "step_started", "step": "test"}
{"seq": 42, "ts": "…", "type": "log", "step": "test", "stream": "stdout", "line": "1194 passed in 33.8s"}
{"seq": 43, "ts": "…", "type": "step_finished", "step": "test", "ok": true, "duration_ms": 35120}
{"seq": 57, "ts": "…", "type": "state", "state": "drain", "detail": {"active_turns": 2}}
```

**退出码**：0 成功；1 run 失败（线上没变）；2 已回滚；3 broken；4 用法错误；5 被锁住（同实例已有 run）。

## 7. 需要 Octopus 服务端配合的改动

### 7.1 `/health` 报告版本

```json
{"status": "ok", "sha": "6d6ba0b…", "release": "20261127T1530-6d6ba0b", "schema": "a91f…", "started_at": "…"}
```

sha 由 build 步骤写进 release 目录，server 启动时读取。`verify` 靠这个确认"真的是新版本在响应"，而不是旧进程还没死。

### 7.2 Canary 模式：`OCTOPUS_CANARY=1`

一个连着真实数据副本启动的进程，绝对不能产生对外的副作用。canary 模式下 lifespan 跳过：scheduler（不然会按时发 Gmail 摘要）、notifiers、connector token 刷新（会轮换真实的 refresh token——`serve.env` 里 codex home 那条注释说的就是这种坑）、app backend supervisor、bg tasks、research 恢复、tunnel、metrics sampler；并且拒绝启动任何 turn。只保留：迁移、HTTP、静态文件。必须有测试钉住"canary 模式下以上每一项都没启动"。

### 7.3 Drain：`GET /api/admin/activity` + `POST /api/admin/drain`

- `activity`：正在跑的 turn（session id、agent、已经跑了多久）、bg task、research job、进行中的 delegation，以及接下来 15 分钟内要触发的 schedule。
- `drain {on: true}`：新 turn 返回 503 + 一个 WS 广播，UI 显示"Octopus 正在更新"的横幅；已经在跑的不受影响。`drain` 状态只存在内存里，重启后自然清除。
- 两个接口都只对**部署者身份**开放（§9）。

### 7.4 打断的 turn 在重启后给个交代

即使有 drain，`--force` 或者崩溃还是会打断 turn。重启后把还处于 running 状态的 turn 标记为 `interrupted`，在对话里留一条系统消息（"这个 turn 被一次部署打断了"），而不是让它永远转圈。这本身就是一个独立的 bug，不只是为了部署。

## 8. 发布（release）

**部署**是"把某个 sha 放到某个实例上"。**发布**是"宣布某个 sha 是一个版本"。两件事分开。

`release cut user-1.1 --ref <sha>`：

1. 前置条件：这个 sha **在某个实例上 verify 成功过**（查 `history.ndjson`）。没上过线的东西不能叫版本；`--allow-undeployed` 可以绕过，但会写进 release notes。
2. 生成 release notes：上一个同系列 tag 到这个 sha 之间的 commit，按 conventional-commit 前缀分组（`feat` / `fix` / `docs`…）。app 可以再让 agent 把它润色成人话（通过已有的 app→agent 接口），CLI 本身不调模型。
3. 打 annotated tag，push 到 origin，`gh release create`。
4. 记录到 `release.json`，于是 `releases` 能显示"这个 release 就是 user-1.1"。

这样之后 `deploy bak --ref user-1.1` 就有意义了：bak 永远跑"最后一个正式版本"，octo 跑 main。

## 9. 权限和安全

- **去掉 sudo：把两个 Octopus 服务迁成 user unit**（`~/.config/systemd/user/`），一次性 `sudo loginctl enable-linger start-up`，让 user manager 开机就起，不用等登录。之后 `systemctl --user restart` 不需要任何特权，transient unit 也是 `systemd-run --user`。cloudflared 保持系统服务不动。（备选：sudoers 里给精确的几条 `systemctl restart <unit>` 开 NOPASSWD。能用但更脆，不推荐。）
- **谁能部署。** 能部署 = 能在这台机器上以 `start-up` 身份执行任意代码。Octopus 现在是多租户的，所以 Deploy app 的 backend 必须校验调用者是**实例 owner**（`users` 表里第一个 / admin 账户），不能只看"能打开这个 app"。`/api/admin/*` 同理。
- **agent 也能调。** Octo 可以用这个 CLI，这很有用（"部署一下 main"）。但 `deploy` / `rollback` 碰的是线上，所以 agent 调用时走 AskUserQuestion 让人确认；`plan` / `status` / `runs` 这些只读命令随便用。
- CLI 不开任何网络端口。它唯一的入口就是本机进程调用。

## 10. 这份设计不做的事

- **零停机（蓝绿）。** SQLite 只能有一个写者，两个版本不能同时连同一个库服务流量。重启的停机时间约 5–10 秒，drain 保证这段时间里没有 turn 被打断。这是数据库选型决定的，不是偷懒；真要零停机，前提是先换掉 SQLite。
- **多机器 / 容器化。** 就一台 WSL 机器。
- **定时自动部署 / push 即部署。** 有了 CLI，以后挂个 Octopus schedule 就是一行的事；但"什么时候允许自动上线"需要用户做决定，现在不定。

## 11. 迁移步骤（一次性）

1. 仓库：加 `uv.lock`；`tools/octo-deploy/` 包和测试；服务端 §7 的四处改动和测试。
2. 机器：`enable-linger`；装部署器 venv；写 `config.toml`。
3. 把**当前正在跑的东西**原样导入成 release（`octo-deploy adopt octo --from ~/octopus-user-1.0`），作为第一个回滚目标。
4. 把两个 system unit 换成指向 `current` 的 user unit（这一步会有一次重启）。
5. `~/octopus-user-1.0` 从此只是开发 worktree，不再和线上有任何关系。
6. 建 Deploy Application（你来做，§6 的 `--json` 和 `events` 就是它的全部数据源）。

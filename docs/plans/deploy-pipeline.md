# Deploy & release pipeline — 由 EndlexAPI 驱动

> **Status:** shipped — 部署由仓库外的 EndlexAPI 负责（Docker 镜像、passive 预检、drain、停旧启新、自动回滚、bak 镜像）；本 plan 定 Octopus 自己要提供的部分：镜像、`/health`、passive 模式、drain、被打断 turn 的交代。

> **已定（2026-11-27，第二版）：**
> ① **部署器不在 Octopus 里。** 发布页面和执行部署的进程都是 [EndlexAPI](https://github.com/archeryue/EndlexAPI)（`docs/design.md`），一个独立的 Go 程序，管这台机器上所有站点。取代第一版的 `octo-deploy` CLI + Deploy Application。
> ② **Octopus 跑在 Docker 里。** 一个 image tag 就是一个 release。第一版的 user unit + `enable-linger` 不再需要。
> ③ 门禁不变：hermetic pytest + vitest + tsc，在构建镜像时跑。
> ④ drain 不变：默认 10 分钟，超时就放弃这次部署（不强制）。
> ⑤ 只有实例 owner 能部署：EndlexAPI 在 Cloudflare Access 后面，只放行 owner。agent 触发部署推迟（§10）。
> ⑥ **bak.endlex.ai 改为被动镜像：** 跑上一个稳定版本，数据是线上数据的副本，只看不跑（§6）。取代第一版的"bak 跑最新正式 tag、用自己的数据"。
> ⑦ 每次发布约 3 秒停机可以接受。

> **实现（2026-11-28，分支 `endlexapi-deploy`）：** §5、§7 全部做完，测试见各节。镜像在本机构建通过（门禁在镜像里跑，1556 + 324 个测试 + tsc），并用 `OCTOPUS_PASSIVE=1` 在 `~/.octopus-dev` 的副本上跑通（§11 第 2 步）。线上（`octopus-next.service`）没有动；第 3 步起等用户决定切换时间。

## 1. 现状和真正的问题

| 实例 | 域名 | 端口 | 代码从哪跑 | 数据 |
|---|---|---|---|---|
| `octopus-next.service` | octo.endlex.ai（日常） | 8090 | `~/octopus-user-1.0`（**就是开发 worktree，main 分支**） | `~/.octopus-dev/`（serve.env 里全是绝对路径） |
| `octopus.service` | bak.endlex.ai（退路） | 8080 | `~/Octopus`（detached HEAD） | `~/octopus.db` + `~/.octopus/`（相对路径，CWD=`~`） |

部署今天 = 在机器上 `git pull && bun run build && sudo systemctl restart`。具体的毛病：

1. **生产跑在开发目录里。** 在 `~/octopus-user-1.0` 里改一行 Python，下次重启就上线了；`bun run build` 一跑，`web/dist/` 当场就换了（SPA 是直接从磁盘读的）。没有"版本"这个概念，也就没法回滚。
2. **重启要 sudo**，而且必须有人在终端里输密码，所以不可能从网页上触发。
3. **重启会杀掉正在跑的 turn。** `session_manager` 不会恢复被打断的 turn（只有 research 有 `recover_interrupted`）。今天唯一的保护就是"别在 agent 干活时重启"。
4. **它在自己身上动刀。** 从 Octopus 内部触发部署，执行部署的进程会被它重启的东西一起杀掉。
5. **构建不可复现。** 没有 `uv.lock`，每次 `pip install` 可能装出不一样的依赖树。
6. **没有发布纪律。** 现在的 tag（`agent-0.x`、`app-1.x`、`session-1.0`、`user-1.0`）都是手打的，看不出哪个测过、哪个上过线。

另外两处陈旧信息，迁移时顺手改掉：`octopus-next.service` 的 `Description` 和 `~/.octopus-dev/serve.env` 的注释都还写着 `bak.endlex.ai`，它实际服务的是 `octo.endlex.ai`。

## 2. 目标

- 从**一个不是 Octopus 的页面**发布 Octopus。Octopus 坏了也能发布、能回滚。
- 每次部署都是一个**不可变的 release**（一个 image tag），可以一键回滚。
- 测试没过、新版本起不来、上线后健康检查失败——这些都**不会**让实例停在坏掉的状态。
- 发布时不打断正在跑的 turn（drain）。
- 不需要手输 sudo。

## 3. 分工：EndlexAPI 做什么，Octopus 做什么

第一版 §3.1 的原则是"部署器绝不能被它正在部署的东西搞坏"，所以把 CLI 装在独立 venv、把干活的进程放进独立 cgroup。这一版把这条原则贯彻到底：部署器干脆不在 Octopus 里，而是这台机器上一个独立的、管所有站点的程序。问题 4（在自己身上动刀）因此不存在了。

| EndlexAPI（仓库外） | Octopus（本仓库） |
|---|---|
| 页面、状态机、日志、锁 | §5 的镜像：`Dockerfile`、`uv.lock`、门禁 |
| `git fetch`、`docker build`、image tag | §7.1 `/health` 报告版本、真的检查数据库 |
| 数据库快照（SQLite backup API） | §7.2 passive 模式 `OCTOPUS_PASSIVE=1` |
| passive 预检、drain、停旧启新、verify、回滚 | §7.3 drain：`/api/admin/activity` + `/api/admin/drain` |
| Caddy 路由、bak 镜像的数据同步 | §7.4 被打断的 turn 在重启后给个交代 |
| watchdog、经公网的外部探测 | §7.5 在 `docker stop` 里正确退出 |

EndlexAPI 自己没有数据库：当前版本 = 运行中容器的 image tag，可回滚列表 = `docker images octopus:*`。

## 4. 一次发布：状态机

```
queued → fetch → build(含门禁) → preflight → drain → snapshot → stop → start → verify → mirror → done
           │          │               │          │                              │
           └──────────┴──── 失败 ──────┴──────────┘                              └─ 失败 → rollback → rolled_back
                  （此前线上一点没动：直接 failed）                          （线上已经切了：自动回滚）
```

**关键不变量：`stop` 之前的任何失败，线上实例一个字节都没动过。** 只有 `stop`/`start`/`verify` 会碰线上，而它们失败都会自动回滚。

| 步骤 | 做什么 | 失败时 |
|---|---|---|
| `fetch` | 把 ref 解析成 sha；`octopus:<日期>-<短sha>` 已存在就跳过 build | failed |
| `build` | `docker build`，门禁在构建阶段里跑（§5.1）。门禁不过，镜像就不会产生 | failed |
| `preflight` | 用 backup API 把线上库复制到临时目录，**在容器里挂载成 `/home/start-up/.octopus-dev`**（库里存的绝对路径照样有效，又碰不到线上文件），新镜像以 `OCTOPUS_PASSIVE=1` 在备用端口启动：迁移在真实数据上跑通、`/health` 返回新 sha、首页和几个只读 API 正常。然后删容器、删副本 | failed |
| `drain` | 轮询 `GET /api/admin/activity`，等正在跑的 turn / bg task / research / delegation 归零。期间服务处于 drain 模式（§7.3）。超时（默认 10 分钟）就 failed 并退出 drain | failed（退出 drain） |
| `snapshot` | 再做一次快照，存到 EndlexAPI 的快照目录。放在 drain 之后，离切换最近，丢的数据最少 | failed（退出 drain） |
| `stop` | `docker stop`（§7.5），等容器确实退出。**同一时间绝不允许两个 Octopus 连同一个库** | rollback |
| `start` | 用新镜像启动容器，挂载线上数据 | rollback |
| `verify` | 60 秒内 `/health` 返回 200 且 `sha` 等于目标 sha；之后连续 30 秒保持健康；`public_url` 经隧道可达 | rollback |
| `mirror` | 用刚被替下的镜像和 `snapshot` 那份快照刷新 bak 镜像（§6）。失败只告警，不影响线上 | 告警 |
| `rollback` | 停掉新容器，用上一个镜像启动，再 verify 一遍 | 回滚之后也不健康 → `broken`，最高级别通知 |

**数据库回滚策略（沿用第一版）。** 迁移都是只加不减的（`ADD COLUMN`），旧代码通常能直接跑在新 schema 上，所以回滚代码就够了，也不会丢掉切换之后写入的数据。只有当 schema 指纹变了**并且**旧版本在 verify 中起不来时，自动回滚才恢复快照——这时快照只有一两分钟前的。verify 通过之后的手动回滚要恢复数据库，一律要求显式确认，并且明确告诉你会丢掉哪个时间点之后的数据。

**停机时间。** `stop` 到 `verify` 的 `/health` 第一次通过，约 3 秒（2026-11-27 开机时，systemd 启动到 "Application startup complete" 是 10:33:07 → 10:33:10）。drain 之后没有 turn 在跑，所以这 3 秒不打断任何东西。

## 5. 镜像

### 5.1 `Dockerfile`（多阶段）

- **构建阶段：** `uv sync --frozen`（`uv.lock`）；`bun install --frozen-lockfile && bun run build`；然后跑门禁 `pytest -m "not real"`、`bun run test`、`bun run typecheck`。real-LLM 那一层不作为门禁（要登录态、慢、花钱）。门禁是单独的 `gates` 阶段，`runtime` 从它拷一个标记文件——BuildKit 会跳过没人引用的阶段，不这样做门禁就根本不跑。门禁以 UID 1000 跑：以 root 跑，检查文件权限的测试会白白通过。
- **`uv.lock` 锁的是线上正在跑的版本**（2026-11-28 从线上 venv 取的）。不锁的话，一次全新安装会拿到 starlette 1.x，`test_route_scoping` 当场失败——这正是要 lock 的原因。`pyproject.toml` 加了 `[build-system]`：没有它 `uv sync` 把项目当成 virtual，只装依赖、不装 `octopus` 入口。
- **运行阶段：** 只带 `.venv`、`server/`、`web/dist/`，不带 `node_modules` 和测试。构建参数 `GIT_SHA` 和 `RELEASE`（tag，`<日期>-<短sha>`，EndlexAPI 都会传）写进镜像里的 `release.json`，`/health` 读它（§7.1）。
- **以 UID 1000 运行，`HOME=/home/start-up`**，所以容器里写出的文件在宿主机上仍然属于 `start-up`。

### 5.2 agent 工具链

容器里的 agent 只能用镜像里装了的东西。这是容器化最大的成本，也带来一个好处：agent 不再直接作用在宿主机上。

镜像要装的东西，按 `bg_tasks` 里 1,116 条历史命令统计（这只是下限——agent 在 CLI 内部直接执行的命令不经过 bg task，不在表里）：

- **两个 CLI：** `claude`（宿主机上是原生安装的 `~/.local/share/claude/versions/2.1.332`）和 `codex`（npm 包）。版本在 Dockerfile 里固定；升级 CLI 就是发一个新版本。
- **语言和包管理：** Python 3.12 + `uv`、`pytest`；Node 22 + `npm`/`npx`、`bun`。
- **开发工具：** `git`、`gh`、`curl`、`ripgrep`，以及常规 coreutils。
- **`gcloud`**：103 条 bg task 用过，最近一次是 2026-11-27。登录态在 `~/.config/gcloud`，要挂载（§5.3）。
- **Playwright 浏览器**：139 条 bg task 跑过 Playwright（agent 在 sandbox 里跑 Octopus 自己的 e2e）。浏览器和系统依赖约 500 MB；装进镜像，或者明确决定 agent 不再在 Octopus 里跑 e2e。

清单写在 Dockerfile 里，加工具就是改 Dockerfile 发版本。实际做法：

- **版本全部固定，和宿主机一致：** Node 22.16.0（官方包，按 SHASUMS256 校验）、bun 1.3.5、uv 0.11.12、gh 2.83.1、gcloud 545.0.0、`claude` 2.1.332、`codex` 0.164.0、Playwright 1.58.2 的 chromium。
- **gh 和 gcloud 用发布包加写死的 sha256，不用 apt 源：** 两个 apt 源只留最近的版本（GitHub 的只有最新一个），固定版本号的话下一次发布就构建不了。
- **两个 CLI 用 npm 包装，**不用 `claude` 的原生安装器：原生版会自己更新到 `~/.local/share/claude`，在容器里那是可写层，重启就丢。自动更新也关掉了（`DISABLE_AUTOUPDATER`）。
- **Playwright 浏览器放在 `/opt/ms-playwright`**（`PLAYWRIGHT_BROWSERS_PATH`），不放 `$HOME`——`$HOME` 有一部分是挂载。Agent 自己的脚本要装同一版 Playwright 才能驱动它，所以镜像也以 `PLAYWRIGHT_VERSION` 导出版本（`browser` skill 的 `ensure.sh` 读它）。
- **`bash -l` 也能找到工具：** Debian 的 `/etc/profile` 会重置 PATH，所以另写了 `/etc/profile.d/octopus-toolchain.sh`。
- git 2.39、ripgrep 13 是 Debian bookworm 自带的版本（宿主机是 2.43、14），没有单独固定。

### 5.3 数据和挂载

**镜像里不放任何持久数据。** 镜像只读，容器的可写层在删容器时一起删掉——而每次发布和回滚都会删容器。

```yaml
volumes:
  - /home/start-up/.octopus-dev:/home/start-up/.octopus-dev   # 全部状态，按原路径
  - /home/start-up/.claude:/home/start-up/.claude              # claude 登录态
  - /home/start-up/.claude.json:/home/start-up/.claude.json
  - /home/start-up/.config/gcloud:/home/start-up/.config/gcloud
ports:
  - "127.0.0.1:8090:8090"
init: true
stop_grace_period: 30s
```

- **按原路径挂载。** 库里存的是绝对路径：`sessions.working_dir`、`bg_tasks.working_dir`、`applications.app_dir`、`users.extra_roots`，`serve.env` 里也是。2026-11-27 检查过，所有活跃的路径都在 `/home/start-up/.octopus-dev/` 下（`bg_tasks` 里 653 条指向别处的记录都是 2026-09-29 之前的历史）。按原路径挂载，一个字都不用改。
- **整个目录挂载，不单独挂 `.db` 文件。** SQLite 的 `-wal`、`-shm` 必须和主文件在一起。
- **`master.key` 留在数据目录里，**绝不进镜像、绝不进 git。
- **Codex 登录态**是 `~/.octopus-dev/codex-serve`，已经在数据目录里。
- **绝不把 Docker socket 挂进 Octopus 容器。** 挂了就等于让 agent 拿到宿主机 root。

**`OCTOPUS_DATA_DIR`：** 设了它，每一个没有单独设置的路径都落在它下面（`server/config.py` 的 `DATA_DIR_LAYOUT`，名字和线上 `serve.env` 现在用的完全一样，所以对线上是零变化）。线上 `serve.env` 漏掉的 `fork_dir`（默认 `~/.octopus/fork`，不在挂载里）就是这样被发现并兜住的。`tests/test_config.py` 按字段名后缀（`_dir`、`_path`、`_file`、`_root`）找出所有路径设置，任何一个不在 `DATA_DIR_LAYOUT` 里就失败——"所有状态都在挂载里"是被检查过的事实，以后新加的路径也一样。

**部署 token** 是数据目录里的 `deploy-token`（`OCTOPUS_DEPLOY_TOKEN_FILE` 的默认位置），EndlexAPI 读同一个文件；bak 镜像同步数据时排除它。

## 6. bak.endlex.ai：被动镜像

bak 跑**上一个稳定版本**（刚被替下的那个镜像），用来看旧版本的行为和数据。它不是第二个线上站点：线上要回滚，就在 octo 上执行回滚，而不是切到 bak。

- **数据是副本：** EndlexAPI 每次发布后用 §4 `snapshot` 那份快照刷新——那是旧版本最后写入的数据，schema 也是旧版本认识的。其他目录用 `rsync --delete` 同步。副本在宿主机的另一个目录里，在容器里挂载成 `/home/start-up/.octopus-dev`，路径全部有效，又碰不到线上文件。
- **可选的每晚刷新**，只在线上快照的 `schema_migrations` 和镜像里的完全一致时才做。
- **以 `OCTOPUS_PASSIVE=1` 运行**（§7.2），并显示横幅："这是 `<tag>` 的镜像，数据截至 `<时间>`，改动会被丢弃"。
- **不挂载任何 CLI 登录态。** `serve.env` 里那条注释说的就是这个坑：另一个安装刷新 token，会让 provider 轮换掉线上正在用的那个。没有登录态，turn 会干净地失败。

两个容器不可能连同一个库：bak 永远用自己的副本。

## 7. 需要 Octopus 服务端配合的改动

### 7.1 `/health` 报告版本，并真的检查

今天的 `/health` 不检查任何东西，直接返回 `{"status": "ok"}`。改成：

```json
{"status": "ok", "sha": "6d6ba0b…", "release": "2026-11-28-6d6ba0b", "schema": "a91f…",
 "started_at": "…", "passive": false, "draining": false}
```

passive 时多一个 `data_as_of`（§7.2）。启动没完成或者已经开始关闭时返回 503 `"status": "starting"`；数据库不应答时返回 503 `"status": "error"`。测试：`tests/test_health.py`，跑真实的 lifespan。

- 只有在数据库能应答、迁移已经跑完时才返回 200。
- `sha` 和 `release` 读自镜像里的 `release.json`；不在镜像里运行（开发时）就报 `"dev"`。
- `schema` 是 `schema_migrations` 的指纹，方便人看。EndlexAPI 决定 bak 能不能每晚刷新、回滚要不要恢复快照时，直接对数据库文件的 `sqlite_master` 算指纹，不依赖这个字段。
- `verify` 靠 `sha` 确认"真的是新版本在响应"（长短 sha 都行，按前缀比较）。
- `passive` 必须如实报告：EndlexAPI 在 preflight 和 bak 里看到 `passive` 不是 `true` 会告警。

### 7.2 Passive 模式：`OCTOPUS_PASSIVE=1`

（第一版叫 `OCTOPUS_CANARY`。现在 preflight 和 bak 镜像都用它，所以改名。）

一个连着真实数据副本的进程，绝对不能产生对外的副作用——`master.key` 能解密所有已存的连接器 token，副本里有 7 个启用的 schedule。passive 模式下 lifespan 跳过：scheduler、notifiers、connector token 刷新、app backend supervisor、bg tasks、research 恢复、tunnel、metrics sampler；拒绝启动任何 turn；拒绝任何调用连接器的工具。只保留：迁移、HTTP、静态文件、只读 API。

前端显示一条常驻横幅，内容来自 `/health`（`passive`、`release`）和副本的时间。必须有测试钉住"passive 模式下以上每一项都没启动"。

实现上：

- **"只读 API"：** 除了登录、登出，所有非 GET 请求都回 503。副本的数据库其实接得住写入，但写请求正是够到外界的路（OAuth 流程、CLI 登录、schedule、经 `/mcp` 的工具调用）。
- **turn：** `start_message` 和 `send_message` 都拒绝，所以人发的消息、注入、schedule 的直接 fire 一个都跑不起来。application 的后端进程也不启动（`ensure_running` 直接返回失败）。
- **"数据截至"：** 副本里最新一条消息的时间，在任何启动清理写入之前读出来。
- **测试** `tests/test_passive.py`：把 lifespan 要启动的每个组件都换成记录器，非 passive 和 passive 各跑一次真实的 lifespan。前一次证明每个记录器都能看到组件启动，所以后一次什么都没看到才有意义。

### 7.3 Drain：`GET /api/admin/activity` + `POST /api/admin/drain`

- `activity`：正在跑的 turn（session id、agent、已经跑了多久）、bg task、进行中的 delegation，以及接下来 15 分钟内要触发的 schedule。**EndlexAPI 只读顶层的 `active` 字段**（整数，= 以上正在跑的东西的总数，不含将要触发的 schedule），为 0 才继续；其余字段给人看：

  ```json
  {"active": 2, "turns": [{"session_id": "…", "agent": "…", "running_for_s": 41}], "bg_tasks": [], "delegations": [], "schedules_due": []}
  ```
- `drain {"on": true}`（`{"on": false}` 解除，返回 2xx）：新 turn 返回 503 + 一个 WS 广播，UI 显示"Octopus 正在更新"的横幅；已经在跑的不受影响；drain 期间到点的 schedule 推迟到重启之后。`drain` 状态只存在内存里，重启后自然清除。
- **认证：一个专门的部署 token**（`OCTOPUS_DEPLOY_TOKEN_FILE` 指向的文件），只对 `/api/admin/*` 有效。EndlexAPI 是机器调用方，不应该持有 owner 的密码或会话。这两个接口是实例级别、不属于任何账户的——tenant-isolation 的结构性测试（"no route may go unscoped"）要为 `/api/admin/*` 显式开一个例外，并且测试这个例外只认部署 token。
- 容器里的请求来自 Docker 网桥，不是 127.0.0.1，所以不能靠来源地址做认证。

实现上：

- **"新 turn" 指新工作：** 人发的消息、application 的 build、application 向 agent 提问。drain 期间这些返回 503，WS 上回一条错误。**正在进行的工作的下一步照常放行：** bg 结果、delegation 回复。drain 等的就是这些工作跑完，拒绝它们等于把它们丢掉。
- **推迟的 schedule：** 记在 `schedules.deferred_fire_at`（新增的可空列，对回滚兼容）。下一个进程启动时，或者 drain 被解除（部署放弃）时，各补跑一次，跑之前先清标记。一次性 schedule 也保留下来——普通重启会把已过期的一次性 schedule 当作错过而删掉，被 drain 推迟的不算错过。
- **`active`** 计数正在跑的 turn（包括 schedule 直接驱动 `send_message`、不经过 `_active_task` 的那种）、bg task、还在运行的 delegation。响应里另有 `draining`。（原先还有 research job 一项，随 native deep research 在 2026-12-04 移除，见 [`native-deep-research.md`](native-deep-research.md)。）
- **横幅：** 广播一条 `server_state` 帧。它不属于任何 session，按账户路由的话谁都收不到，所以走专门的 `broadcast_to_everyone`，发给所有连接；WS 连上时也会先发一条当前状态。
- **旧标签页（2026-12-12）：** `server_state` 带着 `release`，每次 WS 连上都发，所以一个跨过发布的标签页在重连时就知道服务器换了版本。页面记住自己加载时的 release（第一次听到的那个，`loadedRelease`），之后听到不同的，横幅就说 "Octopus has been updated" 并给一个 Reload。起因：那天正式环境切到 `f26eeaf`，一个切换前打开的标签页还跑着旧前端，读新服务器回答里已经不存在的字段，整个 Octopus 白屏，刷新才好。同时前端加了错误边界（`components/ErrorBoundary.tsx`）：一个 Connector 页面、一条消息出错只在它自己的位置说明，最外层兜底显示 "Octopus ran into a problem" 和 Reload，不再白屏。
- **测试** `tests/test_drain.py`；`test_route_scoping.py` 给 `/api/admin/*` 开了例外，并在结构上检查这个前缀下每条路由都依赖部署 token。

### 7.4 被打断的 turn 在重启后给个交代

即使有 drain，崩溃或 watchdog 重启还是会打断 turn。重启后把还处于 running 状态的 turn 标记为 `interrupted`，在对话里留一条系统消息（"这个 turn 被一次重启打断了"），而不是让它永远转圈。这本身就是一个独立的 bug，不只是为了部署。

实现上：session 的状态不落库，但一个 turn 一定以 `system` 的 `result` 或 `error` 结束。所以启动时，最后一条消息不是这两种的 session，就补一条和用户中断同形的 `system/error` 行：`(interrupted: Octopus restarted during this turn)`。还没跑过自己 turn 的 fork 跳过。2026-11-28 线上库里有 3 个 session 是这种状态。测试：`tests/test_interrupted_turns.py`。

### 7.5 在 `docker stop` 里正确退出

- `docker stop` 先发 SIGTERM，宽限期过了才 SIGKILL。uvicorn 收到 SIGTERM 会走 lifespan 的关闭流程（`stop_all_held_processes`、`backend_supervisor.shutdown()`、`db.close()` 等）。宽限期设 30 秒；drain 之后这一步应该很快。
- **`init: true`。** Octopus 会起大量子进程（CLI、bg task、app backend），容器里的 PID 1 必须能回收僵尸进程。
- 测试：发 SIGTERM 之后，所有子进程都退出、数据库正常关闭（WAL 已 checkpoint）。`tests/test_sigterm.py` 用一个真实的 `octopus serve` 子进程和一个 application 后端子进程来测。uvicorn（0.29 起）在优雅关闭之后会重新抛出 SIGTERM，所以正常停止的退出码是 143，不是 0。实测 `docker stop` 约 1 秒。
- **挂着的请求不能拖住退出（2026-12-08）。** uvicorn 的关闭顺序是：先停止接收新连接，再**等所有正在进行的请求结束**，最后才跑 lifespan 的关闭流程；而且默认等多久都行。那天切换时，一个连接器 action 的 Confirm 长轮询（每次 60 秒）正挂着，uvicorn 一直等它，30 秒后 `docker stop` 发了 SIGKILL：停止花了 39 秒（上一次 4 秒），lifespan 的关闭一步也没跑（CLI 没停、Ledger 没 flush、数据库没 close）。现在：
  - `instance.watch_exit_signals()`（lifespan 启动时装上）把自己接在 uvicorn 的信号处理之前：SIGTERM 一到，`instance.stopping` 就成立，**早于** uvicorn 开始等请求。
  - 等回答的长轮询（`GET …/questions/{id}/answer`）看到 stopping 立刻返回 503（"Octopus is restarting"），调用方不再重试，告诉模型什么都没做。
  - 兜底：`octopus serve` 给 uvicorn 设了 `timeout_graceful_shutdown = shutdown_grace_seconds`（默认 10 秒）。任何不理会 stopping 的请求最多拖 10 秒就被取消，lifespan 的关闭仍在 30 秒内跑完。
  - 测试：`tests/test_sigterm.py::test_sigterm_with_a_confirm_long_poll_open_exits_at_once` 在真实进程里挂一个长轮询再发 SIGTERM：要求轮询 3 秒内拿到 503、进程 5 秒内退出、日志有 "Application shutdown complete"。在 00e6152 上它失败（30 秒还没退出），修复后 4 秒内通过。

## 8. 发布（release）

**部署**是"把某个 sha 放到某个实例上"。**发布**是"宣布某个 sha 是一个版本"。image tag（`octopus:<日期>-<短sha>`）解决了"部署单位"的问题；正式版本号和 release notes 推迟（§10）。

## 9. 权限和安全

- **没有 sudo。** EndlexAPI 通过 Docker socket 管理容器，Octopus 自己不需要任何特权。
- **谁能部署：** 只有能打开 EndlexAPI 页面的人，也就是 Cloudflare Access 里的 owner。
- **agent 碰不到部署。** EndlexAPI 只监听宿主机的 127.0.0.1，容器里够不到；Docker socket 也不挂进来。

## 10. 这份设计不做 / 推迟的事

- **零停机（蓝绿）。** 两个 Octopus 进程不能连同一个库：第二个进程启动时会把第一个正在跑的 bg task 和 research 标记为中断（`bg_task_manager.start()`、`research_manager.recover_interrupted()`），每个 schedule 会触发两次（两份 APScheduler），还会在第一个进程还在用的库上跑迁移；会话和 CLI 进程只存在于单个进程的内存里，交接不了。这是单进程架构决定的，不只是 SQLite 的单写者限制。每次发布约 3 秒停机，已接受。
- **agent 触发部署**（第一版 ⑤ 的"agent 调用前要人确认"）。EndlexAPI 故意让容器里够不到它；要给 agent 一个入口，需要先决定入口长什么样、确认怎么做。推迟到用户决定。
- **正式版本号 + release notes**（第一版的 `release cut`）。它的前置条件是"这个 sha 在某个实例上 verify 成功过"，而 EndlexAPI 不存部署历史。等有了真正的需求再定历史放在哪里（比如 git tag 本身）。
- **push 即部署 / 定时自动部署。** "什么时候允许自动上线"需要用户做决定。

## 11. 迁移步骤（Octopus 这边）

1. ✅ 加 `uv.lock`；§7 的五处改动和各自的测试；`Dockerfile` 和 `.dockerignore`。
2. ✅ 本地构建镜像，用 `OCTOPUS_PASSIVE=1` 在 `~/.octopus-dev` 的副本上跑一遍（数据库用 `VACUUM INTO` 复制，不带 Codex 登录态）：`/health` 200，sha 和 passive 都正确，页面正常，写请求 503，`docker stop` 1 秒。工具链在容器里逐个跑过：两个 CLI、node/npm/bun、uv 加 pytest、gh、gcloud、git、Playwright 起 chromium。passive 模式不跑 turn，所以"真实 session 的常见操作"要等第 4 步之后，在线上实例上验证。
3. ✅ 生成部署 token 文件（`~/.octopus-dev/deploy-token`，600），交给 EndlexAPI。
4. ✅ 由 EndlexAPI 接管（2026-11-27 23:38）：`octopus-next.service` 已停用并 `disable`，octo 改由 `exclusive` 模式的 `octopus` 容器运行，镜像来自 `endlexapi-deploy` 分支。容器挂载了 `~/.claude`、`~/.claude.json`、`~/.gitconfig`、`~/.ssh`、`~/.config/gh` 和 `~/.config/gcloud`。切换前先在 staging（`staging.endlex.ai`）完整演练过：预检拦截坏版本、drain 等待进行中的 bg 任务、回滚、崩溃后由 Docker 拉起、卡死后由 watchdog 重启。中断约 25 秒，比预期长，原因是停服务和 switch 两条命令没能衔接上。在容器里实际跑过 Claude 和 Codex 的 turn。回退办法和日常运维见 EndlexAPI 仓库的 `docs/operations.md`。演练中修掉的 Octopus bug：agent 换了后端之后，旧 session 会继承不匹配的凭证（`e235e7b`）。
5. 旧的 bak 安装（`octopus.service`、`~/Octopus`、`~/octopus.db`、`~/.octopus/`）归档后停用；之后的第一次发布会创建新的 bak 镜像。
6. `~/octopus-user-1.0` 从此只是开发 worktree，不再和线上有任何关系。

# 畔色 ERP 系统跨电脑 AI 交接、免密部署与统一财务程序完整说明（2026-12-07）

> **致接手本项目的另一台电脑 AI**：  
> 本文档是一份自包含（Self-Contained）的工程交接手册，涵盖**项目物理结构、多角色隔离工作流、新电脑配置群晖 NAS 免密 SSH 与一键免密生产发布、统一财务影子系统（Shadow Finance）与飞书 209 表架构、核心计价/分摊规则及日常排障命令**。接手任何开发、对账或部署任务前，请完整阅读本文档及仓库根目录 `AGENTS.md`。

---

## 一、项目拓扑、代码真源与多角色隔离铁律

### 1.1 代码仓库与物理目录约定
- **GitHub 唯一远端真源**：`https://github.com/JimLu88/Panse-System.git`（唯一正式生产分支：`origin/main`）。
- **推荐本地目录结构**（以 Windows `D:\AI\畔色ERP系统` 为例，新电脑可保持一致或按实际盘符映射）：
  - `ERP程序/`：主仓库目录（承载日常读取及历史运行上下文，可能存在其他并行任务留下的未跟踪/未提交文件，**严禁对其执行 `git reset --hard`、`git checkout --` 或 `git clean`**）。
  - `Web-Agent程序/`：淘宝/平台浏览器自动化独立程序仓库。
  - `工作树/`：**所有代码开发、测试与发布的标准场所**。每次承担独立修复或财务优化任务时，从 `origin/main` 创建干净的隔离工作树：
    ```bash
    git fetch origin main
    git worktree add "工作树/<任务名-YYYYMMDD>" -b "<分支名>" origin/main
    ```
  - `ERP归档/` 与 `outputs/`：本地对账快照、回执与归档目录（注意：`*.private.json*` 含真实业务数据，严禁提交到 Git）。

### 1.2 多会话分工边界（遵守 `AGENTS.md`）
- `01｜畔色ERP系统`：日常订单、商品、物流、财务、通知业务执行。
- `02｜ERP活动审核与程序维护` / `03｜畔色活动报名`：活动程序维护与活动业务执行。
- `04｜ERP程序修复`：日常订单、导入、物流、自动发货及 Web-Agent 故障修复。
- `05｜ERP财务程序优化`：统一财务影子系统、飞书 209 表公式架构、供应商月结账单分摊、玻璃/定制成本核算及全量财务对账。
- `11 / 12｜评价系统`：独立仓库 `panse-review-program`，与 ERP 数据库严格隔离。

### 1.3 业务关系源码指纹门禁（修改后端核心文件必跑）
仓库内置了源码变更契约审计，保护核心财务、报价与订单模块不被无意篡改。若任务合法修改了受控后端文件（列于 `backend/app/assets/business_relationship_sources.json`），提交前必须在 `backend/` 下执行：
```bash
python -m app.cli.business_relationships --review-changes app/services/<修改的文件>.py
python -m app.cli.business_relationships --freeze-reviewed
python -m app.cli.business_relationships --check
# 必须输出 faults: [], validation_errors: [], scan_errors: [] 且退出码为 0
```

---

## 二、新电脑配置群晖 NAS 免密登录与一键免密部署指南

### 2.1 群晖 NAS 生产环境坐标表

| 配置项 | 生产固定值 | 说明 |
| :--- | :--- | :--- |
| **群晖主机名** | `DS923plus` | 部署脚本默认 `SSH_HOST=15068803006@DS923plus` |
| **群晖局域网 IP** | `192.168.31.21` | 须与开发电脑处于同一局域网（或已打通局域网路由/VPN） |
| **SSH 端口** | `2222` | 非默认 22 端口，连接必带 `-p 2222` |
| **SSH 登录用户** | `15068803006` | 具备群晖免密 `sudo /usr/local/bin/docker` 权限 |
| **本地私钥默认路径** | `~/.ssh/panse_nas` | Ed25519 密钥对（私钥 `panse_nas`，公钥 `panse_nas.pub`） |
| **NAS 部署根目录** | `/volume1/docker/panse` | 存放 `docker-compose.lan.yml`、`finance-backup.nas.yml` 及全局发布锁 |
| **NAS Docker 二进制** | `sudo /usr/local/bin/docker` | 群晖 Container Manager 路径 |
| **NAS Compose 命令** | `sudo /usr/local/bin/docker-compose` | 群晖独立 Compose 二进制，发布时建议显式导出 `NAS_COMPOSE` |
| **线上 Web / API 入口** | `http://192.168.31.21:8200` | 健康检查 `/api/health`、就绪 `/api/ready`、后端版本 `/api/version`、前端版本 `/build-version.json` |
| **生产核心容器** | `panse-system-api-1`<br>`panse-system-web-1`<br>`panse-system-db-1`<br>`panse-system-backup-1`<br>`panse-system-finance-backup-1` | API 后端、LAN Nginx 前端反代、PostgreSQL 主库、数据库定时备份、统一财务影子库 03:30 定时备份 |

> **安全铁律**：**严禁**将私钥 `panse_nas` 的内容写入任何代码、文档、日志或提交到 GitHub！

---

### 2.2 第一步：在新电脑配置主机名解析与 `~/.ssh/config`

1. **配置 Hosts 解析**（确保 `DS923plus` 解析到 `192.168.31.21`）：
   - Windows（管理员权限编辑 `C:\Windows\System32\drivers\etc\hosts`）或 macOS/Linux（`/etc/hosts`）追加一行：
     ```text
     192.168.31.21 DS923plus
     ```
2. **配置 `~/.ssh/config`**（Windows 路径为 `C:\Users\<你的用户名>\.ssh\config`）：
   ```sshconfig
   Host DS923plus panse-nas
       HostName 192.168.31.21
       Port 2222
       User 15068803006
       IdentityFile ~/.ssh/panse_nas
       IdentitiesOnly yes
       ServerAliveInterval 30
       ServerAliveCountMax 6
   ```

---

### 2.3 第二步：配置 SSH 免密密钥 `~/.ssh/panse_nas`

支持以下两种标准方式（**推荐方式 A：每台电脑独立密钥，便于单独吊销**）：

#### 方式 A（推荐）：在新电脑生成独立 Ed25519 密钥并写入群晖 `authorized_keys`
1. 在新电脑的 **Git Bash** 中生成无口令（免密自动化所需）的专用密钥：
   ```bash
   mkdir -p ~/.ssh && chmod 700 ~/.ssh
   ssh-keygen -t ed25519 -f ~/.ssh/panse_nas -N "" -C "panse-erp-nas@$(hostname)"
   ```
2. 将新公钥 `panse_nas.pub` 追加到群晖（首次执行会提示输入一次群晖账号 `15068803006` 的登录密码，或从原已免密电脑代为追加）：
   ```bash
   cat ~/.ssh/panse_nas.pub | ssh -p 2222 15068803006@192.168.31.21 \
     "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 755 ~ && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys"
   ```
   > **群晖 DSM 常见避坑**：群晖用户家目录 `/var/services/homes/15068803006` 默认权限有时为 `777`，会导致 OpenSSH `StrictModes` 拒绝公钥免密登录！上面的 `chmod 755 ~ && chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys` 一步即可彻底规避该坑。

#### 方式 B：从旧电脑离线迁移 `~/.ssh/panse_nas`
1. 通过局域网加密传输或 U 盘，将旧电脑 `C:\Users\lzdwy\.ssh\panse_nas` 与 `panse_nas.pub` 复制到新电脑 `C:\Users\<你的用户名>\.ssh\`。
2. **Windows 私钥权限收紧（必做，否则 OpenSSH 会报 `UNPROTECTED PRIVATE KEY FILE`）**：在 PowerShell 中执行：
   ```powershell
   $key = "$env:USERPROFILE\.ssh\panse_nas"
   icacls $key /inheritance:r
   icacls $key /grant:r "$($env:USERNAME):(R)"
   ```

---

### 2.4 第三步：一键验证免密 SSH 与免密 `sudo docker`

在新电脑 **Git Bash** 中执行以下连通性自检（必须全程零密码提示直接输出容器列表）：
```bash
ssh -n -i ~/.ssh/panse_nas -o BatchMode=yes -p 2222 15068803006@DS923plus \
  "sudo /usr/local/bin/docker ps --filter name=panse-system --format '{{.Names}}|{{.Status}}' && sudo /usr/local/bin/docker-compose version"
```
- 若 `BatchMode=yes` 正常返回，说明 **SSH 免密 + 群晖 `sudo` 免密 Docker / Compose** 均已 100% 就绪。
- 若群晖重装过系统导致 `sudo` 提示输密码，可在群晖管理员 SSH 下创建 `/etc/sudoers.d/panse-docker`（权限 `0440`）：
  ```text
  15068803006 ALL=(root) NOPASSWD: /usr/local/bin/docker, /usr/local/bin/docker-compose, /usr/bin/python3
  ```

---

### 2.5 第四步：正式生产发布流程与五大安全红线

#### 唯一正式统一发布命令（必须在 Git Bash 中执行！）
先确保本机 Docker Desktop 处于运行状态，所有修改已提交并推送到 `origin/main`（`HEAD == origin/main` 且工作区干净），然后在 **Git Bash** 中进入工作树根目录执行：

```bash
export NAS_COMPOSE="sudo /usr/local/bin/docker-compose"
bash scripts/deploy_release_nas.sh
```

`scripts/deploy_release_nas.sh` 会自动串行完成以下全套闭环：
1. **获取群晖全局部署互斥锁** `/volume1/docker/panse/.panse-release-lock`（防止两台电脑同时发版互相覆盖，含 30 秒心跳续租与陈旧死锁检测）。
2. **校验同源门禁**：强制核对 `HEAD == origin/main` 且无未提交跟踪文件，杜绝群晖运行 GitHub 上无法追溯的野生镜像。
3. **持有宿主机财务写入锁**（`scripts/lib/finance_release_lock.py`）：通过 SSH 协进程在群晖宿主机上对挂载卷内的 `bootstrap.lock` 与 `pipeline.lock` 加非阻塞排他 `flock`；若线上正在执行飞书同步或批注回读，立即返回 `PANSE_FINANCE_BUSY` 并安全中止，**绝不打断在途财务批次**。
4. **数据库迁移防回退门**：核对候选镜像中的 Alembic 版本图包含当前线上 PostgreSQL `alembic_version`（如 `0164_purchase_cost_links`），防止旧分支意外回退高版本数据库代码。
5. **构建并做源码 MD5 指纹自检**：构建 `panse-system-api:latest` 后，脚本自动对本地与镜像内的 `backend/app + backend/alembic` 全部 `.py` 文件计算整体 MD5，防范 Docker BuildKit 缓存损坏吐旧代码。
6. **自动打回滚标签并流式传镜像**：将群晖当前运行中的 API 与 Web 镜像分别打上 `panse-system-api:rollback-YYYYMMDD-HHMMSS` 与 `panse-system-web:rollback-YYYYMMDD-HHMMSS` 标签，再通过 `docker save | gzip | ssh "gunzip | docker load"` 免 Registry 直传群晖。
7. **无缝切换与全项只读验收**：依次更新 `api`、`web`（强制带 `-f docker-compose.lan.yml`）、`finance-backup`，并自动调用 `scripts/verify_release_nas.sh` 校验 `/api/health`、`/api/ready`、前后端 Git Commit 一致性、关键 OpenAPI 路由、前端静态 Bundle 特征词及 Alembic `(head)` 状态。

#### 部署五大红线（AI 必守）
1. **严禁用 PowerShell 管道传镜像**：PowerShell 5.1 的 `|` 会将 `docker save | gzip` 二进制字节流按文本重编码导致群晖 `gunzip` 报错失败。在 Windows 上跑命令时，一律显式调用 Git Bash（`"C:\Program Files\Git\bin\bash.exe" script.sh`）。
2. **Git Bash 编写多行脚本调用 `ssh` 必加 `-n`**：在 Bash 循环或脚本内执行 `ssh` 命令（传流指令除外）一律写成 `ssh -n ...`，防止 `ssh` 吞掉脚本后续标准输入行。
3. **遇到 `PANSE_FINANCE_BUSY` 时严禁删锁或强杀**：线上每 15 分钟有一次飞书批注轻量轮询，或可能有在途同步批次。若撞锁，使用宿主机共享 `flock` 阻塞等待其自然释放后再调用 `deploy_release_nas.sh`：
   ```bash
   ssh -n -i ~/.ssh/panse_nas -p 2222 15068803006@DS923plus "sudo /usr/bin/python3 -c '
   import fcntl, pathlib
   root = pathlib.Path(\"/volume1/docker/panse/storage/unified-finance-shadow\")
   for name in (\"bootstrap.lock\", \"pipeline.lock\"):
       f = (root / name).open(\"rb\")
       fcntl.flock(f.fileno(), fcntl.LOCK_SH)
   print(\"FINANCE_LOCKS_FREE\")
   '"
   export NAS_COMPOSE="sudo /usr/local/bin/docker-compose"
   bash scripts/deploy_release_nas.sh
   ```
4. **严禁不带 `-f docker-compose.lan.yml` 操作 Web 容器**：群晖默认 443 端口归 DSM 系统占用，生产 Web 容器固定通过 `docker-compose.lan.yml` 暴露 `8200` 端口；且每次重建 `api` 容器后必须重启 `web` 容器以刷新 Nginx 缓存的容器 IP（否则 `/api/*` 会报 `502 Bad Gateway`）。
5. **本机 Docker Desktop 构建后强制清理（`AGENTS.md` 规定）**：每次在本机完成镜像构建或发布验证后，必须回读本机运行中容器，清理已停止的本机测试容器、`panse-system-*` 旧悬空标签和多余构建缓存，并汇报删除数量、剩余清单与引擎健康状态：
   ```bash
   docker image prune -f
   docker builder prune -f --keep-storage=6GB
   docker images --filter "reference=panse-*"
   docker info --format '{{.ServerVersion}}|running={{.ContainersRunning}}'
   ```
   > **清理禁令**：**严禁**使用 `--volumes`，**严禁**删除其他项目容器（如 `Panse-Commerce` 的 Postgres/Redis）或基础镜像，**严禁**清理群晖 NAS 上的 `rollback-*` 生产回滚镜像！

#### 紧急回滚 SOP（30 秒切回上一版）
若新版本上线后发现严重异常，可在 Git Bash 中直接将群晖切回刚备份的 `rollback-*` 标签：
```bash
# 1. 查看最新回滚标签
ssh -n -i ~/.ssh/panse_nas -p 2222 15068803006@DS923plus \
  "sudo /usr/local/bin/docker images --format '{{.Repository}}:{{.Tag}}\t{{.CreatedAt}}' | grep 'panse-system-.*:rollback-' | head -n 6"

# 2. 将选定的回滚标签重新标记为 latest / lan 并重启容器
ssh -n -i ~/.ssh/panse_nas -p 2222 15068803006@DS923plus "
  sudo /usr/local/bin/docker tag panse-system-api:rollback-<时间戳> panse-system-api:latest &&
  sudo /usr/local/bin/docker tag panse-system-web:rollback-<时间戳> panse-system-web:lan &&
  cd /volume1/docker/panse &&
  sudo /usr/local/bin/docker-compose -p panse-system -f docker-compose.lan.yml up -d api web &&
  sudo /usr/local/bin/docker-compose -p panse-system -f finance-backup.nas.yml up -d --no-build --no-deps finance-backup
"
```

---

## 三、统一财务影子系统（Shadow Finance）与飞书 209 表架构说明

### 3.1 影子运行隔离架构（零侵入旧 ERP）
1. **生产旧库绝对只读**：统一财务引擎通过 `unified_finance_source.capture_live()` 连接 PostgreSQL 主库时，强制开启 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY` 并在采集结束时 `rollback()`，**绝不修改旧 ERP 任何订单、流水或报价表**；同时严禁修改旧财务文件（`order_financials.py`、`sales_analytics.py`、`sku_utils.py`、`order_cost_service.py`）。
2. **独立影子 SQLite 状态库**：位于容器内 `/app/storage/unified-finance-shadow/`（映射到群晖 `/volume1/docker/panse/storage/unified-finance-shadow/`），包含：
   - `shadow.sqlite`（开启 `WAL` 与 `busy_timeout=30000`，存储同步批次 `batches`、差异审计 `reconciliations`、飞书映射、批注回读与运行队列）。
   - `activation.json`：当前固定为 `{"legacy_switch": false, "mode": "shadow"}`，在未获用户明确切换指令前严禁改为 `true`。
   - `bootstrap.lock` / `pipeline.lock`：宿主机与容器共享的文件级互斥锁。

### 3.2 核心代码模块地图（均位于 `backend/app/`）

| 文件路径 | 核心职责 |
| :--- | :--- |
| `services/unified_finance_source.py` | 只读抽取 PostgreSQL 快照，组装五分项成本、订单规则分类、榉木运费三七开与月结账单分摊输入 |
| `services/unified_finance_order_rules.py` | 订单计价模式分类器、公开参数 `PARAM_NUMERIC_FIELDS`（`foundation_19`）、纯插座防误判、非商品服务单识别、克隆后缀 `B1/B2` 定制 SKU 判定 |
| `services/unified_finance_monthly_bills.py` | 月结/跨月供应商配件账单（玻璃/电力轨道/岩板/五金/轨道灯带）**按下单月圈定 + 跨年剥离 + 原预估比例最大余额法拆单 + 预留幂等释放** |
| `services/unified_finance_engine.py` | 核心财务核算引擎 `calculate(snapshot)`，产出订单、成本组件、资金去向守恒（`cash_treatment`）、待核销池与双口径月报 |
| `services/unified_finance_schema.py` | 飞书多维表格 209 张表（底表 `foundation_*`、计算表 `calculation_*`、月度明细表）的字段 Schema 定义 |
| `services/unified_finance_formulas.py` | 飞书核心公式安装器与 Python 侧 `expected_values` 对账器 |
| `services/unified_finance_formula_extensions.py` | 飞书增量扩展公式列与扩展输入列（含公开参数表 `foundation_19`、双口径利润月报 `calculation_04` 等，共计 157 条飞书公式） |
| `services/unified_finance_purchase_formulas.py` | 采购/供应商账单至订单成本链条公式（`calculation_11 -> foundation_13 -> calculation_01 -> calculation_02`） |
| `services/unified_finance_pipeline.py` | 飞书写入、公式回读与**逐表逐字段零差异对账**（`difference_count == 0` 才标记批次完成） |
| `services/unified_finance_runtime.py` | 后台队列调度器、脏标记防抖合并（`mark_dirty`）、15 分钟飞书人工批注轮询与容错重试 |
| `services/supplier_bill_ocr.py` | AI 供应商账单原件识别，自动提取账单印刷账期 `printed_period`、推荐覆盖下单月 `suggested_expense_from/to` 及配件分类 `suggested_cost_component` |
| `services/supplier_bill_intake.py` / `api/supplier_bills.py` | 供应商账单入账工作台：支持 `order_direct`（按单直挂）与 `estimated_component_ratio`（按下单月原预估比例自动拆单），确认归档自动触发财务重算 |
| `services/custom_quote_config_service.py` | 《玻璃价格整理》20 项玻璃单价 + 9 项磨边/车边/打孔/缺口/大小片钢化精确计价引擎（支持嵌套字典深合并，防旧库 JSON 覆盖新增玻璃品类） |

---

### 3.3 核心业务计价与分摊规则详解

#### 1. 订单计价优先级瀑布流（`unified_finance_order_rules.py` & `unified_finance_source.py`）
每笔订单的商品与履约成本按以下严格优先级判定，并在飞书 `calculation_02` 与参数表 `foundation_19` 全透明公式化核算：
1. **退货入库仅留实损**：全额退款订单免除商品本体预估，仅保留真实已发生的物流/打包/售后实损。
2. **免商品本体**：经核实成本已归集到关联主订单的补差/重拍单（系统校验转移链无环且主订单未双免），或**纯**售后/运费/安装服务单（注意：淘宝多子单合并商品名如 `"2.1米升降桌,商家安装"` 绝不会被误判为纯服务单归零）。
3. **样块固定套餐**：小样/色板订单按 `foundation_19` 固定参数（默认 `13.50` 元）计价。
4. **插座固定套餐**：纯插座补拍单按 `30元 + 55元 × 插座个数` 计价。内置 `resolve_pure_socket_package_qty()` 严格边界保护：含米/厘米等家具尺寸词、无明确插座个数且实付 `> 500` 元、或单均价 `> 150` 元的定制家具单，绝不按 100 元倍数误拆为几十个插座。
5. **纯材料比例 80% / 片段比例 85%**：纯木蜡油/胶水等辅材单按净营收 `80%`，单买层板/抽屉/柜门等局部配件单按净营收 `85%`。
6. **纯实账直取**：五分项全部已有结清实账时直接取实账之和。
7. **常规五分项 / 定制兜底 85%**：按 `木作 + 配件 + 打包 + 物流 + 安装` 五分项独立“实账替预估”（某分项结清只替换该分项，绝不抹除其他未结分项预留）。
   - **定制兜底 85% 触发与豁免规则**：定制 SKU（`is_custom_order_sku` 自动剥离淘宝克隆后缀 `B1/B2` 后识别 `>=90` 定制尾号）若预估偏低，自动兜底至 `MAX(五分项合计, ROUND(净营收 × 85%))`；但对于**工厂木作账单已结清且人工已实审配件费（如纯实木桌面 `actual_parts = 0`）**的订单，跳过 85% 兜底，尊重真实结清成本。
   - **缺失核价诚实暴露**：若标准商品未维护五分项拆解且无有效整单理论成本（如子单含未拆解服务费导致旧表理论成本为 `0`），系统绝不伪造 `0` 成本高利润，而是保留 `missing_product_price`（`待核定`），提示人工在 ERP 补录预估成本。

#### 2. 榉木采购与榉木运费“三七开”（`foundation_19` 参数化）
- 榉木木材采购款属于我方代垫（月底工厂货款结算已做扣减，计入代垫核销，不重复计入我方成本）。
- 未含在货款扣减内的**榉木专单运费**，按飞书公开参数表 `foundation_19` 中的 **`榉木运费我方比例百分数 = 30`** 与公式列 **`榉木运费工厂比例百分数 = 100 - 我方比例 = 70`**：`30%` 计入我方当月原料运费成本，`70%` 计入工厂代垫待扣回（`cleared_cents`）。后续商务比例若调整，直接改 `foundation_19` 参数即可联动。

#### 3. 月结供应商配件账单按下单月拆单与跨年剥离（`unified_finance_monthly_bills.py`）
- **按下单月圈定**：玻璃、电力轨道、岩板、五金、轨道灯带等月结/季结实际账单到来后，严格按订单**下单月份**（`order['month']`）圈定覆盖订单，与整套利润表的收入/成本归属月完全一致。
- **跨年自动剥离（2025 年 / 12 月除外）**：若账单覆盖跨年区间（例如 `2025-12 ~ 2026-02` 的“12-2月轨道灯带账单”或“2025年玻璃账单”），系统按各月权重将 `2025` 年份额剥离为往期结算核销（`cleared_cents`），**仅将 `2026` 年下单月份的份额计入 2026 年订单成本与利润表**。
- **按原预估比例精确到分拆单 + 幂等释放原预留**：本年份额通过最大余额法（`allocation_operands`）按每笔覆盖订单未结清的对应子配件原预估比例拆分到每一单，经 `calculation_11 -> foundation_13 -> calculation_01 -> calculation_02` 写入飞书，并同步扣减该单原有的该子配件预估预留（保留同单其他未结子配件预留），既不漏算也不双计。

#### 4. 《玻璃价格整理》精确计价规则（`custom_quote_config_service.py`）
- **20 项玻璃基础单价（元/㎡，同时兼容 `-5cm/-8cm` 与 `-5mm/-8mm` 写法）**：
  - `普通白色玻璃-5cm: 30`、`普通白色玻璃-8cm: 60`、`长虹玻璃-5cm: 55`、`超白长虹玻璃-5cm: 65`、`超白长虹玻璃-8cm: 160`、`玉砂玻璃-5cm: 45`、`玉砂玻璃-8cm: 95`、`油砂玻璃-5cm: 95`、`油砂玻璃-8cm: 120`、`茶色玻璃-5cm: 55`、`茶色玻璃-8cm: 105`、`灰色玻璃-5cm: 55`、`灰色玻璃-8cm: 105`、`水波纹玻璃-5cm: 95`、`水波纹玻璃-8cm: 160`、`石头纹玻璃-5cm: 95`、`水晶玻璃-5cm: 95`、`镜子玻璃-5cm: 60`、`小灯芯玻璃-5cm: 95`、`小灯芯玻璃-8cm: 160`。
- **9 项加工辅料与钢化阶梯价**：
  - 磨边（默认必选）：`周长(m) × 2 元/m`；车边（可选）：5cm `周长(m) × 5 元/m`、8cm `周长(m) × 16 元/m`；打孔：`2 元/个`；缺口/开孔：`5 元/处`；
  - 钢化（默认开启，**镜子玻璃自动排除钢化**）：单片面积 `< 0.50 ㎡` 按普通/小片（5cm `6 元/片`、8cm `12 元/片`），`>= 0.50 ㎡` 按大片（5cm `12 元/片`、8cm `25 元/片`）。

#### 5. 飞书公式增量演进铁律（严禁破坏线上已发布表！）
- 线上飞书多维表格已有历史已发布批次（`published_batches` 非空）且单表有 100 列上限（当前最大表约 47 列，余量充足）。
- **铁律**：`unified_finance_feishu.py` 会强制校验已存在公式列的 `formula_expression` 不得变更（变更会直接抛 `formula_changed` 拒绝写入，保护历史快照可追溯性）。因此后续若需调整飞书公式逻辑，**严禁直接篡改既有同名公式列的表达式**，只能：**①调整传入既有公式的输入操作数列数值**，或 **②在 `unified_finance_formula_extensions.py` 中新增独立公式列**。

---

## 四、日常测试、线上诊断与飞书同步速查命令

### 4.1 本地自动化测试与静态门禁（在工作树 `backend/` 下执行）
```bash
# 1. 业务关系源码指纹检查
python -m app.cli.business_relationships --check

# 2. 财务核心 + 月结拆单 + 供应商账单识别 + 玻璃定制报价全量测试
pytest tests/test_monthly_bill_and_beech_freight_20261207.py \
       tests/test_supplier_bill_intake.py \
       tests/test_custom_quote*.py \
       tests/test_unified_finance*.py \
       tests/test_business_relationships.py -q

# 3. 前端 TypeScript 类型检查（在 frontend/ 下执行）
npx tsc --noEmit
```

### 4.2 线上飞书同步状态与零差异对账核验（Git Bash 免密查询）
```bash
# 查询最新批次同步状态与飞书 209 表对账差异数（正常终态：status=verified, difference_count=0）
ssh -n -i ~/.ssh/panse_nas -p 2222 15068803006@DS923plus \
  "sudo /usr/local/bin/docker exec panse-system-api-1 python -c '
from sqlalchemy import text
from app.services.unified_finance_database import shadow_engine
with shadow_engine().connect() as c:
    rows = c.execute(text(\"SELECT id, status, cutoff, formula_version, verified_at, verification FROM unified_finance_batches ORDER BY id DESC LIMIT 3\")).mappings().all()
for r in rows:
    print(dict(r))
'"
```

### 4.3 手动将线上影子系统标记脏数据并触发增量同步到飞书
```bash
ssh -n -i ~/.ssh/panse_nas -p 2222 15068803006@DS923plus \
  "sudo /usr/local/bin/docker exec panse-system-api-1 python -c '
from app.services.unified_finance_triggers import mark_dirty
print(mark_dirty(\"manual_reconcile_trigger\"))
'"
```

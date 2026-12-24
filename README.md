# Sequoia-X: 王者回归 | The King Returns

> A 股量化选股系统 V2 | A-Share Quantitative Stock Selection System V2

---

## 简介 | Introduction

Sequoia-X V2 是面向 A 股市场的量化选股系统，基于现代 Python 工程化标准从零重构。
系统以 OOP 架构、向量化计算和增量数据更新为核心设计原则，每日收盘后自动选股并推送至飞书群。

系统默认从 TickFlow 免费服务获取 A 股日 K，历史和增量行情保存在本地 SQLite。也可以选择 BaoStock、AkShare 或 Tushare Pro，并自行配置备用顺序。

---

## 运行模式

```bash
python main.py                                      # 更新行情、选股并推送
python main.py --backfill                           # 回填主源历史，默认 TickFlow
python main.py --backfill --data-provider baostock  # 回填 BaoStock 历史
python main.py --sync-only --data-provider baostock # 仅更新 BaoStock 数据库
```

---

## 内置策略 | Strategies

| 策略 | 说明 |
|---|---|
| **TurtleTrade** | 海龟突破：20日新高 + 成交额过亿 + 阳线防诱多，按流通市值排序 |
| **MaVolume** | 均线+放量突破 |
| **HighTightFlag** | 高而窄的旗形整理突破 |
| **LimitUpShakeout** | 涨停洗盘回踩确认 |
| **UptrendLimitDown** | 上升趋势中的跌停反包 |
| **RpsBreakout** | 欧奈尔 RPS 相对强度突破 |
| **PrivatePlacement** | 定向增发公告监控，使用 AkShare |

---

## 快速开始 | Quick Start

### 环境要求

- Python >= 3.10

### 1. 安装依赖

```bash
# 推荐使用 uv（快速包管理器）
uv sync

# 或者 pip
pip install .
```

### 2. 配置行情源和飞书

```bash
cp .env.example .env
# 填写 FEISHU_WEBHOOK_URL，再按需修改 DATA_PROVIDER
```

| 行情源 | 设置 |
| --- | --- |
| TickFlow（默认） | `DATA_PROVIDER=tickflow`，免费日 K 服务，无需 API Key。SDK 随上面的 `uv sync` 或 `pip install .` 一起安装。 |
| BaoStock | `DATA_PROVIDER=baostock`，无需配置凭据。 |
| AkShare | `DATA_PROVIDER=akshare`，使用新浪日 K 和交易所名录。逐股请求较多，可提前用 `--sync-only` 同步，或按部署端实测调大时间预算。 |
| Tushare Pro | `DATA_PROVIDER=tushare`，配置有日线、复权因子、每日指标和交易日历权限的 `TUSHARE_TOKEN`。 |

备用列表默认为空。下面的配置会在 TickFlow 不可用时尝试 BaoStock。

```dotenv
DATA_PROVIDER=tickflow
DATA_PROVIDER_FALLBACKS='["baostock"]'
```

### 3. 首次回填历史数据

```bash
python main.py --backfill
```

配置了备用源后，按上面的 `--backfill --data-provider` 命令为每个备用源单独回填。保持备用库更新，可以在盘后预先运行它的 `--sync-only` 任务。两种维护模式只操作指定的源。

### 4. 日常运行

```bash
python main.py
```

建议配合 crontab 每个交易日收盘后自动执行：

```cron
15 19 * * 1-5 cd /root/Sequoia-X && .venv/bin/python main.py >> log.txt 2>&1
```

北京时间 15:00 前，日常任务和 `--sync-only` 使用最近已收盘的交易日。15:00 起使用当日，休市则跳过行情任务。行情类卡片会显示所用交易日和数据源。

日常任务先检查主源的目标日行情。临时失败时限次补拉，明确拒绝访问时直接尝试下一家。行情策略要求通过市场覆盖率和历史检查，RPS 的 120 日涨幅需要 121 根有效日 K。全部行情源不可用时，行情任务以非零状态退出。

---

## Docker Compose 部署

Docker Compose 在北京时间周一至周五 19:15 执行日常任务。容器使用 `linux/amd64`，因为锁定的 AkShare 依赖需要 x86-64。Apple Silicon 和其他 ARM 主机需要 Docker 的 amd64 模拟支持。

首次部署先复制 `.env.example` 为 `.env`，填好行情源和默认飞书地址 `FEISHU_WEBHOOK_URL`。仅在策略需要独立机器人时，取消对应 `STRATEGY_WEBHOOK_*` 行的注释并填写实际地址。

从宿主机 cron 迁移时，先停用旧的定时任务并等待正在运行的任务退出，再复用或迁移 `./data` 下各数据源的 SQLite 文件。自定义主库路径时，可在 `.env` 中设置 `DB_PATH=/app/data/custom.db`。

```bash
docker compose build
# 主源还没有历史数据时执行
docker compose run --rm --no-deps a-stock python main.py --backfill
# 以 BaoStock 为例，已配置的备用源缺历史时也要单独回填
docker compose run --rm --no-deps a-stock python main.py --backfill --data-provider baostock
docker compose up -d
docker compose logs -f a-stock
```

已有完整历史数据的库可跳过对应的回填。修改 `.env` 后，重新执行 `docker compose up -d` 应用新配置。

---

## 目录结构 | Project Structure

```
Sequoia-X/
├── main.py                      # 日常选股、回填和仅同步入口
├── pyproject.toml               # 依赖声明 + ruff/pytest 配置
├── .env.example                 # 环境变量模板
├── data/                        # SQLite 数据库（运行时生成，不入 git）
├── sequoia_x/
│   ├── core/
│   │   ├── config.py            # Pydantic-settings 配置管理
│   │   └── logger.py            # rich 结构化日志
│   ├── data/
│   │   ├── engine.py            # 回填、增量和 SQLite 校验
│   │   ├── selection.py         # 盘后数据源选择
│   │   └── providers/           # 四家数据源适配器
│   ├── strategy/
│   │   ├── base.py              # 策略抽象基类
│   │   ├── turtle_trade.py      # 海龟交易策略
│   │   ├── ma_volume.py         # 均线放量策略
│   │   ├── high_tight_flag.py   # 高窄旗形策略
│   │   ├── limit_up_shakeout.py # 涨停洗盘策略
│   │   ├── uptrend_limit_down.py # 上升跌停策略
│   │   └── rps_breakout.py      # RPS 突破策略
│   └── notify/
│       └── feishu.py            # 飞书 Webhook 推送
└── tests/                       # 属性测试（hypothesis）
```

---

## 数据说明

- **存储**　TickFlow 默认用 `data/sequoia_v2_tickflow.db`。选择 BaoStock 作主源或备用源时，它的默认库为 `data/sequoia_v2.db`。AkShare 和 Tushare 分别使用 `data/sequoia_v2_akshare.db` 和 `data/sequoia_v2_tushare.db`。
- **从旧版升级**　如果旧配置省略了 `DATA_PROVIDER`，且 `DB_PATH` 为 `data/sequoia_v2.db` 或 `./data/sequoia_v2.db`，程序会使用新的 TickFlow 默认库。已有 BaoStock 数据保留在原文件。首次使用 TickFlow 前需运行 `python main.py --backfill` 填充新库。
- **旧备用列表**　如果旧配置省略了 `DATA_PROVIDER`，并已将 TickFlow 列入备用列表，可以显式设置 `DATA_PROVIDER=baostock` 保留原来的顺序，或者从备用列表中移除 TickFlow。
- **自定义路径**　除上述旧配置外，`DB_PATH` 仅覆盖主源的数据库路径。显式选择 `DATA_PROVIDER=tickflow` 并将 `DB_PATH` 指向已有 BaoStock 行情的库时，来源校验会报错。
- **口径**　SQLite 存后复权 OHLC、以股计的成交量和以元计的成交额。各源的后复权算法和量额精度可能有差异，行情历史按源分库。
- **BaoStock**　日更沿用逐股后复权查询，避免 0.9.4 的未复权批量数据改变已有库的口径。
- **切回 BaoStock**　在 `.env` 显式设置 `DATA_PROVIDER=baostock`。旧库在默认位置时可省略 `DB_PATH`，使用自定义位置时填入原库路径。如果备用列表中有 `baostock`，请将其移除。

---

## 许可证 | License

MIT

# 留卷 · 社区档案馆保留与处置编目

北埠社区档案馆有 1 名主管、3 名编目员和一组外聘审计员。入库清单来自活动秘书组和馆务理事处，保管员以前用 `北埠移交登记.csv` 登记纸质档案盒，用共享表里的备注跟踪保留令，再凭各自抄录的标签签发交接。搜索相似历史盒困难，保留令不能自动覆盖新入库盒，部分签署会让外运清单和实体封签不一致。

留卷接收档案系列、馆内闭卷日期、盒位与实物封签。编目员可用既有验证样本获得类别建议，主管按封签签署同系列处置交接清单。仓储接收签名、封签及交接引用，可以逐盒确认。馆内周期和演示材料均为合成，没有连接真实档案销毁系统。

## 快速启动

```bash
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://localhost:18432/health
```

- 网关 18432、FastAPI 19432、PostgreSQL 17932。OpenAPI 在 `/openapi.json`。
- 技术栈为 Python、FastAPI、scikit-learn、psycopg、PostgreSQL、Redis、Nginx。五个容器分别负责网关、HTTP API、后台分类、事实表及心跳服务。
- 本地开发可从 `backend` 安装 `requirements.txt`，设置数据库及 Redis 连接后运行 `uvicorn main:app` 与 `python -m core.queue_worker`。
- 环境变量见 `.env.example`。`SEED_DEMO=true` 自动安装演示账号、2 个档案系列、3 盒和 18 个核准训练样本。使用自然键插入，重复播种保留已记录的业务数据。
- `backend/domain/` 按入库、样本训练、保留令和交接编目划分。`backend/migrations/` 保存表、约束和索引。`backend/core/` 提供用户、事务、审计和 worker。
- JWT 通过 `POST /auth/login` 获取，后续请求附上 `Authorization: Bearer <token>`。公开入口为健康检查及 OpenAPI。
- 采用 MIT License。

| 角色 | 演示账号 / 密码 | 工作入口 |
|---|---|---|
| 主管 `admin` | `admin` / `admin-wangxu-demo` | 建系列，核验训练例，发起和解除保留令，独立签派清单 |
| 编目员 `operator` | `operator` / `operator-wangxu-demo` | 入库登记、触发文本模型、提交和撤回复核提议 |
| 审计员 `viewer` | `viewer` / `viewer-wangxu-demo` | 查询系列、盒、保留令及清单，核对封签 |

## 当班剧本

1. 09:05 打开 `NQ-EVENT` 的入库清点，确认 `NQ-EVENT-A` 在西库一层 A-11、`NQ-EVENT-B` 在 A-12。
2. 09:15 核对旧的闭卷日期 2018-03-08、2019-07-18 及两枚封签 `NQ-SEAL-A`、`NQ-SEAL-B`。
3. 09:30 检查 `GET /catalog/coverage` 后，对 2 盒分别提交评估并轮询 `GET /jobs/{id}`，按建议使用内部短周期。
4. 09:45 编目员用两条评估提交各盒的处置提议。对已安装的 `NQ-FOUND-A` 检查永久类无法进入处置。
5. 10:10 主管登记跨盒的活动系列保留令，同时为 B 盒登记专项复核令。尝试签两盒交接时系统返回涵盖范围及在效保留令编号。
6. 11:00 接到系列移交复核完成通知，录入系列令解除说明。B 盒专项令仍会阻断整张清单，A 盒的提议继续处于待签。
7. 13:30 专项附件回馆后录入专项解令，使用 `北埠外运清点-11.csv` 对应的交接引用、两个档案盒和封签签署清单。
8. 15:00 审计员用清单编号核对逐盒封签，状态应为 `signed`，原提议不能撤回或进入第二张清单。

## 模型、状态及政策

输入为摘要文本和来自馆内已复核历史的类别标签，支持中文与英语文本。NFKC 归一、英文词计数及中文相邻字对产生稀疏特征，以 `MultinomialNB(alpha=1)` 拟合。验证例按编号排序供训练，并保存数据 SHA-256、各类概率及命中词数。每类至少 3 例，模型置信低于 0.60、零词命中或人工改变类别时，提议须带足够的人工复核说明。模型建议随训练样本变化，每次计算保留自己的证据快照。

`Retention` 指内部流程使用的 `short`（闭卷后 2 年）、`extended`（5 年）和 `permanent`（永久排除在处置外），由 `retention_policy.py`、样本与评估迁移、提议迁移和类别输入模型约束。二月末的闰日采用目标年的二月末。处置状态 `shelved`、`proposed`、`signed` 由 `DispositionState` 和 `proposals.py` 根据现行提议与签署清单导出。保留令通过解除时间标记状态，其原始理由与解除说明都留存。

主管与编目员必须是不同身份。同一系列的保留、解除、签署和提议都以系列行维持原子性。任何一箱未到期、受保留令覆盖、非同系列或缺少待签提议时，整张签署拒绝。成功的事务同时写入清单头和所有所列封签。

## 年末复核名单（120 盒摘要 / 20 席位）

年末把现有评估入口（`archive_boxes` 摘要 + 每盒最新 `catalog_assessments`）的 120 盒摘要批量生成 20 席复核清单。实现位于 `backend/domain/review_text.py`（扫描文本归一）、`review_selection.py`（风险打分与席位分配）、`review_batch.py`（断点续跑编排）与 `review_routes.py`（API），表结构见 `backend/migrations/050_review_batches.sql`。

处理规则与工单逐条对应：

- **扫描重复**：NFKC 归一仅用于判重键；按换行、句读和空格切分风险单元，对“同一句抄两遍”（整句重复、重复物理行、重复分句/词组、无分隔的 `SS` 双写）做稳定去重，保留首次出现顺序，**同一盒内的风险排序绝不重排**；判重后输出 `risk_lines` 与 `clean_summary`，并记录 `duplicate_removed`、`doubled_collapsed`。
- **简写卡一行**：归一与选座都没有最少行数/长度门槛，单行简写卡的每个单元原样保留（`single_line=true`）。
- **永久内容保护**：`category='permanent'` 的盒先走受保护车道，按风险序直接占席，不受系列上限约束；打分本身与摘要长度无关（不奖励长段活动说明），短永久卡不会被挤出。
- **繁忙系列限额**：普通按风险序（分数降序、accession 升序，完全确定）填席，每个系列默认上限 `ceil(席位/2)`（20 席即 10 席），可用 `max_per_series` 调整；仅当限额导致席位闲置时，末轮才放宽限额补齐，并以 `reason=risk_ranked_cap_relaxed` 标注。
- **8 秒预算**：120 盒的归一、打分与分配为纯内存计算加少量分批提交，本机实测全量生成约 0.1 秒；`tests/test_review_selection.py` 与 `tests/test_review_batch_db.py` 都断言整批低于 8000ms。
- **断点续跑、不重复占位**：`review_candidates` 按 20 行/批提交打分检查点（`review_batches.processed_count` 为稳定 accession 序游标），`review_batch_items` 按 5 席/批提交；`PRIMARY KEY (batch_no, seat_no)` 与 `UNIQUE (batch_no, accession)` 从约束上杜绝重复占位，同批再跑只补缺失前缀。每批一把会话级 `pg_advisory_lock` 串行化并发运行；相同 `batch_no` 的重复请求幂等返回，中断后 `POST /review-batches/{batch_no}/resume` 或重跑 CLI 即续跑。
- **已签交接不丢数据**：复核流程对 `disposition_manifests` / `disposition_manifest_lines` 只做 `SELECT`，复核表也不与交接表建外键级联；`rebuild` 只删除本批 `review_candidates` / `review_batch_items` 并重绕游标。集成测试在生成、续跑、并发和重建前后快照交接表，断言逐行不变。已签交接的盒若入选，清单中以 `signed_handoff=true` 与 `manifest_no` 标出供审计核对。

API（需登录；读取任意角色，生成/续跑/重建需 `operator` 或 `admin`）：

```bash
# 一次性生成（默认 batch_no=RB-<年份>-YEAREND，seats=20；同名重复调用幂等）
curl -fsS -X POST http://localhost:18432/review-batches \
  -H "Authorization: Bearer <token>" -H 'Content-Type: application/json' \
  -d '{"seats":20,"series":["RV-EVENT","RV-FOUND","RV-DEVICE","RV-ARCH"]}'
# 兼容键名 seat_limit / series_codes；另有同义入口 POST /review/checklist
curl -fsS http://localhost:18432/review-batches/RB-2026-YEAREND/checklist -H "Authorization: Bearer <token>"
curl -fsS -X POST http://localhost:18432/review-batches/RB-2026-YEAREND/resume -H "Authorization: Bearer <token>"
```

命令行（容器内或本地 `backend/` 下，环境变量与 API 相同）：

```bash
python -m scripts.review_checklist --seats 20 --out artifacts/review-2026.json
# 中断演练：先在 2 个打分块后停（退出码 3），再用同一 batch_no 续跑
python -m scripts.review_checklist --batch-no RB-DRILL --series RV-EVENT ... --interrupt-after-chunks 2
python -m scripts.review_checklist --batch-no RB-DRILL --series RV-EVENT ... --resume
```

可复现的 120 盒演练数据（88 盒繁忙活动系列含各类扫描重复、8 张短永久卡、14 盒设备维保含一条专项保留令、10 盒综合卡含 2 盒已签 `RV-MF-2026-01`，并对 120 盒跑真实文本模型评估）：

```bash
docker compose exec -T backend python -m scripts.seed_review_scenario
docker compose exec -T backend python -m scripts.review_checklist \
  --batch-no RB-2026-SCENARIO --seats 20 \
  --series RV-EVENT --series RV-FOUND --series RV-DEVICE --series RV-ARCH
```

测试（纯策略测试无需数据库；数据库测试在 `DATABASE_URL` 不可达时自动跳过）：

```bash
cd backend && python -m pytest tests/ -q
```

## 目录结构

```text
├── backend/                 FastAPI 应用、业务处理和后台任务
│   ├── main.py              应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── Dockerfile           构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt     Python 依赖清单
│   ├── core/                运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py        读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py   登录和身份查询接口
│   │   ├── jobs.py          后台任务入队与状态查询
│   │   └── queue_worker.py  从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/              档案盒入库、类别建议、保留令、逐盒处置与年末复核名单
│   │   ├── routes.py        业务 API 的路由入口
│   │   ├── accessions.py    登记档案系列、库位和封签
│   │   ├── text_model.py    根据样本生成档案类别建议
│   │   ├── holds.py         登记和检查档案保留令
│   │   ├── manifests.py     生成处置交接清单并记录逐盒确认
│   │   ├── review_text.py   扫描摘要去重归一，保持盒内风险顺序
│   │   ├── review_selection.py  长度无关风险打分、永久保护与系列限额分配
│   │   ├── review_batch.py  复核批次的检查点、断点续跑与席位占位
│   │   ├── review_routes.py 复核清单 API
│   │   ├── tasks.py         为 worker 注册本项目的异步任务
│   │   └── seed.py          准备业务演示数据
│   ├── migrations/          按编号执行的 PostgreSQL 迁移，覆盖档案入库、类别学习、保留令、处置凭据与年末复核批次
│   │   └── 001_core.sql     创建账号、审计事件和任务队列表
│   ├── tests/               复核归一/分配纯逻辑测试与 PostgreSQL、HTTP 集成测试（pytest）
│   └── scripts/             演示环境初始化、120 盒复核演练数据与复核清单 CLI
│       ├── seed_demo.py     初始化演示账号并导入业务样例
│       ├── seed_review_scenario.py  安装 120 盒年末复核演练场景（扫描重复/短永久卡/繁忙系列/已签交接）
│       └── review_checklist.py      断点续跑的 20 席复核清单生成命令
├── gateway/                 Nginx 网关配置
│   └── default.conf         转发 HTTP 请求到 API，并限制登录频率
├── .env.example             本地启动所需的环境变量示例
└── docker-compose.yml       编排网关、API、worker、PostgreSQL 与 Redis
```

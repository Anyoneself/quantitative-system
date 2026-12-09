# 项目结构与文件职责

下列结构列出项目的源码、配置、脚本、测试及文档。运行时数据单独说明，不展开版本控制元数据、缓存和本地环境文件。

当前网页开放总览、行情中心、研究工作台、买入卖出、自动化交易和系统设置。研究分区连接数据与版本、组合实验、单股验证、单股回测和前向模拟，加载 `experiments.js`、`paper.js` 与 `workbench.js`；手工账本页面仍不参与导航。买卖栏目核对草稿后可探测同花顺交易页控件并自动填入代码、限价、数量（默认不按买入/卖出，永远不按确认），最终确认仍在客户端由人完成；自动化栏目保存实盘规则草案并检查接入缺口，尚无执行器，后端始终阻断实盘启动。买卖栏目另有「期货交易」子视图，接 `src/execution/` 执行层：默认本地模拟撮合，只有显式连接 CTP sidecar 后才发送真实期货委托，连接失败不回落。

目标功能、研究与交易链路、优先级及阶段验收见 [成熟量化软件功能规划](quantitative-software-functions.md)。该规划不表示对应功能已经实现。

## 研究链路与模块边界

```text
浏览器：研究工作台 / 单股验证 / 回测 / 组合实验 / 前向模拟
  |
  +-- api/workbench.py：同源、本机 Host、令牌校验，20 MB 请求上限
  |      |
  |      +-- research/workbench.py：数据登记、版本冻结、最多 10 个任务、单执行者
  |      |      +-- storage/research_repository.py --> SQLite：快照目录、策略、任务
  |      |      +-- research/capture.py --> 未复权日线 / 历史成员清单
  |      |      +-- research/dataset.py / audit.py --> 冻结快照 / 体检
  |      |      +-- strategy.py / engine.py / execution.py --> 组合历史模拟
  |      |      +-- experiment.py --> 滚动选参 / 样本外 / 最终留出 / 成本压力
  |      |      +-- archive.py --> 完整性校验 / 摘要缓存 / 实验档案
  |      |      +-- paper.create_session --> 最终冻结参数 / 来源实验 / 独立模拟资金
  |      |
  |      +-- research/observers.py：持久启用配置 / 重启核验 / 最多 3 个后台观察器
  |             +-- paper.watch_session --> 收盘推进 / 日历检查 / 运行心跳
  |             +-- session_store.py --> 原子存档 / 版本链 / 暂停与显式恢复
  |
  +-- api/research.py --> 现有单股样本外验证与成本回测
  +-- api/experiments.py / api/paper.py --> 保留独立实验及模拟接口

研究输入、任务、版本、报告、前向会话之间保留编号及指纹关联。
此链路没有券商适配器，不读取真实账户，也不创建真实订单。
```

`research/workbench.py` 负责编排，不重写策略或模拟引擎；SQLite 迁移 5 登记研究元数据、不可覆盖的策略版本和任务，迁移 6 保存后台观察配置；完整行情快照及实验报告仍用文件归档。队列由项目目录文件锁保护，后台观察协调器及各会话另有独立锁。任务失败不删除，进程中断的运行任务不自动重跑；后台观察保存显式授权，但代码/依赖变化、会话暂停或损坏时阻断恢复。文件版本链不迁移进关系表，不丢失原有恢复语义。

研究与模拟的同源本机 Host 校验允许 Colima 端口转发，不要求容器内监听为回环地址；宿主机必须保持回环地址绑定，当前未提供远程用户鉴权，不能仅依靠 Host 和令牌将服务公开到网络。此调整不改变同花顺桥对监听和客户端来源的严格本机限制。所有研究写操作仍须 JSON 类型及操作令牌。源码、Python 与 scikit-learn 版本共同进入运行指纹，不能在源文件变更后沿用旧进程发布新研究。

## 单股分析与榜单决策链路

```text
公开日线（腾讯前复权）           沪深300 日线（新浪）
      |                                 |
      +---> data/bar_cache.py：先读 SQLite daily_bars，新鲜直接用；缺失/过期/强制刷新才联网并回写
      |     data/daily_refresh.py：每个交易日 07:50 刷新最近用过的标的 + 持仓 + 自选 + 股票池
      v                                 v
indicators.py / patterns.py       regime.py --15 分钟内存缓存 + 同一日线缓存--> MarketRegime
ml_model.py（九种算法）                 |      趋势 上行/震荡/下行 · 波动 高/中/低
fund_flow.py（按日线截止日对齐）        |      RISK_ON / NEUTRAL / HIGH_VOL / RISK_OFF
divergence.py                           |      仓位上限 100% / 70% / 50% / 35%，评分 +3 / 0 / -3 / -6
      |                                 |
      +------------> advisor.generate_advice(..., regime) <------+
                        |  _ScoreLedger 记录：模型基准、资金流、背驰、MACD、
                        |  形态、年线位置、市场环境、模型门禁封顶
                        v
                 Advice(score, action, contributions[])
                        |
                        v
             insight.enrich_advice(advice, bars, regime)
                        |  置信度 = 样本充足度(40) + 判别力(35，按 Wilson 区间宽度折减) + 信号一致性(25)
                        |  关键价位 = 支撑/阻力/ATR(14)/止损/盈亏比
                        |  仓位计划 = 单笔 1% 资金风险 ÷ 止损距离，单票 ≤25%，再乘环境上限
                        |  相对强弱 = 个股 5/20 日收益 − 沪深300
                        v
        /api/advise ──> advice.contributions + advice.insight + regime
        market_scanner ──> ScanResult(drivers, confidence, stop, position, …) + snapshot.regime / action_counts / score_summary
                          |
                          +--> scan_archive.save_archive（仅完整完成的轮次）--> data/app/market_scans/<pool>/<date>.json
                          +<-- 打开页面 / 切换股票池时若当日已归档则直接返回，不重复计算；手动“更新候选”传 force 才重算
        scan_archive.DailyScanScheduler ──每个交易日 08:00（启动时补算）──> 涨幅 500 / 跌幅 500
        /api/market-regime ──> 总览市场环境面板
        market_view.build_market_view ──> 总览「市场判断」：按行业聚合样本股（榜单候选 / 推荐 / 持仓 / 自选 / 股票池）的主力资金净流入
                          （fund_flow 缓存）与缓存日线涨幅 → 板块资金流向、流入持续度、明日倾向（动量排序评分，非预测保证），
                          叠加推荐买入与持仓卖出建议；板块部分按日归档 data/app/market_view/<date>.json，每日日线刷新后重算
```

市场环境由 Web 层（单股分析、扫描启动）预先读取并缓存，`build_advice` 只读取缓存、不主动联网；缓存缺失时评分不含环境调整并在界面标明。所有洞察只用于解释和仓位控制，不产生订单，也不改变研究链路的实验与模拟。

## 期货执行链路

```text
浏览器：买入卖出 › 期货交易（futures.js，买卖页内独立子视图）
  |  /api/execution/order · cancel · mark · connect · disconnect · snapshot · status
  v
web.py ──> execution/service.py：ExecutionService（持有当前网关、标记价、显式切换）
             |
             +-- 默认 execution/gateway.py：SimulationGateway
             |     本进程撮合：限价穿越成交 / 市价按标记价成交 / T+0 多空开平
             |     保证金与实现盈亏按 execution/contracts.py 的乘数、保证金率估算
             |     标记价更新后重撮合挂单；不发任何真实委托
             |
             +-- 显式 connect 后 execution/ctp_gateway.py：CtpGateway
                   本机 HTTP（默认 127.0.0.1:8765）──> scripts/ctp_gateway.py（sidecar）
                   sidecar 不可达 / 未就绪 → connect 抛错，服务层不切换、不回落模拟
                                                   |
                                                   v
                                        .venv-ctp（Python 3.12）+ tqsdk
                                        CTP_MODE=kq  天勤快期模拟（真实行情、服务器端撮合）
                                        CTP_MODE=sim tqsdk 本地模拟
                                        CTP_MODE=real 券商 CTP 账户
                                        凭据只在 sidecar 进程环境变量中，主系统不保存
```

### 交易闭环：风控、档案、事件与日报

```text
POST /api/execution/order
  |
  v
execution/service.py.place_order
  |-- 幂等：client_order_id 已在档案 → 直接返回原委托（ORD-03 防重复）
  |-- 读取账户 / 持仓 / 标记价 / 通道状态 / 暂停状态 / 近 1 分钟委托数
  |-- execution/risk.py.evaluate_order（RISK-01/03/05，逐项留痕 RISK-06）
  |     暂停新增（平仓放行）· 通道已连接 · 白名单 · 单笔手数 · 单合约持仓 / 可平手数
  |     账户总持仓手数（全部合约合计，集中度）· 保证金（估算 ≤ 可用且占用后 ≤ 上限）· 当日亏损停机线 · 委托频率 · 真实通道只限价
  |-- 未通过 → execution_orders(REJECTED, risk_result) + execution_events(RISK_BLOCK) ，不发送
  |-- 策略归属 → 策略必须「启用」且合约在策略范围内；开仓在 BEGIN IMMEDIATE 事务内核对策略预算与策略单合约上限
  |            （已占用保证金 + 未完成开仓预占 + 本笔估算 ≤ 预算，RISK-02 原子预占）
  |-- 通过   → 同一事务写 execution_orders(PENDING)（档案不可写则拒绝发送），再 gateway.place_order
  |            通道无回应 → 状态 UNKNOWN + 严重事件，不自动重发；通道拒绝 → REJECTED + 警告事件
  |            成功 → 以通道编号重写档案、写入成交（fill_key 去重，ORD-04）、ORDER_SUBMITTED 事件
  v
storage/execution_repository.py --> SQLite 迁移 7/8：execution_orders(含 strategy_id) / execution_fills / execution_events / execution_settings /
                                   execution_strategies / execution_strategy_versions

GET /api/execution/snapshot   通道实时账户、持仓、委托、成交 + 当日档案中被拒绝/未知的委托 + 风控摘要
GET /api/execution/orders[/id] 档案查询（日期 / 状态 / 合约）与单笔追溯（风控结果、成交、事件）
GET/POST /api/execution/risk  限额读取 / 乐观版本保存（CONFIG_CONFLICT 时拒绝覆盖）
POST /api/execution/halt      暂停新增 / 恢复（需原因，写 critical / info 事件）
GET /api/execution/events, POST /api/execution/events/<id>/ack   事件列表与人工确认
GET /api/execution/report?date=  日报：委托 / 成交 / 风控拒绝 / 结果未知 / 名义金额 / 实现盈亏 + Markdown
POST /api/execution/reconcile 对账核实（连接 CTP 后自动执行一次）：按通道状态核实档案中未完成 / 结果未知的委托，
                              登记本系统未记录的外部委托，比较档案成交推导持仓与通道持仓；仍有未核实委托则自动暂停新增
POST /api/execution/plan      目标持仓 → 调仓步骤（先平后开，按当前持仓算差额，每步只读风控预检，可带 strategy_id 累计预算预检）
GET/POST /api/execution/strategies[/<id>[/status]]  策略登记（名称 / 负责人 / 范围 / 保证金预算 / 单合约上限）、每次修改生成新版本、
                              草稿→启用→暂停→归档状态流转；委托以 strategy_id 归属，为空即手工委托（PORT-05）
GET/POST /api/execution/holidays  交易所节假日日历，调度器据此跳过
GET /api/execution/events?format=csv  事件档案 CSV 导出
POST /api/execution/cancel-all  人工撤销当前通道全部未完成委托（RISK-05：暂停新增、撤单、减仓/平仓分别操作；平仓走“目标为零”的调仓计划）
GET /api/execution/quote?symbol=  行情：真实通道经 sidecar /quote 取最新价/买卖一/涨跌停/乘数并作为保证金参考价；模拟返回标记价
GET/POST /api/execution/signals · POST /signals/plan · POST /signals/status
                              统一策略输出（STR-03）：目标仓位 + 原因 + 数据时点 + 有效期，来源可为页面或外部研究进程；
                              信号只能生成调仓计划再经风控逐笔提交，状态 待处理→已生成计划→已执行 / 已过期 / 已取消
GET/POST /api/execution/contracts  合约规格目录（DATA-01）：内置乘数/保证金率 + 用户覆盖（按品种或合约）
GET /api/execution/account-history · POST /api/execution/account-snapshot   账户日终记录（ACC-06），调度器收盘后自动记录
POST /api/execution/strategies/<id>/rule · POST /strategies/run · GET /rules
                              可执行策略（execution/rules.py）：均线交叉 / 区间突破规则对价格序列求值产出信号；价格序列来自
                              真实通道 K 线（sidecar /klines）或本系统记录的标记价/行情点；调度器在日盘 09:00-15:00 每 60 秒求值；
                              开启“自动执行”的策略只在模拟盘自动生成计划并提交通过风控的步骤，真实通道始终人工确认
GET /api/execution/whoami     按 X-Operator-Token 识别的操作员与角色（execution/operators.py：config/operators.json，trade / risk / release / admin）
GET /api/ops/live-readiness   实盘就绪检查（阶段 C 清单）：tqsdk 环境、sidecar、限额、暂停、执行权为阻断项；策略、预算、备份、日历、分权、告警、对账为建议项
GET/POST /api/execution/alerts 告警推送设置（webhook、最低等级）；GET /alerts/summary 未确认事件计数（导航角标）
GET /api/ops/health           api/ops.py：数据库、执行层、CTP sidecar、对账核实、交易时段调度、告警推送、数据库备份、存储容量、
                              榜单调度、研究进程、后台观察、市场环境、只读桥
GET /api/ops/data-health      本地日线库、榜单归档、市场环境、原始响应归档、行业缓存、前向模拟会话的覆盖与最新时点
POST /api/ops/backup · GET /api/ops/backups · POST /api/ops/backups/verify   storage/backup.py：在线备份 + 完整性检查 + 只读恢复演练
GET /api/ops/scheduler · POST /api/ops/scheduler/run   execution/scheduler.py：08:45 盘前对账、15:30 日报归档、16:00 备份
```

调度器与榜单定时计算同一模式（守护线程、到点幂等、失败重试），日报归档到 `data/app/execution_reports/<date>.{md,json}`，
备份到 `data/backups/`（默认保留 30 份，按数量清理，不碰主库）。告警推送只在用户填写 webhook 并启用后发送，
5 分钟内同类同文去重，失败只记录不重试。日报含执行质量（成交率、成交等待、限价偏差）；查询历史日期时优先读取当日收盘后归档的 JSON（含当时的实现盈亏），没有归档再按档案重算。
策略列表同时给出账户层汇总：启用策略预算合计、已占用/预占、账户可用与占用保证金、手工/外部占用，预算合计超过账户权益时标红提示。

重启恢复（OPS-04）：模拟执行器首次使用时按档案重放成交重建持仓与实现盈亏、恢复未完成挂单（需重新设置标记价才撮合）；
真实通道的状态以柜台为准，不从档案重建，只做对账。对账不自动抹平差异：外部委托只登记并告警，持仓差异只展示。

操作员与角色（SEC-01/03）：`config/operators.json` 登记操作员（名称、令牌 SHA-256、角色），角色 trade（下单/撤单/提交计划）、
risk（限额/暂停/策略状态与规则/撤销全部）、release（连接真实通道）、admin（告警/合约/日历）；只配置 `EXECUTION_OPERATOR_TOKEN`
时视为单个全角色操作员；都未配置则不校验。每条事件记录操作者（迁移 10 的 operator 列）。令牌由页面存于 sessionStorage，不落库。单执行者（OPS-06）：Web 进程以
`.execution.lock` 文件锁持有执行权，拿不到锁的第二个进程为只读备用实例，所有会产生委托或改变授权的操作返回 EXECUTOR_STANDBY。
备份可配置 `QUANT_BACKUP_MIRROR_DIR` 异机镜像目录（挂载盘 / 同步目录），复制后校验哈希。
连接 CTP 真实通道（SEC-04）要求 confirm=true 且风控限额已由用户保存（默认值不能上实盘），连接时写入发布记录
（通道、限额版本、启用策略、理由）并产生严重事件。限额默认值只用于首次展示并在页面标明“未保存”，不代表适合用户；暂停新增只阻断开仓，平仓与撤单仍允许；
事件确认只表示有人处理，不改变委托状态。`/api/execution/*` 与研究接口一样只接受同源本机访问。
前端：`futures.js` 的风控面板 / 委托追溯 / 档案 / 日报，`ops.js` 的总览「运行与风险」视图（健康卡片 + 事件中心）。

执行层数据模型（`execution/models.py`）统一为期货口径：方向 LONG/SHORT 指本笔委托的买卖方向，开平 OPEN/CLOSE，手数为正整数；平多用 SHORT、平空用 LONG。主环境是 Python 3.14，tqsdk 没有对应轮子，所以真实通道只能放在 3.12 sidecar；sidecar 把 tqsdk 的 ALIVE/FINISHED、volume_left、is_error 映射成本系统的委托状态，并在上期所/能源中心平仓时自动区分平今平昨。真实委托在前端每笔都要确认；股票侧的同花顺桥与期货执行层互不调用。

## 启动与组件关系

```text
macOS: ./start.sh
  |
  +-- .env.example --首次复制、不覆盖--> .env --字面量读取--> 启动参数
  +-- Homebrew --> 缺少时安装 Colima / Docker CLI / Compose CLI / Buildx
  |
  +-- 独立 Colima 实例（默认 quantitative-system）
        |
        +-- Docker Engine <-- 项目限定的 Docker context <-- Compose
              |
              +-- Dockerfile --> Python + scikit-learn 应用镜像
              |                    |
              |                    +-- 数据库迁移 --> Web / API / 业务模块
              |                                          |
              +-- quant-data 持久卷 <-- SQLite / 行情归档 / 模拟存档
              +-- 容器健康检查 --> API / SQLite 可用后报告启动成功

宿主机浏览器 --> 127.0.0.1:8000 --> Colima 端口转发 --> Web
宿主机同花顺 <-- 仅原生 Python 启动时可用的 macOS 只读桥
```

一键启动不安装 Docker Desktop，不修改全局 Docker context，不新增中间件，不启动实盘交易。复用现有 Compose 服务、数据库迁移和健康检查。镜像与 pip 备用源只读取用户显式配置，不改动全局镜像配置；Colima 和 Homebrew 的下载失败保留错误退出。停止项目保留卷和虚拟机；删除虚拟机之前需备份卷数据。

## 项目文件

```text
quantitative-system/
├── AGENTS.md                        # 开发协作规范
├── README.md                        # 项目定位、快速启动、当前能力与使用边界
├── pyproject.toml                   # Python 项目元信息、依赖与应用入口
├── start.sh                         # .env 首次复制、工具安装、Colima 启动、镜像回退、Compose 健康启动及状态/日志/停止
├── Dockerfile                       # 容器镜像构建、运行用户与健康检查
├── docker-compose.yml               # 容器服务、端口、环境变量与数据卷配置
├── .dockerignore                    # 容器构建时排除的文件
├── .gitignore                       # Git 忽略的数据、缓存和本地配置
├── .env.example                     # 一键启动配置：监听、Colima 资源、安装开关、等待时间及可信备用源
├── config/                          # 配置示例
│   ├── research.example.json        # 组合策略、模拟执行与研究验收参数
│   ├── operators.example.json       # 期货执行操作员与角色示例（令牌只存 SHA-256；真实文件 operators.json 已忽略）
│   ├── runtime.example.env          # 行情请求、限速、重试与扫描参数
│   └── stock_pool.example.txt       # 股票池代码示例
├── docs/                            # 项目结构说明
│   ├── artecture.md                 # 本文档：目录结构及文件职责
│   └── quantitative-software-functions.md # 成熟量化软件目标功能、现状差距和分阶段验收
├── scripts/                         # 启动与验收脚本
│   ├── check_startup.cjs            # 隔离验证配置复制、依赖安装、镜像回退、实例保护及启动失败，不操作真实容器
│   ├── check_research_flow.py        # 临时数据库与本机 HTTP 验证研究闭环、损坏、失败、重启及观察控制，无测试类
│   ├── check_workbench_ui.cjs        # 桌面/手机真实页面验证数据登记、参数版本、后台实验、比较及未保存输入
│   ├── ctp_setup.sh                 # 建立期货 sidecar 的独立 Python 3.12 环境 .venv-ctp 并安装 tqsdk（先装二进制 numpy/pandas/scipy）
│   ├── ctp_gateway.py               # 期货执行 sidecar：在 .venv-ctp 用 tqsdk 连快期模拟/本地模拟/真实 CTP，只监听 127.0.0.1 提供 /health /snapshot /order /cancel
│   ├── quant                       # 优先使用项目虚拟环境，分派命令行与 Web 服务
│   ├── quant.cmd                    # 同一入口的 Windows 批处理版本，供 PowerShell 与 cmd 使用
│   ├── docker-entrypoint.sh         # 容器启动前初始化数据库，再启动 Web 服务
│   ├── benchmark_market_scan.py    # 固定合成I/O场景比较4/8并发与重复扫描缓存，不代表实际市场耗时
│   ├── check_research_ui.cjs        # 组合实验报告、导出、重载、桌面手机布局和净值像素验收
│   ├── check_forward_ui.cjs         # 前向模拟生命周期、版本冲突、恢复、证据展示和净值像素验收
│   ├── check_client_browser.cjs     # 隔离浏览器验证总览只读快照、过期与断网、自选持仓联动及桌面手机布局；净值断言前切换到“净值与风险”视图
│   ├── check_client_risk_ui.cjs     # 自动结构分析、公开行情授权、历史风险轮询、雷达像素及桌面手机回归；进入总览后先切换到“净值与风险”视图
│   ├── check_simple_workbench.cjs  # 五页导航、逐帧Top10、九算法切换与旧响应隔离、故障及桌面手机验收
│   ├── check_trade_ui.cjs           # 隔离浏览器验证买卖草稿、复制、打开客户端、失效与断线及三种视口
│   ├── check_automation_ui.cjs      # DOM替身验证实盘草案、迟到响应、版本冲突、过期与异常，不访问真实账户
│   └── check_client_ui.cjs          # 自选与持仓独立状态、过期阻断、分析带入及自动读取互斥测试
├── src/                             # 应用源码
│   ├── __init__.py                  # 源码包标识
│   ├── cli.py                      # 分析、扫描、回测、研究、数据体检和带预期版本的前向控制入口
│   ├── web.py                      # HTTP 服务、接口路由、静态资源、扫描进度推送与期货执行接口（/api/execution/*）
│   ├── execution/                  # 券商无关的期货执行层（模拟执行器 + CTP 适配器）
│   │   ├── __init__.py              # 执行层包标识
│   │   ├── models.py                # 委托请求/委托/成交/持仓/账户数据模型，期货口径（LONG/SHORT、OPEN/CLOSE、手数）
│   │   ├── gateway.py               # ExecutionGateway 抽象接口与 SimulationGateway 本地撮合（限价穿越、市价按标记价、T+0、保证金与实现盈亏、挂单重撮合、按档案重放恢复）
│   │   ├── contracts.py             # 常见期货品种的合约乘数与近似保证金率，按品种前缀匹配（兼容 tqsdk 交易所前缀），供模拟估算
│   │   ├── ctp_gateway.py           # CtpGateway：经本机 HTTP 调用 tqsdk sidecar，映射委托状态/持仓/账户/成交；不可达时报错不回落
│   │   ├── risk.py                  # 下单前风控：限额校验、暂停新增、保证金/持仓/频率/白名单/当日亏损逐项检查并返回可解释结果
│   │   ├── scheduler.py             # 交易时段调度：盘前对账核实、收盘后日报归档与账户记录、日终备份、日盘每 60 秒规则求值；节假日跳过
│   │   ├── rules.py                 # 内置策略规则：均线交叉 / 区间突破的校验与求值，只输出目标仓位与原因
│   │   ├── operators.py             # 操作员账户与角色：令牌识别、按动作要求角色、单令牌兼容模式
│   │   └── service.py               # ExecutionService：持有当前网关、标记价、风控门禁、意图先落库再发送、档案/事件/追溯/日报、重启恢复与对账核实（未核实则自动暂停）、显式 connect_live / use_simulation
│   ├── desktop/                    # 仅在本机开放的同花顺只读连接
│   │   ├── __init__.py              # 本机连接包标识
│   │   ├── macos.py                 # 固定客户端启动、版本和权限检查、隔离进程内的只读辅助功能采集；trade-form / fill-order 动作转交 trade_form.py
│   │   ├── trade_form.py            # 交易页控件探测与自动填单：只写代码/价格/数量并回读核对，默认不按买入/卖出，永远不按确认，不碰密码框
│   │   ├── tonghuashun.py           # 同源校验、双通道快照、公开行情授权与缓存、后台风险与卖出建议、草稿核对、交易页探测与填单（fill_order 能力）及旧任务隔离
│   │   ├── trading.py              # 买卖参数、资金余量及可卖数量检查，只生成未提交草稿
│   │   └── automation.py           # 实盘规则草案校验、版本化原子保存及接入缺口，不包含订单执行器
│   ├── data/                       # 行情获取、数据对象与质量校验
│   │   ├── __init__.py              # 数据包标识
│   │   ├── models.py                # 证券信息、日线和资金流数据对象
│   │   ├── errors.py                # 区分数据源不可用、数据刷新失败与质量异常
│   │   ├── source.py                # 分析日线、未复权日线、资金流与证券列表读取入口；日线经 bar_cache 先读本地再联网
│   │   ├── bar_cache.py             # SQLite 日线缓存：按“交易日 08:00 后期望有前一交易日”判断新鲜度，前复权整序列替换写入，源故障时退回过期缓存并标明
│   │   ├── daily_refresh.py         # 每日日线刷新线程（默认 07:50，DAILY_BARS_REFRESH_TIME 可改）：到点幂等、失败重试、状态供健康面板
│   │   ├── public_sources.py        # 公开行情限速/归档、四类榜单补足与校验、前复权备用源及同日同时段留档校验回退
│   │   ├── fund_flow.py             # 可选资金流超时、带期限缓存与连续故障退避
│   │   ├── industry.py              # 全市场行业板块分页、来源与日期、冲突检测、后台刷新及公开元数据缓存
│   │   ├── quality.py               # 日期顺序、OHLC、成交量及有限数值校验
│   │   └── market_rules.py          # 按证券代码、名称和日期推导涨跌停幅度与价格
│   ├── analysis/                   # 单股指标、信号与模型分析
│   │   ├── __init__.py              # 分析包标识
│   │   ├── indicators.py            # 均线、收益、成交量、MACD 与价格位置指标
│   │   ├── patterns.py              # 根据指标识别量价、趋势及 K 线形态
│   │   ├── ml_model.py              # 共用特征与扣费标签、九种算法分发、scikit-learn树模型/贝叶斯与样本保护
│   │   ├── evaluation.py            # 时间顺序验证、阈值选择、样本外指标与研究门禁
│   │   ├── divergence.py            # 价格、MACD、量能和资金流的背驰分析
│   │   ├── fund_flow.py             # 资金流信号、评分调整与解释
│   │   ├── regime.py                # 沪深300 收盘日线推导市场环境（趋势/波动/仓位上限/评分调整），15 分钟缓存，失败不伪造
│   │   ├── advisor.py               # 汇总指标和模型，逐项记录加减分（评分归因）、市场环境调整与模型门禁，生成评分、证据与风险提示
│   │   ├── insight.py               # 在不改评分的前提下补充置信度（样本/判别力/一致性 + Wilson 区间）、ATR 关键价位、止损、仓位计划与相对大盘强弱
│   │   ├── sell_advisor.py          # 逐股决策、成本提醒价、仓位、闭市信号、缺失原因与可卖数量的持仓建议
│   │   ├── scanner.py               # 股票池扫描、入场候选筛选与循环扫描
│   │   ├── market_scanner.py        # 四类候选池、过滤后配额、即时切换、有界线程、Top10、风险摘要及完整详情、故障待重试计数、结论分布与环境快照；Web 进程下按日归档并优先展示当日结果
│   │   ├── scan_archive.py          # 榜单结果按股票池/日期落盘（data/app/market_scans），每个交易日 08:00 定时计算涨幅/跌幅池，当日已计算则跳过
│   │   ├── market_view.py           # 市场判断：板块资金流向/强弱聚合、明日倾向评分、推荐买入 × 板块倾向、持仓卖出建议 × 板块倾向，按日归档
│   │   └── service.py               # 串联行情读取、资金流日期对齐、买入分析、环境注入与洞察补充，以及持仓风险分析
│   ├── backtest/                   # 单股策略回测
│   │   ├── __init__.py              # 回测包标识
│   │   ├── engine.py                # 历史信号、模拟成交、费用、交易记录与净值指标
│   │   └── formatter.py             # 单股回测结果的文本与 JSON 输出
│   ├── research/                   # 多证券组合研究与模拟执行
│   │   ├── __init__.py              # 组合研究包标识
│   │   ├── workbench.py             # 快照与版本登记、持久任务编排、报告比较及实验到前向的来源关联
│   │   ├── archive.py               # 实验读取、完整性校验与按文件签名失效的有界摘要缓存
│   │   ├── observers.py             # 持久后台观察配置恢复、运行互斥、停止及错误记录
│   │   ├── config.py                # 策略、模拟执行与验收配置的定义和校验
│   │   ├── dataset.py               # 历史行情及证券池快照、可选声明日历、可见时点、数据指纹与合成样本
│   │   ├── capture.py               # 新浪未复权采集、历史成员与日历导入、采集窗口变化及冻结历史校验
│   │   ├── audit.py                 # 日历差异、缺日及跳价体检；独立重建资金持仓、费用、净值与逐股盈亏
│   │   ├── strategy.py              # 动量和趋势筛选、逆波动率权重与目标仓位
│   │   ├── execution.py             # 模拟成交、T+1、涨跌停、整手、费用、滑点与容量限制
│   │   ├── engine.py                # 连续组合账本、敞口检查、熔断、模拟订单与净值
│   │   ├── experiment.py            # 滚动选参、独立最终留出期、成本压力、重复实验提示、调研依据与留档
│   │   ├── monitoring.py            # 同期基准与超额、实际仓位、执行质量、样本门槛及只读前向证据检查
│   │   ├── paper.py                 # 前向模拟、预登记信号与风控优先级、版本冲突、暂停恢复及后台观察
│   │   ├── session_store.py         # 原子持久化、跨进程读写锁、连续版本链、提交索引校验及旧格式迁移
│   │   └── operations.py            # 独立运行心跳、期限检查、运行告警及近期版本元数据
│   ├── portfolio/                  # 手工组合账本、估值与风险统计
│   │   ├── __init__.py              # 组合包标识
│   │   ├── service.py               # 组合创建、交易录入、幂等校验、现金与持仓重放
│   │   ├── performance.py           # 根据流水和历史行情重建净值，并计算行情指纹
│   │   ├── holdings_risk.py         # 当前持仓结构风险、按总资产权重逐日重放的历史情景及闭市日期与缺失样本校验
│   │   └── risk.py                  # 波动率、Sharpe、Beta、VaR、胜率与风险等级
│   ├── storage/                    # SQLite 存储
│   │   ├── __init__.py              # 存储包标识
│   │   ├── connection.py            # 数据库路径解析、连接与 WAL 等连接配置
│   │   ├── migrations.py            # 数据表定义、版本迁移与幂等初始化
│   │   ├── models.py                # 证券、日线、组合、交易、持仓与净值记录对象
│   │   ├── market_repository.py      # 证券主数据和标准化日线的校验、读取与保存
│   │   ├── portfolio_repository.py   # 组合、交易流水、持仓和净值的数据库读写
│   │   ├── research_repository.py    # 研究数据目录、不可覆盖策略版本、任务状态及后台观察配置
│   │   ├── execution_repository.py   # 期货执行档案：委托 upsert/改键、成交去重写入、事件与确认、风控设置的乐观版本保存、策略登记/版本/占用推导
│   │   └── backup.py                 # SQLite 在线备份、完整性检查、哈希清单、只读恢复演练与按数量保留
│   ├── api/                        # Web 请求校验与业务响应组装
│   │   ├── __init__.py              # 接口包标识
│   │   ├── portfolio.py             # 组合、交易、行情刷新、仪表盘与风险响应
│   │   ├── research.py              # 单股模型验证与回测请求处理
│   │   ├── experiments.py           # 组合实验请求、历史报告读取与归档完整性校验
│   │   ├── paper.py                 # 本机前向创建、追加行情、运行控制与预期版本校验、完整只读视图
│   │   ├── workbench.py             # 研究同源及令牌校验、数据/版本/任务/比较/后台观察接口
│   │   ├── ops.py                   # 运行健康汇总（含调度、告警、备份、容量）、数据健康面板与实盘就绪清单
│   │   ├── recommendations.py       # 买入推荐：合并榜单归档与本轮扫描中的“买入观察”结论，供买卖表单一键带入（只读，不重算）
│   │   └── guide.py                 # 用户向导：系统能力清单（可用/待处理/暂不可用 + 去向）、今日盘前/盘中/盘后流程完成情况、下一步建议
│   ├── output/                     # 分析结果格式化
│   │   ├── __init__.py              # 输出包标识
│   │   └── formatter.py             # 买入观察和卖出风险结果的文本与 JSON 输出
│   └── web_static/                 # 原生 Web 前端
│       ├── index.html              # 六个主分区及五个研究子页；侧栏每组最多 4 个子项：开始使用为顶层项；总览=账户与持仓/净值与风险/市场环境/市场判断；行情中心=股票榜单/查看个股/单股验证/单股回测；研究工作台=数据与版本/组合实验/前向模拟；买入卖出=股票买卖/期货交易/期货策略与信号/期货档案与设置；系统设置=客户端连接/运行与风险；买入卖出页内含期货交易子视图；侧栏分组带子项；手工账本隐藏且不可交互
│       ├── styles.css              # 设计令牌（A 股红涨绿跌、墨蓝侧栏）、页面样式、布局与响应式适配，末尾为 2026-10 刷新层
│       ├── app.js                  # 主导航与研究子页、单股验证回测、榜单详情、持仓建议及图表（K 线红涨绿跌）
│       ├── insight.js              # 市场环境面板与迷你走势、榜单结论分布、评分归因条、置信度、交易计划与相对强弱渲染
│       ├── sidebar.js              # 左侧导航：分组折叠、子项直达、按视图决定分组高亮（开始使用顶层、运行与风险归系统设置）、期货三个子视图各对应两个页内小标签、顶栏面包屑、收窄模式、市场脉搏迷你走势与扫描进度；页内不再有搜索框与切换标签
│       ├── experiments.js          # 独立组合实验、报告与共享图表、来源版本及前向入口
│       ├── client.js               # 设置页连接与权限、可见页自动同步、风险/建议轮询及过期阻断
│       ├── trade.js                # 买卖表单、推荐买入一键带入（代码 / 参考价 / 按建议仓位折算数量）、草稿核对与失效、逐字段复制、交易页探测与“填入同花顺、人工确认”，不提交交易
│       ├── futures.js              # 期货交易子视图（侧栏三项 × 页内两个小标签：交易/风控与通道、策略/信号与计划、档案与报告/账户与规格；每个子视图带关键指标条与快捷操作行，策略名可展开版本/归属持仓/最近委托）：通道切换与实盘发布确认、风控面板、策略登记/版本/状态/规则与自动执行、信号与计划、下单撤单与逐项风控结果、委托追溯、档案、日报、账户记录、合约规格、操作员令牌
│       ├── ops.js                  # 总览「运行与风险」视图（就绪与健康 / 数据健康 / 事件中心 / 备份与日历 / 告警推送五个分区标签）：实盘就绪清单、运行与数据健康卡片、事件中心（含操作者、确认、CSV）、备份与演练、交易日历、告警设置
│       ├── judgment.js             # 总览「市场判断」视图：关键指标条、板块资金表、明日倾向标签、推荐买入卡片与持仓卖出建议表（双栏），一键带入买卖表单
│       ├── guide.js                # 总览「开始使用」独立视图（能力卡片直达、今日流程打勾、下一步建议、一键同步/更新榜单）与顶栏「这页能做什么」帮助抽屉（每页/分区的能做什么、怎么做、边界）
│       ├── automation.js           # 实盘配置表单、接入检查与未保存输入保护，启动按钮不可用
│       ├── paper.js                # 前向模拟创建、推进、暂停恢复、证据报告及来源实验
│       └── workbench.js            # 数据导入采集、数字参数配置、版本保存、异步任务、实验比较及后台观察控制
└── tests/                          # 自动化测试
    ├── test_advisor.py              # 指标、模型、形态、资金流、背驰及分析结果测试
    ├── test_api.py                  # 组合与单股研究接口、输入校验和数据安全测试
    ├── test_backtest.py             # 单股成交时点、费用、涨跌停、T+1 与收益统计测试
    ├── test_cli.py                  # 命令行参数、调用分派与输出测试
    ├── test_data_quality.py         # 行情质量、来源口径、未收盘日线与原始归档测试
    ├── test_decisions.py            # Given/When/Then 的榜单结论保留、亏损优先、本地/历史持仓建议与资金隐私
    ├── test_desktop_bridge.py       # Given/When/Then 的双通道快照、分组完整性、权限、失败保留及 HTTP 安全
    ├── test_trade_ticket.py         # Given/When/Then 的草稿校验、资金与可卖限制、断线及每次重新读取
    ├── test_live_automation.py      # Given/When/Then 的实盘草案校验、存档损坏、版本冲突及启动始终阻断
    ├── test_holdings_risk.py        # Given/When/Then 的结构与历史风险、总资产权重、缺日闭市、授权撤销、缓存及异步竞争
    ├── test_industry.py             # 行业JSON解析、分页、公开缓存重载、分类冲突与未知值
    ├── test_market_workbench.py     # 逐股持仓建议、提醒价、慢股隔离、完成事件/长轮询回放、Top10及缓存失效
    ├── test_market_rank.py          # 四类池过滤后补位、全池不足与成功计数、跨页校验、任务切换及旧结果隔离
    ├── test_scan_performance.py     # 资金流退避/缓存过期、行情源故障、留档身份/哈希/时段校验及持仓授权隔离
    ├── test_market_rules.py         # 板块、风险警示状态和日期相关涨跌停规则测试
    ├── test_model_evaluation.py     # 模型标签、交易成本、新算法复现/缺类/训练边界与时间顺序研究门禁
    ├── test_portfolio.py            # 组合交易、现金持仓重放、净值与幂等行为测试
    ├── test_research.py             # 历史快照、组合执行、风控、未来数据隔离与实验复现测试
    ├── test_forward.py              # Given/When/Then 场景：最终留出期、真实数据边界、冻结账本、并发、定时观察与 HTTP 权限
    ├── test_operational.py          # Given/When/Then 场景：数据体检、独立对账、存档中断损坏、恢复、旧格式迁移及心跳状态
    ├── test_monitoring.py           # Given/When/Then 场景：基准对齐、样本边界、执行体检、风控优先、读写冲突及采集窗口
    ├── test_risk.py                 # 组合风险指标、样本不足与风险等级测试
    ├── test_settings_page.py        # 系统设置页导航、官方客户端下载链接与只读桥边界测试
    ├── test_storage.py              # 数据库迁移、记录校验与存储读写测试
    └── test_web.py                  # 请求编码、算法目录一致性、单股算法分发/真实训练与依赖错误测试
```

## 运行时数据

以下文件由运行过程生成，不作为源码提交。实验编号、来源和日期目录按实际运行变化。

```text
data/
├── research/
│   ├── datasets/<sha256>.json       # 内容寻址的完整研究快照；读取时重验指纹，不覆盖损坏快照
│   ├── .worker.lock                # 单个持久研究队列执行者锁
│   └── .observers.lock             # 后台观察配置的协调进程锁；每会话仍由 .watch.lock 保护
├── backups/                     # SQLite 在线备份副本及 .json 清单（哈希、完整性、演练结果），默认保留 30 份
├── app/
│   ├── quantitative_system.db      # 行情与账本、research_* 元数据，以及期货执行档案 execution_orders/fills/events/settings/strategies
│   ├── live_automation.json         # 用户保存的实盘规则草案及版本；不含凭据、运行状态或交易授权
│   ├── execution_reports/<date>.md  # 调度器收盘后归档的期货执行日报（含 .json 原始统计）
│   ├── market_view/<date>.json      # 市场判断的板块资金流向、明日倾向与推荐买入归档（持仓部分每次按快照重算）
│   └── .live-plan.lock              # 实盘规则草案写入互斥锁
├── raw/
│   └── http/                       # 按来源和日期保存的原始公开行情响应
├── cache/
│   └── industries.json             # 全市场公开行业分类与来源、读取时间，不包含账户或持仓清单
├── snapshots/
│   └── <name>.json                 # 采集或导入的未复权研究快照，含来源、成员与已知日期
├── paper/
│   └── <session_id>/               # 独立的前向模拟，不使用同花顺账号资金
│       ├── state.json              # 最新完整存档的索引副本，含冻结数据、账本、信号与体检；损坏时禁止推进
│       ├── revisions/
│       │   └── <revision>.json     # 连续编号的完整状态存档、操作名、前序哈希与内容哈希；不自动回退
│       ├── head.json               # 最新提交编号与哈希，检测最新存档丢失
│       ├── runtime.json            # 独立进程心跳、工作状态与到期时间，不计入资金账本
│       ├── .lock                   # 跨进程更新互斥锁
│       └── .watch.lock             # 单个观察进程的运行期互斥锁
└── experiments/
    └── <run_id>/                   # 单次组合研究实验
        ├── dataset.json            # 实验使用的行情及历史证券池快照
        ├── config.json             # 实验冻结的策略、执行和验收配置
        ├── report.json             # 指标、候选参数、订单、净值和风险事件
        ├── report.md               # 便于阅读的实验摘要与限制说明
        └── manifest.json           # 归档文件的内容哈希清单
```

`.venv-ctp/` 是期货 sidecar 的独立 Python 3.12 环境，由 `scripts/ctp_setup.sh` 创建并被 `.gitignore` 忽略；主服务进程不加载它。真实通道的凭据（天勤账户、券商 CTP 账户）只以环境变量传给 sidecar 进程，不写入仓库或 `data/`。

# 火富牛私募数据库

管理人以中基协登记编号为统一 ID，产品以中基协备案编号为统一 ID。产品通过管理人登记编号关联管理人。名称和简称用于展示及搜索，份额类别在产品下单独区分。首批跟踪衍复、平方和、孝庸、顽岩。

- `private_fund.sqlite3`：本地数据库。通过 `manager_overview` 查看管理人及最近一期管理规模和运作产品数。
- `managers`：本地跟踪名称、跟踪状态和研究笔记。再次导入火富牛资料时保留这些字段。
- `products`：产品主档，`filing_no` 是备案编号主键，`registration_no` 关联管理人。建立档案时同时收集成立日期、一级策略和二级策略，优先用同一备案编号的火富牛产品资料。来源未提供的字段留空，已有值不被空值覆盖。
- `watched_products_by_manager`：本地关注产品清单，按备案编号保存，归属管理人取自产品主档。与火富牛存续产品清单独立维护。
- `product_nav_history`：历史净值，以备案编号、来源（平台或团队）和净值日期为主键。单位净值、累计净值及接口提供的复权净值按原始小数文本保存，计算时按需转为数值。
- `watched_product_nav_coverage`：按关注产品和净值来源查看查询范围、返回状态、首末净值日期及各字段观测数。`product_nav_queries` 保留每次查询结果；同源同日的新旧数值冲突保存在 `product_nav_conflicts`，已有净值保留。
- `active_products_by_manager`：各家最新一批存续产品清单。`filing_no` 是已入产品主档的备案编号，`reported_filing_no` 是火富牛返回的编号，`review_reason` 标记缺编号或未确认受托管理关系的记录。净值字段仅为产品列表回包附带的最新值。
- `manager_product_batches` 和 `manager_product_list_rows`：按拉取批次记录接口原始总数、去重后的产品行和来源字段。用 `import_products.py` 导入 `company_fund_list` 的完整运作中分页响应。
- `manager_snapshots`：按采集时间保存火富牛基本资料、规模历史及策略指数名单。
- `manager_scale_history`：按来源快照和报告月份保存规模档及运作产品数。月度数据的报告期和接口采集时间分别记录。
- `manager_due_diligence_overview`：按管理人查看股东、核心人员、协会诚信信息、机构提示、高管、法定代表人相关履历和火富牛平台代表产品的最近查询结果及条数。平台代表产品是来源记录，不代表本地选定的跟踪产品。
- `manager_due_diligence_checks` 和 `manager_due_diligence_records`：分别保存火富牛 MCP 的查询回包和逐条明细。`not_found` 表示接口未返回记录。
- `schema.sql` 和 `import_managers.py`：建库 SQL 和本地批次导入脚本。脚本不负责联网。输入为管理人列表，各项包含 `alias`、`registration_no`、`errors`、`responses`，后者保留 `company_info`、`company_scale` 和 `get_company_strategy_index` 的响应。
- `import_due_diligence.py`：导入同样结构的尽调 MCP 查询批次，采集时间作为参数传入，重复导入相同批次不增加记录。

- `import_nav_history.py`：导入每只产品从火富牛 MCP 拉回的区间净值结果，按产品、来源和日期去重。

已入库管理人资料、规模历史、策略指数名单、尽调资料、存续产品清单和首批关注产品的历史净值。

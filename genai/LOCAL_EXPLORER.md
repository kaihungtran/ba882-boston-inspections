# GenAI · Boston Restaurant Inspection Explorer

> 本文件是队友的本地 SQLite 版交接说明（原 `genai/README.md`）。BigQuery 接入没有改 `repository.py`，而是另写了 `warehouse.py`、`tagging_job.py` 和 `summary_job.py`，见 [README.md](README.md)。`LLM_PROVIDER` 现在也支持 `vertex`。

在本机搜索餐厅、查看检查历史、检验主题标签对预测有没有帮助，以及逐句审核餐厅摘要。网页和命令行共用同一套数据与处理逻辑。以下命令在 **`genai/` 目录**执行。

**已有环境和索引**时，直接运行 `.venv/bin/python src/app.py`，打开 [餐厅检索页](http://127.0.0.1:8765)。队友在新机器上按下面两种方式任选一种开始。

## 第一次运行

**只想试网页**，有 Python 3.11 或更新版本即可。压缩包自带一份虚构的检查 CSV。用独立示例库启动，看完按 Ctrl+C 停止服务。

```bash
python3.12 src/app.py --source examples/sample_inspections.csv --db outputs/demo.sqlite --index
```

打开 [本地网页](http://127.0.0.1:8765)，搜索 `Demo Cafe`，把 **Prediction cutoff** 设为 `2026-02-10`。应看到两次较早的检查，展开 12 月 15 日可读到 hot holding 原文。把日期改成 `2026-02-11`，会多出 2 月 10 日那次检查。日期框里的当天始终排除。下文以 Python 3.12 为例，3.11 环境可换用 `python3.11`。

**用项目真实数据和 ML**，新机器先建自己的环境。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

把团队的 `food_establishment_inspection.csv` 放在 `genai/` 同级的 `data/` 里。首次运行下面的命令建立本机索引。数据在别处时，追加 `--source "/实际路径/food_establishment_inspection.csv"`，以后启动时也带上该参数，网页重建索引会使用这个路径。

```bash
.venv/bin/python src/app.py --index
```

后续运行 `.venv/bin/python src/app.py` 即可，搜索 `110 Grill` 或执照 `381384`。项目数据存入 `outputs/project.sqlite`，示例使用 `outputs/demo.sqlite`。收到新版 CSV 后用原来的路径和数据库重建索引，已有标签和审核记录会保留。

## 从数据到结果

1. **违规描述 → 标签。** 在 `genai/` 执行 `cp -n .env.example .env`。在自己的 `.env` 里设置 `LLM_PROVIDER=gemini`、账号可用的 `LLM_MODEL`、`GEMINI_API_KEY` 和 `ALLOW_LIVE_LLM_CALLS=1`，重启服务。在 **Pipeline** 里点 **Tag 10 descriptions** 可以小批试跑，点 **Tag all remaining (N)** 会处理当前索引里剩余的 N 种描述。在 **Current activity** 看进度。每种描述成功后立即保存，同一模型和提示词版本下复用到所有匹配记录。遇到持续限流或服务中断，等恢复后再点同一按钮即可续跑。六类为温度控制、虫害、人员卫生、清洁、设施、其他。
2. **历史标签 → ML 对比。** 标签匹配回每条违规。同一次检查出现同一主题多次，只算一次。每类提供过去 90／365 天的检查次数、最近一次检查是否出现、距上次出现的天数，共 24 项。只用预测日之前的记录，标签缺失时保留未知值。在 **ML comparison** 输入训练和验证的截止日期，两组使用相同样本、时间划分和逻辑回归，查看加入主题前后的指标。
3. **检查原文 → 摘要。** 在 **Restaurant explorer → Evidence & summary** 生成草稿。这一步可独立于标签和 ML 运行，默认读取该餐厅截止日前最近五次检查。点击 **View source evidence** 查看该句实际引用的字段，再对照生成时保存的原始记录，包括整场检查结果、违规描述、检查员 comments 和逐条违规状态。如果模型只引用日期，这条引用只支持检查时间。核验“检查失败”应查看整场检查的结果码，单条违规的 `Fail` 只说明该项的状态。
4. **逐句审核 → 保存与更新。** 填写审核人，逐条 approve 或 reject。全部通过后整篇获批，有一句驳回则整篇驳回。驳回后可重新生成，改写的草稿需重新审核，原样返回的句子组合保留原审核。源证据变化后，网页会提示重新生成并审核。CSV 行号也属于来源定位，重排原文件可能触发这个提示。数据库保留各版证据和审核记录。当前由使用者在本机重建索引并触发重新生成。

**命令行与网页使用相同的项目数据库**。在网页做过的处理，通常无需用命令行再跑一次。下面的执照和日期是实际调用示例。

```bash
.venv/bin/python src/pipeline.py index
.venv/bin/python src/pipeline.py tag --limit 10
.venv/bin/python src/pipeline.py features --license-number 381384 --as-of 2026-07-10
.venv/bin/python src/pipeline.py compare --train-end 2023-01-01 --validation-end 2025-01-01
.venv/bin/python src/pipeline.py summary --license-number 381384 --as-of 2026-07-10
.venv/bin/python -m unittest discover -s tests
```

命令行全量打标签用 `.venv/bin/python src/pipeline.py tag --all`，与网页按钮使用同一个缓存。自定义路径放在子命令**前**，例如 `.venv/bin/python src/pipeline.py --db outputs/demo.sqlite features --license-number DEMO-100 --as-of 2026-02-10`。

## 文件怎么分工

日常只运行 `app.py` 或 `pipeline.py`。其余文件由它们调用，按需要修改。

| 文件 | 作用与使用场景 |
|---|---|
| `src/app.py` | 启动网页、HTTP API、索引及打标签的后台任务。 |
| `src/pipeline.py` | 组织标签、特征、对比、摘要和审核流程。批处理从这里调用。 |
| `src/repository.py` | 读取 CSV，建立 SQLite 索引，保存标签、摘要、引用、审核和实验结果。接 mart 从这里改取数。 |
| `src/contracts.py` | 定义六类标签、检查与违规关联键、去重和日期筛选规则，供各模块共用。 |
| `src/llm_client.py` | 按服务端配置调用 Gemini、解析 JSON、处理重试，供两个生成脚本共用。 |
| `src/tag_violations.py` | 队友原有的标签组件。维护分类提示词、标签版本和返回值校验。 |
| `src/build_theme_features.py` | 把历史标签按餐厅、预测日聚合；ML 同学从 `MODEL_FEATURE_COLUMNS` 取 24 列。 |
| `src/compare_ml.py` | 拟合基础模型和加入主题的模型，用验证集和测试集比较效果。 |
| `src/prepare_summary_history.py` | 选检查、保留逐条原文和来源，计算证据版本。准备好的证据包直接传给摘要脚本。 |
| `src/generate_summaries.py` | 队友原有的摘要组件。生成可审核的英文事实陈述，核对每条引用与原文。 |
| `web/index.html` · `styles.css` · `app.js` | 分别负责页面结构、样式、搜索与审核交互。启动 Python 服务即可访问。 |
| `examples/sample_inspections.csv` | 两家虚构餐厅的四次检查。用于无密钥、无完整数据时的首次验收。 |
| `tests/test_repository.py` · `test_pipeline.py` | 检验导入和保存，以及跨模块的标签、历史、摘要和审核流程。 |
| `tests/test_generation.py` · `test_llm_client.py` | 检验模型输出、引用、缓存和 HTTP 错误处理，测试使用固定响应。 |
| `tests/test_theme_features.py` · `test_summary_history.py` · `test_compare_ml.py` | 分别检验历史特征、证据筛选、按时间切分的模型对比。 |
| `requirements.txt` · `.env.example` · `.gitignore` · `README.md` | 分别用于安装 ML 依赖、配置模型、排除本机产物、团队交接。 |

## 从本机交接到团队的每日流程

截至 2026-11-16，GitHub 的 `raw_api_ingest` 配置为纽约时间每天 07:30 把检查、新旧两套 311、许可证经 GCS 载入 BigQuery。PR #44 里有两张事实表和两张维表。`fct_311_nearby` 和两张 ML 特征表仍待实现。接入前请部署负责人给出共享 dataset 名和最近一次成功的入库批次。[入库 DAG](https://github.com/kaihungtran/ba882-boston-inspections/blob/215477da9ca8eac4aa8f35c3b6018b660e0b3fec/airflow/dags/raw_api_ingest.py) · [mart PR #44](https://github.com/kaihungtran/ba882-boston-inspections/pull/44) · [附近 311 的交付约定](https://github.com/kaihungtran/ba882-boston-inspections/issues/13)

| 交接给谁 | 输入和产出 | 第一次怎样验收 |
|---|---|---|
| mart → GenAI | `dim_establishment` 给餐厅名与执照号，`fct_inspections` 给每次检查的日期和整场结果，`fct_violations` 给描述、comments、违规状态和出处。用仓库的 `inspection_id` 和 `violation_id` 定位原文。 | 选同一执照、同一截止日，对照日期、检查结果、逐条原文，再验一个零违规检查。双方确认明细完整的判定办法，避免把缺行算成零。 |
| GenAI → ML、应用 | 把标签按“标准化描述 + 模型和提示词版本”写入 BigQuery，接回每条违规。每类只统计预测日之前的检查。另存每家餐厅的摘要、逐句原文引用和审核状态。 | 抽约 200 条不同描述独立人工标注，报告分类准确率和各类误判。另抽餐厅逐句核对，应用展示已审核且证据仍有效的摘要。 |
| mart → ML | `ml_features` 每次常规检查一行，含历史特征和实际目标。`ml_scoring_features` 每家在营餐厅每个评分日一行，用相同定义算特征。附近 311 从 `int_311_geo` 取 `is_food_safety = true` 的记录，按开单日统计此前 90 天、250 米内的投诉。正式训练还要核对历史 311 覆盖、当时位置与街区 ACS 的可用年份。 | 用同一餐厅在同一历史日构造训练和评分两行，核对两边的输入相同。无坐标或覆盖不足的 311 记为未知，有完整覆盖且无匹配才记为 0。[特征约定](https://github.com/kaihungtran/ba882-boston-inspections/blob/bed7e20947f7be51f8a4e7b9efec3d05c56edd9d/ml/dbt_feature_spec.md) · [特征 mart #22](https://github.com/kaihungtran/ba882-boston-inspections/issues/22) |

**Airflow / GCP 的接法**

1. 当天四个 BigQuery 入库任务都成功后，触发团队共享 dataset 的 dbt 构建与测试。后续任务沿用本次入库日期，重跑同一天也指向同一批数据。部署时提供包含 dbt、相应 Python 依赖和项目源码的运行环境，Gemini 密钥通过云端 secret 注入。
2. GenAI 同学在本目录 `src/repository.py` 的取数和保存接口接入 BigQuery，复用原有标签、特征和摘要函数。基础 mart 就绪后分两路。一路给尚无当前版本标签的描述分类，再构建含历史标签的特征表。另一路只为最近五次检查的证据发生变化的餐厅生成摘要草稿，保存引用、等待审核。云端适配要按内容和生成版本跨日复用摘要，目前本地缓存键包含所选截止日。
3. ML 同学把训练和预测做成两个入口。Airflow 可按周触发训练，用 MLflow 记录数据范围、模型版本和指标，将预处理与模型一起存到 GCS。每天更新特征后，用已通过评估的模型给在营餐厅打分，按执照、评分日和模型版本写回 BigQuery。现有特征说明原拟每周评分，如采用每日刷新，与应用约定统一的结果表名（建议沿用 #24 的 `marts.risk_scores`）。[训练 #23](https://github.com/kaihungtran/ba882-boston-inspections/issues/23) · [评分 #24](https://github.com/kaihungtran/ba882-boston-inspections/issues/24)
4. 团队 Streamlit 从 BigQuery 读分数、检查历史和已审核摘要。外部系统需要对新输入做预测时，Cloud Run 的 HTTP 接口加载同一已发布模型，返回分数和版本。第一次联调可以只选一家餐厅，验证“新检查入库 → 新特征与分数 → 摘要引用能回到该条记录”，再重跑同一批确认没有重复结果。[团队应用 #30](https://github.com/kaihungtran/ba882-boston-inspections/issues/30)

**本地 ML 对照如何解释**

目标是常规检查出现至少一条 `***` 违规。本地把距上次检查不超过 30 天且上次失败或有严重违规的一次检查视为复查。从 2020 年起，在训练、验证、测试三个时段各按检查 ID 抽样最多 1,000 条，再保留历史里至少有一条已标注违规的样本。两组共享样本，缺失值处理和拟合只使用训练集。回测用当前 CSV 快照按检查日回看，正式评估还要核对历史修订、当时可知的许可类别，以及缺少历史或标签的餐厅。

2026-11-16 的本地实跑用了 10 个已标注描述，训练 761、验证 570、测试 508 次检查。测试集按风险选前 102 次，基础模型命中 40 次有严重违规的检查，加历史主题后命中 43 次。ROC AUC 从 0.666 到 0.669，平均精确率从 0.357 到 0.355。正式实验需在同一时间划分下分别比较基础特征、加入 311、再加入主题的结果，并记录到 MLflow。[主题对照 #29](https://github.com/kaihungtran/ba882-boston-inspections/issues/29)

交接包包含源码、网页、测试、示例和配置模板。真实 CSV、SQLite 数据库、虚拟环境和个人密钥保留在各自的机器上。

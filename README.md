# DWG Appraiser

Phase 1 从配对的 STEP 与二维 DWG 提取几何特征、图元、图面与可定位切片。OCCT 读取 STEP，LibreDWG 和 ezdxf 提供图元与渲染，Rust 计算检索向量、几何指标和切片坐标。PostgreSQL 保存索引和统计，RustFS 保存原始文件与产物。

## 环境

- Podman 与 `podman-compose`
- uv 与根目录 `.python-version` 指定的 Python 3.12.14
- Rust 1.94 或更新的兼容工具链
- LibreDWG 0.15 的 `dwg2dxf` 可执行文件。[LibreDWG 发布页](https://github.com/LibreDWG/libredwg/releases/tag/0.15)

```powershell
uv sync --locked
cargo build --locked --release
```

## 启动本地存储

以下示例使用 PowerShell 7。凭据和样件放在仓库外的运行目录。PostgreSQL 和 RustFS 默认分别监听 `127.0.0.1:54327` 和 `127.0.0.1:19000`。

```powershell
$state = Join-Path $env:LOCALAPPDATA 'dwg-appraiser/phase1'
New-Item -ItemType Directory -Path $state -Force | Out-Null
$settings = Join-Path $state 'backends.env'
if (!(Test-Path $settings)) {
    @(
        "PHASE1_DB_PASSWORD=$([guid]::NewGuid().ToString('N'))"
        "PHASE1_S3_SECRET=$([guid]::NewGuid().ToString('N'))"
        'PHASE1_PG_PORT=54327'
        'PHASE1_S3_PORT=19000'
    ) | Set-Content -Path $settings -Encoding utf8NoBOM
}
podman-compose -p dwg-phase1 -f compose.phase1.yaml --env-file $settings up -d
uv run --locked python -m phase1 --env-file $settings init
```

`init` 会等待 PostgreSQL 和 RustFS 就绪。可用 `podman ps --filter name=dwg-phase1` 查看服务状态。命名卷保存数据库与对象。用 `podman-compose … stop` 停止服务并保存数据。独立验证环境应使用自己的 Compose 项目名、端口、凭据和运行目录。

## 运行公开样件

样例下载脚本固定了 OrlaMechCAD-Nano 1.0.0 的 14 组配对关系，并校验 STEP 和 DWG 的散列。数据发布许可为 CC BY-NC 4.0，商业使用需取得授权。[数据集与使用许可](https://huggingface.co/datasets/OrlaLabs/OrlaMechCAD-Nano)

```powershell
$dataset = Join-Path $state 'public-orla'
$converter = 'C:/tools/libredwg/dwg2dxf.exe'
uv run --locked python -m phase1.public $dataset
uv run --locked python -m phase1 --env-file $settings ingest `
    (Join-Path $dataset 'manifest.json') --converter $converter `
    --work-dir (Join-Path $state 'work') --report (Join-Path $state 'public-ingest.json')
uv run --locked python -m phase1 --env-file $settings baseline --customer public-orla --scope pilot
```

入口按样件生成隔离副本，处理成功后写入 PostgreSQL。结果清单包含模型 ID、图纸 ID、布局和切片数。失败样件列出原因，命令以非零状态结束。复跑使用同一内容标识，数据库记录和对象键可复用。

检索从报告取 `unit_id`，用 `retrieve` 返回同客户同类单元的 Top-3 图纸与切片引用。`locate` 输入切片像素边界坐标，从图像左上角开始计算。视口可逆且坐标在裁剪区域内时，同时返回模型空间 XY。直接渲染模型空间的图面，其布局坐标即为模型空间坐标。

```powershell
uv run --locked python -m phase1 --env-file $settings retrieve `
    --customer public-orla --scope pilot --unit-id 1
uv run --locked python -m phase1 --env-file $settings locate `
    --customer public-orla --drawing-id 1 --slice sheet-01-view-01.png --u 200 --v 200
```

## 数据与验收口径

`manifest.json` 使用 `schema_version: 1` 与 `samples` 数组。每个样件提供 `customer`、`unit_no`、`unit_kind`、`revision`、`step` 和 `dwg`，路径相对于清单目录。可填 `drawing_no`、`drawing_revision`、`step_source` 和 `dwg_source` 保留外部编号、版本和来源。

- `cad_units` 保存以毫米为单位的包围盒、装配实例、体积、特征版本和 pgvector 向量。
- `dwg_drawings` 保存图纸版本、图元与全图引用、指标、转换警告及审核状态。
- `dwg_slices` 保存整图、视图和局部切片，记录裁剪矩形、缩放后的像素到布局变换以及可用的视口逆变换。
- `oem_baselines` 按客户、单元类别和最长边区间统计 P10/P90。分组区间为小于 100 mm、100 至小于 500 mm 和至少 500 mm。每个指标带有效样本数和分组样本数，有效样本少于 3 条时标记待复核。

`pilot` 用于技术试跑，`pending` 和 `rejected` 样件仅入库供追溯。客户基线与过审图检索默认取 `approved`。清单标记 `approved` 或 `rejected` 时须提供可追溯的 `approval_ref`。重导同一版本会保留已有审核结论，变更结论需在清单中给出审核状态和引用。查询返回覆盖状态，便于识别可用样本不足的分组。图框与标题栏候选应由制图员核验。外部图像、代理图元和当前渲染器无法投影的视口会在布局中标记。整页无法渲染时，图纸记录含对应布局名。客户正式验收应使用其出图链路的字体和绘图配置复核图面。

## Phase 2 自动审查

Phase 2 通过本机 Web 工作台审查目录中的图纸，也可上传配对的 STEP 和 DWG。Rust 服务读取 Phase 1 的图元和切片，应用规则、召回标杆并保存结果。图纸覆盖不足或视觉中断时，报告会列出待复核项和实际评分依据。

在完成 Phase 1 存储初始化后，从仓库根目录启动，沿用 Phase 1 段配置的 `$converter` 和 `$settings`。Web 构建使用 Node.js 22.12 以上版本。

```powershell
uv sync --locked
npm --prefix web ci
npm --prefix web run build
cargo build --release --locked
$env:PHASE2_CUSTOMER = 'public-orla'
$env:PHASE2_REFERENCE_SCOPE = 'pilot'
$env:PHASE2_DWG_CONVERTER = $converter
.\target\release\phase2.exe --env-file $settings
```

工作台默认监听 `http://127.0.0.1:8092`，可通过 `PHASE2_PORT` 修改端口。每个进程使用一个客户范围。正式过审标杆使用 `approved` 范围，公开验证显式使用 `pilot`。服务在原 PostgreSQL 中创建 `phase2_reviews`，RustFS 继续提供相同内容寻址的图像。已有图纸可直接审查。

配置 `PHASE2_DWG_CONVERTER` 后启用文件上传，每个文件上限 32 MiB。转换会在 `AC1015` 的 DXF 副本中清理根字典的空名零引用。相同图号、版本和文件内容的上传会复用目录记录，保留来源与人工审核结论。工作目录默认为 `.phase2`，可用 `PHASE2_WORK_DIR` 指定。本机导入的总时限由 `PHASE2_INGEST_SECONDS` 控制，默认 900 秒。超时任务保留在历史中，可重新提交。使用 Cargo 自定义目标时，用 `PHASE2_CORE_DIR` 指定含 Phase 1 Rust 程序的构建目录。

上传时并行提取 STEP 特征和 DWG 图面。图面渲染使用确定的画布范围，按绘制顺序批量处理同样式线段，保留图纸分辨率和切片坐标。图纸入库后，并行执行布局规则和视觉审查。

图元清单以流式方式下载到临时文件，校验对象长度和 SHA-256 后解析。新导入的清单使用紧凑 JSON，达到 16 MiB 时以 gzip 保存。已有目录中的 JSON 可直接读取。每个服务进程一次解析一个布局，存储对象和解压后的图元清单上限均为 768 MiB，解析时限为 30 秒。每布局最多 20 万图元和 600 万线段，单图元最多 20 万线段。

默认规则在 `phase2/pilot-rules.json`。可用 `PHASE2_RULES` 指定有明确版本的客户规则，填写允许的图幅、出图比例、必填图层和标题栏属性，以及图元缺陷阈值。`title_block_names` 可列出一个或多个标题栏块，必填属性在指定块内汇总。省略块名时，规则按单个匹配度最高的属性块校验。默认试跑规则的必填图层和标题栏属性为空，报告将其标记为未配置。旧版图元清单缺少引线来源类型时，相关检查显示证据不足。可从 Phase 1 重新导入图纸获得新增元数据。

`model_space_exempt_rules` 可声明只对 `Model` 布局豁免的规则，支持 `frame`、`paper`、`scale`、`layers`、`title`、`outside_frame`。自动标为 `not_applicable` 的项目从适用规则数中扣除。其他项目保留缺证据或未配置的原因。报告的 `score.assessment` 为 `scored`、`rules_reference` 或 `insufficient_evidence`。只有适用规则都有结论、所有布局都有覆盖且启用的视觉计分条件已满足时才给出总分。证据不足时仍可查看有效规则的参考分与已发现的缺陷。

### CAD 字体下载

在 Web 服务使用的 `--env-file` 中设置 `PHASE1_FONT_CATALOG`，值为仓库外的字体清单绝对路径。Phase 1 命令行导入也读取这一配置。清单按 DWG 文字样式中的字体文件名指定可下载的原字体，文件名匹配忽略大小写。用有权供图纸渲染使用的字体文件及其实际 SHA-256 填写清单。

```json
{
  "schema_version": 1,
  "fonts": {
    "example-cad.shx": {
      "url": "https://cad-fonts.example/fonts/example-cad.shx",
      "sha256": "<字体文件的 64 位十六进制 SHA-256>"
    }
  }
}
```

上传时，渲染进程按清单获取 SHX、TTF 或 OTF，清单条目以指定的 SHA-256 为准。字体 URL 须能由服务直连并直接返回文件。单个文件上限 16 MiB，每张图纸共享下载时间预算。渲染前核对 SHA-256 和文件格式，再在应用进程内加载字体。`PHASE1_FONT_CACHE` 可指定仓库外的缓存目录，Windows 默认使用 `%LOCALAPPDATA%\dwg-appraiser\fonts`，其他平台默认使用 `$XDG_CACHE_HOME/dwg-appraiser/fonts` 或 `~/.cache/dwg-appraiser/fonts`。后续导入复用散列匹配的缓存。

下载失败、缺少所需字符、存在 Big Font 或文字内联字体无法核实时，报告保留「疑似字体替换」提示。给旧图补上字体清单或修改原字体的 SHA-256 后，重新上传同一版本的 STEP 和 DWG。字体校验通过且其余图面证据通过核对时，服务刷新目录切片并生成新报告。图元更新时，原机器凭证失效并重建相应基线。历史报告按各自的图像快照查阅。用于 Phase 3 复算时，从刷新后的目录生成新报告。

### 本机视觉审查

视觉审查调用回环 Ollama 的原生 `/api/chat` 接口，用于逐请求指定上下文。可将这三项设为进程环境变量，也可按 `KEY=value` 写入 `--env-file`，同名键以文件内容为准。工作台启动时读取设置。

```powershell
$env:PHASE2_VISION_URL = 'http://127.0.0.1:11434/api/chat'
$env:PHASE2_VISION_MODEL = 'default:latest'
$env:PHASE2_VISION_CONTEXT = '8192'
```

- 配置模型名时，初筛和定位复查都使用该模型。模型名留空时，每次审查从同一 Ollama 服务的 `/v1/models` 选取唯一模型，或多个模型中的唯一 `default` 或 `default:latest` 别名。未找到唯一选择时，报告保留规则结果并标记视觉证据待补。
- 配置上下文大小时，以正整数 token 数发送 `options.num_ctx`。上下文留空时由 Ollama 使用该模型的上下文参数或全局设置。
- 两项可以分别留空。已指定的模型无法访问时，相关视觉切片会标记为待复核。无效的上下文配置会使启动报错。温度和输出上限等其余生成参数由 Ollama 管理。

服务依次选取各布局的整图、局部和视图代表切片，每张图最多检查三张切片，每张切片至多返回 2 条候选。超出半张切片的框在同一时限内做一次定位复查。当前视觉任务要求模型查找两类有机器证据的候选，即文字边界交叠和矩形视口交叠。Rust 将候选框映射到布局坐标并核验对应区域。同一对 CAD 实体的同一处证据只计一次。待定位或缺少机器证据的候选可打开原切片，作为覆盖提示保存。已核验缺陷按规则扣除视觉分，视觉覆盖不足时只展示已有证据支持的视觉参考分。可选标杆图像缺失时仍可审查目标。报告保留图纸哈希、规则内容和哈希、引擎版本、模型和提示词版本。

### Web 与 JSON 接口

- `GET /api/status` 返回服务设置及上传和视觉审查的启用状态。`GET /api/drawings` 显示当前客户的目录。
- `POST /api/reviews` 接收 `{"drawing_id": 1}` 并返回报告 ID。`GET /api/reviews` 返回最近的审查历史。
- `POST /api/uploads` 接收 `unit_no`、`revision`、`unit_kind`、`step`、`dwg` 的 multipart 表单，处理后进入相同审查流程。
- `GET /api/reviews/{id}` 返回任务状态和 JSON 报告。工作台会自动刷新当前任务，可用 `/?review=<id>` 直接打开历史报告。
- `GET /api/reviews/{id}/slices/{index}` 加载报告引用的图像。点击缺陷可高亮切片并查看布局坐标、可用的模型空间坐标和实体句柄。

### 无人验收与标杆准入

`phase2.machine generate` 先生成 8 组可导入的 STEP/DWG，用 `dwg2dxf` 回读核对注入实体和关键几何，再保存带源文件及回读文件散列的 `truth.json`。其中 4 组为无缺陷对照，另外 4 组分别注入文字压线、引线交叉、越界和标题栏缺项。用输出的 `rules.json` 启动 Phase 2，按 `manifest.json` 导入后自动审查这批图纸。

```powershell
uv run --locked python -m phase2.machine generate <样件目录> --converter <dxf2dwg.exe> --decoder <dwg2dxf.exe> --customer <独立验收客户>
uv run --locked python -m phase2.machine qualify --env-file $settings --customer <客户> --drawing-id <图纸ID> --policy <rules.json> --outline-layer OUTLINE
uv run --locked python -m phase2.machine audit-baselines --env-file $settings --customer <客户> --policy <rules.json>
uv run --locked python -m phase2.machine evaluate <truth.json> <报告目录> --location-iou 0.5
```

`qualify` 自动核对当前原件、图元清单、规则版本以及完整且无缺陷的检查结果，再检验指定图层的 DWG 边界是否与 STEP 的 XY 投影一致。当前准入范围是以毫米为单位的单个模型空间布局，以及能用轴对齐矩形边界核验的单个实心零件。这个范围的几何判定允许 0.01 毫米误差。校验通过后，在一个事务内保存带散列的 `machine-v1:` 凭证和过审状态，并更新批准样本的基线。覆盖原目录的重新导入会撤回旧机器凭证并刷新基线。基线重建只纳入当前策略和资产匹配的机器标杆，报告按基线记录中的策略版本读取。

`audit-baselines` 从批准样本独立复算样本数、极值及 P10/P90，核对持久化的机器凭证。`evaluate` 用与合成原件散列对应的任务报告自动匹配告警，计算约定四类确定性缺陷的召回、误报和定位命中率，并要求返回三个机器标杆。接受质量门槛沿用 85% / 15% / 90%。该结果的范围是所列合成缺陷和参考样本，复杂装配和视觉语义另需实际证据。

### 固定评测集验收

用 `approved` 标杆范围审查固定评测集。把 `GET /api/reviews/{id}` 的完整 JSON 保存到独立的评测目录，供工具利用任务开始和结束时间。制图员根据图纸填写人工确认的缺陷和告警对应关系，文件可放在仓库之外。

```powershell
uv run --locked python -m phase2.acceptance prepare <报告目录> <标注文件.json> --location-iou 0.5
uv run --locked python -m phase2.acceptance evaluate <标注文件.json>
```

`--location-iou` 使用本次约定的区域重合阈值。每个样本填写 `annotation_ref` 和 `defects`，缺陷项含 `category`、`layout` 及可选的 `layout_bounds`。制图员在 `matches` 填写确认的一一对应关系，例如 `{"defect": 0, "finding": 0}`。索引从 0 开始，告警按报告 `findings`、各切片的 `unlocalized`、`unverified` 顺序连续编号。定位命中率以已匹配且提供定位标注的缺陷为分母。正面积框核验 IoU，规则输出点或线时核验是否落在标注区域内。确认命中的待定位告警计入召回，但其定位计为未命中。

在 `baseline_review` 填写制图员核验记录的 `approval_ref`、抽查条目数 `checked` 和相符条目数 `agreed`。`workload_ref` 引用记录了硬件、并发、图纸规模、缓存条件和采样的验收记录，`latency_complexities` 列出本次纳入复杂图纸时延统计的 `complexity` 值。工具核对报告 SHA-256、带凭证的 Top-3 过审标杆、视觉覆盖、质量指标和时延。结果 `pass`、`fail`、`blocked` 的退出码分别为 0、1、2。命令用法错误的退出码为 64。缺失或无效的验收证据会在 JSON 中列出。

## Phase 3 机器反馈

### 出图接入与持续采集

出图系统提交新版本时带上 `previous_review_id`。目录审查通过 `POST /api/reviews` 的 JSON 字段传入，文件上传通过 `POST /api/uploads` 的同名表单字段传入。前版须为同一客户的已完成报告。服务将该关系和新任务一起持久化。版本先后以出图系统提供的关系为准。

```json
{"drawing_id":108,"previous_review_id":101}
```

```powershell
cargo build --release --locked --bin phase3-compare
uv run --locked python -m phase3.collector --env-file $settings --customer <客户> --policy <rules.json> --compare-bin target/release/phase3-compare.exe --outline-layer OUTLINE
uv run --locked python -m phase3.dataset --env-file $settings --customer <客户> --policy <rules.json> --output <仓库外的样本集.zip>
```

采集器持续处理该客户及策略的终态任务。可用 `--once` 处理当前队列后退出。收集状态持久保存，重复审查沿用已有版本证据，短暂的对象读取异常延迟重试。`phase3.feedback --pairs` 可单独复算既有报告，配对清单形如 `{"schema_version":1,"pairs":[{"before_review":101,"after_review":108}]}`。两种方式均以相同 STEP、图号、源散列和规则版本为依据。

单实体毫米制 `Model` 图沿用 STEP 矩形轮廓核验，边界坐标公差为 0.01 毫米。多布局和装配图按已知且单位一致的共同布局复算检查，按矩形视口边界和投影识别对应视口，再按几何、图层及内容匹配对应图元，允许 CAD 句柄重新编号。视口、单位、几何锚点或布局变化会记录为比较状态。后版须无已知规则失败，可比较布局中从失败变为零残余的规则才能形成修复样本。当前修复标签覆盖文字压线、引线交叉、越界和标题栏缺项。

导出 ZIP 含可校验的整图 PNG、修复坐标、规则证据和前后版散列。同一客户和图号的所有版本按分组 SHA-256 固定分入训练或留出集。样本库持续检查批次间重复内容，留出组在收集和打包时核对该客户的当前及历史标杆。相同源报告和资产可重复生成字节一致的样本包。

### 固定留出集评测

用 `phase2.machine generate` 生成四类确定性规则的真值，或用 `phase3.visual_fixtures` 生成文字边界交叠、矩形视口交叠及干净对照。两者均需实际 DWG 转换和回读。`prepare` 为同一真值生成 Phase 1 留出组导入清单。按基线和候选配置分别完成这批图纸的 Phase 2 审查，每组保存 `{"schema_version":1,"policy_sha256":"<散列>","reviews":[101,102]}`，其中 ID 数量应匹配完整评测集。

```powershell
uv run --locked python -m phase3.visual_fixtures <视觉样件目录> --converter <dxf2dwg.exe> --decoder <dwg2dxf.exe> --customer <独立验收客户>
uv run --locked python -m phase3.evaluate prepare --truth <truth.json> --output <留出导入清单.json>
uv run --locked python -m phase3.evaluate compare --env-file $settings --truth <truth.json> --decoder <dwg2dxf.exe> --baseline <基线任务清单.json> --candidate <候选任务清单.json> --output <评测结果.json>
```

评测器根据固定设计重新生成真值，再读回实际 DWG，核对两组报告用的是同一批留出图纸和当时的完整证据。输出召回、误报占比、定位命中率及差值，各图附漏检和误报明细。视觉指标覆盖可独立测量的两类几何声称。当前真值范围为程序生成且回读验证的样件。规模化验收仍以约定的 2,000～5,000 条经核验样本和真实图纸覆盖为依据。

## 验证

```powershell
cargo test --locked
$env:PHASE1_TEST_ENV = $settings
uv run --locked python -m unittest discover -s tests -v
```

数据库用例在回滚事务内验证过审状态、客户隔离、Top-3 和分位数。真实样件的技术验证使用数据库行数、RustFS 对象散列和切片定位结果作为证据。

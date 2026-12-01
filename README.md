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

## 验证

```powershell
cargo test --locked
$env:PHASE1_TEST_ENV = $settings
uv run --locked python -m unittest discover -s tests -v
```

数据库用例在回滚事务内验证过审状态、客户隔离、Top-3 和分位数。真实样件的技术验证使用数据库行数、RustFS 对象散列和切片定位结果作为证据。

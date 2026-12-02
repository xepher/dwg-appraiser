use anyhow::{Context, Result, ensure};
use axum::extract::Multipart;
#[cfg(windows)]
use process_wrap::tokio::JobObject;
#[cfg(unix)]
use process_wrap::tokio::ProcessGroup;
use process_wrap::tokio::{CommandWrap, KillOnDrop};
use serde_json::{Value, json};
use std::{
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::{fs, io::AsyncWriteExt, process::Command};

pub const FILE_LIMIT: usize = 32 * 1024 * 1024;
pub const FORM_LIMIT: usize = 2 * FILE_LIMIT + 64 * 1024;

#[derive(Clone)]
pub struct UploadSettings {
    pub python: PathBuf,
    pub converter: PathBuf,
    pub env_file: Option<PathBuf>,
    pub work: PathBuf,
    pub core: PathBuf,
    pub project: PathBuf,
    pub ingest_budget: Duration,
}

#[derive(Debug)]
pub struct IngestTimeout;

impl std::fmt::Display for IngestTimeout {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Phase 1 import exceeded its time budget")
    }
}

impl std::error::Error for IngestTimeout {}

pub struct Upload {
    workspace: tempfile::TempDir,
    manifest: Value,
    pub previous_review_id: Option<i64>,
}

pub async fn parse(mut form: Multipart, config: &UploadSettings, customer: &str) -> Result<Upload> {
    let workspace = tempfile::tempdir_in(&config.work)?;
    let mut unit = None;
    let mut revision = None;
    let mut kind = None;
    let mut previous_review = None;
    let mut step = false;
    let mut dwg = false;
    while let Some(mut field) = form.next_field().await? {
        match field.name() {
            Some("unit_no" | "revision" | "unit_kind" | "previous_review_id") => {
                let name = field.name().unwrap_or_default().to_owned();
                let mut buffer = Vec::new();
                while let Some(chunk) = field.chunk().await? {
                    ensure!(
                        buffer.len() + chunk.len() <= 160,
                        "图号、版本和类型最多 160 字节。"
                    );
                    buffer.extend_from_slice(&chunk);
                }
                let text = String::from_utf8(buffer)?.trim().to_owned();
                ensure!(
                    !text.is_empty() && !text.chars().any(char::is_control),
                    "图号、版本和类型必须是可见文字。"
                );
                let target = match name.as_str() {
                    "unit_no" => &mut unit,
                    "revision" => &mut revision,
                    "unit_kind" => &mut kind,
                    _ => &mut previous_review,
                };
                ensure!(target.replace(text).is_none(), "表单字段重复。");
            }
            Some("step" | "dwg") => {
                let is_step = field.name() == Some("step");
                let (name, seen) = if is_step {
                    ("source.step", &mut step)
                } else {
                    ("source.dwg", &mut dwg)
                };
                ensure!(!*seen, "上传文件重复。");
                let mut file = fs::File::create(workspace.path().join(name)).await?;
                let mut bytes = 0;
                let mut head = Vec::new();
                while let Some(chunk) = field.chunk().await? {
                    bytes += chunk.len();
                    ensure!(bytes <= FILE_LIMIT, "单个 CAD 文件最大为 32 MiB。");
                    if head.len() < 32 {
                        head.extend_from_slice(&chunk[..chunk.len().min(32 - head.len())]);
                    }
                    file.write_all(&chunk).await?;
                }
                file.flush().await?;
                if is_step {
                    ensure!(head.starts_with(b"ISO-10303-21;"), "STEP 文件签名无效。");
                } else {
                    ensure!(
                        head.len() >= 6
                            && head.starts_with(b"AC10")
                            && head[4..6].iter().all(u8::is_ascii_digit),
                        "DWG 文件签名无效。"
                    );
                }
                *seen = true;
            }
            _ => anyhow::bail!("表单含未知字段。"),
        }
    }
    ensure!(dwg && step, "请同时上传 STEP 和 DWG。");
    let unit = unit.context("请输入图号。");
    let revision = revision.context("请输入版本。");
    let kind = kind.context("请选择零件或装配。");
    let (unit, revision, kind) = (unit?, revision?, kind?);
    ensure!(
        matches!(kind.as_str(), "part" | "assembly"),
        "无效的单元类型。"
    );
    let manifest = json!({"schema_version":1,"samples":[{"customer":customer,"unit_no":unit,"revision":revision,"unit_kind":kind,
        "step":"source.step","dwg":"source.dwg","step_source":"phase2-upload","dwg_source":"phase2-upload","review_status":"pending"}]});
    let previous_review_id = previous_review
        .map(|value| {
            value
                .parse::<i64>()
                .ok()
                .filter(|id| *id > 0)
                .context("前版报告 ID 必须是正整数。")
        })
        .transpose()?;
    Ok(Upload {
        workspace,
        manifest,
        previous_review_id,
    })
}

pub async fn ingest(upload: Upload, settings: &UploadSettings) -> Result<i64> {
    let dir = upload.workspace.path();
    let manifest = dir.join("manifest.json");
    let report = dir.join("phase1-report.json");
    fs::write(&manifest, serde_json::to_vec(&upload.manifest)?).await?;
    let mut command = Command::new(&settings.python);
    command
        .current_dir(&settings.project)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::inherit())
        .args(["-m", "phase1"]);
    if let Some(env) = settings.env_file.as_ref() {
        command.arg("--env-file").arg(env);
    }
    command
        .arg("ingest")
        .arg(manifest)
        .arg("--keep-existing")
        .arg("--converter")
        .arg(&settings.converter)
        .arg("--core-dir")
        .arg(&settings.core)
        .arg("--work-dir")
        .arg(dir.join("conversion"))
        .arg("--report")
        .arg(&report);
    // The Python environment launcher and CAD converters may spawn descendants.
    let mut command = CommandWrap::from(command);
    #[cfg(windows)]
    command.wrap(JobObject);
    #[cfg(unix)]
    command.wrap(ProcessGroup::leader());
    command.wrap(KillOnDrop);
    let mut child = command.spawn().context("Start Phase 1 import")?;
    let status = match tokio::time::timeout(settings.ingest_budget, child.wait()).await {
        Ok(status) => status?,
        Err(_) => {
            let cleanup = async {
                child.start_kill()?;
                child.wait().await
            };
            if let Err(error) = tokio::time::timeout(Duration::from_secs(5), cleanup)
                .await
                .context("Timed out waiting for import processes to exit")
                .and_then(|result| result.context("Stop import processes"))
            {
                eprintln!("Phase 2 upload cleanup: {error:#}");
            }
            return Err(IngestTimeout.into());
        }
    };
    if !status.success() {
        let summary = read_import_report(&report).await.ok();
        let error = summary
            .as_ref()
            .and_then(|r| r["failed"][0]["error"].as_str());
        if let Some(error) = error {
            anyhow::bail!(
                "Phase 1 import error: {}",
                error.chars().take(300).collect::<String>()
            );
        }
        anyhow::bail!("Phase 1 import command failed: {status}");
    }
    let body = read_import_report(&report).await?;
    body["processed"][0]["drawing_id"]
        .as_i64()
        .context("Phase 1 import omitted a drawing ID")
}

async fn read_import_report(path: &Path) -> Result<Value> {
    Ok(serde_json::from_slice(&fs::read(path).await?)?)
}

use super::{
    store::{self, Objects},
    upload::{self, Upload, UploadSettings},
    vision::{self, Vision},
};
use crate::review::{
    self, Asset,
    rules::{self, Policy},
    scoring, visual_evidence,
};
use anyhow::{Context, Result, ensure};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, Multipart, Path, Request, State, multipart::MultipartRejection},
    http::{StatusCode, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use tokio_postgres::Client;
use tower_http::services::ServeDir;

pub struct App {
    pub customer: String,
    pub scope: String,
    pub policy: Policy,
    pub policy_sha256: String,
    pub db: Client,
    pub objects: Arc<Objects>,
    pub vision: Option<Vision>,
    pub upload: Option<UploadSettings>,
    port: u16,
    jobs: Arc<Semaphore>,
    geometry_slot: Arc<Semaphore>,
}

impl App {
    pub fn router(mut self, web: std::path::PathBuf, port: u16) -> Router {
        self.port = port;
        let state = Arc::new(self);
        let api = Router::new()
            .route("/status", get(status))
            .route("/drawings", get(drawings))
            .route("/reviews", get(history).post(start_review))
            .route(
                "/uploads",
                post(start_upload).layer(DefaultBodyLimit::max(upload::FORM_LIMIT)),
            )
            .route("/reviews/{id}", get(get_job))
            .route("/reviews/{id}/slices/{index}", get(get_image))
            .fallback(|| async { ApiError::new(StatusCode::NOT_FOUND, "接口不存在。") });
        Router::new()
            .nest("/api", api)
            .fallback_service(ServeDir::new(web))
            .layer(middleware::from_fn_with_state(
                Arc::clone(&state),
                local_request,
            ))
            .with_state(state)
    }

    pub fn with_database(
        db: Client,
        objects: Arc<Objects>,
        customer: String,
        scope: String,
        policy: Policy,
        policy_sha256: String,
    ) -> Self {
        Self {
            db,
            objects,
            customer,
            scope,
            policy,
            policy_sha256,
            vision: None,
            upload: None,
            port: 0,
            jobs: Arc::new(Semaphore::new(2)),
            geometry_slot: Arc::new(Semaphore::new(1)),
        }
    }
}

async fn local_request(State(app): State<Arc<App>>, request: Request, next: Next) -> Response {
    let loopback = format!("127.0.0.1:{}", app.port);
    let localhost = format!("localhost:{}", app.port);
    let host = request
        .headers()
        .get(header::HOST)
        .and_then(|value| value.to_str().ok());
    let allowed = host.is_some_and(|host| host == loopback || host == localhost);
    let origin_ok = request.headers().get(header::ORIGIN).is_none_or(|origin| {
        host.is_some_and(|host| {
            origin
                .to_str()
                .is_ok_and(|value| value.strip_prefix("http://") == Some(host))
        })
    });
    if !allowed || !origin_ok {
        return ApiError::new(StatusCode::FORBIDDEN, "仅允许本机同源请求。").into_response();
    }
    let mut response = next.run(request).await;
    response.headers_mut().insert(
        header::X_CONTENT_TYPE_OPTIONS,
        header::HeaderValue::from_static("nosniff"),
    );
    response.headers_mut().insert(
        header::CONTENT_SECURITY_POLICY,
        header::HeaderValue::from_static(
            "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
        ),
    );
    response
}

struct ApiError {
    status: StatusCode,
    message: String,
}

impl ApiError {
    fn new(status: StatusCode, message: impl Into<String>) -> Self {
        Self {
            status,
            message: message.into(),
        }
    }
    fn server(error: anyhow::Error) -> Self {
        eprintln!("Phase 2 request failed: {error:#}");
        Self::new(StatusCode::INTERNAL_SERVER_ERROR, "服务暂时无法处理请求。")
    }
    fn not_found() -> Self {
        Self::new(StatusCode::NOT_FOUND, "图纸或报告不存在。")
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.status, Json(json!({"error":self.message}))).into_response()
    }
}
type Api<T> = std::result::Result<T, ApiError>;

async fn status(State(app): State<Arc<App>>) -> Json<Value> {
    Json(
        json!({"customer":app.customer,"scope":app.scope,"rules_version":app.policy.version,"vision_configured":app.vision.is_some(),"upload_enabled":app.upload.is_some()}),
    )
}
async fn drawings(State(app): State<Arc<App>>) -> Api<Json<Vec<store::Drawing>>> {
    Ok(Json(
        store::drawings(&app.db, &app.customer)
            .await
            .map_err(ApiError::server)?,
    ))
}
async fn history(State(app): State<Arc<App>>) -> Api<Json<Vec<Value>>> {
    Ok(Json(
        store::history(&app.db, &app.customer)
            .await
            .map_err(ApiError::server)?,
    ))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReviewRequest {
    drawing_id: i64,
    previous_review_id: Option<i64>,
}

fn reserve(app: &App) -> Api<OwnedSemaphorePermit> {
    Arc::clone(&app.jobs).try_acquire_owned().map_err(|_| {
        ApiError::new(
            StatusCode::TOO_MANY_REQUESTS,
            "审查正在处理其他任务，请稍后重试。",
        )
    })
}

async fn start_review(
    State(app): State<Arc<App>>,
    Json(input): Json<ReviewRequest>,
) -> Api<(StatusCode, Json<Value>)> {
    let permit = reserve(&app)?;
    let id = store::create_job(
        &app.db,
        &app.customer,
        Some(input.drawing_id),
        input.previous_review_id,
    )
    .await
    .map_err(ApiError::server)?
    .ok_or_else(ApiError::not_found)?;
    tokio::spawn(execute(
        app,
        id,
        JobInput::Drawing(input.drawing_id),
        permit,
    ));
    Ok((StatusCode::ACCEPTED, Json(json!({"id":id}))))
}

async fn start_upload(
    State(app): State<Arc<App>>,
    form: std::result::Result<Multipart, MultipartRejection>,
) -> Api<(StatusCode, Json<Value>)> {
    let settings = app.upload.as_ref().ok_or_else(|| {
        ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "当前服务尚未配置文件导入。",
        )
    })?;
    let permit = reserve(&app)?;
    let form = form.map_err(|_| {
        ApiError::new(
            StatusCode::BAD_REQUEST,
            "请发送有效的 STEP 和 DWG 上传表单。",
        )
    })?;
    let input = tokio::time::timeout(
        Duration::from_secs(30),
        upload::parse(form, settings, &app.customer),
    )
    .await
    .map_err(|_| ApiError::new(StatusCode::REQUEST_TIMEOUT, "上传超时。"))?
    .map_err(|error| ApiError::new(StatusCode::BAD_REQUEST, error.to_string()))?;
    let id = store::create_job(&app.db, &app.customer, None, input.previous_review_id)
        .await
        .map_err(ApiError::server)?
        .ok_or_else(ApiError::not_found)?;
    tokio::spawn(execute(app, id, JobInput::Files(input), permit));
    Ok((StatusCode::ACCEPTED, Json(json!({"id":id}))))
}

fn public_report(report: &mut Value) {
    for field in ["slices", "benchmarks"] {
        if let Some(values) = report[field].as_array_mut() {
            for value in values {
                let field = if field == "slices" { "asset" } else { "image" };
                if let Some(asset) = value[field].as_object_mut() {
                    asset.remove("key");
                }
            }
        }
    }
}

async fn get_job(State(app): State<Arc<App>>, Path(id): Path<i64>) -> Api<Json<store::Job>> {
    let mut job = store::job(&app.db, &app.customer, id)
        .await
        .map_err(ApiError::server)?
        .ok_or_else(ApiError::not_found)?;
    if let Some(report) = job.report.as_mut() {
        public_report(report);
    }
    Ok(Json(job))
}

async fn get_image(
    State(app): State<Arc<App>>,
    Path((id, index)): Path<(i64, usize)>,
) -> Api<Response> {
    let job = store::job(&app.db, &app.customer, id)
        .await
        .map_err(ApiError::server)?
        .ok_or_else(ApiError::not_found)?;
    let asset = job
        .report
        .as_ref()
        .and_then(|r| r["slices"].get(index))
        .and_then(|s| s.get("asset"))
        .ok_or_else(ApiError::not_found)?;
    let asset: Asset =
        serde_json::from_value(asset.clone()).map_err(|error| ApiError::server(error.into()))?;
    let png = app
        .objects
        .read(&asset, vision::IMAGE_LIMIT)
        .await
        .map_err(ApiError::server)?;
    if !png.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err(ApiError::server(anyhow::anyhow!(
            "Stored slice is not a PNG"
        )));
    }
    Ok((
        [
            (header::CONTENT_TYPE, "image/png"),
            (header::CACHE_CONTROL, "private, max-age=3600"),
        ],
        Bytes::from(png),
    )
        .into_response())
}

enum JobInput {
    Drawing(i64),
    Files(Upload),
}

async fn execute(app: Arc<App>, id: i64, input: JobInput, _permit: OwnedSemaphorePermit) {
    let prepared: Result<i64> = async {
        match input {
            JobInput::Drawing(id) => Ok(id),
            JobInput::Files(files) => {
                let settings = app.upload.as_ref().context("Missing upload settings")?;
                let drawing = upload::ingest(files, settings).await?;
                store::attach_drawing(&app.db, &app.customer, id, drawing).await?;
                Ok(drawing)
            }
        }
    }
    .await;
    let (result, error_message) = match prepared {
        Ok(drawing) => (
            review(&app, drawing).await,
            "图纸审查失败。请核对图纸目录及本地服务后重试。",
        ),
        Err(error) if error.is::<upload::IngestTimeout>() => (
            Err(error),
            "文件导入超时。请核对图纸大小和本地导入时限后重试。",
        ),
        Err(error) => (
            Err(error),
            "文件导入失败。请核对 STEP、DWG 文件及本地转换器后重试。",
        ),
    };
    let saved = match result {
        Ok(report) => {
            let status = report["status"].as_str().unwrap_or("partial");
            store::finish(&app.db, &app.customer, id, status, Some(&report), None).await
        }
        Err(error) => {
            eprintln!("Phase 2 job {id} failed: {error:#}");
            store::finish(
                &app.db,
                &app.customer,
                id,
                "failed",
                None,
                Some(error_message),
            )
            .await
        }
    };
    if let Err(error) = saved {
        eprintln!("Phase 2 job {id} could not be finalized: {error:#}");
    }
}

async fn review(app: &App, drawing: i64) -> Result<Value> {
    let started = std::time::Instant::now();
    let case = store::load_case(
        &app.db,
        &app.customer,
        drawing,
        &app.scope,
        &app.policy_sha256,
    )
    .await?
    .context("Source drawing no longer available")?;
    let catalog_lookup_ms = started.elapsed().as_secs_f64() * 1000.0;
    ensure!(
        !case.layouts.is_empty() && !case.slices.is_empty(),
        "Drawing has no rendered layout or slices"
    );
    let omitted_layouts = !case.omitted_layouts.as_array().is_some_and(Vec::is_empty);
    let layouts_complete =
        !omitted_layouts && !case.layouts.iter().any(review::Layout::geometry_incomplete);
    let slices = Arc::new(case.slices);
    let verify_visual = app.vision.is_some();
    let inspect_rules = async {
        let mut checks = Vec::new();
        let mut findings = Vec::new();
        let mut evidence = Vec::new();
        let mut coverage = Vec::new();
        let mut pending = Vec::new();
        for layout in case.layouts {
            // Hold the slot through rule inspection while the parsed geometry is live.
            let geometry_slot = Arc::clone(&app.geometry_slot).acquire_owned().await?;
            let geometry = app.objects.geometry(&layout.geometry).await?;
            ensure!(
                geometry.name == layout.layout,
                "Geometry layout differs from catalog"
            );
            let (rules, slices) = (app.policy.clone(), Arc::clone(&slices));
            coverage.push(json!({"layout":layout.layout,"flags":layout.flags,"geometry_sha256":layout.geometry.sha256}));
            pending.extend(
                layout
                    .flags
                    .iter()
                    .map(|flag| json!({"reason":flag,"layout":layout.layout})),
            );
            let (inspected, visual) = tokio::task::spawn_blocking(move || {
                let _slot = geometry_slot;
                let result = rules::inspect(&layout, &geometry, &rules, &slices);
                let visual = if verify_visual {
                    visual_evidence::inspect(&layout, &geometry, &slices)
                } else {
                    Vec::new()
                };
                drop(geometry);
                (result, visual)
            })
            .await?;
            checks.extend(inspected.checks);
            findings.extend(inspected.findings);
            evidence.extend(visual);
        }
        Ok::<_, anyhow::Error>((checks, findings, coverage, pending, evidence))
    };
    let inspect_vision = async {
        Ok::<_, anyhow::Error>(
            vision::analyze(
                app.vision.as_ref(),
                Arc::clone(&app.objects),
                Arc::clone(&slices),
                &case.benchmarks,
            )
            .await,
        )
    };
    let ((checks, mut findings, coverage, mut pending, evidence), mut vision) =
        tokio::try_join!(inspect_rules, inspect_vision)?;
    let visual = vision::verify(&mut vision, &evidence, &slices);
    let score = scoring::score(
        &checks,
        layouts_complete,
        vision.status == "complete",
        visual.len(),
        &app.policy,
    );
    findings.extend(visual);
    pending.extend(vision.issues.iter().map(|reason| json!({"reason":reason})));
    for check in &checks {
        let reason = match check.outcome {
            rules::Outcome::Unavailable => "check_unavailable",
            rules::Outcome::NotConfigured => "check_not_configured",
            _ => continue,
        };
        pending.push(json!({"reason":reason,"layout":check.layout,"rule":check.rule}));
    }
    if omitted_layouts {
        pending.push(json!({"reason":"unrendered_layouts"}));
    }
    let baselines = case
        .baselines
        .iter()
        .map(|item| {
            let actual = case.metrics[&item.metric].as_f64();
            let evaluation = match actual {
                Some(_) if item.sample_count < 3 => "insufficient_samples",
                Some(x) if x < item.p10 || x > item.p90 => "outside_reference",
                Some(_) => "within_reference",
                None => "unavailable",
            };
            json!({"reference":item,"actual":actual,"evaluation":evaluation})
        })
        .collect::<Vec<_>>();
    let benchmark_coverage = match case.benchmarks.len() {
        0 => "no_matches",
        3 => "complete",
        _ => "partial",
    };
    Ok(json!({
        "status":if pending.is_empty(){"complete"}else{"partial"},"customer":app.customer,"drawing":case.drawing,
        "policy":app.policy,"policy_sha256":app.policy_sha256,"engine_version":review::ENGINE_VERSION,
        "score":score,"checks":checks,"findings":findings,"vision":vision,"slices":&*slices,
        "benchmark_scope":app.scope,"benchmark_coverage":benchmark_coverage,"benchmarks":case.benchmarks,"baselines":baselines,
        "coverage":coverage,"unrendered_layouts":case.omitted_layouts,"pending_review":pending,
        "catalog_lookup_ms":catalog_lookup_ms,"elapsed_ms":started.elapsed().as_millis() as u64
    }))
}

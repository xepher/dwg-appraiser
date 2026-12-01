use anyhow::{Context, Result, ensure};
use dwg_appraiser_core::{
    phase2::{service::App, store, upload::UploadSettings, vision::Vision},
    review::rules::Policy,
};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    env, fs,
    net::{Ipv4Addr, SocketAddrV4},
    path::{Path, PathBuf},
    str::FromStr,
    sync::Arc,
};

fn environment(file: Option<&Path>) -> Result<HashMap<String, String>> {
    let mut values: HashMap<String, String> = env::vars().collect();
    if let Some(path) = file {
        let content = fs::read_to_string(path)?;
        for line in content
            .trim_start_matches('\u{feff}')
            .lines()
            .map(str::trim)
            .filter(|l| !l.is_empty() && !l.starts_with('#'))
        {
            let (key, value) = line
                .split_once('=')
                .context("Expected KEY=value in the environment file")?;
            values.insert(key.trim().to_owned(), value.trim().to_owned());
        }
    }
    Ok(values)
}

fn path_argument() -> Result<Option<PathBuf>> {
    let mut args = env::args_os().skip(1);
    match args.next() {
        None => Ok(None),
        Some(arg) if arg == "--env-file" => {
            let path = args.next().context("--env-file requires a path")?;
            ensure!(args.next().is_none(), "Unexpected argument");
            Ok(Some(PathBuf::from(path).canonicalize()?))
        }
        _ => anyhow::bail!("Usage: phase2 [--env-file /path/to/backends.env]"),
    }
}

fn setting<T: FromStr>(env: &HashMap<String, String>, key: &str, default: T) -> Result<T> {
    env.get(key).map_or(Ok(default), |s| {
        s.parse().map_err(|_| anyhow::anyhow!("Invalid {key}"))
    })
}

fn required<'a>(env: &'a HashMap<String, String>, key: &str) -> Result<&'a str> {
    env.get(key)
        .map(String::as_str)
        .filter(|s| !s.is_empty())
        .with_context(|| format!("Set {key}"))
}

fn path(env: &HashMap<String, String>, key: &str, default: PathBuf) -> PathBuf {
    env.get(key).map_or(default, PathBuf::from)
}

fn upload_config(
    env: &HashMap<String, String>,
    env_file: Option<PathBuf>,
    root: &Path,
) -> Result<Option<UploadSettings>> {
    let Some(converter) = env.get("PHASE2_DWG_CONVERTER").filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    let converter = PathBuf::from(converter)
        .canonicalize()
        .context("Locate PHASE2_DWG_CONVERTER")?;
    let default_python = root.join(if cfg!(windows) {
        ".venv/Scripts/python.exe"
    } else {
        ".venv/bin/python"
    });
    let python = path(env, "PHASE2_PYTHON", default_python)
        .canonicalize()
        .context("Run uv sync --locked or set PHASE2_PYTHON")?;
    let core = path(env, "PHASE2_CORE_DIR", root.join("target/release"))
        .canonicalize()
        .context("Build the Phase 1 Rust binaries")?;
    let seconds = setting(env, "PHASE2_INGEST_SECONDS", 900_u64)?;
    ensure!(
        (5..=3600).contains(&seconds),
        "PHASE2_INGEST_SECONDS must be between 5 and 3600"
    );
    let work = path(env, "PHASE2_WORK_DIR", root.join(".phase2"));
    fs::create_dir_all(&work)?;
    Ok(Some(UploadSettings {
        python,
        converter,
        env_file,
        work: work.canonicalize()?,
        core,
        project: root.to_path_buf(),
        ingest_budget: std::time::Duration::from_secs(seconds),
    }))
}

#[tokio::main]
async fn main() -> Result<()> {
    let env_file = path_argument()?;
    let settings = environment(env_file.as_deref())?;
    let customer = required(&settings, "PHASE2_CUSTOMER")?.to_owned();
    ensure!(
        customer.len() <= 120 && !customer.chars().any(char::is_control),
        "Invalid PHASE2_CUSTOMER"
    );
    let scope = settings
        .get("PHASE2_REFERENCE_SCOPE")
        .map_or("approved", String::as_str);
    ensure!(
        matches!(scope, "approved" | "pilot"),
        "Set PHASE2_REFERENCE_SCOPE to approved or pilot"
    );
    let rules = if let Some(file) = settings.get("PHASE2_RULES") {
        fs::read(file)?
    } else {
        include_bytes!("../../phase2/pilot-rules.json").to_vec()
    };
    let policy: Policy = serde_json::from_slice(&rules)?;
    policy.validate()?;
    let root = env::current_dir()?;
    let web = path(&settings, "PHASE2_WEB_DIR", root.join("web/dist"))
        .canonicalize()
        .context("Build Web assets with npm --prefix web run build")?;
    ensure!(
        web.join("index.html").is_file(),
        "Phase 2 Web assets are missing index.html"
    );
    let port = setting(&settings, "PHASE2_PORT", 8092_u16)?;
    ensure!(port > 0, "PHASE2_PORT must be nonzero");
    let socket = SocketAddrV4::new(Ipv4Addr::LOCALHOST, port);
    let listener = tokio::net::TcpListener::bind(socket).await?;
    let db = store::database(
        setting(&settings, "PHASE1_PG_PORT", 54327_u16)?,
        required(&settings, "PHASE1_DB_PASSWORD")?,
    )
    .await?;
    store::initialize(&db, &customer).await?;
    let objects = store::Objects::new(
        &customer,
        settings
            .get("PHASE1_BUCKET")
            .map_or("dwg-phase1", String::as_str),
        setting(&settings, "PHASE1_S3_PORT", 19000_u16)?,
        required(&settings, "PHASE1_S3_SECRET")?,
    )?;
    let mut app = App::with_database(
        db,
        Arc::new(objects),
        customer,
        scope.into(),
        policy,
        format!("{:x}", Sha256::digest(rules)),
    );
    app.upload = upload_config(&settings, env_file, &root)?;
    if let Some(url) = settings.get("PHASE2_VISION_URL").filter(|s| !s.is_empty()) {
        app.vision = Some(Vision::new(
            url,
            required(&settings, "PHASE2_VISION_MODEL")?,
            setting(&settings, "PHASE2_VISION_PARALLEL", 2_usize)?,
            setting(&settings, "PHASE2_VISION_SLICES", 5_usize)?,
            setting(&settings, "PHASE2_VISION_SECONDS", 45_u64)?,
        )?);
    }
    println!("DWG Phase 2 http://{socket}");
    axum::serve(listener, app.router(web, port)).await?;
    Ok(())
}

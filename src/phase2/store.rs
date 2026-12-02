use crate::review::{Asset, Geometry, Layout, Slice};
use anyhow::{Context, Result, ensure};
use flate2::read::MultiGzDecoder;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    io::{self, BufReader, Read},
    time::{Duration, Instant},
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncSeekExt, AsyncWrite, AsyncWriteExt};
use tokio_postgres::{Client, NoTls, Row};

const MIB: u64 = 1024 * 1024;
const GEOMETRY_LIMIT: u64 = 768 * MIB;
const GEOMETRY_PARSE_BUDGET: Duration = Duration::from_secs(30);

const SCHEMA: &str = "
BEGIN;
SELECT pg_advisory_xact_lock(7634701502);
CREATE TABLE IF NOT EXISTS phase2_reviews (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer text NOT NULL,
    drawing_id bigint REFERENCES dwg_drawings(id),
    status text NOT NULL CHECK (status IN ('running','complete','partial','failed')),
    report jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    CHECK ((status IN ('complete','partial')) = (report IS NOT NULL))
);
ALTER TABLE IF EXISTS oem_baselines ADD COLUMN IF NOT EXISTS policy_sha256 text;
ALTER TABLE phase2_reviews ADD COLUMN IF NOT EXISTS previous_review_id bigint REFERENCES phase2_reviews(id);
CREATE INDEX IF NOT EXISTS phase2_reviews_customer ON phase2_reviews (customer, id DESC);
CREATE INDEX IF NOT EXISTS phase2_reviews_revision_links ON phase2_reviews (customer, id)
    WHERE previous_review_id IS NOT NULL AND status IN ('complete','partial');
COMMIT;
";

#[derive(Clone, Serialize, Deserialize)]
pub struct Drawing {
    pub id: i64,
    pub unit_id: i64,
    pub drawing_no: String,
    pub revision: String,
    pub review_status: String,
    pub unit_no: String,
    pub unit_kind: String,
    pub size_bucket: String,
    pub dwg_sha256: String,
    pub step_sha256: String,
    pub pipeline_version: i16,
    pub feature_version: i16,
}

#[derive(Serialize, Deserialize)]
pub struct Benchmark {
    pub drawing_id: i64,
    pub drawing_no: String,
    pub revision: String,
    pub approval_ref: Option<String>,
    pub distance: f64,
    pub image: Option<Asset>,
}

#[derive(Serialize, Deserialize)]
pub struct Baseline {
    pub metric: String,
    pub sample_count: i32,
    pub group_count: i32,
    pub p10: f64,
    pub p90: f64,
}

pub struct Case {
    pub drawing: Drawing,
    pub layouts: Vec<Layout>,
    pub slices: Vec<Slice>,
    pub metrics: Value,
    pub omitted_layouts: Value,
    pub benchmarks: Vec<Benchmark>,
    pub baselines: Vec<Baseline>,
}

#[derive(Serialize)]
pub struct Job {
    pub id: i64,
    pub drawing_id: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub previous_review_id: Option<i64>,
    pub status: String,
    pub report: Option<Value>,
    pub error: Option<String>,
    pub created_at: String,
    pub finished_at: Option<String>,
}

pub async fn database(port: u16, password: &str) -> Result<Client> {
    let (db, connection) = tokio_postgres::Config::new()
        .host("127.0.0.1")
        .port(port)
        .user("appraiser")
        .password(password)
        .dbname("dwg_appraiser")
        .connect_timeout(std::time::Duration::from_secs(5))
        .connect(NoTls)
        .await?;
    tokio::spawn(async move {
        if let Err(error) = connection.await {
            eprintln!("Phase 2 PostgreSQL connection ended: {error}");
        }
    });
    Ok(db)
}

pub async fn initialize(db: &Client, customer: &str) -> Result<()> {
    let locked: bool = db
        .query_one(
            "SELECT pg_try_advisory_lock(hashtextextended('dwg-phase2:' || $1,0))",
            &[&customer],
        )
        .await?
        .get(0);
    ensure!(
        locked,
        "Phase 2 already running for this customer in the selected database"
    );
    db.batch_execute(SCHEMA)
        .await
        .context("Initializing Phase 2 schema")?;
    db.execute("UPDATE phase2_reviews SET status='failed', error='服务重启中断任务，可重新提交。', finished_at=now()
                WHERE customer=$1 AND status='running'", &[&customer]).await?;
    Ok(())
}

fn deserialize<T: DeserializeOwned>(row: &Row, key: &str) -> Result<T> {
    let value: Value = row.try_get(key)?;
    serde_json::from_value(value).with_context(|| format!("Invalid catalog JSON field {key}"))
}

pub async fn drawings(db: &Client, customer: &str) -> Result<Vec<Drawing>> {
    db.query("SELECT jsonb_build_object('id',d.id,'unit_id',u.id,'drawing_no',d.drawing_no,'revision',d.revision,
            'review_status',d.review_status,'unit_no',u.unit_no,'unit_kind',u.unit_kind,'size_bucket',u.size_bucket,
            'dwg_sha256',d.dwg_sha256,'step_sha256',u.step_sha256,'pipeline_version',d.pipeline_version,'feature_version',u.feature_version) AS drawing
        FROM dwg_drawings d JOIN cad_units u ON d.unit_id=u.id WHERE u.customer=$1 ORDER BY d.id DESC LIMIT 200",&[&customer]).await?
        .iter().map(|row|deserialize(row,"drawing")).collect()
}

pub async fn load_case(
    db: &Client,
    customer: &str,
    drawing_id: i64,
    scope: &str,
    policy_sha256: &str,
) -> Result<Option<Case>> {
    let row=db.query_opt("WITH q AS (
            SELECT d.id,d.drawing_no,d.revision,d.review_status,d.dwg_sha256,d.pipeline_version,d.metrics,d.assets,
                u.id AS unit_id,u.customer,u.step_sha256,u.unit_no,u.unit_kind,u.size_bucket,u.feature_version,u.features
            FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id WHERE d.id=$1 AND u.customer=$2
        ), versions AS (
            SELECT DISTINCT ON (u.unit_no) d.id AS drawing_id,d.drawing_no,d.revision,d.approval_ref,u.features <-> q.features AS distance
            FROM q JOIN cad_units u ON u.customer=$2 AND u.unit_kind=q.unit_kind AND u.feature_version=q.feature_version AND u.unit_no<>q.unit_no
            JOIN dwg_drawings d ON d.unit_id=u.id WHERE d.pipeline_version=q.pipeline_version AND d.review_status=$3
                AND ($3 <> 'approved' OR (length(btrim(d.approval_ref)) > 0
                    AND (NOT starts_with(d.approval_ref,'machine-v1:')
                         OR d.assets->'machine_reference' @> jsonb_build_object(
                             'policy_sha256',$4::text,'drawing_id',d.id,'step_sha256',u.step_sha256,
                             'dwg_sha256',d.dwg_sha256,'geometry_sha256',d.assets->'layouts'->0->'geometry'->>'sha256'))))
            ORDER BY u.unit_no,d.ingested_at DESC,d.id DESC
        ), nearest AS (SELECT * FROM versions ORDER BY distance,drawing_id LIMIT 3),
        reference AS (
            SELECT n.*, (SELECT mapping->'asset' FROM dwg_slices s WHERE s.drawing_id=n.drawing_id AND s.level='whole'
                         ORDER BY layout,filename LIMIT 1) AS image FROM nearest n
        )
        SELECT to_jsonb(q) - 'features' - 'metrics' - 'assets' - 'customer' AS drawing, q.metrics,
            q.assets->'layouts' AS layouts, coalesce(q.assets->'unrendered_layouts','[]'::jsonb) AS omitted_layouts,
            coalesce((SELECT jsonb_agg(s.mapping ORDER BY s.layout, CASE s.level WHEN 'whole' THEN 0 WHEN 'view' THEN 1 ELSE 2 END, s.filename)
                      FROM dwg_slices s WHERE s.drawing_id=q.id),'[]'::jsonb) AS slices,
            coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY r.distance,r.drawing_id) FROM reference r),'[]'::jsonb) AS benchmarks,
            coalesce((SELECT jsonb_agg(jsonb_build_object('metric',b.metric,'sample_count',b.sample_count,'group_count',b.group_count,
                         'p10',b.p10,'p90',b.p90) ORDER BY b.metric) FROM oem_baselines b WHERE b.customer=$2 AND b.scope=$3
                         AND b.unit_kind=q.unit_kind AND b.size_bucket=q.size_bucket AND b.feature_version=q.feature_version
                         AND b.pipeline_version=q.pipeline_version
                         AND (b.policy_sha256=$4 OR (b.policy_sha256 IS NULL AND ($3 <> 'approved' OR NOT EXISTS (
                            SELECT FROM dwg_drawings d2 JOIN cad_units u2 ON d2.unit_id=u2.id
                            WHERE u2.customer=q.customer AND u2.unit_kind=q.unit_kind AND u2.size_bucket=q.size_bucket
                                AND u2.feature_version=q.feature_version AND d2.pipeline_version=q.pipeline_version
                                AND d2.review_status='approved' AND starts_with(d2.approval_ref,'machine-v1:')
                         ))))),'[]'::jsonb) AS baselines
        FROM q",&[&drawing_id,&customer,&scope,&policy_sha256]).await?;
    row.map(|row| {
        Ok(Case {
            drawing: deserialize(&row, "drawing")?,
            layouts: deserialize(&row, "layouts")?,
            slices: deserialize(&row, "slices")?,
            metrics: row.try_get("metrics")?,
            omitted_layouts: row.try_get("omitted_layouts")?,
            benchmarks: deserialize(&row, "benchmarks")?,
            baselines: deserialize(&row, "baselines")?,
        })
    })
    .transpose()
}

pub async fn create_job(
    db: &Client,
    customer: &str,
    drawing: Option<i64>,
    previous_review: Option<i64>,
) -> Result<Option<i64>> {
    let row = db.query_opt("INSERT INTO phase2_reviews (customer,drawing_id,status,previous_review_id)
        SELECT $1,$2::bigint,'running',$3::bigint
        WHERE ($2::bigint IS NULL OR EXISTS (
            SELECT FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id WHERE d.id=$2 AND u.customer=$1
        )) AND ($3::bigint IS NULL OR EXISTS (
            SELECT FROM phase2_reviews p JOIN dwg_drawings d ON d.id=p.drawing_id JOIN cad_units u ON u.id=d.unit_id
            WHERE p.id=$3 AND p.customer=$1 AND u.customer=$1 AND p.status IN ('complete','partial')
                AND ($2::bigint IS NULL OR d.id<>$2)
        )) RETURNING id", &[&customer,&drawing,&previous_review]).await?;
    Ok(row.map(|r| r.get(0)))
}

pub async fn attach_drawing(db: &Client, customer: &str, job: i64, drawing: i64) -> Result<()> {
    let updated=db.execute("UPDATE phase2_reviews SET drawing_id=$3 WHERE id=$1 AND customer=$2 AND status='running'
         AND EXISTS (SELECT FROM dwg_drawings d JOIN cad_units u ON u.id=d.unit_id WHERE d.id=$3 AND u.customer=$2)", &[&job,&customer,&drawing]).await?;
    ensure!(
        updated == 1,
        "Upload returned an invalid drawing for the current customer"
    );
    Ok(())
}

pub async fn finish(
    db: &Client,
    customer: &str,
    id: i64,
    status: &str,
    report: Option<&Value>,
    error: Option<&str>,
) -> Result<()> {
    let updated = db
        .execute(
            "UPDATE phase2_reviews SET status=$3,report=$4,error=$5,finished_at=now()
        WHERE id=$1 AND customer=$2 AND status='running'",
            &[&id, &customer, &status, &report, &error],
        )
        .await?;
    ensure!(updated == 1, "Review job no longer running");
    Ok(())
}

pub async fn job(db: &Client, customer: &str, id: i64) -> Result<Option<Job>> {
    let row = db
        .query_opt(
            "SELECT id,drawing_id,status,report,error,created_at::text,finished_at::text,previous_review_id
        FROM phase2_reviews WHERE id=$1 AND customer=$2",
            &[&id, &customer],
        )
        .await?;
    Ok(row.map(|r| Job {
        id: r.get(0),
        drawing_id: r.get(1),
        status: r.get(2),
        report: r.get(3),
        error: r.get(4),
        created_at: r.get(5),
        finished_at: r.get(6),
        previous_review_id: r.get(7),
    }))
}

pub async fn history(db: &Client, customer: &str) -> Result<Vec<Value>> {
    let rows=db.query("SELECT jsonb_build_object('id',r.id,'drawing_id',r.drawing_id,'drawing_no',d.drawing_no,
        'status',r.status,'created_at',r.created_at,'score',r.report->'score'->'total') FROM phase2_reviews r
        LEFT JOIN dwg_drawings d ON d.id=r.drawing_id WHERE r.customer=$1 ORDER BY r.id DESC LIMIT 30",&[&customer]).await?;
    Ok(rows.iter().map(|r| r.get(0)).collect())
}

pub struct Objects {
    bucket: Box<s3::Bucket>,
    namespace: String,
}

impl Objects {
    pub fn new(customer: &str, bucket: &str, port: u16, secret: &str) -> Result<Self> {
        let credentials =
            s3::creds::Credentials::new(Some("appraiser"), Some(secret), None, None, None)?;
        let bucket = s3::Bucket::new(
            bucket,
            s3::Region::Custom {
                region: "us-east-1".into(),
                endpoint: format!("http://127.0.0.1:{port}"),
            },
            credentials,
        )?
        .with_path_style();
        let namespace = format!("{:x}", Sha256::digest(customer.as_bytes()))[..32].to_owned();
        Ok(Self { bucket, namespace })
    }

    fn validate_asset(&self, asset: &Asset, limit: u64, extensions: &[&str]) -> Result<()> {
        ensure!(
            asset.bytes > 0 && asset.bytes <= limit,
            "Stored asset exceeds its size limit"
        );
        ensure!(
            asset.sha256.len() == 64 && asset.sha256.bytes().all(|b| b.is_ascii_hexdigit()),
            "Invalid stored asset checksum"
        );
        let prefix = format!(
            "{}/{}/{}.",
            self.namespace,
            &asset.sha256[..2],
            asset.sha256
        );
        ensure!(
            asset
                .key
                .strip_prefix(&prefix)
                .is_some_and(|ext| extensions.contains(&ext)),
            "Asset outside authorized customer namespace or unexpected file type"
        );
        Ok(())
    }

    pub async fn read(&self, asset: &Asset, limit: u64) -> Result<Vec<u8>> {
        self.validate_asset(asset, limit, &["png"])?;
        let response =
            tokio::time::timeout(Duration::from_secs(15), self.bucket.get_object(&asset.key))
                .await??;
        let bytes = response.to_vec();
        ensure!(
            bytes.len() as u64 == asset.bytes
                && format!("{:x}", Sha256::digest(&bytes)) == asset.sha256,
            "Stored asset hash mismatch"
        );
        Ok(bytes)
    }

    pub async fn geometry(&self, asset: &Asset) -> Result<Geometry> {
        self.validate_asset(asset, GEOMETRY_LIMIT, &["json", "json.gz"])?;
        let compressed = asset.key.ends_with(".json.gz");
        // Keep large manifests off the heap while verifying the complete object.
        let mut file = tokio::fs::File::from_std(tempfile::tempfile()?);
        let seconds = 60.max(asset.bytes.div_ceil(8 * MIB));
        tokio::time::timeout(Duration::from_secs(seconds), async {
            let mut stream = self.bucket.get_object_stream(&asset.key).await?;
            ensure!(
                stream.status_code == 200,
                "Geometry object could not be read"
            );
            copy_verified(&mut stream, &mut file, asset).await
        })
        .await
        .context("Geometry object download timed out")??;
        file.rewind().await?;
        let file = file.into_std().await;
        let deadline = Instant::now() + GEOMETRY_PARSE_BUDGET;
        tokio::task::spawn_blocking(move || {
            if compressed {
                let source = GeometryReader {
                    input: file,
                    deadline,
                    remaining: GEOMETRY_LIMIT,
                };
                parse_geometry(MultiGzDecoder::new(source), deadline)
            } else {
                parse_geometry(file, deadline)
            }
        })
        .await?
    }
}

fn parse_geometry(input: impl Read, deadline: Instant) -> Result<Geometry> {
    let reader = GeometryReader {
        input,
        deadline,
        remaining: GEOMETRY_LIMIT,
    };
    serde_json::from_reader(BufReader::with_capacity(MIB as usize, reader))
        .context("Reading stored geometry JSON")
}

struct GeometryReader<R> {
    input: R,
    deadline: Instant,
    remaining: u64,
}

impl<R: Read> Read for GeometryReader<R> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        if Instant::now() >= self.deadline {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "Geometry parse timed out",
            ));
        }
        let size = self.input.read(buffer)?;
        self.remaining = self.remaining.checked_sub(size as u64).ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "Geometry stream exceeds its size limit",
            )
        })?;
        Ok(size)
    }
}

async fn copy_verified(
    input: &mut (impl AsyncRead + Unpin),
    output: &mut (impl AsyncWrite + Unpin),
    asset: &Asset,
) -> Result<()> {
    let mut buffer = vec![0; 256 * 1024];
    let mut digest = Sha256::new();
    let mut bytes = 0;
    loop {
        let size = input.read(&mut buffer).await?;
        if size == 0 {
            break;
        }
        bytes += size as u64;
        ensure!(
            bytes <= asset.bytes,
            "Stored geometry exceeds declared length"
        );
        digest.update(&buffer[..size]);
        output.write_all(&buffer[..size]).await?;
    }
    ensure!(
        bytes == asset.bytes && format!("{:x}", digest.finalize()) == asset.sha256,
        "Stored geometry length or checksum mismatch"
    );
    output.flush().await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn geometry_reader_stops_on_an_expired_budget() {
        let reader = GeometryReader {
            input: b"{}".as_slice(),
            deadline: Instant::now(),
            remaining: GEOMETRY_LIMIT,
        };
        let error = serde_json::from_reader::<_, Value>(reader).unwrap_err();
        assert_eq!(error.io_error_kind(), Some(io::ErrorKind::TimedOut));
    }

    #[test]
    fn compressed_geometry_checks_decoded_size_and_corruption() {
        use flate2::{Compression, write::GzEncoder};
        use std::io::Write;

        let raw = br#"{"name":"Sheet","attributes":[],"entities":[],"inventory":{}}"#;
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder.write_all(raw).unwrap();
        let mut bytes = encoder.finish().unwrap();
        let deadline = Instant::now() + GEOMETRY_PARSE_BUDGET;
        let geometry = parse_geometry(MultiGzDecoder::new(bytes.as_slice()), deadline).unwrap();
        assert_eq!(geometry.name, "Sheet");
        let reader = GeometryReader {
            input: MultiGzDecoder::new(bytes.as_slice()),
            deadline,
            remaining: raw.len() as u64 - 1,
        };
        let error = serde_json::from_reader::<_, Value>(reader).unwrap_err();
        assert_eq!(error.io_error_kind(), Some(io::ErrorKind::InvalidData));
        let crc = bytes.len() - 8;
        bytes[crc] ^= 1;
        assert!(parse_geometry(MultiGzDecoder::new(bytes.as_slice()), deadline).is_err());
        bytes[crc] ^= 1;
        bytes.pop();
        assert!(parse_geometry(MultiGzDecoder::new(bytes.as_slice()), deadline).is_err());
        assert_eq!(
            parse_geometry(raw.as_slice(), deadline).unwrap().name,
            "Sheet"
        );
    }

    #[tokio::test]
    async fn geometry_copy_checks_stream_size_and_integrity() {
        let asset = Asset {
            key: String::new(),
            bytes: 3,
            sha256: format!("{:x}", Sha256::digest(b"abc")),
        };
        let mut valid = Vec::new();
        copy_verified(&mut &b"abc"[..], &mut valid, &asset)
            .await
            .unwrap();
        assert_eq!(valid, b"abc");
        for mut input in [b"ab".as_slice(), b"abd", b"abcd"] {
            assert!(
                copy_verified(&mut input, &mut Vec::new(), &asset)
                    .await
                    .is_err()
            );
        }
    }
}

use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::fs::File;
use std::io::{BufReader, stdout};

#[derive(Deserialize)]
struct Measurements {
    dimensions_mm: [f64; 3],
    part_instances: usize,
    volume_mm3: Option<f64>,
}

#[derive(Serialize)]
struct Features {
    version: u8,
    size_bucket: &'static str,
    values: [f64; 8],
    missing: Vec<&'static str>,
}

fn features(input: Measurements) -> Result<Features> {
    let mut size = input.dimensions_mm;
    ensure!(
        size.iter().all(|x| x.is_finite() && *x >= 0.0) && input.part_instances > 0,
        "invalid STEP measurements"
    );
    size.sort_by(f64::total_cmp);
    let [short, middle, long] = size;
    ensure!(long > 0.0, "STEP has zero extent");
    let envelope = long * middle * short;
    let compactness = input.volume_mm3.filter(|value| {
        value.is_finite() && *value > 0.0 && envelope.is_finite() && envelope > 0.0
    });
    let log_length = |length: f64| length.ln_1p() / 10_000_f64.ln_1p();
    let size_bucket = if long < 100.0 {
        "under_100_mm"
    } else if long < 500.0 {
        "100_to_500_mm"
    } else {
        "500_mm_and_over"
    };
    Ok(Features {
        version: 1,
        size_bucket,
        values: [
            log_length(long),
            log_length(middle),
            log_length(short),
            middle / long,
            short / long,
            (input.part_instances as f64).ln_1p() / 1_000_f64.ln_1p(),
            compactness.map_or(0.0, |volume| (volume / envelope).min(1.0)),
            f64::from(compactness.is_some()),
        ],
        missing: if compactness.is_some() {
            vec![]
        } else {
            vec!["volume_compactness"]
        },
    })
}

fn main() -> Result<()> {
    let path = std::env::args_os()
        .nth(1)
        .context("usage: phase1-features <measurements.json>")?;
    let input = serde_json::from_reader(BufReader::new(File::open(path)?))?;
    serde_json::to_writer(stdout().lock(), &features(input)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn vector_is_orientation_independent_and_flags_missing_volume() {
        let a = features(Measurements {
            dimensions_mm: [10.0, 20.0, 120.0],
            part_instances: 1,
            volume_mm3: None,
        })
        .unwrap();
        let b = features(Measurements {
            dimensions_mm: [120.0, 10.0, 20.0],
            part_instances: 1,
            volume_mm3: None,
        })
        .unwrap();
        assert_eq!(a.values, b.values);
        assert_eq!(a.size_bucket, "100_to_500_mm");
        assert_eq!(a.missing, ["volume_compactness"]);
        assert_eq!(a.values[7], 0.0);
    }
}

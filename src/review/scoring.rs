use super::{
    Slice, locate_vision,
    rules::{Check, Finding, Outcome, Policy},
};
use crate::geometry::Bounds;
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::json;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    pub category: VisualCategory,
    pub box_normalized: [f64; 4],
    pub reason: String,
    pub suggestion: String,
}

impl Candidate {
    pub fn bounds(&self) -> Bounds {
        Bounds(self.box_normalized)
    }

    pub fn has_normalized_box(&self) -> bool {
        self.box_normalized.iter().all(|n| (0.0..=1.0).contains(n))
            && self.bounds().valid()
            && self.bounds().area() > 0.0
    }

    pub fn has_evidence(&self) -> bool {
        [&self.reason, &self.suggestion].into_iter().all(|text| {
            let text = text.trim();
            !text.is_empty() && text.chars().count() <= 400
        })
    }

    pub fn needs_localization(&self) -> bool {
        !self.has_normalized_box() || self.bounds().area() > 0.5
    }
}

#[derive(Clone, Copy, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum VisualCategory {
    LayoutBalance,
    AnnotationDensity,
    LocalDetail,
}

impl VisualCategory {
    fn label(self) -> &'static str {
        match self {
            Self::LayoutBalance => "layout_balance",
            Self::AnnotationDensity => "annotation_density",
            Self::LocalDetail => "local_detail",
        }
    }
}

pub fn visual_findings(
    slice_id: usize,
    candidates: &[Candidate],
    slices: &[Slice],
) -> Result<Vec<Finding>> {
    ensure!(candidates.len() <= 8, "Too many model findings");
    let slice = slices
        .get(slice_id)
        .ok_or_else(|| anyhow::anyhow!("Unknown target slice"))?;
    candidates
        .iter()
        .map(|item| {
            ensure!(item.has_normalized_box(), "Invalid normalized model box");
            ensure!(item.has_evidence(), "Model finding lacks bounded evidence");
            let [a, b, c, d] = item.box_normalized;
            let w = f64::from(slice.width);
            let h = f64::from(slice.height);
            let area = Bounds([a * w, b * h, c * w, d * h]);
            let location = locate_vision(slice_id, area, slices)
                .ok_or_else(|| anyhow::anyhow!("Invalid model box"))?;
            Ok(Finding {
                category: item.category.label().to_string(),
                source: "vision",
                layout: slice.layout.clone(),
                handles: vec![],
                reason: item.reason.trim().to_owned(),
                suggestion: item.suggestion.trim().to_owned(),
                location: Some(location),
                actual: json!({"candidate":true}),
            })
        })
        .collect()
}

pub fn merge_visual(items: impl IntoIterator<Item = Finding>) -> Vec<Finding> {
    let mut result: Vec<Finding> = Vec::new();
    for item in items {
        if result.iter().any(|other| {
            if item.category != other.category || item.layout != other.layout {
                return false;
            }
            item.location
                .as_ref()
                .zip(other.location.as_ref())
                .is_some_and(|(a, b)| {
                    let x = a.layout_bounds;
                    let y = b.layout_bounds;
                    x.intersection(y).is_some_and(|overlap| {
                        let area = overlap.area();
                        area > 0.0
                            && (area / (x.area() + y.area() - area) >= 0.45
                                || area / x.area().min(y.area()) >= 0.80)
                    })
                })
        }) {
            continue;
        }
        result.push(item);
    }
    result
}

#[derive(Serialize)]
pub struct Score {
    pub total: Option<u8>,
    pub rules: Option<u8>,
    pub vision: Option<u8>,
    pub checked: usize,
    pub unavailable: usize,
    pub not_configured: usize,
    pub basis: &'static str,
}

pub fn score(
    checks: &[Check],
    visual_complete: bool,
    visual_count: usize,
    policy: &Policy,
) -> Score {
    let checked = checks
        .iter()
        .filter(|c| matches!(c.outcome, Outcome::Pass | Outcome::Fail))
        .count();
    let earned = checks
        .iter()
        .filter(|c| c.outcome == Outcome::Pass)
        .map(|c| u32::from(c.weight))
        .sum::<u32>();
    let available = checks
        .iter()
        .filter(|c| matches!(c.outcome, Outcome::Pass | Outcome::Fail))
        .map(|c| u32::from(c.weight))
        .sum::<u32>();
    let rules =
        (available > 0).then(|| (100.0 * f64::from(earned) / f64::from(available)).round() as u8);
    let vision = visual_complete.then(|| {
        100usize.saturating_sub(
            visual_count.saturating_mul(usize::from(policy.visual_points_per_finding)),
        ) as u8
    });
    let total = rules.map(|points| {
        vision.map_or(points, |v| {
            let weight = u16::from(policy.visual_weight);
            ((u16::from(points) * (100 - weight) + u16::from(v) * weight + 50) / 100) as u8
        })
    });
    Score {
        total,
        rules,
        vision,
        checked,
        unavailable: checks
            .iter()
            .filter(|c| c.outcome == Outcome::Unavailable)
            .count(),
        not_configured: checks
            .iter()
            .filter(|c| c.outcome == Outcome::NotConfigured)
            .count(),
        basis: if vision.is_some() && policy.visual_weight > 0 {
            "rules_and_vision"
        } else {
            "rules_only"
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::review::Asset;

    fn slice(file: &str, offset: f64) -> Slice {
        Slice {
            file: file.to_owned(),
            layout: "A".into(),
            level: "view".into(),
            width: 100,
            height: 100,
            asset: Asset {
                key: "x".into(),
                bytes: 1,
                sha256: "x".into(),
            },
            px_to_layout: [1.0, 0.0, offset, 0.0, -1.0, 100.0],
            viewport: Some("5".into()),
            viewport_bounds: Some(Bounds([0.0, 0.0, 150.0, 100.0])),
            layout_to_model: Some([0.0, 2.0, 5.0, -2.0, 0.0, 7.0]),
        }
    }

    #[test]
    fn vision_validates_boxes_and_merges_across_overlapping_slices_in_cad_space() {
        let slices = [slice("a", 0.0), slice("b", 10.0)];
        let candidate = |box_normalized| Candidate {
            category: VisualCategory::LayoutBalance,
            box_normalized,
            reason: "reason".into(),
            suggestion: "fix".into(),
        };
        let a = visual_findings(0, &[candidate([0.2, 0.3, 0.4, 0.5])], &slices).unwrap();
        let b = visual_findings(1, &[candidate([0.1, 0.3, 0.3, 0.5])], &slices).unwrap();
        let found = merge_visual(a.into_iter().chain(b));
        assert_eq!(found.len(), 1);
        let loc = found[0].location.as_ref().unwrap();
        assert_eq!(loc.layout_bounds, Bounds([20.0, 50.0, 40.0, 70.0]));
        assert_eq!(loc.model_bounds, Some(Bounds([105.0, -73.0, 145.0, -33.0])));
        assert!(visual_findings(0, &[candidate([0.2, 0.3, 1.1, 0.5])], &slices).is_err());
    }

    #[test]
    fn incomplete_vision_and_unknown_rules_do_not_deduct_points() {
        let check = |outcome| Check {
            outcome,
            rule: "test",
            layout: "A".into(),
            weight: 10,
            actual: json!(null),
            expected: json!(null),
            detail: "test",
        };
        let policy: Policy =
            serde_json::from_str(include_str!("../../phase2/pilot-rules.json")).unwrap();
        let checks = [
            check(Outcome::Pass),
            check(Outcome::Fail),
            check(Outcome::Unavailable),
        ];
        let partial = score(&checks, false, 3, &policy);
        assert_eq!(partial.total, Some(50));
        assert_eq!(partial.vision, None);
        assert_eq!(partial.unavailable, 1);
        assert_eq!(score(&checks, true, 2, &policy).total, Some(54));
    }
}

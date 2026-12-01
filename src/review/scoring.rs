use super::{
    Location, Slice, locate_vision,
    rules::{Check, Outcome, Policy},
    visual_evidence::VisualClaim,
};
use crate::geometry::Bounds;
use serde::{Deserialize, Serialize};

pub const REASON_LENGTH: usize = 65;
pub const SUGGESTION_LENGTH: usize = 55;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    pub category: VisualCategory,
    #[serde(default)]
    pub claim: VisualClaim,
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
        [
            (&self.reason, REASON_LENGTH),
            (&self.suggestion, SUGGESTION_LENGTH),
        ]
        .into_iter()
        .all(|(text, limit)| !text.trim().is_empty() && text.chars().count() <= limit)
    }

    pub fn can_verify(&self) -> bool {
        self.category.supports(self.claim)
    }

    pub fn needs_localization(&self) -> bool {
        !self.has_normalized_box() || self.bounds().area() > 0.5
    }

    pub fn location(&self, slice_id: usize, slices: &[Slice]) -> Option<Location> {
        let slice = slices.get(slice_id)?;
        if self.needs_localization() || !self.has_evidence() {
            return None;
        }
        let [a, b, c, d] = self.box_normalized;
        let [w, h] = [f64::from(slice.width), f64::from(slice.height)];
        locate_vision(slice_id, Bounds([a * w, b * h, c * w, d * h]), slices)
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
    pub(super) fn label(self) -> &'static str {
        match self {
            Self::LayoutBalance => "layout_balance",
            Self::AnnotationDensity => "annotation_density",
            Self::LocalDetail => "local_detail",
        }
    }

    pub(super) fn supports(self, claim: VisualClaim) -> bool {
        matches!(
            (self, claim),
            (
                Self::AnnotationDensity | Self::LocalDetail,
                VisualClaim::TextBoundsOverlap
            ) | (
                Self::LayoutBalance | Self::LocalDetail,
                VisualClaim::ViewportOverlap
            )
        )
    }
}

#[derive(Debug, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Assessment {
    Scored,
    RulesReference,
    InsufficientEvidence,
}

#[derive(Serialize)]
pub struct Score {
    pub total: Option<u8>,
    pub rules: Option<u8>,
    pub vision: Option<u8>,
    pub vision_complete: bool,
    pub checked: usize,
    pub applicable: usize,
    pub unavailable: usize,
    pub not_configured: usize,
    pub not_applicable: usize,
    pub assessment: Assessment,
    pub basis: &'static str,
}

pub fn score(
    checks: &[Check],
    layouts_complete: bool,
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
    // The partial value reflects confirmed deductions and excludes unverified candidates.
    let vision = (visual_complete || visual_count > 0).then(|| {
        100usize.saturating_sub(
            visual_count.saturating_mul(usize::from(policy.visual_points_per_finding)),
        ) as u8
    });
    let count = |outcome| {
        checks
            .iter()
            .filter(|check| check.outcome == outcome)
            .count()
    };
    let not_applicable = count(Outcome::NotApplicable);
    let applicable = checks.len() - not_applicable;
    let can_score =
        layouts_complete && checked == applicable && (policy.visual_weight == 0 || visual_complete);
    let assessment = match rules {
        Some(_) if can_score => Assessment::Scored,
        Some(_) => Assessment::RulesReference,
        None => Assessment::InsufficientEvidence,
    };
    let total = rules.filter(|_| can_score).map(|points| {
        vision.map_or(points, |v| {
            let weight = u16::from(policy.visual_weight);
            ((u16::from(points) * (100 - weight) + u16::from(v) * weight + 50) / 100) as u8
        })
    });
    Score {
        total,
        rules,
        vision,
        vision_complete: visual_complete,
        checked,
        applicable,
        unavailable: count(Outcome::Unavailable),
        not_configured: count(Outcome::NotConfigured),
        not_applicable,
        assessment,
        basis: if total.is_some() && vision.is_some() && policy.visual_weight > 0 {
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
    use serde_json::json;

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
    fn vision_validates_boxes_and_maps_each_slice_to_cad_space() {
        let slices = [slice("a", 0.0), slice("b", 10.0)];
        let candidate = |box_normalized| Candidate {
            category: VisualCategory::LayoutBalance,
            claim: VisualClaim::ViewportOverlap,
            box_normalized,
            reason: "reason".into(),
            suggestion: "fix".into(),
        };
        let a = candidate([0.2, 0.3, 0.4, 0.5])
            .location(0, &slices)
            .unwrap();
        let b = candidate([0.1, 0.3, 0.3, 0.5])
            .location(1, &slices)
            .unwrap();
        assert_eq!(a.layout_bounds, b.layout_bounds);
        assert_eq!(a.layout_bounds, Bounds([20.0, 50.0, 40.0, 70.0]));
        assert_eq!(a.model_bounds, Some(Bounds([105.0, -73.0, 145.0, -33.0])));
        assert!(
            candidate([0.2, 0.3, 1.1, 0.5])
                .location(0, &slices)
                .is_none()
        );
    }

    #[test]
    fn score_distinguishes_missing_rules_exemptions_and_incomplete_layouts() {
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
            check(Outcome::Unavailable),
            check(Outcome::Unavailable),
            check(Outcome::Unavailable),
            check(Outcome::NotConfigured),
            check(Outcome::NotConfigured),
        ];
        let partial = score(&checks, true, false, 3, &policy);
        assert_eq!(partial.assessment, Assessment::RulesReference);
        assert_eq!((partial.checked, partial.applicable), (2, 8));
        assert_eq!(partial.rules, Some(50));
        assert_eq!(partial.total, None);
        assert_eq!(partial.vision, Some(55));
        assert!(!partial.vision_complete);
        assert_eq!(score(&checks, true, false, 0, &policy).vision, None);
        assert_eq!(partial.unavailable, 4);
        assert_eq!(score(&checks, true, true, 2, &policy).total, None);

        let known = [
            check(Outcome::Pass),
            check(Outcome::Fail),
            check(Outcome::NotApplicable),
        ];
        let complete = score(&known, true, true, 2, &policy);
        assert_eq!(complete.total, Some(54));
        assert_eq!(complete.assessment, Assessment::Scored);
        assert_eq!(
            (
                complete.checked,
                complete.applicable,
                complete.not_applicable
            ),
            (2, 2, 1)
        );
        assert_eq!(score(&known, false, true, 2, &policy).total, None);
        assert_eq!(score(&known, true, false, 2, &policy).total, None);
        assert_eq!(
            score(&[check(Outcome::NotApplicable)], true, true, 0, &policy).assessment,
            Assessment::InsufficientEvidence
        );
        let mut rules_only = policy;
        rules_only.visual_weight = 0;
        assert_eq!(score(&known, true, false, 0, &rules_only).total, Some(50));
    }
}

use super::{Geometry, Layout, Slice, locate_region, rules::Finding, scoring::Candidate};
use crate::geometry::{Bounds, Point};
use rstar::{
    RTree,
    primitives::{GeomWithData, Rectangle},
};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::{BTreeMap, BTreeSet};

const MAX_PAIRS_CHECKED: usize = 100_000;
const MAX_OVERLAPS: usize = 128;

#[derive(Clone, Copy, Debug, Default, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum VisualClaim {
    TextBoundsOverlap,
    ViewportOverlap,
    #[default]
    Other,
}

pub struct Evidence {
    claim: VisualClaim,
    layout: String,
    bounds: Bounds,
    viewport: Option<String>,
    handles: [String; 2],
}

impl Evidence {
    pub fn supports(&self, candidate: &Candidate, slice: &Slice, region: Bounds) -> bool {
        self.claim == candidate.claim
            && candidate.category.supports(candidate.claim)
            && self.layout == slice.layout
            && (self.claim == VisualClaim::ViewportOverlap
                || slice.viewport.is_none()
                || self.viewport == slice.viewport)
            && region.contains(self.bounds)
    }

    pub fn finding(&self, candidate: &Candidate, slices: &[Slice]) -> Finding {
        let (reason, suggestion) = match self.claim {
            VisualClaim::TextBoundsOverlap => {
                ("两处可见文字的边界相交。", "调整文字的位置使边界分离。")
            }
            VisualClaim::ViewportOverlap => {
                ("两个矩形视口的边界区域相交。", "调整视口边界或位置。")
            }
            VisualClaim::Other => unreachable!("Unmeasurable claims have no evidence"),
        };
        Finding {
            category: candidate.category.label().to_owned(),
            source: "vision",
            layout: self.layout.clone(),
            handles: self.handles.to_vec(),
            reason: reason.to_owned(),
            suggestion: suggestion.to_owned(),
            location: Some(locate_region(
                &self.layout,
                self.bounds,
                self.viewport.as_deref(),
                slices,
            )),
            actual: json!({"verification":self.claim,"overlap_bounds":self.bounds}),
        }
    }
}

fn overlapping_regions(
    layout: &str,
    claim: VisualClaim,
    rectangles: &[(Bounds, &str, Option<&str>)],
) -> Vec<Evidence> {
    type SpatialIndex = RTree<GeomWithData<Rectangle<Point>, usize>>;
    let index = SpatialIndex::bulk_load(
        rectangles
            .iter()
            .enumerate()
            .map(|(i, item)| GeomWithData::new(Rectangle::from_aabb(item.0.envelope()), i))
            .collect(),
    );
    // Bound pair enumeration even on crowded drawings. Only observed intersections can corroborate a claim.
    let mut observed = BTreeSet::new();
    rectangles
        .iter()
        .enumerate()
        .flat_map(|(i, item)| {
            index
                .locate_in_envelope_intersecting(&item.0.envelope())
                .map(move |right| (i, right.data))
        })
        .take(MAX_PAIRS_CHECKED)
        .filter_map(|(i, j)| {
            let (a, left, viewport) = rectangles[i];
            let (b, right, other_viewport) = rectangles[j];
            if j <= i || left == right || viewport != other_viewport {
                return None;
            }
            let bounds = a.intersection(b).filter(|b| b.area() > 0.0)?;
            let handles = [left.min(right), left.max(right)];
            if !observed.insert((viewport, handles)) {
                return None;
            }
            Some(Evidence {
                claim,
                layout: layout.to_owned(),
                bounds,
                viewport: viewport.map(str::to_owned),
                handles: handles.map(str::to_owned),
            })
        })
        .take(MAX_OVERLAPS)
        .collect()
}

fn finite_rectangle(bounds: Bounds) -> bool {
    bounds.valid() && bounds.area().is_finite() && bounds.area() > 0.0
}

pub fn inspect(meta: &Layout, drawing: &Geometry, slices: &[Slice]) -> Vec<Evidence> {
    let flagged = |flag: &str| meta.flags.iter().any(|value| value == flag);
    let mut evidence = Vec::new();
    if !flagged("font_substitution_possible") {
        let text: Vec<_> = drawing
            .entities
            .iter()
            .filter_map(|entity| {
                if !entity.is_text()
                    || !finite_rectangle(entity.bounds)
                    || entity
                        .text
                        .as_ref()
                        .is_none_or(|text| text.trim().is_empty())
                {
                    return None;
                }
                let handle = entity
                    .handle
                    .as_deref()
                    .filter(|h| !h.is_empty())
                    .or(entity.root())?;
                Some((entity.bounds, handle, entity.viewport.as_deref()))
            })
            .collect();
        evidence.extend(overlapping_regions(
            &meta.layout,
            VisualClaim::TextBoundsOverlap,
            &text,
        ));
    }
    if !flagged("non_rectangular_viewport_clip") {
        let viewports: BTreeMap<_, _> = slices
            .iter()
            .filter(|slice| slice.layout == meta.layout)
            .filter_map(|slice| Some((slice.viewport.as_deref()?, slice.viewport_bounds?)))
            .filter(|(_, bounds)| finite_rectangle(*bounds))
            .collect();
        let rectangles: Vec<_> = viewports
            .iter()
            .map(|(&handle, &bounds)| (bounds, handle, None))
            .collect();
        evidence.extend(overlapping_regions(
            &meta.layout,
            VisualClaim::ViewportOverlap,
            &rectangles,
        ));
    }
    evidence
}

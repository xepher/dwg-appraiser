pub mod rules;
pub mod scoring;

use crate::geometry::{Affine, Bounds, Segment, inverse};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ENGINE_VERSION: &str = "phase2-2";

#[derive(Clone, Deserialize, Serialize)]
pub struct Asset {
    pub key: String,
    pub bytes: u64,
    pub sha256: String,
}

#[derive(Clone, Deserialize, Serialize)]
pub struct Slice {
    pub file: String,
    pub level: String,
    pub layout: String,
    pub width: u32,
    pub height: u32,
    pub asset: Asset,
    pub px_to_layout: Affine,
    pub viewport: Option<String>,
    pub viewport_bounds: Option<Bounds>,
    pub layout_to_model: Option<Affine>,
}

impl Slice {
    pub fn pixel_extent(&self) -> Bounds {
        Bounds([0.0, 0.0, f64::from(self.width), f64::from(self.height)])
    }
}

#[derive(Deserialize)]
pub struct Entity {
    pub kind: String,
    pub handle: Option<String>,
    pub root_handle: Option<String>,
    pub root_kind: Option<String>,
    pub viewport: Option<String>,
    pub bounds: Bounds,
    pub segments: Vec<Segment>,
    pub text: Option<String>,
}

impl Entity {
    pub fn is_text(&self) -> bool {
        matches!(self.kind.as_str(), "TEXT" | "MTEXT" | "ATTRIB" | "ATTDEF")
    }

    pub fn root(&self) -> Option<&str> {
        self.root_handle.as_deref().filter(|id| !id.is_empty())
    }

    pub fn stable_handle(&self) -> Option<String> {
        self.root().or(self.handle.as_deref()).map(str::to_owned)
    }
}

#[derive(Deserialize)]
pub struct BlockAttributes {
    #[serde(default)]
    pub block: String,
    pub handle: Option<String>,
    pub fields: BTreeMap<String, String>,
}

#[derive(Deserialize)]
pub struct Geometry {
    pub name: String,
    pub entities: Vec<Entity>,
    pub attributes: Vec<BlockAttributes>,
    pub inventory: BTreeMap<String, usize>,
}

#[derive(Deserialize)]
pub struct Metrics {
    pub frame_bounds: Option<Bounds>,
    pub paper_mm: Option<[f64; 2]>,
    pub layers: BTreeMap<String, u32>,
}

#[derive(Deserialize)]
pub struct Layout {
    pub layout: String,
    pub geometry: Asset,
    pub flags: Vec<String>,
    pub metrics: Metrics,
}

#[derive(Clone, Debug, Serialize)]
pub struct Location {
    pub slice_id: Option<usize>,
    pub pixel_bounds: Option<Bounds>,
    pub layout_bounds: Bounds,
    pub model_bounds: Option<Bounds>,
    pub viewport: Option<String>,
}

pub fn locate_region(
    layout: &str,
    region: Bounds,
    viewport: Option<&str>,
    slices: &[Slice],
) -> Location {
    // Give line and point evidence a visible border without changing its CAD coordinates.
    let preview = slices
        .iter()
        .enumerate()
        .filter_map(|(index, slice)| {
            if slice.layout != layout {
                return None;
            }
            let pixels = region.project(inverse(slice.px_to_layout)?)?;
            let extent = slice.pixel_extent();
            if !extent.expand(1e-6).contains(pixels) {
                return None;
            }
            let area = extent.project(slice.px_to_layout)?.area();
            let border = if pixels.width() < 4.0 || pixels.height() < 4.0 {
                4.0
            } else {
                0.0
            };
            Some((index, area, pixels.expand(border).intersection(extent)?))
        })
        .min_by(|a, b| a.1.total_cmp(&b.1).then(a.0.cmp(&b.0)));
    let model_bounds = if layout == "Model" {
        Some(region)
    } else {
        viewport.and_then(|handle| {
            slices
                .iter()
                .filter(|slice| slice.layout == layout && slice.viewport.as_deref() == Some(handle))
                .find_map(|slice| {
                    slice
                        .viewport_bounds
                        .filter(|extent| extent.contains(region))?;
                    region.project(slice.layout_to_model?)
                })
        })
    };
    Location {
        slice_id: preview.map(|x| x.0),
        pixel_bounds: preview.map(|x| x.2),
        layout_bounds: region,
        model_bounds,
        viewport: viewport.map(str::to_owned),
    }
}

pub fn locate_vision(slice_id: usize, bounds: Bounds, slices: &[Slice]) -> Option<Location> {
    let slice = slices.get(slice_id)?;
    if !bounds.valid() || bounds.area() <= 0.0 || !slice.pixel_extent().contains(bounds) {
        return None;
    }
    let layout_bounds = bounds.project(slice.px_to_layout)?;
    let mut location = locate_region(
        &slice.layout,
        layout_bounds,
        slice.viewport.as_deref(),
        slices,
    );
    location.slice_id = Some(slice_id);
    location.pixel_bounds = Some(bounds);
    Some(location)
}

pub mod rules;
pub mod scoring;
pub mod visual_evidence;

use crate::geometry::{Affine, Bounds, Segment, inverse};
use serde::{Deserialize, Deserializer, Serialize, de};
use std::{collections::BTreeMap, fmt, marker::PhantomData};

pub const ENGINE_VERSION: &str = "phase2-4";
const MAX_LAYOUT_ENTITIES: usize = 200_000;
const MAX_LAYOUT_SEGMENTS: usize = 6_000_000;
const MAX_ENTITY_SEGMENTS: usize = 200_000;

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
    #[serde(deserialize_with = "limited_segments")]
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
    #[serde(deserialize_with = "limited_entities")]
    pub entities: Vec<Entity>,
    pub attributes: Vec<BlockAttributes>,
    pub inventory: BTreeMap<String, usize>,
}

fn limited_segments<'de, D: Deserializer<'de>>(input: D) -> Result<Vec<Segment>, D::Error> {
    limited_vec(input, MAX_ENTITY_SEGMENTS, |_| true)
}

fn limited_entities<'de, D: Deserializer<'de>>(input: D) -> Result<Vec<Entity>, D::Error> {
    let mut segments = 0;
    limited_vec(input, MAX_LAYOUT_ENTITIES, |entity: &Entity| {
        segments += entity.segments.len();
        segments <= MAX_LAYOUT_SEGMENTS
    })
}

fn limited_vec<'de, D, T>(
    input: D,
    max_entries: usize,
    allow: impl FnMut(&T) -> bool,
) -> Result<Vec<T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    struct GeometrySequence<T, F> {
        max_entries: usize,
        allow: F,
        entry: PhantomData<T>,
    }

    impl<'de, T: Deserialize<'de>, F: FnMut(&T) -> bool> de::Visitor<'de> for GeometrySequence<T, F> {
        type Value = Vec<T>;

        fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
            formatter.write_str("a geometry sequence within the entity and segment limits")
        }

        fn visit_seq<S: de::SeqAccess<'de>>(mut self, mut seq: S) -> Result<Self::Value, S::Error> {
            let mut entries = Vec::new();
            while let Some(value) = seq.next_element()? {
                if entries.len() == self.max_entries || !(self.allow)(&value) {
                    return Err(de::Error::custom(
                        "Stored geometry exceeds its entity or segment limit",
                    ));
                }
                entries.push(value);
            }
            Ok(entries)
        }
    }

    input.deserialize_seq(GeometrySequence {
        max_entries,
        allow,
        entry: PhantomData,
    })
}

#[cfg(test)]
#[test]
fn geometry_sequences_enforce_entry_and_aggregate_limits() {
    let mut input = serde_json::Deserializer::from_str("[1,2,3]");
    assert!(limited_vec(&mut input, 2, |_: &usize| true).is_err());
    let mut input = serde_json::Deserializer::from_str("[1,2,3]");
    let mut total = 0;
    assert!(
        limited_vec(&mut input, 4, |value: &usize| {
            total += value;
            total <= 5
        })
        .is_err()
    );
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

impl Layout {
    pub fn geometry_incomplete(&self) -> bool {
        self.flags.iter().any(|flag| {
            matches!(
                flag.as_str(),
                "unsupported_viewports" | "ambiguous_sheet_viewport" | "external_or_proxy_graphics"
            )
        })
    }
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

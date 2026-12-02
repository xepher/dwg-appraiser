use anyhow::{Context, Result, ensure};
use dwg_appraiser_core::{
    geometry::{Affine, Bounds, Point, Segment, inverse},
    review::{ENGINE_VERSION, Geometry, Layout, Slice, rules},
};
use flate2::read::MultiGzDecoder;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    cmp::Ordering,
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::{BufReader, Read, stdout},
    path::{Path, PathBuf},
};

const MAX_BYTES: u64 = 768 * 1024 * 1024;
const MATCH_DETAILS: usize = 128;
type Hash = [u8; 32];
type Inventory = BTreeMap<Hash, Occurrences>;

#[derive(Deserialize)]
struct Request {
    policy: rules::Policy,
    before: Snapshot,
    after: Snapshot,
}

#[derive(Deserialize)]
struct Snapshot {
    layout: Layout,
    geometry_file: PathBuf,
    whole_slice: Slice,
}

#[derive(Deserialize)]
struct Marks {
    entities: Vec<Shape>,
    attributes: Vec<Attributes>,
    #[serde(default)]
    viewports: Vec<Projection>,
}

#[derive(Deserialize, Serialize)]
struct Projection {
    #[serde(skip_serializing)]
    handle: String,
    bounds: Bounds,
    model_to_layout: Affine,
    rectangular_clip: bool,
}

#[derive(Deserialize, Serialize)]
struct Shape {
    #[serde(skip_serializing)]
    handle: Option<String>,
    #[serde(skip_serializing)]
    root_handle: Option<String>,
    #[serde(skip_serializing)]
    viewport: Option<String>,
    kind: String,
    root_kind: Option<String>,
    layer: String,
    bounds: Bounds,
    segments: Vec<Segment>,
    closed: bool,
    text: Option<String>,
    text_height: Option<f64>,
    text_style: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct Attributes {
    block: String,
    fields: BTreeMap<String, String>,
}

struct Occurrences {
    count: usize,
    kind: String,
    layer: String,
    handle: Option<String>,
    scope: Option<Hash>,
    anchor: bool,
}

struct Inspection {
    rules: rules::RuleResult,
    entities: Inventory,
    projections: BTreeMap<Hash, String>,
}

fn read_json<T: DeserializeOwned>(path: &Path, limit: u64) -> Result<T> {
    let file = File::open(path)?;
    ensure!(
        file.metadata()?.len() <= limit,
        "Phase 3 input is too large"
    );
    let input: Box<dyn Read> = if path.extension().is_some_and(|ext| ext == "gz") {
        Box::new(MultiGzDecoder::new(file))
    } else {
        Box::new(file)
    };
    let mut input = input.take(limit + 1);
    let value = serde_json::from_reader(BufReader::with_capacity(256 * 1024, &mut input))
        .context("Invalid Phase 3 CAD snapshot")?;
    ensure!(input.limit() > 0, "Decoded Phase 3 input is too large");
    Ok(value)
}

fn digest(item: &impl Serialize) -> Result<Hash> {
    Ok(Sha256::digest(serde_json::to_vec(item)?).into())
}

fn point_order(a: &Point, b: &Point) -> Ordering {
    a[0].total_cmp(&b[0]).then(a[1].total_cmp(&b[1]))
}

fn normalize<'a>(values: impl Iterator<Item = &'a mut f64>) {
    for value in values {
        if *value == 0.0 {
            *value = 0.0;
        }
    }
}

fn projection_hashes(views: Vec<Projection>) -> Result<BTreeMap<Hash, String>> {
    let mut keys = BTreeMap::new();
    let mut handles = BTreeSet::new();
    for mut view in views {
        ensure!(
            view.bounds.valid()
                && view.bounds.area() > 0.0
                && view.rectangular_clip
                && inverse(view.model_to_layout).is_some()
                && handles.insert(view.handle.clone()),
            "Expected unique rectangular viewports with a reversible transform"
        );
        normalize(
            view.bounds
                .0
                .iter_mut()
                .chain(view.model_to_layout.iter_mut()),
        );
        ensure!(
            keys.insert(digest(&view)?, view.handle).is_none(),
            "Coincident viewports have ambiguous identity"
        );
    }
    Ok(keys)
}

fn inventory(marks: Marks, projections: &BTreeMap<Hash, String>) -> Result<Inventory> {
    let mut result = BTreeMap::<_, Occurrences>::new();
    let view_by_handle: BTreeMap<_, _> = projections
        .iter()
        .map(|(key, handle)| (handle, *key))
        .collect();
    for mut item in marks.entities {
        let scope = item
            .viewport
            .as_ref()
            .map(|handle| {
                view_by_handle
                    .get(handle)
                    .copied()
                    .context("An entity refers to an unverified viewport")
            })
            .transpose()?;
        normalize(
            item.bounds
                .0
                .iter_mut()
                .chain(item.segments.iter_mut().flatten().flatten()),
        );
        for segment in &mut item.segments {
            if point_order(&segment[0], &segment[1]).is_gt() {
                segment.swap(0, 1);
            }
        }
        item.segments.sort_unstable_by(|a, b| {
            point_order(&a[0], &b[0]).then_with(|| point_order(&a[1], &b[1]))
        });
        let key = digest(&(scope, &item))?;
        let anchor = !item.segments.is_empty()
            && matches!(
                item.kind.as_str(),
                "LINE" | "LWPOLYLINE" | "POLYLINE" | "CIRCLE" | "ARC" | "SPLINE" | "ELLIPSE"
            )
            && !matches!(
                item.root_kind.as_deref(),
                Some("LEADER" | "MLEADER" | "MULTILEADER")
            );
        result
            .entry(key)
            .and_modify(|entry| entry.count += 1)
            .or_insert(Occurrences {
                count: 1,
                handle: item
                    .handle
                    .or(item.root_handle)
                    .filter(|value| !value.is_empty()),
                kind: item.kind,
                layer: item.layer,
                scope,
                anchor,
            });
    }
    for item in marks.attributes {
        let key = digest(&("block_attributes", &item))?;
        result
            .entry(key)
            .and_modify(|entry| entry.count += 1)
            .or_insert(Occurrences {
                count: 1,
                kind: "block_attributes".to_owned(),
                layer: String::new(),
                handle: None,
                scope: None,
                anchor: false,
            });
    }
    Ok(result)
}

fn inspect(snapshot: &Snapshot, policy: &rules::Policy) -> Result<Inspection> {
    let geometry: Geometry = read_json(&snapshot.geometry_file, MAX_BYTES)?;
    ensure!(
        snapshot.layout.layout == geometry.name
            && snapshot.layout.flags.is_empty()
            && snapshot.whole_slice.layout == geometry.name
            && snapshot.whole_slice.level == "whole"
            && geometry.entities.iter().all(|item| item.bounds.valid()),
        "Expected complete layout geometry and its whole-sheet slice"
    );
    let rules = rules::inspect(
        &snapshot.layout,
        &geometry,
        policy,
        std::slice::from_ref(&snapshot.whole_slice),
    );
    drop(geometry);
    let mut marks: Marks = read_json(&snapshot.geometry_file, MAX_BYTES)?;
    let projections = projection_hashes(std::mem::take(&mut marks.viewports))?;
    let entities = inventory(marks, &projections)?;
    Ok(Inspection {
        rules,
        projections,
        entities,
    })
}

fn compare(before: &Inspection, after: &Inspection) -> Value {
    let keys: BTreeSet<_> = before
        .entities
        .keys()
        .chain(after.entities.keys())
        .collect();
    let mut changes = BTreeMap::<_, [usize; 2]>::new();
    let mut anchors = BTreeSet::new();
    let mut matches = Vec::new();
    let mut matched = 0;
    let mut unique = 0;
    for key in keys {
        let old = before.entities.get(key);
        let new = after.entities.get(key);
        let removed = old.map_or(0, |entry| entry.count);
        let added = new.map_or(0, |entry| entry.count);
        matched += removed.min(added);
        if let (Some(a), Some(b)) = (old, new) {
            if a.anchor {
                anchors.insert(a.scope);
            }
            if a.count == 1
                && b.count == 1
                && let (Some(a_id), Some(b_id)) = (&a.handle, &b.handle)
            {
                unique += 1;
                if matches.len() < MATCH_DETAILS {
                    matches.push(
                        json!({"before":a_id,"after":b_id,"kind":a.kind,"layer":a.layer,
                        "view_before":a.scope.and_then(|view| before.projections.get(&view)),
                        "view_after":b.scope.and_then(|view| after.projections.get(&view))}),
                    );
                }
            }
        }
        if added != removed
            && let Some(entry) = old.or(new)
        {
            let totals = changes.entry((&entry.kind, &entry.layer)).or_default();
            totals[0] += removed.saturating_sub(added);
            totals[1] += added.saturating_sub(removed);
        }
    }
    let changes: Vec<_> = changes.into_iter().map(|((kind, layer), [removed, added])| {
        json!({"kind":kind,"layer":layer,"removed":removed,"added":added})
    }).collect();
    let same_projections = before.projections.keys().eq(after.projections.keys());
    let stable = same_projections
        && if before.projections.is_empty() {
            anchors.contains(&None)
        } else {
            before
                .projections
                .keys()
                .all(|key| anchors.contains(&Some(*key)))
        };
    let views: Vec<_> = before
        .projections
        .iter()
        .filter_map(|(key, old)| {
            after
                .projections
                .get(key)
                .map(|new| json!({"before":old,"after":new}))
        })
        .collect();
    json!({"changes":changes,"stable":stable,"viewports":views,"matched_entities":matched,
        "unique_matches":unique,"correspondences":matches})
}

fn main() -> Result<()> {
    let request_path = std::env::args_os()
        .nth(1)
        .context("Usage: phase3-compare <request.json>")?;
    let request: Request = read_json(Path::new(&request_path), 16 * 1024 * 1024)?;
    request.policy.validate()?;
    ensure!(
        request.before.layout.layout == request.after.layout.layout,
        "Revision layout names differ"
    );
    let before = inspect(&request.before, &request.policy)?;
    let after = inspect(&request.after, &request.policy)?;
    let comparison = compare(&before, &after);
    serde_json::to_writer(
        stdout().lock(),
        &json!({"engine_version":ENGINE_VERSION,"changes":comparison["changes"],
        "comparison":comparison,"before":{"checks":before.rules.checks,"findings":before.rules.findings},
        "after":{"checks":after.rules.checks,"findings":after.rules.findings}}),
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn drawing(handle: &str, view: &str, offset: f64, copies: usize) -> Inspection {
        let item = json!({"kind":"LINE","layer":"OUTLINE","closed":false,"bounds":[0,0,3,0],
                          "segments":[[[3,0],[0,0]]],"handle":handle,"viewport":view});
        let mut marks: Marks = serde_json::from_value(json!({"entities":vec![item;copies],"attributes":[],
            "viewports":[{"handle":view,"bounds":[0,0,20,20],"model_to_layout":[1,0,offset,0,1,0],"rectangular_clip":true}]})).unwrap();
        let projections = projection_hashes(std::mem::take(&mut marks.viewports)).unwrap();
        let entities = inventory(marks, &projections).unwrap();
        Inspection {
            rules: rules::RuleResult {
                checks: vec![],
                findings: vec![],
            },
            entities,
            projections,
        }
    }

    #[test]
    fn matches_renumbered_entities_only_in_the_same_projection() {
        let old = drawing("A1", "V1", 0.0, 1);
        let good = compare(&old, &drawing("B2", "V2", 0.0, 1));
        assert_eq!(good["stable"], true);
        assert_eq!(good["correspondences"][0]["before"], "A1");
        assert_eq!(good["correspondences"][0]["after"], "B2");
        let duplicate = compare(&old, &drawing("B2", "V2", 0.0, 2));
        assert_eq!(duplicate["unique_matches"], 0);
        assert_eq!(duplicate["matched_entities"], 1);
        let shifted = compare(&old, &drawing("B2", "V2", 2.0, 1));
        assert_eq!(shifted["stable"], false);
        assert_eq!(shifted["matched_entities"], 0);
    }
}

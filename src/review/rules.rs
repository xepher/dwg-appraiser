use super::{BlockAttributes, Geometry, Layout, Slice, locate_region};
use crate::geometry::{
    Bounds, Point, Segment, interior_intersection, proper_crossing, segment_bounds,
};
use anyhow::{Result, ensure};
use rstar::{
    AABB, RTree,
    primitives::{GeomWithData, Rectangle},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeSet;

const MAX_EVIDENCE: usize = 40;
const LEADERS: [&str; 3] = ["LEADER", "MLEADER", "MULTILEADER"];
type Index = RTree<GeomWithData<Rectangle<Point>, usize>>;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    pub version: String,
    pub paper_sizes_mm: Vec<[f64; 2]>,
    pub scales: Vec<f64>,
    pub required_layers: Vec<String>,
    pub required_title_fields: Vec<String>,
    #[serde(default)]
    pub title_block_names: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub model_space_exempt_rules: Vec<String>,
    pub max_text_overlaps: usize,
    pub max_leader_crossings: usize,
    pub max_outside_frame: usize,
    pub visual_weight: u8,
    pub visual_points_per_finding: u8,
}

impl Policy {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            !self.version.trim().is_empty() && self.version.len() <= 80,
            "Invalid rules version"
        );
        ensure!(
            self.paper_sizes_mm
                .iter()
                .flatten()
                .chain(&self.scales)
                .all(|n| n.is_finite() && *n > 0.0),
            "Paper dimensions and scales must be positive"
        );
        ensure!(
            self.visual_weight <= 50 && (1..=100).contains(&self.visual_points_per_finding),
            "Invalid visual score weights"
        );
        ensure!(
            self.required_layers
                .iter()
                .chain(&self.required_title_fields)
                .chain(&self.title_block_names)
                .all(|s| !s.trim().is_empty()),
            "Blank layer, title block or title field"
        );
        ensure!(
            self.model_space_exempt_rules.iter().all(|id| {
                [FRAME, PAPER, SCALE, LAYERS, TITLE, OUTSIDE]
                    .iter()
                    .any(|rule| rule.id == id)
            }),
            "Model space exemptions must name structural, layer, title or frame-boundary rules"
        );
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Pass,
    Fail,
    Unavailable,
    NotConfigured,
    NotApplicable,
}

#[derive(Serialize)]
pub struct Check {
    pub rule: &'static str,
    pub layout: String,
    pub weight: u8,
    pub outcome: Outcome,
    pub actual: Value,
    pub expected: Value,
    pub detail: &'static str,
}

#[derive(Serialize)]
pub struct Finding {
    pub category: String,
    pub source: &'static str,
    pub layout: String,
    pub handles: Vec<String>,
    pub reason: String,
    pub suggestion: String,
    pub location: Option<super::Location>,
    pub actual: Value,
}

struct Evidence {
    area: Bounds,
    viewport: Option<String>,
    handles: Vec<String>,
}

struct Count {
    value: usize,
    evidence: Vec<Evidence>,
}

impl Count {
    fn new() -> Self {
        Self {
            value: 0,
            evidence: Vec::new(),
        }
    }
    fn push(
        &mut self,
        area: Bounds,
        viewport: Option<String>,
        handles: impl IntoIterator<Item = String>,
    ) {
        self.value += 1;
        if self.evidence.len() < MAX_EVIDENCE {
            let handles = handles
                .into_iter()
                .collect::<BTreeSet<_>>()
                .into_iter()
                .collect();
            self.evidence.push(Evidence {
                area,
                viewport,
                handles,
            });
        }
    }
}

pub struct RuleResult {
    pub checks: Vec<Check>,
    pub findings: Vec<Finding>,
}

impl RuleResult {
    fn add(
        &mut self,
        layout: &str,
        rule: Rule,
        outcome: Outcome,
        values: (Value, Value),
        evidence: Vec<Evidence>,
        slices: &[Slice],
    ) {
        let (actual, expected) = values;
        self.checks.push(Check {
            rule: rule.id,
            layout: layout.to_owned(),
            weight: rule.weight,
            outcome,
            actual: actual.clone(),
            expected,
            detail: rule.detail,
        });
        if outcome != Outcome::Fail {
            return;
        }
        let finding = |location, handles| Finding {
            category: rule.id.to_owned(),
            source: "rule",
            layout: layout.to_owned(),
            handles,
            reason: rule.detail.to_owned(),
            suggestion: rule.suggestion.to_owned(),
            location,
            actual: actual.clone(),
        };
        if evidence.is_empty() {
            self.findings.push(finding(None, Vec::new()));
        } else {
            self.findings.extend(evidence.into_iter().map(|item| {
                let location = locate_region(layout, item.area, item.viewport.as_deref(), slices);
                finding(Some(location), item.handles)
            }));
        }
    }
}

#[derive(Clone, Copy)]
struct Rule {
    id: &'static str,
    weight: u8,
    detail: &'static str,
    suggestion: &'static str,
}

const FRAME: Rule = Rule {
    id: "frame",
    weight: 10,
    detail: "矩形图框可识别性",
    suggestion: "核对图框所在布局和框线。",
};
const PAPER: Rule = Rule {
    id: "paper",
    weight: 15,
    detail: "图幅与规则允许的纸张尺寸对比",
    suggestion: "改用允许的图幅并检查打印设置。",
};
const SCALE: Rule = Rule {
    id: "scale",
    weight: 10,
    detail: "图面标出的比例与规则对比",
    suggestion: "核对视图比例以及图面比例说明。",
};
const LAYERS: Rule = Rule {
    id: "layers",
    weight: 10,
    detail: "所需图层是否有可见图元",
    suggestion: "将对应内容放入规定图层并检查其可见性。",
};
const TITLE: Rule = Rule {
    id: "title",
    weight: 10,
    detail: "标题栏块的必填属性",
    suggestion: "补齐标题栏块内的必填字段。",
};
const TEXT: Rule = Rule {
    id: "text_overlap",
    weight: 20,
    detail: "可见线段进入文本边界内部",
    suggestion: "移动文字或调整线段，留出标注间隙。",
};
const LEADER: Rule = Rule {
    id: "leader_crossing",
    weight: 10,
    detail: "不同引线线段在内部相交",
    suggestion: "重排引线路径，避免相互交叉。",
};
const OUTSIDE: Rule = Rule {
    id: "outside_frame",
    weight: 15,
    detail: "可见图元超出识别出的图框",
    suggestion: "将图元移入图框，或调整出图窗口。",
};

fn known(passed: bool) -> Outcome {
    if passed { Outcome::Pass } else { Outcome::Fail }
}

fn valid_frame(metrics: &super::Metrics) -> Option<Bounds> {
    metrics
        .frame_bounds
        .filter(|bounds| bounds.valid() && bounds.area().is_finite() && bounds.area() > 0.0)
}

fn frame_evidence(meta: &Layout) -> Vec<Evidence> {
    valid_frame(&meta.metrics)
        .into_iter()
        .map(|area| Evidence {
            area,
            viewport: None,
            handles: vec![],
        })
        .collect()
}

fn declared_scale(text: &str) -> Option<f64> {
    let text = text.to_ascii_uppercase();
    let (_, value) = text
        .split_once("SCALE")
        .or_else(|| text.split_once("比例"))?;
    let value = value.trim_start_matches(|c: char| c.is_whitespace() || c == ':' || c == '：');
    let (a, b) = value.split_once(':').or_else(|| value.split_once('：'))?;
    let numerator = a.trim().parse::<f64>().ok()?;
    let denominator = b
        .trim_start()
        .split(|c: char| !c.is_ascii_digit() && c != '.')
        .next()?
        .parse::<f64>()
        .ok()?;
    let ratio = numerator / denominator;
    (ratio.is_finite() && ratio > 0.0).then_some(ratio)
}

fn has_title_value(block: &BlockAttributes, tag: &str) -> bool {
    block
        .fields
        .iter()
        .any(|(key, value)| key.eq_ignore_ascii_case(tag) && !value.trim().is_empty())
}

fn structural(
    meta: &Layout,
    drawing: &Geometry,
    policy: &Policy,
    slices: &[Slice],
    result: &mut RuleResult,
    incomplete: bool,
) {
    let frame_bounds = valid_frame(&meta.metrics);
    let frame = if frame_bounds.is_some() {
        Outcome::Pass
    } else {
        Outcome::Unavailable
    };
    result.add(
        &meta.layout,
        FRAME,
        frame,
        (json!(frame_bounds), json!("rectangle")),
        frame_evidence(meta),
        slices,
    );
    let paper_ok = |[w, h]: [f64; 2]| {
        policy.paper_sizes_mm.iter().any(|[a, b]| {
            (w - a).abs() <= 2.0 && (h - b).abs() <= 2.0
                || (w - b).abs() <= 2.0 && (h - a).abs() <= 2.0
        })
    };
    let paper_size = meta
        .metrics
        .paper_mm
        .filter(|size| size.iter().all(|value| value.is_finite() && *value > 0.0));
    let paper = if policy.paper_sizes_mm.is_empty() {
        Outcome::NotConfigured
    } else {
        paper_size.map_or(Outcome::Unavailable, |size| known(paper_ok(size)))
    };
    result.add(
        &meta.layout,
        PAPER,
        paper,
        (json!(paper_size), json!(policy.paper_sizes_mm)),
        frame_evidence(meta),
        slices,
    );
    let scales: Vec<_> = drawing
        .entities
        .iter()
        .filter_map(|e| Some((e, declared_scale(e.text.as_deref()?)?)))
        .collect();
    let bad: Vec<_> = scales
        .iter()
        .filter(|(_, ratio)| !policy.scales.iter().any(|p| (*ratio - p).abs() <= p * 0.01))
        .collect();
    let scale = if policy.scales.is_empty() {
        Outcome::NotConfigured
    } else if scales.is_empty() || (incomplete && bad.is_empty()) {
        Outcome::Unavailable
    } else {
        known(bad.is_empty())
    };
    let scale_evidence = bad
        .iter()
        .take(MAX_EVIDENCE)
        .map(|(e, _)| Evidence {
            area: e.bounds,
            viewport: e.viewport.clone(),
            handles: e.stable_handle().into_iter().collect(),
        })
        .collect();
    result.add(
        &meta.layout,
        SCALE,
        scale,
        (
            json!(scales.iter().map(|(_, r)| r).collect::<Vec<_>>()),
            json!(policy.scales),
        ),
        scale_evidence,
        slices,
    );

    let missing_layers: Vec<_> = policy
        .required_layers
        .iter()
        .filter(|name| {
            !meta
                .metrics
                .layers
                .iter()
                .any(|(layer, count)| *count > 0 && layer.eq_ignore_ascii_case(name))
        })
        .collect();
    let layers = if policy.required_layers.is_empty() {
        Outcome::NotConfigured
    } else if incomplete && !missing_layers.is_empty() {
        Outcome::Unavailable
    } else {
        known(missing_layers.is_empty())
    };
    result.add(
        &meta.layout,
        LAYERS,
        layers,
        (
            json!({"missing":missing_layers}),
            json!(policy.required_layers),
        ),
        vec![],
        slices,
    );
    let required = &policy.required_title_fields;
    let title_blocks: Vec<_> = if policy.title_block_names.is_empty() {
        drawing
            .attributes
            .iter()
            .max_by_key(|block| {
                required
                    .iter()
                    .filter(|tag| has_title_value(block, tag))
                    .count()
            })
            .into_iter()
            .collect()
    } else {
        drawing
            .attributes
            .iter()
            .filter(|block| {
                policy
                    .title_block_names
                    .iter()
                    .any(|name| block.block.eq_ignore_ascii_case(name))
            })
            .collect()
    };
    let missing_fields: Vec<_> = required
        .iter()
        .filter(|tag| !title_blocks.iter().any(|block| has_title_value(block, tag)))
        .collect();
    let title = if required.is_empty() {
        Outcome::NotConfigured
    } else if incomplete && !missing_fields.is_empty() {
        Outcome::Unavailable
    } else {
        known(missing_fields.is_empty())
    };
    let title_evidence = title_blocks
        .into_iter()
        .filter_map(|block| {
            let handle = block.handle.as_ref()?;
            let area = drawing
                .entities
                .iter()
                .filter(|e| e.root() == Some(handle))
                .map(|e| e.bounds)
                .reduce(Bounds::union)?;
            Some(Evidence {
                area,
                viewport: None,
                handles: vec![handle.clone()],
            })
        })
        .take(MAX_EVIDENCE)
        .collect();
    result.add(
        &meta.layout,
        TITLE,
        title,
        (json!({"missing":missing_fields}), json!(required)),
        title_evidence,
        slices,
    );
}

fn geometry_counts(
    drawing: &Geometry,
    frame: Option<Bounds>,
) -> (Count, Option<Count>, Option<Count>) {
    let entities = &drawing.entities;
    let index: Index = RTree::bulk_load(
        entities
            .iter()
            .enumerate()
            .filter(|(_, e)| !e.is_text() && !e.segments.is_empty() && e.bounds.valid())
            .map(|(i, e)| GeomWithData::new(Rectangle::from_aabb(e.bounds.envelope()), i))
            .collect(),
    );
    let mut text = Count::new();
    let mut outside = frame.map(|_| Count::new());
    let mut leader_segments = Vec::new();
    for (i, e) in entities
        .iter()
        .enumerate()
        .filter(|(_, e)| e.bounds.valid())
    {
        if e.is_text() {
            let obstruction = index
                .locate_in_envelope_intersecting(&e.bounds.envelope())
                .find(|entry| {
                    let other = &entities[entry.data];
                    let same_root = e.root().is_some()
                        && e.root() == other.root()
                        && e.viewport == other.viewport;
                    !same_root
                        && other
                            .segments
                            .iter()
                            .any(|s| interior_intersection(e.bounds, *s))
                });
            if let Some(hit) = obstruction {
                text.push(
                    e.bounds,
                    e.viewport.clone(),
                    e.stable_handle()
                        .into_iter()
                        .chain(entities[hit.data].stable_handle()),
                );
            }
        }
        if let (Some(border), Some(count)) = (frame, &mut outside) {
            let tolerance = border.width().max(border.height()) * 1e-5;
            if !border.expand(tolerance).contains(e.bounds) {
                count.push(e.bounds, e.viewport.clone(), e.stable_handle());
            }
        }
        if LEADERS.contains(&e.kind.as_str())
            || e.root_kind.as_deref().is_some_and(|k| LEADERS.contains(&k))
        {
            leader_segments.extend(e.segments.iter().map(|s| (i, *s)));
        }
    }
    let legacy = !entities.iter().any(|e| e.root_kind.is_some());
    let leads_expected = LEADERS.iter().any(|k| drawing.inventory.contains_key(*k));
    let leader = if leader_segments.is_empty() && (legacy || leads_expected) {
        None
    } else {
        Some(leader_count(entities, &leader_segments))
    };
    (text, leader, outside)
}

fn leader_count(entities: &[super::Entity], segments: &[(usize, Segment)]) -> Count {
    let index: Index = RTree::bulk_load(
        segments
            .iter()
            .enumerate()
            .map(|(i, (_, s))| {
                GeomWithData::new(Rectangle::from_aabb(segment_bounds(*s).envelope()), i)
            })
            .collect(),
    );
    let mut output = Count::new();
    let mut pairs = BTreeSet::new();
    for (i, (a, s)) in segments.iter().enumerate() {
        let e = &entities[*a];
        let envelope: AABB<Point> = segment_bounds(*s).envelope();
        for hit in index
            .locate_in_envelope_intersecting(&envelope)
            .filter(|hit| hit.data > i)
        {
            let (b, t) = segments[hit.data];
            let other = &entities[b];
            if *a == b
                || e.viewport != other.viewport
                || e.root().is_some() && e.root() == other.root()
            {
                continue;
            }
            let Some([x, y]) = proper_crossing(*s, t) else {
                continue;
            };
            let left = e.stable_handle().unwrap_or_else(|| a.to_string());
            let right = other.stable_handle().unwrap_or_else(|| b.to_string());
            let pair = if left < right {
                (left, right)
            } else {
                (right, left)
            };
            if pairs.insert((e.viewport.clone(), pair)) {
                output.push(
                    Bounds([x, y, x, y]),
                    e.viewport.clone(),
                    e.stable_handle().into_iter().chain(other.stable_handle()),
                );
            }
        }
    }
    output
}

pub fn inspect(meta: &Layout, drawing: &Geometry, policy: &Policy, slices: &[Slice]) -> RuleResult {
    let mut result = RuleResult {
        checks: vec![],
        findings: vec![],
    };
    let incomplete = meta.geometry_incomplete();
    structural(meta, drawing, policy, slices, &mut result, incomplete);
    let (text, leader, outside) = geometry_counts(drawing, valid_frame(&meta.metrics));
    for (rule, count, limit) in [
        (TEXT, Some(text), policy.max_text_overlaps),
        (LEADER, leader, policy.max_leader_crossings),
        (OUTSIDE, outside, policy.max_outside_frame),
    ] {
        let measurement = count.as_ref().map(|n| n.value);
        let outcome = match measurement {
            Some(n) if n > limit => Outcome::Fail,
            Some(_) if !incomplete => Outcome::Pass,
            _ => Outcome::Unavailable,
        };
        result.add(
            &meta.layout,
            rule,
            outcome,
            (json!(measurement), json!({"maximum":limit})),
            count.map_or_else(Vec::new, |n| n.evidence),
            slices,
        );
    }
    if meta.layout == "Model" {
        let exempt = |rule: &str| policy.model_space_exempt_rules.iter().any(|id| id == rule);
        for check in result.checks.iter_mut().filter(|check| exempt(check.rule)) {
            check.outcome = Outcome::NotApplicable;
            check.detail = "客户策略明确豁免模型空间的此项检查";
        }
        result.findings.retain(|finding| !exempt(&finding.category));
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::review::Entity;

    fn entity(
        kind: &str,
        id: &str,
        viewport: Option<&str>,
        area: [f64; 4],
        segments: Vec<Segment>,
    ) -> Entity {
        Entity {
            kind: kind.to_owned(),
            handle: None,
            root_kind: Some(kind.to_owned()),
            root_handle: Some(id.to_owned()),
            viewport: viewport.map(str::to_owned),
            bounds: Bounds(area),
            segments,
            text: None,
        }
    }

    #[test]
    fn configured_exemptions_only_remove_model_space_checks() {
        let mut policy: Policy =
            serde_json::from_str(include_str!("../../phase2/pilot-rules.json")).unwrap();
        policy.required_layers = vec!["OUTLINE".into()];
        policy.required_title_fields = vec!["NUMBER".into()];
        policy.model_space_exempt_rules = vec![
            "frame".into(),
            "paper".into(),
            "scale".into(),
            "outside_frame".into(),
        ];
        policy.validate().unwrap();
        let drawing: Geometry = serde_json::from_value(json!({
            "name":"Model", "entities":[], "inventory":{}, "attributes":[]
        }))
        .unwrap();
        let mut layout: Layout = serde_json::from_value(json!({
            "layout":"Model", "geometry":{"key":"x","sha256":"x","bytes":1},
            "flags":["unsupported_viewports"],
            "metrics":{"layers":{"OUTLINE":0},"frame_bounds":[0,0,10,0],"paper_mm":[0,297]}
        }))
        .unwrap();
        let model = inspect(&layout, &drawing, &policy, &[]);
        assert_eq!(
            model
                .checks
                .iter()
                .filter(|c| c.outcome == Outcome::NotApplicable)
                .count(),
            4
        );
        layout.layout = "Sheet".into();
        let sheet = inspect(&layout, &drawing, &policy, &[]);
        for name in ["frame", "paper", "layers", "title", "outside_frame"] {
            assert_eq!(
                sheet
                    .checks
                    .iter()
                    .find(|check| check.rule == name)
                    .unwrap()
                    .outcome,
                Outcome::Unavailable
            );
        }
        assert!(sheet.findings.is_empty());
        policy.model_space_exempt_rules.push("text_overlap".into());
        assert!(policy.validate().is_err());
    }

    #[test]
    fn configured_title_blocks_supply_fields_without_using_unrelated_attributes() {
        let mut policy: Policy =
            serde_json::from_str(include_str!("../../phase2/pilot-rules.json")).unwrap();
        policy.required_title_fields = vec!["number".into(), "revision".into()];
        let drawing: Geometry = serde_json::from_value(json!({
            "name":"Sheet", "entities":[], "inventory":{}, "attributes":[
                {"block":"TITLE_A","fields":{"NUMBER":"A-1","REVISION":" "}},
                {"block":"Title_B","fields":{"REVISION":"01"}},
                {"block":"notes","fields":{"REVISION":"02"}}
            ]
        }))
        .unwrap();
        let layout: Layout = serde_json::from_value(json!({
            "layout":"Sheet", "geometry":{"key":"x","sha256":"x","bytes":1},
            "flags":[], "metrics":{"layers":{}}
        }))
        .unwrap();
        let outcome = |policy: &Policy| {
            inspect(&layout, &drawing, policy, &[])
                .checks
                .into_iter()
                .find(|check| check.rule == TITLE.id)
                .unwrap()
                .outcome
        };
        assert!(outcome(&policy) == Outcome::Fail);
        policy.title_block_names.push("title_a".into());
        assert!(outcome(&policy) == Outcome::Fail);
        policy.title_block_names.push("title_b".into());
        assert!(outcome(&policy) == Outcome::Pass);
    }

    #[test]
    fn measures_distinct_crossings_obstructions_and_outside_entities() {
        let a = [[0.0, 0.0], [8.0, 8.0]];
        let b = [[0.0, 8.0], [8.0, 0.0]];
        let drawing = Geometry {
            name: "Model".into(),
            attributes: vec![],
            inventory: Default::default(),
            entities: vec![
                entity("TEXT", "1", None, [3.0, 3.0, 5.0, 5.0], vec![]),
                entity("LEADER", "2", None, [0.0, 0.0, 8.0, 8.0], vec![a, a]),
                entity("LEADER", "3", None, [0.0, 0.0, 8.0, 8.0], vec![b]),
                entity("LEADER", "4", Some("A"), [0.0, 0.0, 8.0, 8.0], vec![b]),
                entity(
                    "LINE",
                    "5",
                    None,
                    [9.0, 9.0, 11.0, 11.0],
                    vec![[[9.0, 9.0], [11.0, 11.0]]],
                ),
            ],
        };
        let (text, leaders, outside) =
            geometry_counts(&drawing, Some(Bounds([0.0, 0.0, 10.0, 10.0])));
        assert_eq!(text.value, 1);
        assert_eq!(leaders.unwrap().value, 1);
        assert_eq!(outside.unwrap().value, 1);
        assert_eq!(declared_scale("THIRD-ANGLE | SCALE 1:40"), Some(0.025));
    }
}

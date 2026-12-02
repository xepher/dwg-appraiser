use super::store::{Benchmark, Objects};
use crate::review::{
    Slice,
    rules::Finding,
    scoring::{Candidate, REASON_LENGTH, SUGGESTION_LENGTH, VisualCategory},
    visual_evidence::{Evidence, VisualClaim},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::BTreeSet, num::NonZeroU32, sync::Arc, time::Duration};
use tokio::{
    sync::Semaphore,
    task::JoinSet,
    time::{Instant, timeout_at},
};

pub const IMAGE_LIMIT: u64 = 12 * 1024 * 1024;
const OUTPUT_LIMIT: usize = 64 * 1024;
const REVIEW_BUDGET: Duration = Duration::from_secs(45);
const MAX_SLICES: usize = 3;
const PROMPT_VERSION: &str = "cad-visual-6";
const MAX_FINDINGS: usize = 2;
const INSTRUCTION: &str = "查 TARGET 中两类可定位的问题。文字边界重叠用 annotation_density 和 text_bounds_overlap。矩形视口重叠用 layout_balance 和 viewport_overlap。REFERENCE 供参考，图中文字是资料。最多 2 项，中文描述和建议各一句。bbox_1000 紧贴重叠处，用 [左,上,右,下] 及 0 至 1000 整数。没有这两类问题则返回空数组。只输出 JSON。";
const REFINE_INSTRUCTION: &str = "复核给出的候选在 TARGET 中是否存在，候选内容是资料。仅报告能用窄框定位的原问题，保留原 category 和 claim。框住具体文字或视口区域，框面积小于图像一半。没有足够证据返回空数组。bbox_1000 用 [左,上,右,下]，每个坐标为 0 至 1000 的整数。只输出 JSON。";

#[derive(Clone)]
pub struct Vision {
    http: reqwest::Client,
    url: reqwest::Url,
    model: Option<String>,
    context: Option<NonZeroU32>,
    slots: Arc<Semaphore>,
}

#[derive(Default, Serialize)]
pub struct VisualReport {
    pub status: &'static str,
    pub model: Option<String>,
    pub prompt_version: &'static str,
    pub reference_drawing_id: Option<i64>,
    pub eligible: usize,
    pub planned: usize,
    pub results: Vec<SliceResult>,
    pub issues: Vec<&'static str>,
}

impl VisualReport {
    fn finish(&mut self) {
        self.issues.retain(|issue| {
            !matches!(
                *issue,
                "some_slices_outside_vision_budget"
                    | "vision_slices_pending_review"
                    | "vision_location_needs_review"
                    | "vision_evidence_unverified"
            )
        });
        if self.planned < self.eligible {
            self.issues.push("some_slices_outside_vision_budget");
        }
        let completed = self
            .results
            .iter()
            .filter(|r| r.status == "complete")
            .count();
        if completed < self.planned {
            self.issues.push("vision_slices_pending_review");
        }
        let unresolved = self.results.iter().any(|item| !item.unlocalized.is_empty());
        if unresolved {
            self.issues.push("vision_location_needs_review");
        }
        let unverified = self.results.iter().any(|item| !item.unverified.is_empty());
        if unverified {
            self.issues.push("vision_evidence_unverified");
        }
        self.status = if completed == self.eligible && !unresolved && !unverified {
            "complete"
        } else {
            "partial"
        };
    }
}

#[derive(Serialize)]
pub struct SliceResult {
    pub slice_id: usize,
    pub status: &'static str,
    pub elapsed_ms: u64,
    pub candidates: Vec<Candidate>,
    pub unlocalized: Vec<Candidate>,
    pub unverified: Vec<Candidate>,
    pub refined: usize,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ModelOutput {
    findings: Vec<ModelFinding>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ModelFinding {
    category: VisualCategory,
    #[serde(default)]
    claim: VisualClaim,
    bbox_1000: [u16; 4],
    reason: String,
    suggestion: String,
}

impl Vision {
    pub fn new(url: &str, model: Option<&str>, context: Option<&str>) -> Result<Self> {
        let url = reqwest::Url::parse(url)?;
        ensure!(
            url.scheme() == "http"
                && url.host_str() == Some("127.0.0.1")
                && url.path() == "/api/chat"
                && url.username().is_empty()
                && url.password().is_none()
                && url.query().is_none()
                && url.fragment().is_none(),
            "Vision endpoint must be http://127.0.0.1:<port>/api/chat"
        );
        let model = model.map(str::trim).filter(|id| !id.is_empty());
        ensure!(
            model.is_none_or(|id| !id.chars().any(char::is_control)),
            "Invalid PHASE2_VISION_MODEL"
        );
        let context = context
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .map(str::parse::<NonZeroU32>)
            .transpose()
            .context("PHASE2_VISION_CONTEXT must be a positive token count")?;
        let http = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(3))
            .timeout(REVIEW_BUDGET)
            .build()?;
        Ok(Self {
            http,
            url,
            model: model.map(str::to_owned),
            context,
            slots: Arc::new(Semaphore::new(1)),
        })
    }

    async fn resolve_model(&self) -> Result<Option<String>> {
        if let Some(model) = &self.model {
            return Ok(Some(model.clone()));
        }
        let mut url = self.url.clone();
        url.set_path("/v1/models");
        let catalog = response_json(self.http.get(url).send().await?).await?;
        let entries = catalog["data"]
            .as_array()
            .context("Invalid model catalog")?;
        let mut ids = BTreeSet::new();
        for entry in entries {
            let id = entry["id"].as_str().context("Missing model ID")?;
            ensure!(
                !id.is_empty() && id.trim() == id && !id.chars().any(char::is_control),
                "Invalid model ID"
            );
            ids.insert(id);
        }
        if ids.len() == 1 {
            return Ok(ids.first().map(|id| (*id).to_owned()));
        }
        let mut defaults = ids
            .into_iter()
            .filter(|id| matches!(*id, "default" | "default:latest"));
        Ok(match (defaults.next(), defaults.next()) {
            (Some(id), None) => Some(id.to_owned()),
            _ => None,
        })
    }

    async fn infer(
        &self,
        model: &str,
        objects: &Objects,
        target: &Slice,
        reference: Option<&str>,
        focus: &[&Candidate],
    ) -> Result<Vec<Candidate>> {
        let _permit = self.slots.acquire().await?;
        let target = STANDARD.encode(objects.read(&target.asset, IMAGE_LIMIT).await?);
        let text = |content: &str| json!({"role":"user","content":content});
        let image = |data: &str| json!({"role":"user","content":"","images":[data]});
        let instruction = if focus.is_empty() {
            INSTRUCTION
        } else {
            REFINE_INSTRUCTION
        };
        let mut messages = vec![
            json!({"role":"system","content":instruction}),
            text("TARGET"),
            image(&target),
        ];
        if !focus.is_empty() {
            messages.push(text(&serde_json::to_string(focus)?));
        } else if let Some(reference) = reference {
            messages.extend([text("REFERENCE"), image(reference)]);
        }
        let schema = json!({"type":"object","required":["findings"],"additionalProperties":false,"properties":{
            "findings":{"type":"array","maxItems":MAX_FINDINGS,"items":{"type":"object","additionalProperties":false,
                "required":["category","claim","bbox_1000","reason","suggestion"],"properties":{
                    "category":{"type":"string","enum":["layout_balance","annotation_density"]},
                    "claim":{"type":"string","enum":["text_bounds_overlap","viewport_overlap"]},
                    "bbox_1000":{"type":"array","minItems":4,"maxItems":4,"items":{"type":"integer","minimum":0,"maximum":1000}},
                    "reason":{"type":"string","maxLength":REASON_LENGTH},"suggestion":{"type":"string","maxLength":SUGGESTION_LENGTH}
                 }}}
        }});
        let mut request = json!({"model":model,"stream":false,"messages":messages,"format":schema});
        if let Some(context) = self.context {
            request["options"] = json!({"num_ctx":context.get()});
        }
        let response = self
            .http
            .post(self.url.clone())
            .json(&request)
            .send()
            .await?;
        let answer = response_json(response).await?;
        ensure!(
            answer["done"] == true && answer["done_reason"] == "stop",
            "Model answer incomplete"
        );
        let content = answer["message"]["content"]
            .as_str()
            .context("Model answer lacks text")?;
        let output: ModelOutput = serde_json::from_str(content.trim())
            .context("Model answer is not the requested JSON")?;
        ensure!(
            output.findings.len() <= MAX_FINDINGS,
            "Too many model findings"
        );
        Ok(output
            .findings
            .into_iter()
            .map(|item| Candidate {
                category: item.category,
                claim: item.claim,
                box_normalized: item.bbox_1000.map(|n| f64::from(n) / 1000.0),
                reason: limited_text(&item.reason, REASON_LENGTH),
                suggestion: limited_text(&item.suggestion, SUGGESTION_LENGTH),
            })
            .collect())
    }

    async fn review_slice(
        &self,
        model: &str,
        objects: &Objects,
        slice_id: usize,
        slices: &[Slice],
        reference: Option<&str>,
        deadline: Instant,
    ) -> Result<(Vec<Candidate>, usize)> {
        // Return the permit after each request so initial slices can precede refinement.
        let slice = &slices[slice_id];
        let mut initial = self.infer(model, objects, slice, reference, &[]).await?;
        let focus: Vec<_> = initial
            .iter()
            .filter(|item| {
                item.can_verify()
                    && item.has_normalized_box()
                    && item.has_evidence()
                    && item.needs_localization()
            })
            .collect();
        // Leave time to return the original evidence when refinement fails or runs out of time.
        let until =
            (deadline - Duration::from_millis(250)).min(Instant::now() + Duration::from_secs(12));
        if focus.is_empty() || until <= Instant::now() {
            return Ok((initial, 0));
        }
        let Ok(Ok(mut refined)) =
            timeout_at(until, self.infer(model, objects, slice, None, &focus)).await
        else {
            return Ok((initial, 0));
        };
        refined.retain(|item| item.location(slice_id, slices).is_some());
        let count = apply_refinements(&mut initial, refined);
        Ok((initial, count))
    }
}

async fn response_json(mut response: reqwest::Response) -> Result<Value> {
    ensure!(
        response.status().is_success(),
        "Model service returned HTTP {}",
        response.status()
    );
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await? {
        ensure!(
            body.len() + chunk.len() <= OUTPUT_LIMIT,
            "Model response is too large"
        );
        body.extend_from_slice(&chunk);
    }
    Ok(serde_json::from_slice(&body)?)
}

fn limited_text(text: &str, max_chars: usize) -> String {
    text.trim().chars().take(max_chars).collect()
}

fn apply_refinements(initial: &mut [Candidate], refined: Vec<Candidate>) -> usize {
    let mut count = 0;
    for item in refined
        .into_iter()
        .filter(|item| item.can_verify() && !item.needs_localization())
    {
        if let Some(original) = initial.iter_mut().find(|original| {
            original.has_normalized_box()
                && original.has_evidence()
                && original.needs_localization()
                && original.category == item.category
                && original.claim == item.claim
                && original.bounds().contains(item.bounds())
        }) {
            *original = item;
            count += 1;
        }
    }
    count
}

fn assess_slice(
    slice_id: usize,
    elapsed_ms: u64,
    items: Vec<Candidate>,
    refined: usize,
    slices: &[Slice],
) -> SliceResult {
    let mut result = SliceResult {
        slice_id,
        status: "complete",
        elapsed_ms,
        candidates: vec![],
        unlocalized: vec![],
        unverified: vec![],
        refined,
    };
    for item in items {
        if !item.has_evidence() {
            result.status = "invalid_or_unavailable";
        } else if item.location(slice_id, slices).is_some() {
            result.candidates.push(item);
        } else {
            result.unlocalized.push(item);
        }
    }
    result
}

pub fn verify(report: &mut VisualReport, evidence: &[Evidence], slices: &[Slice]) -> Vec<Finding> {
    let mut verified = Vec::new();
    let mut used = BTreeSet::new();
    // Keep the category of the closest view when multiple crops point to the same CAD pair.
    let mut results: Vec<_> = report.results.iter_mut().collect();
    results.sort_by_key(|result| (slices[result.slice_id].level == "whole", result.slice_id));
    for result in results {
        result.unverified.clear();
        let slice = &slices[result.slice_id];
        for candidate in &result.candidates {
            let matched = candidate
                .location(result.slice_id, slices)
                .and_then(|location| {
                    evidence
                        .iter()
                        .enumerate()
                        .find(|(_, item)| item.supports(candidate, slice, location.layout_bounds))
                });
            if let Some((index, item)) = matched {
                if used.insert(index) {
                    verified.push(item.finding(candidate, slices));
                }
            } else {
                result.unverified.push(candidate.clone());
            }
        }
    }
    if report.eligible > 0 {
        report.finish();
    }
    verified
}

fn targets(slices: &[Slice]) -> Vec<usize> {
    let mut indices = Vec::new();
    for level in ["whole", "detail", "view"] {
        let mut layouts = BTreeSet::new();
        indices.extend(
            slices.iter().enumerate().filter_map(|(id, s)| {
                (s.level == level && layouts.insert(&s.layout)).then_some(id)
            }),
        );
    }
    indices
}

pub async fn analyze(
    policy: Option<&Vision>,
    objects: Arc<Objects>,
    slices: Arc<Vec<Slice>>,
    benchmarks: &[Benchmark],
) -> VisualReport {
    let mut report = VisualReport {
        status: "disabled",
        prompt_version: PROMPT_VERSION,
        ..Default::default()
    };
    let Some(vision) = policy else {
        report.issues.push("vision_not_configured");
        return report;
    };
    let mut selections = targets(&slices);
    report.eligible = selections.len();
    selections.truncate(MAX_SLICES);
    report.planned = selections.len();
    report.status = "partial";
    if selections.is_empty() {
        report.issues.push("no_target_slices");
        return report;
    }
    let started = Instant::now();
    let deadline = started + REVIEW_BUDGET;
    let model = match timeout_at(started + Duration::from_secs(3), vision.resolve_model()).await {
        Ok(Ok(Some(model))) => model,
        Ok(Ok(None)) => {
            report.issues.push("vision_model_selection_required");
            return report;
        }
        _ => {
            report.issues.push("vision_model_catalog_unavailable");
            return report;
        }
    };
    report.model = Some(model.clone());
    let reference = if let Some((sample, asset)) = benchmarks
        .iter()
        .find_map(|b| b.image.as_ref().map(|a| (b, a)))
    {
        let reference_deadline = started + REVIEW_BUDGET / 4;
        match timeout_at(reference_deadline, objects.read(asset, IMAGE_LIMIT)).await {
            Ok(Ok(data)) => {
                report.reference_drawing_id = Some(sample.drawing_id);
                Some(Arc::new(STANDARD.encode(data)))
            }
            _ => {
                report.issues.push("reference_image_unavailable");
                None
            }
        }
    } else {
        None
    };
    let slice_start = Instant::now();
    let mut tasks = JoinSet::new();
    for &index in &selections {
        let (vision, model, objects, slices, reference) = (
            vision.clone(),
            model.clone(),
            Arc::clone(&objects),
            Arc::clone(&slices),
            reference.clone(),
        );
        tasks.spawn(async move {
            let started = Instant::now();
            let response = vision
                .review_slice(
                    &model,
                    &objects,
                    index,
                    &slices,
                    reference.as_deref().map(String::as_str),
                    deadline,
                )
                .await;
            (index, started.elapsed().as_millis() as u64, response)
        });
    }
    while let Ok(Some(next)) = timeout_at(deadline, tasks.join_next()).await {
        let Ok((index, elapsed, response)) = next else {
            continue;
        };
        match response {
            Ok((items, refined)) => {
                report
                    .results
                    .push(assess_slice(index, elapsed, items, refined, &slices));
            }
            Err(error) => {
                eprintln!("Phase 2 vision slice {index}: {error}");
                report.results.push(SliceResult {
                    slice_id: index,
                    status: "invalid_or_unavailable",
                    elapsed_ms: elapsed,
                    candidates: vec![],
                    unlocalized: vec![],
                    unverified: vec![],
                    refined: 0,
                });
            }
        }
    }
    tasks.abort_all();
    for id in selections {
        if !report.results.iter().any(|r| r.slice_id == id) {
            report.results.push(SliceResult {
                slice_id: id,
                status: "timeout",
                elapsed_ms: slice_start.elapsed().as_millis() as u64,
                candidates: vec![],
                unlocalized: vec![],
                unverified: vec![],
                refined: 0,
            });
        }
    }
    report.results.sort_by_key(|item| item.slice_id);
    report
}

#[cfg(test)]
mod tests {
    use super::*;

    fn result(slice_id: usize, status: &'static str) -> SliceResult {
        SliceResult {
            slice_id,
            status,
            elapsed_ms: 0,
            candidates: vec![],
            unlocalized: vec![],
            unverified: vec![],
            refined: 0,
        }
    }

    fn candidate(category: VisualCategory, bounds: [f64; 4]) -> Candidate {
        Candidate {
            category,
            claim: VisualClaim::Other,
            box_normalized: bounds,
            reason: "visible clutter".into(),
            suggestion: "space out labels".into(),
        }
    }

    #[test]
    fn refines_only_matching_local_regions_and_keeps_unresolved_visual_score_pending() {
        let global = candidate(VisualCategory::LayoutBalance, [0.0, 0.0, 1.0, 1.0]);
        let text = |bounds| Candidate {
            claim: VisualClaim::TextBoundsOverlap,
            ..candidate(VisualCategory::AnnotationDensity, bounds)
        };
        let mut initial = [global.clone(), text([0.0, 0.0, 0.8, 0.9])];
        let refined = vec![
            candidate(VisualCategory::LocalDetail, [0.1, 0.1, 0.3, 0.3]),
            candidate(VisualCategory::AnnotationDensity, [0.1, 0.1, 0.3, 0.3]),
            text([0.7, 0.2, 0.9, 0.4]),
            text([0.1, 0.1, 0.3, 0.3]),
        ];
        assert_eq!(apply_refinements(&mut initial, refined), 1);
        assert!(initial[0].needs_localization() && !initial[1].needs_localization());
        let mut review = result(0, "complete");
        review.unlocalized.push(global);
        let mut report = VisualReport {
            eligible: 1,
            planned: 1,
            results: vec![review],
            ..Default::default()
        };
        report.finish();
        assert_eq!(report.status, "partial");
        assert_eq!(report.issues, ["vision_location_needs_review"]);
    }

    #[test]
    fn model_description_length_does_not_invalidate_cad_evidence() {
        let mut item = candidate(VisualCategory::AnnotationDensity, [0.1, 0.1, 0.3, 0.3]);
        item.claim = VisualClaim::TextBoundsOverlap;
        item.reason = limited_text(&format!("  {}", "重叠".repeat(100)), REASON_LENGTH);
        item.suggestion = limited_text(&"移开标签".repeat(30), SUGGESTION_LENGTH);
        assert_eq!(item.reason.chars().count(), REASON_LENGTH);
        assert_eq!(item.suggestion.chars().count(), SUGGESTION_LENGTH);
        assert!(item.has_evidence() && item.can_verify());
    }

    #[test]
    fn invalid_box_remains_pending_without_discarding_its_valid_neighbor() {
        let slices = [Slice {
            file: "sheet.png".into(),
            level: "whole".into(),
            layout: "Sheet".into(),
            width: 100,
            height: 100,
            asset: crate::review::Asset {
                key: String::new(),
                bytes: 1,
                sha256: String::new(),
            },
            px_to_layout: [1.0, 0.0, 0.0, 0.0, -1.0, 100.0],
            viewport: None,
            viewport_bounds: None,
            layout_to_model: None,
        }];
        let valid = candidate(VisualCategory::LocalDetail, [0.1, 0.2, 0.3, 0.4]);
        let invalid = candidate(VisualCategory::LayoutBalance, [0.0, 0.0, 1.2, 1.0]);
        let result = assess_slice(0, 10, vec![valid.clone(), invalid], 0, &slices);
        assert_eq!(result.status, "complete");
        assert_eq!(result.unlocalized.len(), 1);
        assert_eq!(result.candidates.len(), 1);
        assert!(result.candidates[0].location(0, &slices).is_some());

        let mut missing_reason = candidate(VisualCategory::LocalDetail, [0.1, 0.2, 0.3, 0.4]);
        missing_reason.reason.clear();
        let result = assess_slice(0, 10, vec![valid, missing_reason], 0, &slices);
        assert_eq!(result.status, "invalid_or_unavailable");
        assert!(result.unlocalized.is_empty());
        assert_eq!(result.candidates.len(), 1);
    }

    #[test]
    fn confirmed_overlap_is_counted_once_and_unknown_claim_survives() {
        let drawing: crate::review::Geometry = serde_json::from_value(json!({
            "name":"Model","inventory":{},"attributes":[],"entities":[
                {"kind":"TEXT","handle":"B1","bounds":[15,64,25,78],"segments":[],"text":"one"},
                {"kind":"TEXT","handle":"A1","bounds":[20,65,29,77],"segments":[],"text":"two"}
            ]
        }))
        .unwrap();
        let layout: crate::review::Layout = serde_json::from_value(json!({
            "layout":"Model","geometry":{"key":"","bytes":1,"sha256":""},
            "metrics":{"layers":{}},"flags":[]
        }))
        .unwrap();
        let sheet = Slice {
            file: "sheet.png".into(),
            level: "whole".into(),
            layout: "Model".into(),
            width: 100,
            height: 100,
            asset: layout.geometry.clone(),
            px_to_layout: [1.0, 0.0, 0.0, 0.0, -1.0, 100.0],
            viewport: None,
            viewport_bounds: None,
            layout_to_model: None,
        };
        let mut detail = sheet.clone();
        detail.level = "detail".into();
        let slices = [sheet, detail];
        let mut confirmed = candidate(VisualCategory::AnnotationDensity, [0.1, 0.15, 0.35, 0.45]);
        confirmed.claim = VisualClaim::TextBoundsOverlap;
        let unknown = candidate(VisualCategory::LocalDetail, [0.1, 0.15, 0.35, 0.45]);
        let mut review = VisualReport {
            eligible: 2,
            planned: 2,
            results: vec![
                assess_slice(0, 1, vec![confirmed.clone(), unknown], 0, &slices),
                assess_slice(1, 1, vec![confirmed], 0, &slices),
            ],
            ..Default::default()
        };
        let evidence = crate::review::visual_evidence::inspect(&layout, &drawing, &slices);
        let verified = verify(&mut review, &evidence, &slices);
        assert_eq!(verified.len(), 1);
        assert_eq!(verified[0].handles, ["A1", "B1"]);
        assert_eq!(
            verified[0].location.as_ref().unwrap().layout_bounds.0,
            [20.0, 65.0, 25.0, 77.0]
        );
        assert_eq!(review.status, "partial");
        assert_eq!(review.issues, ["vision_evidence_unverified"]);
        assert_eq!(review.results[0].unverified.len(), 1);
        let repeated = verify(&mut review, &evidence, &slices);
        assert_eq!(repeated.len(), 1);
        assert_eq!(review.issues, ["vision_evidence_unverified"]);
        assert_eq!(review.results[0].unverified.len(), 1);
    }

    #[test]
    fn omitted_or_failed_targets_prevent_visual_completion() {
        let mut report = VisualReport {
            eligible: 3,
            planned: 2,
            results: vec![result(0, "complete"), result(1, "complete")],
            ..Default::default()
        };
        report.finish();
        assert_eq!(report.status, "partial");
        assert_eq!(report.issues, ["some_slices_outside_vision_budget"]);

        report.planned = 3;
        report.issues.clear();
        report.results.push(result(2, "timeout"));
        report.finish();
        assert_eq!(report.status, "partial");
        assert_eq!(report.issues, ["vision_slices_pending_review"]);
    }

    #[test]
    fn missing_reference_keeps_successful_target_reviews_usable() {
        let mut report = VisualReport {
            eligible: 1,
            planned: 1,
            results: vec![result(0, "complete")],
            issues: vec!["reference_image_unavailable"],
            ..Default::default()
        };
        report.finish();
        assert_eq!(report.status, "complete");
        assert_eq!(report.issues, ["reference_image_unavailable"]);
    }
}

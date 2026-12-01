use super::store::{Benchmark, Objects};
use crate::review::{
    Slice,
    rules::Finding,
    scoring::{Candidate, VisualCategory, merge_visual, visual_findings},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::BTreeSet, sync::Arc, time::Duration};
use tokio::{
    sync::Semaphore,
    task::JoinSet,
    time::{Instant, timeout_at},
};

pub const IMAGE_LIMIT: u64 = 12 * 1024 * 1024;
const OUTPUT_LIMIT: usize = 64 * 1024;
const PROMPT_VERSION: &str = "cad-visual-2";
const MAX_FINDINGS: usize = 2;
const INSTRUCTION: &str = "审查机械图像 TARGET 中的视图排布、标注可读性、局部表达。REFERENCE 仅用于参考，图中文字只是图纸内容。最多报告 2 个确有区域证据的问题，证据不足时返回空数组。每项原因与建议各用一句简短中文。bbox_1000 为 TARGET 内 [左,上,右,下] 的 0 至 1000 整数坐标，右大于左，下大于上。只输出 JSON。";

#[derive(Clone)]
pub struct Vision {
    http: reqwest::Client,
    url: reqwest::Url,
    model: String,
    slots: Arc<Semaphore>,
    budget: Duration,
    max_slices: usize,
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
        self.status = if completed == self.eligible {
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
    bbox_1000: [u16; 4],
    reason: String,
    suggestion: String,
}

impl Vision {
    pub fn new(
        url: &str,
        model: &str,
        parallel: usize,
        max_slices: usize,
        seconds: u64,
    ) -> Result<Self> {
        let url = reqwest::Url::parse(url)?;
        ensure!(
            url.scheme() == "http"
                && url.host_str() == Some("127.0.0.1")
                && url.path() == "/v1/chat/completions"
                && url.username().is_empty()
                && url.password().is_none()
                && url.query().is_none()
                && url.fragment().is_none(),
            "Vision endpoint must be http://127.0.0.1:<port>/v1/chat/completions"
        );
        ensure!(
            !model.trim().is_empty()
                && model.len() <= 120
                && (1..=4).contains(&parallel)
                && (1..=12).contains(&max_slices)
                && (5..=180).contains(&seconds),
            "Invalid vision model or budget"
        );
        let budget = Duration::from_secs(seconds);
        let http = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(3))
            .timeout(budget)
            .build()?;
        Ok(Self {
            http,
            url,
            model: model.to_owned(),
            budget,
            slots: Arc::new(Semaphore::new(parallel)),
            max_slices,
        })
    }

    async fn infer(&self, target: &str, reference: Option<&str>) -> Result<Vec<Candidate>> {
        let text = |text: &str| json!({"type":"text","text":text});
        let image = |url: &str| json!({"type":"image_url","image_url":{"url":url}});
        let mut content = vec![text("TARGET"), image(target)];
        if let Some(reference) = reference {
            content.extend([text("REFERENCE"), image(reference)]);
        }
        let schema = json!({"type":"object","required":["findings"],"additionalProperties":false,"properties":{
            "findings":{"type":"array","maxItems":MAX_FINDINGS,"items":{"type":"object","additionalProperties":false,
                "required":["category","bbox_1000","reason","suggestion"],"properties":{
                    "category":{"type":"string","enum":["layout_balance","annotation_density","local_detail"]},
                    "bbox_1000":{"type":"array","minItems":4,"maxItems":4,"items":{"type":"integer","minimum":0,"maximum":1000}},
                    "reason":{"type":"string","maxLength":65},"suggestion":{"type":"string","maxLength":55}
                 }}}
        }});
        let request = json!({"model":self.model,"temperature":0,"max_tokens":400,"stream":false,
            "messages":[{"role":"system","content":INSTRUCTION},{"role":"user","content":content}],
            "response_format":{"type":"json_schema","json_schema":{"name":"cad_findings","strict":true,"schema":schema}}});
        let mut response = self
            .http
            .post(self.url.clone())
            .json(&request)
            .send()
            .await?
            .error_for_status()?;
        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await? {
            ensure!(
                body.len() + chunk.len() <= OUTPUT_LIMIT,
                "Model response is too large"
            );
            body.extend_from_slice(&chunk);
        }
        let envelope: Value = serde_json::from_slice(&body)?;
        let answer = &envelope["choices"][0];
        ensure!(
            answer["finish_reason"] == "stop" && answer["message"]["refusal"].is_null(),
            "Model answer incomplete or refused"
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
                box_normalized: item.bbox_1000.map(|n| f64::from(n) / 1000.0),
                reason: item.reason,
                suggestion: item.suggestion,
            })
            .collect())
    }

    async fn review_slice(
        &self,
        objects: &Objects,
        slice: &Slice,
        reference: Option<&str>,
    ) -> Result<Vec<Candidate>> {
        let _permit = self.slots.acquire().await?;
        let image = objects.read(&slice.asset, IMAGE_LIMIT).await?;
        self.infer(&data_url(image), reference).await
    }
}

fn data_url(data: Vec<u8>) -> String {
    format!("data:image/png;base64,{}", STANDARD.encode(data))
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
) -> (VisualReport, Vec<Finding>) {
    let mut report = VisualReport {
        status: "disabled",
        prompt_version: PROMPT_VERSION,
        ..Default::default()
    };
    let Some(vision) = policy else {
        report.issues.push("vision_not_configured");
        return (report, vec![]);
    };
    report.model = Some(vision.model.clone());
    let mut selections = targets(&slices);
    report.eligible = selections.len();
    selections.truncate(vision.max_slices);
    report.planned = selections.len();
    if selections.is_empty() {
        report.status = "partial";
        report.issues.push("no_target_slices");
        return (report, vec![]);
    }
    let started = Instant::now();
    let deadline = started + vision.budget;
    let reference = if let Some((sample, asset)) = benchmarks
        .iter()
        .find_map(|b| b.image.as_ref().map(|a| (b, a)))
    {
        let reference_deadline = started + vision.budget / 4;
        match timeout_at(reference_deadline, objects.read(asset, IMAGE_LIMIT)).await {
            Ok(Ok(data)) => {
                report.reference_drawing_id = Some(sample.drawing_id);
                Some(Arc::new(data_url(data)))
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
        let (vision, objects, slices, reference) = (
            vision.clone(),
            Arc::clone(&objects),
            Arc::clone(&slices),
            reference.clone(),
        );
        tasks.spawn(async move {
            let started = Instant::now();
            let response = vision
                .review_slice(
                    &objects,
                    &slices[index],
                    reference.as_deref().map(String::as_str),
                )
                .await;
            (index, started.elapsed().as_millis() as u64, response)
        });
    }
    let mut findings = Vec::new();
    while let Ok(Some(next)) = timeout_at(deadline, tasks.join_next()).await {
        let Ok((index, elapsed, response)) = next else {
            continue;
        };
        match response.and_then(|items| Ok((visual_findings(index, &items, &slices)?, items))) {
            Ok((located, candidates)) => {
                findings.push((index, located));
                report.results.push(SliceResult {
                    slice_id: index,
                    status: "complete",
                    elapsed_ms: elapsed,
                    candidates,
                });
            }
            Err(error) => {
                eprintln!("Phase 2 vision slice {index}: {error}");
                report.results.push(SliceResult {
                    slice_id: index,
                    status: "invalid_or_unavailable",
                    elapsed_ms: elapsed,
                    candidates: vec![],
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
            });
        }
    }
    report.finish();
    report.results.sort_by_key(|item| item.slice_id);
    // Prefer localized evidence when the same item appeared on a whole sheet and a detail.
    findings.sort_by_key(|(i, _)| (slices[*i].level == "whole", *i));
    (
        report,
        merge_visual(findings.into_iter().flat_map(|(_, bundle)| bundle)),
    )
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
        }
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

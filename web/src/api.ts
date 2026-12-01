export type Box = [number, number, number, number];

export interface Drawing {
  id: number;
  drawing_no: string;
  revision: string;
  unit_kind: string;
  review_status: string;
  dwg_sha256: string;
}

export interface JobSummary {
  id: number;
  drawing_id: number | null;
  drawing_no: string | null;
  status: string;
  score: number | null;
}

export interface Slice {
  file: string;
  level: string;
  layout: string;
  width: number;
  height: number;
}

export interface Finding {
  category: string;
  source: 'rule' | 'vision';
  layout: string;
  reason: string;
  suggestion: string;
  handles: string[];
  location: {
    slice_id: number | null;
    pixel_bounds: Box | null;
    layout_bounds: Box;
    model_bounds: Box | null;
    viewport: string | null;
  } | null;
}

export interface Report {
  status: string;
  drawing: Drawing;
  policy: { version: string };
  score: {
    total: number | null;
    rules: number | null;
    vision: number | null;
    vision_complete?: boolean;
    checked: number;
    applicable?: number;
    unavailable: number;
    assessment?: 'scored' | 'rules_reference' | 'insufficient_evidence';
    basis: string;
  };
  findings: Finding[];
  slices: Slice[];
  checks: { rule: string; outcome: string; layout: string; actual: unknown; expected: unknown }[];
  vision: {
    status: string; model: string | null; eligible?: number; planned: number;
    results: {
      status: string;
      slice_id: number;
      unlocalized?: { category: string; reason: string; suggestion: string }[];
      unverified?: { category: string; reason: string; suggestion: string }[];
    }[];
    issues: string[];
  };
  benchmark_scope: string;
  benchmark_coverage: string;
  benchmarks: { drawing_id: number; drawing_no: string; revision: string; distance: number; approval_ref?: string | null }[];
  baselines: { reference: { metric: string; sample_count: number; p10: number; p90: number }; evaluation: string; actual: number | null }[];
  pending_review: { reason: string; layout?: string; rule?: string }[];
  elapsed_ms: number;
}

export interface Job extends Pick<JobSummary, 'id' | 'drawing_id' | 'status'> {
  report: Report | null;
  error: string | null;
}

export interface Status {
  customer: string;
  scope: string;
  rules_version: string;
  vision_configured: boolean;
  upload_enabled: boolean;
}

export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, options);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(typeof body?.error === 'string' ? body.error : `请求失败（${response.status}）`);
  }
  return response.json() as Promise<T>;
}

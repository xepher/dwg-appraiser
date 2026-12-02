<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { request, type Drawing, type Job, type JobSummary, type Status } from './api';

const labels: Record<string, string> = {
  frame: '图框', paper: '图幅', scale: '出图比例', layers: '必填图层', title: '标题栏',
  text_overlap: '文字压线', leader_crossing: '引线交叉', outside_frame: '图元越界',
  layout_balance: '视图排布', annotation_density: '标注可读性', local_detail: '局部表达',
  whole: '整图', view: '视图', detail: '局部', complete: '已完成', partial: '部分完成', running: '审查中',
  failed: '失败', disabled: '未启用', pass: '通过', fail: '发现问题', unavailable: '证据不足',
  scored: '可评分', rules_reference: '仅规则参考', insufficient_evidence: '证据不足',
  not_configured: '未配置', not_applicable: '不适用', no_matches: '暂无同类标杆', pilot: '试跑样件', approved: '过审样件',
  within_reference: '区间内', outside_reference: '区间外', insufficient_samples: '样本不足',
  vision_not_configured: '视觉服务未配置', vision_slices_pending_review: '部分视觉切片待复核',
  vision_model_selection_required: '视觉服务须发布唯一模型或一个默认别名',
  vision_model_catalog_unavailable: '无法读取视觉服务的模型列表',
  reference_image_unavailable: '标杆图像读取失败', some_layouts_outside_vision_budget: '部分布局未进入视觉预算',
  some_slices_outside_vision_budget: '部分代表切片超出视觉预算', vision_location_needs_review: '部分视觉候选未能定位',
  vision_evidence_unverified: '部分视觉候选缺少 CAD 证据',
  no_target_slices: '缺少可用视觉切片', check_unavailable: '规则证据不足', check_not_configured: '规则未配置', unrendered_layouts: '存在未渲染布局',
  font_substitution_possible: '部分字体可能已被替换', external_or_proxy_graphics: '存在外部参照或代理图元',
  unsupported_viewports: '部分视口无法渲染', ambiguous_sheet_viewport: '图纸空间视口不明确',
  non_rectangular_viewport_clip: '视口采用非矩形裁剪',
  entity_count: '图元数量', text_count: '文字数量', text_line_overlap_count: '文字压线数量',
  out_of_frame_count: '越界图元数量', blank_fraction: '留白比例', sheet_count: '布局数量',
  layer_count: '图层数量', title_candidate_count: '标题栏候选文本数', paper_long_mm: '图纸长边 (mm)',
  paper_short_mm: '图纸短边 (mm)', text_height_to_frame_height: '相对字高', viewport_count: '视口数量',
  viewport_scale_median: '视口比例中位数',
};
const label = (value: string) => labels[value] ?? value;
const info = ref<Status>();
const drawings = ref<Drawing[]>([]);
const history = ref<JobSummary[]>([]);
const query = ref('');
const selected = ref<number>();
const job = ref<Job>();
const loading = ref(true);
const submitting = ref(false);
const errorText = ref('');
const notice = ref('');
const uploadDialog = ref<HTMLDialogElement>();
const currentSlice = ref(0);
const activeFinding = ref<number>();
const zoom = ref(false);
const tab = ref<'findings' | 'checks' | 'references'>('findings');
let selectionToken = 0;
let refreshToken = 0;

const visibleDrawings = computed(() => {
  const term = query.value.trim().toLowerCase();
  return drawings.value.filter((row) => row.drawing_no.toLowerCase().includes(term) || `${row.id}` === term);
});
const report = computed(() => job.value?.report);
const currentDrawing = computed(() => report.value?.drawing ?? drawings.value.find((row) => row.id === selected.value));
const slice = computed(() => report.value?.slices[currentSlice.value]);
const finding = computed(() => activeFinding.value === undefined ? undefined : report.value?.findings[activeFinding.value]);
const overlay = computed(() => {
  const current = slice.value;
  const location = finding.value?.location;
  if (!current || !location?.pixel_bounds || location.slice_id !== currentSlice.value) return;
  const [x0, y0, x1, y1] = location.pixel_bounds;
  return { left: `${x0 / current.width * 100}%`, top: `${y0 / current.height * 100}%`,
    width: `${(x1 - x0) / current.width * 100}%`, height: `${(y1 - y0) / current.height * 100}%` };
});
const unresolvedVisual = computed(() => report.value?.vision.results.flatMap((result) => [
  ...(result.unlocalized ?? []).map((item) => ({ ...item, sliceId: result.slice_id, status: '视觉待定位' })),
  ...(result.unverified ?? []).map((item) => ({ ...item, sliceId: result.slice_id, status: '视觉未核实' })),
]) ?? []);
const imageWidth = computed(() => slice.value && (zoom.value
  ? `${slice.value.width}px` : `min(100%, ${Math.round(590 * slice.value.width / slice.value.height)}px)`));
const running = computed(() => job.value?.status === 'running');
const tones: Record<string, string> = {
  complete: 'ok', scored: 'ok', partial: 'warn', rules_reference: 'warn',
  insufficient_evidence: 'warn', failed: 'danger', running: 'working',
};
const statusTone = (status: string) => tones[status] ?? 'neutral';
const format = (value: unknown): string => {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'number') return value.toLocaleString('zh-CN', { maximumFractionDigits: 4 });
  if (Array.isArray(value)) return value.map(format).join(' · ');
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
};
const listName = (row: Drawing) => `${row.drawing_no} · ${row.revision}`;

async function refresh() {
  const token = ++refreshToken;
  const [catalog, jobs] = await Promise.all([request<Drawing[]>('/drawings'), request<JobSummary[]>('/reviews')]);
  if (token === refreshToken) {
    drawings.value = catalog;
    history.value = jobs;
  }
}

function changeView(value: Job) {
  const changed = job.value?.id !== value.id || (job.value.status === 'running' && value.status !== 'running');
  job.value = value;
  selected.value = value.drawing_id ?? undefined;
  if (changed) {
    currentSlice.value = Math.max(0, value.report?.slices.findIndex((s) => s.level === 'whole') ?? 0);
    activeFinding.value = undefined;
    zoom.value = false;
    tab.value = 'findings';
  }
}

async function openJob(id: number) {
  const token = ++selectionToken;
  errorText.value = '';
  notice.value = '';
  const url = new URL(window.location.href);
  url.searchParams.set('review', String(id));
  window.history.replaceState(null, '', url);
  try {
    for (let index = 0; index < 325; index += 1) {
      const value = await request<Job>(`/reviews/${id}`);
      if (token !== selectionToken) return;
      changeView(value);
      if (value.status !== 'running') {
        await refresh();
        return;
      }
      await new Promise<void>((resolve) => window.setTimeout(resolve, 900));
      if (token !== selectionToken) return;
    }
    if (token === selectionToken) notice.value = '任务仍在运行，可从审查历史再次查看。';
  } catch (cause) {
    if (token === selectionToken) errorText.value = (cause as Error).message;
  }
}

function select(row: Drawing) {
  selectionToken += 1;
  selected.value = row.id;
  job.value = undefined;
  errorText.value = '';
  notice.value = '';
  const url = new URL(window.location.href);
  url.searchParams.delete('review');
  window.history.replaceState(null, '', url);
}

async function submit(path: string, options: RequestInit, drawing?: Drawing) {
  if (submitting.value) return;
  const token = selectionToken;
  submitting.value = true;
  errorText.value = '';
  notice.value = '';
  try {
    const { id } = await request<{ id: number }>(path, { ...options, method: 'POST' });
    const summary: JobSummary = {
      id, drawing_id: drawing?.id ?? null, drawing_no: drawing?.drawing_no ?? null,
      status: 'running', score: null,
    };
    refreshToken += 1;
    history.value = [summary, ...history.value].slice(0, 30);
    uploadDialog.value?.close();
    if (token === selectionToken) {
      changeView({ ...summary, report: null, error: null });
      void openJob(id);
    }
  } catch (cause) {
    if (token === selectionToken) errorText.value = (cause as Error).message;
  } finally {
    submitting.value = false;
  }
}

function startReview() {
  const drawing = currentDrawing.value;
  if (!drawing || running.value) return;
  void submit('/reviews', {
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ drawing_id: drawing.id }),
  }, drawing);
}

function upload(event: SubmitEvent) {
  if (event.currentTarget instanceof HTMLFormElement) void submit('/uploads', { body: new FormData(event.currentTarget) });
}

function showFinding(index: number) {
  activeFinding.value = index;
  const location = report.value?.findings[index]?.location;
  if (location?.slice_id !== undefined && location.slice_id !== null) currentSlice.value = location.slice_id;
  zoom.value = false;
}

function previewUnlocalized(sliceId: number) {
  currentSlice.value = sliceId;
  activeFinding.value = undefined;
  zoom.value = false;
}

function chooseSlice(event: Event) {
  if (event.target instanceof HTMLSelectElement) currentSlice.value = Number(event.target.value);
  activeFinding.value = undefined;
  zoom.value = false;
}

function download() {
  if (!report.value || !job.value) return;
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([JSON.stringify(report.value, null, 2)], { type: 'application/json' }));
  link.download = `dwg-review-${job.value.id}.json`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1_000);
}

onMounted(async () => {
  try {
    info.value = await request<Status>('/status');
    await refresh();
    selected.value = drawings.value[0]?.id;
    const direct = Number(new URLSearchParams(location.search).get('review'));
    if (Number.isInteger(direct) && direct > 0) void openJob(direct);
  } catch (cause) {
    errorText.value = (cause as Error).message;
  } finally {
    loading.value = false;
  }
});
onBeforeUnmount(() => { selectionToken += 1; });
</script>

<template>
  <header class="topbar">
    <div class="brand"><span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span> DWG 质检工作台</div>
    <div v-if="info" class="environment">
      <span>{{ info.customer }}</span><span class="environment-mode"><i></i>{{ info.vision_configured ? '视觉审查已配置' : '规则审查' }}</span>
    </div>
  </header>
  <div class="app-shell">
    <aside class="sidebar" aria-label="图纸与历史">
      <div class="sidebar-heading"><h2>图纸</h2><span>{{ drawings.length }}</span></div>
      <button class="outline full" :disabled="!info?.upload_enabled || submitting" @click="uploadDialog?.showModal()">上传 STEP 和 DWG</button>
      <input v-model="query" class="filter" type="search" placeholder="搜索图号" aria-label="搜索图号">
      <div v-if="loading" class="side-empty">正在加载图纸…</div>
      <div v-else-if="visibleDrawings.length === 0" class="side-empty">暂无匹配图纸</div>
      <div v-else class="drawing-list">
        <button v-for="row in visibleDrawings" :key="row.id" :title="listName(row)" :aria-current="row.id === selected"
          class="drawing-item" @click="select(row)">
          <span class="drawing-symbol" aria-hidden="true"></span>
          <span class="row-text"><strong>{{ row.drawing_no }}</strong><small>{{ row.unit_kind === 'assembly' ? '装配' : '零件' }} · {{ row.revision }}</small></span>
        </button>
      </div>
      <div v-if="history.length" class="history"><div class="sidebar-heading"><h2>审查历史</h2></div>
        <button v-for="row in history" :key="row.id" class="history-item" :aria-current="row.id === job?.id" @click="openJob(row.id)">
          <span class="row-text"><strong>{{ row.drawing_no ?? '上传任务' }}</strong><small>报告 #{{ row.id }}{{ row.score === null ? '' : ` · ${row.score} 分` }}</small></span>
          <span class="state-dot" :class="statusTone(row.status)" :title="label(row.status)"></span>
        </button>
      </div>
    </aside>
    <main class="workspace">
      <div class="work-header"><div><h1>{{ currentDrawing?.drawing_no ?? '图纸审查' }}</h1>
        <p v-if="currentDrawing">版本 {{ currentDrawing.revision }} · 图纸 #{{ currentDrawing.id }} <span v-if="job"> · 报告 #{{ job.id }}</span></p>
      </div><div class="header-actions">
        <button v-if="report" class="outline" @click="download">下载 JSON</button>
        <button class="primary" :disabled="!selected || submitting || running" @click="startReview">{{ running ? '审查中…' : '开始审查' }}</button>
      </div></div>
      <div v-if="errorText" class="message error" role="alert">{{ errorText }}</div>
      <div v-if="notice" class="message" role="status">{{ notice }}</div>
      <div v-if="running" class="state-panel" role="status"><span class="spinner" aria-hidden="true"></span><h2>正在审查图纸</h2><p>报告生成后会自动显示。</p></div>
      <div v-else-if="job?.status === 'failed'" class="state-panel"><h2>审查失败</h2><p>{{ job.error }}</p></div>
      <template v-else-if="report">
        <section class="score-strip" aria-label="审查摘要">
          <div class="score-primary">
            <span class="metric-label">总分</span><strong>{{ report.score.total ?? '—' }}</strong>
            <span v-if="report.score.total != null" class="score-max">/ 100</span>
            <span class="badge" :class="statusTone(report.score.assessment ?? report.status)">{{ label(report.score.assessment ?? report.status) }}</span>
            <small v-if="report.score.total != null" class="score-basis">{{ report.score.basis === 'rules_and_vision' ? '依据规则与视觉' : '依据规则' }}</small>
          </div>
          <div><span class="metric-label">{{ report.score.assessment === 'rules_reference' ? '规则参考分' : '规则得分' }}</span><b>{{ report.score.rules ?? '—' }}</b></div>
          <div><span class="metric-label">{{ report.score.vision_complete === false && report.score.vision !== null ? '视觉参考分' : '视觉得分' }}</span><b>{{ report.score.vision ?? '—' }}</b></div>
          <div><span class="metric-label">有效 / 适用规则</span><b>{{ report.score.checked }} / {{ report.score.applicable ?? report.checks.length }}</b></div>
          <div><span class="metric-label">本次审查</span><b>{{ (report.elapsed_ms / 1000).toFixed(1) }} 秒</b></div>
        </section>
        <div class="report-grid">
          <section class="viewer" aria-label="图纸预览">
            <div class="viewer-tools">
              <select v-if="slice" :value="currentSlice" aria-label="选择图纸切片" @change="chooseSlice">
                <option v-for="(item, index) in report.slices" :key="index" :value="index">{{ item.layout }} · {{ label(item.level) }} · {{ item.file }}</option>
              </select>
              <button class="text-action" :disabled="!slice" @click="zoom = !zoom">{{ zoom ? '适合窗口' : '实际大小' }}</button>
            </div>
            <div v-if="slice" class="canvas">
              <div class="sheet-image" :style="{ width: imageWidth }">
                <img :src="`/api/reviews/${job?.id}/slices/${currentSlice}`" :alt="`${slice.layout} ${label(slice.level)}`" :width="slice.width" :height="slice.height">
                <span v-if="overlay" class="defect-box" :style="overlay" aria-label="当前缺陷位置"></span>
              </div>
            </div>
            <div v-if="finding" class="coordinates">
              <h3>{{ label(finding.category) }} · {{ finding.layout }}</h3>
              <dl><div v-if="finding.location"><dt>布局坐标</dt><dd>{{ format(finding.location.layout_bounds) }}</dd></div>
                <div v-if="finding.location?.model_bounds"><dt>模型空间</dt><dd>{{ format(finding.location.model_bounds) }}</dd></div>
                <div v-if="finding.handles.length"><dt>实体句柄</dt><dd>{{ finding.handles.join(', ') }}</dd></div>
                <div v-if="!finding.location"><dt>定位</dt><dd>{{ finding.layout }}</dd></div>
              </dl>
            </div>
          </section>
          <section class="result-panel" aria-label="质检结果">
            <div class="tabs" role="tablist" aria-label="报告视图">
              <button role="tab" :aria-selected="tab === 'findings'" @click="tab = 'findings'">缺陷 {{ report.findings.length }}</button>
              <button role="tab" :aria-selected="tab === 'checks'" @click="tab = 'checks'">规则</button>
              <button role="tab" :aria-selected="tab === 'references'" @click="tab = 'references'">标杆 {{ report.benchmarks.length }}</button>
            </div>
            <div v-if="tab === 'findings'" class="panel-content" role="tabpanel">
              <div class="inline-note">
                视觉审查 · {{ label(report.vision.status) }}<template v-if="report.vision.planned"> ·
                  已分析 {{ report.vision.results.filter((item) => item.status === 'complete').length }}/{{ report.vision.eligible ?? report.vision.planned }} 张代表切片
                </template><template v-if="unresolvedVisual.length"> · {{ unresolvedVisual.length }} 项未核实</template>
              </div>
              <p v-if="report.findings.length === 0 && unresolvedVisual.length === 0" class="panel-empty">已完成的检查未发现缺陷。</p>
              <button v-for="(item, index) in report.findings" :key="index" class="finding" :aria-pressed="activeFinding === index" @click="showFinding(index)">
                <span class="finding-category"><strong>{{ label(item.category) }}</strong><small>{{ item.source === 'rule' ? '规则' : report.score.vision_complete === undefined ? '视觉候选' : '视觉已核实' }}</small></span>
                <span>{{ item.reason }}</span><small>{{ item.suggestion }}</small>
              </button>
              <button v-for="(item, index) in unresolvedVisual" :key="`unresolved-${index}`" class="finding" @click="previewUnlocalized(item.sliceId)">
                <span class="finding-category"><strong>{{ label(item.category) }}</strong><small>{{ item.status }}</small></span>
                <span>{{ item.reason }}</span><small>{{ item.suggestion }}</small>
              </button>
            </div>
            <div v-else-if="tab === 'checks'" class="panel-content" role="tabpanel">
              <div class="inline-note">规则 {{ report.policy.version }} · {{ report.pending_review.length }} 项覆盖提示</div>
              <ul v-if="report.pending_review.length" class="pending-list">
                <li v-for="(item, index) in report.pending_review" :key="index">
                  {{ [item.layout, item.rule && label(item.rule), label(item.reason)].filter(Boolean).join(' · ') }}
                </li>
              </ul>
              <div v-for="(check, index) in report.checks" :key="index" class="check">
                <div><strong>{{ label(check.rule) }}</strong><small>{{ check.layout }}</small></div>
                <div class="check-value"><span class="badge" :class="check.outcome === 'fail' ? 'danger' : (check.outcome === 'pass' ? 'ok' : 'neutral')">{{ label(check.outcome) }}</span><small>{{ format(check.actual) }}</small></div>
              </div>
            </div>
            <div v-else class="panel-content" role="tabpanel">
              <div class="inline-note">{{ label(report.benchmark_scope) }} · {{ report.benchmarks.length }}/3 · {{ label(report.benchmark_coverage) }}</div>
              <div v-for="item in report.benchmarks" :key="item.drawing_id" class="check"><div class="row-text"><strong>{{ item.drawing_no }}</strong><small>版本 {{ item.revision }}</small><small v-if="item.approval_ref">{{ item.approval_ref }}</small></div><code>{{ item.distance.toFixed(3) }}</code></div>
              <div v-if="report.baselines.length" class="baseline-heading">P10–P90 参考区间</div>
              <div v-for="item in report.baselines" :key="item.reference.metric" class="check">
                <div><strong>{{ label(item.reference.metric) }}</strong><small>{{ item.reference.sample_count }} 条 · {{ label(item.evaluation) }}</small></div>
                <div class="check-value"><span>{{ format(item.reference.p10) }} – {{ format(item.reference.p90) }}</span><small>当前 {{ format(item.actual) }}</small></div>
              </div>
            </div>
          </section>
        </div>
      </template>
      <div v-else class="state-panel"><span class="empty-drawing" aria-hidden="true"></span><h2>{{ currentDrawing ? '图纸等待审查' : '选择或上传图纸' }}</h2><p>{{ currentDrawing ? '开始审查后查看评分、缺陷和 CAD 坐标。' : '上传同一版本的 STEP 模型与二维 DWG。' }}</p></div>
    </main>
  </div>
  <dialog ref="uploadDialog" class="upload-dialog" aria-labelledby="upload-title" @close="uploadDialog?.querySelector('form')?.reset()">
    <form @submit.prevent="upload">
      <h2 id="upload-title">上传并审查</h2>
      <div v-if="errorText" class="message error" role="alert">{{ errorText }}</div>
      <label>图号<input name="unit_no" maxlength="120" required></label>
      <div class="form-row"><label>版本<input name="revision" maxlength="40" required></label><label>类型<select name="unit_kind"><option value="part">零件</option><option value="assembly">装配</option></select></label></div>
      <label>STEP 模型<input type="file" name="step" accept=".stp,.step" required></label>
      <label>二维 DWG<input type="file" name="dwg" accept=".dwg" required></label>
      <div class="form-actions"><button type="button" class="outline" @click="uploadDialog?.close()">取消</button><button class="primary" :disabled="submitting">{{ submitting ? '正在提交…' : '提交审查' }}</button></div>
    </form>
  </dialog>
</template>

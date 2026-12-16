import evidence from "./fixtures/battery-validation.json";

export const demoAgent = {
  name: "锂金属电池研究 Agent",
  endpoint: "http://127.0.0.1:8791",
  repo: "本地 Git 复验仓库",
};

export const harness = {
  ...evidence.harness,
  releaseBranch: `releases/${evidence.harness.businessId}/${evidence.harness.id}`,
};

export const benchmark = {
  name: "锂金属电池文献问答",
  version: evidence.manifest.version,
  format: evidence.manifest.format,
  grader: evidence.manifest.grading.method,
};

export const cases = evidence.cases;
export const splitCounts = [
  { id: "train", label: "训练集", count: cases.filter(item => item.split === "train").length },
  { id: "val", label: "验证集", count: cases.filter(item => item.split === "val").length },
];
export const validation = cases.flatMap(row => {
  const evidenceByCase = evidence.validation[row.id as keyof typeof evidence.validation];
  return evidenceByCase ? [{ ...row, ...evidenceByCase }] : [];
});
export type ResearchCase = typeof validation[number];
export const baselineMean = validation.reduce((sum, row) => sum + row.baseline.score, 0) / validation.length;
export const candidateMean = validation.reduce((sum, row) => sum + row.candidate.score, 0) / validation.length;
export const gain = `+${(candidateMean - baselineMean) * 100} 个百分点`;

export const algorithms = [
  { id: "GEPA 0.1.4", detail: "结合分数和业务 Trace 诊断并改写指令", compatible: true },
  { id: "RRSI v1", detail: "按试跑分数和 token 成本选择多组件候选。支持 OpenCode 1.18.31、1.18.32、2.5.1。", compatible: ["OpenCode 1.18.31", "OpenCode 1.18.32", "OpenCode 2.5.1"].includes(harness.runtime) },
] as const;
export type Algorithm = (typeof algorithms)[number]["id"];
export type Phase = "queued" | "searching" | "validating" | "accepted";

export type Experiment = {
  id: string;
  name: string;
  algorithm: Algorithm;
  startedAt: number;
  proposals: number;
  commit: string;
  historical: boolean;
};

export type Release = {
  tag: string;
  runId: string;
  commit: string;
};

export type Workspace = {
  agent: typeof demoAgent;
  agentReady: boolean;
  benchmarkReady: boolean;
  experiments: Experiment[];
  releases: Release[];
  activeTag: string;
};

export const fixture: Workspace = {
  agent: demoAgent,
  agentReady: true,
  benchmarkReady: true,
  activeTag: evidence.release.tag,
  experiments: [{
    ...evidence.search, name: "锂电池问答规则优化", algorithm: "GEPA 0.1.4", startedAt: 0, historical: true,
  }],
  releases: [{ ...evidence.release, runId: evidence.search.id }],
};

export function phaseOf(run: Experiment, now: number): Phase {
  if (run.historical || now >= run.startedAt + 6600) return "accepted";
  if (now >= run.startedAt + 4500) return "validating";
  if (now >= run.startedAt + 900) return "searching";
  return "queued";
}

export const phaseLabels: Record<Phase, string> = {
  queued: "排队中", searching: "搜索中", validating: "验证评测中", accepted: "验收通过",
};

export const baselineRule = "Use battery_lookup to ground the answer in the literature database.";
export const candidateRule = baselineRule + " For every answer, include the DOI from the retrieved record in citations.";

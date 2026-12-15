"use client";

import { Activity, ArrowRight, ArrowUpRight, Check, CircleCheck, Code2, Download, FileCode2, FlaskConical, GitCommitHorizontal, Layers3, Server, Workflow } from "lucide-react";
import { useState } from "react";
import { baselineRule, benchmark, candidateRule, gain, harness, phaseOf, validation, type Experiment, type ResearchCase, type Phase, type Workspace } from "../demo";
import { ScoreBars } from "./experiments";
import { Badge, Button, Modal, PageHeading, Status } from "./ui";

const tabs = ["概览", "候选", "验证评测", "Trace"] as const;
type RunTab = typeof tabs[number];

export function ExperimentDetail({ run, now, workspace, onTrace, onPublish }: {
  run: Experiment; now: number; workspace: Workspace; onTrace: (row: ResearchCase) => void; onPublish: () => void;
}) {
  const [tab, setTab] = useState<RunTab>("概览");
  const phase = phaseOf(run, now);
  const done = phase === "accepted";
  const published = workspace.releases.find(item => item.runId === run.id);
  return <>
    <PageHeading title={run.name} detail={`${run.id} · ${workspace.agent.name}`}><div className="heading-actions"><Status phase={phase} />
      {done && <Button kind="primary" onClick={onPublish}><ArrowUpRight size={16} /> 发布版本</Button>}</div></PageHeading>
    <div className="run-metadata"><Badge><Server size={13} />{harness.runtime}</Badge><Badge><FlaskConical size={13} />{run.algorithm}</Badge>
      <Badge><FileCode2 size={13} />{harness.path}</Badge><Badge><Layers3 size={13} />{benchmark.name}</Badge>
      {published && <a href="#releases" className="version-link">已发布 {published.tag} <ArrowUpRight size={13} /></a>}</div>
    <div className="tabs" aria-label="实验详情">{tabs.map(item => <button type="button" key={item} onClick={() => setTab(item)}
      className={tab === item ? "selected" : ""} aria-pressed={tab === item}>{item}</button>)}</div>
    {tab === "概览" && <>{done ? <div className="result-overview">
      <section className="panel score-panel"><div className="section-head"><div><h2>验证集对比</h2><p>基线与候选使用同一基准版本。</p></div><Badge tone="green">{gain}</Badge></div><ScoreBars /></section>
      <section className="panel section-panel check-panel"><div className="section-head"><h2>发布门槛</h2></div>
        <div className="check-list"><div><CircleCheck size={18} className="green-text" />验证均分提升</div><div><CircleCheck size={18} className="green-text" />逐题无回退</div>
          <div><CircleCheck size={18} className="green-text" />原生加载回执已校验</div></div></section>
    </div> : <RunProgress phase={phase} />}
      {done && <Evaluation onTrace={onTrace} />}
    </>}
    {tab === "候选" && (done ? <Candidate run={run} /> : <RunProgress phase={phase} />)}
    {tab === "验证评测" && (done ? <Evaluation onTrace={onTrace} /> : <RunProgress phase={phase} />)}
    {tab === "Trace" && (done ? <Evaluation onTrace={onTrace} traceOnly /> : <RunProgress phase={phase} />)}
  </>;
}

function RunProgress({ phase }: { phase: Phase }) {
  const checkpoints: [Phase, string, string][] = [
    ["queued", "提交任务", "锁定本轮业务、基线与 Benchmark"],
    ["searching", "搜索候选", "用训练样本比较规则候选"],
    ["validating", "验证评测", "冻结候选并与原始基线逐题对照"],
    ["accepted", "验收完成", "通过后可查看 Trace 并发布版本"],
  ];
  const index = checkpoints.findIndex(item => item[0] === phase);
  return <section className="panel section-panel"><div className="section-head"><div><h2>执行进度</h2><p>锂电池样例的本地模拟运行</p></div><Status phase={phase} /></div>
    <div className="run-progress" aria-live="polite">{checkpoints.map(([key, label, detail], position) => <div key={key}
      className={`checkpoint ${position < index ? "done" : position === index ? "current" : ""}`}>
      <span>{position < index ? <Check size={16} /> : position + 1}</span><div><strong>{label}</strong><small>{detail}</small></div>
    </div>)}</div>
  </section>;
}

function Evaluation({ onTrace, traceOnly = false }: { onTrace: (row: ResearchCase) => void; traceOnly?: boolean }) {
  const [changedOnly, setChangedOnly] = useState(false);
  return <section className="panel section-panel"><div className="section-head"><div><h2>{traceOnly ? "业务执行 Trace" : "验证评测明细"}</h2>
    <p>{traceOnly ? "选择样本，查看整个业务任务的阶段、调用与回执。" : "逐题比较业务最终输出。"}</p></div>
    <label className="filter-checkbox"><input type="checkbox" checked={changedOnly} onChange={event => setChangedOnly(event.target.checked)} />仅看发生变化</label></div>
    <div className="table-wrap"><table><thead><tr><th>样本</th><th>基线输出</th><th>候选输出</th><th>预期结果</th><th>分数变化</th><th>证据</th></tr></thead><tbody>
    {validation.filter(row => !changedOnly || row.baseline.score !== row.candidate.score).map(row => <tr key={row.id}>
      <td><button className="table-title plain" onClick={() => onTrace(row)}>{row.id}</button><small>{row.public.question}</small></td>
      <td><Answer value={row.baseline.record.output.content.value} /></td>
      <td><Answer value={row.candidate.record.output.content.value} /></td>
      <td><Answer value={row.expected} /></td>
      <td><Badge tone={row.baseline.score === row.candidate.score ? "neutral" : "green"}>{row.baseline.score} → {row.candidate.score}</Badge></td>
      <td><Button kind="quiet" onClick={() => onTrace(row)}><Activity size={16} /> 查看 Trace</Button></td>
    </tr>)}</tbody></table></div></section>;
}

function Candidate({ run }: { run: Experiment }) {
  return <section className="panel section-panel"><div className="section-head"><div><h2>已验收候选</h2><p>{harness.path}</p></div>
    <Badge><GitCommitHorizontal size={14} /><code title={run.commit}>{run.commit.slice(0, 12)}</code></Badge></div>
    <div className="diff-intro"><span>实验分支</span><code>{`experiments/${harness.businessId}/${harness.id}/runs/${run.id}`}</code></div>
    <div className="diff" aria-label="基线与候选规则差异">
      <div className="removed"><span>−</span><code>{baselineRule}</code></div>
      <div className="added"><span>+</span><code>{candidateRule}</code></div>
    </div></section>;
}

export function TraceDrawer({ row, run, onClose }: { row: ResearchCase; run: Experiment; onClose: () => void }) {
  const [side, setSide] = useState<"baseline" | "candidate">("candidate");
  const [view, setView] = useState<"timeline" | "json">("timeline");
  const baseline = side === "baseline";
  const { record, score } = row[side];
  const { trace, output, receipt } = record;
  const calls = trace.events.filter(event => event.type === "call.result");
  const tool = calls.find(event => event.data.kind === "tool");
  const modelCalls = calls.filter(event => event.data.kind === "model");
  function download() {
    const uri = URL.createObjectURL(new Blob([JSON.stringify(record, null, 2)], { type: "application/json" }));
    const link = document.createElement("a"); link.href = uri; link.download = `${row.id}-${side}-trace.json`; link.click();
    window.setTimeout(() => URL.revokeObjectURL(uri), 1000);
  }
  return <Modal drawer title={`Trace · ${row.id}`} detail={`${run.id} · ${harness.runtime} · 实际留档节选`} onClose={onClose}>
    <div className="trace-switch"><div className="segmented" aria-label="选择 Trace 版本">
      <button aria-pressed={baseline} onClick={() => setSide("baseline")}>基线</button><button aria-pressed={!baseline} onClick={() => setSide("candidate")}>候选</button></div>
      <Button kind="quiet" onClick={download}><Download size={16} /> 导出 JSON</Button></div>
    <div className="trace-summary"><div><span>业务最终输出</span><Answer value={output.content.value} /></div><ArrowRight size={18} />
      <div><span>预期输出</span><Answer value={row.expected} /></div><Badge tone={score === 1 ? "green" : "amber"}>得分 {score} / 1</Badge></div>
    <div className="tabs trace-tabs" aria-label="Trace 格式"><button type="button" aria-pressed={view === "timeline"} className={view === "timeline" ? "selected" : ""} onClick={() => setView("timeline")}><Workflow size={16} /> 调用链</button>
      <button type="button" aria-pressed={view === "json"} className={view === "json" ? "selected" : ""} onClick={() => setView("json")}><Code2 size={16} /> JSON 示例</button></div>
    {view === "json" ? <div className="dialog-body"><pre className="json-panel">{JSON.stringify(record, null, 2)}</pre></div>
    : <div className="dialog-body"><ol className="timeline">
      <TraceNode title="业务前处理" kind="研究问题路由"><span>{row.public.question}</span></TraceNode>
      <TraceNode title="OpenCode 运行" kind="有效规则已进入模型请求"><code>{harness.path}</code>
        <small className="mono" title={receipt.git_commit}>commit {receipt.git_commit.slice(0, 12)}</small></TraceNode>
      {tool && <TraceNode title={tool.data.target ?? "工具调用"} kind="SQLite 文献查询" nested>
        <code>{tool.data.duration_ms} ms</code></TraceNode>}
      <TraceNode title="模型调用" kind={`${modelCalls.length} 次调用 · ${record.usage.total_tokens} tokens`} nested>
        <code>{modelCalls.map(event => event.data.target).filter(Boolean).join(" · ")}</code></TraceNode>
      <TraceNode title="业务后处理" kind="检查引用并交付最终输出"><Answer value={output.content.value} /></TraceNode>
      {trace.attachments.map(item => <TraceNode key={item.artifact_id} title={item.artifact_id} kind="评分证据附件">
        <code>{item.media_type} · {item.size_bytes} B</code></TraceNode>)}
    </ol></div>}
  </Modal>;
}

function Answer({ value }: { value: { answer: string; citations: string[] } }) {
  return <div>{value.answer}<small className="mono">{value.citations.length ? value.citations.join(" · ") : "缺少 DOI"}</small></div>;
}

function TraceNode({ title, kind, nested, children }: { title: string; kind: string; nested?: boolean; children: React.ReactNode }) {
  return <li className={nested ? "nested" : ""}><span className="event-dot" /><div><strong>{title}</strong><small>{kind}</small>{children}</div></li>;
}

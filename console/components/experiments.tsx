"use client";

import { ArrowLeft, ArrowRight, ArrowUpRight, Check, ChevronRight, CircleCheck, FileCode2, FlaskConical, GitCommitHorizontal, Layers3, ListFilter, Plus, Search, Server, Zap } from "lucide-react";
import { useState } from "react";
import { algorithms, baselineMean, benchmark, candidateMean, gain, harness, phaseOf, type Algorithm, type Experiment, type Workspace } from "../demo";
import { Badge, Button, LinkButton, PageHeading, Status } from "./ui";

function scoreText(value: number) { return `${Math.round(value * 100)}%`; }

export function ScoreBars() {
  const values = [{ label: "基线", score: baselineMean }, { label: "优化后", score: candidateMean }];
  return <div className="score-chart" aria-label={`验证集均分，基线 ${scoreText(baselineMean)}，优化后 ${scoreText(candidateMean)}`}>
    {values.map((item, index) => <div className="score-line" key={item.label}>
      <span>{item.label}</span><div className="bar-track"><i className={index ? "after" : "before"} style={{ width: scoreText(item.score) }} /></div>
      <strong>{scoreText(item.score)}</strong>
    </div>)}
    <div className="chart-ticks"><span>0%</span><span>25%</span><span>50%</span><span>75%</span><span>100%</span></div>
  </div>;
}

export function ExperimentList({ workspace, now }: { workspace: Workspace; now: number }) {
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("all");
  const featured = workspace.experiments.find(run => phaseOf(run, now) === "accepted");
  const active = workspace.experiments.filter(run => phaseOf(run, now) !== "accepted").length;
  const rows = workspace.experiments.filter(run => `${run.name} ${run.id} ${run.algorithm}`.toLowerCase().includes(query.trim().toLowerCase())
     && (status === "all" || status === "accepted" && phaseOf(run, now) === "accepted" || status === "running" && phaseOf(run, now) !== "accepted"));
  return <>
    <PageHeading title="实验工作台" detail="管理候选优化、验证评测与版本交付。"><a className="button primary" href="#new"><Plus size={18} /> 新建实验</a></PageHeading>
    <div className="overview-grid">
      {featured && <section className="panel hero-run">
        <div className="hero-info"><div className="eyebrow"><FlaskConical size={16} /> 最近通过的实验</div>
          <h2>{featured.name}</h2><p>{workspace.agent.name} <span className="sep">·</span> {featured.algorithm} <span className="sep">·</span> {harness.runtime}</p>
          <div className="hero-actions"><a className="button secondary" href={`#run/${featured.id}`}>查看实验 <ArrowUpRight size={15} /></a><Status phase="accepted" /></div>
        </div>
        <div className="hero-chart"><div className="chart-heading"><h3>验证集均分</h3><Badge tone="green">{gain}</Badge></div><ScoreBars /></div>
      </section>}
      <section className="panel snapshot"><div className="section-head compact"><h3>版本状态</h3><LinkButton href="#releases">查看版本</LinkButton></div>
        <div className="snapshot-row"><div><span>Git 发布分支</span><strong className="mono">{workspace.releases[0].tag}</strong></div><GitCommitHorizontal size={18} /></div>
        <div className="snapshot-row"><div><span>业务当前加载</span><strong className="mono">{workspace.activeTag}</strong></div><span className="tiny-dot" /></div>
      </section>
    </div>
    <section className="panel section-panel"><div className="section-head runs-head"><div><h2>全部实验 <span className="count-chip">{workspace.experiments.length}</span></h2>
      {active > 0 && <p>{active} 个实验运行中</p>}</div><div className="filters"><label className="search-box"><Search size={16} /><input value={query} onChange={event => setQuery(event.target.value)} placeholder="搜索实验" aria-label="搜索实验" /></label>
      <label className="filter-select"><ListFilter size={16} /><select value={status} onChange={event => setStatus(event.target.value)} aria-label="筛选实验状态"><option value="all">所有状态</option><option value="running">运行中</option><option value="accepted">验收通过</option></select></label></div>
    </div><div className="table-wrap"><table className="run-table"><thead><tr><th>实验</th><th>算法</th><th>优化目标</th><th>状态</th><th>验证得分</th><th><span className="sr-only">操作</span></th></tr></thead>
      <tbody>{rows.map(run => <tr key={run.id}><td><a className="table-title" href={`#run/${run.id}`}>{run.name}</a><small className="mono">{run.id}</small></td><td>{run.algorithm}</td>
        <td><code>{harness.path}</code></td><td><Status phase={phaseOf(run, now)} /></td><td className="numeric">{phaseOf(run, now) === "accepted" ? candidateMean.toFixed(2) : "—"}</td>
        <td><a className="row-arrow" href={`#run/${run.id}`} aria-label={`查看 ${run.name}`}><ChevronRight size={17} /></a></td></tr>)}</tbody></table></div>
      {!rows.length && <div className="empty"><Search size={22} /><h3>没有匹配的实验</h3><Button kind="quiet" onClick={() => { setQuery(""); setStatus("all"); }}>清除筛选</Button></div>}
    </section>
  </>;
}

const steps = ["输入与基线", "选择组件", "算法与预算", "预检与运行"];

export function ExperimentWizard({ workspace, onStart }: {
  workspace: Workspace; onStart: (input: Pick<Experiment, "name" | "algorithm" | "proposals">) => void;
}) {
  const [step, setStep] = useState(0);
  const [name, setName] = useState("锂电池问答规则优化");
  const [agentPicked, pickAgent] = useState(false);
  const [benchPicked, pickBench] = useState(false);
  const [component, pickComponent] = useState(false);
  const [algo, setAlgo] = useState<Algorithm | null>(null);
  const [budget, setBudget] = useState(6);
  const [checked, setChecked] = useState(false);
  const inputValid = workspace.agentReady && workspace.benchmarkReady && agentPicked && benchPicked && !!name.trim();
  const budgetValid = Number.isInteger(budget) && budget >= 1 && budget <= 20;
  const enabled = [inputValid, component, !!algo && budgetValid, checked && inputValid && component && !!algo && budgetValid][step];
  function advance() {
    if (!enabled) return;
    if (step < 3) { setStep(step + 1); setChecked(false); }
    else if (algo) onStart({ name: name.trim(), algorithm: algo, proposals: budget });
  }
  return <>
    <PageHeading title="新建实验" detail="锁定基线、优化目标和验证集后开始实验。" />
    <ol className="wizard-progress">{steps.map((label, index) => <li key={label}>
      <button type="button" aria-current={step === index ? "step" : undefined} onClick={() => { setStep(index); setChecked(false); }} disabled={index > step}
        className={`wizard-step ${step === index ? "current" : step > index ? "done" : ""}`}><span>{step > index ? <Check size={14} /> : index + 1}</span>{label}</button>
    </li>)}</ol>
    <div className="wizard-grid">
      <section className="panel wizard-panel"><div className="section-head"><h2>{steps[step]}</h2></div>
        <div className="wizard-content form-grid">
          {step === 0 && <><label className="field">实验名称<input value={name} onChange={event => setName(event.target.value)} maxLength={60} /></label>
            <label className="field">业务 Agent<select value={agentPicked ? "battery-literature" : ""} onChange={event => pickAgent(!!event.target.value)}><option value="">选择业务 Agent</option>
              {workspace.agentReady && <option value="battery-literature">{workspace.agent.name}</option>}</select></label>
            {!workspace.agentReady && <LinkButton href="#agents">前往接入业务 Agent</LinkButton>}
            <label className="field">Benchmark<select value={benchPicked ? "battery-literature" : ""} onChange={event => pickBench(!!event.target.value)}><option value="">选择 Benchmark</option>
              {workspace.benchmarkReady && <option value="battery-literature">{benchmark.name} · {benchmark.version}</option>}</select></label>
            {!workspace.benchmarkReady && <LinkButton href="#benchmarks">前往导入 Benchmark</LinkButton>}
            {agentPicked && <div className="callout"><GitCommitHorizontal size={17} /><div>Git 基线已按 SHA 锁定 <code>{harness.baseline.slice(0, 12)}</code></div></div>}</>}
          {step === 1 && <><p className="subtle">选择要优化的具体文件。本次基线由 {harness.runtime} 读取。</p>
            <ComponentOption name="规则与指令" detail={harness.path} selected={component} onChange={pickComponent} />
            <ComponentOption name="Skill" detail="当前基线无 Skill 文件" inactive />
            <ComponentOption name="Agent Prompt" detail="当前基线无 Agent Prompt 资源" inactive /></>}
          {step === 2 && <><fieldset className="radio-list"><legend>算法</legend>{algorithms.map(item => <label key={item.id} className={`component-option ${algo === item.id ? "picked" : ""} ${item.compatible ? "" : "inactive"}`}>
              <input aria-label={item.id} type="radio" name="algorithm" disabled={!item.compatible} checked={algo === item.id} onChange={() => { if (item.compatible) setAlgo(item.id); }} />
              <div><strong>{item.id}</strong><small>{item.detail}</small></div>{!item.compatible && <Badge>不兼容</Badge>}
            </label>)}</fieldset><label className="field narrow-field">候选提案上限<input type="number" min={1} max={20} value={budget || ""} onChange={event => setBudget(Number(event.target.value))} /></label>
            {!budgetValid && <p className="error-text">请输入 1–20 之间的整数。</p>}</>}
          {step === 3 && <><p className="subtle">用锂电池示例模拟预检。</p>
            <div className="check-list">{["业务入口与 Runtime 已登记", "Git 基线与组件匹配", `${algo} 可优化当前规则`, "训练与验证数据可用"].map(label => <div key={label}>
              {checked ? <CircleCheck size={17} className="green-text" /> : <span className="circle-empty" />}{label}</div>)}</div>
            <Button onClick={() => setChecked(true)} disabled={checked || !inputValid || !component || !algo || !budgetValid}><Zap size={16} />{checked ? "预检已通过" : "运行预检"}</Button></>}
        </div>
        <footer className="wizard-footer">{step === 0 ? <a href="#experiments" className="button secondary">取消</a>
          : <Button onClick={() => { setStep(step - 1); setChecked(false); }}><ArrowLeft size={16} /> 上一步</Button>}
          <Button kind="primary" disabled={!enabled} onClick={advance}>{step === 3 ? "启动模拟实验" : "下一步"}<ArrowRight size={16} /></Button>
        </footer>
      </section>
      <aside className="panel configuration"><div className="section-head compact"><h3>配置摘要</h3></div>
        <div className="config-line"><Server size={17} /><div><span>业务 Agent</span><strong>{agentPicked ? workspace.agent.name : "待选择"}</strong></div></div>
        <div className="config-line"><Layers3 size={17} /><div><span>Benchmark</span><strong>{benchPicked ? benchmark.name : "待选择"}</strong></div></div>
        <div className="config-line"><FileCode2 size={17} /><div><span>优化组件</span><strong>{component ? harness.path : "待选择"}</strong></div></div>
        <div className="config-line"><FlaskConical size={17} /><div><span>算法</span><strong>{algo ?? "待选择"}</strong></div></div>
      </aside>
    </div>
  </>;
}

function ComponentOption({ name, detail, inactive = false, selected = false, onChange }: {
  name: string; detail: string; inactive?: boolean; selected?: boolean; onChange?: (selected: boolean) => void;
}) {
  return <label className={`component-option ${selected ? "picked" : ""} ${inactive ? "inactive" : ""}`}>
    <input type="checkbox" aria-label={name} checked={selected} disabled={inactive} onChange={event => onChange?.(event.target.checked)} />
    <div><strong>{name}</strong><small className={inactive ? "" : "mono"}>{detail}</small></div>
    <Badge tone={inactive ? "neutral" : "green"}>{inactive ? "不可选" : "支持优化"}</Badge>
  </label>;
}

"use client";

import { Braces, Cable, Check, FileJson, FlaskConical, Layers3, Plus, Server } from "lucide-react";
import { useState } from "react";
import { benchmark, cases, demoAgent, harness, splitCounts, type Workspace } from "../demo";
import { Badge, Button, LinkButton, Modal, PageHeading } from "./ui";

export function AgentView({ workspace, open }: { workspace: Workspace; open: () => void }) {
  const { agent, agentReady } = workspace;
  return <>
    <PageHeading title="业务 Agent" detail="登记完整业务入口及其 Git harness 基线。"><Button kind="primary" onClick={open}><Plus size={17} /> 接入业务 Agent</Button></PageHeading>
    <section className="panel asset-panel">
      <div className="asset-top"><span className="tile-icon"><Server size={22} /></span><div><h2>{agent.name}</h2><p>{harness.businessId}</p></div>
        <Badge tone={agentReady ? "green" : "amber"}>{agentReady ? "已接入" : "草稿"}</Badge></div>
      <div className="asset-detail"><dl><dt>完整业务入口</dt><dd className="mono">{agent.endpoint}</dd>
        <dt>原生 Runtime</dt><dd>{agentReady ? harness.runtime : "待验证"}</dd><dt>基线 SHA</dt><dd title={harness.baseline} className="mono">{agentReady ? harness.baseline.slice(0, 12) : "—"}</dd></dl>
        <dl><dt>Git 仓库</dt><dd className="break">{agent.repo}</dd><dt>Harness 命名空间</dt><dd title={harness.id}>{harness.id}</dd><dt>Trace 格式</dt><dd className="mono">rsi.business-trace.v2</dd></dl></div>
      <div className="panel-footer"><span className="subtle">候选由平台发给业务，业务在 OpenCode 阶段加载。</span>{agentReady && <LinkButton href="#new">用此 Agent 新建实验</LinkButton>}</div>
    </section>
    {agentReady && <section className="panel section-panel"><div className="section-head"><div><h2>基线中的可优化资源</h2><p>由 Runtime 目录与基线清单共同确定。</p></div></div>
      <div className="table-wrap"><table><thead><tr><th>组件</th><th>原生路径</th><th>准入</th></tr></thead><tbody>
        <tr><td>规则与指令</td><td className="mono">{harness.path}</td><td><Badge tone="green">可选择</Badge></td></tr>
        <tr><td>Skill</td><td>当前基线无该资源</td><td><Badge>不可选</Badge></td></tr>
        <tr><td>Agent Prompt</td><td>当前基线无该资源</td><td><Badge>不可选</Badge></td></tr>
      </tbody></table></div>
    </section>}
  </>;
}

export function AgentDialog({ onClose, onSave }: { onClose: () => void; onSave: (agent: typeof demoAgent, ready: boolean) => void }) {
  const [input, setInput] = useState({ name: "", endpoint: "", repo: "" });
  const [validated, setValidated] = useState(false);
  const sampleMatches = input.endpoint.trim() === demoAgent.endpoint && input.repo.trim() === demoAgent.repo;
  const complete = Object.values(input).every(value => value.trim().length);
  return <Modal title="接入业务 Agent" detail="登记完整业务入口。原型可用锂电池示例验证接入流程。" onClose={onClose}>
    <form onSubmit={event => {
      event.preventDefault();
      if (complete && validated) onSave({ name: input.name.trim(), endpoint: input.endpoint.trim(), repo: input.repo.trim() }, sampleMatches);
    }}>
      <div className="dialog-body form-grid">
        <div className="inline-action"><span><Cable size={17} /> 连接资料</span><Button kind="quiet" onClick={() => { setInput(demoAgent); setValidated(false); }}>使用锂电池示例</Button></div>
        {([['name', '显示名称', '锂金属电池研究 Agent'], ['endpoint', '业务服务地址', 'http://127.0.0.1:8791'], ['repo', 'Git 仓库 URL', 'git@gitlab.example.invalid:team/harness.git']] as const).map(([key, label, hint]) => <label className="field" key={key}>{label}
          <input required value={input[key]} placeholder={hint} onChange={event => { setInput({ ...input, [key]: event.target.value }); setValidated(false); }} /></label>)}
        {validated && <div className={`callout ${sampleMatches ? "good" : "warning"}`} role="status">
          {sampleMatches ? <><Check size={16} /> 模拟校验通过 · {harness.runtime} · 基线 {harness.baseline.slice(0, 8)}</> : "此连接可保存为草稿。原型仅校验锂电池示例。"}
        </div>}
      </div>
      <footer className="dialog-footer"><Button onClick={onClose}>取消</Button><Button onClick={() => setValidated(true)} disabled={!complete}>验证接入</Button>
        <Button type="submit" kind="primary" disabled={!validated}>{sampleMatches ? "保存接入" : "保存草稿"}</Button></footer>
    </form>
  </Modal>;
}

export function BenchmarkView({ workspace, open }: { workspace: Workspace; open: () => void }) {
  const [split, setSplit] = useState("train");
  return <>
    <PageHeading title="Benchmark" detail="导入样本、评分规则和验证划分。"><Button kind="primary" onClick={open}><Plus size={17} /> 导入 Benchmark</Button></PageHeading>
    <section className="panel asset-panel"><div className="asset-top"><span className="tile-icon"><Layers3 size={22} /></span><div><h2>{benchmark.name}</h2><p className="mono">{benchmark.version}</p></div>
      <Badge tone={workspace.benchmarkReady ? "green" : "amber"}>{workspace.benchmarkReady ? "已导入" : "待导入"}</Badge></div>
      <div className="split-summary">{splitCounts.map(item => <div key={item.id}><span>{item.label}</span><strong>{item.count}</strong><small>条样本</small></div>)}</div>
      <div className="panel-footer"><span className="subtle"><Braces size={15} /> JSON 字段评分 <code>{benchmark.grader}</code></span><LinkButton href="#new">使用此 Benchmark</LinkButton></div>
    </section>
    <section className="panel section-panel"><div className="section-head"><div><h2>样本预览</h2><p>平台调用业务时仅发送公开任务字段。</p></div></div>
      <div className="tabs internal" aria-label="数据划分">{splitCounts.map(item => <button key={item.id} aria-pressed={item.id === split} className={item.id === split ? "selected" : ""}
        onClick={() => setSplit(item.id)}>{item.label} <span>{item.count}</span></button>)}</div>
      <div className="table-wrap"><table><thead><tr><th>样本 ID</th><th>任务</th><th>预期结果</th></tr></thead><tbody>{cases.filter(item => item.split === split).map(item => <tr key={item.id}>
        <td className="mono">{item.id}</td><td>{item.public.question}</td>
        <td className="mono">{split === "val" ? "验收后查看" : item.expected.answer}</td></tr>)}</tbody></table></div>
    </section>
  </>;
}

export function BenchmarkDialog({ onClose, onSave }: { onClose: () => void; onSave: () => void }) {
  const [loaded, setLoaded] = useState(false);
  const [validated, setValidated] = useState(false);
  return <Modal title="导入 Benchmark" detail="以锂电池题库验证导入和分组。" onClose={onClose}>
    <div className="dialog-body form-grid">
      <div className="inline-action"><span><FlaskConical size={17} /> {benchmark.name}</span><Button kind="quiet" onClick={() => setLoaded(true)} disabled={loaded}>{loaded ? "已载入示例" : "载入锂电池示例"}</Button></div>
      {loaded && <div className="file-list">{["benchmark.json", "train.jsonl", "val.jsonl"].map((file, index) => <div key={file}><FileJson size={18} />
        <code>{file}</code><span>{index === 0 ? benchmark.format : `${splitCounts[index - 1].count} 条样本`}</span></div>)}</div>}
      {validated && <div className="callout good" role="status"><Check size={16} /> 格式、样本 ID 与训练／验证隔离检查通过</div>}
    </div>
    <footer className="dialog-footer"><Button onClick={onClose}>取消</Button><Button disabled={!loaded} onClick={() => setValidated(true)}>验证 Benchmark</Button>
      <Button kind="primary" disabled={!validated} onClick={onSave}>完成导入</Button></footer>
  </Modal>;
}

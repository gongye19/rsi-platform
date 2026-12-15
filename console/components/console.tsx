"use client";

import { Activity, ArrowDownUp, Boxes, ChevronRight, CircleHelp, FlaskConical, GitBranch, Layers3, Radio } from "lucide-react";
import { useEffect, useState } from "react";
import { fixture, harness, phaseOf, type Experiment, type ResearchCase, type Release, type Workspace } from "../demo";
import { AgentView, BenchmarkView, AgentDialog, BenchmarkDialog } from "./registration";
import { ExperimentList, ExperimentWizard } from "./experiments";
import { ExperimentDetail, TraceDrawer } from "./results";
import { PublishDialog, ReleasesView, VersionDialog } from "./releases";
import { Button, Modal } from "./ui";

const storageKey = "rsi-battery-console-v1";
const sections = [
  { id: "experiments", label: "实验", icon: FlaskConical },
  { id: "agents", label: "业务 Agent", icon: Boxes },
  { id: "benchmarks", label: "Benchmark", icon: Layers3 },
  { id: "releases", label: "发布与回滚", icon: GitBranch },
] as const;

type DialogState = { kind: "agent" | "benchmark" | "help" }
  | { kind: "trace"; run: Experiment; row: ResearchCase }
  | { kind: "publish"; run: Experiment }
  | { kind: "load"; release: Release };

function readRoute() {
  return window.location.hash.slice(1) || "experiments";
}

function mockSha() {
  return Array.from(crypto.getRandomValues(new Uint8Array(20)), value => value.toString(16).padStart(2, "0")).join("");
}

export function Console() {
  const [workspace, setWorkspace] = useState<Workspace>(fixture);
  const [route, setRoute] = useState("experiments");
  const [ready, setReady] = useState(false);
  const [now, setNow] = useState(0);
  const [dialog, setDialog] = useState<DialogState | null>(null);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    try {
      const stored = window.localStorage.getItem(storageKey);
      if (stored) setWorkspace(JSON.parse(stored));
    } catch { /* A private window or invalid stored fixture can use the original demo. */ }
    const handleRoute = () => { setRoute(readRoute()); setDialog(null); window.scrollTo(0, 0); };
    handleRoute();
    setNow(Date.now());
    setReady(true);
    window.addEventListener("hashchange", handleRoute);
    return () => window.removeEventListener("hashchange", handleRoute);
  }, []);

  useEffect(() => {
    if (ready) {
      try { window.localStorage.setItem(storageKey, JSON.stringify(workspace)); } catch { /* Optional persistence. */ }
    }
  }, [workspace, ready]);

  const running = workspace.experiments.some(run => phaseOf(run, now) !== "accepted");
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setNow(Date.now()), 175);
    return () => window.clearInterval(timer);
  }, [running]);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(""), 4300);
    return () => window.clearTimeout(timer);
  }, [notice]);

  function go(next: string) {
    if (route === next) { setDialog(null); return; }
    window.location.hash = next;
  }

  function start(input: Pick<Experiment, "name" | "algorithm" | "proposals">) {
    const startedAt = Date.now();
    const run: Experiment = { ...input, id: `battery-${startedAt.toString(36)}`, startedAt, commit: mockSha(), historical: false };
    setNow(startedAt);
    setWorkspace(previous => ({ ...previous, experiments: [run, ...previous.experiments] }));
    go(`run/${run.id}`);
  }

  function publish(run: Experiment, tag: string) {
    const release = { tag, runId: run.id, commit: mockSha() };
    setWorkspace(previous => ({ ...previous, releases: [release, ...previous.releases] }));
    setDialog(null);
    setNotice(`${tag} 已发布，等待业务同步`);
    go("releases");
  }

  const close = () => setDialog(null);
  const run = route.startsWith("run/") ? workspace.experiments.find(item => item.id === route.slice(4)) : undefined;
  const currentSection = sections.find(item => item.id === route) ?? sections[0];
  const created = route === "new";

  return <div className="app-shell">
    <aside className="sidebar" aria-label="工作台导航">
      <a className="brand" href="#experiments"><span className="brand-mark"><Activity size={20} strokeWidth={2.5} /></span><span>RSI Platform<small>自进化工作台</small></span></a>
      <div className="workspace-switch"><span className="workspace-icon"><FlaskConical size={15} /></span><span>锂电池演示空间<small>Battery research</small></span></div>
      <nav className="nav-list">
        {sections.map(({ id, label, icon: Icon }) => <a aria-current={id === currentSection.id ? "page" : undefined} key={id} href={`#${id}`}
          className={`nav-link ${id === currentSection.id ? "active" : ""}`}><Icon size={18} />{label}{id === currentSection.id && <span className="nav-dot" />}</a>)}
      </nav>
      <div className="sidebar-bottom"><button type="button" className="nav-link" onClick={() => setDialog({ kind: "help" })}><CircleHelp size={17} />原型说明</button>
        <div className="sidebar-runtime"><span className="runtime-dot" /><span>{harness.runtime}</span></div>
      </div>
    </aside>
    <div className="workspace">
      <header className="topbar"><div className="breadcrumbs"><span>工作台</span><ChevronRight size={14} />{(run || created) ? <a href="#experiments">实验</a> : <strong>{currentSection.label}</strong>}
        {(run || created) && <><ChevronRight size={14} /><strong>{created ? "新建实验" : run?.name}</strong></>}</div>
        <span className="demo-indicator"><Radio size={14} /> 原型 · 本地模拟</span>
      </header>
      <main className="page" id="workspace-main">
        {route === "agents" ? <AgentView workspace={workspace} open={() => setDialog({ kind: "agent" })} />
        : route === "benchmarks" ? <BenchmarkView workspace={workspace} open={() => setDialog({ kind: "benchmark" })} />
        : route === "releases" ? <ReleasesView workspace={workspace} onLoad={release => setDialog({ kind: "load", release })} />
        : created ? <ExperimentWizard key="create" workspace={workspace} onStart={start} />
        : run ? <ExperimentDetail key={run.id} run={run} now={now} workspace={workspace} onTrace={row => setDialog({ kind: "trace", run, row })}
          onPublish={() => setDialog({ kind: "publish", run })} />
        : <ExperimentList workspace={workspace} now={now} />}
      </main>
    </div>
    {dialog?.kind === "agent" && <AgentDialog onClose={close} onSave={(agent, agentReady) => {
      setWorkspace(previous => ({ ...previous, agent, agentReady })); close();
      setNotice(agentReady ? "锂电池研究 Agent 已接入" : "接入草稿已保存");
    }} />}
    {dialog?.kind === "benchmark" && <BenchmarkDialog onClose={close} onSave={() => {
      setWorkspace(previous => ({ ...previous, benchmarkReady: true })); close(); setNotice("锂电池 Benchmark 已导入");
    }} />}
    {dialog?.kind === "trace" && <TraceDrawer row={dialog.row} run={dialog.run} onClose={close} />}
    {dialog?.kind === "publish" && <PublishDialog run={dialog.run} releases={workspace.releases}
      onClose={close} onSubmit={tag => publish(dialog.run, tag)} />}
    {dialog?.kind === "load" && <VersionDialog release={dialog.release} workspace={workspace} onClose={close} onConfirm={() => {
      const tag = dialog.release.tag;
      setWorkspace(previous => ({ ...previous, activeTag: tag })); close();
      setNotice(`模拟业务加载完成，当前运行 ${tag}`);
    }} />}
    {dialog?.kind === "help" && <HelpDialog onClose={close} onReset={() => {
      setWorkspace(fixture); close(); go("experiments"); setNotice("已恢复锂电池演示数据");
    }} />}
    {notice && <div className="toast" role="status"><Activity size={17} />{notice}</div>}
  </div>;
}

function HelpDialog({ onClose, onReset }: { onClose: () => void; onReset: () => void }) {
  return <Modal title="原型说明" onClose={onClose}><div className="dialog-body help-content">
    <p>这里使用锂金属电池问答闭环的验证题、分数和精简后的实际 Trace。连接验证、实验进度、发布和回滚都在浏览器内模拟，新的操作会保存在本机。</p>
  </div><footer className="dialog-footer"><Button kind="quiet" onClick={onReset}><ArrowDownUp size={15} />重置演示</Button><Button kind="primary" onClick={onClose}>完成</Button></footer></Modal>;
}

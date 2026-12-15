"use client";

import { ArrowRight, ArrowUpRight, CloudDownload, GitBranch, GitCommitHorizontal, History, ShieldCheck, Tag } from "lucide-react";
import { useState } from "react";
import { harness, type Experiment, type Release, type Workspace } from "../demo";
import { Badge, Button, Modal, PageHeading } from "./ui";

function isRollback(release: Release, workspace: Workspace) {
  return workspace.releases.indexOf(release) > workspace.releases.findIndex(item => item.tag === workspace.activeTag);
}

export function ReleasesView({ workspace, onLoad }: { workspace: Workspace; onLoad: (release: Release) => void }) {
  const head = workspace.releases[0];
  const active = workspace.releases.find(item => item.tag === workspace.activeTag) ?? head;
  return <>
    <PageHeading title="发布与回滚" detail="分别追踪 Git 发布分支和业务实际加载的 Harness。" />
    <div className="release-grid"><ReleaseState label="Git 发布分支" release={head} icon="git" detail={harness.releaseBranch} />
      <ReleaseState label="业务当前加载" release={active} icon="active" detail={workspace.agent.name} /></div>
    {head.tag !== active.tag && <div className="callout blue-note release-note"><GitBranch size={18} />
      Git 最新版本为 <strong>{head.tag}</strong>，业务正在使用 <strong>{active.tag}</strong>。同步或回滚由业务加载本地版本。</div>}
    <section className="panel section-panel"><div className="section-head"><div><h2>发布历史</h2><p>每个 Tag 绑定一个正式发布 commit。</p></div></div>
      <div className="table-wrap"><table><thead><tr><th>版本</th><th>Commit</th><th>来源实验</th><th>状态</th><th>业务操作</th></tr></thead><tbody>
        {workspace.releases.map(release => <tr key={release.tag}><td><span className="version-tag mono"><Tag size={15} />{release.tag}</span></td>
          <td><code title={release.commit}>{release.commit.slice(0, 12)}</code></td><td><a className="text-link" href={`#run/${release.runId}`}>{release.runId}<ArrowUpRight size={13} /></a></td>
          <td><div className="release-badges">{release.tag === head.tag && <Badge tone="blue">分支头</Badge>}
            {release.tag === active.tag && <Badge tone="green">业务已加载</Badge>}{release.tag !== head.tag && release.tag !== active.tag && <Badge>历史版本</Badge>}</div></td>
          <td>{release.tag !== active.tag ? <Button onClick={() => onLoad(release)}>{isRollback(release, workspace) ? <History size={16} /> : <CloudDownload size={16} />}
            {release.tag === head.tag ? "同步到业务" : isRollback(release, workspace) ? "回滚到此版本" : "加载此版本"}</Button> : <span className="subtle">当前版本</span>}</td></tr>)}
      </tbody></table></div>
    </section>
  </>;
}

function ReleaseState({ label, release, icon, detail }: { label: string; release: Release; icon: "git" | "active"; detail: string }) {
  return <section className="panel release-state"><span className={`tile-icon ${icon === "active" ? "green-icon" : ""}`}>{icon === "git" ? <GitBranch size={21} /> : <ShieldCheck size={21} />}</span>
    <div><p>{label}</p><h2 className="mono">{release.tag} <code title={release.commit}>{release.commit.slice(0, 10)}</code></h2><small title={detail}>{detail}</small></div></section>;
}

export function PublishDialog({ run, releases, onClose, onSubmit }: { run: Experiment; releases: Release[]; onClose: () => void; onSubmit: (tag: string) => void }) {
  const next = Math.max(...releases.map(item => Number(item.tag.slice(1).split(".")[0]) || 0)) + 1;
  const [tag, setTag] = useState(`v${next}`);
  const duplicate = releases.some(item => item.tag === tag.trim());
  const valid = /^v[1-9]\d*(?:\.\d+\.\d+)?$/.test(tag.trim()) && !duplicate;
  return <Modal title="发布 Harness 版本" detail="已验收的候选将成为新的 Git 发布版本。" onClose={onClose}>
    <form onSubmit={event => { event.preventDefault(); if (valid) onSubmit(tag.trim()); }}>
      <div className="dialog-body form-grid"><div className="readout"><span>来源实验</span><strong>{run.name}</strong><span>候选 Commit</span><code>{run.commit.slice(0, 12)}</code>
        <span>当前 Git 版本</span><code>{releases[0].tag}</code></div>
        <label className="field">新版本 Tag<input autoFocus value={tag} onChange={event => setTag(event.target.value)} /></label>
        {!valid && <p className="error-text" role="alert">{duplicate ? "此 Tag 已存在。请选择新的版本号。" : "请填写 v3 或 v3.0.0 格式的版本号。"}</p>}
        <div className="callout blue-note"><GitCommitHorizontal size={17} />模拟发布会推进 Git 分支。业务版本需要另行同步。</div></div>
      <footer className="dialog-footer"><Button onClick={onClose}>取消</Button><Button kind="primary" type="submit" disabled={!valid}>确认模拟发布</Button></footer>
    </form>
  </Modal>;
}

export function VersionDialog({ release, workspace, onClose, onConfirm }: { release: Release; workspace: Workspace; onClose: () => void; onConfirm: () => void }) {
  const active = workspace.releases.find(item => item.tag === workspace.activeTag) ?? workspace.releases[0];
  const rollback = isRollback(release, workspace);
  return <Modal title={rollback ? "回滚业务版本" : "同步业务版本"} detail="业务将从本地版本目录加载目标 Tag。" onClose={onClose}>
    <div className="dialog-body form-grid">
      <div className="version-compare"><div><span>当前业务版本</span><strong className="mono">{active.tag}</strong><code title={active.commit}>{active.commit.slice(0, 12)}</code></div>
        <ArrowRight size={20} /><div><span>目标业务版本</span><strong className="mono">{release.tag}</strong><code title={release.commit}>{release.commit.slice(0, 12)}</code></div></div>
      <div className="callout"><GitBranch size={17} />Git 发布分支保留在 {workspace.releases[0].tag}。本操作模拟业务加载目标版本。</div>
    </div>
    <footer className="dialog-footer"><Button onClick={onClose}>取消</Button><Button kind={rollback ? "danger" : "primary"} onClick={onConfirm}>
      {rollback ? "确认模拟回滚" : "确认模拟同步"}</Button></footer>
  </Modal>;
}

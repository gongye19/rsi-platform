"use client";
import {useEffect,useState} from 'react';
import {Check,ChevronDown,Clock3,Info,Loader2,X} from 'lucide-react';
import {type Run} from '@/lib/console-types';
import {DEMO_MODE} from '@/lib/branding';
import {duration,type ModelUsage} from '@/lib/telemetry';
import {compactCount,observation,runStages} from '@/lib/run-observation';

const roles=[['execution','Execution'],['analysis','Analysis'],['evaluation','Scoring']] as const;
const fullCount=(value:number)=>value.toLocaleString('en-US');

export default function ExperimentProgress({run,connected}:{run:Run;connected:boolean}) {
  const {active,stage,progress,jobs,liveBatch,activity,paired}=observation(run);
  const [now,setNow]=useState(0);
  useEffect(()=>{
    const first=setTimeout(()=>setNow(Date.now()/1000),0);
    if(!active)return ()=>clearTimeout(first);
    const timer=setInterval(()=>setNow(Date.now()/1000),1000);
    return ()=>{clearTimeout(first);clearInterval(timer);};
  },[active]);
  const t=run.telemetry;
  const elapsed=active && connected && t?.started_at && now ? now-t.started_at : t?.elapsed_seconds;
  const last=t?.last_activity_at;
  const lastOutput=last?new Date(last*1000).toLocaleTimeString('en-GB'):'—';
  const halted=['failed','interrupted','stopped'].includes(run.state);
  const visibleRoles=roles.filter(([role])=>role!=='evaluation' || !!t?.usage.evaluation.requests);
  const missingUsage=t?Object.values(t.usage).reduce((total,usage)=>total+usage.missing_usage,0):0;
  const budget=run.budget;
  const budgetReady=budget?.used!=null && budget.total!=null && budget.total>0;
  const batchDone=liveBatch?(liveBatch.completed+liveBatch.failed):0;
  return <section className="experiment-observation" aria-label="Experiment progress and resources">
    <div className="run-overview">
      <div className="run-overview-heading"><h2>Run progress</h2><div className="run-overview-meta">
        <span className={`run-connection ${connected?'is-connected':''}`} role="img" aria-label={connected?(DEMO_MODE?'Simulated updates':'Connected'):'Disconnected'} title={connected?`${DEMO_MODE?'Simulated':'Live'} · updates every 3s · Last output ${lastOutput}`:'Disconnected · showing the last received data'}/>
        <span className="run-elapsed" title="Elapsed wall time"><Clock3 size={13} aria-hidden="true"/><span>{duration(elapsed)}</span></span>
      </div></div>
      <ol className="run-stage-track" aria-label="Experiment stages">{runStages.map(({label,description},index)=>{
        const done=index<stage;
        const current=index===stage;
        return <li key={label} className={done?'done':current?`current${halted?' is-halted':''}`:''} aria-current={current?'step':undefined} title={description}>
          <span className="stage-marker">{done?<Check size={12} aria-hidden="true"/>:current && halted?<X size={11} aria-hidden="true"/>:<span>{index+1}</span>}</span><span>{label}</span>
        </li>;
      })}</ol>
    </div>
    {active && <div className="run-live-work" aria-label="Current activity">
      <div className="run-live-heading"><div>{connected && run.state!=='queued' && <Loader2 size={14} className="animate-spin" aria-hidden="true"/>}<strong>{activity}</strong>{!!progress?.iteration && <span className="run-round">Round {String(progress.iteration).padStart(2,'0')}</span>}</div>
        {liveBatch && <span className="run-batch-count" title={`${liveBatch.version} · ${liveBatch.task_count} ${liveBatch.scope} tasks`}>{paired && <small>{liveBatch.version==='v0'?'Parent':'Candidate'}</small>}<b>{batchDone}</b><span>/ {liveBatch.total}</span><small>trials</small></span>}
        {!liveBatch && jobs.length>1 && <span className="run-job-count">{jobs.length} jobs</span>}
      </div>
      {liveBatch && <div className="run-batch-meter" role="progressbar" aria-label="Current evaluation batch" aria-valuemin={0} aria-valuemax={liveBatch.total} aria-valuenow={batchDone} aria-valuetext={`${liveBatch.completed} completed, ${liveBatch.failed} failed, ${liveBatch.total} total`}><span style={{width:`${Math.min(100,liveBatch.completed/liveBatch.total*100)}%`}}/>{liveBatch.failed>0 && <span className="run-batch-errors" style={{width:`${liveBatch.failed/liveBatch.total*100}%`}}/>}</div>}
      {!!liveBatch?.active.length && <div className="run-active-tasks">{liveBatch.active.map(task=><span key={`${task.task_id}-${task.trial}`} title={`Trial ${task.trial+1} · ${liveBatch.version}`}><span>{task.task_id.split('/').at(-1)}</span><small>{duration(now?now-task.started_at:null)}</small></span>)}</div>}
    </div>}
    <details className="run-resource-details">
      <summary aria-label="Resource usage details">
        <div className="run-resource-summary">
          <div className="run-budget-compact"><span>Budget</span><b title="TRAIN creation sessions used">{budgetReady?<>{budget.used}<small> / {budget.total}</small></>:'—'}</b>{budgetReady && <span className="run-budget-meter" role="meter" aria-label="TRAIN creation budget used" aria-valuemin={0} aria-valuemax={budget.total} aria-valuenow={budget.used}><i style={{width:`${Math.min(100,budget.used!/budget.total!*100)}%`}}/></span>}</div>
          {visibleRoles.map(([role,label])=><div key={role} className="run-usage-compact"><span><i className={`usage-dot is-${role}`}/>{label}</span><b title={t?.usage[role].requests?`${fullCount(t.usage[role].total_tokens)} reported tokens`:'No reported usage'}>{t?.usage[role].requests?compactCount(t.usage[role].total_tokens):'—'}<small>tokens</small></b></div>)}
        </div>
        <ChevronDown size={14} className="run-resource-chevron" aria-hidden="true"/>
      </summary>
      <div className="run-resource-expanded">
        <div className="run-usage-table-scroll"><table className="run-usage-table"><caption className="sr-only">Provider-reported model usage by role</caption><thead><tr><th scope="col">Role / model</th><th scope="col">Total tokens</th><th scope="col">Input</th><th scope="col">Output</th><th scope="col">Requests</th><th scope="col" title="Summed request durations including waiting and retries; concurrent calls overlap">API time</th><th scope="col">Failed / retried</th></tr></thead><tbody>{visibleRoles.map(([role,label])=><UsageRow key={role} label={label} usage={t?.usage[role]} model={role==='evaluation'?undefined:run.configuration?.models?.[role]?.model}/>)}</tbody></table></div>
        <div className="run-resource-footnote"><span>{budgetReady?`${budget.remaining ?? budget.total!-budget.used!} TRAIN sessions left`:'Budget not initialized'}{progress?` · ${progress.completed_trials} evaluated trials`:''}{progress?.reviewed_rounds?` · ${progress.reviewed_rounds} rounds reviewed`:''}</span><span>Last output <time dateTime={last?new Date(last*1000).toISOString():undefined}>{lastOutput}</time></span></div>
        {!!missingUsage && <p className="run-usage-note"><Info size={13} aria-hidden="true"/>{missingUsage} requests without usage. Totals include reported tokens only.</p>}
      </div>
    </details>
  </section>;
}

function UsageRow({label,usage,model}:{label:string;usage?:ModelUsage;model?:string}) {
  const observed=!!usage?.requests;
  const name=model || usage?.models.join(', ') || '—';
  return <tr><th scope="row"><strong>{label}</strong><span title={name}>{name}</span></th><td title="Provider-reported total; cached input tokens are included">{observed?fullCount(usage.total_tokens):'—'}</td><td>{observed?fullCount(usage.input_tokens):'—'}</td><td>{observed?fullCount(usage.output_tokens):'—'}</td><td>{observed?fullCount(usage.requests):'—'}</td><td title="Sum of request durations, including waiting and retries. Concurrent calls overlap.">{usage?.timed_requests?duration(usage.request_seconds):'—'}</td><td>{observed?`${usage.failed_requests} / ${usage.retries}`:'—'}</td></tr>;
}

import {stateLabels,type Run} from './console-types';
import {jobLabel} from './telemetry';

export const runStages = [
  {label:'Baseline',description:'Full TRAIN baseline'},
  {label:'Analyze',description:'Discovery and TRAIN evidence analysis'},
  {label:'Optimize',description:'TRAIN candidate optimization and validation'},
  {label:'TEST',description:'Held-out evaluation after the final version is frozen'},
] as const;
const activeStates = new Set(['running','stopping','queued']);

export function observation(run:Run) {
  const active=activeStates.has(run.state);
  const phase=run.phase?.id || 'baseline';
  const stage=run.state==='succeeded'?4:phase==='test'?3:phase==='evolution'||phase==='finalized'?2:['discovery','experience','analysis'].includes(phase)?1:0;
  const progress=run.telemetry?.progress;
  const jobs=progress?.active_jobs || [];
  const batch=progress?.batch;
  // A completed previous batch must not masquerade as live work during analysis.
  const liveBatch=active && run.state!=='queued' && batch &&
    (batch.active.length>0 || jobs.some(job=>job.id.startsWith('rollout-'))) &&
    batch.completed+batch.failed<batch.total ? batch : undefined;
  const preflight=jobs.some(job=>job.id.includes('channel-preflight'));
  const paired=jobs.some(job=>job.id.includes('confirm'));
  const activity=!active ? stateLabels[run.state] || run.state : run.state==='queued' ? 'Waiting for worker' : run.state==='stopping' ? 'Stopping' : liveBatch ? preflight?'Checking component loading':liveBatch.scope==='TEST'?'Evaluating held-out tasks':paired?'Comparing versions · TRAIN':'Evaluating TRAIN tasks' : jobs.length ? jobLabel(jobs.at(-1)!.id) : run.phase?.label || 'Preparing run';
  const batchRole=paired && liveBatch ? /-parent-[^/]+(?:_k\d+)?$/.test(liveBatch.id) ? 'Previous' : 'New' : undefined;
  return {active,stage,progress,jobs,liveBatch,activity,paired,batchRole};
}

const compactFormat=new Intl.NumberFormat('en-US',{notation:'compact',maximumFractionDigits:1});
export function compactCount(value:number) {return compactFormat.format(value);}

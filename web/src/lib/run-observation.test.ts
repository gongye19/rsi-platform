import {test} from 'node:test';
import assert from 'node:assert/strict';
import type {Run} from './console-types';
import type {ModelUsage} from './telemetry';
import {compactCount,observation} from './run-observation';

function usage():ModelUsage {return {requests:0,input_tokens:0,output_tokens:0,total_tokens:0,cached_input_tokens:0,missing_usage:0,failed_requests:0,request_seconds:0,timed_requests:0,retries:0,models:[]};}
function run():Run {return {id:'observation-test',state:'running',error:'',attempt:1,read_only:0,created:1,updated:2,phase:{id:'evolution',label:'Evolution',initial_ready:true},baseline_metrics:{},tests:{},budget:{used:86,total:200,remaining:114},configuration:{},iteration_history:[],telemetry:{checked_at:100,started_at:1,finished_at:null,elapsed_seconds:99,last_activity_at:99,usage:{execution:usage(),analysis:usage(),evaluation:usage()},progress:{iteration:2,reviewed_rounds:1,active_jobs:[{id:'rollout-iteration-02-candidate-02',started_at:10}],batch:{id:'batch',scope:'TRAIN',version:'candidate-02',total:10,task_count:5,completed:3,failed:0,started_at:10,updated_at:99,active:[{task_id:'FDA0030',trial:0,started_at:50}]},completed_trials:18,failed_trials:0,batch_count:3}}};}

test('overall stage and live batch remain separate from budget consumption',()=>{
 const value=run(),view=observation(value);
 assert.equal(view.stage,2);assert.equal(view.liveBatch?.completed,3);
 value.budget.used=199;
 assert.equal(observation(value).stage,2);assert.equal(observation(value).liveBatch?.completed,3);
});

test('completed previous evaluations do not appear as current analysis progress',()=>{
 const value=run();value.phase!.id='analysis';
 value.telemetry!.progress.batch!.active=[];value.telemetry!.progress.batch!.completed=10;
 value.telemetry!.progress.active_jobs=[{id:'experience-compare-iteration-02',started_at:50}];
 const view=observation(value);
 assert.equal(view.liveBatch,undefined);assert.equal(view.activity,'Extracting experience');assert.equal(view.stage,1);
});

test('component preflight and paired confirmation are identified by real active jobs',()=>{
 const value=run();value.telemetry!.progress.active_jobs[0].id='rollout-iteration-02-candidate-02-channel-preflight';
 assert.equal(observation(value).activity,'Checking component loading');
 value.telemetry!.progress.active_jobs[0].id='rollout-iteration-02-confirm-candidate-02';
 assert.equal(observation(value).activity,'Comparing versions · TRAIN');assert.equal(observation(value).paired,true);
});

test('terminal and queued states cannot show a stale running batch',()=>{
 const value=run();value.state='succeeded';
 assert.equal(observation(value).stage,4);assert.equal(observation(value).liveBatch,undefined);assert.equal(observation(value).active,false);
 value.state='failed';assert.equal(observation(value).activity,'Failed');assert.equal(observation(value).liveBatch,undefined);
 value.state='queued';assert.equal(observation(value).activity,'Waiting for worker');assert.equal(observation(value).liveBatch,undefined);
});

test('finished batches with failed trials are not displayed as still running',()=>{
 const value=run();Object.assign(value.telemetry!.progress.batch!,{completed:9,failed:1,active:[]});
 assert.equal(observation(value).liveBatch,undefined);
});

test('compact tokens remain readable without converting zero into missing usage',()=>{
 assert.equal(compactCount(15945218),'15.9M');assert.equal(compactCount(4732477),'4.7M');assert.equal(compactCount(0),'0');
});

// The retained parent can be an adopted candidate, not only the original v0.
test('comparison labels use the actual parent batch identity rather than assuming v0',()=>{
 const value=run();value.telemetry!.progress.active_jobs[0].id='rollout-iteration-03-confirm-candidate-03';
 const batch=value.telemetry!.progress.batch!;batch.version='candidate-02';
 batch.id='train/run/rollout_artifacts/benchmark_groups/run_iteration-03-confirm-candidate-03-parent-candidate-02_k2';
 assert.equal(observation(value).batchRole,'Previous');
 batch.version='candidate-03';batch.id='train/run/rollout_artifacts/benchmark_groups/run_iteration-03-confirm-candidate-03_k2';
 assert.equal(observation(value).batchRole,'New');
});

"use client";
import {useEffect, useState, type CSSProperties, type ReactNode} from 'react';
import {Check, ChevronDown, Loader2, ShieldCheck} from 'lucide-react';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Select, SelectTrigger, SelectValue, SelectContent, SelectItem} from '@/components/ui/select';
import {DEMO_MODE} from '@/lib/branding';
import {COMPONENT_COLORS} from '@/lib/component-types';
import {componentLabels, componentPolicyForRun, platformRead, type Options, type Parameter, type Preview, type Settings, type DatasetOptions} from '@/lib/console-types';
const primary = new Set(['HAI_TOTAL_CREATION_BUDGET','HAI_TRAIN_ROLLOUT_REPEATS','HAI_TEST_ROLLOUT_REPEATS','HAI_MAX_ROLLOUT_CONCURRENCY','HAI_MAX_ANALYSIS_CONCURRENCY','HAI_PROVIDER_MAX_CONCURRENCY']);
type FormSettings = Omit<Settings, 'parameters'> & {parameters: Record<string, string>};
export default function ExperimentConfiguration({options, profiles, busy, error, onSubmit, onCancel}: {
  options: Options | null; profiles: string[]; busy: boolean; error: string;
  onSubmit: (profile: string, settings: Settings) => Promise<void>; onCancel: () => void;
}) {
  const [profile, setProfile] = useState('');
  const [benchmarkChoice,setBenchmarkChoice] = useState('');
  const [preview, setPreview] = useState<Preview | null>(null);
  const [settings, setSettings] = useState<FormSettings | null>(null);
  const [localError, setLocalError] = useState('');
  const [datasetOptions,setDatasetOptions]=useState<DatasetOptions | null>(null);
  const [datasetError,setDatasetError]=useState('');
  const selectedProfile = profile || (profiles.includes('crm-local.toml') ? 'crm-local.toml' : profiles[0] || '');
  useEffect(() => {
    if (!selectedProfile) return;
    const abort = new AbortController();
    void platformRead<Preview>('?' + new URLSearchParams({profiles:'1',name:selectedProfile}), {signal:abort.signal})
      .then(value => {if(abort.signal.aborted)return;setPreview(value); setSettings({dataset:value.dataset ?? {domain:'all',train_count:0,test_count:0},models:value.model_selection, components:{...value.components,proposal_only:value.components.proposal_only ?? options?.proposal_only ?? []}, parameters:Object.fromEntries(Object.entries(value.parameters).map(([key, number]) => [key, String(number)])), initial_harness:value.initial_harness_selection || value.initial_harness || '', full_evaluation:value.mode === 'train' && !!value.full_evaluation}); setLocalError('');})
      .catch(e => {if (!abort.signal.aborted) setLocalError((e as Error).message);});
    return () => abort.abort();
  }, [selectedProfile,options?.proposal_only]);
  function toggleComponent(id: string) {
    if (!settings || !options) return;
    const allowed = settings.components.allowed.includes(id) ? settings.components.allowed.filter(x => x !== id) : [...settings.components.allowed,id];
    setSettings({...settings,components:{...settings.components,allowed,denied:options.components.filter(c => !allowed.includes(c.id)).map(c => c.id)}});
  }
  const defaultBenchmark = preview?.benchmark_selection || preview?.benchmark || '';
  const selectedChoice = benchmarkChoice || defaultBenchmark;
  const benchmark = selectedChoice;
  const subset = settings?.dataset?.subset;
  useEffect(() => {
    if (!benchmark.trim()) return;
    const abort=new AbortController();
    const timer=setTimeout(() => {
      setDatasetOptions(null);setDatasetError('');
      void platformRead<DatasetOptions>('?'+new URLSearchParams({dataset:'1',benchmark,...(subset?{subset}:{})}),{signal:abort.signal})
        .then(value => {if (abort.signal.aborted)return;setDatasetOptions(value);setSettings(current=>{
          if(!current)return current;
          const choice=current.dataset ?? {domain:'all',train_count:0,test_count:0};
          const selected=value.domains.find(row=>row.id===(value.grouping==='benchmark'?'all':choice.domain)) || value.domains[0];
          return {...current,dataset:{...choice,domain:selected?.id || 'all',train_count:choice.train_count || selected?.train_available || 0,test_count:choice.test_count || selected?.test_available || 0}};
        });})
        .catch(e => {if (!abort.signal.aborted) setDatasetError((e as Error).message);});
    },0);
    return () => {abort.abort();clearTimeout(timer);};
  },[benchmark,selectedChoice,selectedProfile,subset]);
  const dataset=settings?.dataset ?? {domain:'all',train_count:0,test_count:0};
  const pool=datasetOptions?.domains.find(row=>row.id===dataset.domain);
  const trainCount=dataset.train_count;
  const testCount=dataset.test_count;
  const datasetIssue=datasetError || (!pool && datasetOptions ? 'Choose a domain for this benchmark.' :
    preview?.mode==='train' && pool && trainCount<(datasetOptions?.minimum_train_count ?? 5) ? `Evolution requires at least 5 training tasks. This selection has ${trainCount}.` :
    pool && (trainCount>pool.train_available || testCount>pool.test_available) ? 'Task count exceeds the available pool.' :
    pool && (settings?.full_evaluation || preview?.mode!=='train') && testCount===0 ? 'This domain has no test tasks. Choose another domain or disable final TEST evaluation.' : '');
  function selectBenchmark(value:string) {
    setBenchmarkChoice(value);setDatasetOptions(null);setDatasetError('');
    if (settings) setSettings({...settings,dataset:{domain:'all',train_count:0,test_count:0}});
  }
  const modelOptions = preview?.model_options ?? options?.models ?? [];
  const selectableModels = new Set(modelOptions.filter(model => model.configured).map(model => model.id));
  const validExecution = preview?.business_agent
    ? settings?.models.execution === 'business_agent'
    : selectableModels.has(settings?.models.execution ?? '');
  const invalidModels = !settings || !validExecution || !selectableModels.has(settings.models.analysis);
  const invalidParameters = options?.parameters.some(parameter => {
    const value = settings?.parameters[parameter.key] ?? String(parameter.default);
    const number = Number(value);
    return value.trim() === '' || !Number.isInteger(number) || number < parameter.min || number > parameter.max;
  });
  function renderParameter(parameter: Parameter) {
    return <ConfigField key={parameter.key} label={parameter.label} hint={`${parameter.min}–${parameter.max}`}>
      <Input aria-label={parameter.label} type="number" disabled={busy} required min={parameter.min} max={parameter.max} step={1}
        value={settings?.parameters[parameter.key] ?? String(parameter.default)}
        onChange={event => {
          const value = event.currentTarget.value;
          setSettings(current => current && {...current, parameters:{...current.parameters,[parameter.key]:value}});
        }}/>
    </ConfigField>;
  }
  return <section className="console-config-editor" aria-label="Experiment configuration">
    <form className="console-config-form" onSubmit={event => {
      event.preventDefault();
      if (!settings || !options || !datasetOptions || datasetIssue || invalidModels || invalidParameters || preview?.readiness !== 'ready') return;
      const parameters = Object.fromEntries(Object.entries(settings.parameters).map(([key,value]) => [key, Number(value)]));
      void onSubmit(selectedProfile, {...settings, benchmark, parameters, components:componentPolicyForRun(settings.components,options.experimental_fields)});
    }}>
      <div className="console-config-scroll">
        {(error || localError) && <div className="console-alert" role="alert">{error || localError}</div>}
        <section className="config-section"><h3>Experiment setup</h3>
          <ConfigField label="Runtime profile" hint="Agent connection and environment."><Select value={selectedProfile} onValueChange={value=>{setProfile(value);setBenchmarkChoice('');setDatasetOptions(null);setPreview(null);setSettings(null);}} disabled={busy}><SelectTrigger aria-label="Runtime profile"><SelectValue placeholder="Select a profile"/></SelectTrigger><SelectContent>{profiles.map(p=><SelectItem key={p} value={p}>{p}</SelectItem>)}</SelectContent></Select></ConfigField>
          <ConfigField label="Benchmark" hint="Available in benchmarks/."><Select value={selectedChoice} onValueChange={selectBenchmark} disabled={busy || !options || !preview}><SelectTrigger aria-label="Benchmark"><SelectValue placeholder="Select a benchmark"/></SelectTrigger><SelectContent>{options?.benchmarks.map(row=><SelectItem key={row.id} value={row.id}>{row.label}</SelectItem>)}</SelectContent></Select></ConfigField>
          {settings && preview && <div className="config-benchmark-options">
            {datasetOptions && datasetOptions.grouping!=='benchmark' && datasetOptions.domains.length>1 && <ConfigField label="Domain" hint={datasetOptions.grouping==='database'?'Grouped by database.':'Provided by this benchmark.'}><Select value={dataset.domain} disabled={busy} onValueChange={value=>{const selected=datasetOptions.domains.find(row=>row.id===value);setSettings({...settings,dataset:{domain:value,train_count:selected?.train_available || 0,test_count:selected?.test_available || 0}});}}><SelectTrigger aria-label="Task domain"><SelectValue/></SelectTrigger><SelectContent>{datasetOptions.domains.map(row=><SelectItem key={row.id} value={row.id}>{row.label}</SelectItem>)}</SelectContent></Select></ConfigField>}
            <div className="config-grid config-numbers">
              <ConfigField label="Training tasks" hint={pool?`${pool.train_available} available`:'Loading…'}><Input aria-label="Training tasks" type="number" step={1} min={preview.mode==='train'?5:0} max={pool?.train_available} required disabled={busy || !pool || pool.train_available===0} value={trainCount} onChange={e=>setSettings({...settings,dataset:{...dataset,train_count:Number(e.target.value)}})}/></ConfigField>
              <ConfigField label="Test tasks" hint={pool?`${pool.test_available} available`:'Loading…'}><Input aria-label="Test tasks" type="number" step={1} min={pool?.test_available?1:0} max={pool?.test_available} required disabled={busy || !pool || pool.test_available===0} value={testCount} onChange={e=>setSettings({...settings,dataset:{...dataset,test_count:Number(e.target.value)}})}/></ConfigField>
            </div>{datasetIssue && <p className="console-alert" role="alert">{datasetIssue}</p>}
          </div>}
          {settings && <ConfigField label="Initial Harness" hint="Available in harnesses/. Empty starts from scratch."><Select value={settings.initial_harness || 'empty'} disabled={busy} onValueChange={value=>setSettings({...settings,initial_harness:value==='empty'?'':value})}><SelectTrigger aria-label="Initial Harness"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="empty">Empty Harness</SelectItem>{options?.harnesses?.map(row=><SelectItem key={row.id} value={row.id}>{row.label}</SelectItem>)}{settings.initial_harness && !options?.harnesses?.some(row=>row.id===settings.initial_harness) && <SelectItem value={settings.initial_harness}>Configured Harness</SelectItem>}</SelectContent></Select></ConfigField>}
        </section>
        {options && settings && preview ? <>
          <section className="config-section"><h3>Model connections</h3>
            <div className="config-grid">{(['execution','analysis'] as const).map(role => {
              const managed = role === 'execution' && preview.business_agent;
              const label = role === 'execution' ? 'Execution model' : 'Analysis model';
              return <ConfigField key={role} label={label} hint={role === 'execution' ? 'Solves benchmark tasks.' : 'Analyzes traces and proposes improvements.'}>
                <Select value={settings.models[role]} disabled={busy || managed || modelOptions.length === 0} onValueChange={value => setSettings({...settings,models:{...settings.models,[role]:value}})}>
                  <SelectTrigger aria-label={label}><SelectValue placeholder="Select a model"/></SelectTrigger>
                  <SelectContent>{managed ? <SelectItem value="business_agent">Managed by business agent</SelectItem> : modelOptions.map(model => <SelectItem key={model.id} value={model.id} disabled={!model.configured}>{model.label}{!model.configured ? ' · Key unavailable' : ''}</SelectItem>)}</SelectContent>
                </Select>
              </ConfigField>;
            })}</div>
            {selectableModels.size === 0 && <p className="config-note" role="status">No models available. Check the provider configuration on the server.</p>}
            <p className="config-note"><ShieldCheck size={13}/>{DEMO_MODE ? 'Demo settings only. No credentials, model calls or business connections are used.' : 'Credentials stay on the server. The benchmark defines its scorer separately.'}</p>
          </section>
          <section className="config-section"><div className="config-section-heading"><h3>Editable components <b>{settings.components.allowed.length}/16</b></h3><div><Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setSettings({...settings,components:{...settings.components,allowed:options.components.map(c => c.id),denied:[]}})}>Select all</Button><Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setSettings({...settings,components:{...settings.components,allowed:[],denied:options.components.map(c => c.id)}})}>Clear</Button></div></div><p className="config-note">Allowed components remain subject to discovery and runtime preflight.</p><div className="config-components">{options.components.map((c,i) => <label key={c.id} style={{'--component-color':COMPONENT_COLORS[i % COMPONENT_COLORS.length]} as CSSProperties} className={settings.components.allowed.includes(c.id) ? 'is-selected' : ''}><input type="checkbox" disabled={busy} checked={settings.components.allowed.includes(c.id)} onChange={() => toggleComponent(c.id)}/><span className="config-component-dot"/><span className="config-component-name">{componentLabels[c.id] || c.id}</span><span className="config-check"><Check size={11}/></span></label>)}</div>{settings.components.allowed.length === 0 && <p className="config-note">No component edits are allowed. This run can only retain its initial Harness.</p>}</section>
          <section className="config-section config-declarations"><div className="config-section-heading"><h3>Declaration-only components <b>{settings.components.proposal_only?.length ?? 0}/{options.proposal_only.length}</b></h3><div><Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setSettings({...settings,components:{...settings.components,proposal_only:[...options.proposal_only]}})}>Select all</Button><Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setSettings({...settings,components:{...settings.components,proposal_only:[]}})}>Clear</Button></div></div><p className="config-note">Allow analysis to describe recommendations for these fixed components. The optimizer cannot edit or apply them.</p><div className="config-components config-declaration-options">{options.proposal_only.map(id => <label key={id} className={settings.components.proposal_only?.includes(id) ? 'is-selected' : ''}><input type="checkbox" disabled={busy} checked={settings.components.proposal_only?.includes(id) ?? false} onChange={() => {const selected=settings.components.proposal_only ?? [];setSettings({...settings,components:{...settings.components,proposal_only:selected.includes(id)?selected.filter(value=>value!==id):[...selected,id]}});}}/><span className="config-component-name">{componentLabels[id] || id}</span><span className="config-check"><Check size={11}/></span></label>)}</div></section>
          <section className="config-section"><h3>Evolution settings</h3><div className="config-grid config-numbers">{options.parameters.filter(p => primary.has(p.key)).map(renderParameter)}</div><p className="config-note">Creation budget covers TRAIN sessions; it is not a total cost limit.</p><details className="config-advanced"><summary><ChevronDown size={13}/>Advanced settings</summary><div className="config-grid config-numbers">{options.parameters.filter(p => !primary.has(p.key) && (!preview.business_agent || p.key !== 'HAI_CRM_TIMEOUT_S')).map(renderParameter)}</div></details></section>
          {preview.mode === 'train' && <label className="config-test"><input type="checkbox" disabled={busy} checked={settings.full_evaluation} onChange={e => setSettings({...settings,full_evaluation:e.target.checked})}/><span><strong>Evaluate on TEST after training</strong><small>Runs when training selects a new Harness.</small></span></label>}
          {preview.readiness !== 'ready' && <div className="console-alert">This profile is not ready. Complete the business, data and trace integration before starting. Select a ready profile to continue.</div>}
        </> : <div className="config-loading"><Loader2 size={17} className="animate-spin"/>Loading server configuration…</div>}
      </div><footer className="console-config-footer"><Button type="button" variant="outline" disabled={busy} onClick={onCancel}>Cancel</Button><Button type="submit" disabled={busy || !settings || !benchmark.trim() || invalidModels || invalidParameters || !datasetOptions || !!datasetIssue || preview?.readiness !== 'ready'}>{busy && <Loader2 size={14} className="animate-spin"/>}Start run</Button></footer>
    </form>
  </section>;
}

function ConfigField({label,hint,className = "",children}: {label:string;hint?:string;className?:string;children:ReactNode}) {
  return <label className={`config-field ${className}`}><span className="config-field-label"><span>{label}</span>{hint && <small>{hint}</small>}</span>{children}</label>;
}

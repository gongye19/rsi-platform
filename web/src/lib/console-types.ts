import type {Telemetry} from './telemetry';
export type DatasetSettings = {domain: string; train_count: number; test_count: number; subset?: string};
export type DatasetOptions = {benchmark:string;cell:string;grouping:string;minimum_train_count:number;train_available:number;test_available:number;domains:{id:string;label:string;train_available:number;test_available:number}[]};
export type DatasetSelection = {domain:string;train:string[];test:string[];grouping:string;train_available:number;test_available:number;source_fingerprint:string};
export type Metrics = {mean_reward?: number; primary_metric?: string; pass_at_1?: number; trial_success_count?: number; trial_count?: number; task_count?: number};
export type Policy = {allowed: string[]; denied: string[]; experimental_fields: string[]; proposal_only?: string[]};
/** The console selects whole channels; supported experimental fields follow their owner. */
export function componentPolicyForRun(policy: Policy, experimentalFields: readonly string[]): Policy {
  return {...policy, experimental_fields: policy.allowed.includes('experimental_policies') ? [...experimentalFields] : []};
}
export type Connection = {model?: string; managed_by?: string; api?: string};
export type Settings = {dataset?: DatasetSettings; benchmark?: string; models: {execution: string; analysis: string}; components: Policy; parameters: Record<string, number>; initial_harness: string; full_evaluation: boolean};
export type Configuration = {dataset?: DatasetSettings; dataset_selection?: DatasetSelection; benchmark?: string; models?: {execution?: Connection; analysis?: Connection}; components?: Policy; parameters?: Record<string, number>; initial_harness?: string; full_evaluation?: boolean};
export type TestResult = {metrics: Metrics; repeats?: number; reused_initial?: boolean};
export type Run = {telemetry?:Telemetry;id: string; state: string; error: string; attempt: number; read_only: number; created: number; updated: number; stage?: string; phase?: {id: string; label: string; checkpoint?: string; initial_ready: boolean}; selected_version?: string; baseline_metrics: Metrics; tests: {initial?: TestResult; selected?: TestResult; skipped_unchanged?: boolean}; budget: {used?: number; total?: number; remaining?: number}; configuration: Configuration; iteration_history: {iteration: number; candidate_version: string; review_decision: string; review_rationale: string; rollout_metrics?: Metrics; evaluation_mode?: string}[]};
export type Artifact = {root: number; path: string; bytes: number};
export type Event = {seq: number; kind: string; at: number; payload: unknown};
export type Parameter = {key: string; label: string; default: number; min: number; max: number};
export type Options = {harnesses?: {id:string;label:string;path?:string}[]; benchmarks: {id:string;label:string}[]; models: {id: string; label: string; model: string; configured: boolean}[]; components: {id: string; name: string}[]; proposal_only: string[]; experimental_fields: string[]; parameters: Parameter[]};
export type Preview = Configuration & {model_options?: Options['models']; initial_harness_selection?:string; benchmark_selection?: string; model_selection: Settings['models']; components: Policy; parameters: Record<string, number>; readiness: string; business_agent: boolean; mode: string};
export const stateLabels: Record<string, string> = {draft: 'Draft', queued: 'Queued', running: 'Running', stopping: 'Stopping', stopped: 'Stopped', failed: 'Failed', interrupted: 'Interrupted', succeeded: 'Completed'};
export const componentLabels: Record<string, string> = {
  instructions_rules: 'Standing rules', system_prompt: 'System prompt', skills: 'Skills', agent_definitions: 'Agent definitions',
  execution_policy: 'Execution & scheduling', tool_description: 'Tool descriptions', tool_parameter_description: 'Tool parameters',
  tool_availability: 'Tool availability', permissions: 'Permissions', commands: 'Commands', reference_sources: 'Reference sources',
  context_management: 'Context management', custom_tools: 'Custom tools', plugin_tool_system: 'Plugin logic', mcp_servers: 'MCP integration', experimental_policies: 'Experimental policies',
  model_provider: 'Model / provider', runtime_env: 'Runtime environment', file_attachments: 'File attachments', tool_return: 'Tool outputs', diagnostic: 'Diagnostics',
};
export function metric(m?: Metrics) {const score = m?.primary_metric === 'mean_reward' ? m.mean_reward : m?.pass_at_1; return score == null ? '—' : `${(score * 100).toFixed(1)}%`;}
export function counts(m?: Metrics) {return m?.trial_count == null ? 'No measurements' : m.primary_metric === 'mean_reward' ? `Mean score · ${m.trial_count} trials` : `${m.trial_success_count ?? '?'} / ${m.trial_count} trials`;}
export class PlatformError extends Error {constructor(message: string, public status: number) {super(message);this.name='PlatformError';}}
export async function platformRead<T>(query = '', init?: RequestInit): Promise<T> {
  if (process.env.NEXT_PUBLIC_RSI_DEMO === '1') {
    const {demoRequest} = await import('./demo-platform');
    return demoRequest<T>(query,init);
  }
  const response = await fetch('/api/platform' + query, {cache: 'no-store', ...init});
  const data = await response.json();
  if (!response.ok) throw new PlatformError(data.error || 'The request failed. Please try again.',response.status);
  return data;
}

import os
from urllib.parse import urlsplit
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from harnesslens.harnesses.business_agent import AgentError, load_config
from harnesslens.harnesses.business_serve import BusinessRunJournal, OpenCodeServeClient, ReconciliationRequired
from harnesslens.harnesses.opencode_components import OPENCODE_VERSION, PROTOCOL


@pytest.fixture
def serve(tmp_path, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        calls = []
        fail_prompt = False
        version = OPENCODE_VERSION
        def reply(self, value, status=200):
            self.send_response(status);self.end_headers();self.wfile.write(json.dumps(value).encode())
        def do_GET(self):
            self.calls.append((self.command, urlsplit(self.path).path, dict(self.headers), None))
            self.reply({'healthy': True, 'version': self.version} if urlsplit(self.path).path == '/global/health' else [])
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            self.calls.append((self.command, urlsplit(self.path).path, dict(self.headers), body))
            if urlsplit(self.path).path == '/session': self.reply({'id':'ses_test', 'directory':'/isolated/request'})
            elif urlsplit(self.path).path.endswith('/abort'): self.reply(True)
            elif self.fail_prompt:self.reply({'error':'uncertain after dispatch'},503)
            else:self.reply({'info':{'id':'msg_test'},'parts':[{'type':'text','text':'answer'}]})
        def log_message(self,*_):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setenv('TEST_SERVE_PASSWORD','do-not-persist')
    client=OpenCodeServeClient(f'http://127.0.0.1:{server.server_address[1]}','/isolated/request',password_env='TEST_SERVE_PASSWORD')
    try:yield client,Handler
    finally:server.shutdown();server.server_close();thread.join()


def journal(tmp_path):
    return BusinessRunJournal(tmp_path,request_id='request-1',harness_version='candidate-1',harness_digest='digest',payload={'prompt':'public question'})


def envelope():
    return {'request_id':'request-1','harness_version':'candidate-1','harness_digest':'digest','session_id':'ses_test','opencode_version':OPENCODE_VERSION,'component_protocol':PROTOCOL,
            'answer':'answer','messages':[{'info':{'role':'assistant','sessionID':'ses_test'},'parts':[{'type':'text','text':'answer'}]}],
            'api_calls':[{'request':{'messages':[{'role':'user','content':'public question'}]},'response':{'choices':[]}}],
            'usage':{'total_tokens':5},'runtime_report':{'schema':'harnesslens.channel-load-report.v1','harness':'opencode'}}


def test_session_dispatch_cache_and_identity_prevent_duplicate_submissions(serve,tmp_path):
    client,handler=serve
    with journal(tmp_path).locked() as job:
        job.dispatch(client,'public question',provider='fixed',model='fixed-model')
        job.complete(envelope())
    before=len(handler.calls)
    with journal(tmp_path).locked() as job:assert job.cached_result()==envelope()
    assert len(handler.calls)==before
    assert all({k.lower():v for k,v in headers.items()}.get('x-opencode-directory')=='/isolated/request' for _,_,headers,_ in handler.calls)
    assert [body['model'] for _,path,_,body in handler.calls if path.endswith('/message')]==[{'providerID':'fixed','modelID':'fixed-model'}]
    assert 'do-not-persist' not in ''.join(p.read_text() for p in tmp_path.rglob('*.json'))
    changed=BusinessRunJournal(tmp_path,request_id='request-1',harness_version='candidate-2',harness_digest='new',payload={})
    with pytest.raises(AgentError,match='identity changed'):
        with changed.locked():pass


def test_uncertain_remote_call_is_reconciled_without_repeating_prompt(serve,tmp_path):
    client,handler=serve;handler.fail_prompt=True
    with journal(tmp_path).locked() as job:
        with pytest.raises(AgentError):job.dispatch(client,'public question',provider='fixed',model='m')
    with journal(tmp_path).locked() as job:
        with pytest.raises(ReconciliationRequired):job.dispatch(client,'public question',provider='fixed',model='m')
        job.reconcile_session({'id':'ses_test','directory':client.directory,'metadata':job.identity})
        job.complete(envelope())
    assert len([path for _,path,_,_ in handler.calls if path.endswith('/message')])==1


def test_cancel_and_wrong_session_do_not_create_a_replacement(serve,tmp_path):
    client,handler=serve
    with journal(tmp_path).locked() as job:
        job.dispatch(client,'question',provider='fixed',model='m')
        bad=envelope();bad['session_id']='ses_other'
        with pytest.raises(AgentError,match='another session'):job.complete(bad)
        assert job.cancel(client) is True
        assert job.state['status']=='cancellation_requested'
    with journal(tmp_path).locked() as job:
        with pytest.raises(ReconciliationRequired):job.dispatch(client,'question',provider='fixed',model='m')
    assert len([path for _,path,_,_ in handler.calls if path=='/session'])==1


def test_unknown_runtime_and_missing_evidence_stop_before_claiming_completion(serve,tmp_path):
    client,handler=serve;handler.version='wrong-version'
    with journal(tmp_path).locked() as job:
        with pytest.raises(AgentError,match='pinned OpenCode'):job.dispatch(client,'question',provider='fixed',model='m')
        assert job.state['status']=='prepared'
    assert not [x for x in handler.calls if x[0]=='POST']
    handler.version=OPENCODE_VERSION
    with journal(tmp_path).locked() as job:
        job.dispatch(client,'question',provider='fixed',model='m')
        bad=envelope();bad['api_calls']=[]
        with pytest.raises(AgentError,match='Actual provider'):job.complete(bad)


def test_draft_adapter_fails_before_any_network_request(tmp_path):
    path=tmp_path/'draft.toml';path.write_text('[agent]\nreadiness="draft"\ntype="http"\nurl=""\n')
    with pytest.raises(ValueError,match='draft'):load_config(path)


def test_collector_keeps_real_trace_usage_and_rejects_cross_session_or_missing_usage(tmp_path, monkeypatch):
    from harnesslens.harnesses.business_serve import collect_result
    class Client:
        directory=str(tmp_path)
        def messages(self,sid):return [{'info':{'sessionID':sid,'role':'assistant'},'parts':[{'type':'text','text':'Actual answer'}]}]
    monkeypatch.setattr('harnesslens.harnesses.opencode_execution.refresh_report',lambda *args:[])
    path=tmp_path/'api_calls.jsonl'
    row={'session_id':'ses_test','request':{'messages':[]},'response':{'choices':[]},'usage':{'total_tokens':5}}
    path.write_text(json.dumps(row)+'\n')
    report={'schema':'harnesslens.channel-load-report.v1','harness':'opencode'}
    identity={'request_id':'r','harness_version':'v','harness_digest':'d'}
    result=collect_result(Client(),session_id='ses_test',identity=identity,api_calls_path=path,runtime_report=report)
    assert result['answer']=='Actual answer' and result['usage']['total_tokens']==5
    assert result['api_calls']==[row] and result['harness_receipt']['request_id']=='r'
    row['session_id']='ses_wrong';path.write_text(json.dumps(row))
    with pytest.raises(AgentError,match='another session'):collect_result(Client(),session_id='ses_test',identity=identity,api_calls_path=path,runtime_report=report)
    row['session_id']='ses_test';row['usage']={};path.write_text(json.dumps(row))
    with pytest.raises(AgentError,match='missing token usage'):collect_result(Client(),session_id='ses_test',identity=identity,api_calls_path=path,runtime_report=report)


def test_unfilled_integration_check_never_opens_network(monkeypatch):
    from scripts.check_business_integration import inspect
    def forbidden(*args,**kwargs):raise AssertionError('No network during draft check')
    monkeypatch.setattr('urllib.request.build_opener',forbidden)
    result=inspect('examples/agents/company-serve-draft.toml','examples/business/serve-deployment.toml')
    assert result['executed'] is False and result['business_service_verified'] is False
    assert 'tool_environment.remote_fda_adapter' in result['missing']
    assert 'serve.url' in result['missing']
    assert 'serve.password_env' in result['missing']
    assert 'agent.token_env or headers_env' in result['missing']


@pytest.mark.skipif(os.environ.get('HAI_RUN_BUSINESS_SERVE_PROBE') != '1', reason='opt in: pinned local OpenCode with a localhost mock model only')
def test_pinned_native_serve_accepts_client_session_and_prompt(tmp_path, monkeypatch):
    import re
    import subprocess
    import time
    from test_opencode_version import _Model
    from harnesslens.core.config import resolve_opencode_binary
    from harnesslens.harnesses.native_harness_driver import stop_process
    model=ThreadingHTTPServer(('127.0.0.1',0),_Model)
    threading.Thread(target=model.serve_forever,daemon=True).start()
    workspace=tmp_path.resolve()
    config={'autoupdate':False,'share':'disabled','model':'probe/probe','small_model':'probe/probe','enabled_providers':['probe'],
            'command':{'harnesslens_run':{'template':'$ARGUMENTS'}},
            'permission':'deny','agent':{'build':{'steps':2}},'provider':{'probe':{'npm':'@ai-sdk/openai-compatible','name':'Local mock',
            'options':{'baseURL':f'http://127.0.0.1:{model.server_address[1]}/v1','apiKey':'local-test-only'},
            'models':{'probe':{'name':'Probe','limit':{'context':32000,'output':1024}}}}}}
    env={'PATH':os.environ['PATH'],'HOME':str(workspace/'home'),'NO_COLOR':'1','OPENCODE_CONFIG_CONTENT':json.dumps(config),
         'XDG_CONFIG_HOME':str(workspace/'config'),'XDG_DATA_HOME':str(workspace/'data'),'XDG_STATE_HOME':str(workspace/'state'),
         'XDG_CACHE_HOME':str(workspace/'cache'),'OPENCODE_DISABLE_PROJECT_CONFIG':'1','OPENCODE_DISABLE_MODELS_FETCH':'1',
         'OPENCODE_SERVER_PASSWORD':'local-test-only','OPENCODE_SERVER_USERNAME':'opencode'}
    monkeypatch.setenv('LOCAL_SERVE_PROBE_PASSWORD','local-test-only')
    process=None
    try:
        with (workspace/'serve.log').open('w') as output:
            process=subprocess.Popen([str(resolve_opencode_binary()),'serve','--pure','--hostname','127.0.0.1','--port','0'],cwd=workspace,env=env,stdout=output,stderr=output,start_new_session=True)
        deadline=time.monotonic()+30;match=None
        while time.monotonic()<deadline:
            match=re.search(r'http://127.0.0.1:(\d+)',(workspace/'serve.log').read_text())
            if match:break
            assert process.poll() is None,(workspace/'serve.log').read_text()
            time.sleep(.1)
        assert match,'serve startup timeout'
        client=OpenCodeServeClient('http://127.0.0.1:'+match[1],str(workspace),password_env='LOCAL_SERVE_PROBE_PASSWORD',timeout=20)
        client.health()
        identity={'request_id':'offline-native-probe','harness_version':'v0','harness_digest':'test'}
        sid=client.create_session(title='offline-native-probe',metadata=identity)
        assert client.session(sid)['metadata']==identity
        client.prompt(sid,'Return OK.',provider='probe',model='probe')
        client.command(sid,'Return OK again.',provider='probe',model='probe',command='harnesslens_run')
        messages=client.messages(sid)
        assert sum(part.get('text')=='OK' for message in messages for part in message['parts']) >= 2
        assert all(message['info']['sessionID']==sid for message in messages)
    finally:
        stop_process(process);model.shutdown();model.server_close()

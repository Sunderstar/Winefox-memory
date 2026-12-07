"""Local browser workbench. No external assets, no model calls except explicit archive launch."""
from pathlib import Path
from contextlib import closing, contextmanager
import json, os, sqlite3, tempfile, threading, subprocess, sys, secrets, webbrowser
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit, parse_qs
from maidcore import MaidCore
from maidcore.diary import DiaryService
from maidcore.llm import APIConfig
from .settings import FIELDS,load,save
from .session import NextSession,check_approval,review_hash
from .storage import pending_from_reader,ReadCache,SnapshotUnavailable,published_reader,READ_LOCK_WAIT,LOCK_RETRY_INTERVAL,PUBLISH_LOCK_WAIT
from winefox_experience_lab.archive import Archive
from winefox_experience_lab.auto_archive import inspect_pending

class Workbench:
    def __init__(self,data,archive,env,entry):
        self.data=Path(data).resolve();self.archive=Path(archive).resolve();self.env=Path(env).resolve();self.entry=Path(entry).resolve()
        if not all((self.data/n).is_file() for n in ('chat_history.jsonl','persona.md','memory.md')):raise ValueError('未找到完整正式数据目录')
        self.guard=threading.Lock();self.proc=None;self.last_exit=None
        self.preview_guard=threading.Lock();self.preview_cache=ReadCache()
    @property
    def source(self):return self.archive/'memory_archive.sqlite3'
    @contextmanager
    def reader(self):
        with published_reader(self.source) as c:yield c
    def config(self):
        return {'values':load(self.data),'fields':FIELDS,'review_sha256':review_hash(),'approved':self.approved(),'version':'0.1.1-public','project':str(self.entry.parent),'pid':os.getpid()}
    def approved(self):
        try:check_approval(self.data);return True
        except ValueError:return False
    def status(self):
        cfg=load(self.data)
        with self.reader() as c:
            counts={k:c.execute('SELECT count(*) FROM '+table+where).fetchone()[0] for k,table,where in [('raw','raw_messages',''),('scenes','scenes',' WHERE active=1'),('anchors','event_anchors',' JOIN scenes ON scenes.id=event_anchors.scene_id WHERE scenes.active=1'),('cues','retrieval_cues',' JOIN event_anchors ON event_anchors.id=retrieval_cues.anchor_id JOIN scenes ON scenes.id=event_anchors.scene_id WHERE scenes.active=1'),('covered','message_coverage','')]}
            jobs=[dict(r) for r in c.execute('SELECT id,start_ord,end_ord,status,updated FROM processing_jobs ORDER BY updated DESC LIMIT 12')]
            pending,added=pending_from_reader(c,self.data/'chat_history.jsonl',cfg['retain_recent'])
        with self.guard:
            if self.proc is not None and self.proc.poll() is not None:self.last_exit=self.proc.returncode;self.proc=None
            running=self.proc is not None
        return {'counts':counts,'total_raw':counts['raw']+added,'pending':pending,'not_yet_imported':added,'threshold':cfg['archive_threshold'],'auto_archive':cfg['auto_archive'],'staging_exists':(self.archive/'archive_staging').exists(),'publish_pending':(self.archive/'archive_staging'/'ready.json').is_file(),'manual_worker_running':running,'manual_last_exit':self.last_exit,'jobs':jobs,'approved':self.approved()}
    def scenes(self,q='',offset=0):
        if not 0<=offset<=100000 or len(q)>200:raise ValueError('搜索参数无效')
        pattern='%'+q.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        where="s.active=1 AND (s.payload LIKE ? ESCAPE '\\' OR s.id LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM event_anchors a WHERE a.scene_id=s.id AND (a.payload LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM retrieval_cues r WHERE r.anchor_id=a.id AND r.cue LIKE ? ESCAPE '\\'))))"
        with self.reader() as c:
            args=(pattern,)*4;total=c.execute('SELECT count(*) FROM scenes s WHERE '+where,args).fetchone()[0]
            rows=[{**dict(r),'payload':json.loads(r['payload'])} for r in c.execute('SELECT s.id,s.start_ord,s.end_ord,s.payload,(SELECT count(*) FROM event_anchors a WHERE a.scene_id=s.id) anchor_count FROM scenes s WHERE '+where+' ORDER BY s.start_ord DESC LIMIT 30 OFFSET ?',(*args,offset))]
        for row in rows:row['title']=row['payload'].get('title') or None
        return {'total':total,'offset':offset,'items':rows}
    def scene(self,sid):
        with self.reader() as c:
            r=c.execute('SELECT * FROM scenes WHERE id=? AND active=1',(sid,)).fetchone()
            if r is None:raise ValueError('场景不存在或已替换，请刷新列表')
            d=dict(r);d['payload']=json.loads(d['payload']);d['title']=d['payload'].get('title') or None;d['anchors']=[]
            for a in c.execute('SELECT id,payload FROM event_anchors WHERE scene_id=?',(sid,)):
                aid=a['id'];d['anchors'].append({'id':aid,'payload':json.loads(a['payload']),'cues':[v[0] for v in c.execute('SELECT cue FROM retrieval_cues WHERE anchor_id=?',(aid,))],'source_spans':[{'message_id':v['message_id'],'payload':json.loads(v['payload'])} for v in c.execute('SELECT message_id,payload FROM source_spans WHERE anchor_id=?',(aid,))]})
            d['raw_messages']=[dict(v) for v in c.execute('SELECT r.id,r.ord,r.role,r.content FROM raw_messages r JOIN message_coverage m ON m.message_id=r.id WHERE m.scene_id=? ORDER BY r.ord',(sid,))]
        return d
    def preview(self,question):
        if not isinstance(question,str) or not question.strip() or len(question)>200000:raise ValueError('问题为空或过长')
        with self.preview_guard:
            notices=[];s=NextSession(MaidCore(self.data),self.archive,None,None,notice=notices.append);s.read_cache=self.preview_cache
            r=s.preview(question);r['notices']=notices;return r
    def diary_index(self,offset=0,status='active'):
        return DiaryService(self.data).index(actor='owner',surface='owner-cli',limit=30,offset=offset,status=status)
    def diary_page(self,entry_id):
        return DiaryService(self.data).read(entry_id,actor='owner',surface='owner-cli')
    def diary_search(self,query,offset=0):
        return DiaryService(self.data).search(query,actor='owner',surface='owner-cli',limit=30,offset=offset,local_only=True)
    def run(self,confirmed):
        if confirmed is not True:raise ValueError('须确认本次归档使用真实 API')
        check_approval(self.data)
        with self.guard:
            if self.proc is not None and self.proc.poll() is None:raise ValueError('已有手动归档进行中')
            cfg=APIConfig.load(self.env)
            if cfg.endpoint!='https://api.deepseek.com/chat/completions':raise ValueError('仅支持原官方 DeepSeek 端点')
            log=self.data/'logs'/'memory_next_archive.log';log.parent.mkdir(parents=True,exist_ok=True)
            env=os.environ.copy();env['WINEFOX_ARCHIVE_API_KEY']=cfg.api_key
            args=[sys.executable,str(self.entry),'archive-worker','--archive-dir',str(self.archive),'--history',str(self.data/'chat_history.jsonl'),'--force']
            with log.open('a',encoding='utf-8') as f:self.proc=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=f,stderr=f,env=env,creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name=='nt' else 0),start_new_session=os.name!='nt')
            self.last_exit=None
        return {'started':True,'note':'后台任务已提交；若自动归档已持锁，本次手动任务会退出，不会并行写入。'}

def local_error_detail(exc):
    cause=exc
    while cause.__cause__ is not None:cause=cause.__cause__
    # SQLite messages are local database diagnostics; do not serialize arbitrary model exceptions.
    if isinstance(cause,sqlite3.Error):
        return type(cause).__name__+' ['+str(getattr(cause,'sqlite_errorname','SQLite'))+']: '+str(cause)
    if isinstance(cause,(SnapshotUnavailable,OSError,ValueError)):
        return type(cause).__name__+': '+str(cause)
    return type(cause).__name__

def diagnose(wb):
    checks={}
    def attempt(name,fn):
        try:checks[name]={'ok':True,'result':fn()}
        except Exception as e:checks[name]={'ok':False,'error':local_error_detail(e)}
    def dbcheck(path):
        if not path.is_file():raise FileNotFoundError(str(path))
        with published_reader(path) as c:
            result=c.execute('PRAGMA quick_check').fetchone()[0]
            if result!='ok':raise ValueError('SQLite quick_check: '+result)
            return {'quick_check':result,'journal_mode':c.execute('PRAGMA journal_mode').fetchone()[0]}
    attempt('archive_database',lambda:dbcheck(wb.source))
    attempt('diary_database',lambda:dbcheck(wb.data/'diary'/'diary.db'))
    attempt('settings',lambda:{'approved':wb.approved(),'review_sha256':review_hash()})
    attempt('archive_status',lambda:wb.status()['counts'])
    def title_check():
        with wb.reader() as c:titles=[json.loads(x[0]).get('title') for x in c.execute('SELECT payload FROM scenes WHERE active=1')]
        named=sum(isinstance(t,str) and bool(t.strip()) for t in titles)
        return {'total':len(titles),'titled':named,'missing_title':len(titles)-named}
    attempt('scene_list',lambda:{**title_check(),'listed':wb.scenes()['total']})
    def preview_check():
        r=wb.preview('本地离线诊断')
        tools=[t['function']['name'] for t in r['payload']['tools']]
        expected=9 if wb.status()['total_raw'] else 4
        if len(tools)!=expected:raise ValueError('历史记忆工具未完整加载：'+'；'.join(r['notices']))
        return {'tools':tools,'api_calls':r['api_calls'],'notices':r['notices'],'diary_warning':r['parts']['diary_seed']['warning']}
    attempt('offline_preview',preview_check)
    return {'version':'0.1.1-public','python':sys.version.split()[0],'sqlite':sqlite3.sqlite_version,'project':str(wb.entry.parent),'data':str(wb.data),'archive':str(wb.archive),'temp':tempfile.gettempdir(),'checks':checks,'ok':all(x['ok'] for x in checks.values()),'remote_api_calls':0,'archive_lock_policy':{'retry_interval_seconds':LOCK_RETRY_INTERVAL,'read_wait_seconds':READ_LOCK_WAIT,'publish_wait_seconds':PUBLISH_LOCK_WAIT,'read_scope':'sqlite_load_only; stable per-turn in-memory snapshot'}}

def create_server(wb,port=8770):
    token=secrets.token_urlsafe(32);page=Path(__file__).with_name('workbench.html').read_text(encoding='utf-8')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def send(self,status,value,html=False):
            b=(value if html else json.dumps(value,ensure_ascii=False)).encode();self.send_response(status);self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; object-src 'none'");self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
        def route(self,post=False):
            origin=f'http://127.0.0.1:{self.server.server_port}'
            if self.headers.get('Host')!=origin.removeprefix('http://'):return self.send(403,{'error':'仅允许本机地址'})
            path=urlsplit(self.path);q=parse_qs(path.query)
            if not post and path.path=='/':return self.send(200,page.replace('__TOKEN__',token),True)
            if self.headers.get('X-WineFox-Token')!=token:return self.send(403,{'error':'无效工作台会话'})
            try:
                if post:
                    if self.headers.get('Origin')!=origin:return self.send(403,{'error':'来源无效'})
                    n=int(self.headers.get('Content-Length','0'))
                    if not 0<n<=2_000_000 or self.headers.get('Content-Type','').split(';')[0]!='application/json':raise ValueError('无效请求')
                    v=json.loads(self.rfile.read(n))
                    if path.path=='/api/settings':r=save(wb.data,v)
                    elif path.path=='/api/preview':r=wb.preview(v['question'])
                    elif path.path=='/api/archive':r=wb.run(v.get('confirmed'))
                    elif path.path=='/api/diary/index':r=wb.diary_index(v.get('offset',0),v.get('status','active'))
                    elif path.path=='/api/diary/page':r=wb.diary_page(v['entry_id'])
                    elif path.path=='/api/diary/search':r=wb.diary_search(v['query'],v.get('offset',0))
                    else:return self.send(404,{'error':'未知入口'})
                else:
                    if path.path=='/api/settings':r=wb.config()
                    elif path.path=='/api/status':r=wb.status()
                    elif path.path=='/api/scenes':r=wb.scenes(q.get('q',[''])[0],int(q.get('offset',['0'])[0]))
                    elif path.path=='/api/scene':r=wb.scene(q.get('id',[''])[0])
                    else:return self.send(404,{'error':'未知入口'})
                self.send(200,r)
            except (ValueError,KeyError,TypeError) as e:self.send(400,{'error':str(e)})
            except (sqlite3.Error,SnapshotUnavailable,OSError) as e:
                detail=local_error_detail(e)
                print(f'[{datetime.now().isoformat(timespec="seconds")}] {path.path}: {detail}',file=sys.stderr,flush=True)
                self.send(500,{'error':path.path+'：'+detail+'。可运行 CHECK_v04.bat 进一步诊断。'})
            except Exception as e:
                print(f'[{datetime.now().isoformat(timespec="seconds")}] {path.path}: {type(e).__name__}',file=sys.stderr,flush=True)
                self.send(500,{'error':path.path+'：'+type(e).__name__+'；可运行 CHECK_v04.bat 进一步诊断。'})
        def do_GET(self):self.route()
        def do_POST(self):self.route(True)
    return ThreadingHTTPServer(('127.0.0.1',port),Handler)

def serve(data,archive,env,entry,port=8770,open_browser=True):
    try:server=create_server(Workbench(data,archive,env,entry),port)
    except OSError as e:
        if getattr(e,'winerror',None)==10048 or e.errno in (98,48,10048):raise ValueError(f'端口 {port} 已占用，请关闭先前的工作台 Python 进程，或使用 ui --port 8771') from e
        raise
    url=f'http://127.0.0.1:{server.server_port}/';print(f'Local Next v0.1.1-public | PID {os.getpid()} | {Path(entry).resolve().parent} | {url}',flush=True)
    if open_browser:webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()

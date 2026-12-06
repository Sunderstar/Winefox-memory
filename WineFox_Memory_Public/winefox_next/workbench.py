"""Local browser workbench. No external assets, no model calls except explicit archive launch."""
from pathlib import Path
from contextlib import closing, contextmanager
import json, os, sqlite3, tempfile, threading, subprocess, sys, secrets, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit, parse_qs
from maidcore import MaidCore
from maidcore.diary import DiaryService
from maidcore.llm import APIConfig
from .settings import FIELDS,load,save
from .session import NextSession,check_approval,review_hash
from .storage import backup_db,sync_raw
from winefox_experience_lab.archive import Archive
from winefox_experience_lab.auto_archive import inspect_pending

class Workbench:
    def __init__(self,data,archive,env,entry):
        self.data=Path(data).resolve();self.archive=Path(archive).resolve();self.env=Path(env).resolve();self.entry=Path(entry).resolve()
        if not all((self.data/n).is_file() for n in ('chat_history.jsonl','persona.md','memory.md')):raise ValueError('未找到完整正式数据目录')
        self.guard=threading.Lock();self.proc=None;self.last_exit=None
    @property
    def source(self):return self.archive/'memory_archive.sqlite3'
    @contextmanager
    def reader(self):
        with closing(sqlite3.connect(self.source.as_uri()+'?mode=ro',uri=True,timeout=.3)) as c:
            c.row_factory=sqlite3.Row;c.execute('BEGIN');yield c
    def config(self):
        return {'values':load(self.data),'fields':FIELDS,'review_sha256':review_hash(),'approved':self.approved()}
    def approved(self):
        try:check_approval(self.data);return True
        except ValueError:return False
    def status(self):
        cfg=load(self.data)
        with self.reader() as c:
            counts={k:c.execute('SELECT count(*) FROM '+table+where).fetchone()[0] for k,table,where in [('raw','raw_messages',''),('scenes','scenes',' WHERE active=1'),('anchors','event_anchors',' JOIN scenes ON scenes.id=event_anchors.scene_id WHERE scenes.active=1'),('cues','retrieval_cues',' JOIN event_anchors ON event_anchors.id=retrieval_cues.anchor_id JOIN scenes ON scenes.id=event_anchors.scene_id WHERE scenes.active=1'),('covered','message_coverage','')]}
            jobs=[dict(r) for r in c.execute('SELECT id,start_ord,end_ord,status,updated FROM processing_jobs ORDER BY updated DESC LIMIT 12')]
        # Same strict import and pending calculation as worker, only on disposable copy.
        with tempfile.TemporaryDirectory(prefix='wf-status-') as tmp:
            backup_db(self.source,Path(tmp)/self.source.name);arc=Archive(tmp);added=sync_raw(arc,self.data/'chat_history.jsonl');pending=inspect_pending(arc,{'retain_recent':cfg['retain_recent']})
        with self.guard:
            if self.proc is not None and self.proc.poll() is not None:self.last_exit=self.proc.returncode;self.proc=None
            running=self.proc is not None
        return {'counts':counts,'pending':pending,'not_yet_imported':added,'threshold':cfg['archive_threshold'],'auto_archive':cfg['auto_archive'],'staging_exists':(self.archive/'archive_staging').exists(),'manual_worker_running':running,'manual_last_exit':self.last_exit,'jobs':jobs,'approved':self.approved()}
    def scenes(self,q='',offset=0):
        if not 0<=offset<=100000 or len(q)>200:raise ValueError('搜索参数无效')
        pattern='%'+q.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        where="s.active=1 AND (s.payload LIKE ? ESCAPE '\\' OR s.id LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM event_anchors a WHERE a.scene_id=s.id AND (a.payload LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM retrieval_cues r WHERE r.anchor_id=a.id AND r.cue LIKE ? ESCAPE '\\'))))"
        with self.reader() as c:
            args=(pattern,)*4;total=c.execute('SELECT count(*) FROM scenes s WHERE '+where,args).fetchone()[0]
            rows=[{**dict(r),'payload':json.loads(r['payload'])} for r in c.execute('SELECT s.id,s.start_ord,s.end_ord,s.payload,(SELECT count(*) FROM event_anchors a WHERE a.scene_id=s.id) anchor_count FROM scenes s WHERE '+where+' ORDER BY s.start_ord DESC LIMIT 30 OFFSET ?',(*args,offset))]
        return {'total':total,'offset':offset,'items':rows}
    def scene(self,sid):
        with self.reader() as c:
            r=c.execute('SELECT * FROM scenes WHERE id=? AND active=1',(sid,)).fetchone()
            if r is None:raise ValueError('场景不存在或已替换，请刷新列表')
            d=dict(r);d['payload']=json.loads(d['payload']);d['anchors']=[]
            for a in c.execute('SELECT id,payload FROM event_anchors WHERE scene_id=?',(sid,)):
                aid=a['id'];d['anchors'].append({'id':aid,'payload':json.loads(a['payload']),'cues':[v[0] for v in c.execute('SELECT cue FROM retrieval_cues WHERE anchor_id=?',(aid,))],'source_spans':[{'message_id':v['message_id'],'payload':json.loads(v['payload'])} for v in c.execute('SELECT message_id,payload FROM source_spans WHERE anchor_id=?',(aid,))]})
            d['raw_messages']=[dict(v) for v in c.execute('SELECT r.id,r.ord,r.role,r.content FROM raw_messages r JOIN message_coverage m ON m.message_id=r.id WHERE m.scene_id=? ORDER BY r.ord',(sid,))]
        return d
    def preview(self,question):
        if not isinstance(question,str) or not question.strip() or len(question)>200000:raise ValueError('问题为空或过长')
        notices=[];s=NextSession(MaidCore(self.data),self.archive,None,None,notice=notices.append);r=s.preview(question);r['notices']=notices;return r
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
            except Exception as e:self.send(500,{'error':type(e).__name__+'：本地操作失败，请检查数据目录及归档状态'})
        def do_GET(self):self.route()
        def do_POST(self):self.route(True)
    return ThreadingHTTPServer(('127.0.0.1',port),Handler)

def serve(data,archive,env,entry,port=8770,open_browser=True):
    server=create_server(Workbench(data,archive,env,entry),port);url=f'http://127.0.0.1:{server.server_port}/';print(url,flush=True)
    if open_browser:webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()

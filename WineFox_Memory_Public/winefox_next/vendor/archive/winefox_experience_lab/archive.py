"""Persistent isolated memory archive. No production DB access."""
from __future__ import annotations
import json, sqlite3, hashlib, threading, tempfile, zipfile, io, time, uuid
from pathlib import Path
from contextlib import contextmanager
from .core import parse_json, fp
from .event_structure import (encode_registry,build_scene_prompt,build_anchor_prompt,scene_only_structure,build_two_stage)
from .prompt_experiment import configure,decode_output,input_proxy,overlap,prompt_hash
from .batch_events import call_with_retries,stamp
from .workbench import _models,_scrub_error

SCHEMA='''
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS imports(sha TEXT PRIMARY KEY,filename TEXT NOT NULL,raw BLOB NOT NULL,stats TEXT NOT NULL,created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS raw_messages(id TEXT PRIMARY KEY,ord INTEGER UNIQUE NOT NULL,session_id TEXT NOT NULL,role TEXT NOT NULL,content TEXT NOT NULL,content_sha256 TEXT NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS versions(id TEXT PRIMARY KEY,origin TEXT NOT NULL,config TEXT NOT NULL,created TEXT NOT NULL,flags TEXT NOT NULL,result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scenes(id TEXT PRIMARY KEY,version_id TEXT NOT NULL REFERENCES versions(id),start_ord INTEGER NOT NULL,end_ord INTEGER NOT NULL,payload TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS event_anchors(id TEXT PRIMARY KEY,scene_id TEXT NOT NULL REFERENCES scenes(id),payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_spans(anchor_id TEXT NOT NULL REFERENCES event_anchors(id),message_id TEXT NOT NULL REFERENCES raw_messages(id),payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS retrieval_cues(anchor_id TEXT NOT NULL REFERENCES event_anchors(id),cue TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS message_coverage(message_id TEXT PRIMARY KEY REFERENCES raw_messages(id),scene_id TEXT NOT NULL REFERENCES scenes(id));
CREATE TABLE IF NOT EXISTS processing_jobs(id TEXT PRIMARY KEY,start_ord INTEGER NOT NULL,end_ord INTEGER NOT NULL,config TEXT NOT NULL,status TEXT NOT NULL,checkpoint TEXT,commit_end INTEGER,error TEXT NOT NULL DEFAULT '',attempts TEXT NOT NULL DEFAULT '[]',rejected_output TEXT NOT NULL DEFAULT '',stage2_usage TEXT NOT NULL DEFAULT '{}',updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS result_imports(sha TEXT PRIMARY KEY,raw BLOB NOT NULL,created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS job_start ON processing_jobs(start_ord,updated);
CREATE INDEX IF NOT EXISTS msg_session ON raw_messages(session_id,ord);
CREATE INDEX IF NOT EXISTS anchors_scene ON event_anchors(scene_id);
CREATE INDEX IF NOT EXISTS spans_message ON source_spans(message_id);
'''
def j(x): return json.dumps(x,ensure_ascii=False,separators=(',',':'))
def sha(x): return hashlib.sha256(x).hexdigest()
def uid(): return uuid.uuid4().hex

class Archive:
    def __init__(self,root):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.path=self.root/'memory_archive.sqlite3'
        self.lock=threading.RLock();self.worker=None;self.stop_requested=False;self.progress='';self.run_error=''
        with self.db() as c:
            c.executescript(SCHEMA);c.execute('PRAGMA user_version=1')
            for column,default in [('rejected_output',"''"),('stage2_usage',"'{}'")]:
                if column not in {r['name'] for r in c.execute('PRAGMA table_info(processing_jobs)')}:c.execute(f'ALTER TABLE processing_jobs ADD COLUMN {column} TEXT NOT NULL DEFAULT {default}')
            c.execute("UPDATE processing_jobs SET status='interrupted',error='程序关闭；可恢复检查点' WHERE status='running'")
    @contextmanager
    def db(self):
        c=sqlite3.connect(self.path,timeout=30);c.row_factory=sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=30000')
        try:
            with c: yield c
        finally:c.close()
    def busy(self): return self.worker is not None and self.worker.is_alive()
    def idle(self):
        if self.busy():raise ValueError('请先停止整理并等待当前请求结束')
    def raw_import(self,filename,data):
        with self.lock:
            self.idle();digest=sha(data)
            with tempfile.TemporaryDirectory() as td:
                p=Path(td)/'raw.jsonl';p.write_bytes(data);r=encode_registry(p,6)
            with self.db() as c:
                old=[json.loads(x['payload']) for x in c.execute('SELECT payload FROM raw_messages ORDER BY ord')]
                rows=r['records']
                if len(rows)<len(old):raise ValueError('新档案缺少已有消息；此版本只接受原档案或严格追加，不覆盖历史')
                for a,b in zip(old,rows):
                    if a!=b:raise ValueError('已有消息内容、顺序或元数据发生变化；拒绝覆盖。请使用完整追加档案或独立新库。')
                # Preserve original source IDs and row order; duplicate IDs in original archive are canonicalized by registry.
                c.execute('INSERT OR IGNORE INTO imports VALUES(?,?,?,?,?)',(digest,Path(filename).name,data,j(r['stats']),stamp()))
                for m in rows[len(old):]:
                    c.execute('INSERT INTO raw_messages VALUES(?,?,?,?,?,?,?)',(m['id'],m['order'],m['session_id'],m['role'],m['content'],m['content_sha256'],j(m)))
                for s in r['sessions']:c.execute('INSERT OR REPLACE INTO sessions VALUES(?,?)',(s['session_id'],j(s)))
                c.execute("INSERT OR REPLACE INTO meta VALUES('source_sha',?)",(digest,))
                # A previously sealed tail may now have more context; flag rather than silently rewrite.
                if old and len(rows)>len(old) and old[-1]['session_id']==rows[len(old)]['session_id']:
                    for v in c.execute('SELECT DISTINCT v.id,v.flags FROM versions v JOIN scenes s ON s.version_id=v.id WHERE s.end_ord=? AND s.active=1',(len(old)-1,)).fetchall():
                        flags=json.loads(v['flags']);flags['extended_after_snapshot']=True;c.execute('UPDATE versions SET flags=? WHERE id=?',(j(flags),v['id']))
            return {'added':len(rows)-len(old),'stats':r['stats']}
    def rows(self,c):return [json.loads(x[0]) for x in c.execute('SELECT payload FROM raw_messages ORDER BY ord')]
    def scope(self,rows,a,b):
        rs=rows[a:b];return {'scope_id':fp([x['id']+'|'+x['content_sha256'] for x in rs]),'session_id':rs[0]['session_id'],'messages':rs,'message_ids':[x['id'] for x in rs], 'start_order':a,'end_order_exclusive':b,'offset':0,'requested_count':len(rs)}
    def source_sha(self,c):
        r=c.execute("SELECT value FROM meta WHERE key='source_sha'").fetchone();return r[0] if r else ''
    def verify(self,rows,struct):
        by={m['id']:m for m in rows};expected=[m['id'] for m in rows];seen=[];scenes={}
        for s in struct['scenes']:
            ids=s['message_ids']
            if not ids or any(x not in by for x in ids) or s['scene_id'] in scenes or s['start_id']!=ids[0] or s['end_id']!=ids[-1]:raise ValueError('Scene 来源无效')
            if s['start_order']!=by[ids[0]]['order'] or s['end_order']!=by[ids[-1]]['order']:raise ValueError('Scene 顺序与档案不一致')
            if len({by[x]['session_id'] for x in ids})!=1:raise ValueError('Scene 跨 Session')
            scenes[s['scene_id']]=set(ids);seen+=ids
        if seen!=expected:raise ValueError('Scene 必须精确分割全部提交消息')
        aids=set()
        for a in struct['anchors']:
            refs=a['evidence_ids'];allowed=scenes.get(a['scene_id'],set())
            if a['anchor_id'] in aids or not refs or not set(refs)<=allowed or len(set(refs))!=len(refs):raise ValueError('Anchor ID 重复或证据越界')
            if refs!=sorted(refs,key=lambda x:by[x]['order']):raise ValueError('证据顺序无效')
            aids.add(a['anchor_id']);spans=a['source_spans']
            if {s['message_id'] for s in spans}!=set(refs):raise ValueError('证据范围不完整')
            for s in spans:
                m=by[s['message_id']];a0,b0=s['start'],s['end'];text=m['content']
                if s['content_sha256']!=m['content_sha256'] or not isinstance(a0,int) or not isinstance(b0,int) or not 0<=a0<b0<=len(text):raise ValueError('证据哈希或偏移无效')
                if s['precision']=='exact' and text[a0:b0]!=s.get('model_quote'):raise ValueError('精确引文不一致')
                if s['precision'] not in ('exact','whole_message_fallback','quote_mismatch'):raise ValueError('未知引文类型')
            if not isinstance(a.get('retrieval_cues'),list) or any(not isinstance(x,str) for x in a['retrieval_cues']):raise ValueError('线索格式无效')
    def publish(self,c,rows,struct,config,origin,flags):
        self.verify(rows,struct)
        # New version must not overlap active memory; explicit replacement deferred to later tooling.
        ids=[m['id'] for m in rows];present={x[0] for x in c.execute('SELECT message_id FROM message_coverage')}
        if present.intersection(ids):raise ValueError('已有有效整理，拒绝重叠发布')
        vid=uid();c.execute('INSERT INTO versions VALUES(?,?,?,?,?,?)',(vid,origin,j(config),stamp(),j(flags),j(struct)))
        for s in struct['scenes']:
            sid=vid+':'+s['scene_id'];c.execute('INSERT INTO scenes VALUES(?,?,?,?,?,1)',(sid,vid,s['start_order'],s['end_order'],j(s)))
            c.executemany('INSERT INTO message_coverage VALUES(?,?)',[(x,sid) for x in s['message_ids']])
        for a in struct['anchors']:
            aid=vid+':'+a['anchor_id'];sid=vid+':'+a['scene_id'];c.execute('INSERT INTO event_anchors VALUES(?,?,?)',(aid,sid,j(a)))
            c.executemany('INSERT INTO source_spans VALUES(?,?,?)',[(aid,s['message_id'],j(s)) for s in a['source_spans']])
            c.executemany('INSERT INTO retrieval_cues VALUES(?,?)',[(aid,x) for x in a['retrieval_cues']])
        return vid
    def import_results(self,data):
        with self.lock:
            self.idle()
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if sum(x.file_size for x in z.infolist())>100*1024*1024:raise ValueError('解压后结果超过100MB')
                manifest=json.loads(z.read('manifest.json'));excerpts=json.loads(z.read('source_excerpts.json'))
                with self.db() as c:
                    if not c.execute('SELECT 1 FROM imports WHERE sha=?',(manifest['source_sha256'],)).fetchone():raise ValueError('请先导入对应的完整原始档案')
                    rows=self.rows(c);by={r['id']:r for r in rows};out=[]
                    c.execute('INSERT OR IGNORE INTO result_imports VALUES(?,?,?)',(sha(data),data,stamp()))
                    for n in z.namelist():
                        if not n.startswith('results/') or not n.endswith('.json'):continue
                        r=json.loads(z.read(n));cfg=manifest['models'].get(r.get('alias'),{})
                        if r.get('status')!='valid' or r.get('mock') is not False or r.get('prompt_variant')!='P2' or r.get('model')!='deepseek-flash' or cfg.get('reasoning_effort')!='high':continue
                        label=r.get('group_id');c.execute('SAVEPOINT import_item')
                        try:
                            if r.get('prompt_hash')!=prompt_hash('P2') or cfg.get('prompt_hash')!=prompt_hash('P2') or r.get('source_sha256')!=manifest['source_sha256']:raise ValueError('提示词或来源版本不匹配')
                            xs=excerpts[label];rs=[by[x['id']] for x in xs]
                            if not rs or [m['order'] for m in rs]!=list(range(rs[0]['order'],rs[-1]['order']+1)) or any(x['content']!=m['content'] or x['role']!=m['role'] for x,m in zip(xs,rs)):raise ValueError('原文摘录与档案不符')
                            self.publish(c,rs,r['structure'],cfg,'imported_p2',{'window_edges_unverified':True,'group_id':label})
                            out.append({'group':label,'status':'imported','count':len(rs)})
                        except (ValueError,KeyError,sqlite3.IntegrityError) as e:
                            c.execute('ROLLBACK TO import_item');out.append({'group':label,'status':'skipped','error':_scrub_error(e)})
                        finally:c.execute('RELEASE import_item')
                    return out
    def config(self,p):
        base=_models({**p,'models':[{'alias':'A','model':p.get('model','deepseek-flash'),'reasoning_effort':'high'}]})['A']
        cfg=configure(base,'P2',p.get('owner_confirmed',False),p.get('strict_input_guard',False))
        w={k:int(p.get(k,v)) for k,v in {'min_messages':18,'target_messages':30,'max_messages':50,'soft_chars':6500,'hard_chars':12000,'network_retries':1,'max_jobs':100}.items()}
        if not 2<=w['min_messages']<=w['target_messages']<=w['max_messages']<=50 or not 100<=w['soft_chars']<=w['hard_chars']<=35000 or not 0<=w['network_retries']<=3 or not 1<=w['max_jobs']<=500:raise ValueError('窗口、字符或任务上限无效')
        r={k:int(p.get(k,v)) for k,v in {'structure_attempts':3,'recovery_passes':2,'max_api_requests':120,'retain_recent':0}.items()}
        if not 1<=r['structure_attempts']<=5 or not 1<=r['recovery_passes']<=5 or not 1<=r['max_api_requests']<=1000 or not 0<=r['retain_recent']<=200:raise ValueError('恢复预算无效')
        return {**cfg,**w,**r,'reliable':bool(p.get('reliable',False)),'seal_tail':bool(p.get('seal_tail',False)),'archive_policy':'prefix-v1','session_filter':str(p.get('session_filter',''))}
    @staticmethod
    def compatible_config(a,b):
        # Run controls do not change the model input for an already checkpointed scope.
        ignore={'max_jobs','network_retries','session_filter','seal_tail','timeout'}
        return {k:v for k,v in a.items() if k not in ignore}=={k:v for k,v in b.items() if k not in ignore}
    def start(self,p):
        with self.lock:
            self.idle();cfg=self.config(p);key=str(p.get('api_key','')).strip()
            if not key or not p.get('allow_remote'):raise ValueError('请输入 Key 并明确授权发送原始对话（P2 使用虚构示例）')
            self.stop_requested=False;self.run_error='';self.progress='准备整理'
            self.worker=threading.Thread(target=self.run,args=(cfg,key,bool(p.get('retry_only',False))),daemon=True);self.worker.start()
        return {'started':True}
    def stop(self):self.stop_requested=True;return {'stopping':True}
    def setjob(self,id,**kw):
        kw['updated']=stamp()
        with self.db() as c:c.execute('UPDATE processing_jobs SET '+','.join(k+'=?' for k in kw)+' WHERE id=?',(*kw.values(),id))
    def plan_end(self,rows,a,limit,cfg,expanded=False):
        # Don't split messages; soft limits may yield to normal minimum, hard never yields.
        maxn=cfg['max_messages'] if expanded else cfg['target_messages'];chars=0;b=a
        while b<limit and b-a<maxn:
            n=len(rows[b]['content'])
            if chars+n>cfg['hard_chars']:break
            if not expanded and b-a>=cfg['min_messages'] and chars+n>cfg['soft_chars']:break
            chars+=n;b+=1
        # Keep ordinary adjacent user/assistant together if possible; otherwise leave user for next window.
        if b<limit and b>a+1 and rows[b-1]['role']=='user' and rows[b]['role']=='assistant':b-=1
        # Estimate the second-stage input too, including the unchanged P2 example.
        # This is a conservative *proxy*, not a provider tokenizer. The actual fixed scenes
        # are checked again by build_anchor_prompt before a request is sent.
        while b>a:
            try:
                scope=self.scope(rows,a,b)
                fake=scene_only_structure(scope,{'scenes':[{'start_id':rows[a]['id'],'title':'占位场景','boundary_reason':'预检'}]})
                msgs=build_anchor_prompt(scope,fake,cfg)
                if input_proxy(msgs,cfg.get('strict_input_guard',False))<=28500:break
            except ValueError:pass
            b-=1
            if b<limit and b>a+1 and rows[b-1]['role']=='user' and rows[b]['role']=='assistant':b-=1
        return b
    def run(self,cfg,key,retry_only=False,caller=call_with_retries):
        if cfg.get('reliable'):
            from .reliable_archive import run
            return run(self,cfg,key,retry_only,caller)
        tried=set();n=0
        try:
            while not self.stop_requested and n<cfg['max_jobs']:
                with self.db() as c:
                    rows=self.rows(c);covered={x[0] for x in c.execute('SELECT message_id FROM message_coverage')}
                    jobs={}
                    for x in c.execute('SELECT * FROM processing_jobs ORDER BY rowid'):jobs[x['start_ord']]=dict(x)
                # Pick contiguous uncovered run, not middle of a skipped/failed run.
                runs=[];i=0
                while i<len(rows):
                    if rows[i]['id'] in covered:i+=1;continue
                    a=i;sid=rows[i]['session_id'];i+=1
                    while i<len(rows) and rows[i]['id'] not in covered and rows[i]['session_id']==sid:i+=1
                    runs.append((a,i))
                eligible=[(a,b) for a,b in runs if a not in tried and (not cfg.get('session_filter') or rows[a]['session_id']==cfg['session_filter']) and (not retry_only or jobs.get(a,{}).get('status') in ('failed','blocked','interrupted','deferred'))]
                if not eligible:break
                a,limit=eligible[0];tried.add(a);n+=1
                # Session gap/platform changes are policy boundaries. Snapshot tail requires explicit permission.
                end_reason='session_boundary' if limit<len(rows) and rows[limit]['session_id']!=rows[limit-1]['session_id'] else ('existing_version_boundary' if limit<len(rows) else ('snapshot_end' if cfg['seal_tail'] else 'open_tail'))
                b=self.plan_end(rows,a,limit,cfg);job=jobs.get(a);config_j=j(cfg)
                reuse=job and job['status'] in ('failed','interrupted','deferred') and self.compatible_config(json.loads(job['config']),cfg) and a<job['end_ord']<=limit and job['end_ord']<=self.plan_end(rows,a,limit,cfg,True)
                if reuse:b=job['end_ord'];jid=job['id'];checkpoint=json.loads(job['checkpoint']) if job['checkpoint'] else None;attempts=json.loads(job['attempts'])
                else:
                    jid=uid();checkpoint=None;attempts=[]
                    with self.db() as c:c.execute('INSERT INTO processing_jobs(id,start_ord,end_ord,config,status,updated) VALUES(?,?,?,?,?,?)',(jid,a,b,config_j,'running',stamp()))
                self.setjob(jid,status='running',error='',config=config_j,commit_end=None)
                def on_attempt(x):
                    attempts.append(x);self.setjob(jid,attempts=j(attempts))
                def invoke(messages,stage):
                    if self.stop_requested:raise InterruptedError('已请求暂停')
                    (txt,usage,elapsed),_=caller(messages,cfg,key,stage,cfg['network_retries'],on_attempt)
                    self.setjob(jid,rejected_output=txt[:24000])
                    if isinstance(usage.get('prompt_tokens'),(int,float)) and usage['prompt_tokens']>30000:raise ValueError('API 报告实际输入超过30000，未发布结果；请缩小窗口')
                    return parse_json(txt),usage
                try:
                    if b<=a:raise ValueError('单条消息超过字符上限；需人工调整，未截断原文')
                    while True:
                        scope=self.scope(rows,a,b)
                        self.progress=f'{rows[a]["session_id"]} · {a+1}–{b} · Scene'
                        if checkpoint and checkpoint['scope_id']==scope['scope_id']:stage1=checkpoint['stage1']
                        else:
                            obj,usage=invoke(build_scene_prompt(scope,cfg),'scene');stage1=scene_only_structure(scope,decode_output(scope,obj,'scene',cfg));checkpoint={'scope_id':scope['scope_id'],'stage1':stage1,'usage':usage}
                            self.setjob(jid,checkpoint=j(checkpoint),end_ord=b,rejected_output='')
                        scenes=stage1['scenes'];sealed=b==limit and end_reason!='open_tail'
                        if sealed:chosen=scenes
                        else:
                            chosen=scenes[:-1]
                            # Never commit a prefix whose end cuts directly between user and assistant.
                            while chosen:
                                cut=chosen[-1]['end_order']+1
                                if rows[cut-1]['role']=='user' and rows[cut]['role']=='assistant':chosen=chosen[:-1]
                                else:break
                        if chosen:break
                        bigger=self.plan_end(rows,a,limit,cfg,True)
                        if bigger>b:
                            b=bigger;checkpoint=None;self.setjob(jid,end_ord=b,checkpoint=None);continue
                        self.setjob(jid,status='deferred' if b==limit and end_reason=='open_tail' else 'blocked',error='没有可安全提交的前缀；末尾 Scene 保留未处理。可追加原文、调整上限或确认档案终点。');break
                    if not chosen:continue
                    cut=chosen[-1]['end_order']+1;self.setjob(jid,commit_end=cut)
                    prefix=self.scope(rows,a,cut)
                    # Rebuild stage1 with prefix-local scope IDs; exact P2 system prompts unchanged.
                    fixed=scene_only_structure(prefix,{'scenes':[{'start_id':s['start_id'],'title':s['title'],'boundary_reason':s['boundary_reason']} for s in chosen]})
                    self.progress=f'{rows[a]["session_id"]} · {a+1}–{cut} · Anchor（尾段不发送）'
                    obj,usage=invoke(build_anchor_prompt(prefix,fixed,cfg),'anchors');self.setjob(jid,stage2_usage=j(usage));struct=build_two_stage(prefix,fixed,decode_output(prefix,obj,'anchors',cfg),cfg=cfg)
                    with self.db() as c:struct['source_sha256']=self.source_sha(c)
                    flags={'boundary_end':end_reason if sealed else 'closed_prefix','deferred_count':b-cut,'example_overlap':overlap(prefix),'boundary_start_existing':a>0 and rows[a-1]['id'] in covered and rows[a-1]['session_id']==rows[a]['session_id']}
                    with self.db() as c:
                        self.publish(c,rows[a:cut],struct,cfg,'archive_model',flags)
                        c.execute("UPDATE processing_jobs SET status='complete',error='',rejected_output='',updated=? WHERE id=?",(stamp(),jid))
                    # Next iteration starts exactly at the deferred scene, not a fixed overlap.
                except InterruptedError:self.setjob(jid,status='interrupted',error='已暂停；检查点保留');break
                except Exception as e:self.setjob(jid,status='failed',error=_scrub_error(e))
            self.progress='已暂停' if self.stop_requested else '本轮结束（可检查未处理与失败范围）'
        except Exception as e:self.run_error=_scrub_error(e);self.progress='运行中断'
        finally:key=None
    def state(self):
        with self.db() as c:
            rows=self.rows(c);covered={x[0] for x in c.execute('SELECT message_id FROM message_coverage')};jobs=[dict(x) for x in c.execute('SELECT id,start_ord,end_ord,commit_end,status,error,updated,checkpoint IS NOT NULL AS has_checkpoint,attempts FROM processing_jobs ORDER BY rowid DESC')]
            states={};seen=set()
            for job in jobs:
                records=json.loads(job.pop('attempts'));job['record_count']=len(records);job['attempt_count']=sum(isinstance(x,dict) and 'attempt' in x for x in records) if any(isinstance(x,dict) and 'attempt' in x for x in records) else len(records)
                if job['status']=='complete':continue
                end=job['commit_end'] or job['end_ord']
                for i in range(job['start_ord'],end):
                    if i not in seen:states[i]=('scene_only' if job['has_checkpoint'] and job['status'] in ('failed','interrupted') else job['status']);seen.add(i)
            counts={};ranges=[]
            for m in rows:
                status='completed' if m['id'] in covered else states.get(m['order'],'unprocessed');counts[status]=counts.get(status,0)+1
                if status=='completed':continue
                if ranges and ranges[-1]['status']==status and ranges[-1]['session_id']==m['session_id'] and ranges[-1]['end_ord']==m['order']-1:
                    ranges[-1].update(end_ord=m['order'],end_id=m['id'],count=ranges[-1]['count']+1)
                else:ranges.append({'session_id':m['session_id'],'status':status,'start_ord':m['order'],'end_ord':m['order'],'start_id':m['id'],'end_id':m['id'],'count':1})
            scenes=c.execute('SELECT COUNT(*) FROM scenes WHERE active=1').fetchone()[0];anchors=c.execute('SELECT COUNT(*) FROM event_anchors a JOIN scenes s ON s.id=a.scene_id WHERE s.active=1').fetchone()[0];direct=c.execute('SELECT COUNT(DISTINCT message_id) FROM source_spans p JOIN event_anchors a ON a.id=p.anchor_id JOIN scenes s ON s.id=a.scene_id WHERE s.active=1').fetchone()[0]
            return {'path':str(self.path),'total':len(rows),'counts':counts,'scenes':scenes,'anchors':anchors,'direct':direct,'sessions':c.execute('SELECT COUNT(*) FROM sessions').fetchone()[0],'ranges':ranges,'jobs':jobs[:200],'session_list':[json.loads(x[0]) for x in c.execute('SELECT payload FROM sessions ORDER BY id')],'busy':self.busy(),'progress':self.progress,'error':self.run_error,'run_stats':getattr(self,'run_stats',{})}
    def job_detail(self,jid):
        with self.db() as c:
            r=c.execute('SELECT * FROM processing_jobs WHERE id=?',(jid,)).fetchone()
            if not r:raise ValueError('任务不存在')
            d=dict(r)
            for k in ('config','checkpoint','attempts','stage2_usage'):
                if d[k]:d[k]=json.loads(d[k])
            return d
    def browse(self,start=0,count=30):
        with self.db() as c:
            return [dict(x) for x in c.execute('SELECT r.payload, m.scene_id FROM raw_messages r LEFT JOIN message_coverage m ON r.id=m.message_id WHERE ord>=? ORDER BY ord LIMIT ?',(max(0,int(start)),min(100,max(1,int(count)))))]
    def list_scenes(self,start=0):
        with self.db() as c:return [{'id':x['id'],'scene':json.loads(x['payload']),'flags':json.loads(x['flags']),'origin':x['origin']} for x in c.execute('SELECT s.id,s.payload,v.flags,v.origin FROM scenes s JOIN versions v ON v.id=s.version_id WHERE s.active=1 ORDER BY start_ord LIMIT 50 OFFSET ?',(max(0,int(start)),))]
    def detail(self,sid):
        with self.db() as c:
            s=c.execute('SELECT payload FROM scenes WHERE id=?',(sid,)).fetchone()
            if not s:raise ValueError('Scene 不存在')
            scene=json.loads(s[0]);return {'scene':scene,'anchors':[json.loads(x[0]) for x in c.execute('SELECT payload FROM event_anchors WHERE scene_id=? ORDER BY rowid',(sid,))],'raw':[json.loads(x[0]) for x in c.execute('SELECT r.payload FROM raw_messages r JOIN message_coverage m ON m.message_id=r.id WHERE m.scene_id=? ORDER BY ord',(sid,))]}
    def restore_empty(self,data):
        with self.lock:
            self.idle()
            with self.db() as target:
                if target.execute('SELECT COUNT(*) FROM raw_messages').fetchone()[0] or target.execute('SELECT COUNT(*) FROM imports').fetchone()[0]:raise ValueError('只允许恢复到空记忆库。现有库不会被覆盖；请在独立解压目录恢复。')
            if not data.startswith(b'SQLite format 3\x00'):raise ValueError('请选择本工作台生成的 SQLite 快照')
            with tempfile.TemporaryDirectory() as td:
                p=Path(td)/'snapshot.sqlite3';p.write_bytes(data)
                src=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True);src.row_factory=sqlite3.Row
                try:
                    src.execute('PRAGMA trusted_schema=OFF');src.execute('PRAGMA foreign_keys=ON')
                    if src.execute('PRAGMA user_version').fetchone()[0]!=1:raise ValueError('不兼容的快照版本')
                    def schema(c):return [(r[0],r[1],r[2]) for r in c.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
                    with self.db() as dst:
                        if schema(src)!=schema(dst):raise ValueError('快照表结构不匹配，仅支持本版本档案')
                        if src.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or src.execute('PRAGMA foreign_key_check').fetchone():raise ValueError('快照完整性或外键检查失败')
                        # Check raw content hashes and active coverage against exact scene partitions.
                        rows=self.rows(src);by={m['id']:m for m in rows}
                        if any(m['order']!=i or sha(m['content'].encode())!=m['content_sha256'] for i,m in enumerate(rows)):raise ValueError('快照原文不一致')
                        expected={}
                        for r in src.execute('SELECT s.id,s.payload FROM scenes s WHERE active=1'):
                            for mid in json.loads(r['payload'])['message_ids']:
                                if mid in expected or mid not in by:raise ValueError('快照覆盖冲突')
                                expected[mid]=r['id']
                        actual=dict(src.execute('SELECT message_id,scene_id FROM message_coverage'))
                        if expected!=actual:raise ValueError('快照覆盖账本不一致')
                        src.backup(dst)
                        dst.execute("UPDATE processing_jobs SET status='interrupted',error='快照恢复；可恢复检查点' WHERE status='running'")
                finally:src.close()
            return self.state()
    def backup(self):
        # SQLite online backup produces a consistent portable snapshot, including exact imported files.
        folder=self.root/'snapshots';folder.mkdir(exist_ok=True);p=folder/('archive-'+time.strftime('%Y%m%d-%H%M%S')+'-'+uid()[:6]+'.sqlite3')
        with self.db() as c:
            dst=sqlite3.connect(p)
            try:c.backup(dst)
            finally:dst.close()
        return p

"""Local N0/N1 retrieval pilot. Read-only SQLite, no network or LLM calls."""
import argparse, collections, hashlib, json, math, pathlib, re, sqlite3, statistics, time, unicodedata
from dataclasses import dataclass
METHODS={'B0':('raw',),'R0':('label',),'R1':('cue',),'R2':('label','cue'),'R3':('label','cue','raw')}

def tokens(text):
    text=unicodedata.normalize('NFKC', text).casefold()
    out=[]
    for x in re.findall(r'[\u3400-\u9fff\u3040-\u30ff]+|[a-z0-9]+',text):
        if re.match(r'[a-z0-9]',x): out.append(x)
        else: out.extend(x); out.extend(x[i:i+2] for i in range(len(x)-1))
    return out

@dataclass
class Doc:
    id:str
    scene:str
    text:str
    evidence:tuple

class BM25:
    def __init__(self,docs):
        self.docs=docs; self.tf=[collections.Counter(tokens(d.text)) for d in docs]; self.length=[sum(x.values()) for x in self.tf]; self.avg=sum(self.length)/max(len(docs),1) or 1
        self.post=collections.defaultdict(list)
        for i,tf in enumerate(self.tf):
            for w,n in tf.items():self.post[w].append((i,n))
    def search(self,q):
        score=collections.defaultdict(float); N=len(self.docs)
        for w in sorted(set(tokens(q))):
            posting=self.post.get(w,[]); df=len(posting)
            idf=math.log1p((N-df+.5)/(df+.5))
            for i,tf in posting:
                score[i]+=idf*tf*2.2/(tf+1.2*(.25+.75*self.length[i]/self.avg))
        # One strongest match per Scene; stable order on ties. Keep only actual matches.
        best={}
        for i,v in sorted(score.items(),key=lambda x:(-x[1], self.docs[x[0]].id)):
            d=self.docs[i]
            if d.scene not in best:best[d.scene]=(d,v)
        return list(best.values())

class Archive:
    def __init__(self,path):
        self.path=pathlib.Path(path).resolve()
        wal=pathlib.Path(str(self.path)+'-wal')
        if wal.exists() and wal.stat().st_size:raise ValueError('检测到非空 WAL，请先在记忆工作台冻结一致性快照。')
        self.sha=hashlib.sha256(self.path.read_bytes()).hexdigest()
        c=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True); c.row_factory=sqlite3.Row
        try:
            if c.execute('pragma quick_check').fetchone()[0]!='ok':raise ValueError('数据库 quick_check 未通过')
            self.raw={x['id']:dict(x) for x in c.execute('select id,ord,session_id,role,content from raw_messages order by ord')}
            self.scenes={x['id']:json.loads(x['payload']) for x in c.execute('select id,payload from scenes where active=1 order by start_ord')}
            self.cover={x['message_id']:x['scene_id'] for x in c.execute('select * from message_coverage') if x['scene_id'] in self.scenes}
            # Unprocessed Raw is individually accessible; it is not a real Scene.
            for mid,r in self.raw.items():
                if mid not in self.cover:
                    sid='raw-only:'+mid;self.cover[mid]=sid;self.scenes[sid]={'title':'未整理原文 '+str(r['ord']),'message_ids':[mid],'start_order':r['ord'],'end_order':r['ord']}
            self.anchors={x['id']:(x['scene_id'],json.loads(x['payload'])) for x in c.execute('select id,scene_id,payload from event_anchors') if x['scene_id'] in self.scenes}
            self.cues=collections.defaultdict(list)
            for x in c.execute('select anchor_id,cue from retrieval_cues'):
                if x['anchor_id'] in self.anchors:self.cues[x['anchor_id']].append(x['cue'])
        finally:c.close()
        if hashlib.sha256(self.path.read_bytes()).hexdigest()!=self.sha:raise ValueError('读取期间文件发生变化，请使用冻结快照。')
        self._build_index()
    def _build_index(self):
        docs={'raw':[Doc(mid,self.cover[mid],r['content'],(mid,)) for mid,r in self.raw.items()], 'label':[], 'cue':[]}
        for aid,(sid,a) in self.anchors.items():
            ev=tuple(x for x in a['evidence_ids'] if x in self.raw and self.cover[x]==sid)
            docs['label'].append(Doc(aid,sid,a['label'],ev))
            if self.cues[aid]:docs['cue'].append(Doc(aid,sid,'；'.join(self.cues[aid]),ev))
        self.index={k:BM25(v) for k,v in docs.items()}
    def routes(self,q):return {k:v.search(q) for k,v in self.index.items()}
    def search(self,q,method,k=10,routes=None):
        routes=self.routes(q) if routes is None else routes
        scores=collections.defaultdict(float); trace=collections.defaultdict(list)
        for route in METHODS[method]:
            for rank,(d,sc) in enumerate(routes[route],1):
                scores[d.scene]+=1/(60+rank)
                trace[d.scene].append(dict(route=route,rank=rank,bm25=sc,doc_id=d.id,text=d.text,evidence=list(d.evidence)))
        result=[]
        for sid,score in sorted(scores.items(),key=lambda x:(-x[1],self.scenes[x[0]]['start_order'],x[0]))[:k]:
            s=self.scenes[sid]; ids=s['message_ids']; evidence=sorted(set(mid for t in trace[sid] for mid in t['evidence']),key=lambda x:self.raw[x]['ord'])
            result.append(dict(scene_id=sid,title=s['title'],start_order=s['start_order'],end_order=s['end_order'],score=score,matches=trace[sid],direct_ids=evidence,scene_message_ids=ids,scene_chars=sum(len(self.raw[x]['content']) for x in ids)))
        return result
    def open_scene(self,sid):return '\n\n'.join(f"[{self.raw[x]['ord']} · {self.raw[x]['role']}] {self.raw[x]['content']}" for x in self.scenes[sid]['message_ids'])


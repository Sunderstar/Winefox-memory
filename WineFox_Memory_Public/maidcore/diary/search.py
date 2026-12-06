"""Local FTS5/trigram + optional sentence-transformers page/chunk index.

No implicit model downloads. Original diary content is never rewritten.
FTS and vector tables are rebuildable derivatives; authoritative text is diary_entries.
"""
from __future__ import annotations
from array import array
import hashlib
import math
import re
import sqlite3

_CACHE = {}


def chunks(text: str, target=500, maximum=800, overlap=80):
    """Prefer paragraph/sentence boundaries and keep overlap."""
    if len(text)<=maximum:return [text]
    result=[];pos=0
    while pos<len(text):
        end=min(len(text),pos+target)
        if end<len(text):
            window=text[pos:min(len(text),pos+maximum)]
            near=[m.end()+pos for m in re.finditer(r'[。！？!?；;\n]',window)]
            candidate=[i for i in near if pos+max(100,target//2)<=i<=pos+maximum]
            if candidate:end=min(candidate,key=lambda x:abs(x-(pos+target)))
            else:end=min(len(text),pos+maximum)
        if end<=pos:end=min(len(text),pos+maximum)
        result.append(text[pos:end]);
        if end==len(text):break
        pos=max(pos+1,end-overlap)
    return result


def page_pieces(row,cfg):
    title=row['title'] or ''
    body=row['body']
    maxc=cfg['chunk_max_chars'];target=cfg['chunk_target_chars'];overlap=cfg['chunk_overlap_chars']
    # Whole-page theme vector gets a bounded beginning/middle/end overview; does
    # not claim to represent arbitrary hidden middle passages perfectly.
    if len(body)>maxc:
        n=maxc//3
        overview=body[:n]+'\n…\n'+body[len(body)//2:len(body)//2+n]+'\n…\n'+body[-n:]
    else:overview=body
    yield 'page', (title+'\n'+overview)[:maxc]
    if len(body)>maxc:
        for n,part in enumerate(chunks(body,target,maxc,overlap)):
            yield f'chunk_{n}',part


def get_encoder(cfg):
    model=cfg['embedding_model']
    local=not cfg['allow_model_download']
    key=(model,local)
    if key in _CACHE:return _CACHE[key]
    try:
        from sentence_transformers import SentenceTransformer
        # Avoid accidental online downloads of the user's project/context.
        instance=SentenceTransformer(model,local_files_only=local)
    except Exception as e:
        raise RuntimeError('本机 Embedding 模型不可用；没有下载模型，也没有把私人日记外传。'
                           '请确认 sentence-transformers 和模型缓存，或明确开启 allow_model_download。') from e
    _CACHE[key]=instance
    return instance


def pack(values):
    vec=[float(x) for x in values]
    mag=math.sqrt(sum(x*x for x in vec))
    if mag<=0:raise ValueError('Zero length embedding')
    return array('f',(x/mag for x in vec)).tobytes()


def similarity(a,b):
    aa=array('f');bb=array('f');aa.frombytes(a);bb.frombytes(b)
    if not len(aa) or len(aa)!=len(bb):return -1.0
    return sum(x*y for x,y in zip(aa,bb))


def init_index(con):
    con.execute('''CREATE TABLE IF NOT EXISTS diary_vectors (
        entry_id TEXT NOT NULL, revision INTEGER NOT NULL, part TEXT NOT NULL,
        model_key TEXT NOT NULL, text TEXT NOT NULL, vector BLOB NOT NULL,
        PRIMARY KEY(entry_id,part,model_key))''')
    con.execute('CREATE INDEX IF NOT EXISTS diary_vectors_by_model ON diary_vectors(model_key,entry_id)')
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS diary_fts USING fts5(entry_id UNINDEXED,title,body,tokenize='trigram')")
        return 'trigram'
    except sqlite3.OperationalError:
        try:
            con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS diary_fts USING fts5(entry_id UNINDEXED,title,body)")
            return 'unicode61'
        except sqlite3.OperationalError:
            return 'none'


def sync_one_fts(con, entry_id):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_fts'").fetchone():return
    con.execute('DELETE FROM diary_fts WHERE entry_id=?',(entry_id,))
    con.execute("INSERT INTO diary_fts(entry_id,title,body) SELECT id,title,body FROM diary_entries WHERE id=? AND status='active'",(entry_id,))

def sync_fts(con):
    # Protect against stale index from interrupted writes. All state changes
    # call this within their own transaction after the authoritative update.
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_fts'").fetchone():return
    con.execute('DELETE FROM diary_fts')
    con.execute("INSERT INTO diary_fts(entry_id,title,body) SELECT id,title,body FROM diary_entries WHERE status='active'")


def lexical(con,query,limit,mode='trigram'):
    # Trigram FTS index uses LIKE, not MATCH, to support Hanzi substrings.
    # Non-trigram fallback uses SQL LIKE (not in-memory full-page scan).
    pattern='%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
    if mode=='trigram' and len(query)>=3:
        try:
            ids=con.execute("SELECT entry_id FROM diary_fts WHERE (title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\') LIMIT ?",
                             (pattern,pattern,limit)).fetchall()
            return [r[0] for r in ids]
        except sqlite3.OperationalError:pass
    return [r[0] for r in con.execute('''SELECT id FROM diary_entries
        WHERE status='active' AND (title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')
        ORDER BY created_at DESC,id DESC LIMIT ?''',(pattern,pattern,limit)).fetchall()]


def semantic(con,query,cfg,*,encoder=None):
    encoder=encoder or get_encoder(cfg)
    model_key=cfg['embedding_model']+'|'+hashlib.sha256(str((cfg['chunk_target_chars'],
        cfg['chunk_max_chars'],cfg['chunk_overlap_chars'])).encode()).hexdigest()[:12]
    rows=con.execute("SELECT * FROM diary_entries WHERE status='active' ORDER BY created_at DESC").fetchall()
    # Ensure revisions or model changes cause lazy re-indexing. Limit each run to
    # configured max pages; report incomplete coverage rather than claiming full search.
    missing=[]
    for r in rows:
        present=con.execute('SELECT revision FROM diary_vectors WHERE entry_id=? AND model_key=? LIMIT 1',
                            (r['id'],model_key)).fetchone()
        if present is None or present[0]!=r['revision']:missing.append(r)
    cap=cfg['semantic_sync_max_pages']
    planned=[(r, list(page_pieces(r,cfg))) for r in missing[:cap]]
    # Batch embedding reduces the overhead of individual model invocations.
    flat=[t for _,parts in planned for _,t in parts]
    batch_vectors=iter(encoder.encode(flat,show_progress_bar=False)) if flat else iter(())
    for r,parts in planned:
        con.execute('DELETE FROM diary_vectors WHERE entry_id=?',(r['id'],))
        for part,t in parts:
            vec=next(batch_vectors)
            con.execute('INSERT INTO diary_vectors(entry_id,revision,part,model_key,text,vector) VALUES(?,?,?,?,?,?)',
                        (r['id'],r['revision'],part,model_key,t,pack(vec)))
    con.execute("DELETE FROM diary_vectors WHERE entry_id NOT IN (SELECT id FROM diary_entries WHERE status='active')")
    qvec=pack(encoder.encode([query],show_progress_bar=False)[0]);scores={};match={}
    for v in con.execute('''SELECT v.entry_id,v.text,v.vector FROM diary_vectors v
          JOIN diary_entries e ON e.id=v.entry_id WHERE e.status='active' AND v.model_key=? AND v.revision=e.revision''',
                         (model_key,)):
        score=similarity(qvec,v['vector'])
        if score>scores.get(v['entry_id'],-2):
            scores[v['entry_id']]=score;match[v['entry_id']]=v['text'][:220]
    ordered=sorted(scores,key=lambda k:scores[k],reverse=True)
    return ordered,match,{'model':cfg['embedding_model'],'indexed_pages':len(rows)-max(0,len(missing)-cap),
                          'total_active_pages':len(rows),'index_incomplete':len(missing)>cap}


def fusion(lex,sem,k=60):
    ranks={}
    for ids in (lex,sem):
        for i,entry in enumerate(ids):ranks[entry]=ranks.get(entry,0)+1.0/(k+i+1)
    return sorted(ranks,key=lambda i:ranks[i],reverse=True)

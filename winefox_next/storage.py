"""Single archive writer, independent per-turn read snapshot and raw overlay."""
from contextlib import closing, contextmanager
from collections import Counter, defaultdict
from pathlib import Path
import sqlite3, tempfile, time, json, threading, subprocess, sys, os, shutil, hashlib, copy, uuid
from winefox_experience_lab.archive import Archive, sha
from winefox_experience_lab.auto_archive import cycle
from winefox_experience_lab.event_structure import encode_registry_bytes
from winefox_experience_lab.reliable_archive import uncovered_runs
from winefox_experience_lab.archive_server import acquire_lock
from recall_lab import Archive as RecallArchive

class SnapshotUnavailable(RuntimeError): pass
class ArchiveBusy(RuntimeError): pass

LOCK_RETRY_INTERVAL=0.5
READ_LOCK_WAIT=3.0
PUBLISH_LOCK_WAIT=30.0

# SQLite primary result codes (stable C API); Python 3.10 does not
# expose these names on the sqlite3 module.
_SQLITE_BUSY=getattr(sqlite3,"SQLITE_BUSY",5)
_SQLITE_LOCKED=getattr(sqlite3,"SQLITE_LOCKED",6)
_LOCK_RESULT_CODES=(_SQLITE_BUSY,_SQLITE_LOCKED)

def sync_raw(archive,history):
    data=Path(history).read_bytes()
    for line in data.decode('utf-8-sig').splitlines():
        if line.strip() and not isinstance(json.loads(line),dict):raise ValueError('invalid raw row')
    with archive.db() as c: same=archive.source_sha(c)==sha(data)
    return 0 if same else archive.raw_import(Path(history).name,data)['added']

def is_busy(e):
    code=getattr(e,'sqlite_errorcode',None)
    if not isinstance(e,sqlite3.OperationalError):return False
    if isinstance(code,int):return (code & 255) in _LOCK_RESULT_CODES
    # Python 3.10 and synthetic exceptions may lack sqlite_errorcode.
    return any(x in str(e).lower() for x in ('database is locked','database table is locked','database schema is locked','database is busy','database busy'))

def wait_for_retry(deadline):
    remaining=deadline-time.monotonic()
    if remaining<=0:return False
    time.sleep(min(LOCK_RETRY_INTERVAL,remaining))
    return True

@contextmanager
def published_reader(source,timeout=READ_LOCK_WAIT):
    # Acquire a real SQLite shared lock, not a separate check-then-lock flag.
    # BEGIN alone is deferred; the first SELECT pins the actual read transaction.
    # Retry only BUSY/LOCKED, never corruption, missing paths or permission failures.
    deadline=time.monotonic()+max(0,timeout)
    while True:
        c=None
        try:
            c=sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro',uri=True,timeout=0)
            c.row_factory=sqlite3.Row;c.execute('BEGIN')
            c.execute('SELECT name FROM sqlite_master LIMIT 1').fetchall()
            break
        except BaseException as e:
            if c is not None:c.close()
            if not is_busy(e) or not wait_for_retry(deadline):raise
    try:yield c
    finally:c.close() # SQLite rolls back/releases the shared lock even on exceptions.

def backup_db(source,target,timeout=READ_LOCK_WAIT):
    # Background working-copy creation only. Timeout tracks continuous BUSY/LOCKED, not elapsed copy time.
    since=None
    def progress(status,remaining,total):
        nonlocal since
        if status in _LOCK_RESULT_CODES:
            if since is None:since=time.monotonic()
            if time.monotonic()-since>timeout:raise SnapshotUnavailable('archive backup blocked by SQLite lock')
        else:since=None
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro',uri=True,timeout=.05)) as src, closing(sqlite3.connect(target,timeout=.05)) as dst:
        src.backup(dst,pages=128,progress=progress,sleep=LOCK_RETRY_INTERVAL)
        dst.execute('PRAGMA journal_mode=DELETE')

class ReadCache:
    """Last successfully loaded published rows, never the changing raw overlay."""
    def __init__(self):self.base=None

def raw_registry(data):
    for line in data.decode('utf-8-sig').splitlines():
        if line.strip() and not isinstance(json.loads(line),dict):raise ValueError('invalid raw row')
    return encode_registry_bytes(data,6)['records']

def overlay_rows(old,history):
    # Exactly the canonical IDs/order/session partition of the existing importer.
    rows=raw_registry(Path(history).read_bytes())
    if len(rows)<len(old) or rows[:len(old)]!=old:raise ValueError('已有历史内容、顺序或元数据变化；拒绝覆盖')
    return rows

def read_base(source,timeout=READ_LOCK_WAIT):
    with published_reader(source,timeout) as c:
        raw=[r[0] for r in c.execute('SELECT payload FROM raw_messages ORDER BY ord')]
        scenes=list(c.execute('SELECT id,payload FROM scenes WHERE active=1 ORDER BY start_ord'))
        cover=list(c.execute('SELECT message_id,scene_id FROM message_coverage'))
        anchors=list(c.execute('SELECT id,scene_id,payload FROM event_anchors'))
        cues=list(c.execute('SELECT anchor_id,cue FROM retrieval_cues'))
    return {'raw':[json.loads(x) for x in raw],'scenes':{x[0]:json.loads(x[1]) for x in scenes},'cover':dict(cover),
            'anchors':{x[0]:(x[1],json.loads(x[2])) for x in anchors},'cues':[(x[0],x[1]) for x in cues]}

def snapshot(archive_dir,history,*,timeout=READ_LOCK_WAIT,cache=None):
    source=Path(archive_dir)/'memory_archive.sqlite3'
    if not source.is_file():raise SnapshotUnavailable('missing archive; install the existing archive first')
    try:
        try:base=read_base(source,timeout)
        except sqlite3.OperationalError as e:
            if not is_busy(e) or cache is None or cache.base is None:raise
            base=cache.base
        rows=overlay_rows(base['raw'],history)
        result=RecallArchive.__new__(RecallArchive);result.path=source.resolve();result.sha=None
        result.source_meta={r['id']:r for r in rows}
        result.raw={r['id']:{'id':r['id'],'ord':r['order'],'session_id':r['session_id'],'role':r['role'],'content':r['content']} for r in rows}
        result.scenes=copy.deepcopy(base['scenes']);result.cover={m:s for m,s in base['cover'].items() if s in result.scenes}
        for mid,r in result.raw.items():
            if mid not in result.cover:
                sid='raw-only:'+mid;result.cover[mid]=sid;result.scenes[sid]={'title':'未整理原文 '+str(r['ord']),'message_ids':[mid],'start_order':r['ord'],'end_order':r['ord']}
        result.anchors={k:copy.deepcopy(v) for k,v in base['anchors'].items() if v[0] in result.scenes}
        result.cues=defaultdict(list)
        for aid,cue in base['cues']:
            if aid in result.anchors:result.cues[aid].append(cue)
        result._build_index()
        if cache is not None:cache.base=base
        return result
    except (OSError,sqlite3.Error,ValueError) as exc:
        raise SnapshotUnavailable(type(exc).__name__+': '+str(exc)) from exc

def pending_from_reader(c,history,retain_recent):
    old=[json.loads(x[0]) for x in c.execute('SELECT payload FROM raw_messages ORDER BY ord')]
    covered={x[0] for x in c.execute('SELECT message_id FROM message_coverage')}
    jobs={x['start_ord']:dict(x) for x in c.execute('SELECT start_ord,status FROM processing_jobs ORDER BY rowid')}
    rows=overlay_rows(old,history);runs=list(uncovered_runs(rows,covered,retain_recent))
    return {'eligible':sum(b-a for a,b,_ in runs),'fresh':sum(b-a for a,b,_ in runs if jobs.get(a,{}).get('status') not in ('blocked','deferred','failed','interrupted')),'retryable':sum(b-a for a,b,_ in runs if jobs.get(a,{}).get('status') in ('failed','interrupted')),'uncovered':len(rows)-len(covered),'covered':len(covered),'runs':len(runs)},len(rows)-len(old)

def file_sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
    return h.hexdigest()

def require_standalone(path):
    # No other writer / WAL mode is permitted on the published database.
    for suffix in ('-wal','-shm','-journal'):
        if Path(str(path)+suffix).exists():raise SnapshotUnavailable('archive sidecar exists; close old writer/checkpoint before publication')
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.05)) as c:
        if c.execute('PRAGMA journal_mode').fetchone()[0]=='wal':raise SnapshotUnavailable('published archive must use DELETE journal mode')

# Insert order follows FK dependencies. Existing archived rows cannot be rewritten.
KEYED={'meta':'key','imports':'sha','raw_messages':'id','sessions':'id','versions':'id','scenes':'id','event_anchors':'id','message_coverage':'message_id','processing_jobs':'id','result_imports':'sha'}
MUTABLE={'meta':{'value'},'sessions':{'payload'},'versions':{'flags'},'processing_jobs':None}
MULTI=('source_spans','retrieval_cues')
COMMIT_KEY='winefox_delta_commit_v1'

def prepare_delta(source,stage,base_sha,*,timeout=READ_LOCK_WAIT):
    # Compute/validate the delta with a READ transaction, outside the exclusive write.
    require_standalone(stage)
    with published_reader(source,timeout) as old, published_reader(stage,READ_LOCK_WAIT) as new:
        old.execute('SELECT 1 FROM meta LIMIT 1').fetchall()
        if file_sha(source)!=base_sha:raise SnapshotUnavailable('published archive changed outside worker; keep staging')
        if new.execute('PRAGMA quick_check').fetchone()[0]!='ok' or new.execute('PRAGMA foreign_key_check').fetchone() is not None:raise ValueError('staging archive integrity failure')
        changes=[]
        for table,key in KEYED.items():
            cols=[r['name'] for r in old.execute(f'PRAGMA table_info({table})')]
            if cols!=[r['name'] for r in new.execute(f'PRAGMA table_info({table})')]:raise ValueError('archive schema differs: '+table)
            k=cols.index(key)
            a={r[k]:tuple(r) for r in old.execute('SELECT * FROM '+table)};b={r[k]:tuple(r) for r in new.execute('SELECT * FROM '+table)}
            if not a.keys()<=b.keys():raise ValueError('staging deleted archived rows: '+table)
            inserts=[v for x,v in b.items() if x not in a]
            updates=[]
            for x in a.keys() & b.keys():
                if a[x]==b[x]:continue
                allowed=MUTABLE.get(table,set());diff={col for i,col in enumerate(cols) if a[x][i]!=b[x][i]}
                if (allowed is not None and not diff<=allowed) or key in diff:raise ValueError('staging rewrites immutable archived rows: '+table)
                updates.append(b[x])
            changes.append((table,cols,key,inserts,updates))
        for table in MULTI:
            cols=[r['name'] for r in old.execute(f'PRAGMA table_info({table})')]
            if cols!=[r['name'] for r in new.execute(f'PRAGMA table_info({table})')]:raise ValueError('archive schema differs: '+table)
            a=Counter(map(tuple,old.execute('SELECT * FROM '+table)));b=Counter(map(tuple,new.execute('SELECT * FROM '+table)))
            if a-b:raise ValueError('staging deleted archived rows: '+table)
            changes.append((table,cols,None,list((b-a).elements()),[]))
        return changes

def atomic_text(path,text):
    fd,name=tempfile.mkstemp(prefix='.pending-',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:f.write(text);f.flush();os.fsync(f.fileno())
        os.replace(name,path)
        if os.name!='nt':
            fd=os.open(path.parent,os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)
    finally:Path(name).unlink(missing_ok=True)

def committed(source,stage_sha,*,timeout=READ_LOCK_WAIT):
    with published_reader(source,timeout) as c:
        row=c.execute('SELECT value FROM meta WHERE key=?',(COMMIT_KEY,)).fetchone()
        return row is not None and row[0]==stage_sha

def publish(stage,source,base_sha,*,timeout=PUBLISH_LOCK_WAIT,history=None):
    # A ready stage survives all lock timeouts. Check the commit marker first so
    # a crash after COMMIT never repeats the model call or the SQL inserts.
    stage_sha=file_sha(stage)
    deadline=time.monotonic()+max(0,timeout)
    remaining=lambda:max(0,deadline-time.monotonic())
    try:
        if committed(source,stage_sha,timeout=remaining()):return True
        if history is not None:verify_staged_history(stage,history)
        changes=prepare_delta(source,stage,base_sha,timeout=remaining())
    except sqlite3.OperationalError as e:
        # Another writer may hold the DB during even the read-only preflight.
        # Leave the complete ready stage intact; retry on the next worker trigger.
        if is_busy(e):return False
        raise
    if not any(ins or upd for _,_,_,ins,upd in changes):return True
    while True:
        # BEGIN EXCLUSIVE atomically acquires reader-free write access in DELETE mode.
        # No external lock-file check followed by a vulnerable gap.
        try:
            with closing(sqlite3.connect(source,timeout=0)) as c:
                c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA synchronous=FULL');c.execute('PRAGMA busy_timeout=0')
                if c.execute('PRAGMA journal_mode').fetchone()[0]!='delete':raise ValueError('published archive must use DELETE journal mode')
                c.execute('BEGIN EXCLUSIVE')
                try:
                    if file_sha(source)!=base_sha:raise SnapshotUnavailable('published archive changed outside worker; keep staging')
                    for table,cols,key,inserts,updates in changes:
                        if inserts:c.executemany(f'INSERT INTO {table} ({",".join(cols)}) VALUES ({",".join("?" for _ in cols)})',inserts)
                        if updates:
                            k=cols.index(key);other=[i for i in range(len(cols)) if i!=k]
                            c.executemany(f'UPDATE {table} SET '+','.join(cols[i]+'=?' for i in other)+f' WHERE {key}=?', [tuple(v[i] for i in other)+(v[k],) for v in updates])
                    c.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',(COMMIT_KEY,stage_sha))
                    c.commit()
                except BaseException:c.rollback();raise
            return True
        except sqlite3.OperationalError as e:
            if not is_busy(e):raise
            if not wait_for_retry(deadline):return False

def finish_cache(cache_dir):
    # Atomic removal from the active namespace; a crash during cleanup cannot leave a partial active staging directory.
    finished=cache_dir.with_name('.completed-'+uuid.uuid4().hex)
    os.replace(cache_dir,finished)
    shutil.rmtree(finished,ignore_errors=True)

def verify_staged_history(stage,history):
    with published_reader(stage) as c:old=[json.loads(x[0]) for x in c.execute('SELECT payload FROM raw_messages ORDER BY ord')]
    overlay_rows(old,history)

def archive_once(archive_dir,history,key,*,caller=None,threshold=30,retain_recent=20,max_jobs=100,max_api_requests=120,force=False,publish_timeout=PUBLISH_LOCK_WAIT):
    root=Path(archive_dir);source=root/'memory_archive.sqlite3'
    try:lock=acquire_lock(root)
    except RuntimeError as e:raise ArchiveBusy(str(e)) from e
    try:
        if not source.is_file():raise SnapshotUnavailable('missing archive')
        cache_dir=root/'archive_staging';stage=cache_dir/source.name;marker=cache_dir/'base.sha256';ready=cache_dir/'ready.json';raw_cache=cache_dir/'source_snapshot.jsonl'
        if cache_dir.exists():
            if not stage.is_file() or not marker.is_file():raise SnapshotUnavailable('incomplete staging cache; inspect before retry')
            if ready.exists():
                saved=json.loads(ready.read_text(encoding='utf-8'));stage_sha=file_sha(stage)
                if saved['stage_sha']!=stage_sha:raise SnapshotUnavailable('staging result checksum mismatch')
                done=publish(stage,source,marker.read_text().strip(),timeout=publish_timeout,history=history)
                if done:finish_cache(cache_dir)
                return {**saved['result'],'publish_pending':not done,'resumed_publication':True}
        require_standalone(source);base_sha=file_sha(source)
        if cache_dir.exists() and marker.read_text().strip()!=base_sha:
            # Compatibility with a v0.6.2 cache already published using whole-file replacement.
            if file_sha(stage)!=base_sha:raise SnapshotUnavailable('staging base mismatch; preserve cache for inspection')
            finish_cache(cache_dir)
        if not cache_dir.exists():
            building=Path(tempfile.mkdtemp(prefix='.staging-build-',dir=root))
            try:
                backup_db(source,building/source.name)
                if file_sha(source)!=base_sha:raise SnapshotUnavailable('published archive changed during staging')
                (building/'base.sha256').write_text(base_sha,encoding='ascii')
                os.replace(building,cache_dir)
            finally:
                if building.exists():shutil.rmtree(building)
        # Capture raw history once for the cycle, then release every formal DB connection.
        # Keep full JSONL prefix for strict canonical IDs and session boundaries; only uncovered windows reach the API.
        data=Path(history).read_bytes();raw_registry(data)
        fd,name=tempfile.mkstemp(prefix='.raw-',dir=cache_dir)
        try:
            with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
            os.replace(name,raw_cache)
        finally:Path(name).unlink(missing_ok=True)
        arc=Archive(cache_dir)
        cfg=arc.config({'reliable':True,'model':'deepseek-flash','base_url':'https://api.deepseek.com','temperature':.2,'json_mode':True,'max_tokens':30000,'timeout':240,'owner_confirmed':True,'retain_recent':retain_recent,'seal_tail':False,'max_jobs':max_jobs,'structure_attempts':3,'recovery_passes':2,'max_api_requests':max_api_requests,'network_retries':1})
        kw={} if caller is None else {'caller':caller}
        result=cycle(arc,raw_cache,cfg,key,threshold=threshold,force=force,**kw)
        if file_sha(stage)==base_sha:finish_cache(cache_dir);return {**result,'publish_pending':False}
        atomic_text(ready,json.dumps({'stage_sha':file_sha(stage),'result':result},ensure_ascii=False))
        done=publish(stage,source,base_sha,timeout=publish_timeout,history=history)
        if done:finish_cache(cache_dir)
        return {**result,'publish_pending':not done}
    finally:lock.close()

class ArchiveScheduler:
    """Signal-only foreground. One supervisor, one subprocess; pending signals coalesce.
    Child can finish current cycle after CLI exits; later start catches unsynced tail.
    No join, no queue containing private text, no key on command line.
    """
    def __init__(self,archive_dir,history,key,entry,log):
        self.archive_dir=Path(archive_dir);self.history=Path(history);self.key=key;self.entry=Path(entry);self.log=Path(log)
        self.event=threading.Event();self.stop=threading.Event();self.thread=threading.Thread(target=self._loop,daemon=True);self.thread.start()
    def kick(self):self.event.set()
    def close(self):self.stop.set();self.event.set()
    def _loop(self):
        while not self.stop.is_set():
            self.event.wait();self.event.clear()
            if self.stop.is_set():break
            try:
                self.log.parent.mkdir(parents=True,exist_ok=True)
                env=os.environ.copy();env['WINEFOX_ARCHIVE_API_KEY']=self.key
                args=[sys.executable,str(self.entry),'archive-worker','--archive-dir',str(self.archive_dir),'--history',str(self.history)]
                with self.log.open('a',encoding='utf-8') as log:
                    proc=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=log,stderr=log,env=env,creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name=='nt' else 0),start_new_session=(os.name!='nt'))
                    rc=proc.wait() # supervisor only
                    if rc:log.write(f'worker exit {rc}; next explicit chat startup retries\n');log.flush();break
            except Exception as exc:
                try:
                    with self.log.open('a',encoding='utf-8') as log:log.write('worker launch failure: '+type(exc).__name__+'\n')
                except OSError:pass
                break

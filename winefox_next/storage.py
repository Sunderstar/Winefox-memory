"""Single archive writer, independent per-turn read snapshot and raw overlay."""
from contextlib import closing
from pathlib import Path
import sqlite3, tempfile, time, json, threading, subprocess, sys, os, shutil, hashlib
from winefox_experience_lab.archive import Archive, sha
from winefox_experience_lab.auto_archive import cycle
from winefox_experience_lab.archive_server import acquire_lock
from recall_lab import Archive as RecallArchive

class SnapshotUnavailable(RuntimeError): pass
class ArchiveBusy(RuntimeError): pass

def sync_raw(archive,history):
    data=Path(history).read_bytes()
    for line in data.decode('utf-8-sig').splitlines():
        if line.strip() and not isinstance(json.loads(line),dict):raise ValueError('invalid raw row')
    with archive.db() as c: same=archive.source_sha(c)==sha(data)
    return 0 if same else archive.raw_import(Path(history).name,data)['added']

def backup_db(source,target,timeout=1.5):
    deadline=time.monotonic()+timeout
    def progress(status,remaining,total):
        if time.monotonic()>deadline:raise SnapshotUnavailable('archive snapshot busy')
    with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True,timeout=.05)) as src, closing(sqlite3.connect(target,timeout=.05)) as dst:
        src.backup(dst,pages=128,progress=progress,sleep=.025)
        dst.execute('PRAGMA journal_mode=DELETE')

class ReadCache:
    """Last successfully validated published base, per terminal, never an overlay."""
    def __init__(self):self.base=None

def snapshot(archive_dir,history,*,timeout=1.5,cache=None):
    source=Path(archive_dir)/'memory_archive.sqlite3'
    if not source.is_file():raise SnapshotUnavailable('missing archive; install the existing archive first')
    try:
        with tempfile.TemporaryDirectory(prefix='winefox-turn-') as tmp:
            target=Path(tmp)/source.name
            try:
                backup_db(source,target,timeout)
                base=target.read_bytes()
            except (SnapshotUnavailable,sqlite3.Error,OSError):
                if cache is None or cache.base is None:raise
                target.unlink(missing_ok=True)
                for suffix in ('-journal','-wal','-shm'):Path(str(target)+suffix).unlink(missing_ok=True)
                base=cache.base;target.write_bytes(base)
            overlay=Archive(tmp)
            sync_raw(overlay,history)
            result=RecallArchive(target)
            with overlay.db() as c:
                result.source_meta={x['id']:json.loads(x['payload']) for x in c.execute('SELECT id,payload FROM raw_messages')}
            if cache is not None:cache.base=base
            return result
    except (OSError,sqlite3.Error,ValueError) as exc:
        raise SnapshotUnavailable(type(exc).__name__) from exc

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

def publish(stage,source,base_sha,*,timeout=5):
    # Prepare a closed, validated copy on the same filesystem; never overwrite live bytes.
    require_standalone(stage)
    with closing(sqlite3.connect(stage.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        if c.execute('PRAGMA quick_check').fetchone()[0]!='ok' or c.execute('PRAGMA foreign_key_check').fetchone() is not None:raise ValueError('staging archive integrity failure')
    fd,name=tempfile.mkstemp(prefix='.publish-',suffix='.sqlite3',dir=source.parent);os.close(fd);temp=Path(name)
    try:
        shutil.copyfile(stage,temp)
        with temp.open('rb+') as f:os.fsync(f.fileno())
        deadline=time.monotonic()+timeout
        while True:
            require_standalone(source)
            if file_sha(source)!=base_sha:raise SnapshotUnavailable('published archive changed outside worker; keep staging for inspection')
            try:os.replace(temp,source);break
            except PermissionError:
                if time.monotonic()>=deadline:raise
                time.sleep(.05)
        if os.name!='nt':
            fd=os.open(source.parent,os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)
    finally:temp.unlink(missing_ok=True)

def archive_once(archive_dir,history,key,*,caller=None,threshold=30,retain_recent=20,max_jobs=100,max_api_requests=120,force=False):
    root=Path(archive_dir);source=root/'memory_archive.sqlite3'
    try:lock=acquire_lock(root)
    except RuntimeError as e:raise ArchiveBusy(str(e)) from e
    try:
        if not source.is_file():raise SnapshotUnavailable('missing archive')
        require_standalone(source);base_sha=file_sha(source)
        cache_dir=root/'archive_staging';stage=cache_dir/source.name;marker=cache_dir/'base.sha256'
        # Keep interrupted checkpoints. If publication already succeeded before a crash, discard only that identical cache.
        if cache_dir.exists():
            if not stage.is_file() or not marker.is_file():raise SnapshotUnavailable('incomplete staging cache; inspect before retry')
            if marker.read_text().strip()!=base_sha:
                if file_sha(stage)!=base_sha:raise SnapshotUnavailable('staging base mismatch; preserve cache for inspection')
                shutil.rmtree(cache_dir)
        if not cache_dir.exists():
            building=Path(tempfile.mkdtemp(prefix='.staging-build-',dir=root))
            try:
                backup_db(source,building/source.name)
                (building/'base.sha256').write_text(base_sha,encoding='ascii')
                os.replace(building,cache_dir)
            finally:
                if building.exists():shutil.rmtree(building)
        arc=Archive(cache_dir)
        cfg=arc.config({'reliable':True,'model':'deepseek-flash','base_url':'https://api.deepseek.com','temperature':.2,'json_mode':True,'max_tokens':30000,'timeout':240,'owner_confirmed':True,'retain_recent':retain_recent,'seal_tail':False,'max_jobs':max_jobs,'structure_attempts':3,'recovery_passes':2,'max_api_requests':max_api_requests,'network_retries':1})
        kw={} if caller is None else {'caller':caller}
        result=cycle(arc,history,cfg,key,threshold=threshold,force=force,**kw)
        # Publish completed records AND valid recovery checkpoints, even when a model job failed.
        if file_sha(stage)!=base_sha:publish(stage,source,base_sha)
        shutil.rmtree(cache_dir)
        return result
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

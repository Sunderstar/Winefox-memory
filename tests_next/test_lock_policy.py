"""Real SQLite lock contention and immutable per-turn retrieval view (no network)."""
import json, sqlite3, subprocess, sys, tempfile, threading, time, unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from maidcore import MaidCore
from winefox_next import storage
from winefox_experience_lab.archive import Archive,j
from winefox_next.storage import archive_once,snapshot,ReadCache,SnapshotUnavailable,published_reader
from winefox_next.workbench import Workbench
from winefox_next.session import NextSession
import test_next

class LockPolicyTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.core=MaidCore(self.root/'data');self.core.write_persona('测试人格');self.core.write_memory_document('测试核心')
        self.core.append_exchange('唯一旧记忆','旧回答');self.dir=self.root/'archive';a=Archive(self.dir);a.raw_import('chat_history.jsonl',self.core.chat_file.read_bytes());self.db=self.dir/'memory_archive.sqlite3';self.calls=[]
        for i in range(7):self.core.append_exchange('合成工具盒'+str(i),'答'+str(i))
    def fake(self,msg,cfg,key,stage,retries,on_attempt):
        self.calls.append(stage);inp=json.loads(msg[-1]['content']);rows=inp['messages'];starts=[x['start_id'] for x in inp.get('scenes_fixed',[])];on_attempt({'stage':stage,'status':'ok'})
        obj={'scenes':[{'start_id':rows[i]['id'],'title':'测试场景'+str(i),'boundary_reason':'test'} for i in ([0,4] if len(rows)>4 else [0])]} if stage=='scene' else {'anchors':[{'label':'合成工具盒','kind':'event','subject':'shared','evidence_ids':[x],'retrieval_cues':['独特线索']} for x in starts]}
        return (j(obj),{'prompt_tokens':50},1),[]
    def run_archive(self,**kw):return archive_once(self.dir,self.core.chat_file,'mock',force=True,retain_recent=0,caller=kw.pop('caller',self.fake),**kw)
    def no_api(self,*a,**kw):self.fail('ready result must not call API')
    def ready_stage(self):
        with published_reader(self.db):
            r=self.run_archive(publish_timeout=0);self.assertTrue(r['publish_pending'])
        self.assertTrue((self.dir/'archive_staging'/'ready.json').is_file())
    def test_real_readers_wait_for_writer_and_retry_at_half_second(self):
        self.assertEqual((storage.LOCK_RETRY_INTERVAL,storage.READ_LOCK_WAIT,storage.PUBLISH_LOCK_WAIT),(.5,3.,30.))
        # Both a cold chat snapshot and a workbench status query use the actual lock,
        # not a flag check that could race with a writer.
        w=Workbench(self.core.root,self.dir,self.root/'.env',self.root/'entry.py')
        for name,fn in [('cold snapshot',lambda:snapshot(self.dir,self.core.chat_file)),('workbench',w.status)]:
            with self.subTest(name=name),closing(sqlite3.connect(self.db,timeout=0)) as lock:
                lock.execute('BEGIN EXCLUSIVE');blocked=threading.Event();real_wait=storage.wait_for_retry
                def waited(deadline):blocked.set();return real_wait(deadline)
                with patch.object(storage,'wait_for_retry',side_effect=waited),ThreadPoolExecutor(max_workers=1) as pool:
                    start=time.monotonic();future=pool.submit(fn)
                    try:self.assertTrue(blocked.wait(2));self.assertFalse(future.done())
                    finally:lock.rollback()
                    self.assertTrue(future.result(timeout=5));self.assertGreaterEqual(time.monotonic()-start,.45)
    def test_timeout_warm_cache_keeps_fresh_raw_and_cold_reports_lock(self):
        cache=ReadCache();snapshot(self.dir,self.core.chat_file,cache=cache);self.core.append_exchange('锁期间新增原文','新回复')
        with closing(sqlite3.connect(self.db,timeout=0)) as lock:
            lock.execute('BEGIN EXCLUSIVE')
            try:
                a=snapshot(self.dir,self.core.chat_file,timeout=.12,cache=cache)
                self.assertTrue(any(x['content']=='锁期间新增原文' for x in a.raw.values()))
                with self.assertRaisesRegex(SnapshotUnavailable,'locked|busy'):snapshot(self.dir,self.core.chat_file,timeout=.12)
            finally:lock.rollback()
    def test_ready_stage_retained_when_writer_blocks_commit_marker_check(self):
        self.ready_stage();calls=list(self.calls);ready=self.dir/'archive_staging'/'ready.json';marker=ready.read_bytes()
        with closing(sqlite3.connect(self.db,timeout=0)) as lock:
            lock.execute('BEGIN EXCLUSIVE')
            try:r=self.run_archive(caller=self.no_api,publish_timeout=.12);self.assertTrue(r['publish_pending']);self.assertEqual(ready.read_bytes(),marker)
            finally:lock.rollback()
        r=self.run_archive(caller=self.no_api);self.assertFalse(r['publish_pending']);self.assertTrue(r['resumed_publication']);self.assertEqual(self.calls,calls)
    def test_busy_at_commit_rolls_back_and_retries_without_duplicate_rows(self):
        self.ready_stage();real_connect=sqlite3.connect;injected=[]
        class BusyCommit(sqlite3.Connection):
            def commit(c):
                if not injected:
                    injected.append(c.execute('SELECT count(*) FROM raw_messages').fetchone()[0])
                    raise sqlite3.OperationalError('database is locked')
                return super().commit()
        def connect(database,*a,**kw):
            if isinstance(database,Path) and database==self.db:kw['factory']=BusyCommit
            return real_connect(database,*a,**kw)
        with patch.object(storage.sqlite3,'connect',side_effect=connect):
            r=self.run_archive(caller=self.no_api,publish_timeout=3)
        self.assertFalse(r['publish_pending']);self.assertEqual(injected,[16])
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM raw_messages').fetchone()[0],16)
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(),[])
    def test_current_turn_memory_stays_fixed_even_if_archive_publishes_between_tools(self):
        a=snapshot(self.dir,self.core.chat_file);mid=next(k for k,v in a.raw.items() if v['content']=='唯一旧记忆');sid=a.cover[mid];self.assertTrue(sid.startswith('raw-only:'))
        def main(p,n):
            if n==1:return test_next.response(calls=[test_next.call('search_memory',{'query':'唯一旧记忆'},'discover')])
            if n==2:
                discovered=next(json.loads(m['content']) for m in p['messages'] if m['role']=='tool' and m['tool_call_id']=='discover')
                self.assertIn(sid,[card['scene_id'] for card in discovered['working_memory']['live_cards']])
                # Real publication between discovery and reading; the turn already
                # holds its own independent in-memory retrieval view.
                r=self.run_archive(publish_timeout=0);self.assertFalse(r['publish_pending'])
                current=snapshot(self.dir,self.core.chat_file);self.assertNotEqual(current.cover[mid],sid)
                return test_next.response(calls=[test_next.call('read_scene',{'scene_id':sid},'old-scene')])
            self.assertEqual(n,3);out=next(json.loads(m['content']) for m in p['messages'] if m['role']=='tool' and m['tool_call_id']=='old-scene')
            self.assertEqual(out['status'],'ok',out);self.assertTrue(any('唯一旧记忆' in m['text'] for m in out['messages']))
            return test_next.response('完成')
        def aux(p,n):
            inp=json.loads(p['messages'][-1]['content']);return test_next.response('{"event":"","topic":"","keyword":""}' if 'goal' in inp else '{"open":[]}')
        session=NextSession(self.core,self.dir,test_next.FakeAPI('deepseek-flash',main),test_next.FakeAPI('deepseek-v4-pro',aux),notice=lambda _:None)
        self.assertEqual(session.reply('测试中途归档'),'完成')
    def test_abnormal_process_exit_releases_sqlite_lock_and_rolls_back(self):
        script="import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],timeout=0);c.execute('BEGIN EXCLUSIVE');c.execute(\"INSERT INTO meta(key,value) VALUES('uncommitted_test','bad')\");print('locked',flush=True);time.sleep(60)"
        with subprocess.Popen([sys.executable,'-c',script,str(self.db)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(),'locked')
                with self.assertRaisesRegex(SnapshotUnavailable,'locked|busy'):snapshot(self.dir,self.core.chat_file,timeout=.12)
            finally:proc.terminate();proc.wait(timeout=5)
        # A hot journal from an uncommitted writer may require writable recovery;
        # use SQLite's own transaction recovery, not manual sidecar deletion.
        with closing(sqlite3.connect(self.db)) as c:self.assertIsNone(c.execute("SELECT value FROM meta WHERE key='uncommitted_test'").fetchone());self.assertEqual(c.execute('PRAGMA quick_check').fetchone()[0],'ok')
        self.assertTrue(snapshot(self.dir,self.core.chat_file).raw)

if __name__=='__main__':unittest.main()

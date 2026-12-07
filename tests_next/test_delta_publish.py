import json, sqlite3, tempfile, threading, unittest, time
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from maidcore import MaidCore
from winefox_next.storage import archive_once,snapshot,ReadCache,SnapshotUnavailable,prepare_delta,file_sha
from winefox_next.workbench import Workbench
from winefox_experience_lab.archive import Archive,j
from recall_lab import Archive as OldReader

class DeltaTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.core=MaidCore(self.root/'data');self.core.write_persona('测试人格');self.core.write_memory_document('测试核心')
        self.core.append_exchange('老消息','老回复');self.dir=self.root/'archive';a=Archive(self.dir);a.raw_import('chat_history.jsonl',self.core.chat_file.read_bytes());self.db=self.dir/'memory_archive.sqlite3';self.calls=[]
        for i in range(7):self.core.append_exchange('合成工具盒'+str(i),'答'+str(i))
    def fake(self,msg,cfg,key,stage,retries,on_attempt):
        self.calls.append(stage);inp=json.loads(msg[-1]['content']);rows=inp['messages'];starts=[x['start_id'] for x in inp.get('scenes_fixed',[])];on_attempt({'stage':stage,'status':'ok'})
        obj={'scenes':[{'start_id':rows[i]['id'],'title':'测试场景'+str(i),'boundary_reason':'test'} for i in ([0,4] if len(rows)>4 else [0])]} if stage=='scene' else {'anchors':[{'label':'合成工具盒','kind':'event','subject':'shared','evidence_ids':[x],'retrieval_cues':['独特线索']} for x in starts]}
        return (j(obj),{'prompt_tokens':50},1),[]
    def no_api(self,*a,**kw):self.fail('ready result must not call API')
    def run_archive(self,**kw):return archive_once(self.dir,self.core.chat_file,'mock',force=True,retain_recent=0,caller=kw.pop('caller',self.fake),**kw)
    def counts(self):
        with closing(sqlite3.connect(self.db)) as c:return tuple(c.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('raw_messages','scenes','message_coverage','retrieval_cues'))
    def test_real_reader_blocks_only_publication_and_resume_no_api(self):
        before=self.counts();inode=self.db.stat().st_ino;oldsha=file_sha(self.db)
        lock=sqlite3.connect(self.db,timeout=0);lock.execute('BEGIN');lock.execute('SELECT count(*) FROM raw_messages').fetchone()
        try:
            r=self.run_archive(publish_timeout=.15);self.assertTrue(r['publish_pending']);self.assertTrue(self.calls);self.assertEqual(self.counts(),before);self.assertEqual(file_sha(self.db),oldsha)
            stage=self.dir/'archive_staging';self.assertTrue((stage/'ready.json').is_file());self.assertTrue((stage/'source_snapshot.jsonl').is_file())
            # A cold terminal and workbench can still read while the existing reader is open; no SQLite backup required.
            with patch('winefox_next.storage.backup_db',side_effect=AssertionError('foreground must not copy DB')):
                arc=snapshot(self.dir,self.core.chat_file);self.assertTrue(any(r['content']=='合成工具盒6' for r in arc.raw.values()));self.assertTrue(arc.search('合成工具盒','R3'))
                w=Workbench(self.core.root,self.dir,self.root/'.env',self.root/'entry.py');status=w.status();self.assertTrue(status['publish_pending']);self.assertEqual(status['total_raw'],16)
        finally:lock.rollback();lock.close()
        self.core.append_exchange('等待提交期间新增','新回复');r=self.run_archive(caller=self.no_api);self.assertFalse(r['publish_pending']);self.assertTrue(r['resumed_publication']);self.assertGreater(self.counts()[1],0);self.assertEqual(self.counts()[0],16);self.assertEqual(self.db.stat().st_ino,inode);self.assertFalse((self.dir/'archive_staging').exists())
        arc=snapshot(self.dir,self.core.chat_file);self.assertTrue(any(r['content']=='等待提交期间新增' for r in arc.raw.values()))
        with closing(sqlite3.connect(self.db)) as c:self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok');self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(),[])
    def test_worker_waits_for_reader_release(self):
        held=threading.Event();release=threading.Event();errors=[]
        def reader():
            with closing(sqlite3.connect(self.db)) as c:
                c.execute('BEGIN');c.execute('SELECT * FROM meta').fetchall();held.set();release.wait(5)
        t=threading.Thread(target=reader);t.start();self.assertTrue(held.wait(2))
        def run():
            try:result.append(self.run_archive(publish_timeout=5))
            except Exception as e:errors.append(e)
        result=[];w=threading.Thread(target=run);w.start()
        try:
            until=time.monotonic()+3
            while not (self.dir/'archive_staging'/'ready.json').exists() and time.monotonic()<until:time.sleep(.02)
            self.assertTrue((self.dir/'archive_staging'/'ready.json').exists());self.assertTrue(w.is_alive());self.assertTrue(snapshot(self.dir,self.core.chat_file).raw)
        finally:release.set();t.join(5);w.join(6)
        self.assertFalse(errors);self.assertFalse(result[0]['publish_pending']);self.assertFalse(w.is_alive())
    def test_crash_after_commit_is_idempotent(self):
        with patch('winefox_next.storage.finish_cache',side_effect=OSError('simulated crash after commit')):
            with self.assertRaises(OSError):self.run_archive()
        counts=self.counts();h=file_sha(self.db)
        self.assertTrue((self.dir/'archive_staging'/'ready.json').exists());self.assertGreater(counts[1],0)
        r=self.run_archive(caller=self.no_api);self.assertFalse(r['publish_pending']);self.assertEqual(self.counts(),counts);self.assertEqual(file_sha(self.db),h)
    def test_history_rewrite_rejected_before_commit(self):
        lock=sqlite3.connect(self.db);lock.execute('BEGIN');lock.execute('SELECT * FROM meta').fetchall()
        try:self.assertTrue(self.run_archive(publish_timeout=0)['publish_pending'])
        finally:lock.rollback();lock.close()
        before=file_sha(self.db);data=self.core.chat_file.read_text(encoding='utf-8');self.core.chat_file.write_text(data.replace('合成工具盒0','改写内容'),encoding='utf-8')
        with self.assertRaises(ValueError):self.run_archive(caller=self.no_api)
        self.assertEqual(file_sha(self.db),before);self.assertTrue((self.dir/'archive_staging'/'ready.json').exists())
    def test_retrieval_parity_and_scene_title(self):
        self.run_archive();old=OldReader(self.db);new=snapshot(self.dir,self.core.chat_file)
        self.assertEqual(old.raw,new.raw);self.assertEqual(old.scenes,new.scenes);self.assertEqual(old.cover,new.cover);self.assertEqual(old.anchors,new.anchors);self.assertEqual(old.cues,new.cues);self.assertEqual(old.search('合成工具盒','R3'),new.search('合成工具盒','R3'))
        w=Workbench(self.core.root,self.dir,self.root/'.env',self.root/'entry.py');r=w.scenes();self.assertGreater(r['total'],0)
        for row in r['items']:self.assertEqual(row['title'],row['payload']['title']);self.assertEqual(w.scene(row['id'])['title'],row['title'])
    def test_legacy_stage_without_ready_marker_resumes(self):
        # Reproduce the previous public release's staging format (before ready.json).
        from winefox_next.storage import backup_db
        from winefox_experience_lab.auto_archive import cycle
        stage=self.dir/'archive_staging';stage.mkdir()
        before=file_sha(self.db);backup_db(self.db,stage/self.db.name)
        (stage/'base.sha256').write_text(before,encoding='ascii')
        arc=Archive(stage);cfg=arc.config({'reliable':True,'model':'deepseek-flash','base_url':'https://api.deepseek.com','temperature':.2,'json_mode':True,'max_tokens':30000,'timeout':240,'owner_confirmed':True,'retain_recent':0,'seal_tail':False,'max_jobs':100,'structure_attempts':3,'recovery_passes':2,'max_api_requests':120,'network_retries':1})
        result=cycle(arc,self.core.chat_file,cfg,'mock',force=True,caller=self.fake)
        self.assertTrue(result['ran']);self.assertLess(result['after']['eligible'],30);self.assertGreater(result['after']['covered'],0)
        self.assertFalse((stage/'ready.json').exists());self.assertEqual(file_sha(self.db),before)
        calls=list(self.calls);result=archive_once(self.dir,self.core.chat_file,'mock',force=False,retain_recent=0,caller=self.no_api)
        self.assertFalse(result['publish_pending']);self.assertEqual(self.calls,calls)
        self.assertFalse(stage.exists());self.assertEqual(self.counts()[0],16)
    def test_immutable_existing_rows_rejected(self):
        from winefox_next.storage import backup_db
        stage=self.root/'stage.sqlite3';backup_db(self.db,stage)
        with closing(sqlite3.connect(stage)) as c:c.execute("UPDATE raw_messages SET content='bad' WHERE ord=0");c.commit()
        with self.assertRaises(ValueError):prepare_delta(self.db,stage,file_sha(self.db))

if __name__=='__main__':unittest.main()

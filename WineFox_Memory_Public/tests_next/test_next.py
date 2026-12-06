import unittest, tempfile, json, threading, time, sqlite3, copy
from pathlib import Path
from unittest.mock import patch
from maidcore import MaidCore
from winefox_next.storage import snapshot,archive_once,SnapshotUnavailable,ArchiveScheduler,ReadCache
from winefox_next.session import NextSession,review_hash,check_approval,tool_specs,MAIN_PROFILE,DIARY_RUNTIME,ENVIRONMENT
from winefox_experience_lab.archive import Archive,j
from winefox_experience_lab.archive_server import acquire_lock
from winefox_experience_lab.prompt_experiment import prompt_hash,system_prompt
import active_memory as am

def response(text=None,calls=None,reasoning='mock reasoning'):
    m={'role':'assistant','content':text}
    if calls:m.update(tool_calls=calls,reasoning_content=reasoning)
    return {'choices':[{'finish_reason':'tool_calls' if calls else 'stop','message':m}]}

def call(name,args,i):return {'id':i,'type':'function','function':{'name':name,'arguments':json.dumps(args,ensure_ascii=False)}}

class FakeAPI:
    def __init__(self,model,fn):self.model=model;self.fn=fn;self.requests=[]
    def __call__(self,p):self.requests.append(copy.deepcopy(p));return self.fn(p,len(self.requests))

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.core=MaidCore(self.root/'data');self.core.write_persona('原人格不变');self.core.write_memory_document('原Core不变')
        self.core.append_exchange('旧原文','旧回答');self.dir=self.root/'archive';a=Archive(self.dir);a.raw_import('chat_history.jsonl',self.core.chat_file.read_bytes())
    def empty_recall(self):
        def fn(p,n):
            inp=json.loads(p['messages'][-1]['content'])
            if 'goal' in inp:return response(json.dumps({'event':'旧原文','topic':'','keyword':''}))
            return response('{"open":[]}')
        return FakeAPI('deepseek-v4-pro',fn)
    def test_raw_overlay_during_writer_lock(self):
        lock=acquire_lock(self.dir);self.addCleanup(lock.close)
        self.core.append_exchange('银杏叶独特新消息','新回答');start=time.monotonic();arc=snapshot(self.dir,self.core.chat_file)
        self.assertLess(time.monotonic()-start,3);mt=am.MemoryTools(arc)
        hits=mt.invoke('search_memory','{"query":"银杏叶独特新消息"}')['hits'];sid=next(h['scene_id'] for h in hits if h['scene_id'].startswith('raw-only:'))
        out=mt.invoke('read_scene',json.dumps({'scene_id':sid}));self.assertTrue(any('银杏叶' in m['text'] for m in out['messages']))
        with sqlite3.connect(self.dir/'memory_archive.sqlite3') as c:self.assertEqual(c.execute('select count(*) from raw_messages').fetchone()[0],2)
    def test_actual_archive_remote_wait_parallel(self):
        for i in range(27):self.core.append_exchange(f'前文{i}',f'回答{i}')
        started=threading.Event();release=threading.Event();errors=[]
        def fake(msg,cfg,key,stage,retries,on_attempt):
            self.assertEqual(cfg['model'],'deepseek-flash');self.assertEqual(cfg['reasoning_effort'],'high');self.assertEqual(cfg['prompt_hash'],prompt_hash('P2'));self.assertEqual(msg[0]['content'],system_prompt('P2',stage))
            started.set();release.wait(10);inp=json.loads(msg[-1]['content']);rows=inp['messages'];starts=[x['start_id'] for x in inp.get('scenes_fixed',[])];on_attempt({'stage':stage,'status':'ok'})
            out={'scenes':[{'start_id':rows[0]['id'],'title':'场景','boundary_reason':'test'}]} if stage=='scene' else {'anchors':[{'label':'记忆','kind':'event','subject':'shared','evidence_ids':[x],'retrieval_cues':['test']} for x in starts]}
            return (j(out),{'prompt_tokens':50},1),[]
        def worker():
            try:archive_once(self.dir,self.core.chat_file,'mock',caller=fake)
            except Exception as e:errors.append(e)
        before=(self.dir/'memory_archive.sqlite3').read_bytes();t=threading.Thread(target=worker);t.start()
        try:
            self.assertTrue(started.wait(5));self.assertEqual(before,(self.dir/'memory_archive.sqlite3').read_bytes());self.assertTrue((self.dir/'archive_staging'/'memory_archive.sqlite3').is_file());self.core.append_exchange('归档仍在等待的新消息','新回复')
            api=FakeAPI('deepseek-flash',lambda p,n:response('正常回复'));s=NextSession(self.core,self.dir,api,self.empty_recall(),notice=lambda x:None)
            self.assertEqual(s.reply('同时聊天'),'正常回复');self.assertTrue(t.is_alive());self.assertEqual(self.core.chat_history()[-1]['content'],'正常回复')
            arc=snapshot(self.dir,self.core.chat_file);self.assertTrue(any(r['content']=='正常回复' for r in arc.raw.values()))
        finally:release.set();t.join(15)
        self.assertFalse(t.is_alive());self.assertEqual(errors,[]);self.assertFalse((self.dir/'archive_staging').exists());self.assertNotEqual(before,(self.dir/'memory_archive.sqlite3').read_bytes())
    def test_prefix_mismatch_no_write(self):
        before=(self.dir/'memory_archive.sqlite3').read_bytes();self.core.chat_file.write_text('{"id":"different","role":"user","content":"changed"}\n',encoding='utf-8')
        with self.assertRaises(SnapshotUnavailable):snapshot(self.dir,self.core.chat_file)
        self.assertEqual((self.dir/'memory_archive.sqlite3').read_bytes(),before)
    def test_mixed_tools_reasoning_and_no_legacy(self):
        def main(p,n):
            if n==1:return response(calls=[call('search_memory',{'query':'旧原文'},'m1'),call('winefox_get_current_time',{},'t1'),call('winefox_diary_read',{'action':'index'},'d1')])
            self.assertEqual([m['tool_call_id'] for m in p['messages'] if m['role']=='tool'],['m1','t1','d1']);self.assertTrue(any(m.get('reasoning_content')=='mock reasoning' for m in p['messages']));results=[json.loads(m['content']) for m in p['messages'] if m['role']=='tool'];self.assertTrue(all(v.get('status')!='error' for v in results),results);self.assertIn('pages',results[-1]);return response('完成')
        api=FakeAPI('deepseek-flash',main)
        s=NextSession(self.core,self.dir,api,self.empty_recall(),notice=lambda x:None);self.assertEqual(s.reply('问题'),'完成')
        self.assertIn('原人格不变',api.requests[0]['messages'][0]['content']);self.assertIn('原Core不变',api.requests[0]['messages'][0]['content']);self.assertNotIn('expand_episode',[x['function']['name'] for x in api.requests[0]['tools']]);self.assertNotIn('mock reasoning',self.core.chat_file.read_text())
    def test_seed_failure_can_reply(self):
        def fail(p,n):raise TimeoutError()
        api=FakeAPI('deepseek-flash',lambda p,n:response('仍然回复'));s=NextSession(self.core,self.dir,api,FakeAPI('deepseek-v4-pro',fail),notice=lambda x:None);self.assertEqual(s.reply('问题'),'仍然回复');self.assertNotIn('# 记忆魔法自动回忆',api.requests[0]['messages'][0]['content'])
    def test_seed_selected_raw_no_duplicate_and_scene_read(self):
        # Old source remains outside recent window, with the recent response selected too.
        for i in range(5):self.core.append_exchange(f'近文{i}',f'近答{i}')
        from winefox_next.settings import load,save
        settings=load(self.core.root);settings['recent_chat_messages']=2;save(self.core.root,settings)
        def aux(p,n):
            inp=json.loads(p['messages'][-1]['content'])
            if 'goal' in inp:return response('{"event":"旧原文","topic":"近答4","keyword":""}')
            if 'cards' in inp:return response(json.dumps({'open':[c['id'] for c in inp['cards'][:2]]}))
            cs=inp['candidates'];chosen=[]
            for c in cs:
                if any(m['text'] in ('旧原文','近答4') for m in c['messages']):chosen.append({'id':c['id'],'orders':[m['order'] for m in c['messages'] if m['text'] in ('旧原文','近答4')],'reason':'test'})
            return response(json.dumps({'select':chosen[:3]}))
        api=FakeAPI('deepseek-flash',lambda p,n:response('完成'));s=NextSession(self.core,self.dir,api,FakeAPI('deepseek-v4-pro',aux),notice=lambda x:None)
        self.assertEqual(s.reply('旧原文 近答4'),'完成');sys=api.requests[0]['messages'][0]['content']
        self.assertIn('# 记忆魔法自动回忆',sys);self.assertIn('旧原文',sys);self.assertIn('raw-only:',sys);self.assertNotIn('近答4',sys.split('当前回忆工作记录（运行时）：')[0])
    def test_snapshot_busy_degrades_without_waiting_archive(self):
        lock=sqlite3.connect(self.dir/'memory_archive.sqlite3');lock.execute('BEGIN EXCLUSIVE')
        try:
            start=time.monotonic();api=FakeAPI('deepseek-flash',lambda p,n:response('正常回复'));s=NextSession(self.core,self.dir,api,self.empty_recall(),notice=lambda x:None)
            self.assertEqual(s.reply('问题'),'正常回复');self.assertLess(time.monotonic()-start,4)
            self.assertNotIn('search_memory',[t['function']['name'] for t in api.requests[0]['tools']])
        finally:lock.rollback();lock.close()
    def test_cached_base_survives_external_lock(self):
        cache=ReadCache();snapshot(self.dir,self.core.chat_file,cache=cache)
        self.core.append_exchange('最新缓存测试','新回复')
        lock=sqlite3.connect(self.dir/'memory_archive.sqlite3');lock.execute('BEGIN EXCLUSIVE')
        try:
            arc=snapshot(self.dir,self.core.chat_file,timeout=.1,cache=cache)
            self.assertTrue(any(r['content']=='最新缓存测试' for r in arc.raw.values()))
        finally:lock.rollback();lock.close()
    def test_failed_publish_retains_cache_then_retries(self):
        self.core.append_exchange('新条目','新回复');source=self.dir/'memory_archive.sqlite3';before=source.read_bytes()
        with patch('winefox_next.storage.publish',side_effect=PermissionError('mock sharing violation')):
            with self.assertRaises(PermissionError):archive_once(self.dir,self.core.chat_file,'mock')
        self.assertEqual(before,source.read_bytes());self.assertTrue((self.dir/'archive_staging'/'memory_archive.sqlite3').exists())
        archive_once(self.dir,self.core.chat_file,'mock',caller=lambda *a:self.fail('must not call model'))
        self.assertFalse((self.dir/'archive_staging').exists())
        with sqlite3.connect(source) as c:self.assertEqual(c.execute('select count(*) from raw_messages').fetchone()[0],4)
    def test_prompt_profile_real_payload(self):
        api=FakeAPI('deepseek-flash',lambda p,n:response('正常回复'));s=NextSession(self.core,self.dir,api,self.empty_recall(),notice=lambda x:None)
        s.reply('测试');p=api.requests[0];self.assertEqual(p['max_tokens'],90000);self.assertEqual(p['reasoning_effort'],'high');self.assertEqual(p['model'],'deepseek-flash')
        self.assertIn(DIARY_RUNTIME,p['messages'][0]['content']);self.assertIn(ENVIRONMENT,p['messages'][0]['content']);self.assertNotIn('不要假定未读',p['messages'][0]['content'])
        self.assertNotIn('不要假定能够看到屏幕',p['messages'][0]['content'])
    def test_approval_gate(self):
        with self.assertRaises(ValueError):check_approval(self.core.root)
        (self.core.root/'memory_next_approval.json').write_text(json.dumps({'sha256':review_hash(),'allow_remote':True}));check_approval(self.core.root)
        self.assertEqual(len(tool_specs()),9)
    def test_no_remote_when_small_tail(self):
        self.core.append_exchange('新增','新增回复');r=archive_once(self.dir,self.core.chat_file,'mock',caller=lambda *a: self.fail('should not call model'));self.assertEqual(r['added'],2);self.assertFalse(r['ran']);r=archive_once(self.dir,self.core.chat_file,'mock',caller=lambda *a:self.fail('should not call model'));self.assertEqual(r['added'],0)

if __name__=='__main__':unittest.main()

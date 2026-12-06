import tempfile,unittest,json,sqlite3,os
from pathlib import Path
from unittest.mock import patch
from maidcore import MaidCore
from maidcore.diary import DiaryService
from winefox_next.session import NextSession,review_manifest
from winefox_next.storage import snapshot,archive_once
from winefox_next.settings import load,save
from winefox_next.workbench import Workbench
from winefox_next.diary_seed import HEADER
from winefox_experience_lab.archive import Archive,j
from test_next import response,call,FakeAPI

class CleanTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name);self.core=MaidCore(self.root/'data');self.core.write_persona('测试人格');self.core.write_memory_document('手工核心')
        for i in range(5):self.core.append_exchange('银杏叶'+str(i),'答'+str(i))
        self.arc=self.root/'archive';a=Archive(self.arc);a.raw_import('chat_history.jsonl',self.core.chat_file.read_bytes())
        cfg=load(self.core.root);cfg.update(auto_diary=False);save(self.core.root,cfg)
    def aux(self):
        def f(p,n):
            obj=json.loads(p['messages'][-1]['content']);return response('{"event":"银杏叶","topic":"","keyword":""}' if 'goal' in obj else '{"open":[]}')
        return FakeAPI('deepseek-v4-pro',f)
    def test_all_eight_tools_success_and_diary_revision(self):
        def fake(msg,cfg,key,stage,retries,on_attempt):
            obj=json.loads(msg[-1]['content']);rows=obj['messages'];starts=[x['start_id'] for x in obj.get('scenes_fixed',[])];on_attempt({'stage':stage,'status':'ok'})
            out={'scenes':[{'start_id':rows[i]['id'],'title':'测试场景'+str(i),'boundary_reason':'test'} for i in ([0,4] if len(rows)>4 else [0])]} if stage=='scene' else {'anchors':[{'label':'银杏叶','kind':'event','subject':'shared','evidence_ids':[x],'retrieval_cues':['银杏叶']} for x in starts]}
            return (j(out),{'prompt_tokens':50},1),[]
        archive_once(self.arc,self.core.chat_file,'mock',caller=fake,force=True,retain_recent=0)
        a=snapshot(self.arc,self.core.chat_file);sids=sorted(a.scenes,key=lambda k:a.scenes[k]['start_order']);self.assertGreaterEqual(len(sids),2);sid=sids[0]
        seen=set();pageid=None
        def f(p,n):
            nonlocal pageid
            for m in p['messages']:
                if m['role']!='tool':continue
                k=m['tool_call_id'];v=json.loads(m['content']);self.assertNotEqual(v.get('status'),'error',(k,v));self.assertFalse(v.get('truncated'),(k,v));seen.add(k)
                if k=='write':pageid=v['entry_id'];self.assertEqual(v['revision'],1)
                if k=='read':self.assertEqual(v['page']['body'],'合成日记正文')
                if k=='clock':self.assertEqual(v['time_zone'],'Asia/Shanghai')
                if k in ('scene','neighbor'):self.assertTrue(v['messages'])
            if n==1:return response(calls=[call('search_memory',{'query':'银杏叶'},'search')])
            if n==2:return response(calls=[call('classify_memory',{'important':[sid],'unimportant':[]},'classify'),call('read_scene',{'scene_id':sid},'scene'),call('read_neighbors',{'scene_id':sid,'direction':'next','cross_session':True},'neighbor')])
            if n==3:return response(calls=[call('recall_memory',{'query':'另一段银杏叶','scope':'focused'},'recall'),call('winefox_diary_manage',{'action':'create','title':'测试页','body':'合成日记正文'},'write'),call('winefox_get_current_time',{},'clock')])
            if n==4:return response(calls=[call('winefox_diary_read',{'action':'page','entry_id':pageid},'read')])
            return response('全部成功')
        s=NextSession(self.core,self.arc,FakeAPI('deepseek-flash',f),self.aux(),notice=lambda x:None);self.assertEqual(s.reply('银杏叶'), '全部成功');self.assertEqual(seen,{'search','classify','scene','neighbor','recall','write','clock','read'})
    def test_diary_seed_local_semantic_and_no_owner_open(self):
        cfg=load(self.core.root);cfg['auto_diary']=True;save(self.core.root,cfg)
        d=DiaryService(self.core.root);eid=d.create(title='花朵',body='春天的银杏叶。')['entry_id'];other=d.create(title='数学',body='积分和矩阵。')['entry_id']
        class Encoder:
            def encode(self,texts,**kw):return [[1.,0.] if any(k in x for k in ('花朵','银杏叶','春天','植物')) else [0.,1.] for x in texts]
        before=self.core.chat_file.read_bytes()
        with d._db() as c:logs=c.execute('select count(*) from diary_access_log').fetchone()[0]
        s=NextSession(self.core,self.arc,None,None,notice=lambda x:None)
        with patch('maidcore.diary.search.get_encoder',return_value=Encoder()),patch('active_memory.MemoryTools.invoke',side_effect=AssertionError('preview remote recall')):
            p=s.preview('植物')
        self.assertEqual(p['api_calls'],0);self.assertEqual(p['parts']['diary_seed']['pages'][0]['id'],eid);self.assertIn('春天的银杏叶。',p['payload']['messages'][0]['content']);self.assertIn(HEADER,p['payload']['messages'][0]['content']);self.assertEqual(before,self.core.chat_file.read_bytes())
        with d._db() as c:self.assertEqual(c.execute('select count(*) from diary_access_log').fetchone()[0],logs)
        wb=Workbench(self.core.root,self.arc,self.root/'.env',self.root/'entry.py');self.assertEqual(wb.diary_page(eid)['page']['body'],'春天的银杏叶。');self.assertEqual(d.read(eid)['last_page_open']['actor'],'owner')
    def test_diary_keyword_fallback_and_switch(self):
        cfg=load(self.core.root);cfg['auto_diary']=True;save(self.core.root,cfg)
        d=DiaryService(self.core.root);d.create(title='银杏叶',body='银杏叶正文')
        s=NextSession(self.core,self.arc,None,None,notice=lambda x:None)
        with patch('maidcore.diary.search.get_encoder',side_effect=RuntimeError('no cached model')):
            p=s.preview('银杏叶')
        self.assertEqual(p['parts']['diary_seed']['mode'],'keyword');self.assertIn('银杏叶正文',p['payload']['messages'][0]['content']);self.assertIsNotNone(p['parts']['diary_seed']['warning'])
        cfg['auto_diary']=False;save(self.core.root,cfg);self.assertNotIn(HEADER,s.preview('银杏叶')['payload']['messages'][0]['content'])

if __name__=='__main__':unittest.main()

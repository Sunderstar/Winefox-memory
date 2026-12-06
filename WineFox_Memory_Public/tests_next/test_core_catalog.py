import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from maidcore import MaidCore
from winefox_next.session import NextSession, tool_specs, RECENT_HEADER, DIARY_RUNTIME, WORK_HEADER
from winefox_next.core_catalog import CoreCatalog
from winefox_next.settings import load,save
from winefox_experience_lab.archive import Archive
from test_next import response,call,FakeAPI

class CoreCatalogTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.core=MaidCore(self.root/'data');self.core.write_persona('PERSONA');self.core.write_memory_document('手工记忆'+'手工正文'*70)
        self.core.append_exchange('以前说的话','以前的回复');self.arc=self.root/'archive';Archive(self.arc).raw_import('chat_history.jsonl',self.core.chat_file.read_bytes())
        self.originals=['固定记忆'+('甲乙丙丁'*50),'长期认识'+('戊己庚辛'*50)]
        (self.core.root/'core_entries.json').write_text(json.dumps({'version':1,'pinned':[{'kind':'fixed','id':'p','line':'截断内容','original':self.originals[0]}],'ai_core':[{'text':self.originals[1]}]},ensure_ascii=False),encoding='utf-8')
        cfg=load(self.core.root);cfg['auto_diary']=False;save(self.core.root,cfg)
    def aux(self):return FakeAPI('deepseek-v4-pro',lambda p,n:response('{"event":"","topic":"","keyword":""}' if 'goal' in json.loads(p['messages'][-1]['content']) else '{"open":[]}'))
    def test_batch_tool_full_and_order(self):
        s=NextSession(self.core,self.arc,None,None,notice=lambda _:None)
        with patch('active_memory.MemoryTools.invoke',side_effect=AssertionError('offline recall')):preview=s.preview('现在说的话')
        p=preview['payload'];sys=p['messages'][0]['content'];self.assertTrue(sys.endswith(RECENT_HEADER));self.assertLess(sys.index(WORK_HEADER),sys.index(DIARY_RUNTIME));self.assertEqual([m['role'] for m in p['messages']],['system','user','assistant','user']);self.assertEqual(preview['api_calls'],0)
        cat=s.core_catalog;ids=[cat.groups['pinned'][0]['id'],cat.groups['ai'][0]['id'],cat.groups['manual'][0]['id']]
        self.assertTrue(all(x not in sys for x in self.originals));self.assertNotIn('截断内容',sys)
        def main(p,n):
            if n==1:return response(calls=[call('read_core_memory',{'ids':ids},'core'),call('winefox_get_current_time',{},'clock')])
            out=[json.loads(m['content']) for m in p['messages'] if m['role']=='tool'];self.assertEqual([e['content'] for e in out[0]['entries']],self.originals+[self.core.read_memory_document()]);self.assertEqual(out[0]['unknown_ids'],[]);self.assertTrue(p['messages'][0]['content'].endswith(RECENT_HEADER));return response('完成')
        s.main_api=FakeAPI('deepseek-flash',main);s.recall_api=self.aux();self.assertEqual(s.reply('现在说的话'),'完成')
    def test_unknown_and_invalid_and_budget(self):
        s=NextSession(self.core,self.arc,None,None,notice=lambda _:None);s.preview('q');cat=s.core_catalog;key=cat.groups['pinned'][0]['id'];self.assertEqual(cat.read({'ids':[key,'unknown']})['unknown_ids'],['unknown']);self.assertEqual(cat.read({'ids':['unknown']})['status'],'error')
        for args in ({'ids':[]},{'ids':[key,key]},{'ids':key},{'ids':[key],'extra':1}):
            with self.assertRaises(ValueError):cat.read(args)
        cfg=load(self.core.root);cfg['core_pin_max_items']=0;save(self.core.root,cfg);s.preview('q');self.assertNotIn(key,s.core_catalog.visible);self.assertEqual(s.core_catalog.read({'ids':[key]})['status'],'error')
    def test_core_tool_even_archive_unavailable(self):
        s=NextSession(self.core,self.arc,None,None,notice=lambda _:None)
        from winefox_next.storage import SnapshotUnavailable
        with patch('winefox_next.session.snapshot',side_effect=SnapshotUnavailable('test')):p=s.preview('q')['payload']
        self.assertIn('read_core_memory',[x['function']['name'] for x in p['tools']]);self.assertNotIn('search_memory',[x['function']['name'] for x in p['tools']]);self.assertTrue(p['messages'][0]['content'].endswith(RECENT_HEADER))

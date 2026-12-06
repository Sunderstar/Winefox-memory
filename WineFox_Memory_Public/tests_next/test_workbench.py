import unittest,tempfile,json,threading,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import patch
from maidcore import MaidCore
from winefox_next.settings import load,save
from winefox_next.session import NextSession,review_hash
from winefox_next.storage import archive_once,ArchiveBusy
from winefox_next.workbench import Workbench,create_server
from winefox_experience_lab.archive import Archive,j
from winefox_experience_lab.archive_server import acquire_lock
from test_next import FakeAPI,response

class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.core=MaidCore(self.root/'data');self.core.write_persona('测试人格');self.core.write_memory_document('完整手工核心')
        for n in range(5):self.core.append_exchange('历史问题'+str(n),'历史回答'+str(n))
        self.arc=self.root/'archive';a=Archive(self.arc);a.raw_import('chat_history.jsonl',self.core.chat_file.read_bytes())
        self.wb=Workbench(self.core.root,self.arc,self.root/'.env',Path(__file__).resolve().parents[1]/'winefox_local_next.py')
    def test_settings_control_real_payload_and_preview(self):
        cfg=load(self.core.root);cfg.update(recent_chat_messages=2,recent_chat_budget_tokens=12000,ai_core_max_items=1,core_pin_max_items=0);save(self.core.root,cfg)
        self.assertFalse((self.core.root/'memory_retrieval.json').exists())
        main=FakeAPI('deepseek-flash',lambda p,n:response('回复'));aux=FakeAPI('deepseek-v4-pro',lambda p,n:response('{"open":[]}'))
        s=NextSession(self.core,self.arc,main,aux,notice=lambda x:None)
        rows=[{'text':'AI核心一'},{'text':'AI核心二'}]
        before=self.core.chat_file.read_bytes()
        with patch('maidcore.core_memory.CoreReader.auto_core_entries',return_value=rows),patch('active_memory.MemoryTools.invoke',side_effect=AssertionError('preview must not search or invoke')):
            r=s.preview('测试')
        self.assertEqual(r['api_calls'],0);self.assertEqual(main.requests,[]);self.assertEqual(aux.requests,[]);self.assertEqual(before,self.core.chat_file.read_bytes());self.assertEqual(len(r['payload']['messages']),4);self.assertEqual(len(r['payload']['tools']),9)
        self.assertIn('AI核心一',r['payload']['messages'][0]['content']);self.assertNotIn('AI核心二',r['payload']['messages'][0]['content']);self.assertIn('完整手工核心',r['payload']['messages'][0]['content'])
        with patch('maidcore.core_memory.CoreReader.auto_core_entries',return_value=rows):s.reply('测试')
        actual=main.requests[0];self.assertEqual(r['payload']['tools'],actual['tools']);self.assertEqual(r['payload']['messages'][1:],actual['messages'][1:]);self.assertIn('AI核心一',actual['messages'][0]['content']);self.assertNotIn('AI核心二',actual['messages'][0]['content'])
    def test_save_validation_and_zero_recent(self):
        cfg=load(self.core.root);cfg['recent_chat_messages']=-1
        with self.assertRaises(ValueError):save(self.core.root,cfg)
        cfg.update(recent_chat_messages=0,ai_core_max_items=0);save(self.core.root,cfg)
        self.assertEqual(len(self.wb.preview('q')['payload']['messages']),2)
    def test_pending_and_force_archive(self):
        cfg=load(self.core.root);cfg.update(archive_threshold=999,retain_recent=0);save(self.core.root,cfg)
        self.assertEqual(self.wb.status()['pending']['eligible'],10)
        calls=[]
        def fake(msg,cfg,key,stage,retries,on_attempt):
            calls.append(stage);inp=json.loads(msg[-1]['content']);rows=inp['messages'];starts=[x['start_id'] for x in inp.get('scenes_fixed',[])];on_attempt({'stage':stage,'status':'ok'})
            out={'scenes':[{'start_id':rows[i]['id'],'title':'测试场景','boundary_reason':'test'} for i in ([0,4] if len(rows)>4 else [0])]} if stage=='scene' else {'anchors':[{'label':'测试锚点','kind':'event','subject':'shared','evidence_ids':[x],'retrieval_cues':['独特线索']} for x in starts]}
            return (j(out),{'prompt_tokens':50},1),[]
        r=archive_once(self.arc,self.core.chat_file,'mock',caller=fake,threshold=999,retain_recent=0);self.assertFalse(r['ran']);self.assertEqual(calls,[])
        r=archive_once(self.arc,self.core.chat_file,'mock',caller=fake,threshold=999,retain_recent=0,force=True);self.assertTrue(r['ran']);self.assertTrue(calls)
        found=self.wb.scenes('独特线索');self.assertGreater(found['total'],0);d=self.wb.scene(found['items'][0]['id']);self.assertTrue(d['anchors']);self.assertTrue(d['raw_messages']);self.assertTrue(d['anchors'][0]['source_spans'])
    def test_approval_and_busy(self):
        with self.assertRaises(ValueError):self.wb.run(True)
        lock=acquire_lock(self.arc)
        try:
            with self.assertRaises(ArchiveBusy):archive_once(self.arc,self.core.chat_file,'mock',force=True)
        finally:lock.close()
    def test_http_security_and_preview(self):
        import re
        server=create_server(self.wb,0);t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            url='http://127.0.0.1:'+str(server.server_port);html=urllib.request.urlopen(url).read().decode();token=re.search("const token='([^']+)'",html)[1]
            def req(path,data=None,headers={}):return urllib.request.urlopen(urllib.request.Request(url+path,data=None if data is None else json.dumps(data).encode(),headers=headers))
            with self.assertRaises(urllib.error.HTTPError) as e:req('/api/settings')
            self.assertEqual(e.exception.code,403)
            headers={'X-WineFox-Token':token,'Content-Type':'application/json','Origin':url};r=json.load(req('/api/preview',{'question':'预览'},headers));self.assertEqual(r['api_calls'],0)
            with self.assertRaises(urllib.error.HTTPError) as e:req('/api/preview',{'question':'预览'},{**headers,'Origin':'http://invalid.local'})
            self.assertEqual(e.exception.code,403)
        finally:server.shutdown();server.server_close();t.join()

if __name__=='__main__':unittest.main()

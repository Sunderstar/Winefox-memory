import json,tempfile,unittest
from pathlib import Path
from maidcore import MaidCore
from winefox_next.initialize import initialize
from winefox_next.session import NextSession,check_approval
from winefox_next.storage import snapshot,archive_once
from winefox_next.workbench import Workbench,diagnose
from winefox_next.settings import load
from winefox_experience_lab.prompt_experiment import demo,example,system_prompt
from test_next import FakeAPI,response

class PublicInitTests(unittest.TestCase):
    def test_fresh_first_turn_and_next_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            data=Path(tmp)/'data';archive=data/'memory_next_archive'
            initialize(data,archive);initialize(data,archive)
            core=MaidCore(data);self.assertEqual(core.chat_history(),[])
            self.assertEqual(load(data)['recent_chat_messages'],30)
            self.assertEqual(load(data)['max_input_tokens'],50000)
            self.assertEqual(len(snapshot(archive,core.chat_file).raw),0)
            with self.assertRaises(ValueError):check_approval(data)
            wb=Workbench(data,archive,Path(tmp)/'.env',Path(tmp)/'entry.py')
            self.assertEqual(wb.status()['counts']['raw'],0)
            p=wb.preview('首轮测试');self.assertEqual(p['api_calls'],0);self.assertEqual(len(p['payload']['tools']),4)
            def empty(p,n):
                inp=json.loads(p['messages'][-1]['content'])
                return response('{"event":"","topic":"","keyword":""}' if 'goal' in inp else '{"open":[]}')
            s=NextSession(core,archive,FakeAPI('deepseek-flash',lambda p,n:response('合成回复')),FakeAPI('deepseek-v4-pro',empty),notice=lambda _:None)
            self.assertEqual(s.reply('首轮测试'),'合成回复');self.assertEqual(len(core.chat_history()),2)
            self.assertEqual(len(s.preview('下一轮')['payload']['tools']),9)
            before=core.chat_file.read_bytes();initialize(data,archive);self.assertEqual(before,core.chat_file.read_bytes())
            self.assertFalse(archive_once(archive,core.chat_file,'mock',caller=lambda *a:self.fail('unexpected model call'))['ran'])
    def test_empty_archive_worker_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            data=Path(tmp)/'data';archive=data/'memory_next_archive'
            initialize(data,archive);core=MaidCore(data)
            wb=Workbench(data,archive,Path(tmp)/'.env',Path(tmp)/'entry.py')
            report=diagnose(wb);self.assertTrue(report['ok'],report)
            self.assertEqual(len(report['checks']['offline_preview']['result']['tools']),4)
            result=archive_once(archive,core.chat_file,'mock',force=True,caller=lambda *a:self.fail('empty history must not call model'))
            self.assertFalse(result['ran']);self.assertFalse(result['publish_pending'])
            core.append_exchange('合成消息','合成回复')
            report=diagnose(wb);self.assertTrue(report['ok'],report)
            self.assertEqual(len(report['checks']['offline_preview']['result']['tools']),9)
    def test_refuse_missing_archive_for_nonempty_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            data=Path(tmp)/'data';c=MaidCore(data);c.append_exchange('合成问题','合成回答');before=c.chat_file.read_bytes()
            with self.assertRaises(ValueError):initialize(data,data/'missing')
            self.assertEqual(before,c.chat_file.read_bytes())
    def test_synthetic_fewshot_quotes_and_namespace(self):
        d=demo();self.assertEqual(d['status'],'synthetic_public_example');self.assertEqual(d['source_map'],[])
        for variant in ('P2','P3'):
            ex=example(variant,'anchors');by={m['id']:m['content'] for m in ex['input']['messages']}
            for a in ex['output']['anchors']:
                for q in a['quotes']:self.assertIn(q['text'],by[q['message_id']])
            self.assertTrue(all(x.startswith('E') for x in by));self.assertIn('虚构',system_prompt(variant,'anchors'))

if __name__=='__main__':unittest.main()

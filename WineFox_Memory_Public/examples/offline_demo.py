"""Synthetic end-to-end demo. All model outputs are deterministic fixtures, not real inference."""
from pathlib import Path
import json,sys,tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from maidcore import MaidCore
from winefox_next.initialize import initialize
from winefox_next.storage import archive_once,snapshot
from winefox_next.session import NextSession
from winefox_experience_lab.archive import j
from active_memory import MemoryTools
from active_memory_v01 import compact


def run():
    with tempfile.TemporaryDirectory(prefix='winefox-demo-') as tmp:
        data=Path(tmp)/'data';archive=data/'memory_next_archive'
        initialize(data,archive)
        core=MaidCore(data)
        for q,a in [('望远镜的支架有点松。','先检查固定螺丝。'),('我们把六角扳手放进橙色工具盒了。','好的，六角扳手在橙色工具盒。'),('下次观察前再检查支架。','可以先列个检查清单。'),('我也想整理旧唱片。','可以按曲风分类。'),('先整理爵士唱片。','好，从爵士开始。')]:core.append_exchange(q,a)
        def mock_archive(messages,cfg,key,stage,retries,on_attempt):
            payload=json.loads(messages[-1]['content']);rows=payload['messages'];on_attempt({'stage':stage,'status':'ok'})
            if stage=='scene':
                out={'scenes':[{'start_id':rows[0]['id'],'title':'望远镜支架与工具','boundary_reason':'开始'}]+([{'start_id':rows[6]['id'],'title':'唱片整理','boundary_reason':'新活动'}] if len(rows)>6 else [])}
            else:
                out={'anchors':[]}
                for row in rows:
                    if '六角扳手' in row['content'] and row['role']=='user':
                        out['anchors'].append({'label':'六角扳手放入橙色工具盒','kind':'detail','subject':'shared','evidence_ids':[row['id']],'quotes':[{'message_id':row['id'],'text':'橙色工具盒'}],'retrieval_cues':['六角扳手','望远镜','橙色工具盒']})
            return (j(out),{'prompt_tokens':0,'completion_tokens':0},0),[]
        archive_once(archive,core.chat_file,'mock-not-a-key',caller=mock_archive,force=True,retain_recent=0)
        ar=snapshot(archive,core.chat_file);mt=MemoryTools(ar)
        hits=mt.invoke('search_memory',compact({'query':'六角扳手'}))
        sid=hits['hits'][0]['scene_id'];scene=mt.invoke('read_scene',compact({'scene_id':sid}))
        assert scene['status']=='ok' and any('橙色工具盒' in m['text'] for m in scene['messages'])
        preview=NextSession(core,archive,None,None,notice=lambda _:None).preview('扳手在哪里？')
        assert preview['api_calls']==0 and len(preview['payload']['tools'])==9
        print(json.dumps({'mode':'synthetic fixture; no remote calls','search':hits,'raw_read':scene,'preview_tools':[t['function']['name'] for t in preview['payload']['tools']]},ensure_ascii=False,indent=2))

if __name__=='__main__':run()

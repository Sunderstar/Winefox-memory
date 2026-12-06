"""New terminal adapter, reusing existing production store, diary and clock.
No legacy retrieval.prepare/commit or Cand/Episode scheduler on this path.
"""
from datetime import datetime,timezone
from pathlib import Path
import json,copy,hashlib
import active_memory as am
from active_memory_v01 import API,compact
from advanced_recall import PLAN,PROMPTS
from maidcore.diary import DiaryService
from maidcore.diary.agent import diary_tools,dispatch_tool,timezone_for,DiaryError
from maidcore.clock_tool import current_time_tool_schema,current_time_payload
from maidcore.core_memory import CoreReader,estimated_tokens
from .core_catalog import CoreCatalog,CORE_HEADER,CORE_TOOL,metadata_hash,GROUPS
from .diary_seed import HEADER as DIARY_SEED_HEADER,suggest as suggest_diary
from maidcore.store import _text_for_display
from maidcore.llm import LLMError
from .storage import snapshot,SnapshotUnavailable,ReadCache
from . import ROOT
from .settings import load as load_settings
from winefox_experience_lab.prompt_experiment import prompt_hash

ENVIRONMENT='# 当前交流\n\n现在通过本地终端与主人交流。'
DIARY_RUNTIME='# 私人日记本\n\n这是你的日记本，里面记录着你自己写下的经历、感想和想留存的内容。你可以随心写作、翻阅、搜索、修改和整理，也可以保存未写完的页，以后继续写。\n\n可以先看目录，再打开感兴趣的页。翻页时会显示上次阅读者与阅读时间；主人翻阅过的记录也会显示在这里。\n\n事发日期与写作日期可以分别记录。你可以暂存或将旧页移入回收站，也可以恢复它们。`winefox_diary_read` 用于查阅日记，`winefox_diary_manage` 用于写作和管理。`writing_context` 可以查看上一篇写作日期和未完成的页。'
MAIN_PROFILE={'model':'deepseek-flash','effort':'high','max_tokens':90000}
RECALL_HEADER='\n\n## 记忆魔法自动回忆\n\n下面是记忆魔法为这次交流代为找出的、可能有用的历史原文。\n\n'
GUIDE='# 回忆与工具\n\n如果你想进一步回忆，可以用 `search_memory` 按想到的线索搜索，再用 `read_scene` 阅读完整经历，或用 `read_neighbors` 沿相邻经历继续了解。\n\n也可以用 `classify_memory` 暂时整理自己关注的记忆，这不会改变长期档案。\n\n`recall_memory` 可以委托记忆魔法作更广的回忆。高级回忆会进行多次模型请求，开销比较大；本轮高级回忆总额度为2次（自动回忆占1次），可以参考剩余额度。'
WORK_HEADER='\n\n## 当前回忆工作记录（运行时）：\n\n'
CLOCK_GUIDE='# 时间\n\n需要了解现实时间时，可以调用 `winefox_get_current_time` 读钟。'
RECENT_HEADER='\n\n# 近期对话\n\n接下来是你和主人最近的真实对话，按时间从早到晚排列，最后一条 user 消息是主人这次的发言。'
EMPTY_RECENT_HEADER='\n\n# 当前发言\n\n接下来是主人这次的发言。'
FINAL_GUIDE=am.FINAL_GUIDE
DIARY_LAST='\n\n上一篇可见日记实际写于 {written}{draft}。需要续写旧页可以用 `winefox_diary_read` 的 `drafts` 操作。'
DIARY_EMPTY='\n\n目前还没有已写入的可见日记。'
MEM_NAMES={'search_memory','read_scene','read_neighbors','classify_memory','recall_memory'}
DATA_LIMIT=8;MANAGE_LIMIT=4;TOTAL_LIMIT=20

def tool_specs():
    old=json.loads((ROOT/'tools_draft.json').read_text(encoding='utf-8'))
    memory=[x for x in old if x['function']['name'] in MEM_NAMES]
    # Preserve exactly the existing diary and clock declarations, no private daily evidence.
    return [copy.deepcopy(CORE_TOOL)]+memory+diary_tools()+[current_time_tool_schema()]

def review_manifest():
    return {'version':'public-0.1-based-on-local-next-0.5','main_profile':MAIN_PROFILE.copy(),'recall_model':am.RECALL_MODEL,'archive_model':'deepseek-flash / high / P2','archive_prompt_hash':prompt_hash('P2'),'templates':{'environment':ENVIRONMENT,'core_header':CORE_HEADER,'core_catalog_metadata_sha256':metadata_hash(),'core_groups':GROUPS,'core_directory_format':'## group; - [id] **title** followed by preview','core_read_result':'entries contain id,title,kind,content (complete current Core body); unknown_ids','clock_guide':CLOCK_GUIDE,'recent_header':RECENT_HEADER,'empty_recent_header':EMPTY_RECENT_HEADER,'recall_header':RECALL_HEADER,'guide':GUIDE,'working_header':WORK_HEADER,'final':FINAL_GUIDE,'diary_runtime':DIARY_RUNTIME,'diary_last':DIARY_LAST,'diary_empty':DIARY_EMPTY,'diary_seed':DIARY_SEED_HEADER,'diary_excerpt_label':'（检索片段，可继续翻阅完整页）','diary_page_format':'### [id] title | 写于 created_at | 事发日期 diary_date | writing_state','search_receipt_note':'导航卡只在当前working_memory中呈现。','seed_group_format':'### [scene_id] title','seed_message_format':'[order · role · 来源记录时间 stamp] exact_text'},'tools':tool_specs(),'selector':{'PLAN':PLAN,'S2':PROMPTS['S2'],'F2':PROMPTS['F2']},'notes':'Core directory derives titles and previews from local bodies; bundled metadata is empty; manual Core directory entry always included; pinned and AI limits apply to directory entries; batch read_core_memory returns complete current Core, not chat raw; source raw in recall; no legacy candidate injection; tool responses from ActiveMemory and diary; legacy Episode reference removed; local diary suggestions use the existing hybrid search and are not recorded as page-open events; no bundled personal data or key in manifest.'}

def review_hash():return hashlib.sha256(compact(review_manifest()).encode()).hexdigest()

def check_approval(data_dir):
    p=Path(data_dir)/'memory_next_approval.json'
    try:d=json.loads(p.read_text(encoding='utf-8'))
    except (ValueError,OSError):raise ValueError('新版提示词尚未审核；请先导出审核清单并明确批准。') from None
    if d.get('sha256')!=review_hash() or d.get('allow_remote') is not True:raise ValueError('审核清单已变化或未授权远程；必须重新确认。')

def render_seed(seed,arc,recent_orders):
    # Keep full delivered raw, filter duplicates with recent native dialogue.
    lines=[];seen=set(recent_orders)
    by_order={r['ord']:r for r in arc.raw.values()}
    for group in seed.get('groups',[]):
        block=[];sid=group['scene_id']
        for m in seed.get('messages',[]):
            if m.get('scene_id')!=sid:continue
            n=m['order']
            if n in seen:continue
            r=by_order.get(n)
            if r is None or m['text']!=r['content'] or m['role']!=r['role'] or arc.cover[r['id']]!=sid:continue
            seen.add(n)
            meta=arc.source_meta.get(r['id'],{})
            stamp=meta.get('event_time') or '未知'
            block.append(f'[{n} · {m["role"]} · 来源记录时间 {stamp}] {m["text"]}')
        if block:lines.append(f'### [{sid}] {group["title"]}\n'+'\n\n'.join(block))
    return '\n\n'.join(lines)

def render_trail(messages,mt,used,managed,forced=False):
    out=copy.deepcopy(messages)
    if mt is not None:
        last=None
        for i,m in enumerate(out):
            if m['role']!='tool':continue
            v=json.loads(m['content'])
            if not isinstance(v,dict):continue
            last=i
            if v.get('kind')=='navigation_only':
                # Same receipt semantics as lab; the current live cards are attached once.
                m['content']=compact({'status':'ok','kind':'search_receipt','query_id':v['query_id'],'returned':len(v['hits']),'total_matches':v['total_matches'],'next_offset':v['next_offset'],'skipped':v['skipped'],'duplicates':v['duplicates'],'evicted_count':len(v['evicted_ids']),'note':'导航卡只在当前working_memory中呈现。'})
        state=mt.snapshot(DATA_LIMIT-used,MANAGE_LIMIT-managed)
        if last is None:
            # Keep the runtime state in the recall section, before the diary and recent dialogue.
            sys=out[0]['content']; marker='\n\n'+DIARY_RUNTIME
            pos=sys.rfind(marker)
            addition=WORK_HEADER+'```json\n'+json.dumps(state,ensure_ascii=False,indent=2)+'\n```'
            out[0]['content']=sys[:pos]+addition+sys[pos:] if pos>=0 else sys+addition
        else:
            v=json.loads(out[last]['content']);v['working_memory']=state;out[last]['content']=compact(v)
    if forced:
        sys=out[0]['content'];pos=sys.rfind(RECENT_HEADER if RECENT_HEADER in sys else EMPTY_RECENT_HEADER)
        out[0]['content']=sys[:pos]+FINAL_GUIDE+sys[pos:] if pos>=0 else sys+FINAL_GUIDE
    return out

class NextSession:
    def __init__(self,core,archive_dir,main_api,recall_api,*,scheduler=None,notice=print):
        self.core=core;self.archive_dir=Path(archive_dir);self.main_api=main_api;self.recall_api=recall_api;self.scheduler=scheduler;self.notice=notice
        self.core_reader=CoreReader(core)
        self.diary=DiaryService(core.root);self.last_payload=None;self.read_cache=ReadCache()
    def prepare(self,question,*,offline=False):
        runtime=load_settings(self.core.root)
        settings=runtime
        self.core_catalog=CoreCatalog(self.core_reader,settings)
        catalog=self.core_catalog
        self.input_parts={'persona':self.core.read_persona(),'manual_core':catalog.sections['manual'],'pinned_core':catalog.sections['pinned'],'ai_core':catalog.sections['ai'],'core_counts':catalog.counts,'settings':runtime}
        base='\n\n'.join(x for x in (self.core.read_persona().rstrip(),ENVIRONMENT,catalog.text) if x)
        diary_section=DIARY_RUNTIME
        last=self.diary.writing_context(actor='winefox',surface='terminal',audit=False)['last_written']
        if last:
            written=datetime.fromisoformat(last['created_at']).astimezone(timezone_for('Asia/Shanghai')).isoformat(timespec='minutes')
            diary_section+=DIARY_LAST.format(written=written,draft='（未写完）' if last['writing_state']=='draft' else '')
        else:diary_section+=DIARY_EMPTY
        # Estimate all fixed sections before selecting the recent native dialogue.
        system='\n\n'.join((base,GUIDE,diary_section,CLOCK_GUIDE,RECENT_HEADER.strip()))
        rows=[r for r in self.core.chat_history() if r.get('role') in ('user','assistant') and isinstance(r.get('content'),str) and r['content'].strip()]
        # Preserve actual native dialogue; existing v0.4 budget and display logic.
        room=min(settings['recent_chat_budget_tokens'],settings['max_input_tokens']-estimated_tokens(system)-estimated_tokens(question)-4500)
        if room<0:raise LLMError('人格/Core 目录及固定提示超过当前预算，请调整本地输入预算。')
        selected=[]
        for r in reversed(rows[-settings['recent_chat_messages']:] if settings['recent_chat_messages'] else []):
            text=_text_for_display(r['content'],is_assistant=r['role']=='assistant');cost=estimated_tokens(text)+12
            if cost<=room:selected.append((r,text));room-=cost
        selected.reverse();mt=None
        diary_info={'pages':[],'mode':'disabled','warning':None}
        if runtime['auto_diary']:
            remaining=max(0,settings['max_input_tokens']-estimated_tokens(system)-estimated_tokens(question)-4500-sum(estimated_tokens(t)+12 for _,t in selected))
            diary_text,diary_info=suggest_diary(self.diary,question,remaining)
            diary_section+=diary_text
        self.input_parts['diary_seed']=diary_info
        recall_section=GUIDE
        try:
            arc=snapshot(self.archive_dir,self.core.chat_file,cache=self.read_cache)
            if arc.raw:
                mt=am.MemoryTools(arc);mt.api=self.recall_api;mt.enable_recall=True;mt.question=question
                # Registry canonicalizes IDs but preserves every valid row in original order.
                ordered=sorted(arc.raw.values(),key=lambda r:r['ord']);recent_orders=set();context=[]
                if len(ordered)!=len(rows) or any(r['role']!=a['role'] or r['content']!=a['content'] for r,a in zip(rows,ordered)):
                    raise SnapshotUnavailable('history changed during snapshot; use next turn')
                mapped={id(r):a for r,a in zip(rows,ordered)}
                for r,text in selected:
                    a=mapped[id(r)];recent_orders.add(a['ord']);context.append({'order':a['ord'],'role':r['role'],'text':text})
                mt.recent_context=context;mt.recall_origin='automatic_seed'
                if offline:
                    # No search, no auxiliary request: represent an empty completed automatic recall.
                    mt.recall_attempts=1
                    mt.recall_records.append({'query':question,'scope':'focused','origin':'automatic_seed','status':'offline_preview_skipped','queries':[]})
                    seed={'status':'ok','groups':[],'messages':[]}
                else:
                    try:seed=mt.invoke('recall_memory',compact({'query':question,'scope':'focused'}))
                    finally:mt.recall_origin='model'
                mt.recall_origin='model' 
                if seed.get('status')=='ok':
                    body=render_seed(seed,arc,recent_orders)
                    if body:recall_section+=RECALL_HEADER+body
                else:self.notice('辅助回忆未返回原文；继续交流。')
        except (SnapshotUnavailable,ValueError,OSError) as e:
            self.notice('新版历史暂不可用（'+type(e).__name__+'），本轮继续使用原人格、Core、近期对话。');mt=None
        system='\n\n'.join(x for x in (base,recall_section if mt is not None else '',diary_section,CLOCK_GUIDE) if x)+(RECENT_HEADER if selected else EMPTY_RECENT_HEADER)
        self.input_parts.update(environment=ENVIRONMENT,core_directory=catalog.text,recall_section=recall_section if mt is not None else '',diary_section=diary_section,clock_guide=CLOCK_GUIDE,recent_header=(RECENT_HEADER if selected else EMPTY_RECENT_HEADER).strip(),recent_messages=[{'role':r['role'],'content':t} for r,t in selected],recent_tokens_estimated=sum(estimated_tokens(t)+12 for r,t in selected),memory_tools_available=mt is not None)
        messages=[{'role':'system','content':system},*[{'role':r['role'],'content':t} for r,t in selected],{'role':'user','content':question}]
        return messages,mt
    def build_payload(self,messages,mt,used=0,managed=0,forced=False):
        return {'model':MAIN_PROFILE['model'],'messages':render_trail(messages,mt,used,managed,forced),'tools':[t for t in tool_specs() if mt is not None or t['function']['name'] not in MEM_NAMES],'tool_choice':'none' if forced else 'auto','stream':False,**am.profile_payload(MAIN_PROFILE)}
    def preview(self,question):
        question=question.strip()
        if not question:raise ValueError('请输入内容')
        messages,mt=self.prepare(question,offline=True)
        payload=self.build_payload(messages,mt)
        if mt is not None:self.input_parts['recall_section']+=WORK_HEADER+'```json\n'+json.dumps(mt.snapshot(DATA_LIMIT,MANAGE_LIMIT),ensure_ascii=False,indent=2)+'\n```'
        return {'preview_only':True,'api_calls':0,'automatic_recall':'skipped; empty result placeholder only','payload':payload,'parts':self.input_parts,'estimated_payload_tokens':estimated_tokens(json.dumps(payload,ensure_ascii=False))}
    def reply(self,question,*,received_at=None):
        question=question.strip()
        if not question:raise ValueError('请输入内容')
        received_at=received_at or datetime.now().astimezone()
        if received_at.tzinfo is None or received_at.utcoffset() is None:raise ValueError('time must include timezone')
        messages,mt=self.prepare(question);tools=[t for t in tool_specs() if mt is not None or t['function']['name'] not in MEM_NAMES]
        names={t['function']['name'] for t in tools};used=managed=total=0;seen=set()
        for i in range(14):
            forced=i==13 or total>=TOTAL_LIMIT
            payload=self.build_payload(messages,mt,used,managed,forced)
            self.last_payload=payload # in RAM only; no reasoning on disk
            response=self.main_api(payload)
            try:ch=response['choices'][0];m=ch['message'];calls=m.get('tool_calls') or [];finish=ch['finish_reason']
            except (KeyError,IndexError,TypeError) as e:raise LLMError('无效模型响应') from e
            if m.get('role')!='assistant' or not isinstance(calls,list):raise LLMError('无效模型响应')
            if not calls:
                text=m.get('content')
                if finish!='stop' or not isinstance(text,str) or not text.strip():raise LLMError('未收到完整回复')
                self.core.append_exchange(question,text,platform='terminal',model=self.main_api.model,user_created_at=received_at.astimezone(timezone.utc).isoformat(timespec='seconds'))
                if self.scheduler:self.scheduler.kick()
                return text.strip()
            if forced or finish!='tool_calls' or len(calls)>4 or total+len(calls)>TOTAL_LIMIT:raise LLMError('工具请求超出上限或协议异常')
            reasoning=m.get('reasoning_content')
            if not isinstance(reasoning,str):raise LLMError('Flash-high 工具续轮缺少 reasoning_content')
            # Validate all IDs before any tool with side effects.
            ids=set()
            for c in calls:
                if not isinstance(c,dict) or c.get('type')!='function' or not isinstance(c.get('id'),str) or not c['id'] or c['id'] in ids|seen or not isinstance(c.get('function'),dict) or not isinstance(c['function'].get('name'),str) or not isinstance(c['function'].get('arguments'),str):raise LLMError('工具协议异常')
                ids.add(c['id'])
            seen|=ids;messages.append({'role':'assistant','content':m.get('content'),'tool_calls':calls,'reasoning_content':reasoning})
            for c in calls:
                total+=1;f=c['function'];name=f['name'];raw=f['arguments']
                try:
                    if name not in names:raise ValueError('未授权工具')
                    if name in MEM_NAMES:
                        if name=='classify_memory':
                            if managed>=MANAGE_LIMIT:raise ValueError('classification budget exhausted')
                            managed+=1
                        else:
                            if used>=DATA_LIMIT or (name=='search_memory' and used==DATA_LIMIT-1):raise ValueError('memory data budget exhausted')
                            used+=1
                        result=mt.invoke(name,raw)
                    else:
                        args=am.strict_load(raw)
                        if not isinstance(args,dict):raise ValueError('invalid arguments')
                        if name=='read_core_memory':
                            result=self.core_catalog.read(args)
                        elif name=='winefox_get_current_time':
                            if args:raise ValueError('clock takes no arguments')
                            result=current_time_payload()
                        else:result=dispatch_tool(name,args,diary=self.diary,surface='terminal',evidence=None,call_id=c['id'])
                        cap=min(24000,self.diary.config['reading']['max_response_tokens']*3,self.diary.config['search']['read_budget_tokens']*3)
                        if name!='read_core_memory' and len(compact(result))>cap:result={'notice':'工具结果超过预算，未返回完整内容。请缩小查询或分批打开。','truncated':True}
                except (DiaryError,ValueError,TypeError,KeyError) as e:result={'status':'error','error':str(e)}
                messages.append({'role':'tool','tool_call_id':c['id'],'content':compact(result)})
        raise LLMError('超过工具轮数')

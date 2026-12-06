"""Read-only directory of Core entries. Metadata is derived from the prior review draft.
The actual complete content always comes from the live Core files, not the draft.
"""
import hashlib,json
from pathlib import Path
from maidcore.core_memory import estimated_tokens

METADATA=Path(__file__).with_name('core_catalog_metadata.json')
CORE_HEADER='# 核心长期记忆\n\n这些是长期记忆的目录，每条先给出标题和简短导语（或正文片段）。如果想了解某些记忆，可以用 `read_core_memory` 一次展开一条或多条，阅读完整的既有 Core 正文。'
GROUPS={'pinned':'主人固定的记忆','manual':'早期手工记忆','ai':'共同经历与长期认识（AI 整理）'}
CORE_TOOL={'type':'function','function':{'name':'read_core_memory','description':'展开感兴趣的核心记忆，可一次阅读多个条目的完整 Core 正文。','parameters':{'type':'object','properties':{'ids':{'type':'array','items':{'type':'string'},'minItems':1,'maxItems':30,'uniqueItems':True,'description':'核心记忆目录中的 ID，例如 ["P01", "C02"]。'}},'required':['ids'],'additionalProperties':False}}}

def digest(text):return hashlib.sha256(text.strip().encode()).hexdigest()
def metadata_hash():return hashlib.sha256(METADATA.read_bytes()).hexdigest()
def item(kind,text,metadata):
    key=digest(text);m=metadata.get(key)
    if m:return {'id':m['id'],'title':m['title'],'preview':m['preview'],'body':text,'kind':kind}
    # For edited/new entries: never apply stale titles/introductions to a changed body.
    compact=' '.join(text.split());title=compact.lstrip('#-· ').split('。',1)[0][:24] or '核心记忆'
    preview=compact[:75]+('…' if len(compact)>75 else '')
    return {'id':kind[0].upper()+'-'+key[:20],'title':title,'preview':preview,'body':text,'kind':kind}

def line(entry):return f"- [{entry['id']}] **{entry['title']}**\n  {entry['preview']}"
def section(kind,entries):return ('## '+GROUPS[kind]+'\n\n'+'\n\n'.join(map(line,entries))) if entries else ''

class CoreCatalog:
    def __init__(self,reader,settings):
        meta=json.loads(METADATA.read_text(encoding='utf-8'))
        manual,_=reader.manual_core_text();self.groups={'pinned':[],'manual':[],'ai':[]}
        for kind,texts in [('pinned',[e.get('original') or e['line'] for e in reader.entries()['pinned']]),('manual',[manual] if manual.strip() else []),('ai',[e['text'] for e in reader.auto_core_entries()])]:
            for text in texts:
                if not isinstance(text,str) or not text.strip():continue
                e=item(kind,text,meta)
                # Deduplicate within the same source group; preserve separate categories if needed.
                if not any(x['id']==e['id'] for x in self.groups[kind]):self.groups[kind].append(e)
        self.visible={};self.sections={};self.counts={}
        for kind,entries in self.groups.items():
            limit,budget= {'pinned':(settings['core_pin_max_items'],settings['core_pin_budget_tokens']),'manual':(-1,-1),'ai':(settings['ai_core_max_items'],settings['ai_core_budget_tokens'])}[kind]
            selected=[]
            for e in entries:
                if limit>=0 and len(selected)>=limit:break
                if budget>=0 and estimated_tokens(section(kind,selected+[e]))>budget:continue
                selected.append(e);self.visible[e['id']]=e
            self.sections[kind]=section(kind,selected)
            self.counts[kind+'_included']=len(selected);self.counts[kind+'_total']=len(entries)
        self.text='\n\n'.join(x for x in [CORE_HEADER,*self.sections.values()] if x)
    def read(self,args):
        if not isinstance(args,dict) or set(args)!={'ids'}:raise ValueError('read_core_memory 需要 ids 数组')
        ids=args['ids']
        if not isinstance(ids,list) or not 1<=len(ids)<=30 or any(not isinstance(x,str) for x in ids) or len(set(ids))!=len(ids):raise ValueError('ids 应为 1 至 30 个不重复的目录 ID')
        found=[];missing=[]
        for key in ids:
            e=self.visible.get(key)
            if e is None:missing.append(key);continue
            found.append({'id':key,'title':e['title'],'kind':GROUPS[e['kind']],'content':e['body']})
        return {'status':'ok' if found else 'error','entries':found,'unknown_ids':missing}

"""v0.5: independent main model/effort with native thinking tool continuation. Read-only archive."""
import copy, unicodedata
from active_memory_v01 import *
from active_memory_v01 import MemoryTools as OldMemoryTools
VERSION='active-memory-v0.5'
MAIN_MODELS=('deepseek-v4-pro','deepseek-flash','deepseek-v4-flash')
MAIN_EFFORTS=('off','low','high','max')
RECALL_MODEL='deepseek-v4-pro'

def main_profile(model,effort='off',max_tokens=None):
    if model not in MAIN_MODELS:raise ValueError('unsupported main model')
    if effort not in MAIN_EFFORTS:raise ValueError('invalid thinking effort')
    n=(1536 if effort=='off' else 16384) if max_tokens is None else max_tokens
    if type(n)!=int or not 128<=n<=65536:raise ValueError('main max_tokens must be 128..65536')
    return dict(model=model,effort=effort,max_tokens=n)

def profile_payload(profile):
    if profile['effort']=='off':return dict(thinking={'type':'disabled'},temperature=0,max_tokens=profile['max_tokens'])
    return dict(thinking={'type':'enabled'},reasoning_effort=profile['effort'],max_tokens=profile['max_tokens'])

def reasoning_tokens(rows):
    vals=[(r.get('response',{}).get('usage',{}).get('completion_tokens_details') or {}).get('reasoning_tokens') for r in rows]
    return dict(reported_requests=sum(type(v)==int and v>=0 for v in vals),total=sum(v for v in vals if type(v)==int and v>=0),requests=len(rows))
FINAL_GUIDE='''\n现在是最终回答阶段，工具已禁用。不要继续搜索、输出工具调用标记或提出执行请求。自然回应，信息不足时可以保留不确定性。'''
TOOLS=copy.deepcopy(TOOLS)
TOOLS[0]['function']['description']='实时搜索，默认10张紧凑导航卡。返回排名、场景、一个事件标签和一个原文窗口；卡片不是证据。查看 working_memory 的已搜索记录和保留卡片；使用 next_offset 翻页，必要时 include_pruned=true 恢复曾清除的卡片。'
TOOLS[0]['function']['parameters']['properties']['limit']['description']='每页场景数，默认10，最多10'
TOOLS[0]['function']['parameters']['properties']['include_pruned']={'type':'boolean','description':'默认false，不再次呈现被清除的导航；确需重新探索时设true'}
ID_LIST={'type':'array','items':{'type':'string'},'maxItems':60,'uniqueItems':True}
for t in TOOLS:
    t['function']['parameters']['properties']['keep_candidates']={**ID_LIST,'description':'可选：在本操作前仅保留这些当前旧导航ID，其余清除；省略则不清理。读取目标ID即使未保留也仍可读。新搜索结果不受本次清理影响。'}
TOOLS.append(schema('classify_memory','暂时分类当前已知记忆：important 是值得继续关注的场景，unimportant 是当前不再有帮助的场景。未列出者不改变；导航中的不重要卡移除，已读原文只标记、不删除。可以与搜索/读取在同一响应中提交，先分类旧候选。',{'important':{**ID_LIST},'unimportant':{**ID_LIST}},['important','unimportant']))
RECALL_TOOL=schema('recall_memory','委托高级辅助回忆，适合模糊线索或需要综合多段经历。每次最多6次内部模型请求，计算成本明显高于直接搜索、阅读；本轮次数有限（见剩余次数）。已有具体线索或场景时可用基础工具；如果确实值得进一步广泛回忆，也可以委托。空选不代表历史不存在。',{'query':string('当前想回忆的具体目标，不必自己构造所有搜索词'), 'scope':{'type':'string','enum':['focused','wide'],'description':'focused K40，wide K80（默认）。'},'keep_candidates':{**ID_LIST,'description':'可选：执行前仅保留这些旧导航卡；不影响新的回忆结果。'}},['query'])
RECALL_GUIDE='\nrecall_memory 是成本较高的辅助回忆：每次最多6次内部模型请求。本轮高级回忆总额度为2次（若已自动预取则占1次），请参考剩余次数；在想广泛回忆而基础查阅不方便时可以使用，不必重复委托同一目标。'
NAV_BUDGET=8000
RAW_BUDGET=20000
MANAGE_LIMIT=4

from active_memory_v02 import validate_args as validate_v02
from advanced_recall import recall as run_recall, requests_usage
RECALL_LIMIT=2

def ids_check(ids):
    if type(ids)!=list or len(ids)>60 or any(type(x)!=str or not x or len(x)>500 for x in ids) or len(ids)!=len(set(ids)):raise ToolError('invalid_scene_ids')
    return ids

def validate_args(name,args,recall_query_limit=500):
    if type(args)!=dict:raise ToolError('invalid_arguments')
    a=dict(args)
    if name=='classify_memory':
        if set(a)!={'important','unimportant'}:raise ToolError('invalid_arguments')
        imp=ids_check(a['important']);un=ids_check(a['unimportant'])
        if set(imp)&set(un):raise ToolError('classification_overlap')
        return a
    if name=='keep_search_results':return validate_v02(name,a)
    keep=ids_check(a.pop('keep_candidates')) if 'keep_candidates' in a else None
    if name=='recall_memory':
        if set(a)-{'query','scope'} or type(a.get('query'))!=str or not a['query'].strip() or len(a['query'])>recall_query_limit or a.get('scope','wide') not in ('focused','wide'):raise ToolError('invalid_recall_arguments')
        out={'query':a['query'].strip(),'scope':a.get('scope','wide')}
    else:out=validate_v02(name,a)
    if keep is not None:out['keep_candidates']=keep
    return out

def normalized_query(q):return ' '.join(unicodedata.normalize('NFKC',q).casefold().split())
def clipped(s,n):return s if len(s)<=n else s[:n]+'…'
class MemoryTools(OldMemoryTools):
    def __init__(self,arc,cutoff=None,result_budget=RAW_BUDGET,page_chars=6500,nav_budget=NAV_BUDGET):
        super().__init__(arc,cutoff,result_budget,page_chars)
        self.nav_budget=nav_budget;self.live={};self.pruned=set();self.pinned=set();self.opened=set();self.queries=[];self.events=[];self.nav_generated_chars=0;self.classifications={};self.recall_records=[];self.api=None;self.question="";self.enable_recall=False;self.recall_attempts=0;self.recall_origin='model';self.recent_context=[]
    def live_chars(self):return len(compact(list(self.live.values())))
    def _search(self,query,limit,offset,field,include_pruned):
        # Preserve v0.1 ranker exactly; filter only presentation. No gold, no frozen ranks.
        fields=list(self.index) if field=='all' else [field];scores=collections.defaultdict(float);matches=collections.defaultdict(dict)
        for f in fields:
            for rank,(d,v) in enumerate(self.index[f].search(query),1):
                scores[d.scene]+=1/(60+rank);matches[d.scene][f]=(rank,d)
        ranked=sorted(scores,key=lambda s:(-scores[s],self.arc.scenes[s]['start_order'],s))
        page=[];skipped=collections.Counter();cursor=offset;qid='Q'+str(len(self.queries)+1)
        while cursor<len(ranked) and cursor<=89 and len(page)<limit:
            sid=ranked[cursor];cursor+=1
            if sid in self.opened:skipped['already_read']+=1;continue
            if sid in self.pruned and not include_pruned:skipped['pruned']+=1;continue
            s=self.arc.scenes[sid];m=matches[sid]
            card={'scene_id':sid,'rank':cursor,'query_id':qid,'title':clipped(s['title'],100),'orders':[s['start_order'],s['end_order']]}
            # Prefer label; use cue if no label match. One raw excerpt, with original order/role/offset.
            for f in ('label','cue'):
                if f in m:
                    d=m[f][1];card['event']=clipped(d.text,110);card['event_field']=f;break
            if 'raw' in m:
                d=m['raw'][1];v,a,b=excerpt(d.text,query,120);r=self.arc.raw[d.id];card['excerpt']={'order':r['ord'],'role':r['role'],'text':v,'start':a,'end':b}
            page.append(card)
        # Preserve all generated cards in audit, but one live card per ID.
        before=self.live_chars();evicted=[];duplicates=0
        for c in page:
            sid=c['scene_id'];duplicates+=int(sid in self.live)
            # Keep retained card on rediscovery (avoid overwriting a useful excerpt).
            if sid in self.pinned:continue
            self.live.pop(sid,None);self.live[sid]=c;self.pruned.discard(sid)
            if self.classifications.get(sid)=='unimportant':self.classifications.pop(sid,None)
        while self.live_chars()>self.nav_budget:
            victim=min((s for s in self.live if s not in self.pinned),key=lambda s:(int(self.live[s]['query_id'][1:]),-self.live[s]['rank']),default=None)
            if victim is None:raise RuntimeError('pinned_navigation_over_budget')
            del self.live[victim];self.pruned.add(victim);evicted.append(victim)
        self.nav_generated_chars+=len(compact(page));self.events.append({'type':'search_update','query_id':qid,'before_chars':before,'after_chars':self.live_chars(),'evicted':evicted,'duplicates':duplicates})
        out=dict(status='ok',kind='navigation_only',query_id=qid,hits=page,total_matches=len(ranked),offset=offset,next_offset=cursor if cursor<len(ranked) and cursor<=80 else None,search_offset_limit=80,skipped=dict(skipped),duplicates=duplicates,evicted_ids=evicted)
        return out,{c['scene_id'] for c in page if c['scene_id'] in self.live},set()
    def _keep(self,scene_ids):
        if not set(scene_ids)<=self.live.keys():raise ToolError('keep_ids_must_be_current_live_cards')
        before=self.live_chars();remove=[s for s in self.live if s not in scene_ids]
        for s in remove:del self.live[s]
        self.pruned.update(remove);self.pinned=set(scene_ids)
        e={'type':'explicit_keep','kept':scene_ids,'removed':remove,'before_chars':before,'after_chars':self.live_chars()};self.events.append(e)
        return {'status':'ok','kind':'navigation_keep','kept_count':len(scene_ids),'removed_count':len(remove),'freed_chars':before-self.live_chars()},set(),set()
    def _classify(self,important,unimportant):
        valid=set(self.live)|self.opened|{g['scene_id'] for t in self.executed for g in t.get('result',{}).get('groups',[])}
        if not set(important+unimportant)<=valid:raise ToolError('classification_requires_discovered_ids')
        before=self.live_chars();removed=[]
        for sid in important:
            self.classifications[sid]='important'
            if sid in self.live:self.pinned.add(sid)
        for sid in unimportant:
            self.classifications[sid]='unimportant';self.pinned.discard(sid)
            if sid in self.live:del self.live[sid];self.pruned.add(sid);removed.append(sid)
        e=dict(type='explicit_classification',important=important,unimportant=unimportant,removed=removed,before_chars=before,after_chars=self.live_chars());self.events.append(e)
        return dict(status='ok',kind='classification',important_count=len(important),unimportant_count=len(unimportant),removed_count=len(removed),freed_chars=before-self.live_chars()),set(),set()
    def _recall(self,query,scope):
        if not self.enable_recall or self.api is None:raise ToolError('recall_not_enabled')
        if self.recall_attempts>=RECALL_LIMIT:raise ToolError('recall_budget_exhausted')
        self.recall_attempts+=1;row=dict(query=query,scope=scope,origin=self.recall_origin,requests=[],status='running');self.recall_records.append(row);t=time.perf_counter()
        try:
            out,known,orders=run_recall(self,self.api,query,scope,row)
            if len(compact(out))>self.remaining:raise ToolError('remaining_raw_budget_insufficient')
            row['status']='ok';return out,known,orders
        except ToolError as e:row.update(status='failed',error=str(e));raise
        except Exception as e:row.update(status='failed',error=type(e).__name__);raise ToolError('recall_internal_failure') from None
        finally:row.update(wall_ms=(time.perf_counter()-t)*1000,usage=requests_usage(row['requests']))
    def _page(self,sid,offset):
        # Actual original messages remain untouched. Neighbor hints only reveal navigational titles/ranges.
        out,known,orders=super()._page(sid,offset)
        hints={};pos=self.pos[sid]
        for name,i in [('previous',pos-1),('next',pos+1)]:
            if 0<=i<len(self.chron):
                x=self.chron[i];s=self.arc.scenes[x];hints[name]={'title':clipped(s['title'],100),'orders':[s['start_order'],s['end_order']],'cross_session':self.meta(sid)['sessions']!=self.meta(x)['sessions']}
        out['neighbor_hints']=hints
        # If metadata would overflow page, omit hints rather than cutting source messages.
        if len(compact(out))>self.page_chars:out.pop('neighbor_hints')
        return out,known,orders
    def invoke(self,name,raw):
        t=time.perf_counter();args=None;key=None;query_row=None
        try:
            if type(raw)!=str or len(raw)>(40000 if self.recall_origin=='automatic_seed' else 6000):raise ToolError('invalid_argument_encoding')
            try:args=validate_args(name,strict_load(raw),5000 if self.recall_origin=='automatic_seed' else 500)
            except (ValueError,TypeError) as e:raise ToolError('invalid_json_arguments') from e
            key=(name,compact(dict(sorted(args.items()))))
            if name=='search_memory':
                # Different page/field, limit or explicit restoration is intentional; exact normalized retries blocked.
                key=(name,compact({**args,'query':normalized_query(args['query'])}))
                query_row={k:args[k] for k in ('query','field','offset','limit','include_pruned')}
            if name=='recall_memory' and not self.enable_recall:raise ToolError('recall_not_enabled')
            if name=='recall_memory' and self.recall_attempts>=RECALL_LIMIT:raise ToolError('recall_budget_exhausted')
            if name=='recall_memory':key=(name,compact({'query':normalized_query(args['query']),'scope':args['scope']}))
            if name in ('read_scene','read_neighbors'):key=(name,compact({k:v for k,v in args.items() if k!='keep_candidates'}))
            if name=='search_memory':key=(name,compact({**{k:v for k,v in args.items() if k!='keep_candidates'},'query':normalized_query(args['query'])}))
            if name not in ('keep_search_results','classify_memory') and key in self.seen:raise ToolError('duplicate_call_change_query_or_offset')
            data=dict(args);keep=data.pop('keep_candidates',None)
            if keep is not None:
                self._keep(keep);self.events[-1]['via']=name
            result,known,orders={'search_memory':self._search,'read_scene':self._read,'read_neighbors':self._neighbors,'keep_search_results':self._keep,'classify_memory':self._classify,'recall_memory':self._recall}[name](**data)
            if name in ('read_scene','read_neighbors','recall_memory'):
                n=len(compact(result))
                if n>self.remaining:raise ToolError('remaining_raw_budget_insufficient')
                self.remaining-=n
                if name!='recall_memory':self.opened.update(known)
                for sid in known if name!='recall_memory' else ():
                    if sid in self.live:
                        b=self.live_chars();del self.live[sid];self.pinned.discard(sid);self.events.append({'type':'read_replaces_navigation','scene_id':sid,'before_chars':b,'after_chars':self.live_chars()})
            self.known.update(known);self.read_orders.update(orders);self.seen.add(key)
        except ToolError as e:result={'status':'error','error':str(e),'note':'未交付新原文；不能视为证据。'}
        if query_row is not None:
            query_row.update(status=result['status'],query_id=result.get('query_id'),returned=len(result.get('hits',[])),next_offset=result.get('next_offset'),error=result.get('error'))
            self.queries.append(query_row)
        self.executed.append(dict(name=name,arguments=args,raw_arguments=raw,result=result,wall_ms=(time.perf_counter()-t)*1000,remaining_chars=self.remaining,live_navigation_chars=self.live_chars()))
        return result
    def snapshot(self,data_left,management_left):
        return {'live_cards':list(self.live.values()),'searched_queries':self.queries,'navigation_chars':self.live_chars(),'navigation_limit_chars':self.nav_budget,'raw_remaining_chars':self.remaining,'data_calls_left':data_left,'management_calls_left':management_left,'pruned_count':len(self.pruned),'important_navigation_ids':sorted(self.pinned),'read_scene_classification':{s:v for s,v in self.classifications.items() if s in self.opened or any(s==g.get('scene_id') for t in self.executed for g in t.get('result',{}).get('groups',[]))},'recall_history':[{'query':r['query'],'scope':r['scope'],'origin':r.get('origin','model'),'status':r['status'],'queries':r.get('queries',[])} for r in self.recall_records],'recall_calls_left':max(0,RECALL_LIMIT-self.recall_attempts) if self.enable_recall else 0,'note':'仅此处的live_cards是当前导航。已交付原文在初始预取资料或read/recall工具消息中，不随导航清理删除。已删卡可恢复，档案未改动。'}


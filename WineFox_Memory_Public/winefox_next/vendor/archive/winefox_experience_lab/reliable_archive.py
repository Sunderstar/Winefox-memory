"""Bounded, resumable archive processing. Same model and P2 as the normal path.
No source edits and no guessed corrections to evidence IDs. Only publish a fully
validated prefix; valid per-scene anchor outputs are durable checkpoints.
"""
from __future__ import annotations
import copy,json,sqlite3
from urllib.error import HTTPError
from .archive import j,uid
from .core import parse_json
from .event_structure import build_scene_prompt,build_anchor_prompt,scene_only_structure,build_two_stage
from .prompt_experiment import decode_output,overlap
from .batch_events import stamp,is_transient_api_error
from .workbench import _scrub_error

class BudgetStop(Exception): pass
class FatalRemote(Exception): pass

def semantics(cfg):
    # Output cap, timeout, window and retry controls are not semantic changes.
    return {k:cfg.get(k) for k in ('model','base_url','reasoning_effort','temperature','json_mode','prompt_variant','prompt_hash','owner_confirmed')}

def rebuild(scope,scenes):
    return scene_only_structure(scope,{'scenes':[{k:s[k] for k in ('start_id','title','boundary_reason')} for s in scenes]})

def verified(archive,scope,fixed,anchors,cfg):
    result=build_two_stage(scope,fixed,{'anchors':copy.deepcopy(anchors)},cfg=cfg)
    archive.verify(scope['messages'],result)
    if {s['scene_id'] for s in result['scenes']} != {a['scene_id'] for a in result['anchors']}:
        raise ValueError('至少一个 Scene 没有 Anchor；不标记为完成')
    return result

def uncovered_runs(rows,covered,retain=0):
    # Keep true session ends eligible; retain only the latest open-session tail.
    i=0; n=len(rows); last=rows[-1]['session_id'] if rows else None
    while i<n:
        if rows[i]['id'] in covered:i+=1;continue
        a=i;sid=rows[i]['session_id'];i+=1
        while i<n and rows[i]['id'] not in covered and rows[i]['session_id']==sid:i+=1
        b=min(i,max(0,n-retain)) if sid==last else i
        if b>a:yield a,b,i

def run(archive,cfg,key,retry_only,caller):
    calls=0; jobs_used=0; completed=0; errors=0
    max_calls=cfg['max_api_requests']; passes=cfg['recovery_passes']; tries=cfg['structure_attempts']; retain=cfg['retain_recent']
    archive.run_stats={'api_attempts':0,'jobs':0,'published_messages':0,'errors':0,'pass':0}
    def sync_stats():archive.run_stats.update(api_attempts=calls,jobs=jobs_used,published_messages=completed,errors=errors)
    parked=set()
    try:
      for pass_no in range(1,passes+1):
        archive.run_stats['pass']=pass_no; tried=set(); retry_starts=set()
        while not archive.stop_requested and jobs_used<cfg['max_jobs'] and calls<max_calls:
            with archive.db() as c:
                rows=archive.rows(c);covered={x[0] for x in c.execute('SELECT message_id FROM message_coverage')}
                jobs={}
                for x in c.execute('SELECT * FROM processing_jobs ORDER BY rowid'):jobs[x['start_ord']]=dict(x)
            candidates=[]
            for a,limit,physical in uncovered_runs(rows,covered,retain):
                job=jobs.get(a,{})
                if a in tried or a in parked or (cfg.get('session_filter') and rows[a]['session_id']!=cfg['session_filter']):continue
                if retry_only and job.get('status') not in ('failed','blocked','interrupted','deferred'):continue
                candidates.append((a,limit,physical,job))
            if not candidates:break
            # Existing failed checkpoints first, then chronological unprocessed gaps.
            a,limit,physical,job=min(candidates,key=lambda x:(not (x[3].get('checkpoint') and x[3].get('status') in ('failed','interrupted')),x[0]))
            tried.add(a);jobs_used+=1;sync_stats()
            end_reason=('open_tail' if limit<physical else 'session_boundary' if limit<len(rows) and rows[limit]['session_id']!=rows[limit-1]['session_id'] else 'existing_version_boundary' if limit<len(rows) else 'snapshot_end' if cfg['seal_tail'] else 'open_tail')
            b=archive.plan_end(rows,a,limit,cfg); checkpoint=None; attempts=[]
            if job and job['status'] in ('failed','interrupted','deferred','blocked') and semantics(json.loads(job['config']))==semantics(cfg) and a<job['end_ord']<=limit and job['end_ord']<=archive.plan_end(rows,a,limit,cfg,True):
                jid=job['id'];b=job['end_ord'];attempts=json.loads(job['attempts']);checkpoint=json.loads(job['checkpoint']) if job['checkpoint'] else None
            else:
                jid=uid()
                with archive.db() as c:c.execute('INSERT INTO processing_jobs(id,start_ord,end_ord,config,status,updated) VALUES(?,?,?,?,?,?)',(jid,a,b,j(cfg),'running',stamp()))
            archive.setjob(jid,status='running',error='',config=j(cfg),commit_end=None)
            def record(out):
                attempts.append(out);archive.setjob(jid,attempts=j(attempts))
            def invoke(messages,stage,output_cap=None):
                nonlocal calls
                if archive.stop_requested:raise InterruptedError('已暂停')
                if calls>=max_calls:raise BudgetStop('本轮 API 请求预算已用完')
                before=calls;call_cfg={**cfg,'max_tokens':output_cap or cfg['max_tokens']}
                def on_attempt(out):
                    nonlocal calls
                    calls+=1;sync_stats();record({**out,'max_tokens':call_cfg['max_tokens']})
                try:
                    (txt,usage,elapsed),_=caller(messages,call_cfg,key,stage,min(cfg['network_retries'],max_calls-calls-1),on_attempt)
                    archive.setjob(jid,rejected_output=txt[:24000])
                    if isinstance(usage.get('prompt_tokens'),(int,float)) and usage['prompt_tokens']>30000:raise ValueError('实际输入超过30000，未发布')
                    obj=parse_json(txt);record({'stage':stage,'status':'parsed','usage':usage,'elapsed_ms':elapsed,'at':stamp()});return obj,usage
                except HTTPError as e:
                    if not is_transient_api_error(e):raise FatalRemote(_scrub_error(e)) from e
                    raise
                except Exception as e:
                    record({'stage':stage,'status':'generation_error','error':_scrub_error(e),'at':stamp(),**getattr(e,'archive_diagnostic',{})});raise
                finally:
                    # Test/integration callers may not implement attempt callbacks.
                    if calls==before:calls+=1;sync_stats()
            def save():archive.setjob(jid,checkpoint=j(checkpoint),end_ord=b)
            def validation_error(stage,e):record({'stage':stage,'status':'validation_error','error':_scrub_error(e),'at':stamp()})
            def stage1_for(scope):
                nonlocal checkpoint
                if checkpoint and checkpoint.get('scope_id')==scope['scope_id']:
                    try:
                        fixed=rebuild(scope,checkpoint['stage1']['scenes'])
                        if fixed['scenes']==checkpoint['stage1']['scenes']:return fixed
                        raise ValueError('Scene 检查点与当前原文不一致')
                    except (KeyError,TypeError,ValueError) as e:validation_error('checkpoint_invalid',e)
                checkpoint=None
                last=None;cap=cfg['max_tokens']
                for _ in range(tries):
                    try:
                        obj,usage=invoke(build_scene_prompt(scope,cfg),'scene',cap)
                        fixed=scene_only_structure(scope,decode_output(scope,obj,'scene',cfg))
                        checkpoint={'scope_id':scope['scope_id'],'stage1':fixed,'usage':usage,'anchor_cache':{},'batch_attempted':[]};save();return fixed
                    except (BudgetStop,InterruptedError,FatalRemote):raise
                    except Exception as e:
                        last=e;validation_error('scene',e)
                        if getattr(e,'archive_diagnostic',{}).get('finish_reason')=='length':cap=min(32768,max(cap+1024,int(cap*1.25)))
                raise ValueError('Scene 生成失败：'+_scrub_error(last))
            try:
                if b<=a:archive.setjob(jid,status='blocked',error='单条原文或输入预检超过上限；未截断');parked.add(a);continue
                while True:
                    scope=archive.scope(rows,a,b);archive.progress=f'第{pass_no}轮 · {a+1}–{b} · Scene'
                    stage1=stage1_for(scope);scenes=stage1['scenes'];sealed=b==limit and end_reason!='open_tail'
                    chosen=scenes if sealed else scenes[:-1]
                    while chosen and not sealed:
                        cut=chosen[-1]['end_order']+1
                        if rows[cut-1]['role']=='user' and rows[cut]['role']=='assistant':chosen=chosen[:-1]
                        else:break
                    if chosen:break
                    bigger=archive.plan_end(rows,a,limit,cfg,True)
                    if bigger>b:b=bigger;checkpoint=None;archive.setjob(jid,end_ord=b,checkpoint=None);continue
                    archive.setjob(jid,status='deferred' if b==limit and end_reason=='open_tail' else 'blocked',error='没有可安全提交的前缀；保留末尾 Scene');break
                if not chosen:parked.add(a);continue
                cut=chosen[-1]['end_order']+1;archive.setjob(jid,commit_end=cut)
                prefix=archive.scope(rows,a,cut);fixed=rebuild(prefix,chosen)
                cache=checkpoint.setdefault('anchor_cache',{});attempted=checkpoint.setdefault('batch_attempted',[])
                parts=[]
                for scene in fixed['scenes']:
                    sub=archive.scope(rows,scene['start_order'],scene['end_order']+1); subfixed=rebuild(sub,[scene]); k=sub['scope_id'];parts.append((k,sub,subfixed))
                    if k in cache:
                        try:verified(archive,sub,subfixed,cache[k]['anchors'],cfg)
                        except Exception:del cache[k]
                save()
                # Fast path: exactly the existing batch prompt and model, once per prefix.
                if len(parts)>1 and prefix['scope_id'] not in attempted and not any(k in cache for k,_,_ in parts):
                    archive.progress=f'第{pass_no}轮 · {a+1}–{cut} · 批量 Anchor'
                    try:
                        obj,usage=invoke(build_anchor_prompt(prefix,fixed,cfg),'anchors')
                        attempted.append(prefix['scope_id']);save();archive.setjob(jid,stage2_usage=j(usage))
                        if not isinstance(obj,dict) or not isinstance(obj.get('anchors'),list):raise ValueError('缺少 anchors 数组')
                        groups={k:[] for k,_,_ in parts};byid={r['id']:k for k,sub,_ in parts for r in sub['messages']};invalid=set(); ambiguous=False
                        for raw in obj['anchors']:
                            touched=set()
                            try:
                                decoded=decode_output(prefix,{'anchors':[copy.deepcopy(raw)]},'anchors',cfg)['anchors'][0]
                                touched={byid[r] for r in decoded['evidence_ids']}
                                if len(touched)!=1:invalid.update(touched);raise ValueError('Anchor 证据跨 Scene 或为空')
                                k=next(iter(touched));groups[k].append(decoded)
                            except Exception as e:
                                validation_error('anchors_batch_item',e)
                                # If attribution itself is unknown, cannot safely accept any scene.
                                if not touched:ambiguous=True
                                elif len(touched)==1:invalid.update(touched)
                        if ambiguous:invalid=set(groups)
                        for k,sub,sf in parts:
                            if k in invalid:continue
                            try:verified(archive,sub,sf,groups[k],cfg);cache[k]={'anchors':groups[k],'usage':usage,'origin':'batch'};save()
                            except Exception as e:validation_error('anchors_batch_scene',e)
                    except (BudgetStop,InterruptedError,FatalRemote):raise
                    except Exception as e:
                        if prefix['scope_id'] not in attempted:attempted.append(prefix['scope_id']);save()
                        validation_error('anchors_batch',e)
                # Fallback/resume: never request a valid cached scene again.
                failed=[]
                for k,sub,sf in parts:
                    if k in cache:continue
                    archive.progress=f'第{pass_no}轮 · {sub["start_order"]+1}–{sub["end_order_exclusive"]} · 单 Scene Anchor'
                    last=None;cap=cfg['max_tokens']
                    for _ in range(tries):
                        try:
                            obj,usage=invoke(build_anchor_prompt(sub,sf,cfg),'anchors',cap)
                            decoded=decode_output(sub,obj,'anchors',cfg)
                            if not isinstance(decoded.get('anchors'),list):raise ValueError('缺少 anchors 数组')
                            verified(archive,sub,sf,decoded['anchors'],cfg)
                            cache[k]={'anchors':decoded['anchors'],'usage':usage,'origin':'single'};save();break
                        except (BudgetStop,InterruptedError,FatalRemote):raise
                        except Exception as e:
                            last=e;validation_error('anchors_single',e)
                            if getattr(e,'archive_diagnostic',{}).get('finish_reason')=='length':cap=min(32768,max(cap+1024,int(cap*1.25)))
                    if k not in cache:failed.append((k,_scrub_error(last)))
                if failed:raise ValueError(f'{len(failed)} 个 Scene 待补归档；已保留 {len(cache)} 个通过校验的 Scene：'+failed[0][1])
                struct=verified(archive,prefix,fixed,[an for k,_,_ in parts for an in cache[k]['anchors']],cfg)
                if archive.stop_requested:raise InterruptedError('已暂停')
                flags={'boundary_end':end_reason if sealed else 'closed_prefix','deferred_count':b-cut,'example_overlap':overlap(prefix),'boundary_start_existing':a>0 and rows[a-1]['id'] in covered and rows[a-1]['session_id']==rows[a]['session_id'],'reliable_archive':True}
                with archive.db() as c:
                    struct['source_sha256']=archive.source_sha(c);archive.publish(c,rows[a:cut],struct,cfg,'archive_model',flags)
                    c.execute("UPDATE processing_jobs SET status='complete',error='',rejected_output='',updated=? WHERE id=?",(stamp(),jid))
                completed+=cut-a;sync_stats()
            except (BudgetStop,InterruptedError,FatalRemote) as e:
                archive.setjob(jid,status='interrupted',error=str(e));raise
            except sqlite3.Error:raise
            except Exception as e:
                errors+=1;sync_stats();retry_starts.add(a);archive.setjob(jid,status='failed',error=_scrub_error(e))
        if not retry_starts or archive.stop_requested or calls>=max_calls or jobs_used>=cfg['max_jobs']:break
      archive.progress='已暂停' if archive.stop_requested else f'本轮结束：新增 {completed} 条；API 尝试 {calls} 次。未完成检查点保留。'
    except (BudgetStop,InterruptedError,FatalRemote) as e:archive.progress=str(e);archive.run_error=str(e) if isinstance(e,FatalRemote) else ''
    except Exception as e:archive.run_error=_scrub_error(e);archive.progress='运行中断；检查点保留'
    finally:sync_stats();key=None

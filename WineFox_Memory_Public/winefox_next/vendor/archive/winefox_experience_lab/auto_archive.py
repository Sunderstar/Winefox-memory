"""Local one-shot / polling archive entry point. No chat-model changes.
Exclusive archive directory lock; source JSONL is read-only. No persisted API key.
"""
from __future__ import annotations
import argparse,getpass,json,os,time
from pathlib import Path
from .archive import Archive,sha
from .archive_server import acquire_lock
from .batch_events import call_with_retries
from .reliable_archive import uncovered_runs
from .workbench import _scrub_error


def inspect_pending(archive,cfg):
    with archive.db() as c:
        rows=archive.rows(c); covered={x[0] for x in c.execute('SELECT message_id FROM message_coverage')}
        jobs={x['start_ord']:dict(x) for x in c.execute('SELECT * FROM processing_jobs ORDER BY rowid')}
        runs=list(uncovered_runs(rows,covered,cfg.get('retain_recent',20)))
    if cfg.get('session_filter'):runs=[(a,b,p) for a,b,p in runs if rows[a]['session_id']==cfg['session_filter']]
    return {'eligible':sum(b-a for a,b,_ in runs),'fresh':sum(b-a for a,b,_ in runs if jobs.get(a,{}).get('status') not in ('blocked','deferred','failed','interrupted')),'retryable':sum(b-a for a,b,_ in runs if jobs.get(a,{}).get('status') in ('failed','interrupted')),'uncovered':len(rows)-len(covered),'covered':len(covered),'runs':len(runs)}


def cycle(archive,history,cfg,key,*,threshold=30,force=False,previous_sha=None,continue_backlog=False,caller=call_with_retries):
    # Do not import a torn/invalid JSONL snapshot. Existing importer rejects changes to prior messages.
    archive.idle()
    data=Path(history).read_bytes();digest=sha(data)
    with archive.db() as c:current=archive.source_sha(c)
    if current!=digest:
        for n,line in enumerate(data.decode('utf-8-sig').splitlines(),1):
            if line.strip():
                try:json.loads(line)
                except ValueError as e:raise ValueError(f'原文第 {n} 行 JSON 不完整；本次不同步，等待完整快照') from e
        imported=archive.raw_import(Path(history).name,data)
        added=imported['added']
    else:added=0
    before=inspect_pending(archive,cfg); changed=(previous_sha!=digest)
    due=before['eligible']>0 and (force or before['retryable']>0 or (changed and before['eligible']>=threshold) or before['fresh']>=threshold or (continue_backlog and before['fresh']>0))
    archive.run_stats={};archive.run_error=''
    if due:
        archive.stop_requested=False
        archive.run(cfg,key,caller=caller)
    after=inspect_pending(archive,cfg)
    return {'source_sha':digest,'added':added,'ran':due,'before':before,'after':after,'run_stats':getattr(archive,'run_stats',{}),'error':archive.run_error,'progress':archive.progress if due else '等待新增历史或待恢复任务'}



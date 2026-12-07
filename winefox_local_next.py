"""Current local terminal, offline workbench and archive worker."""
import argparse,json,os,sys
from pathlib import Path
from datetime import datetime
from maidcore import MaidCore
from maidcore.llm import APIConfig
from winefox_next.session import NextSession,review_manifest,review_hash,check_approval,tool_specs,render_trail,MEM_NAMES,MAIN_PROFILE
import active_memory as am
from winefox_next.storage import ArchiveScheduler,archive_once,snapshot,ReadCache,ArchiveBusy
from active_memory_v01 import API
from winefox_next.settings import load as load_settings
ROOT=Path(__file__).resolve().parent

def main():
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest='cmd',required=True)
    for name in ('init','chat','review','approve','check','diagnose','preview','ui'):
        x=sub.add_parser(name);x.add_argument('--data',type=Path,default=ROOT/'data');x.add_argument('--archive-dir',type=Path);x.add_argument('--env-file',type=Path,default=ROOT/'.env')
        if name=='approve':x.add_argument('--sha256',required=True);x.add_argument('--allow-remote',action='store_true')
        if name=='chat':x.add_argument('--once');x.add_argument('--no-archive',action='store_true')
        if name=='ui':x.add_argument('--port',type=int,default=8770);x.add_argument('--no-browser',action='store_true')
        if name=='preview':x.add_argument('--question',required=True)
    x=sub.add_parser('archive-worker');x.add_argument('--archive-dir',type=Path,required=True);x.add_argument('--history',type=Path,required=True)
    x.add_argument('--force',action='store_true')
    a=p.parse_args()
    if a.cmd=='archive-worker':
        key=os.environ.get('WINEFOX_ARCHIVE_API_KEY')
        if not key:raise ValueError('missing archive credential')
        # Approval also enforced in the worker; cannot bypass via direct entry.
        check_approval(a.history.parent)
        settings=load_settings(a.history.parent)
        if not a.force and not settings['auto_archive']:return 0
        try:r=archive_once(a.archive_dir,a.history,key,threshold=settings['archive_threshold'],retain_recent=settings['retain_recent'],max_jobs=settings['max_jobs'],max_api_requests=settings['max_api_requests'],force=a.force)
        except ArchiveBusy:
            print('归档写者繁忙；未启动重复任务。',flush=True);return 3 if a.force else 0
        print(json.dumps({**{k:r[k] for k in ('added','ran','before','after','run_stats','publish_pending')},'resumed_publication':r.get('resumed_publication',False),'api_attempts_this_worker':0 if r.get('resumed_publication') else r.get('run_stats',{}).get('api_attempts',0)},ensure_ascii=False),flush=True)
        return 1 if r.get('error') else 0
    if a.cmd=='review':
        print(json.dumps({'sha256':review_hash(),'manifest':review_manifest()},ensure_ascii=False,indent=2));return 0
    if a.cmd=='approve':
        if a.sha256!=review_hash() or not a.allow_remote:raise ValueError('审核摘要不匹配或未授权远程')
        if not a.data.is_dir():raise ValueError('数据目录不存在')
        f=a.data/'memory_next_approval.json';f.write_text(json.dumps({'sha256':a.sha256,'allow_remote':True}),encoding='utf-8');print('已明确启用当前审核版本。');return 0
    archive_dir=(a.archive_dir or a.data/'memory_next_archive').resolve()
    if a.cmd=='init':
        from winefox_next.initialize import initialize
        print(json.dumps(initialize(a.data,archive_dir),ensure_ascii=False));return 0
    if not a.data.is_dir() or not (a.data/'chat_history.jsonl').is_file():raise ValueError('未找到数据目录；新安装请先运行 init。')
    if a.cmd=='check':
        arc=snapshot(archive_dir,a.data/'chat_history.jsonl')
        try:check_approval(a.data);approved=True
        except ValueError:approved=False
        print(json.dumps({'version':'0.1.1-public','raw':len(arc.raw),'scenes':len(arc.scenes),'tools':[t['function']['name'] for t in tool_specs()],'approved':approved,'review_sha256':review_hash(),'remote_api_calls':0},ensure_ascii=False));return 0
    if a.cmd=='diagnose':
        from winefox_next.workbench import Workbench,diagnose
        report=diagnose(Workbench(a.data,archive_dir,a.env_file,Path(__file__).resolve()))
        print(json.dumps(report,ensure_ascii=False,indent=2));return 0 if report['ok'] else 1
    if a.cmd=='ui':
        from winefox_next.workbench import serve
        serve(a.data,archive_dir,a.env_file,Path(__file__).resolve(),a.port,not a.no_browser);return 0
    if a.cmd=='preview':
        session=NextSession(MaidCore(a.data),archive_dir,None,None,notice=lambda m:print(m,file=sys.stderr))
        print(json.dumps(session.preview(a.question),ensure_ascii=False,indent=2));return 0
    check_approval(a.data)
    # Check source prefix before launching worker or making a remote request.
    initial_cache=ReadCache();snapshot(archive_dir,a.data/'chat_history.jsonl',cache=initial_cache)
    cfg=APIConfig.load(a.env_file)
    # Fixed validated endpoint and models; never silently send private history to another provider.
    if cfg.endpoint!='https://api.deepseek.com/chat/completions':raise ValueError('新版仅使用已验证的官方 DeepSeek 端点')
    core=MaidCore(a.data)
    main_api=API(cfg.api_key,cfg.endpoint,'deepseek-flash',True,max(cfg.timeout,120))
    recall_api=API(cfg.api_key,cfg.endpoint,'deepseek-v4-pro',True,60)
    scheduler=None if a.no_archive else ArchiveScheduler(archive_dir,core.chat_file,cfg.api_key,Path(__file__).resolve(),core.root/'logs'/'memory_next_archive.log')
    session=NextSession(core,archive_dir,main_api,recall_api,scheduler=scheduler);session.read_cache=initial_cache
    try:
        if scheduler:scheduler.kick()
        if a.once:print('酒狐：'+session.reply(a.once));return 0
        print('酒狐 · 新版记忆终端 v0.1.1-public（请勿同时运行多个聊天写入进程）')
        while True:
            try:line=input('\n你：').strip();at=datetime.now().astimezone()
            except (KeyboardInterrupt,EOFError):break
            if line.lower() in ('/exit','/quit','/q'):break
            if not line:continue
            if line=='/persona':print(core.read_persona());continue
            if line=='/memory':print(core.read_memory_document());continue
            if line=='/stats':print(json.dumps(core.stats(),ensure_ascii=False));continue
            if line=='/help':print('/exit /persona /memory /stats；其余内容正常聊天');continue
            try:print('酒狐：'+session.reply(line,received_at=at))
            except Exception as e:print('本轮请求失败：'+type(e).__name__+'；成功写入的日记仍保留，请检查本地状态。')
    finally:
        if scheduler:scheduler.close()
    return 0
if __name__=='__main__':
    try:sys.exit(main())
    except Exception as e:print('启动或工作失败：'+type(e).__name__+': '+str(e),file=sys.stderr);sys.exit(1)

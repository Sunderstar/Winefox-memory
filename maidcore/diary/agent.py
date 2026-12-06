"""Private WineFox tool loop; does not create a substitute persona or summarize automatically.

Call only from authenticated owner-terminal or a local scheduled process.
Tools never accept an actor/surface field from the language model.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
import uuid

from .service import DiaryService, DiaryError
from .events import timezone_for

def diary_tools():
    read={"type":"function","function":{
        "name":"winefox_diary_read",
        "description":"私人日记：目录、按需翻页、混合检索、删除前背景、版本、访问记录，及写前 writing_context/未完成 drafts。搜索和目录都不算翻页。",
        "parameters":{"type":"object","properties":{
            "action":{"type":"string","enum":["index","page","search","revisions","access_log","delete_context","writing_context","drafts"]},
            "entry_id":{"type":"string","description":"指定页 ID；page/revisions 时必填"},
            "query":{"type":"string","description":"关键词或语义查询；search 时必填"},
            "date_start":{"type":"string","description":"检索起始日期 YYYY-MM-DD"},
            "date_end":{"type":"string","description":"检索结束日期 YYYY-MM-DD"},
            "date_field":{"type":"string","enum":["event","written"]},
            "status":{"type":"string","enum":["active","shelved","trashed","all"]},
            "limit":{"type":"integer","minimum":1,"maximum":30},
            "offset":{"type":"integer","minimum":0,"maximum":1000000}
        },"required":["action"]}}}
    manage={"type":"function","function":{
        "name":"winefox_diary_manage",
        "description":"写日记时可 create(writing_state=draft) 留半页，之后 continue_draft 续写、finish_draft 完成；暂存和未完成是两回事。写前可 read(writing_context) 看上一篇何时写的。可编辑、暂存、回收站/恢复，删除前可看背景。",
        "parameters":{"type":"object","properties":{
            "action":{"type":"string","enum":["create","edit","edit_dates","shelve","restore","trash","restore_trash","continue_draft","finish_draft","mark_draft"]},
            "entry_id":{"type":"string"},
            "title":{"type":"string","maxLength":160},
            "body":{"type":"string","maxLength":30000},
            "diary_date":{"type":"string","description":"事情开始日期 YYYY-MM-DD（与写作日期不同）"},
            "event_end_date":{"type":"string","description":"事情结束日期 YYYY-MM-DD（可不填）"},
            "expected_revision":{"type":"integer","minimum":1},
            "writing_state":{"type":"string","enum":["draft","finished"],"description":"仅 create 时填写，默认 finished；draft=未写完，不等于暂存"},
            "join_mode":{"type":"string","enum":["newline","direct"],"description":"continue_draft 续写如何连接正文：默认换行，direct 表示直接接在未完的句子后"}
        },"required":["action"]}}}
    tools=[read,manage]
    return tools


def dispatch_tool(name, args, *, diary, surface, evidence, call_id):
    actor='winefox'
    if not isinstance(args,dict):raise DiaryError('工具参数必须是 JSON 对象')
    if any(k in args for k in ('actor','surface','role','platform')):
        raise DiaryError('访问者身份由应用确认，不能由模型参数指定')
    if name=='winefox_diary_read':
        action=args.get('action')
        if action=='writing_context':return diary.writing_context(actor=actor,surface=surface)
        if action=='drafts':return diary.drafts(actor=actor,surface=surface,limit=args.get('limit',10),offset=args.get('offset',0))
        if action=='index':
            return diary.index(actor=actor,surface=surface,limit=args.get('limit',10),
                               offset=args.get('offset',0),status=args.get('status','active'))
        if action=='page':return diary.read(args.get('entry_id'),actor=actor,surface=surface)
        if action=='delete_context':return diary.delete_context(args.get('entry_id'),actor=actor,surface=surface)
        if action=='revisions':return diary.revisions(args.get('entry_id'),actor=actor,surface=surface,
                                                    limit=min(20,args.get('limit',10)))
        if action=='search':return diary.search(args.get('query',''),actor=actor,surface=surface,
                                              limit=args.get('limit',diary.config['search']['candidate_pages']),offset=args.get('offset',0),
                                              date_start=args.get('date_start'),date_end=args.get('date_end'),
                                              date_field=args.get('date_field','event'))
        if action=='access_log':return diary.access_log(actor=actor,surface=surface,
                              entry_id=args.get('entry_id'),limit=min(50,args.get('limit',20)))
        raise DiaryError('未知日记阅读操作')
    if name=='winefox_diary_manage':
        action=args.get('action')
        if action=='create':
            return diary.create(body=args.get('body'),title=args.get('title',''),
                 diary_date=args.get('diary_date'),event_end_date=args.get('event_end_date'),
                 writing_state=args.get('writing_state','finished'),actor=actor,surface=surface,
                 request_id=call_id)
        if action=='continue_draft':
            return diary.continue_draft(entry_id=args.get('entry_id'),body=args.get('body'),
                expected_revision=args.get('expected_revision'),join_mode=args.get('join_mode','newline'),
                actor=actor,surface=surface)
        if action in ('finish_draft','mark_draft'):
            return diary.change_writing_state(entry_id=args.get('entry_id'),action=action,
                expected_revision=args.get('expected_revision'),actor=actor,surface=surface)
        if action=='edit_dates':
            return diary.edit_dates(entry_id=args.get('entry_id'),expected_revision=args.get('expected_revision'),
                    diary_date=args.get('diary_date'),event_end_date=args.get('event_end_date'),
                    actor=actor,surface=surface)
        if action in ('edit','shelve','restore','trash','restore_trash'):
            return diary.change(entry_id=args.get('entry_id'),action=action,
               expected_revision=args.get('expected_revision'),title=args.get('title'),
               body=args.get('body'),event_date=args.get('diary_date'),
               event_end_date=args.get('event_end_date'),actor=actor,surface=surface)
        raise DiaryError('未知日记修改操作')
    raise DiaryError('未授权的工具名称')



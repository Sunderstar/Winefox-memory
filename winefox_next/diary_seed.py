"""Local diary recommendations. Never a remote model call or a page-open action."""
import sqlite3
from maidcore.core_memory import estimated_tokens
from maidcore.diary import DiaryError
HEADER="\n\n## 可能相关的日记页\n\n下面是根据这次交流检索出的、可能相关的几页日记，都是你自己写下的。你可以继续用日记工具查询、翻阅感兴趣的页，也可以沿其他线索去找。\n\n"

def suggest(diary,question,budget):
    cfg=diary.config['search'];budget=max(0,min(budget,cfg['read_budget_tokens']))
    info={'pages':[],'mode':'none','warning':None}
    if budget<=estimated_tokens(HEADER) or not question.strip():return '',info
    try:
        result=diary.search(question.strip()[:120],limit=cfg['candidate_pages'],audit=False,local_only=True)
        info['mode']='hybrid_or_semantic' if result.get('semantic') else 'keyword'
        if result.get('warning'):info['warning']='本地语义模型不可用，使用关键词检索。'
        blocks=[]
        with diary._db() as c:
            for hit in result['hits']:
                if len(blocks)>=cfg['read_max_pages']:break
                row=c.execute("SELECT id,title,body,diary_date,event_end_date,created_at,writing_state,revision FROM diary_entries WHERE id=? AND status='active'",(hit['id'],)).fetchone()
                if row is None or row['revision']!=hit['revision']:continue
                meta=f"### [{row['id']}] {row['title'] or '无标题'} | 写于 {row['created_at']} | 事发日期 {row['diary_date'] or '未填写'} | {row['writing_state']}"
                full=meta+'\n'+row['body']
                remaining=budget-estimated_tokens(HEADER+'\n\n'.join(blocks))
                block=full;kind='full'
                if estimated_tokens(block+'\n\n')>remaining:
                    excerpt=hit.get('matched_excerpt') or hit.get('preview') or row['body'][:110]
                    block=meta+'\n（检索片段，可继续翻阅完整页）\n'+excerpt;kind='excerpt'
                if estimated_tokens(block+'\n\n')>remaining:continue
                blocks.append(block);info['pages'].append({'id':row['id'],'kind':kind,'text':block})
        return (HEADER+'\n\n'.join(blocks) if blocks else ''),info
    except (DiaryError,sqlite3.Error,OSError,ValueError,RuntimeError) as e:
        info['warning']='本地日记检索暂不可用：'+type(e).__name__;return '',info

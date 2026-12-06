"""Diary v0.2 operations layered over the v0.1 SQLite notebook.

Keep authoritative originals/revisions; derivative FTS and vector data may be
recreated. Never read external files besides local config/database.
"""
from __future__ import annotations
from datetime import date, datetime
from pathlib import Path
import json
import sqlite3

from .config import load as load_config
from . import search as searchmod


class DiaryV02Mixin:
    def _init(self):
        super()._init()
        from .service import DiaryError
        with self._db() as con:
            sql=con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='diary_entries'").fetchone()[0]
            if "'trashed'" not in sql:
                # Alter SQLite CHECK safely. Foreign key enforcement is disabled
                # only for this schema migration connection, then checked.
                con.execute('PRAGMA foreign_keys=OFF')
                try:
                    con.execute('BEGIN IMMEDIATE')
                    con.execute('''CREATE TABLE diary_entries_v02 (
                      id TEXT PRIMARY KEY,title TEXT NOT NULL,body TEXT NOT NULL,
                      diary_date TEXT, event_end_date TEXT,
                      created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                      revision INTEGER NOT NULL DEFAULT 1,status TEXT NOT NULL DEFAULT 'active'
                      CHECK(status IN ('active','shelved','trashed')))''')
                    con.execute('''INSERT INTO diary_entries_v02(id,title,body,diary_date,
                      created_at,updated_at,revision,status)
                      SELECT id,title,body,diary_date,created_at,updated_at,revision,status FROM diary_entries''')
                    con.execute('DROP TABLE diary_entries')
                    con.execute('ALTER TABLE diary_entries_v02 RENAME TO diary_entries')
                    con.execute('CREATE INDEX diary_created ON diary_entries(created_at)')
                    if con.execute('PRAGMA foreign_key_check').fetchone():
                        raise DiaryError('日记升级外键检查失败，已拒绝提交')
                    con.execute('COMMIT')
                except Exception:
                    con.execute('ROLLBACK')
                    raise
                finally:con.execute('PRAGMA foreign_keys=ON')
            elif 'event_end_date' not in [r[1] for r in con.execute('PRAGMA table_info(diary_entries)')]:
                con.execute('ALTER TABLE diary_entries ADD COLUMN event_end_date TEXT')
            self.fts_mode=searchmod.init_index(con)
            # Build FTS content once, then keep it in sync on diary writes.
            if self.fts_mode!='none' and con.execute('SELECT count(*) FROM diary_fts').fetchone()[0] == 0:
                searchmod.sync_fts(con)
        self.config=load_config(Path(self.path).parent.parent.parent)
        self._encoder_override=None

    def _last_open(self, con, entry_id=None):
        # Unlike v0.1, index/search/revisions are not the same as opening a page.
        if entry_id:
            row=con.execute("SELECT occurred_at,actor,surface,operation,entry_id FROM diary_access_log WHERE entry_id=? AND operation='open' ORDER BY event_id DESC LIMIT 1",(entry_id,)).fetchone()
        else:
            row=con.execute("SELECT occurred_at,actor,surface,operation,entry_id FROM diary_access_log WHERE operation='open' ORDER BY event_id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def _last_search(self, con):
        row=con.execute("SELECT occurred_at,actor,surface,operation,entry_id FROM diary_access_log WHERE operation='search' ORDER BY event_id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    @staticmethod
    def _date(value):
        if value is None or value=='':return None
        from .service import DiaryError
        if not isinstance(value,str):raise DiaryError('事件日期必须是 YYYY-MM-DD')
        try:
            if date.fromisoformat(value).isoformat()!=value:raise ValueError('not canonical')
        except ValueError:raise DiaryError('事件日期必须是 YYYY-MM-DD') from None
        return value

    def create(self,*, event_end_date=None, **kwargs):
        from .service import DiaryError
        end=self._date(event_end_date)
        start=self._date(kwargs.get('diary_date'))
        if end and (not start or end<start):raise DiaryError('结束日期不能早于事件开始日期')
        # Existing v0.1 insert is transaction-safe; index is derived. A crash
        # between original commit and index sync is healed on next search.
        result=super().create(**kwargs)
        if end and not result.get('already_written'):
            with self._db() as con:
                con.execute('BEGIN IMMEDIATE')
                con.execute('UPDATE diary_entries SET event_end_date=? WHERE id=?',(end,result['entry_id']))
                con.execute('COMMIT')
        if not result.get('already_written'):
            with self._db() as con:
                con.execute('BEGIN IMMEDIATE')
                searchmod.sync_one_fts(con,result['entry_id'])
                con.execute('COMMIT')
        return result

    def change(self,*,event_date=None,event_end_date=None,**kwargs):
        action=kwargs['action']
        if action in ('trash','restore_trash'):
            return self._trash_change(action=action,**{k:v for k,v in kwargs.items()
                if k!='action' and (k not in ('title','body') or v is not None)})
        if action=='edit' and (event_date is not None or event_end_date is not None):
            with self._db() as con:
                existing=self._row(con,kwargs['entry_id'])
                initial=self._date(event_date) if event_date is not None else existing['diary_date']
                final=self._date(event_end_date) if event_end_date is not None else existing['event_end_date']
                if final and (not initial or final<initial):
                    from .service import DiaryError
                    raise DiaryError('结束日期不能早于开始日期')
        result=super().change(**kwargs)
        if action=='edit' and (event_date is not None or event_end_date is not None):
            start=self._date(event_date) if event_date is not None else None
            end=self._date(event_end_date) if event_end_date is not None else None
            with self._db() as con:
                con.execute('BEGIN IMMEDIATE')
                row=self._row(con,kwargs['entry_id'])
                start=start if event_date is not None else row['diary_date']
                end=end if event_end_date is not None else row['event_end_date']
                if end and (not start or end<start):
                    from .service import DiaryError
                    raise DiaryError('结束日期不能早于开始日期')
                con.execute('UPDATE diary_entries SET diary_date=?,event_end_date=? WHERE id=?',
                            (start,end,kwargs['entry_id']))
                con.execute('COMMIT')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE');searchmod.sync_one_fts(con,kwargs['entry_id']);con.execute('DELETE FROM diary_vectors WHERE entry_id=?',(kwargs['entry_id'],));con.execute('COMMIT')
        return result

    def edit_dates(self,*,entry_id,expected_revision,diary_date=None,event_end_date=None,
                   actor='winefox',surface='terminal'):
        from .service import DiaryError,DiaryConflict,now_utc
        self._auth(actor,surface)
        if type(expected_revision) is not int or expected_revision<1:raise DiaryError('必须提供有效版本号')
        if diary_date is None and event_end_date is None:raise DiaryError('请指定要修改的事件日期')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=self._row(con,entry_id)
            if row['revision']!=expected_revision:raise DiaryConflict('日记版本发生变化，请重新查看')
            if row['status']!='active':raise DiaryError('请先恢复日记再修改日期')
            start=self._date(diary_date) if diary_date is not None else row['diary_date']
            end=self._date(event_end_date) if event_end_date is not None else row['event_end_date']
            if end and (not start or end<start):raise DiaryError('结束日期不能早于开始日期')
            if start==row['diary_date'] and end==row['event_end_date']:
                raise DiaryError('事件日期没有变化')
            rev=row['revision']+1;ts=now_utc()
            con.execute('UPDATE diary_entries SET diary_date=?,event_end_date=?,revision=?,updated_at=? WHERE id=?',
                        (start,end,rev,ts,entry_id))
            con.execute('INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action) VALUES(?,?,?,?,?,?)',
                        (entry_id,rev,row['title'],row['body'],ts,'edit_dates'))
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation='edit_dates',
                        details={'event_date_changed':True})
            con.execute('DELETE FROM diary_vectors WHERE entry_id=?',(entry_id,))
            con.execute('COMMIT')
        return {'entry_id':entry_id,'revision':rev,'diary_date':start,
                'event_end_date':end,'created_at':row['created_at'],'updated_at':ts}

    def _trash_change(self,*,action,entry_id,expected_revision,actor='winefox',surface='terminal',**extra):
        from .service import DiaryError,DiaryConflict,now_utc
        self._auth(actor,surface)
        if extra or type(expected_revision) is not int or expected_revision<1:raise DiaryError('需要有效版本号，不允许其他参数')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=self._row(con,entry_id)
            if row['revision']!=expected_revision:raise DiaryConflict('版本发生变化，请重新阅读')
            if action=='trash' and row['status'] not in ('active','shelved'):raise DiaryError('此页已经在回收站')
            if action=='restore_trash' and row['status']!='trashed':raise DiaryError('此页不在回收站')
            status='trashed' if action=='trash' else 'active';revision=row['revision']+1;ts=now_utc()
            con.execute('UPDATE diary_entries SET status=?,revision=?,updated_at=? WHERE id=?',(status,revision,ts,entry_id))
            con.execute('''INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action)
                       VALUES(?,?,?,?,?,?)''',(entry_id,revision,row['title'],row['body'],ts,action))
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation=action)
            searchmod.sync_one_fts(con,entry_id)
            con.execute('DELETE FROM diary_vectors WHERE entry_id=?',(entry_id,))
            con.execute('COMMIT')
        return {'entry_id':entry_id,'revision':revision,'status':status,'updated_at':ts,'reversible':True}

    def index(self,*,actor='winefox',surface='terminal',limit=10,offset=0,status='active'):
        if status not in ('active','shelved','trashed','all'):
            from .service import DiaryError
            raise DiaryError('不支持的状态')
        return super().index(actor=actor,surface=surface,limit=limit,offset=offset,status=status)

    def read(self,entry_id,*,actor='winefox',surface='terminal'):
        result=super().read(entry_id,actor=actor,surface=surface)
        cfg=self.config['reading'];count_before=cfg['neighbor_pages_before'];count_after=cfg['neighbor_pages_after']
        if not count_before and not count_after:
            result['neighbors']={'before':[],'after':[]};return result
        # Order by *writing time*, not event date. Tie-break using id.
        page=result['page']
        with self._db() as con:
            this_rowid=con.execute('SELECT rowid FROM diary_entries WHERE id=?',(page['id'],)).fetchone()[0]
            key=(page['created_at'],this_rowid)
            def select(op,descending,limit):
                if not limit:return []
                sql=f'''SELECT id,title,diary_date,event_end_date,created_at,status,
                    substr(body,1,?) as preview FROM diary_entries
                    WHERE status!='trashed' AND (created_at,rowid) {op} (?,?)
                    ORDER BY created_at {descending}, rowid {descending} LIMIT ?'''
                rows=[dict(x) for x in con.execute(sql,(cfg['neighbor_preview_chars'],*key,limit))]
                return list(reversed(rows)) if op=='<' else rows
            result['neighbors']={'before':select('<','DESC',count_before),
                                 'after':select('>','ASC',count_after)}
        result['last_search']=self.last_search()
        result['notice']+=' 前后页仅展示目录预览，没有自动打开其完整正文。'
        return result

    def reindex(self,*,actor='owner',surface='owner-cli',max_pages=100):
        from .service import DiaryError
        self._auth(actor,surface)
        max_pages=self._pagination(max_pages,1,1000,'max_pages')
        cfg={**self.config['search'],'semantic_sync_max_pages':max_pages}
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            try:
                count=con.execute("SELECT count(*) FROM diary_entries WHERE status='active'").fetchone()[0]
                if not count:
                    meta={'model':cfg['embedding_model'],'indexed_pages':0,
                          'total_active_pages':0,'index_incomplete':False}
                else:
                    _,_,meta=searchmod.semantic(con,'日记',cfg,encoder=self._encoder_override)
                self._audit(con,entry_id=None,actor=actor,surface=surface,operation='reindex',
                            details={'max_pages':max_pages,'indexed_pages':meta['indexed_pages']})
                con.execute('COMMIT')
            except Exception:
                con.execute('ROLLBACK');raise
        return {'index':meta,'note':'只重建语义派生索引，不修改日记正文/版本/访问记录。'}

    def last_search(self):
        with self._db() as con:return self._last_search(con)

    def revisions(self,entry_id,*,actor='winefox',surface='terminal',limit=10):
        # Reading historical bodies is logged separately, but is not a 'page open'.
        return super().revisions(entry_id,actor=actor,surface=surface,limit=limit)

    def delete_context(self,entry_id,*,actor='winefox',surface='terminal'):
        from .service import now_utc
        self._auth(actor,surface)
        cfg=self.config['deletion'];lim=cfg['preview_revision_count'];span=cfg['preview_neighbor_days']
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=dict(self._row(con,entry_id))
            revisions=[dict(r) for r in con.execute('''SELECT revision,title,body,saved_at,action
             FROM diary_revisions WHERE entry_id=? ORDER BY revision DESC LIMIT ?''',(entry_id,lim))]
            context=[dict(r) for r in con.execute('''SELECT id,title,diary_date,created_at,
              substr(body,1,150) AS preview FROM diary_entries WHERE id!=? AND status!='trashed'
              AND abs(julianday(created_at)-julianday(?))<=? ORDER BY created_at LIMIT 20''',
                  (entry_id,row['created_at'],span))]
            history=[dict(r) for r in con.execute("SELECT occurred_at,operation,details FROM diary_access_log WHERE entry_id=? AND operation IN ('edit','shelve','restore','trash','restore_trash') ORDER BY event_id DESC LIMIT 8",(entry_id,))]
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation='delete_preview')
            con.execute('COMMIT')
        return {'page':row,'recent_revisions':revisions,'nearby_written_days':context,
                'prior_actions':history,'linked_evidence':'保留原始日记；可以继续查阅历史记忆',
                'choices':['keep','shelve','trash'],'reason_required':False,
                'notice':'删除前回顾已被记录，但不记作普通 open。移入回收站可反悔；尚未提供永久删除。'}

    def search(self,query,*,actor='winefox',surface='terminal',limit=10,offset=0,
               date_start=None,date_end=None,date_field='event',audit=True,local_only=False):
        from .service import _small,now_utc,DiaryError
        self._auth(actor,surface)
        query=_small(query,'检索词',120)
        limit=self._pagination(limit,1,30,'limit');offset=self._pagination(offset,0,1000000,'offset')
        if date_field not in ('event','written'):
            raise DiaryError('date_field 只能是 event 或 written')
        start=self._date(date_start) if date_start else None
        end=self._date(date_end) if date_end else None
        if start and end and start>end:raise DiaryError('日期范围上下限顺序错误')
        cfg=dict(self.config['search']);warning=None;semantic_info=None;match={}
        if local_only:cfg['allow_model_download']=False
        mode=cfg['mode']
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            try:
                keywords=searchmod.lexical(con,query,max(100,limit+offset),self.fts_mode)
                vector_ids=[]
                if mode in ('hybrid','semantic'):
                    try:
                        vector_ids,match,semantic_info=searchmod.semantic(con,query,cfg,encoder=self._encoder_override)
                    except (RuntimeError,ImportError,OSError) as exc:
                        warning=str(exc)
                if mode=='semantic' and vector_ids:
                    selected=vector_ids
                elif mode=='hybrid' and vector_ids:
                    selected=searchmod.fusion(keywords,vector_ids,k=cfg['rrf_k'])
                else:selected=keywords
                # Preserve result order; apply the event/writing date filter before paging.
                # Writing dates are converted to the configured Beijing timezone.
                if start or end:
                    from .events import timezone_for
                    zone=timezone_for('Asia/Shanghai')
                    filtered=[]
                    for key in selected:
                        meta=con.execute('SELECT diary_date,event_end_date,created_at FROM diary_entries WHERE id=?',(key,)).fetchone()
                        if not meta:continue
                        if date_field=='event':
                            a=meta['diary_date'];b=meta['event_end_date'] or a
                        else:
                            a=datetime.fromisoformat(meta['created_at']).astimezone(zone).date().isoformat();b=a
                        if a and (not start or b>=start) and (not end or a<=end):filtered.append(key)
                    selected=filtered
                ids=selected[offset:offset+limit]
                results=[]
                for i in ids:
                    row=con.execute('''SELECT id,title,diary_date,event_end_date,created_at,
                               revision,status,substr(body,1,110) AS preview FROM diary_entries WHERE id=? AND status='active' ''',(i,)).fetchone()
                    if row:
                        r=dict(row);r['matched_excerpt']=match.get(i)
                        results.append(r)
                previous=self._last_search(con)
                if audit:self._audit(con,entry_id=None,actor=actor,surface=surface,operation='search',
                            details={'query_length':len(query),'result_count':len(selected),'mode':mode})
                con.execute('COMMIT')
            except Exception:
                con.execute('ROLLBACK');raise
        return {'hits':results,'total':len(selected),'offset':offset,'last_search':previous,
                'current_access':{'at':now_utc(),'actor':actor,'surface':surface,'operation':'search'},
                'semantic':semantic_info,'warning':warning,
                'candidate_pool_may_be_incomplete':len(keywords)>=max(100,limit+offset) or bool(semantic_info and semantic_info['index_incomplete']),
                'notice':'search 不算打开正文。只有 page 才记作 open；候选页目录可以继续展开。'}

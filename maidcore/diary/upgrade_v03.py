"""WineFox Diary v0.3: unfinished entries, low-noise writing context.

Two orthogonal axes:
  status = active/shelved/trashed (visibility)
  writing_state = draft/finished (completeness)
All existing v0.2 entries migrate to 'finished'. Never rewrite their bodies.
"""
from __future__ import annotations

from datetime import datetime
import re
import uuid

from . import search as searchmod
from .service import DiaryError, DiaryConflict, _small, now_utc


class DiaryV03Mixin:
    def _init(self):
        super()._init()
        with self._db() as con:
            columns={r['name'] for r in con.execute('PRAGMA table_info(diary_entries)')}
            if 'writing_state' not in columns:
                con.execute('''ALTER TABLE diary_entries ADD COLUMN writing_state TEXT
                    NOT NULL DEFAULT 'finished' CHECK(writing_state IN ('draft','finished'))''')
            con.execute('''CREATE INDEX IF NOT EXISTS diary_draft_created
                        ON diary_entries(writing_state,status,created_at)''')

    @staticmethod
    def _writing_state(value):
        if value not in ('draft','finished'):
            raise DiaryError('写作状态只能为 draft 或 finished；与暂存/回收站状态无关')
        return value

    def create(self, *, title='', body, diary_date=None, event_end_date=None,
               writing_state='finished', actor='winefox', surface='terminal', request_id=None):
        """Single SQLite transaction: insert text + draft state + audit + FTS."""
        self._auth(actor,surface)
        writing_state=self._writing_state(writing_state)
        title=_small(title,'标题',160,allow_empty=True)
        body=_small(body,'正文',30000)
        start=self._date(diary_date)
        end=self._date(event_end_date)
        if end and (not start or end<start):
            raise DiaryError('事件结束日期不能早于开始日期')
        if request_id is not None and (not isinstance(request_id,str) or
                 not re.fullmatch(r'[a-zA-Z0-9_-]{1,120}',request_id)):
            raise DiaryError('幂等 ID 无效')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            if request_id:
                prior=con.execute('SELECT operation,entry_id FROM diary_idempotency WHERE request_id=?',
                                  (request_id,)).fetchone()
                if prior:
                    if prior['operation']!='create':raise DiaryConflict('幂等 ID 已用于其他操作')
                    existing=self._row(con,prior['entry_id'])
                    con.execute('COMMIT')
                    return {'entry_id':existing['id'],'revision':existing['revision'],
                            'writing_state':existing['writing_state'],
                            'created_at':existing['created_at'],'already_written':True}
            eid='diary_'+uuid.uuid4().hex[:24]
            ts=now_utc()
            con.execute('''INSERT INTO diary_entries
             (id,title,body,diary_date,event_end_date,created_at,updated_at,revision,status,writing_state)
             VALUES(?,?,?,?,?,?,?,1,'active',?)''',
             (eid,title,body,start,end,ts,ts,writing_state))
            con.execute('''INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action)
             VALUES(?,?,?,?,?,'create')''',(eid,1,title,body,ts))
            if request_id:
                con.execute('INSERT INTO diary_idempotency VALUES(?,?,?,?)',
                            (request_id,'create',eid,ts))
            self._audit(con,entry_id=eid,actor=actor,surface=surface,operation='create',
                        details={'writing_state':writing_state})
            searchmod.sync_one_fts(con,eid)
            con.execute('COMMIT')
        return {'entry_id':eid,'revision':1,'writing_state':writing_state,
                'created_at':ts,'already_written':False}

    def writing_context(self, *, actor='winefox',surface='terminal',draft_limit=5,audit=True):
        """Metadata only. Not a page-open or full-body read."""
        self._auth(actor,surface)
        limit=self._pagination(draft_limit,1,20,'draft_limit')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            last=con.execute('''SELECT id,title,created_at,updated_at,writing_state
              FROM diary_entries WHERE status='active'
              ORDER BY created_at DESC,rowid DESC LIMIT 1''').fetchone()
            drafts=con.execute('''SELECT id,title,created_at,updated_at,revision,diary_date
              FROM diary_entries WHERE status='active' AND writing_state='draft'
              ORDER BY updated_at DESC,rowid DESC LIMIT ?''',(limit,)).fetchall()
            total=con.execute("SELECT count(*) FROM diary_entries WHERE status='active' AND writing_state='draft'").fetchone()[0]
            if audit:
                self._audit(con,entry_id=None,actor=actor,surface=surface,
                            operation='writing_context',details={'draft_limit':limit})
            con.execute('COMMIT')
        return {'last_written':dict(last) if last else None,
                'unfinished_pages':[dict(x) for x in drafts],
                'unfinished_total':total,
                'notice':'上一页时间是最近创建的可见日记的写作时间，不是事件发生或最近编辑时间；没有打开任何正文。'}

    def continue_draft(self, *,entry_id,body,expected_revision,join_mode='newline',actor='winefox',surface='terminal'):
        """Append exactly once under optimistic revision guard."""
        self._auth(actor,surface)
        addition=_small(body,'续写正文',30000)
        if join_mode not in ('newline','direct'):
            raise DiaryError('续写连接方式只能是 newline 或 direct')
        if type(expected_revision) is not int or expected_revision<1:raise DiaryError('需要当前版本号')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=self._row(con,entry_id)
            if row['revision']!=expected_revision:
                raise DiaryConflict('日记已被修改，请先重新打开再续写')
            if row['status']!='active' or row['writing_state']!='draft':
                raise DiaryError('只能续写正常显示的未完成日记；暂存或回收站中的页面需先恢复')
            separator='' if join_mode=='direct' or row['body'].endswith(('\n','\r')) else '\n'
            new_body=row['body']+separator+addition
            if len(new_body)>30000:raise DiaryError('续写后正文超过 30000 字符限制')
            rev=row['revision']+1;ts=now_utc()
            con.execute('''UPDATE diary_entries SET body=?,revision=?,updated_at=? WHERE id=?''',
                        (new_body,rev,ts,entry_id))
            con.execute('''INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action)
                        VALUES(?,?,?,?,?,'continue_draft')''',(entry_id,rev,row['title'],new_body,ts))
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,
                        operation='continue_draft',details={'append_chars':len(addition)})
            searchmod.sync_one_fts(con,entry_id)
            con.execute('DELETE FROM diary_vectors WHERE entry_id=?',(entry_id,))
            con.execute('COMMIT')
        return {'entry_id':entry_id,'revision':rev,'writing_state':'draft','updated_at':ts,
                'added_chars':len(addition),'note':'只追加，不自动把未完成日记标为已完成。'}

    def change_writing_state(self, *,entry_id,action,expected_revision,
                             actor='winefox',surface='terminal'):
        self._auth(actor,surface)
        targets={'finish_draft':('draft','finished'),
                 'mark_draft':('finished','draft')}
        if action not in targets:raise DiaryError('未知写作状态操作')
        before,after=targets[action]
        if type(expected_revision) is not int or expected_revision<1:raise DiaryError('需要当前版本号')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=self._row(con,entry_id)
            if row['revision']!=expected_revision:raise DiaryConflict('日记已更新，请重新查看版本')
            if row['status']!='active':raise DiaryError('请先从暂存或回收站恢复日记')
            if row['writing_state']!=before:raise DiaryError('日记当前写作状态与操作不匹配')
            ts=now_utc();rev=row['revision']+1
            con.execute('''UPDATE diary_entries SET writing_state=?,revision=?,updated_at=? WHERE id=?''',
                        (after,rev,ts,entry_id))
            con.execute('''INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action)
                        VALUES(?,?,?,?,?,?)''',(entry_id,rev,row['title'],row['body'],ts,action))
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation=action)
            con.execute('COMMIT')
        return {'entry_id':entry_id,'revision':rev,'writing_state':after,'updated_at':ts}

    def _with_writing_states(self, result, key):
        """Annotate lightweight index/search candidates without opening their bodies."""
        items=result.get(key,[])
        if not items:return result
        ids=[p['id'] for p in items]
        with self._db() as con:
            marks=','.join('?' for _ in ids)
            states=dict(con.execute(f'SELECT id,writing_state FROM diary_entries WHERE id IN ({marks})',ids))
        for item in items:item['writing_state']=states.get(item['id'],'finished')
        return result

    def index(self, **kwargs):
        return self._with_writing_states(super().index(**kwargs),'pages')

    def search(self, query, **kwargs):
        return self._with_writing_states(super().search(query,**kwargs),'hits')

    def drafts(self,*,actor='winefox',surface='terminal',limit=10,offset=0):
        """Find resumable pages without opening their bodies."""
        self._auth(actor,surface)
        limit=self._pagination(limit,1,30,'limit');offset=self._pagination(offset,0,1000000,'offset')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            total=con.execute("SELECT count(*) FROM diary_entries WHERE status='active' AND writing_state='draft'").fetchone()[0]
            rows=con.execute('''SELECT id,title,diary_date,created_at,updated_at,revision,
                    writing_state,substr(body,1,90) AS preview FROM diary_entries
                    WHERE status='active' AND writing_state='draft'
                    ORDER BY updated_at DESC,rowid DESC LIMIT ? OFFSET ?''',(limit,offset)).fetchall()
            self._audit(con,entry_id=None,actor=actor,surface=surface,
                        operation='drafts_index',details={'limit':limit,'offset':offset})
            con.execute('COMMIT')
        return {'pages':[dict(r) for r in rows],'total':total,'offset':offset,
                'notice':'只列出未写完的页面预览，不算打开正文。'}

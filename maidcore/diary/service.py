"""SQLite notebook: independent content, revisions, shelving, access audit.

No external calls, no Persona changes, no logging of diary body. Tool call
authorization is enforced by caller, never by model-supplied `actor` fields.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import sqlite3
import uuid


class DiaryError(ValueError):
    pass


class DiaryConflict(DiaryError):
    pass


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _time(value: str) -> str:
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError('naive')
        return instant.astimezone(timezone.utc).isoformat(timespec='seconds')
    except (TypeError, ValueError, AttributeError):
        raise DiaryError('时间必须是带时区的 ISO 8601 格式') from None


def _small(text: str, label: str, maximum: int, *, allow_empty=False) -> str:
    if not isinstance(text, str) or len(text) > maximum or (not allow_empty and not text.strip()):
        raise DiaryError(f'{label} 必须是 1～{maximum} 字符的文本')
    return text.strip()


class DiaryService:
    """Private notebook. The owner CLI is an audited reader; it does not masquerade as WineFox."""

    def __init__(self, data_root: str | Path):
        root = Path(data_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / 'diary' / 'diary.db'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path, timeout=12, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('PRAGMA busy_timeout=12000')
        try:
            yield con
        finally:
            con.close()

    def _init(self):
        with self._db() as con:
            con.execute('PRAGMA journal_mode=WAL')
            con.executescript('''
              CREATE TABLE IF NOT EXISTS diary_entries (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
                diary_date TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active'
                  CHECK(status IN ('active','shelved'))
              );
              CREATE TABLE IF NOT EXISTS diary_revisions (
                entry_id TEXT NOT NULL, revision INTEGER NOT NULL,
                title TEXT NOT NULL, body TEXT NOT NULL, saved_at TEXT NOT NULL,
                action TEXT NOT NULL, PRIMARY KEY(entry_id, revision),
                FOREIGN KEY(entry_id) REFERENCES diary_entries(id) ON DELETE CASCADE
              );
              CREATE TABLE IF NOT EXISTS diary_access_log (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT,
                occurred_at TEXT NOT NULL, actor TEXT NOT NULL, surface TEXT NOT NULL,
                operation TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}'
              );
              CREATE INDEX IF NOT EXISTS diary_access_entry ON diary_access_log(entry_id,event_id);
              CREATE INDEX IF NOT EXISTS diary_created ON diary_entries(created_at);
              CREATE TABLE IF NOT EXISTS diary_idempotency (
                request_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                entry_id TEXT NOT NULL, created_at TEXT NOT NULL
              );
              CREATE TABLE IF NOT EXISTS diary_daily_runs (
                local_day TEXT PRIMARY KEY, run_id TEXT NOT NULL, start_utc TEXT NOT NULL,
                end_utc TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL, ended_at TEXT,
                decision TEXT, new_entries INTEGER DEFAULT 0, error_type TEXT
              );
            ''')

    @staticmethod
    def _auth(actor: str, surface: str):
        # These arguments are server-side fixed values, not parameters in model tools.
        if actor not in ('winefox', 'owner'):
            raise DiaryError('不受信任的日记操作身份')
        if surface not in ('terminal', 'daily', 'owner-cli', 'dsh-private', 'qq-owner'):
            raise DiaryError('不受信任的日记访问入口')
        if actor == 'owner' and surface != 'owner-cli':
            raise DiaryError('主人访问只能通过认证的管理入口登记')
        if actor == 'winefox' and surface == 'owner-cli':
            raise DiaryError('管理入口不能冒充酒狐')

    def _audit(self, con, *, entry_id: str | None, actor: str, surface: str, operation: str, details=None):
        self._auth(actor, surface)
        con.execute('''INSERT INTO diary_access_log(entry_id,occurred_at,actor,surface,operation,details)
                    VALUES(?,?,?,?,?,?)''', (entry_id, now_utc(), actor, surface, operation,
                                             json.dumps(details or {}, ensure_ascii=False)))

    def _last_open(self, con, entry_id: str | None = None):
        # Page history tracks actual open/revisions; book history also tracks index/search.
        if entry_id is not None:
            result = con.execute('''SELECT occurred_at,actor,surface,operation,entry_id
                       FROM diary_access_log WHERE entry_id=? AND operation IN ('open','revisions')
                       ORDER BY event_id DESC LIMIT 1''', (entry_id,)).fetchone()
        else:
            result = con.execute('''SELECT occurred_at,actor,surface,operation,entry_id
                       FROM diary_access_log WHERE operation IN ('open','revisions','index','search')
                       ORDER BY event_id DESC LIMIT 1''').fetchone()
        return dict(result) if result else None

    def _row(self, con, entry_id):
        if not isinstance(entry_id, str) or not re.fullmatch(r'diary_[a-f0-9]{24}', entry_id):
            raise DiaryError('日记 ID 格式错误')
        row = con.execute('SELECT * FROM diary_entries WHERE id=?', (entry_id,)).fetchone()
        if row is None:
            raise DiaryError('没有找到指定日记')
        return row

    def create(self, *, title='', body: str, diary_date: str | None = None,
               actor='winefox', surface='terminal', request_id=None):
        self._auth(actor, surface)
        title = _small(title, '标题', 160, allow_empty=True)
        body = _small(body, '正文', 30000)
        if diary_date:
            try:
                if datetime.fromisoformat(diary_date).date().isoformat() != diary_date:
                    raise ValueError('invalid')
            except (ValueError, TypeError):
                raise DiaryError('日记日期请使用 YYYY-MM-DD') from None
        if request_id is not None and not re.fullmatch(r'[a-zA-Z0-9_-]{1,120}', request_id):
            raise DiaryError('幂等 ID 无效')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            if request_id:
                prior = con.execute('SELECT * FROM diary_idempotency WHERE request_id=?', (request_id,)).fetchone()
                if prior:
                    if prior['operation'] != 'create':
                        raise DiaryConflict('幂等 ID 已用于其他操作')
                    con.execute('COMMIT')
                    return {'entry_id':prior['entry_id'], 'already_written':True}
            entry_id='diary_'+uuid.uuid4().hex[:24]
            ts=now_utc()
            con.execute('''INSERT INTO diary_entries
                       (id,title,body,diary_date,created_at,updated_at,revision,status)
                       VALUES(?,?,?,?,?,?,1,'active')''', (entry_id,title,body,diary_date,ts,ts))
            con.execute('''INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action)
                           VALUES(?,?,?,?,?,'create')''', (entry_id,1,title,body,ts))
            if request_id:
                con.execute('INSERT INTO diary_idempotency VALUES(?,?,?,?)', (request_id,'create',entry_id,ts))
            self._audit(con, entry_id=entry_id, actor=actor, surface=surface, operation='create')
            con.execute('COMMIT')
        return {'entry_id':entry_id,'revision':1,'created_at':ts,'already_written':False}

    def change(self, *, entry_id: str, action: str, expected_revision: int,
               title=None, body=None, actor='winefox', surface='terminal'):
        self._auth(actor, surface)
        if action not in ('edit','shelve','restore'):
            raise DiaryError('不支持的日记修改操作')
        if type(expected_revision) is not int or expected_revision <= 0:
            raise DiaryError('必须提供有效的当前版本号')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=self._row(con,entry_id)
            if row['revision'] != expected_revision:
                raise DiaryConflict(f'日记已变更，目前版本为 {row["revision"]}，请重新翻阅再修改')
            if action == 'edit':
                if row['status'] != 'active':raise DiaryError('请先恢复暂存日记再修改')
                new_title=row['title'] if title is None else _small(title,'标题',160,allow_empty=True)
                new_body=row['body'] if body is None else _small(body,'正文',30000)
                if new_title == row['title'] and new_body == row['body']:
                    raise DiaryError('修改内容与原版相同')
                status='active'
            elif action == 'shelve':
                if row['status'] != 'active': raise DiaryError('这页已经暂存')
                status='shelved'; new_title=row['title']; new_body=row['body']
            else:
                if row['status'] != 'shelved':raise DiaryError('这页尚未暂存')
                status='active';new_title=row['title'];new_body=row['body']
            rev=row['revision']+1;ts=now_utc()
            con.execute('''UPDATE diary_entries SET title=?,body=?,status=?,revision=?,updated_at=? WHERE id=?''',
                        (new_title,new_body,status,rev,ts,entry_id))
            con.execute('''INSERT INTO diary_revisions(entry_id,revision,title,body,saved_at,action)
                           VALUES(?,?,?,?,?,?)''',(entry_id,rev,new_title,new_body,ts,action))
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation=action)
            con.execute('COMMIT')
            return {'entry_id':entry_id,'revision':rev,'status':status,'updated_at':ts}

    def index(self, *, actor='winefox',surface='terminal',limit=10,offset=0,status='active'):
        self._auth(actor, surface)
        if status not in ('active','shelved','trashed','all'):raise DiaryError('日记状态不合法')
        limit = self._pagination(limit,1,30,'limit');offset=self._pagination(offset,0,1000000,'offset')
        clause = '' if status=='all' else 'WHERE status=?'
        binds = () if status=='all' else (status,)
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            total=con.execute(f'SELECT count(*) FROM diary_entries {clause}',binds).fetchone()[0]
            rows=con.execute(f'''SELECT id,title,diary_date,created_at,updated_at,revision,status,
                          substr(body,1,90) AS preview FROM diary_entries {clause}
                          ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?''', (*binds,limit,offset)).fetchall()
            previous=self._last_open(con)
            accessed_at=now_utc()
            self._audit(con, entry_id=None,actor=actor,surface=surface,operation='index',
                        details={'limit':limit,'offset':offset,'status':status})
            con.execute('COMMIT')
        return {'pages':[dict(x) for x in rows], 'total':total,'limit':limit,'offset':offset,
                'last_book_open':previous,'current_access':{'at':accessed_at,'actor':actor,'surface':surface},
                'notes':'目录为分页结果，不代表整本日记。'}

    @staticmethod
    def _pagination(v,minimum,maximum,label):
        if type(v) is not int or not minimum<=v<=maximum:raise DiaryError(f'{label} 应在 {minimum}～{maximum} 范围内')
        return v

    def read(self, entry_id: str, *, actor='winefox',surface='terminal'):
        self._auth(actor, surface)
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=dict(self._row(con,entry_id))
            last_page=self._last_open(con,entry_id)
            last_book=self._last_open(con)
            opened_at=now_utc()
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation='open')
            con.execute('COMMIT')
        return {'page':row,'last_page_open':last_page,'last_book_open':last_book,
                'current_open':{'at':opened_at,'actor':actor,'surface':surface},
                'notice':'上一次访问记录指本次打开前的一次；仅覆盖通过 Diary Service 的访问。'}

    def revisions(self, entry_id, *, actor='winefox',surface='terminal',limit=10):
        self._auth(actor,surface);limit=self._pagination(limit,1,20,'limit')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE');self._row(con,entry_id)
            old=self._last_open(con,entry_id)
            rows=con.execute('''SELECT revision,title,body,saved_at,action FROM diary_revisions
                              WHERE entry_id=? ORDER BY revision DESC LIMIT ?''',(entry_id,limit)).fetchall()
            self._audit(con,entry_id=entry_id,actor=actor,surface=surface,operation='revisions')
            con.execute('COMMIT')
        return {'entry_id':entry_id,'revisions':[dict(x) for x in rows], 'last_page_open':old}

    def search(self, query: str, *, actor='winefox',surface='terminal',limit=10,offset=0):
        self._auth(actor,surface)
        query=_small(query,'检索词',120)
        limit=self._pagination(limit,1,30,'limit');offset=self._pagination(offset,0,1000000,'offset')
        # Lexical search deliberately does not claim semantic vector coverage.
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            rows=con.execute('''SELECT id,title,diary_date,created_at,revision,
                substr(body,1,110) AS preview, body FROM diary_entries
                WHERE status='active' ORDER BY created_at DESC''').fetchall()
            matches=[{k:row[k] for k in row.keys() if k!='body'} for row in rows
                     if query.casefold() in (row['title']+'\n'+row['body']).casefold()]
            previous=self._last_open(con)
            accessed_at=now_utc()
            self._audit(con,entry_id=None,actor=actor,surface=surface,operation='search',
                        details={'query_length':len(query),'result_count':len(matches)})
            con.execute('COMMIT')
        return {'hits':matches[offset:offset+limit],'total':len(matches),
                'last_book_open':previous,
                'current_access':{'at':accessed_at,'actor':actor,'surface':surface},
                'notice':'v0.1 为离线关键词匹配，尚非向量语义检索；分页结果未展示的日记仍然存在。'}

    def access_log(self, *, actor='winefox',surface='terminal',entry_id=None,limit=20):
        self._auth(actor,surface)
        limit=self._pagination(limit,1,50,'limit')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            if entry_id is not None:self._row(con,entry_id)
            where = 'WHERE entry_id=?' if entry_id else ''
            params = (entry_id,limit) if entry_id else (limit,)
            rows=con.execute('''SELECT event_id,entry_id,occurred_at,actor,surface,operation,details
                  FROM diary_access_log ''' + where +' ORDER BY event_id DESC LIMIT ?',params).fetchall()
            self._audit(con,entry_id=None,actor=actor,surface=surface,operation='access_log')
            con.execute('COMMIT')
        return {'events':[{**dict(r),'details':json.loads(r['details'])} for r in rows],
                'notice':'仅记录通过 Diary Service 的访问；本地文件被绕过服务直接读取时无法保证留痕。'}

    def daily_start(self, local_day: str, start_utc: str, end_utc: str):
        """Reserve one daily attempt; retry failed only, never duplicate a success."""
        _time(start_utc);_time(end_utc)
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', local_day):raise DiaryError('日期不合法')
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=con.execute('SELECT status FROM diary_daily_runs WHERE local_day=?',(local_day,)).fetchone()
            if row and row['status'] in ('running','success'):
                con.execute('COMMIT');return None
            if row and row['status']=='failed':
                # A failed LLM continuation may have already created a diary page.
                # Never rerun unattended and silently create duplicates.
                prior=con.execute('SELECT started_at FROM diary_daily_runs WHERE local_day=?',(local_day,)).fetchone()
                writes=con.execute('''SELECT COUNT(*) FROM diary_access_log
                         WHERE operation='create' AND surface='daily' AND occurred_at>=?''',
                         (prior['started_at'],)).fetchone()[0]
                if writes:
                    raise DiaryConflict('上次日记任务失败但已写入内容；请先查看日记目录，防止重复写入')
            run_id='run_'+uuid.uuid4().hex[:24];ts=now_utc()
            con.execute('''INSERT INTO diary_daily_runs(local_day,run_id,start_utc,end_utc,status,started_at)
                  VALUES(?,?,?,?,'running',?) ON CONFLICT(local_day) DO UPDATE SET
                  run_id=excluded.run_id,start_utc=excluded.start_utc,end_utc=excluded.end_utc,
                  status='running',started_at=excluded.started_at,ended_at=NULL,error_type=NULL,
                  decision=NULL,new_entries=0''',(local_day,run_id,start_utc,end_utc,ts))
            con.execute('COMMIT');return run_id

    def daily_done(self, run_id, *, success: bool, new_entries=0, decision='reviewed',error_type=None):
        with self._db() as con:
            con.execute('BEGIN IMMEDIATE')
            row=con.execute("SELECT status FROM diary_daily_runs WHERE run_id=?",(run_id,)).fetchone()
            if not row or row['status'] != 'running':raise DiaryConflict('日记任务不存在或已经结束')
            con.execute('''UPDATE diary_daily_runs SET status=?,ended_at=?,decision=?,new_entries=?,error_type=?
                           WHERE run_id=?''',('success' if success else 'failed',now_utc(),decision,
                           new_entries,error_type,run_id))
            con.execute('COMMIT')

    def daily_last_success_end(self):
        with self._db() as con:
            row=con.execute('''SELECT end_utc FROM diary_daily_runs WHERE status='success'
                           ORDER BY end_utc DESC LIMIT 1''').fetchone()
        return row[0] if row else None

    def daily_run_status(self):
        with self._db() as con:
            rows=con.execute('SELECT * FROM diary_daily_runs ORDER BY local_day DESC LIMIT 7').fetchall()
        return [dict(x) for x in rows]

# WineFox Diary v0.2: extends v0.1 without replacing the authoritative notebook.
from .upgrade import DiaryV02Mixin
class DiaryService(DiaryV02Mixin, DiaryService):
    pass

# WineFox Diary v0.3: unfinished pages are orthogonal to visibility/archiving.
from .upgrade_v03 import DiaryV03Mixin
class DiaryService(DiaryV03Mixin, DiaryService):
    pass

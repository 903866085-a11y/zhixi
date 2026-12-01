'''SQLite 访问层（W-01）：每次操作独立连接，线程安全；数据文件位于 mvp/data/。'''
import json
import os
import shutil
import sqlite3
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get('ZHIXI_DATA_DIR') or os.path.join(BASE_DIR, 'data')
UPLOAD_DIR = os.path.join(DATA_DIR, 'uploads')
DB_PATH = os.path.join(DATA_DIR, 'zhixi.db')
WRITE_LOCK = threading.RLock()

SCHEMA = '''
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, theme TEXT NOT NULL, created_at TEXT,
  state TEXT DEFAULT 'draft', message TEXT DEFAULT '', progress REAL DEFAULT 0,
  tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, cost_cny REAL DEFAULT 0,
  ocr_pages INTEGER DEFAULT 0, ocr_cost_cny REAL DEFAULT 0,
  completed_at TEXT DEFAULT '',
  topics_per_gap INTEGER DEFAULT 2, note TEXT DEFAULT '', llm_mode TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS papers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, filename TEXT, path TEXT,
  sha256 TEXT, size INTEGER DEFAULT 0, pages INTEGER DEFAULT 0, title TEXT DEFAULT '',
  authors TEXT DEFAULT '', year TEXT DEFAULT '', meta_source TEXT DEFAULT '', lang TEXT DEFAULT '',
  status TEXT DEFAULT 'pending', fail_reason TEXT DEFAULT '', fail_code TEXT DEFAULT '', dup_of INTEGER,
  card_status TEXT DEFAULT '', card_error TEXT DEFAULT '', card_batch INTEGER DEFAULT 0,
  ocr_pages TEXT DEFAULT '[]',
  title_norm TEXT DEFAULT '', parse_ms INTEGER DEFAULT 0, created_at TEXT);
CREATE INDEX IF NOT EXISTS idx_papers_order ON papers(order_id);
CREATE TABLE IF NOT EXISTS pages(
  paper_id INTEGER NOT NULL, page_no INTEGER NOT NULL, text TEXT, PRIMARY KEY(paper_id, page_no));
CREATE TABLE IF NOT EXISTS batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, stage TEXT NOT NULL, idx INTEGER NOT NULL,
  status TEXT DEFAULT 'pending', started_at TEXT, duration_ms INTEGER DEFAULT 0,
  error_code TEXT DEFAULT '', error_msg TEXT DEFAULT '', item_ids TEXT DEFAULT '[]',
  attempts INTEGER DEFAULT 0, UNIQUE(order_id, stage, idx));
CREATE TABLE IF NOT EXISTS cards(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, paper_id INTEGER NOT NULL,
  batch_id INTEGER, data TEXT, UNIQUE(order_id, paper_id));
CREATE TABLE IF NOT EXISTS gaps(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, batch_id INTEGER DEFAULT 0, seq INTEGER DEFAULT 0, type TEXT,
  description TEXT, grade TEXT DEFAULT '', confidence TEXT DEFAULT '', conf_why TEXT DEFAULT '',
  status TEXT DEFAULT 'candidate', evidence TEXT DEFAULT '[]', support TEXT DEFAULT '{}',
  drop_reason TEXT DEFAULT '', reject_reason TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_gaps_order ON gaps(order_id);
CREATE TABLE IF NOT EXISTS topics(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, gap_id INTEGER NOT NULL,
  idx INTEGER DEFAULT 0, title TEXT, rq TEXT, c5 TEXT, innovation TEXT, design TEXT,
  support TEXT DEFAULT '[]');
CREATE INDEX IF NOT EXISTS idx_topics_gap ON topics(gap_id);
'''


def now_str():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def _ensure_col(c, table, col, decl):
    cols = [r[1] for r in c.execute('PRAGMA table_info(%s)' % table).fetchall()]
    if col not in cols:
        c.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, col, decl))


def init():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    with WRITE_LOCK:
        c = conn()
        try:
            c.executescript(SCHEMA)
            for table, col, decl in (
                    ('gaps', 'reject_reason', "TEXT DEFAULT ''"),
                    ('orders', 'ocr_pages', 'INTEGER DEFAULT 0'),
                    ('orders', 'ocr_cost_cny', 'REAL DEFAULT 0'),
                    ('orders', 'completed_at', "TEXT DEFAULT ''"),
                    ('papers', 'fail_code', "TEXT DEFAULT ''"),
                    ('papers', 'card_status', "TEXT DEFAULT ''"),
                    ('papers', 'card_error', "TEXT DEFAULT ''"),
                    ('papers', 'card_batch', 'INTEGER DEFAULT 0'),
                    ('papers', 'ocr_pages', "TEXT DEFAULT '[]'")):
                _ensure_col(c, table, col, decl)
            c.commit()
        finally:
            c.close()


def query(sql, args=()):
    c = conn()
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()


def one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql, args=()):
    with WRITE_LOCK:
        c = conn()
        try:
            cur = c.execute(sql, args)
            c.commit()
            return cur.lastrowid
        finally:
            c.close()


def run_many(stmts):
    '''同一事务内执行多条 (sql, args)；任一失败整体回滚。'''
    with WRITE_LOCK:
        c = conn()
        try:
            for sql, args in stmts:
                c.execute(sql, args)
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()


def update(table, row_id, **fields):
    if not fields:
        return
    cols = ', '.join(k + '=?' for k in fields)
    execute('UPDATE ' + table + ' SET ' + cols + ' WHERE id=?', list(fields.values()) + [row_id])


def add_ocr_usage(order_id, pages, cost_cny):
    '''累计 OCR 页数与费用；cost_cny 同时计入订单总成本，供成本上限判断。'''
    if not order_id or pages <= 0:
        return
    execute('UPDATE orders SET ocr_pages=ocr_pages+?, ocr_cost_cny=ocr_cost_cny+?, '
            'cost_cny=cost_cny+? WHERE id=?', (int(pages), float(cost_cny), float(cost_cny), order_id))


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False)


def jload(text, default=None):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def get_setting(key, default=''):
    r = one('SELECT value FROM settings WHERE key=?', (key,))
    return r['value'] if r else default


def set_setting(key, value):
    execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))


def disk_free_mb(path=None):
    return shutil.disk_usage(path or DATA_DIR).free // (1024 * 1024)

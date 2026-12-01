#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 知隙 MVP 服务入口（W-01）
#
# 运行说明
#   启动（真实模型默认）：cd mvp/app && python3 server.py        默认 http://127.0.0.1:8765
#   离线确定性演示：      LLM_MODE=mock python3 server.py
#   真实模型：            LLM_MODE=real LLM_BASE_URL=https://api.deepseek.com LLM_API_KEY=... LLM_MODEL=deepseek-chat python3 server.py
#                         （Base URL / Key / 模型名也可在页面「设置」里保存，页面设置优先于环境变量；不校验 sk- 前缀）
#   其他环境变量：ZHIXI_HOST、ZHIXI_PORT、ZHIXI_DATA_DIR、COST_LIMIT_CNY（默认 5）、
#                 PRICE_IN_PER_M / PRICE_OUT_PER_M（每百万 token 价格，单位 元）、PDF_FONT_PATH（导出 PDF 的中文 TTF 字体路径）
#                 BATCH_CARDS（摘要卡每批篇数，默认 10）、CARDS_MAX_TOKENS（摘要卡单次输出上限，默认 8000）
#   扫描件 OCR：默认开启，调用 DeepSeek POST /v1/tools/ocr（按页计费）；OCR_ENABLED=0 关闭，
#                 OCR_TIMEOUT_S（默认 200）、USD_CNY（默认 7.2）可调；页面「设置」中的开关优先。
#   依赖（均已安装）：Python 3.10、pypdfium2、pdfminer.six、requests、python-docx、reportlab；其余仅用标准库
#   数据：mvp/data/（SQLite 与上传文件，不提交）；静态前端：mvp/static/index.html
import difflib
import hashlib
import json
import mimetypes
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import db
import exporter
import llm
import pdf_parser
import pipeline
import topics as topics_mod

STATIC_DIR = os.path.join(db.BASE_DIR, 'static')
MAX_PAPERS = int(os.environ.get('MAX_PAPERS', '200'))
MAX_FILE_MB = int(os.environ.get('MAX_FILE_MB', '50'))
MAX_PAGES = int(os.environ.get('MAX_PAGES', '300'))
THEME_MAX = 500
HOST = os.environ.get('ZHIXI_HOST', '127.0.0.1')
PORT = int(os.environ.get('ZHIXI_PORT', '8765'))
ROUTES = []


class Raw:
    '''非 JSON 响应（文件下载等）。'''

    def __init__(self, data, ctype='application/octet-stream', filename=None, status=200):
        self.data, self.ctype, self.filename, self.status = data, ctype, filename, status


class ApiError(Exception):
    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def route(method, pattern):
    rx = re.compile('^' + pattern + '$')

    def deco(fn):
        ROUTES.append((method, rx, fn))
        return fn
    return deco


class Req:
    def __init__(self, handler, match, query):
        self.h, self.m, self.q = handler, match, query

    @property
    def headers(self):
        return self.h.headers

    def length(self):
        return len(getattr(self.h, '_body', b'') or b'')

    def body(self):
        return getattr(self.h, '_body', b'') or b''

    def json(self):
        raw = self.body()
        try:
            return json.loads(raw.decode('utf-8')) if raw else {}
        except ValueError:
            raise ApiError(400, 'bad_json', '请求体不是有效的 JSON')

    def arg(self, key, default=None):
        v = self.q.get(key)
        return v[0] if v else default


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'ZhixiMVP/0.1'

    def log_message(self, fmt, *args):
        sys.stderr.write('[%s] %s\n' % (db.now_str(), fmt % args))

    def _send(self, status, data, ctype, extra=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _send_json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def _send_result(self, res):
        if isinstance(res, Raw):
            extra = {}
            if res.filename:
                extra['Content-Disposition'] = "attachment; filename*=UTF-8''" + quote(res.filename)
            self._send(res.status, res.data, res.ctype, extra)
        elif isinstance(res, tuple):
            self._send_json(res[0], res[1])
        else:
            self._send_json(res)

    def _static(self, path):
        rel = 'index.html' if path in ('', '/') else unquote(path).lstrip('/')
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full.startswith(STATIC_DIR) or not os.path.isfile(full):
            return self._send(404, '404 Not Found'.encode('utf-8'), 'text/plain; charset=utf-8')
        ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        if ctype.startswith('text/') or ctype in ('application/javascript', 'application/json'):
            ctype += '; charset=utf-8'
        with open(full, 'rb') as f:
            self._send(200, f.read(), ctype)

    def _dispatch(self):
        u = urlparse(self.path)
        query = parse_qs(u.query)
        method = 'GET' if self.command == 'HEAD' else self.command
        if not u.path.startswith('/api/'):
            return self._static(u.path)
        self._body = b''
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if self.command in ('POST', 'PUT', 'PATCH', 'DELETE') and n > 0:
                if n > 64 * 1024 * 1024:
                    self.close_connection = True
                    raise ApiError(413, 'body_too_large', '请求体过大（上限 64MB）')
                self._body = self.rfile.read(n)
            for m, rx, fn in ROUTES:
                mt = rx.match(u.path) if m == method else None
                if mt:
                    return self._send_result(fn(Req(self, mt, query)))
            raise ApiError(404, 'not_found', '接口不存在')
        except ApiError as e:
            if method in ('POST', 'PUT', 'PATCH', 'DELETE'):
                self.close_connection = True
            body = {'ok': False, 'code': e.code, 'message': e.message}
            body.update(e.extra)
            self._send_json(body, e.status)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:
            traceback.print_exc()
            self.close_connection = True
            self._send_json({'ok': False, 'code': 'internal', 'message': '服务内部错误：' + str(e)}, 500)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _dispatch


@route('GET', '/api/health')
def api_health(req):
    return {'ok': True, 'status': 'OK', 'time': db.now_str(), 'disk_free_mb': db.disk_free_mb()}


# ==== SECTION: helpers ====

def _valid_theme(text):
    t = (text or '').strip()
    if not t:
        raise ApiError(400, 'theme_required', '请填写研究主题')
    if len(t) > THEME_MAX:
        raise ApiError(400, 'theme_too_long', '研究主题不能超过 %d 字（当前 %d 字）' % (THEME_MAX, len(t)))
    if not re.search(r'[0-9A-Za-z一-鿿]', t):
        raise ApiError(400, 'theme_invalid', '研究主题不能只有符号或空格，请填写具体主题')
    return t


def _require_order(oid):
    o = db.one('SELECT * FROM orders WHERE id=?', (oid,))
    if not o:
        raise ApiError(404, 'order_not_found', '分析单不存在')
    return o


def _paper_view(p):
    return {'id': p['id'], 'filename': p['filename'], 'status': p['status'], 'size': p['size'],
            'pages': p['pages'], 'title': p['title'], 'authors': p['authors'], 'year': p['year'],
            'lang': p['lang'], 'fail_reason': p['fail_reason'], 'fail_code': p.get('fail_code', ''),
            'dup_of': p['dup_of'], 'parse_ms': p['parse_ms'], 'meta_source': p['meta_source'],
            'card_status': p.get('card_status', ''), 'card_error': p.get('card_error', ''),
            'card_batch': p.get('card_batch', 0), 'ocr_pages': db.jload(p.get('ocr_pages'), []) or []}


def _stats(oid):
    rows = db.query('SELECT status, COUNT(*) AS n FROM gaps WHERE order_id=? GROUP BY status', (oid,))
    d = {r['status']: r['n'] for r in rows}
    papers = db.query('SELECT status, COUNT(*) AS n FROM papers WHERE order_id=? GROUP BY status', (oid,))
    pd = {r['status']: r['n'] for r in papers}
    ocr_n = db.one("SELECT COUNT(*) AS n FROM papers WHERE order_id=? AND status='ok' "
                   "AND COALESCE(ocr_pages,'[]') NOT IN ('', '[]')", (oid,))['n']
    return {'candidate': d.get('candidate', 0), 'adopted': d.get('adopted', 0),
            'rejected': d.get('rejected', 0), 'dropped': d.get('dropped', 0),
            'gap_total': sum(v for k, v in d.items() if k != 'dropped'),
            'papers_ok': pd.get('ok', 0), 'papers_failed': pd.get('failed', 0), 'papers_dup': pd.get('dup', 0),
            'papers_ocr': ocr_n}


def _order_view(o):
    oid = o['id']
    st = _stats(oid)
    return {'id': oid, 'theme': o['theme'], 'state': o['state'], 'message': o['message'],
            'progress': o['progress'], 'created_at': o['created_at'], 'completed_at': o.get('completed_at', ''),
            'cost_cny': round(o['cost_cny'] or 0, 4),
            'ocr_pages': o.get('ocr_pages', 0) or 0, 'ocr_cost_cny': round(o.get('ocr_cost_cny') or 0, 4),
            'tokens_in': o['tokens_in'], 'tokens_out': o['tokens_out'], 'llm_mode': o['llm_mode'],
            'stats': st, 'warnings': []}


def _gap_view(g):
    return {'id': g['id'], 'seq': g['seq'], 'type': g['type'], 'description': g['description'],
            'grade': g['grade'], 'confidence': g['confidence'], 'conf_why': g['conf_why'],
            'status': g['status'], 'reject_reason': g['reject_reason'],
            'evidence': db.jload(g['evidence'], []) or [], 'support': db.jload(g['support'], {}) or {},
            'topics': [{'id': t['id'], 'idx': t['idx'], 'title': t['title'], 'rq': t['rq'], 'c5': t['c5'],
                        'innovation': t['innovation'], 'design': t['design'],
                        'support': db.jload(t['support'], []) or []}
                       for t in db.query('SELECT * FROM topics WHERE gap_id=? ORDER BY idx', (g['id'],))]}


def _batches_view(oid):
    rows = db.query('SELECT * FROM batches WHERE order_id=? ORDER BY CASE stage '
                    "WHEN 'cards' THEN 0 WHEN 'gaps' THEN 1 ELSE 2 END, idx", (oid,))
    return [{'id': r['id'], 'stage': r['stage'], 'idx': r['idx'], 'status': r['status'],
             'duration_ms': r['duration_ms'], 'error_code': r['error_code'], 'error_msg': r['error_msg'],
             'items': len(db.jload(r['item_ids'], []) or []), 'started_at': r['started_at']} for r in rows]


def _flag(v):
    return str(v or '').lower() in ('1', 'true', 'yes')


# ==== SECTION: settings routes (W-04) ====

@route('GET', '/api/settings')
def api_settings_get(req):
    return {'ok': True, 'llm': llm.public_config(), 'ocr': pdf_parser.ocr_public_config()}


@route('POST', '/api/settings')
def api_settings_save(req):
    b = req.json()
    llm.save_settings(b.get('base_url', ''), b.get('api_key', ''), b.get('model', ''))
    if 'ocr_enabled' in b:
        v = b.get('ocr_enabled')
        pdf_parser.save_ocr_setting(v is True or str(v).lower() in ('1', 'true', 'yes', 'on'))
    return {'ok': True, 'llm': llm.public_config(), 'ocr': pdf_parser.ocr_public_config()}


@route('POST', '/api/settings/test')
def api_settings_test(req):
    return {'ok': True, 'result': llm.selftest(req.json())}


# ==== SECTION: orders and papers routes (W-02) ====

@route('GET', '/api/orders')
def api_orders_list(req):
    try:
        limit = int(req.arg('limit') or 50)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))
    rows = db.query('SELECT * FROM orders ORDER BY id DESC LIMIT ?', (limit,))
    return {'ok': True, 'orders': [_order_view(o) for o in rows]}


@route('POST', '/api/orders')
def api_order_create(req):
    theme = _valid_theme(req.json().get('theme'))
    oid = db.execute('INSERT INTO orders(theme,created_at,state,llm_mode) VALUES(?,?,?,?)',
                     (theme, db.now_str(), 'draft', llm.config()['mode']))
    db.set_setting('latest_order', str(oid))
    return {'ok': True, 'order': _order_view(_require_order(oid))}


@route('GET', '/api/orders/latest')
def api_order_latest(req):
    lid = db.get_setting('latest_order', '')
    if not lid:
        return {'ok': True, 'order': None}
    try:
        oid = int(lid)
    except ValueError:
        return {'ok': True, 'order': None}
    o = db.one('SELECT * FROM orders WHERE id=?', (oid,))
    if not o or o.get('completed_at'):
        return {'ok': True, 'order': None}
    return {'ok': True, 'order': _order_view(o),
            'papers': [_paper_view(p) for p in db.query('SELECT * FROM papers WHERE order_id=? ORDER BY id', (oid,))],
            'batches': _batches_view(oid), 'eta_s': pipeline.eta_seconds(oid)}


@route('GET', r'/api/orders/(\d+)')
def api_order_get(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    return {'ok': True, 'order': _order_view(o),
            'papers': [_paper_view(p) for p in db.query('SELECT * FROM papers WHERE order_id=? ORDER BY id', (oid,))],
            'batches': _batches_view(oid), 'eta_s': pipeline.eta_seconds(oid)}


@route('PUT', r'/api/orders/(\d+)')
def api_order_update(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    if o['state'] != 'draft':
        raise ApiError(409, 'locked', '分析已开始，研究主题不能修改；请新建分析单')
    theme = _valid_theme(req.json().get('theme'))
    db.update('orders', oid, theme=theme)
    return {'ok': True, 'order': _order_view(_require_order(oid))}


@route('POST', r'/api/orders/(\d+)/complete')
def api_order_complete(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    if o['state'] != 'done':
        raise ApiError(409, 'not_done', '分析尚未完成，不能标记完成任务')
    if not o.get('completed_at'):
        db.update('orders', oid, completed_at=db.now_str())
    if db.get_setting('latest_order', '') == str(oid):
        db.set_setting('latest_order', '')
    return {'ok': True, 'order': _order_view(_require_order(oid))}


def _safe_name(name):
    name = unquote(name or '').strip().replace('\\', '/')
    name = os.path.basename(name)
    return name[:180] or 'document.pdf'


def _delete_paper_rows(pid):
    db.run_many([('DELETE FROM pages WHERE paper_id=?', (pid,)),
                 ('DELETE FROM cards WHERE paper_id=?', (pid,)),
                 ('DELETE FROM papers WHERE id=?', (pid,))])


@route('POST', r'/api/orders/(\d+)/papers')
def api_upload(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    if o['state'] != 'draft':
        raise ApiError(409, 'locked', '分析已开始，不能再修改文献；如需更换文献请新建分析单')
    name = _safe_name(req.headers.get('X-Filename') or req.arg('filename') or 'document.pdf')
    size = req.length()
    if size <= 0:
        raise ApiError(400, 'empty_file', '文件为空或读取失败，请重新选择')
    if size > MAX_FILE_MB * 1024 * 1024:
        raise ApiError(413, 'file_too_large', '单篇不能超过 %dMB（当前 %.1fMB），请压缩或拆分后再传' % (
            MAX_FILE_MB, size / 1048576.0))
    n = db.one('SELECT COUNT(*) AS n FROM papers WHERE order_id=?', (oid,))['n']
    if n >= MAX_PAPERS:
        raise ApiError(400, 'too_many_papers', '单次最多 %d 篇，请按 ≤%d 篇分单分析' % (MAX_PAPERS, MAX_PAPERS))
    data = req.body()
    sha = hashlib.sha256(data).hexdigest()
    dup = db.one('SELECT * FROM papers WHERE order_id=? AND sha256=?', (oid, sha))
    if dup:
        return {'ok': True, 'duplicate': True,
                'message': '本单已存在（相同内容），已跳过；如需重新分析请点「新建分析」',
                'paper': _paper_view(dup), 'warnings': []}
    path = os.path.join(db.UPLOAD_DIR, '%d_%s.pdf' % (oid, sha[:12]))
    with open(path, 'wb') as f:
        f.write(data)
    res = pdf_parser.parse_pdf(path, name, order_id=oid)
    warnings = []
    if db.disk_free_mb() < 500:
        warnings.append('磁盘剩余不足 500MB，请清理空间后再继续上传')
    warnings.extend(res.get('warnings') or [])
    if not res.get('ok'):
        pid = db.execute('INSERT INTO papers(order_id,filename,path,sha256,size,status,fail_reason,fail_code,created_at) '
                         'VALUES(?,?,?,?,?,?,?,?,?)',
                         (oid, name, path, sha, size, 'failed', res.get('error_msg', '解析失败'),
                          res.get('error_code', ''), db.now_str()))
        return {'ok': True, 'paper': _paper_view(db.one('SELECT * FROM papers WHERE id=?', (pid,))),
                'warnings': warnings}
    title_norm = re.sub(r'\s+', '', res['title'] or '').lower()
    dup_of = None
    # 标题回退到文件名时不做标题相似度判重：文件名只差编号时会被 0.9 阈值误伤；
    # 同内容仍由前面的 sha256 判重，不同修订版宁可保留为两篇。
    title_from_filename = '标题=文件名' in (res.get('meta_source') or '')
    if not title_from_filename and not pdf_parser.is_weak_title(title_norm):
        for other in db.query("SELECT id,title_norm FROM papers WHERE order_id=? AND status='ok'", (oid,)):
            ot = re.sub(r'\s+', '', other['title_norm'] or '')
            if ot and title_norm and not pdf_parser.is_weak_title(ot) and (
                    ot == title_norm or difflib.SequenceMatcher(None, ot, title_norm, autojunk=False).ratio() >= 0.9):
                dup_of = other['id']
                break
    status = 'dup' if dup_of else 'ok'
    pid = db.execute('INSERT INTO papers(order_id,filename,path,sha256,size,pages,title,authors,year,meta_source,'
                     'lang,status,dup_of,title_norm,parse_ms,ocr_pages,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (oid, name, path, sha, size, res['n_pages'], res['title'], res['authors'], res['year'],
                      res['meta_source'], res['lang'], status, dup_of, title_norm, res['parse_ms'],
                      db.jdump(res.get('ocr_pages') or []), db.now_str()))
    if status == 'ok':
        db.run_many([('INSERT OR REPLACE INTO pages(paper_id,page_no,text) VALUES(?,?,?)', (pid, i + 1, txt))
                     for i, txt in enumerate(res['pages'])])
    else:
        warnings.append('《%s》与已导入文献标题高度相似，已标记「已存在」并跳过，不计入分析' % name)
    return {'ok': True, 'paper': _paper_view(db.one('SELECT * FROM papers WHERE id=?', (pid,))),
            'duplicate': bool(dup_of), 'warnings': warnings}


@route('DELETE', r'/api/orders/(\d+)/papers/(\d+)')
def api_paper_delete(req):
    oid, pid = int(req.m.group(1)), int(req.m.group(2))
    o = _require_order(oid)
    if o['state'] != 'draft':
        raise ApiError(409, 'locked', '分析已开始，不能删除文献')
    p = db.one('SELECT * FROM papers WHERE id=? AND order_id=?', (pid, oid))
    if not p:
        raise ApiError(404, 'paper_not_found', '文献不存在')
    _delete_paper_rows(pid)
    try:
        if p['path'] and os.path.isfile(p['path']):
            os.remove(p['path'])
    except OSError:
        pass
    return {'ok': True}


@route('DELETE', r'/api/orders/(\d+)/papers')
def api_papers_clear(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    if o['state'] != 'draft':
        raise ApiError(409, 'locked', '分析已开始，不能清空文献')
    rows = db.query('SELECT * FROM papers WHERE order_id=?', (oid,))
    for p in rows:
        try:
            if p['path'] and os.path.isfile(p['path']):
                os.remove(p['path'])
        except OSError:
            pass
    db.run_many([('DELETE FROM pages WHERE paper_id=?', (p['id'],)) for p in rows] +
                [('DELETE FROM cards WHERE paper_id=?', (p['id'],)) for p in rows] +
                [('DELETE FROM papers WHERE id=?', (p['id'],)) for p in rows])
    return {'ok': True, 'removed': len(rows)}


# ==== SECTION: analysis routes (W-05) ====

@route('POST', r'/api/orders/(\d+)/analyze')
def api_analyze(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    if o['state'] == 'running':
        raise ApiError(409, 'busy', '已有分析进行中，请等待完成或刷新查看进度')
    if o['state'] == 'done':
        raise ApiError(409, 'done', '该分析单已完成；如需重新分析请新建分析单')
    ok_n = db.one("SELECT COUNT(*) AS n FROM papers WHERE order_id=? AND status='ok'", (oid,))['n']
    if ok_n < 1:
        raise ApiError(400, 'no_papers', '至少需要 1 篇解析成功的文献才能开始分析')
    try:
        pipeline.start(oid)
    except pipeline.Busy:
        raise ApiError(409, 'busy', '已有分析进行中（另一分析单正在运行），请等待完成后再试')
    warnings = []
    free = db.disk_free_mb()
    if free < 500:
        warnings.append('磁盘剩余 %dMB，低于 500MB，请先清理空间' % free)
    if ok_n < 10:
        warnings.append('解析成功 %d 篇，少于 10 篇，建议补充文献以提高缺口质量' % ok_n)
    warnings.append('成本上限 ¥%.0f/次；达上限将自动中止' % llm.config()['cost_limit'])
    return {'ok': True, 'order': _order_view(_require_order(oid)), 'warnings': warnings}


@route('GET', r'/api/orders/(\d+)/progress')
def api_progress(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    warnings = []
    if db.disk_free_mb() < 500:
        warnings.append('磁盘剩余不足 500MB，请清理空间')
    return {'ok': True, 'order': _order_view(o), 'batches': _batches_view(oid),
            'papers': [_paper_view(p) for p in db.query('SELECT * FROM papers WHERE order_id=? ORDER BY id', (oid,))],
            'eta_s': pipeline.eta_seconds(oid), 'running': pipeline.is_running(),
            'warnings': warnings}


def _batch_action(req, action):
    oid, bid = int(req.m.group(1)), int(req.m.group(2))
    o = _require_order(oid)
    if o['state'] != 'paused':
        raise ApiError(409, 'not_paused', '当前没有待处理的失败批（分析未暂停）')
    try:
        if action == 'retry':
            pipeline.retry_batch(oid, bid)
        else:
            pipeline.skip_batch(oid, bid)
    except pipeline.Busy:
        raise ApiError(409, 'busy', '已有分析正在进行，请稍后再试')
    except LookupError:
        raise ApiError(404, 'batch_not_found', '批次不存在')
    except ValueError as e:
        raise ApiError(409, 'bad_state', str(e))
    return {'ok': True, 'order': _order_view(_require_order(oid)), 'batches': _batches_view(oid)}


@route('POST', r'/api/orders/(\d+)/batches/(\d+)/retry')
def api_batch_retry(req):
    return _batch_action(req, 'retry')


@route('POST', r'/api/orders/(\d+)/batches/(\d+)/skip')
def api_batch_skip(req):
    return _batch_action(req, 'skip')


# ==== SECTION: gaps, topics, workbench routes (W-06 W-07 W-08) ====

def _sorted_gaps(oid):
    rows = db.query("SELECT * FROM gaps WHERE order_id=? AND status!='dropped' AND confidence!=''", (oid,))
    rank = {'高': 0, '中': 1}
    rows.sort(key=lambda g: (rank.get(g['confidence'], 2),
                             -int((db.jload(g['support'], {}) or {}).get('count') or 0), g['id']))
    return rows


@route('GET', r'/api/orders/(\d+)/gaps')
def api_gaps(req):
    oid = int(req.m.group(1))
    o = _require_order(oid)
    rows = _sorted_gaps(oid)
    dropped = db.query("SELECT * FROM gaps WHERE order_id=? AND status='dropped'", (oid,))
    return {'ok': True, 'theme': o['theme'], 'order': _order_view(o), 'gaps': [_gap_view(g) for g in rows],
            'stats': _stats(oid), 'insufficient': 0 < len(rows) < 5, 'empty': len(rows) == 0,
            'dropped': [{'id': g['id'], 'type': g['type'], 'description': g['description'],
                         'reason': g['drop_reason']} for g in dropped]}


@route('POST', r'/api/orders/(\d+)/gaps/(\d+)/status')
def api_gap_status(req):
    oid, gid = int(req.m.group(1)), int(req.m.group(2))
    _require_order(oid)
    b = req.json()
    st = b.get('status')
    if st not in ('candidate', 'adopted', 'rejected'):
        raise ApiError(400, 'bad_status', '状态只能是 candidate / adopted / rejected')
    g = db.one('SELECT * FROM gaps WHERE id=? AND order_id=?', (gid, oid))
    if not g:
        raise ApiError(404, 'gap_not_found', '缺口不存在')
    if g['status'] == 'dropped':
        raise ApiError(409, 'gap_dropped', '该缺口因证据校验未通过已被剔除，不能变更状态')
    if st == 'rejected':
        reason = (b.get('reason') or '').strip()
        if len(reason) < 2:
            raise ApiError(400, 'reason_required', '驳回必须填写理由（至少 2 个字）')
        db.update('gaps', gid, status='rejected', reject_reason=reason)
    else:
        db.update('gaps', gid, status=st, reject_reason='')
    return {'ok': True, 'gap': _gap_view(db.one('SELECT * FROM gaps WHERE id=?', (gid,))),
            'stats': _stats(oid)}


@route('POST', r'/api/orders/(\d+)/gaps/(\d+)/topics')
def api_topics_regen(req):
    oid, gid = int(req.m.group(1)), int(req.m.group(2))
    o = _require_order(oid)
    g = db.one('SELECT * FROM gaps WHERE id=? AND order_id=?', (gid, oid))
    if not g:
        raise ApiError(404, 'gap_not_found', '缺口不存在')
    if g['status'] == 'dropped':
        raise ApiError(409, 'gap_dropped', '该缺口已被剔除，不能生成选题')
    k = req.json().get('k') or 2
    try:
        k = max(2, min(int(k), 3))
    except (TypeError, ValueError):
        k = 2
    gap = {'id': g['id'], 'type': g['type'], 'description': g['description'],
           'evidence': db.jload(g['evidence'], []) or [], 'support': db.jload(g['support'], {}) or {}}
    try:
        out = topics_mod.generate(oid, o['theme'], gap, k)
    except llm.LLMError as e:
        raise ApiError(502, 'llm_error', '选题生成失败：' + e.message)
    stmts = [('DELETE FROM topics WHERE gap_id=?', (gid,))]
    for i, t in enumerate(out):
        stmts.append(('INSERT INTO topics(order_id,gap_id,idx,title,rq,c5,innovation,design,support) '
                      'VALUES(?,?,?,?,?,?,?,?,?)',
                      (oid, gid, i + 1, t['title'], t['rq'], t['c5'], t['innovation'], t['design'],
                       db.jdump(t['support']))))
    db.run_many(stmts)
    return {'ok': True, 'gap': _gap_view(db.one('SELECT * FROM gaps WHERE id=?', (gid,)))}


# ==== SECTION: preview and export routes (W-09) ====

@route('GET', r'/api/orders/(\d+)/preview')
def api_preview(req):
    oid = int(req.m.group(1))
    _require_order(oid)
    try:
        report = exporter.build_report(oid, _flag(req.arg('all')), _flag(req.arg('appendix')))
    except LookupError as e:
        raise ApiError(404, 'order_not_found', str(e))
    return {'ok': True, 'report': report, 'has_adopted': report['status_counts']['adopted'] > 0}


@route('GET', r'/api/orders/(\d+)/export')
def api_export(req):
    oid = int(req.m.group(1))
    _require_order(oid)
    fmt = (req.arg('format') or 'md').lower()
    if fmt not in ('md', 'docx', 'pdf'):
        raise ApiError(400, 'bad_format', '导出格式仅支持 md / docx / pdf')
    report = exporter.build_report(oid, _flag(req.arg('all')), _flag(req.arg('appendix')))
    try:
        data, ctype, ext = exporter.export_bytes(report, fmt)
    except Exception as e:
        traceback.print_exc()
        raise ApiError(500, 'export_failed', '导出失败：' + str(e)[:160])
    return Raw(data, ctype, exporter.filename(report, ext))



def main():
    db.init()
    pipeline.recover_on_startup()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print('知隙 MVP 已启动：http://%s:%d  (LLM_MODE=%s)' % (HOST, PORT, os.environ.get('LLM_MODE', 'real')))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('已停止')


if __name__ == '__main__':
    main()

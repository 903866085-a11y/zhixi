'''分析流水线（W-05/W-06/W-07）：
摘要卡 10 篇/批 → 缺口综合 50 卡/批 → 选题生成 5 缺口/批；
断点续跑（批状态入库，重跑只做未完成批）、单任务互斥、批状态日志（批ID/状态/耗时/错误码）、
schema 失败重试 1 次后标记该批失败（不产出半成品）、成本上限中止、失败批可重试或跳过。
'''
import math
import os
import threading
import time
import traceback

import db
import gaps as gaps_mod
import llm
import mockllm
import topics as topics_mod

CARD_BATCH = int(os.environ.get('BATCH_CARDS', '10'))
CARDS_MAX_TOKENS = int(os.environ.get('CARDS_MAX_TOKENS', '8000'))
GAP_BATCH = int(os.environ.get('BATCH_GAPS', '50'))
TOPIC_BATCH = int(os.environ.get('BATCH_TOPICS', '5'))
PAPER_CHARS = int(os.environ.get('PAPER_CHARS', '6000'))
MAX_GAPS = 20
MIN_GAPS = 5
WEIGHTS = {'cards': 0.60, 'gaps': 0.25, 'topics': 0.15}
STAGE_NAME = {'cards': '摘要卡', 'gaps': '缺口综合', 'topics': '选题生成'}

RUN_LOCK = threading.Lock()
CURRENT = {'order_id': None}


class Busy(Exception):
    pass


def is_running():
    return CURRENT['order_id']


def _chunks(seq, n):
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def _ok_papers(order_id):
    return db.query("SELECT * FROM papers WHERE order_id=? AND status='ok' ORDER BY id", (order_id,))


def _paper_texts(ids):
    out = []
    for pid in ids:
        p = db.one('SELECT id,title,year,lang,ocr_pages FROM papers WHERE id=?', (pid,))
        if not p:
            continue
        pages = [r['text'] for r in db.query('SELECT text FROM pages WHERE paper_id=? ORDER BY page_no', (pid,))]
        p['pages'] = pages
        p['ocr_pages'] = db.jload(p.get('ocr_pages'), []) or []
        out.append(p)
    return out


def _digest(p, limit):
    text = '\n'.join(p['pages'])
    return text[:limit]


def _ensure_batches(order_id, stage, units):
    '''units: [[item_id, ...], ...]；已有该阶段批记录则不重建。'''
    n = db.one('SELECT COUNT(*) AS n FROM batches WHERE order_id=? AND stage=?', (order_id, stage))['n']
    if n:
        return
    db.run_many([('INSERT INTO batches(order_id,stage,idx,status,item_ids) VALUES(?,?,?,?,?)',
                  (order_id, stage, i + 1, 'pending', db.jdump(ids))) for i, ids in enumerate(units)])


def _stage_batches(order_id, stage):
    return db.query('SELECT * FROM batches WHERE order_id=? AND stage=? ORDER BY idx', (order_id, stage))


def _stage_done(order_id, stage):
    rows = _stage_batches(order_id, stage)
    return bool(rows) and all(r['status'] in ('done', 'skipped') for r in rows)


def progress(order_id):
    o = db.one('SELECT state FROM orders WHERE id=?', (order_id,))
    if not o:
        return 0.0
    if o['state'] == 'done':
        return 1.0
    rows = db.query('SELECT stage,status FROM batches WHERE order_id=?', (order_id,))
    p = 0.0
    for stage, w in WEIGHTS.items():
        rs = [r for r in rows if r['stage'] == stage]
        if rs:
            p += w * sum(1 for r in rs if r['status'] in ('done', 'skipped', 'failed')) / len(rs)
    return round(min(p, 0.99), 3)


def eta_seconds(order_id):
    rows = db.query("SELECT stage,status,duration_ms FROM batches WHERE order_id=?", (order_id,))
    total, unknown = 0.0, 0
    for stage in WEIGHTS:
        rs = [r for r in rows if r['stage'] == stage]
        if not rs:
            continue
        done = [r for r in rs if r['status'] == 'done' and r['duration_ms']]
        todo = [r for r in rs if r['status'] in ('pending', 'running', 'failed')]
        if not todo:
            continue
        if done:
            total += sum(r['duration_ms'] for r in done) / len(done) / 1000.0 * len(todo)
        else:
            unknown += len(todo)
    return int(total) if unknown == 0 else None


def start(order_id):
    '''启动或续跑。已有其它分析在跑时抛 Busy。'''
    with RUN_LOCK:
        if CURRENT['order_id'] is not None:
            raise Busy()
        CURRENT['order_id'] = order_id
    db.update('orders', order_id, state='running', message='', progress=progress(order_id))
    th = threading.Thread(target=_run, args=(order_id,), daemon=True)
    th.start()


def recover_on_startup():
    '''服务重启：把中断的批置回 pending，运行中的单置为 paused，等待用户续跑。'''
    db.execute("UPDATE batches SET status='pending' WHERE status='running'")
    for o in db.query("SELECT id FROM orders WHERE state='running'"):
        db.update('orders', o['id'], state='paused', message='服务重启，分析已暂停；点击「继续分析」从已完成的批之后续跑')
        db.update('orders', o['id'], progress=progress(o['id']))


def _run(order_id):
    try:
        _stages(order_id)
    except llm.LLMError as e:
        fatal = e.code in ('cost_limit', 'no_key', 'auth_failed', 'insufficient_balance')
        db.update('orders', order_id, state=('failed' if fatal else 'paused'),
                  message=e.message, progress=progress(order_id))
    except Exception as e:
        traceback.print_exc()
        db.update('orders', order_id, state='failed', message='内部错误：' + str(e)[:200], progress=progress(order_id))
    finally:
        with RUN_LOCK:
            CURRENT['order_id'] = None


def _stages(order_id):
    theme = db.one('SELECT theme FROM orders WHERE id=?', (order_id,))['theme']
    papers = _ok_papers(order_id)
    if not papers:
        db.update('orders', order_id, state='done', progress=1.0,
                  message='没有解析成功的文献，无法分析。请更换可复制的文本版 PDF 后重试')
        return

    _ensure_batches(order_id, 'cards', [[p['id'] for p in chunk] for chunk in _chunks(papers, CARD_BATCH)])
    if not _run_stage_if_needed(order_id, 'cards', theme):
        return

    cards = _cards(order_id)
    if not cards:
        db.update('orders', order_id, state='done', progress=1.0,
                  message='摘要卡批全部被跳过，未产出缺口。请补充文献或重试失败的批')
        return ''

    _ensure_batches(order_id, 'gaps', [[c['id'] for c in chunk] for chunk in _chunks(cards, GAP_BATCH)])
    if not _run_stage_if_needed(order_id, 'gaps', theme):
        return

    live = db.query("SELECT * FROM gaps WHERE order_id=? AND status!='dropped' AND confidence!='' ORDER BY id", (order_id,))
    if live:
        _ensure_batches(order_id, 'topics', [[g['id'] for g in chunk] for chunk in _chunks(live, TOPIC_BATCH)])
        if not _run_stage_if_needed(order_id, 'topics', theme):
            return

    _finalize(order_id)


def _run_stage_if_needed(order_id, stage, theme):
    if _stage_done(order_id, stage):
        return True
    _run_stage(order_id, stage, theme)
    return _stage_done(order_id, stage)


def _cards(order_id):
    return db.query("SELECT c.* FROM cards c JOIN batches b ON b.id=c.batch_id "
                    "WHERE c.order_id=? AND b.status='done' ORDER BY c.id", (order_id,))


def _run_stage(order_id, stage, theme):
    for b in _stage_batches(order_id, stage):
        if b['status'] in ('done', 'skipped'):
            continue
        ids = db.jload(b['item_ids'], [])
        t0 = time.time()
        db.update('batches', b['id'], status='running', started_at=db.now_str(), error_code='', error_msg='')
        summary = {}
        try:
            if stage == 'cards':
                summary = _do_cards(order_id, b, theme)
            elif stage == 'gaps':
                _do_gaps(order_id, b, theme)
            else:
                _do_topics(order_id, b, theme)
        except llm.LLMError as e:
            if stage == 'cards':
                _mark_batch_papers(ids, e.code, e.message, b['id'], only_unset=True)
            db.update('batches', b['id'], status='failed', duration_ms=int((time.time() - t0) * 1000),
                      error_code=e.code, error_msg=e.message)
            fatal = e.code in ('cost_limit', 'no_key', 'auth_failed', 'insufficient_balance')
            db.update('orders', order_id, state=('failed' if fatal else 'paused'),
                      message=('第 %d 批（%s）失败：%s' % (b['idx'], STAGE_NAME[stage], e.message))
                      + ('' if fatal else '；可重试或跳过该批'),
                      progress=progress(order_id))
            return
        except Exception as e:
            traceback.print_exc()
            if stage == 'cards':
                _mark_batch_papers(ids, 'internal', '内部错误：' + str(e)[:120], b['id'], only_unset=True)
            db.update('batches', b['id'], status='failed', duration_ms=int((time.time() - t0) * 1000),
                      error_code='internal', error_msg='内部错误：' + str(e)[:200])
            db.update('orders', order_id, state='paused',
                      message='第 %d 批（%s）内部错误：%s；可重试或跳过' % (b['idx'], STAGE_NAME[stage], str(e)[:120]),
                      progress=progress(order_id))
            return
        failed = int(summary.get('failed') or 0)
        db.update('batches', b['id'], status='done', duration_ms=int((time.time() - t0) * 1000),
                  error_code=('partial' if failed else ''),
                  error_msg=('本批 %d 篇成功、%d 篇失败；失败原因见文件明细' % (summary.get('ok', 0), failed)) if failed else '')
        db.update('orders', order_id, progress=progress(order_id))
    return ''


def _mark_batch_papers(ids, code, message, batch_id, only_unset=False):
    '''把批次级错误落到每篇文献；only_unset=True 时保留已记录的逐篇原因。'''
    if not ids:
        return
    text = ('批次失败（%s）：%s' % (code, message))[:500]
    stmts = []
    for pid in ids:
        if only_unset:
            stmts.append(("UPDATE papers SET card_status='failed', card_error=?, card_batch=? "
                          "WHERE id=? AND COALESCE(card_status,'') NOT IN ('failed','ok','skipped')",
                          (text, batch_id, pid)))
        else:
            stmts.append(("UPDATE papers SET card_status='failed', card_error=?, card_batch=? WHERE id=?",
                          (text, batch_id, pid)))
    db.run_many(stmts)


def _cards_call(order_id, theme, items, papers):
    pmap = {p['id']: p for p in papers}

    def mock_cards():
        return mockllm.mock_cards([pmap[i['id']] for i in items if i['id'] in pmap])

    return llm.run(order_id, 'cards', gaps_mod.SYS, gaps_mod.card_prompt(theme, items),
                   gaps_mod.validate_cards, mock_cards, CARDS_MAX_TOKENS)


def _cards_recursive(order_id, theme, items, papers):
    '''输出被 max_tokens 截断时，把本批拆成两半继续调用；批次与汇报粒度不变。'''
    try:
        return _cards_call(order_id, theme, items, papers)
    except llm.LLMError as e:
        if e.code != 'truncated' or len(items) <= 1:
            raise
        mid = len(items) // 2
        merged = {'cards': []}
        for part in (items[:mid], items[mid:]):
            merged['cards'].extend(_cards_recursive(order_id, theme, part, papers).get('cards', []))
        return merged


def _do_cards(order_id, batch, theme):
    ids = db.jload(batch['item_ids'], [])
    if not ids:
        return {'ok': 0, 'failed': 0}
    papers = _paper_texts(ids)
    db.run_many([("UPDATE papers SET card_status='running', card_error='', card_batch=? WHERE id=?",
                  (batch['id'], pid)) for pid in ids])
    if not papers:
        _mark_batch_papers(ids, 'no_text', '文献没有可用文本，无法生成摘要卡', batch['id'])
        raise llm.LLMError('card_all_failed', '本批没有可用文本，无法生成摘要卡')
    items = [{'id': p['id'], 'title': p['title'] or ('文献 %d' % p['id']), 'digest': _digest(p, PAPER_CHARS)}
             for p in papers]
    obj = _cards_recursive(order_id, theme, items, papers)
    valid, errors = {}, {}
    for c in obj.get('cards', []):
        pid = c.get('paper_id') if isinstance(c, dict) else None
        if pid not in ids:
            continue
        err = gaps_mod.validate_card(c, ids)
        if err:
            errors.setdefault(pid, err)
            continue
        if pid not in valid:
            valid[pid] = c
    stmts = []
    for pid, c in valid.items():
        stmts.append(('INSERT INTO cards(order_id,paper_id,batch_id,data) VALUES(?,?,?,?) '
                      'ON CONFLICT(order_id,paper_id) DO UPDATE SET data=excluded.data,batch_id=excluded.batch_id',
                      (order_id, pid, batch['id'], db.jdump(c))))
        stmts.append(("UPDATE papers SET card_status='ok', card_error='', card_batch=? WHERE id=?",
                      (batch['id'], pid)))
    for pid in ids:
        if pid not in valid:
            stmts.append(("UPDATE papers SET card_status='failed', card_error=?, card_batch=? WHERE id=?",
                          (errors.get(pid, '模型未返回该篇摘要卡')[:500], batch['id'], pid)))
    db.run_many(stmts)
    failed = len(ids) - len(valid)
    if not valid:
        raise llm.LLMError('card_all_failed', '本批 %d 篇均未生成合格摘要卡；失败原因见文件明细' % len(ids))
    return {'ok': len(valid), 'failed': failed}


def _do_gaps(order_id, batch, theme):
    card_ids = db.jload(batch['item_ids'], [])
    cards = []
    for cid in card_ids:
        row = db.one('SELECT data FROM cards WHERE id=?', (cid,))
        if row:
            cards.append(db.jload(row['data'], {}))
    if not cards:
        return
    obj = llm.run(order_id, 'gaps', gaps_mod.SYS, gaps_mod.gap_prompt(theme, cards),
                  gaps_mod.validate_synthesis, lambda: mockllm.mock_gaps(cards), 6000)

    ids = sorted({c['paper_id'] for c in cards})
    pmap = {}
    for p in _paper_texts(ids):
        pmap[p['id']] = {'id': p['id'], 'title': p['title'] or ('文献 %d' % p['id']),
                         'year': p['year'] or '', 'lang': p['lang'] or '', 'pages': p['pages'],
                         'ocr_pages': p.get('ocr_pages') or []}
    seq0 = (db.one('SELECT COALESCE(MAX(seq),0) AS m FROM gaps WHERE order_id=?', (order_id,))['m'] or 0)
    stmts = [('DELETE FROM gaps WHERE batch_id=?', (batch['id'],))]
    for i, raw in enumerate(obj['gaps']):
        try:
            g = gaps_mod.validate_gap(raw, pmap)
        except (KeyError, TypeError, ValueError):
            continue
        stmts.append(('INSERT INTO gaps(order_id,batch_id,seq,type,description,grade,confidence,conf_why,status,'
                      'evidence,support,drop_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                      (order_id, batch['id'], seq0 + i + 1, g['type'], g['description'], g['grade'],
                       g['confidence'], g['conf_why'], g['status'], db.jdump(g['evidence']),
                       db.jdump(g['support']), g['drop_reason'])))
    db.run_many(stmts)


def _do_topics(order_id, batch, theme):
    gap_ids = db.jload(batch['item_ids'], [])
    for gid in gap_ids:
        g = db.one('SELECT * FROM gaps WHERE id=?', (gid,))
        if not g or g['status'] == 'dropped' or not g['confidence']:
            continue
        gap = {'id': g['id'], 'type': g['type'], 'description': g['description'],
               'evidence': db.jload(g['evidence'], []), 'support': db.jload(g['support'], {})}
        k = db.one('SELECT topics_per_gap AS k FROM orders WHERE id=?', (order_id,))['k'] or 2
        out = topics_mod.generate(order_id, theme, gap, k)
        stmts = [('DELETE FROM topics WHERE gap_id=?', (gid,))]
        for i, t in enumerate(out):
            stmts.append(('INSERT INTO topics(order_id,gap_id,idx,title,rq,c5,innovation,design,support) '
                          'VALUES(?,?,?,?,?,?,?,?,?)',
                          (order_id, gid, i + 1, t['title'], t['rq'], t['c5'], t['innovation'],
                           t['design'], db.jdump(t['support']))))
        db.run_many(stmts)


def _finalize(order_id):
    live = db.query("SELECT * FROM gaps WHERE order_id=? AND status!='dropped' AND confidence!='' "
                    "ORDER BY CASE confidence WHEN '高' THEN 0 WHEN '中' THEN 1 ELSE 2 END, id", (order_id,))
    if len(live) > MAX_GAPS:
        for g in live[MAX_GAPS:]:
            db.update('gaps', g['id'], status='dropped', drop_reason='超过单次 %d 条上限，按置信度与支撑篇数截断' % MAX_GAPS)
        live = live[:MAX_GAPS]
    dropped = db.one("SELECT COUNT(*) AS n FROM gaps WHERE order_id=? AND status='dropped'", (order_id,))['n']
    n = len(live)
    if n == 0:
        msg = '分析完成：未识别到有效缺口（剔除 %d 条）。证据不足：请补充更相关的文献、换用可复制文本的 PDF，或调整研究主题后重试' % dropped
    elif n < MIN_GAPS:
        msg = ('分析完成：识别缺口 %d 条（剔除 %d 条）。证据不足提示：正常语料应产出 10–20 条，'
               '当前少于 %d 条，建议补充文献后重跑' % (n, dropped, MIN_GAPS))
    else:
        msg = '分析完成：识别缺口 %d 条（剔除 %d 条），已为每条缺口生成候选选题' % (n, dropped)
    db.update('orders', order_id, state='done', progress=1.0, message=msg)


def retry_batch(order_id, batch_id):
    b = db.one('SELECT * FROM batches WHERE id=? AND order_id=?', (batch_id, order_id))
    if not b:
        raise LookupError('批不存在')
    if b['status'] != 'failed':
        raise ValueError('只有失败的批可以重试')
    if b['stage'] == 'cards':
        ids = db.jload(b['item_ids'], [])
        db.run_many([("UPDATE papers SET card_status='pending', card_error='', card_batch=? WHERE id=?",
                      (batch_id, pid)) for pid in ids])
    db.update('batches', batch_id, status='pending', error_code='', error_msg='')
    start(order_id)


def skip_batch(order_id, batch_id):
    b = db.one('SELECT * FROM batches WHERE id=? AND order_id=?', (batch_id, order_id))
    if not b:
        raise LookupError('批不存在')
    if b['status'] != 'failed':
        raise ValueError('只有失败的批可以跳过')
    if b['stage'] == 'cards':
        ids = db.jload(b['item_ids'], [])
        db.run_many([("UPDATE papers SET card_status='skipped', card_error='该批已跳过；未生成摘要卡', card_batch=? WHERE id=?",
                      (batch_id, pid)) for pid in ids])
    db.update('batches', batch_id, status='skipped')
    db.update('orders', order_id, state='paused', message='已跳过失败批，继续后续批次', progress=progress(order_id))
    start(order_id)

'''缺口综合与证据校验（W-06）：证据片段模糊匹配（>=90% 字符重合）并回填页码；去重后 >=2 篇文献支撑；Miles 七型；置信度规则（04PRD 10.5）。'''
import difflib
import json
import re
from collections import Counter

TYPES = ['证据型', '知识型', '实践知识型', '方法学型', '实证型', '理论型', '人群型']
GRADES = ['已确认', '有据支持', '暂定', '已填补']
MIN_RATIO = 0.9
MAX_GAPS = 20
MIN_QUOTE = 12
CTX = 150
SYS = '你是严谨的文献综述助手。只依据给定材料作答；只输出一个 JSON 对象，不要解释，不要 Markdown 代码块。'
_CJK_SP = re.compile(r'(?<=[一-鿿]) (?=[一-鿿])')


def collapse(s):
    return _CJK_SP.sub('', re.sub(r'\s+', ' ', s or '')).strip()


def norm(s):
    return re.sub(r'\s+', '', s or '').lower()


def split_sentences(text):
    parts = re.split(r'(?<=[。！？!?；])|(?<=\.)(?=\s[A-Z])', collapse(text))
    return [p.strip() for p in parts if p and p.strip()]


def locate(pages, quote):
    '''在已解析的逐页文本中定位片段：先精确包含，再模糊匹配（>=90% 字符重合）。返回 {page(从1起), ratio} 或 None。'''
    q = norm(quote)
    if len(q) < MIN_QUOTE:
        return None
    norms = [norm(p) for p in pages]
    for i, n in enumerate(norms):
        if q in n:
            return {'page': i + 1, 'ratio': 1.0}
    best = None
    for i, n in enumerate(norms):
        if len(n) < len(q) * 0.5:
            continue
        lm = difflib.SequenceMatcher(None, n, q, autojunk=False).find_longest_match(0, len(n), 0, len(q))
        if lm.size < max(6, len(q) // 4):
            continue
        start = max(0, lm.a - lm.b)
        win = n[start:start + len(q) + max(4, len(q) // 10)]
        m = sum(b.size for b in difflib.SequenceMatcher(None, win, q, autojunk=False).get_matching_blocks())
        r = m / len(q)
        if r >= MIN_RATIO and (best is None or r > best['ratio']):
            best = {'page': i + 1, 'ratio': round(r, 3)}
    return best


def context(page_text, quote):
    c, q = collapse(page_text), collapse(quote)
    i = c.find(q)
    if i < 0 and len(q) > 24:
        i = c.find(q[:24])
    if i < 0:
        return {'before': '', 'after': c[:CTX]}
    return {'before': c[max(0, i - CTX):i], 'after': c[i + len(q):i + len(q) + CTX]}


def rate(grade, n):
    '''04PRD 10.5：{已确认,有据支持} 且 >=3 篇 -> 高；暂定 或 2 篇 -> 中；已填补 或 <2 篇 -> 剔除。返回 (置信度|None, 理由)。'''
    if n < 2:
        return None, '去重后仅 %d 篇文献支撑（需 >=2 篇）' % n
    if grade == '已填补':
        return None, '证据等级=已填补（该缺口已有研究填补）'
    if grade in ('已确认', '有据支持') and n >= 3:
        return '高', '支撑 %d 篇（去重后）' % n
    return '中', '支撑 %d 篇（去重后）' % n


def rank_key(conf, count):
    return ({'高': 0, '中': 1}.get(conf, 2), -int(count or 0))


def validate_gap(raw, papers):
    '''两段式证据校验。papers: {id: {id,title,year,lang,pages}}。返回可入库的缺口 dict（status=candidate|dropped）。'''
    ev, bad = [], []
    for e in raw.get('evidence', []):
        p = papers.get(e.get('paper_id'))
        if not p:
            bad.append('引用的文献编号 %s 不存在' % e.get('paper_id'))
            continue
        loc = locate(p['pages'], e.get('quote', ''))
        if not loc:
            bad.append('《%s》的片段在解析文本中匹配不足 90%%' % p['title'][:20])
            continue
        c = context(p['pages'][loc['page'] - 1], e['quote'])
        from_ocr = loc['page'] in set(p.get('ocr_pages') or [])
        ev.append({'paper_id': p['id'], 'title': p['title'], 'year': p.get('year', ''), 'lang': p.get('lang', ''),
                   'page': loc['page'], 'quote': collapse(e['quote']), 'ratio': loc['ratio'],
                   'before': c['before'], 'after': c['after'],
                   'source': 'ocr' if from_ocr else 'text', 'need_check': from_ocr})
    ids = sorted({x['paper_id'] for x in ev})
    yrs = Counter((papers[i].get('year') or '年份未知') for i in ids)
    langs = Counter((papers[i].get('lang') or '未知') for i in ids)
    support = {'count': len(ids), 'paper_ids': ids,
               'years': ' · '.join('%s×%d' % kv for kv in sorted(yrs.items())),
               'langs': ' · '.join('%s %d 篇' % kv for kv in sorted(langs.items()))}
    grade = raw.get('grade', '')
    conf, why = rate(grade, len(ids))
    out = {'type': raw['type'], 'description': raw['description'].strip(), 'grade': grade, 'evidence': ev,
           'support': support, 'confidence': '', 'conf_why': '', 'drop_reason': '', 'status': 'candidate'}
    if conf is None:
        out['status'] = 'dropped'
        out['drop_reason'] = why + ('；' + '；'.join(bad[:3]) if bad else '')
    else:
        out['confidence'] = conf
        out['conf_why'] = '证据等级：%s；%s；%d 条片段通过校验（页码已回填）%s' % (
            grade, why, len(ev), ('；另有 %d 条片段未通过校验已剔除' % len(bad)) if bad else '')
    return out


def validate_cards(obj):
    '''批次级只校验顶层结构；逐篇完整性由 validate_card 判定，允许部分成功。'''
    if not isinstance(obj, dict) or not isinstance(obj.get('cards'), list):
        return '缺少 cards 数组'
    return None


def validate_card(card, ids):
    '''逐篇校验摘要卡；通过返回 None，否则返回可读原因。'''
    if not isinstance(card, dict):
        return '摘要卡不是对象'
    pid = card.get('paper_id')
    if not isinstance(pid, int):
        return '缺少整数 paper_id'
    if pid not in ids:
        return 'paper_id=%s 不在本批' % pid
    if not isinstance(card.get('key_quotes'), list):
        return 'key_quotes 不是数组'
    for q in card['key_quotes']:
        if not isinstance(q, dict) or not isinstance(q.get('quote'), str):
            return 'key_quotes 项缺少 quote'
    return None


def validate_synthesis(obj):
    if not isinstance(obj, dict) or not isinstance(obj.get('gaps'), list):
        return '缺少 gaps 数组'
    for g in obj['gaps']:
        if not isinstance(g, dict):
            return 'gaps 项不是对象'
        if g.get('type') not in TYPES:
            return '缺口类型不在七型之内：%s' % g.get('type')
        if not isinstance(g.get('description'), str) or not g['description'].strip():
            return '缺口缺少 description'
        if g.get('grade') not in GRADES:
            return '证据等级不合法：%s' % g.get('grade')
        ev = g.get('evidence')
        if not isinstance(ev, list) or not ev:
            return '缺口缺少 evidence'
        for e in ev:
            if not isinstance(e, dict) or not isinstance(e.get('paper_id'), int) or not isinstance(e.get('quote'), str):
                return 'evidence 项需含整数 paper_id 与字符串 quote'
    return None


def card_prompt(theme, items):
    head = ('研究主题：%s\n'
            '请为下列每篇文献生成结构化摘要卡。key_quotes 为 3-8 条与研究缺口相关的句子（局限、未来研究、结论分歧、证据稀缺等），'
            'quote 必须逐字摘自给定文本，page 为其所在页码，type_hint 取 %s 之一。\n'
            '输出格式：{"cards":[{"paper_id":整数,"title":"","method":"","data":"","conclusion":"","limitations":"",'
            '"future":"","key_quotes":[{"quote":"","page":1,"type_hint":""}]}]}\n\n') % (theme, '/'.join(TYPES))
    return head + '\n\n'.join('【paper_id=%d】题目：%s\n%s' % (i['id'], i['title'], i['digest']) for i in items)


def gap_prompt(theme, cards):
    head = ('研究主题：%s\n'
            '根据下列摘要卡识别研究缺口，按 Miles 七型分类（%s）。每个缺口须有 >=2 篇不同文献的证据，'
            'evidence.quote 必须逐字取自摘要卡 key_quotes 的原句；grade 取 已确认/有据支持/暂定/已填补 之一。\n'
            '输出格式：{"gaps":[{"type":"","description":"","grade":"","evidence":[{"paper_id":整数,"quote":""}]}]}；'
            '产出 10-20 条，宁缺毋滥。\n\n') % (theme, '、'.join(TYPES))
    return head + json.dumps(cards, ensure_ascii=False)

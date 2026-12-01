'''Mock LLM 确定性替身（W-04）：基于已解析文本生成摘要卡与缺口；证据片段均为解析文本中的原句，使证据校验有意义。
通过证据线索句 + 七型关键词规则抽取，再按同型句子的字符二元组相似度聚类成缺口（同一缺口出自多篇文献）。'''
import re

from gaps import norm, split_sentences

THR = 0.22
GAPCUE = re.compile(r'limit|future|further|remain|lack|scarce|few |little |insufficient|gap|unclear|not yet|untested|conflict|'
                    r'inconsistent|尚|缺|不足|局限|未来|有待|仅|少有|鲜有|空白|难以|矛盾|不一致', re.I)
RULES = [
    ('证据型', re.compile(r'inconsistent|conflict|contradict|mixed (results|evidence)|不一致|矛盾|相互冲突|结论不一', re.I)),
    ('知识型', re.compile(r'few stud|scarce|understudied|little (is known|research|evidence)|no stud|尚缺|缺乏研究|研究较少|鲜有|少有|空白|几乎没有|尚无', re.I)),
    ('实证型', re.compile(r'untested|not (yet )?(been )?empirically|empirical validation|conceptual|未经检验|缺乏实证|实证检验|仅停留', re.I)),
    ('理论型', re.compile(r'theor|framework|理论|框架', re.I)),
    ('方法学型', re.compile(r'cross-sectional|self-report|longitudinal|causal|questionnaire|横断面|问卷|纵向|因果|追踪', re.I)),
    ('实践知识型', re.compile(r'in practice|practitioner|industry|firms already|实践|企业已|实务|行业', re.I)),
    ('人群型', re.compile(r'sample|region|countr|population|developing|样本|地区|人群|情境|城市|农村', re.I)),
]
FIELD_RX = {
    'method': re.compile(r'method|survey|questionnaire|regression|experiment|interview|panel|方法|问卷|回归|实验|访谈|面板|案例', re.I),
    'data': re.compile(r'dataset|data |respondents|participants|数据|样本|受访|调查', re.I),
    'conclusion': re.compile(r'conclu|we find|results show|findings|结论|发现|表明|结果显示', re.I),
    'limitations': re.compile(r'limitation|limited to|cannot|仅限|局限|不足|有限|难以', re.I),
    'future': re.compile(r'future (research|work|stud)|further research|有待|未来研究|后续研究|进一步研究', re.I),
}
LABEL = {'证据型': '现有研究结论相互矛盾或不一致', '知识型': '相关问题研究稀少、缺乏系统证据',
         '实践知识型': '实践做法与研究脱节、效果未被测量', '方法学型': '研究方法单一，缺纵向或因果识别',
         '实证型': '命题或模型缺乏数据检验', '理论型': '缺少理论框架或理论未被应用', '人群型': '特定人群、地区或情境证据不足'}


def _bg(s):
    n = norm(s)
    return {n[i:i + 2] for i in range(len(n) - 1)}


def _sim(a, b):
    return len(a & b) / max(1, len(a | b))


def signals(pages):
    '''抽取缺口线索句：{type, quote(原句), page}；每句只归入第一个命中的类型。'''
    seen, out = set(), []
    for i, pg in enumerate(pages, 1):
        for s in split_sentences(pg):
            if not 15 <= len(s) <= 300 or not GAPCUE.search(s):
                continue
            for t, rx in RULES:
                if rx.search(s):
                    k = norm(s)
                    if k not in seen:
                        seen.add(k)
                        out.append({'type': t, 'quote': s, 'page': i})
                    break
    return out


def mock_cards(papers):
    cards = []
    for p in papers:
        sents = [s for pg in p['pages'] for s in split_sentences(pg) if 15 <= len(s) <= 300]

        def pick(k):
            return next((s for s in sents if FIELD_RX[k].search(s)), '')
        sig = signals(p['pages'])
        cards.append({'paper_id': p['id'], 'title': p['title'], 'method': pick('method'), 'data': pick('data'),
                      'conclusion': pick('conclusion'), 'limitations': pick('limitations'), 'future': pick('future'),
                      'key_quotes': [{'quote': x['quote'], 'page': x['page'], 'type_hint': x['type']} for x in sig[:8]]})
    return {'cards': cards}


def mock_gaps(cards):
    clusters = []
    for c in cards:
        for q in c.get('key_quotes', []):
            t = q.get('type_hint') if q.get('type_hint') in LABEL else '知识型'
            bg = _bg(q['quote'])
            for cl in clusters:
                if cl['type'] == t and _sim(cl['bg'], bg) >= THR:
                    cl['m'].append((c['paper_id'], q['quote']))
                    break
            else:
                clusters.append({'type': t, 'bg': bg, 'm': [(c['paper_id'], q['quote'])]})
    out = []
    for cl in clusters:
        ev, seen = [], set()
        for pid, qt in cl['m']:
            if pid not in seen:
                seen.add(pid)
                ev.append({'paper_id': pid, 'quote': qt})
        n = len(ev)
        grade = '已确认' if (cl['type'] == '证据型' and n >= 3) else ('有据支持' if n >= 3 else '暂定')
        out.append({'type': cl['type'], 'description': '%s：“%s”' % (LABEL[cl['type']], cl['m'][0][1][:80]),
                    'grade': grade, 'evidence': ev})
    out.sort(key=lambda g: -len(g['evidence']))
    return {'gaps': out}

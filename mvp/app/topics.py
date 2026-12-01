'''选题生成（W-07）：每缺口 2-3 个候选（默认 2）；字段=题目/研究问题/5C 论证/创新点/研究设计建议/文献支撑；与缺口一一对应。'''
import json

import llm
from gaps import SYS
from mocktopics import mock_topics


def prompt(theme, gap, k):
    ev = [{'paper_id': e['paper_id'], 'title': e['title'], 'page': e['page'], 'quote': e['quote']} for e in gap['evidence']]
    head = ('研究主题：%s\n缺口类型：%s\n缺口描述：%s\n请基于下列证据生成 %d 个相互区别的候选研究选题，'
            '5C 论证依次为 Cite/Compare/Contrast/Critique/Connect，须引用下列证据。\n'
            '输出格式：{"topics":[{"title":"","rq":"研究问题","c5":"","innovation":"创新点","design":"研究设计建议",'
            '"support_paper_ids":[整数]}]}\n证据：') % (theme, gap['type'], gap['description'], k)
    return head + json.dumps(ev, ensure_ascii=False)


def validate(obj, k):
    if not isinstance(obj, dict) or not isinstance(obj.get('topics'), list) or len(obj['topics']) < 2:
        return 'topics 需为不少于 2 项的数组'
    for t in obj['topics']:
        if not isinstance(t, dict):
            return 'topics 项不是对象'
        for f in ('title', 'rq', 'innovation', 'design'):
            if not isinstance(t.get(f), str) or not t[f].strip():
                return '选题缺少字段 %s' % f
        if not isinstance(t.get('c5'), (str, dict)) or not t.get('c5'):
            return '选题缺少 5C 论证'
    return None


def generate(order_id, theme, gap, k=2):
    '''gap: {id,type,description,evidence[],support{paper_ids}}。返回选题 dict 列表（已规范化）。'''
    k = max(2, min(int(k or 2), 3))
    ids = set(gap['support'].get('paper_ids', []))
    obj = llm.run(order_id, 'topic', SYS, prompt(theme, gap, k), lambda o: validate(o, k),
                  lambda: mock_topics(theme, gap, k), 2500)
    out = []
    for t in obj['topics'][:k]:
        c5 = t['c5']
        if isinstance(c5, dict):
            c5 = '；'.join('%s：%s' % (a, b) for a, b in c5.items())
        sup = [i for i in (t.get('support_paper_ids') or []) if i in ids] or sorted(ids)
        out.append({'title': t['title'].strip(), 'rq': t['rq'].strip(), 'c5': str(c5).strip(),
                    'innovation': t['innovation'].strip(), 'design': t['design'].strip(), 'support': sup})
    return out

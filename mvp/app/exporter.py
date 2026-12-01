'''选题建议书导出（W-09）：统一的报告数据（预览与三种导出同源，保证一致），
Markdown / Word（python-docx）/ PDF（reportlab，嵌入中文字体，缺失时回退 STSong-Light）。
0 采纳时提供「全部候选（标注未经评审）」；无有效缺口时输出「证据不足说明」。
'''
import io
import os
import re
from datetime import datetime
from xml.sax.saxutils import escape

import db

CONF_ORDER = {'高': 0, '中': 1}
FONT_PATH = os.environ.get('PDF_FONT_PATH', '')


def _fmt_now():
    return datetime.now().strftime('%Y-%m-%d %H:%M')


def _support_count(g):
    try:
        return int((db.jload(g['support'], {}) or {}).get('count') or 0)
    except (TypeError, ValueError):
        return 0


def build_report(order_id, all_flag=False, appendix=False):
    o = db.one('SELECT * FROM orders WHERE id=?', (order_id,))
    if not o:
        raise LookupError('分析单不存在')
    papers = db.one("SELECT COUNT(*) AS n FROM papers WHERE order_id=? AND status='ok'", (order_id,))['n']
    gaps = db.query("SELECT * FROM gaps WHERE order_id=? AND status!='dropped' AND confidence!=''", (order_id,))
    gaps.sort(key=lambda g: (CONF_ORDER.get(g['confidence'], 2), -_support_count(g), g['id']))
    dropped = db.query("SELECT * FROM gaps WHERE order_id=? AND status='dropped'", (order_id,))
    for g in gaps + dropped:
        g['evidence'] = db.jload(g['evidence'], []) or []
        g['support'] = db.jload(g['support'], {}) or {}

    if all_flag:
        selected = [g for g in gaps if g['status'] != 'rejected']
        unadopted = []
    else:
        selected = [g for g in gaps if g['status'] == 'adopted']
        unadopted = [g for g in gaps if g['status'] == 'candidate']
    rejected = [g for g in gaps if g['status'] == 'rejected']

    topics = []
    no_topic = []
    for g in selected:
        rows = db.query('SELECT * FROM topics WHERE gap_id=? ORDER BY idx', (g['id'],))
        if not rows:
            no_topic.append(g)
            continue
        for t in rows:
            topics.append({'no': len(topics) + 1, 'title': t['title'], 'rq': t['rq'], 'c5': t['c5'],
                           'innovation': t['innovation'], 'design': t['design'],
                           'support': len(db.jload(t['support'], []) or []),
                           'gap': {'type': g['type'], 'description': g['description'],
                                   'confidence': g['confidence'], 'conf_why': g['conf_why']},
                           'basis': g['evidence']})

    warnings = []
    if all_flag and topics:
        warnings.append('本版为「全部候选（未经评审）」：未经过人工逐条评审，采纳前请核对证据。')
    if not all_flag and not topics and gaps:
        warnings.append('尚未采纳任何缺口。可先在评审工作台勾选采纳，或使用「快捷预览（未经评审）」导出全部候选。')
    if not topics and not all_flag and not gaps:
        warnings.append('未识别到有效缺口（证据不足）。本文件为证据不足说明，列出被剔除缺口的原因与建议。')
    if topics and len(selected) < 5:
        warnings.append('有效缺口少于 5 条，可能证据不足；建议补充文献后重跑。')

    return {
        'order_id': order_id,
        'theme': o['theme'],
        'created_at': o['created_at'] or '',
        'generated_at': _fmt_now(),
        'paper_count': papers,
        'cost_cny': round(o['cost_cny'] or 0, 4),
        'mode': 'all' if all_flag else 'adopted',
        'unreviewed': bool(all_flag),
        'appendix': bool(appendix),
        'topics': topics,
        'appendix_data': {
            'unadopted': [{'type': g['type'], 'description': g['description'],
                           'confidence': g['confidence'], 'why': g['conf_why']} for g in unadopted],
            'rejected': [{'type': g['type'], 'description': g['description'],
                          'reason': g['reject_reason'] or ''} for g in rejected],
            'no_topic': [{'type': g['type'], 'description': g['description']} for g in no_topic],
        },
        'dropped': [{'type': g['type'], 'description': g['description'],
                     'reason': g['drop_reason'] or ''} for g in dropped],
        'warnings': warnings,
        'status_counts': {
            'adopted': sum(1 for g in gaps if g['status'] == 'adopted'),
            'rejected': len(rejected),
            'candidate': sum(1 for g in gaps if g['status'] == 'candidate'),
            'dropped': len(dropped),
        },
    }


def filename(report, ext):
    name = re.sub(r'[\\/:*?"<>|\s]+', '_', report['theme'])[:40] or '选题'
    return '选题建议书_%s_%s.%s' % (name, datetime.now().strftime('%m%d'), ext)


# ---------------- Markdown ----------------

def _basis_lines(gap):
    out = []
    for e in gap['basis']:
        tag = '（位置需人工核对）' if e.get('need_check') else ''
        out.append('  - 《%s》%s 第 %d 页：“%s”%s' % (
            e.get('title', ''), ('（%s）' % e['year']) if e.get('year') else '', int(e.get('page') or 0),
            e.get('quote', ''), tag))
    return out


def to_markdown(report):
    L = ['# 选题建议书', '']
    if report['unreviewed']:
        L += ['> **未经评审**：本版包含全部候选缺口，未经人工逐条评审；引用前请核对证据页码。', '']
    L += ['- 研究主题：%s' % report['theme'],
          '- 生成时间：%s' % report['generated_at'],
          '- 文献：%d 篇（解析成功）' % report['paper_count'],
          '- 选题：%d 个（来自 %d 条缺口）' % (len(report['topics']), len({t['gap']['description'] for t in report['topics']})),
          '']
    for w in report['warnings']:
        L += ['> %s' % w, '']
    for t in report['topics']:
        L += ['## 选题 %d：%s' % (t['no'], t['title']), '',
              '**研究问题**：%s' % t['rq'], '',
              '**立项依据**：%s。%s' % (t['gap']['description'], '置信度：%s。' % t['gap']['confidence']), '']
        if t['basis']:
            L += ['证据：'] + _basis_lines(t) + ['']
        L += ['**创新点**：%s' % t['innovation'], '',
              '**研究设计建议**：%s' % t['design'], '',
              '**文献支撑**：%d 篇' % t['support'], '', '---', '']
    if not report['topics'] and report['dropped']:
        L += ['## 证据不足说明', '']
        L += ['以下缺口因证据校验未通过（片段无法在原文中匹配或支撑文献不足 2 篇）被剔除：', '']
        for d in report['dropped']:
            L += ['- 【%s】%s —— %s' % (d['type'], d['description'], d['reason'])]
        L += ['', '建议：补充更相关的文献、换用可复制文本的 PDF，或调整研究主题后重跑。', '']
    if report['appendix']:
        a = report['appendix_data']
        if a['unadopted']:
            L += ['## 附录 A：未采用缺口', '']
            for u in a['unadopted']:
                L += ['- 【%s｜置信度 %s】%s' % (u['type'], u['confidence'], u['description'])]
            L += ['']
        if a['rejected']:
            L += ['## 附录 B：驳回记录', '']
            for r in a['rejected']:
                L += ['- 【%s】%s —— 驳回理由：%s' % (r['type'], r['description'], r['reason'])]
            L += ['']
        if a['no_topic']:
            L += ['## 附录 C：未生成选题的缺口', '']
            for u in a['no_topic']:
                L += ['- 【%s】%s（选题批失败或被跳过）' % (u['type'], u['description'])]
            L += ['']
    return '\n'.join(L).strip() + '\n'


# ---------------- Word ----------------

def _docx_set_font(run, east='宋体', size=None, bold=None):
    from docx.oxml.ns import qn
    run.font.name = 'Times New Roman'
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn('w:rFonts'))
    if rf is None:
        rf = rpr.makeelement(qn('w:rFonts'), {})
        rpr.append(rf)
    rf.set(qn('w:eastAsia'), east)
    if size:
        run.font.size = size
    if bold is not None:
        run.bold = bold


def to_docx(report):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt, RGBColor

    doc = Document()
    st = doc.styles['Normal']
    st.font.name = 'Times New Roman'
    st.font.size = Pt(10.5)
    from docx.oxml.ns import qn
    st.element.rPr.rFonts.set(qn('w:eastAsia'), '宋体')

    h = doc.add_heading('', level=0)
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _docx_set_font(h.add_run('选题建议书'), '黑体', Pt(20), True)

    if report['unreviewed']:
        p = doc.add_paragraph()
        r = p.add_run('未经评审：本版包含全部候选缺口，未经人工逐条评审；引用前请核对证据页码。')
        _docx_set_font(r, '宋体', Pt(10.5), True)
        r.font.color.rgb = RGBColor(0xB0, 0x30, 0x20)

    meta = [('研究主题', report['theme']), ('生成时间', report['generated_at']),
            ('文献', '%d 篇（解析成功）' % report['paper_count']),
            ('选题', '%d 个' % len(report['topics']))]
    for k, v in meta:
        p = doc.add_paragraph()
        _docx_set_font(p.add_run(k + '：'), '黑体', Pt(10.5), True)
        _docx_set_font(p.add_run(v), '宋体', Pt(10.5))

    for w in report['warnings']:
        p = doc.add_paragraph()
        _docx_set_font(p.add_run('提示：' + w), '宋体', Pt(10.5), True)

    for t in report['topics']:
        hh = doc.add_heading('', level=2)
        _docx_set_font(hh.add_run('选题 %d：%s' % (t['no'], t['title'])), '黑体', Pt(14), True)
        for label, val in (('研究问题', t['rq']), ('创新点', t['innovation']), ('研究设计建议', t['design'])):
            p = doc.add_paragraph()
            _docx_set_font(p.add_run(label + '：'), '黑体', Pt(10.5), True)
            _docx_set_font(p.add_run(val), '宋体', Pt(10.5))
        p = doc.add_paragraph()
        _docx_set_font(p.add_run('立项依据：'), '黑体', Pt(10.5), True)
        _docx_set_font(p.add_run('%s（置信度：%s）' % (t['gap']['description'], t['gap']['confidence'])), '宋体', Pt(10.5))
        for e in t['basis']:
            p = doc.add_paragraph(style='List Bullet')
            txt = '《%s》%s 第 %d 页：“%s”%s' % (e.get('title', ''), ('（%s）' % e['year']) if e.get('year') else '',
                                             int(e.get('page') or 0), e.get('quote', ''),
                                             '（位置需人工核对）' if e.get('need_check') else '')
            _docx_set_font(p.add_run(txt), '宋体', Pt(10))
        p = doc.add_paragraph()
        _docx_set_font(p.add_run('文献支撑：%d 篇' % t['support']), '宋体', Pt(10))

    if not report['topics'] and report['dropped']:
        hh = doc.add_heading('', level=2)
        _docx_set_font(hh.add_run('证据不足说明'), '黑体', Pt(14), True)
        p = doc.add_paragraph()
        _docx_set_font(p.add_run('以下缺口因证据校验未通过（片段无法在原文中匹配或支撑文献不足 2 篇）被剔除：'), '宋体', Pt(10.5))
        for d in report['dropped']:
            p = doc.add_paragraph(style='List Bullet')
            _docx_set_font(p.add_run('【%s】%s —— %s' % (d['type'], d['description'], d['reason'])), '宋体', Pt(10))
        p = doc.add_paragraph()
        _docx_set_font(p.add_run('建议：补充更相关的文献、换用可复制文本的 PDF，或调整研究主题后重跑。'), '宋体', Pt(10.5))

    if report['appendix']:
        a = report['appendix_data']
        for title, items, key in (('附录 A：未采用缺口', a['unadopted'], 'why'),
                                  ('附录 B：驳回记录', a['rejected'], 'reason'),
                                  ('附录 C：未生成选题的缺口', a['no_topic'], None)):
            if not items:
                continue
            hh = doc.add_heading('', level=2)
            _docx_set_font(hh.add_run(title), '黑体', Pt(14), True)
            for it in items:
                p = doc.add_paragraph(style='List Bullet')
                txt = '【%s】%s' % (it['type'], it['description'])
                if key == 'why':
                    txt += '（置信度 %s）' % it.get('confidence', '')
                elif key == 'reason':
                    txt += ' —— 驳回理由：%s' % it.get('reason', '')
                else:
                    txt += '（选题批失败或被跳过）'
                _docx_set_font(p.add_run(txt), '宋体', Pt(10))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------- PDF ----------------

_PDF_FONT = {'cjk': None, 'latin': None, 'cover': None}


def _register_latin():
    '''拉丁字体：中文回退字体通常不含 ASCII 字形，数字/英文需单独指定。'''
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for path in [os.environ.get('PDF_LATIN_FONT_PATH'), '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
                 '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf']:
        if path and os.path.isfile(path):
            try:
                pdfmetrics.registerFont(TTFont('ZhixiLatin', path))
                return 'ZhixiLatin'
            except Exception:
                continue
    return 'Helvetica'


def _pdf_font():
    if _PDF_FONT['cjk']:
        return _PDF_FONT['cjk']
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    candidates = [FONT_PATH, '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',
                  '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
                  '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc']
    for path in candidates:
        if path and os.path.isfile(path) and not path.lower().endswith('.ttc'):
            try:
                pdfmetrics.registerFont(TTFont('ZhixiCN', path))
                face = pdfmetrics.getFont('ZhixiCN').face
                _PDF_FONT.update(cjk='ZhixiCN', latin=_register_latin(), cover=set(face.charToGlyph))
                return 'ZhixiCN'
            except Exception:
                continue
    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    _PDF_FONT.update(cjk='STSong-Light', latin='Helvetica', cover=None)
    return 'STSong-Light'


def _rich(text):
    '''把字体未覆盖的字符（ASCII 字母/数字、弯引号等）切到拉丁字体，避免 PDF 中出现空白字形。'''
    s = str(text)
    cjk = _pdf_font()
    cover = _PDF_FONT['cover']
    if not cover:
        return escape(s)
    latin = _PDF_FONT['latin']
    out, buf, cur = [], [], False

    def flush():
        if buf:
            chunk = escape(''.join(buf))
            out.append(('<font name="%s">%s</font>' % (latin, chunk)) if cur else chunk)
            del buf[:]

    for ch in s:
        want = ord(ch) not in cover
        if want != cur:
            flush()
            cur = want
        buf.append(ch)
    flush()
    return ''.join(out)


def to_pdf(report):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer

    fn = _pdf_font()
    title = ParagraphStyle('t', fontName=fn, fontSize=20, leading=28, alignment=1, spaceAfter=10)
    meta = ParagraphStyle('m', fontName=fn, fontSize=10, leading=17, textColor='#333333')
    warn = ParagraphStyle('w', fontName=fn, fontSize=10, leading=17, textColor='#A03A28', spaceAfter=4)
    h2 = ParagraphStyle('h2', fontName=fn, fontSize=14, leading=21, spaceBefore=14, spaceAfter=6)
    body = ParagraphStyle('b', fontName=fn, fontSize=10.5, leading=17, spaceAfter=3)
    bullet = ParagraphStyle('bl', fontName=fn, fontSize=10, leading=16, leftIndent=14, firstLineIndent=-10, spaceAfter=2)

    def P(text, style=body):
        return Paragraph(_rich(text), style)

    flow = [P('选题建议书', title)]
    if report['unreviewed']:
        flow.append(P('未经评审：本版包含全部候选缺口，未经人工逐条评审；引用前请核对证据页码。', warn))
    flow += [P('研究主题：%s' % report['theme'], meta), P('生成时间：%s' % report['generated_at'], meta),
             P('文献：%d 篇（解析成功）' % report['paper_count'], meta),
             P('选题：%d 个' % len(report['topics']), meta), Spacer(1, 6)]
    for w in report['warnings']:
        flow.append(P('提示：' + w, warn))
    for t in report['topics']:
        flow.append(P('选题 %d：%s' % (t['no'], t['title']), h2))
        flow.append(P('研究问题：%s' % t['rq']))
        flow.append(P('立项依据：%s（置信度：%s）' % (t['gap']['description'], t['gap']['confidence'])))
        for e in t['basis']:
            txt = '• 《%s》%s 第 %d 页：“%s”%s' % (e.get('title', ''), ('（%s）' % e['year']) if e.get('year') else '',
                                             int(e.get('page') or 0), e.get('quote', ''),
                                             '（位置需人工核对）' if e.get('need_check') else '')
            flow.append(P(txt, bullet))
        flow.append(P('创新点：%s' % t['innovation']))
        flow.append(P('研究设计建议：%s' % t['design']))
        flow.append(P('文献支撑：%d 篇' % t['support']))

    if not report['topics'] and report['dropped']:
        flow.append(P('证据不足说明', h2))
        flow.append(P('以下缺口因证据校验未通过（片段无法在原文中匹配或支撑文献不足 2 篇）被剔除：'))
        for d in report['dropped']:
            flow.append(P('• 【%s】%s —— %s' % (d['type'], d['description'], d['reason']), bullet))
        flow.append(P('建议：补充更相关的文献、换用可复制文本的 PDF，或调整研究主题后重跑。'))

    if report['appendix']:
        a = report['appendix_data']
        blocks = [('附录 A：未采用缺口', a['unadopted'], 'why'),
                  ('附录 B：驳回记录', a['rejected'], 'reason'),
                  ('附录 C：未生成选题的缺口', a['no_topic'], None)]
        for title_txt, items, key in blocks:
            if not items:
                continue
            flow.append(P(title_txt, h2))
            for it in items:
                txt = '• 【%s】%s' % (it['type'], it['description'])
                if key == 'why':
                    txt += '（置信度 %s）' % it.get('confidence', '')
                elif key == 'reason':
                    txt += ' —— 驳回理由：%s' % it.get('reason', '')
                else:
                    txt += '（选题批失败或被跳过）'
                flow.append(P(txt, bullet))

    def footer(canv, doc_):
        from reportlab.pdfbase import pdfmetrics
        size = 8.5
        parts = [(_PDF_FONT['cjk'], '第 '), (_PDF_FONT['latin'], str(doc_.page)),
                 (_PDF_FONT['cjk'], ' 页 '), (_PDF_FONT['latin'], '·'), (_PDF_FONT['cjk'], ' 知隙')]
        widths = [pdfmetrics.stringWidth(t, f, size) for f, t in parts]
        x = (A4[0] - sum(widths)) / 2
        canv.saveState()
        canv.setFillColor('#666666')
        for (f, t), w in zip(parts, widths):
            canv.setFont(f, size)
            canv.drawString(x, 12 * mm, t)
            x += w
        canv.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm,
                            topMargin=18 * mm, bottomMargin=18 * mm, title='选题建议书')
    doc.build(flow, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def export_bytes(report, fmt):
    if fmt == 'md':
        return to_markdown(report).encode('utf-8'), 'text/markdown; charset=utf-8', 'md'
    if fmt in ('docx', 'word', 'doc'):
        return to_docx(report), 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'docx'
    if fmt == 'pdf':
        return to_pdf(report), 'application/pdf', 'pdf'
    raise ValueError('不支持的导出格式：' + str(fmt))

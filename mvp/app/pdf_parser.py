'''PDF 解析（W-03）：pypdfium2 逐页取文本（页码=PDF 阅读器页码，从 1 起），失败用 pdfminer.six 兜底；
加密/损坏/无文本/超页数/超时（默认 60s）均返回失败原因而不抛出。
扫描件兜底：本地提取不到文本的页，调用 DeepSeek OCR（POST /v1/tools/ocr，multipart，按页计费），
合并逐页文本并记录 ocr_pages；OCR 文本进入证据时标记 need_check，提示人工核对原文。'''
import json
import os
import re
import threading
import time

import requests

import db
import llm

TIMEOUT_S = int(os.environ.get('PARSE_TIMEOUT_S', '60'))
MAX_PAGES = int(os.environ.get('MAX_PAGES', '300'))
OCR_TIMEOUT_S = int(os.environ.get('OCR_TIMEOUT_S', '200'))
OCR_PRICE_USD_PER_1K = 0.225
USD_CNY = float(os.environ.get('USD_CNY', '7.2'))
CJK = re.compile(r'[一-鿿]')
YEAR = re.compile(r'(?<!\d)(19[5-9]\d|20[0-2]\d)(?!\d)')
BAD_TITLE = re.compile(r'^(untitled|microsoft word|.*\.(docx?|tex|pdf|indd)$)', re.I)
GENERIC_TITLE_RE = re.compile(
    r'^(nberworkingpaperseries|nberworkingpaper(no\.?)?\d*|workingpaperseries|workingpaper(no\.?)?\d*|'
    r'policyresearchworkingpaper\d*|discussionpaperseries|researchworkingpaper\d*|'
    r'staffworkingpaper\d*|technicalreport|whitepaper|nationalbureauofeconomicresearch)$')
PW_MSG = '文件已加密，需要密码；请更换可复制的文本版 PDF'
_OCR_COORD = re.compile(r'\[\[\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\]\]')


class ParseError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


def _is_pw(e):
    s = str(e).lower()
    return 'password' in s or 'encrypt' in s


def _chars(pages):
    return sum(len(p.strip()) for p in pages)


def _precheck(path):
    '''pypdf 预检加密；pypdf 自身异常时不下结论，交给后续解析。返回 reader 或 None。'''
    try:
        from pypdf import PdfReader
        r = PdfReader(path)
        if r.is_encrypted:
            try:
                ok = r.decrypt('')
            except Exception:
                return None
            if not ok:
                raise ParseError('encrypted', PW_MSG)
        return r
    except ParseError:
        raise
    except Exception:
        return None


def _pdfium_pages(path):
    import pypdfium2 as pdfium
    try:
        pdf = pdfium.PdfDocument(path)
    except Exception as e:
        if _is_pw(e):
            raise ParseError('encrypted', PW_MSG)
        raise ParseError('corrupt', '文件损坏或不是有效的 PDF：' + str(e)[:80] + '；请更换可复制的文本版 PDF')
    try:
        n = len(pdf)
        if n > MAX_PAGES:
            raise ParseError('too_many_pages', '共 %d 页，超过单篇 %d 页上限' % (n, MAX_PAGES))
        out = []
        for i in range(n):
            page = pdf[i]
            try:
                tp = page.get_textpage()
                try:
                    out.append(tp.get_text_range() or '')
                finally:
                    tp.close()
            finally:
                page.close()
        return out
    finally:
        pdf.close()


def _pdfminer_pages(path):
    from pdfminer.high_level import extract_text
    try:
        txt = extract_text(path)
    except Exception as e:
        if _is_pw(e):
            raise ParseError('encrypted', PW_MSG)
        raise ParseError('corrupt', '文件损坏或无法解析：' + str(e)[:80] + '；请更换可复制的文本版 PDF')
    parts = txt.split('\f')
    while parts and not parts[-1].strip():
        parts.pop()
    if len(parts) > MAX_PAGES:
        raise ParseError('too_many_pages', '共 %d 页，超过单篇 %d 页上限' % (len(parts), MAX_PAGES))
    return parts


def _lang(text):
    s = re.sub(r'\s+', '', text)
    return '中' if s and len(CJK.findall(s)) / len(s) > 0.1 else '英'


def _title_norm(text):
    return re.sub(r'\s+', '', text or '').lower()


def is_generic_title(text):
    '''通用页眉/系列名不能当论文标题；编号版页眉（如 Policy Research Working Paper 11328）同样识别。'''
    n = _title_norm(text)
    return (not n) or bool(GENERIC_TITLE_RE.match(n))


def is_weak_title(text):
    '''判重时过短或通用的标题不足以作为重复依据。'''
    return is_generic_title(text) or len(_title_norm(text)) < 8


def _first_title(first):
    for line in first.splitlines():
        line = line.strip()
        if (6 <= len(line) <= 200 and not is_generic_title(line) and not BAD_TITLE.match(line)
                and not re.fullmatch(r'[\d\W_]+', line)
                and not re.search(r'https?://|doi\.org|©', line, re.I)):
            return line
    return ''


def _meta(reader, pages, filename):
    '''标题/作者/年份：PDF 元数据 → 首页文本启发式 → 文件名；逐项记录来源。'''
    try:
        md = reader.metadata if reader else None
    except Exception:
        md = None
    src = {}
    title = ''
    t = (getattr(md, 'title', '') or '').strip() if md else ''
    if len(t) >= 4 and not BAD_TITLE.match(t) and not is_generic_title(t):
        title, src['标题'] = t, 'PDF 元数据'
    if not title:
        t = _first_title(pages[0] if pages else '')
        if t:
            title, src['标题'] = t, '首页文本推断'
    if not title:
        title, src['标题'] = os.path.splitext(filename)[0], '文件名'
    authors = (getattr(md, 'author', '') or '').strip() if md else ''
    if authors:
        src['作者'] = 'PDF 元数据'
    year = ''
    ys = YEAR.findall(pages[0][:3000]) if pages else []
    if ys:
        year, src['年份'] = sorted(set(ys), key=lambda y: (ys.count(y), y))[-1], '首页文本推断'
    if not year:
        ys = YEAR.findall(filename)
        if ys:
            year, src['年份'] = ys[0], '文件名'
    if not year and md:
        m = re.search(r'D:(\d{4})', str(md.get('/CreationDate') or ''))
        if m:
            year, src['年份'] = m.group(1), 'PDF 创建日期'
    return {'title': title, 'authors': authors, 'year': year,
            'meta_source': ';'.join('%s=%s' % (k, src.get(k, '未取得')) for k in ('标题', '作者', '年份'))}


class OCRError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _ocr_on():
    v = (db.get_setting('ocr_enabled', os.environ.get('OCR_ENABLED', '1')) or '').strip().lower()
    return v not in ('0', 'false', 'no', 'off')


def save_ocr_setting(enabled):
    db.set_setting('ocr_enabled', '1' if enabled else '0')


def _ocr_url(base):
    b = (base or '').rstrip('/')
    if b.endswith('/chat/completions'):
        b = b[:-len('/chat/completions')].rstrip('/')
    return (b + '/tools/ocr') if b.endswith('/v1') else (b + '/v1/tools/ocr')


def ocr_config():
    c = llm.config()
    return {'enabled': _ocr_on(), 'url': _ocr_url(c['base_url']), 'api_key': c['api_key'],
            'mode': c['mode'], 'timeout': OCR_TIMEOUT_S,
            'price_usd_per_1k': OCR_PRICE_USD_PER_1K,
            'price_cny_per_1k': round(OCR_PRICE_USD_PER_1K * USD_CNY, 4)}


def ocr_public_config():
    c = ocr_config()
    return {'enabled': c['enabled'], 'has_key': bool(c['api_key']), 'url': c['url'],
            'price_usd_per_1k': c['price_usd_per_1k'], 'price_cny_per_1k': c['price_cny_per_1k']}


def _clean_ocr_text(text):
    '''去掉 OCR 版面 token 的坐标与包裹符号，保留文字本身。'''
    t = _OCR_COORD.sub('', text or '')
    for s in ('〖', '〗'):
        t = t.replace(s, '')
    return t


def _ocr_http_error(r):
    try:
        detail = str(((r.json() or {}).get('error') or {}).get('message') or '')[:160]
    except Exception:
        detail = (r.text or '')[:160]
    table = {400: ('ocr_invalid_file', 'OCR 无法识别该文件或参数不正确'),
             401: ('auth_failed', 'OCR API Key 无效'),
             402: ('insufficient_balance', '账户余额不足，OCR 无法计费'),
             403: ('auth_failed', 'OCR API Key 无权限'),
             404: ('ocr_not_supported', '当前 Base URL 未提供 DeepSeek OCR 接口'),
             408: ('ocr_timeout', 'OCR 上传超时'),
             413: ('file_too_large', '文件超过 OCR 100MiB 上限'),
             429: ('rate_limited', 'OCR 并发请求过多'),
             500: ('server_error', 'OCR 服务端错误'),
             503: ('ocr_busy', 'OCR 服务繁忙'),
             504: ('ocr_timeout', 'OCR 处理超时')}
    code, msg = table.get(r.status_code) or ('ocr_failed', 'OCR 请求失败')
    return OCRError(code, '%s（HTTP %d）%s' % (msg, r.status_code, ('：' + detail) if detail else ''))


def _ocr_pages(path, order_id=None):
    '''调用 DeepSeek OCR，返回 {0-based 页序号: 文本}；mock 模式不联网、不计费。'''
    cfg = ocr_config()
    if not cfg['enabled']:
        raise OCRError('ocr_disabled', '扫描件 OCR 已在设置中关闭；请在设置中开启后重试')
    if cfg['mode'] == 'mock':
        if os.environ.get('OCR_MOCK_FAIL'):
            raise OCRError('ocr_mock_failed', '（Mock 注入）OCR 识别失败')
        try:
            from pypdf import PdfReader
            n = len(PdfReader(path).pages)
        except Exception:
            n = 0
        pages = {i: '（Mock OCR）第 %d 页：扫描件识别文本，用于离线测试。' % (i + 1) for i in range(n)}
        db.add_ocr_usage(order_id, n, 0)
        return {'pages': pages, 'page_count': n, 'usage': {}, 'cost_cny': 0.0, 'warnings': []}
    if not cfg['api_key']:
        raise OCRError('no_key', '尚未配置 API Key，无法识别扫描件；请先在设置中填写 DeepSeek API Key')
    try:
        with open(path, 'rb') as f:
            r = requests.post(cfg['url'], headers={'Authorization': 'Bearer ' + cfg['api_key']},
                              files={'file': (os.path.basename(path), f, 'application/pdf')},
                              data={'purpose': 'text_recognition'}, timeout=(10, cfg['timeout']))
    except requests.Timeout:
        raise OCRError('ocr_timeout', 'OCR 超过 %d 秒未完成；请缩小文件或重试' % cfg['timeout'])
    except requests.RequestException as e:
        raise OCRError('ocr_network', 'OCR 网络连接失败：' + str(e)[:120])
    if r.status_code != 200:
        raise _ocr_http_error(r)
    try:
        data = r.json()
    except ValueError:
        raise OCRError('bad_response', 'OCR 返回不是有效 JSON')
    if not isinstance(data, dict):
        raise OCRError('bad_response', 'OCR 返回格式无法识别')
    if data.get('error'):
        msg = str((data['error'] or {}).get('message') or '')[:160]
        raise OCRError('ocr_failed', 'OCR 失败：' + (msg or '未知错误'))
    raw = data.get('pages')
    if not isinstance(raw, list):
        raise OCRError('bad_response', 'OCR 返回缺少 pages 数组')
    pages, warnings = {}, []
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            continue
        try:
            idx = int(p.get('index', i))
        except (TypeError, ValueError):
            idx = i
        pages[idx] = _clean_ocr_text(p.get('text') or '')
        if p.get('finish_reason') == 'length':
            warnings.append('OCR 第 %d 页输出达到长度上限，文本可能不完整' % (idx + 1))
    page_count = int(data.get('page_count') or len(pages))
    cost = page_count * cfg['price_usd_per_1k'] / 1000.0 * USD_CNY
    db.add_ocr_usage(order_id, page_count, cost)
    return {'pages': pages, 'page_count': page_count, 'usage': data.get('usage') or {},
            'cost_cny': round(cost, 4), 'warnings': warnings}


def _do_parse(path, filename):
    reader = _precheck(path)
    pages, err = None, None
    try:
        pages = _pdfium_pages(path)
    except ParseError as e:
        if e.code in ('encrypted', 'too_many_pages'):
            raise
        err = e
    except Exception as e:
        err = ParseError('parse_error', '解析失败：' + str(e)[:80])
    if pages is None or _chars(pages) < 20:
        try:
            alt = _pdfminer_pages(path)
            if _chars(alt) > _chars(pages or []):
                pages = alt
        except ParseError as e:
            if e.code in ('encrypted', 'too_many_pages'):
                raise
            err = err or e
    if pages is None:
        raise err
    return {'pages': pages, 'n_pages': len(pages), 'reader': reader}


def parse_pdf(path, filename=None, timeout=None, order_id=None):
    '''解析一个 PDF。成功：{ok:True,pages:[每页文本],n_pages,lang,title,authors,year,meta_source,parse_ms,
    ocr_pages:[OCR 页],warnings:[]}；失败：{ok:False,error_code,error_msg}。
    本地逐页提取后，仅对无文本页调用 DeepSeek OCR；OCR 失败不覆盖已有文本，但整篇无文本时判失败。'''
    timeout = timeout or TIMEOUT_S
    t0 = time.time()
    filename = filename or os.path.basename(path)
    box = {}

    def work():
        try:
            box['r'] = _do_parse(path, filename)
        except ParseError as e:
            box['e'] = (e.code, e.msg)
        except Exception as e:
            box['e'] = ('parse_error', '解析失败：' + str(e)[:120])

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        return {'ok': False, 'error_code': 'timeout', 'error_msg': '解析超过 %d 秒，已标记失败；请更换可复制的文本版 PDF' % timeout}
    if 'e' in box:
        return {'ok': False, 'error_code': box['e'][0], 'error_msg': box['e'][1]}

    r = box['r']
    pages, reader = r['pages'], r.get('reader')
    needs = [i for i, p in enumerate(pages) if len((p or '').strip()) < 20]
    warnings, ocr_pages = [], []
    if needs:
        try:
            res = _ocr_pages(path, order_id)
            for idx, txt in res['pages'].items():
                if 0 <= idx < len(pages) and len((pages[idx] or '').strip()) < 20:
                    pages[idx] = txt or ''
                    if pages[idx].strip():
                        ocr_pages.append(idx + 1)
            warnings.extend(res.get('warnings') or [])
            if res.get('page_count'):
                warnings.append('OCR 已识别 %d 页，费用约 ¥%.4f' % (res['page_count'], res.get('cost_cny') or 0))
        except OCRError as e:
            if _chars(pages) < 20:
                return {'ok': False, 'error_code': e.code,
                        'error_msg': e.message + '；也可更换可复制的文本版 PDF'}
            warnings.append('部分扫描页 OCR 失败：' + e.message)
    if _chars(pages) < 20:
        return {'ok': False, 'error_code': 'no_text',
                'error_msg': '未提取到可复制文本（疑似扫描件），OCR 也未识别出文本；请更换可复制的文本版 PDF'}
    out = {'ok': True, 'pages': pages, 'n_pages': len(pages),
           'lang': _lang(' '.join(pages[:3])), 'ocr_pages': sorted(set(ocr_pages)),
           'warnings': warnings}
    out.update(_meta(reader, pages, filename))
    if ocr_pages:
        out['meta_source'] += ';OCR=第%s页' % ','.join(str(i) for i in sorted(set(ocr_pages)))
    out['parse_ms'] = int((time.time() - t0) * 1000)
    return out

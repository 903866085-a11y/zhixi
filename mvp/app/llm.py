'''LLM 客户端与 Mock（W-04）：OpenAI 兼容 chat/completions；Base URL / Key / 模型名可配置（页面设置优先于环境变量）。
真实模式：JSON 解析与 schema 校验失败 -> 重试 1 次 -> 仍失败抛 bad_schema（调用方标记该批失败，不产出半成品）；
finish_reason=length -> 抛 truncated（调用方可拆分批次，不用同一 max_tokens 盲目重试）；
网络/超时/限流/5xx -> 重试 2 次；token 与成本累计到订单，达上限（默认 5 元）后中止。
LLM_MODE=mock：离线确定性替身，由调用方提供基于已解析文本的 mock_fn。
故障注入（仅 mock，供容错验收）：LLM_MOCK_FAULT=timeout_once|timeout_always|bad_json_once|bad_json_always，可加 @card 或 @gap 限定任务。
Mock 延时（仅 mock，供并发/恢复验收）：LLM_MOCK_DELAY_S=秒。'''
import json
import os
import re
import threading
import time

import requests

import db


class LLMError(Exception):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


def _num(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


def config():
    return {
        'mode': 'mock' if (os.environ.get('LLM_MODE') or 'real').lower() == 'mock' else 'real',
        'base_url': (db.get_setting('llm_base_url') or os.environ.get('LLM_BASE_URL') or 'https://api.deepseek.com').strip(),
        'api_key': (db.get_setting('llm_api_key') or os.environ.get('LLM_API_KEY') or '').strip(),
        'model': (db.get_setting('llm_model') or os.environ.get('LLM_MODEL') or 'deepseek-chat').strip(),
        'price_in': _num('PRICE_IN_PER_M', 2), 'price_out': _num('PRICE_OUT_PER_M', 8),
        'cost_limit': _num('COST_LIMIT_CNY', 5)}


def public_config():
    c = config()
    k = c['api_key']
    c['api_key'] = '' if not k else ('****' + k[-4:] if len(k) > 8 else '****')
    c['has_key'] = bool(k)
    return c


def save_settings(base_url='', api_key='', model=''):
    for k, v in (('llm_base_url', base_url), ('llm_api_key', api_key), ('llm_model', model)):
        v = (v or '').strip()
        if v and not (k == 'llm_api_key' and v.startswith('****')):
            db.set_setting(k, v)


ADVICE = {'no_key': '在「设置」中填写 API Key', 'auth_failed': '检查 Key 是否正确、是否对该模型有权限',
          'insufficient_balance': '到服务商处充值或更换 Key', 'not_found': '检查 Base URL 与模型名（需 OpenAI 兼容接口）',
          'rate_limited': '稍后重试或降低并发', 'timeout': '检查网络后重试', 'network': '检查网络或 Base URL 后重试',
          'server_error': '服务商暂时不可用，稍后重试', 'bad_response': '确认 Base URL 为 OpenAI 兼容的 chat/completions 接口'}


def _http_error(r):
    s = r.status_code
    try:
        detail = str((r.json().get('error') or {}).get('message') or '')[:100]
    except Exception:
        detail = (r.text or '')[:100]
    table = {401: ('auth_failed', 'API Key 无效'), 403: ('auth_failed', 'API Key 无权限'),
             402: ('insufficient_balance', '账户余额不足或已欠费'), 404: ('not_found', '接口地址或模型名不存在'),
             429: ('rate_limited', '请求过于频繁或额度受限')}
    code, msg = table.get(s) or (('server_error', '服务端错误') if s >= 500 else ('http_%d' % s, '请求失败'))
    return LLMError(code, '%s（HTTP %d）%s' % (msg, s, ('：' + detail) if detail else ''), code in ('rate_limited', 'server_error'))


def _http_chat(cfg, messages, max_tokens, timeout):
    if not cfg['api_key']:
        raise LLMError('no_key', '尚未配置 API Key')
    url = cfg['base_url'].rstrip('/')
    if not url.endswith('/chat/completions'):
        url += '/chat/completions'
    try:
        r = requests.post(url, headers={'Authorization': 'Bearer ' + cfg['api_key'], 'Content-Type': 'application/json'},
                          json={'model': cfg['model'], 'messages': messages, 'temperature': 0.2, 'max_tokens': max_tokens},
                          timeout=timeout)
    except requests.Timeout:
        raise LLMError('timeout', '调用模型超时', True)
    except requests.RequestException as e:
        raise LLMError('network', '网络连接失败：' + str(e)[:100], True)
    if r.status_code != 200:
        raise _http_error(r)
    try:
        data = r.json()
        choice = data['choices'][0]
        text = choice['message']['content'] or ''
        finish = choice.get('finish_reason') or ''
    except Exception:
        raise LLMError('bad_response', '模型返回格式无法识别')
    u = data.get('usage') or {}
    return text, int(u.get('prompt_tokens') or 0), int(u.get('completion_tokens') or 0), finish


def selftest(over=None):
    '''Key 自检：真实发送最小请求（不校验 sk- 前缀）。mock 模式且未提供 Key 时仅说明为离线模式。'''
    cfg, over = config(), over or {}
    for k in ('base_url', 'api_key', 'model'):
        if (over.get(k) or '').strip() and not str(over[k]).startswith('****'):
            cfg[k] = over[k].strip()
    if cfg['mode'] == 'mock' and not (over.get('api_key') or '').strip():
        return {'ok': True, 'mode': 'mock', 'message': '当前为 Mock 离线模式（LLM_MODE=mock），未发起真实请求；真实自检需以真实模式运行并填写 Key'}
    t0 = time.time()
    try:
        _http_chat(cfg, [{'role': 'user', 'content': '只回复 OK'}], 8, 30)
        return {'ok': True, 'mode': 'real', 'message': '自检通过：模型可用（%s，耗时 %.1f 秒）' % (cfg['model'], time.time() - t0)}
    except LLMError as e:
        return {'ok': False, 'mode': 'real', 'code': e.code, 'message': '%s。处理建议：%s' % (e.message, ADVICE.get(e.code, '检查配置后重试'))}


def extract_json(text):
    t = re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip(), flags=re.S)
    try:
        return json.loads(t)
    except ValueError:
        a, b = t.find('{'), t.rfind('}')
        if a >= 0 and b > a:
            return json.loads(t[a:b + 1])
        raise ValueError('no json')


_COST_LOCK = threading.Lock()
_FAULT_COUNT = {}


def add_usage(order_id, tin, tout, cfg):
    cost = (tin * cfg['price_in'] + tout * cfg['price_out']) / 1e6
    with _COST_LOCK:
        db.execute('UPDATE orders SET tokens_in=tokens_in+?, tokens_out=tokens_out+?, cost_cny=cost_cny+? WHERE id=?',
                   (tin, tout, cost, order_id))


def cost_exceeded(order_id, cfg):
    o = db.one('SELECT cost_cny FROM orders WHERE id=?', (order_id,))
    return bool(o and o['cost_cny'] >= cfg['cost_limit'])


def _mock_fault(task):
    spec = os.environ.get('LLM_MOCK_FAULT', '').strip()
    if not spec:
        return None
    kind, _, only = spec.partition('@')
    if only and only != task:
        return None
    n = _FAULT_COUNT.get(spec, 0)
    _FAULT_COUNT[spec] = n + 1
    if kind.endswith('_once') and n > 0:
        return None
    return kind.split('_')[0]


def _call(cfg, task, system, user, mock_fn, max_tokens):
    if cfg['mode'] == 'mock':
        delay = _num('LLM_MOCK_DELAY_S', 0)
        if delay > 0:
            time.sleep(delay)
        f = _mock_fault(task)
        if f == 'timeout':
            raise LLMError('timeout', '（Mock 注入）调用模型超时', True)
        if f == 'bad':
            return '这不是 JSON {', 50, 20, 'stop'
        text = json.dumps(mock_fn(), ensure_ascii=False)
        return text, (len(system) + len(user)) // 2, len(text) // 2, 'stop'
    return _http_chat(cfg, [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}], max_tokens, 120)


def run(order_id, task, system, user, validate, mock_fn, max_tokens=4096):
    '''validate(obj) 通过返回 None，否则返回错误说明；成功返回 obj，失败抛 LLMError（调用方据此标记批失败）。'''
    cfg = config()
    net_fail = schema_fail = 0
    while True:
        if cost_exceeded(order_id, cfg):
            raise LLMError('cost_limit', '累计成本已达上限 ¥%.2f，已中止分析' % cfg['cost_limit'])
        try:
            text, tin, tout, finish = _call(cfg, task, system, user, mock_fn, max_tokens)
        except LLMError as e:
            if e.retryable and net_fail < 2:
                net_fail += 1
                time.sleep(0 if cfg['mode'] == 'mock' else 2 * net_fail)
                continue
            raise
        add_usage(order_id, tin, tout, cfg)
        if finish == 'length':
            raise LLMError('truncated', '模型输出达到 max_tokens=%d 上限被截断；将尝试拆分批次或请降低每批篇数' % max_tokens)
        if finish in ('content_filter', 'insufficient_system_resource'):
            raise LLMError('bad_response', '模型未正常完成（finish_reason=%s）' % finish)
        try:
            obj = extract_json(text)
            err = validate(obj)
        except (ValueError, KeyError, TypeError, AttributeError):
            err = '输出不是有效 JSON 或缺少必需字段'
        if err is None:
            return obj
        if schema_fail < 1:
            schema_fail += 1
            continue
        raise LLMError('bad_schema', '模型输出结构不合格（已重试 1 次）：' + str(err))

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
行知 TripOS 本地服务端
- 托管静态网站（index.html / 图片 / 说明）
- 提供真实酒店 / 景区票务查询代理（避免浏览器 CORS，并保护 API Key）
- 每日缓存，支持手动刷新
- 默认无 Key 时返回「未配置」，前端自动回退到演示行情

运行：
    python server.py --port 8090
或双击 启动网站.bat
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / 'data_config.json'
CACHE_DIR = ROOT / '.cache'
CACHE_DIR.mkdir(exist_ok=True)
DATA_DIR = Path(os.environ.get('TRIPOS_DATA_DIR', str(ROOT / 'data')))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get('TRIPOS_DB', str(DATA_DIR / 'tripos.db')))

PUBLIC_MODE = (os.environ.get('TRIPOS_PUBLIC_MODE', '').strip().lower() in ('1', 'true', 'yes', 'on'))
ADMIN_TOKEN = os.environ.get('TRIPOS_ADMIN_TOKEN', '').strip()
ALLOWED_MODEL_HOSTS = [
    x.strip().lower() for x in os.environ.get('TRIPOS_ALLOWED_MODEL_HOSTS', '').split(',') if x.strip()
]
MODEL_BASE = os.environ.get('TRIPOS_MODEL_BASE', '').strip().rstrip('/')
MODEL_KEY = os.environ.get('TRIPOS_MODEL_KEY', '').strip()
MODEL_NAME = os.environ.get('TRIPOS_MODEL_NAME', '').strip()

DEFAULT_CONFIG = {
    'hotel': {
        'provider': 'rollinggo',
        'apiKey': '',
        'baseUrl': 'https://mcp.rollinggo.cn/mcp',
        'customUrl': '',
        'headers': {},
        'rghPath': '',
    },
    'ticket': {
        'provider': 'aliyun',
        'appCode': '',
        'baseUrl': '',
        'cityId': '',
        'proId': '',
        'customUrl': '',
        'headers': {},
    },
    # 桌面版「模型配置」保存时同步到这里；手机版只读服务端配置。
    'model': {'base': '', 'key': '', 'name': ''},
    'cacheHours': 24,
}

PROVIDERS = {
    'hotel': [
        {'id': 'rgh', 'name': 'RollingGo CLI（本机已登录，免 API Key）'},
        {'id': 'rollinggo', 'name': 'RollingGo 酒店 MCP（免费申请 Key）'},
        {'id': 'custom', 'name': '自定义酒店接口（返回 JSON）'},
        {'id': 'mock', 'name': 'Mock 联调数据（仅测试链路）'},
        {'id': 'none', 'name': '关闭（使用演示行情）'},
    ],
    'ticket': [
        {'id': 'aliyun', 'name': '阿里云景区票务 API（AppCode）'},
        {'id': 'custom', 'name': '自定义票务接口（返回 JSON）'},
        {'id': 'tmap', 'name': '腾讯地图景区信息（需 Key，票价以官方为准）'},
        {'id': 'mock', 'name': 'Mock 联调数据（仅测试链路）'},
        {'id': 'none', 'name': '关闭（使用演示行情）'},
    ],
}

APPLY_URLS = {
    'rollinggo': 'https://travelportal-partner-center.dida.com/register?lang=zh',
    'aliyun': 'https://market.aliyun.com/detail/cmapi00064421',
}

PROVIDER_LABELS = {
    'rgh': 'RollingGo CLI（本机登录）',
    'rollinggo': 'RollingGo 酒店 MCP',
    'aliyun': '阿里云景区票务 API',
    'tmap': '腾讯地图景区信息（票价以官方为准）',
    'custom': '自定义接口',
    'mock': 'Mock 联调数据',
    'none': '未启用',
}


# ---------------------------------------------------------------------------
# 配置 / 缓存
# ---------------------------------------------------------------------------
def deep_merge(base, extra):
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def apply_env_config(cfg):
    """云端部署时用环境变量覆盖本地配置文件，避免把 Key 提交到仓库。"""
    raw = os.environ.get('TRIPOS_DATA_CONFIG_JSON', '').strip()
    if raw:
        try:
            cfg = deep_merge(cfg, json.loads(raw))
        except Exception as e:
            print('TRIPOS_DATA_CONFIG_JSON 解析失败：', e)
    hotel = cfg.setdefault('hotel', {})
    ticket = cfg.setdefault('ticket', {})
    provider = os.environ.get('TRIPOS_HOTEL_PROVIDER', '').strip()
    if provider:
        hotel['provider'] = provider
    key = os.environ.get('ROLLINGGO_API_KEY', '').strip() or os.environ.get('TRIPOS_ROLLINGGO_KEY', '').strip()
    if key:
        hotel['apiKey'] = key
    tprovider = os.environ.get('TRIPOS_TICKET_PROVIDER', '').strip()
    if tprovider:
        ticket['provider'] = tprovider
    appcode = os.environ.get('ALIYUN_APPCODE', '').strip() or os.environ.get('TRIPOS_ALIYUN_APPCODE', '').strip()
    if appcode:
        ticket['appCode'] = appcode
    base = os.environ.get('ALIYUN_BASE_URL', '').strip() or os.environ.get('TRIPOS_ALIYUN_BASE_URL', '').strip()
    if base:
        ticket['baseUrl'] = base
    model = cfg.setdefault('model', {'base': '', 'key': '', 'name': ''})
    if MODEL_BASE:
        model['base'] = MODEL_BASE
    if MODEL_KEY:
        model['key'] = MODEL_KEY
    if MODEL_NAME:
        model['name'] = MODEL_NAME
    return cfg


def load_config():
    cfg = DEFAULT_CONFIG
    if CONFIG_PATH.exists():
        try:
            cfg = deep_merge(DEFAULT_CONFIG, json.loads(CONFIG_PATH.read_text('utf-8')))
        except Exception as e:
            print('读取配置失败：', e)
    return apply_env_config(cfg)


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), 'utf-8')
    # Windows 不支持 chmod 0600；在类 Unix 上尽量收紧权限
    try:
        CONFIG_PATH.chmod(0o600)
    except Exception:
        pass


_RGH_STATUS = {'at': 0.0, 'ok': False}


def find_rgh(cfg=None):
    """Locate the locally installed RollingGo CLI without relying on PATH alone."""
    cfg = cfg or load_config()
    candidates = []
    try:
        configured = ((cfg.get('hotel') or {}).get('rghPath') or '').strip()
        if configured:
            candidates.append(configured)
    except Exception:
        pass
    candidates.append(str(Path.home() / '.dsh' / 'skills' / 'rollinggo-hotel-booking' / 'bin' / 'rgh.exe'))
    found = shutil.which('rgh')
    if found:
        candidates.append(found)
    for candidate in candidates:
        try:
            p = Path(candidate)
            if p.is_file():
                return str(p)
        except Exception:
            pass
    return ''


def run_rgh(args, timeout=60):
    exe = find_rgh()
    if not exe:
        raise RuntimeError('未找到 rgh CLI，请先安装 RollingGo skill')
    command = [exe] + [str(a) for a in args]
    if exe.lower().endswith('.cmd'):
        command = ['cmd.exe', '/c', exe] + [str(a) for a in args]
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    proc = subprocess.run(
        command, cwd=str(ROOT), capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=timeout, creationflags=flags,
    )
    output = (proc.stdout or '') + ('\n' + proc.stderr if proc.stderr else '')
    if proc.returncode != 0:
        raise RuntimeError('rgh 执行失败：' + output.strip()[:320])
    return output


def rgh_logged_in(cfg=None, force=False):
    now = time.time()
    if not force and now - _RGH_STATUS['at'] < 60:
        return bool(_RGH_STATUS['ok'])
    ok = False
    try:
        output = run_rgh(['status'], timeout=25)
        ok = ('已登录' in output) and ('未登录' not in output)
    except Exception:
        ok = False
    _RGH_STATUS['at'] = now
    _RGH_STATUS['ok'] = ok
    return ok


def parse_rgh_json(output):
    """从 CLI 输出中提取 JSON；日志行里也可能出现 { }，不能简单 find('{')。"""
    text = output or ''
    starts = []
    line_start = re.search(r'(?m)^\{', text)
    if line_start:
        starts.append(line_start.start())
    starts.extend(i for i, ch in enumerate(text) if ch == '{')
    for start in dict.fromkeys(starts):
        try:
            return json.loads(text[start:])
        except Exception:
            continue
    raise RuntimeError('RollingGo CLI 未返回可解析的 JSON：' + text[:200])


def place_type_for(place, keyword=''):
    """支持从地级市一直下沉到县/区/镇/州/盟/旗。"""
    if keyword:
        return '景点'
    p = (place or '').strip()
    if re.search(r'(?:自治县|县|区|镇|乡|州|盟|旗|新区|度假区)$', p):
        return '区/县'
    return '城市'


def rgh_hotels(cfg, city, keyword, checkin, nights, size=6):
    place = keyword or city
    place_type = place_type_for(place, keyword)
    args = [
        'search-hotels',
        '--origin-query', (city or '') + (keyword or '') + '酒店',
        '--place', place,
        '--place-type', place_type,
        '--check-in-date', checkin,
        '--stay-nights', str(max(1, int(nights))),
        '--adult-count', '2',
        '--size', str(max(1, min(int(size), 10))),
    ]
    output = run_rgh(args, timeout=80)
    data = parse_rgh_json(output)
    if not data.get('success'):
        raise RuntimeError(data.get('message') or 'RollingGo 搜索失败')
    rows = data.get('hotelInformationList') or []
    items = []
    for h in rows:
        price_obj = h.get('price') or {}
        price = as_number(price_obj.get('lowestPrice') or price_obj.get('price'))
        distance = ''
        dm = h.get('distanceInMeters')
        if isinstance(dm, (int, float)):
            distance = ('距%s %.1f km' % (place, dm / 1000.0)) if dm >= 1000 else ('距%s %d m' % (place, int(dm)))
        tags = h.get('tags') or h.get('hotelAmenities') or []
        if not isinstance(tags, list):
            tags = []
        star = h.get('starRating')
        star_text = (str(star) + ' 星') if star not in (None, '') else '星级以详情页为准'
        items.append({
            'hotelId': str(h.get('hotelId') or h.get('id') or ''),
            'name': h.get('name') or h.get('nameEn') or '酒店',
            'star': star_text,
            'type': h.get('roomType') or '房型以详情页为准',
            'price': price,
            'currency': price_obj.get('currency') or 'CNY',
            'address': h.get('address') or place,
            'distance': distance,
            'rating': as_number(h.get('rating') or h.get('score')),
            'tags': [as_text(t) for t in tags[:6] if as_text(t)],
            'image': as_url(h.get('imageUrl')),
            'bookingUrl': as_url(h.get('bookingUrl')),
            'source': 'RollingGo CLI（本机登录）',
            'mock': False,
        })
    if not items:
        raise RuntimeError('RollingGo 没有返回酒店，请换个地点或日期')
    return items[:size]


def rgh_hotel_detail(cfg, hotel_id='', name='', checkin='', nights=1, room_count=1, adult_count=2):
    """查询酒店房型报价（只读，不锁价、不下单）。"""
    if not hotel_id and not name:
        raise RuntimeError('请提供 hotelId 或酒店名称')
    try:
        checkin_dt = datetime.strptime(checkin, '%Y-%m-%d')
    except Exception:
        checkin_dt = datetime.now() + timedelta(days=1)
        checkin = checkin_dt.strftime('%Y-%m-%d')
    try:
        nights = max(1, min(int(nights or 1), 14))
    except Exception:
        nights = 1
    checkout = (checkin_dt + timedelta(days=nights)).strftime('%Y-%m-%d')
    args = ['hotel-detail', '--check-in-date', checkin, '--check-out-date', checkout,
            '--room-count', str(max(1, min(int(room_count or 1), 8))),
            '--adult-count', str(max(1, min(int(adult_count or 2), 8)))]
    if hotel_id:
        args += ['--hotel-id', str(hotel_id)]
    else:
        args += ['--name', str(name)]
    output = run_rgh(args, timeout=90)
    data = parse_rgh_json(output)
    if not data.get('success'):
        raise RuntimeError(data.get('message') or 'RollingGo 查询酒店详情失败')
    booking = as_url(data.get('bookingUrl'))
    info = []
    for r in (data.get('roomRatePlans') or []):
        if not isinstance(r, dict):
            continue
        room_info = r.get('roomInfo') or {}
        if not isinstance(room_info, dict):
            room_info = {}
        features = []
        if room_info.get('hasWifi'):
            features.append('WiFi')
        if room_info.get('hasWindow'):
            features.append('有窗')
        if room_info.get('size'):
            features.append(str(room_info['size']) + '㎡')
        if room_info.get('floor'):
            features.append(str(room_info['floor']) + '层')
        if room_info.get('smoking'):
            features.append(str(room_info['smoking']))
        info.append({
            'hotelId': str(hotel_id or data.get('hotelId') or ''),
            'hotelName': data.get('name') or name or '酒店',
            'star': (str(data.get('starRating')) + ' 星') if data.get('starRating') not in (None, '') else '星级以详情页为准',
            'roomName': as_text(r.get('roomName') or r.get('ratePlanName') or '房型'),
            'ratePlanName': as_text(r.get('ratePlanName') or ''),
            'ratePlanId': as_text(r.get('ratePlanId') or ''),
            'price': as_number(r.get('averagePrice')),
            'currency': r.get('currency') or 'CNY',
            'bedType': as_text(r.get('bedTypeDescription') or ''),
            'meal': as_text(r.get('mealTypeStr') or ''),
            'cancelable': bool(r.get('cancelable')),
            'cancelPolicy': as_text(r.get('cancelPolicy') or ''),
            'features': features,
            'checkin': checkin,
            'checkout': checkout,
            'bookingUrl': booking,
            'source': 'RollingGo CLI（本机登录）',
            'mock': False,
        })
    if not info:
        raise RuntimeError('该酒店暂未返回可预订房型，请换日期或酒店')
    info.sort(key=lambda x: (x.get('price') is None, x.get('price') or 0))
    return info[:12]


def query_hotel_detail(params):
    cfg = load_config()
    hotel_id = (params.get('hotelId') or '').strip()
    name = (params.get('name') or '').strip()
    checkin = (params.get('checkin') or (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')).strip()
    if not DATE_RE.match(checkin):
        checkin = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')
    try:
        nights = max(1, min(int(params.get('nights') or 1), 14))
    except Exception:
        nights = 1
    refresh = params.get('refresh') in ('1', 'true', 'yes')
    provider = cfg['hotel'].get('provider', 'none')
    base = {
        'ok': True, 'kind': 'hotel-detail', 'provider': provider,
        'label': PROVIDER_LABELS.get(provider, '未启用'),
        'configured': bool(provider == 'rgh' and rgh_logged_in(cfg)),
        'query': {'hotelId': hotel_id, 'name': name, 'checkin': checkin, 'nights': nights},
    }
    if provider != 'rgh' or not base['configured']:
        return dict(base, configured=False, items=[],
                    message='房型详情需要 RollingGo CLI 已登录；请先执行 rgh login')
    key = 'hotel-detail:%s:%s:%s:%s' % (hotel_id, name, checkin, nights)
    if not refresh:
        cached = cache_get(key)
        if cached:
            return dict(base, items=cached['data'], cached=True, updatedAt=cached.get('createdAt'), mock=False)
    try:
        items = rgh_hotel_detail(cfg, hotel_id, name, checkin, nights,
                                 params.get('roomCount') or 1, params.get('adultCount') or 2)
        cache_set(key, items, 0.25)  # 房型价格 15 分钟缓存
        return dict(base, items=items, cached=False, updatedAt=now_iso(), mock=False)
    except Exception as e:
        return dict(base, ok=False, items=[], error=str(e), updatedAt=now_iso())


def public_config(cfg=None):
    cfg = cfg or load_config()
    hotel = cfg['hotel']
    ticket = cfg['ticket']
    hotel_key = bool(hotel.get('apiKey'))
    ticket_key = bool(ticket.get('appCode'))
    hotel_configured = (
        (hotel.get('provider') == 'rgh' and rgh_logged_in(cfg))
        or (hotel.get('provider') == 'rollinggo' and hotel_key)
        or (hotel.get('provider') == 'custom' and hotel.get('customUrl'))
        or hotel.get('provider') == 'mock'
    )
    ticket_configured = (
        (ticket.get('provider') == 'aliyun' and ticket_key and ticket.get('baseUrl'))
        or (ticket.get('provider') == 'custom' and ticket.get('customUrl'))
        or (ticket.get('provider') == 'tmap' and bool(tmap_key()))
        or ticket.get('provider') == 'mock'
    )
    return {
        'ok': True,
        'publicMode': PUBLIC_MODE,
        'editable': not PUBLIC_MODE,
        'hotel': {
            'provider': hotel.get('provider', 'none'),
            'label': PROVIDER_LABELS.get(hotel.get('provider'), '未启用'),
            'configured': bool(hotel_configured),
            'keySaved': hotel_key,
            'baseUrl': hotel.get('baseUrl', ''),
            'customUrl': hotel.get('customUrl', ''),
            'rghPath': find_rgh(cfg) if hotel.get('provider') == 'rgh' else '',
            'mock': hotel.get('provider') == 'mock',
        },
        'ticket': {
            'provider': ticket.get('provider', 'none'),
            'label': PROVIDER_LABELS.get(ticket.get('provider'), '未启用'),
            'configured': bool(ticket_configured),
            'keySaved': ticket_key,
            'baseUrl': ticket.get('baseUrl', ''),
            'customUrl': ticket.get('customUrl', ''),
            'cityId': ticket.get('cityId', ''),
            'proId': ticket.get('proId', ''),
            'mock': ticket.get('provider') == 'mock',
        },
        'model': {
            'configured': bool((cfg.get('model') or {}).get('base') and (cfg.get('model') or {}).get('key') and (cfg.get('model') or {}).get('name')),
            'name': (cfg.get('model') or {}).get('name') or '',
            'base': (cfg.get('model') or {}).get('base') or '',
        },
        'cacheHours': int(cfg.get('cacheHours') or 24),
        'providers': PROVIDERS,
        'applyUrls': APPLY_URLS,
        'serverTime': now_iso(),
    }


def now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def cache_path(key):
    return CACHE_DIR / (hashlib.sha256(key.encode('utf-8')).hexdigest() + '.json')


def cache_get(key):
    p = cache_path(key)
    if not p.exists():
        return None
    try:
        obj = json.loads(p.read_text('utf-8'))
    except Exception:
        return None
    if float(obj.get('expiresAt') or 0) < time.time():
        return None
    return obj


def cache_set(key, data, hours):
    obj = {
        'createdAt': now_iso(),
        'expiresAt': time.time() + max(0.05, min(float(hours or 24), 168.0)) * 3600,
        'data': data,
    }
    cache_path(key).write_text(json.dumps(obj, ensure_ascii=False), 'utf-8')


def cache_clear():
    n = 0
    for p in CACHE_DIR.glob('*.json'):
        try:
            p.unlink()
            n += 1
        except Exception:
            pass
    return n


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------
def http_request(url, method='GET', data=None, headers=None, timeout=30):
    h = {
        'User-Agent': 'TripOS/2.0 (+local travel assistant)',
        'Accept': 'application/json, text/event-stream, */*',
        'Accept-Encoding': 'identity',
    }
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
            return r.status, (r.headers.get('Content-Type') or ''), raw.decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', 'replace') if e.fp else ''
        if e.code == 401:
            raise RuntimeError('上游 HTTP 401：Key 无效或未授权。' + (body[:250] if body else '请检查 Key 是否正确、是否已生效。'))
        if e.code == 403:
            raise RuntimeError('上游 HTTP 403：没有访问权限或配额不足。' + (body[:250] if body else ''))
        raise RuntimeError('上游 HTTP %s：%s' % (e.code, body[:300]))


def http_json(url, method='GET', payload=None, headers=None, timeout=30):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = dict(headers or {})
        headers.setdefault('Content-Type', 'application/json')
    status, ctype, text = http_request(url, method=method, data=data, headers=headers, timeout=timeout)
    try:
        return json.loads(text)
    except Exception:
        raise RuntimeError('上游返回不是 JSON：' + text[:200])


# ---------------------------------------------------------------------------
# 通用解析
# ---------------------------------------------------------------------------
def pick(obj, keys, default=None):
    """递归查找第一个命中的 key。"""
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, '', [], {}):
                return obj[k]
        for v in obj.values():
            got = pick(v, keys)
            if got not in (None, '', [], {}):
                return got
    elif isinstance(obj, list):
        for v in obj[:6]:
            got = pick(v, keys)
            if got not in (None, '', [], {}):
                return got
    return default


def as_number(v):
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r'(\d+(?:\.\d+)?)', v.replace(',', ''))
        if m:
            try:
                return float(m.group(1))
            except Exception:
                pass
    return None


def as_text(v, default=''):
    if v is None:
        return default
    if isinstance(v, (dict, list)):
        try:
            return json.dumps(v, ensure_ascii=False)
        except Exception:
            return default
    return str(v).strip()


def as_url(v):
    s = as_text(v)
    if s.startswith('http://') or s.startswith('https://'):
        return s
    return ''


def collect_dict_lists(obj, out):
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            if any(any(k in x for k in ('name', 'hotelName', 'hotel_name', 'TicketName', 'title')) for x in obj):
                out.append(obj)
        for v in obj:
            collect_dict_lists(v, out)
    elif isinstance(obj, dict):
        for v in obj.values():
            collect_dict_lists(v, out)


def find_items(payload):
    out = []
    collect_dict_lists(payload, out)
    if not out:
        return []
    out.sort(key=len, reverse=True)
    return out[0]


def parse_mcp_response(text):
    """兼容 application/json 与 text/event-stream 两种 MCP 返回。"""
    candidates = []
    try:
        candidates.append(json.loads(text))
    except Exception:
        pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('data:'):
            raw = line[5:].strip()
            if raw and raw != '[DONE]':
                try:
                    candidates.append(json.loads(raw))
                except Exception:
                    pass
    if not candidates:
        raise RuntimeError('无法解析 MCP 返回：' + text[:200])
    payload = candidates[-1]
    if isinstance(payload, dict) and payload.get('error'):
        err = payload['error']
        raise RuntimeError('MCP 错误：' + as_text(err.get('message') if isinstance(err, dict) else err))
    result = payload.get('result', payload) if isinstance(payload, dict) else payload
    # 常见：result.content[].text 里再包一层 JSON 字符串
    def expand(node, depth=0):
        if depth > 4:
            return node
        if isinstance(node, str):
            s = node.strip()
            if s.startswith('{') or s.startswith('['):
                try:
                    return expand(json.loads(s), depth + 1)
                except Exception:
                    return node
        if isinstance(node, dict):
            if 'content' in node and isinstance(node['content'], list):
                parts = []
                for c in node['content']:
                    if isinstance(c, dict) and c.get('text'):
                        parts.append(expand(c['text'], depth + 1))
                if parts:
                    return parts[0] if len(parts) == 1 else parts
            return {k: expand(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [expand(v, depth + 1) for v in node]
        return node
    return expand(result)


def normalize_hotel(x, city=''):
    name = as_text(pick(x, ['hotelName', 'hotel_name', 'name', 'title', 'hotel']))
    if not name:
        return None
    price_raw = pick(x, ['lowestPrice', 'displayPrice', 'salePrice', 'totalPrice', 'price', 'amount', 'priceValue'])
    if isinstance(price_raw, dict):
        price_raw = pick(price_raw, ['lowestPrice', 'amount', 'price', 'totalPrice', 'value'])
    price = as_number(price_raw)
    star = pick(x, ['starRating', 'hotelStar', 'star', 'level', 'category'])
    star_txt = as_text(star)
    if star_txt and star_txt.replace('.', '', 1).isdigit():
        star_txt = star_txt + ' 星'
    address = as_text(pick(x, ['address', 'addressLine', 'location', 'addressText']))
    if isinstance(pick(x, ['address', 'addressLine', 'location']), dict):
        loc = pick(x, ['address', 'addressLine', 'location'])
        address = ' '.join(as_text(loc.get(k)) for k in ('address', 'city', 'district') if loc.get(k))
    booking = as_url(pick(x, ['bookingUrl', 'bookUrl', 'detailUrl', 'deeplink', 'url', 'link']))
    image = as_url(pick(x, ['image', 'img', 'cover', 'picture', 'mainPicture', 'imageUrl']))
    if not image:
        imgs = pick(x, ['images', 'pictures', 'photos'])
        if isinstance(imgs, list) and imgs:
            image = as_url(imgs[0])
    rating = as_number(pick(x, ['rating', 'score', 'reviewScore', 'commentScore']))
    room = as_text(pick(x, ['roomType', 'roomName', 'room', 'type', 'category']), '房型以详情页为准')
    tags = pick(x, ['tags', 'facilities', 'labels', 'hotelTags'])
    if isinstance(tags, list):
        tags = [as_text(t) for t in tags if as_text(t)][:5]
    else:
        tags = [as_text(tags)] if as_text(tags) else []
    distance_raw = pick(x, ['distanceInMeters'])
    if isinstance(distance_raw, (int, float)):
        distance_txt = ('距%s %.1f km' % (city or '目的地', distance_raw / 1000.0)) if distance_raw >= 1000 else ('距%s %d m' % (city or '目的地', int(distance_raw)))
    else:
        distance_txt = as_text(pick(x, ['distance', 'distanceText', 'distanceFromCenter']))
    return {
        'name': name,
        'star': star_txt or '星级以详情页为准',
        'type': room,
        'price': price,
        'currency': 'CNY',
        'address': address or (city + '（详细地址以预订页为准）'),
        'distance': distance_txt,
        'rating': rating,
        'tags': tags,
        'image': image,
        'bookingUrl': booking,
        'source': 'RollingGo 酒店 MCP',
        'mock': False,
    }


TICKET_OFFICIAL_URLS = {
    '上海迪士尼乐园': 'https://www.shanghaidisneyresort.com/tickets/',
    '上海自然博物馆': 'https://www.snhm.org.cn/',
    '上海科技馆': 'https://www.sstm.org.cn/',
    '上海东方明珠': 'https://www.orientalpearltower.com/',
    '东方明珠': 'https://www.orientalpearltower.com/',
    '上海博物馆': 'https://www.shanghaimuseum.net/',
    '成都大熊猫繁育研究基地': 'https://www.panda.org.cn/',
    '熊猫基地': 'https://www.panda.org.cn/',
    '大熊猫': 'https://www.panda.org.cn/',
    '成都武侯祠博物馆': 'https://www.wuhouci.net.cn/',
    '武侯祠': 'https://www.wuhouci.net.cn/',
    '成都杜甫草堂博物馆': 'https://www.cddfct.com/',
    '杜甫草堂': 'https://www.cddfct.com/',
    '成都金沙遗址博物馆': 'https://www.jinshasitemuseum.com/',
    '故宫博物院': 'https://www.dpm.org.cn/',
    '慕田峪长城': 'https://www.mutianyugreatwall.com/',
    '天坛公园': 'https://www.tiantanpark.com/',
}


def ticket_booking_url(name):
    """优先返回景区官方购票/官网，否则返回携程门票搜索结果。"""
    n = (name or '').strip()
    if n in TICKET_OFFICIAL_URLS:
        return TICKET_OFFICIAL_URLS[n]
    for key, url in TICKET_OFFICIAL_URLS.items():
        if key and (key in n or n in key):
            return url
    q = urllib.parse.quote((n or '景区') + ' 门票')
    return 'https://travelsearch.fliggy.com/index.htm?searchType=product&category=SCENIC&pagenum=1&keyword=' + q


def normalize_ticket(x, city='', date=''):
    name = as_text(pick(x, ['TicketName', 'ticketName', 'name', 'title']))
    attraction = as_text(pick(x, ['attraction', 'scenicName', 'sceneryName', 'spotName', 'place']))
    if not name and not attraction:
        return None
    price = as_number(pick(x, ['AmountAdvice', 'channelPrice', 'price', 'salePrice', 'amount']))
    original = as_number(pick(x, ['Amount', 'facePrice', 'originalPrice', 'marketPrice']))
    booking = as_url(pick(x, ['bookingUrl', 'buyUrl', 'url', 'link', 'buyLink']))
    if not booking and attraction:
        booking = ticket_booking_url(attraction)
    return {
        'attraction': attraction or name,
        'name': name or (attraction + '门票'),
        'type': as_text(pick(x, ['type', 'ticketType', 'TicketType']), '门票'),
        'price': price,
        'originalPrice': original,
        'currency': 'CNY',
        'date': date,
        'address': as_text(pick(x, ['address', 'addressText'])),
        'openTime': as_text(pick(x, ['opentime', 'openTime', 'businessHours'])),
        'star': as_text(pick(x, ['star', 'level', 'scenicStar'])),
        'notes': as_text(pick(x, ['notes', 'priceName', 'PriceName', 'attention', 'coupon']), '以景区官方当日政策为准'),
        'bookingUrl': booking,
        'source': '景区票务 API',
        'mock': False,
    }


# ---------------------------------------------------------------------------
# Mock 数据（联调链路用）
# ---------------------------------------------------------------------------
def mock_hotels(city, keyword, checkin, nights):
    city = city or '上海'
    prefix = city if city != '上海' else '上海'
    data = [
        {
            'name': prefix + '外滩华尔道夫酒店', 'star': '5 星', 'type': '豪华江景大床房',
            'price': 2680, 'currency': 'CNY', 'address': prefix + '市中山东一路 2 号',
            'distance': '距外滩 0.2 km', 'rating': 4.9, 'tags': ['江景', '含早', '可取消'],
            'bookingUrl': 'https://www.booking.com/searchresults.html?ss=' + urllib.parse.quote(prefix + '外滩华尔道夫'),
            'image': '', 'source': 'Mock 联调数据', 'mock': True,
        },
        {
            'name': prefix + '和平饭店', 'star': '5 星', 'type': '经典客房',
            'price': 1880, 'currency': 'CNY', 'address': prefix + '市南京东路 20 号',
            'distance': '距外滩 0.1 km', 'rating': 4.8, 'tags': ['历史建筑', '含双早'],
            'bookingUrl': 'https://www.booking.com/searchresults.html?ss=' + urllib.parse.quote(prefix + '和平饭店'),
            'image': '', 'source': 'Mock 联调数据', 'mock': True,
        },
        {
            'name': '全季酒店（南京东路店）', 'star': '舒适型', 'type': '高级大床房',
            'price': 520, 'currency': 'CNY', 'address': prefix + '市黄浦区福建中路 88 号',
            'distance': '步行 5 分钟到南京路', 'rating': 4.6, 'tags': ['含早', '地铁 2/10 号线'],
            'bookingUrl': 'https://www.booking.com/searchresults.html?ss=' + urllib.parse.quote(prefix + '全季南京东路'),
            'image': '', 'source': 'Mock 联调数据', 'mock': True,
        },
        {
            'name': prefix + '迪士尼乐园酒店', 'star': '5 星', 'type': '豪华花园房',
            'price': 2380, 'currency': 'CNY', 'address': prefix + '市浦东新区申迪西路 1009 号',
            'distance': '距迪士尼 1.2 km', 'rating': 4.8, 'tags': ['含双早', '免费班车'],
            'bookingUrl': 'https://www.booking.com/searchresults.html?ss=' + urllib.parse.quote(prefix + '迪士尼乐园酒店'),
            'image': '', 'source': 'Mock 联调数据', 'mock': True,
        },
    ]
    return data


def mock_tickets(city, keyword, date):
    city = city or '上海'
    data = [
        {
            'attraction': (keyword or '上海迪士尼乐园'), 'name': '标准一日票（成人）', 'type': '成人票',
            'price': 475, 'originalPrice': 475, 'currency': 'CNY', 'date': date,
            'address': city, 'openTime': '08:30–20:30', 'star': '5A',
            'notes': '官方 App/小程序购票；早鸟票需提前 7 天，周末与节假日加价',
            'bookingUrl': 'https://www.shanghaidisneyresort.com/', 'source': 'Mock 联调数据', 'mock': True,
        },
        {
            'attraction': (keyword or '上海迪士尼乐园'), 'name': '标准一日票（儿童）', 'type': '儿童票',
            'price': 355, 'originalPrice': 355, 'currency': 'CNY', 'date': date,
            'address': city, 'openTime': '08:30–20:30', 'star': '5A',
            'notes': '儿童身高/年龄标准以官方为准；需实名',
            'bookingUrl': 'https://www.shanghaidisneyresort.com/', 'source': 'Mock 联调数据', 'mock': True,
        },
        {
            'attraction': '上海自然博物馆', 'name': '常设展预约（免费）', 'type': '预约票',
            'price': 0, 'originalPrice': 0, 'currency': 'CNY', 'date': date,
            'address': city + '市静安区北京西路 510 号', 'openTime': '09:00–17:00（周一闭馆）', 'star': '4A',
            'notes': '官方公众号预约；4D 电影约 ¥30/人',
            'bookingUrl': 'https://www.snhm.org.cn/', 'source': 'Mock 联调数据', 'mock': True,
        },
    ]
    return data


# ---------------------------------------------------------------------------
# Provider：RollingGo 酒店 MCP
# ---------------------------------------------------------------------------
def rollinggo_hotels(cfg, city, keyword, checkin, nights, size=6):
    key = (cfg['hotel'].get('apiKey') or '').strip()
    if not key:
        raise RuntimeError('未配置 RollingGo API Key')
    url = (cfg['hotel'].get('baseUrl') or 'https://mcp.rollinggo.cn/mcp').strip()
    place = (keyword or city or '上海').strip()
    place_type = place_type_for(place, keyword)
    args = {
        'originQuery': (city or '') + (keyword or '') + '酒店',
        'place': place,
        'placeType': place_type,
        'checkInParam': {'checkInDate': checkin, 'stayNights': max(1, int(nights))},
        'size': max(1, min(int(size), 20)),
    }
    payload = {
        'jsonrpc': '2.0',
        'method': 'tools/call',
        'params': {'name': 'searchHotels', 'arguments': args},
        'id': 1,
    }
    status, ctype, text = http_request(
        url, method='POST', data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                 'Accept': 'application/json, text/event-stream'},
        timeout=40,
    )
    parsed = parse_mcp_response(text)
    raw_items = find_items(parsed)
    items = []
    for x in raw_items:
        n = normalize_hotel(x, city)
        if n:
            items.append(n)
    if not items:
        raise RuntimeError('RollingGo 返回中未解析到酒店；可稍后重试或检查 Key/接口字段')
    return items[:size]


# ---------------------------------------------------------------------------
# Provider：阿里云景区票务 API
# ---------------------------------------------------------------------------
def _aliyun_search(cfg, city, keyword, date):
    c = cfg['ticket']
    appcode = (c.get('appCode') or '').strip()
    base = (c.get('baseUrl') or '').strip()
    if not appcode or not base:
        raise RuntimeError('未配置阿里云 AppCode 或网关地址')
    qs = {'keyword': keyword or city or '景区', 'page': '1'}
    if c.get('cityId'):
        qs['cityId'] = c['cityId']
    if c.get('proId'):
        qs['proId'] = c['proId']
    # 该云市场接口是 POST /area/scenic-spots，参数走表单；用 GET 会被网关判为 404。
    body = urllib.parse.urlencode(qs).encode('utf-8')
    status, ctype, text = http_request(
        base, method='POST', data=body,
        headers={'Authorization': 'APPCODE ' + appcode,
                 'Content-Type': 'application/x-www-form-urlencoded'},
        timeout=35,
    )
    try:
        payload = json.loads(text)
    except Exception:
        raise RuntimeError('阿里云返回不是 JSON：' + text[:200])
    if str(payload.get('code')) not in ('200', '0', 'None'):
        raise RuntimeError('阿里云接口返回：' + as_text(payload.get('msg') or payload)[:200])
    rows = ((payload.get('data') or {}).get('list') or [])
    items = []
    for spot in rows:
        address = as_text(spot.get('address'))
        area_name = as_text(spot.get('areaName'))
        pro_name = as_text(spot.get('proName'))
        # 阿里云的 keyword 是模糊匹配：搜“迪士尼”会返回四川/山西的“田园迪士尼”。
        # 带城市查询时必须用地址/省市区做二次过滤，宁可不显示价格，也不能报错景区价格。
        if city and city not in ('中国', '全国', '景区'):
            location_text = address + area_name + pro_name
            if location_text and city not in location_text:
                continue
        spot_name = as_text(spot.get('name'))
        # 票务库里混有演出/酒店类商品，不能当成景区门票价格（例如“冰上迪士尼”）。
        if re.search(r'演唱会|音乐会|儿童剧|话剧|剧场|剧院|影院|演出|冰上|酒店|民宿|餐厅', spot_name):
            continue
        base_info = {
            'attraction': spot.get('name') or keyword or city,
            'address': address,
            'openTime': spot.get('opentime') or '',
            'star': spot.get('star') or '',
            'notes': spot.get('attention') or spot.get('coupon') or '',
        }
        groups = spot.get('priceList') or []
        for g in groups:
            for ent in (g.get('entityList') or []):
                items.append({
                    'attraction': base_info['attraction'],
                    'name': ent.get('TicketName') or (base_info['attraction'] + '门票'),
                    'type': g.get('type') or '门票',
                    'price': as_number(ent.get('AmountAdvice') or ent.get('Amount')),
                    'originalPrice': as_number(ent.get('Amount')),
                    'currency': 'CNY',
                    'date': date,
                    'address': base_info['address'],
                    'openTime': base_info['openTime'],
                    'star': base_info['star'],
                    'notes': ' / '.join([x for x in [ent.get('PriceName'), base_info['notes']] if x]) or '以景区官方当日政策为准',
                    'bookingUrl': ticket_booking_url(base_info['attraction']),
                    'source': '阿里云景区票务 API',
                    'mock': False,
                })
        if not groups:
            items.append({
                'attraction': base_info['attraction'],
                'name': base_info['attraction'] + '（票价以官方为准）',
                'type': '景区',
                'price': None,
                'originalPrice': None,
                'currency': 'CNY',
                'date': date,
                'address': base_info['address'],
                'openTime': base_info['openTime'],
                'star': base_info['star'],
                'notes': base_info['notes'] or '该景区未返回在线票价，请以官方渠道为准',
                'bookingUrl': ticket_booking_url(base_info['attraction']),
                'source': '阿里云景区票务 API',
                'mock': False,
            })
    if not items:
        raise RuntimeError('阿里云接口未返回票务数据')
    return items[:12]


def ticket_keyword_variants(keyword, city=''):
    """阿里云对景区全名匹配很严格：上海迪士尼乐园可能查不到，但“迪士尼”能查到。"""
    raw = (keyword or '').strip()
    if not raw:
        return [city or '景区']
    aliases = {
        '上海迪士尼乐园': ['迪士尼', '上海迪士尼'],
        '上海迪士尼': ['迪士尼'],
        '成都大熊猫繁育研究基地': ['大熊猫', '熊猫基地', '成都熊猫'],
        '大熊猫繁育研究基地': ['大熊猫', '熊猫基地'],
        '故宫博物院': ['故宫'],
        '北京故宫博物院': ['故宫'],
        '上海东方明珠': ['东方明珠'],
        '东方明珠广播电视塔': ['东方明珠'],
        '上海海昌海洋公园': ['海昌海洋公园', '海昌'],
    }
    out = []
    def add(v):
        v = (v or '').strip()
        if v and v not in out:
            out.append(v)
    add(raw)
    for k, vals in aliases.items():
        if raw == k or k in raw:
            for v in vals:
                add(v)
    for prefix in [city, '上海', '成都', '北京', '杭州', '西安', '重庆', '广州', '深圳', '南京', '武汉']:
        if prefix and raw.startswith(prefix) and len(raw) > len(prefix) + 1:
            add(raw[len(prefix):])
    for suffix in ['繁育研究基地', '研究基地', '博物院', '博物馆', '风景区', '旅游区', '景区', '景点', '门票', '乐园', '保护区', '公园', '古镇']:
        if raw.endswith(suffix) and len(raw) > len(suffix) + 1:
            add(raw[:-len(suffix)])
    return out[:5]


def aliyun_tickets(cfg, city, keyword, date):
    best = []
    last_error = None
    for kw in ticket_keyword_variants(keyword, city):
        try:
            items = _aliyun_search(cfg, city, kw, date)
            if any(x.get('price') is not None for x in items):
                return items[:12]
            if items and not best:
                best = items
        except Exception as e:
            last_error = e
    if best:
        return best[:12]
    raise last_error or RuntimeError('阿里云接口未返回票务数据')


# ---------------------------------------------------------------------------
# Provider：自定义接口
# ---------------------------------------------------------------------------
def custom_items(cfg, kind, city, keyword, checkin, nights, date):
    c = cfg[kind]
    url = (c.get('customUrl') or '').strip()
    if not url:
        raise RuntimeError('未配置自定义接口 URL')
    url = (url.replace('{city}', urllib.parse.quote(city or ''))
              .replace('{keyword}', urllib.parse.quote(keyword or ''))
              .replace('{checkin}', urllib.parse.quote(checkin or ''))
              .replace('{nights}', str(max(1, int(nights))))
              .replace('{date}', urllib.parse.quote(date or '')))
    headers = c.get('headers') or {}
    payload = http_json(url, headers=headers, timeout=35)
    raw = find_items(payload)
    items = []
    for x in raw:
        n = normalize_hotel(x, city) if kind == 'hotel' else normalize_ticket(x, city, date)
        if n:
            n['source'] = '自定义接口'
            items.append(n)
    if not items:
        raise RuntimeError('自定义接口未解析到数据，请返回包含 name/hotelName/TicketName 的 JSON 数组')
    return items[:12]


# ---------------------------------------------------------------------------
# 查询入口
# ---------------------------------------------------------------------------
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def query_hotels(params):
    cfg = load_config()
    city = (params.get('city') or '上海').strip()
    keyword = (params.get('keyword') or '').strip()
    checkin = (params.get('checkin') or (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')).strip()
    if not DATE_RE.match(checkin):
        checkin = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')
    try:
        nights = max(1, min(int(params.get('nights') or 1), 14))
    except Exception:
        nights = 1
    refresh = params.get('refresh') in ('1', 'true', 'yes')
    provider = cfg['hotel'].get('provider', 'none')
    base = {'ok': True, 'kind': 'hotel', 'provider': provider,
            'label': PROVIDER_LABELS.get(provider, '未启用'),
            'configured': public_config(cfg)['hotel']['configured'],
            'query': {'city': city, 'keyword': keyword, 'checkin': checkin, 'nights': nights},
            'cacheHours': int(cfg.get('cacheHours') or 24)}
    if provider == 'none':
        return dict(base, items=[], message='未启用真实酒店数据源，当前使用演示行情')
    if provider == 'mock':
        return dict(base, items=mock_hotels(city, keyword, checkin, nights), mock=True,
                    updatedAt=now_iso(), cached=False)
    if provider == 'rgh' and not rgh_logged_in(cfg):
        return dict(base, configured=False, items=[],
                    message='RollingGo CLI 尚未登录；请先执行 rgh login 完成授权')
    if provider == 'rollinggo' and not cfg['hotel'].get('apiKey'):
        return dict(base, configured=False, items=[],
                    message='未配置 RollingGo API Key；可在「真实数据源」中填写后实时查询')
    if provider == 'custom' and not cfg['hotel'].get('customUrl'):
        return dict(base, configured=False, items=[],
                    message='未配置自定义酒店接口 URL')
    key = 'hotels:%s:%s:%s:%s:%s:%s' % (provider, city, keyword, checkin, nights, cfg['hotel'].get('baseUrl') or cfg['hotel'].get('customUrl') or cfg['hotel'].get('rghPath') or find_rgh(cfg) or '')
    if not refresh:
        cached = cache_get(key)
        if cached:
            return dict(base, items=cached['data'], cached=True, updatedAt=cached.get('createdAt'), mock=False)
    try:
        if provider == 'rgh':
            items = rgh_hotels(cfg, city, keyword, checkin, nights)
        elif provider == 'rollinggo':
            items = rollinggo_hotels(cfg, city, keyword, checkin, nights)
        elif provider == 'custom':
            items = custom_items(cfg, 'hotel', city, keyword, checkin, nights, '')
        else:
            raise RuntimeError('未知酒店数据源')
        cache_set(key, items, cfg.get('cacheHours') or 24)
        return dict(base, items=items, cached=False, updatedAt=now_iso(), mock=False)
    except Exception as e:
        return dict(base, ok=False, items=[], error=str(e), updatedAt=now_iso())


TMAP_KEY_PATH = Path.home() / '.tencentmap' / 'tempkey.json'


def tmap_key():
    """读取已保存的腾讯位置服务 Key（手动 Key 优先，其次未过期的临时 Key）。"""
    try:
        data = json.loads(TMAP_KEY_PATH.read_text('utf-8'))
    except Exception:
        return ''
    if not isinstance(data, dict):
        return ''
    manual = data.get('__manual__')
    if isinstance(manual, dict) and manual.get('key') and manual.get('status') != 'expired':
        return str(manual['key'])
    for name, entry in data.items():
        if name == '__manual__' or not isinstance(entry, dict):
            continue
        key = entry.get('key')
        expire = entry.get('expire_time') or ''
        if not key or entry.get('status') == 'expired' or not expire:
            continue
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
            try:
                if datetime.strptime(str(expire), fmt) > datetime.now():
                    return str(key)
                break
            except ValueError:
                continue
    return ''


def tmap_spots(cfg, city, keyword, date, page_size=6):
    """腾讯地图 POI 兜底：只提供景区基础信息，不提供门票价格。"""
    key = tmap_key()
    if not key:
        raise RuntimeError('未配置腾讯地图 Key，无法查询景区信息；请先按 tempkey-guide.md 申请')
    qs = {
        'keyword': keyword or city or '景区',
        'boundary': 'region(%s)' % (city or ''),
        'page_size': max(1, min(int(page_size or 6), 20)),
        'page_index': 1,
        'key': key,
    }
    url = 'https://apis.map.qq.com/ws/place/v1/search?' + urllib.parse.urlencode(qs)
    _status, _ctype, body = http_request(url, timeout=25)
    data = json.loads(body)
    if str(data.get('status')) != '0':
        raise RuntimeError('腾讯地图查询失败：' + str(data.get('message') or data.get('info') or data))
    rows = data.get('data') or []
    items = []
    for spot in rows:
        if not isinstance(spot, dict):
            continue
        title = as_text(spot.get('title')) or (keyword or city)
        if re.search(r'酒店|民宿|宾馆|客栈|停车场|售票处|地铁站|检票口|入口|出口|北门|南门|东门|西门|大门|侧门|直通车|公交站|游客中心|服务中心|梦幻世界|明日世界|奇想花园|探险岛|宝藏湾', title):
            continue
        loc = spot.get('location') or {}
        category = as_text(spot.get('category'))
        notes = '腾讯地图景区信息（不含门票价格）；票价、优惠与开放时间以景区官方当日公示为准。'
        if category:
            notes = category + ' · ' + notes
        items.append({
            'attraction': title,
            'name': title + '（票价以官方为准）',
            'type': '景区信息',
            'price': None,
            'originalPrice': None,
            'currency': 'CNY',
            'date': date,
            'address': as_text(spot.get('address')),
            'openTime': '',
            'star': '',
            'notes': notes,
            'poiId': as_text(spot.get('id')),
            'lat': loc.get('lat') if isinstance(loc, dict) else None,
            'lng': loc.get('lng') if isinstance(loc, dict) else None,
            'bookingUrl': ticket_booking_url(title),
            'source': '腾讯地图 POI',
            'mock': False,
        })
    if not items:
        raise RuntimeError('腾讯地图没有返回景区信息，请换个关键词')
    return items[:page_size]


def query_tickets(params):
    cfg = load_config()
    city = (params.get('city') or '上海').strip()
    keyword = (params.get('keyword') or '').strip()
    date = (params.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()
    if not DATE_RE.match(date):
        date = datetime.now().strftime('%Y-%m-%d')
    refresh = params.get('refresh') in ('1', 'true', 'yes')
    provider = cfg['ticket'].get('provider', 'none')
    base = {'ok': True, 'kind': 'ticket', 'provider': provider,
            'label': PROVIDER_LABELS.get(provider, '未启用'),
            'configured': public_config(cfg)['ticket']['configured'],
            'query': {'city': city, 'keyword': keyword, 'date': date},
            'cacheHours': int(cfg.get('cacheHours') or 24)}
    def tmap_fallback(reason):
        try:
            items = tmap_spots(cfg, city, keyword, date)
            return dict(base, ok=True, configured=True, items=items, mock=False,
                        provider='tmap', label=PROVIDER_LABELS['tmap'],
                        cached=False, updatedAt=now_iso(),
                        fallback='tmap', fallbackReason=reason)
        except Exception as te:
            return dict(base, ok=False, configured=False, items=[],
                        error=(reason + '；腾讯地图兜底失败：' + str(te)),
                        updatedAt=now_iso())

    if provider == 'none':
        return dict(base, items=[], message='未启用真实票务数据源，当前使用演示行情')
    if provider == 'mock':
        return dict(base, items=mock_tickets(city, keyword, date), mock=True,
                    updatedAt=now_iso(), cached=False)
    if provider == 'tmap':
        return tmap_fallback('已选择腾讯地图景区信息源')
    if provider == 'aliyun' and not (cfg['ticket'].get('appCode') and cfg['ticket'].get('baseUrl')):
        return tmap_fallback('未配置阿里云 AppCode 或网关地址')
    if provider == 'custom' and not cfg['ticket'].get('customUrl'):
        return tmap_fallback('未配置自定义票务接口 URL')
    key = 'tickets:%s:%s:%s:%s:%s' % (provider, city, keyword, date, cfg['ticket'].get('baseUrl') or cfg['ticket'].get('customUrl') or '')
    if not refresh:
        cached = cache_get(key)
        if cached:
            return dict(base, items=cached['data'], cached=True, updatedAt=cached.get('createdAt'), mock=False)
    try:
        if provider == 'aliyun':
            items = aliyun_tickets(cfg, city, keyword, date)
        elif provider == 'custom':
            items = custom_items(cfg, 'ticket', city, keyword, '', 1, date)
        else:
            raise RuntimeError('未知票务数据源')
        cache_set(key, items, cfg.get('cacheHours') or 24)
        return dict(base, items=items, cached=False, updatedAt=now_iso(), mock=False)
    except Exception as e:
        return tmap_fallback(str(e))


TOOLS_SCHEMA = [
    {
        'type': 'function',
        'function': {
            'name': 'search_hotels',
            'description': (
                '查询真实酒店列表（RollingGo）。返回酒店名称、星级、地址、距离、每晚参考价与 hotelId。'
                '当用户询问酒店价格、住宿推荐，或需要进一步查房型时，先调用本工具取得 hotelId。'
                '本工具只读取公开参考价，不下单、不支付。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'city': {'type': 'string', 'description': '城市/县/区/镇，例如 上海、安吉县、莫干山镇'},
                    'keyword': {'type': 'string', 'description': '具体地点/景点/地铁站；可为空表示按城市查'},
                    'checkin': {'type': 'string', 'description': '入住日期 YYYY-MM-DD；可为空表示明天'},
                    'nights': {'type': 'integer', 'description': '入住晚数，1-14；默认 1'},
                },
                'required': ['city'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_hotel_detail',
            'description': (
                '查询指定酒店的真实房型与报价：房型名、床型、早餐、取消政策、房间面积/楼层、价格。'
                '优先传 search_hotels 返回的 hotelId；只有没有 hotelId 时才用 name 模糊匹配。'
                '价格为 RollingGo 参考展示价，最终以预订页为准；不下单、不锁价、不支付。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'hotelId': {'type': 'string', 'description': '酒店 ID，来自 search_hotels 的 hotelId'},
                    'name': {'type': 'string', 'description': '酒店名称；hotelId 为空时才使用'},
                    'checkin': {'type': 'string', 'description': '入住日期 YYYY-MM-DD'},
                    'nights': {'type': 'integer', 'description': '入住晚数，1-14'},
                    'roomCount': {'type': 'integer', 'description': '房间数，默认 1'},
                    'adultCount': {'type': 'integer', 'description': '每间房成人数，默认 2'},
                },
                'required': [],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_places',
            'description': (
                '查询某城市的景点/景区候选点，返回名称、地址、类型、坐标、参考票价（若有）与链接。'
                '定制新城市行程时先用它发现候选景点，再按距离/主题编排；票价为参考值，以景区官方为准。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'city': {'type': 'string', 'description': '城市/县/区/镇，例如 北京、婺源县、桐庐县'},
                    'keyword': {'type': 'string', 'description': '景点关键词，可为空表示按城市查'},
                    'date': {'type': 'string', 'description': '游玩日期 YYYY-MM-DD；可为空表示今天'},
                },
                'required': ['city'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_tickets',
            'description': (
                '查询景区票务信息。配置票务供应商时返回真实票种与票价；未配置时返回腾讯地图景区基础信息，'
                '此时 price 为 null，必须明确说明“票价以景区官方渠道为准”，不得编造价格。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'city': {'type': 'string', 'description': '城市/县/区/镇，例如 上海、安吉县、莫干山镇'},
                    'keyword': {'type': 'string', 'description': '景区名称，例如 迪士尼'},
                    'date': {'type': 'string', 'description': '游玩日期 YYYY-MM-DD；可为空表示今天'},
                },
                'required': ['city'],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 账号 / 云端画像（SQLite；部署到云主机后即为服务端云端存储）
# ---------------------------------------------------------------------------
def db_conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL UNIQUE,
          salt TEXT NOT NULL,
          pass_hash TEXT NOT NULL,
          created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL,
          created_at INTEGER NOT NULL,
          expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS profiles (
          user_id INTEGER PRIMARY KEY,
          data TEXT NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
        """)


init_db()


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), 150000).hex()
    return salt, digest


def verify_password(password, salt, expected):
    _salt, digest = hash_password(password, salt)
    return secrets.compare_digest(digest, expected)


def make_session(user_id):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with db_conn() as conn:
        conn.execute('DELETE FROM sessions WHERE expires_at <= ?', (now,))
        conn.execute('INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)',
                     (token, user_id, now, now + 30 * 86400))
    return token


def bearer_token(headers):
    value = headers.get('Authorization') or ''
    if value.lower().startswith('bearer '):
        return value[7:].strip()
    return ''


def current_user(handler):
    token = bearer_token(handler.headers)
    if not token:
        return None, None
    now = int(time.time())
    with db_conn() as conn:
        row = conn.execute(
            'SELECT u.id,u.username,s.token,s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?',
            (token,)).fetchone()
        if not row:
            return None, None
        if int(row['expires_at']) <= now:
            conn.execute('DELETE FROM sessions WHERE token=?', (token,))
            return None, None
        return token, row


def default_profile():
    return {'facts': [], 'prefs': [], 'contexts': [], 'firstTripAt': 0, 'updatedAt': 0}


def load_profile_row(user_id):
    with db_conn() as conn:
        row = conn.execute('SELECT data FROM profiles WHERE user_id=?', (user_id,)).fetchone()
    if not row:
        return default_profile()
    try:
        p = json.loads(row['data'])
        return p if isinstance(p, dict) else default_profile()
    except Exception:
        return default_profile()


def save_profile_row(user_id, profile):
    payload = json.dumps(profile, ensure_ascii=False)
    with db_conn() as conn:
        conn.execute('INSERT INTO profiles(user_id,data,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at',
                     (user_id, payload, int(time.time())))


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        return s.getsockname()[0]
    except Exception:
        return '127.0.0.1'
    finally:
        try:
            s.close()
        except Exception:
            pass


class Handler(SimpleHTTPRequestHandler):
    server_version = 'TripOS/2.0'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        print('%s - %s' % (self.address_string(), fmt % args))

    def end_headers(self):
        # 页面改动频繁，禁止浏览器继续使用旧的 index.html / 旧演示逻辑。
        if self.path in ('/', '/index.html'):
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
            self.send_header('Pragma', 'no-cache')
        super().end_headers()

    def origin_allowed(self, origin):
        if not origin:
            return True
        host = self.headers.get('Host', '')
        if origin in ('http://' + host, 'https://' + host):
            return True
        if origin.startswith('http://127.0.0.1:') or origin.startswith('http://localhost:'):
            return True
        allowed = [x.strip() for x in os.environ.get('TRIPOS_ALLOWED_ORIGINS', '').split(',') if x.strip()]
        return origin in allowed

    def cors(self):
        # 同源、本机调试和显式白名单才允许跨域；公网默认同源。
        origin = self.headers.get('Origin') or ''
        if origin and self.origin_allowed(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-TripOS-Admin')

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.cors()
        self.end_headers()
        self.wfile.write(body)

    def proxy_chat(self, data):
        """Forward an OpenAI-compatible chat request and stream the response.

        The browser never needs to reach the model provider directly, so a
        provider that blocks browser CORS still works through this local proxy.
        """
        # 公网/手机版只允许使用服务端保存的模型，避免浏览器传任意地址或密钥。
        saved_model = load_config().get('model') or {}
        if PUBLIC_MODE:
            base = MODEL_BASE or as_text(saved_model.get('base')).strip().rstrip('/')
            key = MODEL_KEY or as_text(saved_model.get('key')).strip()
        else:
            base = (as_text(data.get('base')).strip().rstrip('/') or MODEL_BASE or as_text(saved_model.get('base')).strip().rstrip('/'))
            key = as_text(data.get('key')).strip() or MODEL_KEY or as_text(saved_model.get('key')).strip()
        if not base:
            return self.send_json({'ok': False, 'error': '服务端未配置模型：请设置 TRIPOS_MODEL_BASE / TRIPOS_MODEL_KEY / TRIPOS_MODEL_NAME'}, 503)
        if not base.startswith(('http://', 'https://')):
            return self.send_json({'ok': False, 'error': 'Base URL 必须是 http(s) 地址'}, 400)
        if ALLOWED_MODEL_HOSTS:
            host = (urllib.parse.urlparse(base).hostname or '').lower()
            if host not in ALLOWED_MODEL_HOSTS:
                return self.send_json({'ok': False, 'error': '该模型地址不在服务端白名单内：' + host}, 403)
        payload = {k: v for k, v in data.items() if k not in ('base', 'key')}
        if not payload.get('model'):
            payload['model'] = MODEL_NAME or as_text(saved_model.get('name')).strip()
        if not payload.get('model'):
            return self.send_json({'ok': False, 'error': '服务端未配置模型名：请设置 TRIPOS_MODEL_NAME'}, 503)
        if not payload.get('messages'):
            return self.send_json({'ok': False, 'error': '缺少 messages'}, 400)
        url = base if base.endswith('/chat/completions') else base + '/chat/completions'
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'Accept-Encoding': 'identity',
            'User-Agent': 'TripOS/2.0 local model proxy',
        }
        if key:
            headers['Authorization'] = 'Bearer ' + key
        req = urllib.request.Request(
            url, method='POST', data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers=headers,
        )
        try:
            upstream = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode('utf-8', 'replace')[:600]
            except Exception:
                detail = ''
            return self.send_json({'ok': False, 'error': '上游 HTTP %s：%s' % (e.code, detail)}, 502)
        except Exception as e:
            return self.send_json({'ok': False, 'error': '连接模型失败：%s' % e}, 502)
        self.send_response(200)
        self.send_header('Content-Type', upstream.headers.get('Content-Type') or 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache, no-transform')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self.cors()
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                chunk = upstream.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith('/api/'):
            try:
                params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                if path == '/api/status':
                    cfg = load_config()
                    return self.send_json(dict(public_config(cfg), cacheCount=len(list(CACHE_DIR.glob('*.json')))))
                if path == '/api/mobile-info':
                    host = self.headers.get('X-Forwarded-Host') or self.headers.get('Host') or '127.0.0.1:8090'
                    scheme = self.headers.get('X-Forwarded-Proto') or 'http'
                    public = os.environ.get('TRIPOS_PUBLIC_BASE_URL', '').strip().rstrip('/')
                    if public:
                        base = public
                        lan = base
                    else:
                        base = scheme + '://' + host
                        port = host.rsplit(':', 1)[1] if ':' in host and host.rsplit(':', 1)[1].isdigit() else '8090'
                        if host.split(':')[0] in ('127.0.0.1', 'localhost', '0.0.0.0'):
                            lan = 'http://%s:%s' % (lan_ip(), port)
                        else:
                            lan = base
                    return self.send_json({'ok': True, 'url': base + '/m', 'lanUrl': lan + '/m',
                                           'public': bool(public), 'hasCloud': True})
                if path == '/api/auth/me':
                    token, user = current_user(self)
                    if not user:
                        return self.send_json({'ok': False, 'error': '未登录或登录已过期'}, 401)
                    return self.send_json({'ok': True, 'user': {'id': user['id'], 'username': user['username']}})
                if path == '/api/profile':
                    token, user = current_user(self)
                    if not user:
                        return self.send_json({'ok': False, 'error': '未登录或登录已过期'}, 401)
                    return self.send_json({'ok': True, 'username': user['username'], 'profile': load_profile_row(user['id'])})
                if path == '/api/config':
                    return self.send_json(public_config())
                if path == '/api/hotels':
                    return self.send_json(query_hotels(params))
                if path == '/api/hotel-detail':
                    return self.send_json(query_hotel_detail(params))
                if path == '/api/tickets':
                    return self.send_json(query_tickets(params))
                if path == '/api/tools':
                    return self.send_json({'ok': True, 'tools': TOOLS_SCHEMA})
                if path == '/api/refresh':
                    n = cache_clear()
                    return self.send_json({'ok': True, 'cleared': n, 'serverTime': now_iso()})
                return self.send_json({'ok': False, 'error': '未知 API'}, 404)
            except Exception as e:
                return self.send_json({'ok': False, 'error': str(e)}, 500)
        # 静态文件安全：禁止直接下载配置/服务端源码/缓存
        if path in ('/data_config.json', '/server.py') or path.startswith('/.cache'):
            self.send_error(403, 'Forbidden')
            return
        if path in ('/', '/m', '/mobile'):
            self.path = '/index.html'
        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        origin = self.headers.get('Origin') or ''
        if origin and not self.origin_allowed(origin):
            return self.send_json({'ok': False, 'error': '仅允许同源或白名单页面调用 API'}, 403)
        try:
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
        except Exception as e:
            return self.send_json({'ok': False, 'error': '请求体不是合法 JSON：%s' % e}, 400)
        if path == '/api/auth/register':
            username = (data.get('username') or '').strip()
            password = str(data.get('password') or '')
            if not re.match(r'^[A-Za-z0-9_\u4e00-\u9fa5]{3,32}$', username):
                return self.send_json({'ok': False, 'error': '账号需 3–32 位，仅限中文、字母、数字、下划线'}, 400)
            if len(password) < 6 or len(password) > 128:
                return self.send_json({'ok': False, 'error': '密码需 6–128 位'}, 400)
            salt, pass_hash = hash_password(password)
            try:
                with db_conn() as conn:
                    cur = conn.execute('INSERT INTO users(username,salt,pass_hash,created_at) VALUES(?,?,?,?)',
                                       (username, salt, pass_hash, int(time.time())))
                    user_id = cur.lastrowid
            except sqlite3.IntegrityError:
                return self.send_json({'ok': False, 'error': '账号已存在，请直接登录'}, 409)
            save_profile_row(user_id, default_profile())
            token = make_session(user_id)
            return self.send_json({'ok': True, 'token': token, 'user': {'id': user_id, 'username': username},
                                   'profile': default_profile()}, 201)
        if path == '/api/auth/login':
            username = (data.get('username') or '').strip()
            password = str(data.get('password') or '')
            with db_conn() as conn:
                row = conn.execute('SELECT id,username,salt,pass_hash FROM users WHERE username=?', (username,)).fetchone()
            if not row or not verify_password(password, row['salt'], row['pass_hash']):
                return self.send_json({'ok': False, 'error': '账号或密码不正确'}, 401)
            token = make_session(row['id'])
            return self.send_json({'ok': True, 'token': token, 'user': {'id': row['id'], 'username': row['username']},
                                   'profile': load_profile_row(row['id'])})
        if path == '/api/auth/logout':
            token = bearer_token(self.headers)
            if token:
                with db_conn() as conn:
                    conn.execute('DELETE FROM sessions WHERE token=?', (token,))
            return self.send_json({'ok': True})
        if path == '/api/profile':
            token, user = current_user(self)
            if not user:
                return self.send_json({'ok': False, 'error': '未登录或登录已过期'}, 401)
            profile = data.get('profile')
            if not isinstance(profile, dict):
                return self.send_json({'ok': False, 'error': 'profile 必须是对象'}, 400)
            if len(json.dumps(profile, ensure_ascii=False)) > 200000:
                return self.send_json({'ok': False, 'error': '画像数据过大'}, 413)
            cleaned = {
                'facts': [str(x)[:200] for x in (profile.get('facts') or []) if str(x).strip()][:20],
                'prefs': [str(x)[:200] for x in (profile.get('prefs') or []) if str(x).strip()][:30],
                'contexts': [str(x)[:300] for x in (profile.get('contexts') or []) if str(x).strip()][:10],
                'firstTripAt': int(profile.get('firstTripAt') or 0),
                'updatedAt': int(profile.get('updatedAt') or int(time.time() * 1000)),
            }
            save_profile_row(user['id'], cleaned)
            return self.send_json({'ok': True, 'profile': cleaned, 'savedAt': now_iso()})
        if path == '/api/model-config':
            if PUBLIC_MODE:
                token = self.headers.get('X-TripOS-Admin') or ''
                if not ADMIN_TOKEN or token != ADMIN_TOKEN:
                    return self.send_json({'ok': False, 'error': '公开模式请用 TRIPOS_MODEL_* 环境变量配置模型'}, 403)
            try:
                cfg = load_config()
                model = cfg.setdefault('model', {'base': '', 'key': '', 'name': ''})
                if data.get('clear'):
                    model.update({'base': '', 'key': '', 'name': ''})
                else:
                    if data.get('base') is not None:
                        model['base'] = str(data.get('base') or '').strip().rstrip('/')
                    if data.get('name') is not None:
                        model['name'] = str(data.get('name') or '').strip()
                    key = str(data.get('key') or '').strip()
                    if key:
                        model['key'] = key
                save_config(cfg)
                return self.send_json({'ok': True, 'model': public_config(cfg)['model']})
            except Exception as e:
                return self.send_json({'ok': False, 'error': str(e)}, 500)
        if PUBLIC_MODE and path in ('/api/config', '/api/test'):
            token = self.headers.get('X-TripOS-Admin') or ''
            if not ADMIN_TOKEN or token != ADMIN_TOKEN:
                return self.send_json({'ok': False, 'error': '公开演示模式不允许修改数据源；请由服务端环境变量配置'}, 403)
        if path == '/api/chat':
            return self.proxy_chat(data)
        if path == '/api/config':
            try:
                cfg = load_config()
                for kind in ('hotel', 'ticket'):
                    incoming = data.get(kind) or {}
                    current = cfg.get(kind) or {}
                    for k, v in incoming.items():
                        if k in ('apiKey', 'appCode') and (v is None or str(v).strip() == ''):
                            continue  # 留空 = 保留已保存的 Key
                        if k == 'headers' and isinstance(v, str):
                            try:
                                v = json.loads(v or '{}')
                            except Exception:
                                v = {}
                        current[k] = v
                    cfg[kind] = current
                if 'cacheHours' in data:
                    try:
                        cfg['cacheHours'] = max(1, min(int(data['cacheHours']), 168))
                    except Exception:
                        pass
                save_config(cfg)
                return self.send_json(dict(public_config(cfg), saved=True))
            except Exception as e:
                return self.send_json({'ok': False, 'error': str(e)}, 500)
        if path == '/api/test':
            kind = data.get('kind') or 'all'
            out = {}
            try:
                if kind in ('hotel', 'all'):
                    out['hotel'] = query_hotels({'city': '上海', 'keyword': '外滩', 'checkin': (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d'), 'nights': '1', 'refresh': '1'})
                if kind in ('ticket', 'all'):
                    out['ticket'] = query_tickets({'city': '上海', 'keyword': '东方明珠', 'date': datetime.now().strftime('%Y-%m-%d'), 'refresh': '1'})
                return self.send_json({'ok': True, 'results': out})
            except Exception as e:
                return self.send_json({'ok': False, 'error': str(e)}, 500)
        return self.send_json({'ok': False, 'error': '未知 API'}, 404)


def main():
    parser = argparse.ArgumentParser(description='行知 TripOS 本地服务')
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '8090')))
    parser.add_argument('--host', default=os.environ.get('HOST', '127.0.0.1'))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print('=' * 58)
    print('  行知 TripOS 本地服务已启动')
    print('  网站：http://%s:%s/' % (args.host, args.port))
    print('  接口：/api/status /api/hotels /api/tickets /api/config')
    print('  真实数据源：点击页面右上角「数据源」配置 API Key')
    print('  配置保存在：%s' % CONFIG_PATH)
    print('=' * 58)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""
每天自动更新 data/data.json。由 .github/workflows/update-data.yml 在交易日收盘后运行，也可以手动运行：
    python3 scripts/update_data.py

数据来源（都是公开网页接口，不需要账号）：
  - 天天基金 pingzhongdata：基金净值历史、规模、基金经理  → 算出近1年/近3年/今年以来收益、近3年最大回撤、逐年收益
  - 蛋卷基金 指数估值：沪深300、中证A500、红利低波、标普500、纳指100 的市盈率、估值百分位、股息率
  - 东方财富 数据中心：中国 10 年期国债收益率；FRED：美国 10 年期国债收益率
  - 东方财富 行情：指数月线 → 逐年涨跌

任何一个来源失败，都保留 data.json 里上一次的数字，不会把好数据覆盖成空。
不变的信息（费率、经理任职时间、公告提示）写在 data/seed.json 里，手动维护。
"""
import json, re, os, sys, time, datetime, urllib.request, urllib.error, zoneinfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data', 'data.json')
SEED = os.path.join(ROOT, 'data', 'seed.json')
CONFIG = os.path.join(ROOT, 'config.js')

UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'
TZ = datetime.timezone(datetime.timedelta(hours=8))
NOW = datetime.datetime.now(TZ)
status = {}


def get(url, referer=None, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Referer': referer or 'https://fund.eastmoney.com/'})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception as e:  # noqa: BLE001 - network errors of every kind
            last = e
            time.sleep(2 * (attempt + 1))
    raise last


def load(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def fund_codes():
    """读 config.js 里的基金代码，保证名单只在一个地方维护。"""
    with open(CONFIG, encoding='utf-8') as f:
        return re.findall(r"code:\s*'(\d{6})'", f.read())


# ---------- 基金 ----------
def js_var(src, name):
    m = re.search(r'var\s+' + re.escape(name) + r'\s*=\s*(.*?);\s*(?:/\*|var\s|$)', src, re.S)
    if not m:
        return None
    raw = m.group(1).strip()
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return raw.strip('"')


def ms_to_date(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, TZ).date()


def value_on_or_before(series, day):
    """series: [(date, value)] 升序。返回 day 当天或之前最近的值。"""
    v = None
    for d, x in series:
        if d > day:
            break
        v = x
    return v


def pct(a, b):
    return None if a is None or b in (None, 0) else round((a / b - 1) * 100, 2)


def max_drawdown(series):
    peak, mdd = None, 0.0
    for _, v in series:
        peak = v if peak is None or v > peak else peak
        if peak:
            mdd = min(mdd, v / peak - 1)
    return round(mdd * 100, 2)


def fetch_fund(code):
    src = get(f'https://fund.eastmoney.com/pingzhongdata/{code}.js?v={int(time.time())}')
    out = {'code': code}
    name = js_var(src, 'fS_name')
    if name:
        out['name'] = name

    nav = js_var(src, 'Data_netWorthTrend') or []
    acc = js_var(src, 'Data_ACWorthTrend') or []
    if nav:
        last = nav[-1]
        out['nav'] = round(float(last['y']), 4)
        out['navDate'] = ms_to_date(last['x']).isoformat()

    # 用“复权净值”算收益：分红按再投资算（和指数全收益、支付宝的收益率口径一致）。
    # 不能直接用累计净值：累计净值 = 单位净值 + 历史分红，分红没有再投资，涨跌百分比会被算小。
    series = adjusted_series(nav, acc)

    money = js_var(src, 'Data_sevenDaysYearIncome')
    if money and not series:  # 货币基金：只有七日年化
        last = money[-1]
        out['yield7d'] = round(float(last[1]), 3)
        out['navDate'] = ms_to_date(last[0]).isoformat()

    if series:
        end_d, end_v = series[-1]
        def back(days=0, years=0):
            d = end_d.replace(year=end_d.year - years) if years else end_d - datetime.timedelta(days=days)
            return value_on_or_before(series, d) if series[0][0] <= d else None
        out['ret1y'] = pct(end_v, back(years=1))
        out['ret3y'] = pct(end_v, back(years=3))
        ytd_base = value_on_or_before(series, datetime.date(end_d.year - 1, 12, 31))
        out['retYtd'] = pct(end_v, ytd_base)
        three = [p for p in series if p[0] >= end_d.replace(year=end_d.year - 3)]
        out['maxDd3y'] = max_drawdown(three) if len(three) > 30 else None
        out['retDate'] = end_d.isoformat()
        out['inception'] = series[0][0].isoformat()
        # 逐年收益（完整年份 + 今年以来）
        yr = []
        for y in range(max(series[0][0].year + 1, end_d.year - 5), end_d.year + 1):
            b = value_on_or_before(series, datetime.date(y - 1, 12, 31))
            e = value_on_or_before(series, datetime.date(y, 12, 31))
            if b and e:
                yr.append({'year': y, 'ret': pct(e, b), **({'label': f'{y}至今', 'note': '今年以来'} if y == end_d.year else {})})
        out['yearRets'] = yr
        # 近3年净值走势，按周抽样，用于详情页曲线
        pts, last_week = [], None
        for d, v in three:
            wk = d.isocalendar()[:2]
            if wk != last_week:
                pts.append([d.isoformat(), round(v, 4)])
                last_week = wk
            else:
                pts[-1] = [d.isoformat(), round(v, 4)]
        out['curve'] = pts

    scale = js_var(src, 'Data_fluctuationScale')
    if isinstance(scale, dict) and scale.get('series'):
        out['scaleYi'] = round(float(scale['series'][-1]['y']), 2)
        cats = scale.get('categories') or []
        if cats:
            out['scaleDate'] = cats[-1]

    mgr = js_var(src, 'Data_currentFundManager')
    if isinstance(mgr, list) and mgr:
        out['manager'] = '、'.join(m.get('name', '') for m in mgr if m.get('name'))
    return {k: v for k, v in out.items() if v is not None}


def adjusted_series(nav, acc):
    """单位净值 + 每日增长率连乘出复权净值；没有增长率的日子，用累计净值算出当天分红再折算。"""
    acc_by = {}
    for p in acc or []:
        if p and len(p) >= 2 and p[1] is not None:
            acc_by[ms_to_date(p[0])] = float(p[1])
    rows = {}
    for p in nav or []:
        try:
            d, y = ms_to_date(p['x']), float(p['y'])
        except (KeyError, TypeError, ValueError):
            continue
        if y > 0:
            rows[d] = (y, p.get('equityReturn'))   # 按日期去重，后面的覆盖前面的
    out, prev_y, v, ref = [], None, None, None   # ref：上一个单位净值和累计净值都有的日子，用来算这段时间的分红
    for d in sorted(rows):
        y, er = rows[d]
        a1 = acc_by.get(d)
        if v is None:
            v = y
            if a1 is not None:
                ref = (y, a1)
        else:
            # 平时用净值和当天分红精确算；和网站给的日增长率差太多（份额折算、拆分）时，用日增长率
            div = 0.0
            if a1 is not None and ref is not None:
                div = max(0.0, (a1 - ref[1]) - (y - ref[0]))   # 中间缺累计净值的日子，分红在这里一起补上
            ratio = (y + div) / prev_y
            try:
                r_er = 1 + float(er) / 100 if er not in (None, '') else None
            except (TypeError, ValueError):
                r_er = None
            if r_er is not None and 0.5 < r_er < 1.5 and abs(ratio - r_er) > 0.01:
                ratio = r_er
            elif r_er is None and ratio < 0.7 and a1 is not None and ref is not None and ref[1] > 0:
                ratio = max(ratio, a1 / ref[1])   # 没有日增长率、又跌得离谱：多半是份额拆分，至少按累计净值的涨跌算
            v *= ratio
        if a1 is not None:
            ref = (y, a1)
        out.append((d, v))
        prev_y = y
    if not out:   # 没有单位净值时退回累计净值
        out = [(d, x) for d, x in sorted(acc_by.items())]
    return out


def fetch_fees(code):
    """天天基金“费率”页：管理费、托管费、销售服务费（年化 %），申购状态和单日限购额度。"""
    html = get(f'https://fundf10.eastmoney.com/jjfl_{code}.html', referer='https://fundf10.eastmoney.com/')
    text = re.sub(r'<[^>]+>', ' ', html)
    text = re.sub(r'&nbsp;|\s+', ' ', text)
    out = {}
    for key, label in (('mgmtFee', '管理费率'), ('custFee', '托管费率'), ('salesFee', '销售服务费率')):
        m = re.search(label + r'\s*([\d.]+)\s*%', text)
        if m:
            out[key] = round(float(m.group(1)), 4)
        elif key == 'salesFee' and re.search(label + r'\s*(---|--|-)', text):
            out[key] = 0.0
    # 只在“交易状态”后面一小段里找状态和限额，避免把页面别处（比如旧公告）的数字当成现在的限购
    i = text.find('交易状态')
    zone = text[i:i + 120] if i >= 0 else ''
    status = re.search(r'(暂停申购|暂停大额申购|限大额|开放申购|场内交易|认购期)', zone)
    cap = re.search(r'(?:单日累计购买上限|单日累计申购上限|单个账户单日累计申购.*?不超过|日累计申购限额)\s*([\d,.]+)\s*(万元|元)', zone)
    if status:
        out['buyStatus'] = status.group(1)
        if out['buyStatus'] == '暂停申购' and cap:
            out['buyStatus'] = '限额申购'   # 天天基金写“暂停申购（单日上限 10 元）”，其实是每天还能买一点
    if cap:
        amt = float(cap.group(1).replace(',', '')) * (10000 if cap.group(2) == '万元' else 1)
        out['buyCap'] = amt
        out['limit'] = f"单日限购 {amt:,.0f} 元" if amt < 1e6 else f"单日限购 {amt / 10000:,.0f} 万元"
    elif status and status.group(1) == '暂停申购':
        out['limit'] = '暂停申购'
    if out:
        out['feeDate'] = NOW.date().isoformat()
    status_snip = text[max(0, text.find('交易状态')):][:120] if '交易状态' in text else ''
    return out, status_snip


# ---------- 市场 ----------
# ---------- 基金档案（和天天基金基金页一样的各项数值） ----------
# 联接基金自己几乎不直接持股，重仓股看它买的那只 ETF；工银黄金 ETF 持有的是黄金，没有股票持仓。
TARGET_ETF = {'460300': '510300', '006131': '510300', '022459': '159361', '007466': '512890',
              '050025': '513500', '161130': '159696', '270042': '159941'}
# 跟踪的指数在蛋卷估值表里的代码（A500 蛋卷没有估值）
DJ_INDEX = {'460300': 'SH000300', '006131': 'SH000300', '007466': 'CSIH30269',
            '050025': 'SP500', '161125': 'SP500', '161130': 'NDX', '270042': 'NDX'}
RISK = {'1': '低风险', '2': '中低风险', '3': '中风险', '4': '中高风险', '5': '高风险'}
F10 = 'https://fundf10.eastmoney.com/'


def html_text(h):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', h).replace('&nbsp;', ' ')).strip()


def num(s):
    m = re.search(r'-?\d+(?:,\d{3})*(?:\.\d+)?', s or '')
    return float(m.group().replace(',', '')) if m else None


def first_table_rows(html):
    """第一张表（最新一期）的各行，每行是单元格文字列表；第一行是表头。"""
    m = re.search(r'<table[^>]*>(.*?)</table>', html, re.S)
    if not m:
        return []
    rows = []
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', m.group(1), re.S):
        cells = [html_text(c) for c in re.findall(r'<t[hd][^>]*>(.*?)</t[hd]>', tr, re.S)]
        if cells:
            rows.append(cells)
    return rows


def fetch_holdings(code, kind):
    """kind='jjcc' 前十大股票，'zqcc' 前五大债券。返回 (截止日期, [{code,name,pct}])。"""
    src = get(f'{F10}FundArchivesDatas.aspx?type={kind}&code={code}&topline=10&year=&month=', referer=F10)
    date = re.search(r'截止至：\s*(?:<[^>]+>\s*)*(\d{4}-\d{2}-\d{2})', src)
    rows = first_table_rows(src)
    if len(rows) < 2:
        return None, []
    head = rows[0]
    ci = next(i for i, h in enumerate(head) if '代码' in h)
    ni = next(i for i, h in enumerate(head) if '名称' in h)
    pi = next(i for i, h in enumerate(head) if '占净值' in h)
    out = []
    for r in rows[1:11]:
        if len(r) > pi:
            out.append({'code': r[ci], 'name': r[ni], 'pct': num(r[pi])})
    return (date.group(1) if date else None), out


def fetch_profile(code):
    """基金页上的其他数值：累计净值、日涨跌、阶段涨幅和同类排名、风险指标、持仓、分红、持有人结构等。"""
    prof = {}
    d = json.loads(get('https://fundmobapi.eastmoney.com/FundMApi/FundBaseTypeInformation.ashx'
                       f'?FCODE={code}&deviceid=1&plat=Android&product=EFund&version=6.6.6'))['Datas'] or {}
    prof.update({
        'navDate': d.get('FSRQ'), 'nav': num(d.get('DWJZ')), 'accNav': num(d.get('LJJZ')), 'chg1d': num(d.get('RZDF')),
        'type': d.get('FTYPE'), 'risk': RISK.get(str(d.get('RISKLEVEL'))), 'company': d.get('JJGS'),
        'buy': d.get('SGZT'), 'sell': d.get('SHZT'), 'minBuy': num(d.get('MINSG')),
        'buyFee': num(d.get('SOURCERATE')), 'buyFeeNow': num(d.get('RATE')),
        'sharesYi': round(num(d.get('FEGM')) / 1e8, 2) if num(d.get('FEGM')) else None,
        'issue': (d.get('ISSBDATE') or '')[:10] or None,
    })

    # 阶段涨幅、同类平均、沪深300、同类排名、四分位
    src = get(f'{F10}FundArchivesDatas.aspx?type=jdzf&code={code}', referer=F10)
    stages = []
    for ul in re.findall(r"<ul><li class='title'>(.*?)</ul>", src, re.S):
        lis = [html_text(x) for x in re.findall(r'<li[^>]*>(.*?)</li>', "<li>" + ul, re.S)]
        sifen = re.search(r"class='sifen'>([^<]*)<", ul)
        if len(lis) >= 5 and lis[0]:
            rank = re.findall(r'\d+', lis[4])
            stages.append({'k': lis[0], 'ret': num(lis[1]), 'avg': num(lis[2]), 'hs300': num(lis[3]),
                           'rank': int(rank[0]) if len(rank) >= 2 else None, 'of': int(rank[1]) if len(rank) >= 2 else None,
                           'q': (sifen.group(1).strip() if sifen else '') or None})
    prof['stages'] = stages

    # 风险指标：标准差、夏普比率、信息比率（近1/2/3年），跟踪误差
    src = get(f'{F10}tsdata_{code}.html', referer=F10)
    for t in re.findall(r'<table[^>]*>(.*?)</table>', src, re.S):
        tx = html_text(t)
        if tx.startswith('基金风险指标'):
            risk = {}
            for name, key in (('标准差', 'std'), ('夏普比率', 'sharpe'), ('信息比率', 'info')):
                m = re.search(name + r'((?:\s+-?[\d.]+%?|\s+--)+)', tx)
                if m:
                    risk[key] = [num(x) for x in m.group(1).split()]
            prof['riskStats'] = risk
        elif tx.startswith('跟踪指数'):
            m = re.match(r'跟踪指数 年化跟踪误差 同类平均跟踪误差 (.+?) (-?[\d.]+%|--) (-?[\d.]+%|--)', tx)
            if m:
                prof['track'] = {'index': m.group(1), 'err': num(m.group(2)), 'avg': num(m.group(3))}

    # 资产配置、持有人结构、天天基金评分（基金页 js 里）
    pz = get(f'https://fund.eastmoney.com/pingzhongdata/{code}.js?v={int(time.time())}')
    aa = js_var(pz, 'Data_assetAllocation')
    if isinstance(aa, dict) and aa.get('categories'):
        last = {s['name']: s['data'][-1] for s in aa.get('series', []) if s.get('data')}
        prof['alloc'] = {'date': aa['categories'][-1], 'stock': last.get('股票占净比'), 'bond': last.get('债券占净比'),
                         'cash': last.get('现金占净比'), 'netYi': last.get('净资产')}
    hs = js_var(pz, 'Data_holderStructure')
    if isinstance(hs, dict) and hs.get('categories'):
        last = {s['name']: s['data'][-1] for s in hs.get('series', []) if s.get('data')}
        prof['holders'] = {'date': hs['categories'][-1], 'inst': last.get('机构持有比例'), 'person': last.get('个人持有比例')}
    pe = js_var(pz, 'Data_performanceEvaluation')
    if isinstance(pe, dict) and pe.get('avr') not in (None, '', '--'):
        prof['ttScore'] = {'avg': num(str(pe['avr'])), 'parts': [[c, v] for c, v in zip(pe.get('categories') or [], pe.get('data') or [])]}

    # 持仓：股票前十（联接基金看它买的 ETF），债券前五
    holder = TARGET_ETF.get(code, code)
    date, stocks = fetch_holdings(holder, 'jjcc')
    if stocks:
        prof['stocks'] = {'date': date, 'via': holder if holder != code else None, 'items': stocks}
    date, bonds = fetch_holdings(code, 'zqcc')
    if bonds and (prof.get('alloc') or {}).get('bond'):   # 最新一期没有债券时，不显示更早一期的债券
        prof['bonds'] = {'date': date, 'items': bonds[:5]}

    # 分红记录（最近 5 次）
    src = get(f'{F10}fhsp_{code}.html', referer=F10)
    divs = []
    for t in re.findall(r'<table[^>]*>(.*?)</table>', src, re.S):
        if '每10份分红' not in t and '每份分红' not in t:
            continue
        for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', t, re.S)[1:6]:
            c = [html_text(x) for x in re.findall(r'<td[^>]*>(.*?)</td>', tr, re.S)]
            if len(c) >= 4 and re.match(r'\d{4}-\d{2}-\d{2}', c[2]):
                cash = re.search(r'派现金\s*([\d.]+)', c[3])
                divs.append({'d': c[2], 'per10': float(cash.group(1)) if cash else None})
        break
    prof['dividends'] = divs
    if code in DJ_INDEX:
        prof['djIndex'] = DJ_INDEX[code]
    return {k: v for k, v in prof.items() if v not in (None, [], {})}


def fetch_valuations():
    src = get('https://danjuanfunds.com/djapi/index_eva/dj', referer='https://danjuanfunds.com/djmodule/value-center')
    items = json.loads(src)['data']['items']
    want = {'SH000300': 'hs300', 'CSI000510': 'a500', 'SH000510': 'a500', 'CSIH30269': 'divLowVol', 'SP500': 'sp500', 'NDX': 'ndx'}
    out = {}
    for it in items:
        key = want.get(it.get('index_code'))
        if not key:
            continue
        date = it.get('date') or NOW.date().isoformat()
        if isinstance(date, (int, float)):
            date = ms_to_date(date).isoformat()
        elif re.fullmatch(r'\d{2}-\d{2}', str(date)):  # 蛋卷只给“月-日”，补上年份（跨年时用去年）
            mo = int(str(date)[:2])
            date = f'{NOW.year - (1 if mo > NOW.month else 0)}-{date}'
        if key in out:
            continue
        out[key] = {
            'pe': round(float(it['pe']), 2) if it.get('pe') is not None else None,
            'pePct10y': round(float(it['pe_percentile']) * 100, 1) if it.get('pe_percentile') is not None else None,
            'dy': round(float(it['yeild']) * 100, 2) if it.get('yeild') is not None else None,
            'date': date, 'src': 'https://danjuanfunds.com/djmodule/value-center'
        }
    status['valuationCodes'] = ','.join(sorted(str(it.get('index_code')) for it in items))[:2000]
    idx = {}
    for it in items:
        c = it.get('index_code')
        if c not in set(DJ_INDEX.values()):
            continue
        r = lambda k, m=1: round(float(it[k]) * m, 2) if it.get(k) not in (None, 0) else None
        idx[c] = {'name': it.get('name'), 'pe': r('pe'), 'pePct': r('pe_percentile', 100), 'pb': r('pb'),
                  'pbPct': r('pb_percentile', 100), 'dy': r('yeild', 100), 'roe': r('roe', 100),
                  'eva': {'low': '低估', 'mid': '正常', 'high': '高估'}.get(it.get('eva_type')),
                  'use': 'pb' if it.get('pb_flag') else 'pe'}  # 蛋卷对这个指数用 PE 还是 PB 判断高低
    out['idxVal'] = idx
    return out


def fetch_ust10y():
    """美国 10 年期国债收益率。先试美国财政部官网的每日收益率曲线（CSV），不行再试 FRED 的 DGS10。"""
    errors = []
    for year in (NOW.year, NOW.year - 1):
        try:
            url = ('https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/'
                   f'{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv')
            lines = get(url, referer='https://home.treasury.gov/', timeout=45).strip().splitlines()
            head = [h.strip().strip('"') for h in lines[0].split(',')]
            i = head.index('10 Yr')
            best = None
            for line in lines[1:]:  # 不假设排序，取日期最新的一行
                row = [c.strip().strip('"') for c in line.split(',')]
                try:
                    m, d, y = row[0].split('/')
                    key = f'{y}-{int(m):02d}-{int(d):02d}'
                    val = float(row[i])
                except (ValueError, IndexError):
                    continue
                if best is None or key > best[0]:
                    best = (key, val)
            if not best:
                raise ValueError('no rows')
            return {'yield': round(best[1], 2), 'date': best[0],
                    'src': 'https://home.treasury.gov/resource-center/data-chart-center/interest-rates'}
        except Exception as e:  # noqa: BLE001
            errors.append(f'treasury {year}: {e}')
    try:
        rows = [l.split(',') for l in get('https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10', referer='https://fred.stlouisfed.org/', timeout=45).strip().splitlines()[1:]]
        rows = [r for r in rows if len(r) == 2 and r[1] not in ('.', '')]
        d, v = rows[-1]
        return {'yield': round(float(v), 2), 'date': d, 'src': 'https://fred.stlouisfed.org/series/DGS10'}
    except Exception as e:  # noqa: BLE001
        errors.append(f'fred: {e}')
    raise RuntimeError('; '.join(errors))


def fetch_us_etf(sym):
    """美股 ETF（SPY、QQQ）近一年日线收盘价，来自纳斯达克官网接口。只用来看，不参与买卖规则。"""
    start = (NOW.date() - datetime.timedelta(days=370)).isoformat()
    src = get(f'https://api.nasdaq.com/api/quote/{sym}/historical?assetclass=etf&fromdate={start}&limit=400',
              referer='https://www.nasdaq.com/')
    rows = json.loads(src)['data']['tradesTable']['rows']
    pts = sorted((datetime.datetime.strptime(r['date'], '%m/%d/%Y').date(), float(r['close'].replace('$', '').replace(',', '')))
                 for r in rows)
    # 历史接口常晚一两天，最新收盘价用报价接口补上
    q = json.loads(get(f'https://api.nasdaq.com/api/quote/{sym}/info?assetclass=etf', referer='https://www.nasdaq.com/'))['data']['primaryData']
    last = (datetime.datetime.strptime(q['lastTradeTimestamp'][:12].strip(), '%b %d, %Y').date(),
            float(q['lastSalePrice'].replace('$', '').replace(',', '')))
    if last[0] > pts[-1][0]:
        pts.append(last)
    (d0, c0), (d1, c1) = pts[0], pts[-1]
    high = max(c for _, c in pts)
    return {'close': round(c1, 2), 'date': d1.isoformat(), 'chg1d': pct(c1, pts[-2][1]), 'ret1y': pct(c1, c0),
            'offHigh': pct(c1, high), 'src': f'https://www.nasdaq.com/market-activity/etf/{sym.lower()}'}


def fetch_cgb10y():
    url = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_WEB_TREASURYYIELD'
           '&columns=SOLAR_DATE,EMM00166466&sortColumns=SOLAR_DATE&sortTypes=-1&pageSize=1&pageNumber=1')
    row = json.loads(get(url, referer='https://data.eastmoney.com/cjsj/zmgzsyl.html'))['result']['data'][0]
    src = 'https://data.eastmoney.com/cjsj/zmgzsyl.html'
    cn = {'yield': round(float(row['EMM00166466']), 3), 'date': row['SOLAR_DATE'][:10], 'src': src}
    return cn


def fetch_index_years(secid):
    url = (f'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&fields1=f1,f2,f3'
           '&fields2=f51,f53&klt=103&fqt=1&beg=20150101&end=20500101')
    kl = json.loads(get(url, referer='https://quote.eastmoney.com/'))['data']['klines']
    closes = {}
    for line in kl:
        d, c = line.split(',')[:2]
        closes[int(d[:4])] = float(c)  # 每年最后一个月的收盘价
    years = sorted(closes)
    out = []
    for y in years[1:][-6:]:
        out.append({'year': y, 'ret': pct(closes[y], closes[y - 1]),
                    **({'label': f'{y}至今', 'note': '今年以来'} if y == NOW.year else {})})
    return out


def merge(old, new):
    """新数据覆盖旧数据，但 None 和空列表不覆盖（防止一次抓取失败把好数据清空）。"""
    res = dict(old or {})
    for k, v in (new or {}).items():
        if v is None or (isinstance(v, list) and not v):
            continue
        res[k] = v
    return res


def kline_secids():
    """config.js 里 liveRef 和 volRef 用到的 ETF、指数行情代码（如 1.510300、100.NDX）。"""
    with open(CONFIG, encoding='utf-8') as f:
        src = f.read()
    ids = []
    for key in ('liveRef', 'volRef'):
        m = re.search(key + r':\s*\{([^}]*)\}', src)
        for v in re.findall(r"'[^']+':\s*'([^']+)'", m.group(1) if m else ''):
            if v not in ids:
                ids.append(v)
    m = re.search(r'navMacd:\s*\[([^\]]*)\]', src)
    ids += ['nav.' + c for c in re.findall(r"'(\d{6})'", m.group(1) if m else '')]
    return ids


def fetch_kline(secid):
    """最近 250 个交易日的日线，每行“日期,收盘价,成交量,开盘价,最高价,最低价”，网页用来画 K 线、MACD 和成交量。
    主动基金只有“日期,累计净值,0”，网页画成走势线。"""
    if secid.startswith('nav.'):   # 主动基金：用累计净值代替收盘价，没有成交量
        src = get(f'https://fund.eastmoney.com/pingzhongdata/{secid[4:]}.js')
        acc = [x for x in (js_var(src, 'Data_ACWorthTrend') or []) if x[1] is not None][-250:]
        if len(acc) < 60:
            raise ValueError('净值不足 60 天')
        return {'name': js_var(src, 'fS_name'), 'k': [f'{ms_to_date(t).isoformat()},{v},0' for t, v in acc]}
    try:
        name, ks = kline_qq(secid)
    except Exception:  # noqa: BLE001 - 腾讯没有的（中证、国证指数）或者暂时取不到，改用东方财富
        url = (f'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&fields1=f1,f2,f3'
               '&fields2=f51,f52,f53,f54,f55,f56&klt=101&fqt=1&end=20500101&lmt=250&ut=fa5fd1943c7b386f172d6893dbfba10b')
        d = json.loads(get(url, referer='https://quote.eastmoney.com/', timeout=8))['data']
        if not d or len(d.get('klines') or []) < 60:
            raise ValueError('K 线不足 60 天')
        name = d['name']
        ks = [','.join(x.split(',')[i] for i in (0, 2, 5, 1, 3, 4)) for x in d['klines']]
    # 还没收盘的当天这一根去掉，只留完整的日线（美股按纽约时间 16:00 收盘）
    if secid.startswith('100.'):
        now = datetime.datetime.now(zoneinfo.ZoneInfo('America/New_York'))
        close_h = 16
    else:
        now, close_h = datetime.datetime.now(TZ), 15
    if ks[-1].startswith(now.date().isoformat()) and now.hour < close_h:
        ks = ks[:-1]
    return {'name': name, 'k': ks}


# 东方财富的行情代码换成腾讯的：沪市 1.xxx → shxxx，深市 0.xxx → szxxx，美股指数单独对应
QQ_US = {'100.NDX100': 'usNDX', '100.SPX': 'usINX'}


def kline_qq(secid):
    """腾讯日线（前复权），东方财富的 K 线接口经常挡住本机，所以先用腾讯。中证、国证指数腾讯没有，会抛错。"""
    m, _, c = secid.partition('.')
    code = QQ_US.get(secid) or {'1': 'sh', '0': 'sz'}.get(m, '?') + c
    if code.startswith('?'):
        raise ValueError('腾讯没有这个代码')
    api = 'usfqkline' if code.startswith('us') else 'fqkline'
    d = json.loads(get(f'https://web.ifzq.gtimg.cn/appstock/app/{api}/get?param={code},day,,,250,qfq',
                       referer='https://gu.qq.com/', timeout=10), strict=False)['data'][code]
    rows = d.get('qfqday') or d.get('day') or []
    if len(rows) < 60:
        raise ValueError('K 线不足 60 天')
    name = ((d.get('qt') or {}).get(code) or [None, secid])[1]
    return name, [f'{r[0]},{r[2]},{int(float(r[5] or 0))},{r[1]},{r[3]},{r[4]}' for r in rows]


def fetch_turnover():
    """沪深京三市每天的成交额（亿元），最近 60 个交易日。腾讯 newfqkline 的第 9 列是成交额，单位万元。"""
    days = {}
    for code in ('sh000001', 'sz399001', 'bj899050'):
        d = json.loads(get(f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={code},day,,,60,qfq',
                           referer='https://gu.qq.com/', timeout=10), strict=False)['data'][code]
        for r in d.get('day') or []:
            days.setdefault(r[0], {})[code] = float(r[8] or 0) / 1e4
    # 只留三市都有数的日子：[日期, 沪, 深, 京]；收盘前跑的话，今天还没成交完，不存（网页上会实时读今天的）
    today = NOW.strftime('%Y-%m-%d') if NOW.strftime('%H:%M') < '15:30' else ''
    rows = [[t, *(round(v[c], 1) for c in ('sh000001', 'sz399001', 'bj899050'))]
            for t, v in sorted(days.items()) if len(v) == 3 and t != today]
    if len(rows) < 21:
        raise ValueError('成交额不足 21 天')
    return rows


def update_klines(kl):
    """K 线接口经常断开连接：失败的隔 15 秒再整轮重试，最多 3 轮；还是失败就保留上次的数据。
    接口有时会暂时挡住本机的全部请求，这时一整轮都失败，就不再重试。"""
    todo = kline_secids()
    for rnd in range(3):
        if rnd:
            time.sleep(15)
        failed = []
        for secid in todo:
            try:
                kl[secid] = fetch_kline(secid)
                status[f'kline:{secid}'] = 'ok'
            except Exception as e:  # noqa: BLE001
                status[f'kline:{secid}'] = f'failed: {e}'
                failed.append(secid)
            time.sleep(1)
        if not failed or (rnd and len(failed) == len(todo)):   # 全部成功，或者整轮都失败（接口把我们挡住了）就不再试
            break
        todo = failed
    keep = kline_secids()   # config.js 里不再用的代码（比如换过的指数）不留在 data.json 里
    return {k: v for k, v in kl.items() if k in keep}


def main():
    prev = load(DATA, {'market': {}, 'funds': []})
    seed = load(SEED, {'market': {}, 'funds': []})
    prev_funds = {f['code']: f for f in prev.get('funds', [])}
    seed_funds = {f['code']: f for f in seed.get('funds', [])}

    funds = []
    for code in fund_codes():
        base = merge(seed_funds.get(code), prev_funds.get(code))
        try:
            fresh = fetch_fund(code)
            status[f'fund:{code}'] = 'ok'
        except Exception as e:  # noqa: BLE001
            fresh = {}
            status[f'fund:{code}'] = f'failed: {e}'
        f = merge(base, fresh)
        # 人工维护的字段以 seed 为准（任职起始、跟踪指数、公告提示、份额类别）
        for k in ('managerSince', 'index', 'notes', 'share'):
            if k in seed_funds.get(code, {}):
                f[k] = seed_funds[code][k]
        # 费率和限购：优先用天天基金费率页抓到的；抓不到时用上次的，再没有才用 seed
        try:
            fees, snip = fetch_fees(code)
            status[f'fee:{code}'] = 'ok' if fees.get('mgmtFee') is not None else f'failed: 没解析到管理费 {snip[:60]}'
            f = merge(f, fees)
            st = fees.get('buyStatus')
            if st == '开放申购':
                f.pop('limit', None); f.pop('buyCap', None)        # 明确写着开放申购，才认为已经不限购
            elif st == '暂停申购' and 'buyCap' not in fees:
                f.pop('buyCap', None); f['limit'] = '暂停申购'      # 暂停又没写上限：这个月买不了
            elif st in ('限大额', '暂停大额申购') and 'buyCap' not in fees:
                f['limit'] = st                                    # 限大额但没读到金额：保留旧的上限
            if not st:
                status[f'fee:{code}'] += '（没读到申购状态，沿用上次）'
            if snip:
                f['statusText'] = snip.strip()
            else:
                f.pop('statusText', None)
        except Exception as e:  # noqa: BLE001
            status[f'fee:{code}'] = f'failed: {e}'
            for k in ('mgmtFee', 'custFee', 'salesFee', 'limit', 'limitDate'):
                if k not in f and k in seed_funds.get(code, {}):
                    f[k] = seed_funds[code][k]
        try:
            prof = fetch_profile(code)
            f['prof'] = prof
            status[f'prof:{code}'] = 'ok'
        except Exception as e:  # noqa: BLE001
            status[f'prof:{code}'] = f'failed: {e}'   # 抓不到时保留上次的档案
        f['code'] = code
        funds.append(f)
        time.sleep(0.5)

    market = merge(seed.get('market'), prev.get('market'))
    try:
        val = fetch_valuations()
        for k, v in val.items():
            market[k] = merge(market.get(k), v) if k != 'idxVal' else (v or market.get(k))
        need = [k for k in ('hs300', 'divLowVol', 'sp500', 'ndx') if k not in val]
        status['valuation'] = 'ok' if not need else ('failed: empty' if not val else 'partial: 缺 ' + ','.join(need))
    except Exception as e:  # noqa: BLE001
        status['valuation'] = f'failed: {e}'
    try:
        market['cgb10y'] = merge(market.get('cgb10y'), fetch_cgb10y())
        status['cgb10y'] = 'ok'
    except Exception as e:  # noqa: BLE001
        status['cgb10y'] = f'failed: {e}'
    try:
        market['ust10y'] = merge(market.get('ust10y'), fetch_ust10y())
        status['ust10y'] = 'ok'
    except Exception as e:  # noqa: BLE001
        status['ust10y'] = f'failed: {e}'
    for sym in ('SPY', 'QQQ'):
        try:
            market.setdefault('usEtf', {})[sym] = fetch_us_etf(sym)
            status[f'usEtf:{sym}'] = 'ok'
        except Exception as e:  # noqa: BLE001
            status[f'usEtf:{sym}'] = f'failed: {e}'
    by_code = {f['code']: f for f in funds}
    for key, secid, proxy in (('hs300Hist', '1.000300', '006131'), ('divLowVolHist', '2.H30269', '007466')):
        try:
            hist = fetch_index_years(secid)
            if hist:
                market[key] = hist
                market[key + 'Src'] = '指数'
            status[key] = 'ok'
        except Exception as e:  # noqa: BLE001
            # 行情接口不通时，用对应联接基金的净值涨跌代替（含费用，略低于指数）
            if by_code.get(proxy, {}).get('yearRets'):
                market[key] = by_code[proxy]['yearRets']
                market[key + 'Src'] = '联接基金净值'
            status[key] = f'failed (用联接基金代替): {e}'

    market['kline'] = update_klines(market.get('kline') or {})
    try:
        market['turnover'] = fetch_turnover()
        status['turnover'] = 'ok'
    except Exception as e:
        status['turnover'] = f'failed: {e}'

    out = {
        'updated': NOW.strftime('%Y-%m-%d %H:%M'),
        'market': market,
        'funds': funds,
        'status': status
    }
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with open(DATA, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    ok = sum(1 for k, v in status.items() if v == 'ok')
    fund_ok = sum(1 for k, v in status.items() if k.startswith('fund:') and v == 'ok')
    print(f'updated {DATA}: {ok}/{len(status)} sources ok, funds {fund_ok}/{len(funds)}')
    for k, v in status.items():
        if v != 'ok' and k != 'valuationCodes':
            print(' ', k, v)
    # 一只基金都没抓到，或者沪深300 估值没抓到，都算失败：GitHub 会发邮件提醒仓库主人
    v = status.get('valuation', '')
    val_ok = v == 'ok' or (v.startswith('partial') and 'hs300' not in v)   # 沪深300 估值决定大部分买入倍数，必须有
    sys.exit(0 if fund_ok and val_ok else 1)


if __name__ == '__main__':
    main()

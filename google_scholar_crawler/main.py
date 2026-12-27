"""Fetch Google Scholar citation data for the homepage.

History: this used scholarly's ProxyGenerator.FreeProxies(), which scrapes
the proxy table on free-proxy-list.net via the free-proxy library. That site
changed its table layout twice (2026-11 and again 2026-12-21, when it dropped
the "code" and "https" columns), and free-proxy 1.3.1 raises
"Unexpected proxy list layout, missing columns: code, https" before any
request reaches Google Scholar, so retrying could never help.

Now: first try a direct connection (sometimes Scholar accepts it), otherwise
take candidate proxies from ProxyScrape's plain JSON API
(https://api.proxyscrape.com/v4/free-proxy-list/get), which has no HTML
table to break. Candidates are pre-checked in parallel against the Scholar
profile page; ones that load it without a captcha are handed to scholarly
as a SingleProxy, one at a time, until a full fetch succeeds.

Note: scholarly.use_proxy(pg) with a single argument silently creates a
secondary FreeProxies() generator, which would reintroduce the broken
dependency, so the same generator is passed as both primary and secondary.
"""

from scholarly import scholarly, ProxyGenerator
from concurrent.futures import ThreadPoolExecutor
import httpx
import json
import os
import random
import sys
import time
from datetime import datetime

# The workflow captures stdout through a pipe, which block-buffers it;
# without this, no progress is visible in the Actions log until exit.
sys.stdout.reconfigure(line_buffering=True)


def _captcha_fail_fast(self, url):
    # scholarly's default captcha handler opens a webdriver and waits up to
    # a week for a human to solve it. In CI nobody is watching, so fail this
    # attempt immediately and let the caller try the next proxy instead.
    raise RuntimeError(f"captcha encountered at {url}")


ProxyGenerator._handle_captcha2 = _captcha_fail_fast

SCHOLAR_ID = os.environ['GOOGLE_SCHOLAR_ID']
PROFILE_URL = f"https://scholar.google.com/citations?user={SCHOLAR_ID}&hl=en"

PROXY_LIST_JSON_URL = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&protocol=http"
    "&proxy_format=protocolipport&format=json"
)
PROXY_LIST_TEXT_URL = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&protocol=http"
    "&proxy_format=protocolipport&format=text"
)
# Pre-check this many candidates in parallel, then try at most this many
# that passed, sequentially, for the full scholarly fetch.
MAX_PRECHECK = 120
MAX_FETCH_ATTEMPTS = 6
PRECHECK_WORKERS = 12

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en",
}


def fetch_candidate_proxies():
    """Return candidate SSL-capable http proxies, most reliable first."""
    try:
        resp = httpx.get(PROXY_LIST_JSON_URL, timeout=30)
        resp.raise_for_status()
        proxies = resp.json().get("proxies", [])
        # Scholar is https-only, so the proxy must support CONNECT (ssl=True).
        pool = [p for p in proxies if p.get("ssl") and p.get("proxy")]
        pool.sort(key=lambda p: (-(p.get("uptime") or 0),
                                 p.get("timeout") or 99999))
        candidates = [p["proxy"] for p in pool[:MAX_PRECHECK]]
        print(f"代理池: 共 {len(proxies)} 个 http 代理, 支持 SSL 的 {len(pool)} 个, "
              f"本轮预检 {len(candidates)} 个")
        return candidates
    except Exception as e:
        print(f"JSON 代理列表获取失败 ({type(e).__name__}: {e}), 改用文本列表")
    resp = httpx.get(PROXY_LIST_TEXT_URL, timeout=30)
    resp.raise_for_status()
    candidates = [line.strip() for line in resp.text.splitlines()
                  if line.strip().startswith("http://")]
    random.shuffle(candidates)
    print(f"文本代理列表: {len(candidates)} 个, 本轮预检 "
          f"{min(len(candidates), MAX_PRECHECK)} 个")
    return candidates[:MAX_PRECHECK]


def check_reaches_scholar(proxy):
    """Check that a connection (proxy=None for direct) loads the profile
    page without a captcha. Returns (ok, reason)."""
    kwargs = {"headers": HEADERS, "timeout": 10, "follow_redirects": True}
    if proxy:
        kwargs["proxies"] = {"http://": proxy, "https://": proxy}
    try:
        resp = httpx.get(PROFILE_URL, **kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}"
    if "gs_captcha" in resp.text or "unusual traffic" in resp.text:
        return False, "captcha"
    if "Citations" not in resp.text:
        return False, "unexpected page content"
    return True, "ok"


def fetch_author(proxy):
    """Full scholarly fetch, direct if proxy is None."""
    if proxy:
        pg = ProxyGenerator()
        # Pass http only: SingleProxy prepends "https://" to an https
        # argument that does not already start with it, corrupting it.
        if not pg.SingleProxy(http=proxy):
            raise RuntimeError("SingleProxy setup failed")
        # Both primary and secondary; see module docstring.
        scholarly.use_proxy(pg, pg)
    scholarly.set_retries(2)
    scholarly.set_timeout(15)
    print("正在查找作者信息...")
    author = scholarly.search_author_id(SCHOLAR_ID)
    print("正在填充作者详细信息...")
    scholarly.fill(author, sections=['basics', 'indices', 'counts', 'publications'])
    return author


def fetch_author_with_fallbacks():
    # 1. Direct connection: cheap to test, occasionally accepted.
    ok, reason = check_reaches_scholar(None)
    print(f"直连预检: {'通过' if ok else '失败 (' + reason + ')'}")
    if ok:
        try:
            return fetch_author(None)
        except Exception as e:
            print(f"直连抓取失败: {type(e).__name__}: {e}, 改走代理")

    # 2. Proxy candidates, pre-checked in parallel.
    candidates = fetch_candidate_proxies()
    with ThreadPoolExecutor(max_workers=PRECHECK_WORKERS) as pool:
        results = list(pool.map(check_reaches_scholar, candidates))
    passed = [proxy for proxy, (ok, _) in zip(candidates, results) if ok]
    reasons = {}
    for ok, reason in results:
        if not ok:
            key = reason.split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
    print(f"代理预检: {len(passed)}/{len(candidates)} 通过, "
          f"失败原因分布: {reasons}")
    if not passed:
        raise RuntimeError("没有代理能通过 Scholar 预检")

    last_error = None
    deadline = time.monotonic() + 25 * 60
    for attempt, proxy in enumerate(passed[:MAX_FETCH_ATTEMPTS], 1):
        if time.monotonic() > deadline:
            raise RuntimeError("代理抓取超过 25 分钟预算, 放弃本轮")
        print(f"第 {attempt} 个通过预检的代理 {proxy}, 开始抓取...")
        try:
            return fetch_author(proxy)
        except Exception as e:
            last_error = e
            print(f"第 {attempt} 个代理抓取失败: {type(e).__name__}: {e}")
    raise RuntimeError(
        f"{min(len(passed), MAX_FETCH_ATTEMPTS)} 个通过预检的代理抓取均失败, "
        f"最后一次错误: {last_error}"
    )


try:
    author = fetch_author_with_fallbacks()
except Exception as e:
    print(f"发生异常: {e}")
    sys.exit(1)

name = author['name']
author['updated'] = str(datetime.now())
author['publications'] = {v['author_pub_id']: v for v in author['publications']}
print(json.dumps(author, indent=2))

print("正在创建结果目录...")
os.makedirs('results', exist_ok=True)

print("正在保存作者数据...")
with open('results/gs_data.json', 'w') as outfile:
    json.dump(author, outfile, ensure_ascii=False)

print("正在生成 Shields.io 数据...")
shieldio_data = {
    "schemaVersion": 1,
    "label": "citations",
    "message": f"{author.get('citedby', 0)}",
}

print("正在保存 Shields.io 数据...")
with open('results/gs_data_shieldsio.json', 'w') as outfile:
    json.dump(shieldio_data, outfile, ensure_ascii=False)

print("数据处理完成。")

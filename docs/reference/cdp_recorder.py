# Record flowmusic.app API traffic via raw CDP (request bodies + full response bodies incl. SSE). Secrets masked.
import asyncio, json, re, sys
from playwright.async_api import async_playwright
OUT = sys.argv[1]
def m(s):
    if not isinstance(s, str): return s
    s = re.sub(r'eyJ[\w-]+\.[\w-]+\.[\w-]+', '<JWT>', s)
    s = re.sub(r'ya29\.[\w.-]+', '<GOOGLE_AT>', s)
    s = re.sub(r'("(?:refresh_token|access_token|provider_token|provider_refresh_token|id_token|code_verifier|code)"\s*:\s*")[^"]+', r'\1<REDACTED>', s)
    return s
def hd(h): return {k: ('REDACTED' if re.search(r'authori|cookie|apikey|token', k, re.I) else m(v)) for k, v in (h or {}).items()}
WANT = re.compile(r'flowmusic\.app/(__api|auth)|sb\.flowmusic')
async def main():
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp('http://127.0.0.1:9331')
        f = open(OUT, 'a'); reqs = {}
        async def attach(pg):
            s = await pg.context.new_cdp_session(pg)
            await s.send('Network.enable', {'maxPostDataSize': 65536})
            def rws(e):
                r = e['request']
                if WANT.search(r['url']): reqs[e['requestId']] = {'m': r['method'], 'u': m(r['url']), 'reqH': hd(r.get('headers')), 'reqB': m(r.get('postData', '')), 'hasPost': r.get('hasPostData', False)}
            def rr(e):
                x = reqs.get(e['requestId'])
                if x: x.update(s=e['response']['status'], ct=e['response'].get('mimeType'))
            async def fin(e):
                x = reqs.pop(e['requestId'], None)
                if not x: return
                if x['hasPost'] and not x['reqB']:
                    try: x['reqB'] = m((await s.send('Network.getRequestPostData', {'requestId': e['requestId']}))['postData'])
                    except Exception as ex: x['reqB'] = f'<err {ex}>'
                if re.search(r'json|text', x.get('ct') or ''):
                    try:
                        body = await s.send('Network.getResponseBody', {'requestId': e['requestId']})
                        x['resB'] = m(body['body'][:60000])
                    except Exception as ex: x['resB'] = f'<err {ex}>'
                f.write(json.dumps(x, ensure_ascii=False) + '\n'); f.flush()
            s.on('Network.requestWillBeSent', rws); s.on('Network.responseReceived', rr)
            s.on('Network.loadingFinished', lambda e: asyncio.ensure_future(fin(e)))
        for c in b.contexts:
            for pg in c.pages: await attach(pg)
            c.on('page', lambda pg: asyncio.ensure_future(attach(pg)))
        await asyncio.Event().wait()
asyncio.run(main())

# Read the Supabase session cookie (sb-sb-auth-token.N chunks) from g1 Chrome via CDP into a 0600 file. Prints only metadata.
import asyncio, json, base64, os, sys, time
from playwright.async_api import async_playwright
OUT = sys.argv[1]
async def main():
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp('http://127.0.0.1:9331')
        ck = await b.contexts[0].cookies('https://www.flowmusic.app')
        parts = sorted([c for c in ck if c['name'].startswith('sb-sb-auth-token')], key=lambda c: c['name'])
        raw = ''.join(c['value'] for c in parts)
        print('chunks', [c['name'] for c in parts], 'httpOnly', [c['httpOnly'] for c in parts], 'prefix', raw[:7])
        if raw.startswith('base64-'): raw = raw[7:]
        s = json.loads(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)))
        fd = os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, json.dumps(s).encode()); os.close(fd)
        print('fields', list(s.keys()), 'expires_in', s.get('expires_in'), 'expires_at-now', s.get('expires_at', 0) - int(time.time()))
asyncio.run(main())

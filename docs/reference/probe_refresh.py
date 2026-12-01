# Test Supabase refresh with the public anon key from the site bundle. Updates the 0600 session file; prints metadata only.
import json, re, sys, base64, time, urllib.request, os
js = open(sys.argv[2]).read()
keys = set(re.findall(r'"(eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\.[\w-]+\.[\w-]+)"', js))
anon = None
for k in keys:
    p = json.loads(base64.urlsafe_b64decode(k.split('.')[1] + '=='))
    print('bundle jwt payload', {x: p.get(x) for x in ('iss', 'role', 'ref')})
    if p.get('role') == 'anon': anon = k
S = json.load(open(sys.argv[1]))
r = urllib.request.Request('https://sb.flowmusic.app/auth/v1/token?grant_type=refresh_token', method='POST',
    headers={'apikey': anon, 'content-type': 'application/json'}, data=json.dumps({'refresh_token': S['refresh_token']}).encode())
n = json.loads(urllib.request.urlopen(r).read())
print('refresh ok, fields', list(n.keys()), 'expires_in', n.get('expires_in'), 'rt rotated', n['refresh_token'] != S['refresh_token'], 'rt len', len(n['refresh_token']))
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_TRUNC); os.write(fd, json.dumps(n).encode()); os.close(fd)

# Direct-HTTP probe of Flow Music API using the saved Supabase access token. Never prints tokens.
import json, sys, time, urllib.request
S = json.load(open(sys.argv[1])); OUT = sys.argv[2]; mode = sys.argv[3]
B = 'https://www.flowmusic.app/__api'
H = {'Authorization': 'Bearer ' + S['access_token'], 'content-type': 'application/json', 'User-Agent': 'fm-probe/0.1'}
def req(m, path, body=None, raw=False, stream=False):
    r = urllib.request.Request(B + path, method=m, headers=H, data=json.dumps(body).encode() if body is not None else None)
    resp = urllib.request.urlopen(r, timeout=600)
    if stream: return resp
    d = resp.read(); return d if raw else json.loads(d)
if mode == 'read':
    c = req('GET', '/billing/credits'); print('credits', c['data'])
    cl = req('POST', '/clips', {'clip_ids': ['51c92bc4-d668-4546-9d18-e619844de143']})
    x = list(cl['clips'].values())[0]; print('clip', x['title'], x['duration'], x['audio_url'][-50:], x['wav_url'][-50:])
    mp3 = req('GET', '/download/audio/51c92bc4-d668-4546-9d18-e619844de143?format=mp3', raw=True)
    open(OUT + '/direct.mp3', 'wb').write(mp3); print('mp3 bytes', len(mp3), mp3[:3])
elif mode == 'gen':
    t0 = time.time()
    body = {'parts': [{'content': sys.argv[4], 'part_kind': 'user-prompt'}],
            'client_context': {'current_song_id': None, 'song_queue': [], 'selected_model': 'Lyria 3.5', 'lyrics_id_map': {},
                               'ghostwriter_version': 'standard', 'onboarding_variant': None, 'client_platform': 'web',
                               'clarifying_questions': {'supports_question_options': False, 'supports_multi_question_options': False}},
            'model_name': 'producer:standard', 'mode': 'standard'}
    j = req('POST', '/conversation', body); print('job', j)
    clips = []; ev = None
    for line in req('GET', f"/messages/{j['job_id']}/stream?last_id=0&tool_progress=true", stream=True):
        line = line.decode().rstrip('\n')
        if line.startswith('event:'): ev = line[6:].strip()
        elif line.startswith('data:'):
            d = json.loads(line[5:])
            p = d.get('part') or {}
            if ev == 'conversation_id': print('conversation', d)
            if p.get('part_kind') in ('tool-call', 'tool-return') and d.get('status') == 'final':
                print(f"{time.time()-t0:5.0f}s", p['part_kind'], p['tool_name'], json.dumps(p.get('content') if p['part_kind']=='tool-return' else p.get('args'))[:300])
                if p['part_kind'] == 'tool-return' and p['tool_name'] == 'audio__create_song': clips.append(p['content'])
            if p.get('part_kind') == 'text' and d.get('status') == 'final': print('text:', p['content'][:200])
        if ev in ('final', 'error'): print('event', ev); break
    for c in clips:
        while True:
            st = req('GET', f"/audio-create-song-status/{c['operation_id']}")
            if st['status'] in ('complete', 'failed', 'error'): break
            time.sleep(5)
        print(f"{time.time()-t0:5.0f}s status", st)
        if st['status'] == 'complete':
            mp3 = req('GET', f"/download/audio/{st['clip_id']}?format=mp3", raw=True)
            open(f"{OUT}/{st['clip_id']}.mp3", 'wb').write(mp3); print('mp3', len(mp3))
    print('credits after', req('GET', '/billing/credits')['data'])

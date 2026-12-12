"""Liga documentos do Drive que a cota bloqueia aos mesmos arquivos já importados de pastas (MEGA/local).

Um documento do índice do app (id do Drive) que ainda não está no acervo, mas tem um arquivo importado
com o mesmo nome na mesma pasta, passa a apontar para os bytes desse arquivo no manifesto.
Assim ele abre offline sem precisar do Drive. Só liga quando há exatamente um candidato.

Uso: python3 -I tools/vincular_importados.py --catalog catalog.json --work DIR [--simular]
"""
import argparse
import json
import pathlib
import re
import subprocess
import time
import unicodedata

TAG = 'acervo'
ZIP_STAMP = re.compile(r'-\d{8}T\d{6}Z-\d+-\d{3}$')
TOP_FIX = {'CAMINHÕES, ÔNIBUS & CARRETAS_': ['CAMINHÕES, ÔNIBUS & CARRETAS'],
           'LINHA AMARELA_VERDE & TRATORES': ['MÁQUINAS & TRATORES', 'LINHA AMARELA', 'VERDE & TRATORES']}


def gh(*args, check=True):
    return subprocess.run(['gh', *args], check=check, capture_output=True, text=True)


def fix_path(p):
    """Mesma regra de fixImportedPath (js/data/catalog.js)."""
    segs = [x for i, x in enumerate(str(p or '').split('/'))
            if not (i == 0 and x == 'DiagScanTools BASE') and not ZIP_STAMP.search(x.strip())]
    out = []
    for x in segs:
        if not out and x in TOP_FIX:
            out.extend(TOP_FIX[x])
        else:
            out.append(re.sub(r'_', ' / ', re.sub(r'_+$', '', x)))
    return '/'.join(out)


def key(s):
    s = unicodedata.normalize('NFKD', s.lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]', '', s)


def download(name, work):
    r = gh('release', 'download', TAG, '-p', name, '-D', str(work), '--clobber', check=False)
    p = work / name
    return json.loads(p.read_text(encoding='utf8')) if r.returncode == 0 and p.exists() else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--catalog', required=True)
    ap.add_argument('--work', required=True)
    ap.add_argument('--simular', action='store_true')
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)

    cat = json.loads(pathlib.Path(a.catalog).read_text(encoding='utf8'))
    man, extra = download('manifest.json', work), download('extra.json', work)
    if not man or not extra:
        print('Sem manifesto ou sem extra.json: nada a ligar.')
        return

    cand = {}
    for fid, name, pidx, *_ in extra['items']:
        if fid in man['files']:
            k = (key(fix_path(extra['paths'][pidx]['p'])), key(name))
            cand.setdefault(k, []).append(fid)

    ligados = []
    for fid, name, pidx, *_ in cat['items']:
        if fid in man['files']:
            continue
        hits = cand.get((key(cat['paths'][pidx]['p']), key(name)), [])
        if len(hits) == 1:
            man['files'][fid] = dict(man['files'][hits[0]])
            man.get('failed', {}).pop(fid, None)
            ligados.append((fid, name))

    faltam = sum(1 for it in cat['items'] if it[0] not in man['files'])
    summary = f'### Ligados a arquivos importados\n\n- Ligados agora: {len(ligados)}\n- Ainda fora do acervo (índice do app): {faltam}\n'
    for fid, name in ligados[:400]:
        print(f'  {fid} -> {name}')
    print(summary)
    if ligados and not a.simular:
        man['updated'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        p = work / 'manifest.json'
        p.write_text(json.dumps(man, ensure_ascii=False, separators=(',', ':')), encoding='utf8')
        gh('release', 'upload', TAG, str(p), '--clobber')
    import os
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf8') as f:
            f.write(summary)


if __name__ == '__main__':
    main()

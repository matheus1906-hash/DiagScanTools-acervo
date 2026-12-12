"""Copia o acervo (PDFs e documentos) do Google Drive para este repositório, como anexos da release "acervo".

Roda no GitHub Actions (workflow "Acervo"). Nada roda no computador do usuário.

Formato:
  acervo-NNN.bin   arquivos concatenados (sem compressão: PDF já é comprimido), até ~1,9 GB cada
  manifest.json    para cada id: pacote, posição (offset), tamanho e SHA-256

O app lê só o trecho de cada documento (HTTP Range) e confere o SHA-256 antes de abrir.
É incremental: o que já está no manifesto não é baixado de novo, então dá para rodar várias vezes
(por exemplo, quando o Drive bloquear alguns arquivos por cota, ou quando entrarem arquivos novos).

Uso (no Actions): python -I tools/build_acervo.py --catalog catalog.json --work /tmp/acervo
(catalog.json vem do repositório do app: src/DiagScanTools/wwwroot/data/catalog.json)
"""
import argparse
import concurrent.futures as cf
import hashlib
import html as html_lib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TAG = 'acervo'
PACK_LIMIT = 1_900_000_000          # limite de anexo do GitHub é 2 GiB
MAX_FILE = 600 * 1024 * 1024        # mesmo limite do app
MAGIC = {
    '.pdf': [b'%PDF'], '.jpg': [b'\xff\xd8\xff'], '.jpeg': [b'\xff\xd8\xff'], '.png': [b'\x89PNG'],
    '.docx': [b'PK\x03\x04'], '.pptx': [b'PK\x03\x04'], '.xlsx': [b'PK\x03\x04'], '.odt': [b'PK\x03\x04'],
    '.doc': [b'\xd0\xcf\x11\xe0'], '.ppt': [b'\xd0\xcf\x11\xe0'], '.xls': [b'\xd0\xcf\x11\xe0'],
}
UA = 'Mozilla/5.0 (X11; Linux x86_64) DiagScanTools-acervo/1'


class Quota(Exception):
    pass


def gh(*args, check=True):
    return subprocess.run(['gh', *args], check=check, capture_output=True, text=True)


def magic_ok(ext, head):
    for m in MAGIC.get(ext, []):
        if ext == '.pdf':
            i = head.find(m)
            if 0 <= i < 1024:
                return True
        elif head.startswith(m):
            return True
    return False


def _hidden_form(html):
    """Formulário "baixar assim mesmo" do Drive (arquivo grande ou sem verificação de vírus)."""
    m = re.search(r'<form[^>]+id="download-form"[^>]+action="([^"]+)"(.*?)</form>', html, re.S)
    if not m:
        return None
    fields = dict(re.findall(r'<input[^>]+type="hidden"[^>]+name="([^"]+)"[^>]+value="([^"]*)"', m.group(2)))
    return html_lib.unescape(m.group(1)), {k: html_lib.unescape(v) for k, v in fields.items()}


def _why(html):
    t = html.lower()
    if 'quota' in t or 'too many users' in t or 'cota' in t:
        return 'cota de download do Drive excedida'
    if 'accounts.google.com' in t or 'signin' in t or 'request access' in t or 'solicitar acesso' in t:
        return 'arquivo restrito (precisa de login ou acesso)'
    if 'not found' in t or 'não encontrado' in t or 'no longer available' in t:
        return 'arquivo removido do Drive'
    m = re.search(r'<title>(.*?)</title>', html, re.S | re.I)
    return 'página HTML: ' + (m.group(1).strip()[:80] if m else 'sem título')


def _open(url):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    return opener, opener.open(urllib.request.Request(url, headers={'User-Agent': UA}), timeout=120)


def download(fid, ext, dest):
    urls = [f'https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t',
            f'https://drive.google.com/uc?export=download&id={fid}']
    why = 'página HTML'
    try:
        for url in urls:
            opener, r = _open(url)
            if r.headers.get('Content-Type', '').startswith('text/html'):
                html = r.read(400_000).decode('utf8', 'replace')
                r.close()
                form = _hidden_form(html)
                if form:                # segue o formulário de confirmação (com uuid) na mesma sessão
                    action, fields = form
                    q = urllib.parse.urlencode(fields)
                    r = opener.open(urllib.request.Request(f'{action}?{q}', headers={'User-Agent': UA}), timeout=120)
                    if r.headers.get('Content-Type', '').startswith('text/html'):
                        why = _why(r.read(400_000).decode('utf8', 'replace'))
                        r.close()
                        continue
                else:
                    why = _why(html)
                    continue
            h = hashlib.sha256()
            n = 0
            with r, open(dest, 'wb') as f:
                while chunk := r.read(1 << 20):
                    n += len(chunk)
                    if n > MAX_FILE:
                        raise ValueError('maior que 600 MB')
                    h.update(chunk)
                    f.write(chunk)
            break
        else:
            raise Quota(why)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise Quota(f'HTTP {e.code}')
        if e.code == 404:
            raise Quota('arquivo removido do Drive (404)')
        raise
    with open(dest, 'rb') as f:
        if not magic_ok(ext, f.read(2048)):
            raise ValueError('conteúdo não confere com a extensão')
    return n, h.hexdigest()


def fetch(item, work):
    fid, ext = item
    dest = work / f'{fid}{ext}'
    last = None
    for attempt in range(4):
        try:
            n, sha = download(fid, ext, dest)
            return fid, ext, dest, n, sha, None
        except Quota as e:
            last = f'cota: {e}'
            break                       # cota não melhora em segundos; fica para a próxima execução
        except Exception as e:          # rede instável: tenta de novo
            last = str(e)
            time.sleep(3 * (attempt + 1))
    dest.unlink(missing_ok=True)
    return fid, ext, None, 0, None, last


def ensure_release():
    if gh('release', 'view', TAG, check=False).returncode != 0:
        gh('release', 'create', TAG, '--title', 'Acervo de documentos',
           '--notes', 'Pacotes do acervo usados pelo app Diag Scan Tools. Gerado pelo workflow "Acervo".')


def load_manifest(work):
    r = gh('release', 'download', TAG, '-p', 'manifest.json', '-D', str(work), '--clobber', check=False)
    p = work / 'manifest.json'
    if r.returncode == 0 and p.exists():
        return json.loads(p.read_text(encoding='utf8'))
    return {'v': 1, 'tag': TAG, 'packs': {}, 'files': {}, 'failed': {}}


def save_manifest(man, work):
    man['updated'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    p = work / 'manifest.json'
    p.write_text(json.dumps(man, ensure_ascii=False, separators=(',', ':')), encoding='utf8')
    gh('release', 'upload', TAG, str(p), '--clobber')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--catalog', required=True)
    ap.add_argument('--work', required=True)
    ap.add_argument('--limit', type=int, default=0, help='no máximo N arquivos novos nesta execução (0 = todos)')
    ap.add_argument('--jobs', type=int, default=4)
    a = ap.parse_args()

    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    cat = json.loads(pathlib.Path(a.catalog).read_text(encoding='utf8'))

    ensure_release()
    man = load_manifest(work)
    seen, todo = set(man['files']), []
    for fid, name, *_ in cat['items']:
        ext = os.path.splitext(name.strip())[1].lower()
        if ext in MAGIC and fid not in seen:
            seen.add(fid)
            todo.append((fid, ext))
    if a.limit:
        todo = todo[:a.limit]
    print(f'{len(man["files"])} já no acervo, {len(todo)} para copiar', flush=True)

    # Faixa 001–499: cópia do Drive. 500+ fica para tools/importar_pasta.py (importação de pastas locais).
    num = max([int(k[7:10]) for k in man['packs'] if int(k[7:10]) < 500] or [0])
    pack_path, pack_f, pack_h, pack_n = None, None, None, 0
    pending = {}                        # arquivos do pacote atual (só entram no manifesto quando o pacote sobe)
    ok = fail = 0

    def close_pack():
        nonlocal pack_path, pack_f, pack_h, pack_n, pending
        if not pack_f:
            return
        pack_f.close()
        print(f'enviando {pack_path.name} ({pack_n / 1e6:.0f} MB, {len(pending)} arquivos)', flush=True)
        for attempt in range(5):
            if gh('release', 'upload', TAG, str(pack_path), '--clobber', check=False).returncode == 0:
                break
            time.sleep(20 * (attempt + 1))
        else:
            sys.exit(f'falha ao enviar {pack_path.name}')
        man['packs'][pack_path.name] = {'size': pack_n, 'sha256': pack_h.hexdigest()}
        man['files'].update(pending)
        for fid in pending:
            man['failed'].pop(fid, None)
        save_manifest(man, work)
        pack_path.unlink()
        pack_path, pack_f, pack_h, pack_n, pending = None, None, None, 0, {}

    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for fid, ext, dest, n, sha, err in ex.map(lambda it: fetch(it, work), todo):
            if err:
                fail += 1
                man['failed'][fid] = err
                print(f'  falhou {fid}: {err}', flush=True)
                continue
            if pack_f and pack_n + n > PACK_LIMIT:
                close_pack()
            if not pack_f:
                num += 1
                pack_path = work / f'acervo-{num:03d}.bin'
                pack_f, pack_h, pack_n = open(pack_path, 'wb'), hashlib.sha256(), 0
            with open(dest, 'rb') as src:
                while chunk := src.read(1 << 20):
                    pack_f.write(chunk)
                    pack_h.update(chunk)
            pending[fid] = {'p': pack_path.name, 'o': pack_n, 'n': n, 'h': sha, 'e': ext}
            pack_n += n
            dest.unlink()
            ok += 1
            if ok % 50 == 0:
                print(f'  {ok} copiados', flush=True)
    close_pack()
    if fail:
        save_manifest(man, work)        # registra as falhas para a próxima execução

    motivos = {}
    for v in man['failed'].values():
        motivos[v] = motivos.get(v, 0) + 1
    if motivos:
        print('Motivos das falhas:', json.dumps(motivos, ensure_ascii=False, indent=1))
    total = sum(f['n'] for f in man['files'].values())
    summary = (f'### Acervo\n\n- Copiados agora: {ok}\n- Falharam (tente rodar de novo mais tarde): {fail}\n'
               f'- Total no acervo: {len(man["files"])} arquivos, {total / 1e9:.2f} GB em {len(man["packs"])} pacotes\n')
    print(summary)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf8') as f:
            f.write(summary)


if __name__ == '__main__':
    main()

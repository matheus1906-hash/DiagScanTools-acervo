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
import shutil
import threading
import zipfile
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
REPO = os.environ.get('GITHUB_REPOSITORY', 'matheus1906-hash/DiagScanTools-acervo')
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
    if ext not in MAGIC:                # sem extensão conhecida: pode ser documento do Google (Docs/Slides/Sheets) -> exporta em PDF
        urls += [f'https://docs.google.com/document/d/{fid}/export?format=pdf',
                 f'https://docs.google.com/presentation/d/{fid}/export/pdf',
                 f'https://docs.google.com/spreadsheets/d/{fid}/export?format=pdf']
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
    return n


def from_pack(entry, dest):
    """Lê um arquivo que já está no acervo (para converter formatos que o app não abre)."""
    url = f'https://github.com/{REPO}/releases/download/{TAG}/{entry["p"]}'
    rng = f'bytes={entry["o"]}-{entry["o"] + entry["n"] - 1}'
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Range': rng})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, 'wb') as f:
        if r.status != 206:
            raise ValueError(f'pacote não aceitou leitura por trecho (HTTP {r.status})')
        while chunk := r.read(1 << 20):
            f.write(chunk)
    if hashlib.sha256(dest.read_bytes()).hexdigest() != entry['h']:
        raise ValueError('arquivo do pacote não confere com o SHA-256')
    return entry['n']


# ---------- Conversor: descobre o tipo real e converte para PDF o que o app não abre ----------

OPENS = {'.pdf', '.jpg', '.png', '.docx', '.pptx', '.xlsx', '.odt'}   # o app abre esses direto
_conv_lock = threading.Lock()


def sniff(path):
    """Tipo real pelo conteúdo (não pelo nome)."""
    with open(path, 'rb') as f:
        head = f.read(8192)
    if head.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if head.startswith(b'\x89PNG'):
        return '.png'
    if head.startswith(b'PK\x03\x04'):
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                if 'mimetype' in names:
                    mt = z.read('mimetype').decode('ascii', 'replace')
                    return {'application/vnd.oasis.opendocument.text': '.odt',
                            'application/vnd.oasis.opendocument.presentation': '.odp',
                            'application/vnd.oasis.opendocument.spreadsheet': '.ods'}.get(mt, '.zip')
        except zipfile.BadZipFile:
            return None
        for pre, e in (('word/', '.docx'), ('ppt/', '.pptx'), ('xl/', '.xlsx')):
            if any(n.startswith(pre) for n in names):
                return e
        return '.zip'
    if 0 <= head.find(b'%PDF') < 1024:
        return '.pdf'
    if head.startswith(b'\xd0\xcf\x11\xe0'):        # Office antigo: descobre qual pelo nome do fluxo interno
        data = pathlib.Path(path).read_bytes()[:2_000_000]
        for marca, e in (('WordDocument', '.doc'), ('PowerPoint Document', '.ppt'), ('Workbook', '.xls'), ('Book', '.xls')):
            if marca.encode('utf-16-le') in data:
                return e
        return '.doc'
    if head.startswith(b'{\\rtf'):
        return '.rtf'
    if head[:4] in (b'II*\x00', b'MM\x00*'):
        return '.tif'
    if head.startswith(b'GIF8'):
        return '.gif'
    if head.startswith(b'BM'):
        return '.bmp'
    if head.startswith(b'RIFF') and head[8:12] == b'WEBP':
        return '.webp'
    return None


def to_pdf(src, real_ext, work):
    """Converte com o LibreOffice (instalado só quando precisa). O conteúdo não muda, só o formato."""
    with _conv_lock:
        if not shutil.which('soffice'):
            print('instalando LibreOffice para converter…', flush=True)
            subprocess.run('sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends '
                           'libreoffice-writer libreoffice-impress libreoffice-calc libreoffice-draw >/dev/null',
                           shell=True, check=True)
        out = work / ('conv-' + src.stem)
        out.mkdir(exist_ok=True)
        named = out / ('original' + real_ext)       # extensão certa para o LibreOffice escolher o filtro
        shutil.copyfile(src, named)
        subprocess.run(['soffice', '--headless', '--norestore', '--convert-to', 'pdf', '--outdir', str(out), str(named)],
                       check=True, capture_output=True, timeout=600)
        pdf = out / 'original.pdf'
        if not pdf.exists() or sniff(pdf) != '.pdf':
            raise ValueError(f'conversão de {real_ext} para PDF falhou')
        final = src.with_suffix('.conv.pdf')
        shutil.move(pdf, final)
        shutil.rmtree(out, ignore_errors=True)
        return final


def finalize(dest, declared, work, depth=0):
    """Devolve (arquivo, extensão final, extensão original se convertido)."""
    real = sniff(dest)
    if real is None:
        raise ValueError('conteúdo não reconhecido (não é documento)')
    if real == '.zip' and depth < 2:                # zip com um único documento dentro: usa o documento
        with zipfile.ZipFile(dest) as z:
            membros = [i for i in z.infolist() if not i.is_dir() and i.file_size <= MAX_FILE]
            if len(membros) != 1:
                raise ValueError(f'zip com {len(membros)} arquivos (não é um documento só)')
            inner = dest.with_suffix('.inner')
            with z.open(membros[0]) as zf, open(inner, 'wb') as f:
                shutil.copyfileobj(zf, f)
        dest.unlink()
        return finalize(inner, os.path.splitext(membros[0].filename)[1].lower(), work, depth + 1)
    if real in OPENS:
        return dest, real, (None if real == declared else declared or 'sem extensão')
    pdf = to_pdf(dest, real, work)
    dest.unlink()
    return pdf, '.pdf', real


def fetch(item, work):
    fid, ext, entry = item
    dest = work / f'{fid}.raw'
    last = None
    for attempt in range(4):
        try:
            if entry:
                from_pack(entry, dest)
            else:
                download(fid, ext, dest)
            final, fext, conv = finalize(dest, ext, work)
            h, n = hashlib.sha256(), 0
            with open(final, 'rb') as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
                    n += len(chunk)
            return fid, fext, final, n, h.hexdigest(), conv, None
        except Quota as e:
            last = f'cota: {e}'
            break                       # cota não melhora em segundos; fica para a próxima execução
        except ValueError as e:         # conteúdo: tentar de novo não muda
            last = str(e)
            break
        except Exception as e:          # rede instável: tenta de novo
            last = str(e)
            time.sleep(3 * (attempt + 1))
    dest.unlink(missing_ok=True)
    return fid, ext, None, 0, None, None, last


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
        ext = os.path.splitext(name.strip().rstrip("'\" "))[1].lower()   # qualquer extensão: o conversor vê o tipo real
        if fid not in seen:
            seen.add(fid)
            todo.append((fid, ext, None))
    # Formatos antigos do Office que o app não abre: converte para PDF (o original continua no pacote antigo).
    for fid, f in list(man['files'].items()):
        if f.get('e') in ('.doc', '.ppt', '.xls') and 'c' not in f:
            todo.append((fid, f['e'], f))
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
        for fid, ext, dest, n, sha, conv, err in ex.map(lambda it: fetch(it, work), todo):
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
            if conv:
                pending[fid]['c'] = conv        # tipo original (convertido para PDF ou extensão do nome corrigida)
                print(f'  convertido {fid}: {conv} -> {ext}', flush=True)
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

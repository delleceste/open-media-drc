"""Rebuild the nine blind Aalto pairs from a fresh checkout, without local caches."""
import os

# Limit BLAS workers before importing NumPy on the playback machine.
os.environ['OPENBLAS_NUM_THREADS'] = '1'
os.environ['OMP_NUM_THREADS'] = '1'

import argparse
import hashlib
from pathlib import Path
import shutil
import tempfile
import urllib.request
import zipfile

from bass_listening import demo
from bassval_relative import generate

BASE = 'https://mediatech.aalto.fi/images/research/virtualacoustics/recordings/'
ARCHIVES = {
    'beethoven': 'fb71ab90df22af93d862166b9e18adc6d5c454caafff5d5eaf7eaf82b4953e02',
    'bruckner': '1cf610f6513215295e135fb35e83adc4a939d77f748a1dc04debc31b6698659c',
    'mahler': 'c66c42bee8e94967a37aa9f0173bbe152b84e85948d584b4822879314291b8c3',
}


def extract(piece, cache, folder):
    archive = cache / (piece + '.zip')
    if not archive.exists():
        print('Downloading', piece, flush=True)
        with urllib.request.urlopen(BASE + piece + '_mp3.zip', timeout=120) as source:
            with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
                try:
                    shutil.copyfileobj(source, tmp)
                    tmp.flush()
                    verify(Path(tmp.name), piece)
                    os.replace(tmp.name, archive)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
    verify(archive, piece)
    folder.mkdir()
    with zipfile.ZipFile(archive) as z:
        for name in z.namelist():
            if name.startswith(piece + '_') and name.endswith('_6.mp3') and '/' not in name:
                z.extract(name, folder)


def verify(path, piece):
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            digest.update(chunk)
    if digest.hexdigest() != ARCHIVES[piece]:
        raise ValueError(f'Unexpected SHA-256 for {piece} archive at {path}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='new output directory')
    parser.add_argument('--cache', type=Path, default=Path('build/bass-position'),
                        help='cache for original archives (about 392 MB)')
    args = parser.parse_args()
    if args.directory.exists():
        parser.error('Choose a new directory to preserve previous listening answers')
    args.cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.cache) as tmp:
        work = Path(tmp)
        for piece in ARCHIVES:
            folder = work/'stems'/piece
            folder.parent.mkdir(exist_ok=True)
            extract(piece, args.cache, folder)
            for condition in ('main', 'near', 'far', 'strong'):
                print('Rendering', piece, condition, flush=True)
                generate(folder, work/piece, condition)
        demo(work, args.directory)
    print('Listening files and answer sheet:', args.directory/'listen')


if __name__ == '__main__':
    main()

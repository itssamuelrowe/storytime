"""Storytime web server.

Serves the UI in ./web and a small JSON API on top of the pipeline classes in main.py.
Uses only the standard library for HTTP, so it adds no new dependencies.

    python server.py                      # asks for the output directory at startup
    python server.py --output-dir books   # or pass it directly
"""
import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / 'web'
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
FOLDER_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9 _.\-]{0,63}$')
WORDS_PER_MINUTE = 150  # rough narration speed, used only for duration estimates

MODELS = [
    {'id': 'kokoro-82m', 'label': 'Kokoro 82M', 'detail': 'Natural, fast narration. Runs on a GPU or CPU.'},
]
VOICES = [
    'af_alloy', 'af_aoede', 'af_bella', 'af_heart', 'af_jessica', 'af_kore', 'af_nicole',
    'af_nova', 'af_river', 'af_sarah', 'af_sky',
    'am_adam', 'am_echo', 'am_eric', 'am_fenrir', 'am_liam', 'am_michael', 'am_onyx',
    'am_puck', 'am_santa',
]
DISFLUENCY = ['off', 'light', 'medium', 'heavy']

OUTPUT_ROOT = None  # set in main()


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class JobCancelled(Exception):
    pass


# ----------------------------------------------------------------------
# Books (uploaded EPUB / Markdown files, held in memory)
# ----------------------------------------------------------------------
BOOKS = {}


def _import_pipeline():
    """Imports main.py lazily because it pulls in torch and kokoro."""
    import main as pipeline_module
    return pipeline_module


def parse_epub(path):
    import ebooklib
    from ebooklib import epub
    pm = _import_pipeline()
    processor = pm.TextProcessor()
    book = epub.read_epub(path)

    title = None
    try:
        meta = book.get_metadata('DC', 'title')
        title = meta[0][0] if meta else None
    except Exception:
        pass

    seen, entries = set(), []
    for t, href in processor._flatten_toc(book.toc):
        if href not in seen:
            seen.add(href)
            entries.append((t or href, href))

    docs = {item.get_name(): item for item in book.get_items()
            if item.get_type() == ebooklib.ITEM_DOCUMENT}
    if not entries:  # no table of contents: fall back to reading order
        entries = [(Path(name).stem, name) for name in docs]

    def find_doc(href):
        if href in docs:
            return docs[href]
        for name, item in docs.items():
            if name.endswith('/' + href) or href.endswith('/' + name) or Path(name).name == Path(href).name:
                return item
        return None

    chapters = []
    for index, (chapter_title, href) in enumerate(entries):
        item = find_doc(href)
        text, chunks = '', []
        if item is not None:
            html = item.get_content().decode('utf-8', errors='ignore')
            text, chunks = processor._process_chapter(html, index, is_html=True)
        chapters.append({'index': index, 'title': chapter_title.strip(), 'text': text, 'chunks': chunks})
    return title, chapters


def parse_markdown(path):
    pm = _import_pipeline()
    processor = pm.TextProcessor()
    raw = Path(path).read_text(encoding='utf-8')
    parts = [p for p in re.split(r'(?=^#{1,2}\s)', raw, flags=re.MULTILINE) if p.strip()]
    chapters = []
    for index, part in enumerate(parts):
        match = re.match(r'^#{1,2}\s+(.+)', part)
        title = match.group(1).strip() if match else f'Section {index + 1}'
        text, chunks = processor._process_chapter(part, index, is_html=False)
        chapters.append({'index': index, 'title': title, 'text': text, 'chunks': chunks})
    return None, chapters


def book_summary(book_id, book):
    return {
        'id': book_id,
        'title': book['title'],
        'filename': book['filename'],
        'chapters': [
            {
                'index': c['index'],
                'title': c['title'],
                'words': len(c['text'].split()),
                'minutes': round(len(c['text'].split()) / WORDS_PER_MINUTE),
                'chunks': len(c['chunks']),
            }
            for c in book['chapters']
        ],
    }


# ----------------------------------------------------------------------
# Output folders
# ----------------------------------------------------------------------
def resolve_folder(name, must_exist=False):
    if not isinstance(name, str) or not FOLDER_RE.match(name.strip()) or name.strip() in ('.', '..'):
        raise ApiError(400, 'Folder name may use letters, numbers, spaces, dot, dash and underscore (max 64 characters).')
    path = (OUTPUT_ROOT / name.strip()).resolve()
    if path.parent != OUTPUT_ROOT:
        raise ApiError(400, 'Folder must sit directly inside the output directory.')
    if must_exist and not path.is_dir():
        raise ApiError(404, 'Folder not found.')
    return path


def list_folders():
    folders = []
    for entry in sorted(OUTPUT_ROOT.iterdir()):
        if entry.is_dir() and FOLDER_RE.match(entry.name):
            files = [f for f in entry.glob('*.mp3')]
            folders.append({
                'name': entry.name,
                'files': len(files),
                'size_mb': round(sum(f.stat().st_size for f in files) / 1048576, 1),
            })
    return folders


def list_files(folder):
    path = resolve_folder(folder, must_exist=True)
    files = []
    for f in sorted(path.glob('*.mp3'), key=lambda p: [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', p.name)]):
        files.append({
            'name': f.name,
            'size_mb': round(f.stat().st_size / 1048576, 2),
            'url': f'/files/{folder}/{f.name}',
        })
    return files


# ----------------------------------------------------------------------
# Generation job
# ----------------------------------------------------------------------
class Job:
    def __init__(self, params, book, chapters):
        self.id = uuid.uuid4().hex[:8]
        self.params = params
        self.book_title = book['title']
        self.lock = threading.Lock()
        self.gate = threading.Event()
        self.gate.set()
        self.cancelled = False
        self.status = 'queued'  # queued, loading, running, paused, done, cancelled, error
        self.message = ''
        self.created = time.time()
        self.generation_started = None
        self.finished = None
        self.log = []
        self.chapters = [
            {'index': c['index'], 'title': c['title'], 'status': 'pending', 'chunks_total': len(c['chunks']),
             'chunks_done': 0, 'file': None, 'duration': None, 'size_mb': None, 'error': None, '_chunks': c['chunks']}
            for c in chapters
        ]

    def add_log(self, line):
        with self.lock:
            self.log.append({'t': time.strftime('%H:%M:%S'), 'msg': line})
            del self.log[:-200]

    def snapshot(self):
        with self.lock:
            active = [c for c in self.chapters if c['status'] != 'skipped']
            total = sum(c['chunks_total'] for c in active)
            done = sum(c['chunks_done'] for c in active)
            eta = None
            if self.generation_started and done > 0 and self.status in ('running', 'paused'):
                # Elapsed time excludes paused time, tracked in active_seconds.
                eta = self.active_seconds() / done * (total - done)
            return {
                'id': self.id,
                'book_id': self.params['book_id'],
                'status': self.status,
                'message': self.message,
                'book_title': self.book_title,
                'folder': self.params['folder'],
                'model': self.params['model'],
                'voice': self.params['voice_label'],
                'chunks_total': total,
                'chunks_done': done,
                'eta_seconds': eta,
                'elapsed_seconds': self.active_seconds() if self.generation_started else 0,
                'chapters': [{k: v for k, v in c.items() if not k.startswith('_')} for c in self.chapters],
                'log': self.log[-200:],
            }

    # Time spent generating, excluding paused periods.
    _active_accum = 0.0
    _active_since = None

    def active_seconds(self):
        total = self._active_accum
        if self._active_since is not None:
            total += time.time() - self._active_since
        return total

    def _start_clock(self):
        if self._active_since is None:
            self._active_since = time.time()

    def _stop_clock(self):
        if self._active_since is not None:
            self._active_accum += time.time() - self._active_since
            self._active_since = None

    def pause(self):
        with self.lock:
            if self.status != 'running':
                raise ApiError(409, 'Nothing is running.')
            self.status = 'paused'
            self.gate.clear()
            self._stop_clock()
        self.add_log('Paused (takes effect after the current sentence).')

    def resume(self):
        with self.lock:
            if self.status != 'paused':
                raise ApiError(409, 'Job is not paused.')
            self.status = 'running'
            self._start_clock()
            self.gate.set()
        self.add_log('Resumed.')

    def cancel(self):
        with self.lock:
            if self.status in ('done', 'cancelled', 'error'):
                raise ApiError(409, 'Job already finished.')
            self.cancelled = True
            self.gate.set()
        self.add_log('Cancel requested.')

    def checkpoint(self):
        """Blocks while paused. Raises when cancelled."""
        while not self.gate.is_set():
            self.gate.wait(0.5)
        if self.cancelled:
            raise JobCancelled()


_engine_lock = threading.Lock()
_engine = {}  # cached KPipeline and VoiceBlender, loaded on first use
CURRENT_JOB = None
_job_lock = threading.Lock()


def get_engine(job):
    pm = _import_pipeline()
    with _engine_lock:
        if 'pipeline' not in _engine:
            import torch
            device = 'cuda' if torch.cuda.is_available() else 'cpu'
            job.add_log(f'Loading Kokoro on {device}. The first run downloads the model if it is not cached.')
            _engine['device'] = device
            _engine['pipeline'] = pm.KPipeline(lang_code='a', device=device)
            _engine['blender'] = pm.VoiceBlender(_engine['pipeline'], device)
        return pm, _engine['pipeline'], _engine['blender']


def run_job(job):
    global CURRENT_JOB
    params = job.params
    try:
        job.status = 'loading'
        pm, pipeline, blender = get_engine(job)
        from pedalboard.io import AudioFile
        import numpy as np

        folder_path = Path(params['folder_path'])
        folder_path.mkdir(parents=True, exist_ok=True)
        config = pm.AudiobookConfig(folder_path, params['voice_type'], params['voices'])
        config.disfluency = params['disfluency']
        hybrid = blender.blend_voices(config.voices)
        generator = pm.AudioGenerator(pipeline, hybrid, config, blender)
        post = pm.AudioPostProcessor()

        state = {'chapter': None, 'chunks': 0}
        original_unit = generator._process_unit
        original_plan = generator._plan_units

        def gated_unit(unit):
            job.checkpoint()
            return original_unit(unit)

        def counting_plan(text):
            state['chunks'] += 1
            ch = state['chapter']
            if ch is not None:
                ch['chunks_done'] = min(state['chunks'] - 1, ch['chunks_total'])
            return original_plan(text)

        generator._process_unit = gated_unit
        generator._plan_units = counting_plan

        # Skip chapters that already have a file with the same index prefix.
        for ch in job.chapters:
            if params['skip_existing'] and any(folder_path.glob(f"{ch['index']}-*.mp3")):
                ch['status'] = 'skipped'

        with job.lock:
            job.status = 'running'
            job.generation_started = time.time()
            job._start_clock()
        job.add_log(f"Generating {sum(c['status'] != 'skipped' for c in job.chapters)} chapter(s) into '{params['folder']}'.")

        for ch in job.chapters:
            if ch['status'] == 'skipped':
                job.add_log(f"Skipped '{ch['title']}' (file already exists).")
                continue
            job.checkpoint()
            ch['status'] = 'running'
            state['chapter'], state['chunks'] = ch, 0
            kebab = re.sub(r'[^\w\s-]', '', ch['title']).strip().lower().replace(' ', '-')[:60]
            safe = f"{ch['index']}-{kebab}"
            raw_path = config.temp_dir / f'{safe}_raw.wav'
            out_path = folder_path / f'{safe}.mp3'
            try:
                audio = generator.generate_audio(ch['_chunks'])
                if audio.size == 0:
                    raise ValueError('No audio was generated for this chapter (it may be empty).')
                with AudioFile(str(raw_path), 'w', config.sample_rate, 1, bit_depth=32) as f:
                    f.write(audio.reshape(1, -1).astype(np.float32))
                meta = post.process_audio(raw_path, out_path)
                ch.update(status='done', chunks_done=ch['chunks_total'], file=out_path.name,
                          duration=meta.get('duration_formatted'), size_mb=round(meta.get('file_size_mb', 0), 2))
                job.add_log(f"Finished '{ch['title']}' ({ch['duration']}).")
            except JobCancelled:
                ch['status'] = 'pending'
                raise
            except Exception as e:
                ch.update(status='error', error=str(e))
                job.add_log(f"Failed '{ch['title']}': {e}")
                traceback.print_exc()
            finally:
                try:
                    raw_path.unlink()
                except OSError:
                    pass

        try:
            config.temp_dir.rmdir()
        except OSError:
            pass
        with job.lock:
            job._stop_clock()
            job.status = 'done'
        job.add_log('All selected chapters processed.')
    except JobCancelled:
        with job.lock:
            job._stop_clock()
            job.status = 'cancelled'
        job.add_log('Cancelled.')
    except Exception as e:
        traceback.print_exc()
        with job.lock:
            job._stop_clock()
            job.status = 'error'
            job.message = str(e)
        job.add_log(f'Error: {e}')
    finally:
        job.finished = time.time()


def start_job(body):
    global CURRENT_JOB
    book = BOOKS.get(body.get('book_id'))
    if not book:
        raise ApiError(404, 'Upload a book first.')
    indexes = body.get('chapters')
    if not isinstance(indexes, list) or not indexes:
        raise ApiError(400, 'Select at least one chapter.')
    by_index = {c['index']: c for c in book['chapters']}
    try:
        selected = [by_index[int(i)] for i in sorted(set(indexes))]
    except (KeyError, ValueError, TypeError):
        raise ApiError(400, 'Unknown chapter index.')
    selected = [c for c in selected if c['chunks']]
    if not selected:
        raise ApiError(400, 'The selected chapters contain no text.')

    folder = (body.get('folder') or '').strip()
    folder_path = resolve_folder(folder)

    model = body.get('model') or MODELS[0]['id']
    if model not in [m['id'] for m in MODELS]:
        raise ApiError(400, 'Unknown model.')

    voice_type = body.get('voice_type', 'female')
    if voice_type not in ('male', 'female', 'custom'):
        raise ApiError(400, 'Unknown voice preset.')
    voices, voice_label = None, f'{voice_type.title()} blend'
    if voice_type == 'custom':
        voices = (body.get('voices') or '').strip()
        try:
            pm = _import_pipeline()
            parsed = pm.AudiobookConfig.parse_voices(voices)
        except Exception:
            raise ApiError(400, "Voice blend must look like 'af_heart:0.6,af_bella:0.4'.")
        bad = [n for n, _ in parsed if n not in VOICES]
        if bad:
            raise ApiError(400, f"Unknown voice: {', '.join(bad)}")
        voice_label = voices
        voice_type = 'male' if parsed[0][0].startswith('am_') else 'female'
    disfluency = body.get('disfluency', 'off')
    if disfluency not in DISFLUENCY:
        raise ApiError(400, 'Unknown disfluency level.')

    params = {
        'book_id': body['book_id'], 'folder': folder, 'folder_path': str(folder_path), 'model': model, 'voice_type': voice_type,
        'voices': voices, 'voice_label': voice_label, 'disfluency': disfluency,
        'skip_existing': bool(body.get('skip_existing', True)),
    }
    with _job_lock:
        if CURRENT_JOB and CURRENT_JOB.status in ('queued', 'loading', 'running', 'paused'):
            raise ApiError(409, 'A job is already running. Cancel it or wait for it to finish.')
        job = Job(params, book, selected)
        CURRENT_JOB = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return job.snapshot()


_vram_cache = (0.0, None)


def vram_status():
    """GPU memory for the whole card, read from nvidia-smi (cached for 2 seconds)."""
    global _vram_cache
    if time.time() - _vram_cache[0] < 2:
        return _vram_cache[1]
    info = None
    try:
        out = subprocess.run(
            ['nvidia-smi', '--query-gpu=name,memory.used,memory.total', '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout.strip().splitlines()[0]
        name, used, total = [part.strip() for part in out.rsplit(',', 2)]
        used_gb, total_gb = float(used) / 1024, float(total) / 1024
        info = {
            'gpu_name': name,
            'vram_used_gb': round(used_gb, 1),
            'vram_total_gb': round(total_gb, 1),
            'vram_percent': round(used_gb / total_gb * 100, 1) if total_gb else 0,
        }
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass  # no NVIDIA GPU or driver tools available
    _vram_cache = (time.time(), info)
    return info


def system_status():
    import psutil
    import shutil
    mem = psutil.virtual_memory()
    disk = shutil.disk_usage(OUTPUT_ROOT)
    info = {
        'ram_percent': mem.percent,
        'ram_used_gb': round(mem.used / 1024 ** 3, 1),
        'ram_total_gb': round(mem.total / 1024 ** 3, 1),
        'disk_free_gb': round(disk.free / 1024 ** 3, 1),
        'disk_total_gb': round(disk.total / 1024 ** 3, 1),
        'device': _engine.get('device'),
        'model_loaded': 'pipeline' in _engine,
        'gpu_name': None, 'vram_used_gb': None, 'vram_total_gb': None, 'vram_percent': None,
    }
    info.update(vram_status() or {})
    return info


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = 'Storytime'

    def log_message(self, fmt, *args):
        if '/api/jobs/current' not in str(args[0] if args else ''):
            sys.stderr.write('%s - %s\n' % (self.address_string(), fmt % args))

    # -- helpers
    def send_json(self, data, status=200):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(payload)

    def read_json(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length > 1_000_000:
            raise ApiError(413, 'Request too large.')
        try:
            return json.loads(self.rfile.read(length) or b'{}')
        except json.JSONDecodeError:
            raise ApiError(400, 'Invalid JSON.')

    def check_origin(self):
        """Blocks DNS rebinding and cross-site requests to this local server."""
        host = (self.headers.get('Host') or '').rsplit(':', 1)[0].strip('[]')
        if host not in ('localhost', '127.0.0.1', '::1') and not getattr(self.server, 'allow_any_host', False):
            raise ApiError(403, 'Unexpected Host header.')
        origin = self.headers.get('Origin')
        if origin and urlparse(origin).netloc != self.headers.get('Host'):
            raise ApiError(403, 'Cross-origin request blocked.')

    def dispatch(self, method):
        try:
            self.check_origin()
            path = urlparse(self.path).path
            if path.startswith('/api/'):
                self.send_json(self.api(method, path[5:].strip('/').split('/')))
            elif method == 'GET' and path.startswith('/files/'):
                self.serve_output(path)
            elif method == 'GET':
                self.serve_static(path)
            else:
                raise ApiError(405, 'Method not allowed.')
        except ApiError as e:
            self.send_json({'error': e.message}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            self.send_json({'error': f'Server error: {e}'}, 500)

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    # -- API
    def api(self, method, parts):
        route = '/'.join(parts)
        if method == 'GET':
            if route == 'config':
                return {
                    'output_root': str(OUTPUT_ROOT), 'models': MODELS, 'voices': VOICES,
                    'disfluency': DISFLUENCY, 'system': system_status(),
                }
            if route == 'system':
                return system_status()
            if route == 'folders':
                return {'folders': list_folders()}
            if parts[0] == 'folders' and len(parts) == 2:
                return {'files': list_files(unquote(parts[1]))}
            if route == 'books':
                return {'books': [book_summary(i, b) for i, b in BOOKS.items()]}
            if parts[0] == 'books' and len(parts) == 4 and parts[2] == 'chapters':
                book = BOOKS.get(parts[1])
                if not book:
                    raise ApiError(404, 'Book not found.')
                try:
                    c = book['chapters'][int(parts[3])]
                except (ValueError, IndexError):
                    raise ApiError(404, 'Chapter not found.')
                return {'index': c['index'], 'title': c['title'], 'text': c['text']}
            if route == 'jobs/current':
                return {'job': CURRENT_JOB.snapshot() if CURRENT_JOB else None, 'system': system_status()}
        if method == 'POST':
            if route == 'upload':
                return self.handle_upload()
            if route == 'jobs':
                return start_job(self.read_json())
            if parts[0] == 'jobs' and len(parts) == 3 and parts[1] == 'current':
                if not CURRENT_JOB:
                    raise ApiError(404, 'No job.')
                action = {'pause': CURRENT_JOB.pause, 'resume': CURRENT_JOB.resume, 'cancel': CURRENT_JOB.cancel}.get(parts[2])
                if not action:
                    raise ApiError(404, 'Unknown action.')
                action()
                return CURRENT_JOB.snapshot()
        raise ApiError(404, 'Not found.')

    def handle_upload(self):
        name = unquote(self.headers.get('X-Filename') or '')
        name = Path(name).name
        ext = Path(name).suffix.lower()
        if ext not in ('.epub', '.md'):
            raise ApiError(400, 'Only .epub and .md files are supported.')
        length = int(self.headers.get('Content-Length') or 0)
        if length <= 0:
            raise ApiError(400, 'Empty file.')
        if length > MAX_UPLOAD_BYTES:
            raise ApiError(413, 'File is larger than 200 MB.')
        data = self.rfile.read(length)
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        try:
            title, chapters = parse_epub(tmp_path) if ext == '.epub' else parse_markdown(tmp_path)
        except Exception as e:
            raise ApiError(422, f'Could not read this file: {e}')
        finally:
            os.unlink(tmp_path)
        if not chapters:
            raise ApiError(422, 'No chapters found in this file.')
        book_id = uuid.uuid4().hex[:8]
        BOOKS[book_id] = {'title': title or Path(name).stem, 'filename': name, 'chapters': chapters}
        return book_summary(book_id, BOOKS[book_id])

    # -- static files
    def serve_static(self, path):
        if path in ('/', ''):
            path = '/index.html'
        elif path == '/dashboard':
            path = '/dashboard.html'
        elif path == '/samples/voice_test.mp3':  # the one public audio sample used on the landing page
            self.send_file(BASE_DIR / 'samples' / 'voice_test.mp3')
            return
        target = (WEB_DIR / unquote(path).lstrip('/')).resolve()
        if WEB_DIR not in target.parents or not target.is_file():
            raise ApiError(404, 'Not found.')
        self.send_file(target, cache='no-cache')

    def serve_output(self, path):
        parts = unquote(path)[len('/files/'):].split('/')
        if len(parts) != 2 or not parts[1].lower().endswith('.mp3'):
            raise ApiError(404, 'Not found.')
        folder = resolve_folder(parts[0], must_exist=True)
        target = (folder / parts[1]).resolve()
        if target.parent != folder or not target.is_file():
            raise ApiError(404, 'Not found.')
        self.send_file(target, download=self.path.endswith('?download=1'))

    def send_file(self, target, cache=None, download=False):
        size = target.stat().st_size
        ctype = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
        start, end, status = 0, size - 1, 200
        rng = self.headers.get('Range')
        if rng:
            m = re.match(r'bytes=(\d*)-(\d*)$', rng)
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.end_headers()
                    return
                status = 206
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(end - start + 1))
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        if cache:
            self.send_header('Cache-Control', cache)
        if download:
            self.send_header('Content-Disposition', f'attachment; filename="{target.name}"')
        self.end_headers()
        with open(target, 'rb') as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                block = f.read(min(65536, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)


def choose_output_dir(arg):
    if arg:
        chosen = arg
    elif sys.stdin.isatty():
        default = 'output_audio'
        entered = input(f'Output directory for generated audiobooks [{default}]: ').strip()
        chosen = entered or default
    else:
        chosen = 'output_audio'
    path = Path(chosen).expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    if not os.access(path, os.W_OK):
        sys.exit(f'Output directory is not writable: {path}')
    return path


def main():
    global OUTPUT_ROOT
    parser = argparse.ArgumentParser(description='Storytime web UI')
    parser.add_argument('--output-dir', help='Root directory for generated audiobooks. Asked interactively if omitted.')
    parser.add_argument('--host', default='127.0.0.1', help='Bind address (default: 127.0.0.1)')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()

    OUTPUT_ROOT = choose_output_dir(args.output_dir)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    httpd.allow_any_host = args.host not in ('127.0.0.1', 'localhost', '::1')
    print(f'Output directory: {OUTPUT_ROOT}')
    print(f'Storytime running at http://{args.host}:{args.port}  (Ctrl+C to stop)')
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\nStopping.')
        if CURRENT_JOB:
            CURRENT_JOB.cancelled = True
            CURRENT_JOB.gate.set()


if __name__ == '__main__':
    main()

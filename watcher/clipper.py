"""Онлайн-передача видео в анализатор краж.

Когда детектор людей замечает активность на камере, служба записывает с NVR короткий клип
(RTSP, без перекодирования) и отправляет его в Glazza (`POST /api/watcher/clips`). Дальше Glazza
ставит клип в очередь, анализатор VadCLIP проверяет его, и результат появляется в «Событиях»
как «Возможная кража». Клипы обрабатываются по одному: у анализатора один поток, поэтому
служба ограничивает очередь и не записывает новые клипы, пока Glazza занят.
"""
import logging
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger('clipper')


class Clipper:
    def __init__(self, cfg):
        self.cfg = cfg.get('clips') or {}
        self.enabled = bool(self.cfg.get('enabled')) and bool(cfg.get('glazza'))
        self.nvr = cfg['nvr']
        self.glazza = cfg.get('glazza') or {}
        self.cameras = {c['id']: c for c in cfg['cameras']}
        self.clip_seconds = int(self.cfg.get('clip_seconds', 40))
        self.cooldown = float(self.cfg.get('cooldown_seconds', 90))
        self.hits_needed = int(self.cfg.get('trigger_hits', 1))
        self.only = set(self.cfg.get('cameras') or [])
        ffdir = Path(self.cfg.get('ffmpeg_dir', r'B:\Glazza\tools\ffmpeg\bin'))
        self.ffmpeg, self.ffprobe = str(ffdir / 'ffmpeg.exe'), str(ffdir / 'ffprobe.exe')
        self.queue = queue.Queue(maxsize=int(self.cfg.get('queue_size', 6)))
        self.pending, self.hits, self.next_allowed = set(), {}, {}
        self.paused_until = 0.0
        self.stats = {'enabled': self.enabled, 'sent': 0, 'dropped': 0, 'failed': 0, 'last_sent': None,
                      'last_error': '', 'queued': 0}
        if self.enabled:
            threading.Thread(target=self.worker, daemon=True).start()

    def request(self, cam, persons):
        """Вызывается детектором после каждого кадра камеры."""
        if not self.enabled or (self.only and cam['id'] not in self.only):
            return
        if not persons:
            self.hits[cam['id']] = 0
            return
        self.hits[cam['id']] = self.hits.get(cam['id'], 0) + 1
        now = time.time()
        if (self.hits[cam['id']] < self.hits_needed or cam['id'] in self.pending
                or now < self.next_allowed.get(cam['id'], 0) or now < self.paused_until):
            return
        try:
            self.queue.put_nowait(cam['id'])
        except queue.Full:
            self.stats['dropped'] += 1
            return
        self.pending.add(cam['id'])
        self.next_allowed[cam['id']] = now + self.clip_seconds + self.cooldown
        self.stats['queued'] = self.queue.qsize()

    def record(self, cam_id, directory):
        cam = self.cameras[cam_id]
        out = Path(directory) / f'{cam_id}_{int(time.time())}.mp4'
        url = f"rtsp://{self.nvr['user']}:{self.nvr['password']}@{self.nvr['host']}:554/Streaming/Channels/{cam['channel']}01"
        started = time.time()
        # Адрес с паролем не пишем в журнал: ошибки ffmpeg выводим без командной строки.
        run = subprocess.run([self.ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-rtsp_transport', 'tcp',
                              '-i', url, '-t', str(self.clip_seconds), '-an', '-c:v', 'copy', '-movflags', '+faststart',
                              '-y', str(out)], capture_output=True, timeout=self.clip_seconds + 40)
        if run.returncode != 0 or not out.is_file():
            raise RuntimeError('ffmpeg: ' + run.stderr.decode('utf-8', 'ignore').replace(self.nvr['password'], '***')[-200:])
        probe = subprocess.run([self.ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of',
                                'default=nw=1:nk=1', str(out)], capture_output=True, text=True, timeout=30)
        duration = float(probe.stdout.strip())
        if duration < 5:
            raise RuntimeError(f'клип слишком короткий: {duration:.1f} с')
        return out, started, duration

    def send(self, cam_id, path, started, duration):
        response = httpx.post(self.glazza['url'].rstrip('/') + '/api/watcher/clips',
                              params={'camera': cam_id, 'start': f'{started:.3f}', 'duration': f'{duration:.3f}'},
                              content=path.read_bytes(), headers={'X-Worker-Key': self.glazza['worker_key'],
                                                                 'Content-Type': 'video/mp4'}, timeout=120)
        if response.status_code == 429:
            self.paused_until = time.time() + 60  # анализатор занят: пауза без новых клипов
            self.stats['dropped'] += 1
            log.info('Glazza занят, клип %s пропущен, пауза 60 с', cam_id)
            return
        response.raise_for_status()
        self.stats.update(sent=self.stats['sent'] + 1, last_sent=time.time())
        log.info('Клип %s отправлен на анализ (%.0f с)', cam_id, duration)

    def worker(self):
        with tempfile.TemporaryDirectory(prefix='clips-', dir=self.cfg.get('temp_dir') or None) as directory:
            while True:
                cam_id = self.queue.get()
                self.stats['queued'] = self.queue.qsize()
                path = None
                try:
                    path, started, duration = self.record(cam_id, directory)
                    self.send(cam_id, path, started, duration)
                except Exception as error:
                    self.stats.update(failed=self.stats['failed'] + 1, last_error=str(error)[:200])
                    log.warning('Клип %s: %s', cam_id, str(error)[:200])
                finally:
                    self.pending.discard(cam_id)
                    if path:
                        path.unlink(missing_ok=True)

"""Приоритетные камеры: частый опрос и правила «подозрительного действия».

Для выбранных камер (например, зона выхода и торговый ряд) кадры берутся раз в ~секунду, а не раз в цикл
по всем камерам, и проверяются простыми правилами:
  exit_no_pay - человек пришёл из торгового зала, прошёл зону кассы быстрее min_dwell секунд и вышел в зону двери
  linger      - человек остаётся на месте дольше seconds секунд (задержался у стеллажа)
При срабатывании из архива NVR берётся клип с запасом назад (pre секунд до события и post после) и отправляется
в Telegram с пометкой «подозрительное действие» (это сигнал для проверки оператором, не доказательство кражи).
Тот же клип ставится в очередь анализатора краж.
"""
import datetime
import logging
import math
import queue
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import httpx
import numpy as np

log = logging.getLogger('priority')


def inside(point, zone):
    return zone[0] <= point[0] <= zone[2] and zone[1] <= point[1] <= zone[3]


class NvrClock:
    """Разница между часами NVR (по ним берётся архив и они же на кадре) и часами сервера."""

    def __init__(self, nvr):
        self.nvr, self.value, self.checked = nvr, 0.0, 0.0

    def offset(self):
        if time.time() - self.checked > 3600:
            self.checked = time.time()
            try:
                before = datetime.datetime.now()
                r = httpx.get(f"http://{self.nvr['host']}/ISAPI/System/time",
                              auth=httpx.DigestAuth(self.nvr['user'], self.nvr['password']), timeout=10)
                r.raise_for_status()
                local = next(e.text for e in ET.fromstring(r.text).iter() if e.tag.endswith('localTime'))
                nvr_time = datetime.datetime.fromisoformat(local[:19])
                self.value = round((nvr_time - before).total_seconds())
            except Exception as error:
                log.warning('Часы NVR не прочитаны: %s', type(error).__name__)
        return self.value

    def nvr_time(self, ts):
        return datetime.datetime.fromtimestamp(ts + self.offset())


class Tracker:
    """Простое слежение за людьми по ближайшему положению между кадрами."""

    def __init__(self, match=0.3, timeout=3.0):
        self.live, self.match, self.timeout, self.counter = [], match, timeout, 1

    def update(self, points, now, observe):
        used, gone, assigned = set(), [], {}
        # Сначала самые близкие пары: человек не «перескакивает» на чужой трек из-за порядка в списке.
        pairs = sorted((math.hypot(p[0] - t['x'], p[1] - t['y']), i, t['id']) for i, p in enumerate(points) for t in self.live)
        taken = set()
        for dist, i, tid in pairs:
            if dist < self.match and i not in assigned and tid not in taken:
                assigned[i] = tid
                taken.add(tid)
        by_id = {t['id']: t for t in self.live}
        for i, p in enumerate(points):
            best = by_id.get(assigned.get(i))
            if best is None:
                best = {'id': self.counter, 'first': now, 'last': now, 'x': p[0], 'y': p[1], 'x0': p[0], 'y0': p[1],
                        'ax': p[0], 'ay': p[1], 'since': now, 'counter': 0.0, 'staff': 0.0, 'fired': False, 'box': None}
                self.counter += 1
                self.live.append(best)
                dt = 0.0
            else:
                dt = min(now - best['last'], 2.0)
                best.update(x=p[0], y=p[1], last=now)
            used.add(best['id'])
            observe(best, dt, p)
        for t in list(self.live):
            if now - t['last'] > self.timeout:
                self.live.remove(t)
                gone.append(t)
        return gone


class PriorityWatch:
    def __init__(self, cfg, detect, status, clipper, notifier, save):
        self.cfg = cfg.get('priority') or {}
        self.enabled = bool(self.cfg.get('enabled')) and bool(self.cfg.get('cameras'))
        self.cameras = {c['id']: c for c in cfg['cameras']}
        self.rules = self.cfg.get('cameras', {})
        self.ids = set(self.rules) if self.enabled else set()
        self.nvr = cfg['nvr']
        self.detect, self.status, self.clipper, self.notifier, self.save = detect, status, clipper, notifier, save
        self.clock = NvrClock(self.nvr)
        self.pending = {}
        self.trackers = {cid: Tracker(float(r.get('match', 0.3))) for cid, r in self.rules.items()}
        self.cooldown, self.sent_at = float(self.cfg.get('cooldown_seconds', 90)), {}
        self.hourly, self.history = int(self.cfg.get('max_per_hour', 20)), []
        self.pre, self.post = int(self.cfg.get('pre_seconds', 25)), int(self.cfg.get('post_seconds', 10))
        self.interval = float(self.cfg.get('interval', 1.0))
        self.lag = int(self.cfg.get('archive_lag_seconds', 75))
        self.jobs = queue.Queue(maxsize=6)
        self.stats = {'enabled': self.enabled, 'events': 0, 'sent': 0, 'last_error': '', 'cameras': sorted(self.ids)}
        ffdir = Path((cfg.get('clips') or {}).get('ffmpeg_dir', r'B:\Glazza\tools\ffmpeg\bin'))
        self.ffmpeg, self.ffprobe = str(ffdir / 'ffmpeg.exe'), str(ffdir / 'ffprobe.exe')

    def start(self):
        if not self.enabled:
            return
        for cid in self.ids:
            threading.Thread(target=self.loop, args=(self.cameras[cid],), daemon=True).start()
        threading.Thread(target=self.job_worker, daemon=True).start()
        log.info('Приоритетные камеры: %s, опрос раз в %.1f с', ', '.join(sorted(self.ids)), self.interval)

    def loop(self, cam):
        auth = httpx.DigestAuth(self.nvr['user'], self.nvr['password'])
        with httpx.Client(auth=auth, timeout=10) as client:
            while True:
                started = time.time()
                try:
                    r = client.get(f"http://{self.nvr['host']}/ISAPI/Streaming/channels/{cam['channel']}01/picture")
                    r.raise_for_status()
                    frame = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
                    if frame is None:
                        raise ValueError('не картинка')
                    self.feed(cam, frame, time.time())
                except Exception as error:
                    self.status[cam['id']].update(error=str(error)[:120], persons=None)
                    log.warning('%s: %s', cam['name'], error)
                    time.sleep(2)
                time.sleep(max(0.05, self.interval - (time.time() - started)))

    def feed(self, cam, frame, now):
        """Один кадр приоритетной камеры; now передаётся снаружи, чтобы правила можно было проверить на записи."""
        boxes = self.detect(frame)
        st = self.status[cam['id']]
        st.update(persons=len(boxes), last_ok=now, error='')
        self.clipper.request(cam, len(boxes))
        rule = self.rules[cam['id']]
        # Для правил берутся только уверенные и достаточно крупные силуэты: отражения в стекле и обрезки дают ложные срабатывания.
        min_score, min_height = float(rule.get('min_score', 0.8)), float(rule.get('min_height', 0.2))
        ignore = rule.get('ignore_zones', [])
        boxes = [b for b in boxes if b[4] >= min_score and (b[3] - b[1]) >= min_height
                 and not any(inside(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2), z) for z in ignore)]
        kind = rule.get('rule')
        staff = rule.get('staff_zone')
        points = [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b in boxes]
        if kind == 'exit_no_pay' and staff:
            points = [p for p in points if not inside(p, staff)]  # кассир за стойкой не отслеживается
        by_point = {((b[0] + b[2]) / 2, (b[1] + b[3]) / 2): b for b in boxes}
        tracker = self.trackers[cam['id']]

        def observe(track, dt, point):
            track['box'] = by_point.get(point)
            if kind == 'exit_no_pay':
                if inside(point, rule['counter_zone']):
                    track['counter'] += dt
                if inside(point, rule.get('staff_zone', [2, 2, 2, 2])):
                    track['staff'] += dt
            elif kind == 'linger':
                if math.hypot(point[0] - track['ax'], point[1] - track['ay']) > float(rule.get('radius', 0.12)):
                    track.update(ax=point[0], ay=point[1], since=now)

        gone = tracker.update(points, now, observe)
        if kind == 'exit_no_pay':
            for t in gone:
                self.check_exit(cam, rule, t, frame)
        elif kind == 'linger':
            for t in tracker.live:
                seconds = now - t['since']
                if not t['fired'] and seconds >= float(rule.get('seconds', 12)):
                    t['fired'] = True
                    self.raise_event(cam, 'suspicious_linger', f'задержался на месте на {int(seconds)} с (стеллаж, холодильники)',
                                     frame, [t['box']] if t['box'] else [], now)

    def check_exit(self, cam, rule, t, frame):
        """Трек закончился. Выход мимо кассы: пришёл из зала, у кассы был меньше min_dwell и исчез у двери.
        У двери человек часто пропадает на пару секунд (проём), поэтому трек, оборвавшийся на подходе к двери,
        связывается с новым треком у двери, появившимся в течение link_seconds."""
        pending = self.pending.setdefault(cam['id'], [])
        pending[:] = [p for p in pending if t['last'] - p['last'] < 60]
        candidate = None
        came_from_hall = t['x0'] > float(rule.get('from_x', 0.45))
        if (t['last'] - t['first'] >= 1 and came_from_hall and t['counter'] < float(rule.get('min_dwell', 6))
                and t['staff'] < 8):
            if inside((t['x'], t['y']), rule['exit_zone']):
                candidate = t
            elif inside((t['x'], t['y']), rule.get('approach_zone', [2, 2, 2, 2])):
                pending.append(t)
        if candidate is None and inside((t['x0'], t['y0']), rule['exit_zone']):
            for p in pending:
                if 0 <= t['first'] - p['last'] <= float(rule.get('link_seconds', 5)):
                    candidate = p
        if candidate and not candidate['fired']:
            candidate['fired'] = True
            self.raise_event(cam, 'suspicious_exit', f"вышел из зала мимо кассы, у кассы был {candidate['counter']:.0f} с", frame,
                             [candidate['box']] if candidate['box'] else [], candidate['last'])

    def raise_event(self, cam, kind, detail, frame, boxes, when):
        key = (cam['id'], kind)
        now = time.time()
        self.history = [h for h in self.history if now - h < 3600]
        if now - self.sent_at.get(key, 0) < self.cooldown or len(self.history) >= self.hourly:
            return
        self.sent_at[key] = now
        self.history.append(now)
        self.stats['events'] += 1
        path = self.save(cam, kind, len(boxes), detail, frame, boxes)
        log.info('ПОДОЗРИТЕЛЬНО %s %s: %s', cam['name'], kind, detail)
        try:
            self.jobs.put_nowait((cam, kind, detail, when, path))
        except queue.Full:
            self.stats['last_error'] = 'очередь клипов заполнена'

    def pull(self, cam, when, directory):
        start = self.clock.nvr_time(when - self.pre)
        end = self.clock.nvr_time(when + self.post)
        out = Path(directory) / f"{cam['id']}_{int(when)}_pre.mp4"
        url = (f"rtsp://{self.nvr['user']}:{self.nvr['password']}@{self.nvr['host']}:554/Streaming/tracks/{cam['channel']}01"
               f"?starttime={start:%Y%m%dT%H%M%S}Z&endtime={end:%Y%m%dT%H%M%S}Z")
        try:
            run = subprocess.run([self.ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-rtsp_transport', 'tcp', '-i', url,
                                  '-t', str(self.pre + self.post), '-an', '-vf', 'scale=960:-2', '-c:v', 'libx264', '-crf', '28',
                                  '-preset', 'veryfast', '-movflags', '+faststart', '-y', str(out)],
                                 capture_output=True, timeout=self.pre + self.post + 90)
        except subprocess.TimeoutExpired:
            raise RuntimeError('ffmpeg: архив не ответил вовремя') from None  # в тексте исключения был бы адрес с паролем
        if run.returncode != 0 or not out.is_file():
            raise RuntimeError('ffmpeg: ' + run.stderr.decode('utf-8', 'ignore').replace(self.nvr['password'], '***')[-200:])
        probe = subprocess.run([self.ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1',
                                str(out)], capture_output=True, text=True, timeout=30)
        return out, float(probe.stdout.strip())

    def job_worker(self):
        with tempfile.TemporaryDirectory(prefix='prio-', dir=(self.clipper.cfg.get('temp_dir') or None)) as directory:
            while True:
                cam, kind, detail, when, snapshot = self.jobs.get()
                clip = None
                try:
                    shown = time.strftime('%H:%M:%S', time.localtime(when))
                    camera_time = self.clock.nvr_time(when).strftime('%H:%M:%S')
                    # Уведомление уходит сразу, клип догоняет отдельным сообщением.
                    if self.notifier.push(f"⚠️ Подозрительное действие: {cam['name']}\nВремя: {shown} (на камере {camera_time})\n"
                                          f"{detail.capitalize()}.\nСигнал для проверки оператором, не доказательство кражи.\n"
                                          f"Клип ({self.pre} с до и {self.post} с после) придёт следом."):
                        self.stats['sent'] += 1
                    # NVR отдаёт из архива только записанное минуту назад и раньше: ближе он отвечает 400 или зависает.
                    time.sleep(max(0, when + self.post + self.lag - time.time()))
                    clip, duration = None, 0
                    for attempt in range(2):
                        try:
                            clip, duration = self.pull(cam, when, directory)
                            break
                        except Exception as error:
                            self.stats['last_error'] = str(error)[:200]
                            log.warning('Клип из архива %s (попытка %d): %s', cam['id'], attempt + 1, str(error)[:200])
                            time.sleep(45)
                    self.notifier.push(f"Клип: {cam['name']}, {shown}" if clip else
                                       f"Клип из архива получить не удалось ({cam['name']}, {shown}).", clip)
                    if clip and self.clipper.enabled and cam['id'] in (self.clipper.only or {cam['id']}):
                        try:
                            self.clipper.send(cam['id'], clip, when - self.pre, duration)
                        except Exception as error:
                            log.warning('Клип не передан анализатору: %s', str(error)[:120])
                except Exception as error:
                    self.stats['last_error'] = str(error)[:200]
                    log.warning('Подозрительное действие %s: %s', cam['id'], str(error)[:200])
                finally:
                    if clip:
                        clip.unlink(missing_ok=True)

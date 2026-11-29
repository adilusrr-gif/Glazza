"""Standalone store monitor: person detection on NVR snapshots + simple behaviour rules.

Rules produce *signals for human review*, not proof of theft:
  loiter      - a person stays in place for >= loiter_seconds
  crowd       - >= crowd_count people in one frame
  after_hours - any person while the store is closed (disabled unless configured)
"""
import base64
import datetime
import html
import json
import logging
import math
import os
import sqlite3
import threading
import time
from pathlib import Path

CONFIG = Path(os.environ.get('WATCHER_CONFIG', r'B:\Glazza\watcher\watcher.json'))
ROOT = CONFIG.parent
os.environ.setdefault('TORCH_HOME', str(ROOT / 'torch'))

import cv2
import httpx
import numpy as np
import torch
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from clipper import Clipper
from notifier import Notifier
from priority import PriorityWatch

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
# Адреса запросов к Telegram содержат токен бота: журнал httpx не должен их писать.
logging.getLogger('httpx').setLevel(logging.WARNING)
log = logging.getLogger('watcher')

cfg = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
clipper = Clipper(cfg)
notifier = Notifier(cfg, ROOT)
SNAPS = ROOT / 'snaps'
SNAPS.mkdir(exist_ok=True)
db = sqlite3.connect(ROOT / 'events.db', check_same_thread=False)
db_lock = threading.Lock()
db.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, camera TEXT, kind TEXT, persons INTEGER, detail TEXT, snap TEXT)')
db.commit()
status = {c['id']: {'name': c['name'], 'persons': None, 'last_ok': None, 'error': 'ожидание'} for c in cfg['cameras']}

torch.set_num_threads(int(cfg.get('torch_threads', 2)))
from torchvision.models.detection import FasterRCNN_MobileNet_V3_Large_FPN_Weights, fasterrcnn_mobilenet_v3_large_fpn
model = fasterrcnn_mobilenet_v3_large_fpn(weights=FasterRCNN_MobileNet_V3_Large_FPN_Weights.COCO_V1,
                                          box_score_thresh=float(cfg.get('score', 0.55)), min_size=480, max_size=720).eval()


def detect(frame):
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    tensor = torch.from_numpy(rgb).permute(2, 0, 1).float() / 255
    with torch.no_grad():
        out = model([tensor])[0]
    boxes = []
    h, w = frame.shape[:2]
    for box, label, score in zip(out['boxes'].tolist(), out['labels'].tolist(), out['scores'].tolist()):
        if label == 1:
            x1, y1, x2, y2 = box
            boxes.append((x1 / w, y1 / h, x2 / w, y2 / h, score))
    return boxes


def ignored(box, zones):
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return any(z[0] <= cx <= z[2] and z[1] <= cy <= z[3] for z in zones)


def save_event(cam, kind, persons, detail, frame, boxes, push=True):
    img = frame.copy()
    h, w = img.shape[:2]
    for x1, y1, x2, y2, _ in boxes:
        cv2.rectangle(img, (int(x1 * w), int(y1 * h)), (int(x2 * w), int(y2 * h)), (0, 0, 255), 2)
    name = f"{cam['id']}_{int(time.time())}_{kind}.jpg"
    cv2.imwrite(str(SNAPS / name), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    with db_lock:
        db.execute('INSERT INTO events(ts,camera,kind,persons,detail,snap) VALUES(?,?,?,?,?,?)',
                   (time.time(), cam['name'], kind, persons, detail, name))
        db.commit()
    log.info('EVENT %s %s %s', cam['name'], kind, detail)
    if push:
        push_to_glazza(cam, kind, persons, detail, SNAPS / name, name)
    return SNAPS / name


def push_to_glazza(cam, kind, persons, detail, path, name):
    target = cfg.get('glazza')
    if not target:
        return
    try:
        body = {'camera': cam['id'], 'kind': kind, 'source_id': name[:-4], 'started': time.time(),
                'persons': persons, 'detail': detail, 'snapshot': base64.b64encode(path.read_bytes()).decode()}
        r = httpx.post(target['url'].rstrip('/') + '/api/watcher/events', json=body,
                       headers={'X-Worker-Key': target['worker_key']}, timeout=15)
        r.raise_for_status()
    except Exception as error:
        log.warning('Glazza не принял событие %s: %s', name, error)


tracks = {c['id']: [] for c in cfg['cameras']}
cooldown = {}


def fire(cam, kind, persons, detail, frame, boxes):
    key = (cam['id'], kind)
    if time.time() < cooldown.get(key, 0):
        return
    cooldown[key] = time.time() + float(cfg.get('cooldown_seconds', 600))
    save_event(cam, kind, persons, detail, frame, boxes)


def update_tracks(cam, boxes, now):
    live = tracks[cam['id']]
    still = float(cfg.get('still_radius', 0.05))
    match_r = float(cfg.get('match_radius', 0.12))
    used = set()
    for box in boxes:
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        best, dist = None, match_r
        for i, t in enumerate(live):
            d = math.hypot(cx - t['x'], cy - t['y'])
            if i not in used and d < dist:
                best, dist = i, d
        if best is None:
            live.append({'x': cx, 'y': cy, 'ax': cx, 'ay': cy, 'since': now, 'seen': now, 'box': box})
            used.add(len(live) - 1)
        else:
            t = live[best]
            used.add(best)
            t.update(x=cx, y=cy, seen=now, box=box)
            if math.hypot(cx - t['ax'], cy - t['ay']) > still:
                t.update(ax=cx, ay=cy, since=now)
    live[:] = [t for t in live if now - t['seen'] < float(cfg.get('track_timeout', 45))]


prev_gray, skip_streak = {}, {}


def quiet(cam, frame):
    """Статичная сцена, на прошлом кадре людей не было: тяжёлый детектор не запускаем (раз в 10 кадров всё же проверяем)."""
    small = cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY)
    before = prev_gray.get(cam['id'])
    prev_gray[cam['id']] = small
    if before is None or status[cam['id']]['persons'] != 0 or skip_streak.get(cam['id'], 0) >= 10:
        skip_streak[cam['id']] = 0
        return False
    if float(cv2.absdiff(small, before).mean()) < float(cfg.get('motion_threshold', 2.0)):
        skip_streak[cam['id']] = skip_streak.get(cam['id'], 0) + 1
        return True
    skip_streak[cam['id']] = 0
    return False


def process(cam, frame):
    now = time.time()
    if quiet(cam, frame):
        boxes = []
    else:
        boxes = [b for b in detect(frame) if not ignored(b, cam.get('ignore', []))]
    st = status[cam['id']]
    st.update(persons=len(boxes), last_ok=now, error='')
    update_tracks(cam, boxes, now)
    clipper.request(cam, len(boxes))
    loiter = float(cfg.get('loiter_seconds', 120))
    for t in tracks[cam['id']]:
        if now - t['since'] >= loiter:
            fire(cam, 'loiter', len(boxes), f"стоит на месте {int(now - t['since'])} с", frame, [t['box']])
    if len(boxes) >= int(cfg.get('crowd_count', 6)):
        fire(cam, 'crowd', len(boxes), f'людей в кадре: {len(boxes)}', frame, boxes)
    hours = cfg.get('after_hours')
    if hours and boxes:
        hour = datetime.datetime.now().hour + datetime.datetime.now().minute / 60
        if not (hours['open'] <= hour < hours['close']):
            fire(cam, 'after_hours', len(boxes), 'человек в кадре вне часов работы', frame, boxes)


# Приоритетные камеры опрашиваются отдельно и чаще (priority.py); сигналы уходят только в Telegram и в базу watcher.
prio = PriorityWatch(cfg, detect, status, clipper, notifier,
                     lambda cam, kind, persons, detail, frame, boxes: save_event(cam, kind, persons, detail, frame, boxes, push=False))


def worker():
    auth = httpx.DigestAuth(cfg['nvr']['user'], cfg['nvr']['password'])
    base = f"http://{cfg['nvr']['host']}"
    interval = float(cfg.get('cycle_pause', 1))
    last_clean = 0
    with httpx.Client(auth=auth, timeout=10) as client:
        while True:
            for cam in cfg['cameras']:
                if cam['id'] in prio.ids:
                    continue
                try:
                    r = client.get(f"{base}/ISAPI/Streaming/channels/{cam['channel']}01/picture")
                    r.raise_for_status()
                    frame = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
                    if frame is None:
                        raise ValueError('не картинка')
                    process(cam, frame)
                except Exception as error:
                    status[cam['id']].update(error=str(error)[:120], persons=None)
                    log.warning('%s: %s', cam['name'], error)
                    time.sleep(2)
            if time.time() - last_clean > 3600:
                last_clean = time.time()
                limit = time.time() - 86400 * int(cfg.get('retention_days', 14))
                with db_lock:
                    db.execute('DELETE FROM events WHERE ts<?', (limit,))
                    db.commit()
                for f in SNAPS.glob('*.jpg'):
                    if f.stat().st_mtime < limit:
                        f.unlink()
            time.sleep(interval)


KINDS = {'loiter': 'Долго стоит на месте', 'crowd': 'Скопление людей', 'after_hours': 'Вне часов работы',
         'suspicious_exit': 'Подозрительно: вышел мимо кассы', 'suspicious_linger': 'Подозрительно: задержался у стеллажа'}
app = FastAPI()


@app.get('/api/clips')
def api_clips():
    return {**clipper.stats, 'telegram': notifier.stats, 'priority': prio.stats}


@app.get('/api/status')
def api_status():
    return status


@app.get('/snap/{name}')
def snap(name: str):
    path = (SNAPS / name).resolve()
    if path.parent != SNAPS.resolve() or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


@app.get('/', response_class=HTMLResponse)
def index():
    with db_lock:
        rows = db.execute('SELECT ts,camera,kind,persons,detail,snap FROM events ORDER BY ts DESC LIMIT 60').fetchall()
    cams = ''.join(
        f"<tr><td>{html.escape(s['name'])}</td><td>{'—' if s['persons'] is None else s['persons']}</td>"
        f"<td>{time.strftime('%H:%M:%S', time.localtime(s['last_ok'])) if s['last_ok'] else '—'}</td>"
        f"<td>{html.escape(s['error'])}</td></tr>" for s in status.values())
    events = ''.join(
        f"<div class=e><a href='/snap/{html.escape(sn)}'><img src='/snap/{html.escape(sn)}' loading=lazy></a>"
        f"<b>{html.escape(KINDS.get(k, k))}</b><br>{html.escape(cam)}<br>{html.escape(d)}<br>"
        f"<small>{time.strftime('%d.%m %H:%M:%S', time.localtime(ts))}</small></div>"
        for ts, cam, k, p, d, sn in rows) or '<p>Событий пока нет.</p>'
    return f"""<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=20>
<title>Мониторинг магазина</title>
<style>body{{font:14px system-ui;margin:16px;background:#fafafa;color:#222}}table{{border-collapse:collapse}}
td,th{{border:1px solid #ccc;padding:4px 10px}}.g{{display:flex;flex-wrap:wrap;gap:12px}}
.e{{width:260px;background:#fff;border:1px solid #ddd;padding:8px}}.e img{{width:100%}}</style>
<h2>Мониторинг магазина</h2>
<p>Сигналы для проверки оператором, а не доказательство кражи.</p>
<table><tr><th>Камера</th><th>Людей</th><th>Последний кадр</th><th>Ошибка</th></tr>{cams}</table>
<h3>События</h3><div class=g>{events}</div>"""


if __name__ == '__main__':
    threading.Thread(target=worker, daemon=True).start()
    prio.start()
    uvicorn.run(app, host='127.0.0.1', port=int(cfg.get('port', 8092)), log_level='warning')

"""Мониторинг служб Glazza с предупреждениями в Telegram.

Отдельный процесс, не зависит от watcher. Каждые 30 секунд проверяет:
  панель Glazza, анализатор (модель VadCLIP), watcher (свежие кадры камер), доступность NVR,
  очередь анализа (застрявшие задания) и свободное место на диске.
Предупреждение уходит после двух неудачных проверок подряд (≈1 минута), при восстановлении
приходит сообщение «снова работает», при долгой аварии напоминание раз в час.
"""
import json
import logging
import shutil
import socket
import sqlite3
import time

import httpx

ROOT = r'B:\Glazza'
WATCHER_CFG = ROOT + r'\watcher\watcher.json'
INTERVAL = 30
FAILS_TO_ALERT = 2
REMIND_SECONDS = 3600
MIN_FREE_GB = 10

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logging.getLogger('httpx').setLevel(logging.WARNING)  # адреса Telegram содержат токен
log = logging.getLogger('monitor')


def read_env():
    values = {}
    for line in open(ROOT + r'\.env', encoding='utf-8-sig'):
        if '=' in line:
            key, value = line.strip().split('=', 1)
            values[key] = value
    return values


cfg = json.load(open(WATCHER_CFG, encoding='utf-8-sig'))
TOKEN, CHATS = cfg['telegram']['token'], cfg['telegram']['chat_ids']
NVR_HOST = cfg['nvr']['host']
WORKER_KEY = read_env()['GLAZZA_WORKER_KEY']


def check_panel():
    r = httpx.get('http://127.0.0.1:8080/healthz', timeout=8)
    return r.status_code == 200 and r.json().get('status') == 'ok', f'HTTP {r.status_code}'


def check_analyzer():
    r = httpx.get('http://127.0.0.1:8091/health', headers={'X-Worker-Key': WORKER_KEY}, timeout=8)
    models = {m['id']: m['state'] for m in r.json().get('models', [])}
    ok = r.status_code == 200 and r.json().get('state') == 'ready' and models.get('vadclip') == 'ready'
    return ok, f"модель VadCLIP: {models.get('vadclip', 'нет данных')}"


def check_watcher():
    status = httpx.get('http://127.0.0.1:8092/api/status', timeout=8).json()
    now = time.time()
    fresh = sum(1 for s in status.values() if s.get('last_ok') and now - s['last_ok'] < 180)
    return fresh >= max(1, int(len(status) * 0.7)), f'камер со свежими кадрами: {fresh} из {len(status)}'


def check_nvr():
    for port in (554, 80):
        try:
            socket.create_connection((NVR_HOST, port), timeout=4).close()
            return True, f'порт {port} отвечает'
        except OSError:
            continue
    return False, f'{NVR_HOST} не отвечает'


def check_queue():
    db = sqlite3.connect(f'file:{ROOT}\\data\\glazza.db?mode=ro', uri=True, timeout=10)
    now = time.time()
    stuck = db.execute("SELECT count(*) FROM jobs WHERE state='running' AND updated<?", (now - 900,)).fetchone()[0]
    oldest = db.execute("SELECT min(created) FROM jobs WHERE state='queued'").fetchone()[0]
    backlog = oldest is not None and now - oldest > 1800
    return not stuck and not backlog, f'застрявших заданий: {stuck}, самое старое в очереди: ' + (
        f'{int((now - oldest) / 60)} мин' if oldest else 'нет')


def check_disk():
    free = shutil.disk_usage('B:\\').free / 1e9
    return free >= MIN_FREE_GB, f'свободно {free:.0f} ГБ на диске B:'


CHECKS = [
    ('Панель Glazza (порт 8080)', check_panel),
    ('Анализатор кражи (порт 8091)', check_analyzer),
    ('Watcher: детектор и нарезка клипов (порт 8092)', check_watcher),
    ('Видеорегистратор NVR', check_nvr),
    ('Очередь анализа', check_queue),
    ('Место на диске', check_disk),
]


def notify(text):
    ok = True
    for chat in CHATS:
        try:
            httpx.post(f'https://api.telegram.org/bot{TOKEN}/sendMessage', json={'chat_id': chat, 'text': text},
                       timeout=20).raise_for_status()
        except httpx.HTTPError as error:
            ok = False
            log.warning('Telegram недоступен (%s)', type(error).__name__)
    if ok:
        log.info('Отправлено в Telegram: %s', text.splitlines()[0][:100])
    return ok


def clock(ts):
    return time.strftime('%H:%M:%S', time.localtime(ts))


def main():
    state = {name: {'fails': 0, 'down_since': None, 'alerted': 0.0} for name, _ in CHECKS}
    notify('ℹ️ Мониторинг Glazza запущен. Слежу за панелью, анализатором, watcher, NVR, очередью анализа и диском.')
    while True:
        now = time.time()
        for name, check in CHECKS:
            s = state[name]
            try:
                ok, detail = check()
            except Exception as error:
                ok, detail = False, f'нет ответа ({type(error).__name__})'
            if ok:
                if s['alerted']:
                    lasted = int((now - s['down_since']) / 60)
                    if notify(f'🟢 {name}: снова работает ({detail}). Сбой длился около {lasted} мин.'):
                        s['alerted'] = 0.0
                    else:
                        continue
                s.update(fails=0, down_since=None)
                continue
            s['fails'] += 1
            s['down_since'] = s['down_since'] or now
            log.warning('%s: %s', name, detail)
            if s['fails'] >= FAILS_TO_ALERT and now - s['alerted'] >= (REMIND_SECONDS if s['alerted'] else 0):
                first = not s['alerted']
                text = (f'🔴 {name}: ПРОБЛЕМА\n{detail}\nС {clock(s["down_since"])}.' if first else
                        f'🔴 {name}: всё ещё не работает ({detail}), с {clock(s["down_since"])}.')
                if notify(text):
                    s['alerted'] = now
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()

"""Уведомления в Telegram о находках «возможная кража».

Раз в 15 секунд служба спрашивает у Glazza новые находки анализатора и отправляет в Telegram
сообщение с клипом (если файл ещё хранится). Отправленные находки запоминаются в notified.json,
поэтому после перезапуска повторов нет. Токен бота хранится только в watcher.json.
"""
import json
import logging
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger('notifier')


class Notifier:
    def __init__(self, cfg, root):
        tg = cfg.get('telegram') or {}
        self.token = tg.get('token', '')
        self.chats = [str(c) for c in tg.get('chat_ids', [])]
        self.glazza = cfg.get('glazza') or {}
        self.jobs = Path(tg.get('jobs_dir', r'B:\Glazza\data\jobs'))
        self.state_file = Path(root) / 'notified.json'
        self.enabled = bool(self.token and self.chats and self.glazza)
        self.stats = {'enabled': self.enabled, 'sent': 0, 'last_error': ''}
        try:
            self.done = json.loads(self.state_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self.done = {}
        if self.enabled:
            threading.Thread(target=self.loop, daemon=True).start()

    def alerts(self):
        r = httpx.get(self.glazza['url'].rstrip('/') + '/api/watcher/alerts', params={'hours': 24},
                      headers={'X-Worker-Key': self.glazza['worker_key']}, timeout=15)
        r.raise_for_status()
        return r.json()

    def deliver(self, chat, alert):
        when = time.strftime('%d.%m %H:%M:%S', time.localtime(alert['started']))
        score = alert.get('score')
        text = (f"⚠️ Возможная кража\nКамера: {alert.get('camera_name') or alert['camera']}\nВремя: {when}"
                + (f"\nОценка модели: {round(score * 100)}%" if isinstance(score, (int, float)) else '')
                + "\nСигнал требует проверки оператором: откройте Glazza → События.")
        base = f'https://api.telegram.org/bot{self.token}/'
        # Тревога уходит сразу текстом: загрузка клипа может занять около минуты.
        httpx.post(base + 'sendMessage', json={'chat_id': chat, 'text': text}, timeout=20).raise_for_status()
        clip = self.jobs / alert['file'] if alert.get('file') else None
        if clip and clip.is_file() and clip.stat().st_size < 49_000_000:
            caption = f"Клип: {alert.get('camera_name') or alert['camera']}, {when}"
            try:
                with clip.open('rb') as handle:
                    httpx.post(base + 'sendVideo', data={'chat_id': chat, 'caption': caption, 'supports_streaming': 'true'},
                               files={'video': (clip.name, handle, 'video/mp4')}, timeout=180).raise_for_status()
            except httpx.HTTPError as error:
                # Текст уже доставлен; повторять тревогу из-за клипа не нужно.
                log.warning('Telegram: клип не отправлен (%s)', type(error).__name__)

    def push(self, text, video=None):
        """Разовое сообщение во все чаты: видео с подписью, а если клипа нет или он не ушёл, то обычный текст."""
        if not self.enabled:
            return False
        base = f'https://api.telegram.org/bot{self.token}/'
        delivered = False
        for chat in self.chats:
            try:
                if video and Path(video).is_file() and Path(video).stat().st_size < 49_000_000:
                    try:
                        with Path(video).open('rb') as handle:
                            httpx.post(base + 'sendVideo', data={'chat_id': chat, 'caption': text[:1000], 'supports_streaming': 'true'},
                                       files={'video': (Path(video).name, handle, 'video/mp4')}, timeout=180).raise_for_status()
                        delivered = True
                        continue
                    except httpx.HTTPError as error:
                        log.warning('Telegram: видео не отправлено (%s), шлю текст', type(error).__name__)
                httpx.post(base + 'sendMessage', json={'chat_id': chat, 'text': text}, timeout=20).raise_for_status()
                delivered = True
            except httpx.HTTPError as error:
                self.stats['last_error'] = type(error).__name__
                log.warning('Telegram: не удалось отправить (%s)', type(error).__name__)
        return delivered

    def loop(self):
        while True:
            try:
                for alert in self.alerts():
                    sent = self.done.setdefault(alert['id'], [])
                    for chat in self.chats:
                        if chat in sent:
                            continue
                        try:
                            self.deliver(chat, alert)
                        except httpx.HTTPError as error:
                            # Адрес запроса содержит токен: в журнал пишем только тип ошибки.
                            self.stats['last_error'] = type(error).__name__
                            log.warning('Telegram: не удалось отправить (%s)', type(error).__name__)
                            continue
                        sent.append(chat)
                        self.stats['sent'] += 1
                        log.info('Уведомление о находке %s отправлено', alert['id'][:8])
                    self.state_file.write_text(json.dumps(self.done), encoding='utf-8')
            except Exception as error:
                self.stats['last_error'] = type(error).__name__
                log.warning('Опрос Glazza: %s', type(error).__name__)
            time.sleep(15)

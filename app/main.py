import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import time
import uuid
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .admission import register as register_admission
from .retail import register as register_retail
from .retail_multicam_config import register as register_retail_multicam
from .visits_config import register as register_visits_config
from . import visits
from .restaurant import register as register_restaurant
from .platform import register as register_platform, check_site, modules_for
from .config import Settings
from .engine import Engine, seed_demo
from .frigate import atomic_config, validate_names
from .schemas import Camera, CameraLocation, Login, Review, WatcherEvent, ZoneUpdate
from .store import Store, password_hash, password_matches
from .video import MIME_TYPES, video_suffix

STATIC = Path(__file__).parent / 'static'


def create_app(settings=None, background=True):
    settings = settings or Settings.from_env()
    if len(settings.password) < 12:
        raise RuntimeError('Set GLAZZA_PASSWORD to at least 12 characters; run python scripts/setup.py')
    if len(settings.worker_key) < 32:
        raise RuntimeError('GLAZZA_WORKER_KEY must contain at least 32 characters')
    if not 1 <= settings.retention_days <= 3650:
        raise RuntimeError('GLAZZA_RETENTION_DAYS must be 1..3650')
    if not 1 <= settings.mqtt_port <= 65535 or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', settings.mqtt_prefix):
        raise RuntimeError('Set a valid GLAZZA_MQTT_PORT and GLAZZA_MQTT_PREFIX')
    store = Store(settings.data)
    (settings.data / 'jobs').mkdir(exist_ok=True, mode=0o700)
    mode = 'demo' if settings.demo else 'live'
    previous = store.rows("SELECT value FROM meta WHERE key='mode'")
    if previous and previous[0]['value'] != mode:
        raise RuntimeError('Demo and live require separate GLAZZA_DATA directories')
    store.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('mode',?)", (mode,))
    store.execute('INSERT OR IGNORE INTO users(name,password) VALUES(?,?)', (settings.username, password_hash(settings.password)))
    if settings.demo:
        seed_demo(store)
    engine = Engine(store, settings)
    attempts = {}

    @asynccontextmanager
    async def lifespan(app):
        if background:
            await engine.start()
        yield
        await engine.close()

    app = FastAPI(title='Glazza', version='0.1.0', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.engine, app.state.settings = store, engine, settings

    @app.middleware('http')
    async def secure_headers(request, call_next):
        # Reject cross-origin writes even before parsing multipart/form bodies.
        origin = request.headers.get('origin')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and origin and origin != str(request.base_url).rstrip('/'):
            return JSONResponse({'detail': 'Недопустимый источник запроса'}, status_code=403)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer' if request.url.path == '/staff' else 'same-origin'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data: https://tile.openstreetmap.org; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        if request.url.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Do not echo RTSP passwords or login input in Pydantic error responses.
        return JSONResponse({'detail': [{'loc': list(e['loc']), 'msg': e['msg']} for e in exc.errors()]}, status_code=422)

    def authenticated(request: Request):
        token = request.cookies.get('glazza_session', '')
        digest = hashlib.sha256(token.encode()).hexdigest()
        sessions = store.rows('SELECT * FROM sessions WHERE token=? AND expires>?', (digest, time.time()))
        if not sessions:
            raise HTTPException(401, 'Войдите в Glazza')
        session = sessions[0]
        if request.method not in ('GET', 'HEAD') and not secrets.compare_digest(request.headers.get('X-CSRF-Token', ''), session['csrf']):
            raise HTTPException(403, 'Сессия устарела. Обновите страницу')
        return session

    def writable():
        if settings.demo:
            raise HTTPException(409, 'Настройка оборудования недоступна в демонстрации')

    def check_camera_names(candidate):
        cameras = [camera for camera in store.cameras() if camera['id'] != candidate['id']]
        try:
            validate_names([*cameras, candidate])
        except ValueError as error:
            raise HTTPException(422, str(error))

    register_admission(app, store, engine, authenticated, writable)
    register_platform(app, store, engine, authenticated, writable)
    register_retail(app, store, authenticated, writable)
    register_retail_multicam(app, store, authenticated, writable)
    register_visits_config(app, store, authenticated, writable)

    def require_retail_site(site_id):
        rows = store.rows('SELECT profile FROM sites WHERE id=?', (site_id,))
        if not rows or rows[0]['profile'] != 'retail':
            raise HTTPException(404, 'Магазин не найден')

    @app.get('/api/retail/visits/{site_id}')
    def recent_visits(site_id: str, limit: int = 100, active_only: bool = False, user=Depends(authenticated)):
        require_retail_site(site_id)
        config = store.rows('SELECT state FROM retail_visit_configs WHERE site_id=?', (site_id,))
        now = time.time()
        return {'visits': visits.list_visits(store, site_id, now, limit=max(1, min(limit, 500)), active_only=active_only),
                'configured': bool(config), 'state': config[0]['state'] if config else None,
                'checked_at': now, 'poll_seconds': settings.poll_seconds}

    @app.get('/api/retail/visits/{site_id}/{visit_id}')
    def visit_timeline(site_id: str, visit_id: str, user=Depends(authenticated)):
        require_retail_site(site_id)
        result = visits.get_visit(store, site_id, visit_id, time.time())
        if result is None:
            raise HTTPException(404, 'Визит не найден')
        return result
    register_restaurant(app, store, engine, authenticated, writable)

    @app.get('/healthz')
    def health():
        return {'status': 'ok', 'version': '0.1.0'}

    @app.post('/api/login')
    def login(body: Login, request: Request, response: Response):
        now = time.time()
        ip = request.client.host if request.client else 'unknown'
        for key in list(attempts):
            if attempts[key][1] < now - 300:
                attempts.pop(key, None)
        count, last = attempts.get(ip, (0, now))
        if count >= 10:
            raise HTTPException(429, 'Слишком много попыток. Подождите 5 минут')
        attempts[ip] = (count + 1, now)
        users = store.rows('SELECT password FROM users WHERE name=?', (body.username,))
        # A constant-cost hash is also performed for unknown users.
        encoded = users[0]['password'] if users else password_hash('invalid-user-placeholder')
        if not password_matches(body.password, encoded) or not users:
            raise HTTPException(401, 'Неверный логин или пароль')
        attempts.pop(ip, None)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        store.execute('INSERT INTO sessions VALUES(?,?,?,?)', (hashlib.sha256(token.encode()).hexdigest(), body.username, csrf, now + 43200))
        response.set_cookie('glazza_session', token, httponly=True, secure=settings.secure_cookie, samesite='strict', max_age=43200)
        store.audit(body.username, 'login', 'session')
        return {'username': body.username, 'csrf': csrf, 'demo': settings.demo}

    @app.get('/api/session')
    def session(user=Depends(authenticated)):
        return {'username': user['username'], 'csrf': user['csrf'], 'demo': settings.demo}

    @app.post('/api/logout')
    def logout(response: Response, user=Depends(authenticated)):
        store.execute('DELETE FROM sessions WHERE token=?', (user['token'],))
        response.delete_cookie('glazza_session')
        return {'ok': True}

    @app.get('/api/overview')
    def overview(site_id: str | None = None, user=Depends(authenticated)):
        check_site(store, site_id)
        scope = ' AND site_id=?' if site_id else ''
        args = (site_id,) if site_id else ()
        counts = {r['kind']: r['n'] for r in store.rows('SELECT kind,count(*) AS n FROM events WHERE started>?' + scope + ' GROUP BY kind', (time.time()-86400,*args))}
        routes = store.rows("""SELECT r.camera,r.state FROM retail_routes r
            JOIN cameras c ON c.id=r.camera JOIN sites s ON s.id=c.site_id
            WHERE s.profile='retail' AND c.site_id=? ORDER BY r.camera""", (site_id,)) if site_id else []
        route_cameras = [r['camera'] for r in routes if r['state'] == 'active']
        multicam = store.rows('SELECT * FROM retail_multicam_routes WHERE site_id=?', (site_id,)) if site_id else []
        return {'mode':mode,'site_id':site_id,'cameras':len(store.cameras(site_id=site_id)),'counts':counts,
                'retail_multicam':multicam[0] if multicam else None,
                'retail_routes':{'camera_ids':route_cameras,'active':len(route_cameras),
                                'invalidated':len(routes) - len(route_cameras)},
                'pending_fights':store.rows("SELECT count(*) AS n FROM events WHERE status='new' AND kind='fight'"+scope,args)[0]['n'],
                'pending_thefts':store.rows("SELECT count(*) AS n FROM events WHERE status='new' AND kind='theft'"+scope,args)[0]['n'],
                'pending':store.rows("SELECT count(*) AS n FROM events WHERE status='new' AND kind NOT IN ('person','retail_journey')"+scope,args)[0]['n'],
                'health':engine.health_snapshot(),'jobs':store.rows('SELECT state,count(*) AS n FROM jobs WHERE 1=1'+scope+' GROUP BY state',args),
                'retention_days':settings.retention_days}

    @app.get('/api/cameras')
    def cameras(site_id: str | None = None, user=Depends(authenticated)):
        check_site(store, site_id)
        return store.cameras(site_id=site_id)

    @app.get('/api/cameras/status')
    def camera_status(user=Depends(authenticated)):
        latest, alerts = store.camera_activity()
        return {camera['id']: {**engine.camera_signal(camera['id']), 'pending_alerts': alerts.get(camera['id'], 0),
                               'latest_event': latest.get(camera['id'])} for camera in store.cameras()}

    @app.post('/api/cameras', status_code=201)
    def add_camera(body: Camera, user=Depends(authenticated)):
        writable()
        if store.rows('SELECT id FROM cameras WHERE id=?', (body.id,)):
            raise HTTPException(409, 'Такой идентификатор камеры уже существует')
        check_camera_names(body.model_dump())
        check_site(store, body.site_id)
        store.execute('INSERT INTO cameras(id,name,stream,zones,analyze,latitude,longitude,site_id) VALUES(?,?,?,?,?,?,?,?)',
                      (body.id, body.name, body.stream, json.dumps([z.model_dump() for z in body.zones]), int(body.analyze), body.latitude, body.longitude, body.site_id))
        store.audit(user['username'], 'camera.create', body.id)
        return {'id': body.id, 'apply_required': True}

    @app.put('/api/cameras/{camera_id}')
    def update_camera(camera_id: str, body: Camera, user=Depends(authenticated)):
        writable()
        if body.id != camera_id:
            raise HTTPException(422, 'Идентификатор нельзя изменить')
        check_camera_names(body.model_dump())
        existing = store.rows('SELECT site_id FROM cameras WHERE id=?', (camera_id,))
        if existing and 'site_id' in body.model_fields_set and existing[0]['site_id'] != body.site_id and engine.restaurant.camera_in_use(camera_id):
            raise HTTPException(409, 'Сначала удалите привязанные к камере ресторанные столы')
        # Keep locations when older clients update camera connection settings.
        location_fields = {'latitude', 'longitude'} & body.model_fields_set
        location_sql = ',latitude=?,longitude=?' if location_fields else ''
        location_args = (body.latitude, body.longitude) if location_fields else ()
        site_sql = ',site_id=?' if 'site_id' in body.model_fields_set else ''
        site_args = (check_site(store, body.site_id),) if site_sql else ()
        changed = store.execute('UPDATE cameras SET name=?,stream=?,zones=?,analyze=?' + location_sql + site_sql + ' WHERE id=?',
                                (body.name, body.stream, json.dumps([z.model_dump() for z in body.zones]), int(body.analyze), *location_args, *site_args, camera_id))
        if not changed:
            raise HTTPException(404, 'Камера не найдена')
        store.audit(user['username'], 'camera.update', camera_id)
        return {'apply_required': True}

    @app.put('/api/cameras/{camera_id}/location')
    def update_camera_location(camera_id: str, body: CameraLocation, user=Depends(authenticated)):
        writable()
        if not store.execute('UPDATE cameras SET latitude=?,longitude=? WHERE id=?',
                             (body.latitude, body.longitude, camera_id)):
            raise HTTPException(404, 'Камера не найдена')
        store.audit(user['username'], 'camera.location', camera_id)
        return {'id': camera_id, **body.model_dump(), 'apply_required': False}

    @app.put('/api/cameras/{camera_id}/zones')
    def update_zones(camera_id: str, body: ZoneUpdate, user=Depends(authenticated)):
        writable()
        names = [z.name for z in body.zones]
        if len(names) != len(set(names)) or camera_id in names:
            raise HTTPException(422, 'Имена зон должны быть уникальны и отличаться от камеры')
        check_camera_names({'id': camera_id, 'zones': [zone.model_dump() for zone in body.zones]})
        if not store.execute('UPDATE cameras SET zones=? WHERE id=?', (json.dumps([z.model_dump() for z in body.zones]), camera_id)):
            raise HTTPException(404, 'Камера не найдена')
        store.audit(user['username'], 'camera.zones', camera_id)
        return {'apply_required': True}

    @app.delete('/api/cameras/{camera_id}')
    def delete_camera(camera_id: str, user=Depends(authenticated)):
        writable()
        if engine.restaurant.camera_in_use(camera_id):
            raise HTTPException(409, 'Сначала удалите привязанные к камере ресторанные столы')
        if not store.execute('DELETE FROM cameras WHERE id=?', (camera_id,)):
            raise HTTPException(404, 'Камера не найдена')
        store.execute('UPDATE events SET ended=? WHERE camera=? AND ended IS NULL', (time.time(), camera_id))
        store.execute('DELETE FROM admission_entrances WHERE camera=?', (camera_id,))
        store.audit(user['username'], 'camera.delete', camera_id)
        return {'apply_required': True}

    @app.post('/api/config/apply')
    async def apply_config(user=Depends(authenticated)):
        writable()
        tables = engine.restaurant.configuration_tables()
        if tables and not settings.mqtt_host:
            raise HTTPException(422, 'Для ресторанных столов настройте GLAZZA_MQTT_HOST и перезапустите Glazza')
        mqtt_config = {'enabled': True, 'host': settings.mqtt_host, 'port': settings.mqtt_port,
                       'topic_prefix': settings.mqtt_prefix, 'client_id': 'glazza-frigate'} if tables else None
        try:
            atomic_config(settings.frigate_config, store.cameras(private=True), restaurant_tables=tables, mqtt_config=mqtt_config)
        except ValueError as error:
            raise HTTPException(422, str(error))
        engine.restaurant_feed.invalidate()
        store.audit(user['username'], 'config.apply', 'frigate')
        try:
            response = await engine.client.post(settings.frigate_url + '/api/restart')
            response.raise_for_status()
        except httpx.HTTPError:
            return JSONResponse({'saved': True, 'restarted': False, 'detail': 'Конфигурация сохранена. Запустите или перезапустите контейнер Frigate.'}, status_code=202)
        return {'saved': True, 'restarted': True}

    @app.post('/api/watcher/events', status_code=201)
    def watcher_event(body: WatcherEvent, request: Request):
        """Приём сигналов внешнего детектора поведения (отдельный процесс, ключ GLAZZA_WORKER_KEY)."""
        writable()
        key = request.headers.get('X-Worker-Key', '').encode('utf-8', 'ignore')
        if not secrets.compare_digest(key, settings.worker_key.encode()):
            raise HTTPException(403, 'Неверный ключ')
        camera = next((c for c in store.cameras() if c['id'] == body.camera), None)
        if not camera:
            raise HTTPException(404, 'Камера не найдена')
        try:
            image = base64.b64decode(body.snapshot, validate=True)
        except ValueError:
            raise HTTPException(422, 'Снимок повреждён')
        if not image.startswith(b'\xff\xd8\xff') or len(image) > 1_500_000:
            raise HTTPException(422, 'Нужен снимок JPEG до 1,5 МБ')
        event_id = store.event(source='watcher', source_id=body.source_id, camera=camera['id'], kind=body.kind,
                               score=None, started=body.started, site_id=camera['site_id'],
                               details={'persons': body.persons, 'detail': body.detail, 'has_snapshot': True})
        folder = settings.data / 'watcher'
        folder.mkdir(exist_ok=True)
        (folder / f'{event_id}.jpg').write_bytes(image)
        store.audit('watcher', 'watcher.event', event_id)
        return {'id': event_id}

    @app.post('/api/watcher/clips', status_code=202)
    async def watcher_clip(request: Request, camera: str, start: float, duration: float):
        """Клип с NVR от службы онлайн-нарезки: ставится в очередь проверки возможной кражи (ключ GLAZZA_WORKER_KEY)."""
        writable()
        key = request.headers.get('X-Worker-Key', '').encode('utf-8', 'ignore')
        if not secrets.compare_digest(key, settings.worker_key.encode()):
            raise HTTPException(403, 'Неверный ключ')
        if not (math.isfinite(start) and math.isfinite(duration) and start > 0 and 1 <= duration <= 300):
            raise HTTPException(422, 'Некорректное время или длительность клипа')
        cam = next((c for c in store.cameras() if c['id'] == camera), None)
        if not cam:
            raise HTTPException(404, 'Камера не найдена')
        if 'theft' not in modules_for(store, cam['site_id']):
            raise HTTPException(422, 'На объекте не включён модуль возможной кражи')
        # Мягкое ограничение очереди: служба нарезки повторит позже, анализатор обрабатывает по одному клипу.
        if store.rows("SELECT count(*) AS n FROM jobs WHERE state IN ('queued','running')")[0]['n'] >= 8:
            raise HTTPException(429, 'Очередь анализа занята')
        job_id = str(uuid.uuid4())
        folder = settings.data / 'jobs'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (job_id + '.part')
        size = 0
        try:
            with path.open('wb') as handle:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_upload:
                        raise HTTPException(413, 'Клип превышает лимит размера')
                    handle.write(chunk)
            if size < 16:
                raise HTTPException(422, 'Клип пустой или повреждён')
            with path.open('rb') as handle:
                header = handle.read(4096)
            try:
                suffix = video_suffix(header)
            except ValueError as error:
                raise HTTPException(415, str(error))
            destination = path.with_suffix(suffix)
            path.rename(destination)
            path = destination
            if not store.enqueue(id=job_id, camera=camera, site_id=cam['site_id'], file=path.name,
                                 clip_start=start, clip_end=start + duration, rolling_module='theft'):
                raise HTTPException(429, 'Очередь анализа заполнена')
            store.audit('watcher', 'watcher.clip', job_id)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {'id': job_id, 'state': 'queued'}

    @app.get('/api/watcher/alerts')
    def watcher_alerts(request: Request, hours: float = 24):
        """Новые находки «возможная кража» для службы уведомлений (ключ GLAZZA_WORKER_KEY)."""
        key = request.headers.get('X-Worker-Key', '').encode('utf-8', 'ignore')
        if not secrets.compare_digest(key, settings.worker_key.encode()):
            raise HTTPException(403, 'Неверный ключ')
        since = time.time() - min(max(hours, 0.1), 72) * 3600
        rows = store.rows("""SELECT e.id, e.camera, e.started, e.ended, e.score, e.status, c.name AS camera_name, j.file
            FROM events e LEFT JOIN cameras c ON c.id=e.camera
            LEFT JOIN jobs j ON j.id=json_extract(e.details,'$.job_id')
            WHERE e.kind='theft' AND e.source='analysis' AND e.started>? ORDER BY e.started""", (since,))
        return rows

    @app.get('/api/events')
    def events(status: str | None = None, kind: str | None = None, camera: str | None = None, limit: int = 100,
               site_id: str | None = None, source: str | None = None, user=Depends(authenticated)):
        check_site(store, site_id)
        return store.events(status, kind, camera, max(1, min(limit, 500)), site_id=site_id, source=source)

    @app.patch('/api/events/{event_id}')
    def review(event_id: str, body: Review, user=Depends(authenticated)):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute("""SELECT kind,status,note,
                json_extract(details,'$.association_state') AS association_state FROM events WHERE id=?""", (event_id,)).fetchone()
            if not current:
                raise HTTPException(404, 'Событие не найдено')
            if current['kind'] == 'retail_journey':
                raise HTTPException(409, 'Этот маршрут сохранён в журнале наблюдений и не требует решения.')
            if current['association_state'] == 'withdrawn':
                raise HTTPException(409, 'Связь между камерами отозвана. Обновите карточку события.')
            if (body.status, body.note) == (current['status'], current['note']):
                return {'ok': True}
            if ((body.expected_status is not None and current['status'] != body.expected_status)
                    or (body.expected_note is not None and current['note'] != body.expected_note)):
                raise HTTPException(409, 'Другой оператор изменил карточку. Откройте её снова, чтобы увидеть решение.')
            db.execute('UPDATE events SET status=?,note=? WHERE id=?', (body.status, body.note, event_id))
            db.execute('INSERT INTO audit(at,actor,action,subject,detail) VALUES(?,?,?,?,?)',
                       (time.time(), user['username'], 'event.review', event_id,
                        json.dumps({'status': body.status, 'note': body.note}, ensure_ascii=False)))
        return {'ok': True}

    @app.get('/api/events/{event_id}')
    def get_event(event_id: str, user=Depends(authenticated)):
        rows = store.rows('SELECT * FROM events WHERE id=?', (event_id,))
        if not rows:
            raise HTTPException(404, 'Событие не найдено')
        event = rows[0]
        event['details'] = json.loads(event['details'])
        return event

    @app.get('/api/audit')
    def audit(user=Depends(authenticated)):
        return store.rows('SELECT * FROM audit ORDER BY id DESC LIMIT 200')

    @app.get('/api/jobs')
    def jobs(site_id: str | None = None, user=Depends(authenticated)):
        check_site(store, site_id)
        items = store.rows('SELECT id,camera,state,created,updated,error,result,file,clip_start,clip_end,site_id FROM jobs' + (' WHERE site_id=?' if site_id else '') + ' ORDER BY created DESC LIMIT 100', (site_id,) if site_id else ())
        for item in items:
            item['result'] = json.loads(item['result']) if item['result'] else None
            item['has_file'] = bool(item.pop('file'))
        return items

    @app.post('/api/jobs/upload', status_code=202)
    async def upload(request: Request, source: Literal['upload', 'webcam'] = 'upload', site_id: str = 'default', user=Depends(authenticated)):
        writable()
        if store.rows("SELECT count(*) AS n FROM jobs WHERE state IN ('queued','running')")[0]['n'] >= 100:
            raise HTTPException(429, 'Очередь заполнена')
        check_site(store, site_id)
        if not modules_for(store,site_id) & {'fight','theft','face'}:
            raise HTTPException(422,'На объекте не включены модули анализа видео')
        # Raw request streaming avoids buffering multipart uploads before enforcing the limit.
        if request.headers.get('content-type', '').split(';')[0] not in (*MIME_TYPES.values(), 'video/quicktime', 'video/avi', 'application/octet-stream'):
            raise HTTPException(415, 'Загрузите MP4, MOV, WebM, MKV или AVI')
        job_id = str(uuid.uuid4())
        path = settings.data / 'jobs' / (job_id + '.part')
        size = 0
        try:
            with path.open('wb') as handle:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_upload:
                        raise HTTPException(413, 'Максимальный размер — 200 МБ')
                    handle.write(chunk)
            if size < 16:
                raise HTTPException(422, 'Видео пустое или повреждено')
            with path.open('rb') as handle:
                header = handle.read(4096)
            try:
                suffix = video_suffix(header)
            except ValueError as error:
                raise HTTPException(415, str(error))
            destination = path.with_suffix(suffix)
            path.rename(destination)
            path = destination
            if not store.enqueue(id=job_id,camera=source,site_id=site_id,file=path.name):
                raise HTTPException(429, 'Очередь заполнена')
            store.audit(user['username'], 'video.upload', job_id)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {'id': job_id, 'state': 'queued'}

    @app.post('/api/jobs/{job_id}/retry')
    def retry(job_id: str, user=Depends(authenticated)):
        writable()
        result = store.retry_job(job_id)
        if result == 'full':
            raise HTTPException(429, 'Очередь заполнена')
        if result != 'queued':
            raise HTTPException(409, 'Повтор доступен для неудачного задания с сохранённым видео')
        store.audit(user['username'], 'analysis.retry', job_id)
        return {'ok': True}

    @app.get('/api/jobs/{job_id}/video')
    def job_video(job_id: str, user=Depends(authenticated)):
        rows = store.rows('SELECT file FROM jobs WHERE id=?', (job_id,))
        if not rows or not rows[0]['file']:
            raise HTTPException(404, 'Видео удалено по сроку хранения')
        path = settings.data / 'jobs' / rows[0]['file']
        if not path.is_file():
            raise HTTPException(404, 'Видео недоступно')
        return FileResponse(path, media_type=MIME_TYPES.get(path.suffix, 'video/mp4'))

    @app.get('/api/cameras/{camera_id}/snapshot')
    async def snapshot(camera_id: str, user=Depends(authenticated)):
        if settings.demo:
            raise HTTPException(404, 'В демонстрации нет живых камер')
        if not store.rows('SELECT id FROM cameras WHERE id=?', (camera_id,)):
            raise HTTPException(404, 'Камера не найдена')
        try:
            response = await engine.client.get(settings.frigate_url + f'/api/{camera_id}/latest.jpg', params={'h': 640})
            response.raise_for_status()
            return Response(response.content, media_type='image/jpeg')
        except httpx.HTTPError:
            raise HTTPException(503, 'Камера недоступна')

    @app.get('/api/events/{event_id}/media/{kind}')
    async def event_media(event_id: str, kind: str, request: Request, user=Depends(authenticated)):
        if kind not in ('snapshot', 'clip'):
            raise HTTPException(404)
        rows = store.rows('SELECT * FROM events WHERE id=?', (event_id,))
        if not rows:
            raise HTTPException(404)
        event = rows[0]
        if event['source'] == 'watcher':
            path = settings.data / 'watcher' / f"{event['id']}.jpg"
            if kind != 'snapshot' or not path.is_file():
                raise HTTPException(404, 'Снимок недоступен')
            return FileResponse(path, media_type='image/jpeg')
        archive_path = None
        if event['source'] in ('analysis', 'retail_route', 'retail_multicam'):
            details = json.loads(event['details'])
            if event['source'] == 'analysis' and kind == 'clip':
                try:
                    return job_video(details['job_id'], user)
                except HTTPException as error:
                    if error.status_code != 404:
                        raise
                windows = store.rows('''SELECT clip_start,clip_end FROM jobs
                    WHERE id=? AND camera=? AND site_id=? AND clip_start IS NOT NULL AND clip_end > clip_start''',
                    (details['job_id'], event['camera'], event['site_id']))
                if windows:
                    window = windows[0]
                    archive_path = f"/api/{event['camera']}/start/{window['clip_start']}/end/{window['clip_end']}/clip.mp4"
            if archive_path is None:
                origin = store.rows("SELECT * FROM events WHERE id=? AND source='frigate' AND camera=? AND site_id=?",
                                    (details.get('origin_event'), event['camera'], event['site_id']))
                if not origin:
                    raise HTTPException(404, 'Запись события недоступна')
                event = origin[0]
        if archive_path is None:
            if event['source'] != 'frigate':
                raise HTTPException(404, 'В демонстрации запись не создаётся')
            suffix = 'snapshot.jpg' if kind == 'snapshot' else 'clip.mp4'
            archive_path = f"/api/events/{event['source_id']}/{suffix}"
        headers = {}
        if request.headers.get('range'):
            headers['Range'] = request.headers['range']
        upstream_request = engine.client.build_request('GET', settings.frigate_url + archive_path, headers=headers, timeout=60)
        try:
            upstream = await engine.client.send(upstream_request, stream=True)
        except httpx.HTTPError:
            raise HTTPException(503, 'Архив недоступен')
        if upstream.status_code not in (200, 206):
            await upstream.aclose()
            if upstream.status_code >= 500:
                raise HTTPException(503, 'Архив временно недоступен')
            raise HTTPException(404, 'Запись ещё не готова или срок хранения истёк')
        async def chunks():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()
        headers = {h: upstream.headers[h] for h in ('content-range', 'accept-ranges', 'content-length') if h in upstream.headers}
        return StreamingResponse(chunks(), status_code=upstream.status_code, headers=headers, media_type='image/jpeg' if kind == 'snapshot' else 'video/mp4')

    app.mount('/static', StaticFiles(directory=STATIC), name='static')

    @app.get('/staff')
    def restaurant_portal():
        return FileResponse(STATIC / 'staff.html', headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})

    @app.get('/')
    def index():
        return FileResponse(STATIC / 'index.html')

    return app

import base64
import time

import pytest

KEY = 'test-worker-key-' * 3
JPEG = base64.b64encode(b'\xff\xd8\xff\xe0' + b'0' * 64).decode()


def payload(**changes):
    body = {'camera': 'front', 'kind': 'loiter', 'source_id': 'front_1_loiter', 'started': time.time(),
            'persons': 2, 'detail': 'стоит на месте 130 с', 'snapshot': JPEG}
    return {**body, **changes}


def post(client, new_camera, key=KEY, **changes):
    if new_camera:
        client.post('/api/cameras', json=new_camera)
    return client.post('/api/watcher/events', json=payload(**changes), headers={'X-Worker-Key': key})


def test_requires_worker_key(logged, camera):
    camera['id'] = 'front'
    assert post(logged, camera, key='wrong').status_code == 403
    assert post(logged, None, key='').status_code == 403


def test_event_is_listed_and_snapshot_served(logged, camera):
    camera['id'] = 'front'
    response = post(logged, camera)
    assert response.status_code == 201
    events = logged.get('/api/events', params={'source': 'watcher'}).json()
    assert [(e['kind'], e['camera']) for e in events] == [('loiter', 'front')]
    assert events[0]['details']['persons'] == 2
    media = logged.get(f"/api/events/{events[0]['id']}/media/snapshot")
    assert media.status_code == 200 and media.headers['content-type'] == 'image/jpeg'
    assert logged.get(f"/api/events/{events[0]['id']}/media/clip").status_code == 404


def test_same_source_id_updates_instead_of_duplicating(logged, camera):
    camera['id'] = 'front'
    post(logged, camera)
    post(logged, None, persons=5)
    events = logged.get('/api/events', params={'source': 'watcher'}).json()
    assert len(events) == 1 and events[0]['details']['persons'] == 5


MP4 = b'\x00\x00\x00\x18ftypmp42' + b'0' * 64


def clip(client, camera='front', key=KEY, body=MP4, start=None, duration=40):
    return client.post('/api/watcher/clips', params={'camera': camera, 'start': start or time.time(), 'duration': duration},
                       content=body, headers={'X-Worker-Key': key})


def test_clip_requires_key_and_known_camera(logged, camera):
    camera['id'] = 'front'
    logged.post('/api/cameras', json=camera)
    assert clip(logged, key='wrong').status_code == 403
    assert clip(logged, camera='missing').status_code == 404


def test_clip_is_queued_for_theft_analysis(logged, camera, app, settings):
    camera['id'] = 'front'
    logged.post('/api/cameras', json=camera)
    start = time.time()
    response = clip(logged, start=start)
    assert response.status_code == 202, response.text
    job = app.state.store.rows('SELECT * FROM jobs WHERE id=?', (response.json()['id'],))[0]
    assert (job['camera'], job['state'], job['rolling_module']) == ('front', 'queued', 'theft')
    assert abs(job['clip_end'] - job['clip_start'] - 40) < 0.001
    assert (settings.data / 'jobs' / job['file']).is_file()


@pytest.mark.parametrize('kwargs,status', [({'body': b'not a video at all......'}, 415), ({'body': b''}, 422),
                                           ({'duration': 0}, 422), ({'duration': 1000}, 422), ({'start': -5}, 422)])
def test_invalid_clips_are_rejected_without_leftovers(logged, camera, settings, kwargs, status):
    camera['id'] = 'front'
    logged.post('/api/cameras', json=camera)
    assert clip(logged, **kwargs).status_code == status
    assert not list((settings.data / 'jobs').glob('*'))


def test_clip_queue_is_bounded(logged, camera):
    camera['id'] = 'front'
    logged.post('/api/cameras', json=camera)
    codes = [clip(logged).status_code for _ in range(10)]
    assert codes[:8] == [202] * 8 and set(codes[8:]) == {429}


def test_alerts_require_key_and_list_theft_findings(logged, camera, app):
    camera['id'] = 'front'
    logged.post('/api/cameras', json=camera)
    assert logged.get('/api/watcher/alerts', headers={'X-Worker-Key': 'wrong'}).status_code == 403
    store = app.state.store
    now = time.time()
    store.event(source='analysis', source_id='job1:theft', camera='front', kind='theft', score=0.9, started=now, ended=now + 5,
                details={'job_id': 'job1'})
    store.event(source='analysis', source_id='job2:fight', camera='front', kind='fight', score=0.9, started=now, ended=now + 5)
    alerts = logged.get('/api/watcher/alerts', headers={'X-Worker-Key': KEY}).json()
    assert [(a['camera'], a['camera_name'], a['score']) for a in alerts] == [('front', camera['name'], 0.9)]


@pytest.mark.parametrize('changes', [
    {'camera': 'missing'}, {'kind': 'theft'}, {'snapshot': base64.b64encode(b'not a jpeg at all....').decode()},
    {'snapshot': '!!!not-base64!!!!!!'}, {'source_id': '../x'}, {'persons': -1}])
def test_invalid_events_are_rejected(logged, camera, changes):
    camera['id'] = 'front'
    assert post(logged, camera, **changes).status_code in (404, 422)
    assert logged.get('/api/events', params={'source': 'watcher'}).json() == []

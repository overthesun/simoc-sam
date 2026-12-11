import csv
import json
from types import SimpleNamespace

from unittest.mock import patch
from datetime import datetime, timezone, timedelta

import pytest

from simoc_sam.api import create_app, parse_timestamp, to_unix_ms


@pytest.fixture(autouse=True)
def patch_admin_session_secret(monkeypatch):
    monkeypatch.setattr(
        'simoc_sam.api.config.get_admin_session_secret',
        lambda: b'test-secret',
    )


def test_session_cookie_secure_follows_use_https(tmp_path):
    # a Secure cookie is dropped by browsers over plain HTTP -- the admin
    # session/CSRF token must still work when use_https is off (the default)
    with patch('simoc_sam.api.config.use_https', False):
        app = create_app(db_path=tmp_path / 'test.db')
    assert app.config['SESSION_COOKIE_SECURE'] is False
    with patch('simoc_sam.api.config.use_https', True):
        app = create_app(db_path=tmp_path / 'test2.db')
    assert app.config['SESSION_COOKIE_SECURE'] is True


def test_admin_uses_dedicated_session_cookie_name(tmp_path):
    current_config = SimpleNamespace(
        use_https=False,
        admin_enabled=True,
        admin_secure=False,
        admin_visible=True,
        admin_allow_commands=True,
        admin_allow_power=True,
    )
    with patch('simoc_sam.api.config.use_https', False), \
         patch('simoc_sam.api.config.get_config', return_value=current_config), \
         patch('simoc_sam.api.config.db_path', tmp_path / 'test.db'):
        app = create_app()
        client = app.test_client()
        client.set_cookie('session', 'stale-secure-session', secure=True)

        visibility = client.get('/api/admin/visibility')

        assert visibility.status_code == 200
        assert 'simoc_sam_session=' in visibility.headers['Set-Cookie']
        assert 'Secure' not in visibility.headers['Set-Cookie']

        response = client.post(
            '/api/admin/logout',
            headers={'X-CSRF-Token': visibility.get_json()['csrf_token']},
        )

    assert response.status_code == 200


def make_timestamp(offset_seconds=0):
    """Return a UTC ISO timestamp offset from now by the given seconds."""
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.isoformat(timespec='seconds')


def insert_row(conn, sensor, *, location='lab', host='rpi1', n=0,
               timestamp='2026-01-15T12:00:00+00:00', **kwargs):
    sensor_id = f'{location}.{host}.{sensor}'
    row = {'sensor_id': sensor_id, 'location': location, 'host': host,
           'n': n, 'timestamp': timestamp, **kwargs}
    cols = ', '.join(row.keys())
    placeholders = ', '.join('?' * len(row))
    conn.execute(
        f'INSERT INTO {sensor} ({cols}) VALUES ({placeholders})',
        list(row.values()),
    )
    conn.commit()


@pytest.fixture
def client(tmp_path, db_conn):
    """Create a test client backed by an initialized temporary DB."""
    app = create_app(db_path=tmp_path / 'test.db')
    app.config['TESTING'] = True
    with app.test_client() as client:
        yield client


# --- helpers ---

def test_parse_timestamp_aware():
    dt = parse_timestamp('2026-01-15T12:00:00+00:00')
    assert dt.tzinfo is not None
    assert dt.hour == 12

def test_parse_timestamp_naive_assumed_utc():
    dt = parse_timestamp('2026-01-15T12:00:00')
    assert dt.tzinfo == timezone.utc

def test_to_unix_ms_preserves_milliseconds():
    second = to_unix_ms('2026-01-15T12:00:00+00:00')
    for milliseconds in (1, 123, 999):
        timestamp = f'2026-01-15T12:00:00.{milliseconds:03}+00:00'
        assert to_unix_ms(timestamp) == second + milliseconds

def test_to_unix_ms():
    assert to_unix_ms('1970-01-01T00:00:01+00:00') == 1000


# --- /api/config ---

def test_config_returns_live_refresh(client):
    with patch('simoc_sam.api.config.get_config') as get_config:
        get_config.return_value.live_refresh = 2.5
        data = client.get('/api/config').get_json()

    assert data == {'live_refresh': 2.5}


# --- /api/sensors ---

def test_sensors_lists_all_configured(client):
    data = client.get('/api/sensors').get_json()
    assert 'scd30' in data['sensors']
    assert 'bme688' in data['sensors']

def test_sensors_metric_metadata(client):
    data = client.get('/api/sensors').get_json()
    co2 = data['sensors']['scd30']['metrics']['co2']
    assert co2['label'] == 'CO2'
    assert co2['unit'] == 'ppm'
    assert co2['description'] == 'CO2 Concentration'

def test_sensors_inactive_when_empty(client):
    data = client.get('/api/sensors').get_json()
    # static endpoint — no active/has_data fields
    assert all('active' not in s for s in data['sensors'].values())
    assert all('has_data' not in s for s in data['sensors'].values())


def test_sensors_tolerates_missing_table(tmp_path):
    """Sensors added to sensors.toml before sqlwriter runs have no table yet."""
    app = create_app(db_path=tmp_path / 'empty.db')
    app.config['TESTING'] = True
    with app.test_client() as c:
        response = c.get('/api/sensors')
        assert response.status_code == 200
        data = response.get_json()
        # static endpoint always lists all configured sensors
        assert 'scd30' in data['sensors']


# --- /api/latest ---

def test_latest_empty_db(client):
    data = client.get('/api/latest').get_json()
    assert data == {'sensors': {}}


def test_latest_tolerates_missing_table(tmp_path):
    """api/latest returns empty sensors dict when no tables exist."""
    app = create_app(db_path=tmp_path / 'empty.db')
    app.config['TESTING'] = True
    with app.test_client() as c:
        response = c.get('/api/latest')
        assert response.status_code == 200
        assert response.get_json() == {'sensors': {}}


def test_latest_has_data_appears_in_response(client, db_conn):
    insert_row(db_conn, 'scd30', co2=700)
    data = client.get('/api/latest').get_json()
    assert 'scd30' in data['sensors']
    assert 'bme688' not in data['sensors']  # no rows inserted


def test_latest_active_with_recent_data(client, db_conn):
    insert_row(db_conn, 'scd30', timestamp=make_timestamp(), co2=700)
    data = client.get('/api/latest').get_json()
    assert data['sensors']['scd30']['active'] is True


def test_latest_inactive_with_old_data(client, db_conn):
    insert_row(db_conn, 'scd30', timestamp=make_timestamp(-3600), co2=700)
    data = client.get('/api/latest').get_json()
    assert data['sensors']['scd30']['active'] is False


def test_latest_sensor_filter(client, db_conn):
    insert_row(db_conn, 'scd30', co2=700)
    insert_row(db_conn, 'bme688', temperature=21.0)
    data = client.get('/api/latest?sensors=scd30').get_json()
    assert 'scd30' in data['sensors']
    assert 'bme688' not in data['sensors']


def test_latest_returns_most_recent(client, db_conn):
    insert_row(db_conn, 'scd30', n=0,
               timestamp='2026-01-15T12:00:00+00:00', co2=700)
    insert_row(db_conn, 'scd30', n=1,
               timestamp='2026-01-15T12:00:10+00:00', co2=710)
    data = client.get('/api/latest').get_json()
    reading = data['sensors']['scd30']
    assert reading['co2'] == 710
    assert reading['timestamp'] == '2026-01-15T12:00:10+00:00'
    assert reading['sensor_id'] == 'lab.rpi1.scd30'

def test_latest_skips_empty_sensors(client, db_conn):
    insert_row(db_conn, 'scd30', co2=700)
    data = client.get('/api/latest').get_json()
    assert 'scd30' in data['sensors']
    assert 'bme688' not in data['sensors']


# --- /api/query ---

def query(client, **kwargs):
    return client.post('/api/query', json=kwargs)

def test_query_missing_body(client):
    response = client.post('/api/query',
                           data='', content_type='application/json')
    assert response.status_code == 400

def test_query_missing_selection(client):
    assert query(client).status_code == 400

def test_query_unknown_sensor(client):
    response = query(client, selection={'nonexistent': ['co2']})
    assert response.status_code == 400
    assert 'nonexistent' in response.get_json()['error']

def test_query_unknown_metric(client):
    response = query(client, selection={'scd30': ['nonexistent']})
    assert response.status_code == 400

def test_query_invalid_limit(client):
    response = query(client, selection={'scd30': ['co2']}, limit=-5)
    assert response.status_code == 400

def test_query_empty_result(client):
    data = query(client, selection={'scd30': ['co2']}).get_json()
    assert data['count'] == 0
    assert data['scd30'] == {'timestamps': [], 'co2': []}

def test_query_returns_data(client, db_conn):
    insert_row(db_conn, 'scd30', n=0,
               timestamp='2026-01-15T12:00:00+00:00', co2=700, temperature=21.5)
    insert_row(db_conn, 'scd30', n=1,
               timestamp='2026-01-15T12:00:10+00:00', co2=710, temperature=21.6)
    data = query(client, selection={'scd30': ['co2']}).get_json()
    assert data['count'] == 2
    assert data['scd30']['co2'] == [700, 710]
    # timestamps are unix ms
    assert data['scd30']['timestamps'] == [
        to_unix_ms('2026-01-15T12:00:00+00:00'),
        to_unix_ms('2026-01-15T12:00:10+00:00'),
    ]
    # non-selected metrics are not included
    assert 'temperature' not in data['scd30']


def test_query_all_sensor_metrics_returns_full_unbounded_data(client, db_conn):
    from simoc_sam.sensors.utils import SENSOR_DATA

    insert_row(db_conn, 'scd30', n=0,
               timestamp='2026-01-15T12:00:00+00:00', co2=700, temperature=21.5)
    insert_row(db_conn, 'scd30', n=1,
               timestamp='2026-01-15T12:00:10+00:00', co2=710, temperature=21.6)
    metrics = list(SENSOR_DATA['scd30'].data)

    response = query(client, selection={'scd30': metrics})

    assert response.status_code == 200
    data = response.get_json()['scd30']
    assert set(data) == {'timestamps', *metrics}
    assert len(data['timestamps']) == 2
    assert data['co2'] == [700, 710]
    assert data['temperature'] == [21.5, 21.6]

def test_query_multiple_sensors(client, db_conn):
    insert_row(db_conn, 'scd30', co2=700)
    insert_row(db_conn, 'bme688', pressure=1013.2)
    data = query(client, selection={'scd30': ['co2'],
                                    'bme688': ['pressure']}).get_json()
    assert data['count'] == 2
    assert data['scd30']['co2'] == [700]
    assert data['bme688']['pressure'] == [1013.2]

def test_query_time_range(client, db_conn):
    for i in range(5):
        insert_row(db_conn, 'scd30', n=i,
                   timestamp=f'2026-01-15T12:00:0{i}+00:00', co2=700+i)
    data = query(client, selection={'scd30': ['co2']},
                 start='2026-01-15T12:00:01+00:00',
                 end='2026-01-15T12:00:04+00:00').get_json()
    # start inclusive, end exclusive
    assert data['scd30']['co2'] == [701, 702, 703]

def test_query_limit_decimates(client, db_conn):
    for i in range(10):
        insert_row(db_conn, 'scd30', n=i,
                   timestamp=f'2026-01-15T12:00:{i:02}+00:00', co2=700+i)
    data = query(client, selection={'scd30': ['co2']}, limit=5).get_json()
    assert len(data['scd30']['co2']) == 5


# --- /api/chunks ---

def test_chunks_returns_exact_timestamp_boundaries_only(client, db_conn):
    timestamps = [
        '2026-01-15T12:00:00+00:00',
        '2026-01-15T12:00:10+00:00',
        '2026-01-15T12:00:20+00:00',
        '2026-01-15T12:03:20+00:00',
        '2026-01-15T12:03:30+00:00',
    ]
    for index, timestamp in enumerate(timestamps):
        insert_row(db_conn, 'scd30', n=index, timestamp=timestamp, co2=700+index)

    response = client.post('/api/chunks', json={'sensors': ['scd30']})

    assert response.status_code == 200
    chunks = response.get_json()['chunks']['scd30']
    assert [(chunk['start'], chunk['end']) for chunk in chunks] == [
        (timestamps[0], timestamps[2]),
        (timestamps[3], timestamps[4]),
    ]
    assert [chunk['end_exclusive'] for chunk in chunks] == [
        timestamps[3], '2026-01-15T12:03:30.000001+00:00',
    ]
    assert chunks[0]['start_ms'] == to_unix_ms(timestamps[0])
    assert chunks[0]['end_ms'] == to_unix_ms(timestamps[2])
    assert set(chunks[0]) == {'start', 'end', 'end_exclusive', 'start_ms', 'end_ms'}


def test_chunks_validates_sensors_and_handles_empty_tables(client):
    empty = client.post('/api/chunks', json={'sensors': ['scd30']})
    invalid = client.post('/api/chunks', json={'sensors': ['missing']})

    assert empty.status_code == 200
    assert empty.get_json() == {'chunks': {'scd30': []}}
    assert invalid.status_code == 400


def test_chunks_two_rows_uses_their_interval_as_median(client, db_conn):
    insert_row(db_conn, 'scd30', n=0,
               timestamp='2026-01-15T12:00:00+00:00', co2=700)
    insert_row(db_conn, 'scd30', n=1,
               timestamp='2026-01-15T12:00:10+00:00', co2=710)

    response = client.post('/api/chunks', json={'sensors': ['scd30']})

    assert response.status_code == 200
    chunks = response.get_json()['chunks']['scd30']
    assert len(chunks) == 1
    assert chunks[0]['start'] == '2026-01-15T12:00:00+00:00'
    assert chunks[0]['end'] == '2026-01-15T12:00:10+00:00'


def test_chunks_refines_sampled_gap_to_exact_neighboring_rows(client, db_conn):
    start = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    rows = []
    for index in range(1200):
        offset = index + (3600 if index >= 600 else 0)
        timestamp = (start + timedelta(seconds=offset)).isoformat(timespec='seconds')
        rows.append((
            'lab.rpi1.scd30', 'lab', 'rpi1', index, timestamp,
            700.0 + index, 21.0, 45.0,
        ))
    db_conn.executemany(
        'INSERT INTO scd30 '
        '(sensor_id, location, host, n, timestamp, co2, temperature, humidity) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        rows,
    )
    db_conn.commit()

    response = client.post('/api/chunks', json={'sensors': ['scd30']})

    assert response.status_code == 200
    chunks = response.get_json()['chunks']['scd30']
    assert len(chunks) == 2
    assert chunks[0]['end'] == rows[599][4]
    assert chunks[0]['end_exclusive'] == rows[600][4]
    assert chunks[1]['start'] == rows[600][4]
    assert chunks[1]['end'] == rows[-1][4]


# --- /api/export ---

def export(client, **kwargs):
    return client.post('/api/export', json=kwargs)

def test_export_invalid_format(client):
    response = export(client, selection={'scd30': ['co2']}, format='xml')
    assert response.status_code == 400

def test_export_json(client, db_conn):
    insert_row(db_conn, 'scd30', co2=700)
    response = export(client, selection={'scd30': ['co2']}, format='json')
    assert response.status_code == 200
    assert response.mimetype == 'application/json'
    assert 'attachment' in response.headers['Content-Disposition']
    data = json.loads(response.data)
    assert data['scd30']['co2'] == [700]

def test_export_csv(client, db_conn):
    insert_row(db_conn, 'scd30',
               timestamp='2026-01-15T12:00:00+00:00', co2=700)
    insert_row(db_conn, 'bme688',
               timestamp='2026-01-15T12:00:00+00:00', pressure=1013.2)
    response = export(client, selection={'scd30': ['co2'],
                                         'bme688': ['pressure']}, format='csv')
    assert response.status_code == 200
    assert response.mimetype == 'text/csv'
    rows = list(csv.reader(response.data.decode().splitlines()))
    assert rows == [
        ['sensor', 'timestamp_utc', 'co2', 'pressure'],
        ['bme688', '2026-01-15 12:00:00', '', '1013.200000'],
        ['scd30', '2026-01-15 12:00:00', '700.000000', ''],
    ]

def test_export_csv_sorts_rows_rounds_decimals_and_drops_subseconds(client, db_conn):
    insert_row(db_conn, 'scd30',
               timestamp='2026-01-15T14:00:00+00:00', co2=700.123456789)
    insert_row(db_conn, 'bme688',
               timestamp='2026-01-15T12:00:00.125+00:00',
               pressure=1013.23456789)
    insert_row(db_conn, 'scd30',
               timestamp='2026-01-15T13:00:00+00:00', co2=701.987654321)

    response = export(client, selection={'scd30': ['co2'],
                                         'bme688': ['pressure']}, format='csv')

    rows = list(csv.reader(response.data.decode().splitlines()))
    assert [row[:2] for row in rows[1:]] == [
        ['bme688', '2026-01-15 12:00:00'],
        ['scd30', '2026-01-15 13:00:00'],
        ['scd30', '2026-01-15 14:00:00'],
    ]
    assert [row[2:] for row in rows[1:]] == [
        ['', '1013.234568'],
        ['701.987654', ''],
        ['700.123457', ''],
    ]

def test_export_defaults_to_csv(client, db_conn):
    insert_row(db_conn, 'scd30', co2=700)
    response = export(client, selection={'scd30': ['co2']})
    assert response.mimetype == 'text/csv'

def test_export_no_decimation(client, db_conn):
    for i in range(10):
        insert_row(db_conn, 'scd30', n=i,
                   timestamp=f'2026-01-15T12:00:{i:02}+00:00', co2=700+i)
    response = export(client, selection={'scd30': ['co2']},
                      format='json', limit=5)
    data = json.loads(response.data)
    # limit is ignored by export
    assert len(data['scd30']['co2']) == 10


# --- /api/admin/data/delete ---

@pytest.fixture
def delete_client(client, monkeypatch):
    from simoc_sam import admin
    monkeypatch.setattr(admin, '_admin_enabled', lambda: True)
    monkeypatch.setattr(admin, '_login_required', lambda: False)
    return client


def delete_data(client, *, sensors, start, end):
    with client.session_transaction() as session:
        session['csrf_token'] = 'test-csrf-token'
    return client.post('/api/admin/data/delete', json={
        'sensors': sensors,
        'start': start,
        'end': end,
    }, headers={'X-CSRF-Token': 'test-csrf-token'})


def test_delete_data_requires_csrf(delete_client):
    response = delete_client.post('/api/admin/data/delete', json={
        'sensors': ['scd30'],
        'start': '2026-01-15T12:00:00+00:00',
        'end': '2026-01-15T12:01:00+00:00',
    })
    assert response.status_code == 403


def test_delete_data_removes_only_selected_sensor_and_range(delete_client, db_conn):
    for i in range(3):
        insert_row(db_conn, 'scd30', n=i,
                   timestamp=f'2026-01-15T12:00:0{i}+00:00', co2=700+i)
        insert_row(db_conn, 'bme688', n=i,
                   timestamp=f'2026-01-15T12:00:0{i}+00:00', temperature=21+i)

    response = delete_data(
        delete_client,
        sensors=['scd30'],
        start='2026-01-15T12:00:01.000Z',
        end='2026-01-15T12:00:03.000Z',
    )

    assert response.status_code == 200
    assert response.get_json() == {'deleted': {'scd30': 2}, 'total': 2}
    assert db_conn.execute('SELECT co2 FROM scd30 ORDER BY timestamp').fetchall() == [(700.0,)]
    assert db_conn.execute('SELECT COUNT(*) FROM bme688').fetchone() == (3,)


def test_delete_data_rejects_invalid_sensor_or_range(delete_client):
    invalid_sensor = delete_data(
        delete_client, sensors=['missing'],
        start='2026-01-15T12:00:00+00:00',
        end='2026-01-15T12:01:00+00:00',
    )
    invalid_range = delete_data(
        delete_client, sensors=['scd30'],
        start='2026-01-15T12:01:00+00:00',
        end='2026-01-15T12:00:00+00:00',
    )
    assert invalid_sensor.status_code == 400
    assert invalid_range.status_code == 400

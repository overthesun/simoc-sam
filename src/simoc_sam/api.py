"""Read-only Flask API for the lightweight sensor frontend.

Serves data written to SQLite by the sqlwriter.  Uses its own dedicated
read connection (WAL mode allows safe concurrent reads with the writer).
"""

import io
import csv
import json
import time
import pathlib
import sqlite3
import logging

from datetime import datetime, timezone, timedelta

from flask import Flask, jsonify, request, g, Response
from werkzeug.exceptions import HTTPException

from simoc_sam import config, db
from simoc_sam.admin import admin_bp
from simoc_sam.sensors.utils import SENSOR_DATA


# in production nginx serves the frontend and proxies /api to Flask;
# serving it from Flask too allows running without nginx during development
FRONTEND_DIR = pathlib.Path(__file__).resolve().parents[2] / 'frontend'


def parse_timestamp(ts):
    """Parse an ISO timestamp string, assuming UTC if naive."""
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_unix_ms(ts):
    """Convert an ISO timestamp string to Unix milliseconds."""
    return int(parse_timestamp(ts).timestamp() * 1000)


CHUNK_SAMPLE_LIMIT = 500


def _sample_timestamps(conn, sensor, first_id, last_id, limit):
    """Fetch a bounded, evenly-spaced sample from an inclusive rowid range."""
    complete = last_id - first_id < limit
    if complete:
        rows = conn.execute(
            f'SELECT id, timestamp FROM {sensor} WHERE id BETWEEN ? AND ? '
            'ORDER BY timestamp', (first_id, last_id)
        ).fetchall()
    else:
        target_ids = [
            first_id + (last_id - first_id) * index // (limit - 1)
            for index in range(limit)
        ]
        placeholders = ','.join('?' * len(target_ids))
        rows = conn.execute(
            f'SELECT id, timestamp FROM {sensor} WHERE id IN ({placeholders}) '
            'ORDER BY timestamp', target_ids
        ).fetchall()
    return [
        {'id': row_id, 'timestamp': timestamp, 'timestamp_ms': to_unix_ms(timestamp)}
        for row_id, timestamp in rows
    ], complete


def _find_sample_gaps(samples, threshold):
    return [
        (previous, current)
        for previous, current in zip(samples, samples[1:])
        if current['timestamp_ms'] - previous['timestamp_ms'] > threshold
    ]


def _refine_data_gap(conn, sensor, left, right, threshold, limit):
    if right['id'] - left['id'] <= 1:
        return [(left, right)]
    samples, complete = _sample_timestamps(
        conn, sensor, left['id'], right['id'], limit
    )
    gaps = _find_sample_gaps(samples, threshold)
    if complete:
        return gaps
    refined = []
    for gap_left, gap_right in gaps:
        if gap_left['id'] == left['id'] and gap_right['id'] == right['id']:
            return [(left, right)]
        refined.extend(_refine_data_gap(
            conn, sensor, gap_left, gap_right, threshold, limit
        ))
    return refined


def get_data_chunks(conn, sensor, factor=5):
    """Find likely gaps from a bounded sample and refine only their boundaries."""
    first_id, last_id = conn.execute(
        f'SELECT MIN(id), MAX(id) FROM {sensor}'
    ).fetchone()
    if first_id is None:
        return []

    samples, complete = _sample_timestamps(
        conn, sensor, first_id, last_id, CHUNK_SAMPLE_LIMIT
    )
    if not samples:
        return []
    intervals = [
        current['timestamp_ms'] - previous['timestamp_ms']
        for previous, current in zip(samples, samples[1:])
    ]
    intervals.sort()
    median_interval = intervals[len(intervals) // 2] if intervals else 0
    threshold = median_interval * factor

    candidate_gaps = _find_sample_gaps(samples, threshold)
    if not complete:
        exact_gaps = []
        for left, right in candidate_gaps:
            exact_gaps.extend(_refine_data_gap(
                conn, sensor, left, right, threshold, CHUNK_SAMPLE_LIMIT
            ))
        candidate_gaps = exact_gaps

    first_timestamp = samples[0]['timestamp']
    last_timestamp = samples[-1]['timestamp']
    chunks = []
    chunk_start = first_timestamp
    for gap_left, gap_right in candidate_gaps:
        end = gap_left['timestamp']
        chunks.append({
            'start': chunk_start,
            'end': end,
            'end_exclusive': gap_right['timestamp'],
            'start_ms': to_unix_ms(chunk_start),
            'end_ms': gap_left['timestamp_ms'],
        })
        chunk_start = gap_right['timestamp']
    chunks.append({
        'start': chunk_start,
        'end': last_timestamp,
        'end_exclusive': (
            parse_timestamp(last_timestamp) + timedelta(microseconds=1)
        ).isoformat(),
        'start_ms': to_unix_ms(chunk_start),
        'end_ms': to_unix_ms(last_timestamp),
    })
    return chunks


def create_app(db_path=None):
    """Create and return the Flask app (db_path overrides config.db_path)."""
    app = Flask(__name__, static_folder=str(FRONTEND_DIR), static_url_path='')
    app.secret_key = config.get_admin_session_secret()
    app.config.update(
        SESSION_COOKIE_NAME='simoc_sam_session',
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Strict',
        # Secure cookies are dropped by browsers over plain HTTP -- without
        # this, the admin session/CSRF token never persists when use_https
        # is off (the default)
        SESSION_COOKIE_SECURE=config.use_https,
    )
    app.config['DB_PATH'] = db_path or config.db_path

    # When running under Gunicorn, inherit its log handlers and level so
    # app.logger messages appear in journalctl alongside Gunicorn's own logs.
    gunicorn_logger = logging.getLogger('gunicorn.error')
    if gunicorn_logger.handlers:
        app.logger.handlers = gunicorn_logger.handlers
        app.logger.setLevel(gunicorn_logger.level)

    @app.get('/')
    def index():
        return app.send_static_file('index.html')

    def get_db():
        """Return a per-request read connection to the SQLite DB."""
        if 'db_conn' not in g:
            g.db_conn = db.connect(app.config['DB_PATH'])
        return g.db_conn

    @app.teardown_appcontext
    def close_conn(exception):
        conn = g.pop('db_conn', None)
        if conn is not None:
            conn.close()

    app.register_blueprint(admin_bp, url_prefix='/api/admin')

    @app.errorhandler(Exception)
    def handle_unexpected_error(err):
        if isinstance(err, HTTPException):
            return err  # let Flask handle 4xx/5xx HTTP errors normally
        app.logger.exception('Unhandled exception')
        return jsonify({'error': 'Internal server error'}), 500

    def parse_selection(payload):
        """Validate and return (start, end, selection, limit) from a request payload."""
        if not payload:
            raise ValueError('Missing JSON body')
        selection = payload.get('selection')
        if not selection or not isinstance(selection, dict):
            raise ValueError('Missing or invalid "selection"')
        for sensor, metrics in selection.items():
            if sensor not in SENSOR_DATA:
                raise ValueError(f'Unknown sensor: {sensor!r}')
            valid_metrics = set(SENSOR_DATA[sensor].data.keys())
            for metric in metrics:
                if metric not in valid_metrics:
                    raise ValueError(f'Unknown metric for {sensor}: {metric!r}')
        start = payload.get('start')
        end = payload.get('end')
        limit = payload.get('limit')
        if limit is not None and (not isinstance(limit, int) or limit <= 0):
            raise ValueError(f'"limit" must be a positive integer')
        return start, end, selection, limit

    def query_selection(conn, start, end, selection, limit):
        """Query the DB and return {sensor: {timestamps: [...], metric: [...]}}."""
        result = {}
        t_total = time.perf_counter()
        for sensor, metrics in selection.items():
            t0 = time.perf_counter()
            try:
                readings = db.get_readings(sensor, conn=conn, start=start,
                                           end=end, decimate=limit)
            except sqlite3.OperationalError:
                readings = {}  # missing sensor table
            app.logger.info('get_readings(%s): %.3fs, %d rows', sensor,
                            time.perf_counter() - t0,
                            len(readings.get('timestamp', [])))
            if not readings:
                result[sensor] = {'timestamps': []}
                result[sensor].update({m: [] for m in metrics})
                continue
            result[sensor] = {
                'timestamps': [to_unix_ms(ts) for ts in readings['timestamp']],
            }
            for metric in metrics:
                result[sensor][metric] = readings[metric]
        app.logger.info('query_selection total: %.3fs', time.perf_counter() - t_total)
        return result

    @app.get('/api/config')
    def api_config():
        """Return public frontend settings used to configure the live view."""
        cfg = config.get_config()
        return jsonify({'live_refresh': cfg.live_refresh})

    @app.get('/api/sensors')
    def api_sensors():
        """Return static sensor metadata from sensors.toml (no DB queries).

        The response only changes when sensors.toml changes; clients should
        cache it and only refetch after a page reload.
        """
        sensors = {
            sensor: {
                'name': sensor_data.name,
                'description': sensor_data.description,
                'metrics': {
                    metric: {'label': info.get('label', metric),
                             'unit': info.get('unit', ''),
                             'description': info.get('description', '')}
                    for metric, info in sensor_data.data.items()
                },
            }
            for sensor, sensor_data in SENSOR_DATA.items()
        }
        return jsonify({'sensors': sensors})

    @app.get('/api/latest')
    def api_latest():
        """Return the latest reading for each sensor that has data.

        Accepts optional ?sensors=name1,name2 to limit which sensors are queried.
        Without a filter all configured sensors are queried (used for discovery).
        """
        conn = get_db()
        requested = request.args.get('sensors', '')
        sensors_to_query = (
            [s for s in requested.split(',') if s in SENSOR_DATA]
            if requested else list(SENSOR_DATA.keys())
        )
        threshold = timedelta(seconds=max(600, config.sensor_read_delay))
        now = datetime.now(timezone.utc)
        result = {}
        t_total = time.perf_counter()
        for sensor in sensors_to_query:
            sensor_data = SENSOR_DATA[sensor]
            metrics = list(sensor_data.data.keys())
            t0 = time.perf_counter()
            try:
                # Assumes that the most recent reading has the highest id
                # (much faster than ordering by timestamp).
                row = conn.execute(
                    f'SELECT sensor_id, timestamp, {", ".join(metrics)} '
                    f'FROM {sensor} ORDER BY id DESC LIMIT 1'
                ).fetchone()
            except sqlite3.OperationalError:
                continue  # missing sensor table
            app.logger.info('api_latest(%s): %.3fs', sensor, time.perf_counter() - t0)
            if row is None:
                continue
            sensor_id, timestamp, *values = row
            result[sensor] = {
                'sensor_id': sensor_id,
                'timestamp': timestamp,
                'active': now - parse_timestamp(timestamp) <= threshold,
                **dict(zip(metrics, values)),
            }
        app.logger.info('api_latest total: %.3fs, %d/%d sensors',
                        time.perf_counter() - t_total, len(result), len(sensors_to_query))
        return jsonify({'sensors': result})

    @app.post('/api/query')
    def api_query():
        """Return readings for the requested sensors/metrics/time range."""
        try:
            start, end, selection, limit = parse_selection(request.get_json())
        except ValueError as err:
            app.logger.warning('Bad request to /api/query: %s', err)
            return jsonify({'error': str(err)}), 400
        conn = get_db()
        result = query_selection(conn, start, end, selection, limit)
        count = sum(len(data['timestamps']) for data in result.values())
        return jsonify({'count': count, **result})

    @app.post('/api/chunks')
    def api_chunks():
        """Return timestamp-only gap boundaries for the requested sensors."""
        payload = request.get_json(silent=True)
        sensors = payload.get('sensors') if isinstance(payload, dict) else None
        if (not isinstance(sensors, list) or not sensors
                or any(not isinstance(sensor, str) or sensor not in SENSOR_DATA
                       for sensor in sensors)):
            return jsonify({'error': '"sensors" must contain known sensor names'}), 400
        if len(set(sensors)) != len(sensors):
            return jsonify({'error': '"sensors" must not contain duplicates'}), 400

        conn = get_db()
        chunks = {}
        for sensor in sensors:
            try:
                chunks[sensor] = get_data_chunks(conn, sensor)
            except sqlite3.OperationalError:
                chunks[sensor] = []
        return jsonify({'chunks': chunks})

    @app.post('/api/export')
    def api_export():
        """Export readings as CSV or JSON (no decimation)."""
        payload = request.get_json()
        fmt = (payload or {}).get('format', 'csv')
        if fmt not in ('csv', 'json'):
            return jsonify({'error': f'Invalid format: {fmt!r}'}), 400
        try:
            start, end, selection, _ = parse_selection(payload)
        except ValueError as err:
            app.logger.warning('Bad request to /api/export: %s', err)
            return jsonify({'error': str(err)}), 400
        conn = get_db()
        result = query_selection(conn, start, end, selection, limit=None)
        if fmt == 'json':
            return Response(
                json.dumps(result),
                mimetype='application/json',
                headers={'Content-Disposition':
                         'attachment; filename=sensor_data.json'},
            )
        # CSV: one section per sensor is not spreadsheet-friendly, so we
        # use long format: sensor, timestamp, metric columns (union)
        all_metrics = sorted({m for metrics in selection.values()
                              for m in metrics})
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(['sensor', 'timestamp_utc', *all_metrics])
        rows = []
        for sensor, data in result.items():
            metrics = selection[sensor]
            for i, ts_ms in enumerate(data['timestamps']):
                values = []
                for metric in all_metrics:
                    value = data[metric][i] if metric in metrics else ''
                    if isinstance(value, (int, float)):
                        value = f'{value:.6f}'
                    values.append(value)
                rows.append((ts_ms, sensor, values))
        for ts_ms, sensor, values in sorted(rows, key=lambda row: (row[0], row[1])):
            ts = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).replace(tzinfo=None)
            timestamp = ts.isoformat(sep=' ', timespec='seconds')
            writer.writerow([
                sensor, timestamp, *values,
            ])
        return Response(
            buffer.getvalue(),
            mimetype='text/csv',
            headers={'Content-Disposition':
                     'attachment; filename=sensor_data.csv'},
        )

    return app


def main():
    app = create_app()
    app.run(host=config.api_host, port=config.api_port)


if __name__ == '__main__':
    main()

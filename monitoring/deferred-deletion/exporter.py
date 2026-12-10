#!/usr/bin/env python3
'''	Prometheus exporter for deferred resource deletion (oak-tree/medical-imaging/imaging-development-env#109).

	It reads the administrative routes of one imaging server and publishes the signals the alert rules
	in `deferred-deletion.rules.yml` use:

	*	`GET /sonador/storage`: provider state and agreement of the instances
	*	`GET /sonador/deletions/guard`: the guard in the database, and the exact number of open jobs
	*	`GET /sonador/deletions?state=<open states>`: why open jobs wait, failures, holds, possible late steps
	*	`GET /s3/deferred-delete/status`: queued object removal, where the storage plugin is orthanc-s3
	*	the plugin's database (optional, read only): reconciliation reports, which have no list route, and
		the late-step records and oldest ages whatever the number of jobs
	*	a foreground probe: the time of one read request, as a user would make it

	Every series carries `server`, the name given with `--server`, so that one set of rules serves several
	imaging servers. `--expect` names the parts the deployment runs (deletion-jobs, queued-removal,
	reconciliation): a source of an expected part that does not answer 200 is a failure
	(`sonador_deferred_source_up` 0, `sonador_deferred_exporter_up` 0); a part that is not expected may be
	absent. The list route returns at most 1000 jobs: when it reaches that, or the guard counts more open
	jobs than it returned, `sonador_deferred_source_complete` is 0 and the counts are not complete.
	Possible late steps have no expiry: each is a series of its own until the former worker reports.

	The agreed service limits are not invented here. They are read from a file the operator supplies
	(see `limits.example.json`) and published as `sonador_deferred_limit{name=...}`, so the rules compare
	each signal with the limit agreed for the deployment. A limit that is not supplied leaves its alert
	silent, and the exporter says which limits are missing when it starts.

	Usage:

	    exporter.py --orthanc-url https://orthanc.example --server pacs-1 --token-file /run/secrets/token \\
	        --expect deletion-jobs,reconciliation --limits limits.json [--database-url postgresql://...] [--probe-path /dicom-web/studies?limit=1] \\
	        [--port 9706]

	The credential must be an administrator attached to the imaging server, or the web application's.
	Every request the exporter makes is a read.
'''
import argparse, datetime, json, logging, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

logger = logging.getLogger('deferred-deletion-exporter')

LIMITS = (
	'max_open_jobs',               # open deletion jobs
	'max_job_age_seconds',         # age of the oldest open job
	'max_hold_age_seconds',        # age of the oldest unreleased takeover hold
	'max_queue_length',            # entries in the queue of queued object removal
	'max_queue_entry_age_seconds', # age of the oldest queued entry
	'max_grant_gap_seconds',       # time since the last pacing grant while the queue holds entries
	'max_failed_keys',             # keys in the failed set
	'max_consecutive_request_failures',
	'max_foreground_seconds',      # the foreground probe while removal runs
)

OPEN_STATES = ('accepted', 'removing', 'paused', 'removed', 'failed-retryable', 'failed-permanent', 'conflict')
LIST_CAP = 1000          # the most jobs the list route returns in one answer

# The parts of deferred deletion an exporter can be told to expect, and the sources each needs. A source
# of an expected part that does not answer 200 is a collection failure; a source of a part that is not
# expected may be absent (404 without a refusal reason).
PARTS = {
	'deletion-jobs': ('storage', 'deletion_jobs', 'guard'),
	'queued-removal': ('queue',),
	'reconciliation': ('storage', 'reconcile'),
}


def parse_time(value):
	if not value:
		return None
	try:
		return datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
	except ValueError:
		return None


def age_seconds(value, now):
	t = value if isinstance(value, datetime.datetime) else parse_time(value)
	if t is None:
		return None
	if t.tzinfo is None:
		t = t.replace(tzinfo=datetime.timezone.utc)
	return max(0.0, (now - t).total_seconds())


class Sample(object):
	'''	Metric lines; every series carries the `server` label of the imaging server the exporter reads.
	'''
	def __init__(self, server):
		self.server = server
		self.lines = []

	def add(self, name, value, help_text, labels=None):
		if value is None:
			return
		labels = dict(labels or {}, server=self.server)
		label_text = '{%s}' % ','.join('%s="%s"' % (k, str(v).replace('\\', '\\\\').replace('"', '\\"')) for k, v in sorted(labels.items()))
		if not any(l.startswith('# HELP %s ' % name) for l in self.lines):
			self.lines.append('# HELP %s %s' % (name, help_text))
			self.lines.append('# TYPE %s gauge' % name)
		self.lines.append('%s%s %s' % (name, label_text, float(value)))

	def text(self):
		return '\n'.join(self.lines) + '\n'


def storage_metrics(sample, status):
	instances = status.get('Instances') or []
	for i in instances:
		sample.add('sonador_storage_provider_active', 1 if i.get('Active') else 0,
			'Whether the storage provider of an instance with a current heartbeat is active',
			{'hostname': i.get('Hostname'), 'epoch': i.get('Epoch')})
	sample.add('sonador_storage_instances', len(instances), 'Instances with a current heartbeat')
	sample.add('sonador_storage_identities_distinct', len({i.get('Identity') for i in instances}) if instances else 0,
		'Distinct storage identities among the instances with a current heartbeat')
	sample.add('sonador_storage_agreed', 1 if status.get('Agreed') else 0, 'Whether every instance is active with the same identity')
	sample.add('sonador_storage_intervals_agree', 1 if status.get('IntervalsAgree', True) else 0,
		'Whether the instances are configured with the same provider pacing intervals')


def job_metrics(sample, jobs, now, open_count=None):
	'''	@input jobs (list): the answer of the list route for the open states, newest first
		@input open_count (int or None): the exact number of open jobs (the guard route), when known
		@returns bool: whether the list holds every open job
	'''
	open_jobs = [j for j in jobs if j.get('State') in OPEN_STATES]
	complete = len(jobs) < LIST_CAP and (open_count is None or open_count <= len(open_jobs))
	sample.add('sonador_deletion_jobs_open', open_count if open_count is not None else len(open_jobs), 'Open deletion jobs')
	ages = [a for a in (age_seconds(j.get('CreationTime'), now) for j in open_jobs) if a is not None]
	sample.add('sonador_deletion_job_oldest_age_seconds', max(ages) if ages else 0, 'Age of the oldest open deletion job')
	waiting = {}
	failed = {}
	for j in open_jobs:
		if j.get('Waiting'):
			waiting[j['Waiting']] = waiting.get(j['Waiting'], 0) + 1
		if j.get('State') in ('failed-retryable', 'failed-permanent'):
			key = (j['State'], j.get('Reason') or '')
			failed[key] = failed.get(key, 0) + 1
	for reason in ('guard', 'no-worker', 'storage-inactive', 'storage-identity'):
		sample.add('sonador_deletion_jobs_waiting', waiting.get(reason, 0), 'Open jobs not being worked, by reason', {'reason': reason})
	for (state, reason), n in sorted(failed.items()):
		sample.add('sonador_deletion_jobs_failed', n, 'Failed deletion jobs, by state and reason', {'state': state, 'reason': reason})
	if not failed:
		sample.add('sonador_deletion_jobs_failed', 0, 'Failed deletion jobs, by state and reason', {'state': 'none', 'reason': ''})
	holds = [h for j in open_jobs for h in (j.get('Holds') or []) if not h.get('ReleasedBy')]
	hold_ages = [a for a in (age_seconds(h.get('PlacedAt'), now) for h in holds) if a is not None]
	sample.add('sonador_deletion_holds_open', len(holds), 'Unreleased takeover holds')
	sample.add('sonador_deletion_hold_oldest_age_seconds', max(hold_ages) if hold_ages else 0, 'Age of the oldest unreleased takeover hold')
	return complete


def late_step_metrics(sample, holds):
	'''	One series per takeover hold whose step is still `possible`: the former worker has not reported
		whether it sent the step. There is no expiry: a possible step stays until the former worker
		reports (`sent` or `not-sent`) or the job's record is removed.

		@input holds (iterable): (job id, job state, epoch, placed at)
	'''
	n = 0
	for job_id, state, epoch, placed_at in holds:
		n += 1
		sample.add('sonador_deletion_late_step_possible', 1,
			'A takeover hold whose former worker may have sent its step; possible, not confirmed',
			{'deletion_job': job_id, 'job_state': state, 'epoch': epoch, 'placed_at': placed_at or ''})
	sample.add('sonador_deletion_late_steps_possible', n, 'Takeover holds whose step is possible, not confirmed, on any job')


def holds_from_jobs(jobs):
	return [(j.get('ID'), j.get('State'), h.get('Epoch'), h.get('PlacedAt')) for j in jobs
		for h in (j.get('Holds') or []) if h.get('LateStep') == 'possible']


def guard_metrics(sample, guard):
	sample.add('sonador_deletion_guard_installed', 1 if guard.get('Installed') else 0, 'Whether the guard is installed in the index')
	sample.add('sonador_deletion_guard_enabled', 1 if guard.get('Enabled') else 0, 'Whether the guard is enabled')
	sample.add('sonador_deletion_guard_trips', guard.get('Trips') or 0, 'Writes the guard has refused for their transaction mode, since it was installed')
	sample.add('sonador_deletion_guard_required', 1 if (guard.get('EnabledOn') or guard.get('OpenJobs')) else 0,
		'Whether deletion jobs are enabled on an instance, or a job is open, so the guard is required')


def queue_metrics(sample, status, now):
	sample.add('s3_deferred_delete_queue_length', status.get('QueueLength'), 'Entries in the queue')
	sample.add('s3_deferred_delete_oldest_entry_age_seconds', status.get('OldestEntryAge') or 0, 'Sampled age of the oldest outstanding entry')
	sample.add('s3_deferred_delete_retrying', status.get('Retrying'), 'Keys with a retry record')
	sample.add('s3_deferred_delete_failed', status.get('Failed'), 'Keys in the failed set')
	sample.add('s3_deferred_delete_paced', 1 if (status.get('IntervalMs') or 0) > 0 else 0, 'Whether this instance drains in paced mode')
	sample.add('s3_deferred_delete_pacing_bootstrapped', 1 if status.get('PacingBootstrapped') else 0, 'Whether the pacing token was created')
	sample.add('s3_deferred_delete_recovery_permit', 1 if status.get('RecoveryPermit') else 0, 'Whether the recovery permit exists')
	sample.add('s3_deferred_delete_recoveries', status.get('Recoveries') or 0, 'Recoveries of the pacing token, cumulative')
	sample.add('s3_deferred_delete_displaced_holders', len(status.get('DisplacedHolders') or []), 'Displaced holders outstanding')
	sample.add('s3_deferred_delete_consecutive_request_failures', status.get('ConsecutiveRequestFailures') or 0,
		'Consecutive failed DeleteObjects requests of this instance')
	gap = age_seconds(status.get('LastGrantAt'), now)
	# No grant yet is its own state: the gap is not published rather than given as zero (R5)
	sample.add('s3_deferred_delete_granted', 0 if gap is None else 1, 'Whether a pacing grant has been recorded')
	sample.add('s3_deferred_delete_seconds_since_grant', gap, 'Seconds since the last pacing grant')


RECONCILE_SQL = '''SELECT state, coalesce(split_part(error, ':', 1), '') AS reason, count(*)
	FROM sonador_storage_reconcile GROUP BY 1, 2'''
LATE_STEP_SQL = '''SELECT h.job_id, j.state, h.epoch, h.placed_at FROM sonador_deletion_hold h
	JOIN sonador_deletion_job j ON j.id = h.job_id WHERE h.late_step = 'possible' ORDER BY h.placed_at'''
OLDEST_SQL = '''SELECT (SELECT min(created_at) FROM sonador_deletion_job WHERE state IN :open),
	(SELECT min(h.placed_at) FROM sonador_deletion_hold h JOIN sonador_deletion_job j ON j.id = h.job_id
		WHERE h.released_at IS NULL AND j.state IN :open)'''


def reconcile_metrics(sample, rows):
	seen = False
	for state, reason, n in rows:
		seen = True
		sample.add('sonador_reconcile_runs', n, 'Reconciliation reports, by state and stop reason', {'state': state, 'reason': reason})
	if not seen:
		sample.add('sonador_reconcile_runs', 0, 'Reconciliation reports, by state and stop reason', {'state': 'none', 'reason': ''})


def absent(status, body):
	'''	A route that is not registered: 404 without a refusal reason
	'''
	return status == 404 and not (isinstance(body, dict) and body.get('Reason'))


class Collector(object):
	'''	@input fetch (callable): path -> (status, JSON or None). Raises on a transport failure.
		@input expect (iterable): the parts of `PARTS` the deployment runs; their sources must answer
		@input query (callable or None): (SQL, parameters) -> rows, on the plugin's database, read only
	'''
	def __init__(self, fetch, limits, server, expect=(), query=None, probe_path=None, clock=None):
		self.fetch, self.limits, self.server, self.query, self.probe_path = fetch, limits, server, query, probe_path
		self.required = {src for part in expect for src in PARTS[part]}
		self.clock = clock or time.monotonic

	def collect(self, now=None):
		now = now or datetime.datetime.now(datetime.timezone.utc)
		sample = Sample(self.server)
		for name in LIMITS:
			if self.limits.get(name) is not None:
				sample.add('sonador_deferred_limit', self.limits[name], 'An agreed service limit, supplied by the operator', {'name': name})
		sources = {}

		def read(source, path):
			'''	@returns the body on 200, None otherwise; records the outcome of the source
			'''
			try:
				status, body = self.fetch(path)
			except Exception as err:
				logger.error('%s: %s' % (path, err))
				sources[source] = 'failed'
				return None
			if status == 200 and body is not None:
				sources[source] = 'ok'
				return body
			if absent(status, body) and source not in self.required:
				sources[source] = 'absent'
				return None
			logger.error('%s answered %s' % (path, status))
			sources[source] = 'failed'
			return None

		storage = read('storage', '/sonador/storage')
		if storage is not None:
			storage_metrics(sample, storage)
		guard = read('guard', '/sonador/deletions/guard')
		if guard is not None:
			guard_metrics(sample, guard)
		jobs = read('deletion_jobs', '/sonador/deletions?state=%s&limit=%d' % (','.join(OPEN_STATES), LIST_CAP))
		complete = {}
		if jobs is not None:
			complete['deletion_jobs'] = job_metrics(sample, jobs, now, (guard or {}).get('OpenJobs'))

		db = None
		if self.query is not None:
			try:
				db = {'late': self.query(LATE_STEP_SQL, {}), 'oldest': self.query(OLDEST_SQL, {'open': OPEN_STATES}),
					'reconcile': self.query(RECONCILE_SQL, {})}
				sources['database'] = 'ok'
			except Exception as err:
				logger.error('The plugin database could not be read: %s' % err)
				sources['database'] = 'failed'
		elif 'reconcile' in self.required:
			sources['database'] = 'failed'
			logger.error('Reconciliation is expected but no --database-url was given')

		if db is not None:
			# Exact figures from the database replace those of a list that may be truncated
			late_step_metrics(sample, db['late'])
			complete['late_steps'] = True
			oldest_job, oldest_hold = (db['oldest'] or [(None, None)])[0]
			sample.lines = [l for l in sample.lines if not l.startswith(('sonador_deletion_job_oldest_age_seconds{', 'sonador_deletion_hold_oldest_age_seconds{'))]
			sample.add('sonador_deletion_job_oldest_age_seconds', age_seconds(oldest_job, now) or 0, 'Age of the oldest open deletion job')
			sample.add('sonador_deletion_hold_oldest_age_seconds', age_seconds(oldest_hold, now) or 0, 'Age of the oldest unreleased takeover hold')
			reconcile_metrics(sample, db['reconcile'])
		elif jobs is not None:
			# Without the database: possible steps on open jobs, and on the newest closed jobs the route returns
			closed = read('closed_jobs', '/sonador/deletions?state=purged,cancelled,superseded&limit=%d' % LIST_CAP)
			late = holds_from_jobs(jobs) + holds_from_jobs(closed or [])
			late_step_metrics(sample, late)
			complete['late_steps'] = closed is not None and len(closed) < LIST_CAP and complete['deletion_jobs']

		for source, value in sorted(complete.items()):
			sample.add('sonador_deferred_source_complete', 1 if value else 0,
				'Whether a source returned every record it stands for (0: a list reached its cap)', {'source': source})

		queue = read('queue', '/s3/deferred-delete/status')
		sample.add('s3_deferred_delete_available', 1 if queue is not None else 0, 'Whether queued object removal answers on this imaging server')
		if queue is not None:
			queue_metrics(sample, queue, now)

		if self.probe_path:
			started = self.clock()
			try:
				status, _ = self.fetch(self.probe_path)
				sample.add('sonador_foreground_probe_seconds', self.clock() - started, 'Time of one foreground read request')
				sample.add('sonador_foreground_probe_ok', 1 if status < 400 else 0, 'Whether the foreground read request succeeded')
			except Exception:
				sample.add('sonador_foreground_probe_ok', 0, 'Whether the foreground read request succeeded')

		for source, outcome in sorted(sources.items()):
			sample.add('sonador_deferred_source_up', 0 if outcome == 'failed' else 1,
				'Whether a source answered (1 also when an unexpected part is absent)', {'source': source, 'outcome': outcome})
		up = 0 if any(v == 'failed' for v in sources.values()) else 1
		sample.add('sonador_deferred_exporter_up', up, 'Whether every source of the last collection answered as expected')
		return sample.text()


def http_fetch(base_url, token, timeout=30):
	def fetch(path):
		req = urllib.request.Request(base_url.rstrip('/') + path, headers={'Authorization': 'api-token %s' % token, 'Accept': 'application/json'})
		try:
			with urllib.request.urlopen(req, timeout=timeout) as r:
				data = r.read()
				return r.status, json.loads(data) if data.strip() else None
		except urllib.error.HTTPError as err:
			# The body is kept: a refusal (404 with a Reason) is not an unregistered route
			try:
				data = err.read()
				return err.code, json.loads(data) if data and data.strip() else None
			except ValueError:
				return err.code, None
	return fetch


def database_query(url):
	from sqlalchemy import create_engine, text, bindparam
	engine = create_engine(url)

	def query(sql, params):
		statement = text(sql)
		if 'open' in params:
			statement = statement.bindparams(bindparam('open', expanding=True))
		with engine.connect() as conn:
			conn.execute(text('SET TRANSACTION READ ONLY'))
			return [tuple(r) for r in conn.execute(statement, params)]
	return query


def main(argv=None):
	parser = argparse.ArgumentParser(description='Prometheus exporter for deferred resource deletion')
	parser.add_argument('--orthanc-url', required=True)
	parser.add_argument('--server', required=True, help='Name of the imaging server, published as the server label of every series')
	parser.add_argument('--expect', default='', help='Parts the deployment runs, comma separated: %s' % ', '.join(sorted(PARTS)))
	parser.add_argument('--token-file', required=True, help='File holding the API token (administrator or web application)')
	parser.add_argument('--limits', required=True, help='JSON file of agreed service limits (see limits.example.json)')
	parser.add_argument('--database-url', default=None, help="The plugin's database, read only: reconciliation reports, "
		"and exact late-step and age figures however many jobs there are")
	parser.add_argument('--probe-path', default=None, help='A foreground read request to time, e.g. /dicom-web/studies?limit=1')
	parser.add_argument('--port', type=int, default=9706)
	parser.add_argument('--once', action='store_true', help='Print one collection and exit')
	args = parser.parse_args(argv)
	logging.basicConfig(level=logging.INFO)

	expect = [p for p in args.expect.split(',') if p]
	unknown = [p for p in expect if p not in PARTS]
	if unknown:
		parser.error('unknown part(s): %s' % ', '.join(unknown))
	limits = json.load(open(args.limits))
	missing = [n for n in LIMITS if limits.get(n) is None]
	if missing:
		logger.warning('No agreed limit supplied for: %s. Their alerts stay silent.' % ', '.join(missing))
	token = open(args.token_file).read().strip()
	collector = Collector(http_fetch(args.orthanc_url, token), limits, args.server, expect=expect,
		query=database_query(args.database_url) if args.database_url else None, probe_path=args.probe_path)
	if args.once:
		sys.stdout.write(collector.collect())
		return 0

	lock = threading.Lock()

	class Handler(BaseHTTPRequestHandler):
		def do_GET(self):
			if self.path.rstrip('/') != '/metrics':
				self.send_response(404)
				self.end_headers()
				return
			with lock:
				body = collector.collect().encode()
			self.send_response(200)
			self.send_header('Content-Type', 'text/plain; version=0.0.4')
			self.end_headers()
			self.wfile.write(body)

		def log_message(self, *args):
			pass

	HTTPServer(('', args.port), Handler).serve_forever()


if __name__ == '__main__':
	sys.exit(main())

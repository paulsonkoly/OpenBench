# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #
#                                                                             #
#   OpenBench is a chess engine testing framework authored by Andrew Grant.   #
#   <https://github.com/AndyGrant/OpenBench>           <andrew@grantnet.us>   #
#                                                                             #
#   OpenBench is free software: you can redistribute it and/or modify         #
#   it under the terms of the GNU General Public License as published by      #
#   the Free Software Foundation, either version 3 of the License, or         #
#   (at your option) any later version.                                       #
#                                                                             #
#   OpenBench is distributed in the hope that it will be useful,              #
#   but WITHOUT ANY WARRANTY; without even the implied warranty of            #
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the             #
#   GNU General Public License for more details.                              #
#                                                                             #
#   You should have received a copy of the GNU General Public License         #
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.     #
#                                                                             #
# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #

# Prometheus scrape endpoint for the Server. The Clients are not scraped; the
# client series below are derived from the Machine heartbeat rows that every
# Client already updates through the normal OpenBench API.

import math
import datetime
import threading
import time

from django.http import HttpResponse
from django.utils import timezone

from OpenBench.config import OPENBENCH_CONFIG
from OpenBench.models import Machine, Test
from OpenBench.stats import Elo

# Matches the "recently active" window used by the site for Machines
MACHINE_ONLINE_WINDOW = datetime.timedelta(minutes=2)

# Bound the size of labels taken from Client-reported fields, so a malicious or
# broken Client cannot inflate every scrape with an arbitrarily large name.
LABEL_VALUE_LIMIT = 128

# A short cache keeps repeated or abusive scrapes cheap. Prometheus is expected
# to poll on the order of minutes, so this does not affect dashboard freshness.
METRICS_CACHE_TTL = 15.0
METRICS_CACHE = { 'body' : None, 'expires' : 0.0 }
METRICS_CACHE_LOCK = threading.Lock()

def escape_label(value):

    value = str(value)

    if len(value) > LABEL_VALUE_LIMIT:
        value = value[:LABEL_VALUE_LIMIT]

    return value \
        .replace('\\', '\\\\') \
        .replace('\n', '\\n') \
        .replace('\r', '\\r') \
        .replace('"', '\\"')

def format_labels(labels):

    if not labels:
        return ''

    fields = ['%s="%s"' % (name, escape_label(value)) for name, value in labels.items()]
    return '{%s}' % ','.join(fields)

def format_value(value):

    if isinstance(value, bool):
        return '1' if value else '0'

    if isinstance(value, int):
        return str(value)

    value = float(value)

    if math.isnan(value):
        return 'NaN'

    if math.isinf(value):
        return '+Inf' if value > 0 else '-Inf'

    return repr(value)

class MetricFamilies(object):

    def __init__(self):
        self.families = {}

    def add(self, name, kind, help_text, labels, value):

        if name not in self.families:
            self.families[name] = (kind, help_text, [])

        self.families[name][2].append((labels, value))

    def render(self):

        lines = []

        for name, (kind, help_text, samples) in self.families.items():
            lines.append('# HELP %s %s' % (name, help_text))
            lines.append('# TYPE %s %s' % (name, kind))

            for labels, value in samples:
                lines.append('%s%s %s' % (name, format_labels(labels), format_value(value)))

        return '\n'.join(lines) + '\n'

def to_int(value, default=0):

    try: return int(value)
    except (TypeError, ValueError): return default

def to_float(value, default=0.0):

    try: return float(value)
    except (TypeError, ValueError): return default

def workload_labels(workload):

    return {
        'workload_id' : str(workload.id),
        'author'      : workload.author,
        'type'        : workload.test_mode,
        'dev'         : workload.dev.name,
        'base'        : workload.base.name,
    }

def client_labels(machine):

    info = machine.info or {}
    name = info.get('machine_name') or 'unknown'

    return {
        'machine_id' : str(machine.id),
        'user'       : machine.user.username,
        'machine'    : name,
        'cpu'        : info.get('cpu_name') or 'unknown',
        'isa'        : info.get('isa_name') or 'unknown',
        'uarch'      : info.get('uarch_name') or 'unknown',
        'os'         : info.get('os_name') or 'unknown',
    }

def collect_workloads(families):

    workloads = list(Test.objects.select_related('dev', 'base')
        .filter(deleted=False, finished=False)
        .order_by('id'))

    active  = [workload for workload in workloads if workload.approved]
    pending = [workload for workload in workloads if not workload.approved]

    families.add('openbench_workloads', 'gauge',
        'Current number of workloads by state.',
        { 'state' : 'active' }, len(active))
    families.add('openbench_workloads', 'gauge',
        'Current number of workloads by state.',
        { 'state' : 'pending' }, len(pending))
    families.add('openbench_workloads', 'gauge',
        'Current number of workloads by state.',
        { 'state' : 'finished' }, Test.objects.filter(deleted=False, finished=True).count())

    for workload in workloads:

        labels = workload_labels(workload)

        info = { **labels,
            'book'         : workload.book_name,
            'time_control' : workload.dev_time_control,
        }

        families.add('openbench_workload_info', 'gauge',
            'Static workload information, always 1.',
            info, 1)

        families.add('openbench_workload_games', 'gauge',
            'Games played in the workload.',
            labels, workload.games)

        families.add('openbench_workload_wins', 'gauge',
            'Wins for the dev engine.',
            labels, workload.wins)

        families.add('openbench_workload_losses', 'gauge',
            'Losses for the dev engine.',
            labels, workload.losses)

        families.add('openbench_workload_draws', 'gauge',
            'Draws in the workload.',
            labels, workload.draws)

        for bucket, value in zip(['LL', 'LD', 'DD', 'DW', 'WW'], workload.as_penta()):
            families.add('openbench_workload_penta', 'gauge',
                'Pentanomial result bucket counts.',
                { **labels, 'bucket' : bucket }, value)

        lower, elo, upper = Elo(workload.results())

        families.add('openbench_workload_elo', 'gauge',
            'Estimated Elo for the dev engine.',
            labels, elo)

        families.add('openbench_workload_elo_lower', 'gauge',
            'Lower 95% confidence bound for Elo.',
            labels, lower)

        families.add('openbench_workload_elo_upper', 'gauge',
            'Upper 95% confidence bound for Elo.',
            labels, upper)

        families.add('openbench_workload_max_games', 'gauge',
            'Configured maximum games, or 0 when unbounded.',
            labels, workload.max_games)

        if workload.max_games > 0:
            families.add('openbench_workload_progress_ratio', 'gauge',
                'Completed fraction of the configured maximum games.',
                labels, workload.games / workload.max_games)

        if workload.test_mode == 'SPRT':

            families.add('openbench_workload_llr', 'gauge',
                'Current SPRT log-likelihood ratio.',
                labels, workload.currentllr)

            families.add('openbench_workload_llr_lower_bound', 'gauge',
                'Lower SPRT LLR decision bound.',
                labels, workload.lowerllr)

            families.add('openbench_workload_llr_upper_bound', 'gauge',
                'Upper SPRT LLR decision bound.',
                labels, workload.upperllr)

            families.add('openbench_workload_sprt_elo_lower', 'gauge',
                'Lower SPRT Elo hypothesis.',
                labels, workload.elolower)

            families.add('openbench_workload_sprt_elo_upper', 'gauge',
                'Upper SPRT Elo hypothesis.',
                labels, workload.eloupper)

        families.add('openbench_workload_approved', 'gauge',
            'Whether the workload is approved.',
            labels, workload.approved)

        families.add('openbench_workload_pending', 'gauge',
            'Whether the workload is still pending approval.',
            labels, not workload.approved)

        families.add('openbench_workload_passed', 'gauge',
            'Whether the workload has passed.',
            labels, workload.passed)

        families.add('openbench_workload_failed', 'gauge',
            'Whether the workload has failed.',
            labels, workload.failed)

        families.add('openbench_workload_error', 'gauge',
            'Whether the workload has encountered an error.',
            labels, workload.error)

        families.add('openbench_workload_created_timestamp_seconds', 'gauge',
            'Unix timestamp when the workload was created.',
            labels, workload.creation.timestamp())

        families.add('openbench_workload_updated_timestamp_seconds', 'gauge',
            'Unix timestamp when the workload was last updated.',
            labels, workload.updated.timestamp())

def collect_clients(families):

    now = timezone.now()
    since = now - MACHINE_ONLINE_WINDOW

    machines = list(Machine.objects.select_related('user')
        .filter(updated__gte=since)
        .order_by('id'))

    total_threads = 0
    total_throughput = 0.0

    for machine in machines:

        labels = client_labels(machine)
        info   = machine.info or {}

        threads = max(0, to_int(info.get('concurrency')))
        mnps    = max(0.0, to_float(machine.mnps))
        dev     = max(0.0, to_float(machine.dev_mnps))
        base    = max(0.0, to_float(machine.base_mnps))

        total_threads    += threads
        total_throughput += threads * mnps

        families.add('openbench_client_info', 'gauge',
            'Static client information, always 1.',
            labels, 1)

        families.add('openbench_client_online', 'gauge',
            'Whether the client sent a heartbeat within the online window.',
            labels, 1)

        families.add('openbench_client_threads', 'gauge',
            'Threads assigned to the client.',
            labels, threads)

        families.add('openbench_client_workload', 'gauge',
            'Workload id currently assigned to the client, or 0.',
            labels, max(0, to_int(machine.workload)))

        families.add('openbench_client_throughput_mnps', 'gauge',
            'Total client throughput across its threads, in MNPS.',
            labels, threads * mnps)

        families.add('openbench_client_throughput_per_thread_mnps', 'gauge',
            'Client throughput per thread, in MNPS.',
            labels, mnps)

        families.add('openbench_client_dev_throughput_mnps', 'gauge',
            'Total dev engine throughput across the client threads, in MNPS.',
            labels, threads * dev)

        families.add('openbench_client_base_throughput_mnps', 'gauge',
            'Total base engine throughput across the client threads, in MNPS.',
            labels, threads * base)

        families.add('openbench_client_last_seen_timestamp_seconds', 'gauge',
            'Unix timestamp of the last client heartbeat.',
            labels, machine.updated.timestamp())

        families.add('openbench_client_age_seconds', 'gauge',
            'Seconds since the last client heartbeat.',
            labels, max(0.0, (now - machine.updated).total_seconds()))

    families.add('openbench_clients_online', 'gauge',
        'Number of clients that sent a heartbeat within the online window.',
        {}, len(machines))

    families.add('openbench_threads_online', 'gauge',
        'Total threads across online clients.',
        {}, total_threads)

    families.add('openbench_throughput_mnps', 'gauge',
        'Aggregate online client throughput, in MNPS.',
        {}, total_throughput)

def collect():

    families = MetricFamilies()

    families.add('openbench_up', 'gauge',
        'Whether the OpenBench metrics endpoint is reachable.',
        {}, 1)

    families.add('openbench_info', 'gauge',
        'OpenBench server version information.',
        { 'client_version' : str(OPENBENCH_CONFIG.get('client_version', 'unknown')) }, 1)

    collect_workloads(families)
    collect_clients(families)

    return families.render()

def collect_cached():

    with METRICS_CACHE_LOCK:

        now = time.monotonic()

        if METRICS_CACHE['body'] is not None and now < METRICS_CACHE['expires']:
            return METRICS_CACHE['body']

        body = collect()

        METRICS_CACHE['body']    = body
        METRICS_CACHE['expires'] = now + METRICS_CACHE_TTL

        return body

def metrics(request):

    if request.method not in ('GET', 'HEAD'):
        response = HttpResponse(status=405)
        response['Allow'] = 'GET, HEAD'
        return response

    response = HttpResponse(collect_cached(), content_type='text/plain; version=0.0.4; charset=utf-8')
    response['Cache-Control'] = 'no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response

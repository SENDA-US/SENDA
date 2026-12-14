from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import models
from django.utils import timezone
from datetime import date, datetime, time as datetime_time, timedelta, timezone as dt_timezone
from time import sleep
from zoneinfo import ZoneInfo
import requests

from google_health.services import GoogleAuthService
from google_health.models import (
    GoogleAccount, Assignment, PhysiologicalData,
    SyncLog, VariableType,
)

from google_health.tasks import ENDPOINTS


API_BASE = "https://health.googleapis.com/v4/users/me/dataTypes"
ALL_VARIABLE_TYPES = [choice[0] for choice in VariableType.choices]


class Command(BaseCommand):
    help = (
        'Descarga variables fisiológicas de Google Health para una o todas las cuentas. '
        'Pensado para reprocesar/forzar un sync manual. '
        'El sync automático corre cada 5 min desde Celery.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--email', type=str, default=None,
                            help='Email de la cuenta de Google (opcional). Si no se indica, procesa todas.')
        parser.add_argument('--participant', type=str, default=None,
                            help='Código de participante (alternativa a --email).')
        parser.add_argument('--variables', type=str, nargs='+', default=None,
                            choices=ALL_VARIABLE_TYPES,
                            help='Limitar a variables concretas.')
        parser.add_argument('--days', type=int, default=90,
                            help='Días hacia atrás a descargar (por defecto 90).')
        parser.add_argument('--from', dest='date_from', type=date.fromisoformat,
                    help='Fecha inicial inclusiva (YYYY-MM-DD). Requiere --to.')
        parser.add_argument('--to', dest='date_to', type=date.fromisoformat,
                    help='Fecha final inclusiva (YYYY-MM-DD). Requiere --from.')
        parser.add_argument('--chunk-days', type=int, default=1,
                    help='Días por consulta al usar --from/--to (por defecto 1).')

    def _save_points(self, points, endpoint, assignment, variable_filter, now):
        saved = 0
        hr_buckets = {}

        for point in points:
            device_info = point.get('dataSource', {}).get('device', {}) or {}
            device_name = device_info.get('displayName') or 'Fitbit Device'
            platform = point.get('dataSource', {}).get('platform') or 'FITBIT'
            recording_method = point.get('dataSource', {}).get('recordingMethod') or 'UNKNOWN'

            payload = point.get(endpoint['data_key'], point)
            extracted = endpoint['extractor'](payload, now)

            for variable_type, physical_time, metric_value, start_time, end_time in extracted:
                if physical_time is None:
                    continue
                if physical_time < assignment.start_date:
                    continue
                if variable_filter and variable_type not in variable_filter:
                    continue
                if metric_value is None and variable_type not in (
                    VariableType.SLEEP_START, VariableType.SLEEP_END,
                ):
                    continue

                if variable_type == VariableType.HEART_RATE:
                    minute_dt = physical_time.replace(second=0, microsecond=0)
                    key = (assignment.id, minute_dt)
                    if key not in hr_buckets:
                        hr_buckets[key] = {
                            'values': [],
                            'device_name': device_name,
                            'platform': platform,
                            'recording_method': recording_method,
                        }
                    hr_buckets[key]['values'].append(float(metric_value))
                    continue

                PhysiologicalData.objects.update_or_create(
                    assignment=assignment,
                    variable_type=variable_type,
                    physical_time=physical_time,
                    defaults={
                        'metric_value': metric_value,
                        'start_time': start_time or physical_time,
                        'end_time': end_time or physical_time,
                        'device_name': device_name,
                        'platform': platform,
                        'recording_method': recording_method,
                    }
                )
                saved += 1

        hr_saved = 0
        for (assignment_id, minute_dt), info in hr_buckets.items():
            avg = sum(info['values']) / len(info['values'])
            PhysiologicalData.objects.update_or_create(
                assignment_id=assignment_id,
                variable_type=VariableType.HEART_RATE,
                physical_time=minute_dt,
                defaults={
                    'metric_value': round(avg, 1),
                    'start_time': minute_dt,
                    'end_time': minute_dt,
                    'device_name': info['device_name'],
                    'platform': info['platform'],
                    'recording_method': info['recording_method'],
                }
            )
            hr_saved += 1

        return saved, hr_saved

    @staticmethod
    def _sleep_points_for_range(points, range_start, range_end):
        local_tz = ZoneInfo('Europe/Madrid')
        matching_points = []

        for point in points:
            interval = point.get('sleep', point).get('interval', {})
            raw_start = interval.get('startTime')
            if not raw_start:
                continue

            try:
                sleep_start = datetime.fromisoformat(raw_start.replace('Z', '+00:00'))
            except (TypeError, ValueError):
                continue

            local_start = sleep_start.astimezone(local_tz)
            sleep_day = (
                (local_start - timedelta(days=1)).date()
                if local_start.hour < 12
                else local_start.date()
            )
            if range_start <= sleep_day <= range_end:
                matching_points.append(point)

        return matching_points

    def handle(self, *args, **options):
        email = options.get('email')
        participant = options.get('participant')
        requested_variables = options.get('variables')
        days = options.get('days')
        date_from = options.get('date_from')
        date_to = options.get('date_to')
        chunk_days = options.get('chunk_days')

        if (date_from is None) != (date_to is None):
            raise CommandError('Debe indicar --from y --to juntos.')
        if date_from and date_to < date_from:
            raise CommandError('--to debe ser igual o posterior a --from.')
        if chunk_days < 1:
            raise CommandError('--chunk-days debe ser mayor que cero.')

        accounts = GoogleAccount.objects.all()
        if email:
            accounts = accounts.filter(email=email)
        elif participant:
            accounts = accounts.filter(participant__participant_code=participant)

        if not accounts.exists():
            self.stdout.write(self.style.ERROR('No hay cuentas que procesar.'))
            return

        variable_filter = set(requested_variables) if requested_variables else None
        now = timezone.now()

        for account in accounts:
            code = getattr(account.participant, 'participant_code', 'N/A')
            self.stdout.write(f'\n=== {account.email} ({code}) ===')

            # 1) Token
            if not GoogleAuthService.refresh_access_token(account):
                self.stdout.write(self.style.ERROR('  ❌ Fallo al refrescar token'))
                SyncLog.objects.create(
                    google_account=account, result='TOKEN_ERROR', downloaded_records=0,
                )
                continue

            # 2) Asignación activa
            assignment = Assignment.objects.filter(
                participant=account.participant,
                start_date__lte=now,
                real_end_date__isnull=True,
            ).order_by('-start_date').first()

            if not assignment:
                self.stdout.write(self.style.WARNING('  ⚠️  Sin asignación activa. Saltando.'))
                continue

            headers = {"Authorization": f"Bearer {account.access_token}"}
            since_dt = max(now - timedelta(days=days), assignment.start_date)
            since_date = since_dt.strftime('%Y-%m-%d')                # para date-only
            since_ts = since_dt.strftime('%Y-%m-%dT%H:%M:%SZ')        # para timestamp

            date_ranges = [(None, None)]
            if date_from:
                date_ranges = []
                range_start = date_from
                while range_start <= date_to:
                    range_end = min(range_start + timedelta(days=chunk_days - 1), date_to)
                    date_ranges.append((range_start, range_end))
                    range_start = range_end + timedelta(days=1)

            total_saved = 0
            endpoint_failed = False

            # Mapeo endpoint -> variables que produce
            ENDPOINT_VARIABLES = {
                'heart-rate': {VariableType.HEART_RATE},
                'daily-resting-heart-rate': {VariableType.HEART_RATE_RESTING},
                'daily-heart-rate-variability': {
                    VariableType.HRV_AVERAGE_MS, VariableType.HRV_RMSSD,
                    VariableType.HRV_NON_REM_HR, VariableType.HRV_ENTROPY,
                },
                'respiratory-rate-sleep-summary': {
                    VariableType.RESPIRATORY_RATE_NOCTURNAL,
                    VariableType.RESPIRATORY_RATE_LIGHT,
                    VariableType.RESPIRATORY_RATE_DEEP,
                    VariableType.RESPIRATORY_RATE_REM,
                },
                'steps': {VariableType.STEPS},
                'distance': {VariableType.DISTANCE},
                'sleep': {
                    VariableType.SLEEP_LIGHT, VariableType.SLEEP_DEEP,
                    VariableType.SLEEP_REM, VariableType.SLEEP_AWAKE,
                    VariableType.SLEEP_START, VariableType.SLEEP_END,
                    VariableType.SLEEP_DURATION, VariableType.SLEEP_MINUTES_ASLEEP,
                },
            }

            for endpoint in ENDPOINTS:
                path = endpoint['endpoint_path']

                if variable_filter:
                    produces = ENDPOINT_VARIABLES.get(path, set())
                    if not (produces & variable_filter):
                        self.stdout.write(f'  ⏭️  {path}: no solicitado, saltando')
                        continue

                url = f"{API_BASE}/{path}/dataPoints"

                for range_start, range_end in date_ranges:
                    base_params = {}
                    if range_start is None:
                        if path in ('steps', 'distance'):
                            field = f"{endpoint['data_key']}.interval.civil_start_time"
                            base_params['filter'] = f'{field} >= "{since_date}"'
                        elif path == 'heart-rate':
                            base_params['filter'] = f'heart_rate.sample_time.physical_time >= "{since_ts}"'
                        elif path == 'sleep':
                            base_params['filter'] = f'sleep.interval.end_time >= "{since_ts}"'
                        elif path == 'daily-resting-heart-rate':
                            base_params['filter'] = f'daily_resting_heart_rate.date >= "{since_date}"'
                        elif path == 'daily-heart-rate-variability':
                            base_params['filter'] = f'daily_heart_rate_variability.date >= "{since_date}"'
                        elif path == 'respiratory-rate-sleep-summary':
                            base_params['filter'] = f'respiratory_rate_sleep_summary.sample_time.physical_time >= "{since_ts}"'
                    else:
                        end_exclusive = range_end + timedelta(days=1)
                        if path in ('steps', 'distance'):
                            field = f"{endpoint['data_key']}.interval.civil_start_time"
                            base_params['filter'] = (
                                f'{field} >= "{range_start}" AND {field} < "{end_exclusive}"'
                            )
                        elif path == 'sleep':
                            field = 'sleep.interval.end_time'
                            local_tz = ZoneInfo('Europe/Madrid')
                            start_utc = datetime.combine(
                                range_start, datetime_time.min, tzinfo=local_tz
                            ).astimezone(dt_timezone.utc)
                            end_utc = datetime.combine(
                                end_exclusive + timedelta(days=1),
                                datetime_time.min,
                                tzinfo=local_tz,
                            ).astimezone(dt_timezone.utc)
                            start_value = start_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
                            end_value = end_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
                            base_params['filter'] = (
                                f'{field} >= "{start_value}" AND {field} < "{end_value}"'
                            )
                        elif path in ('daily-resting-heart-rate', 'daily-heart-rate-variability'):
                            field = (
                                'daily_resting_heart_rate.date'
                                if path == 'daily-resting-heart-rate'
                                else 'daily_heart_rate_variability.date'
                            )
                            base_params['filter'] = (
                                f'{field} >= "{range_start}" AND {field} < "{end_exclusive}"'
                            )
                        else:
                            field = (
                                'heart_rate.sample_time.physical_time'
                                if path == 'heart-rate'
                                else 'respiratory_rate_sleep_summary.sample_time.physical_time'
                            )
                            local_tz = ZoneInfo('Europe/Madrid')
                            start_utc = datetime.combine(
                                range_start, datetime_time.min, tzinfo=local_tz
                            ).astimezone(dt_timezone.utc)
                            end_utc = datetime.combine(
                                end_exclusive, datetime_time.min, tzinfo=local_tz
                            ).astimezone(dt_timezone.utc)
                            start_value = start_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
                            end_value = end_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
                            base_params['filter'] = (
                                f'{field} >= "{start_value}" AND {field} < "{end_value}"'
                            )

                    chunk_points = []
                    next_token = None
                    page = 0
                    chunk_failed = False
                    range_label = (
                        f'{range_start}..{range_end}' if range_start else f'últimos {days} días'
                    )

                    while True:
                        params = dict(base_params)
                        if next_token:
                            params['pageToken'] = next_token

                        response = None
                        request_error = None
                        for attempt in range(5):
                            try:
                                response = requests.get(
                                    url, headers=headers, params=params, timeout=30
                                )
                                request_error = None
                            except requests.RequestException as exc:
                                request_error = exc

                            retryable = request_error is not None or (
                                response is not None and response.status_code in {
                                    408, 429, 500, 502, 503, 504,
                                }
                            )
                            if not retryable or attempt == 4:
                                break

                            retry_after = (
                                response.headers.get('Retry-After') if response is not None else None
                            )
                            try:
                                delay = min(float(retry_after), 60) if retry_after else 2 ** attempt
                            except ValueError:
                                delay = 2 ** attempt
                            self.stdout.write(self.style.WARNING(
                                f'  ⚠️  {path} {range_label}: reintento {attempt + 1}/4 en {delay:g}s'
                            ))
                            sleep(delay)

                        if request_error is not None:
                            self.stdout.write(self.style.ERROR(
                                f'  ❌ {path} {range_label}: {request_error}'
                            ))
                            chunk_failed = True
                            break

                        if response.status_code != 200:
                            self.stdout.write(self.style.ERROR(
                                f'  ❌ {path} {range_label}: HTTP {response.status_code} — {response.text[:120]}'
                            ))
                            chunk_failed = True
                            break

                        data = response.json()
                        chunk_points.extend(data.get('dataPoints', []))
                        page += 1
                        if page % 250 == 0:
                            self.stdout.write(
                                f'  {path} {range_label}: {page} páginas, '
                                f'{len(chunk_points)} puntos descargados'
                            )
                        next_token = data.get('nextPageToken')
                        if not next_token:
                            break

                    if chunk_failed:
                        endpoint_failed = True
                        self.stdout.write(self.style.WARNING(
                            f'  ⚠️  {path} {range_label}: tramo omitido; se puede reintentar'
                        ))
                    else:
                        if path == 'sleep' and range_start is not None:
                            chunk_points = self._sleep_points_for_range(
                                chunk_points, range_start, range_end
                            )
                        saved, hr_saved = self._save_points(
                            chunk_points, endpoint, assignment, variable_filter, now
                        )
                        total_saved += saved + hr_saved
                        self.stdout.write(self.style.SUCCESS(
                            f'  ✅ {path} {range_label}: {len(chunk_points)} puntos '
                            f'en {page} páginas, {saved + hr_saved} registros guardados'
                        ))

            SyncLog.objects.create(
                google_account=account,
                result='PARTIAL_ERROR' if endpoint_failed else 'SUCCESS',
                downloaded_records=total_saved,
            )
            self.stdout.write(self.style.SUCCESS(f'Total guardado para {account.email}: {total_saved}\n'))
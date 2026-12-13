"""Watchdog for independent uptime-guard execution freshness.

Detects when Cloudflare Worker cron, GITHUB_DISPATCH_TOKEN, or GitHub Actions
stops completing monitor runs. Alerts once per confirmed stoppage via Telegram
and email; clears silently once fresh runs resume. Never commits when healthy
and idle.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

import monitor
from notifications import moscow_time

MAX_SILENCE_SECONDS = 1500  # 25 minutes (5 missed 5-minute Cloudflare ticks)


def format_silence_notice(last_completed: str | None, checked_at: str, *,
                          max_minutes: int, test: bool = False) -> str:
    title = '🔴 Резервный мониторинг не завершал проверки'
    body = [
        f'От независимого мониторинга uptime-guard нет завершённых проверок дольше {max_minutes} мин.',
        'Последний отчёт: ' + (moscow_time(last_completed) if last_completed else 'нет данных') + '.',
        'Результат проверки: ' + moscow_time(checked_at) + '.',
    ]
    action = (
        'Проверить расписание Cloudflare Worker, '
        'срок GITHUB_DISPATCH_TOKEN и GitHub Actions (Independent uptime).'
    )
    if test:
        title = '[ТЕСТ] ' + title
        body.append('Это тест контроля остановки мониторинга; реальные сайты и проверки не отключались.')
        action = 'Ничего делать не нужно.'
    return '\n'.join([title, '', *body, '', 'Действие: ' + action])


def check_freshness(completed_at: str | None, now: datetime, *,
                    max_silence_seconds: int = MAX_SILENCE_SECONDS) -> tuple[bool, float | None]:
    if not completed_at or not isinstance(completed_at, str):
        return False, None
    try:
        parsed = datetime.fromisoformat(completed_at.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return False, None
    except ValueError:
        return False, None
    age = (now - parsed).total_seconds()
    return age <= max_silence_seconds, age


def deliver_channel(channel: str, text: str, *, mode: str, fault: str) -> bool:
    previous_mode = os.environ.get('MONITOR_MODE')
    previous_fault = os.environ.get('MONITOR_TEST_DELIVERY_FAULT')
    try:
        os.environ['MONITOR_MODE'] = 'test-down' if mode != 'check' else 'check'
        os.environ['MONITOR_TEST_DELIVERY_FAULT'] = fault if mode != 'check' else 'none'
        return monitor.deliver(channel, text)
    finally:
        if previous_mode is None:
            os.environ.pop('MONITOR_MODE', None)
        else:
            os.environ['MONITOR_MODE'] = previous_mode
        if previous_fault is None:
            os.environ.pop('MONITOR_TEST_DELIVERY_FAULT', None)
        else:
            os.environ['MONITOR_TEST_DELIVERY_FAULT'] = previous_fault


def run() -> int:
    monitor.DEADLINE = time.monotonic() + 90
    mode = os.environ.get('WATCHDOG_MODE', 'check')
    if mode not in {'check', 'test-stale', 'test-clear'}:
        raise ValueError('invalid watchdog mode')
    fault = os.environ.get('WATCHDOG_TEST_DELIVERY_FAULT', 'none')
    if fault not in {'none', 'email', 'all'} or (mode == 'check' and fault != 'none'):
        raise ValueError('delivery faults require a synthetic watchdog run')
    max_silence = int(os.environ.get('WATCHDOG_MAX_SILENCE_SECONDS', str(MAX_SILENCE_SECONDS)))
    test = mode != 'check'

    now = datetime.now(timezone.utc)
    at = now.isoformat()
    if mode == 'check':
        main_state = monitor.Store(filename='state.json').load(bootstrap=False)
        last_completed = main_state.get('completed_at')
        fresh, age = check_freshness(last_completed, now, max_silence_seconds=max_silence)
    elif mode == 'test-stale':
        last_completed = '2026-10-12T00:00:00+00:00'
        fresh, age = False, float(max_silence + 300)
    else:
        last_completed = at
        fresh, age = True, 0.0

    wd_file = 'test-watchdog-state.json' if test else 'watchdog-state.json'
    wd_store = monitor.Store(filename=wd_file)
    wd_state = wd_store.load(bootstrap=True)
    incident = wd_state['targets'].get('monitor-heartbeat', {})

    if fresh:
        if not incident:
            print('heartbeat fresh', at, 'age', int(age or 0), 'no state write needed')
            return 0
        # Silent recovery: clear active watchdog incident without sending a recovery alert.
        wd_state['targets'] = {}
        wd_state['checks'] = {'monitor-heartbeat': 'ok'}
        wd_state['completed_at'] = at
        wd_state['status'] = 'ok'
        wd_state['delivery_ok'] = True
        wd_store.save(wd_state, message='Clear resolved monitor heartbeat watchdog state')
        print('heartbeat recovered silently', at, 'age', int(age or 0))
        return 0

    incident_id = last_completed or 'missing'
    if incident.get('id') != incident_id:
        incident = {
            'id': incident_id,
            'since': at,
            'accepted': [],
            'pending': [{
                'kind': 'alert',
                'id': incident_id,
                'at': at,
                'channels': ['telegram', 'email'],
                'reason': f'monitor silent ({int(age) if age is not None else "unknown"}s)',
            }],
        }
    else:
        incident = {
            'id': incident['id'],
            'since': incident.get('since', at),
            'accepted': list(incident.get('accepted', [])),
            'pending': [dict(e, channels=list(e['channels'])) for e in incident.get('pending', [])],
            **({'last_send': incident['last_send']} if 'last_send' in incident else {}),
        }

    wd_state['targets'] = {'monitor-heartbeat': incident}
    wd_state['checks'] = {'monitor-heartbeat': f'stale:{int(age) if age is not None else "unknown"}s'}
    wd_state['completed_at'] = at
    wd_state['status'] = 'stale'

    pending = incident.get('pending', [])
    channels_to_send = [ch for event in pending for ch in list(event['channels'])]
    if not channels_to_send:
        print('heartbeat still stale', at, 'already alerted for', incident_id)
        return 0

    wd_state['delivery_ok'] = False
    wd_store.save(wd_state, message='Record pending monitor heartbeat alert')
    text = format_silence_notice(
        last_completed, at, max_minutes=max(1, max_silence // 60), test=test
    )
    for event in list(incident['pending']):
        for channel in list(event['channels']):
            if deliver_channel(channel, text, mode=mode, fault=fault):
                event['channels'].remove(channel)
                incident['last_send'] = at
                if channel not in incident['accepted']:
                    incident['accepted'].append(channel)
                wd_store.save(wd_state, message='Record monitor heartbeat alert delivery')
    incident['pending'] = [event for event in incident['pending'] if event['channels']]
    wd_state['delivery_ok'] = not incident['pending']
    wd_store.save(wd_state, message='Record completed monitor heartbeat watchdog state')
    print('heartbeat alert processed', at, 'delivery_ok', wd_state['delivery_ok'])
    return 0 if wd_state['delivery_ok'] else 1


if __name__ == '__main__':
    try:
        raise SystemExit(run())
    except Exception as error:
        print('heartbeat watchdog did not complete:', monitor.reason(error))
        raise SystemExit(1) from None

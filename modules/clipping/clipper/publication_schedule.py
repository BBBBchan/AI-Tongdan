"""Shared, crash-safe permission gate for paced Bilibili submissions.

Only a scheduler issues permits. Every permit binds one job, account, pair of
media hashes and base metadata; the final outbound boundary consumes it once.
The JSON journal is private and all transitions use the same process lock.
"""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import time


class ScheduleError(ValueError):
    def __init__(self, code, *, next_due_at=None):
        self.code, self.next_due_at = code, next_due_at
        super().__init__('投稿调度限制：' + code)


class ScheduleWait(ScheduleError):
    pass


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


class PublicationSchedule:
    NAME = 'publication-schedule.json'
    RANDOM_FOUR = {'max_submissions_per_window': 4, 'spacing_seconds': 840,
                   'spacing_max_seconds': 960, 'distribution': 'uniform_random_interval'}
    IMMEDIATE_POLICY = {'max_submissions_per_window': None, 'spacing_seconds': 0,
                        'spacing_max_seconds': 0, 'distribution': 'immediate_after_review'}
    BACKFILL_SPREAD = {'max_submissions_per_window': None, 'spacing_seconds': 2100,
                       'spacing_max_seconds': 2820, 'distribution': 'uniform_random_interval'}
    DAILY_35 = {'max_submissions_per_day': 35, 'utc_offset_seconds': 28800,
                'counting': 'final_submission_attempts'}
    DAILY_30 = {'max_submissions_per_day': 30, 'utc_offset_seconds': 28800,
                'counting': 'final_submission_attempts'}
    def __init__(self, data_dir, clock=time.time):
        self.path = Path(data_dir) / self.NAME
        self.clock = clock

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(self.path.suffix + '.lock').open('a+') as handle:
            os.chmod(handle.name, 0o600)
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _read(self):
        try:
            value = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {'version': 1, 'enabled': False, 'phase': 'disabled'}
        except (OSError, ValueError):
            raise ScheduleError('schedule_unreadable') from None
        if (not isinstance(value, dict) or value.get('version') != 1
                or type(value.get('enabled')) is not bool):
            raise ScheduleError('schedule_invalid')
        if value['enabled'] and (value.get('phase') not in {'cooldown', 'probing', 'draining', 'uncertain'}
                or not isinstance(value.get('attempts'), list)
                or not isinstance(value.get('parameters'), dict)):
            raise ScheduleError('schedule_invalid')
        if value['enabled']:
            self._validate_state(value)
        return value

    @staticmethod
    def _finite(value):
        return type(value) in (int, float) and math.isfinite(value)

    def _validate_state(self, state):
        """A partial or damaged restart journal must never become due now."""
        parameters=state['parameters']
        if (not self._finite(parameters.get('requested_at'))
                or not self._finite(parameters.get('first_probe_at'))
                or parameters.get('cooldown_seconds') != 28800
                or parameters.get('minimum_score') != 88
                or parameters.get('rolling_window_seconds') != 3600
                or parameters.get('max_submissions_per_window') != 5
                or parameters.get('order') != 'newest_first'
                or abs(parameters['first_probe_at']-parameters['requested_at']-28800) > .01):
            raise ScheduleError('schedule_parameters_invalid')
        uid=self._uid(state.get('account_uid'))
        if state.get('request_sha256') != fingerprint({'parameters':parameters,'account_uid':uid}):
            raise ScheduleError('schedule_request_binding_changed')
        self._pacing(state)
        self._submission_scope(state)
        self._daily_policy(state)
        due=state.get('next_attempt_at')
        if state['phase']=='uncertain':
            if due is not None or not isinstance(state.get('inflight'),dict):
                raise ScheduleError('schedule_uncertain_state_invalid')
        elif not self._finite(due) or due < parameters['first_probe_at']:
            raise ScheduleError('schedule_deadline_invalid')
        if 'inflight' not in state or (state['inflight'] is not None and not isinstance(state['inflight'],dict)):
            raise ScheduleError('schedule_inflight_invalid')
        for row in state['attempts']:
            if (not isinstance(row,dict) or 'consumed_at' not in row
                    or row.get('status') not in {'submitting','submitted','published','failed','uncertain'}
                    or row['consumed_at'] is not None and (not self._finite(row['consumed_at'])
                        or row['consumed_at'] < parameters['first_probe_at'])):
                raise ScheduleError('schedule_attempt_history_invalid')
        current=state.get('inflight')
        if current:
            if (current.get('account_uid') != uid or current.get('kind') not in {'probe','drain'}
                    or current.get('status') not in {'reserved','enqueued','submitting','uncertain'}
                    or not self._finite(current.get('issued_at'))
                    or current['issued_at'] < parameters['first_probe_at']
                    or current.get('permit_sha256') != self._token(current.get('permit'))
                    or current.get('consumed_at') is not None and (not self._finite(current['consumed_at'])
                        or current['consumed_at'] < current['issued_at'])):
                raise ScheduleError('schedule_inflight_invalid')

    def _write(self, state):
        state['updated_at'] = self.clock()
        temporary = self.path.with_name(self.path.name + f'.{os.getpid()}.tmp')
        try:
            with temporary.open('w') as handle:
                os.chmod(temporary, 0o600)
                json.dump(state, handle, ensure_ascii=False, indent=2)
                handle.flush(); os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _uid(value):
        if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]*', str(value)):
            raise ScheduleError('invalid_schedule_account')
        return str(value)

    @classmethod
    def _binding(cls, job_id, account_uid, expected_media, metadata):
        if not isinstance(job_id, str) or not re.fullmatch(r'[a-f0-9]{16}', job_id):
            raise ScheduleError('invalid_schedule_job')
        if (not isinstance(expected_media, dict) or set(expected_media) != {'video_sha256', 'cover_sha256'}
                or any(not isinstance(v, str) or not re.fullmatch(r'[a-f0-9]{64}', v)
                       for v in expected_media.values())):
            raise ScheduleError('schedule_requires_reviewed_media')
        if not isinstance(metadata, dict) or not metadata:
            raise ScheduleError('schedule_requires_reviewed_metadata')
        return {'job_id': job_id, 'account_uid': cls._uid(account_uid),
                'expected_media': deepcopy(expected_media), 'metadata_sha256': fingerprint(metadata)}

    def initialize(self, request, account_uid=None):
        """Idempotently install the user's cooldown, never reset a running one."""
        parameters = {key: request.get(key) for key in ('requested_at', 'first_probe_at',
            'cooldown_seconds', 'minimum_score', 'rolling_window_seconds',
            'max_submissions_per_window', 'order')}
        for key in ('requested_at', 'first_probe_at'):
            value = parameters[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ScheduleError('invalid_schedule_request')
        if (parameters['cooldown_seconds'] != 28800 or parameters['minimum_score'] != 88
                or parameters['rolling_window_seconds'] != 3600
                or parameters['max_submissions_per_window'] != 5
                or parameters['order'] != 'newest_first'
                or abs(parameters['first_probe_at'] - parameters['requested_at'] - 28800) > .01):
            raise ScheduleError('invalid_schedule_request')
        uid = self._uid(account_uid if account_uid is not None else request.get('account_uid'))
        identity = fingerprint({'parameters': parameters, 'account_uid': uid})
        with self._locked():
            state = self._read()
            if state.get('enabled'):
                if state.get('request_sha256') != identity:
                    raise ScheduleError('different_schedule_already_active')
                return deepcopy(state)
            state = {'version': 1, 'enabled': True, 'phase': 'cooldown',
                'created_at': self.clock(), 'request_sha256': identity,
                'parameters': parameters, 'account_uid': uid,
                'next_attempt_at': parameters['first_probe_at'], 'inflight': None, 'attempts': [],
                'config': {'autostart_worker': (request.get('config') or {}).get('autostart_worker') is True}}
            self._write(state)
            return deepcopy(state)

    def active(self):
        with self._locked():
            return self._read().get('enabled') is True

    def set_worker_autostart(self, enabled):
        """Opt in under the journal lock, without altering cooldown/permits."""
        if type(enabled) is not bool:
            raise ScheduleError('invalid_autostart_setting')
        with self._locked():
            state=self._read()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            state.setdefault('config',{})['autostart_worker']=enabled
            self._write(state)
            return deepcopy(state)

    @staticmethod
    def _pacing(state):
        config = state.get('config', {})
        if not isinstance(config, dict):
            raise ScheduleError('schedule_pacing_invalid')
        if 'pacing_policy' not in config:
            if state.get('pacing_changes'):
                raise ScheduleError('schedule_pacing_invalid')
            return {'max_submissions_per_window': 5, 'spacing_seconds': 720,
                    'spacing_max_seconds': 720, 'distribution': 'fixed_interval'}
        policy = config['pacing_policy']
        if (not isinstance(policy, dict)
                or policy not in (PublicationSchedule.RANDOM_FOUR, PublicationSchedule.IMMEDIATE_POLICY, PublicationSchedule.BACKFILL_SPREAD)
                or any(type(policy.get(key)) is not int for key in
                       ('spacing_seconds', 'spacing_max_seconds'))
                or policy.get('max_submissions_per_window') is not None
                    and type(policy['max_submissions_per_window']) is not int):
            raise ScheduleError('schedule_pacing_invalid')
        return deepcopy(policy)

    @classmethod
    def _next_interval(cls, state):
        policy = cls._pacing(state)
        low, high = policy['spacing_seconds'], policy['spacing_max_seconds']
        return low if low == high else low + secrets.randbelow(high - low + 1)

    def configure_pacing(self, *, reason):
        """Apply the user's four/hour revision without resetting the cooldown.

        Keep the original request binding for restart idempotence. Randomness is
        sampled once per transition and persisted, never drawn by readers.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ScheduleError('schedule_pacing_reason_required')
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            if state.get('inflight'):
                raise ScheduleWait('submission_already_inflight')
            previous = self._pacing(state)
            if previous == self.RANDOM_FOUR:
                return deepcopy(state)
            now, previous_due = self.clock(), state['next_attempt_at']
            state.setdefault('config', {})['pacing_policy'] = deepcopy(self.RANDOM_FOUR)
            if state['phase'] == 'draining':
                consumed = [row['consumed_at'] for row in state['attempts']
                            if row.get('consumed_at') is not None]
                state['next_attempt_at'] = max(previous_due,
                    max([now] + consumed) + self._next_interval(state))
            state.setdefault('pacing_changes', []).append({'requested_at': now,
                'reason': reason, 'previous_policy': previous,
                'policy': deepcopy(self.RANDOM_FOUR),
                'previous_next_attempt_at': previous_due,
                'next_attempt_at': state['next_attempt_at']})
            self._write(state)
            return deepcopy(state)

    def configure_immediate_pacing(self, *, reason):
        """Remove hourly pacing while retaining cooldowns and all other gates.

        The revision is durable and audited separately from the original request
        binding. Only a completed-success interval may be released immediately;
        an initial or failed-attempt cooldown keeps its exact deadline.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ScheduleError('schedule_pacing_reason_required')
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            if state.get('inflight'):
                raise ScheduleWait('submission_already_inflight')
            previous = self._pacing(state)
            if previous == self.IMMEDIATE_POLICY:
                return deepcopy(state)
            now, previous_due = self.clock(), state['next_attempt_at']
            state.setdefault('config', {})['pacing_policy'] = deepcopy(self.IMMEDIATE_POLICY)
            if state['phase'] == 'draining':
                state['next_attempt_at'] = max(now, state['parameters']['first_probe_at'])
            state.setdefault('pacing_changes', []).append({'requested_at': now,
                'reason': reason, 'previous_policy': previous,
                'policy': deepcopy(self.IMMEDIATE_POLICY),
                'previous_next_attempt_at': previous_due,
                'next_attempt_at': state['next_attempt_at']})
            self._write(state)
            return deepcopy(state)

    @classmethod
    def _submission_scope(cls, state):
        config = state.get('config', {})
        if not isinstance(config, dict):
            raise ScheduleError('schedule_scope_invalid')
        if 'submission_scope' not in config:
            if state.get('submission_scope_changes'):
                raise ScheduleError('schedule_scope_invalid')
            return {'mode': 'reviewed_inventory', 'not_before': None,
                    'renew_after_failure': False}
        scope = config['submission_scope']
        if (not isinstance(scope, dict)
                or set(scope) != {'mode', 'not_before', 'renew_after_failure'}
                or scope.get('mode') != 'new_only'
                or scope.get('renew_after_failure') is not True
                or not cls._finite(scope.get('not_before'))
                or scope['not_before'] < state['parameters']['first_probe_at']):
            raise ScheduleError('schedule_scope_invalid')
        return deepcopy(scope)

    def configure_new_only(self, *, reason):
        """Keep old stock but admit only new material from the next recovery."""
        if not isinstance(reason, str) or not reason.strip():
            raise ScheduleError('schedule_scope_reason_required')
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            if state.get('inflight'):
                raise ScheduleWait('submission_already_inflight')
            previous = self._submission_scope(state)
            if previous['mode'] == 'new_only':
                return deepcopy(state)
            now = self.clock()
            cutoff = max(now, state['next_attempt_at']) if state['phase'] == 'cooldown' else now
            scope = {'mode': 'new_only', 'not_before': cutoff, 'renew_after_failure': True}
            state.setdefault('config', {})['submission_scope'] = scope
            state.setdefault('submission_scope_changes', []).append({
                'requested_at': now, 'reason': reason, 'previous_scope': previous,
                'scope': deepcopy(scope)})
            self._write(state)
            return deepcopy(state)

    @classmethod
    def _daily_policy(cls, state):
        config = state.get('config', {})
        if not isinstance(config, dict):
            raise ScheduleError('schedule_daily_limit_invalid')
        if 'daily_limit' not in config:
            if state.get('daily_limit_changes'):
                raise ScheduleError('schedule_daily_limit_invalid')
            return None
        policy = config['daily_limit']
        if (not isinstance(policy, dict) or policy not in (cls.DAILY_30, cls.DAILY_35)
                or any(type(policy.get(key)) is not int for key in
                       ('max_submissions_per_day', 'utc_offset_seconds'))):
            raise ScheduleError('schedule_daily_limit_invalid')
        return deepcopy(policy)

    @classmethod
    def _daily_usage(cls, state, now):
        policy = cls._daily_policy(state)
        if policy is None:
            return None
        start = math.floor((now + policy['utc_offset_seconds']) / 86400) * 86400 - policy['utc_offset_seconds']
        reset = start + 86400
        exemptions = state.get('authorized_quota_exemptions', [])
        if (not isinstance(exemptions, list) or any(
                not isinstance(item, dict) or not item.get('reason')
                or not isinstance(item.get('binding'), dict)
                or set(item['binding']) != {'job_id', 'account_uid', 'expected_media', 'metadata_sha256'}
                for item in exemptions)):
            raise ScheduleError('schedule_quota_exemptions_invalid')
        def exempt(row):
            return any(all(row.get(key) == value for key, value in item['binding'].items())
                       for item in exemptions)
        used = sum(row.get('consumed_at') is not None and start <= row['consumed_at'] < reset
                   and not exempt(row) for row in state['attempts'])
        limit = policy['max_submissions_per_day']
        bonus = state.get('config', {}).get('daily_bonus')
        if bonus is not None:
            if (not isinstance(bonus, dict) or set(bonus) != {'day_start', 'extra'}
                    or type(bonus.get('day_start')) is not int
                    or (bonus['day_start'] + policy['utc_offset_seconds']) % 86400 != 0
                    or type(bonus.get('extra')) is not int or bonus['extra'] != 10):
                raise ScheduleError('schedule_daily_bonus_invalid')
            if bonus['day_start'] == start:
                limit += bonus['extra']
        return {'day_start': start, 'next_reset_at': reset, 'used': used,
                'limit': limit, 'remaining': max(0, limit - used)}

    def configure_daily_limit(self, *, reason, max_submissions_per_day=30):
        """Configure an audited 30- or 35-attempt Beijing calendar-day limit."""
        if not isinstance(reason, str) or not reason.strip():
            raise ScheduleError('schedule_daily_limit_reason_required')
        if type(max_submissions_per_day) is not int or max_submissions_per_day not in (30, 35):
            raise ScheduleError('schedule_daily_limit_invalid')
        target = self.DAILY_35 if max_submissions_per_day == 35 else self.DAILY_30
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            if state.get('inflight'):
                raise ScheduleWait('submission_already_inflight')
            previous = self._daily_policy(state)
            if previous == target:
                return deepcopy(state)
            state.setdefault('config', {})['daily_limit'] = deepcopy(target)
            state.setdefault('daily_limit_changes', []).append({'requested_at': self.clock(),
                'reason': reason, 'previous_policy': previous, 'policy': deepcopy(target)})
            self._write(state)
            return deepcopy(state)

    def refresh_submission_scope(self):
        """Advance once for a failed-attempt or daily-quota recovery.

        The inventory worker owns this transition. Older API processes preserve
        the optional config while recording publication results, so deployment
        need not interrupt a live capture just to install this filter.
        """
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                return deepcopy(state)
            scope = self._submission_scope(state)
            cutoff, reason = scope['not_before'], None
            if scope['mode'] == 'new_only':
                if state['phase'] == 'cooldown' and state['next_attempt_at'] > cutoff:
                    cutoff, reason = state['next_attempt_at'], 'next_failed_submission_recovery'
                quota = self._daily_usage(state, self.clock())
                # An explicitly authorized early probe can finish recovery before
                # the old cooldown. Do not keep fencing out new live material
                # until that obsolete time, or relax a future daily-quota fence.
                if (state['phase'] == 'draining' and cutoff > self.clock()
                        and (not quota or quota['remaining'] > 0)):
                    for authorization in reversed(state.get('manual_probe_authorizations', [])):
                        if authorization.get('previous_next_attempt_at') != cutoff:
                            continue
                        successes = [row for row in state['attempts']
                            if row.get('status') in {'submitted', 'published'}
                            and row.get('result_at', 0) >= authorization.get('at', float('inf'))
                            and row.get('consumed_at') is not None]
                        if successes:
                            recovered_at = min(row['result_at'] for row in successes)
                            completions = [row['completed_at'] for row in state.get('priority_backlog_completions', [])
                                if recovered_at <= row.get('completed_at', 0) <= self.clock()]
                            cutoff = max([recovered_at] + completions)
                            reason = 'authorized_early_probe_recovery_completed'
                        break
                if quota and quota['used'] >= quota['limit'] and quota['next_reset_at'] > cutoff:
                    cutoff, reason = quota['next_reset_at'], 'next_daily_quota_recovery'
            if reason:
                previous = deepcopy(scope)
                scope['not_before'] = cutoff
                state['config']['submission_scope'] = scope
                state.setdefault('submission_scope_changes', []).append({
                    'requested_at': self.clock(), 'reason': reason,
                    'previous_scope': previous, 'scope': deepcopy(scope)})
                self._write(state)
            return deepcopy(state)

    def complete_priority_backlog(self, plan_id, completed_at):
        """Idempotently fence off stock produced during a priority batch."""
        if (not isinstance(plan_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', plan_id)
                or not self._finite(completed_at)):
            raise ScheduleError('priority_backlog_completion_invalid')
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            if state.get('inflight'):
                raise ScheduleWait('submission_already_inflight')
            if completed_at < state['parameters']['first_probe_at'] or completed_at > self.clock()+1:
                raise ScheduleError('priority_backlog_completion_invalid')
            previous_completions = state.get('priority_backlog_completions', [])
            if (not isinstance(previous_completions, list)
                    or any(not isinstance(row, dict) for row in previous_completions)):
                raise ScheduleError('priority_backlog_completion_invalid')
            if any(row.get('plan_id') == plan_id for row in previous_completions):
                return deepcopy(state)
            scope = self._submission_scope(state)
            if scope['mode'] != 'new_only':
                raise ScheduleError('priority_backlog_requires_new_only')
            previous_scope = deepcopy(scope)
            scope['not_before'] = max(scope['not_before'], completed_at)
            state['config']['submission_scope'] = scope
            state.setdefault('submission_scope_changes', []).append({
                'requested_at': self.clock(), 'reason': 'priority_backlog_completed',
                'plan_id': plan_id, 'previous_scope': previous_scope, 'scope': deepcopy(scope)})
            state.setdefault('priority_backlog_completions', []).append({
                'plan_id': plan_id, 'completed_at': completed_at, 'not_before': scope['not_before']})
            self._write(state)
            return deepcopy(state)

    @staticmethod
    def _due(state, now):
        if state['phase'] == 'uncertain':
            return None
        due = float(state['next_attempt_at'])
        consumed = sorted(float(row['consumed_at']) for row in state['attempts']
                          if row.get('consumed_at') is not None)
        policy = PublicationSchedule._pacing(state)
        if consumed:
            due = max(due, consumed[-1] + policy['spacing_seconds'])
            recent = [stamp for stamp in consumed if stamp > now - 3600]
            maximum = policy['max_submissions_per_window']
            if maximum is not None and len(recent) >= maximum:
                due = max(due, recent[-maximum] + 3600)
        quota = PublicationSchedule._daily_usage(state, now)
        if quota and quota['used'] >= quota['limit']:
            due = max(due, quota['next_reset_at'])
        return due

    def snapshot(self):
        with self._locked():
            state = self._read()
            state['next_due_at'] = (None if state.get('inflight') else self._due(state, self.clock())) \
                if state.get('enabled') else None
            state['daily_quota'] = self._daily_usage(state, self.clock()) if state.get('enabled') else None
            return deepcopy(state)

    def safe_summary(self):
        state = self.snapshot()
        if not state.get('enabled'):
            return {'enabled': False, 'phase': 'disabled', 'next_due_at': None}
        current = state.get('inflight') or {}
        policy = self._pacing(state)
        recent = [row for row in state['attempts'] if row.get('consumed_at') is not None
                  and row['consumed_at'] > self.clock()-3600]
        return {'enabled': True, 'phase': state['phase'], 'next_due_at': state['next_due_at'],
            'next_probe_at': state.get('next_attempt_at') if state['phase'] == 'cooldown' else None,
            'limits': {'cooldown_seconds': 28800, 'rolling_window_seconds': 3600, **policy},
            'submission_scope': self._submission_scope(state),
            'daily_quota': state.get('daily_quota'),
            'used_in_current_window': len(recent),
            'inflight': {key:current.get(key) for key in ('job_id','publication_id','status','kind')}
                if current else None}

    @staticmethod
    def _token(permit):
        if not isinstance(permit, str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,100}', permit):
            raise ScheduleError('schedule_permit_required')
        return hashlib.sha256(permit.encode()).hexdigest()

    def issue_permit(self, job_id, account_uid, expected_media, metadata):
        binding = self._binding(job_id, account_uid, expected_media, metadata)
        with self._locked():
            state = self._read(); now = self.clock()
            if not state.get('enabled'):
                raise ScheduleError('schedule_inactive')
            if binding['account_uid'] != state['account_uid']:
                raise ScheduleError('schedule_account_changed')
            if state['phase'] == 'uncertain':
                raise ScheduleError('submission_result_uncertain')
            if state.get('inflight'):
                raise ScheduleWait('submission_already_inflight')
            due = self._due(state, now)
            if due is None or now < due:
                raise ScheduleWait('submission_cooldown', next_due_at=due)
            token = secrets.token_urlsafe(32)
            state['inflight'] = {**binding, 'permit': token, 'permit_sha256': self._token(token),
                'kind': 'probe' if state['phase'] == 'cooldown' else 'drain',
                'issued_at': now, 'consumed_at': None, 'status': 'reserved', 'publication_id': None}
            self._write(state)
            return token

    def _validate(self, state, binding, permit, publication_id=None):
        current = state.get('inflight')
        if (not current or not secrets.compare_digest(current.get('permit_sha256', ''), self._token(permit))
                or any(current.get(key) != value for key, value in binding.items())):
            raise ScheduleError('schedule_permit_binding_mismatch')
        if current.get('consumed_at') is not None:
            raise ScheduleError('schedule_permit_already_consumed')
        if state['phase'] == 'uncertain':
            raise ScheduleError('submission_result_uncertain')
        if current.get('publication_id') and current['publication_id'] != publication_id:
            raise ScheduleError('schedule_publication_changed')
        due = self._due(state, self.clock())
        if due is None or self.clock() < due:
            raise ScheduleWait('submission_cooldown', next_due_at=due)
        return current

    def validate_permit(self, job_id, account_uid, expected_media, metadata, permit=None, publication_id=None):
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                return False
            self._validate(state, self._binding(job_id, account_uid, expected_media, metadata), permit, publication_id)
            return True

    def bind_publication(self, job_id, account_uid, expected_media, metadata, permit, publication_id):
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                return False
            current = self._validate(state, self._binding(job_id, account_uid, expected_media, metadata), permit, publication_id)
            current.update(publication_id=publication_id, status='enqueued')
            self._write(state)
            return True

    def consume_permit(self, job_id, account_uid, expected_media, metadata, permit=None, publication_id=None):
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                return False
            current = self._validate(state, self._binding(job_id, account_uid, expected_media, metadata), permit, publication_id)
            now = self.clock()
            current.update(publication_id=publication_id, consumed_at=now, status='submitting')
            state['attempts'].append({key: deepcopy(current[key]) for key in
                ('job_id', 'account_uid', 'expected_media', 'metadata_sha256', 'permit_sha256',
                 'kind', 'publication_id', 'consumed_at', 'status')})
            state['attempts'] = state['attempts'][-500:]
            state['phase'] = 'probing' if current['kind'] == 'probe' else 'draining'
            self._write(state)
            return True

    def record_result(self, job_id, permit, status, platform_code=None, publication_id=None):
        if status not in {'submitted', 'published', 'failed', 'uncertain'}:
            raise ScheduleError('invalid_schedule_result')
        digest = self._token(permit)
        with self._locked():
            state = self._read()
            if not state.get('enabled'):
                return deepcopy(state)
            current = state.get('inflight')
            previous = next((row for row in reversed(state['attempts'])
                             if row.get('permit_sha256') == digest and row.get('job_id') == job_id), None)
            if not current or current.get('permit_sha256') != digest:
                if previous and previous.get('status') in {'submitted', 'published', 'failed'}:
                    return deepcopy(state)  # Reconciliation must not reset the cooldown.
                raise ScheduleError('schedule_result_unknown_permit')
            if (current['job_id'] != job_id or publication_id and current.get('publication_id')
                    and publication_id != current['publication_id']):
                raise ScheduleError('schedule_result_identity_changed')
            if status in {'submitted', 'published'} and current.get('consumed_at') is None:
                raise ScheduleError('schedule_success_without_submission')
            now = self.clock()
            result = {'status': status, 'result_at': now, 'platform_code': platform_code}
            if previous: previous.update(result)
            else:
                state['attempts'].append({**{k:deepcopy(v) for k,v in current.items() if k != 'permit'}, **result})
                state['attempts'] = state['attempts'][-500:]
            if status == 'uncertain':
                current.update(result)
                state.update(phase='uncertain', next_attempt_at=None)
            elif status == 'failed':
                state.update(phase='cooldown', next_attempt_at=now+28800, inflight=None)
            else:
                base = (max(now, current['consumed_at'])
                        if self._pacing(state)['distribution'] == 'uniform_random_interval'
                        else current['consumed_at'])
                state.update(phase='draining', next_attempt_at=base+self._next_interval(state), inflight=None)
            self._write(state)
            return deepcopy(state)

from copy import deepcopy
import pytest
from clipper.publication_schedule import PublicationSchedule, ScheduleError

def test_only_exact_authorized_media_is_exempt():
    binding = dict(job_id='a'*16, account_uid=123, expected_media={'video_sha256':'b'*64,'cover_sha256':'c'*64}, metadata_sha256='d'*64)
    state = {'config': {'daily_limit': PublicationSchedule.DAILY_30}, 'attempts':[{**binding,'consumed_at':100000}], 'authorized_quota_exemptions':[{'reason':'explicit user backfill request','binding':binding}]}
    assert PublicationSchedule._daily_usage(state,100001)['used'] == 0
    for key in binding:
        changed=deepcopy(state)
        changed['attempts'][0][key]='changed'
        assert PublicationSchedule._daily_usage(changed,100001)['used'] == 1
    state['attempts'].append({'job_id':'e'*16,'consumed_at':100000})
    assert PublicationSchedule._daily_usage(state,100001)['used'] == 1
    assert PublicationSchedule._daily_usage(state,100001)['limit'] == 30

def test_invalid_exemptions_fail_closed():
    with pytest.raises(ScheduleError):
        PublicationSchedule._daily_usage({'config':{'daily_limit':PublicationSchedule.DAILY_30},'attempts':[],'authorized_quota_exemptions':[{'reason':'x','binding':{}}]},100001)

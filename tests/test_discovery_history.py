import datetime as dt
import io
import urllib.error
import pytest
from conftest import Response
from rentalsourcing.discovery_history import history
from rentalsourcing.sync_runtime import request_json, SyncFailure


def test_history_distinguishes_zero_from_stale_and_expired(store):
    now=dt.datetime(2026,12,22,13,tzinfo=dt.timezone.utc)
    times=dict(started_at='2026-12-22T06:00:08Z',finished_at='2026-12-22T06:05:00Z')
    for day in ('21','22'):
        slot='2026-12-'+day+':morning'
        store.save_setting('discovery_run:'+slot,dict(times,state='success'))
        store.save_setting('multi-discovery:'+slot,dict(times,delivery_totals={'synced':0},
            requests_consumed=1,fresh_request_made=True,received_this_run=0,
            pages=[dict(records=0,requests=1,fetched_at='2026-12-22T06:02:00Z')]))
    for index in range(2):
        store.save_setting('listing_observation:'+str(index),dict(source_id='only',
            observed_at='2026-12-21T23:00:00Z',disposition='rejected_hard_criterion',
            reasons=['excluded_zip'],raw_listing_status='Price Drop'))
    ledger=history(store,now)
    assert len(ledger['windows'])==27 and ledger['missing_or_stale']==26
    assert ledger['windows'][-1]['fresh'] and ledger['windows'][-1]['processed']==0
    assert ledger['windows'][-3]['state']=='incomplete_or_stale'
    assert ledger['realscout']['2026-12-22']['identities']==1
    assert ledger['realscout']['2026-12-22']['reasons']=={'excluded_zip':1}
    assert ledger['provider_calls']==0


@pytest.mark.parametrize('name,path,allow',[('health_delivery','review-operations',True),
    ('health_roundtrip','review-operational-check',True),('property_sync','sync',False)])
def test_only_health_recovers_latched_d1_error(store, clock, name, path, allow):
    class Wire:
        calls=0
        def open(self, request,timeout):
            self.calls+=1
            if self.calls==1:
                raise urllib.error.HTTPError(request.full_url,400,'fault',{},
                    io.BytesIO(b'{"error":"D1_ERROR: unavailable"}'))
            return Response({'accepted':True})
    wire=Wire()
    def probe(minutes):
        return request_json(store,name,'same',('https://example.org/api/rentalsourcing/'+path,
            'x'*40,'fake'),b'{}',opener=wire,now=clock()+dt.timedelta(minutes=minutes),poll=True)
    for minute in (0,10):
        with pytest.raises(SyncFailure,match='destination_database'):probe(minute)
    assert wire.calls==1
    if allow:
        assert probe(16)['accepted'] and wire.calls==2
    else:
        with pytest.raises(SyncFailure):probe(16)
        assert wire.calls==1

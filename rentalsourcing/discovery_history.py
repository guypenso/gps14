"""Bounded persisted discovery evidence. No mailbox, providers or delivery replay."""
import datetime as dt
import json
from collections import Counter
from .schedule import ISRAEL


def _stamp(value):
    try:
        t = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return t if t.tzinfo else None
    except ValueError:
        return None


def _window(key, scheduled, run, page, now):
    observed = _stamp(page.get('started_at'))
    start, end = _stamp(run.get('started_at')), _stamp(run.get('finished_at'))
    valid = bool(start and end and observed and scheduled - dt.timedelta(minutes=5) <= start
                 < scheduled + dt.timedelta(hours=12) and start <= observed <= end <= now
                 and _stamp(page.get('finished_at')) and observed <= _stamp(page['finished_at']) <= end
                 and page.get('run_key', 'multi-discovery:'+key) == 'multi-discovery:'+key)
    if not valid:
        return {'slot':key,'state':'missing' if not run else 'incomplete_or_stale',
                'started':run.get('started_at'),'fresh':False}
    pages = page.get('pages') or []
    totals, ack = page.get('delivery_totals') or {}, page.get('penten_receipts') or {}
    free = page.get('free_source') or {}
    result = run.get('result') or {}
    calls = page.get('requests_consumed', 0)
    received = page.get('received_this_run')
    fresh = bool(page.get('fresh_request_made') and calls > 0 and pages and
                 all(type(p.get('records')) is int and p['records'] >= 0 for p in pages)
                 and sum(p['records'] for p in pages) == received
                 and any((p.get('requests') or 0)>0 and start <= (_stamp(p.get('fetched_at')) or scheduled-dt.timedelta(hours=1)) <= end for p in pages))
    expected = totals.get('synced')
    accepted = sum(ack.get(k,0) for k in ('inserted','updated','rejected'))
    covered = expected is not None and accepted >= expected and expected >= totals.get('new_pending',0)+totals.get('new_qualified',0)
    return dict(slot=key, started=run['started_at'], finished=run['finished_at'], state=run.get('state'),
                fresh=fresh, scan=page.get('discovery_state'), reason=page.get('budget_reason'),
                calls=calls, records=received, pages=len(pages), query_complete=page.get('discovery_complete'),
                processed=received if fresh and totals and not result.get('error') else None,
                existing=sum(p['existing_identities'] for p in pages) if pages and all('existing_identities' in p for p in pages) else None,
                overlaps=sum(p['duplicates'] for p in pages) if pages and all(type(p.get('duplicates')) is int for p in pages) else None,
                outcomes=totals, ack=ack, accounted=covered, mailbox=free.get('mailbox_checked'),
                public=free.get('public_inventory_state'), blocked=free.get('blocked'),
                alerts=free.get('messages_processed'), free_ack=free.get('penten_acknowledgments'),
                email=result.get('email_status'), error=(result.get('processing_outcome') or {}).get('state'))


def history(store, now, days=14):
    if not 1 <= days <= 14:
        raise ValueError('Invalid history range')
    today=now.astimezone(ISRAEL).date()
    first=today-dt.timedelta(days=days-1)
    slots={}
    for i in range(days):
        day=first+dt.timedelta(days=i)
        for suffix,hour in [('morning',8),('evening',20)]:
            scheduled=dt.datetime.combine(day,dt.time(hour),tzinfo=ISRAEL)
            if scheduled <= now:
                slots[f'{day}:{suffix}']=scheduled
    keys=[prefix+key for key in slots for prefix in ('discovery_run:', 'multi-discovery:')]
    saved={}
    if keys:
        # Cap each batch instead of reading the historical settings ledger.
        for i in range(0,len(keys),8):
            chunk=keys[i:i+8]
            for name,raw in store.execute('SELECT name,payload FROM settings WHERE name IN ('+','.join('?' for _ in chunk)+')',tuple(chunk)).fetchall():
                saved[name]=json.loads(raw)
    windows=[]
    cohort={}
    for key,scheduled in slots.items():
        page=saved.get('multi-discovery:'+key,{})
        w=_window(key,scheduled,saved.get('discovery_run:'+key,{}),page,now)
        windows.append(w)
        if w.get('fresh'):
            for identity in page.get('new_source_ids') or []:
                cohort.setdefault(identity,key)
    reasons={key:Counter() for key in slots}
    ids=list(cohort)
    for i in range(0,len(ids),150):
        part=ids[i:i+150]
        for identity,raw in store.execute("SELECT id,reasons FROM properties WHERE state='Rejected' AND id IN ("+','.join('?' for _ in part)+')',tuple(part)).fetchall():
            reasons[cohort[identity]].update(set(json.loads(raw)))
    for w in windows:
        if reasons[w['slot']]:
            w['current_rejection_reasons']=dict(reasons[w['slot']].most_common(25))
    reductions=Counter()
    lower=dt.datetime.combine(first,dt.time(),tzinfo=ISRAEL).astimezone(dt.timezone.utc).isoformat()
    for (stamp,) in store.execute('SELECT observed_at FROM price_history WHERE reduced=1 AND observed_at>=?',(lower,)).fetchall():
        at=_stamp(stamp)
        if at and at<=now:reductions[at.astimezone(ISRAEL).date().isoformat()]+=1
    # Filter in SQL. Return counts only, never message identifiers or email contents.
    def field(name):
        return f"payload::jsonb->>'{name}'" if store.pg else f"json_extract(payload,'$.{name}')"
    cols=','.join(field(k) for k in ('observed_at','source_id','disposition','reasons','raw_listing_status'))
    alerts={}
    rows=store.execute(f"SELECT {cols} FROM settings WHERE name LIKE ? AND {field('observed_at')}>=?",('listing_observation:%',lower))
    for stamp,identity,state,why,status in rows:
        at=_stamp(stamp)
        if not at or at>now:continue
        day=at.astimezone(ISRAEL).date().isoformat()
        group=alerts.setdefault(day,dict(records=0,ids=set(),outcomes=Counter(),reasons=Counter(),price_drops=set()))
        group['records']+=1
        if str(status).lower()=='price drop':group['price_drops'].add(identity)
        if identity in group['ids']:continue
        group['ids'].add(identity)
        group['outcomes'][state or 'unclassified']+=1
        if state=='rejected_hard_criterion':group['reasons'].update(set(json.loads(why or '[]')))
    for a in alerts.values():
        a['identities']=len(a.pop('ids'))
        a['price_drops']=len(a['price_drops'])
    return dict(as_of=now.isoformat(),windows=windows,price_reductions=dict(reductions),realscout=alerts,
                missing_or_stale=sum(w['state'] in {'missing','incomplete_or_stale'} for w in windows),
                provider_calls=0,market_completeness='not_verified')

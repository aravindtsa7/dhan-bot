"""Resumable Dhan historical data lake. No orders; secrets never logged.

Run: .venv/Scripts/python.exe -u step2_build_data_lake.py
End date is exclusive; defaults to today IST, excluding the current session.
"""
import argparse
import calendar
import contextlib
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv, set_key
import pyotp
from step1_health_check import error_code, unwrap, new_access_token, AUTH_CODES, CheckError
from quant_lake import (QuantDataLake, summary, ROOT, IST, ROLLING_OPTION_OFFSETS,
                        rolling_moneyness, uncovered_date_ranges)

FIELDS=['open','high','low','close','volume','oi','iv','spot','strike']


def rolling_option_specs(meta, offsets=ROLLING_OPTION_OFFSETS):
    exchange = 'NSE_FNO' if meta['instrument'] == 'NIFTY' else 'BSE_FNO'
    sid = meta['security_id']
    for side in ('CE', 'PE'):
        for offset in offsets:
            strike = rolling_moneyness(offset)
            opt = dict(meta, instrument=f"{meta['instrument']}_{side}_{strike}_WEEK1", option_type=side,
                       moneyness=strike, expiry_flag='WEEK', expiry_code=1, underlying_security_id=sid,
                       underlying_exchange_segment='IDX_I', exchange_segment=exchange, instrument_type='OPTIDX')
            payload = dict(securityId=int(sid), exchangeSegment=exchange, instrument='OPTIDX', interval=1,
                           expiryFlag='WEEK', expiryCode=1, strike=strike,
                           drvOptionType='CALL' if side == 'CE' else 'PUT', requiredData=FIELDS)
            yield dict(dataset='options_rolling_1m', meta=opt, endpoint='/charts/rollingoption', payload=payload)


MASTER_URL='https://images.dhan.co/api-data/api-scrip-master-detailed.csv'
ENV_FILE=Path(__file__).with_name('.env')


def provider_message(body,*,secrets=()):
    """Allow only error description fields, never payloads/headers or credentials."""
    messages=[]
    def collect(value,depth=0):
        if not isinstance(value,dict) or depth>3:return
        for key in ('errorMessage','error_message','message','remarks'):
            item=value.get(key)
            if isinstance(item,str):messages.append(item)
        for key in ('data','remarks'):collect(value.get(key),depth+1)
    collect(body)
    message=' | '.join(dict.fromkeys(messages))
    for value in secrets:
        if isinstance(value,str) and value:message=message.replace(value,'[redacted]')
    # API initialization has already loaded .env. Also sanitize mocked records at
    # the sync boundary; a response may echo a submitted identifier or token.
    for key,value in os.environ.items():
        if value and (key.startswith('DHAN_') or any(k in key.upper() for k in ('TOKEN','PASSWORD','SECRET','API_KEY'))):
            message=message.replace(value,'[redacted]')
    message=re.sub(r'https?://\S+','[URL redacted]',message,flags=re.I)
    message=re.sub(r'(?i)(?:bearer\s+\S+|(?:access[-_ ]?token|client[-_ ]?id|pin|totp|password|secret)\s*[=:]\s*[^\s,;]+)','[credential redacted]',message)
    message=re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?','[token redacted]',message)
    return ' '.join(message.split())[:500]


def provider_error(code,body,headers,detail=None):
    error=CheckError(code,detail)
    msg=provider_message(body,secrets=(headers.get('access-token'),headers.get('client-id')))
    error.provider_message=msg or error.provider_message
    return error


def atomic_json(path, value):
    tmp=path.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        json.dump(value,f,indent=2,default=str);f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    return h.hexdigest()


@contextlib.contextmanager
def writer_lock(root, timeout=0.0):
    # OS-owned lock releases automatically even if the process crashes.
    p=Path(root)/'.writer.lock'
    with p.open('a+b') as f:
        deadline=time.monotonic()+max(0.0,float(timeout))
        while True:
            try:
                f.seek(0,2)
                if not f.tell():
                    f.write(b'0');f.flush()
                f.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic()>=deadline:
                    raise RuntimeError('Another lake writer is running') from None
                time.sleep(0.2)
        try:
            from quant_publication import recover_publication
            recover_publication(root,'lake')
            yield
        finally:
            f.seek(0)
            if os.name=='nt': msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(f,fcntl.LOCK_UN)


class API:
    def __init__(self):
        load_dotenv(ENV_FILE,override=True)
        logging.disable(logging.CRITICAL)
        self.session=requests.Session();self.last=0;self.retry_after=0;self.refreshes=0;self.calls=0
        self.rate_lock=threading.Lock()
        self.auth_lock=threading.Lock()
        self.session.headers.update({'access-token':os.getenv('DHAN_ACCESS_TOKEN',''),
                                     'client-id':os.getenv('DHAN_CLIENT_ID','')})

    def _post_once(self,endpoint,payload):
        auth_lock=getattr(self,'auth_lock',None) or threading.Lock()
        min_gap=0.55 if endpoint=='/charts/rollingoption' else 0.35
        for attempt in range(7):
            with self.rate_lock:
                earliest=max(self.last+min_gap,getattr(self,'retry_after',0))
                time.sleep(max(0,earliest-time.monotonic()))
                self.last=time.monotonic();self.calls+=1
            try:
                headers=dict(self.session.headers)
                post_fn=self.session.post if isinstance(getattr(self,'session',None),requests.Session) and not hasattr(requests.post,'assert_called') else requests.post
                r=post_fn('https://api.dhan.co/v2'+endpoint,headers=headers,json=payload,timeout=(10,60),allow_redirects=False)
                try: body=r.json()
                except ValueError: body={}
                code=error_code(body,'')
                if code in AUTH_CODES or code=='806' or r.status_code in (401,403):
                    with auth_lock:
                        load_dotenv(ENV_FILE,override=True)
                        if headers.get('access-token')!=self.session.headers.get('access-token'):continue
                        disk_token=(os.getenv('DHAN_ACCESS_TOKEN') or '').strip()
                        client_id=(os.getenv('DHAN_CLIENT_ID') or self.session.headers.get('client-id') or '').strip()
                        if client_id:self.session.headers['client-id']=client_id
                        if disk_token and disk_token!=headers.get('access-token'):
                            self.session.headers['access-token']=disk_token
                            continue
                        pin=(os.getenv('DHAN_PIN') or '').strip()
                        secret=(os.getenv('DHAN_TOTP_SECRET') or '').strip()
                        refreshes=getattr(self,'refreshes',0)
                        if refreshes<1 and client_id and pin and secret:
                            try:
                                token=new_access_token(client_id,pin,pyotp.TOTP(secret))
                            except CheckError as exc:
                                raise provider_error(exc.code or 'AUTH',body,headers,getattr(exc,'detail',None) or 'Token auto-refresh failed; check DHAN_PIN and DHAN_TOTP_SECRET') from None
                            self.session.headers['access-token']=token
                            os.environ['DHAN_ACCESS_TOKEN']=token
                            set_key(str(ENV_FILE),'DHAN_ACCESS_TOKEN',token)
                            self.refreshes=refreshes+1
                            continue
                        if code=='806':
                            raise provider_error('806',body,headers)
                        detail='Authentication failed after token refresh' if refreshes>=1 else None
                        raise provider_error(code or f'HTTP-{r.status_code}',body,headers,detail)
                if r.status_code==429 or r.status_code>=500 or code in ('DH-904','DH-908','DH-909','800','805'):
                    try: retry=float(r.headers.get('Retry-After','0'))
                    except ValueError: retry=0
                    delay=min(60,max(retry,2**attempt+random.random()))
                    if r.status_code==429 or code=='DH-904':
                        with self.rate_lock:
                            self.retry_after=max(getattr(self,'retry_after',0),time.monotonic()+delay)
                    if attempt==6: raise provider_error(code or f'HTTP-{r.status_code}',body,headers)
                    print(f'  retry {attempt+1}/6 after {delay:.1f}s ({code or r.status_code})',flush=True)
                    time.sleep(delay);continue
                if not r.ok: raise provider_error(code or f'HTTP-{r.status_code}',body,headers)
                try:return unwrap(body)
                except CheckError as exc:
                    raise provider_error(exc.code,body,headers) from None
            except (requests.Timeout,requests.ConnectionError):
                if attempt==6: raise CheckError('NETWORK') from None
                time.sleep(min(60,2**attempt+random.random()))
        raise CheckError('RETRIES','Retry budget exhausted')

    def post(self,endpoint,payload):
        try:
            return self._post_once(endpoint,payload)
        except CheckError as exc:
            if endpoint=='/charts/rollingoption' and exc.code=='DH-905' and isinstance(payload,dict) and 'fromDate' in payload and 'toDate' in payload:
                return self._rolling_daily_fallback(endpoint,payload,exc)
            raise

    def _rolling_daily_fallback(self,endpoint,payload,original_exc):
        try:
            lo=date.fromisoformat(str(payload['fromDate']))
            hi=date.fromisoformat(str(payload['toDate']))
        except ValueError:
            raise original_exc
        if (hi-lo).days<=1:
            raise original_exc
        cols=('timestamp',*FIELDS)
        merged={'ce':{c:[] for c in cols},'pe':{c:[] for c in cols}}
        succeeded=0;consecutive_905=0;day=lo
        while day<hi:
            if day.weekday()<5 or day==date(2025,2,1):
                try:
                    sub=self._post_once(endpoint,dict(payload,fromDate=str(day),toDate=str(day+timedelta(days=1))))
                except CheckError as sub_exc:
                    if sub_exc.code in ('DH-905','DH-907'):
                        consecutive_905+=int(sub_exc.code=='DH-905')
                        if succeeded==0 and consecutive_905>=2:
                            raise original_exc
                        day+=timedelta(days=1);continue
                    raise
                if isinstance(sub,dict):
                    succeeded+=1;consecutive_905=0
                    for side in ('ce','pe'):
                        side_data=sub.get(side)
                        if not isinstance(side_data,dict) or not isinstance(side_data.get('timestamp'),list):
                            continue
                        stamps=pd.to_datetime(side_data['timestamp'],unit='s',utc=True).tz_convert(IST)
                        keep=[idx for idx,dt in enumerate(stamps.date) if dt==day]
                        for k in list(merged[side]):
                            if isinstance(side_data.get(k),list) and len(side_data[k])==len(side_data['timestamp']):
                                merged[side][k].extend(side_data[k][idx] for idx in keep)
            day+=timedelta(days=1)
        if succeeded==0:
            raise original_exc
        return merged


def windows(start,end):
    # Stable boundaries permit extension of a partial tail without overlap.
    cursor=date(2025,1,1)
    while cursor<end:
        stop=min(cursor+timedelta(days=28),end)
        if stop>start: yield max(cursor,start),stop
        cursor+=timedelta(days=28)


def buffered_window(start,end):
    """Storage end is exclusive. Expand backwards, never beyond that end.

    Avoid narrow chart queries without requesting an unfinished future day.
    Rolling requests are split into <=7 stored days; buffered queries stay <=8.
    """
    return min(start-timedelta(days=1),end-timedelta(days=7)),end


def fetch_candles(api,endpoint,payload,meta,start,end,*,query_log=None):
    parts=[];requests_made=query_log if query_log is not None else [];a=start
    while a<end:
        b=min(a+timedelta(days=7 if meta.get('option_type') else 28),end)
        lo,hi=buffered_window(a,b)
        # Record attempted windows before calling the provider, including failures.
        requests_made.append(dict(fromDate=str(lo),toDate=str(hi),end_exclusive=True))
        response=api.post(endpoint,dict(payload,fromDate=str(lo),toDate=str(hi)))
        if meta.get('option_type'):
            response=response.get(meta['option_type'].lower())
        if not isinstance(response,dict) or 'timestamp' not in response:
            raise ValueError('Missing candle response')
        f=pd.DataFrame(response)
        stamps=pd.to_datetime(f.timestamp,unit='s',utc=True).dt.tz_convert(IST)
        parts.append(f[(stamps.dt.date>=a)&(stamps.dt.date<b)])
        a=b
    return pd.concat(parts,ignore_index=True).to_dict(orient='list'),requests_made


def normalize(data,meta,start,end,daily=False):
    if not isinstance(data,dict) or not isinstance(data.get('timestamp'),list):
        raise ValueError('Missing timestamp array')
    n=len(data['timestamp'])
    if not n: return pd.DataFrame(),{'received':0}
    columns=['timestamp','open','high','low','close','volume']
    if meta.get('option_type'): columns+=['oi','iv','spot','strike']
    elif 'open_interest' in data: data=dict(data,oi=data['open_interest']);columns+=['oi']
    elif 'oi' in data: columns+=['oi']
    if any(not isinstance(data.get(c),list) or len(data[c])!=n for c in columns):
        raise ValueError('Unequal/missing required arrays')
    df=pd.DataFrame({c:data[c] for c in columns})
    for c in columns: df[c]=pd.to_numeric(df[c],errors='coerce')
    if not np.isfinite(df.to_numpy(dtype=float)).all(): raise ValueError('Nonfinite/null numeric values')
    df['timestamp']=pd.to_datetime(df.timestamp,unit='s',utc=True).dt.tz_convert(IST)
    exact=int(df.duplicated().sum());df=df.drop_duplicates()
    # The stream fixes the underlying, expiry selection and option side. The
    # numeric strike distinguishes contracts even within the same minute.
    identity=['timestamp','strike'] if meta.get('option_type') else ['timestamp']
    conflicting=df.duplicated(subset=identity,keep=False)
    conflicts=df[conflicting].assign(rejection_reason='conflicting_duplicate_timestamp')
    df=df[~conflicting].copy()
    df=df.sort_values(identity)
    inside=(df.timestamp.dt.date>=start)&(df.timestamp.dt.date<end)
    outside=int((~inside).sum());df=df[inside].copy()
    quality={'received':n,'exact_duplicates':exact,'outside_request':outside}
    quality['conflicting_duplicate_rows']=len(conflicts)
    quality['ambiguous_timestamps']=int(conflicts.timestamp.nunique())
    if not daily:
        minute=df.timestamp.dt.hour*60+df.timestamp.dt.minute
        if meta['exchange_segment']=='MCX_COMM':
            # MCX energy/metals close follows US DST (23:30 summer, 23:55 winter).
            dst=df.timestamp.dt.tz_convert('America/New_York').map(lambda x:bool(x.dst()))
            close=np.where(dst,23*60+30,23*60+55);opening=9*60
        else: close=15*60+30;opening=9*60+15
        good=minute.ge(opening)&minute.le(close)&df.timestamp.dt.second.eq(0)
        quality['outside_market_hours']=int((~good).sum())
        rejected=pd.concat([conflicts,df[~good].assign(rejection_reason='outside_market_hours')],ignore_index=True)
        df=df[good].copy()
    else: rejected=conflicts
    from quant_candle_rules import invalid_candles
    invalid=invalid_candles(df,option_prices=bool(meta.get('option_type')))
    quality['invalid_ohlcv']=int(invalid.sum())
    rejected=pd.concat([rejected,
                        df[invalid].assign(rejection_reason='invalid_ohlcv')],ignore_index=True)
    df=df[~invalid].copy()
    for k,v in meta.items(): df[k]=v
    if not daily:
        from quant_repairs import recover_negative
        df,repairs=recover_negative(df,rejected)
        if repairs:quality['repairs']=repairs
    if not daily:
        gaps=df.groupby(df.timestamp.dt.date).timestamp.diff().dt.total_seconds().dropna()
        quality['missing_internal_minutes']=int(((gaps/60-1).clip(lower=0)).sum())
    quality['stored']=len(df)
    return df,(quality,rejected)


class Builder:
    def __init__(self,root,start,end):
        from quant_publication import assert_publication_ready
        assert_publication_ready(root)
        self.root=root;self.start=start;self.end=end;self.api=API();self.failures=0;self.skipped=0
        self.path=root/'ingestion_manifest.json'
        self.manifest_lock=threading.Lock()
        self.manifest=json.loads(self.path.read_text()) if self.path.exists() else {'schema_version':1,'chunks':{}}
        if self.manifest.get('requested_start',str(start)) != str(start):
            raise ValueError('Use the original start date for this lake, or select a new --root')
        self.manifest.update(requested_start=str(start),requested_end_exclusive=str(end))

    def chunk(self,dataset,meta,start,end,endpoint,payload):
        from quant_publication import assert_publication_ready, publish_files
        # Other option workers may currently be committing another partition;
        # wait for the in-process publisher before testing the durable barrier.
        with self.manifest_lock:
            assert_publication_ready(self.root)
        expiry_end=pd.Timestamp(meta['contract_expiry']).date()+timedelta(days=1) if meta.get('contract_expiry') else None
        after_expiry=expiry_end is not None and start>=expiry_end
        if expiry_end and not after_expiry:
            end=min(end,expiry_end)
            payload=dict(payload,fromDate=str(start),toDate=str(end))
        key=f"{dataset}/{meta['instrument']}/{start}"
        entry=self.manifest['chunks'].get(key,{})
        target=self.root/key;target=target.with_suffix('.parquet')
        if entry.get('end')==str(end):
            if entry.get('status')=='complete' and target.exists() and digest(target)==entry.get('sha256'):
                self.skipped+=1;return entry
            # Empty responses are not proof that a historical period was traded.
            if entry.get('status') in ('empty','unavailable') and time.time()-entry.get('checked_epoch',0)<86400:
                self.skipped+=1;return entry
        record=dict(dataset=dataset,instrument=meta['instrument'],start=str(start),end=str(end),
                    endpoint=endpoint,payload=payload,status='pending',checked_epoch=time.time())
        files={}
        try:
            if after_expiry:raise CheckError('CONTRACT_EXPIRED')
            if dataset!='daily':
                record['query_windows']=[]
                data,queries=fetch_candles(self.api,endpoint,payload,meta,start,end,query_log=record['query_windows'])
                record['request_window_days']=7 if meta.get('option_type') else 28
            else:
                data=self.api.post(endpoint,payload)
            df,q=normalize(data,meta,start,end,dataset=='daily')
            if isinstance(q,tuple): quality,rejected=q
            else: quality,rejected=q,pd.DataFrame()
            record['quality']=quality
            if quality.get('repairs'):record['repairs']=quality['repairs']
            if df.empty:
                record['status']='empty';record['rows']=0
            else:
                relative=target.relative_to(self.root).as_posix()
                files[relative]=df.to_parquet(index=False,compression='zstd')
                record.update(status='complete',path=relative,rows=len(df),
                              sha256=hashlib.sha256(files[relative]).hexdigest(),first=str(df.timestamp.min()),last=str(df.timestamp.max()))
            if not rejected.empty:
                reject=self.root/'quarantine'/dataset/meta['instrument']/f'{start}.parquet'
                record['quarantine_path']=reject.relative_to(self.root).as_posix()
                files[record['quarantine_path']]=rejected.to_parquet(index=False)
            print(f"{record['status'].upper():8} {key} -> {end} | {len(df):,} rows",flush=True)
        except Exception as exc:
            files={}
            # Never serialize raw HTTP exceptions, which can contain auth URLs.
            unavailable=isinstance(exc,CheckError) and exc.code in ('DH-907','CONTRACT_EXPIRED') and meta['exchange_segment']=='MCX_COMM'
            record.update(status='unavailable' if unavailable else 'failed',
                          error=exc.code if isinstance(exc,CheckError) else type(exc).__name__)
            if isinstance(exc,CheckError):
                record['provider_message']=provider_message({'message':getattr(exc,'provider_message','')})
            self.failures+=int(not unavailable)
            print(f"{record['status'].upper():8} {key} | {record['error']}",flush=True)
        with self.manifest_lock:
            # Do not mutate even the in-memory committed view until the exact
            # partition/quarantine/manifest generation is verified and committed.
            candidate=json.loads(json.dumps(self.manifest))
            candidate['chunks'][key]=record
            files['ingestion_manifest.json']=json.dumps(candidate,indent=2,default=str).replace('\n',os.linesep).encode('utf-8')
            publish_files(self.root,'lake',files,final_writer=lambda path:atomic_json(path,candidate))
            self.manifest=candidate
        return record

    def spot(self,meta,start=None):
        for a,b in windows(self.start,self.end):
            if start is not None and b <= start:
                continue
            payload=dict(securityId=meta['security_id'],exchangeSegment=meta['exchange_segment'],
                         instrument=meta['instrument_type'],interval='1',oi=meta['exchange_segment']=='MCX_COMM',
                         fromDate=str(a),toDate=str(b))
            self.chunk('spot_1m',meta,a,b,'/charts/intraday',payload)

    def options(self,meta,wing=max(ROLLING_OPTION_OFFSETS)):
        if not 1 <= wing <= 10:
            raise ValueError('Index option wing must be between 1 and 10')
        jobs=[]
        occupied={}
        for record in self.manifest['chunks'].values():
            if (record['dataset']=='options_rolling_1m' and record['start']<str(self.end)
                    and record['end']>str(self.start)):
                occupied.setdefault(record['instrument'], []).append(
                    (date.fromisoformat(record['start']),date.fromisoformat(record['end'])))
        for spec in rolling_option_specs(meta, range(-wing, wing+1)):
            existing=occupied.get(spec['meta']['instrument'], [])
            spans=[(a,b) for a,b in existing if self.start<=a and b<=self.end]
            for a,b in uncovered_date_ranges(self.start,self.end,existing):
                spans.extend(windows(a,b))
            for a,b in sorted(spans):
                payload=dict(spec['payload'],fromDate=str(a),toDate=str(b))
                jobs.append((spec['dataset'],spec['meta'],a,b,spec['endpoint'],payload))
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lambda job:self.chunk(*job),jobs))

    def commodities(self):
        cache=self.root/'scrip_master';cache.mkdir(exist_ok=True)
        p=cache/'master.csv'
        if not p.exists() or time.time()-p.stat().st_mtime>86400:
            r=requests.get(MASTER_URL,timeout=(10,60));r.raise_for_status()
            tmp=p.with_suffix('.tmp');tmp.write_bytes(r.content);os.replace(tmp,p)
        df=pd.read_csv(p,low_memory=False)
        atomic_json(cache/'source.json',dict(url=MASTER_URL,sha256=digest(p),fetched_epoch=p.stat().st_mtime))
        df=df[(df.EXCH_ID=='MCX')&(df.INSTRUMENT=='FUTCOM')&df.SYMBOL_NAME.isin(['CRUDEOIL','NATURALGAS','GOLDM'])].copy()
        df['expiry']=pd.to_datetime(df.SM_EXPIRY_DATE).dt.date
        df=df[df.expiry>=self.end].sort_values(['SYMBOL_NAME','expiry'])
        df.to_parquet(cache/'active_mcx_contracts.parquet',index=False)
        for _,r in df.iterrows():
            meta=dict(instrument=f'{r.SYMBOL_NAME}_{r.expiry}_{int(r.SECURITY_ID)}',security_id=str(int(r.SECURITY_ID)),
                      exchange_segment='MCX_COMM',instrument_type='FUTCOM',contract_expiry=str(r.expiry))
            payload=dict(securityId=meta['security_id'],exchangeSegment='MCX_COMM',instrument='FUTCOM',
                         expiryCode=0,oi=True,fromDate=str(self.start),toDate=str(self.end))
            record=self.chunk('daily',meta,self.start,self.end,'/charts/historical',payload)
            if record['status']=='complete':
                self.spot(meta,max(self.start,pd.Timestamp(record['first']).date()))
            else:
                # Some futures have intraday data even if daily history fails.
                self.spot(meta)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--start',default='2025-01-01');p.add_argument('--end',default=datetime.now(ZoneInfo(IST)).date().isoformat())
    p.add_argument('--root',type=Path,default=ROOT);p.add_argument('--summary-only',action='store_true')
    p.add_argument('--only',choices=['all','spot','options','mcx'],default='all')
    p.add_argument('--option-wing','--max-wing-steps',dest='option_wing',type=int,choices=range(1,11),default=max(ROLLING_OPTION_OFFSETS),
                   help='Fetch ATM plus this many strikes on each side; use 10 for the full index ladder')
    args=p.parse_args();start=date.fromisoformat(args.start);end=date.fromisoformat(args.end)
    if start<date(2025,1,1) or end<=start or end>datetime.now(ZoneInfo(IST)).date():
        p.error('Require 2025-01-01 <= start < end <= today IST')
    args.root.mkdir(parents=True,exist_ok=True)
    for folder in ['spot_1m','options_rolling_1m','scrip_master','daily','quarantine']:
        (args.root/folder).mkdir(exist_ok=True)
    if args.summary_only:
        print(summary(args.root).to_string(index=False));return 0
    with writer_lock(args.root):
        b=Builder(args.root,start,end)
        indices=[dict(instrument=n,security_id=s,exchange_segment='IDX_I',instrument_type='INDEX')
                 for n,s in [('NIFTY','13'),('SENSEX','51'),('BANKNIFTY','25')]]
        if args.only in ('all','spot'):
            for meta in indices:b.spot(meta)
        if args.only in ('all','options'):
            for meta in indices[:2]:b.options(meta,args.option_wing)
        if args.only in ('all','mcx'):b.commodities()
        result=summary(args.root)
        result.to_csv(args.root/'summary.csv',index=False)
        print('\nDATA LAKE SUMMARY\n'+result.to_string(index=False),flush=True)
        print(f'API calls: {b.api.calls} | cached chunks skipped: {b.skipped} | failures this run: {b.failures}',flush=True)
        pending=sum(v['status']=='failed' for v in b.manifest['chunks'].values())
        unavailable=sum(v['status']=='unavailable' for v in b.manifest['chunks'].values())
        print(f'Unresolved failed chunks: {pending} | Provider-unavailable chunks: {unavailable}',flush=True)
        return int(pending>0)

if __name__=='__main__':
    raise SystemExit(main())

import unittest
import tempfile
import contextlib
import io
from threading import Lock
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock
from step2_build_data_lake import Builder,writer_lock
from unittest.mock import patch
from datetime import date
import pandas as pd
from streamlit.testing.v1 import AppTest
from step2_build_data_lake import API, normalize, rolling_option_specs, windows
from quant_lake import resample, QuantDataLake, ROLLING_OPTION_OFFSETS, rolling_moneyness
from quant_data_sync import build_plan, run_sync

META=dict(instrument='TEST',security_id='13',exchange_segment='IDX_I')
def sample(times):
 return dict(timestamp=[int(pd.Timestamp(t,tz='Asia/Kolkata').timestamp()) for t in times],open=[10]*len(times),high=[12]*len(times),low=[9]*len(times),close=[11]*len(times),volume=[5]*len(times))


def option_sample(times, strike):
    return dict(sample(times), strike=[strike]*len(times), oi=[100]*len(times), iv=[20]*len(times), spot=[24000]*len(times))


class RollingOptionIngestionTests(unittest.TestCase):
    def test_builder_defaults_generate_all_offsets_for_both_indices(self):
        offsets = {'ATM-3', 'ATM-2', 'ATM-1', 'ATM', 'ATM+1', 'ATM+2', 'ATM+3'}
        with tempfile.TemporaryDirectory() as directory, patch('step2_build_data_lake.API'):
            builder = Builder(Path(directory), date(2026, 11, 19), date(2026, 11, 20))
            with patch.object(builder, 'chunk') as chunk:
                for underlying, sid, exchange in (('NIFTY', '13', 'NSE_FNO'), ('SENSEX', '51', 'BSE_FNO')):
                    chunk.reset_mock()
                    builder.options(dict(META, instrument=underlying, security_id=sid))
                    self.assertEqual(chunk.call_count, 14)
                    requested = {(meta['option_type'], payload['strike']) for _, meta, _, _, _, payload in
                                 (call.args for call in chunk.call_args_list)}
                    self.assertEqual(requested, {(side, offset) for side in ('CE', 'PE') for offset in offsets})
                    for call in chunk.call_args_list:
                        endpoint, payload = call.args[-2:]
                        self.assertEqual((endpoint, payload['securityId'], payload['exchangeSegment']),
                                         ('/charts/rollingoption', int(sid), exchange))

    def test_builder_reuses_backfill_partition_boundaries_instead_of_overlapping(self):
        start, end = date(2026, 11, 19), date(2026, 11, 24)
        name = 'NIFTY_PE_ATM-3_WEEK1'
        with tempfile.TemporaryDirectory() as directory, patch('step2_build_data_lake.API'):
            builder = Builder(Path(directory), start, end)
            builder.manifest['chunks']['existing'] = dict(dataset='options_rolling_1m', instrument=name,
                                                           start='2026-11-20', end='2026-11-22')
            with patch.object(builder, 'chunk') as chunk:
                builder.options(dict(META, instrument='NIFTY'))
            spans = sorted((str(c.args[2]), str(c.args[3])) for c in chunk.call_args_list
                           if c.args[1]['instrument'] == name)
            self.assertEqual(spans, [('2026-11-19', '2026-11-20'), ('2026-11-20', '2026-11-22'),
                                     ('2026-11-22', '2026-11-24')])

    def test_rolling_partition_deduplicates_by_strike_and_quarantines_conflicting_quote(self):
        data = option_sample(['2026-11-19 09:15'] * 5, 24000)
        data['strike'] = [24000, 24000, 24050, 24100, 24100]
        data['close'][-1] = 10
        frame, (quality, rejected) = normalize(data, dict(META, option_type='CE'), date(2026, 11, 19), date(2026, 11, 20))
        self.assertEqual(frame.strike.tolist(), [24000, 24050])
        self.assertEqual(quality['exact_duplicates'], 1)
        self.assertEqual(rejected.strike.tolist(), [24100, 24100])

    def test_rolling_post_obeys_throttle_and_retries_http_429(self):
        now = 100.0
        times = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        limited = Mock(status_code=429, headers={'Retry-After': '2'})
        limited.json.return_value = {}
        success = Mock(status_code=200, ok=True)
        success.json.return_value = {'data': {'ce': {'timestamp': []}}}
        responses = iter((limited, success, success))

        def request(*args, **kwargs):
            times.append(now)
            return next(responses)

        api = object.__new__(API)
        api.rate_lock, api.last, api.calls = Lock(), 0, 0
        api.session = Mock(headers={})
        clock = SimpleNamespace(monotonic=lambda: now, sleep=sleep)
        with patch('step2_build_data_lake.time', clock), patch('step2_build_data_lake.random.random', return_value=0), \
                patch('step2_build_data_lake.requests.post', side_effect=request), contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                self.assertEqual(api.post('/charts/rollingoption', {'strike': 'ATM-3'}), {'ce': {'timestamp': []}})
        self.assertEqual(times[:2], [100.0, 102.0])
        self.assertAlmostEqual(times[2] - times[1], 0.55)

    def test_latest_and_targeted_backfill_find_missing_wings_without_touching_cached_core(self):
        start, end = date(2026, 11, 19), date(2026, 11, 20)
        exclusive = date(2026, 11, 21)
        now = '2026-11-20 16:00+05:30'
        meta = dict(META, instrument='NIFTY')
        wing = next(s for s in rolling_option_specs(meta) if s['meta']['instrument'] == 'NIFTY_CE_ATM+3_WEEK1')
        days = [start, end]

        def reply(endpoint, payload):
            offset = int(payload['strike'][3:] or '0')
            side = 'ce' if payload['drvOptionType'] == 'CALL' else 'pe'
            times = [f'{day} 09:15' for day in days for _ in range(2)]
            return {side: option_sample(times, 24000 + 50*offset)}

        with tempfile.TemporaryDirectory() as directory, patch('step2_build_data_lake.API') as api, \
                contextlib.redirect_stdout(io.StringIO()):
            api.return_value.post.side_effect = reply
            root = Path(directory)
            builder = Builder(root, start, exclusive)
            builder.options(meta, wing=1)
            core = {r['path']: (root/r['path']).read_bytes() for r in builder.manifest['chunks'].values()}
            self.assertEqual(len(core), 6)
            days[:] = [end]
            builder.chunk(wing['dataset'], wing['meta'], start, exclusive, wing['endpoint'], wing['payload'])
            days[:] = [start, end]

            for latest in (True, False):
                plan = build_plan(root, 'NIFTY OPTIONS', start, end, latest=latest, now=now, rolling_wings_only=not latest)
                self.assertEqual(len(plan['jobs']), 8)
                self.assertEqual({(j['start'], j['end']) for j in plan['jobs']}, {(str(start), str(exclusive))})
                self.assertEqual({j['payload']['strike'] for j in plan['jobs']}, {'ATM-3', 'ATM-2', 'ATM+2', 'ATM+3'})
            result = run_sync(root, 'NIFTY OPTIONS', start, end, now=now, rolling_wings_only=True,
                              audit=Mock(return_value={'stable_snapshot': True}), check_credentials=False)
            self.assertEqual((result['committed'], result['rows_added']), (8, 15))
            self.assertFalse(result['failures'])
            self.assertEqual({path:(root/path).read_bytes() for path in core}, core)
            self.assertFalse(build_plan(root, 'NIFTY OPTIONS', start, end, now=now, rolling_wings_only=True)['jobs'])
            with QuantDataLake(root) as lake:
                for offset in ROLLING_OPTION_OFFSETS:
                    for side in ('CE', 'PE'):
                        stream = f'NIFTY_{side}_{rolling_moneyness(offset)}_WEEK1'
                        frame = lake.query(stream, str(start), str(exclusive), dataset='options_rolling_1m')
                        self.assertEqual(frame.strike.tolist(), [24000 + 50*offset]*2)

    def test_data_lake_backfill_control_submits_only_wings_for_selected_range(self):
        with tempfile.TemporaryDirectory() as directory, patch('quant_data_workflows._run') as sync, \
                patch('quant_data_workflows.session_cutoff', return_value={'date': date(2026, 11, 20)}):
            app = AppTest.from_string('from quant_data_workflows import rolling_wing_backfill_panel\n'
                                      f'rolling_wing_backfill_panel({directory!r})').run()
            self.assertFalse(app.exception)
            self.assertEqual(app.expander[0].label, 'Rolling options coverage · ATM±3')
            self.assertEqual(app.date_input(key='rolling_wing_start').value, date(2026, 10, 22))
            sync.assert_not_called()
            app.selectbox(key='rolling_wing_index').select('SENSEX').run()
            app.date_input(key='rolling_wing_start').set_value(date(2026, 11, 19)).run()
            app.button(key='rolling_wing_backfill').click().run()
            self.assertFalse(app.exception)
            sync.assert_called_once_with(directory, 'SENSEX OPTIONS', start=date(2026, 11, 19), end=date(2026, 11, 20),
                                         rolling_wings_only=True)


class LakeTests(unittest.TestCase):
 def test_window_boundaries(self):
  w=list(windows(date(2025,1,1),date(2026,10,23)))
  self.assertTrue(all((b-a).days<=28 for a,b in w))
  self.assertTrue(all(w[i][1]==w[i+1][0] for i in range(len(w)-1)))
 def test_duplicate_and_exclusive_end(self):
  d=sample(['2025-01-01 09:15','2025-01-01 09:15','2025-01-02 09:15'])
  f,(q,_)=normalize(d,META,date(2025,1,1),date(2025,1,2))
  self.assertEqual(len(f),1);self.assertEqual(q['exact_duplicates'],1);self.assertEqual(q['outside_request'],1)
 def test_conflicting_duplicates_are_quarantined_without_guessing(self):
  d=sample(['2025-01-01 09:15','2025-01-01 09:15']);d['close'][1]=10
  f,(q,rejected)=normalize(d,META,date(2025,1,1),date(2025,1,2))
  self.assertEqual(len(f),0);self.assertEqual(q['conflicting_duplicate_rows'],2)
  self.assertEqual(len(rejected),2)
 def test_hours_quarantine(self):
  f,(q,reject)=normalize(sample(['2025-01-01 09:14','2025-01-01 09:15']),META,date(2025,1,1),date(2025,1,2))
  self.assertEqual(len(f),1);self.assertEqual(len(reject),1)
 def test_mcx_dst_close(self):
  m=dict(META,exchange_segment='MCX_COMM')
  f,(_,r)=normalize(sample(['2025-01-02 23:54','2025-06-02 23:54']),m,date(2025,1,1),date(2026,1,1))
  self.assertEqual(len(f),1);self.assertEqual(len(r),1)
 def test_ohlc_and_no_overnight_fill(self):
  f,_=normalize(sample(['2025-01-01 09:15','2025-01-01 09:16','2025-01-02 09:15']),META,date(2025,1,1),date(2025,1,3))
  bars=resample(f,3)
  self.assertEqual(len(bars),2);self.assertEqual(bars.volume.tolist(),[10,5]);self.assertFalse(bars.bar_complete.any())
 def test_missing_arrays_fail(self):
  d=sample(['2025-01-01 09:15']);d['volume']=[]
  with self.assertRaises(ValueError):normalize(d,META,date(2025,1,1),date(2025,1,2))
 def test_lake_query_intraday_bound(self):
  with tempfile.TemporaryDirectory() as directory, patch('step2_build_data_lake.API') as api, contextlib.redirect_stdout(io.StringIO()):
   start,end=date(2025,1,1),date(2025,1,2)
   api.return_value.post.return_value=sample([f'{start} 09:{minute}' for minute in range(15,21)])
   b=Builder(Path(directory),start,end)
   b.chunk('spot_1m',dict(META,instrument='NIFTY'),start,end,'/charts/intraday',{})
   with QuantDataLake(directory) as lake:
    f=lake.query('NIFTY','2025-01-01 09:15','2025-01-01 09:20')
    self.assertEqual(len(f),5)
    bars=lake.query('NIFTY','2025-01-01','2025-01-02',timeframe='5m')
    self.assertEqual(bars.source_rows.tolist(),[5,1])

class StorageTests(unittest.TestCase):
 def test_resume_and_checksum_repair(self):
  with tempfile.TemporaryDirectory() as directory, patch('step2_build_data_lake.API') as api, contextlib.redirect_stdout(io.StringIO()):
   api.return_value.post.return_value=sample(['2025-01-01 09:15'])
   root=Path(directory);b=Builder(root,date(2025,1,1),date(2025,1,2))
   args=('spot_1m',META,date(2025,1,1),date(2025,1,2),'/charts/intraday',{})
   record=b.chunk(*args)
   self.assertEqual(record['status'],'complete')
   api.return_value.post.reset_mock();b.chunk(*args);api.return_value.post.assert_not_called()
   (root/record['path']).write_bytes(b'corrupt')
   b.chunk(*args);api.return_value.post.assert_called_once()
 def test_failed_request_remains_retryable(self):
  with tempfile.TemporaryDirectory() as directory, patch('step2_build_data_lake.API') as api, contextlib.redirect_stdout(io.StringIO()):
   api.return_value.post.side_effect=ValueError('failure')
   b=Builder(Path(directory),date(2025,1,1),date(2025,1,2))
   args=('spot_1m',META,date(2025,1,1),date(2025,1,2),'/charts/intraday',{})
   self.assertEqual(b.chunk(*args)['status'],'failed')
   b.chunk(*args);self.assertEqual(api.return_value.post.call_count,2)
 def test_lock_excludes_second_writer(self):
  with tempfile.TemporaryDirectory() as directory:
   with writer_lock(Path(directory)):
    with self.assertRaises((RuntimeError,OSError)):
     with writer_lock(Path(directory)):pass
 def test_invalid_ohlc_is_quarantined(self):
  d=sample(['2025-01-01 09:15','2025-01-01 09:16']);d['high'][0]=8
  f,(q,rejected)=normalize(d,META,date(2025,1,1),date(2025,1,2))
  self.assertEqual(len(f),1);self.assertEqual(q['invalid_ohlcv'],1)
  self.assertEqual(rejected.rejection_reason.iloc[0],'invalid_ohlcv')

if __name__=='__main__':unittest.main()

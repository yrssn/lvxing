"""离线回归：真实脱敏响应、模拟时钟和 SQLite，不向航司发送测试请求。"""
import asyncio
import copy
import json
from datetime import date, time, timedelta
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core import auth
from core import db
from services.xiamenair import collector as service
from schedulers import xiamenair as scheduler
from services.xiamenair.parser import parse_offers, ResponseFormatError
from models import Base, QueryParam, User, XiamenTask, XiamenTaskLog, XiamenQuery, XiamenOffer
from routers import xiamenair as api

FIXTURE = json.loads((Path(__file__).parent / "fixtures/xiamen_shopping.json").read_text(encoding="utf-8"))


class ParserTests(unittest.TestCase):
    def test_auth_errors_distinguish_missing_uds_from_login(self):
        with patch('services.xiamenair.browser_client.enabled', return_value=True):
            kind, message = service.response_error(httpx.Response(200), {'success':False,'code':956100,'tip':'uds-empty'})
        self.assertEqual(kind, 'session')
        self.assertIn('uds 缺失', message)
        self.assertIn('不等同于账号退出', message)
        self.assertIn('956100', message)
        kind, message = service.response_error(httpx.Response(401), {'success':False,'code':1001})
        self.assertEqual(kind, 'session')
        self.assertIn('重新认证', message)

    def test_token_text_does_not_override_success_or_rate_limit(self):
        self.assertIsNone(service.response_error(httpx.Response(200), {'success':True,'code':0,'tip':'token ok'}))
        kind, message = service.response_error(httpx.Response(429), {'success':False,'tip':'token secret-value'})
        self.assertEqual(kind, 'risk')
        self.assertNotIn('secret-value', message)

    def test_schema_failure_identifies_missing_field_without_payload(self):
        with self.assertRaisesRegex(ResponseFormatError, r"result.offers.*缺少字段 offers"):
            parse_offers({'success': True, 'code': 0, 'result': {'odInfos': [{'flightInfos': [{}]}], 'private': 'secret'}})
        with self.assertRaisesRegex(ResponseFormatError, r"result.odInfos.*TypeError"):
            parse_offers({'success': True, 'code': 0, 'result': None})

    def test_explicitly_empty_flights_do_not_require_price_index(self):
        for od_infos in ([], [{'flightInfos': []}], [{'flightInfos': []}, {'flightInfos': []}]):
            with self.subTest(od_infos=od_infos):
                self.assertEqual(parse_offers({'success': True, 'code': 0, 'result': {'odInfos': od_infos}}), [])

    def test_unknown_empty_shape_is_not_silently_treated_as_no_flights(self):
        for result in ({}, {'odInfos': None}, {'odInfos': {}}, {'odInfos': [{}]},
                       {'odInfos': [{'flightInfos': None}]}, {'odInfos': [None]}):
            with self.subTest(result=result), self.assertRaises(ResponseFormatError):
                parse_offers({'success': True, 'code': 0, 'result': result})

    def test_empty_first_itinerary_does_not_hide_nonempty_second(self):
        with self.assertRaisesRegex(ResponseFormatError, '缺少字段 offers'):
            parse_offers({'success': True, 'code': 0, 'result': {
                'odInfos': [{'flightInfos': []}, {'flightInfos': [{}]}]}})

    def test_real_prices_promotions_timezone_and_brand_dedup(self):
        rows = parse_offers(FIXTURE)
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first['totalAmount'], '1883.00')
        self.assertEqual(first['taxAmount'], '1176.00')
        self.assertEqual(first['route'], ['SHA', 'XMN', 'MEL'])
        self.assertEqual(first['elapsedMinutes'], 2030)
        self.assertEqual(first['transferMinutes'], [1350])
        self.assertEqual(first['promotions'][0]['title'], '限时优惠')
        self.assertEqual(len(first['services']), 3)

    def test_codeshare_exclusion_uses_operator(self):
        payload = copy.deepcopy(FIXTURE)
        offers = payload['result']['offers']
        shared_cabin = payload['result']['odInfos'][0]['flightInfos'][2]['paxCabins']['ADT1'][0]
        offers[shared_cabin['offerId']]['disclosureIds'] = ['154911']
        self.assertEqual(len(parse_offers(payload, True)), 2)
        all_rows = parse_offers(payload, False)
        self.assertEqual(len(all_rows), 3)
        self.assertFalse(all_rows[-1]['allMf'])
        self.assertEqual(all_rows[-1]['segments'][0]['operatingFlightNo'], 'MU5641')

    def test_unknown_disclosure_is_not_silent_no_discount(self):
        payload = copy.deepcopy(FIXTURE)
        payload['result']['refData']['disclosures'].pop('154911')
        with self.assertRaises(ResponseFormatError): parse_offers(payload)

    def test_sold_out_and_nonpromotional_offers_excluded(self):
        payload = copy.deepcopy(FIXTURE)
        payload['result']['odInfos'][0]['flightInfos'][0]['paxCabins']['ADT1'][0]['seatRemains'] = 0
        self.assertEqual(len(parse_offers(payload)), 1)

    def test_malformed_amount_and_shape_fail_closed(self):
        payload = copy.deepcopy(FIXTURE)
        payload['result']['odInfos'][0]['flightInfos'][0]['paxCabins']['ADT1'][0]['totalAmount'] = 'NaN'
        with self.assertRaises(ResponseFormatError): parse_offers(payload)
        with self.assertRaises(ResponseFormatError): parse_offers({'success':True,'code':0,'result':{}})

    def test_empty_valid_result_is_success(self):
        self.assertEqual(parse_offers({'success':True,'code':0,'result':{'odInfos':[],'offers':{},'refData':{}}}), [])

    def test_wrong_flight_date_is_not_saved(self):
        with self.assertRaises(ResponseFormatError): parse_offers(FIXTURE, flight_date=date(2026,11,26))

    def test_stopover_discount_flight_legs_are_preserved(self):
        payload = copy.deepcopy(FIXTURE)
        segment = payload['result']['odInfos'][0]['flightInfos'][0]['segmentIds'][0]
        payload['result']['refData']['segments'][segment]['flightLegs'] = [{}, {}]
        rows = parse_offers(payload)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['segments'][0]['flightLegs'], [{}, {}])


class Clock:
    def __init__(self): self.now = 1795564800.0
    async def sleep(self, seconds): self.now += seconds; await asyncio.sleep(0)


class GateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock(); self.state = {}; self.sent = []
        self.gate = service.RequestGate(load=lambda: copy.deepcopy(self.state), save=self.save,
            clock=lambda: self.clock.now, sleep=self.clock.sleep, uniform=lambda a,b:a)
    def save(self, state): self.state = copy.deepcopy(state)
    async def ok(self):
        self.sent.append(self.clock.now)
        return httpx.Response(200, json={'code':0,'success':True})
    async def test_first_wait_and_spacing(self):
        start = self.clock.now
        await self.gate.send(self.ok)
        await self.gate.send(self.ok)
        self.assertEqual(self.sent, [start+30,start+60])
    async def test_batch_pause(self):
        for _ in range(11): await self.gate.send(self.ok)
        self.assertGreaterEqual(self.sent[10]-self.sent[9],180)
    async def test_short_or_zero_request_interval(self):
        start = self.clock.now
        for delay in (0, 0, 3, 3):
            await self.gate.send(self.ok, min_delay=delay, max_delay=delay)
        self.assertEqual(self.sent, [start, start, start + 3, start + 6])
    async def test_custom_rest_persists_across_tasks_and_disabled_rest_keeps_interval(self):
        start = self.clock.now
        for _ in range(2):
            await self.gate.send(self.ok, rest=service.RequestRest(2, 130, 130))
        for _ in range(10):
            await self.gate.send(self.ok, rest=service.RequestRest(0, 180, 300))
        self.assertEqual(self.sent[:3], [start+30, start+60, start+190])
        self.assertEqual(self.sent[3:], [start+190+30*i for i in range(1, 10)])
    async def test_tenth_request_disconnect_still_counts_and_rests(self):
        for _ in range(9):
            await self.gate.send(self.ok)
        disconnected = AsyncMock(side_effect=service.CollectionStopped("连接关闭", "transient_network"))
        with self.assertRaises(service.CollectionStopped):
            await self.gate.send(disconnected)
        failed_at = self.clock.now
        await self.gate.send(self.ok)
        self.assertEqual(self.state["count"], 11)
        self.assertGreaterEqual(self.sent[-1] - failed_at, 180)
    async def test_more_than_200_requests_allowed_and_count_survives_new_gate(self):
        self.state = {'day':service.datetime.fromtimestamp(self.clock.now, service.CN_TZ).date().isoformat(),'count':200}
        restored = service.RequestGate(load=lambda: copy.deepcopy(self.state), save=self.save,
            clock=lambda: self.clock.now, sleep=self.clock.sleep, uniform=lambda a,b:a)
        await restored.send(self.ok)
        self.assertEqual(self.state['count'],201)
        self.assertEqual(len(self.sent),1)
    async def test_day_rollover_keeps_active_cooldown(self):
        self.state={'day':'2000-01-01','count':200,'cooldownUntil':self.clock.now+3600,'reason':'cooldown'}
        self.assertEqual(self.gate.state()['count'],0)
        with self.assertRaises(service.CollectionStopped) as cm:await self.gate.send(self.ok)
        self.assertEqual(cm.exception.kind,'cooldown');self.assertEqual(self.sent,[])
    async def test_http200_business_failure_blocks_session(self):
        bad=AsyncMock(return_value=httpx.Response(200,json={'success':False,'code':956100,'tip':'uds-empty'}))
        with self.assertRaises(service.CollectionStopped): await self.gate.send(bad)
        self.assertEqual(bad.await_count,1)
        self.assertTrue(self.state['blocked'])
        with self.assertRaises(service.CollectionStopped): await self.gate.send(self.ok)
        self.assertEqual(self.sent,[])
    async def test_429_respects_retry_after_no_retry(self):
        bad=AsyncMock(return_value=httpx.Response(429,headers={'Retry-After':'7200'},json={}))
        with self.assertRaises(service.CollectionStopped): await self.gate.send(bad)
        self.assertEqual(self.state['cooldownUntil'],self.clock.now+7200)
        self.assertEqual(bad.await_count,1)
        with self.assertRaises(service.CollectionStopped): await self.gate.send(self.ok)
    async def test_cancel_before_request(self):
        with self.assertRaises(service.CollectionStopped) as cm:
            await self.gate.send(self.ok,stopped=lambda:True)
        self.assertEqual(cm.exception.kind,'cancelled'); self.assertEqual(self.sent,[])
    async def test_network_failure_is_counted_and_stopped(self):
        bad=AsyncMock(side_effect=httpx.ConnectError('test'))
        with self.assertRaises(service.CollectionStopped): await self.gate.send(bad)
        self.assertEqual(self.state['count'],1)
        self.assertEqual(self.state['cooldownUntil'],self.clock.now+900)


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_early_retry_during_network_cooldown_then_busy_worker_then_success(self):
        tid = self.task(days_count=1, failure_retry_minutes=10)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
        gate.fail(gate.state(), "network", "上次采集请求失败")
        busy = httpx.Response(409, request=httpx.Request("POST", "http://worker/query"))
        transport = AsyncMock(side_effect=[
            httpx.HTTPStatusError("busy", request=busy.request, response=busy),
            {"status": 200, "data": {"code": 0, "success": True, "result": {"odInfos": []}}},
        ])
        with patch.object(service, "gate", gate), patch.object(service.browser_client, "enabled", return_value=True), \
             patch.object(service.browser_client, "call", transport):
            await scheduler.run_task(tid, "retry")
            transport.assert_not_awaited()
            for seconds in (900, 600):
                with self.sessions() as db:
                    task = db.get(XiamenTask, tid)
                    log = db.get(XiamenTaskLog, task.retry_log_id)
                    self.assertEqual(task.next_run_at, log.finished_at + timedelta(seconds=seconds))
                    if seconds == 600:
                        self.assertIn("HTTP 409", log.message)
                    due = task.next_run_at
                clock.now += seconds
                with patch.object(service, "now_cn", return_value=due):
                    self.assertTrue(scheduler.enqueue(tid, "schedule"))
                    await scheduler._jobs[tid]
            self.assertEqual(transport.await_count, 2)
            self.assertEqual(*transport.await_args_list)
            with self.sessions() as db:
                self.assertEqual(db.get(XiamenTask, tid).last_status, "success")

    async def test_first_query_after_browser_restart_logs_in_and_counts_only_airline_requests(self):
        tid = self.task(days_count=2)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
        success = {"status": 200, "data": {"success": True, "code": 0, "result": {"odInfos": []}}}
        transport = AsyncMock(side_effect=[{"error": "startup_login"}, {"success": True}, success, success])
        with patch.object(service, "gate", gate), patch.object(service.browser_client, "enabled", return_value=True), \
             patch.object(service.browser_client, "call", transport):
            await scheduler.run_task(tid, "resume_log")
        calls = transport.await_args_list
        self.assertEqual([c.args[0] for c in calls], ["/query", "/login", "/query", "/query"])
        self.assertEqual(calls[0], calls[2])
        self.assertEqual(calls[1].args[1], {"manual": False, "freshPage": True})
        self.assertEqual(gate.state()["count"], 2)
        with self.sessions() as db:
            self.assertEqual(db.query(XiamenTaskLog).one().completed, 2)

    async def test_retry_minutes_support_legacy_tasks_and_pending_reschedule(self):
        tid = self.task(failure_retry_hours=3)
        url = f"/api/xiamenair/tasks/{tid}"
        self.assertEqual(self.client.get("/api/xiamenair/tasks").json()["data"][0]["failureRetryMinutes"], 180)
        with patch.object(service, "collect", AsyncMock(side_effect=service.CollectionStopped("断开", "network"))):
            await scheduler.run_task(tid, "manual")
        self.assertEqual(self.client.put(url + "/failure-retry", json={"minutes": 7}).status_code, 200)
        with self.sessions() as db:
            log = db.query(XiamenTaskLog).one()
            self.assertEqual(db.get(XiamenTask, tid).next_run_at, log.finished_at + timedelta(minutes=7))
        for value in (-1, 43201, 0.5):
            self.assertEqual(self.client.put(url + "/failure-retry", json={"minutes": value}).status_code, 422)
        self.assertEqual(self.client.put(url, json={"name":"minutes", "routeIds":[1], "failureRetryMinutes":0}).status_code, 200)
        with self.sessions() as db:
            task = db.get(XiamenTask, tid)
            self.assertEqual(task.retry_minutes, 0)
            self.assertIsNone(task.retry_log_id)

    async def test_large_resume_keeps_inherited_rows_out_of_text_settings(self):
        routes = [{"id": i + 1, "dpt": "SHA", "arr": "AA" + chr(65 + i)} for i in range(24)]
        tid = self.task(routes=routes, days_count=30)
        with self.sessions() as s:
            task = s.get(XiamenTask, tid)
            config = scheduler.task_scope(task)
            items = [dict(dpt=r["dpt"], arr=r["arr"], flightDate=day, rowCount=1, cached=False)
                     for day in config["dates"] for r in routes][:697]
            for i, item in enumerate(items):
                item["queryId"] = i + 1
            config["resumed"] = items
        self.assertGreater(len(json.dumps(config).encode()), 65535)
        stop = service.CollectionStopped("已停止", "cancelled")
        with patch.object(service, "collect", AsyncMock(side_effect=stop)) as collect:
            await scheduler.run_task(tid, "resume_log", config)
        collect.assert_awaited_once()
        with self.sessions() as s:
            log = s.query(XiamenTaskLog).one()
            snapshot = s.query(scheduler.AppSetting).filter_by(setting_key=scheduler.scope_key(log.id)).one()
            self.assertNotIn("resumed", json.loads(snapshot.setting_value))
            self.assertLess(len(snapshot.setting_value.encode()), 65536)
            self.assertEqual((log.completed, log.offer_count, log.total), (697, 697, 720))
            self.assertEqual(sum(bool(d.get("resumed")) for d in log.detail), 697)
            self.assertEqual(s.get(XiamenTask, tid).status, "idle")

    async def test_snapshot_failure_releases_queued_task(self):
        tid = self.task()
        with patch.object(scheduler, "scope_json", side_effect=ValueError("bad scope")):
            await scheduler.run_task(tid, "manual")
        with self.sessions() as s:
            self.assertEqual(s.get(XiamenTask, tid).status, "idle")
            self.assertEqual(s.query(XiamenTaskLog).one().status, "failed")

    async def test_orphan_stop_recovers_progress_and_leaves_live_job_alone(self):
        next_run = service.now_cn() + timedelta(days=1)
        stale = self.task(status="stopping", stop_requested=1, enabled=1, next_run_at=next_run)
        live = self.task(status="stopping", stop_requested=1)
        with self.sessions() as s, patch.dict(scheduler._jobs, {live: asyncio.current_task()}):
            s.add(XiamenTaskLog(task_id=stale, trigger_type="manual", status="running",
                                completed=1, total=2, detail=[{"queryId": 1}]))
            s.commit()
            scheduler.recover_abandoned(s)
            s.commit()
            task = s.get(XiamenTask, stale)
            self.assertEqual((task.status, task.last_status, task.stop_requested), ("idle", "cancelled", 0))
            self.assertEqual((task.enabled, task.next_run_at), (1, next_run))
            self.assertEqual(s.get(XiamenTask, live).status, "stopping")
            log = s.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed, log.detail), ("cancelled", 1, [{"queryId": 1}]))

    async def test_missing_page_credential_logs_in_then_retries_same_query(self):
        tid = self.task(days_count=1, failure_retry_hours=2)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
        transport = AsyncMock(side_effect=[
            {"error": "query_page", "message": "缺少 uds"},
            {"success": True},
            {"status": 200, "data": {"success": True, "code": 0, "result": {"odInfos": []}}},
        ])
        start = clock.now
        with patch.object(service, "gate", gate), patch.object(service.browser_client, "enabled", return_value=True), \
             patch.object(service.browser_client, "call", transport):
            await scheduler.run_task(tid, "manual")
        self.assertEqual(transport.await_count, 3)
        self.assertEqual(transport.await_args_list[0], transport.await_args_list[2])
        self.assertEqual(transport.await_args_list[1].args, ("/login", {"manual": False, "freshPage": True}))
        self.assertEqual(transport.await_args.args[0], "/query")
        self.assertGreaterEqual(clock.now - start, 30 + 90)
        self.assertEqual(gate.state()["count"], 2)
        self.assertFalse(gate.state().get("blocked"))
        with self.sessions() as db:
            log = db.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed), ("success", 1))
            self.assertEqual(log.detail[0]["pageRetryMessage"], "缺少 uds")
            self.assertEqual(db.query(XiamenQuery).count(), 1)

    async def test_repeated_page_failure_respects_retry_settings_and_preserves_progress(self):
        for minutes in (0, 7):
            tid = self.task(days_count=3, failure_retry_minutes=minutes, repeat_collection=1)
            clock = Clock()
            gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
            missing = {"error": "query_page", "message": "缺少 uds"}
            success = {"status": 200, "data": {"success": True, "code": 0, "result": {"odInfos": []}}}
            transport = AsyncMock(side_effect=[success, missing, {"success": True}, missing, success, success])
            with patch.object(service, "gate", gate), patch.object(service.browser_client, "enabled", return_value=True), \
                 patch.object(service.browser_client, "call", transport):
                await scheduler.run_task(tid, "manual")
                self.assertEqual(transport.await_count, 4)
                self.assertEqual(transport.await_args_list[1], transport.await_args_list[3])
                with self.sessions() as db:
                    log = db.query(XiamenTaskLog).filter_by(task_id=tid).one()
                    task = db.get(XiamenTask, tid)
                    self.assertEqual((log.status, log.completed), ("blocked", 1))
                    self.assertEqual(task.retry_log_id, log.id if minutes else None)
                    if not minutes:
                        continue
                    self.assertEqual(task.next_run_at, log.finished_at + timedelta(minutes=minutes))
                with patch.object(service, "now_cn", return_value=task.next_run_at):
                    self.assertTrue(scheduler.enqueue(tid, "schedule"))
                    await scheduler._jobs[tid]
                self.assertEqual(transport.await_count, 6)
                self.assertEqual(transport.await_args_list[4], transport.await_args_list[1])
                with self.sessions() as db:
                    resumed = db.query(XiamenTaskLog).filter_by(task_id=tid, trigger_type="retry").one()
                    self.assertEqual((resumed.status, resumed.completed), ("success", 3))

    async def test_uncertain_login_probes_real_query_before_waiting(self):
        for reason in ("form_missing", "unconfirmed_after_submit", "confirmation_missing"):
            with self.subTest(reason=reason):
                tid = self.task(days_count=1, repeat_collection=1)
                clock = Clock()
                gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
                gate.fail(gate.state(), "session", "上次未确认", login_endpoint="server")
                transport = AsyncMock(side_effect=[
                    {"success": False, "reasonKind": reason, "retryable": True, "retryAfter": 900},
                    {"status": 200, "data": {"success": True, "code": 0, "result": {"odInfos": []}}},
                ])
                with patch.object(service, "gate", gate), patch.object(service.browser_client, "enabled", return_value=True), \
                     patch.object(service.browser_client, "call", transport):
                    await scheduler.run_task(tid, "retry")
                self.assertEqual([call.args[0] for call in transport.await_args_list], ["/login", "/query"])
                self.assertFalse(gate.state()["blocked"])
                with self.sessions() as db:
                    log = db.query(XiamenTaskLog).filter_by(task_id=tid).one()
                    self.assertEqual((log.status, log.completed), ("success", 1))
                    self.assertIn("新页面", log.detail[0]["pageRetryMessage"])
                    self.assertIsNone(db.get(XiamenTask, tid).retry_log_id)

    async def test_hourly_retry_reopens_login_and_resumes_original_dates(self):
        tid = self.task(days_count=2, failure_retry_hours=3)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
        success = httpx.Response(200, json={"success": True, "code": 0, "result": {"odInfos": []}})
        expired = httpx.Response(401, json={"code": 1001})
        shopping = AsyncMock(side_effect=[success, expired, expired, expired, success])
        login = AsyncMock(side_effect=[{"reasonKind": "confirmation_missing", "message": "未确认会员状态"},
                                       {"success": True}])
        start = service.now_cn().replace(hour=23, minute=30)
        with patch.object(service, "now_cn", return_value=start) as now, patch.object(service, "gate", gate), \
             patch("services.xiamenair.browser_client.enabled", return_value=True), patch("services.xiamenair.browser_client.shopping", shopping), \
             patch("services.xiamenair.browser_client.call", login):
            await scheduler.run_task(tid, "manual")
            with self.sessions() as session:
                old = session.query(XiamenTaskLog).one()
                task = session.get(XiamenTask, tid)
                due = task.next_run_at
                self.assertEqual(due, old.finished_at + timedelta(hours=3), old.message)
                self.assertEqual((task.retry_log_id, task.enabled, old.completed), (old.id, 0, 1))
                self.assertIn("新页面试查也未成功", old.message)
            self.assertFalse(scheduler.enqueue(tid, "schedule"))
            now.return_value = due
            self.assertTrue(scheduler.enqueue(tid, "schedule"))
            self.assertFalse(scheduler.enqueue(tid, "schedule"))
            await scheduler._jobs[tid]
            login.assert_awaited_with("/login", {"manual": False, "freshPage": True})
            self.assertEqual(shopping.await_count, 5)
            self.assertTrue(all(call == shopping.await_args_list[1] for call in shopping.await_args_list[2:]))
            with self.sessions() as session:
                result = session.query(XiamenTaskLog).filter_by(trigger_type="retry").one()
                self.assertEqual((result.status, result.completed), ("success", 2))
                self.assertTrue(result.detail[0]["resumed"])
                self.assertIsNone(session.get(XiamenTask, tid).next_run_at)

    async def test_disable_or_cancel_pending_retry(self):
        for hours in (0, 4):
            tid = self.task(failure_retry_hours=hours)
            with patch.object(service, "collect", AsyncMock(side_effect=service.CollectionStopped("断开", "network"))):
                await scheduler.run_task(tid, "manual")
            if hours:
                url = f"/api/xiamenair/tasks/{tid}/failure-retry"
                response = self.client.put(url, json={"hours": 5})
                self.assertEqual(response.status_code, 200)
                with self.sessions() as session:
                    task = session.get(XiamenTask, tid)
                    log = session.get(XiamenTaskLog, task.retry_log_id)
                    self.assertEqual(task.next_run_at, log.finished_at + timedelta(hours=5))
                self.assertTrue(self.client.post(f"/api/xiamenair/tasks/{tid}/stop").json()["success"])
            with self.sessions() as session:
                task = session.get(XiamenTask, tid)
                self.assertIsNone(task.retry_log_id)
                self.assertIsNone(task.next_run_at)

    async def test_repeated_auth_failure_retries_same_item_until_success(self):
        tid = self.task(days_count=1, failure_retry_hours=2)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
        shopping = AsyncMock(return_value=httpx.Response(401, json={"code": 1001}))
        login = AsyncMock(return_value={"success": True})
        with patch.object(service, "gate", gate), patch("services.xiamenair.browser_client.enabled", return_value=True), \
             patch("services.xiamenair.browser_client.shopping", shopping), patch("services.xiamenair.browser_client.call", login):
            await scheduler.run_task(tid, "manual")
            with self.sessions() as session:
                first = session.query(XiamenTaskLog).one()
                self.assertIn("会员登录已验证成功", first.message)
                due = session.get(XiamenTask, tid).next_run_at
                self.assertEqual(due, first.finished_at + timedelta(hours=2))
            with patch.object(service, "now_cn", return_value=due):
                self.assertTrue(scheduler.enqueue(tid, "schedule"))
                await scheduler._jobs[tid]
            with self.sessions() as session:
                task = session.get(XiamenTask, tid)
                self.assertEqual(task.last_status, "blocked")
                second = session.get(XiamenTaskLog, task.retry_log_id)
                self.assertEqual(second.trigger_type, "retry")
                self.assertEqual(second.completed, 0)
                due = second.finished_at + timedelta(hours=2)
                self.assertEqual(task.next_run_at, due)
            shopping.return_value = httpx.Response(200, json={"success": True, "code": 0, "result": {"odInfos": []}})
            with patch.object(service, "now_cn", return_value=due):
                self.assertTrue(scheduler.enqueue(tid, "schedule"))
                await scheduler._jobs[tid]
            self.assertEqual(shopping.await_count, 5)
            self.assertEqual(login.await_count, 2)
            self.assertTrue(all(call == shopping.await_args_list[0] for call in shopping.await_args_list))
            with self.sessions() as session:
                task = session.get(XiamenTask, tid)
                self.assertEqual(task.last_status, "success")
                self.assertIsNone(task.retry_log_id)
                self.assertIsNone(task.next_run_at)

    async def test_desktop_rejects_sms_after_switching_browsers(self):
        with patch('services.xiamenair.local_browser.config', return_value={'mode': 'server'}), \
             patch('services.xiamenair.browser_client.call', AsyncMock()) as worker:
            response = self.client.post('/api/xiamenair/browser/login/sms',
                headers={'X-Xiamen-Endpoint': 'local'}, json={'challengeId': 'sample', 'code': '123456'})
        self.assertEqual(response.status_code, 409)
        worker.assert_not_awaited()

    async def test_sms_requires_admin_and_success_preserves_risk_cooldown(self):
        state = service.gate.state()
        state.update(errorKind='risk', cooldownUntil=service.time.time() + 3600, count=9)
        service.gate.save(state)
        with patch('services.xiamenair.browser_client.enabled', return_value=True), \
             patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'success': True, 'message': '已验证'})) as transport:
            response = self.client.post('/api/xiamenair/browser/login/sms', json={'challengeId': 'abc', 'code': '123456'})
            self.assertTrue(response.json()['success'])
            self.assertNotIn('123456', response.text)
            self.assertEqual(service.gate.state()['cooldownUntil'], state['cooldownUntil'])
            self.assertEqual(service.gate.state()['count'], 9)
            self.app.dependency_overrides.pop(auth.require_admin)
            self.app.dependency_overrides[auth.get_current_user] = lambda: User(id=2, username='viewer', is_admin=0)
            self.assertEqual(self.client.post('/api/xiamenair/browser/login/sms', json={'challengeId': 'abc', 'code': '123456'}).status_code, 403)
            self.assertEqual(transport.await_count, 1)

    async def test_login_retry_preserves_real_gate_count_and_spacing(self):
        clock = Clock()
        actual_gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda a, b: a)
        sent = []
        async def shopping(*args):
            sent.append(clock.now)
            return httpx.Response(401, json={'code': 1001}) if len(sent) == 1 else httpx.Response(200, json=FIXTURE)
        with patch.object(service, 'gate', actual_gate), patch('services.xiamenair.browser_client.enabled', return_value=True), \
             patch('services.xiamenair.browser_client.shopping', shopping), patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'success': True})):
            await service.collect('SHA', 'MEL', date(2026, 11, 25))
            self.assertEqual(actual_gate.state()['count'], 2)
            self.assertGreaterEqual(sent[1] - sent[0], 90)
            self.assertFalse(actual_gate.state()['blocked'])

    async def test_auto_login_recovers_once_and_retries_through_gate(self):
        fake_gate = service.RequestGate()
        fake_gate.send = AsyncMock(side_effect=[service.CollectionStopped('厦航要求重新认证', 'session'), FIXTURE])
        with patch.object(service, 'gate', fake_gate), patch('services.xiamenair.browser_client.enabled', return_value=True), \
             patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'success': True})) as login:
            result = await service.collect('SHA', 'MEL', date(2026, 11, 25))
            self.assertGreater(result['rowCount'], 0)
            self.assertEqual(fake_gate.send.await_count, 2)
            login.assert_awaited_once_with('/login', {'manual': False})

    async def test_task_waits_for_login_then_continues_same_item(self):
        tid = self.task(enabled=1, days_count=1)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda lo, hi: lo)
        response = {"success": True, "code": 0, "result": {"odInfos": []}}
        shopping = AsyncMock(side_effect=[httpx.Response(401, json={"code": 1001}), httpx.Response(200, json=response)])
        attempts = []
        async def login(path, body):
            self.assertEqual((path, body), ("/login", {"manual": False, "freshPage": True}))
            attempts.append(clock.now)
            if len(attempts) == 1:
                return {"success": False, "retryable": True, "retryAfter": 900,
                        "reasonKind": "transient_before_submit", "message": "登录页已过期"}
            return {"success": True}
        with patch.object(service, "gate", gate), patch("services.xiamenair.browser_client.enabled", return_value=True), \
             patch("services.xiamenair.browser_client.shopping", shopping), patch("services.xiamenair.browser_client.call", login):
            await scheduler.run_task(tid, "manual")
        self.assertEqual(attempts[1] - attempts[0], 900)
        self.assertEqual(shopping.await_count, 2)
        self.assertEqual(shopping.await_args_list[0], shopping.await_args_list[1])
        self.assertEqual(gate.state()["count"], 2)
        with self.sessions() as db:
            log = db.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed, len(log.detail)), ("success", 1, 1))
            self.assertEqual(db.get(XiamenTask, tid).enabled, 1)

    async def test_login_wait_is_cancellable_and_releases_gate(self):
        tid = self.task(enabled=1, days_count=1)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, uniform=lambda lo, hi: lo)
        async def sleep(seconds):
            if not gate.lock.locked():
                self.assertTrue(service.public_settings()["loginRetryAt"])
                with self.sessions() as db:
                    db.get(XiamenTask, tid).stop_requested = 1
                    db.commit()
            await clock.sleep(seconds)
        gate.sleep = sleep
        login = AsyncMock(return_value={"success": False, "retryable": True, "retryAfter": 900,
                                        "reasonKind": "transient_before_submit", "message": "登录页连接中断"})
        shopping = AsyncMock(return_value=httpx.Response(401, json={"code": 1001}))
        with patch.object(service, "gate", gate), patch("services.xiamenair.browser_client.enabled", return_value=True), \
             patch("services.xiamenair.browser_client.shopping", shopping), patch("services.xiamenair.browser_client.call", login):
            await scheduler.run_task(tid, "manual")
        login.assert_awaited_once()
        shopping.assert_awaited_once()
        self.assertIsNone(gate.login_retry_at)
        with self.sessions() as db:
            log = db.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed), ("cancelled", 0))

    async def test_cooldown_followed_by_transient_login_is_bounded(self):
        tid = self.task(enabled=1, days_count=1)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda lo, hi: lo)
        login = AsyncMock(side_effect=[
            {"retryable": True, "reasonKind": kind, "retryAfter": 15, "message": "等待恢复"}
            for kind in ("cooldown", "transient_before_submit", "transient_before_submit")
        ])
        shopping = AsyncMock(return_value=httpx.Response(401, json={"code": 1001}))
        with patch.object(service, "gate", gate), patch("services.xiamenair.browser_client.enabled", return_value=True), \
             patch("services.xiamenair.browser_client.shopping", shopping), patch("services.xiamenair.browser_client.call", login):
            await scheduler.run_task(tid, "manual")
        self.assertEqual(login.await_count, 3)
        self.assertTrue(all(call.args[1].get("freshPage") for call in login.await_args_list))
        shopping.assert_awaited_once()
        with self.sessions() as db:
            log = db.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed), ("blocked", 0))
            self.assertIn("自动恢复登录后仍未成功", log.message)

    async def test_task_resume_can_recheck_legacy_login_block(self):
        tid = self.task(days_count=1)
        clock = Clock()
        gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda lo, hi: lo)
        gate.fail(gate.state(), "session", "上次自动登录未成功，请在连接设置检查后手动测试")
        response = {"success": True, "code": 0, "result": {"odInfos": []}}
        shopping = AsyncMock(return_value=httpx.Response(200, json=response))
        login = AsyncMock(return_value={"success": True})
        with patch.object(service, "gate", gate), patch("services.xiamenair.browser_client.enabled", return_value=True), \
             patch("services.xiamenair.browser_client.shopping", shopping), patch("services.xiamenair.browser_client.call", login):
            await scheduler.run_task(tid, "manual")
        login.assert_awaited_once_with("/login", {"manual": False})
        shopping.assert_awaited_once()
        self.assertFalse(gate.state()["blocked"])

    async def test_task_never_retries_a_challenge_or_unclassified_login_failure(self):
        for failure in ({"reasonKind": "sms_required", "message": "等待短信验证", "retryable": False},
                        {"message": "请进入远程浏览器检查"}):
            with self.subTest(failure=failure):
                tid = self.task(days_count=1)
                clock = Clock()
                gate = service.RequestGate(clock=lambda: clock.now, sleep=clock.sleep, uniform=lambda lo, hi: lo)
                gate.save({})
                shopping = AsyncMock(return_value=httpx.Response(401, json={"code": 1001}))
                login = AsyncMock(return_value=failure)
                with patch.object(service, "gate", gate), patch("services.xiamenair.browser_client.enabled", return_value=True), \
                     patch("services.xiamenair.browser_client.shopping", shopping), patch("services.xiamenair.browser_client.call", login):
                    await scheduler.run_task(tid, "manual")
                login.assert_awaited_once()
                shopping.assert_awaited_once()
                self.assertIsNone(gate.login_retry_at)
                with self.sessions() as db:
                    log = db.query(XiamenTaskLog).filter_by(task_id=tid).one()
                    self.assertEqual(log.status, "blocked")
                    self.assertIn(failure["message"], log.message)

    async def test_auto_login_never_retries_risk_uds_or_repeated_auth_failure(self):
        for message, kind, expected_login in [('限流', 'risk', 0), ('uds 缺失', 'session', 0), ('厦航要求重新认证', 'session', 1)]:
            fake_gate = service.RequestGate()
            fake_gate.send = AsyncMock(side_effect=service.CollectionStopped(message, kind))
            with patch.object(service, 'gate', fake_gate), patch('services.xiamenair.browser_client.enabled', return_value=True), \
                 patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'success': True})) as login:
                with self.assertRaises(service.CollectionStopped):
                    await service.collect('SHA', 'MEL', date(2026, 11, 25))
                self.assertEqual(login.await_count, expected_login)
                self.assertEqual(fake_gate.send.await_count, expected_login + 1)

    async def test_login_settings_require_admin_and_do_not_echo_password(self):
        with patch('services.xiamenair.browser_client.enabled', return_value=True), \
             patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'configured': True})) as transport:
            response = self.client.post('/api/xiamenair/browser/login/config', json={
                'enabled': True, 'account': 'example-user', 'password': 'secret-test', 'consent': True})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('secret-test', response.text)
            self.assertEqual(transport.call_args.args[1]['password'], 'secret-test')
            self.app.dependency_overrides.pop(auth.require_admin)
            self.app.dependency_overrides[auth.get_current_user] = lambda: User(id=2, username='viewer', is_admin=0)
            self.assertEqual(self.client.post('/api/xiamenair/browser/login/config', json={}).status_code, 403)
            self.assertEqual(self.client.post('/api/xiamenair/browser/login').status_code, 403)

    async def test_manual_login_does_not_bypass_risk_cooldown(self):
        state = service.gate.state()
        state.update(errorKind='risk', cooldownUntil=service.time.time() + 3600)
        service.gate.save(state)
        with patch('services.xiamenair.browser_client.enabled', return_value=True), patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'success': True})) as login:
            self.assertEqual(self.client.post('/api/xiamenair/browser/login').status_code, 200)
            login.assert_awaited_once_with('/login', {'manual': True})
            self.assertEqual(service.gate.state()['cooldownUntil'], state['cooldownUntil'])

    async def test_manual_login_stops_active_tasks_without_collecting(self):
        task_id = self.task(status='running', enabled=1)
        with patch('services.xiamenair.browser_client.enabled', return_value=True), patch('services.xiamenair.browser_client.call', AsyncMock(return_value={'success': True})) as login:
            response = self.client.post('/api/xiamenair/browser/login', json={})
            self.assertEqual(response.status_code, 200)
            login.assert_awaited_once_with('/login', {'manual': True})
        with self.sessions() as db:
            task = db.get(XiamenTask, task_id)
            self.assertEqual(task.stop_requested, 1)
            self.assertEqual(task.enabled, 0)
            self.assertEqual(db.query(XiamenQuery).count(), 0)

    async def test_restart_enqueues_explicit_fresh_run(self):
        task_id = self.task(status='idle')
        with patch.object(scheduler, 'enqueue', return_value=True) as enqueue:
            self.assertEqual(self.client.post(f'/api/xiamenair/tasks/{task_id}/restart').status_code, 200)
            enqueue.assert_called_once_with(task_id, 'restart', controlled=True)
        self.assertNotIn(task_id, scheduler._controls)

    async def test_delete_log_requires_matching_task_and_preserves_quote(self):
        task_id = self.task(status='idle')
        with self.sessions() as db:
            log = XiamenTaskLog(task_id=task_id, trigger_type='manual', status='blocked', started_at=service.now_cn(), total=1, completed=0, offer_count=0, detail=[])
            db.add(log); db.commit(); log_id = log.id
        self.assertEqual(self.client.delete(f'/api/xiamenair/tasks/{task_id + 1}/logs/{log_id}').status_code, 404)
        self.assertEqual(self.client.delete(f'/api/xiamenair/tasks/{task_id}/logs/{log_id}').status_code, 200)
        with self.sessions() as db:
            self.assertIsNone(db.get(XiamenTaskLog, log_id))
            self.assertIsNotNone(db.get(XiamenTask, task_id))

    async def test_delete_active_task_waits_for_runner_completion(self):
        task_id = self.task(status='running')
        async def runner():
            while True:
                with self.sessions() as db:
                    task = db.get(XiamenTask, task_id)
                    if task.stop_requested:
                        task.status = 'idle'; db.commit(); return
                await asyncio.sleep(0)
        job = asyncio.create_task(runner())
        scheduler._jobs[task_id] = job
        try:
            result = await api.delete_task(task_id, User(id=1, is_admin=1))
            self.assertTrue(result['success'])
            self.assertTrue(job.done())
            with self.sessions() as db:
                self.assertIsNone(db.get(XiamenTask, task_id))
        finally:
            scheduler._jobs.pop(task_id, None)
            if not job.done():
                job.cancel()

    async def test_recover_clears_schema_error_preserves_count_and_interval(self):
        from services.xiamenair import browser_client
        state=service.gate.state()
        state.update(count=13, cooldownUntil=service.time.time()+900, reason='厦航响应解析失败',
                     errorKind='schema', nextAllowed=123456, blocked=False)
        service.gate.save(state)
        with patch.object(browser_client,'enabled',return_value=True), patch.object(browser_client,'call',AsyncMock(return_value={'maintenance':False})):
            response=self.client.post('/api/xiamenair/recover')
        self.assertEqual(response.status_code,200,response.text)
        restored=service.gate.state()
        self.assertEqual(restored['count'],13)
        self.assertEqual(restored['nextAllowed'],123456)
        self.assertEqual(restored['cooldownUntil'],0)
        self.assertEqual(restored['reason'],'')

    async def test_recover_preserves_risk_cooldown(self):
        from services.xiamenair import browser_client
        state=service.gate.state()
        state.update(cooldownUntil=service.time.time()+3600, reason='限流', errorKind='risk')
        service.gate.save(state)
        with patch.object(browser_client,'call',AsyncMock()) as call:
            self.assertEqual(self.client.post('/api/xiamenair/recover').status_code,409)
            call.assert_not_awaited()
        self.assertEqual(service.gate.state()['cooldownUntil'],state['cooldownUntil'])

    async def test_recover_failed_browser_does_not_clear_state(self):
        from services.xiamenair import browser_client
        state=service.gate.state();state.update(reason='解析失败',errorKind='schema')
        service.gate.save(state)
        with patch.object(browser_client,'enabled',return_value=True), patch.object(browser_client,'call',AsyncMock(side_effect=RuntimeError())):
            self.assertEqual(self.client.post('/api/xiamenair/recover').status_code,503)
        self.assertEqual(service.gate.state()['reason'],'解析失败')

    async def test_recover_rejects_queued_tasks_and_non_admins(self):
        self.task()
        self.assertEqual(self.client.post('/api/xiamenair/recover').status_code,409)
        self.app.dependency_overrides.pop(auth.require_admin)
        self.app.dependency_overrides[auth.get_current_user]=lambda:User(id=2,username='viewer',is_admin=0)
        self.assertEqual(self.client.post('/api/xiamenair/recover').status_code,403)

    async def test_export_all_filtered_rows_not_current_page_and_csv_escaping(self):
        import csv
        import io
        with self.sessions() as s:
            q = XiamenQuery(dpt='SHA', arr='MEL', flight_date=date(2026,11,25), source='manual')
            s.add(q); s.flush()
            for cabin in ['Economy', 'Economy', 'Business']:
                s.add(XiamenOffer(query_id=q.id, flight_date=q.flight_date, dpt='SHA', arr='MEL',
                    flight_numbers='MF803', total_amount=1883, currency='CNY', all_mf=1,
                    payload={'flightNo': '=TEST()', 'cabinTypes': [cabin], 'totalAmount': '1883.00',
                             'promotions': [{'title': '限时优惠', 'description': '含逗号,及换行\n说明'}]}))
            s.commit()
        filters = '?cabinType=Economy&pageSize=1&page=2'
        self.assertEqual(len(self.client.get('/api/xiamenair/offers'+filters).json()['data']['items']), 1)
        response = self.client.get('/api/xiamenair/offers'+filters+'&exportCsv=true')
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual(data['total'], 2)
        self.assertTrue(data['csv'].startswith('\ufeff'))
        rows = list(csv.reader(io.StringIO(data['csv'].lstrip('\ufeff'))))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][3], "'=TEST()")
        self.assertIn('含逗号,及换行\n说明', rows[1][12])
        empty = self.client.get('/api/xiamenair/offers?exportCsv=true&arr=NRT').json()['data']
        self.assertEqual(empty['total'], 0)

    async def test_routes_include_chinese_metadata_from_duplicate_route(self):
        with self.sessions() as s:
            s.add(QueryParam(dpt='XMN', arr='LHR', name='XMN-LHR', remark=''))
            s.add(QueryParam(dpt='XMN', arr='LHR', name='厦门至伦敦', remark='希思罗机场'))
            s.commit()
        rows = self.client.get('/api/xiamenair/routes').json()['data']
        match = [r for r in rows if r['dpt']=='XMN' and r['arr']=='LHR']
        self.assertEqual(len(match), 1)
        self.assertIn('伦敦', match[0]['name'])
        self.assertIn('希思罗', match[0]['remark'])

    def setUp(self):
        self.engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.sessions=sessionmaker(bind=self.engine,expire_on_commit=False)
        self.patches=[patch.object(db,'SessionLocal',self.sessions),patch.object(api,'SessionLocal',self.sessions)]
        for p in self.patches: p.start()
        self.app=FastAPI();self.app.include_router(api.router)
        self.app.dependency_overrides[auth.get_current_user]=lambda:User(id=1,username='test',is_admin=1)
        self.app.dependency_overrides[auth.require_admin]=lambda:User(id=1,username='test',is_admin=1)
        self.client=TestClient(self.app)
        with self.sessions() as s:
            s.add_all([QueryParam(id=1,dpt='SHA',arr='MEL',flight_no='WRONG',cabin='Z',carrier='MU'),
                       QueryParam(id=2,dpt='SHA',arr='MEL'),QueryParam(id=3,dpt='LHW',arr='HGH',enabled=0)])
            s.commit()
    def tearDown(self):
        self.client.close()
        for p in reversed(self.patches):p.stop()
        self.engine.dispose()
    def task(self,**extra):
        values=dict(name='test',routes=[{'id':1,'dpt':'SHA','arr':'MEL'}],window_mode='rolling',days_ahead=1,
                    days_count=2,interval_days=1,time_of_day=time(9),enabled=0,status='queued',min_delay_sec=30,max_delay_sec=60,mf_only=1)
        values.update(extra)
        with self.sessions() as s:
            t=XiamenTask(**values);s.add(t);s.commit();return t.id
    async def test_routes_only_codes_and_deduplicated(self):
        result=self.client.get('/api/xiamenair/routes').json()['data']
        self.assertEqual(result,[{'id':1,'dpt':'SHA','arr':'MEL','name':'','remark':''}])
    async def test_task_validation_and_isolation(self):
        body={'name':'sample','routeIds':[1,2],'daysCount':7}
        r=self.client.post('/api/xiamenair/tasks',json=body)
        self.assertEqual(r.status_code,200,r.text)
        task=r.json()['data'];self.assertEqual(task['routes'],[{'id':1,'dpt':'SHA','arr':'MEL'}]);self.assertFalse(task['enabled'])
        for low, high in ((0, 0), (1, 5)):
            updated = self.client.put(f"/api/xiamenair/tasks/{task['id']}", json={**body, 'minDelaySec':low, 'maxDelaySec':high})
            self.assertEqual(updated.status_code, 200, updated.text)
            saved = self.client.get('/api/xiamenair/tasks').json()['data'][0]
            self.assertEqual((saved['minDelaySec'], saved['maxDelaySec']), (low, high))
        for bad in ({'minDelaySec':-1},{'maxDelaySec':-1},{'minDelaySec':5,'maxDelaySec':1},{'daysCount':31},{'daysAhead':90,'daysCount':2},{'routeIds':[999]},{'routeIds':[3]}):
            self.assertIn(self.client.post('/api/xiamenair/tasks',json={**body,**bad}).status_code,[400,422])
    async def test_task_rest_settings_persist_apply_and_survive_legacy_edits(self):
        body = {"name": "rest test", "routeIds": [1], "daysCount": 1}
        url = "/api/xiamenair/tasks"
        task = self.client.post(url, json=body).json()["data"]
        keys = ("restEvery", "restMinSeconds", "restMaxSeconds")
        self.assertEqual([task[k] for k in keys], [10, 180, 300])
        path = f"{url}/{task['id']}"
        self.assertEqual(self.client.put(path, json=dict(body, restMinSeconds=400)).status_code, 400)
        self.assertEqual(self.client.put(path, json=dict(body, restEvery=-1)).status_code, 422)
        self.assertEqual(self.client.put(path, json=dict(body, restEvery=2, restMinSeconds=77, restMaxSeconds=81)).status_code, 200)
        self.assertEqual(self.client.put(path, json=body).status_code, 200)
        listed = self.client.get(url).json()["data"][0]
        self.assertEqual([listed[k] for k in keys], [2, 77, 81])
        fake = AsyncMock(return_value={"queryId":1, "rowCount":0, "cached":False, "message":"ok"})
        with patch.object(service, "collect", fake):
            await scheduler.run_task(task["id"], "manual")
        self.assertEqual(fake.await_args.kwargs["rest"], service.RequestRest(2, 77, 81))
        self.assertEqual(self.client.put(path, json=dict(body, restEvery=0)).status_code, 200)
        with self.sessions() as session:
            task = session.get(XiamenTask, task["id"])
            log = session.query(XiamenTaskLog).one()
            original = scheduler.selected_execution(session, task, log, "restart")
            self.assertEqual([original[k] for k in keys], [2, 77, 81])
            row = session.query(scheduler.AppSetting).filter_by(setting_key=scheduler.scope_key(log.id)).one()
            old_scope = json.loads(row.setting_value)
            for key in keys:
                old_scope.pop(key)
            row.setting_value = json.dumps(old_scope)
            session.commit()
            recovered = scheduler.selected_execution(session, task, log, "restart")
            self.assertEqual([recovered[k] for k in keys], [10, 180, 300])
    async def test_collection_cache_and_secret_redaction(self):
        service.write_setting(service.SESSION_KEY,{'cookie':'secret-cookie','uds':'secret-uds'})
        fake_gate=service.RequestGate()
        fake_gate.send=AsyncMock(return_value=FIXTURE)
        with patch.object(service,'gate',fake_gate):
            first=await service.collect('SHA','MEL',date(2026,11,25))
            second=await service.collect('SHA','MEL',date(2026,11,25))
            self.assertEqual(first['rowCount'],2);self.assertFalse(first['cached']);self.assertTrue(second['cached'])
            self.assertEqual(fake_gate.send.await_count,1)
            result=self.client.get('/api/xiamenair/settings').text
            self.assertNotIn('secret-cookie',result);self.assertNotIn('secret-uds',result)
        with self.sessions() as s:
            self.assertEqual(s.query(XiamenQuery).count(),1);self.assertEqual(s.query(XiamenOffer).count(),2)

    async def test_rolling_task_reuses_29_days_until_repeat_collection_enabled(self):
        body = {"name": "rolling", "routeIds": [1], "daysCount": 30}
        url = '/api/xiamenair/tasks'
        task = self.client.post(url, json=body).json()['data']
        self.assertFalse(task['repeatCollection'])
        tid = task['id']
        yesterday = service.now_cn() - timedelta(days=1)
        with self.sessions() as session:
            dates = scheduler.task_dates(session.get(XiamenTask, tid))
            def snapshot(day, **changes):
                values = dict(dpt="SHA", arr="MEL", flight_date=day, mf_only=1, source="task",
                              row_count=0, created_at=yesterday)
                session.add(XiamenQuery(**{**values, **changes}))
            for day in dates[:-1]:
                snapshot(day)
            snapshot(dates[-1], source="mini_task")
            snapshot(dates[-1], mf_only=0)
            snapshot(dates[-1], created_at=yesterday - timedelta(days=30))
            session.commit()
        service.write_setting(service.SESSION_KEY, {'cookie':'test','uds':'test'})
        gate = service.RequestGate()
        gate.send = AsyncMock(return_value={"success": True, "code": 0, "result": {"odInfos": []}})
        with patch.object(service, "gate", gate):
            await scheduler.run_task(tid, "schedule")
            self.assertEqual(gate.send.await_count, 1)
            with self.sessions() as session:
                log = session.query(XiamenTaskLog).one()
                self.assertEqual((log.completed, log.status), (30, 'success'))
                self.assertEqual(sum(d.get('reuse') == 'history' for d in log.detail), 29)
                self.assertFalse(log.detail[-1]['cached'])
                self.assertEqual(log.detail[0]['capturedAt'], yesterday.isoformat())
            self.assertEqual(self.client.put(f'{url}/{tid}', json=dict(body, repeatCollection=True)).status_code, 200)
            self.assertEqual(self.client.put(f'{url}/{tid}', json=body).status_code, 200)
            await scheduler.run_task(tid, "schedule")
            self.assertEqual(gate.send.await_count, 31)
    async def test_empty_latest_query_hides_stale_offers(self):
        with self.sessions() as s:
            q=XiamenQuery(dpt='SHA',arr='MEL',flight_date=date(2026,11,25),source='manual');s.add(q);s.flush()
            s.add(XiamenOffer(query_id=q.id,flight_date=q.flight_date,dpt='SHA',arr='MEL',flight_numbers='MF803',total_amount=1883,currency='CNY',all_mf=1,payload={}))
            s.add(XiamenQuery(dpt='SHA',arr='MEL',flight_date=q.flight_date,source='manual',row_count=0));s.commit()
        self.assertEqual(self.client.get('/api/xiamenair/offers').json()['data']['total'],0)
        self.assertEqual(self.client.get('/api/xiamenair/offers?latest=false').json()['data']['total'],1)
    async def test_concurrent_collects_serial_and_manual_rejected_while_busy(self):
        service.write_setting(service.SESSION_KEY,{'cookie':'secret','uds':'secret'})
        fake_gate=service.RequestGate()
        entered, release=asyncio.Event(),asyncio.Event()
        calls=[]
        async def slow(*args,**kwargs):
            calls.append(1);entered.set();await release.wait();return FIXTURE
        fake_gate.send=slow
        with patch.object(service,'gate',fake_gate):
            first=asyncio.create_task(service.collect('SHA','MEL',date(2026,11,25),True))
            await entered.wait()
            second=asyncio.create_task(service.collect('SHA','MEL',date(2026,11,25),False))
            with self.assertRaises(service.CollectionStopped) as cm:
                await service.collect('SHA','MEL',date(2026,11,25),manual=True)
            self.assertEqual(cm.exception.kind,'busy')
            await asyncio.sleep(0);self.assertEqual(len(calls),1)
            release.set();await asyncio.gather(first,second)
            self.assertEqual(len(calls),2)
    async def test_session_update_preserves_daily_quota_and_cooldown(self):
        fake_gate=service.RequestGate()
        state=fake_gate.state();state.update(count=100,blocked=True,cooldownUntil=service.time.time()+3600,reason='cooldown')
        fake_gate.save(state)
        with patch.object(service,'gate',fake_gate):await service.save_session('new-cookie','new-uds')
        restored=fake_gate.state();self.assertEqual(restored['count'],100);self.assertFalse(restored['blocked'])
        self.assertGreater(restored['cooldownUntil'],service.time.time())
    async def test_tasks_over_200_requests_accepted(self):
        with self.sessions() as s:
            for i in range(10,18):s.add(QueryParam(id=i,dpt='SHA',arr='AA'+chr(65+i-10)))
            s.commit()
        r=self.client.post('/api/xiamenair/tasks',json={'name':'large task','routeIds':list(range(10,18)),'daysCount':30})
        self.assertEqual(r.status_code,200,r.text)
        tid = r.json()['data']['id']
        fake = AsyncMock(return_value={'queryId':1,'rowCount':0,'cached':False,'message':'ok'})
        with patch.object(service,'collect',fake): await scheduler.run_task(tid,'manual')
        self.assertEqual(fake.await_count,240)
    async def test_task_progress_only_origin_destination_and_dates(self):
        tid=self.task()
        fake=AsyncMock(return_value={'queryId':1,'rowCount':2,'cached':False,'message':'ok'})
        with patch.object(service,'collect',fake):await scheduler.run_task(tid,'manual')
        self.assertEqual(fake.await_count,2)
        self.assertEqual(fake.await_args_list[0].args[:2],('SHA','MEL'))
        with self.sessions() as s:
            log=s.query(XiamenTaskLog).one();self.assertEqual(log.completed,2);self.assertEqual(log.offer_count,4)
            self.assertEqual(s.get(XiamenTask,tid).status,'idle')
    async def test_session_failure_stops_remaining_days_and_disables(self):
        tid=self.task(enabled=1)
        fake=AsyncMock(side_effect=service.CollectionStopped('session invalid','session'))
        with patch.object(service,'collect',fake):await scheduler.run_task(tid,'schedule')
        self.assertEqual(fake.await_count,1)
        with self.sessions() as s:
            t=s.get(XiamenTask,tid);self.assertEqual(t.enabled,0);self.assertIsNone(t.next_run_at)
            log=s.query(XiamenTaskLog).one();self.assertEqual(log.status,'blocked');self.assertEqual(len(log.detail),1)
    async def test_transport_retries_same_item_then_waits_without_skipping(self):
        tid = self.task(enabled=1, days_count=3)
        disconnected = service.CollectionStopped("net::ERR_CONNECTION_CLOSED", "transient_network")
        result = {"queryId": 1, "rowCount": 2, "cached": False, "message": "成功"}
        collect = AsyncMock(side_effect=[disconnected, result, disconnected, disconnected, disconnected, result])
        with patch.object(service, "collect", collect):
            await scheduler.run_task(tid, "schedule")
        dates = [call.args[2] for call in collect.await_args_list]
        with self.sessions() as db:
            task = db.get(XiamenTask, tid)
            days = scheduler.task_dates(task)
            self.assertEqual(dates, [days[0], days[0], days[1], days[1], days[1]])
            log = db.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed, log.offer_count, task.enabled), ("blocked", 1, 2, 1))
            first, failed = log.detail
            self.assertEqual(first["retryCount"], 1)
            self.assertEqual(failed["retryCount"], 2)
            self.assertIn("ERR_CONNECTION_CLOSED", failed["error"])
            self.assertNotIn("queryId", failed)
            self.assertEqual(task.retry_log_id, log.id)

    async def test_stop_during_transport_failure_prevents_next_attempt(self):
        tid = self.task()
        async def disconnect(*args, **kwargs):
            with self.sessions() as db:
                db.get(XiamenTask, tid).stop_requested = 1
                db.commit()
            raise service.CollectionStopped("连接关闭", "transient_network")
        collect = AsyncMock(side_effect=disconnect)
        with patch.object(service, "collect", collect):
            await scheduler.run_task(tid, "manual")
        collect.assert_awaited_once()
        with self.sessions() as db:
            log = db.query(XiamenTaskLog).one()
            self.assertEqual((log.status, log.completed), ("cancelled", 0))
    async def test_resume_only_unfinished_dates_on_same_day(self):
        tid=self.task()
        with self.sessions() as session:
            first_date=scheduler.task_dates(session.get(XiamenTask,tid))[0]
            snap=XiamenQuery(dpt='SHA',arr='MEL',flight_date=first_date,source='task',task_id=tid,mf_only=1,row_count=2)
            session.add(snap);session.flush()
            session.add(XiamenTaskLog(task_id=tid,trigger_type='manual',status='blocked',total=2,
                completed=1,offer_count=2,started_at=service.now_cn(),detail=[
                {'dpt':'SHA','arr':'MEL','flightDate':str(first_date),'queryId':snap.id,'rowCount':2}]))
            session.commit()
        fake=AsyncMock(return_value={'queryId':99,'rowCount':3,'cached':False,'message':'ok'})
        with patch.object(service,'collect',fake): await scheduler.run_task(tid,'manual')
        self.assertEqual(fake.await_count,1)
        self.assertEqual(fake.await_args.args[2],first_date+timedelta(days=1))
        with self.sessions() as session:
            log=session.query(XiamenTaskLog).order_by(XiamenTaskLog.id.desc()).first()
            self.assertEqual(log.completed,2)
            self.assertEqual(log.offer_count,5)
            self.assertTrue(log.detail[0]['resumed'])

    async def test_browser_collector_does_not_require_saved_cookie(self):
        from services.xiamenair import browser_client
        fake_gate=service.RequestGate()
        async def send(operation,*args):
            return (await operation()).json()
        fake_gate.send=send
        with patch.object(service,'gate',fake_gate), patch.object(browser_client,'enabled',return_value=True), patch.object(browser_client,'shopping',AsyncMock(return_value=httpx.Response(200,json=FIXTURE))) as shopping:
            result=await service.collect('SHA','MEL',date(2026,11,25))
            self.assertEqual(result['rowCount'],2)
            shopping.assert_awaited_once()

    async def test_browser_handover_preserves_cooldown_and_quota(self):
        from services.xiamenair import browser_client
        state=service.gate.state();state.update(count=7,blocked=True,cooldownUntil=service.time.time()+3600)
        service.gate.save(state)
        with patch.object(browser_client,'enabled',return_value=True), patch.object(browser_client,'call',AsyncMock(return_value={'maintenance':False})):
            result=self.client.post('/api/xiamenair/browser/mode',json={'maintenance':False})
            self.assertEqual(result.status_code,200)
        state=service.gate.state()
        self.assertFalse(state['blocked']);self.assertEqual(state['count'],7)
        self.assertGreater(state['cooldownUntil'],service.time.time())

    async def test_stop_before_task_sends_nothing(self):
        tid=self.task(stop_requested=1)
        fake=AsyncMock()
        with patch.object(service,'collect',fake):await scheduler.run_task(tid,'manual')
        fake.assert_not_awaited()
        with self.sessions() as s:self.assertEqual(s.query(XiamenTaskLog).one().status,'cancelled')
    async def test_fixed_dates_skip_past_and_expire(self):
        today=service.now_cn().date()
        tid=self.task(window_mode='fixed',fixed_date_from=today-timedelta(days=2),fixed_date_to=today-timedelta(days=1),enabled=1)
        fake=AsyncMock()
        with patch.object(service,'collect',fake):await scheduler.run_task(tid,'schedule')
        fake.assert_not_awaited()
        with self.sessions() as s:self.assertEqual(s.get(XiamenTask,tid).enabled,0)
    async def test_stop_clears_abandoned_queue_immediately(self):
        tid = self.task()
        with self.sessions() as db:
            db.add(XiamenTaskLog(task_id=tid, trigger_type="resume_log", status="queued", total=0, completed=0))
            db.commit()
        result = self.client.post(f"/api/xiamenair/tasks/{tid}/stop").json()
        self.assertIn("已停止", result["message"])
        with self.sessions() as db:
            self.assertEqual(db.get(XiamenTask, tid).status, "idle")
            self.assertEqual(db.query(XiamenTaskLog).one().status, "cancelled")

    async def test_queued_cancel_does_not_wait_for_running_task(self):
        tid = self.task(status="idle")
        lock = asyncio.Lock()
        await lock.acquire()
        with patch.object(scheduler, "_execution_lock", lock), patch.object(service, "collect", AsyncMock()) as collect:
            self.assertTrue(scheduler.enqueue(tid))
            job = scheduler._jobs[tid]
            await asyncio.sleep(0)
            result = await api.stop_task(tid, User(id=1, is_admin=1))
            self.assertIn("取消排队", result["message"])
            await asyncio.wait_for(job, 3)
            collect.assert_not_awaited()
        lock.release()
        with self.sessions() as s:self.assertEqual(s.query(XiamenTaskLog).one().status,'cancelled')


if __name__ == '__main__': unittest.main()

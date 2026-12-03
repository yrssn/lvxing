import asyncio
import unittest
from unittest.mock import AsyncMock, patch
import httpx
from fastapi import FastAPI, HTTPException
import auth
import browser_client
import local_browser as relay


class LocalBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = {}
        self.mock_config = patch.object(relay, 'config', side_effect=lambda: dict(self.cfg))
        self.mock_config.start()
        self.mock_save = patch('xiamenair.write_setting', side_effect=lambda key, value: self.cfg.update(value))
        self.mock_save.start()
        relay.pending.clear()
        relay.owner, relay.last_seen = '', 0
        app = FastAPI()
        app.include_router(relay.router)
        app.dependency_overrides[auth.require_admin] = lambda: object()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')

    async def asyncTearDown(self):
        await self.client.aclose()
        self.mock_config.stop()
        self.mock_save.stop()
        relay.pending.clear()
        relay.owner, relay.last_seen = '', 0

    async def connect(self):
        response = await self.client.post('/api/xiamenair/local/pair')
        key = response.json()['key']
        self.headers = {'Authorization': 'Bearer ' + key, 'X-Worker-ID': 'one'}
        self.assertNotIn(key, str(self.cfg))
        self.assertEqual((await self.client.get('/api/xiamenair/local/ping', headers=self.headers)).status_code, 200)

    async def test_default_server_and_offline_activation_rejected(self):
        self.assertFalse(relay.selected())
        response = await self.client.post('/api/xiamenair/local/mode', json={'mode':'local'})
        self.assertEqual(response.status_code, 409)
        with self.assertRaises(HTTPException):
            await relay.call('/query', {})

    async def test_pair_rotation_and_single_agent(self):
        await self.connect()
        other = dict(self.headers, **{'X-Worker-ID': 'two'})
        self.assertEqual((await self.client.get('/api/xiamenair/local/poll', headers=other)).status_code, 409)
        self.assertEqual((await self.client.get('/api/xiamenair/local/poll')).status_code, 401)
        await self.client.post('/api/xiamenair/local/pair')
        self.assertEqual((await self.client.get('/api/xiamenair/local/poll', headers=self.headers)).status_code, 401)

    async def test_query_roundtrip_dispatch_once_and_cleanup(self):
        await self.connect()
        job = asyncio.create_task(relay.call('/query', {'dpt':'SHA'}))
        await asyncio.sleep(0)
        response = await self.client.get('/api/xiamenair/local/poll', headers=self.headers)
        command = response.json()['commands'][0]
        self.assertEqual(command['body'], {'dpt':'SHA'})
        response = await self.client.get('/api/xiamenair/local/poll', headers=self.headers)
        self.assertEqual(response.json()['commands'], [])
        await self.client.post('/api/xiamenair/local/result/' + command['id'], headers=self.headers,
                               json={'status':200,'data':{'status':200,'data':{'success':True}}})
        self.assertTrue((await job)['data']['success'])
        self.assertFalse(relay.pending)

    async def test_cancellation_does_not_replay(self):
        await self.connect()
        job = asyncio.create_task(relay.call('/query', {}))
        await asyncio.sleep(0)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertFalse(relay.pending)

    async def test_switch_blocked_by_task_and_routes_local_only_when_selected(self):
        await self.connect()
        job = asyncio.create_task(asyncio.sleep(30))
        try:
            with patch('xiamen_scheduler._jobs', {1:job}):
                response = await self.client.post('/api/xiamenair/local/mode', json={'mode':'local'})
                self.assertEqual(response.status_code, 409)
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        response = await self.client.post('/api/xiamenair/local/mode', json={'mode':'local'})
        self.assertEqual(response.status_code, 200)
        with patch.object(relay, 'call', AsyncMock(return_value={'available':True})) as call:
            self.assertTrue(browser_client.enabled())
            self.assertTrue((await browser_client.call('/status'))['available'])
            call.assert_awaited_once_with('/status', None)
        await self.client.post('/api/xiamenair/local/mode', json={'mode':'server'})
        self.assertFalse(relay.selected())

    async def test_worker_error_propagates_without_hanging(self):
        await self.connect()
        job = asyncio.create_task(relay.call('/mode', {'maintenance':False}))
        await asyncio.sleep(0)
        command = (await self.client.get('/api/xiamenair/local/poll', headers=self.headers)).json()['commands'][0]
        await self.client.post('/api/xiamenair/local/result/' + command['id'], headers=self.headers,
                               json={'status':409,'data':{'detail':'等待验证码'}})
        with self.assertRaises(httpx.HTTPStatusError):
            await job
        self.assertFalse(relay.pending)

"""Offline integration coverage. Never contacts the airline or uses real tokens."""
import asyncio
import json
import os
from datetime import date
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
from services.xiamenair import browser_client
from services.xiamenair import local_browser
from services.xiamenair import miniapp
from routers import local_browser as relay_api, miniapp as miniapp_api
from services.xiamenair import collector as service
from models import Base, User, XiamenQuery

SAMPLE = dict(accessToken="test-token-only", uds="test-uds-only", device="test-device-only",
              userAgent="test-agent", av="7.0.0", os="ios",
              referer="https://servicewechat.com/wxf1c98c0261d2bcf5/775/page-frame.html")
FIXTURE = json.loads((Path(__file__).parent / 'fixtures/xiamen_shopping.json').read_text(encoding='utf-8'))


class MiniappTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.patches = [patch.object(db, 'SessionLocal', self.sessions),
                        patch.object(auth, 'get_jwt_secret', return_value='unit-test-secret'),
                        patch.object(service, 'gate', service.RequestGate())]
        for p in self.patches: p.start()
        app = FastAPI()
        app.include_router(miniapp_api.router); app.include_router(relay_api.router)
        app.dependency_overrides[auth.get_current_user] = lambda: User(id=1, is_admin=1)
        self.app = app
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        for p in reversed(self.patches): p.stop()
        self.engine.dispose()

    def save(self):
        r = self.client.put('/api/xiamenair/miniapp/settings', json=SAMPLE)
        self.assertEqual(r.status_code, 200, r.text)

    async def test_encrypt_and_no_echo_and_delete(self):
        self.save()
        stored = service.read_setting(miniapp.KEY)
        self.assertNotIn(SAMPLE['accessToken'], json.dumps(stored))
        self.assertEqual(miniapp.credentials(), SAMPLE)
        r = self.client.get('/api/xiamenair/miniapp/settings')
        self.assertTrue(r.json()['configured'])
        self.assertNotIn(SAMPLE['accessToken'], r.text)
        self.assertEqual(self.client.delete('/api/xiamenair/miniapp/settings').status_code, 200)
        self.assertFalse(miniapp.configured())

    async def test_admin_only(self):
        self.app.dependency_overrides[auth.get_current_user] = lambda: User(id=2, is_admin=0)
        for method in ['get', 'put', 'delete']:
            r = getattr(self.client, method)('/api/xiamenair/miniapp/settings', **({'json': SAMPLE} if method == 'put' else {}))
            self.assertEqual(r.status_code, 403)

    async def test_invalid_credentials_do_not_echo(self):
        for value in [dict(SAMPLE, uds='secret\r\nBad: injected'), dict(SAMPLE, accessToken='secret'*1000),
                      dict(SAMPLE, device=''), dict(SAMPLE, referer='https://example.com/')]:
            r = self.client.put('/api/xiamenair/miniapp/settings', json=value)
            self.assertIn(r.status_code, (400, 422))
            self.assertNotIn('secret', r.text)
        self.assertFalse(miniapp.configured())

    async def test_mode_requires_credentials_and_retains_other_endpoints(self):
        self.assertEqual(self.client.post('/api/xiamenair/local/mode', json={'mode':'miniapp'}).status_code, 409)
        self.save()
        self.assertEqual(self.client.post('/api/xiamenair/local/mode', json={'mode':'miniapp'}).status_code, 200)
        with patch.dict(os.environ, {'XIAMEN_COLLECTOR':'browser'}):
            self.assertFalse(browser_client.enabled())
            self.assertEqual(service.public_settings()['collector'], 'miniapp')
            self.assertEqual(self.client.delete('/api/xiamenair/miniapp/settings').status_code, 409)
            self.assertEqual(self.client.post('/api/xiamenair/local/mode', json={'mode':'server'}).status_code, 200)
            self.assertTrue(browser_client.enabled())
        self.assertTrue(miniapp.configured())

    async def test_busy_cannot_save_or_switch(self):
        async with service.gate.lock:
            self.assertEqual(self.client.put('/api/xiamenair/miniapp/settings', json=SAMPLE).status_code, 409)
            self.assertEqual(self.client.post('/api/xiamenair/local/mode', json={'mode':'miniapp'}).status_code, 409)

    async def test_transport_matches_captured_list_and_never_retries(self):
        self.save()
        requests = []
        def handler(request):
            requests.append(request)
            self.assertEqual(str(request.url), service.URL + '?preBusiness=0&type=I')
            body = json.loads(request.content)
            self.assertTrue(body['shoppingPreference']['flightPreference']['lowestFare'])
            self.assertNotIn('segments', body['itineraries'][0])
            self.assertEqual(body['itineraries'][0]['departureDate'], '2026-12-04')
            self.assertEqual(request.headers['channel'], 'WECHAT_MINIPROG')
            self.assertEqual(request.headers['access_token'], SAMPLE['accessToken'])
            self.assertNotIn('cookie', request.headers)
            return httpx.Response(429, json={'success':False, 'code':956100})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(miniapp.httpx, 'AsyncClient', return_value=client):
            r = await miniapp.shopping('SHA', 'MEL', date(2026,12,4))
        self.assertEqual(r.status_code, 429)
        self.assertEqual(len(requests), 1)

    async def test_channel_cache_isolation_and_save(self):
        self.save()
        async def send(operation, *args):
            return (await operation()).json()
        with patch.object(service.gate, 'send', side_effect=send), \
             patch.object(browser_client, 'shopping', AsyncMock(return_value=httpx.Response(200,json=FIXTURE))) as browser, \
             patch.object(miniapp, 'shopping', AsyncMock(return_value=httpx.Response(200,json=FIXTURE))) as mini, \
             patch.dict(os.environ, {'XIAMEN_COLLECTOR':'browser'}):
            a = await service.collect('SHA','MEL',date(2026,11,25))
            service.write_setting(local_browser.KEY, {'mode':'miniapp'})
            b = await service.collect('SHA','MEL',date(2026,11,25))
            c = await service.collect('SHA','MEL',date(2026,11,25))
            self.assertFalse(b['cached']); self.assertTrue(c['cached'])
            self.assertNotEqual(a['queryId'], b['queryId'])
            self.assertGreater(b['rowCount'], 0)
            self.assertEqual(browser.await_count, 1); self.assertEqual(mini.await_count, 1)
            with self.sessions() as s:
                self.assertEqual(s.get(XiamenQuery, b['queryId']).source, 'mini_man')

    async def test_expired_miniapp_never_calls_browser_login(self):
        self.save()
        service.write_setting(local_browser.KEY, {'mode':'miniapp'})
        with patch.object(service.gate, 'send', AsyncMock(side_effect=service.CollectionStopped('厦航要求重新认证','session'))), \
             patch.object(browser_client, 'call', AsyncMock()) as login:
            with self.assertRaises(service.CollectionStopped):
                await service.collect('SHA','MEL',date(2026,11,25))
            login.assert_not_awaited()

    async def test_saving_credentials_preserves_cooldown_and_count(self):
        state = service.gate.state()
        state.update(count=10, blocked=True, errorKind='risk', cooldownUntil=service.time.time()+3600)
        service.gate.save(state)
        self.save()
        self.assertEqual(service.gate.state(), state)

    async def test_corrupt_ciphertext_fails_without_exposing_it(self):
        service.write_setting(miniapp.KEY, {'encrypted':'invalid-private-data'})
        with self.assertRaises(service.CollectionStopped) as exc:
            miniapp.credentials()
        self.assertNotIn('invalid-private-data', str(exc.exception))

"""Warnings near you, what gets announced, feed health, and phone push.

The fixture is every Tornado Warning message the NWS sent for the Carolinas on
2026-12-10, when two warnings covered parts of Mecklenburg County but none covered
termwx's point in uptown Charlotte, so the point query alone showed nothing.
"""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta

import pytest
from conftest import FIXTURES, FakeHttp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from termwx import alerts as AL
from termwx import nearby as NB
from termwx.api import nws
from termwx.config import Config
from termwx.models import Location
from termwx.web import push as WP

CLT = Location("Charlotte", 35.2271, -80.8431, "North Carolina", "United States", "US", "America/New_York")
MI = NB.KM_PER_MI
DEC10 = json.loads((FIXTURES / "nws_torw_2026_12_10.json").read_text())
EMPTY = {"type": "FeatureCollection", "features": []}


def active_at(when: str) -> dict:
    """The alerts the NWS would list as active at `when` (HH:MM local): each warning's latest messages."""
    latest: dict[str, str] = {}
    for f in DEC10["features"]:
        p = f["properties"]
        key = p["parameters"]["VTEC"][0].split(".")[2:6]
        if p["sent"][11:16] <= when:
            latest[".".join(key)] = p["sent"]
    feats = [f for f in DEC10["features"]
             if latest.get(".".join(f["properties"]["parameters"]["VTEC"][0].split(".")[2:6])) == f["properties"]["sent"]]
    return {"type": "FeatureCollection", "features": feats}


class AlertsHttp(FakeHttp):
    """The point query answers `point`; the area query answers `area` (or raises it)."""

    def __init__(self, point=EMPTY, area=EMPTY):
        super().__init__()
        self.point, self.area = point, area

    async def get_json(self, url, params=None, headers=None, cache=True):
        self.calls.append((url, params))
        if "alerts/active" in url:
            answer = self.area if (params or {}).get("area") else self.point
            if isinstance(answer, Exception):
                raise answer
            return answer, False
        return await super().get_json(url, params, headers, cache)


# ── nearby ───────────────────────────────────────────────────────────────────
def test_distance_bearing_and_county():
    square = [[(35.0, -81.0), (35.0, -80.9), (35.1, -80.9), (35.1, -81.0)]]
    assert NB.distance_to(35.05, -80.95, square) == (0.0, 0.0)
    km, brg = NB.distance_to(35.2, -80.95, square)  # 0.1° north of the square's top edge
    assert km == pytest.approx(11.1, abs=0.2) and brg == pytest.approx(180, abs=1)
    assert NB.compass(brg) == "S" and NB.compass(350) == "N" and NB.compass(112) == "ESE"
    assert NB.distance_to(35.0, -80.0, []) is None
    assert NB.home_county(35.2271, -80.8431) == 37119  # Mecklenburg
    assert NB.home_county(34.9249, -81.0251) == 45091  # York, SC
    assert NB.home_county(33.0, -70.0) is None  # at sea
    assert set(NB.states_around(35.2271, -80.8431, 40)) >= {"NC", "SC"}


def test_dec10_point_query_alone_saw_nothing_nearby_sees_both_mecklenburg_warnings():
    alerts = nws.parse_alerts(active_at("18:10"))
    assert {a.event for a in alerts} == {"Tornado Warning"}
    assert all(NB.distance_to(35.2271, -80.8431, a.polygons)[0] > 0 for a in alerts)  # none over uptown
    near = NB.nearby(alerts, 35.2271, -80.8431, 25 * MI)
    by_key = {AL.vtec(a)[1]: a for a in near}
    meck = by_key["KGSP.TO.W.0019"]
    assert meck.in_county and meck.is_nearby
    assert 10 <= meck.distance_km / MI <= 12 and NB.compass(meck.bearing) == "S"  # its nearest edge
    assert AL.where_text(meck) == f"{meck.distance_km / MI:.0f} mi {NB.compass(meck.bearing)} of you, in your county"
    assert AL.where_text(meck, "metric").endswith("km " + NB.compass(meck.bearing) + " of you, in your county")
    assert "KCAE.TO.W.0018" in by_key and not by_key["KCAE.TO.W.0018"].in_county  # Lancaster, SC: 11 mi away
    assert NB.nearby(alerts, 35.2271, -80.8431, 1.0) == [meck]  # too far for 1 km, but it names your county


def test_dec10_replay_announces_each_warning_once():
    """Every message time that day: what termwx would have announced (nearby 25 mi)."""
    times = sorted({f["properties"]["sent"][11:16] for f in DEC10["features"]})
    sent: set[str] = set()
    heard = []
    for t in times:
        alerts = NB.nearby(nws.parse_alerts(active_at(t)), 35.2271, -80.8431, 25 * MI)
        for k, a in AL.to_announce(nws.sort_alerts(alerts), sent):
            sent.add(k)
            heard.append((t, AL.vtec(a)[1], AL.where_text(a)))
    assert [(t, k) for t, k, _ in heard] == [
        ("16:47", "KGSP.TO.W.0017"),  # Cleveland/Cherokee/York, 22 mi WSW
        ("17:35", "KGSP.TO.W.0018"),  # Mecklenburg/York
        ("17:54", "KCAE.TO.W.0018"),  # Lancaster, SC
        ("18:06", "KGSP.TO.W.0019"),  # Mecklenburg/Union
    ]
    assert "in your county" in heard[1][2] and "in your county" in heard[3][2]
    assert "in your county" not in heard[0][2]


async def test_fetch_alerts_adds_nearby_and_reports_failures():
    http = AlertsHttp(point=EMPTY, area=active_at("17:40"))
    res = await nws.fetch_alerts(http, CLT, 25 * MI)
    assert [AL.vtec(a)[1] for a in res.alerts] == ["KGSP.TO.W.0018", "KGSP.TO.W.0017"]
    assert not res.stale and not res.error
    area = next(p for u, p in http.calls if p and p.get("area"))
    assert set(area["area"].split(",")) >= {"NC", "SC"} and area["status"] == "actual"
    # nearby off: one request, nothing shown (what happened on Dec 10)
    http = AlertsHttp(point=EMPTY, area=active_at("17:40"))
    assert (await nws.fetch_alerts(http, CLT, 0)).alerts == [] and len(http.calls) == 1
    # the area query failing doesn't hide the point's alerts, but says so
    from termwx.api.http import FetchError

    res = await nws.fetch_alerts(AlertsHttp(point=active_at("17:40"), area=FetchError("timed out")), CLT, 25 * MI)
    assert res.alerts and res.stale and "nearby warnings: timed out" in res.error


def test_cancel_messages_are_not_active_alerts():
    alerts = nws.parse_alerts(active_at("17:50"))
    assert all(a.message_type != "Cancel" for a in alerts)
    assert [a.area for a in alerts if AL.vtec(a)[1] == "KGSP.TO.W.0018"] == ["York, SC"]


# ── what to announce ─────────────────────────────────────────────────────────
def _warning(action="NEW", detection="RADAR INDICATED", damage="", near=True, event="Tornado Warning"):
    a = nws.parse_alerts({"features": [{"id": "x", "properties": {
        "id": f"x-{action}-{detection}-{damage}-{near}", "event": event, "severity": "Extreme", "status": "Actual",
        "messageType": "Alert", "areaDesc": "Mecklenburg, NC",
        "parameters": {"VTEC": [f"/O.{action}.KGSP.TO.W.0019.261210T2306Z-261210T2345Z/"],
                       "tornadoDetection": [detection], "tornadoDamageThreat": [damage] if damage else []}}}]})[0]
    if near:
        a.distance_km, a.bearing = 17.9, 150.0
    return a


def test_announce_keys():
    sent: set[str] = set()
    first = AL.to_announce([_warning()], sent)
    assert len(first) == 1 and first[0][0].startswith("KGSP.TO.W.0019|")
    sent.update(k for k, _ in first)
    assert AL.to_announce([_warning("CON")], sent) == []  # a routine update: not news
    assert len(AL.to_announce([_warning("CON", "OBSERVED")], sent)) == 1  # now a confirmed tornado: news
    assert len(AL.to_announce([_warning("CON", damage="CONSIDERABLE")], sent)) == 1
    assert len(AL.to_announce([_warning("CON", near=False)], sent)) == 1  # it reached you: news
    sent.add(AL.announce_key(_warning("CON", near=False)))
    assert AL.to_announce([_warning("CON")], sent) == []  # …and passing by again after that isn't
    assert AL.announce_key(_warning("EXP")) is None and AL.announce_key(_warning("CAN")) is None


def test_notice_text():
    n = AL.notice(_warning("NEW", "OBSERVED", "CONSIDERABLE"), "Charlotte")
    assert n.title == "⚠ Tornado Warning" and n.urgent and n.tag == "KGSP.TO.W.0019"
    assert n.body.startswith("11 mi SSE of you") and "Observed · Considerable" in n.body and "Mecklenburg, NC" in n.body
    over = AL.notice(_warning("CON", near=False), "Charlotte")
    assert over.title == "⚠ Tornado Warning (update)" and over.body.startswith("covers Charlotte")
    assert not AL.notice(_warning(event="Flood Advisory"), "x").urgent


def test_health():
    now = datetime(2026, 12, 10, 17, 0).astimezone()
    start = now - timedelta(hours=1)
    assert AL.health(now - timedelta(seconds=20), start, now) == ("checked just now", False)
    assert AL.health(now - timedelta(minutes=4), start, now) == ("checked 4 min ago", False)
    text, bad = AL.health(now - timedelta(minutes=14), start, now)
    assert bad and text == "⚠ no answer from the NWS for 14 min: alerts may be missing"
    assert AL.health(None, now - timedelta(minutes=2), now) == ("checking…", False)
    text, bad = AL.health(None, now - timedelta(minutes=75), now)
    assert bad and "in 1 h 15 min" in text


def test_nearby_setting_round_trips(tmp_path):
    cfg = Config(path=tmp_path / "c.toml")
    assert cfg.nearby_mi == 25
    cfg.nearby_mi = 10
    cfg.save()
    assert Config.load(cfg.path).nearby_mi == 10
    (tmp_path / "c.toml").write_text("nearby_mi = 900\n")
    assert Config.load(cfg.path).nearby_mi == 100


# ── web push ─────────────────────────────────────────────────────────────────
def _subscriber():
    """A browser's side of a subscription: its key pair and auth secret."""
    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    sub = {"endpoint": f"https://push.example.net/{os.urandom(4).hex()}",
           "keys": {"p256dh": WP.b64u(WP._point(key.public_key())), "auth": WP.b64u(auth)}}
    return sub, key, auth


def _decrypt(body: bytes, key, auth: bytes) -> bytes:
    """RFC 8291 from the receiving end. (termwx's output was also checked against http_ece by hand.)"""
    salt, idlen = body[:16], body[20]
    as_point = body[21:21 + idlen]
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_point))
    ua_point = WP._point(key.public_key())
    ikm = HKDF(hashes.SHA256(), 32, salt=auth, info=b"WebPush: info\x00" + ua_point + as_point).derive(shared)
    cek = HKDF(hashes.SHA256(), 16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
    plain = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


def test_encrypt_and_vapid():
    sub, key, auth = _subscriber()
    body = WP.encrypt(b'{"hi": 1}', sub["keys"]["p256dh"], sub["keys"]["auth"])
    assert _decrypt(body, key, auth) == b'{"hi": 1}'
    with pytest.raises(ValueError):
        WP.encrypt(b"x" * 5000, sub["keys"]["p256dh"], sub["keys"]["auth"])
    server = ec.generate_private_key(ec.SECP256R1())
    head = WP.vapid_authorization("https://web.push.apple.com/QK2/abc", server, now=1000)
    token, k = head.removeprefix("vapid t=").split(", k=")
    h, c, s = token.split(".")
    assert json.loads(WP.unb64u(c)) == {"aud": "https://web.push.apple.com", "exp": 1000 + WP.TOKEN_S, "sub": WP.SUBJECT}
    raw = WP.unb64u(s)
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), WP.unb64u(k))
    pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
               f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))


class FakePushService:
    """Records what the push service received; answers with `status` (per endpoint, or for all)."""

    def __init__(self, status=201):
        self.status = status
        self.got: list[tuple[str, bytes, dict]] = []

    async def __call__(self, url, body, headers):
        self.got.append((url, body, headers))
        return self.status.get(url, 201) if isinstance(self.status, dict) else self.status


async def test_push_service_store_and_send(tmp_path):
    post = FakePushService()
    svc = WP.PushService(tmp_path, post)
    sub, key, auth = _subscriber()
    assert not svc.subscribe({"endpoint": "http://insecure", "keys": sub["keys"]})
    assert not svc.subscribe({**sub, "keys": {"p256dh": "AAAA", "auth": sub["keys"]["auth"]}})
    assert svc.subscribe(sub, "Pixel") and svc.has(sub["endpoint"])
    for p in (tmp_path / "push.json", tmp_path / "push_vapid.pem"):
        if p.exists():
            assert stat.S_IMODE(p.stat().st_mode) == 0o600
    pub = svc.public_key
    assert stat.S_IMODE((tmp_path / "push_vapid.pem").stat().st_mode) == 0o600
    n = await svc.send(AL.Notice("⚠ Tornado Warning", "11 mi SSE of you", "KGSP.TO.W.0019", True))
    assert n == 1
    url, body, headers = post.got[0]
    assert url == sub["endpoint"] and headers["Urgency"] == "high" and headers["TTL"] == str(WP.TTL_S)
    assert headers["Content-Encoding"] == "aes128gcm" and len(headers["Topic"]) <= 32
    assert json.loads(_decrypt(body, key, auth)) == {"title": "⚠ Tornado Warning", "body": "11 mi SSE of you",
                                                     "tag": "KGSP.TO.W.0019", "url": "/#alerts", "urgent": True}
    svc.mark_sent(["k1"])
    again = WP.PushService(tmp_path, post)  # a restart keeps subscriptions, key and what went out
    assert again.public_key == pub and again.has(sub["endpoint"]) and again.was_sent("k1")
    gone = FakePushService(status={sub["endpoint"]: 410})
    again._post = gone
    assert await again.send(WP.Message("t", "b")) == 0 and not again.subscriptions  # unsubscribed: dropped
    assert not WP.PushService(tmp_path, post).subscriptions
    long = WP.Message("t", "x" * 10000).payload()
    assert len(long) <= WP.MAX_PAYLOAD and json.loads(long)["body"].endswith("…")


async def test_hub_pushes_new_warnings_once_and_outages(tmp_path):
    from termwx.hub import Hub

    cfg = Config(path=tmp_path / "config.toml", location=CLT, nearby_mi=25)
    http = AlertsHttp(point=EMPTY, area=active_at("17:40"))
    hub = Hub(cfg, http=http, sat_cache=tmp_path / "sats.json")
    post = FakePushService()
    hub.push = WP.PushService(tmp_path, post)
    hub.location = CLT
    await hub.load_alerts()  # nobody subscribed: nothing sent, nothing marked
    await asyncio_sleep()
    assert post.got == [] and not hub.push.sent
    sub, key, auth = _subscriber()
    hub.push.subscribe(sub)
    await hub.load_alerts()
    await asyncio_sleep()
    titles = [json.loads(_decrypt(b, key, auth))["title"] for _, b, _ in post.got]
    assert titles == ["⚠ Tornado Warning"]  # 0018, in your county (0017 had expired by 17:40)
    bodies = [json.loads(_decrypt(b, key, auth))["body"] for _, b, _ in post.got]
    assert "in your county" in bodies[0]
    await hub.load_alerts()
    await asyncio_sleep()
    assert len(post.got) == 1  # same warning: quiet
    hub.alerts_ok_at = datetime.now().astimezone()
    assert hub.alerts_health() == ("checked just now", False)
    # the NWS stops answering for 20 minutes: one push about it, then one when it's back
    from termwx.api.http import FetchError

    http.point = FetchError("timed out")
    hub.alerts_ok_at = datetime.now().astimezone() - timedelta(minutes=20)
    await hub.load_alerts()
    await hub.load_alerts()
    await asyncio_sleep()
    titles = [json.loads(_decrypt(b, key, auth))["title"] for _, b, _ in post.got[1:]]
    assert titles == ["termwx can't reach the NWS"]
    assert hub.alerts_health()[1]
    http.point = EMPTY
    await hub.load_alerts()
    await asyncio_sleep()
    assert json.loads(_decrypt(post.got[-1][1], key, auth))["title"] == "termwx: NWS alerts are back"
    assert not hub.alerts_health()[1]


async def asyncio_sleep():
    import asyncio

    for _ in range(3):
        await asyncio.sleep(0)


def test_web_push_routes_and_alerts_page(tmp_path):
    from starlette.testclient import TestClient
    from test_web import POST

    from termwx.hub import Hub
    from termwx.web.server import create_app

    cfg = Config(path=tmp_path / "config.toml", location=CLT, nearby_mi=25)
    hub = Hub(cfg, http=AlertsHttp(point=EMPTY, area=active_at("18:10")), sat_cache=tmp_path / "sats.json",
              save_config=True)
    post = FakePushService()
    hub.push = WP.PushService(tmp_path, post)
    with TestClient(create_app(hub)) as client:
        client.hub = hub
        key = client.get("/push/key").json()
        assert key["available"] and len(WP.unb64u(key["key"])) == 65
        sub, k, auth = _subscriber()
        assert client.post("/api/push/subscribe", json={"subscription": sub}).status_code == 403  # no header
        r = client.post("/api/push/subscribe", json={"subscription": sub, "label": "phone"}, headers=POST).json()
        assert r["subscribed"] and r["delivered"] and r["devices"] == 1
        assert json.loads(_decrypt(post.got[0][1], k, auth))["title"] == "termwx alerts are on"
        assert client.post("/api/push/status", json={"endpoint": sub["endpoint"]}, headers=POST).json()["subscribed"]
        assert client.post("/api/push/test", json={"endpoint": sub["endpoint"]}, headers=POST).json()["delivered"]
        assert client.post("/api/push/subscribe", json={"subscription": {"endpoint": "x"}}, headers=POST).status_code == 400
        page = client.get("/p/alerts").text
        assert 'id="push-card" data-push="on"' in page and "Tornado Warning" in page and "in your county" in page
        assert 'data-miles="25" aria-pressed="true"' in page
        assert client.post("/api/alerts/nearby", json={"miles": 10}, headers=POST).json()["ok"]
        assert Config.load(cfg.path).nearby_mi == 10
        assert client.post("/api/alerts/nearby", json={"miles": 500}, headers=POST).status_code == 400
        r = client.post("/api/push/unsubscribe", json={"endpoint": sub["endpoint"]}, headers=POST).json()
        assert not r["subscribed"] and r["devices"] == 0
        hub.alerts_ok_at = datetime.now().astimezone() - timedelta(minutes=30)
        assert "alerts may be missing" in client.get("/f/topbar").text
        sw = client.get("/sw.js").text
        assert 'addEventListener("push"' in sw and "notificationclick" in sw and "pushsubscriptionchange" in sw

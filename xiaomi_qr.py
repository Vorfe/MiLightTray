from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

from Crypto.Cipher import ARC4
from PIL import Image
import qrcode
import requests

# 支持的小米云常用区域
SERVERS: list[tuple[str, str]] = [
    ("cn", "中国大陆 (cn)"),
    ("de", "欧洲 (de)"),
    ("sg", "新加坡 (sg)"),
    ("us", "美国 (us)"),
    ("tw", "中国台湾 (tw)"),
    ("ru", "俄罗斯 (ru)"),
    ("in", "印度 (in)"),
    ("i2", "印度/国际 (i2)"),
]

_LIGHT_KEYWORDS = (
    "light",
    "lamp",
    "bulb",
    "ceiling",
    "strip",
    "挂灯",
    "台灯",
    "吸顶灯",
    "灯",
)


@dataclass(frozen=True)
class XiaomiDevice:
    did: str
    name: str
    ip: str
    token: str
    model: str
    is_online: bool

    @property
    def is_likely_light(self) -> bool:
        hay = f"{self.model} {self.name}".lower()
        return any(k in hay for k in _LIGHT_KEYWORDS)


class QrLoginCancelled(Exception):
    pass


class QrLoginExpired(Exception):
    pass


class XiaomiQrClient:
    """一次性小米扫码登录 + 设备列表拉取（全程内存运行，不落盘任何账号/Cookie/ssecurity）。"""

    def __init__(self) -> None:
        self._agent = self._generate_agent()
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": self._agent})
        self._user_id: str | None = None
        self._ssecurity: str | None = None
        self._service_token: str | None = None

    def clear_sensitive_state(self) -> None:
        self._user_id = None
        self._ssecurity = None
        self._service_token = None
        try:
            self._session.cookies.clear()
            self._session.close()
        except Exception:
            pass

    @staticmethod
    def _generate_agent() -> str:
        agent_id = "".join(chr(random.randint(65, 69)) for _ in range(13))
        random_text = "".join(chr(random.randint(97, 122)) for _ in range(18))
        return f"{random_text}-{agent_id} APP/com.xiaomi.mihome APPV/10.5.201"

    @staticmethod
    def _generate_nonce(millis: int) -> str:
        nonce_bytes = os.urandom(8) + (int(millis / 60000)).to_bytes(4, byteorder="big")
        return base64.b64encode(nonce_bytes).decode("utf-8")

    @staticmethod
    def _to_json(response_text: str) -> dict:
        return json.loads(response_text.replace("&&&START&&&", ""))

    @staticmethod
    def _get_api_url(country: str) -> str:
        return "https://" + ("" if country == "cn" else f"{country}.") + "api.io.mi.com/app"

    def _signed_nonce(self, nonce: str) -> str:
        assert self._ssecurity is not None
        digest = hashlib.sha256(base64.b64decode(self._ssecurity) + base64.b64decode(nonce)).digest()
        return base64.b64encode(digest).decode("utf-8")

    @staticmethod
    def _generate_enc_signature(url: str, method: str, signed_nonce: str, params: dict[str, str]) -> str:
        parts = [method.upper(), url.split("com", 1)[1].replace("/app/", "/")]
        for k, v in params.items():
            parts.append(f"{k}={v}")
        parts.append(signed_nonce)
        digest = hashlib.sha1("&".join(parts).encode("utf-8")).digest()
        return base64.b64encode(digest).decode("utf-8")

    @staticmethod
    def _encrypt_rc4(password_b64: str, payload: str) -> str:
        cipher = ARC4.new(base64.b64decode(password_b64))
        cipher.encrypt(bytes(1024))
        return base64.b64encode(cipher.encrypt(payload.encode("utf-8"))).decode("utf-8")

    @staticmethod
    def _decrypt_rc4(password_b64: str, payload_b64: str) -> bytes:
        cipher = ARC4.new(base64.b64decode(password_b64))
        cipher.encrypt(bytes(1024))
        return cipher.encrypt(base64.b64decode(payload_b64))

    def _generate_enc_params(
        self, url: str, method: str, signed_nonce: str, nonce: str, params: dict[str, str]
    ) -> dict[str, str]:
        p = dict(params)
        p["rc4_hash__"] = self._generate_enc_signature(url, method, signed_nonce, p)
        for k, v in list(p.items()):
            p[k] = self._encrypt_rc4(signed_nonce, v)
        p.update(
            {
                "signature": self._generate_enc_signature(url, method, signed_nonce, p),
                "ssecurity": str(self._ssecurity),
                "_nonce": nonce,
            }
        )
        return p

    def create_qr_session(self) -> tuple[Image.Image, str, str, int]:
        """请求二维码登录会话，返回 (PIL 二维码图, login_url, long_polling_url, timeout_sec)。"""
        url = "https://account.xiaomi.com/longPolling/loginUrl"
        params = {
            "_qrsize": "480",
            "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
            "callback": "https://sts.api.io.mi.com/sts",
            "_hasLogo": "false",
            "sid": "xiaomiio",
            "serviceParam": "",
            "_locale": "zh_CN",
            "_dc": str(int(time.time() * 1000)),
        }
        resp = self._session.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = self._to_json(resp.text)
        if "qr" not in data or "lp" not in data:
            raise RuntimeError("未能从小米服务器获取登录二维码")

        login_url = str(data.get("loginUrl", ""))
        qr_url = str(data["qr"])
        lp_url = str(data["lp"])
        timeout_sec = int(data.get("timeout", 180) or 180)

        # 优先直接根据 loginUrl 本地渲染高清二维码，失败再回退下载图片
        qr_img: Image.Image | None = None
        if login_url:
            try:
                qr = qrcode.QRCode(border=2, box_size=10)
                qr.add_data(login_url)
                qr.make(fit=True)
                qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            except Exception:
                qr_img = None

        if qr_img is None:
            img_resp = self._session.get(qr_url, timeout=15)
            img_resp.raise_for_status()
            qr_img = Image.open(io.BytesIO(img_resp.content)).convert("RGB")

        return qr_img, login_url, lp_url, timeout_sec

    def wait_for_scan_and_login(
        self,
        lp_url: str,
        timeout_sec: int,
        cancel_event: threading.Event,
    ) -> None:
        """长轮询等待手机确认登录，并换取内存中的 serviceToken / ssecurity。"""
        start = time.monotonic()
        auth_data: dict | None = None

        while not cancel_event.is_set():
            elapsed = time.monotonic() - start
            if elapsed >= timeout_sec:
                raise QrLoginExpired("二维码已过期")

            req_timeout = min(6.0, max(1.0, timeout_sec - elapsed))
            try:
                resp = self._session.get(lp_url, timeout=req_timeout)
            except requests.exceptions.Timeout:
                continue
            except requests.exceptions.RequestException as exc:
                raise RuntimeError(f"等待扫码网络异常: {type(exc).__name__}") from exc

            if resp.status_code == 200:
                parsed = self._to_json(resp.text)
                if "location" in parsed and "ssecurity" in parsed and "userId" in parsed:
                    auth_data = parsed
                    break
                # 某些情况下 200 但未确认，短暂休眠避免空转
                time.sleep(0.5)
            elif resp.status_code in (401, 403, 410):
                raise QrLoginExpired("二维码已失效")
            else:
                time.sleep(1.0)

        if cancel_event.is_set() or auth_data is None:
            raise QrLoginCancelled()

        self._user_id = str(auth_data["userId"])
        self._ssecurity = str(auth_data["ssecurity"])
        location = str(auth_data["location"])

        sts_resp = self._session.get(
            location,
            headers={"content-type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        sts_resp.raise_for_status()
        service_token = sts_resp.cookies.get("serviceToken") or self._session.cookies.get("serviceToken")
        if not service_token:
            raise RuntimeError("未能获取 serviceToken，请重试扫码")
        self._service_token = str(service_token)

    def _call_api(self, url: str, params: dict[str, str]) -> dict:
        if not (self._user_id and self._ssecurity and self._service_token):
            raise RuntimeError("尚未完成扫码登录")

        headers = {
            "Accept-Encoding": "identity",
            "User-Agent": self._agent,
            "Content-Type": "application/x-www-form-urlencoded",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }
        cookies = {
            "userId": self._user_id,
            "yetAnotherServiceToken": self._service_token,
            "serviceToken": self._service_token,
            "locale": "zh_CN",
            "timezone": "GMT+08:00",
            "is_daylight": "0",
            "dst_offset": "0",
            "channel": "MI_APP_STORE",
        }
        nonce = self._generate_nonce(round(time.time() * 1000))
        signed_nonce = self._signed_nonce(nonce)
        fields = self._generate_enc_params(url, "POST", signed_nonce, nonce, params)
        resp = self._session.post(url, headers=headers, cookies=cookies, params=fields, timeout=15)
        resp.raise_for_status()
        decoded = self._decrypt_rc4(self._signed_nonce(fields["_nonce"]), resp.text)
        return json.loads(decoded.decode("utf-8"))

    def fetch_devices(self, country: str) -> list[XiaomiDevice]:
        """拉取指定区域的米家设备列表（含家庭共享设备）。"""
        api_base = self._get_api_url(country)
        homes_resp = self._call_api(
            api_base + "/v2/homeroom/gethome",
            {"data": '{"fg": true, "fetch_share": true, "fetch_share_dev": true, "limit": 300, "app_ver": 7}'},
        )
        home_list = ((homes_resp.get("result") or {}).get("homelist")) or []
        seen_dids: set[str] = set()
        devices: list[XiaomiDevice] = []

        def _collect(raw_items: list[dict]) -> None:
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                did = str(item.get("did", "")).strip()
                if not did or did in seen_dids:
                    continue
                token = str(item.get("token", "")).strip()
                if not re.fullmatch(r"[0-9a-fA-F]{32}", token):
                    continue
                seen_dids.add(did)
                devices.append(
                    XiaomiDevice(
                        did=did,
                        name=str(item.get("name", "")).strip() or "未命名设备",
                        ip=str(item.get("localip", "")).strip(),
                        token=token,
                        model=str(item.get("model", "")).strip().lower(),
                        is_online=bool(item.get("isOnline", False)),
                    )
                )

        if home_list:
            for home in home_list:
                home_id = home.get("id")
                owner_id = home.get("uid") or self._user_id
                if not home_id or not owner_id:
                    continue
                dev_resp = self._call_api(
                    api_base + "/v2/home/home_device_list",
                    {
                        "data": json.dumps(
                            {
                                "home_owner": int(owner_id),
                                "home_id": int(home_id),
                                "limit": 200,
                                "get_split_device": True,
                                "support_smart_home": True,
                            }
                        )
                    },
                )
                raw = ((dev_resp.get("result") or {}).get("device_info")) or []
                _collect(raw)

        # 回退：如果 homelist 未返回设备，尝试 /home/device_list
        if not devices:
            dev_resp = self._call_api(
                api_base + "/home/device_list",
                {"data": '{"getVirtualModel":false,"getHuamiDevices":0}'},
            )
            raw = ((dev_resp.get("result") or {}).get("list")) or []
            _collect(raw)

        # 优先把灯具/挂灯与在线设备排在前面
        devices.sort(key=lambda d: (not d.is_likely_light, not d.is_online, d.name.lower()))
        return devices


def fetch_devices_via_qr(
    country: str,
    cancel_event: threading.Event,
    on_qr_ready: Callable[[Image.Image], None],
    on_status: Callable[[str], None],
) -> list[XiaomiDevice]:
    """完整的一次性扫码流程：支持过期自动刷新、随时取消、结束后立刻清除内存凭证。"""
    client = XiaomiQrClient()
    try:
        while not cancel_event.is_set():
            on_status("正在生成登录二维码...")
            qr_img, _login_url, lp_url, timeout_sec = client.create_qr_session()
            if cancel_event.is_set():
                raise QrLoginCancelled()

            on_qr_ready(qr_img)
            on_status("请使用米家 App 扫码登录（仅用于读取本地局域网 Token，不保存账号信息）")
            try:
                client.wait_for_scan_and_login(lp_url, timeout_sec, cancel_event)
                break
            except QrLoginExpired:
                if cancel_event.is_set():
                    raise QrLoginCancelled()
                on_status("二维码已过期，正在自动刷新...")
                continue

        if cancel_event.is_set():
            raise QrLoginCancelled()

        on_status("扫码成功，正在读取设备列表...")
        return client.fetch_devices(country)
    finally:
        client.clear_sensitive_state()

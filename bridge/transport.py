"""HTTPS only. Do not follow redirects or print remote error bodies."""
import base64
import http.client
import json
import secrets
from urllib.parse import urlsplit


def post(url, token, body, headers=None):
    dest = urlsplit(url)
    if (dest.scheme != "https" or not dest.hostname or dest.username is not None
            or dest.query or dest.fragment or not token.strip()):
        raise ValueError("invalid HTTPS endpoint or credential")
    conn = http.client.HTTPSConnection(dest.hostname, dest.port, timeout=60)
    try:
        conn.request("POST", dest.path or "/", json.dumps(body).encode(), {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
            **(headers or {}),
        })
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError("request failed")
        data = json.loads(response.read(4_194_305))
        if not isinstance(data, dict):
            raise ValueError("invalid response")
        return data
    except http.client.HTTPException:
        raise RuntimeError("transport error") from None
    finally:
        conn.close()


def model(url, token, name):
    def generate(messages):
        result = post(url, token, {"model": name, "messages": messages, "stream": False})
        try:
            return result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ValueError("missing content") from None
    return generate


def ilink(token, method, payload):
    uin = base64.b64encode(str(secrets.randbits(32)).encode()).decode()
    data = post("https://ilinkai.weixin.qq.com/ilink/bot/" + method, token,
                {**payload, "base_info": {"channel_version": "3.0.1/wechat-ai-bridge-0.1.0",
                                         "bot_agent": "WeChatAIBridge/0.1.0"}},
                {"AuthorizationType": "ilink_bot_token", "X-WECHAT-UIN": uin,
                 "iLink-App-Id": "bot", "iLink-App-ClientVersion": "196609"})
    if data.get("ret", 0) != 0 or data.get("errcode", 0):
        raise RuntimeError("WeChat rejected request")
    return data

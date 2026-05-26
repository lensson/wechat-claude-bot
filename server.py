import hashlib
import os
import time
import xml.etree.ElementTree as ET

import requests
from anthropic import Anthropic
from dotenv import load_dotenv
from flask import Flask, request, Response

load_dotenv()
app = Flask(__name__)

# --- Config ---
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
ANTHROPIC_BASE_URL = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")
WECHAT_TOKEN = os.environ["WECHAT_TOKEN"]
# Optional: WeChat Customer Service API credentials for async replies
WECHAT_APP_ID = os.environ.get("WECHAT_APP_ID")
WECHAT_APP_SECRET = os.environ.get("WECHAT_APP_SECRET")

client = Anthropic(api_key=ANTHROPIC_API_KEY, base_url=ANTHROPIC_BASE_URL)

# In-memory access token cache (reset on restart)
_access_token_cache = {"token": None, "expires_at": 0}

# Dedup cache: skip duplicate WeChat retries (signature → last reply)
_dedup_cache = {}


# --- WeChat Signature Verification ---
def verify_signature(signature, timestamp, nonce):
    tmp = sorted([WECHAT_TOKEN, timestamp, nonce])
    tmp_str = "".join(tmp)
    return hashlib.sha1(tmp_str.encode()).hexdigest() == signature


# --- WeChat Access Token for Async Replies ---
def get_access_token():
    if not WECHAT_APP_ID or not WECHAT_APP_SECRET:
        return None
    if _access_token_cache["token"] and time.time() < _access_token_cache["expires_at"]:
        return _access_token_cache["token"]

    url = "https://api.weixin.qq.com/cgi-bin/token"
    params = {
        "grant_type": "client_credentials",
        "appid": WECHAT_APP_ID,
        "secret": WECHAT_APP_SECRET,
    }
    resp = requests.get(url, params=params, timeout=10).json()
    token = resp.get("access_token")
    expires_in = resp.get("expires_in", 7200)
    if token:
        _access_token_cache["token"] = token
        _access_token_cache["expires_at"] = time.time() + expires_in - 300
    return token


def send_customer_service_message(openid, content):
    token = get_access_token()
    if not token:
        return False
    url = f"https://api.weixin.qq.com/cgi-bin/message/custom/send?access_token={token}"
    body = {
        "touser": openid,
        "msgtype": "text",
        "text": {"content": content[:2048]},
    }
    requests.post(url, json=body, timeout=10)
    return True


# --- Build XML Reply ---
def build_text_reply(to_user, from_user, content):
    xml = f"""<xml>
<ToUserName><![CDATA[{to_user}]]></ToUserName>
<FromUserName><![CDATA[{from_user}]]></FromUserName>
<CreateTime>{int(time.time())}</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[{content}]]></Content>
</xml>"""
    return Response(xml, content_type="application/xml")


# --- Call AI ---
SYSTEM_PROMPT = (
    "You are a helpful assistant chatting via WeChat. "
    "Reply concisely in Chinese unless the user speaks in English. "
    "Keep responses under 500 characters when possible since WeChat messages are short-form."
)

def ask_ai(user_message):
    response = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=1024,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )
    # Extract text from response blocks — skip thinking blocks
    text_parts = []
    for block in response.content:
        if hasattr(block, "text"):
            text_parts.append(block.text)
    return "".join(text_parts) or "(empty response)"


# --- Routes ---
@app.route("/wechat", methods=["GET"])
def wechat_verify():
    sig = request.args.get("signature", "")
    ts = request.args.get("timestamp", "")
    nonce = request.args.get("nonce", "")
    echostr = request.args.get("echostr", "")

    if verify_signature(sig, ts, nonce):
        return echostr
    return "signature verification failed", 403


@app.route("/wechat", methods=["POST"])
def wechat_message():
    xml_data = request.data
    root = ET.fromstring(xml_data)

    msg_type = root.find("MsgType")
    msg_type = msg_type.text if msg_type is not None else "unknown"

    from_user = root.find("FromUserName")
    to_user = root.find("ToUserName")
    from_user_text = from_user.text if from_user is not None else ""
    to_user_text = to_user.text if to_user is not None else ""

    if msg_type != "text":
        return build_text_reply(
            from_user_text, to_user_text,
            "Sorry, I only handle text messages for now."
        )

    # Check for WeChat retries (same signature = duplicate delivery)
    signature = request.args.get("signature", "")
    if signature and signature in _dedup_cache:
        return _dedup_cache[signature]

    user_text = root.find("Content")
    user_text = user_text.text if user_text is not None else ""

    try:
        reply = ask_ai(user_text)
    except Exception as e:
        reply = f"Error: {e}"

    if WECHAT_APP_ID and WECHAT_APP_SECRET:
        send_customer_service_message(from_user_text, reply)
        return "success"

    response = build_text_reply(from_user_text, to_user_text, reply)

    # Cache the response to handle WeChat retries (evict after 60s)
    if signature:
        _dedup_cache[signature] = response
        if len(_dedup_cache) > 100:
            _dedup_cache.clear()

    return response


@app.route("/health", methods=["GET"])
def health():
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)

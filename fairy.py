"""
藥妝精靈AI購物顧問 LINE Bot
"""
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
from datetime import datetime
from io import BytesIO

import requests
import markdown
from bs4 import BeautifulSoup
from flask import Flask, abort, request
from PIL import Image

from google import genai
from google.genai.types import Tool, GenerateContentConfig, GoogleSearch

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    FlexMessage,
    MessagingApi,
    MessagingApiBlob,
    PushMessageRequest,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    ImageMessageContent,
    LocationMessageContent,
    MessageEvent,
    TextMessageContent,
)

# ── 初始化 ────────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
gemini = genai.Client(api_key=GEMINI_API_KEY)
search_tool = Tool(google_search=GoogleSearch())

app = Flask(__name__)
app.logger.setLevel(logging.INFO)

line_channel_secret = os.getenv("LINE_CHANNEL_SECRET")
line_channel_access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
configuration = Configuration(access_token=line_channel_access_token)
handler = WebhookHandler(line_channel_secret)

# ── 狀態管理 ──────────────────────────────────────────────────────────────────
STATE_IDLE = "idle"
STATE_IMAGE_SEARCH = "image_search"
STATE_DCARD = "dcard"
STATE_ADVISOR = "advisor"
STATE_NEARBY = "nearby"
STATE_PRICE_TRACK = "price_track"

user_states: dict = {}
user_advisor_chats: dict = {}

# ── 資料庫 ────────────────────────────────────────────────────────────────────
DB_PATH = os.path.join(tempfile.gettempdir(), "fairy_tracker.db")


def _init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tracked (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id  TEXT NOT NULL,
                url      TEXT NOT NULL,
                name     TEXT,
                price    TEXT,
                updated  TEXT,
                UNIQUE(user_id, url)
            )
        """)


_init_db()


# ── Flex Message 工廠 ─────────────────────────────────────────────────────────

def _flex(alt: str, container: dict) -> FlexMessage:
    from linebot.v3.messaging import FlexContainer
    return FlexMessage(alt_text=alt, contents=FlexContainer.from_dict(container))


def _product_flex(name: str, brand: str, desc: str) -> FlexMessage:
    q = requests.utils.quote(name)
    return _flex(f"搜尋：{name}", {
        "type": "bubble",
        "body": {
            "type": "box", "layout": "vertical",
            "contents": [
                {"type": "text", "text": "🔍 以圖搜圖結果", "color": "#FF6B9D", "size": "sm", "weight": "bold"},
                {"type": "text", "text": name, "weight": "bold", "size": "xl", "wrap": True, "margin": "md"},
                {"type": "text", "text": brand, "color": "#888888", "size": "sm"},
                {"type": "text", "text": desc, "wrap": True, "size": "sm", "margin": "md", "color": "#555555"},
            ]
        },
        "footer": {
            "type": "box", "layout": "vertical", "spacing": "sm",
            "contents": [
                {"type": "button", "style": "primary", "color": "#FF6B9D",
                 "action": {"type": "uri", "label": "🛒 屈臣氏搜尋",
                            "uri": f"https://www.watsons.com.tw/search?text={q}"}},
                {"type": "button", "style": "primary", "color": "#4CAF50",
                 "action": {"type": "uri", "label": "🛒 康是美搜尋",
                            "uri": f"https://www.cosmed.com.tw/products?q={q}"}},
                {"type": "button", "style": "primary", "color": "#2196F3",
                 "action": {"type": "uri", "label": "🛒 寶雅搜尋",
                            "uri": f"https://www.poyabuy.com.tw/search?q={q}"}},
            ]
        }
    })


def _dcard_flex(query: str, posts: list) -> list:
    bubbles = []
    for p in posts[:5]:
        pid = p.get("id", "")
        alias = p.get("forumAlias", "beauty")
        title = (p.get("title") or "")[:28]
        forum = p.get("forumName", "")
        likes = p.get("likeCount", 0)
        comments = p.get("commentCount", 0)
        url = f"https://www.dcard.tw/f/{alias}/p/{pid}"
        bubbles.append({
            "type": "bubble", "size": "micro",
            "body": {
                "type": "box", "layout": "vertical",
                "contents": [
                    {"type": "text", "text": forum, "size": "xxs", "color": "#FF6B9D"},
                    {"type": "text", "text": title or "(無標題)", "wrap": True, "weight": "bold", "size": "sm"},
                    {"type": "text", "text": f"❤️{likes}  💬{comments}",
                     "size": "xxs", "color": "#888888", "margin": "sm"},
                ]
            },
            "footer": {
                "type": "box", "layout": "vertical",
                "contents": [{"type": "button", "style": "link", "height": "sm",
                               "action": {"type": "uri", "label": "閱讀全文", "uri": url}}]
            }
        })
    return [
        TextMessage(text=f"🌸 Dcard「{query}」相關討論"),
        _flex(f"Dcard {query}", {"type": "carousel", "contents": bubbles})
    ]


def _ranking_flex(text: str) -> FlexMessage:
    return _flex("熱銷排行榜", {
        "type": "bubble",
        "header": {
            "type": "box", "layout": "vertical",
            "backgroundColor": "#FF6B9D",
            "contents": [{"type": "text", "text": "🏆 熱銷排行榜",
                          "color": "#FFFFFF", "weight": "bold", "size": "lg"}]
        },
        "body": {
            "type": "box", "layout": "vertical",
            "contents": [{"type": "text", "text": text, "wrap": True, "size": "sm"}]
        },
        "footer": {
            "type": "box", "layout": "vertical", "spacing": "sm",
            "contents": [
                {"type": "button", "style": "link",
                 "action": {"type": "uri", "label": "屈臣氏官網 →",
                            "uri": "https://www.watsons.com.tw"}},
                {"type": "button", "style": "link",
                 "action": {"type": "uri", "label": "康是美官網 →",
                            "uri": "https://www.cosmed.com.tw"}},
                {"type": "button", "style": "link",
                 "action": {"type": "uri", "label": "寶雅官網 →",
                            "uri": "https://www.poyabuy.com.tw"}},
            ]
        }
    })


def _nearby_flex(lat: float, lng: float) -> FlexMessage:
    stores = [
        ("屈臣氏", "#FF6B9D"),
        ("康是美", "#4CAF50"),
        ("寶雅",   "#2196F3"),
    ]
    buttons = [
        {
            "type": "button", "style": "primary", "color": color, "margin": "sm",
            "action": {
                "type": "uri", "label": f"搜尋附近{name}",
                "uri": f"https://www.google.com/maps/search/{requests.utils.quote(name)}/@{lat},{lng},15z"
            }
        }
        for name, color in stores
    ]
    return _flex("附近藥妝店", {
        "type": "bubble",
        "body": {
            "type": "box", "layout": "vertical",
            "contents": [
                {"type": "text", "text": "📍 附近藥妝店", "weight": "bold", "size": "xl"},
                {"type": "text", "text": "點擊在 Google Maps 搜尋附近門市",
                 "size": "sm", "color": "#888888", "wrap": True, "margin": "sm"},
                *buttons
            ]
        }
    })


def _price_track_flex(rows: list) -> FlexMessage:
    bubbles = []
    for name, old_price, new_price, url, changed in rows:
        if changed:
            try:
                old_n = float(re.sub(r"[^\d.]", "", old_price or ""))
                new_n = float(re.sub(r"[^\d.]", "", new_price or ""))
                status = "📉 降價！" if new_n < old_n else "📈 漲價"
                status_color = "#4CAF50" if new_n < old_n else "#F44336"
            except Exception:
                status, status_color = "🔄 已更新", "#FF9800"
        else:
            status, status_color = "✅ 未變動", "#888888"

        bubbles.append({
            "type": "bubble", "size": "micro",
            "body": {
                "type": "box", "layout": "vertical",
                "contents": [
                    {"type": "text", "text": (name or "")[:20], "wrap": True,
                     "weight": "bold", "size": "sm"},
                    {"type": "text", "text": f"紀錄：{old_price}", "size": "xxs",
                     "color": "#888888", "margin": "sm"},
                    {"type": "text", "text": f"現在：{new_price}", "size": "xs", "weight": "bold"},
                    {"type": "text", "text": status, "size": "xxs",
                     "color": status_color, "margin": "sm"},
                ]
            },
            "footer": {
                "type": "box", "layout": "vertical",
                "contents": [{"type": "button", "style": "link", "height": "sm",
                               "action": {"type": "uri", "label": "查看商品", "uri": url}}]
            }
        })
    return _flex("降價追蹤", {"type": "carousel", "contents": bubbles})


# ── 功能函式 ──────────────────────────────────────────────────────────────────

def do_image_search(image_data: bytes) -> list:
    image = Image.open(BytesIO(image_data))
    resp = gemini.models.generate_content(
        model="gemini-3-flash-preview",
        config=GenerateContentConfig(
            system_instruction=(
                "你是藥妝商品辨識專家。識別圖片中的商品，"
                "只回傳 JSON，格式：{\"name\":\"商品名\",\"brand\":\"品牌\",\"description\":\"一句描述\"}"
            ),
            response_modalities=["TEXT"],
        ),
        contents=[image, "識別此商品"]
    )
    m = re.search(r"\{.*\}", resp.text, re.DOTALL)
    if m:
        try:
            d = json.loads(m.group())
            return [_product_flex(d.get("name", "未知商品"), d.get("brand", ""), d.get("description", ""))]
        except (json.JSONDecodeError, KeyError):
            pass
    return [TextMessage(text=f"識別結果：{resp.text}")]


def do_dcard_search(query: str) -> list:
    try:
        resp = requests.get(
            "https://www.dcard.tw/service/api/v2/search/posts",
            params={"query": query, "limit": 5},
            headers={"User-Agent": "Mozilla/5.0 (compatible)"},
            timeout=10,
        )
        resp.raise_for_status()
        posts = resp.json()
        if isinstance(posts, list) and posts:
            return _dcard_flex(query, posts)
    except Exception as e:
        app.logger.warning(f"Dcard API failed: {e}, using Gemini fallback")

    # Fallback：Gemini + Google Search
    chat = gemini.chats.create(
        model="gemini-3-flash-preview",
        config=GenerateContentConfig(tools=[search_tool], response_modalities=["TEXT"])
    )
    r = chat.send_message(f"請搜尋 Dcard 上關於「{query}」的討論，整理前5篇重點與評價")
    html = markdown.markdown(r.text)
    text = BeautifulSoup(html, "html.parser").get_text()
    return [TextMessage(text=f"🌸 Dcard「{query}」討論摘要：\n\n{text}")]


def do_advisor(user_id: str, text: str) -> str:
    if user_id not in user_advisor_chats:
        user_advisor_chats[user_id] = gemini.chats.create(
            model="gemini-3-flash-preview",
            config=GenerateContentConfig(
                system_instruction=(
                    "你是「藥妝精靈AI購物顧問」，親切、專業，熟悉屈臣氏、康是美、寶雅的商品。"
                    "請用繁體中文提供具體商品推薦、成分比較、使用方法和促銷資訊。"
                ),
                tools=[search_tool],
                response_modalities=["TEXT"],
            )
        )
    r = user_advisor_chats[user_id].send_message(message=text)
    html = markdown.markdown(r.text)
    return BeautifulSoup(html, "html.parser").get_text()


def do_rankings() -> list:
    chat = gemini.chats.create(
        model="gemini-3-flash-preview",
        config=GenerateContentConfig(tools=[search_tool], response_modalities=["TEXT"])
    )
    r = chat.send_message(
        "請搜尋屈臣氏、康是美、寶雅最新熱銷商品前5名，"
        "用純文字回答（不要用Markdown星號或#），格式：\n"
        "🟣 屈臣氏\n1. 商品名\n\n🟢 康是美\n1. 商品名\n\n🔵 寶雅\n1. 商品名"
    )
    html = markdown.markdown(r.text)
    text = BeautifulSoup(html, "html.parser").get_text()
    return [_ranking_flex(text)]


def do_nearby(lat: float, lng: float) -> list:
    return [_nearby_flex(lat, lng)]


def _scrape_price(url: str) -> tuple:
    """回傳 (product_name, price_str)"""
    try:
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        soup = BeautifulSoup(resp.text, "html.parser")
        page_text = soup.get_text()[:4000]
        r = gemini.models.generate_content(
            model="gemini-3-flash-preview",
            config=GenerateContentConfig(
                system_instruction=(
                    "從網頁文字中提取商品名稱和售價，"
                    "只回傳 JSON：{\"name\":\"商品名\",\"price\":\"售價\"}"
                ),
            ),
            contents=[f"網頁內容：\n{page_text}"]
        )
        m = re.search(r"\{.*\}", r.text, re.DOTALL)
        if m:
            d = json.loads(m.group())
            return d.get("name", "未知商品"), d.get("price", "未知")
    except Exception as e:
        app.logger.error(f"Scrape error for {url}: {e}")
    return "未知商品", "無法取得"


def do_add_tracker(user_id: str, url: str) -> list:
    if not url.startswith("http"):
        return [TextMessage(text="❌ 請貼上有效的商品網址（以 http 開頭）")]
    name, price = _scrape_price(url)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO tracked (user_id, url, name, price, updated) VALUES (?,?,?,?,?)",
                (user_id, url, name, price, now)
            )
        return [TextMessage(
            text=f"✅ 已開始追蹤\n商品：{name}\n目前價格：{price}\n\n輸入「降價追蹤」可隨時查看最新狀況"
        )]
    except Exception as e:
        app.logger.error(f"DB insert error: {e}")
        return [TextMessage(text="追蹤失敗，請稍後再試")]


def do_show_tracked(user_id: str) -> list:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT url, name, price FROM tracked WHERE user_id=?", (user_id,)
        ).fetchall()

    if not rows:
        return None  # 代表沒有追蹤項目

    updates = []
    for url, old_name, old_price in rows:
        new_name, new_price = _scrape_price(url)
        changed = new_price != old_price and new_price != "無法取得"
        if changed:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE tracked SET price=?, updated=? WHERE user_id=? AND url=?",
                    (new_price, datetime.now().strftime("%Y-%m-%d %H:%M"), user_id, url)
                )
        updates.append((old_name or new_name, old_price, new_price, url, changed))

    return [_price_track_flex(updates)]


# ── 輔助函式 ──────────────────────────────────────────────────────────────────

def send_reply(event, messages: list):
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message_with_http_info(
            ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
        )


def push_messages(user_id: str, messages: list):
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).push_message(
            PushMessageRequest(to=user_id, messages=messages)
        )


# ── LINE 事件處理器 ───────────────────────────────────────────────────────────

@handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event):
    uid = event.source.user_id
    text = event.message.text.strip()
    state = user_states.get(uid, STATE_IDLE)

    if text == "以圖搜圖":
        user_states[uid] = STATE_IMAGE_SEARCH
        send_reply(event, [TextMessage(text="📸 請傳送商品圖片，我來幫您識別！")])

    elif text == "Dcard口碑":
        user_states[uid] = STATE_DCARD
        send_reply(event, [TextMessage(text="🌸 請輸入商品名稱，搜尋 Dcard 上的討論：")])

    elif text == "精靈顧問":
        user_states[uid] = STATE_ADVISOR
        send_reply(event, [TextMessage(
            text="✨ 您好！我是藥妝精靈顧問\n想了解哪個商品？我可以幫您推薦、比較或解答使用方法 💄"
        )])

    elif text == "熱銷排行榜":
        send_reply(event, [TextMessage(text="⏳ 查詢排行榜中，請稍候...")])
        def _push():
            push_messages(uid, do_rankings())
        threading.Thread(target=_push, daemon=True).start()

    elif text == "附近店家":
        user_states[uid] = STATE_NEARBY
        send_reply(event, [TextMessage(text="📍 請傳送您的位置，我來幫您找附近的屈臣氏、康是美、寶雅！")])

    elif text == "降價追蹤":
        tracked = do_show_tracked(uid)
        if tracked:
            send_reply(event, tracked)
            user_states[uid] = STATE_PRICE_TRACK
            push_messages(uid, [TextMessage(text="如需新增追蹤，請貼上商品網址：")])
        else:
            user_states[uid] = STATE_PRICE_TRACK
            send_reply(event, [TextMessage(
                text="您目前沒有追蹤任何商品\n\n請貼上屈臣氏、康是美或寶雅的商品網址來開始追蹤 👇"
            )])

    elif text in ("結束", "離開", "取消", "回主選單"):
        user_states[uid] = STATE_IDLE
        send_reply(event, [TextMessage(text="👋 已回到主選單")])

    # ── 狀態處理 ──
    elif state == STATE_DCARD:
        user_states[uid] = STATE_IDLE
        send_reply(event, do_dcard_search(text))

    elif state == STATE_ADVISOR:
        send_reply(event, [TextMessage(text=do_advisor(uid, text))])

    elif state == STATE_PRICE_TRACK:
        user_states[uid] = STATE_IDLE
        send_reply(event, do_add_tracker(uid, text))

    else:
        # 預設進入精靈顧問
        user_states[uid] = STATE_ADVISOR
        send_reply(event, [TextMessage(text=do_advisor(uid, text))])


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image_message(event):
    uid = event.source.user_id
    if user_states.get(uid) == STATE_IMAGE_SEARCH:
        user_states[uid] = STATE_IDLE
        with ApiClient(configuration) as api_client:
            data = MessagingApiBlob(api_client).get_message_content(message_id=event.message.id)
        send_reply(event, do_image_search(data))
    else:
        send_reply(event, [TextMessage(text="📸 請先點選選單中的「以圖搜圖」再傳送圖片")])


@handler.add(MessageEvent, message=LocationMessageContent)
def handle_location_message(event):
    uid = event.source.user_id
    user_states[uid] = STATE_IDLE
    send_reply(event, do_nearby(event.message.latitude, event.message.longitude))


# ── Flask 路由 ────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def home():
    return {"message": "藥妝精靈AI購物顧問"}


@app.route("/", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature")
    body = request.get_data(as_text=True)
    app.logger.info("Request body: %s", body)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"

"""Private Telegram bot for accessible stories from public Instagram profiles."""
from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

USERNAME = re.compile(r"[A-Za-z0-9_.]{1,30}\Z")
MAX_FILE = 48 * 1024 * 1024
HELP = (
    "أهلاً! هذا بوتك الخاص لتحميل ستوريات الإنستغرام العامة.\n"
    "أرسل اسم الحساب، مثل @example، أو رابط الحساب، أو رابط ستوري معيّن.\n"
    "سأرسل الصور والفيديوهات كملفات للحفاظ على الجودة.\n"
    "الحسابات الخاصة والستوريات المنتهية غير مدعومة.\n"
    "استخدم الملفات بإذن أصحابها."
)


class UserError(Exception):
    pass


def parse_target(text: str) -> tuple[str, str | None]:
    text = text.strip()
    if text.startswith('@'):
        text = text[1:]
    if USERNAME.fullmatch(text):
        return text.lower(), None
    if text.startswith(('instagram.com/', 'www.instagram.com/')):
        text = 'https://' + text
    try:
        url = urlparse(text)
        if url.scheme != 'https' or url.netloc.lower() not in {'instagram.com', 'www.instagram.com', 'm.instagram.com'}:
            raise ValueError
        parts = [p for p in url.path.split('/') if p]
        if len(parts) == 1 and parts[0].lower() not in {'stories', 'explore', 'reels', 'reel', 'p', 'accounts', 'direct'} and USERNAME.fullmatch(parts[0]):
            return parts[0].lower(), None
        if len(parts) in {2, 3} and parts[0].lower() == 'stories' and USERNAME.fullmatch(parts[1]) and parts[1].lower() != 'highlights':
            if len(parts) == 2:
                return parts[1].lower(), None
            if re.fullmatch(r'[0-9]{1,30}', parts[2]):
                return parts[1].lower(), parts[2]
    except ValueError:
        pass
    raise UserError('أرسل اسم حساب إنستغرام أو رابط ستوري صحيح من حساب عام.')


def allowed_media_url(url: str) -> bool:
    try:
        p = urlparse(url)
        host = (p.hostname or '').lower()
        return (p.scheme == 'https' and not p.username and not p.password and p.port in (None, 443)
                and any(host == domain or host.endswith('.' + domain) for domain in ('cdninstagram.com', 'fbcdn.net')))
    except (ValueError, TypeError):
        return False


def load_ig():
    import instaloader
    raw = os.getenv('IG_SESSION_JSON', '')
    if not raw:
        raise UserError('جلسة إنستغرام غير مهيأة بعد. أضف IG_SESSION_JSON إلى الاستضافة.')
    try:
        data = json.loads(raw)
        username = data['username']
        session = data['session']
        if not isinstance(username, str) or not isinstance(session, dict):
            raise ValueError
        loader = instaloader.Instaloader(quiet=True, max_connection_attempts=1, request_timeout=30)
        loader.load_session(username, session)
        return loader
    except (ValueError, KeyError, TypeError):
        raise UserError('جلسة إنستغرام غير صالحة. أعد إعدادها.') from None


def collect_stories(loader, username: str, mediaid: str | None):
    import instaloader
    profile = instaloader.Profile.from_username(loader.context, username)
    if profile.is_private:
        raise UserError('الحساب خاص؛ هذا البوت يدعم الحسابات العامة فقط.')
    items = []
    for story in loader.get_stories(userids=[profile.userid]):
        for item in story.get_items():
            if mediaid is None or str(item.mediaid) == mediaid:
                items.append(item)
    return sorted(items, key=lambda item: item.date_utc)


def download_media(url: str, destination: Path):
    import requests
    if not allowed_media_url(url):
        raise UserError('تعذر التحقق من رابط الوسائط.')
    with requests.get(url, stream=True, allow_redirects=False, timeout=(10, 45)) as response:
        if response.status_code != 200:
            raise UserError('تعذر تنزيل الوسائط من إنستغرام.')
        limit = response.headers.get('Content-Length', '')
        if limit.isdigit() and int(limit) > MAX_FILE:
            raise UserError('حجم هذا الملف أكبر من الحد المسموح.')
        total = 0
        with destination.open('wb') as file:
            for chunk in response.iter_content(128 * 1024):
                total += len(chunk)
                if total > MAX_FILE:
                    raise UserError('حجم هذا الملف أكبر من الحد المسموح.')
                file.write(chunk)
        if not total:
            raise UserError('وصل ملف فارغ من إنستغرام.')


class Telegram:
    def __init__(self, token: str):
        self.base_url = 'https://api.telegram.org/bot' + token + '/'

    def call(self, method, data, files=None, timeout=60):
        import requests
        # Never print an exception containing a token-bearing request URL.
        for attempt in range(2):
            try:
                response = requests.post(self.base_url + method, data=data, files=files, timeout=(10, timeout))
                body = response.json()
            except (requests.RequestException, ValueError):
                raise UserError('تعذر الاتصال بتليغرام، حاول لاحقاً.') from None
            if body.get('ok'):
                return body.get('result')
            if response.status_code == 429 and attempt == 0:
                delay = int(body.get('parameters', {}).get('retry_after', 2))
                if 0 <= delay <= 30:
                    time.sleep(delay + 1)
                    if files:
                        for value in files.values():
                            value[1].seek(0)
                    continue
            raise UserError('رفض تليغرام الطلب؛ تحقق من إعدادات البوت وحجم الملف.')

    def message(self, chat_id: int, text: str):
        return self.call('sendMessage', {'chat_id': chat_id, 'text': text})

    def document(self, chat_id: int, path: Path, caption: str):
        mime = 'video/mp4' if path.suffix == '.mp4' else 'image/jpeg'
        with path.open('rb') as file:
            self.call('sendDocument', {'chat_id': chat_id, 'caption': caption}, files={'document': (path.name, file, mime)}, timeout=120)


class Bot:
    def __init__(self, telegram, owner_id=None):
        self.tg = telegram
        self.owner_id = owner_id
        self.lock = threading.Lock()
        self.updates_lock = threading.Lock()
        self.recent = deque(maxlen=300)
        self.last_job = float("-inf")

    def accept(self, update):
        uid = update.get('update_id')
        if not isinstance(uid, int):
            return
        with self.updates_lock:
            if uid in self.recent:
                return
            self.recent.append(uid)
        threading.Thread(target=self.handle, args=(update,), daemon=True).start()

    def handle(self, update):
        try:
            message = update.get('message') or {}
            chat = message.get('chat') or {}
            chat_id = chat.get('id')
            sender_id = (message.get('from') or {}).get('id')
            text = message.get('text')
            if chat.get('type') != 'private' or not isinstance(chat_id, int) or sender_id != chat_id or not isinstance(text, str):
                return
            command = text.strip().split(maxsplit=1)[0].split('@', 1)[0] if text.strip() else ''
            if command == '/id':
                self.tg.message(chat_id, f'معرّفك الرقمي: {chat_id}\nأضفه في إعداد TELEGRAM_OWNER_ID بالاستضافة، لا في الشفرة.')
                return
            if self.owner_id is None:
                self.tg.message(chat_id, 'البوت بانتظار تهيئة المالك. أرسل /id لمعرفة معرّفك.')
                return
            if sender_id != self.owner_id:
                return
            if command in ('/start', '/help'):
                self.tg.message(chat_id, HELP)
                return
            if command.startswith('/'):
                self.tg.message(chat_id, 'الأوامر: /start و /help و /id')
                return
            try:
                target = parse_target(text)
            except UserError as e:
                self.tg.message(chat_id, str(e))
                return
            if not self.lock.acquire(blocking=False):
                self.tg.message(chat_id, 'هناك طلب قيد التنزيل. انتظر حتى يكتمل.')
                return
            try:
                if time.monotonic() - self.last_job < 15:
                    self.tg.message(chat_id, 'انتظر قليلاً قبل طلب تنزيل جديد.')
                    return
                self.last_job = time.monotonic()
                self.run_download(chat_id, *target)
            finally:
                self.lock.release()
        except Exception:
            print('Update handling failed (details hidden to protect credentials).', flush=True)

    def run_download(self, chat_id, username, mediaid):
        loader = None
        try:
            self.tg.message(chat_id, f'جاري البحث عن ستوريات @{username}…')
            loader = load_ig()
            items = collect_stories(loader, username, mediaid)
            if not items:
                self.tg.message(chat_id, 'لم أجد ستوري متاحة بهذا الطلب. قد تكون منتهية أو غير متاحة لحساب الجلسة.')
                return
            sent = failed = 0
            with tempfile.TemporaryDirectory(prefix='story-') as temp:
                for index, item in enumerate(items, 1):
                    if index > 30:
                        self.tg.message(chat_id, 'تم الوصول إلى حد 30 ملفاً لكل طلب. أرسل رابط الستوري المطلوبة منفردة للبقية.')
                        break
                    try:
                        video = item.is_video
                        url = item.video_url if video else item.url
                        if not url:
                            raise UserError('رابط الملف غير متاح.')
                        path = Path(temp) / f'{username}_{item.mediaid}{".mp4" if video else ".jpg"}'
                        download_media(url, path)
                        self.tg.document(chat_id, path, f'@{username} | {index} من {len(items)}')
                        sent += 1
                        time.sleep(1.1)
                    except Exception:
                        failed += 1
                    finally:
                        if 'path' in locals():
                            path.unlink(missing_ok=True)
            self.tg.message(chat_id, f'تم إرسال {sent} ملف. الملفات التي تعذر تنزيلها أو إرسالها: {failed}.')
        except UserError as e:
            self.tg.message(chat_id, str(e))
        except Exception:
            self.tg.message(chat_id, 'تعذر الوصول إلى إنستغرام. قد تكون الجلسة منتهية، أو الحساب غير متاح، أو توجد قيود مؤقتة. لا تكرر المحاولة بسرعة.')
        finally:
            if loader is not None:
                try:
                    loader.close()
                except Exception:
                    pass


def make_handler(bot, secret):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def reply(self, code, body=b'OK'):
            self.send_response(code)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200 if self.path in ('/', '/health') else 404)

        def do_POST(self):
            if self.path != '/telegram':
                self.reply(404)
                return
            supplied = self.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
            if not supplied.isascii() or not hmac.compare_digest(supplied, secret):
                self.reply(403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 512 * 1024:
                    raise ValueError
                update = json.loads(self.rfile.read(length))
                if not isinstance(update, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                self.reply(400)
                return
            bot.accept(update)
            self.reply(200)

    return Handler


def setup_instagram():
    import instaloader
    user = input('Instagram username: ').strip().lstrip('@')
    if not USERNAME.fullmatch(user):
        raise SystemExit('Invalid username.')
    loader = instaloader.Instaloader(quiet=True, max_connection_attempts=1, request_timeout=30)
    try:
        try:
            loader.login(user, getpass.getpass('Instagram password (hidden): '))
        except instaloader.TwoFactorAuthRequiredException:
            loader.two_factor_login(getpass.getpass('Instagram two-factor code (hidden): '))
        if not loader.test_login():
            raise RuntimeError('Could not verify session')
        print('\nPRIVATE: copy the following ONE LINE directly into the IG_SESSION_JSON environment variable. Never post it or save it in Git.\n')
        print(json.dumps({'username': user, 'session': loader.save_session()}, separators=(',', ':')))
        print('\nClose this terminal after saving the secret. If Instagram blocks login, stop; do not keep retrying.')
    except Exception:
        raise SystemExit('Instagram did not allow login or verify the session. Check the official Instagram app, then try again later. No bypass is provided.') from None
    finally:
        loader.close()


def main():
    if sys.argv[1:] == ['setup-instagram']:
        setup_instagram()
        return
    token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise SystemExit('Set TELEGRAM_BOT_TOKEN in hosting environment settings (never in code).')
    external_url = os.getenv('RENDER_EXTERNAL_URL') or os.getenv('PUBLIC_URL', '')
    if not external_url.startswith('https://'):
        raise SystemExit('A public HTTPS URL is needed for Telegram webhooks.')
    owner = os.getenv('TELEGRAM_OWNER_ID', '').strip()
    if owner and not owner.isdecimal():
        raise SystemExit('TELEGRAM_OWNER_ID must be a numeric Telegram user ID.')
    telegram = Telegram(token)
    bot = Bot(telegram, int(owner) if owner else None)
    secret = hmac.new(token.encode(), b'instagram-story-bot-webhook-v1', hashlib.sha256).hexdigest()
    server = ThreadingHTTPServer(('0.0.0.0', int(os.getenv('PORT', '10000'))), make_handler(bot, secret))
    server.daemon_threads = True

    def register_webhook():
        for delay in (0, 10, 30):
            time.sleep(delay)
            try:
                telegram.call('setWebhook', {'url': external_url.rstrip('/') + '/telegram', 'secret_token': secret, 'max_connections': 1, 'allowed_updates': '["message"]'}, timeout=20)
                print('Telegram webhook registered.', flush=True)
                return
            except Exception:
                print('Webhook registration failed; retrying if attempts remain.', flush=True)
        print('Webhook not registered; check hosting configuration and redeploy.', flush=True)

    threading.Thread(target=register_webhook, daemon=True).start()
    print('HTTP service ready.', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()

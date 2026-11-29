import io
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from threading import Lock, Thread

import matplotlib
matplotlib.use("Agg")  # Bắt buộc để vẽ biểu đồ trên server Linux (Render)
import matplotlib.pyplot as plt
import pandas as pd
import requests
import yfinance as yf
from flask import Flask

# --- CẤU HÌNH WEB SERVER CHO RENDER ---
app = Flask(__name__)


@app.route("/")
def home():
    return "Oil & Gold Price Bot (CAUTURONG) is running 24/7!"


def run_web():
    app.run(host="0.0.0.0", port=10000, debug=False, use_reloader=False)


# --- CẤU HÌNH THÔNG TIN BOT ---
TELEGRAM_TOKEN = "8234059775:AAHk8kv9ruTGV_qsGbFXC7SgTxfRwWOO1BI"
TELEGRAM_CHAT_ID = "5931570040"

# 🛠️ ĐỘ LỆCH GIÁ SO VỚI TRADINGVIEW (đã căn theo ảnh đối chiếu)
GOLD_OFFSET = -14.95
OIL_WTI_OFFSET = 0.24
OIL_BRENT_OFFSET = -0.06

# Chu kỳ tự động gửi thông báo giá vàng (mỗi 2 giờ = 7200 giây)
GOLD_INTERVAL_SECONDS = 7200

# Múi giờ Việt Nam (UTC+7)
VN_TZ = timezone(timedelta(hours=7))
DB_PATH = "price_history.db"
db_lock = Lock()


def get_vn_time():
    """Lấy thời gian chuẩn theo giờ Việt Nam"""
    return datetime.now(VN_TZ)


def apply_offset(symbol, raw_price):
    """Áp dụng độ lệch chuẩn theo từng mã tài sản"""
    val = float(raw_price)
    if symbol == "GC=F":
        return val + GOLD_OFFSET
    if symbol == "CL=F":
        return val + OIL_WTI_OFFSET
    if symbol == "BZ=F":
        return val + OIL_BRENT_OFFSET
    return val


# --- KHỞI TẠO DATABASE SQLITE ---
def init_db():
    """Khởi tạo bảng lưu lịch sử giá"""
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT,
                    symbol TEXT,
                    price REAL
                )
                """
            )
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"Lỗi khởi tạo Database: {e}")


def save_price_to_db(symbol, price):
    """Lưu giá tài sản vào SQLite"""
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cursor = conn.cursor()
            now_str = get_vn_time().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute(
                "INSERT INTO history (timestamp, symbol, price) VALUES (?, ?, ?)",
                (now_str, symbol, float(price)),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"Lỗi lưu giá vào DB: {e}")


def get_db_price_near(symbol, target_dt, max_diff_minutes=75):
    """Tìm giá thực tế đã lưu trong SQLite gần mốc target_dt nhất"""
    with db_lock:
        try:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT timestamp, price FROM history WHERE symbol = ? ORDER BY id DESC LIMIT 200",
                (symbol,),
            )
            rows = cursor.fetchall()
            conn.close()
        except Exception as e:
            print(f"Lỗi đọc lịch sử DB cho {symbol}: {e}")
            return None, None

    best_price = None
    best_dt = None
    best_diff = None

    for ts_str, price in rows:
        try:
            dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=VN_TZ)
        except ValueError:
            continue
        diff_sec = abs((dt - target_dt).total_seconds())
        if diff_sec <= max_diff_minutes * 60:
            if best_diff is None or diff_sec < best_diff:
                best_diff = diff_sec
                best_price = float(price)
                best_dt = dt

    return best_price, best_dt


# --- GỬI TIN NHẮN / ẢNH QUA TELEGRAM ---
def send_telegram_message(message):
    """Gửi thông báo văn bản tới Telegram"""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown",
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        return response.json()
    except Exception as e:
        print(f"Lỗi gửi tin nhắn Telegram: {e}")


def send_telegram_photo(buf, caption):
    """Gửi ảnh biểu đồ tới Telegram"""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    files = {"photo": ("chart.png", buf, "image/png")}
    data = {
        "chat_id": TELEGRAM_CHAT_ID,
        "caption": caption,
        "parse_mode": "Markdown",
    }
    try:
        requests.post(url, data=data, files=files, timeout=15)
    except Exception as e:
        print(f"Lỗi gửi ảnh biểu đồ: {e}")


def _normalize_df(df):
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.droplevel(1)
    df = df.dropna(subset=["Close"]).copy()
    if df.empty:
        return df
    df.index = pd.to_datetime(df.index)
    if df.index.tz is not None:
        df.index = df.index.tz_convert(VN_TZ)
    else:
        df.index = df.index.tz_localize("UTC").tz_convert(VN_TZ)
    return df


def fetch_live_price(symbol, df_1h=None):
    """Lấy giá mới nhất sát thực tế từ fast_info, nến 5m hoặc nến 1h"""
    ticker = yf.Ticker(symbol)

    try:
        fi = ticker.fast_info
        for attr in ("last_price", "regular_market_price"):
            val = getattr(fi, attr, None)
            if val is not None and float(val) > 0:
                return apply_offset(symbol, float(val))
    except Exception:
        pass

    try:
        df_5m = _normalize_df(ticker.history(period="2d", interval="5m"))
        if not df_5m.empty:
            return apply_offset(symbol, float(df_5m["Close"].iloc[-1]))
    except Exception:
        pass

    if df_1h is not None and not df_1h.empty:
        return apply_offset(symbol, float(df_1h["Close"].iloc[-1]))

    return None


def calc_pct_change(current_price, past_price):
    if current_price is None or past_price is None or past_price == 0:
        return 0.0
    return round(((current_price - past_price) / past_price) * 100, 2)


def format_line(val, label):
    if val > 0:
        icon = "📈"
        sign = "+"
    elif val < 0:
        icon = "📉"
        sign = ""
    else:
        icon = "➖"
        sign = ""
    return f"{icon} `{sign}{val}%` | {label}\n"


# --- HÀM LẤY DỮ LIỆU VÀ TÍNH TOÁN CHO TỪNG TÀI SẢN ---
def get_single_asset_report(symbol, title):
    """Lấy giá thực tế, tính 4 mốc biến động và lưu lịch sử"""
    try:
        df_1h = _normalize_df(yf.download(symbol, period="1mo", interval="1h", progress=False))
        current_price = fetch_live_price(symbol, df_1h)
        if current_price is None:
            return f"📌 *{title}*: ⚠️ Không thể lấy dữ liệu lúc này.\n"

        now_vn = get_vn_time()
        today_date = now_vn.date()

        # 1. Biến động 1 giờ qua (chỉ lấy trong phạm vi 75 phút quanh mốc -1h)
        past_1h_db, past_1h_dt = get_db_price_near(
            symbol, now_vn - timedelta(hours=1), max_diff_minutes=75
        )
        if past_1h_db is not None and past_1h_dt is not None:
            pct_1h = calc_pct_change(current_price, past_1h_db)
            time_1h_label = f"lúc {past_1h_dt.strftime('%H:%M %d/%m')}"
        elif not df_1h.empty:
            target_1h = now_vn - timedelta(hours=1)
            diffs_1h = abs(df_1h.index - target_1h)
            idx_1h = int(diffs_1h.argmin())
            nearest_dt = df_1h.index[idx_1h]
            if abs((nearest_dt - target_1h).total_seconds()) <= 75 * 60:
                past_1h_price = apply_offset(symbol, float(df_1h["Close"].iloc[idx_1h]))
                pct_1h = calc_pct_change(current_price, past_1h_price)
                time_1h_label = f"lúc {nearest_dt.strftime('%H:%M %d/%m')}"
            else:
                pct_1h = 0.0
                time_1h_label = "chưa có dữ liệu 1h gần đây"
        else:
            pct_1h = 0.0
            time_1h_label = "chưa có dữ liệu 1h gần đây"

        # 2. Biến động TRONG NGÀY (từ mốc 05:00 sáng VN)
        morning_5am_today = datetime(
            today_date.year, today_date.month, today_date.day, 5, 0, 0, tzinfo=VN_TZ
        )
        if now_vn < morning_5am_today:
            morning_5am_today = morning_5am_today - timedelta(days=1)

        pct_day = 0.0
        if not df_1h.empty:
            df_today_session = df_1h[df_1h.index >= morning_5am_today]
            if not df_today_session.empty:
                open_price_today = apply_offset(symbol, float(df_today_session["Open"].iloc[0]))
                pct_day = calc_pct_change(current_price, open_price_today)

        # 3. Biến động 1 tuần và 1 tháng trên khung 1h
        def get_past_change(hours_ago):
            if df_1h.empty:
                return 0.0
            target_time = now_vn - timedelta(hours=hours_ago)
            idx = int(abs(df_1h.index - target_time).argmin())
            past_price = apply_offset(symbol, float(df_1h["Close"].iloc[idx]))
            return calc_pct_change(current_price, past_price)

        pct_1wk = get_past_change(168)  # 7 ngày * 24h
        pct_1mo = get_past_change(720)  # 30 ngày * 24h

        # Lưu giá hiện tại vào database lịch sử
        save_price_to_db(symbol, current_price)

        icon_title = "🟡" if "VÀNG" in title else "🛢️"

        msg = f"{icon_title} *{title}*\n"
        msg += f"💵 Giá hiện tại: **{current_price:.2f}$**\n"
        msg += "───────────────────\n"
        msg += "📊 Thống kê biến động:\n"
        msg += format_line(pct_1h, f"1 giờ qua ({time_1h_label})")
        msg += format_line(pct_day, "Trong ngày (từ 05:00 sáng)")
        msg += format_line(pct_1wk, "1 tuần qua")
        msg += format_line(pct_1mo, "1 tháng qua")
        msg += "───────────────────\n"

        return msg

    except Exception as e:
        print(f"Lỗi lấy dữ liệu {title}: {e}")
        return f"📌 *{title}*: ⚠️ Không thể lấy dữ liệu lúc này.\n"


# Các hàm báo cáo nhóm tài sản
def get_oil_report():
    wti_msg = get_single_asset_report("CL=F", "DẦU THÔ WTI (USOIL)")
    brent_msg = get_single_asset_report("BZ=F", "DẦU THÔ BRENT (UKOIL)")
    time_str = get_vn_time().strftime("%H:%M - %d/%m/%Y")
    return (
        f"{wti_msg}\n═══════════════════\n{brent_msg}\n"
        f"═══════════════════\n⏰ Cập nhật lúc: `{time_str}`"
    )


def get_gold_report():
    gold_msg = get_single_asset_report("GC=F", "VÀNG THẾ GIỚI (GOLD)")
    time_str = get_vn_time().strftime("%H:%M - %d/%m/%Y")
    return f"{gold_msg}\n═══════════════════\n⏰ Cập nhật lúc: `{time_str}`"


def get_all_market_report():
    """Báo cáo gộp chung cả Dầu và Vàng"""
    wti_msg = get_single_asset_report("CL=F", "DẦU THÔ WTI (USOIL)")
    gold_msg = get_single_asset_report("GC=F", "VÀNG THẾ GIỚI (GOLD)")
    time_str = get_vn_time().strftime("%H:%M - %d/%m/%Y")
    return (
        f"⚡ *BẢN TIN THỊ TRƯỜNG TỔNG HỢP*\n\n{wti_msg}\n"
        f"═══════════════════\n{gold_msg}\n"
        f"═══════════════════\n⏰ Cập nhật lúc: `{time_str}`"
    )


# --- HÀM VẼ BIỂU ĐỒ XU HƯỚNG TỪ DATABASE ---
def generate_and_send_chart(symbol, title):
    """Vẽ biểu đồ xu hướng giá từ dữ liệu SQLite đã lưu"""
    try:
        with db_lock:
            conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            df_db = pd.read_sql_query(
                "SELECT timestamp, price FROM history WHERE symbol = ? ORDER BY id DESC LIMIT 72",
                conn,
                params=(symbol,),
            )
            conn.close()

        if df_db.empty or len(df_db) < 3:
            send_telegram_message(f"⚠️ Chưa đủ dữ liệu lịch sử để vẽ biểu đồ cho *{title}*.")
            return

        df_db = df_db.iloc[::-1].copy()

        plt.figure(figsize=(10, 5))
        plt.plot(
            pd.to_datetime(df_db["timestamp"]),
            df_db["price"],
            marker="o",
            color="tab:blue",
            linewidth=2,
            markersize=4,
        )
        plt.title(f"Biểu đồ biến động {title} (Lịch sử Bot)", fontsize=14, fontweight="bold")
        plt.xlabel("Thời gian (VN)", fontsize=10)
        plt.ylabel("Giá ($)", fontsize=10)
        plt.grid(True, linestyle="--", alpha=0.6)
        plt.xticks(rotation=25)
        plt.tight_layout()

        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=150)
        buf.seek(0)
        plt.close()

        send_telegram_photo(buf, f"📈 *Biểu đồ xu hướng thực tế: {title}*")

    except Exception as e:
        print(f"Lỗi vẽ biểu đồ: {e}")
        send_telegram_message(f"⚠️ Lỗi khi vẽ biểu đồ {title}.")


# --- LẮNG NGHE LỆNH TỪ TELEGRAM ---
def check_telegram_commands():
    last_update_id = 0
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    while True:
        try:
            params = {"offset": last_update_id + 1, "timeout": 30}
            response = requests.get(url, params=params, timeout=35)
            data = response.json()

            if data.get("ok") and data.get("result"):
                for update in data["result"]:
                    last_update_id = update["update_id"]
                    message = update.get("message") or {}
                    text = (message.get("text") or "").strip().lower()

                    if text in ["xem", "dau", "dầu"]:
                        print("Nhận lệnh Dầu. Đang gửi...")
                        report_msg = get_oil_report()
                        send_telegram_message("⚡ *BẢN TIN DẦU THÔ*\n\n" + report_msg)

                    elif text in ["vang", "gold", "vàng", "vàn"]:
                        print("Nhận lệnh Vàng. Đang gửi...")
                        report_msg = get_gold_report()
                        send_telegram_message("⚡ *BẢN TIN VÀNG THẾ GIỚI*\n\n" + report_msg)

                    elif text in ["chung", "all", "tonghop", "tổng hợp"]:
                        print("Nhận lệnh Tổng hợp. Đang gửi...")
                        report_msg = get_all_market_report()
                        send_telegram_message(report_msg)

                    elif text in ["bieudo dau", "biểu đồ dầu", "chart dau"]:
                        print("Gửi biểu đồ Dầu WTI...")
                        generate_and_send_chart("CL=F", "DẦU THÔ WTI (USOIL)")

                    elif text in ["bieudo vang", "biểu đồ vàng", "chart vang"]:
                        print("Gửi biểu đồ Vàng...")
                        generate_and_send_chart("GC=F", "VÀNG THẾ GIỚI (GOLD)")

                    elif text in ["/start", "/help", "help", "giúp"]:
                        help_msg = (
                            "🤖 *HƯỚNG DẪN SỬ DỤNG BOT CAUTURONG*\n\n"
                            "• `dau` hoặc `xem`: Xem báo cáo giá Dầu (WTI & Brent)\n"
                            "• `vang` hoặc `gold`: Xem báo cáo giá Vàng Thế Giới\n"
                            "• `chung`: Xem bảng tổng hợp cả Dầu và Vàng\n"
                            "• `bieudo dau`: Nhận ảnh biểu đồ xu hướng Dầu\n"
                            "• `bieudo vang`: Nhận ảnh biểu đồ xu hướng Vàng\n\n"
                            "⏱️ *Bot tự động gửi bản tin Dầu hằng giờ (05:00 - 21:00, Thứ 2 - Thứ 6) và gửi giá Vàng mỗi 2 giờ.*"
                        )
                        send_telegram_message(help_msg)

        except Exception as e:
            print(f"Lỗi đọc lệnh Telegram: {e}")
            time.sleep(5)


# --- LUỒNG GỬI GIÁ VÀNG TỰ ĐỘNG MỖI 2 GIỜ ---
def run_gold_2h_loop():
    """Cứ 2 giờ (7200 giây) gửi 1 tin thông báo giá vàng"""
    while True:
        time.sleep(GOLD_INTERVAL_SECONDS)
        try:
            now_vn = get_vn_time()
            # Thị trường vàng nghỉ giao dịch cuối tuần
            if now_vn.weekday() >= 5:
                print("Cuối tuần, tạm bỏ qua bản tin tự động giá vàng 2h.")
                continue
            print(f"Đang gửi thông báo giá vàng định kỳ 2h lúc {now_vn.strftime('%H:%M')}...")
            gold_msg = "🟡 *BẢN TIN GIÁ VÀNG TỰ ĐỘNG (2H)*\n\n" + get_gold_report()
            send_telegram_message(gold_msg)
        except Exception as e:
            print(f"Lỗi luồng gửi giá vàng 2h: {e}")


# --- VÒNG LẶP CHẠY BOT ĐỊNH KỲ ---
def run_bot():
    init_db()
    print("🚀 Bot (CAUTURONG) đang chạy...")
    init_time = get_vn_time().strftime("%Y-%m-%d %H:%M:%S")
    send_telegram_message(
        f"🚀 *Bot Báo Giá (CAUTURONG)* đã khởi động thành công lúc `{init_time}`!"
    )

    cmd_thread = Thread(target=check_telegram_commands)
    cmd_thread.daemon = True
    cmd_thread.start()

    gold_thread = Thread(target=run_gold_2h_loop)
    gold_thread.daemon = True
    gold_thread.start()

    last_sent_slot = ""

    while True:
        try:
            now_vn = get_vn_time()
            weekday = now_vn.weekday()  # 0-4 (Thứ 2 đến Thứ 6), 5-6 (Cuối tuần)
            current_hour = now_vn.hour
            current_minute = now_vn.minute
            current_date = now_vn.date()

            if weekday >= 5:
                print("Hôm nay là cuối tuần. Bot tạm nghỉ thông báo tự động.")
                time.sleep(300)
                continue

            is_after_start = (current_hour > 5) or (current_hour == 5 and current_minute >= 0)
            is_before_end = (current_hour < 21) or (current_hour == 21 and current_minute <= 0)
            is_allowed_time = is_after_start and is_before_end

            if is_allowed_time:
                if 0 <= current_minute <= 5:
                    slot_name = f"{current_date}-{current_hour}"
                else:
                    slot_name = None

                if slot_name and last_sent_slot != slot_name:
                    print(f"Đang gửi báo cáo định kỳ lúc {current_hour}:{current_minute:02d}...")
                    report_msg = get_oil_report()
                    send_telegram_message(report_msg)
                    last_sent_slot = slot_name
            else:
                print(f"Ngoài giờ thông báo ({current_hour}:{current_minute:02d}). Bot đang nghỉ.")

            time.sleep(30)

        except Exception as e:
            print(f"Lỗi vòng lặp báo cáo giá: {e}")
            time.sleep(60)


if __name__ == "__main__":
    t = Thread(target=run_bot)
    t.daemon = True
    t.start()

    run_web()

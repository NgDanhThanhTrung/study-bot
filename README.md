# Study Bot – Deployment & Operation Guide

Hướng dẫn triển khai và vận hành ứng dụng **Study Bot** (FastAPI + aiogram + MongoDB Atlas) trên server 512MB RAM, 1 CPU.

---

## Cấu trúc dự án

```
study_bot/
├── main.py              ← Entry point duy nhất
├── requirements.txt     ← Thư viện Python
├── .env.example         ← Template biến môi trường
├── .env                 ← Secrets (KHÔNG commit lên Git!)
├── .gitignore
└── static/
    └── index.html       ← Web Dashboard (client-side rendering)
```

---

## Bước 1 – Chuẩn bị môi trường

```bash
# Tạo và kích hoạt virtualenv
python3 -m venv .venv
source .venv/bin/activate       # Linux/macOS
# .venv\Scripts\activate        # Windows

# Cài đặt thư viện
pip install -r requirements.txt
```

---

## Bước 2 – Cấu hình biến môi trường

```bash
cp .env.example .env
nano .env   # Điền vào các giá trị thực tế
```

| Biến | Bắt buộc | Mô tả |
|---|---|---|
| `MONGODB_URI` | ✅ | Connection string MongoDB Atlas |
| `TELEGRAM_BOT_TOKEN` | ✅ | Token từ @BotFather |
| `WEBHOOK_URL` | ✅ | HTTPS URL public của server (ví dụ: `https://yourdomain.com`) |
| `ADMIN_PASSWORD` | ✅ | Mật khẩu Admin để bảo vệ các API chứa thông tin cá nhân |
| `WEBSITE_URL` | ❌ | URL trang web (mặc định = WEBHOOK_URL) |
| `WEBHOOK_SECRET` | ❌ | Secret token xác thực webhook (tự tạo nếu để trống) |

> [!IMPORTANT]  
> `WEBHOOK_URL` **bắt buộc phải là HTTPS**. Telegram không chấp nhận HTTP cho Webhook.  
> Nếu server chưa có SSL, dùng **Cloudflare Tunnel** (miễn phí) hoặc **Nginx + Certbot**.

---

## Bước 3 – Chạy ứng dụng

```bash
# Nạp .env trước khi chạy
export $(grep -v '^#' .env | xargs)

# Khởi động server - CHỈ 1 worker để tránh OOM
uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

> [!TIP]  
> Thêm `--loop uvloop` để tăng hiệu suất I/O bất đồng bộ trên Linux:  
> `uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1 --loop uvloop`

---

## Bước 4 – Chạy nền với systemd (Production)

Tạo file `/etc/systemd/system/studybot.service`:

```ini
[Unit]
Description=Study Bot (FastAPI + Telegram)
After=network.target

[Service]
Type=simple
User=www-data
WorkingDirectory=/opt/study_bot
EnvironmentFile=/opt/study_bot/.env
ExecStart=/opt/study_bot/.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1
Restart=on-failure
RestartSec=5s

# Giới hạn RAM để tránh OOM killer
MemoryMax=400M
MemorySwapMax=0

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable studybot
sudo systemctl start studybot
sudo systemctl status studybot
```

---

## Bước 5 – Nginx Reverse Proxy (Khuyến nghị)

```nginx
server {
    listen 443 ssl http2;
    server_name yourdomain.com;

    ssl_certificate     /etc/letsencrypt/live/yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/yourdomain.com/privkey.pem;

    location / {
        proxy_pass         http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header   Upgrade $http_upgrade;
        proxy_set_header   Connection keep-alive;
        proxy_set_header   Host $host;
        proxy_set_header   X-Real-IP $remote_addr;
        proxy_cache_bypass $http_upgrade;

        # Giới hạn kích thước file upload (cho .docx)
        client_max_body_size 5M;
    }
}
```

---

## API Reference

| Method | Endpoint | Mô tả | Auth |
|---|---|---|---|
| `POST` | `/api/register` | Đăng ký tài khoản mới | Không |
| `POST` | `/api/login` | Đăng nhập, nhận session cookie | Không |
| `POST` | `/admin/{admin_password}/api/logout` | Đăng xuất | Cookie + Admin PW |
| `GET` | `/admin/{admin_password}/api/my-progress` | Xem thống kê tiến trình học | Cookie + Admin PW |
| `GET` | `/admin/{admin_password}/api/link-telegram` | Tạo Deep Link liên kết Telegram | Cookie + Admin PW |
| `GET` | `/health` | Kiểm tra trạng thái hệ thống và kết nối DB | Không |
| `POST` | `/webhook` | Nhận Telegram Webhook (chỉ Telegram gọi) | Secret Header |

---

## Telegram Bot Commands

| Lệnh | Mô tả |
|---|---|
| `/start` | Kiểm tra trạng thái hoặc đăng nhập nhanh |
| `/start email pass` | Đăng nhập & kích hoạt qua Telegram |
| `/help` | Hướng dẫn sử dụng |
| `/hoc` | Bắt đầu học từ vựng Flashcard |
| `/tientrinh` | Xem tiến trình cá nhân |
| Upload `.docx` | Nhập từ vựng hàng loạt |

---

## RAM Optimization Notes

| Kỹ thuật | Lợi ích |
|---|---|
| Webhook thay Long Polling | Không chiếm CPU/RAM liên tục |
| `StaticFiles` thay SSR | Render về client, server chỉ gửi file |
| `motor` async driver | Non-blocking I/O, không tốn thread |
| `BytesIO` cho docx | Không ghi file tạm ra đĩa |
| Giới hạn upload 1MB | Ngăn chặn việc gửi file quá lớn làm sập RAM server lúc parse |
| Giải phóng RAM thủ công | Gọi `gc.collect()` ngay sau khi xử lý file `.docx` |
| Quét dọn Session định kỳ | Hạn chế phình bộ nhớ RAM lưu trữ session không hoạt động |
| Bảo mật không lộ diện | Admin Password được lưu cục bộ ở `localStorage` trên máy người dùng, không lưu cứng trên source code tĩnh |
| `PBKDF2` thay `bcrypt` | Kiểm soát được số vòng lặp, không OOM |
| `maxPoolSize=5` | Giới hạn connection pool MongoDB |
| `--workers 1` | Single process, không duplicate RAM |
| `MemoryMax=400M` | systemd giết process trước khi OOM |


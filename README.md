# Bot "cái loa" cho Discord

Bot tự vào một voice channel và phát lại mọi âm thanh đang phát trên máy Ubuntu. Không có lệnh chat.

## 1. Tạo bot (làm một lần, trên trình duyệt)

1. Vào <https://discord.com/developers/applications> → **New Application**.
2. Tab **Bot** → **Reset Token**, chép token. Không gửi token cho ai.
3. Tab **OAuth2** → **URL Generator**: chọn scope `bot`, quyền **View Channels**, **Connect**, **Speak**. Mở link ở cuối trang để mời bot vào server.
4. Trong Discord: **Settings → Advanced → Developer Mode**, rồi chuột phải voice channel → **Copy Channel ID**.

## 2. Cài trên Ubuntu

```bash
sudo apt install git python3-venv ffmpeg libopus0 pulseaudio-utils
git clone https://github.com/khaid2849/discord-music-streamming.git ~/discord-music-bot
cd ~/discord-music-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
nano .env    # điền DISCORD_TOKEN và VOICE_CHANNEL_ID
```

## 3. Chạy thử

```bash
set -a; . ./.env; set +a
.venv/bin/python bot.py
```

Bot vào voice channel. Sau đó **mới** mở YouTube trên Ubuntu (trình duyệt bất kỳ) và phát nhạc.

## 4. Tự chạy khi đăng nhập

```bash
mkdir -p ~/.config/systemd/user
cp discord-stream.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now discord-stream
journalctl --user -u discord-stream -f    # xem log
```

Dừng bot: `systemctl --user stop discord-stream`.

Trên webapp có ô chọn kênh cùng nút **Vào** / **Rời**. `VOICE_CHANNEL_ID` là kênh mặc định và quyết định server nào được liệt kê;
lựa chọn trên web được nhớ trong file `.voice_channel` (xoá file để về mặc định). Web ra lệnh cho bot qua cổng `BOT_PORT`
(mặc định 8766), chỉ nghe trên `127.0.0.1`. Rời kênh không dừng nhạc và hàng đợi.
Máy không có người ngồi đăng nhập thì bật auto-login cho user này.

## 5. Điều khiển YouTube từ máy khác (Remote Desktop)

Các bước dưới đây cho Ubuntu 24.04 bản có giao diện (GNOME).

**Trên Ubuntu:**

1. **Settings → System → Remote Desktop → Desktop Sharing**: bật **Desktop Sharing** và **Remote Control**, đặt username và password.
   Dùng đúng mục *Desktop Sharing*, không dùng *Remote Login* (nó mở phiên khác, không phải phiên bot đang thu).
   Ubuntu 22.04: **Settings → Sharing → Remote Desktop**.
2. **Settings → System → Users**: bật **Automatic Login**.
3. **Settings → Privacy & Security → Screen Lock**: tắt khoá màn hình tự động.
   **Settings → Power**: tắt tự tắt màn hình và tự suspend. Khoá màn hình sẽ làm mất kết nối.
4. Xem IP của máy: `hostname -I`.

**Trên máy điều khiển:**

- Windows: mở **Remote Desktop Connection**. Trong **Show Options → Local Resources → Remote audio → Settings**, chọn **Play on remote computer**.
- Mac: cài **Windows App** từ App Store, thêm PC, và đặt âm thanh phát trên máy từ xa (không phát về Mac).

Phải để âm thanh ở máy Ubuntu, nếu không tiếng có thể đi về máy điều khiển thay vì vào voice.

**Nếu gặp lỗi:**

- Sau khi khởi động lại thì mật khẩu Remote Desktop bị đổi: do auto-login không mở khoá keyring. Mở app **Passwords and Keys**, đổi mật khẩu của keyring *Login* thành rỗng, rồi đặt lại mật khẩu Remote Desktop. Đánh đổi: các mật khẩu lưu trong keyring sẽ không còn được mã hoá trên ổ đĩa.
- Màn hình đen hoặc không kết nối được khi máy không cắm màn hình: cắm một HDMI dummy plug.

**Dùng từ ngoài mạng nhà:** cài Tailscale trên cả hai máy và kết nối bằng IP Tailscale. Không mở cổng 3389 ra internet.

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

## Webapp điều khiển

`web.py` tìm bài bằng `yt-dlp` rồi mở trên một cửa sổ Chrome riêng của máy này; tiếng đi vào
loa ảo nên bot phát luôn. Cần Google Chrome và phiên desktop đang đăng nhập.

Đặt trong `.env`: `WEB_PUBLIC_HOST` là tên miền của máy trong
Tailscale, `WEB_HOST=127.0.0.1`, `WEB_PORT=8765`.

```bash
cp discord-web.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now discord-web
```

Mở ra internet bằng Tailscale Funnel, gắn vào đường dẫn `/music` (người xem không cần Tailscale):

```bash
sudo tailscale funnel --bg --set-path=/music http://127.0.0.1:8765
```

Mở `https://<WEB_PUBLIC_HOST>/music/`. Trang **không có mật khẩu**: ai có link đều điều khiển được.
Gỡ khỏi internet:
`sudo tailscale funnel --https=443 --set-path=/music off`

## Chặn quảng cáo

Cài uBlock Origin Lite bằng chính sách Chrome, áp dụng cho **mọi profile Chrome** trên máy:

```bash
sudo install -Dm644 chrome-adblock.json /etc/opt/chrome/policies/managed/discord-music-adblock.json
systemctl --user restart discord-web
```

Gỡ: xoá file đó trong `/etc/opt/chrome/policies/managed/` rồi khởi động lại Chrome.

## Lưu ý

- Bot đặt loa ảo `discord_stream` làm loa mặc định, nên **máy Ubuntu sẽ không phát ra loa thật**, và mọi âm thanh của máy (kể cả thông báo) đều vào voice.
- Trả lại loa thật: dừng bot, rồi chọn lại loa trong **Settings → Sound**.
- Bot bị kick sẽ tự vào lại sau vài giây. Muốn bot nghỉ thì dừng service.

## Không nghe thấy gì?

- Đóng trình duyệt rồi mở lại (khi bot đang chạy).
- Trong **Settings → Sound**, output phải là `discord_stream` (hoặc "Null Output"), âm lượng không bị tắt.
- Trên Discord, chuột phải bot, kiểm tra âm lượng người dùng.

Trang mặc định tiếng Anh, nút **VI/EN** đổi ngôn ngữ (trình duyệt nhớ lựa chọn). Trong hàng đợi, kéo tay nắm ở đầu mỗi bài để đổi thứ tự (hoặc chọn nó rồi bấm ↑ ↓), hoặc bấm nút mũi tên để đưa bài lên đầu. Nút bài trước
quay lại bài đã phát; bấm **bài tiếp** để trở lại.

## Thông báo bài hát vào Discord

Đặt trong `.env` rồi khởi động lại `discord-web`:

```
ANNOUNCE_CHANNEL_ID=<ID text channel>
WEB_PUBLIC_URL=https://<WEB_PUBLIC_HOST>/music/
```

Bot cần quyền **View Channel** và **Send Messages** ở channel đó. Mỗi bài mới là một tin nhắn;
khi hàng đợi đổi thì dòng "Tiếp theo" được sửa ngay trên tin đó.

## Kiểm thử

```bash
.venv/bin/python -m unittest -v
```

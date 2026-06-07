# Kiro Telegram Bot

Telegram bot untuk menjalankan Kiro CLI di VPS dari chat Telegram yang sudah
di-whitelist. Bot ini cocok untuk mengontrol Kiro dari HP tanpa membuka SSH.

## Fitur

- Whitelist Telegram chat ID lewat `ALLOWED_CHAT_IDS`.
- Project whitelist lewat `PROJECTS`; Kiro hanya berjalan di path yang disetujui.
- Tidak ada arbitrary shell command.
- Semua pemanggilan Kiro memakai argument list, bukan `shell=True`.
- Mendukung Kiro API key headless mode lewat `KIRO_API_KEY`.
- Output Kiro dibersihkan dari ANSI/control sequence sebelum dikirim ke Telegram.
- Long output otomatis dipecah menjadi beberapa pesan.
- `/cancel` membatalkan task Python sekaligus membunuh child process Kiro.
- Bisa dijalankan 24/7 sebagai `systemd` service di VPS Linux.

## Command Telegram

| Command | Fungsi |
|---|---|
| `/start`, `/help` | Menampilkan daftar command. |
| `/explain` | Menjelaskan command internal bot seperti `/runtools`, `/queue`, dan `/projects`. |
| `/status` | Menampilkan chat ID, project aktif, status task, binary Kiro, dan timeout. |
| `/whoami` | Menampilkan akun Kiro aktif di VPS. |
| `/run <prompt>` | Menjalankan prompt Kiro non-interactive mode. |
| `/runtrusted <prompt>` | Menjalankan prompt dengan `--trust-all-tools`. |
| `/runtools <tools> \| <prompt>` | Menjalankan prompt dengan tool trust terbatas, contoh `fs_read,fs_write`. |
| `/resume <session_id> \| <prompt>` | Melanjutkan session Kiro. |
| `/sessions` | Menampilkan session Kiro tersimpan. |
| `/delete_session <session_id>` | Menghapus session Kiro. |
| `/models` | Menampilkan model Kiro. |
| `/settings` | Menampilkan setting Kiro. |
| `/agents` | Menampilkan agent Kiro. |
| `/translate <instruction>` | Menjalankan subcommand translate jika tersedia di versi Kiro CLI. |
| `/doctor`, `/diagnostic` | Menampilkan informasi health/diagnostic Kiro. |
| `/projects` | Menampilkan daftar project whitelist. |
| `/project` | Menampilkan project aktif untuk chat kamu. |
| `/setproject <alias>` | Mengganti project aktif. |
| `/queue` | Mengecek apakah ada task berjalan. |
| `/cancel` | Membatalkan task berjalan. |
| `/logs` | Menampilkan tail dari `logs/bot.log`. |

## Kebutuhan

- Ubuntu VPS, direkomendasikan Ubuntu Server 24.04 LTS.
- Python 3.10+.
- Kiro CLI terinstall di VPS.
- Bot token dari Telegram BotFather.
- Telegram chat ID yang akan diizinkan.
- Kiro auth, salah satu:
  - `KIRO_API_KEY` untuk headless/non-interactive usage, atau
  - `kiro-cli login` untuk browser/device-flow login.

## Setup Telegram

1. Buka Telegram dan chat dengan [@BotFather](https://t.me/BotFather).
2. Buat bot baru dengan `/newbot`.
3. Simpan token bot ke `.env` sebagai `BOT_TOKEN`.
4. Cari chat ID kamu lewat [@userinfobot](https://t.me/userinfobot).
5. Masukkan chat ID ke `ALLOWED_CHAT_IDS`.

Contoh:

```env
BOT_TOKEN=123456789:AAExampleBotTokenReplaceMe
ALLOWED_CHAT_IDS=123456789,987654321
```

## Setup Azure VPS

Buat VM Linux di Azure:

- Image: Ubuntu Server 24.04 LTS.
- Auth: SSH public key.
- Inbound port: cukup SSH/22.
- Size awal: B1ms/B2s/B2ats cukup untuk bot ringan.

Login:

```bash
ssh -i /path/to/key.pem rapiip@PUBLIC_IP_AZURE
```

Install dependency:

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip unzip wget ca-certificates
```

## Install Kiro CLI di Ubuntu

```bash
wget https://desktop-release.q.us-east-1.amazonaws.com/latest/kiro-cli.deb
sudo dpkg -i kiro-cli.deb
sudo apt-get install -f -y
kiro-cli --version
```

Untuk API key headless mode, buat API key di `app.kiro.dev` lalu isi
`KIRO_API_KEY` di `.env`.

Untuk login device flow:

```bash
kiro-cli login --use-device-flow
kiro-cli whoami
```

## Install Bot di VPS

Copy project ke VPS, lalu:

```bash
sudo mkdir -p /opt/kiro-telegram-bot
sudo chown "$USER":"$USER" /opt/kiro-telegram-bot
cd /opt/kiro-telegram-bot

python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

cp .env.example .env
nano .env
chmod 600 .env
mkdir -p logs
```

## Environment Configuration

Contoh `.env` untuk VPS:

```env
BOT_TOKEN=123456789:AAExampleBotTokenReplaceMe
ALLOWED_CHAT_IDS=123456789,987654321
KIRO_API_KEY=replace_with_kiro_api_key
PROJECTS=main:/home/rapiip/projects/main
DEFAULT_PROJECT=main
KIRO_BIN=kiro-cli
COMMAND_TIMEOUT=300
OUTPUT_CHUNK_SIZE=3500
LOG_LINES=80
```

Buat project directory:

```bash
mkdir -p /home/rapiip/projects/main
```

Smoke test:

```bash
./venv/bin/python bot.py
```

Kirim `/status` ke Telegram. Jika bot membalas, stop manual test dengan
`Ctrl+C`.

## Systemd Service

Buat file:

```bash
sudo nano /etc/systemd/system/kiro-telegram-bot.service
```

Isi:

```ini
[Unit]
Description=Kiro Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=rapiip
Group=rapiip
WorkingDirectory=/opt/kiro-telegram-bot
EnvironmentFile=/opt/kiro-telegram-bot/.env
ExecStart=/opt/kiro-telegram-bot/venv/bin/python /opt/kiro-telegram-bot/bot.py
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Aktifkan:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now kiro-telegram-bot.service
sudo systemctl status kiro-telegram-bot.service
```

Lihat log:

```bash
journalctl -u kiro-telegram-bot.service -f
```

Restart setelah edit `.env` atau `bot.py`:

```bash
sudo systemctl restart kiro-telegram-bot.service
```

## Development

Install dependency test:

```bash
python -m venv venv
./venv/Scripts/pip install -r requirements-dev.txt
python -m pytest -q
```

Di Linux/macOS:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements-dev.txt
python -m pytest -q
```

## Catatan Keamanan

- Jangan commit `.env`.
- Jika token Telegram atau `KIRO_API_KEY` pernah bocor, revoke dan buat baru.
- Batasi SSH Azure ke IP kamu sendiri jika memungkinkan.
- Repo ini sebaiknya private jika masih berisi konfigurasi operasional atau
  riwayat deployment pribadi.

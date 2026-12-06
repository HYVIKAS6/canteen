# MIT BITE
**Skip the queue. Grab your bite.**

Cloud-Based College Canteen Pre-Ordering • Maharaja Institute of Technology Mysore  
Vikas H Y • 4MH24CA058 • Cloud Computing M23BCS505B • 2026–27

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/HYVIKAS6/canteen)

- **Live Demo URL:** [https://mit-bite-canteen.onrender.com](https://mit-bite-canteen.onrender.com) *(Deployed via [render.yaml](render.yaml). On Render Free, set `MIT_BITE_ADMIN_PASSWORD` privately in Render’s **Environment** settings so `flask --app run setup-admin` creates the `canteen` admin after `init-db`; set `MIT_BITE_ADMIN_RESET=1` for a one-time password reset and session invalidation, then remove it.)*
- **Local Preview URL:** `http://127.0.0.1:5000/` (Student) · `http://127.0.0.1:5000/admin` (Staff)

One Flask application serves local Jinja templates, JavaScript and food photographs. SQLite stores menu prices in paise, order-time prices, inventory, pickup bookings, customer accounts and staff roles. Use fictional details. Payment is at the counter.

## Admin login

- **Login:** [Admin panel](https://mit-bite-canteen.onrender.com/admin/login)
- **Username:** `canteen`
- **Password:** The value configured as `MIT_BITE_ADMIN_PASSWORD` in Render.

## Windows PowerShell
From the project folder, with Python 3.11 or newer installed, run:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
if (!(Test-Path .env)) { .\.venv\Scripts\python -c "import secrets,pathlib; pathlib.Path('.env').write_text('MIT_BITE_SECRET='+secrets.token_hex(32))" }
$env:MIT_BITE_SECRET = ((Get-Content .env | Where-Object { $_ -match '^MIT_BITE_SECRET=' }) -replace '^MIT_BITE_SECRET=','')
.\.venv\Scripts\python -m flask --app run init-db
.\.venv\Scripts\python -m flask --app run seed-demo
.\.venv\Scripts\python -m flask --app run create-admin canteen
.\.venv\Scripts\python -m flask --app run run --port 5000
```

Open http://127.0.0.1:5000/ and open /admin in a private window. The administrator command securely prompts for a password (12–128 characters). On subsequent launches reload the same secret from .env and run the final command. Use the same instance directory to retain tickets.

## Single Ubuntu VM on OpenStack DevStack
In Horizon select the approved project and create/import an SSH public key. In **Compute → Instances → Launch Instance**, choose the faculty-approved Ubuntu 24.04 Glance image, an available modest flavor (e.g. 1 vCPU and 2 GB RAM), the approved Neutron network/subnet and your key pair. Configure the security group with TCP 22 from the administrator's approved CIDR and TCP 80 or 443 from approved client CIDRs. Use a floating IP only if the authorized clients cannot route to the fixed address. Save the actual address from Horizon. SSH as the Ubuntu image user or use the Horizon console.

Transfer the reviewed source to `~/MIT.CANTEEN` on that VM. From that directory:

```bash
sudo apt update
sudo apt install -y python3-venv nginx rsync
id mitbite >/dev/null 2>&1 || sudo useradd --system --user-group --home-dir /var/lib/mit-bite --shell /usr/sbin/nologin mitbite
sudo mkdir -p /opt/mit-bite
sudo rsync -a --exclude=.git --exclude=.venv --exclude=.env --exclude=instance ./ /opt/mit-bite/
sudo chmod -R a+rX /opt/mit-bite
cd /opt/mit-bite
sudo python3 -m venv .venv
sudo .venv/bin/pip install -r requirements.txt
sudo install -d -m 700 -o mitbite -g mitbite /var/lib/mit-bite
sudo python3 - <<'PY'
import os, secrets
path = '/etc/mit-bite.env'
if not os.path.exists(path):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
        f.write('MIT_BITE_SECRET='+secrets.token_hex(32)+'\nMIT_BITE_INSTANCE=/var/lib/mit-bite\n')
PY
sudo bash -c 'set -a; source /etc/mit-bite.env; exec runuser -u mitbite --preserve-environment -- .venv/bin/flask --app run init-db'
sudo bash -c 'set -a; source /etc/mit-bite.env; exec runuser -u mitbite --preserve-environment -- .venv/bin/flask --app run seed-demo'
sudo bash -c 'set -a; source /etc/mit-bite.env; exec runuser -u mitbite --preserve-environment -- .venv/bin/flask --app run create-admin canteen'
sudo install -m 644 deployment/mit-bite.service /etc/systemd/system/
sudo install -m 644 deployment/nginx.conf /etc/nginx/sites-available/mit-bite
sudo ln -sfn /etc/nginx/sites-available/mit-bite /etc/nginx/sites-enabled/mit-bite
sudo unlink /etc/nginx/sites-enabled/default 2>/dev/null || true
sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl enable --now mit-bite nginx
sudo systemctl reload nginx
curl --fail http://127.0.0.1/menu -o /dev/null
```

Use a dedicated project VM for the example Nginx site. Ensure /opt/mit-bite source directories are traversable and files readable by mitbite, e.g. `sudo chmod -R a+rX /opt/mit-bite` before initialization. Dependencies can also be installed from an approved offline wheelhouse. For HTTPS install the approved certificate on Nginx, redirect HTTP to HTTPS, set MIT_BITE_SECURE_COOKIE=1 in the environment file and restart mit-bite. Secure-cookie mode requires HTTPS. Behind this example proxy, the staff login rate limit is shared across proxied clients.

## Faculty demonstration
1. Open /menu. Add one ₹65 Masala Dosa and two ₹20 Punjabi Samosas. Open checkout, sign in or register, and confirm all three portions remain.
2. Enter a fictional alias and sample USN and select a future slot. The displayed total is ₹105. Slots are offered for today and tomorrow within configured IST hours.
3. Place the order and record its actual token. Reopen the ticket from My Orders and open tracking.
4. In a separate staff session open /admin/kitchen, search for that token, start preparing and mark ready. The tracker checks every four seconds. Mark collected after pickup.
5. Restart the service, then reboot the VM when authorized. Check `systemctl is-active nginx mit-bite` and reopen the same ticket from the authorized remote client.

Capture the menu, filled order form and confirmation from this run. Also capture the actual Horizon instance, image/flavor, security group, approved network, service status, remote browser, kitchen queue and persisted ticket after reboot. Protect the private ticket URL in shared screenshots.

## Email recovery and optional sandbox payments

Set these optional environment variables in `.env` (Windows) or `/etc/mit-bite.env` (Ubuntu VM) to enable live SMTP password recovery / email verification and sandbox online payments:

- **SMTP Email Recovery:**
  - `MIT_BITE_MAIL_MODE=smtp` (or `outbox` in automated tests; defaults to `disabled` when `MIT_BITE_SMTP_HOST` is unset — never fabricates sent notices or prints reset links on public pages)
  - `MIT_BITE_SMTP_HOST`, `MIT_BITE_SMTP_PORT` (default `587`), `MIT_BITE_SMTP_USER`, `MIT_BITE_SMTP_PASS`, `MIT_BITE_SMTP_TLS=1`, `MIT_BITE_MAIL_FROM`
  - **Admin without verified email recovery:** run the authenticated VM-operator CLI command via SSH or PowerShell: `python -m flask --app run reset-admin-password <username>`
- **Optional Sandbox Payments:**
  - `MIT_BITE_PAYMENT_KEY_ID`, `MIT_BITE_PAYMENT_KEY_SECRET`, `MIT_BITE_PAYMENT_WEBHOOK_SECRET` (HMAC-SHA256 verification on `/api/payments/verify/<reference>` and `/api/payments/webhook`)
  - `MIT_BITE_DEMO_PAYMENT_CLAIM=1` (default `1`; enables the student `"I've paid"` claim flow for academic demonstration, always requiring manual staff/admin verification before marking `Paid`)

## Verification and storage
Run `python -m unittest discover -s tests -v` using the virtual environment. Tests use temporary databases. Live data defaults to instance/canteen.sqlite3. Back up using SQLite's backup API or stop the service before copying the entire instance directory, including uploads. Keep the session secret private and stable. Guest orders placed with this version use the original browser session. Pre-account tickets retain their original private bearer links. New signed-in tickets are accessible from the customer's account.

```mermaid
flowchart LR
  Student[Student browser] --> N[Nginx on Ubuntu VM]
  Staff[Staff browser] --> N
  N --> G[Gunicorn and Flask]
  G --> DB[(Local SQLite)]
  G --> A[Local assets and uploads]
```

For the optional Chromium test, install Playwright in a test environment containing the application dependencies. Run `python -m pip install playwright`, `python -m playwright install chromium`, then `python tests/browser_flow.py`. The test starts its own temporary Flask server, signs in using isolated browser contexts and restarts the server before reopening the ticket. Set BITE_TEST_OUTPUT to a directory to retain screenshots. BITE_TEST_CHROMIUM can select an existing Chromium executable.

## API and route reference

All state-changing endpoints (`POST`) require a valid CSRF token (`X-CSRF-Token` header for JSON calls or `csrf` form field), enforce `HttpOnly` + `SameSite=Lax` session cookies (`Secure` when `MIT_BITE_SECURE_COOKIE=1`), and never trust client-supplied prices or totals.

| Route | Method | Allowed Roles | Request Fields | Response Fields / Behavior |
| --- | --- | --- | --- | --- |
| `/api/slots` | `GET` | Public / Customer | Query: `prep` (0–120), `items` (CSV menu IDs) | `slots`, `timeline` (`available`, `filling`, `full`, `closed`), `window_compatible`, `conflicts`, `recommended_slot`, `prep` |
| `/api/orders` | `POST` | Public / Customer | JSON: `guest`, `usn`, `notes`, `slot`, `key` (idempotency), `items` (`{id: qty}`) | `url` (private ticket path) or `400`/`429` JSON `error` |
| `/api/order/<reference>` | `GET` | Order owner (customer or guest session) | Path: opaque `reference` | `status`, `label`, `can_cancel`, `refreshed_at`, `history` |
| `/order/<reference>/cancel` | `POST` | Order owner (when `Placed`) | Form: `csrf`, optional `next` | Cancels order, restores stock once, `303` redirect |
| `/api/order/<reference>/cancel` | `POST` | Order owner (when `Placed`) | Header: `X-CSRF-Token` | JSON `{ status, label, can_cancel }` |
| `/my-orders` | `GET` | Customer / Guest session | Query: `status` (`All`, `Placed`, `Preparing`, `Ready`, `Collected`, `Cancelled`) | Filtered HTML order history and counts |
| `/account/<action>` | `GET`, `POST` | Public (`register` creates customer only) | Form: `csrf`, `username`, `password` (12–128 chars) | Rate-limited (`25/15m`), preserves cart & migrates guest orders |
| `/admin` | `GET` | `admin` (`kitchen` redirects to `/admin/kitchen`) | Query: `range` (`today`, `7d`, `30d`, `custom`), `start`, `end` | Operations dashboard with charts + accessible tables |
| `/api/admin/analytics` | `GET` | `admin` | Query: `range`, `start`, `end` | `range`, `range_label`, `summary` (incl. `avg_prep_minutes`, `median_prep_minutes`), `by_window`, `top_items`, `by_status` |
| `/admin/kitchen` & `/api/admin/kitchen` | `GET` | `admin`, `kitchen` | Query: `date`, `status`, `token` | Grouped pickup `windows`, `due_soon`/`overdue`, `counts`, `refreshed_at` |
| `/admin/orders/<id>/status` | `POST` | `admin`, `kitchen` | `csrf`, `status` (`Preparing`, `Ready`, `Collected`, `Cancelled`, `Rejected`) | Validated state transition + `audit_logs`; JSON (`fetch`) or `303` |
| `/admin/menu`, `/admin/menu/new`, `/admin/menu/<id>` | `GET`, `POST` | `admin` | `name`, `description`, `category`, `dietary`, `price`, `prep`, `portion`, `serving_start`, `serving_end`, `stock`, `low_stock`, `image`, `available`, `special`, `archived` | Creates/updates menu item + inventory & audit logs |
| `/admin/menu/<id>/toggle` | `POST` | `admin` | Form: `csrf` | Toggles `available` (sold out) and `303` redirects |
| `/admin/capacity` | `GET`, `POST` | `admin` | `action=default` (`capacity`, `paused`) or `action=slot` (`starts`, `capacity`, `closed`) | Adjusts per-slot or default pickup capacity & open/closed state |

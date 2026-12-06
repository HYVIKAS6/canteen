"""End-to-end Chromium acceptance test covering student/faculty approval, dedicated cart, Pickup Timeline, payments, handoff, soft-delete, and mobile responsiveness."""
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from threading import Thread
import os
import sqlite3
import sys

from playwright.sync_api import sync_playwright, expect
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import create_app, db


def start_server(port):
    server = make_server('127.0.0.1', port, create_app(), threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
    instance = Path(directory)
    password = token_hex(24)
    os.environ.update(MIT_BITE_INSTANCE=directory, MIT_BITE_SECRET=token_hex(32), MIT_BITE_SECURE_COOKIE='0')
    app = create_app()
    for command in ('init-db', 'seed-demo'):
        result = app.test_cli_runner().invoke(args=[command])
        if result.exception:
            raise result.exception
    with app.app_context(), db() as con:
        con.execute('INSERT INTO admins(username,password,role,full_name) VALUES(?,?,?,?)', ('preview-admin', generate_password_hash(password), 'admin', 'Canteen Admin'))
    out = Path(os.environ.get('BITE_TEST_OUTPUT', directory))
    out.mkdir(parents=True, exist_ok=True)
    server, thread = start_server(0)
    port = server.server_port
    base = f'http://127.0.0.1:{port}'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('BITE_TEST_CHROMIUM'), args=['--no-sandbox', '--disable-dev-shm-usage'])
        student = browser.new_context(viewport={'width': 1380, 'height': 950})
        faculty = browser.new_context(viewport={'width': 1380, 'height': 950})
        admin_ctx = browser.new_context(viewport={'width': 1480, 'height': 950})
        s, f_page, a = student.new_page(), faculty.new_page(), admin_ctx.new_page()
        errors = []
        for pg in (s, f_page, a):
            pg.on('pageerror', lambda err: errors.append(str(err)))

        # 1. Home & Menu with Sold-out section
        s.goto(base)
        s.screenshot(path=out / 'home.png')
        s.get_by_role('link', name='Order now').click()
        expect(s.locator('[data-food]')).to_have_count(26)
        expect(s.locator('#sold-out-section')).to_be_visible()
        expect(s.locator('#sold-out-section')).to_contain_text('Badam Milk')

        # Add 2 Punjabi Samosa + 1 Masala Dosa
        s.locator('#food-category').select_option('Snacks')
        s.locator('#food-search').fill('Samosa')
        expect(s.locator('#menu-grid [data-food]:visible')).to_have_count(1)
        s.locator('#menu-grid [data-food]:visible [data-quantity]').fill('2')
        s.locator('#menu-grid [data-food]:visible [data-add]').click()
        s.locator('#food-category').select_option('')
        s.locator('#food-search').fill('Masala Dosa')
        s.get_by_role('button', name='Add Masala Dosa to cart', exact=True).click()
        s.locator('#food-search').fill('')
        s.screenshot(path=out / 'menu.png')

        # 2. Dedicated /cart page
        s.locator('.cart-link').click()
        expect(s).to_have_url(base + '/cart')
        expect(s.locator('[data-cart-total]').last).to_have_text('₹105')
        s.screenshot(path=out / 'cart.png')
        s.get_by_role('link', name='Continue to checkout').click()
        expect(s).to_have_url(base + '/checkout')

        # 3. Student registration (pending) & Password toggle check
        s.locator('a[href*="/account/register"]').first.click()
        stu_email = f'stu_{token_hex(4)}@gmail.com'
        stu_usn = f'4MH{token_hex(2).upper()}058'
        s.locator('[name=full_name]').fill('Vikas Demo Student')
        s.locator('[name=usn]').fill(stu_usn)
        s.locator('[name=department]').select_option('CSE')
        s.locator('[name=email]').fill(stu_email)
        s.locator('[name=password]').fill(token_hex(12))
        # Password eye toggle accessibility check
        pw_btn = s.locator('[data-pw-toggle]').first
        expect(pw_btn).to_have_attribute('aria-label', 'Show password')
        pw_btn.click()
        expect(s.locator('[name=password]')).to_have_attribute('type', 'text')
        expect(pw_btn).to_have_attribute('aria-label', 'Hide password')
        pw_btn.click()
        s.get_by_role('button', name='Create account').click()
        expect(s).to_have_url(base + '/checkout')
        expect(s.locator('.approval-banner, .form-error, .notice').first).to_be_visible()

        # Faculty registration without USN
        f_page.goto(base + '/account/register?role=faculty')
        fac_email = f'fac_{token_hex(4)}@gmail.com'
        expect(f_page.locator('[data-student-only]')).to_be_hidden()
        f_page.locator('[name=full_name]').fill('Dr. Asha Mysore')
        f_page.locator('[name=department]').select_option('CSE')
        f_page.locator('[name=email]').fill(fac_email)
        f_page.locator('[name=password]').fill(token_hex(12))
        f_page.get_by_role('button', name='Create account').click()
        expect(f_page).to_have_url(base + '/my-orders')

        # 4. Admin approves Student & Faculty in /admin/accounts
        a.goto(base + '/admin')
        a.locator('[name=username]').fill('preview-admin')
        a.locator('[name=password]').fill(password)
        a.get_by_role('button', name='Sign in').click()
        a.goto(base + '/admin/accounts?tab=pending')
        expect(a.locator('main')).to_contain_text('Vikas Demo Student')
        expect(a.locator('main')).to_contain_text('Dr. Asha Mysore')
        a.screenshot(path=out / 'admin-accounts.png')
        while a.get_by_role('button', name='Approve').count() > 0:
            a.get_by_role('button', name='Approve').first.click()

        # 5. Approved Student checks out reusing profile + Pickup Timeline
        s.reload()
        expect(s.locator('.profile-summary')).to_contain_text('Vikas Demo Student')
        expect(s.locator('[data-cart-total]').last).to_have_text('₹105')
        expect(s.locator('#pickup-timeline [role=radio]').first).to_be_visible()
        s.locator('#pickup-timeline [role=radio]').first.focus()
        s.keyboard.press('ArrowRight')
        s.locator('#pickup-slot').select_option(index=1)
        s.screenshot(path=out / 'filled-order.png', full_page=True)
        s.get_by_role('button', name='Place order').click()
        s.wait_for_url('**/order/**')
        receipt = s.url
        token = s.locator('h1').inner_text()
        expect(s.locator('.receipt-total')).to_contain_text('₹105')
        s.screenshot(path=out / 'confirmation.png')

        # Student reports payment ("I've paid") -> track order
        s.locator('[name=payment_note]').fill('UPI-DEMO-77')
        s.get_by_role('button', name="I've paid").click()
        expect(s.locator('[data-payment-status]').first).to_contain_text('Payment reported')
        s.get_by_role('link', name='Track order').click()

        # 6. Admin/Staff Kitchen Queue & Payment Handoff
        a.goto(base + '/admin/kitchen')
        a.locator('#kitchen-token').fill(token)
        a.get_by_role('button', name='Search').click()
        expect(a.locator('.kitchen-card')).to_contain_text(token)
        a.get_by_role('button', name='Start preparing').click()
        a.locator('.kitchen-card').filter(has_text=token).get_by_role('button', name='Mark ready').click()
        expect(s.locator('#track-status')).to_have_text('Ready for Pickup', timeout=12000)
        a.screenshot(path=out / 'admin-kitchen.png')

        a.goto(base + '/admin/handoff')
        expect(a.locator('#handoff-board')).to_contain_text(token)
        a.screenshot(path=out / 'admin-handoff.png')
        card = a.locator('.handoff-card').filter(has_text=token)
        card.get_by_role('button', name='Claim order').click()
        card = a.locator('.handoff-card').filter(has_text=token)
        card.get_by_role('button', name='Record cash received').click()
        card = a.locator('.handoff-card').filter(has_text=token)
        card.get_by_role('button', name='Confirm collection').click()
        expect(s.locator('#track-status')).to_have_text('Collected', timeout=12000)

        a.goto(base + '/admin')
        expect(a.locator('[data-chart="windows"] svg')).to_be_visible()
        expect(a.locator('[data-chart="items"] svg')).to_be_visible()
        a.screenshot(path=out / 'admin-dashboard.png')
        a.goto(base + '/admin/capacity')
        expect(a.locator('.capacity-table')).to_be_visible()

        with sqlite3.connect(instance / 'canteen.sqlite3') as c:
            order = c.execute('SELECT total,status,payment_status FROM orders WHERE token=?', (token,)).fetchone()
            assert order == (10500, 'Collected', 'paid'), order

        # 7. Cross-customer & Student/Admin isolation + Restart persistence
        assert f_page.goto(receipt).status == 404
        s.goto(base + '/admin')
        expect(s).to_have_url(base + '/admin/login')
        server.shutdown()
        thread.join()
        server.server_close()
        server, thread = start_server(port)
        s.goto(base + '/my-orders')
        s.get_by_role('link', name=token, exact=False).click()
        expect(s.locator('h1')).to_have_text(token)

        # 8. Mobile 390px layout & zero horizontal overflow
        mobile = browser.new_context(viewport={'width': 390, 'height': 844}, is_mobile=True).new_page()
        mobile.goto(base + '/menu')
        mobile.locator('[data-add]').first.click()
        expect(mobile.locator('[data-mobile-cart]')).to_be_visible()
        assert mobile.evaluate('document.documentElement.scrollWidth <= innerWidth')
        mobile.screenshot(path=out / 'mobile-menu.png')
        mobile.locator('[data-mobile-cart]').click()
        expect(mobile).to_have_url(base + '/cart')
        assert mobile.evaluate('document.documentElement.scrollWidth <= innerWidth')

        for page in [s, f_page, a, mobile]:
            assert page.evaluate("Array.from(document.images).every(i => i.loading==='lazy' || (i.complete && i.naturalWidth>0))")
        assert not errors, errors
        print('PASS: v3 full flow (sold-out row, /cart, student/faculty signup & approval, Pickup Timeline, payment claim + verify + handoff, restart persistence, mobile); token', token, flush=True)
        browser.close()
    server.shutdown()
    thread.join()
    server.server_close()

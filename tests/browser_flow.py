"""Optional Chromium acceptance test. Uses a temporary instance and restarts the HTTP server."""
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
        con.execute('INSERT INTO admins(username,password) VALUES(?,?)', ('preview-staff', generate_password_hash(password)))
    out = Path(os.environ.get('BITE_TEST_OUTPUT', directory))
    out.mkdir(parents=True, exist_ok=True)
    server, thread = start_server(0)
    port = server.server_port
    base = f'http://127.0.0.1:{port}'
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ.get('BITE_TEST_CHROMIUM'),args=['--no-sandbox','--disable-dev-shm-usage'])
        student=browser.new_context(viewport={'width':1380,'height':950})
        staff=browser.new_context(viewport={'width':1480,'height':950})
        s,a=student.new_page(),staff.new_page()
        errors=[]
        s.on('pageerror',lambda error:errors.append(str(error)))
        a.on('pageerror',lambda error:errors.append(str(error)))
        s.goto(base)
        s.screenshot(path=out/'home.png')
        s.get_by_role('link',name='Order now').click()
        expect(s.locator('[data-food]')).to_have_count(26)
        s.locator('#food-category').select_option('Snacks')
        s.locator('#food-search').fill('Samosa')
        expect(s.locator('[data-food]:visible')).to_have_count(1)
        s.locator('[data-food]:visible [data-quantity]').fill('2')
        s.locator('[data-food]:visible [data-add]').click()
        s.locator('#food-category').select_option('')
        s.locator('#food-search').fill('Masala Dosa')
        s.get_by_role("button",name="Add Masala Dosa to cart",exact=True).click()
        s.locator('#food-search').fill('')
        s.screenshot(path=out/'menu.png')
        s.get_by_role('link',name='Go to checkout').click()
        s.get_by_role('link',name='Sign in to save').click()
        s.get_by_role('link',name='Create a student account').click()
        s.locator('[name=username]').fill('demo_'+token_hex(4))
        s.locator('[name=password]').fill(token_hex(12))
        s.get_by_role('button',name='Register').click()
        expect(s).to_have_url(base+'/checkout')
        expect(s.locator('[data-cart-total]').last).to_have_text('₹105')
        expect(s.locator('#pickup-timeline [role=radio]').first).to_be_visible()
        s.locator('#pickup-timeline [role=radio]').first.focus()
        s.keyboard.press('ArrowRight')
        s.locator('[name=guest]').fill('Demo Student')
        s.locator('[name=usn]').fill('DEMO0001')
        s.locator('#pickup-slot').select_option(index=1)
        s.screenshot(path=out/'filled-order.png',full_page=True)
        s.get_by_role('button',name='Place order').click()
        s.wait_for_url('**/order/**')
        receipt=s.url
        token=s.locator('h1').inner_text()
        expect(s.locator('.receipt-total')).to_contain_text('₹105')
        s.screenshot(path=out/'confirmation.png')
        s.get_by_role('link',name='Track order').click()
        a.goto(base+'/admin')
        a.get_by_label('Username').fill('preview-staff')
        a.get_by_label('Password').fill(password)
        a.get_by_role('button',name='Sign in').click()
        a.get_by_role('link',name='Open kitchen board').click()
        a.locator('[name=token]').fill(token)
        a.get_by_role('button',name='Search').click()
        expect(a.locator('.kitchen-card')).to_contain_text(token)
        a.get_by_role('button',name='Start preparing').click()
        a.locator('.kitchen-card').filter(has_text=token).get_by_role('button',name='Mark ready').click()
        expect(s.locator('#track-status')).to_have_text('Ready for Pickup',timeout=12000)
        a.screenshot(path=out/'admin-kitchen.png')
        a.goto(base+'/admin')
        expect(a.locator('[data-chart="windows"] svg')).to_be_visible()
        expect(a.locator('[data-chart="items"] svg')).to_be_visible()
        a.screenshot(path=out/'admin-dashboard.png')
        a.goto(base+'/admin/capacity')
        expect(a.locator('.capacity-table')).to_be_visible()
        with sqlite3.connect(instance/'canteen.sqlite3') as c:
            order=c.execute('SELECT total,status FROM orders WHERE token=?',(token,)).fetchone()
            assert order==(10500,'Ready'),order
        other=browser.new_context().new_page()
        other.goto(base+'/account/register')
        other.locator('[name=username]').fill('other_'+token_hex(4))
        other.locator('[name=password]').fill(token_hex(12))
        other.get_by_role('button',name='Register').click()
        assert other.goto(receipt).status==404
        s.goto(base+'/admin')
        expect(s).to_have_url(base+'/admin/login')
        server.shutdown()
        thread.join()
        server.server_close()
        server, thread = start_server(port)
        s.goto(base+'/my-orders')
        s.get_by_role('link',name=token,exact=False).click()
        expect(s.locator('h1')).to_have_text(token)
        mobile=browser.new_context(viewport={'width':390,'height':844},is_mobile=True).new_page()
        mobile.goto(base+'/menu')
        mobile.locator('[data-add]').first.click()
        expect(mobile.locator('[data-mobile-cart]')).to_be_visible()
        assert mobile.evaluate('document.documentElement.scrollWidth <= innerWidth')
        mobile.screenshot(path=out/'mobile-menu.png')
        for page in [s,a,mobile]:
            assert page.evaluate("Array.from(document.images).every(i => i.loading==='lazy' || (i.complete && i.naturalWidth>0))")
        assert not errors,errors
        print('PASS: menu filters, cart through registration, ₹105 receipt, SQLite total, token in queue, Ready polling, student/admin isolation, second student denied, Flask worker restart, mobile cart; token',token,flush=True)
        browser.close()
    server.shutdown()
    thread.join()
    server.server_close()

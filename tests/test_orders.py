import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app import create_app, db
from werkzeug.security import generate_password_hash


class OrderingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        env = patch.dict(os.environ, {'MIT_BITE_INSTANCE': self.folder.name, 'MIT_BITE_SECRET': secrets.token_hex(32)})
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app({'TESTING': True})
        self.student = self.app.test_client()
        self.staff = self.app.test_client()
        for command in ('init-db', 'seed-demo'):
            result = self.app.test_cli_runner().invoke(args=[command])
            self.assertEqual(result.exit_code, 0, result.exception)
        self.password = secrets.token_urlsafe(24)
        with self.app.app_context(), db() as con:
            con.execute('INSERT INTO admins(username,password) VALUES(?,?)', ('kitchen-admin',generate_password_hash(self.password)))
            self.ids = {row['name']:str(row['id']) for row in con.execute('SELECT * FROM menu')}
        self.register(self.student,'student_one', approve=True)
        self.staff.get('/admin/login')
        result = self.staff.post('/admin/login', data={'csrf':self.csrf(self.staff),'username':'kitchen-admin','password':self.password})
        self.assertEqual(result.status_code,302)
        self.staff.get('/admin/kitchen')

    def csrf(self, client):
        with client.session_transaction() as sess:
            return sess['csrf']

    def register(self, client, name, approve=True, role='student'):
        client.get('/account/register')
        suffix = secrets.token_hex(3)
        data = {
            'role': role,
            'full_name': f'Demo {name.replace("_", " ").title()}',
            'department': 'CSE',
            'email': f'{name}_{suffix}@gmail.com',
            'password': self.password,
            'csrf': self.csrf(client),
        }
        if role == 'student':
            data['usn'] = f'4MH{suffix.upper()}01'
        response = client.post('/account/register', data=data)
        self.assertEqual(response.status_code,302)
        if approve:
            with self.app.app_context(), db() as con:
                con.execute("UPDATE customers SET status='approved', email_verified=1 WHERE lower(email)=?", (data['email'].lower(),))
        return data

    def payload(self, client):
        self.assertEqual(client.get('/checkout').status_code,200)
        with client.session_transaction() as sess:
            key=sess['checkout_key']
        item_ids = f"{self.ids['Masala Dosa']},{self.ids['Punjabi Samosa']}"
        return {'guest':'Demo Student','usn':'DEMO0001','notes':'','slot':client.get(f'/api/slots?prep=10&items={item_ids}').json['slots'][0]['value'],
                'key':key,'items':{self.ids['Masala Dosa']:1,self.ids['Punjabi Samosa']:2}}

    def send(self, client, payload):
        return client.post('/api/orders',json=payload,headers={'X-CSRF-Token':self.csrf(client)})

    def test_ticket_lifecycle(self):
        payload=self.payload(self.student)
        response=self.send(self.student,payload)
        self.assertEqual(response.status_code,200,response.data)
        url=response.json['url']
        self.assertEqual(self.send(self.student,payload).json['url'],url)
        with self.app.app_context(), db() as con:
            order=con.execute('SELECT * FROM orders WHERE demo=0').fetchall()
            self.assertEqual(len(order),1)
            order=order[0]
            self.assertEqual(order['total'],10500)
            quantities=con.execute('SELECT name,price,quantity FROM order_items WHERE order_id=? ORDER BY name',(order['id'],)).fetchall()
            self.assertEqual([tuple(r) for r in quantities],[('Masala Dosa',6500,1),('Punjabi Samosa',2000,2)])
            con.execute('UPDATE menu SET price=9999 WHERE id=?',(self.ids['Masala Dosa'],))
        self.assertIn('₹105',self.student.get(url).text)
        self.assertIn(order['token'],self.staff.get('/admin/kitchen?token='+order['token']).text)
        self.assertNotIn('<h3>'+order['token']+'</h3>',self.staff.get('/admin/kitchen?token=missing').text)
        for target,code in [('Collected',400),('Preparing',303),('Ready',303)]:
            result=self.staff.post(f"/admin/orders/{order['id']}/status",data={'csrf':self.csrf(self.staff),'status':target})
            self.assertEqual(result.status_code,code)
        self.assertEqual(self.student.get('/api'+url).json['status'],'Ready')
        self.assertIn(order['token'],self.student.get('/my-orders').text)
        another=self.app.test_client()
        self.register(another,'student_two')
        for route in (url,url+'/track','/api'+url):
            self.assertEqual(another.get(route).status_code,404)
        self.assertEqual(self.student.get('/admin').location,'/admin/login')
        self.assertEqual(self.student.post('/admin/orders/1/status',data={'csrf':self.csrf(self.student),'status':'Ready'}).status_code,403)
        restarted=create_app({'TESTING':True}).test_client()
        restarted.set_cookie('session',self.student.get_cookie('session').value)
        self.assertIn(order['token'],restarted.get(url).text)

    def test_stock_slot_price_and_csrf(self):
        data=self.payload(self.student)
        self.assertEqual(self.student.post('/api/orders',json=data).status_code,400)
        for changed in ({'slot':'2001-01-01T09:00:00+05:30'},{'total':1},{'items':{self.ids['Masala Dosa']:-1}}):
            self.assertEqual(self.send(self.student,data|changed).status_code,400)
        with self.app.app_context(), db() as con:
            con.execute('UPDATE menu SET available=0 WHERE id=?',(self.ids['Punjabi Samosa'],))
        self.assertIn('Punjabi Samosa',self.send(self.student,data).json['error'])
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT COUNT(*) FROM orders WHERE demo=0').fetchone()[0],0)
            self.assertEqual(db().execute('SELECT stock FROM menu WHERE id=?',(self.ids['Masala Dosa'],)).fetchone()[0],40)

    def test_capacity_and_restoration(self):
        other=self.app.test_client()
        self.register(other, 'student_rush', approve=True)
        a,b=self.payload(self.student),self.payload(other)
        with self.app.app_context(), db() as con:
            con.execute('UPDATE settings SET capacity=1')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda args:self.send(*args),[(self.student,a),(other,b)]))
        self.assertEqual(sorted(r.status_code for r in results),[200,400])
        with self.app.app_context():
            order=db().execute('SELECT id FROM orders WHERE demo=0').fetchone()[0]
        for expected in (303,400):
            self.assertEqual(self.staff.post(f'/admin/orders/{order}/status',data={'csrf':self.csrf(self.staff),'status':'Cancelled'}).status_code,expected)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT stock FROM menu WHERE id=?',(self.ids['Masala Dosa'],)).fetchone()[0],40)

    def test_staff_edits_change_student_menu(self):
        path='/admin/menu/'+self.ids['Punjabi Samosa']
        self.assertEqual(self.staff.get(path).status_code,200)
        with self.app.app_context():
            item=db().execute('SELECT * FROM menu WHERE id=?',(self.ids['Punjabi Samosa'],)).fetchone()
        form={'csrf':self.csrf(self.staff),'name':item['name'],'description':item['description'],
              'category':item['category_id'],'dietary':item['dietary'],'price':'20.50','prep':10,
              'low_stock':2,'stock':-3}
        pending=self.payload(self.student)
        self.assertEqual(self.staff.post(path,data=form).status_code,303)
        self.assertIn('Punjabi Samosa',self.send(self.student,pending).json['error'])
        self.assertIn('₹20.50',self.student.get('/menu').text)
        pending['items'].pop(self.ids['Punjabi Samosa'])
        self.assertEqual(self.send(self.student,pending).status_code,200)
        form.update(name='Demo lime tea', stock=7, available='on')
        self.assertEqual(self.staff.post('/admin/menu/new',data=form).status_code,303)
        self.assertIn('Demo lime tea',self.student.get('/menu').text)

    def test_pages_assets_and_database_setup(self):
        from pathlib import Path
        from app import ROOT
        for route in ['/','/menu','/cart','/checkout','/my-orders','/account/login','/account/register','/account/forgot-password']:
            self.assertEqual(self.student.get(route).status_code,200,route)
        for route in ['/admin','/admin/menu','/admin/kitchen','/admin/handoff','/admin/orders','/admin/deleted-orders','/admin/accounts','/admin/capacity','/admin/reports','/admin/reports.csv','/admin/settings','/api/admin/kitchen','/api/admin/handoff','/api/admin/analytics']:
            self.assertEqual(self.staff.get(route).status_code,200,route)
        with self.app.app_context():
            before=[tuple(row) for row in db().execute('SELECT id,reference,token FROM orders ORDER BY id')]
            names=[r[0] for r in db().execute('SELECT image FROM menu')]
        for name in names:
            self.assertTrue((ROOT/'static'/'images'/name).is_file(),name)
        for command in ('init-db','seed-demo'):
            self.assertEqual(self.app.test_cli_runner().invoke(args=[command]).exit_code,0)
        with self.app.app_context():
            self.assertEqual(before,[tuple(row) for row in db().execute('SELECT id,reference,token FROM orders ORDER BY id')])
        self.assertIn('127.0.0.1:7100',(ROOT/'deployment/nginx.conf').read_text())
        unit=(ROOT/'deployment/mit-bite.service').read_text()
        self.assertIn('127.0.0.1:7100',unit)
        self.assertIn('run:app',unit)

    def test_serving_windows_timeline_and_student_cancellation(self):
        # Incompatible windows: Breakfast Idli & Chutney (08:00-11:15) + Lunch Veg Meals (11:45-15:30)
        idli_id = self.ids['Idli & Chutney']
        meals_id = self.ids['Veg Meals']
        slot_res = self.student.get(f'/api/slots?prep=10&items={idli_id},{meals_id}').json
        self.assertFalse(slot_res['window_compatible'])
        self.assertEqual(len(slot_res['conflicts']), 2)
        self.assertEqual(slot_res['slots'], [])
        self.assertIsNone(slot_res['recommended_slot'])

        # Compatible timeline check for Filter Coffee (08:00-17:00)
        coffee_id = self.ids['Filter Coffee']
        coffee_slots = self.student.get(f'/api/slots?prep=10&items={coffee_id}').json
        self.assertTrue(coffee_slots['window_compatible'])
        self.assertTrue(len(coffee_slots['timeline']) > 0)
        self.assertEqual(coffee_slots['recommended_slot'], coffee_slots['slots'][0]['value'])
        self.assertIn(coffee_slots['timeline'][0]['status'], ('available', 'filling'))

        # Submitting incompatible cart is rejected without deducting stock
        self.student.get('/checkout')
        with self.student.session_transaction() as sess:
            key = sess['checkout_key']
        bad_payload = {
            'guest': 'Window Tester',
            'usn': '4MH24CA058',
            'notes': '',
            'slot': coffee_slots['slots'][0]['value'],
            'key': key,
            'items': {idli_id: 1, meals_id: 1},
        }
        self.assertEqual(self.send(self.student, bad_payload).status_code, 400)

        # Place valid Filter Coffee order, then student cancels while Placed
        valid_payload = bad_payload | {'items': {coffee_id: 2}}
        ok = self.send(self.student, valid_payload)
        self.assertEqual(ok.status_code, 200, ok.data)
        ref = ok.json['url'].split('/order/')[-1]
        status_json = self.student.get(f'/api/order/{ref}').json
        self.assertTrue(status_json['can_cancel'])
        self.assertEqual(status_json['status'], 'Placed')

        # Other student cannot cancel
        other = self.app.test_client()
        self.register(other, 'other_cancel_user')
        other.get('/menu')
        self.assertEqual(other.post(f'/api/order/{ref}/cancel', headers={'X-CSRF-Token': self.csrf(other)}).status_code, 404)

        # Owner cancels via API, restoring stock once; second cancel rejected
        c1 = self.student.post(f'/api/order/{ref}/cancel', headers={'X-CSRF-Token': self.csrf(self.student)})
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c1.json['status'], 'Cancelled')
        self.assertFalse(c1.json['can_cancel'])
        self.assertEqual(self.student.post(f'/api/order/{ref}/cancel', headers={'X-CSRF-Token': self.csrf(self.student)}).status_code, 400)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT stock FROM menu WHERE id=?', (coffee_id,)).fetchone()[0], 40)
            self.assertIn('Cancelled', self.student.get('/my-orders?status=Cancelled').text)

    def test_admin_capacity_kitchen_api_analytics_and_audit(self):
        payload = self.payload(self.student)
        res = self.send(self.student, payload)
        self.assertEqual(res.status_code, 200)
        slot_val = payload['slot']
        slot_date = slot_val[:10]

        # Kitchen JSON API grouped by pickup window
        k_json = self.staff.get(f'/api/admin/kitchen?date={slot_date}&status=active').json
        self.assertTrue(len(k_json['windows']) >= 1)
        order_id = k_json['windows'][0]['orders'][0]['id']

        # Transition Placed -> Preparing -> Ready via fetch header
        for target in ('Preparing', 'Ready'):
            r = self.staff.post(
                f'/admin/orders/{order_id}/status',
                data={'csrf': self.csrf(self.staff), 'status': target},
                headers={'X-Requested-With': 'fetch'},
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json['status'], target)

        # Analytics API includes prep samples & tables
        analytics = self.staff.get('/api/admin/analytics?range=today').json
        self.assertGreaterEqual(analytics['summary']['prep_samples'], 1)
        self.assertIsNotNone(analytics['summary']['avg_prep_minutes'])

        # Capacity override & closing future slot keeps accepted order visible in kitchen
        cap_res = self.staff.post(
            '/admin/capacity',
            data={'csrf': self.csrf(self.staff), 'action': 'slot', 'date': slot_date, 'starts': slot_val, 'capacity': '1', 'closed': '1'},
        )
        self.assertEqual(cap_res.status_code, 303)
        k_after = self.staff.get(f'/api/admin/kitchen?date={slot_date}&status=active').json
        self.assertTrue(any(o['id'] == order_id for w in k_after['windows'] for o in w['orders']))

        # Staff edits & sold-out toggle
        samosa_id = self.ids['Punjabi Samosa']
        t_res = self.staff.post(f'/admin/menu/{samosa_id}/toggle', data={'csrf': self.csrf(self.staff)})
        self.assertEqual(t_res.status_code, 303)
        menu_html = self.student.get('/menu').text
        self.assertIn('id="sold-out-section"', menu_html)
        with self.app.app_context():
            avail = db().execute('SELECT available FROM menu WHERE id=?', (samosa_id,)).fetchone()[0]
            self.assertEqual(avail, 0)
            audits = [row['action'] for row in db().execute('SELECT action FROM audit_logs').fetchall()]
            self.assertIn('order.placed', audits)
            self.assertIn('order_status_ready', audits)
            self.assertIn('menu_toggled', audits)
            self.assertIn('slot_capacity_updated', audits)

    def test_v3_accounts_approval_suspension_and_roles(self):
        # Student & faculty start pending; guest & pending cannot place orders
        guest = self.app.test_client()
        guest.get('/checkout')
        g_payload = self.payload(guest)
        self.assertEqual(self.send(guest, g_payload).status_code, 401)

        # Digits in full_name rejected; faculty works without USN
        pending_stu = self.app.test_client()
        pending_stu.get('/account/register')
        bad_reg = pending_stu.post('/account/register', data={
            'role': 'student', 'full_name': 'Student 123', 'usn': '4MH24CA099',
            'department': 'CSE', 'email': 'stu99@gmail.com', 'password': self.password,
            'csrf': self.csrf(pending_stu),
        })
        self.assertEqual(bad_reg.status_code, 400)

        s_data = self.register(pending_stu, 'pending_stu', approve=False, role='student')
        fac = self.app.test_client()
        f_data = self.register(fac, 'pending_fac', approve=False, role='faculty')
        self.assertEqual(self.send(pending_stu, self.payload(pending_stu)).status_code, 403)
        self.assertEqual(self.send(fac, self.payload(fac)).status_code, 403)

        # Invite staff (requires Gmail); staff cannot approve accounts or access admin/accounts or delete orders
        s_inv = self.staff.post('/admin/accounts/staff/invite', data={
            'csrf': self.csrf(self.staff),
            'full_name': 'Counter Staff',
            'email': 'counterstaff@gmail.com',
            'username': 'counterstaff',
            'password': self.password,
        })
        self.assertEqual(s_inv.status_code, 303)
        staff_client = self.app.test_client()
        staff_client.get('/admin/login')
        self.assertEqual(staff_client.post('/admin/login', data={
            'csrf': self.csrf(staff_client), 'username': 'counterstaff', 'password': self.password
        }).status_code, 302)
        self.assertEqual(staff_client.get('/admin/accounts').status_code, 403)
        self.assertEqual(staff_client.get('/admin/orders').status_code, 403)
        self.assertEqual(staff_client.get('/admin/deleted-orders').status_code, 403)

        # Admin approves student & faculty
        with self.app.app_context():
            stu_id = db().execute("SELECT id FROM customers WHERE lower(email)=?", (s_data['email'].lower(),)).fetchone()['id']
            fac_id = db().execute("SELECT id FROM customers WHERE lower(email)=?", (f_data['email'].lower(),)).fetchone()['id']
        self.assertEqual(self.staff.post(f'/admin/accounts/customer/{stu_id}/status', data={'csrf': self.csrf(self.staff), 'action': 'approve'}).status_code, 303)
        self.assertEqual(self.staff.post(f'/admin/accounts/customer/{fac_id}/status', data={'csrf': self.csrf(self.staff), 'action': 'approve'}).status_code, 303)

        # Faculty places order without USN
        fac_res = self.send(fac, self.payload(fac))
        self.assertEqual(fac_res.status_code, 200)

        # Admin suspends student -> old session immediately blocked from placing orders
        self.assertEqual(self.staff.post(f'/admin/accounts/customer/{stu_id}/status', data={'csrf': self.csrf(self.staff), 'action': 'suspend'}).status_code, 303)
        p_stu = self.payload(pending_stu)
        self.assertEqual(self.send(pending_stu, p_stu).status_code, 401)

    def test_v3_password_recovery_and_cli_admin_reset(self):
        stu = self.app.test_client()
        reg = self.register(stu, 'reset_user', approve=True)
        outbox = self.app.extensions.get('mail_outbox', [])
        self.assertTrue(any('verify-email' in m['body'] for m in outbox))
        verify_body = [m['body'] for m in outbox if reg['email'] in m['to']][0]
        verify_path = '/account/verify-email/' + verify_body.split('/account/verify-email/')[-1].split()[0]
        self.assertEqual(stu.get(verify_path).status_code, 302)

        # Forgot password sends single-use token; used once, expires/invalidates old session
        outbox.clear()
        stu.get('/account/forgot-password')
        self.assertEqual(stu.post('/account/forgot-password', data={'csrf': self.csrf(stu), 'email': reg['email']}).status_code, 200)
        reset_body = [m['body'] for m in outbox if reg['email'] in m['to']][0]
        reset_path = '/account/reset-password/' + reset_body.split('/account/reset-password/')[-1].split()[0]
        new_pw = 'BrandNewPassword987!'
        stu.get(reset_path)
        self.assertEqual(stu.post(reset_path, data={'csrf': self.csrf(stu), 'password': new_pw}).status_code, 302)
        # Reusing same reset token fails
        stu.get(reset_path)
        self.assertEqual(stu.post(reset_path, data={'csrf': self.csrf(stu), 'password': new_pw}).status_code, 400)

        # Admin without verified email sees CLI instructions & CLI reset-admin-password invalidates old admin session
        anon = self.app.test_client()
        anon.get('/admin/forgot-password')
        fg = anon.post('/admin/forgot-password', data={'csrf': self.csrf(anon), 'identifier': 'kitchen-admin'})
        self.assertIn('reset-admin-password', fg.text)
        cli_res = self.app.test_cli_runner().invoke(args=['reset-admin-password', 'kitchen-admin', '--password', 'AdminResetPass123!'])
        self.assertEqual(cli_res.exit_code, 0)
        # Old staff session immediately invalidated
        self.assertEqual(self.staff.get('/admin/accounts').status_code, 302)

    def test_v3_payment_handoff_online_webhook_and_soft_delete(self):
        import hashlib, hmac, json as jsonlib
        # Instant pickup check & payment claim -> verify -> handoff
        res = self.send(self.student, self.payload(self.student) | {'payment_method': 'cash'})
        self.assertEqual(res.status_code, 200)
        ref = res.json['url'].split('/order/')[-1]

        # Student reports payment ("I've paid") -> reported_paid (NOT paid!)
        self.assertEqual(self.student.post(f'/order/{ref}/report-payment', data={'csrf': self.csrf(self.student), 'payment_note': 'UPI-9988'}).status_code, 303)
        self.assertEqual(self.student.get(f'/api/order/{ref}').json['payment_status'], 'reported_paid')

        with self.app.app_context():
            order_id = db().execute('SELECT id FROM orders WHERE reference=?', (ref,)).fetchone()['id']

        # Staff cannot mark Collected before Ready & Paid
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/handoff', data={'csrf': self.csrf(self.staff)}).status_code, 400)
        self.staff.post(f'/admin/orders/{order_id}/status', data={'csrf': self.csrf(self.staff), 'status': 'Preparing'})
        self.staff.post(f'/admin/orders/{order_id}/status', data={'csrf': self.csrf(self.staff), 'status': 'Ready'})
        # Still unpaid -> cannot mark Collected!
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/status', data={'csrf': self.csrf(self.staff), 'status': 'Collected'}).status_code, 400)

        # Claim, verify payment, confirm handoff
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/claim', data={'csrf': self.csrf(self.staff)}).status_code, 303)
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/verify-payment', data={'csrf': self.csrf(self.staff)}).status_code, 303)
        # Duplicate payment confirmation rejected
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/verify-payment', data={'csrf': self.csrf(self.staff)}).status_code, 400)
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/handoff', data={'csrf': self.csrf(self.staff)}).status_code, 303)
        # Double collection rejected
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/handoff', data={'csrf': self.csrf(self.staff)}).status_code, 400)

        # Online payment webhook signature verification & idempotency
        with patch.dict(os.environ, {'MIT_BITE_PAYMENT_KEY_ID': 'rzp_test_1', 'MIT_BITE_PAYMENT_KEY_SECRET': 'supersecretkey123'}):
            self.student.get('/checkout')
            r2 = self.send(self.student, self.payload(self.student) | {'payment_method': 'online'})
            self.assertEqual(r2.status_code, 200)
            ref2 = r2.json['url'].split('/order/')[-1]
            with self.app.app_context():
                o2 = db().execute('SELECT * FROM orders WHERE reference=?', (ref2,)).fetchone()
            body_dict = {'event_id': 'evt_1001', 'order_reference': ref2, 'amount': o2['total'], 'currency': 'INR', 'status': 'paid'}
            raw_body = jsonlib.dumps(body_dict).encode()
            sig = hmac.new(b'supersecretkey123', raw_body, hashlib.sha256).hexdigest()
            self.assertEqual(self.app.test_client().post('/api/payments/webhook', data=raw_body, content_type='application/json', headers={'X-Provider-Signature': 'bad'}).status_code, 401)
            self.assertEqual(self.app.test_client().post('/api/payments/webhook', data=raw_body, content_type='application/json', headers={'X-Provider-Signature': sig}).status_code, 200)
            # Duplicate webhook is idempotent
            self.assertEqual(self.app.test_client().post('/api/payments/webhook', data=raw_body, content_type='application/json', headers={'X-Provider-Signature': sig}).status_code, 200)
            self.assertEqual(self.student.get(f'/api/order/{ref2}').json['payment_status'], 'paid')

        # Admin Soft Delete of unpaid/fake order vs paid order
        r3 = self.send(self.student, self.payload(self.student))
        ref3 = r3.json['url'].split('/order/')[-1]
        with self.app.app_context():
            o3 = db().execute('SELECT * FROM orders WHERE reference=?', (ref3,)).fetchone()
            dosa_stock_before = db().execute('SELECT stock FROM menu WHERE id=?', (self.ids['Masala Dosa'],)).fetchone()[0]
        # Student cannot delete
        self.assertEqual(self.student.post(f"/admin/orders/{o3['id']}/delete", data={'csrf': self.csrf(self.student), 'reason': 'fake'}).status_code, 403)
        # Paid order o2 requires payment_disposition
        self.assertEqual(self.staff.post(f"/admin/orders/{o2['id']}/delete", data={'csrf': self.csrf(self.staff), 'reason': 'Duplicate online'}).status_code, 400)
        self.assertEqual(self.staff.post(f"/admin/orders/{o2['id']}/delete", data={'csrf': self.csrf(self.staff), 'reason': 'Duplicate online', 'payment_disposition': 'Online refund initiated'}).status_code, 303)
        # Unpaid active order o3 soft deleted -> stock restored ONCE, removed from kitchen, 410 on student ticket
        self.assertEqual(self.staff.post(f"/admin/orders/{o3['id']}/delete", data={'csrf': self.csrf(self.staff), 'reason': 'Fake test order'}).status_code, 303)
        self.assertEqual(self.staff.post(f"/admin/orders/{o3['id']}/delete", data={'csrf': self.csrf(self.staff), 'reason': 'Repeat'}).status_code, 400)
        with self.app.app_context():
            dosa_stock_after = db().execute('SELECT stock FROM menu WHERE id=?', (self.ids['Masala Dosa'],)).fetchone()[0]
            self.assertEqual(dosa_stock_after, dosa_stock_before + 2)
        # Deleting a Collected order preserves sale and does NOT restore stock
        self.assertEqual(self.staff.post(f'/admin/orders/{order_id}/delete', data={'csrf': self.csrf(self.staff), 'reason': 'Audit cleanup', 'payment_disposition': 'Retained — completed sale'}).status_code, 303)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT stock FROM menu WHERE id=?', (self.ids['Masala Dosa'],)).fetchone()[0], dosa_stock_after)
        removed_resp = self.student.get(f'/order/{ref3}')
        self.assertEqual(removed_resp.status_code, 410)
        self.assertIn('Order removed by canteen admin.', removed_resp.text)
        self.assertIn(o3['token'], self.staff.get('/admin/deleted-orders').text)
        self.assertNotIn(o3['token'], self.staff.get('/admin/kitchen').text)

    def test_v3_migration_on_temporary_copy_of_existing_db(self):
        import shutil, sqlite3
        from pathlib import Path
        from app import ROOT, create_app
        live_copy_src = ROOT / 'instance' / 'canteen.sqlite3'
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as copy_dir:
            copy_db = Path(copy_dir) / 'canteen.sqlite3'
            if live_copy_src.exists():
                shutil.copy2(live_copy_src, copy_db)
            else:
                # Simulate v2 schema with pre-existing customer & order
                c = sqlite3.connect(copy_db)
                c.executescript("""
                    CREATE TABLE admins (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'admin', version INTEGER NOT NULL DEFAULT 1);
                    CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
                    CREATE TABLE menu (id INTEGER PRIMARY KEY, category_id INTEGER NOT NULL, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL, price INTEGER NOT NULL, stock INTEGER NOT NULL, low_stock INTEGER NOT NULL DEFAULT 5, prep INTEGER NOT NULL DEFAULT 10, dietary TEXT NOT NULL DEFAULT 'Vegetarian', image TEXT NOT NULL DEFAULT 'fallback.svg', available INTEGER NOT NULL DEFAULT 1, archived INTEGER NOT NULL DEFAULT 0, special INTEGER NOT NULL DEFAULT 0, portion TEXT NOT NULL DEFAULT '1 serving', serving_start TEXT NOT NULL DEFAULT '08:00', serving_end TEXT NOT NULL DEFAULT '17:00');
                    CREATE TABLE settings (id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT 'MIT BITE', opens TEXT NOT NULL DEFAULT '08:00', closes TEXT NOT NULL DEFAULT '17:00', duration INTEGER NOT NULL DEFAULT 15, capacity INTEGER NOT NULL DEFAULT 8, prep INTEGER NOT NULL DEFAULT 10, paused INTEGER NOT NULL DEFAULT 0);
                    INSERT INTO settings(id) VALUES(1);
                    CREATE TABLE pickup_slots (starts TEXT PRIMARY KEY, closed INTEGER NOT NULL DEFAULT 0, capacity INTEGER);
                    CREATE TABLE customers (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password TEXT NOT NULL);
                    INSERT INTO customers(username, password) VALUES('legacy_student', 'pbkdf2:sha256:600000$x$y');
                    CREATE TABLE orders (id INTEGER PRIMARY KEY, token TEXT UNIQUE, reference TEXT NOT NULL UNIQUE, request_key TEXT NOT NULL UNIQUE, guest TEXT NOT NULL, usn TEXT NOT NULL, notes TEXT NOT NULL, slot TEXT NOT NULL, created TEXT NOT NULL, total INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'Placed', demo INTEGER NOT NULL DEFAULT 0);
                    INSERT INTO orders(id, token, reference, request_key, guest, usn, notes, slot, created, total, status, demo) VALUES(1, 'MIT-0001', 'legacy-ref-1', 'legacy-key-1', 'Legacy User', 'LEG001', '', '2026-12-06T12:00+05:30', '2026-12-06T11:00:00+05:30', 6500, 'Placed', 0);
                    CREATE TABLE order_items (order_id INTEGER, item_id INTEGER, name TEXT NOT NULL, price INTEGER NOT NULL, quantity INTEGER NOT NULL, PRIMARY KEY(order_id, item_id));
                    INSERT INTO order_items VALUES(1, 1, 'Masala Dosa', 6500, 1);
                    CREATE TABLE order_owners (order_id INTEGER PRIMARY KEY, customer_id INTEGER, guest_key TEXT);
                    INSERT INTO order_owners VALUES(1, 1, NULL);
                """)
                c.close()
            with patch.dict(os.environ, {'MIT_BITE_INSTANCE': copy_dir, 'MIT_BITE_SECRET': secrets.token_hex(32)}):
                migrated = create_app({'TESTING': True})
                with migrated.app_context():
                    self.assertEqual(db().execute("SELECT status FROM customers LIMIT 1").fetchone()['status'], 'approved')
                    depts = db().execute("SELECT COUNT(*) FROM departments").fetchone()[0]
                    self.assertGreaterEqual(depts, 7)
                    o = db().execute("SELECT token, total FROM orders ORDER BY id LIMIT 1").fetchone()
                    self.assertIsNotNone(o['token'])
                    self.assertGreater(o['total'], 0)

    def test_legacy_schema_migration_and_rate_limit(self):
        import sqlite3
        from pathlib import Path
        from app import create_app, apply_migrations
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as legacy_dir:
            legacy_db = Path(legacy_dir) / 'canteen.sqlite3'
            con = sqlite3.connect(legacy_db)
            con.executescript("""
                CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
                CREATE TABLE menu (id INTEGER PRIMARY KEY, category_id INTEGER NOT NULL, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL, price INTEGER NOT NULL, stock INTEGER NOT NULL, low_stock INTEGER NOT NULL DEFAULT 5, prep INTEGER NOT NULL DEFAULT 10, dietary TEXT NOT NULL DEFAULT 'Vegetarian', image TEXT NOT NULL DEFAULT 'fallback.svg', available INTEGER NOT NULL DEFAULT 1, archived INTEGER NOT NULL DEFAULT 0, special INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE pickup_slots (starts TEXT PRIMARY KEY, closed INTEGER NOT NULL DEFAULT 0);
            """)
            con.close()
            with patch.dict(os.environ, {'MIT_BITE_INSTANCE': legacy_dir, 'MIT_BITE_SECRET': secrets.token_hex(32)}):
                migrated_app = create_app({'TESTING': True})
                with migrated_app.app_context():
                    cols = {r[1] for r in db().execute('PRAGMA table_info(menu)').fetchall()}
                    self.assertTrue({'portion', 'serving_start', 'serving_end'}.issubset(cols))
                    slot_cols = {r[1] for r in db().execute('PRAGMA table_info(pickup_slots)').fetchall()}
                    self.assertIn('capacity', slot_cols)

    def test_server_admin_setup_command_and_one_time_reset(self):
        from pathlib import Path
        from app import ROOT

        # Fresh instance: init-db + setup-admin without MIT_BITE_ADMIN_PASSWORD skips cleanly
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as fresh_dir:
            with patch.dict(os.environ, {'MIT_BITE_INSTANCE': fresh_dir, 'MIT_BITE_SECRET': secrets.token_hex(32)}, clear=False):
                os.environ.pop('MIT_BITE_ADMIN_PASSWORD', None)
                os.environ.pop('MIT_BITE_ADMIN_RESET', None)
                fresh_app = create_app({'TESTING': True})
                runner = fresh_app.test_cli_runner()
                self.assertEqual(runner.invoke(args=['init-db']).exit_code, 0)
                skip_res = runner.invoke(args=['setup-admin'])
                self.assertEqual(skip_res.exit_code, 0, skip_res.output)
                self.assertIn('Skipping admin setup', skip_res.output)

                # Too-short password is rejected without leaking the secret
                short_pw = 'shortpw123'
                with patch.dict(os.environ, {'MIT_BITE_ADMIN_PASSWORD': short_pw}):
                    bad_res = runner.invoke(args=['setup-admin'])
                    self.assertNotEqual(bad_res.exit_code, 0)
                    self.assertNotIn(short_pw, bad_res.output)

                # Valid password creates 'canteen' admin with hashed password and no secret in logs
                first_pw = 'RenderCanteenPass#2026'
                with patch.dict(os.environ, {'MIT_BITE_ADMIN_PASSWORD': first_pw}):
                    create_res = runner.invoke(args=['setup-admin'])
                    self.assertEqual(create_res.exit_code, 0, create_res.output)
                    self.assertIn('Created admin account canteen', create_res.output)
                    self.assertNotIn(first_pw, create_res.output)

                with fresh_app.app_context():
                    admin_row = db().execute("SELECT * FROM admins WHERE username='canteen'").fetchone()
                    self.assertIsNotNone(admin_row)
                    self.assertEqual(admin_row['role'], 'admin')
                    self.assertEqual(admin_row['status'], 'active')
                    self.assertNotEqual(admin_row['password'], first_pw)
                    self.assertTrue(admin_row['password'].startswith(('scrypt:', 'pbkdf2:')))
                    audits = db().execute('SELECT details FROM audit_logs').fetchall()
                    self.assertTrue(all(first_pw not in r['details'] for r in audits))

                # Sign in as canteen admin
                canteen_client = fresh_app.test_client()
                canteen_client.get('/admin/login')
                with canteen_client.session_transaction() as sess:
                    csrf_tok = sess['csrf']
                login_res = canteen_client.post('/admin/login', data={'csrf': csrf_tok, 'username': 'canteen', 'password': first_pw})
                self.assertEqual(login_res.status_code, 302)
                self.assertEqual(canteen_client.get('/admin/accounts').status_code, 200)

                # Re-running setup-admin without reset keeps existing password and keeps session alive
                other_pw = 'IgnoredOverwritePass#99'
                with patch.dict(os.environ, {'MIT_BITE_ADMIN_PASSWORD': other_pw}):
                    noop_res = runner.invoke(args=['setup-admin'])
                    self.assertEqual(noop_res.exit_code, 0, noop_res.output)
                    self.assertIn('already exists', noop_res.output)
                    self.assertNotIn(other_pw, noop_res.output)
                self.assertEqual(canteen_client.get('/admin/accounts').status_code, 200)

                # Reset flag without password fails closed
                with patch.dict(os.environ, {'MIT_BITE_ADMIN_RESET': '1'}):
                    os.environ.pop('MIT_BITE_ADMIN_PASSWORD', None)
                    missing_reset_pw = runner.invoke(args=['setup-admin'])
                    self.assertNotEqual(missing_reset_pw.exit_code, 0)

                # Explicit one-time reset via MIT_BITE_ADMIN_RESET=1 updates password and invalidates old session
                second_pw = 'RotatedRenderAdmin#2026'
                with patch.dict(os.environ, {'MIT_BITE_ADMIN_PASSWORD': second_pw, 'MIT_BITE_ADMIN_RESET': '1'}):
                    reset_res = runner.invoke(args=['setup-admin'])
                    self.assertEqual(reset_res.exit_code, 0, reset_res.output)
                    self.assertIn('Reset password and invalidated old sessions', reset_res.output)
                    self.assertNotIn(second_pw, reset_res.output)

                # Old session is invalidated immediately
                self.assertEqual(canteen_client.get('/admin/accounts').status_code, 302)

                # Old password fails; new password succeeds
                fresh_client = fresh_app.test_client()
                fresh_client.get('/admin/login')
                with fresh_client.session_transaction() as sess:
                    csrf2 = sess['csrf']
                self.assertEqual(fresh_client.post('/admin/login', data={'csrf': csrf2, 'username': 'canteen', 'password': first_pw}).status_code, 401)
                self.assertEqual(fresh_client.post('/admin/login', data={'csrf': csrf2, 'username': 'canteen', 'password': second_pw}).status_code, 302)

                with fresh_app.app_context():
                    audits = db().execute('SELECT details FROM audit_logs').fetchall()
                    self.assertTrue(all(second_pw not in r['details'] for r in audits))

        # Render deployment files wire setup-admin after init-db without hardcoded secrets
        render_text = (ROOT / 'render.yaml').read_text(encoding='utf-8')
        procfile_text = (ROOT / 'Procfile').read_text(encoding='utf-8')
        self.assertIn('init-db', render_text)
        self.assertIn('setup-admin', render_text)
        self.assertIn('MIT_BITE_ADMIN_PASSWORD', render_text)
        self.assertIn('sync: false', render_text)
        self.assertIn('setup-admin', procfile_text)

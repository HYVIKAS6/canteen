CREATE TABLE IF NOT EXISTS admins (
 id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
 role TEXT NOT NULL DEFAULT 'admin' CHECK(role IN ('admin','kitchen')), version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS menu (
 id INTEGER PRIMARY KEY, category_id INTEGER NOT NULL REFERENCES categories(id),
 name TEXT NOT NULL UNIQUE, description TEXT NOT NULL, price INTEGER NOT NULL CHECK(price > 0),
 stock INTEGER NOT NULL CHECK(stock >= 0), low_stock INTEGER NOT NULL DEFAULT 5 CHECK(low_stock >= 0),
 prep INTEGER NOT NULL DEFAULT 10, dietary TEXT NOT NULL DEFAULT 'Vegetarian',
 image TEXT NOT NULL DEFAULT 'fallback.svg', available INTEGER NOT NULL DEFAULT 1,
 archived INTEGER NOT NULL DEFAULT 0, special INTEGER NOT NULL DEFAULT 0,
 portion TEXT NOT NULL DEFAULT '1 serving', serving_start TEXT NOT NULL DEFAULT '08:00',
 serving_end TEXT NOT NULL DEFAULT '17:00'
);
CREATE TABLE IF NOT EXISTS settings (
 id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL DEFAULT 'MIT BITE Campus Canteen',
 opens TEXT NOT NULL DEFAULT '08:00', closes TEXT NOT NULL DEFAULT '17:00',
 duration INTEGER NOT NULL DEFAULT 15, capacity INTEGER NOT NULL DEFAULT 8,
 prep INTEGER NOT NULL DEFAULT 10, paused INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO settings(id) VALUES(1);
CREATE TABLE IF NOT EXISTS pickup_slots (
 starts TEXT PRIMARY KEY, closed INTEGER NOT NULL DEFAULT 0,
 capacity INTEGER CHECK(capacity IS NULL OR capacity >= 0)
);
CREATE TABLE IF NOT EXISTS orders (
 id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE, reference TEXT NOT NULL UNIQUE,
 request_key TEXT NOT NULL UNIQUE, guest TEXT NOT NULL, usn TEXT NOT NULL, notes TEXT NOT NULL,
 slot TEXT NOT NULL REFERENCES pickup_slots(starts), created TEXT NOT NULL,
 total INTEGER NOT NULL CHECK(total >= 0), status TEXT NOT NULL DEFAULT 'Placed'
 CHECK(status IN ('Placed','Accepted','Preparing','Ready','Collected','Cancelled','Rejected')),
 demo INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS order_items (
 order_id INTEGER REFERENCES orders(id), item_id INTEGER REFERENCES menu(id),
 name TEXT NOT NULL, price INTEGER NOT NULL, quantity INTEGER NOT NULL CHECK(quantity > 0),
 PRIMARY KEY(order_id,item_id)
);
CREATE TABLE IF NOT EXISTS status_history (
 id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id),
 status TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory (
 id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES menu(id), order_id INTEGER REFERENCES orders(id),
 delta INTEGER NOT NULL, reason TEXT NOT NULL, created TEXT NOT NULL,
 UNIQUE(order_id,item_id,reason)
);
CREATE TABLE IF NOT EXISTS login_limits (identity TEXT PRIMARY KEY, attempts INTEGER NOT NULL, since INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS orders_slot_status ON orders(slot,status);
CREATE INDEX IF NOT EXISTS orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS orders_created ON orders(created);
CREATE INDEX IF NOT EXISTS history_order ON status_history(order_id,id);
CREATE INDEX IF NOT EXISTS order_items_menu ON order_items(item_id);
CREATE INDEX IF NOT EXISTS inventory_menu ON inventory(item_id);
CREATE TABLE IF NOT EXISTS customers (
 id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_owners (
 order_id INTEGER PRIMARY KEY REFERENCES orders(id), customer_id INTEGER REFERENCES customers(id),
 guest_key TEXT, CHECK((customer_id IS NULL) != (guest_key IS NULL))
);
CREATE INDEX IF NOT EXISTS customer_orders ON order_owners(customer_id);
CREATE TABLE IF NOT EXISTS audit_logs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, actor_type TEXT NOT NULL, actor_id INTEGER,
 actor_label TEXT NOT NULL, action TEXT NOT NULL, target_type TEXT NOT NULL,
 target_id TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_limits (
 bucket TEXT NOT NULL, identity TEXT NOT NULL, attempts INTEGER NOT NULL, since INTEGER NOT NULL,
 PRIMARY KEY(bucket, identity)
);
CREATE INDEX IF NOT EXISTS orders_created_status ON orders(created, status);
CREATE INDEX IF NOT EXISTS menu_active_cat ON menu(archived, category_id, id);
CREATE INDEX IF NOT EXISTS history_order_status ON status_history(order_id, status);
CREATE INDEX IF NOT EXISTS audit_created ON audit_logs(created DESC);

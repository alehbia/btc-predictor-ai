"""Durable SQLite state. All timestamps UTC epoch seconds."""
import json
import sqlite3
import time
from contextlib import contextmanager
from config import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
 ts INTEGER PRIMARY KEY, o REAL, h REAL, l REAL, c REAL, v REAL,
 taker REAL, trades INTEGER);
CREATE TABLE IF NOT EXISTS snapshots (
 ts INTEGER PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS health (
 source TEXT PRIMARY KEY, ts INTEGER NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS news (
 url TEXT PRIMARY KEY, source TEXT, title TEXT, published INTEGER, observed INTEGER);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS models (
 id INTEGER PRIMARY KEY, horizon INTEGER NOT NULL, created INTEGER NOT NULL,
 trained_until INTEGER NOT NULL, payload TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'base',
 metrics TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS models_active ON models(horizon,active);
CREATE TABLE IF NOT EXISTS predictions (
 ts INTEGER NOT NULL, horizon INTEGER NOT NULL, model_id INTEGER NOT NULL,
 issued INTEGER NOT NULL, price REAL NOT NULL, p0 REAL, p1 REAL, p2 REAL,
 baseline TEXT NOT NULL, qualified INTEGER NOT NULL,
 outcome INTEGER, resolved INTEGER, event_ts INTEGER, PRIMARY KEY(ts,horizon));
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY, created INTEGER NOT NULL, trial_until INTEGER NOT NULL DEFAULT 0,
 alerts INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1,
 last_alert INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS invoices (
 payload TEXT PRIMARY KEY, user_id INTEGER NOT NULL, stars INTEGER NOT NULL,
 created INTEGER NOT NULL, first_charge TEXT, checkout_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS payments (
 charge TEXT PRIMARY KEY, payload TEXT NOT NULL, user_id INTEGER NOT NULL,
 stars INTEGER NOT NULL, expires INTEGER NOT NULL, refunded INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS payments_user ON payments(user_id,expires);
CREATE TABLE IF NOT EXISTS alert_log (
 user_id INTEGER, ts INTEGER, PRIMARY KEY(user_id,ts));
"""

class Store:
    def __init__(self, path=None):
        self.path = path or DATA_DIR / "agent.sqlite3"
        from pathlib import Path
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            if "checkout_at" not in {r[1] for r in c.execute("PRAGMA table_info(invoices)")}:
                c.execute("ALTER TABLE invoices ADD COLUMN checkout_at INTEGER NOT NULL DEFAULT 0")
            if "kind" not in {r[1] for r in c.execute("PRAGMA table_info(models)")}:
                c.execute("ALTER TABLE models ADD COLUMN kind TEXT NOT NULL DEFAULT 'base'")
            if "event_ts" not in {r[1] for r in c.execute("PRAGMA table_info(predictions)")}:
                c.execute("ALTER TABLE predictions ADD COLUMN event_ts INTEGER")

    @contextmanager
    def db(self):
        c = sqlite3.connect(str(self.path), timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=15000")
        try:
            with c:
                yield c
        finally:
            c.close()

    def backup(self):
        from pathlib import Path
        import os
        path=Path(self.path).with_name("agent-backup.sqlite3")
        temporary=path.with_suffix(".tmp")
        src=sqlite3.connect(str(self.path),timeout=15)
        dst=sqlite3.connect(str(temporary),timeout=15)
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
        os.replace(temporary,path)
        return path

    def get(self, key, default=None):
        with self.db() as c:
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key, value):
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key,json.dumps(value,ensure_ascii=False)))

    def health(self, name, status):
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO health VALUES (?,?,?)", (name,int(time.time()),status[:220]))

    def candle_bounds(self):
        with self.db() as c:
            return tuple(c.execute("SELECT min(ts),max(ts),count(*) FROM candles").fetchone())

    def first_gap(self, since, until):
        with self.db() as c:
            r=c.execute("""SELECT a.ts+900 FROM candles a WHERE a.ts>=? AND a.ts<?
                AND NOT EXISTS (SELECT 1 FROM candles b WHERE b.ts=a.ts+900) ORDER BY a.ts LIMIT 1""",(since,until)).fetchone()
        return r[0] if r else None

    def put_candles(self, rows):
        with self.db() as c:
            c.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)", rows)

    def candles(self, since=0):
        with self.db() as c:
            return [tuple(r) for r in c.execute("SELECT * FROM candles WHERE ts>=? ORDER BY ts",(since,))]

    def snapshot(self, payload):
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?)",(int(time.time()),json.dumps(payload)))
            c.execute("DELETE FROM snapshots WHERE ts<?",(int(time.time())-90*86400,))

    def last_snapshot(self):
        with self.db() as c:
            r=c.execute("SELECT * FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
        return (r["ts"],json.loads(r["payload"])) if r else (0,{})

    def context_data(self,since):
        with self.db() as c:
            snapshots=[(r["ts"],json.loads(r["payload"])) for r in c.execute("SELECT * FROM snapshots WHERE ts>=? ORDER BY ts",(since-7200,))]
            news=[(r["observed"],r["published"]) for r in c.execute("SELECT observed,published FROM news WHERE observed>=? AND published>0 ORDER BY observed",(since-86400,))]
        return snapshots,news

    def current_model(self, horizon, kind="base"):
        with self.db() as c:
            r=c.execute("SELECT * FROM models WHERE horizon=? AND kind=? AND active=1 ORDER BY id DESC LIMIT 1",(horizon,kind)).fetchone()
        if not r:
            return None
        return dict(r) | {"payload":json.loads(r["payload"]),"metrics":json.loads(r["metrics"])}

    def save_model(self,horizon,trained_until,payload,metrics,kind="base"):
        with self.db() as c:
            c.execute("UPDATE models SET active=0 WHERE horizon=? AND kind=?",(horizon,kind))
            return c.execute("INSERT INTO models(horizon,created,trained_until,payload,metrics,kind,active) VALUES(?,?,?,?,?,?,1)",
                         (horizon,int(time.time()),trained_until,json.dumps(payload),json.dumps(metrics),kind)).lastrowid

    def add_prediction(self, row):
        with self.db() as c:
            return c.execute("""INSERT OR IGNORE INTO predictions
                (ts,horizon,model_id,issued,price,p0,p1,p2,baseline,qualified)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",row).rowcount

    def latest_predictions(self):
        with self.db() as c:
            return [dict(r) for r in c.execute("""SELECT p.* FROM predictions p
                JOIN (SELECT horizon,max(ts) ts FROM predictions GROUP BY horizon) q
                ON p.horizon=q.horizon AND p.ts=q.ts ORDER BY p.horizon""")]

    def pending(self):
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM predictions WHERE outcome IS NULL")]

    def resolve(self, ts, horizon, outcome, now, event_ts=None):
        with self.db() as c:
            c.execute("UPDATE predictions SET outcome=?,resolved=?,event_ts=? WHERE ts=? AND horizon=? AND outcome IS NULL",
                      (outcome,now,event_ts,ts,horizon))

    def results(self, horizon, since=0, qualified=None):
        query="SELECT * FROM predictions WHERE horizon=? AND outcome BETWEEN 0 AND 2 AND ts>=?"
        args=[horizon,since]
        if qualified is not None:
            query+=" AND qualified=?"; args.append(int(qualified))
        with self.db() as c:
            return [dict(r) for r in c.execute(query,args)]

    def user(self, uid, billing=False, days=7, now=None):
        now=int(time.time()) if now is None else now
        with self.db() as c:
            c.execute("INSERT OR IGNORE INTO users(id,created) VALUES (?,?)",(uid,now))
            if billing:
                c.execute("UPDATE users SET trial_until=? WHERE id=? AND trial_until=0",(now+days*86400,uid))
            r=dict(c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone())
            r["paid_until"]=c.execute("SELECT coalesce(max(expires),0) FROM payments WHERE user_id=? AND refunded=0",(uid,)).fetchone()[0]
        return r

    def registered_users(self):
        with self.db() as c:
            return [r[0] for r in c.execute("SELECT id FROM users WHERE alerts=1 AND enabled=1")]

    def set_alerts(self,uid,on):
        with self.db() as c:
            c.execute("UPDATE users SET alerts=? WHERE id=?",(int(on),uid))

    def reserve_alert(self,uid,now):
        with self.db() as c:
            count=c.execute("SELECT count(*) FROM alert_log WHERE user_id=? AND ts>?",(uid,now-86400)).fetchone()[0]
            r=c.execute("SELECT last_alert FROM users WHERE id=?",(uid,)).fetchone()
            if not r or count>=3 or r[0]>now-6*3600:
                return False
            c.execute("UPDATE users SET last_alert=? WHERE id=?",(now,uid))
            c.execute("INSERT OR IGNORE INTO alert_log VALUES (?,?)",(uid,now))
            c.execute("DELETE FROM alert_log WHERE ts<?",(now-7*86400,))
            return True

    def add_invoice(self,payload,uid,stars,now):
        with self.db() as c:
            c.execute("INSERT INTO invoices(payload,user_id,stars,created) VALUES (?,?,?,?)",(payload,uid,stars,now))

    def invoice(self,payload):
        with self.db() as c:
            r=c.execute("SELECT * FROM invoices WHERE payload=?",(payload,)).fetchone()
        return dict(r) if r else None

    def reserve_checkout(self,payload,uid,stars,now):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            r=c.execute("SELECT * FROM invoices WHERE payload=?",(payload,)).fetchone()
            if not r or r["user_id"]!=uid or r["stars"]!=stars or r["first_charge"] or now-r["created"]>=86400:
                return False
            if c.execute("SELECT 1 FROM payments WHERE user_id=? AND refunded=0 AND expires>?",(uid,now)).fetchone():
                return False
            if c.execute("SELECT 1 FROM invoices WHERE user_id=? AND checkout_at>? AND payload<>? AND first_charge IS NULL",(uid,now-600,payload)).fetchone():
                return False
            c.execute("UPDATE invoices SET checkout_at=? WHERE payload=?",(now,payload))
            return True

    def add_payment(self,charge,payload,uid,stars,expires,first):
        # Idempotent and bound to original invoice owner and price.
        with self.db() as c:
            r=c.execute("SELECT * FROM invoices WHERE payload=?",(payload,)).fetchone()
            if not r or r["user_id"]!=uid or r["stars"]!=stars or expires<=0:
                return False
            if not first and not r["first_charge"]:
                return False
            if first and r["first_charge"] and r["first_charge"]!=charge:
                return False
            if first:
                c.execute("UPDATE invoices SET first_charge=? WHERE payload=?",(charge,payload))
            c.execute("INSERT OR IGNORE INTO payments(charge,payload,user_id,stars,expires) VALUES (?,?,?,?,?)",
                      (charge,payload,uid,stars,expires))
            return True

    def mark_refunded(self,charge):
        with self.db() as c:
            c.execute("UPDATE payments SET refunded=1 WHERE charge=?",(charge,))

    def payment(self,charge):
        with self.db() as c:
            r=c.execute("SELECT * FROM payments WHERE charge=?",(charge,)).fetchone()
        return dict(r) if r else None

    def active_invoices(self,uid,now):
        with self.db() as c:
            return [dict(r) for r in c.execute("""SELECT DISTINCT i.* FROM invoices i JOIN payments p
              ON i.payload=p.payload WHERE p.user_id=? AND p.expires>? AND p.refunded=0 AND i.first_charge IS NOT NULL""",(uid,now))]

    def put_news(self,rows):
        with self.db() as c:
            c.executemany("INSERT OR IGNORE INTO news VALUES (?,?,?,?,?)",rows)
            c.execute("DELETE FROM news WHERE observed<?",(int(time.time())-90*86400,))

    def news(self,limit=8):
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM news ORDER BY published DESC LIMIT ?",(limit,))]

    def status(self):
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM health ORDER BY source")]

    def counts(self):
        now=int(time.time())
        with self.db() as c:
            return dict(c.execute("""SELECT (SELECT count(*) FROM users) users,
              (SELECT count(DISTINCT user_id) FROM payments WHERE expires>? AND refunded=0) paid,
              (SELECT coalesce(sum(stars),0) FROM payments WHERE refunded=0) stars,
              (SELECT count(*) FROM predictions) predictions""",(now,)).fetchone())

"""Offline regression tests; never contacts Telegram or sends a real invoice."""
import json
import math
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from storage import Store
from model import (features,label,label_detail,dataset,train,choose_model,predict,settle,
                   probabilities,context_features,score,signal,public_gate)
from market import parse_klines,order_book,feed_entries,RemoteError
from bot import App

def candles(n=1400,start=1800000000):
    rng=random.Random(222)
    x=100.
    rows=[]
    for i in range(n):
        old=x
        x*=math.exp(rng.uniform(-.012,.012)+(.002 if i%80<35 else -.002))
        rows.append((start+i*900,old,max(old,x)*1.002,min(old,x)*.998,x,10+i%6,5+i%3,300+i%31))
    return rows

class FakeTG:
    def __init__(self): self.calls=[]
    def send(self,uid,text,keyboard=None): self.calls.append(("send",uid,text,keyboard)); return {"message_id":1}
    def call(self,method,**payload):
        self.calls.append((method,payload))
        return "https://t.me/testmock" if method=="createInvoiceLink" else True

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Store(Path(self.tmp.name)/"test.sqlite")
    def tearDown(self):
        self.tmp.cleanup()
    def test_closed_candles_only(self):
        start=1800000000
        raw=[[start*1000,"100","102","99","101","5",start*1000+899999,"500",15,"2","200","0"],
             [(start+900)*1000,"101","102","100","101","5",(start+900)*1000+899999,"500",15,"2","200","0"]]
        self.assertEqual(len(parse_klines(raw,start+901)),1)
    def test_book(self):
        self.assertGreater(order_book([[99.9,10]],[[100.1,1]])["imbalance"],0)
        with self.assertRaises(RemoteError): order_book([[101,10]],[[100,1]])
    def test_feed(self):
        raw=b"<rss><channel><item><title>A &amp; B</title><link>https://example.com/a</link><pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>"
        self.assertEqual(feed_entries(raw,"test",1800000000)[0][2],"A & B")
        with self.assertRaises(RemoteError): feed_entries(b"<!DOCTYPE rss><rss/>","test",1800000000)
    def test_gap(self):
        r=candles(70)
        self.s.put_candles(r[:10]+r[11:])
        self.assertEqual(self.s.first_gap(r[0][0],r[-1][0]),r[10][0])
        self.assertIsNone(features(r[:10]+r[11:],68))
    def test_label_up_down_ambiguous_gap(self):
        a=(0,100,100,100,100,1,.5,1)
        b=(900,100,103,99,102,1,.5,1)
        c=(900,100,101,97,98,1,.5,1)
        d=(900,100,103,96,98,1,.5,1)
        self.assertEqual(label([a,b],0,1),1)
        self.assertEqual(label([a,c],0,1),2)
        self.assertEqual(label([a,d],0,1),3)
        self.assertEqual(label([a,(1800,)+b[1:]],0,1),-1)
        self.assertEqual(label_detail([a,b],0,1,issued=950),(3,None))
        self.assertEqual(label_detail([a,b],0,1,issued=900),(1,900))
        self.assertIsNone(label([a],0,1))
    def test_no_feature_lookahead(self):
        r=candles(100)
        self.assertEqual(features(r,69),features(r[:70],69))
    def test_model_train_embargo(self):
        r=candles()
        fitted,metrics,until=train(r,4)
        self.assertLess(until,metrics["validation_start"])
        self.assertAlmostEqual(sum(probabilities(fitted["weights"],features(r,len(r)-1))),1)
        self.assertGreater(metrics["validation"]["n"],300)
    def test_prediction_idempotent_and_settlement(self):
        r=candles()
        for h in (4,8,16):
            p={"weights":[[0]*13]*3,"baseline":[.5,.25,.25]}
            self.s.save_model(h,r[-20][0],p,{"qualified":False})
        now=r[-1][0]+900+30
        self.assertEqual(len(predict(self.s,r,now)),3)
        self.assertEqual(predict(self.s,r,now),[])
        self.assertEqual(predict(self.s,r,now+300),[])
        more=candles(len(r)+16,start=r[0][0])
        settle(self.s,more,more[-1][0]+900)
        self.assertEqual(len(self.s.pending()),0)
        self.assertEqual(self.s.counts()["predictions"],3)
    def test_context_asof(self):
        r=candles(70)
        t=r[-1][0]+900
        snap={"Binance стакан":{"imbalance":.3,"spread_bps":1},
              "Binance сделки":{"buy":100,"sell":60,"end":t-100,"largest":40}}
        with self.s.db() as c:
            c.execute("INSERT INTO snapshots VALUES (?,?)",(t-100,json.dumps(snap)))
            c.execute("INSERT INTO snapshots VALUES (?,?)",(t+10,json.dumps({"Binance стакан":{"imbalance":-.9,"spread_bps":1},"Binance сделки":{"buy":1,"sell":9,"end":t+5,"largest":20}})))
        x=context_features(self.s,r)
        self.assertAlmostEqual(x[r[-1][0]][0],1.2)
        self.assertNotIn(r[-2][0],x)
    def test_backup(self):
        self.s.set("hello","world")
        b=self.s.backup()
        self.assertEqual(Store(b).get("hello"),"world")

    def test_trial(self):
        u=self.s.user(1,False,7,100)
        self.assertEqual(u["trial_until"],0)
        self.assertEqual(self.s.user(1,True,7,200)["trial_until"],604800+200)
        self.assertEqual(self.s.user(1,True,7,1000000)["trial_until"],604800+200)
    def test_payment_binding_and_idempotence(self):
        now=1000
        self.s.user(1)
        self.s.add_invoice("test",1,500,now)
        self.s.add_invoice("test2",1,500,now)
        self.assertFalse(self.s.reserve_checkout("test",2,500,now))
        self.assertTrue(self.s.reserve_checkout("test",1,500,now))
        self.assertFalse(self.s.reserve_checkout("test2",1,500,now))
        self.assertFalse(self.s.add_payment("bad","test",2,500,9000,True))
        self.assertFalse(self.s.add_payment("bad","test",1,600,9000,True))
        self.assertTrue(self.s.add_payment("first","test",1,500,9000,True))
        self.assertTrue(self.s.add_payment("first","test",1,500,9000,True))
        self.assertTrue(self.s.add_payment("renew","test",1,500,18000,False))
        self.assertEqual(self.s.counts()["stars"],1000)
        self.assertEqual(self.s.user(1)["paid_until"],18000)
        self.s.mark_refunded("renew")
        self.assertEqual(self.s.user(1)["paid_until"],9000)
    def test_access_and_billing_disabled(self):
        tg=FakeTG(); app=App(self.s,tg)
        with patch("config.ADMIN_ID",99),patch("config.BILLING_READY",False):
            self.assertTrue(app.access(1)[0])
            app.admin(1,"billing_on","")
            self.assertEqual(app.mode(),"beta")
            app.admin(99,"billing_on","")
            self.assertEqual(app.mode(),"beta")
            self.s.set("access_mode","paid")
            self.assertTrue(app.access(1)[0])
            with self.s.db() as c: c.execute("UPDATE users SET trial_until=1 WHERE id=1")
            self.assertFalse(app.access(1)[0])
            app.action(1,"buy")
            self.assertFalse(any(c[0]=="createInvoiceLink" for c in tg.calls))
    def test_mock_subscription_handlers(self):
        tg=FakeTG(); app=App(self.s,tg)
        now=int(time.time())
        self.s.set("access_mode","paid")
        self.s.add_invoice("test",7,500,now)
        with patch("config.BILLING_READY",True),patch("config.SUPPORT","@test"),patch("config.TERMS_URL","https://example.com/terms"):
            app.checkout({"id":"q","from":{"id":8},"invoice_payload":"test","total_amount":500,"currency":"XTR"})
            self.assertFalse(tg.calls[-1][1]["ok"])
            app.checkout({"id":"q","from":{"id":7},"invoice_payload":"test","total_amount":500,"currency":"XTR"})
            self.assertTrue(tg.calls[-1][1]["ok"])
            app.paid(7,{"telegram_payment_charge_id":"c","invoice_payload":"test","currency":"XTR","total_amount":500,
                         "is_recurring":True,"is_first_recurring":True,"subscription_expiration_date":now+2592000})
            self.assertEqual(self.s.user(7)["paid_until"],now+2592000)
            app.cancel(7)
            self.assertTrue(any(c[0]=="editUserStarSubscription" for c in tg.calls))
    def test_alert_optin_and_cooldown(self):
        self.s.user(1)
        self.assertEqual(self.s.registered_users(),[])
        self.s.set_alerts(1,True)
        self.assertEqual(self.s.registered_users(),[1])
        now=int(time.time())
        self.assertTrue(self.s.reserve_alert(1,now))
        self.assertFalse(self.s.reserve_alert(1,now+5))
        self.assertTrue(self.s.reserve_alert(1,now+21601))
        self.assertTrue(self.s.reserve_alert(1,now+43202))
        self.assertFalse(self.s.reserve_alert(1,now+64803))
    def test_public_gate_requires_real_history(self):
        self.assertFalse(public_gate(self.s,4))
    def test_menus_empty_store(self):
        app=App(self.s,FakeTG())
        for action in ("start","market","news","stats","forecast","health","access","alerts","terms","paysupport"):
            app.action(1,action)
        self.assertEqual(len(app.tg.calls),10)

if __name__=="__main__":
    unittest.main(verbosity=2)

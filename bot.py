"""Telegram interface + CLI. Only Python standard library is required."""
import argparse
import logging
import secrets
import signal as os_signal
import sys
import threading
import time
from datetime import datetime, timezone

import config as cfg
from storage import Store
from market import get_json, RemoteError, SPOT, SYMBOL
from model import live_stats, public_gate, signal
from worker import Worker

LOG=logging.getLogger("btc-agent")
DISCLAIMER="Экспериментальная рыночная аналитика, не рекомендация купить или продать. Потеря средств возможна."
LABELS={0:"нет порога ±2%",1:"рост +2% первым",2:"падение −2% первым",3:"неоднозначно", -1:"нет данных"}

def utc(ts):
    return datetime.fromtimestamp(ts,timezone.utc).strftime("%d.%m %H:%M UTC") if ts else "—"
def pct(x):
    return "—" if x is None else f"{100*x:.1f}%"
def val(x,d=2):
    return "—" if x is None else f"{x:,.{d}f}".replace(","," ")
def button(text,action):
    return {"text":text,"callback_data":action}
def menu(admin=False):
    rows=[[button("📈 Прогноз","forecast"),button("📊 Рынок","market")],
          [button("📰 Новости","news"),button("🎯 Точность","stats")],
          [button("🔔 Уведомления","alerts"),button("💎 Доступ","access")],
          [button("ℹ️ Источники","health"),button("📄 Условия","terms")]]
    if admin: rows.append([button("⚙️ Админ","admin"),button("🔄 Обновить","refresh")])
    return {"inline_keyboard":rows}

class Telegram:
    def __init__(self,token):
        self.base="https://api.telegram.org/bot"+token+"/"
    def call(self,method,**payload):
        j=get_json(self.base+method,payload=payload,timeout=40 if method=="getUpdates" else 15)
        if not isinstance(j,dict) or not j.get("ok"):
            # Avoid displaying response bodies with private details.
            raise RemoteError(f"Telegram {method}: API ошибка")
        return j.get("result")
    def send(self,uid,text,keyboard=None):
        args={"chat_id":uid,"text":text[:4000],"link_preview_options":{"is_disabled":True}}
        if keyboard: args["reply_markup"]=keyboard
        return self.call("sendMessage",**args)

class App:
    def __init__(self,store,tg):
        self.db=store
        self.tg=tg
        self.worker=Worker(store,self.alerts)
        self.stop=threading.Event()
    def mode(self):
        return self.db.get("access_mode","beta")
    def access(self,uid,interact=True,now=None):
        now=int(time.time()) if now is None else now
        mode=self.mode()
        user=self.db.user(uid,mode=="paid" and interact,cfg.TRIAL_DAYS,now)
        allowed=uid==cfg.ADMIN_ID or mode=="beta" or max(user["trial_until"],user["paid_until"])>now
        return allowed,user
    def send(self,uid,text,keyboard=None):
        try:
            return self.tg.send(uid,text,keyboard or menu(uid==cfg.ADMIN_ID))
        except RemoteError as e:
            LOG.warning("sendMessage: %s",e)
            return None
    def owner(self,text):
        if cfg.ADMIN_ID: self.send(cfg.ADMIN_ID,text)
    def terms(self):
        return ("BTC Predictor AI — экспериментальная аналитика рынка.\n"+DISCLAIMER+
                "\nПлатный доступ: 30 суток, автопродление только при оформлении подписки. "
                "Пробный период не списывает Stars. Отключение продления: /cancel_subscription. "
                "Вопросы оплаты и возврата: /paysupport.\n"
                "Храним Telegram ID, сроки доступа, выбор уведомлений и данные платежей; не запрашиваем биржевые ключи. "
                "В beta доступ открыт, затем пробный период начинается при первом обращении после открытия продаж.\n"
                + (f"Условия и конфиденциальность: {cfg.TERMS_URL}\n" if cfg.TERMS_URL else "Коммерческие условия ещё не опубликованы.\n")
                + (f"Поддержка: {cfg.SUPPORT}" if cfg.SUPPORT else "Поддержка: владелец бота."))
    def forecast_text(self):
        rows=self.db.latest_predictions()
        now=int(time.time())
        if not rows:
            _,_,n=self.db.candle_bounds()
            return f"📈 Прогнозов пока нет. Свечей в базе: {n}.\nНужно накопить историю, обучить модель и дождаться новой закрытой свечи."
        parts=["📈 BTC/USDT — прогнозы от закрытой 15-минутной свечи",
               "Три сценария: первым достигнут +2%, первым −2%, либо порог не достигнут. Оценки модели, не гарантии."]
        for r in rows:
            stale=now-r["issued"]>2*cfg.INTERVAL
            gate=bool(r["qualified"]) and public_gate(self.db,r["horizon"])
            parts.append(f"{r['horizon']/4:g} ч · поколение #{r['model_id']}"+
                (" · УСТАРЕЛ" if stale else (" · прошёл текущий порог проверки" if gate else " · эксперимент"))+
                f"\nЦена отсчёта: {val(r['price'])} USDT, {utc(r['ts']+cfg.INTERVAL)}"+
                f"\nЗаписан: {utc(r['issued'])}"+
                f"\n↑ {pct(r['p1'])} · ↓ {pct(r['p2'])} · без порога {pct(r['p0'])}"+
                (f"\nИтог: {LABELS.get(r['outcome'],'ожидается')}" if r["outcome"] is not None else ""))
        parts.append(DISCLAIMER)
        return "\n\n".join(parts)
    def market_text(self):
        ts,c=self.db.last_snapshot()
        lo,hi,n=self.db.candle_bounds()
        lines=["📊 Рынок — реальные данные, не прогноз",f"Свечи: {n} · последняя закрыта {utc(hi+cfg.INTERVAL) if hi else '—'}"]
        recent=self.db.candles(max(0,(hi or 0)-17*cfg.INTERVAL))
        if recent:
            r=recent[-1]
            lines.append(f"BTC/USDT: {val(r[4])} · объём свечи {val(r[5],3)} BTC")
            if len(recent)>=5 and recent[-1][0]-recent[-5][0]==4*cfg.INTERVAL:
                lines.append(f"За час по закрытым свечам: {pct(r[4]/recent[-5][4]-1)}")
        if not ts:
            lines.append("Снимков пока нет.")
        else:
            lines.append(f"Снимок {utc(ts)}"+(" · УСТАРЕЛ" if time.time()-ts>cfg.CONTEXT_SECONDS*3 else ""))
        for key in ("Binance стакан","Kraken стакан"):
            s=c.get(key)
            if not s:
                lines.append(f"{key}: нет данных"); continue
            lines.append(f"{key}: mid {val(s['mid'])} · дисбаланс {pct(s['imbalance'])}\n"
                         f"Заявки bid/ask в пределах 0,5% и полученных уровней: {val(s['bid_value'],0)} / {val(s['ask_value'],0)}"
                         f" · уровней {s['levels']}")
        t=c.get("Binance сделки")
        if t:
            frac=t["buy"]/(t["buy"]+t["sell"]) if t["buy"]+t["sell"] else None
            lines.append(f"Агрессивные покупки: {pct(frac)} · {t['count']} агрег. сделок за ~{t['seconds']:.0f} c, до {utc(t['end'])}\n"
                         f"Крупнейшая агрегированная сделка: {val(t['largest'],0)} USDT")
        oi=c.get("Binance OI"); funding=c.get("Binance funding")
        lines.append(f"Open Interest: {val(oi['btc'],2)+' BTC' if oi else 'нет данных'}")
        lines.append(f"Последнее финансирование: {pct(funding['rate']) if funding else 'нет данных'}")
        lines.append("Стакан — снимок, не обещание исполнения. OI не определяет направление. Контекстные модели обучаются после накопления собственных снимков; новости используются как интенсивность заголовков, не оценка смысла.")
        return "\n\n".join(lines)
    def news_text(self):
        rows=self.db.news()
        if not rows: return "📰 Заголовков ещё нет. Проверьте раздел «Источники»."
        parts=["📰 Последние сохранённые заголовки (в оригинале). Не интерпретация влияния на BTC."]
        for r in rows:
            parts.append(f"{r['source']} · {utc(r['published']) if r['published'] else 'дата не указана'}\n{r['title']}\n{r['url']}")
        return "\n\n".join(parts)[:3900]
    def stats_text(self):
        parts=["🎯 Проверка качества. Отдельно история и реальные прогнозы, записанные ДО результата.",
               "Точность = доля верных классов, включая отсутствие движения. Loss ниже — лучше. Сильные сигналы считаются отдельно."]
        for h in cfg.HORIZONS:
            m=self.db.current_model(h)
            if not m:
                parts.append(f"{h/4:g} ч: ещё нет модели"); continue
            v=m["metrics"]["validation"]; b=m["metrics"]["baseline"]
            live,lb=live_stats(self.db,h)
            hits=[(r["event_ts"]-r["issued"])/60 for r in self.db.results(h,int(time.time())-30*86400) if r["event_ts"] is not None and r["outcome"]==signal([r["p0"],r["p1"],r["p2"]])[1] and signal([r["p0"],r["p1"],r["p2"]])[0]]
            import statistics
            lead=f"{statistics.median(hits):.0f} мин (нижняя граница)" if hits else "—"
            parts.append(f"{h/4:g} ч · модель #{m['id']}\n"
                f"История: обучение {m['metrics']['train_n']}, отложенная проверка {v['n']}, "
                f"точность {pct(v['accuracy'])}, loss {val(v['loss'],3)} / baseline {val(b['loss'],3)}.\n"
                f"Сильные сигналы: {v['hits']}/{v['alerts']} · precision {pct(v['precision'])}.\n"
                f"Live за 30 дн.: {live['n']} итогов, движений {live['events']}, точность {pct(live['accuracy']) if live['n'] else '—'}, "
                f"loss {val(live['loss'],3)} / {val(lb['loss'],3)}, сильных {live['hits']}/{live['alerts']}.\n"
                f"Медиана опережения верного сильного прогноза: {lead}.\n"
                f"Публичные предупреждения: {'порог пройден' if public_gate(self.db,h) and m['metrics']['qualified'] else 'проверка продолжается'}.")
            cm=self.db.current_model(h,"context")
            if cm:
                cv=cm["metrics"]["validation"]
                parts.append(f"Контекстная #{cm['id']}: loss {val(cv['loss'],3)}, допуск {cm['metrics']['qualified']} (сравнение на совпадающих периодах).")
        parts.append("Движение в обе стороны в одной свече и пропуски исключаются, а не записываются как успех. Перекрывающиеся горизонты зависимы. История не является независимым финальным тестом при повторном обучении.")
        return "\n\n".join(parts)
    def health_text(self):
        lo,hi,n=self.db.candle_bounds()
        p=["ℹ️ Источники и состояние",f"История: {n} свечей, {utc(lo)}–{utc(hi)}.",
           f"Последний цикл: {utc(self.db.get('worker_last_cycle',0))}"]
        for r in self.db.status():
            p.append(f"• {r['source']}: {r['status']} ({utc(r['ts'])})")
        return "\n".join(p)
    def access_text(self,uid):
        allowed,u=self.access(uid)
        mode=self.mode()
        if uid==cfg.ADMIN_ID: txt="Владелец: бессрочный доступ."
        elif mode=="beta": txt="Открытое бесплатное тестирование. После открытия продаж начнётся отдельный пробный период при следующем обращении."
        elif u["paid_until"]>time.time(): txt=f"Подписка активна до {utc(u['paid_until'])}."
        elif allowed: txt=f"Пробный доступ до {utc(u['trial_until'])}."
        else: txt="Расширенный доступ закрыт. Общая статистика доступна."
        txt+=f"\n\nПробный период: {cfg.TRIAL_DAYS} суток, без списания.\nПодписка: {cfg.PRICE_STARS} Stars / 30 суток, автопродление.\n/paysupport — помощь; /cancel_subscription — отмена продления."
        keyboard={"inline_keyboard":[[button("📄 Условия","terms")],[button("🏠 Меню","home")]]}
        if mode=="paid" and uid!=cfg.ADMIN_ID and u["paid_until"]<=time.time():
            keyboard["inline_keyboard"].insert(0,[button("Оформить подписку","buy")])
        return txt,keyboard
    def billing_possible(self):
        return (cfg.BILLING_READY and cfg.SUPPORT and cfg.TERMS_URL.startswith("https://")
                and any(public_gate(self.db,h) and (self.db.current_model(h) or {}).get("metrics",{}).get("qualified") for h in cfg.HORIZONS))
    def invoice(self,uid):
        allowed,u=self.access(uid)
        if self.mode()!="paid" or not cfg.BILLING_READY or not cfg.SUPPORT or not cfg.TERMS_URL.startswith("https://"):
            return self.send(uid,"Продажи сейчас закрыты.")
        if u["paid_until"]>time.time():
            return self.send(uid,"У вас уже есть действующая подписка.")
        payload=secrets.token_urlsafe(24)
        self.db.add_invoice(payload,uid,cfg.PRICE_STARS,int(time.time()))
        try:
            url=self.tg.call("createInvoiceLink",title="BTC Predictor AI",description="30 дней аналитики BTC, автопродление в Stars. Экспериментальные прогнозы.",
                payload=payload,provider_token="",currency="XTR",prices=[{"label":"30 дней","amount":cfg.PRICE_STARS}],subscription_period=2592000)
        except RemoteError as e:
            return self.send(uid,"Не удалось создать счёт. Попробуйте позже или /paysupport.")
        self.send(uid,"Подписка на 30 дней. Продление автоматическое до отмены. Прочитайте /terms перед оплатой.",
            {"inline_keyboard":[[{"text":f"Оплатить {cfg.PRICE_STARS} Stars","url":url}],[button("Назад","access")]]})
    def checkout(self,q):
        uid=q["from"]["id"]
        invoice=self.db.invoice(q.get("invoice_payload",""))
        u=self.db.user(uid)
        ok=bool(invoice and invoice["user_id"]==uid and invoice["stars"]==q.get("total_amount")
                and q.get("currency")=="XTR" and self.mode()=="paid" and cfg.BILLING_READY
                and cfg.SUPPORT and cfg.TERMS_URL.startswith("https://")
                and not invoice["first_charge"] and u["paid_until"]<=time.time()
                and time.time()-invoice["created"]<86400
                and self.db.reserve_checkout(invoice["payload"],uid,invoice["stars"],int(time.time())))
        args={"pre_checkout_query_id":q["id"],"ok":ok}
        if not ok: args["error_message"]="Счёт устарел, уже использован или продажи закрыты. Откройте /start."
        self.tg.call("answerPreCheckoutQuery",**args)
    def paid(self,uid,p):
        charge=p.get("telegram_payment_charge_id","")
        if not charge: return
        if self.db.payment(charge):
            return
        expires=p.get("subscription_expiration_date",0)
        if (p.get("currency")!="XTR" or not p.get("is_recurring") or not isinstance(expires,int) or expires<=0 or
            not self.db.add_payment(charge,p.get("invoice_payload",""),uid,p.get("total_amount",0),expires,bool(p.get("is_first_recurring")))):
            self.owner(f"⚠️ Платёж не прошёл локальную проверку. Charge ID: {charge}. Проверьте в Telegram и обработайте вручную.")
            self.send(uid,"Платёж требует ручной проверки. /paysupport")
            return
        self.send(uid,f"✅ Подписка активна до {utc(expires)}. /cancel_subscription отключает продление.")
    def cancel(self,uid):
        rows=self.db.active_invoices(uid,int(time.time()))
        if not rows: return self.send(uid,"Активных подписок с автопродлением не найдено.")
        errors=0
        for r in rows:
            try: self.tg.call("editUserStarSubscription",user_id=uid,telegram_payment_charge_id=r["first_charge"],is_canceled=True)
            except RemoteError: errors+=1
        self.send(uid,"Продление отключено, доступ сохранён до конца оплаченного периода." if not errors else "Не удалось отключить часть подписок. /paysupport")
    def refund(self,charge):
        r=self.db.payment(charge)
        if not r or r["refunded"]: return "Платёж не найден или уже возвращён."
        inv=self.db.invoice(r["payload"])
        try:
            if inv and inv["first_charge"] and r["expires"]>time.time():
                self.tg.call("editUserStarSubscription",user_id=r["user_id"],telegram_payment_charge_id=inv["first_charge"],is_canceled=True)
            self.tg.call("refundStarPayment",user_id=r["user_id"],telegram_payment_charge_id=charge)
            self.db.mark_refunded(charge)
            return "Возврат подтверждён Telegram. Локальный доступ пересчитан."
        except RemoteError:
            return "Telegram не подтвердил действие. Проверьте транзакцию вручную; повторный возврат автоматически не выполняется."
    def admin(self,uid,cmd,arg):
        if uid!=cfg.ADMIN_ID: return self.send(uid,"Команда только для владельца.")
        if cmd=="billing_on":
            if not self.billing_possible():
                return self.send(uid,"Продажи не включены: нужны BILLING_READY=1, SUPPORT_CONTACT, HTTPS TERMS_URL и хотя бы один горизонт с пройденной live-проверкой.")
            self.db.set("access_mode","paid")
            return self.send(uid,"Продажи включены. У beta-пользователей пробный период начнётся при первом обращении.")
        if cmd=="billing_off":
            self.db.set("access_mode","closed")
            return self.send(uid,"Новые продажи закрыты. Действующие доступы и уже оформленные продления сохранены; отмена через /cancel_subscription.")
        if cmd=="beta":
            if self.db.counts()["paid"]:
                return self.send(uid,"Сначала урегулируйте действующие подписки; beta не включена.")
            self.db.set("access_mode","beta")
            return self.send(uid,"Открытое тестирование включено.")
        if cmd=="refund":
            return self.send(uid,self.refund(arg.strip()) if arg else "Формат: /refund <charge_id>")
        if cmd=="refresh":
            self.worker.request()
            return self.send(uid,"Обновление поставлено в очередь. Результаты: «Источники» и «Рынок».")
        counts=self.db.counts()
        return self.send(uid,f"⚙️ BTC Predictor AI · режим {self.mode()}\nПользователей: {counts['users']}\n"
            f"Действующих платных: {counts['paid']}\nStars получено минус возвраты: {counts['stars']}\n"
            f"Прогнозов: {counts['predictions']}\n\n/billing_on — открыть продажи (после проверок)\n"
            "/billing_off — закрыть новые продажи\n/beta — открыть бесплатный режим\n/refund <charge_id> — возврат\n/refresh — запрос обновления")
    def action(self,uid,cmd,arg=""):
        if cmd in ("admin","billing_on","billing_off","beta","refund","refresh"):
            return self.admin(uid,cmd,arg)
        allowed,u=self.access(uid)
        if cmd in ("start","home","help"):
            return self.send(uid,"🤖 BTC Predictor AI\n"+("Бесплатный тестовый режим. " if self.mode()=="beta" else "")+
                "Мониторинг Bitcoin, экспериментальные прогнозы и проверяемая статистика.\n"+DISCLAIMER)
        if cmd=="terms": return self.send(uid,self.terms())
        if cmd=="paysupport": return self.send(uid,"Поддержка оплаты: "+(cfg.SUPPORT or "обратитесь к владельцу бота.")+"\nДля обращения приложите идентификатор платежа.")
        if cmd=="cancel_subscription": return self.cancel(uid)
        if cmd=="access":
            txt,k=self.access_text(uid)
            return self.send(uid,txt,k)
        if cmd=="buy": return self.invoice(uid)
        if cmd=="stats": return self.send(uid,self.stats_text())
        if cmd=="health": return self.send(uid,self.health_text())
        if cmd=="alerts":
            return self.send(uid,"Уведомления "+("включены" if u["alerts"] else "выключены")+
                             ". До проверки качества публичные сильные сигналы не отправляются. Не чаще 3 в сутки, с интервалом 6 часов.",
                {"inline_keyboard":[[button("Включить","alert_on"),button("Выключить","alert_off")],[button("Меню","home")]]})
        if cmd=="alert_off":
            self.db.set_alerts(uid,False)
            return self.send(uid,"Уведомления выключены.")
        if not allowed:
            return self.send(uid,"Пробный или оплаченный период закончился. Откройте «Доступ».")
        if cmd=="alert_on":
            self.db.set_alerts(uid,True); return self.send(uid,"Уведомления включены. Можно отключить в любой момент.")
        if cmd=="forecast": return self.send(uid,self.forecast_text())
        if cmd=="market": return self.send(uid,self.market_text())
        if cmd=="news": return self.send(uid,self.news_text())
        return self.send(uid,"Выберите действие из меню.")
    def alerts(self,rows):
        now=int(time.time())
        choices=[]
        for r in rows:
            p=[r["p0"],r["p1"],r["p2"]]
            yes,d=signal(p)
            if yes and now-r["issued"]<=180:
                choices.append((p[d],d,r,bool(r["qualified"]) and public_gate(self.db,r["horizon"])))
        if not choices: return
        public=sorted((x for x in choices if x[3]),reverse=True,key=lambda x:x[0])
        experimental=sorted(choices,reverse=True,key=lambda x:x[0])
        for uid in self.db.registered_users():
            allowed,_=self.access(uid,False,now)
            if not allowed: continue
            candidates=public if uid!=cfg.ADMIN_ID else experimental
            if not candidates or not self.db.reserve_alert(uid,now): continue
            prob,d,r,gate=candidates[0]
            text="🚨 Возможное сильное движение" if gate else "🧪 Экспериментальное предупреждение (владелец)"
            text+=f"\nBTC/USDT {val(r['price'])} · {r['horizon']/4:g} ч\n{LABELS[d]}: оценка {pct(prob)}\nОтсчёт: {utc(r['ts']+cfg.INTERVAL)}\n"+DISCLAIMER
            self.send(uid,text)
            time.sleep(.10)
    def handle(self,update):
        if "pre_checkout_query" in update:
            try: self.checkout(update["pre_checkout_query"])
            except RemoteError: LOG.warning("checkout не подтверждён")
            return
        if "callback_query" in update:
            q=update["callback_query"]
            try: self.tg.call("answerCallbackQuery",callback_query_id=q["id"])
            except RemoteError: pass
            m=q.get("message",{}); uid=q.get("from",{}).get("id")
            if uid and m.get("chat",{}).get("type")=="private":
                self.action(uid,q.get("data",""))
            return
        m=update.get("message",{}); uid=m.get("from",{}).get("id")
        if not uid or m.get("chat",{}).get("type")!="private": return
        if "successful_payment" in m:
            self.paid(uid,m["successful_payment"]); return
        if "refunded_payment" in m:
            charge=m["refunded_payment"].get("telegram_payment_charge_id")
            if charge: self.db.mark_refunded(charge)
            return
        txt=m.get("text","")
        if txt.startswith("/"):
            cmd,_,arg=txt[1:].partition(" ")
            self.action(uid,cmd.split("@",1)[0].lower(),arg)
    def run(self):
        self.tg.call("getMe")
        self.tg.call("deleteWebhook",drop_pending_updates=False)
        self.tg.call("setMyCommands",commands=[{"command":a,"description":b} for a,b in
            [("start","Главное меню"),("forecast","Прогноз"),("market","Рынок"),("stats","Статистика"),("news","Новости"),
             ("access","Подписка"),("alerts","Уведомления"),("terms","Условия"),("paysupport","Помощь с оплатой"),("cancel_subscription","Отменить продление")]])
        t=threading.Thread(target=self.worker.run,daemon=True,name="market-worker")
        t.start()
        LOG.info("BTC Predictor AI запущен. Режим: %s",self.mode())
        offset=self.db.get("tg_offset",0)
        while not self.stop.is_set():
            try:
                updates=self.tg.call("getUpdates",offset=offset,timeout=25,allowed_updates=["message","callback_query","pre_checkout_query"])
                for u in updates or []:
                    try:
                        self.handle(u)
                    except Exception as e:
                        LOG.error("update: %s",type(e).__name__)
                        # Payment events are not acknowledged if a local transaction fails.
                        if "successful_payment" in u.get("message",{}) or "refunded_payment" in u.get("message",{}):
                            raise
                    offset=u["update_id"]+1
                    self.db.set("tg_offset",offset)
            except Exception as e:
                LOG.warning("poll: %s",type(e).__name__)
                self.stop.wait(5)
        self.worker.stop.set(); self.worker.wake.set()
        t.join(timeout=3)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--check",action="store_true",help="Проверить источники без Telegram")
    parser.add_argument("--once",action="store_true",help="Один цикл сбора и обучения без Telegram")
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    store=Store()
    if args.check:
        from market import context, refresh_news, parse_klines
        try:
            rows=parse_klines(get_json(SPOT+"/api/v3/klines",{"symbol":SYMBOL,"interval":"15m","limit":5}),int(time.time()))
            store.health("Binance свечи",f"OK, {len(rows)} закрытых" if rows else "нет закрытых свечей")
        except Exception as e:
            store.health("Binance свечи",str(e) if isinstance(e,RemoteError) else type(e).__name__)
        context(store); refresh_news(store)
        for r in store.status(): print(r["source"],r["status"])
        return
    if args.once:
        Worker(store).step(True)
        for r in store.status(): print(r["source"],r["status"])
        return
    if not cfg.TOKEN or not cfg.ADMIN_ID:
        sys.exit("Установите BOT_TOKEN и ADMIN_ID в .env или переменных окружения.")
    app=App(store,Telegram(cfg.TOKEN))
    def stop(*_):
        app.stop.set(); app.worker.stop.set(); app.worker.wake.set()
    os_signal.signal(os_signal.SIGTERM,stop); os_signal.signal(os_signal.SIGINT,stop)
    try: app.run()
    except RemoteError as e: sys.exit(str(e))

if __name__=="__main__":
    main()

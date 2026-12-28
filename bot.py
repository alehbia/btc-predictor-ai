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
class HTMLMessage(str):
    """Only our controlled report templates use Telegram HTML formatting."""

def ru_num(x,d=2):
    if x is None:
        return "—"
    return f"{x:,.{d}f}".replace(","," ").replace(".",",")

def ru_pct(x,d=1):
    return "—" if x is None else ru_num(100*x,d)+"%"

def money_short(x):
    if x>=1_000_000:
        return ru_num(x/1_000_000,2)+" млн"
    if x>=1000:
        return ru_num(x/1000,1)+" тыс."
    return ru_num(x,0)

def preference(share):
    """Descriptive display convention only: at least 55% on one side."""
    if share is None:
        return 0
    if share>=.55:
        return 1
    if share<=.45:
        return -1
    return 0

def forecast_conclusion(p):
    # Use the existing alert thresholds for strong directional language.
    # This never creates, modifies, or authorizes a signal or a trade.
    yes,direction=signal(p)
    risk=p[1]+p[2]
    if yes:
        word="роста" if direction==1 else "падения"
        return f"🔔 Повышен риск {word} на 2% и более."
    if risk>=.5:
        return "⚠️ Риск сильного движения заметен, направление неясно."
    if risk>=.35:
        return "🟡 Сильное движение менее вероятно, но риск заметен."
    return "⚪ Сильное движение маловероятно. Выраженного сигнала нет."

def funding_display(rate):
    p=100*rate
    if p==0:
        return "0%", "Ставка равна нулю: расчётное финансирование отсутствует."
    sign="+" if p>0 else "−"
    magnitude=abs(p)
    if magnitude<.000001:
        shown=("менее 0,000001% по модулю ("+sign+")")
    else:
        shown=sign+f"{magnitude:.6f}".rstrip("0").rstrip(".").replace(".",",")+"%"
    payer=("Участники с позициями на рост платят участникам с позициями на падение."
           if p>0 else "Участники с позициями на падение платят участникам с позициями на рост.")
    if magnitude<.001:
        payer="Ставка очень близка к нулю. "+payer
    return shown,payer

def book_block(data,exchange,currency):
    if not data:
        return f"<b>{exchange}</b> — данных нет.",None
    b=data["bid_value"]; a=data["ask_value"]
    if b+a<=0:
        return f"<b>{exchange}</b> — нет заявок в выбранной зоне.",None
    share=b/(b+a)
    side=preference(share)
    note={1:"Заявок на покупку заметно больше.",-1:"Заявок на продажу заметно больше.",
          0:"Объёмы заявок примерно равны."}[side]
    return (f"<b>{exchange}</b>\n"
            f"🟢 Хотят купить: {money_short(b)} {currency} ({ru_pct(share)})\n"
            f"🔴 Хотят продать: {money_short(a)} {currency} ({ru_pct(1-share)})\n"
            f"{note}"),side

def market_conclusion(sides,trade_side):
    # Limit-order queues and completed trades are different evidence.
    a,b=sides
    known=[x for x in (a,b,trade_side) if x is not None]
    if 1 in known and -1 in known:
        return "Показатели расходятся: однозначного направления не видно."
    if a==b==trade_side and a in (1,-1):
        word="покупку" if a==1 else "продажу"
        return f"На обеих биржах больше заявок на {word}; последние сделки показывают то же направление."
    if a==b and a in (1,-1):
        word="покупку" if a==1 else "продажу"
        return f"На обеих биржах больше заявок на {word}, но фактические сделки не дают столь же ясного подтверждения."
    if trade_side in (1,-1):
        word="покупатели" if trade_side==1 else "продавцы"
        return f"В последних сделках активнее {word}; однозначного подтверждения от двух стаканов нет."
    if not known:
        return "Недостаточно данных для оценки."
    return "Выраженного единого перевеса покупателей или продавцов не видно."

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
        if isinstance(text,HTMLMessage): args["parse_mode"]="HTML"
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
            return HTMLMessage("📈 <b>Прогноз Bitcoin</b>\n\n"
                               "Первый прогноз ещё готовится. Бот собирает данные и обучается.\n"
                               "Попробуйте немного позже.")
        rows.sort(key=lambda r:r["horizon"])
        newest=max(rows,key=lambda r:r["issued"])
        shared_ref=(newest["ts"],newest["price"])
        parts=["📈 <b>Прогноз Bitcoin</b>",
               f"Цена BTC на момент прогноза: <b>{ru_num(newest['price'])} USDT</b>\n"
               f"Обновлено: {utc(newest['ts']+cfg.INTERVAL)}",
               "Модель оценивает, что произойдёт первым: рост на 2%, падение на 2% или ни одно из этих движений."]
        gates={r["horizon"]:bool(r["qualified"]) and public_gate(self.db,r["horizon"]) for r in rows}
        if not any(gates.values()):
            parts.append("🧪 Эксперимент: точность прогнозов пока проверяется.")
        for r in rows:
            h=r["horizon"]
            gate=gates[h]
            p=[r["p0"],r["p1"],r["p2"]]
            period={4:"Ближайший час",8:"Ближайшие 2 часа",16:"Ближайшие 4 часа"}.get(h,f"Ближайшие {h/4:g} ч")
            text=f"⏱ <b>{period}</b>"
            if (r["ts"],r["price"])!=shared_ref:
                text+=f"\nЦена тогда: {ru_num(r['price'])} USDT · {utc(r['ts']+cfg.INTERVAL)}"
            text+=(f"\n🟢 Рост от 2%: {ru_pct(p[1])}"
                   f"\n🔴 Падение от 2%: {ru_pct(p[2])}"
                   f"\n⚪ Изменение менее 2%: {ru_pct(p[0])}")
            expires=r["ts"]+(h+1)*cfg.INTERVAL
            outcome=r.get("outcome")
            if outcome is not None:
                result={0:"цена не достигла движения на 2%.",1:"цена сначала выросла на 2%.",
                        2:"цена сначала упала на 2%.",3:"не удалось определить порядок движения.",
                        -1:"не хватило данных для проверки."}.get(outcome,"результат неизвестен.")
                text+=f"\n<b>Итог прошлого прогноза: {result}</b>"
            elif now>=expires:
                text+="\n<b>⌛ Срок прогноза истёк. Ожидается проверка результата.</b>"
            elif now-r["issued"]>2*cfg.INTERVAL:
                text+="\n<b>⚠️ Прогноз устарел. Ожидаются свежие данные.</b>"
            else:
                text+=f"\n<b>Вывод: {forecast_conclusion(p)}</b>"
            if not gate and any(gates.values()):
                text+="\nЭкспериментальная оценка."
            parts.append(text)
        parts.append("Оценки вероятностные, не гарантируют результат. Не являются советом купить или продать.")
        return HTMLMessage("\n\n".join(parts))

    def market_text(self):
        ts,c=self.db.last_snapshot()
        lo,hi,n=self.db.candle_bounds()
        now=int(time.time())
        parts=["📊 <b>Что происходит на рынке Bitcoin</b>"]
        if hi is not None:
            recent=self.db.candles(max(0,hi-17*cfg.INTERVAL))
        else:
            recent=[]
        if recent:
            r=recent[-1]
            close_ts=r[0]+cfg.INTERVAL
            text=(f"💰 Цена BTC: <b>{ru_num(r[4])} USDT</b>\n"
                  f"Последняя закрытая свеча: {utc(close_ts)}")
            if now-close_ts>2*cfg.INTERVAL:
                text+=" · ⚠️ данные устарели"
            if len(recent)>=5 and recent[-1][0]-recent[-5][0]==4*cfg.INTERVAL:
                change=r[4]/recent[-5][4]-1
                if abs(change)<.0005:
                    text+="\nЗа последний час: цена почти не изменилась (менее 0,05%)."
                else:
                    direction="подорожал" if change>0 else "подешевел"
                    text+=f"\nЗа последний час: {direction} на {ru_pct(abs(change))}."
            text+=f"\nЗа последние закрытые 15 мин наторговано: {ru_num(r[5],3)} BTC."
            parts.append(text)
        else:
            parts.append("Цена пока недоступна. Бот загружает историю.")
        if not ts:
            parts.append("Нет свежих данных по заявкам, сделкам и фьючерсам. Попробуйте позже.")
            return HTMLMessage("\n\n".join(parts))
        stale=now-ts>cfg.CONTEXT_SECONDS*3
        parts.append(f"Рыночные данные: {utc(ts)}"+(" · ⚠️ старый снимок" if stale else ""))
        parts.append("📚 <b>Кто хочет купить и кто хочет продать?</b>\n"
                     "Учитываются только ближайшие к рыночной цене заявки (не дальше 0,5%, в доступной части стакана). "
                     "Заявки могут быть отменены, это не совершённые сделки.")
        sides=[]
        for key,name,unit in (("Binance стакан","Binance","USDT"),("Kraken стакан","Kraken","USD")):
            text,side=book_block(c.get(key),name,unit)
            parts.append(text); sides.append(side)

        t=c.get("Binance сделки")
        trade_side=None
        if t and t["buy"]+t["sell"]>0:
            share=t["buy"]/(t["buy"]+t["sell"])
            trade_side=preference(share)
            what={1:"Покупатели активнее.",-1:"Продавцы активнее.",0:"Покупатели и продавцы почти одинаково активны."}[trade_side]
            age=max(0,now-t["end"])
            oldtrades=age>cfg.CONTEXT_SECONDS*3
            if oldtrades: trade_side=None
            parts.append("💸 <b>Что реально купили и продали на Binance</b>\n"
                         f"Покупатели инициировали: {ru_pct(share)}\n"
                         f"Продавцы инициировали: {ru_pct(1-share)}\n"
                         f"Доли денежного объёма за {ru_num(t['seconds']/60,1)} мин ({t['count']} групп сделок), до {utc(t['end'])}."
                         +(" · ⚠️ устарело" if oldtrades else "")+
                         f"\nКрупнейшая группа сделок: {money_short(t['largest'])} USDT.\n"
                         f"<b>{what}</b>")
        else:
            parts.append("💸 <b>Реальные сделки</b> — данные пока недоступны.")

        oi=c.get("Binance OI"); funding=c.get("Binance funding")
        future=["🔮 <b>Фьючерсы Binance</b>"]
        if oi:
            future.append(f"Незакрытые контракты: {ru_num(oi['btc'],2)} BTC. "
                          "Это размер открытых фьючерсных позиций, а не новые покупки и не направление цены.")
        else:
            future.append("Нет данных по объёму незакрытых контрактов.")
        if funding:
            value,meaning=funding_display(funding["rate"])
            future.append(f"Ставка финансирования: {value}.\n{meaning} "
                          "Эта плата помогает удерживать цену бессрочного фьючерса близко к обычной цене BTC.")
        else:
            future.append("Нет данных по ставке финансирования.")
        parts.append("\n".join(future))
        conclusion=("Данные устарели — нельзя судить о текущем рынке." if stale
                    else market_conclusion(sides,trade_side))
        parts.append("📌 <b>Вывод по рынку</b>\n"+conclusion+
                     "\nЭто описание текущих данных, не прогноз роста или падения.")
        return HTMLMessage("\n\n".join(parts))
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
            direction="рост" if d==1 else "падение"
            risk=r["p1"]+r["p2"]
            text=HTMLMessage(f"<b>{text}</b>\n\n"
                f"Цена BTC: {ru_num(r['price'])} USDT · {utc(r['ts']+cfg.INTERVAL)}\n"
                f"В ближайшие {r['horizon']/4:g} ч возможно движение на 2% и более.\n"
                f"Вероятнее: {direction} ({ru_pct(prob)}).\n"
                f"Вероятность сильного движения в любую сторону: {ru_pct(risk)}.\n\n"
                f"<b>Вывод: {forecast_conclusion([r['p0'],r['p1'],r['p2']])}</b>\n"
                +DISCLAIMER)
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

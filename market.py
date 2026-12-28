"""Read-only public market and RSS endpoints; no trading credentials."""
import json
import math
import time
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime
from config import HISTORY_DAYS, INTERVAL, SYMBOL

SPOT="https://data-api.binance.vision"
FUT="https://fapi.binance.com"
KRAKEN="https://api.kraken.com"
FEEDS={
    "Fed: monetary policy":"https://www.federalreserve.gov/feeds/press_monetary.xml",
    "BLS: releases":"https://www.bls.gov/feed/bls_latest.rss",
    "Cointelegraph":"https://cointelegraph.com/rss",
}

class RemoteError(Exception):
    pass

def fetch(url, params=None, payload=None, timeout=12, max_bytes=3_000_000):
    if params:
        url += ("&" if "?" in url else "?")+urllib.parse.urlencode(params)
    data=json.dumps(payload).encode() if payload is not None else None
    headers={"User-Agent":"BTC-Predictor-AI/1.0 (read-only research)",
             "Accept":"application/json, application/rss+xml, application/xml, text/xml, */*"}
    if data is not None:
        headers["Content-Type"]="application/json"
    req=urllib.request.Request(url,data=data,headers=headers)
    try:
        with urllib.request.urlopen(req,timeout=timeout) as f:
            raw=f.read(max_bytes+1)
        if len(raw)>max_bytes:
            raise RemoteError("ответ слишком большой")
        return raw
    except urllib.error.HTTPError as e:
        # Never echo URLs: Telegram URL contains a secret token.
        raise RemoteError(f"HTTP {e.code}") from None
    except (OSError,ValueError) as e:
        raise RemoteError(type(e).__name__) from None

def get_json(url, params=None, payload=None, timeout=12):
    try:
        return json.loads(fetch(url,params,payload,timeout))
    except (ValueError,TypeError):
        raise RemoteError("некорректный JSON") from None

def parse_klines(raw,now):
    if not isinstance(raw,list):
        raise RemoteError("неожиданный формат свечей")
    result=[]
    for r in raw:
        if not isinstance(r,list) or len(r)<11:
            continue
        try:
            t=int(r[0])//1000
            o,h,l,c,v=map(float,r[1:6])
            taker=float(r[9]); trades=int(r[8])
            if t%INTERVAL or t+INTERVAL>now or int(r[6])>=now*1000:
                continue
            if not all(math.isfinite(x) for x in (o,h,l,c,v,taker)):
                continue
            if l<=0 or h<max(o,c,l) or l>min(o,c) or v<0 or not 0<=taker<=v+1e-8 or trades<0:
                continue
            result.append((t,o,h,l,c,v,taker,trades))
        except (ValueError,TypeError,IndexError,OverflowError):
            continue
    return sorted({r[0]:r for r in result}.values())

def refresh_candles(store, now=None, max_pages=16):
    now=int(time.time()) if now is None else now
    last_closed=now//INTERVAL*INTERVAL-INTERVAL
    # Binance BTCUSDT did not exist before August 2017.
    desired=max(1502942400,last_closed-HISTORY_DAYS*86400)
    desired=desired//INTERVAL*INTERVAL
    added=0
    for _ in range(max_pages):
        low,high,count=store.candle_bounds()
        # Prioritise the recent 120 days, then extend historical coverage.
        if low is None:
            start=max(desired,last_closed-120*86400)
        elif high<last_closed:
            start=max(high+INTERVAL,last_closed-120*86400)
        elif low>desired+2*INTERVAL:
            start=desired
        else:
            start=store.first_gap(desired,high)
            if start is None:
                break
        raw=get_json(SPOT+"/api/v3/klines",{"symbol":SYMBOL,"interval":"15m","startTime":start*1000,"limit":1000})
        rows=parse_klines(raw,now)
        if not rows or rows[-1][0]<start:
            break
        # Avoid endlessly re-fetching an exchange gap that has no rows.
        if rows[0][0]>start and low is not None and low<=rows[0][0]<=high:
            store.health("Binance свечи",f"пропуск истории у {start}; прогнозы через пропуски исключаются")
            break
        store.put_candles(rows)
        added+=len(rows)
        time.sleep(.20)
    lo,hi,n=store.candle_bounds()
    if hi is None or hi<last_closed-INTERVAL:
        store.health("Binance свечи",f"неполная история / задержка; записей {n}")
    else:
        store.health("Binance свечи",f"OK, {n} записей, получено {added}; глубина {(hi-lo)/86400:.0f} дн.")
    return added

def order_book(bids, asks):
    bid=[(float(x[0]),float(x[1])) for x in bids]
    ask=[(float(x[0]),float(x[1])) for x in asks]
    if not bid or not ask or not all(math.isfinite(p) and math.isfinite(q) and p>0 and q>=0 for p,q in bid+ask):
        raise RemoteError("некорректный стакан")
    best_bid=max(x[0] for x in bid); best_ask=min(x[0] for x in ask)
    if best_bid>=best_ask:
        raise RemoteError("пересечённый стакан")
    mid=(best_bid+best_ask)/2
    b=sum(p*q for p,q in bid if p>=mid*.995)
    a=sum(p*q for p,q in ask if p<=mid*1.005)
    return {"mid":mid,"imbalance":(b-a)/(b+a) if b+a else None,
            "bid_value":b,"ask_value":a,"spread_bps":(best_ask-best_bid)/mid*1e4,
            "levels":len(bid)+len(ask)}

def context(store):
    result={}
    def one(name,callback):
        try:
            value=callback()
            result[name]=value
            store.health(name,"OK")
        except Exception as e:
            store.health(name,str(e) if isinstance(e,RemoteError) else type(e).__name__)
    def spot():
        j=get_json(SPOT+"/api/v3/depth",{"symbol":SYMBOL,"limit":100})
        return order_book(j["bids"],j["asks"])
    def kraken():
        j=get_json(KRAKEN+"/0/public/Depth",{"pair":"XBTUSD","count":100})
        if j.get("error"):
            raise RemoteError("Kraken API error")
        r=next(iter(j["result"].values()))
        return order_book(r["bids"],r["asks"])
    def trades():
        j=get_json(SPOT+"/api/v3/aggTrades",{"symbol":SYMBOL,"limit":1000})
        if not j:
            raise RemoteError("нет сделок")
        buy=sum(float(x["p"])*float(x["q"]) for x in j if not x["m"])
        sell=sum(float(x["p"])*float(x["q"]) for x in j if x["m"])
        return {"buy":buy,"sell":sell,"count":len(j),"seconds":max(1,(j[-1]["T"]-j[0]["T"])/1000),
                "end":int(j[-1]["T"])//1000,"largest":max(float(x["p"])*float(x["q"]) for x in j)}
    def oi():
        j=get_json(FUT+"/fapi/v1/openInterest",{"symbol":SYMBOL})
        return {"btc":float(j["openInterest"])}
    def funding():
        j=get_json(FUT+"/fapi/v1/premiumIndex",{"symbol":SYMBOL})
        return {"rate":float(j["lastFundingRate"]),"mark":float(j["markPrice"]),"next":int(j["nextFundingTime"])//1000}
    for name,callback in (("Binance стакан",spot),("Kraken стакан",kraken),("Binance сделки",trades),
                          ("Binance OI",oi),("Binance funding",funding)):
        one(name,callback)
    store.snapshot(result)
    return result

def feed_entries(raw,source,now):
    # Reject DTD before parsing external XML.
    if b"<!DOCTYPE" in raw.upper():
        raise RemoteError("DTD не поддерживается")
    root=ET.fromstring(raw)
    out=[]
    for item in root.findall(".//item")+root.findall(".//{*}entry"):
        title=item.findtext("title") or item.findtext("{*}title") or ""
        link=item.findtext("link") or ""
        if not link:
            el=item.find("{*}link")
            link=el.get("href","") if el is not None else ""
        if not title.strip() or urllib.parse.urlsplit(link).scheme!="https":
            continue
        date=item.findtext("pubDate") or item.findtext("{*}published") or item.findtext("{*}updated") or ""
        try:
            try: published=int(parsedate_to_datetime(date).timestamp())
            except (TypeError,ValueError): published=int(datetime.fromisoformat(date.replace("Z","+00:00")).timestamp())
        except (ValueError,TypeError,OverflowError):
            published=0
        if published>now+86400:
            published=0
        out.append((link[:1000],source," ".join(title.split())[:300],published,now))
    return out

def refresh_news(store):
    for name,url in FEEDS.items():
        try:
            rows=feed_entries(fetch(url),name,int(time.time()))
            store.put_news(rows)
            store.health(name,f"OK, {len(rows)} заголовков")
        except Exception as e:
            store.health(name,str(e) if isinstance(e,RemoteError) else type(e).__name__)

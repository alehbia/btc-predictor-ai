"""Small three-class probabilistic model, no paid AI or ML dependencies.
Classes: 0 no barrier, 1 +2% first, 2 -2% first, 3 ambiguous, -1 missing.
Only closed candles and as-of observed context enter features.
"""
import math
import time
from config import INTERVAL, HORIZONS, THRESHOLD, TRAIN_DAYS

LOOKBACK=64
N_FEATURES=12
ALERT_RISK=.60
ALERT_DIRECTION=.42

def clip(x,low=-5.,high=5.):
    return min(high,max(low,x))

def mean(xs):
    return sum(xs)/len(xs) if xs else 0.

def features(rows,i):
    if i<LOOKBACK or rows[i][0]-rows[i-LOOKBACK][0]!=LOOKBACK*INTERVAL:
        return None
    w=rows[i-LOOKBACK:i+1]
    if any(b[0]-a[0]!=INTERVAL for a,b in zip(w,w[1:])):
        return None
    c=w[-1][4]
    returns=[math.log(b[4]/a[4]) for a,b in zip(w,w[1:])]
    m=mean(returns[-16:])
    vol=math.sqrt(mean([(v-m)**2 for v in returns[-16:]]))
    longm=mean(returns); longvol=math.sqrt(mean([(v-longm)**2 for v in returns]))
    def r(n): return math.log(c/w[-1-n][4])*50
    v=mean([x[5] for x in w[-17:-1]])
    vratio=math.log((w[-1][5]+1e-8)/(v+1e-8))
    aggvol=sum(x[5] for x in w[-4:])
    buy=sum(x[6] for x in w[-4:])
    high=max(x[2] for x in w[-16:]); low=min(x[3] for x in w[-16:])
    gains=sum(max(0,x) for x in returns[-14:]); losses=sum(max(0,-x) for x in returns[-14:])
    rsi=gains/(gains+losses) if gains+losses else .5
    return [clip(x) for x in (r(1),r(4),r(16),r(48),vol*180,
        math.log((vol+1e-7)/(longvol+1e-7)),
        vratio,(buy/aggvol-.5)*8 if aggvol else 0,
        (c-low)/(high-low)*2-1 if high>low else 0,
        (rsi-.5)*4, (w[-1][2]-w[-1][3])/c*80,
        math.log((w[-1][7]+1)/(mean([x[7] for x in w[-17:-1]])+1)))]

def label_detail(rows,i,horizon,threshold=THRESHOLD,issued=None):
    if i+horizon>=len(rows):
        return None,None
    future=rows[i+1:i+horizon+1]
    if any(x[0]!=rows[i][0]+j*INTERVAL for j,x in enumerate(future,1)):
        return -1,None
    price=rows[i][4]
    up=price*(1+threshold); down=price*(1-threshold)
    for r in future:
        a,b=r[2]>=up,r[3]<=down
        if (a or b) and issued is not None and r[0]<issued: return 3,None
        if a and b: return 3,None
        if a: return 1,r[0]
        if b: return 2,r[0]
    return 0,None

def label(rows,i,horizon,threshold=THRESHOLD):
    return label_detail(rows,i,horizon,threshold)[0]

def context_features(store,rows):
    """As-of join: only snapshots actually observed before each candle close.
    Missing optional sources have an explicit presence flag; no backfilling.
    News feature counts actually observed recent headlines, not sentiment.
    """
    from bisect import bisect_right,bisect_left
    if not rows: return {}
    snapshots,news=store.context_data(max(rows[0][0],rows[-1][0]-90*86400))
    times=[x[0] for x in snapshots]
    nt=[x[0] for x in news]
    out={}
    for row in rows:
        t=row[0]+INTERVAL
        k=bisect_right(times,t)-1
        if k<0 or t-times[k]>INTERVAL: continue
        _,p=snapshots[k]
        book=p.get("Binance стакан"); trades=p.get("Binance сделки")
        if not book or book.get("imbalance") is None or not trades or not trades.get("buy",0)+trades.get("sell",0):
            continue
        if t-trades.get("end",0)>2*INTERVAL or trades.get("end",0)>t: continue
        kr=p.get("Kraken стакан") or {}
        oi=p.get("Binance OI") or {}
        funding=p.get("Binance funding") or {}
        old_k=bisect_right(times,t-3600)-1
        old_oi=(snapshots[old_k][1].get("Binance OI") or {}).get("btc",0) if old_k>=0 and t-3600-times[old_k]<INTERVAL else 0
        oi_change=math.log(oi["btc"]/old_oi)*100 if oi.get("btc",0)>0 and old_oi>0 else 0
        n=bisect_left(nt,t-21600); end=bisect_right(nt,t)
        count=sum(1 for observed,published in news[n:end] if t-86400<=published<=t)
        x=[book["imbalance"]*4, book["spread_bps"]*.2,
           (trades["buy"]/(trades["buy"]+trades["sell"])-.5)*8,
           math.log1p(trades.get("largest",0))/4,
           (kr.get("imbalance") or 0)*4, float(kr.get("imbalance") is not None),
           oi_change,float(bool(old_oi and oi.get("btc"))),
           funding.get("rate",0)*1000,float(bool(funding)),
           math.log1p(count)]
        if all(math.isfinite(a) for a in x): out[row[0]]=[clip(a) for a in x]
    return out

def dataset(rows,horizon,limit_days=TRAIN_DAYS,contexts=None):
    if not rows: return []
    cutoff=rows[-1][0]-limit_days*86400
    out=[]
    for i in range(LOOKBACK,len(rows)-horizon):
        if rows[i][0]<cutoff: continue
        x=features(rows,i)
        if x is None: continue
        if contexts is not None:
            extra=contexts.get(rows[i][0])
            if extra is None: continue
            x=x+extra
        y=label(rows,i,horizon)
        if y in (0,1,2):
            out.append((rows[i][0],x,y))
    return out

def probabilities(weights,x):
    z=[w[0]+sum(a*b for a,b in zip(w[1:],x)) for w in weights]
    maximum=max(z)
    e=[math.exp(t-maximum) for t in z]
    s=sum(e)
    return [t/s for t in e]

def prior(samples):
    counts=[1,1,1]
    for _,_,y in samples: counts[y]+=1
    return [n/sum(counts) for n in counts]

def fit(samples,epochs=7):
    base=prior(samples)
    weights=[[math.log(p)]+[0.]*len(samples[0][1]) for p in base]
    # Deterministic shuffled training epochs; all data precedes holdout.
    import random
    rnd=random.Random(137)
    order=list(range(len(samples)))
    for epoch in range(epochs):
        rnd.shuffle(order)
        rate=.018/(1+.5*epoch)
        for i in order:
            _,x,y=samples[i]
            p=probabilities(weights,x)
            for k,w in enumerate(weights):
                error=(1. if k==y else 0.)-p[k]
                w[0]+=rate*error
                for j,a in enumerate(x,1):
                    w[j]+=rate*(error*a-.0007*w[j])
    return {"weights":weights,"baseline":base}

def signal(p):
    direction=1 if p[1]>=p[2] else 2
    return p[1]+p[2]>=ALERT_RISK and p[direction]>=ALERT_DIRECTION, direction

def score(pairs):
    n=len(pairs)
    if not n:
        return {"n":0,"events":0,"accuracy":0,"loss":None,"brier":None,
                "alerts":0,"hits":0,"precision":None,"event_rate":None,"direction_rate":None}
    hit=events=correct=alerts=ah=0
    loss=brier=0.
    for p,y in pairs:
        events+=y in (1,2); correct+=max(range(3),key=lambda j:p[j])==y
        loss-=math.log(max(1e-12,p[y]))
        brier+=sum((p[j]-(j==y))**2 for j in range(3))
        yes,direction=signal(p)
        if yes:
            alerts+=1
            ah+=direction==y
        hit+=((p[1]>=p[2] and y==1) or (p[2]>p[1] and y==2))
    return {"n":n,"events":events,"accuracy":correct/n,"loss":loss/n,"brier":brier/n,
            "alerts":alerts,"hits":ah,"precision":ah/alerts if alerts else None,
            "event_rate":events/n,"direction_rate":hit/events if events else None}

def passes(m,b):
    # A heuristic gate, not a significance test. Public alerts additionally need forward evidence.
    return (m["n"]>=300 and m["events"]>=30 and m["alerts"]>=10
            and m["loss"] is not None and m["loss"]<b["loss"]*.99
            and m["precision"] is not None and m["precision"]>b["event_rate"])

def train(rows,horizon,contexts=None):
    samples=dataset(rows,horizon,contexts=contexts)
    if len(samples)<1000 or (contexts is not None and samples[-1][0]-samples[0][0]<14*86400):
        return None
    split=int(.75*len(samples)); validation=samples[split:]
    start=validation[0][0]
    training=[r for r in samples[:split] if r[0]+horizon*INTERVAL<start]
    if len(training)<700 or not validation:
        return None
    fitted=fit(training)
    m=score([(probabilities(fitted["weights"],x),y) for _,x,y in validation])
    b=score([(fitted["baseline"],y) for _,_,y in validation])
    metrics={"train_n":len(training),"validation":m,"baseline":b,
             "validation_start":start,"validation_end":validation[-1][0],
             "qualified":passes(m,b)}
    if contexts is not None:
        # Matched price-only benchmark, same observations and embargo.
        price_fit=fit([(t,x[:N_FEATURES],y) for t,x,y in training])
        price_score=score([(probabilities(price_fit["weights"],x[:N_FEATURES]),y) for _,x,y in validation])
        metrics["matched_price_only"]=price_score
        metrics["qualified"]=metrics["qualified"] and m["loss"]<price_score["loss"]*.99
    # Keep weights exactly as evaluated; don't fit on the holdout.
    return fitted,metrics,training[-1][0]+horizon*INTERVAL

def choose_model(store,rows,horizon,contexts=None):
    kind="context" if contexts is not None else "base"
    candidate=train(rows,horizon,contexts)
    if candidate is None:
        return None
    payload,metrics,until=candidate
    old=store.current_model(horizon,kind)
    if old:
        # Same period comparison only if old weights had not yet seen it.
        if old["trained_until"]<metrics["validation_start"]:
            samples=dataset(rows,horizon,contexts=contexts)
            validation=[r for r in samples if r[0]>=metrics["validation_start"]]
            old_score=score([(probabilities(old["payload"]["weights"],x),y) for _,x,y in validation])
            metrics["incumbent_on_same_holdout"]=old_score
            if (old_score["loss"] is not None and
                (metrics["validation"]["loss"]>=old_score["loss"] or
                 (passes(old_score,metrics["baseline"]) and not metrics["qualified"]))):
                return old
        else:
            # No fair comparison: don't quietly replace an incumbent with an untested alternative.
            return old
    store.save_model(horizon,until,payload,metrics,kind)
    return store.current_model(horizon,kind)

def live_stats(store,horizon,days=30,qualified=None):
    rows=store.results(horizon,int(time.time())-days*86400,qualified)
    m=score([([r["p0"],r["p1"],r["p2"]],r["outcome"]) for r in rows])
    import json
    b=score([(json.loads(r["baseline"]),r["outcome"]) for r in rows])
    return m,b

def public_gate(store,horizon):
    m,b=live_stats(store,horizon,30,True)
    # Minimum duration + observation count + above-baseline log-loss and directional alert precision.
    rows=store.results(horizon,int(time.time())-30*86400,True)
    return bool(rows and max(r["ts"] for r in rows)-min(r["ts"] for r in rows)>=14*86400
                and passes(m,b))

def settle(store,rows,now=None):
    now=int(time.time()) if now is None else now
    index={r[0]:i for i,r in enumerate(rows)}
    for p in store.pending():
        if now<p["ts"]+(p["horizon"]+1)*INTERVAL:
            continue
        i=index.get(p["ts"])
        if i is None:
            # Don't score missing candles as no-movement.
            if now>p["ts"]+7*86400: store.resolve(p["ts"],p["horizon"],-1,now)
            continue
        y,event=label_detail(rows,i,p["horizon"],issued=p["issued"])
        if y is not None:
            store.resolve(p["ts"],p["horizon"],y,now,event)
        elif now>p["ts"]+7*86400:
            store.resolve(p["ts"],p["horizon"],-1,now)

def predict(store,rows,now=None,contexts=None):
    import json
    now=int(time.time()) if now is None else now
    if not rows: return []
    last=rows[-1]
    # Record only genuinely prospective predictions at/near a closed candle.
    if not 0<=now-(last[0]+INTERVAL)<=180:
        return []
    x=features(rows,len(rows)-1)
    if x is None: return []
    issued=[]
    for h in HORIZONS:
        m=store.current_model(h)
        extra=(contexts or {}).get(last[0])
        cm=store.current_model(h,"context") if extra is not None else None
        if cm and cm["metrics"]["qualified"] and cm["trained_until"]<last[0]:
            m=cm
            input_x=x+extra
        else: input_x=x
        if not m or m["trained_until"]>=last[0]: continue
        p=probabilities(m["payload"]["weights"],input_x)
        q=bool(m["metrics"]["qualified"])
        if store.add_prediction((last[0],h,m["id"],now,last[4],*p,json.dumps(m["payload"]["baseline"]),int(q))):
            issued.append({"ts":last[0],"horizon":h,"model_id":m["id"],"issued":now,"price":last[4],
                           "p0":p[0],"p1":p[1],"p2":p[2],"qualified":q})
    return issued

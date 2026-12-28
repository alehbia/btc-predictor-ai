"""Background market collection, evaluation and scheduled training."""
import logging
import time
import threading
from config import INTERVAL, HORIZONS, POLL_SECONDS, CONTEXT_SECONDS, NEWS_SECONDS, TRAIN_DAYS
from market import refresh_candles, context, refresh_news, RemoteError
from model import choose_model, settle, predict, context_features

log=logging.getLogger(__name__)

class Worker:
    def __init__(self,store,alert=None):
        self.store=store
        self.alert=alert
        self.stop=threading.Event()
        self.wake=threading.Event()
        self.last_context=0
        self.last_news=0
        self.last_candle_try=0
        self.last_train_try=0

    def request(self):
        self.wake.set()

    def step(self,force=False):
        now=int(time.time())
        try:
            if force or now-self.last_candle_try>=POLL_SECONDS:
                self.last_candle_try=now
                refresh_candles(self.store,now)
        except Exception as e:
            self.store.health("Binance свечи",str(e) if isinstance(e,RemoteError) else type(e).__name__)
        rows=self.store.candles(int(time.time())-(max(TRAIN_DAYS,31)+3)*86400)
        if rows:
            settle(self.store,rows)
            contexts=context_features(self.store,rows)
            issued=predict(self.store,rows,contexts=contexts)
            if issued and self.alert:
                self.alert(issued)
            # Train after forward predictions, never rewrite them.
            train_time=int(time.time())
            prior=self.store.get("last_training",0)
            missing=any(self.store.current_model(h) is None for h in HORIZONS)
            if (train_time-self.last_train_try>=3600 and
                (train_time-prior>=86400 or missing)):
                self.last_train_try=train_time
                self.store.health("ML","обучение")
                try:
                    models=[choose_model(self.store,rows,h) for h in HORIZONS]
                    enhanced=[choose_model(self.store,rows,h,contexts) for h in HORIZONS] if len(contexts)>=1100 else []
                    self.store.set("last_training",int(time.time()))
                    count=sum(m is not None for m in models)
                    self.store.health("ML",f"OK: базовых {count}/3; контекстных {sum(m is not None for m in enhanced)}/3" if count else "недостаточно истории")
                except Exception as e:
                    self.store.health("ML",type(e).__name__)
                # A new model can issue the current candle's first forecast only if still fresh.
                issued=predict(self.store,rows,contexts=contexts)
                if issued and self.alert:
                    self.alert(issued)
        if force or time.time()-self.last_context>=CONTEXT_SECONDS:
            self.last_context=time.time()
            context(self.store)
        if force or time.time()-self.last_news>=NEWS_SECONDS:
            self.last_news=time.time()
            refresh_news(self.store)
        if time.time()-self.store.get("last_backup",0)>=86400:
            try:
                self.store.backup()
                self.store.set("last_backup",int(time.time()))
                self.store.health("backup","OK, локальная ежедневная копия")
            except Exception as e:
                self.store.health("backup",type(e).__name__)
        self.store.set("worker_last_cycle",int(time.time()))

    def run(self):
        while not self.stop.is_set():
            force=self.wake.is_set()
            self.wake.clear()
            try:
                self.step(force)
            except Exception as e:
                self.store.health("worker",type(e).__name__)
                log.error("worker: %s",type(e).__name__)
            self.wake.wait(POLL_SECONDS)

"""Single browser slot: queued foreground requests precede background work."""
import threading,time
import cancellation
from contextlib import contextmanager
class PriorityLock:
    @contextmanager
    def foreground_api(self):
        """HTTP-only jobs don't need the shared browser. Pause background starts."""
        with self.condition:
            self.waiters += 1
            if self.background_cancel is not None:
                self.background_cancel.set()
        try:
            yield
        finally:
            with self.condition:
                self.waiters -= 1
                self.condition.notify_all()

    def __init__(self):self.condition=threading.Condition();self.held=False;self.waiters=0;self.background_cancel=None
    def register_background(self,event):
        """Only the ingestion owner opts in to yielding; foreground reads never do."""
        with self.condition:
            self.background_cancel=event
            if self.waiters:event.set()
    def acquire(self,blocking=True,timeout=-1):
        with self.condition:
            if not blocking:
                if self.held or self.waiters:return False
                self.held=True;return True
            self.waiters+=1
            if self.background_cancel is not None:self.background_cancel.set()
            try:
                deadline=time.monotonic()+(90 if timeout<0 else timeout)
                while self.held:
                    cancellation.check()
                    remaining=deadline-time.monotonic()
                    if remaining<=0:return False
                    self.condition.wait(min(.1,remaining))
                self.held=True;return True
            finally:self.waiters-=1
    def release(self):
        with self.condition:self.held=False;self.background_cancel=None;self.condition.notify_all()
    def locked(self):
        with self.condition:return self.held

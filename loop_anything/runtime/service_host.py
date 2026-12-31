"""Service scheduling independent of the optional HTTP/web interface."""
import threading
import traceback
from loop_anything.runtime.recovery import sqlite_busy
from loop_anything.runtime.scheduling import Scheduler
from loop_anything.runtime.store import Store


class ServiceHost:
    def __init__(self, engine, mailbox=None):
        self.engine = engine
        self.stop = threading.Event()
        self.schedulers = []
        self.threads = []
        self.mailbox = mailbox

    def tick(self):
        self.engine.work.tick()
        self.engine.executors.advance()
        for run in self.engine.store.scheduling_list():
            try:
                self.engine.tick(run['id'])
            except Exception as exc:
                if sqlite_busy(exc):
                    raise
                with self.engine.store.edit(run['id']) as current:
                    current['status'] = 'paused'
                    Store.log(current, 'engine_error', str(exc))
                traceback.print_exc()

    def start(self):
        callbacks = [('local', self.tick, .75)]
        if self.mailbox:
            self.engine.executors.root = self.mailbox.root
            callbacks.append(('executors', self.engine.executors.sync, .75))
            if hasattr(self.mailbox, 'tick_reads') and hasattr(self.mailbox, 'tick_writes'):
                callbacks.extend([
                    ('mailbox-read', self.mailbox.tick_reads, .25),
                    ('mailbox-write', self.mailbox.tick_writes, .5),
                ])
            else:
                callbacks.append(('mailbox', self.mailbox.tick, .5))
        for name, callback, interval in callbacks:
            def safe(fn=callback):
                try:
                    fn()
                except Exception as error:
                    traceback.print_exc()
                    if sqlite_busy(error):
                        from loop_anything.runtime.recovery_guardian import record
                        try:
                            record(self.engine.store.filename, 'sqlite_writer_busy')
                        except Exception:
                            traceback.print_exc()
            scheduler = Scheduler(self.stop, wake=getattr(self.engine, 'wakeup', None) if name == 'local' else None)
            scheduler.add(safe, interval)
            thread = threading.Thread(target=scheduler.run, name='loop-' + name, daemon=True)
            self.schedulers.append(scheduler)
            self.threads.append(thread)
            thread.start()
        return self

    def close(self):
        self.stop.set()
        if hasattr(self.engine, 'wake'):
            self.engine.wake()
        for thread in self.threads:
            thread.join(timeout=5)
        if self.mailbox and hasattr(self.mailbox, 'close'):
            self.mailbox.close()
        self.engine.close()

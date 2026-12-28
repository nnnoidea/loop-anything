"""Small due-time scheduler shared by the service and standalone local runtime."""
import threading
import time


class Scheduler:
    def __init__(self, stop=None, clock=time.monotonic, wake=None):
        self.stop=stop or threading.Event()
        self.clock=clock
        self.wake=wake
        self.jobs=[]

    def add(self, callback, interval, immediate=False):
        if interval<=0:raise ValueError('Schedule interval must be positive')
        self.jobs.append([callback,interval,self.clock()+(0 if immediate else interval)])

    def tick(self, force=False):
        for job in self.jobs:
            if self.stop.is_set():break
            if force or self.clock()>=job[2]:
                try:job[0]()
                finally:job[2]=self.clock()+job[1]

    def run(self):
        woken=False
        while not self.stop.is_set():
            self.tick(force=woken)
            woken=False
            delay=min((job[2]-self.clock() for job in self.jobs),default=1)
            wait_s=max(.01,min(delay,1))
            if self.wake is not None:
                if self.stop.is_set():break
                if self.wake.wait(wait_s):
                    self.wake.clear()
                    woken=True
            else:
                self.stop.wait(wait_s)

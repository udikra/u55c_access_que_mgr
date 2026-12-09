#!/usr/bin/env python3

# q55 : Alveo U55C board access queue manager , runs on the machine hosting the board
#
#   q55 server                                          run the queue manager (enics account , forever)
#   q55 prog   <bitstream> [-t <minutes>] [-pci]        queue a bitstream load request
#   q55 access <bitstream> [-t <minutes>] [-pci]        queue an access request for exclusive board access , loads the bitstream if needed
#                                                       -pci : bring the PCIe link up after the load , and give the
#                                                       user access to the card's PCIe devices
#   q55 use    <bitstream> [-pci]                       use the board now without reserving it : only when <bitstream> is
#                                                       already loaded and nobody holds , waits for or loads the board ;
#                                                       never loads , ends at once when anyone queues (q55 release when done)
#   q55 status                                          queue status
#   q55 release                                         end your turn : release your board access , end your bitstream
#                                                       allocation window , cancel your waiting access requests
#   q55 shutdown                                        graceful queue manager shutdown (enics account)
#
# Every client command returns at once. While a user holds the board access , they use the board
# from any terminal on the machine ; q55 status shows who holds it.
#
# See README.md

import os
import sys
import pwd
import json
import time
import shlex
import socket
import struct
import shutil
import argparse
import threading
import subprocess
from collections import deque
from datetime import datetime

#----------------------------------------------------------------------------------------

Q55_DIR    = os.environ.get('Q55_DIR','/tmp/q55')             # socket and bitstream spool
SOCK_PATH  = Q55_DIR + '/q55.sock'
SPOOL_DIR  = Q55_DIR + '/spool'
MGR_USER   = os.environ.get('Q55_MGR_USER','enics')           # clients only trust a manager run by this user
HERE       = os.path.dirname(os.path.abspath(__file__))
PROG_CMD   = os.environ.get('Q55_PROG_CMD', HERE + '/program.sh')   # called as : BIT [--pcie USER] , or : --pcie-grant USER
NEED_SUDO  = 'Q55_PROG_CMD' not in os.environ                 # program.sh needs the manager's sudo
STATE_FILE = os.path.expanduser(os.environ.get('Q55_STATE','~/.q55_state.json'))
LOG_FILE   = os.path.expanduser(os.environ.get('Q55_LOG','~/.q55.log'))
GRACE_SEC  = float(os.environ.get('Q55_GRACE_SEC','60'))      # time between the access end notice and its revocation
DEF_MIN    = 10                                               # default allocation minutes
LOAD_TIMEOUT_SEC = 900
SUDO_KEEPALIVE_SEC = 240
# Card watch : processes that use the card (PCIe functions , and the FT4232H USB device that carries the JTAG
# and the UARTs) without q55 access are logged , and their user gets a message on their terminal
WATCH_SEC  = float(os.environ.get('Q55_WATCH_SEC','10'))     # 0 : no card watch
CARD_PCI   = os.environ.get('Q55_CARD_PCI','0000:4e')         # the card's PCIe bus
CARD_USB   = os.environ.get('Q55_CARD_USB','0403:6011')       # the card's FT4232H (USB vendor:product)
CARD_USERS_CMD = os.environ.get('Q55_CARD_USERS_CMD',
                                ('sudo -n ' if NEED_SUDO else '') + 'python3 ' + HERE + '/card_users.py')
TTY_WRITE_CMD  = os.environ.get('Q55_TTY_WRITE_CMD',('sudo -n ' if NEED_SUDO else '') + 'tee -a')
VIOLATION_MSG = ('\r\n*** U55C card: %(user)s , your process %(pid)s (%(comm)s) uses the card without q55 access.\r\n'
                 '*** Access the card only using the q55 utility:\r\n'
                 '***    q55 status ; q55 access <bitstream> [-pci] ; ... ; q55 release      (help: q55 -h)\r\n'
                 '*** The card is held by %(holder)s now: using it without access can break their run\r\n'
                 '*** and can hang the PCIe link of the machine.\r\n')

#----------------------------------------------------------------------------------------

def log(msg) :
    line = datetime.now().strftime('%Y-%m-%d %H:%M:%S  ') + msg
    print(line, flush=True)
    try :
       with open(LOG_FILE,'a') as f : f.write(line + '\n')
    except OSError :
       pass

# The manager times everything with time.monotonic() , so that a system clock change (NTP , date)
# can't stretch or cut an allocation window ; the wall clock is used only to show times.

def mono_to_wall(t) :
    return t + time.time() - time.monotonic()

def wall_to_mono(t) :
    return t - time.time() + time.monotonic()

def hhmm(t) :
    # t is a time.monotonic() value
    return datetime.fromtimestamp(mono_to_wall(t)).strftime('%H:%M')

def dur(sec) :
    sec = max(0,int(sec))
    return '%d:%02d' % (sec//60, sec%60)

def send(conn, mtype, msg='', **kw) :
    # One JSON message per line ; a vanished client is ignored (its handler cleans up)
    try :
       conn.sendall((json.dumps(dict(type=mtype, msg=msg, **kw)) + '\n').encode())
    except OSError :
       pass

class Refused(Exception) :
    pass

#========================================================================================
# Queue manager
#========================================================================================

class Mgr :

   def __init__(self) :
      self.cv      = threading.Condition()
      self.active  = None    # loaded bitstream {path ver snap user t pcie loaded_at}
      self.loading = None    # load entry being programmed
      self.loads   = []      # pending loads {path ver snap user t pcie req_at}
      self.holder  = None    # access entry holding the board
      self.waiters = []      # pending access {user path t pcie req_at granted_at warned_at}
      self.events  = deque(maxlen=8)
      self.stopping = False
      self.done     = False
      self.seq      = 0
      self.started  = time.time()
      self.dev_owner = '?'     # who has the card's PCIe devices ('?' : unknown , set at the first sync)
      self.dev_busy  = False   # a grant or revoke runs
      self.warned    = {}      # pid -> user , card users without access already told
      self.restore_state()

   #-------------------------------------------------------------------------------------

   def event(self, msg) :
      log(msg)
      self.events.append(hhmm(time.monotonic()) + '  ' + msg)

   def window_left(self) :
      return self.active['loaded_at'] + self.active['t']*60 - time.monotonic() if self.active else 0

   def load_due(self) :
      # A pending load replaces the active bitstream once its allocation window is over ,
      # or at once when the user who loaded the active bitstream asks for it and nobody else holds
      # or waits for that bitstream
      if not self.loads :
         return False
      a = self.active
      if a is None or self.window_left() <= 0 :
         return True
      others = [w for w in self.waiters + [self.holder]
                if w and not w.get('unreserved') and self.fits(w) and w['user'] != a['user']]
      return self.loads[0]['user'] == a['user'] and not others

   def same_file(self, e, path, ver, pcie) :
      # Load e gives what is asked for : the same file , with the PCIe link up if that is asked for
      return e is not None and e['path'] == path and e['ver'] == ver and (e['pcie'] or not pcie)

   def fits(self, w) :
      # The active bitstream serves access request w : its file , with the PCIe link up if w asks for it
      a = self.active
      return a is not None and w['path'] == a['path'] and (a['pcie'] or not w['pcie'])

   def loading_msg(self) :
      return ('WAIT: %s is being loaded now (started %s , %s so far , a load usually takes 1-2 min). '
              'Run q55 status : you hold the board when your name is on the Access holder line.'
              % (self.loading['path'],hhmm(self.loading['started_at']),dur(time.monotonic() - self.loading['started_at'])))

   def switch_own(self, user, path, fd, pcie) :
      # q55 access to another bitstream (or a changed file , or -pci on a link-down load) while the caller holds
      # the board : the caller's own turn on the current bitstream ends now , instead of making the caller wait out
      # their own minimum before their load can start. Returns a note for the reply. Called with the lock held.
      h = self.holder
      if not h or h['user'] != user :
         return ''
      st = os.fstat(fd)
      if self.same_file(self.active,path,(st.st_size,st.st_mtime_ns),pcie) :
         return ''
      self.event('Access of %s ended after %s (%s asked for another bitstream)' % (user,dur(time.monotonic() - h['granted_at']),user))
      self.holder = None
      self.cv.notify_all()
      return 'Your board access on %s ended (you asked for another bitstream)\n' % h['path']

   #-------------------------------------------------------------------------------------

   def save_state(self) :
      try :
         # The state file keeps wall clock time , monotonic time is meaningless in another run
         a = self.active and dict(self.active, loaded_at=mono_to_wall(self.active['loaded_at']))
         with open(STATE_FILE,'w') as f : json.dump(a,f)
      except OSError as x :
         log('WARNING: cannot save state: %s' % x)

   def restore_state(self) :
      try :
         with open(STATE_FILE) as f : a = json.load(f)
      except (OSError,ValueError) :
         return
      if a :
         a['ver'] = tuple(a['ver'])
         a.setdefault('pcie',False)
         a['restored'] = True
         if not os.path.exists(a.get('snap') or '') : a['snap'] = None
         # A load time in the future means the clock was set back since , count from now
         a['loaded_at'] = wall_to_mono(min(a['loaded_at'],time.time()))
         self.active = a
         log('Restored from the previous run: %s (loaded by %s at %s) , not verified on the board'
             % (a['path'],a['user'],hhmm(a['loaded_at'])))

   def cleanup_spool(self) :
      used = set(e['snap'] for e in [self.active,self.loading] + self.loads if e and e['snap'])
      for f in os.listdir(SPOOL_DIR) :
         p = SPOOL_DIR + '/' + f
         if not f.endswith('.part') and p not in used :
            os.remove(p)

   #-------------------------------------------------------------------------------------
   # Load requests (q55 prog , and q55 access when the bitstream is not active or queued)

   def decide(self, user, path, ver, t, pcie, snap) :
      # Returns (message , need_snapshot). Called with the lock held.
      if self.stopping :
         raise Refused('the queue manager is shutting down')
      a = self.active
      if self.same_file(a,path,ver,pcie) :
         w = self.window_left()
         return ('ACTIVE: %s is loaded (by %s at %s%s , %s)' % (path,a['user'],hhmm(a['loaded_at']),
                 ' , PCIe link up' if a['pcie'] else '',
                 'allocation window %s left' % dur(w) if w > 0 else 'allocation window over'), False)
      if self.same_file(self.loading,path,ver,pcie) :
         return ('LOADING: %s is being loaded now' % path, False)
      for i,e in enumerate(self.loads) :
         if e['path'] == path :
            up = ' , the PCIe link will be brought up' if pcie and not e['pcie'] else ''
            if e['ver'] == ver :
               e['pcie'] = e['pcie'] or pcie
               return ('PENDING: %s is already in the load queue at position %d%s' % (path,i+1,up), False)
            if snap is None : return (None, True)
            e['ver'], e['snap'], e['pcie'] = ver, snap, e['pcie'] or pcie
            return ('PENDING: %s is in the load queue at position %d , updated to the newer file%s' % (path,i+1,up), False)
      if snap is None : return (None, True)
      changed = ''
      if a and a['path'] == path :
         changed = ' (changed since it was loaded)' if a['ver'] != ver else ' (reload with the PCIe link up)'
      self.loads.append(dict(path=path, ver=ver, snap=snap, user=user, t=t, pcie=pcie, req_at=time.monotonic()))
      self.event('%s queued a load of %s%s%s' % (user,path,' -pci' if pcie else '',changed))
      self.cv.notify_all()
      pos = len(self.loads)
      if self.loading is None and self.holder is None and pos == 1 and self.load_due() :
         return ('QUEUED: %s%s , loading starts now' % (path,changed), False)
      return ('BUSY: the board is allocated , your load of %s%s is queued at position %d\n\n%s'
              % (path,changed,pos,self.status_text()), False)

   def request_load(self, user, path, fd, t, pcie) :
      st = os.fstat(fd)
      ver = (st.st_size, st.st_mtime_ns)
      with self.cv :
         msg, need = self.decide(user,path,ver,t,pcie,None)
         if not need :
            return msg
         self.seq += 1
         snap = '%s/%d_%s' % (SPOOL_DIR,self.seq,os.path.basename(path))
      # Copy the bitstream into the spool (the manager can't read user files by path)
      with os.fdopen(os.dup(fd),'rb') as src, open(snap + '.part','wb') as dst :
         src.seek(0)
         shutil.copyfileobj(src,dst,1<<20)
      os.rename(snap + '.part',snap)
      with self.cv :
         msg, need = self.decide(user,path,ver,t,pcie,snap)
         self.cleanup_spool()  # drops the copy if someone else queued the same file meanwhile
      return msg

   #-------------------------------------------------------------------------------------

   def run_prog(self, args) :
      # Runs the load command (program.sh) , returns (ok , output)
      try :
         if NEED_SUDO and subprocess.call(['sudo','-n','true'],stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) != 0 :
            return False, 'the queue manager sudo credential expired , the manager must be restarted'
         p = subprocess.run(shlex.split(PROG_CMD) + args,stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=LOAD_TIMEOUT_SEC)
         return p.returncode == 0, p.stdout
      except Exception as x :
         return False, str(x)

   def run_load(self, e) :
      log('Loading %s (requested by %s%s) ...' % (e['path'],e['user'],' , PCIe link up after the load' if e['pcie'] else ''))
      ok, out = self.run_prog([e['snap']] + (['--pcie',e['user']] if e['pcie'] else []))
      with self.cv :
         self.loading = None
         if ok :
            if e['pcie'] :
               log('Load output (PCIe):\n' + '\n'.join(l for l in out.splitlines() if l.startswith('PCIe:')))
            self.active = dict(e, loaded_at=time.monotonic())
            self.dev_owner = e['user'] if e['pcie'] else None
            self.save_state()
            self.event('Loaded %s (requested by %s , allocation %g min%s)' % (e['path'],e['user'],e['t'],
                       ' , PCIe link up , PCIe devices given to %s' % e['user'] if e['pcie'] else ''))
         else :
            log('Load output:\n' + out.rstrip())
            self.event('LOAD FAILED: %s (requested by %s%s)' % (e['path'],e['user'],
                       ' , -pci : the bitstream or the PCIe link bring-up failed' if e['pcie'] else ''))
            # The board state is unknown after a failed load
            self.active = None
            self.dev_owner = None
            self.save_state()
            for w in [w for w in self.waiters if w['path'] == e['path']] :
               self.event('Access request of %s dropped , its bitstream failed to load' % w['user'])
               self.waiters.remove(w)
         self.cleanup_spool()
         self.cv.notify_all()

   #-------------------------------------------------------------------------------------
   # The card's PCIe devices (BAR files , /dev/xdma*) belong to the access holder , else to the user who
   # loaded the active bitstream while its allocation window runs , else to nobody (root only)

   def dev_target(self) :
      if self.holder :
         return self.holder['user']
      if self.active and self.window_left() > 0 :
         return self.active['user']
      return None

   def sync_devices(self) :
      # Called with the lock held , after every tick. Starts a grant or a revoke when the owner changes.
      a = self.active
      if self.loading or self.dev_busy or self.stopping or not a or not a['pcie'] :
         return
      tgt = self.dev_target()
      if tgt == self.dev_owner :
         return
      self.dev_busy = True
      threading.Thread(target=self.set_devices,args=(tgt,),daemon=True).start()

   def set_devices(self, tgt) :
      ok, out = self.run_prog(['--pcie-grant',tgt] if tgt else ['--pcie-revoke'])
      with self.cv :
         self.dev_busy = False
         self.dev_owner = tgt          # (also after a failure: no retry every second , the event says it)
         if ok :
            self.event('PCIe devices given to %s' % tgt if tgt else 'PCIe devices back to root only (nobody holds the card)')
         else :
            log('PCIe %s output:\n' % ('grant' if tgt else 'revoke') + out.rstrip())
            self.event('PCIe device permissions %s FAILED' % ('for ' + tgt if tgt else 'revoke'))
         self.cv.notify_all()

   #-------------------------------------------------------------------------------------
   # Card watch : who uses the card without q55 access

   def card_dirs(self) :
      dirs = []
      bus = '/sys/bus/pci/devices'
      for d in sorted(os.listdir(bus)) if os.path.isdir(bus) else [] :
         if d.startswith(CARD_PCI + ':') :
            try :
               with open('%s/%s/vendor' % (bus,d)) as f :
                  if f.read().strip() == '0x10ee' : dirs.append('%s/%s' % (bus,d))
            except OSError :
               pass
      usb = '/sys/bus/usb/devices'
      for d in sorted(os.listdir(usb)) if os.path.isdir(usb) else [] :
         try :
            with open('%s/%s/idVendor' % (usb,d)) as f : v = f.read().strip()
            with open('%s/%s/idProduct' % (usb,d)) as f : p = f.read().strip()
         except OSError :
            continue
         if '%s:%s' % (v,p) == CARD_USB :
            dirs.append('%s/%s' % (usb,d))
      return dirs

   def allowed_users(self) :
      # The holder , and the loader while the allocation window runs (q55 prog)
      u = set()
      if self.holder : u.add(self.holder['user'])
      if self.active and self.window_left() > 0 : u.add(self.active['user'])
      return u

   def check_card_users(self, lines) :
      # lines : "pid user command" (card_users.py) , taken while nobody loads. Returns the new violations
      # [(pid , user , comm)] and tells their users. Called with the lock held.
      allowed = self.allowed_users()
      new, seen = [], set()
      for l in lines :
         p = l.split(None,2)
         if len(p) < 2 or not p[0].isdigit() :
            continue
         pid, user, comm = p[0], p[1], p[2] if len(p) > 2 else '?'
         try :
            if pwd.getpwnam(user).pw_uid < 1000 :      # root and system services (udev , ModemManager , ...)
               continue
         except KeyError :
            pass
         if user in allowed :
            continue
         seen.add(pid)
         if self.warned.get(pid) == user :
            continue
         self.warned[pid] = user
         new.append((pid,user,comm))
         self.event('WARNING: %s uses the card without q55 access (pid %s %s) , told to use q55' % (user,pid,comm))
      for pid in [p for p in self.warned if p not in seen] :
         del self.warned[pid]                          # (closed the card , or got access : tell again next time)
      h = self.holder['user'] if self.holder else 'nobody'
      for pid, user, comm in new :
         threading.Thread(target=self.tell,args=(pid,user,VIOLATION_MSG % dict(user=user,pid=pid,comm=comm,holder=h)),
                          daemon=True).start()
      return new

   def ttys(self, pid, user) :
      # The terminal of the process , else the terminals the user is logged in on
      try :
         with open('/proc/%s/stat' % pid) as f :
            nr = int(f.read().rsplit(')',1)[1].split()[4])
         if nr :
            major, minor = (nr >> 8) & 0xfff, (nr & 0xff) | ((nr >> 12) & 0xfff00)
            if 136 <= major <= 143 :
               return ['/dev/pts/%d' % ((major - 136)*256 + minor)]
      except (OSError,ValueError,IndexError) :
         pass
      try :
         out = subprocess.run(['who'],capture_output=True,text=True,timeout=10).stdout
      except Exception :
         return []
      return sorted(set('/dev/' + l.split()[1] for l in out.splitlines() if l.split()[:1] == [user] and len(l.split()) > 1))

   def tell(self, pid, user, msg) :
      for t in self.ttys(pid,user) :
         try :
            subprocess.run(shlex.split(TTY_WRITE_CMD) + [t],input=msg,text=True,stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,timeout=10)
         except Exception :
            pass

   def watcher(self) :
      while not self.done :
         time.sleep(WATCH_SEC)
         with self.cv :
            if self.loading or self.dev_busy or self.stopping :
               continue
         dirs = self.card_dirs()
         if not dirs :
            continue
         try :
            p = subprocess.run(shlex.split(CARD_USERS_CMD) + dirs,stdin=subprocess.DEVNULL,capture_output=True,
                               text=True,timeout=60)
         except Exception as x :
            log('card watch: %s' % x)
            continue
         with self.cv :
            if not (self.loading or self.dev_busy) :     # (a load or grant started meanwhile: skip this round)
               self.check_card_users(p.stdout.splitlines())

   #-------------------------------------------------------------------------------------
   # Scheduler , called every second and on every queue change , with the lock held

   def tick(self) :
      now = time.monotonic()
      h = self.holder
      if h and h.get('unreserved') and (self.stopping or self.loads or self.waiters or self.loading) :
         # q55 use : the board was free , and it is not reserved , so anyone who queues gets it.
         # The next load (program.sh) waits until the card is closed before it removes the PCIe functions.
         self.event('Unreserved use of %s ended after %s (%s)' % (h['user'],dur(now - h['granted_at']),
                    'the queue manager is shutting down' if self.stopping else 'another user queued'))
         self.holder = h = None
      if h :
         a = self.active
         contention = self.load_due() or any(self.fits(w) for w in self.waiters)
         due = self.stopping or (contention and now >= h['granted_at'] + h['t']*60)
         if not due :
            if h['warned_at'] is not None :
               h['warned_at'] = None
               self.event('Nobody waits any more , access of %s continues' % h['user'])
         elif h['warned_at'] is None :
            h['warned_at'] = now
            why = 'the queue manager is shutting down' if self.stopping else 'other users are waiting'
            self.event('Access of %s ends in %d seconds (%s)' % (h['user'],GRACE_SEC,why))
         elif now >= h['warned_at'] + GRACE_SEC :
            self.event('Access of %s ended after %s' % (h['user'],dur(now - h['granted_at'])))
            self.holder = None

      if self.stopping :
         if self.waiters :
            log('Shutdown , dropped %d waiting access request(s)' % len(self.waiters))
         self.waiters = []
         if self.holder is None and self.loading is None :
            self.done = True
         return

      if self.holder or self.loading :
         return

      if self.load_due() :
         # Users waiting for the outgoing bitstream are queued behind the pending loads
         a = self.active
         if a and any(self.fits(w) for w in self.waiters) and not any(e['path'] == a['path'] for e in self.loads) :
            if a['snap'] :
               self.loads.append(dict(a, req_at=now))
            else :
               for w in [w for w in self.waiters if self.fits(w)] :
                  self.event('Access request of %s dropped , %s is no longer available to reload' % (w['user'],a['path']))
                  self.waiters.remove(w)
         self.loading = self.loads.pop(0)
         self.loading['started_at'] = now
         self.event('Loading %s (requested by %s)' % (self.loading['path'],self.loading['user']))
         threading.Thread(target=self.run_load,args=(self.loading,),daemon=True).start()
         return

      for w in self.waiters :
         if self.fits(w) :
            self.waiters.remove(w)
            w['granted_at'], w['warned_at'] = now, None
            self.holder = w
            self.event('Access granted to %s (%s , minimum %g min)' % (w['user'],w['path'],w['t']))
            break

   def scheduler(self) :
      with self.cv :
         while not self.done :
            self.tick()
            self.sync_devices()
            self.cv.wait(1.0)

   #-------------------------------------------------------------------------------------

   def release(self, user, admin) :
      # q55 release : the caller's turn is over. Ends the caller's board access at once (the manager
      # user ends anyone's) , cancels the caller's waiting access requests , and ends the allocation
      # window of the bitstream the caller loaded , unless other users wait for it. Called with the lock held.
      done = []
      h = self.holder
      if h and (h['user'] == user or admin) :
         self.event('Access of %s released by %s after %s' % (h['user'],user,dur(time.monotonic() - h['granted_at'])))
         self.holder = None
         done.append('released the board access of %s' % h['user'])
      mine = [w for w in self.waiters if w['user'] == user]
      for w in mine :
         self.waiters.remove(w)
      a = self.active
      if a and (a['user'] == user or admin) and self.window_left() > 0 and \
         not any(self.fits(w) and w['user'] != a['user'] for w in self.waiters) :
         a['t'] = (time.monotonic() - a['loaded_at'])/60   # shorten the window to now , keep the load time
         self.save_state()
         self.event('Allocation window of %s ended by %s' % (a['path'],user))
         done.append('ended the allocation window of %s (it stays loaded until another load is requested)' % a['path'])
      if mine :
         log('%s cancelled %d waiting access request(s)' % (user,len(mine)))
         done.append('cancelled %d waiting access request(s)' % len(mine))
      if not done :
         raise Refused('you hold no board access and have no waiting access requests')
      self.cv.notify_all()
      return 'q55 release: ' + ' , '.join(done)

   def status_text(self) :
      now = time.monotonic()
      L = ['U55C queue manager on %s , run by %s since %s' % (socket.gethostname(),pwd.getpwuid(os.getuid()).pw_name,
           datetime.fromtimestamp(self.started).strftime('%Y-%m-%d %H:%M'))]
      if self.stopping :
         L.append('SHUTTING DOWN')
      a = self.active
      if a :
         w = self.window_left()
         L.append('Active bitstream : %s%s%s' % (a['path'],' (PCIe link up)' if a['pcie'] else '',
                  ' , being replaced by the load below' if self.loading else ''))
         L.append('                   loaded by %s at %s , %s%s' % (a['user'],hhmm(a['loaded_at']),
                  'allocation window %s left' % dur(w) if w > 0 else 'allocation window over , stays loaded until another load is requested',
                  ' (restored from the previous manager run)' if a.get('restored') else ''))
      else :
         L.append('Active bitstream : none (or unknown)')
      if self.loading :
         e = self.loading
         L.append('Loading now      : %s (requested by %s%s)' % (e['path'],e['user'],' , -pci' if e['pcie'] else ''))
         L.append('                   started %s , %s so far (a load usually takes 1-2 min) , WAIT until it is the '
                  'Active bitstream' % (hhmm(e['started_at']),dur(now - e['started_at'])))
      h = self.holder
      if h and h.get('unreserved') :
         L.append('Access holder    : %s , since %s , unreserved (q55 use , ends when anyone queues)' % (h['user'],hhmm(h['granted_at'])))
      elif h :
         s = 'Access holder    : %s , since %s , minimum %g min' % (h['user'],hhmm(h['granted_at']),h['t'])
         if h['warned_at'] is not None :
            s += ' , revoked in %s' % dur(h['warned_at'] + GRACE_SEC - now)
         L.append(s)
      else :
         L.append('Access holder    : none')
      if a and a['pcie'] and self.dev_owner != '?' :
         L.append('PCIe devices     : %s' % (self.dev_owner or 'root only (nobody holds the card)'))
      L.append('Access queue     : %s' % ('empty' if not self.waiters else ''))
      for i,w in enumerate(self.waiters) :
         L.append('   %d. %-10s %g min  waiting %s  %s%s' % (i+1,w['user'],w['t'],dur(now - w['req_at']),w['path'],
                  '  -pci' if w['pcie'] else ''))
      L.append('Load queue       : %s' % ('empty' if not self.loads else ''))
      for i,e in enumerate(self.loads) :
         L.append('   %d. %-10s %g min  waiting %s  %s%s' % (i+1,e['user'],e['t'],dur(now - e['req_at']),e['path'],
                  '  -pci' if e['pcie'] else ''))
      if self.events :
         L.append('Recent events    :')
         L += ['   ' + e for e in self.events]
      return '\n'.join(L)

   #-------------------------------------------------------------------------------------
   # Client connections

   def handle(self, conn) :
      try :
         pid, uid, gid = struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize('3i')))
         try :
            user = pwd.getpwuid(uid).pw_name
         except KeyError :
            user = str(uid)
         data, fds, _, _ = socket.recv_fds(conn,65536,1)
         try :
            req = json.loads(data.decode())
            cmd = req['cmd']
            if cmd == 'status' :
               with self.cv :
                  send(conn,'end',self.status_text())
            elif cmd == 'shutdown' :
               if uid not in (0,os.getuid()) :
                  raise Refused('only %s can shut down the queue manager' % pwd.getpwuid(os.getuid()).pw_name)
               with self.cv :
                  self.stopping = True
                  self.event('Shutdown requested by %s' % user)
                  self.cv.notify_all()
               send(conn,'end','the queue manager is shutting down (after the current load and board access)')
            elif cmd == 'release' :
               with self.cv :
                  msg = self.release(user,uid in (0,os.getuid()))
               send(conn,'end',msg)
            elif cmd == 'use' :
               if len(fds) != 1 :
                  raise Refused('no bitstream file received')
               with self.cv :
                  msg = self.use(user,req['path'],fds[0],bool(req.get('pcie')))
               send(conn,'end',msg)
            elif cmd in ('prog','access') :
               if len(fds) != 1 :
                  raise Refused('no bitstream file received')
               pcie = bool(req.get('pcie'))
               switched = ''
               if cmd == 'access' :
                  with self.cv :
                     switched = self.switch_own(user,req['path'],fds[0],pcie)
               msg = switched + self.request_load(user,req['path'],fds[0],float(req['t']),pcie)
               if cmd == 'access' :
                  with self.cv :
                     msg = self.access(user,req['path'],float(req['t']),pcie,msg)
               send(conn,'end',msg)
            else :
               raise Refused('unknown command %s' % cmd)
         except Refused as x :
            send(conn,'error',str(x))
         finally :
            for fd in fds : os.close(fd)
      except Exception as x :
         log('ERROR: client request failed: %r' % x)
         send(conn,'error','queue manager internal error: %r' % x)
      finally :
         conn.close()

   def use(self, user, path, fd, pcie) :
      # q55 use : the board now , without reserving it. Granted only when the board is plainly free :
      # <path> is the active bitstream (with the PCIe link up if -pci) , and nobody holds , waits for or
      # loads the board. Never loads and never queues. The use ends at once when anyone queues (tick).
      # Called with the lock held.
      if self.stopping :
         raise Refused('the queue manager is shutting down')
      st = os.fstat(fd)
      ver = (st.st_size, st.st_mtime_ns)
      h = self.holder
      if h and h['user'] == user and h.get('unreserved') and h['path'] == path :
         return 'You already use the board without a reservation (since %s)' % hhmm(h['granted_at'])
      a = self.active
      why = None
      if not self.same_file(a,path,ver,pcie) :
         why = '%s is not the active bitstream%s , and q55 use never loads' % (path,' with the PCIe link up' if pcie else '')
      elif h :
         why = '%s holds the board' % h['user']
      elif self.loading or self.loads :
         why = 'a bitstream load is queued or running'
      elif self.waiters :
         why = '%d user(s) wait for the board' % len(self.waiters)
      if why :
         raise Refused('NOT GRANTED: %s. Nothing was queued.\n\n%s' % (why,self.status_text()))
      now = time.monotonic()
      self.holder = dict(user=user, path=path, t=0, pcie=pcie, req_at=now, granted_at=now, warned_at=None, unreserved=True)
      self.event('Unreserved use granted to %s (%s)' % (user,path))
      self.cv.notify_all()
      return ('GRANTED (unreserved): use the board now. Your use ends at once , with no notice , when anyone queues '
              'an access or a load : watch q55 status , stop and close the card when you are no longer the holder , '
              'and run q55 release when you are done.')

   def access(self, user, path, t, pcie, load_msg) :
      # Queues an access request in the manager , the client doesn't wait for it. Called with the lock held.
      if self.stopping :
         raise Refused('the queue manager is shutting down')
      h = self.holder
      if h and h['user'] == user and h['path'] == path and self.fits(dict(h, pcie=pcie)) :
         # A leftover access of the caller on this bitstream : it serves this request as it is (no release and
         # re-access). An unreserved q55 use becomes a reservation of t minutes from now.
         if h.get('unreserved') :
            h.pop('unreserved')
            h['t'], h['granted_at'] = t, time.monotonic()
            self.event('Unreserved use of %s became an access (%s , minimum %g min)' % (user,path,t))
         end = ' , it ends in %s (other users wait)' % dur(h['warned_at'] + GRACE_SEC - time.monotonic()) \
               if h['warned_at'] is not None else ''
         return ('%s\nGRANTED: you already hold the board access on this bitstream (since %s%s). Use the board , '
                 'and run q55 release when you are done.' % (load_msg,hhmm(h['granted_at']),end))
      for i,w in enumerate(self.waiters) :
         if w['user'] == user and w['path'] == path :
            w['pcie'] = w['pcie'] or pcie
            return '%s\nYour access request is already queued , at position %d in the access queue' % (load_msg,i+1)
      w = dict(user=user, path=path, t=t, pcie=pcie, req_at=time.monotonic(), granted_at=None, warned_at=None)
      self.waiters.append(w)
      log('%s waits for access (%s , %g min)' % (user,path,t))
      self.tick()   # grants the access now if the board is free
      self.cv.notify_all()
      if self.holder is w :
         return ('%s\nGRANTED: you hold the board access now , for at least %g min. Use the board from any terminal '
                 'on this machine , and run q55 release when you are done.' % (load_msg,t))
      msg = ('%s\nQUEUED: your access request is at position %d in the access queue. '
             'Run q55 status to see when you hold the board access.' % (load_msg,self.waiters.index(w)+1))
      if self.loading and self.loading['path'] == path :
         msg += '\n' + self.loading_msg()
      elif any(e['path'] == path for e in self.loads) :
         msg += ('\nWAIT: %s is in the load queue , it loads when the board is free (a load takes 1-2 min). '
                 'Run q55 status to follow it.' % path)
      return msg

#========================================================================================
# Server
#========================================================================================

def sudo_keepalive() :
   while True :
      time.sleep(SUDO_KEEPALIVE_SEC)
      if subprocess.call(['sudo','-n','-v'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) != 0 :
         log('WARNING: sudo credential refresh failed , bitstream loads will fail')

def server() :
   me = pwd.getpwuid(os.getuid()).pw_name
   if me != MGR_USER :
      sys.exit('q55: the queue manager must run as %s (or set Q55_MGR_USER for every user)' % MGR_USER)
   os.makedirs(Q55_DIR,exist_ok=True)
   st = os.lstat(Q55_DIR)
   if st.st_uid != os.getuid() or not os.path.isdir(Q55_DIR) or os.path.islink(Q55_DIR) :
      sys.exit('q55: %s is not a directory owned by %s' % (Q55_DIR,me))
   os.chmod(Q55_DIR,0o755)
   os.makedirs(SPOOL_DIR,exist_ok=True)
   os.chmod(SPOOL_DIR,0o700)
   if os.path.exists(SOCK_PATH) :
      try :
         s = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
         s.connect(SOCK_PATH)
         sys.exit('q55: a queue manager is already running')
      except OSError :
         os.remove(SOCK_PATH)
   if NEED_SUDO :
      print('The queue manager loads bitstreams with sudo , enter the %s password if asked' % me)
      if subprocess.call(['sudo','-v']) != 0 :
         sys.exit('q55: sudo failed')
      threading.Thread(target=sudo_keepalive,daemon=True).start()

   mgr = Mgr()
   for f in os.listdir(SPOOL_DIR) :          # leftovers of a previous run
      p = SPOOL_DIR + '/' + f
      if not (mgr.active and mgr.active['snap'] == p) : os.remove(p)

   srv = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
   srv.bind(SOCK_PATH)
   os.chmod(SOCK_PATH,0o666)
   srv.listen(16)
   srv.settimeout(1.0)
   threading.Thread(target=mgr.scheduler,daemon=True).start()
   if WATCH_SEC > 0 :
      threading.Thread(target=mgr.watcher,daemon=True).start()
   log('U55C queue manager started (pid %d , socket %s , load command %s)' % (os.getpid(),SOCK_PATH,PROG_CMD))

   while not mgr.done :
      try :
         conn, _ = srv.accept()
         conn.settimeout(None)
         threading.Thread(target=mgr.handle,args=(conn,),daemon=True).start()
      except socket.timeout :
         pass
      except KeyboardInterrupt :
         with mgr.cv :
            if mgr.stopping :
               log('Second Ctrl-C , exiting now')
               break
            mgr.stopping = True
            mgr.event('Shutdown requested (Ctrl-C) , Ctrl-C again to exit now')
            mgr.cv.notify_all()
   srv.close()
   os.remove(SOCK_PATH)
   log('U55C queue manager stopped')

#========================================================================================
# Client
#========================================================================================

def connect() :
   try :
      owner = pwd.getpwuid(os.stat(Q55_DIR).st_uid).pw_name
      if owner != MGR_USER :
         sys.exit('q55: %s is owned by %s , not by the queue manager user %s' % (Q55_DIR,owner,MGR_USER))
      s = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
      s.connect(SOCK_PATH)
      return s
   except (OSError,KeyError) :
      sys.exit('q55: the U55C queue manager is not running (ask the %s account to run: q55 server)' % MGR_USER)

def request(req, bit=None) :
   s = connect()
   fds = []
   if bit is not None :
      if not os.path.isfile(bit) :
         sys.exit('q55: bitstream %s not found' % bit)
      req['path'] = os.path.realpath(bit)
      fds = [os.open(bit,os.O_RDONLY)]
   socket.send_fds(s,[(json.dumps(req) + '\n').encode()],fds)
   for fd in fds : os.close(fd)
   return s, (json.loads(line) for line in s.makefile('r',encoding='utf-8'))

def simple_cmd(req, bit=None) :
   s, msgs = request(req,bit)
   for m in msgs :
      print(m['msg'])
      sys.exit(1 if m['type'] == 'error' else 0)
   sys.exit('q55: no answer from the queue manager')

#========================================================================================

def main() :
   # The manager commands are listed in the help only for the manager user (and root)
   mgr = os.getuid() == 0 or pwd.getpwuid(os.getuid()).pw_name == MGR_USER
   ops = ['prog','access','use','status','release'] + (['server','shutdown'] if mgr else [])
   ap = argparse.ArgumentParser(prog='q55',description='Alveo U55C board access queue manager')
   sub = ap.add_subparsers(dest='op',required=True,metavar='{%s}' % ','.join(ops))
   def mgr_help(hlp) :
      return dict(help=hlp) if mgr else {}   # add_parser without help= is not listed
   for op,hlp in (('prog','queue a bitstream load request'),
                  ('access','queue an access request for exclusive board access , loads the bitstream if needed')) :
      # The options are in the q55 -h listing too , not only in q55 <op> -h
      p = sub.add_parser(op,help='<bitstream> [-t <minutes>] [-pci] : %s' % hlp)
      p.add_argument('bitstream')
      p.add_argument('-t',metavar='<minutes>',type=float,default=DEF_MIN,
                     help='allocation time once loaded / granted (default %d min)' % DEF_MIN)
      p.add_argument('-pci',action='store_true',
                     help='for bitstreams with a PCIe core : bring the PCIe link up after the load and give you '
                          'access to the card\'s PCIe devices (BAR files and /dev/xdma*)')
   p = sub.add_parser('use',help='<bitstream> [-pci] : use the board now without reserving it , only when <bitstream> is '
                                 'already loaded and nobody holds , waits for or loads the board ; never loads , ends '
                                 'at once when anyone queues')
   p.add_argument('bitstream')
   p.add_argument('-pci',action='store_true',help='the bitstream must be active with the PCIe link up')
   sub.add_parser('status',help='queue status')
   sub.add_parser('release',help='end your turn now (even before -t is over) : release your board access , '
                                 'end the allocation window of your bitstream and cancel your waiting access requests')
   sub.add_parser('server',**mgr_help('run the queue manager (%s account)' % MGR_USER))
   sub.add_parser('shutdown',**mgr_help('graceful queue manager shutdown (%s account)' % MGR_USER))
   args = ap.parse_args()

   if args.op in ('prog','access') and args.t <= 0 :
      ap.error('-t must be positive')

   if args.op == 'server'     : server()
   elif args.op in ('prog','access') : simple_cmd({'cmd':args.op,'t':args.t,'pcie':args.pci},args.bitstream)
   elif args.op == 'use' : simple_cmd({'cmd':'use','pcie':args.pci},args.bitstream)
   else : simple_cmd({'cmd':args.op})

if __name__ == '__main__' :
   main()

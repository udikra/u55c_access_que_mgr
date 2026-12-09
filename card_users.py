#!/usr/bin/env python3
# Lists the processes that have the U55C open , run by program.sh (as root) before it removes the
# card's PCIe functions.
#
#   card_users.py /sys/bus/pci/devices/0000:4e:00.0 /sys/bus/pci/devices/0000:4e:00.1
#   card_users.py --nodes DIR ...     prints the device nodes of these sysfs dirs instead (program.sh --pcie-revoke)
#
# q55 also runs it on the FT4232H USB device (JTAG + UART) to find card users without q55 access.
#
# Prints one line per process : "pid user command". Nothing printed : nobody has the card open.
#
# "Open" means an open file of one of the card's character devices (the XRT render node
# /dev/dri/renderD* , /dev/xfpga/* , /dev/xdma* , ... : every device node whose sysfs entry is under
# the card's PCIe functions) , or a memory map of one of them or of the BAR files (resourceN).
#
# Why : on 2026-12-05 a load removed 0000:4e:00.1 while a process still had it open ; the xocl driver
# crashed in its remove (kds_del_cu) and the card was down for every user. A PCIe function must not
# be removed while anyone has it open.

import os
import pwd
import stat
import sys


def card_files(devdirs) :
   # (character device numbers , paths) that belong to the card's PCIe functions
   rdevs, paths = set(), set()
   for d in devdirs :
      top = os.path.realpath(d)
      for root, dirs, files in os.walk(top) :        # os.walk does not follow symlinks (driver , subsystem , ...)
         if 'dev' in files :
            try :
               with open(os.path.join(root,'dev')) as f :
                  maj, mn = f.read().strip().split(':')
               rdevs.add(os.makedev(int(maj),int(mn)))
            except (OSError,ValueError) :
               pass
         if root == top :
            paths.update(os.path.join(top,f) for f in files if f.startswith('resource'))
   return rdevs, paths


def dev_nodes(rdevs, dev_root='/dev') :
   # The /dev paths of these character devices (for memory maps , which show the path)
   found = set()
   for root, dirs, files in os.walk(dev_root) :
      for f in files :
         p = os.path.join(root,f)
         try :
            st = os.lstat(p)
         except OSError :
            continue
         if stat.S_ISCHR(st.st_mode) and st.st_rdev in rdevs :
            found.add(p)
   return found


def users(devdirs, proc='/proc', dev_root='/dev') :
   rdevs, paths = card_files(devdirs)
   paths |= dev_nodes(rdevs,dev_root)
   me = str(os.getpid())
   out = []
   for pid in sorted((p for p in os.listdir(proc) if p.isdigit()),key=int) :
      if pid == me :
         continue
      base = os.path.join(proc,pid)
      hit = False
      try :
         for fd in os.listdir(base + '/fd') :
            try :
               st = os.stat(os.path.join(base,'fd',fd))
            except OSError :
               continue
            if stat.S_ISCHR(st.st_mode) and st.st_rdev in rdevs :
               hit = True
               break
      except OSError :
         pass
      if not hit :
         try :
            with open(base + '/maps') as f :
               for line in f :
                  parts = line.split(None,5)
                  if len(parts) == 6 and parts[5].strip() in paths :
                     hit = True
                     break
         except OSError :
            pass
      if hit :
         try :
            user = pwd.getpwuid(os.stat(base).st_uid).pw_name
         except (OSError,KeyError) :
            user = '?'
         try :
            with open(base + '/comm') as f : comm = f.read().strip()
         except OSError :
            comm = '?'
         out.append('%s %s %s' % (pid,user,comm))
   return out


if __name__ == '__main__' :
   if sys.argv[1:2] == ['--nodes'] :
      # the card's device nodes (/dev paths) , for program.sh --pcie-revoke
      for p in sorted(dev_nodes(card_files(sys.argv[2:])[0])) :
         print(p)
   else :
      for line in users(sys.argv[1:]) :
         print(line)

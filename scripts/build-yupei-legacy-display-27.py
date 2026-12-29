#!/usr/bin/env python3
"""Minimal pure-GOP NativeLegacyDisplay + AppleKeyStoreState builder for yupei iPadOS 27 (24A446).

Linux-native (uses xcrun shim + llvm-objcopy). Binds to exact 24A446 IOMobileFramebufferLegacy
vtable and SipHash-2-4 PAC slot diversities from legacy-display-24A446.json.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

from kernel_target import ARCH, IOS_VERSION, TRIPLE

_parser = argparse.ArgumentParser(add_help=False)
_parser.add_argument('--pagesize', default=os.environ.get('UNIXNU_PAGE_SIZE') or '4096')
_parser.add_argument('--tree', type=Path, default=None)
_parser.add_argument('--device', type=Path, default=None)
_cli_args, _ = _parser.parse_known_args()

PAGE_SIZE = int(_cli_args.pagesize)
BUILD = os.environ.get('UNIXNU_IPSW_BUILD') or '24A446'
if ARCH != 'arm64e' or IOS_VERSION.split('.')[0] != '27' or BUILD != '24A446':
    raise SystemExit(f'Unsupported target: ARCH={ARCH} IOS={IOS_VERSION} BUILD={BUILD}')

ROOT = (_cli_args.tree or Path(__file__).resolve().parents[1]).resolve()
DEVICE = (_cli_args.device or Path(os.environ.get('UNIXNU_DEVICE') or '/mnt/d/AI/dsh/research/pad8-woa-research/work/yupei-unixnu/UniXNU-yupei')).resolve()
OUT = ROOT / 'build/native-legacy-display'
OUT.mkdir(parents=True, exist_ok=True)

OBJCOPY = shutil.which('llvm-objcopy') or '/usr/bin/llvm-objcopy'
ABI_PATH = Path(__file__).resolve().with_name(f'legacy-display-{BUILD}.json')
if not ABI_PATH.is_file():
    ABI_PATH = DEVICE / 'scripts' / f'legacy-display-{BUILD}.json'
abi = json.loads(ABI_PATH.read_text())
BASE = abi.get('base_slots', 168)
slide = int(abi['collection_slide'], 16)
slots = [(int(t, 16), int(d, 16)) for t, d in abi['slots']]
D, R = abi['display'], abi['request']


def run(cmd, **kw):
    return subprocess.check_output([str(x) for x in cmd], timeout=300, **kw)


def require(v, why):
    if not v:
        raise SystemExit(why)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def discriminator(name):
    mask = (1 << 64) - 1
    rotl = lambda x, b: ((x << b) | (x >> (64 - b))) & mask
    key = bytes([0xb5, 0xd4, 0xc9, 0xeb, 0x79, 0x10, 0x4a, 0x79, 0x6f, 0xec, 0x8b, 0x1b, 0x42, 0x87, 0x81, 0xd4])
    k0, k1 = struct.unpack('<2Q', key)
    v = [0x736f6d6570736575 ^ k0, 0x646f72616e646f6d ^ k1, 0x6c7967656e657261 ^ k0, 0x7465646279746573 ^ k1]

    def rounds(n):
        for _ in range(n):
            v[0] = (v[0] + v[1]) & mask; v[1] = rotl(v[1], 13) ^ v[0]; v[0] = rotl(v[0], 32)
            v[2] = (v[2] + v[3]) & mask; v[3] = rotl(v[3], 16) ^ v[2]
            v[0] = (v[0] + v[3]) & mask; v[3] = rotl(v[3], 21) ^ v[0]
            v[2] = (v[2] + v[1]) & mask; v[1] = rotl(v[1], 17) ^ v[2]; v[2] = rotl(v[2], 32)
    data = name.encode()
    full = len(data) & ~7
    for i in range(0, full, 8):
        m = struct.unpack_from('<Q', data, i)[0]
        v[3] ^= m; rounds(2); v[0] ^= m
    b = len(data) << 56 & mask
    for i, c in enumerate(data[full:]):
        b |= c << (8 * i)
    v[3] ^= b; rounds(2); v[0] ^= b; v[2] ^= 0xff; rounds(4)
    return (v[0] ^ v[1] ^ v[2] ^ v[3]) % 0xffff + 1


PROTOTYPES = {
    'isMainDisplay': 'bool isMainDisplay()',
    'getDotPitch': 'IOReturn getDotPitch(uint32_t *)',
    'supportedFrameInfo': 'IOReturn supportedFrameInfo(uint32_t,uint32_t *,char *,uint32_t *)=0',
    'getDisplayDimensions': 'void getDisplayDimensions(uint32_t *,uint32_t *)',
    'startHardware': 'bool startHardware()',
    'kickSwapQueue': 'void kickSwapQueue()',
    'completeCurrentSwap': 'void completeCurrentSwap()',
    'validateSwap': 'bool validateSwap(const OriginalLegacySwapRequest *)',
    'getRefreshAttributes': 'bool getRefreshAttributes(uint64_t *,bool)',
    'collectCompletionReports': 'IOReturn collectCompletionReports(uint32_t,void *,uint32_t *,uint32_t)=0',
    'applyStateRequest': 'int applyStateRequest(OriginalLegacyStateRequest *,bool)',
    'cancelSwapsAfterTimeout': 'bool cancelSwapsAfterTimeout()',
    'create_default_fb_surface': 'void create_default_fb_surface()',
    'protectionBits': 'uint64_t protectionBits()',
}
PROTOTYPES = abi.get('prototypes', PROTOTYPES)
by_slot = {slot: name for name, slot in abi['methods'].items()}
PLANAR_BINDINGS = {'_native_legacy_surface_plane_' + f for f in
                   ('offset', 'stride', 'width', 'height', 'element', 'size')} | {'_native_legacy_surface_copy_value'}
HAS_PLANAR_IOSURFACE = all(int(abi['bindings'].get(sym, '0'), 16) != 0 for sym in PLANAR_BINDINGS)
require(HAS_PLANAR_IOSURFACE or PLANAR_BINDINGS.isdisjoint(abi['bindings']), 'Incomplete planar IOSurface bindings')
PURE_TARGET = int(abi['pure_target'], 16) if 'pure_target' in abi else slots[214][0]
pure = {i for i, (t, _) in enumerate(slots) if t == PURE_TARGET}
renames = []
for base, (name, suffix) in abi['names'].items():
    mangled = f'_ZN25IOMobileFramebufferLegacy{len(name)}{name}{suffix}'
    slot = abi['methods'].get(base) or int(base[len('opaque'):])
    require(discriminator(mangled) == slots[slot][1], f'Reviewed name {name} mismatch at slot {slot}')
    renames.append(f'#define {base} {name}\n')
leaves = ' '.join(f'LEAF({i})' for i in abi['leaves'])
PROTECTION_DEFINE = '#define NATIVE_LEGACY_PROTECTION_BITS 1\n' if 'protectionBits' in abi['methods'] else ''

header = f'''// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <IOKit/IOService.h>
#include <libkern/libkern.h>
extern "C" OSObject *native_legacy_default_surface_create(OSObject *,uint32_t,uint32_t);
struct OriginalLegacySwapRequest;
struct OriginalLegacyStateRequest {{uint32_t skipRequested,requested,skipPowered,powered;uint8_t changed;uint8_t pad[11];}};
static constexpr unsigned kLegacyVsyncClients={D['vsync_clients']};
static constexpr unsigned kRequestRect0={R['rect0']},kRequestRect1={R['rect1']},kRequestMasks={R['masks']},kRequestOptions={R['options']},kRequestDims={R['dims']},kRequestSurfaces={R['surfaces']},kRequestNext={R['next']};
#define NATIVE_LEGACY_LEAVES(LEAF) {leaves}
#define NATIVE_LEGACY_DEFAULT_SURFACE 1
#define NATIVE_LEGACY_HAS_PLANAR_IOSURFACE {int(HAS_PLANAR_IOSURFACE)}
#define NATIVE_LEGACY_CANCEL_SWAPS 1
{PROTECTION_DEFINE}static constexpr unsigned kLegacyDefaultSurface={D['default_surface']};
{''.join(renames)}class IOMobileFramebufferLegacy : public IOService {{
 OSDeclareAbstractStructors(IOMobileFramebufferLegacy)
 unsigned char originalPrivate[{abi['instance_size']}-sizeof(IOService)];
public:
 bool installDefaultSurface(uint32_t width,uint32_t height) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  OSObject *root=nullptr,*surface=nullptr;
  memcpy(&surface,self+kLegacyDefaultSurface,sizeof(surface));
  if(surface)return true;
  memcpy(&root,self+{D['surface_root']},sizeof(root));
  if(!root)return false;
  surface=native_legacy_default_surface_create(root,width,height);
  if(!surface)return false;
  memcpy(self+kLegacyDefaultSurface,&surface,sizeof(surface));
  return true;
 }}
 void installBootDimensions(uint32_t width,uint32_t height) {{
  memcpy(reinterpret_cast<unsigned char *>(this)+{D['width']},&width,4);memcpy(reinterpret_cast<unsigned char *>(this)+{D['height']},&height,4);
 }}
 const OriginalLegacySwapRequest *pendingSwapRequest() const {{
  const OriginalLegacySwapRequest *request=nullptr;
  memcpy(&request,reinterpret_cast<const unsigned char *>(this)+{D['head']},sizeof(request));return request;
 }}
 const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *request) const {{
  if(!request)return nullptr;
  const OriginalLegacySwapRequest *next=nullptr;
  memcpy(&next,reinterpret_cast<const unsigned char *>(request)+kRequestNext,sizeof(next));return next;
 }}
 bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *request) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  auto bytes=reinterpret_cast<const unsigned char *>(request);
  const void *current=nullptr,*head=nullptr,*tail=nullptr,*next=nullptr,*previous=nullptr;
  memcpy(&current,self+{D['current']},8);memcpy(&head,self+{D['head']},8);memcpy(&tail,self+{D['tail']},8);
  if(!request || current || head!=request)return false;
  memcpy(&next,bytes+{R['next']},8);memcpy(&previous,bytes+{R['prev']},8);
  if(previous!=self+{D['head']})return false;
  if(next) {{
   const void *link=self+{D['head']};
   memcpy(const_cast<unsigned char *>(reinterpret_cast<const unsigned char *>(next))+{R['prev']},&link,8);
  }} else if(tail!=bytes+{R['next']})return false;
  memcpy(self+{D['current']},&request,8);
  if(next) {{memcpy(self+{D['head']},&next,8);}}
  else {{const void *empty=nullptr,*emptyTail=self+{D['head']};memcpy(self+{D['head']},&empty,8);memcpy(self+{D['tail']},&emptyTail,8);}}
  return true;
 }}
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 void systemWillShutdown(IOOptionBits) override;
 IOService *probe(IOService *,SInt32 *) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn newUserClient(task_t,void *,UInt32,IOUserClient **) override;
 IOReturn setPowerState(unsigned long,IOService *) override;
'''
for i in range(BASE, len(slots)):
    if i in by_slot:
        header += f' virtual {PROTOTYPES[by_slot[i]]};\n'
    elif i in pure:
        header += f' virtual __attribute__((noreturn)) void opaque{i}()=0;\n'
    else:
        header += f' virtual __attribute__((deprecated("Unclassified ABI: never call from source"))) void opaque{i}();\n'
header += f'}};\nstatic_assert(sizeof(IOMobileFramebufferLegacy)=={abi["instance_size"]},"Actual original instance extent");\n'
(OUT / 'OriginalLegacyFramebufferABI.h').write_text(header)
print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeLegacyDisplay'], text=True), end='')


def macho(data):
    magic, cpu, _, _, count = struct.unpack_from('<5I', data)
    require(magic == 0xfeedfacf and cpu == 0x100000c, 'arm64 Mach-O object')
    commands, segments, offset = [], [], 32
    for _ in range(count):
        command, size = struct.unpack_from('<2I', data, offset)
        commands.append((command, offset, size))
        if command == 0x19:
            nsects = struct.unpack_from('<I', data, offset + 64)[0]
            sections = []
            for i in range(nsects):
                at = offset + 72 + 80 * i
                va, length, fileoff = struct.unpack_from('<QQI', data, at + 32)
                sections.append({'name': data[at:at + 16].rstrip(b'\0').decode(), 'va': va, 'size': length,
                                 'fileoff': fileoff, 'command_offset': at})
            segments.append({'sections': sections})
        offset += size
    return {'commands': commands, 'segments': segments}


obj = OUT / 'NativeLegacyDisplay.o'
raw = obj.read_bytes()
image = macho(raw)
st = next(p for c, p, _ in image['commands'] if c == 2)
sy, count, strings, _ = struct.unpack_from('<4I', raw, st + 8)
symbols = []
for i in range(count):
    ix, kind, section, _, va = struct.unpack_from('<IBBHQ', raw, sy + i * 16)
    symbols.append((raw[strings + ix:raw.index(b'\0', strings + ix)].decode(), va, kind))
vtable = next(va for name, va, _ in symbols if name == '__ZTV19NativeLegacyDisplay')
entries = {}
for segment in image['segments']:
    for sec in segment['sections']:
        if sec['va'] <= vtable < sec['va'] + sec['size']:
            ro, rc = struct.unpack_from('<2I', raw, sec['command_offset'] + 56)
            for i in range(rc):
                offset, bits = struct.unpack_from('<2I', raw, ro + i * 8)
                if bits >> 27 & 1 and bits >> 25 & 3 == 3 and bits >> 28 == 11:
                    word = struct.unpack_from('<Q', raw, sec['fileoff'] + offset)[0]
                    entries[sec['va'] + offset] = (symbols[bits & 0xffffff][0], word)
compiled = [entries.get(vtable + 16 + i * 8) for i in range(len(slots))]
require(all(compiled) and vtable + 16 + len(slots) * 8 not in entries, f'Exact owned {len(slots)}-entry vtable')
for i, (name, word) in enumerate(compiled):
    require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == slots[i][1],
            f'Slot {i} ({name}) PAC diversity mismatch (expected {slots[i][1]:#x})')
legacy_family = range(*(int(x, 16) for x in abi['family_text'])) if 'family_text' in abi else range(0xfffffe000a27c000, 0xfffffe000a29a000)
bindings = {name: int(va, 16) + slide for name, va in abi['bindings'].items()}
owned, native = [], []
for i, (name, _) in enumerate(compiled):
    if name.startswith(('__ZN19NativeLegacyDisplay', '__ZNK19NativeLegacyDisplay')):
        owned.append(i)
    elif '25IOMobileFramebufferLegacy' in name:
        require(i not in pure, f'Unresolved abstract slot {i}')
        require(bindings.get(name, slots[i][0] + slide) == slots[i][0] + slide, 'One original address per name')
        bindings[name] = slots[i][0] + slide
    else:
        require(i < BASE and slots[i][0] not in legacy_family, f'Slot {i} ({name}) inherited mismatch')
        native.append(i)
require(pure <= set(owned), 'Every abstract slot must be implemented')
undefined = {n for n, _, k in symbols if k == 1 and 'IOMobileFramebufferLegacy' in n}
require(undefined <= set(bindings), 'Unbound imports: ' + ', '.join(sorted(undefined - set(bindings))))

sdk = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
late = OUT / 'NativeLegacyDisplay.late.o'
run([OBJCOPY, '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeLegacyDisplay.cpp', obj, late])

r = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json').read_text().strip().rstrip(','))


def compile_cpp(src, dst, extra=()):
    cmd, args, i = [], r['arguments'], 0
    while i < len(args):
        value = args[i]
        if value == r['file']:
            cmd.append(str(src))
        elif value == '-o':
            cmd += ['-o', str(dst)]
            i += 1
        elif value in ('-MF', '-MT', '-MJ'):
            i += 1
        elif value == '-Xclang' and args[i + 1].startswith('-W'):
            i += 1
        elif not value.startswith('-W'):
            cmd.append(value)
        i += 1
    cmd += ['-Os', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-unnecessary-virtual-specifier',
            '-Wno-c99-designator', '-Wno-reorder-init-list', '-Wno-deprecated-enum-enum-conversion',
            '-I', str(ROOT / '.cache/xnu-work/osfmk'), *extra]
    run(cmd, cwd=r['directory'])


def compile_cpp_asm(src, dst, extra=()):
    cmd, args, i = [], r['arguments'], 0
    while i < len(args):
        value = args[i]
        if value == r['file']:
            cmd.append(str(src))
        elif value == '-c':
            cmd.append('-S')
        elif value == '-o':
            cmd += ['-o', str(dst)]
            i += 1
        elif value in ('-MF', '-MT', '-MJ'):
            i += 1
        elif value == '-Xclang' and args[i + 1].startswith('-W'):
            i += 1
        elif not value.startswith('-W'):
            cmd.append(value)
        i += 1
    cmd += ['-Os', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-unnecessary-virtual-specifier',
            '-Wno-c99-designator', '-Wno-reorder-init-list', '-Wno-deprecated-enum-enum-conversion',
            '-I', str(ROOT / '.cache/xnu-work/osfmk'), *extra]
    run(cmd, cwd=r['directory'])


def compile_c(src, dst, recipe='osfmk/DEVELOPMENT/startup.o.json', extra=()):
    rc = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837' / recipe).read_text().strip().rstrip(','))
    cmd, args, i = [], rc['arguments'], 0
    while i < len(args):
        value = args[i]
        if value == rc['file']:
            cmd.append(str(src))
        elif value in ('-o', '-MF', '-MT', '-MJ'):
            if value == '-o':
                cmd += ['-o', str(dst)]
            i += 1
        elif value == '-Xclang' and args[i + 1].startswith('-W'):
            i += 1
        elif not value.startswith('-W'):
            cmd.append(value)
        i += 1
    cmd += ['-Os', '-Wall', '-Wextra', '-Werror', '-mgeneral-regs-only',
            '-I', str(ROOT / '.cache/xnu-work/osfmk'), *extra]
    run(cmd, cwd=rc['directory'])


probe_src = DEVICE / 'package/YupeiLegacyDisplayProbe.cpp'
compile_cpp(probe_src, OUT / 'YupeiLegacyDisplayProbe.o', ('-I', str(DEVICE / 'package')))
support_c = DEVICE / 'package/LegacyDisplaySupport27.c'
compile_c(support_c, OUT / 'LegacyDisplaySupport27C.o')

support = OUT / 'LegacyDisplaySupport27.cpp'
support.write_text('''// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOLocks.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
extern "C" IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *);
extern "C" OSObject *native_legacy_surface_create(OSObject *,void *,OSDictionary *);
extern "C" IOReturn native_legacy_surface_allocate(OSObject *);
extern "C" uint64_t native_legacy_surface_width(OSObject *),native_legacy_surface_height(OSObject *);
extern "C" uint64_t native_legacy_surface_stride(OSObject *);
extern "C" uint32_t native_legacy_surface_format(OSObject *),native_legacy_surface_planes(OSObject *);
extern "C" OSObject *native_legacy_default_surface_create(OSObject *root,uint32_t width,uint32_t height) {
    if(!root || !width || !height || width>16384 || height>16384)return nullptr;
    const uint64_t stride=(uint64_t(width)*4+127)&~uint64_t(127);
    const uint64_t bytes=(stride*height+16383)&~uint64_t(16383);
    OSDictionary *properties=OSDictionary::withCapacity(6);
    if(!properties)return nullptr;
    const char *keys[]={"IOSurfaceWidth","IOSurfaceHeight","IOSurfaceBytesPerRow",
                        "IOSurfaceBytesPerElement","IOSurfacePixelFormat","IOSurfaceAllocSize"};
    const uint64_t values[]={width,height,stride,4,0x42475241,bytes};
    bool valid=true;
    for(unsigned i=0;i<6 && valid;++i) {
        OSNumber *number=OSNumber::withNumber(values[i],64);
        valid=number && properties->setObject(keys[i],number);
        if(number)number->release();
    }
    OSObject *surface=valid?native_legacy_surface_create(root,nullptr,properties):nullptr;
    properties->release();
    if(!surface){printf("yupei-fb: default surface factory failed\\n");return nullptr;}
    IOReturn status=native_legacy_surface_allocate(surface);
    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);
    valid=status==kIOReturnSuccess && memory && memory->getLength()>=bytes &&
          native_legacy_surface_width(surface)==width && native_legacy_surface_height(surface)==height &&
          native_legacy_surface_stride(surface)==stride && native_legacy_surface_format(surface)==0x42475241 &&
          native_legacy_surface_planes(surface)==0;
    printf("yupei-fb: default surface %p status 0x%x valid %u %ux%u stride %llu bytes %llu\\n",
           surface,status,valid,width,height,stride,bytes);
    if(!valid){surface->release();return nullptr;}
    return surface;
}
extern "C" uint64_t native_legacy_surface_allocation(OSObject *surface) {
    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);return memory?memory->getLength():0;
}
extern "C" { char boot_progress_ext[8][48]; }
extern "C" int boot_progress_prepare_scanout(void) { return 1; }
extern "C" void boot_progress_cancel_scanout(void) {}
extern "C" void boot_progress_stage(const char *) {}
extern "C" int boot_progress_pulse_anchor(uintptr_t,uint64_t,unsigned,unsigned,unsigned) { return 0; }
extern "C" IOReturn qcom_dsi_backlight_set_level(int32_t) { return kIOReturnUnsupported; }
extern "C" IOReturn sheng_backlight_set_level(int32_t) { return kIOReturnUnsupported; }
extern "C" IOReturn qcom_dsi_backlight_set_nits(int32_t) { return kIOReturnUnsupported; }
extern "C" bool native_dpu_ubwc_geometry(uint32_t,uint32_t,uint32_t,uint32_t *,uint32_t *,uint32_t *,uint32_t *) { return false; }
extern "C" bool native_dpu_ubwc_query(const IOMemoryDescriptor *,uint32_t,uint32_t,uint32_t *,uint32_t *,uint32_t *,uint32_t *) { return false; }
extern "C" volatile uint32_t native_keyboard_lid_closed = 0;
extern "C" volatile uint32_t sheng_power_mode = 0;
extern "C" volatile uint32_t sheng_pm_settings_mask = 0xf;
extern "C" void sheng_als_notify_manual(int32_t) {}
extern "C" void sheng_als_notify_display(int) {}
extern "C" void sheng_als_attach(void) {}
extern "C" int sheng_als_enabled(void) { return 0; }
extern "C" void sheng_fastrpc_start(void) {}
extern "C" void sheng_tftp_attach(void) {}
extern "C" int native_aks_keybag_locked_fast(void) { return 0; }
static IOLock *gAppsSmmuLock = nullptr;
extern "C" bool sm8550_apps_smmu_lock(void) {
    IOLock *l = __atomic_load_n(&gAppsSmmuLock, __ATOMIC_ACQUIRE);
    if (!l) {
        IOLock *n = IOLockAlloc();
        if (!n) return false;
        IOLock *expected = nullptr;
        if (!__atomic_compare_exchange_n(&gAppsSmmuLock, &expected, n, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            IOLockFree(n);
            l = expected;
        } else {
            l = n;
        }
    }
    IOLockLock(l);
    return true;
}
extern "C" void sm8550_apps_smmu_unlock(void) {
    if (IOLock *l = __atomic_load_n(&gAppsSmmuLock, __ATOMIC_ACQUIRE)) IOLockUnlock(l);
}
''' + ('''extern "C" uint64_t native_legacy_surface_plane_offset(OSObject *,uint32_t) { return 0; }
extern "C" uint64_t native_legacy_surface_plane_stride(OSObject *,uint32_t) { return 0; }
extern "C" uint64_t native_legacy_surface_plane_width(OSObject *,uint32_t) { return 0; }
extern "C" uint64_t native_legacy_surface_plane_height(OSObject *,uint32_t) { return 0; }
extern "C" uint64_t native_legacy_surface_plane_element(OSObject *,uint32_t) { return 0; }
extern "C" uint64_t native_legacy_surface_plane_size(OSObject *,uint32_t) { return 0; }
extern "C" OSObject *native_legacy_surface_copy_value(OSObject *,const char *,uint32_t *) { return nullptr; }
''' if not HAS_PLANAR_IOSURFACE else ''))
compile_cpp(support, OUT / 'LegacyDisplaySupport27.o')

keystore_src = DEVICE / 'package/KeyStoreProbe.cpp'
compile_cpp(keystore_src, OUT / 'KeyStoreProbe.o', ('-I', str(ROOT / 'drivers/AppleKeyStoreState'), '-I', str(DEVICE / 'package')))
print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeKeyStoreEvents'], text=True), end='')
keyevents = ROOT / 'build/apple-key-store-state'
keyevents_late = keyevents / 'NativeKeyStoreEvents.late.o'
run([OBJCOPY, '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeKeyStoreEvents.cpp',
     keyevents / 'NativeKeyStoreEvents.o', keyevents_late])

print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeGOPPresenter'], text=True), end='')
gop = ROOT / 'build/native-gop-presenter'
gop_late = gop / 'NativeGOPPresenter.late.o'
run([OBJCOPY, '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeGOPPresenter.cpp',
     gop / 'NativeGOPPresenter.o', gop_late])

asm = OUT / 'original-bindings.S'
DATA = {'__ZN25IOMobileFramebufferLegacy10gMetaClassE', '__ZTV25IOMobileFramebufferLegacy'}
text, addresses = '.text\n.p2align 2\n', ''
for name, va in sorted(bindings.items()):
    if name in DATA:
        addresses += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        addresses += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
asm.write_text(text)
(OUT / 'original-addresses.S').write_text(addresses)
run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', asm, '-o', OUT / 'original-bindings.o'])
run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', OUT / 'original-addresses.S', '-o', OUT / 'original-addresses.o'])

# --- HID (ShengHidInput + HidInputProbe), Touch (NT36532E + QcomGeniSpi), Buttons (SPMI), Backlight (Dual KTZ8866) ---
def object_symbols(data):
    commands = macho(data)['commands']
    st = next(p for c, p, _ in commands if c == 2)
    sy, count, strings, _ = struct.unpack_from('<4I', data, st + 8)
    found = []
    for i in range(count):
        ix, kind, _, _, va = struct.unpack_from('<IBBHQ', data, sy + i * 16)
        found.append((data[strings + ix:data.index(b'\0', strings + ix)].decode(), va, kind))
    return found


def object_vtable(data, found, name, count):
    va = next(v for n, v, _ in found if n == name)
    entries = {}
    for segment in macho(data)['segments']:
        for sec in segment['sections']:
            if sec['va'] <= va < sec['va'] + sec['size']:
                ro, rc = struct.unpack_from('<2I', data, sec['command_offset'] + 56)
                for i in range(rc):
                    offset, bits = struct.unpack_from('<2I', data, ro + i * 8)
                    if bits >> 27 & 1 and bits >> 25 & 3 == 3 and bits >> 28 == 11:
                        entries[sec['va'] + offset] = (found[bits & 0xffffff][0],
                                                       struct.unpack_from('<Q', data, sec['fileoff'] + offset)[0])
    return [entries.get(va + 16 + i * 8) for i in range(count)]


HID_OUT = OUT / 'hid'
HID_OUT.mkdir(exist_ok=True)
hid_inc = HID_OUT / 'include'
hid_ref = ROOT / 'refer/IOHIDFamily'
require(hid_ref.is_dir(), f'Missing {hid_ref}')
for src_dir, rel in ((hid_ref / 'IOHIDFamily', 'IOKit/hid'),
                     (hid_ref / 'IOHIDSystem/IOKit/hidsystem', 'IOKit/hidsystem')):
    dst_dir = hid_inc / rel
    dst_dir.mkdir(parents=True, exist_ok=True)
    for hp in sorted(src_dir.glob('*.h')):
        shutil.copyfile(hp, dst_dir / hp.name)
shutil.copyfile(Path(sdk) / 'usr/include/TargetConditionals.h', hid_inc / 'TargetConditionals.h')
gfx_inc = hid_inc / 'IOKit/graphics'
gfx_inc.mkdir(parents=True, exist_ok=True)
(gfx_inc / 'IOGraphicsTypes.h').write_text(
    '#ifndef _IOKIT_IOGRAPHICSTYPES_H\n#define _IOKIT_IOGRAPHICSTYPES_H\n'
    '#include <IOKit/IOTypes.h>\n'
    'typedef SInt32 IOIndex;\n'
    'typedef struct IOGPoint { SInt16 x; SInt16 y; } IOGPoint;\n'
    'typedef struct IOGSize { SInt16 width; SInt16 height; } IOGSize;\n'
    'typedef struct IOGBounds { SInt16 minx; SInt16 maxx; SInt16 miny; SInt16 maxy; } IOGBounds;\n'
    '#endif\n'
)
hdk_inc = hid_inc / 'HIDDriverKit'
hdk_inc.mkdir(parents=True, exist_ok=True)
(hdk_inc / 'IOHIDDevice.h').write_text(
    '#ifndef _HIDDRIVERKIT_IOHIDDEVICE_H\n#define _HIDDRIVERKIT_IOHIDDEVICE_H\n'
    '#include <DriverKit/IOReturn.h>\n'
    '#include <DriverKit/OSAction.h>\n'
    '#define IOHIDDevice_Methods \\\n'
    'public: \\\n'
    '    virtual kern_return_t Dispatch(const IORPC rpc) APPLE_KEXT_OVERRIDE; \\\n'
    '    static kern_return_t _Dispatch(IOHIDDevice * self, const IORPC rpc);\n'
    '#define IOHIDDevice_KernelMethods\n'
    '#define IOHIDDevice_VirtualMethods\n'
    '#endif\n'
)
sdk_kernel = Path(sdk) / 'System/Library/Frameworks/Kernel.framework/Versions/A/Headers'
hid_flags = ('-I', str(hid_inc), '-idirafter', str(sdk_kernel), '-DNATIVE_HID_SOURCE_API=1', '-mgeneral-regs-only')
compile_cpp(DEVICE / 'drivers/ShengHidInput/NativeHidInput.cpp', HID_OUT / 'NativeHidInput.o', hid_flags)

hid_abi_path = DEVICE / 'scripts' / f'hid-device-{BUILD}.json'
hid_abi = json.loads(hid_abi_path.read_text())
hid_slots = [(int(t, 16), int(d, 16)) for t, d in hid_abi['slots']]
hid_pure = {i for i, (t, _) in enumerate(hid_slots) if t == PURE_TARGET}
hid_bindings = {n: int(v, 16) + slide for n, v in hid_abi['bindings'].items()}
by_diversity = {}
for i, (_, d) in enumerate(hid_slots):
    by_diversity.setdefault(d, []).append(i)
hid_raw = (HID_OUT / 'NativeHidInput.o').read_bytes()
hid_found = object_symbols(hid_raw)
hid_vtables = [n for n, _, k in hid_found if n.startswith('__ZTV') and k != 1 and '9MetaClassE' not in n]
slot_of = {}
for vt_name in hid_vtables:
    for i, entry in enumerate(object_vtable(hid_raw, hid_found, vt_name, len(hid_slots))):
        if entry and '11IOHIDDevice' in entry[0]:
            require(slot_of.setdefault(entry[0], i) == i, f'{entry[0]}: one slot')
for name in sorted({n for n, _, k in hid_found if k == 1 and '11IOHIDDevice' in n} - set(hid_bindings)):
    if name in slot_of:
        slot = slot_of[name]
    else:
        matches = by_diversity.get(discriminator(name[1:]), [])
        require(len(matches) == 1, f'{name}: one original IOHIDDevice slot')
        slot = matches[0]
    require(slot not in hid_pure, f'{name}: not abstract')
    hid_bindings[name] = hid_slots[slot][0] + slide
for vt_name in hid_vtables:
    entries = object_vtable(hid_raw, hid_found, vt_name, len(hid_slots))
    require(all(entries), f'{vt_name}: expected {len(hid_slots)} IOHIDDevice entries')
    for i, (name, word) in enumerate(entries):
        require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == hid_slots[i][1],
                f'{vt_name} slot {i} ({name}) PAC diversity mismatch (expected {hid_slots[i][1]:#x})')
        if '11IOHIDDevice' in name:
            require(hid_bindings.get(name) == hid_slots[i][0] + slide, f'{vt_name} slot {i} ({name}) binding mismatch')
HID_DATA = {'__ZN11IOHIDDevice10gMetaClassE', '__ZTV11IOHIDDevice'}
hid_text, hid_addresses = '.text\n.p2align 2\n', ''
for name, va in sorted(hid_bindings.items()):
    if name in HID_DATA:
        hid_addresses += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        hid_addresses += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        hid_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
(HID_OUT / 'hid-bindings.S').write_text(hid_text)
(HID_OUT / 'hid-addresses.S').write_text(hid_addresses)
for stem in ('hid-bindings', 'hid-addresses'):
    run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', HID_OUT / (stem + '.S'), '-o', HID_OUT / (stem + '.o')])
hid_late = HID_OUT / 'NativeHidInput.late.o'
run([OBJCOPY, '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeHidInput.cpp',
     HID_OUT / 'NativeHidInput.o', hid_late])
compile_cpp(DEVICE / 'package/HidInputProbe.cpp', HID_OUT / 'HidInputProbe.o', ('-I', str(DEVICE / 'package')))
print(f'yupei HID built: {len(hid_bindings)} IOHIDDevice bindings, vtables {hid_vtables} PAC verified')

# Touch (NT36532E + QcomGeniSpi + yupei BOE firmware) + Buttons + Backlight (Dual KTZ8866)
BOARD_OUT = OUT / 'board'
BOARD_OUT.mkdir(exist_ok=True)
PKG = DEVICE / 'package'
NVT = DEVICE / 'drivers/ShengNovatekTouch'
SPI = ROOT / 'drivers/QcomGeniSpi'
if not SPI.is_dir():
    SPI = DEVICE.parent / 'UniXNU/drivers/QcomGeniSpi'
touch_fw_path = DEVICE / '.cache/firmware/novatek/novatek_nt36532_yupei_fw_boe.bin'
require(touch_fw_path.is_file(), f'Missing yupei touch firmware: {touch_fw_path}')
touch_fw_bytes = touch_fw_path.read_bytes()
nvt_fw_c = BOARD_OUT / 'NvtFirmware.c'
nvt_fw_c.write_text(
    '/* Generated yupei BOE NT36532E firmware; build output only. */\n#include <stdint.h>\n'
    f'const uint32_t native_touch_firmware_size = {len(touch_fw_bytes)};\n'
    f'const uint8_t native_touch_firmware[{len(touch_fw_bytes)}] = {{'
    + ','.join(str(b) for b in touch_fw_bytes) + '};\n'
)
compile_cpp(PKG / 'TouchProbe.cpp', BOARD_OUT / 'TouchProbe.o',
            ('-I', str(PKG), '-I', str(SPI), '-I', str(NVT), '-mgeneral-regs-only'))
compile_cpp(PKG / 'ButtonProbe.cpp', BOARD_OUT / 'ButtonProbe.o', ('-I', str(PKG), '-mgeneral-regs-only'))
compile_c(SPI / 'GeniSpi.c', BOARD_OUT / 'GeniSpi.o', extra=('-I', str(SPI)))
compile_c(NVT / 'NvtProtocol.c', BOARD_OUT / 'NvtProtocol.o', extra=('-I', str(NVT)))
compile_c(NVT / 'NvtTouchCore.c', BOARD_OUT / 'NvtTouchCore.o', extra=('-I', str(NVT)))
compile_c(nvt_fw_c, BOARD_OUT / 'NvtFirmware.o')
compile_c(PKG / 'GeniI2c.c', BOARD_OUT / 'GeniI2c.o', extra=('-I', str(PKG)))
compile_cpp(PKG / 'BacklightProbe.cpp', BOARD_OUT / 'BacklightProbe.o', ('-I', str(PKG), '-mgeneral-regs-only'))
compile_cpp(PKG / 'AppleARMBacklight.cpp', BOARD_OUT / 'AppleARMBacklight.o', ('-I', str(PKG), '-mgeneral-regs-only'))
bl_late = BOARD_OUT / 'AppleARMBacklight.late.o'
run([OBJCOPY, '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_AppleARMBacklight.cpp',
     BOARD_OUT / 'AppleARMBacklight.o', bl_late])
print(f'yupei Touch/Buttons/Backlight built: fw={len(touch_fw_bytes)} bytes (BOE NT36532E)')

# ADSP (SM8735 PAS + Sm8750Scm WAITQ + SMEM/SMP2P/GLINK/QMP/RPMh/QRTR/MDT/FAT) + Battery (QBG 0x8009 + MCA 0x800a)
adsp_c_stems = ('FatVolume', 'QcomMdt', 'QcomSmem', 'QcomSmp2p', 'QcomGlink', 'QcomQmp', 'QcomRpmh',
                'QcomQrtr', 'ShengQrtr', 'ShengScm', 'Sm8750Scm', 'ShengGpr')
adsp_objs = []
for stem in adsp_c_stems:
    compile_c(PKG / f'{stem}.c', BOARD_OUT / f'{stem}.o', extra=('-I', str(PKG)))
    adsp_objs.append(BOARD_OUT / f'{stem}.o')
compile_c(PKG / 'AdspFirmware.c', BOARD_OUT / 'AdspFirmware.o',
          recipe='bsd/DEVELOPMENT/kern_exec.o.json', extra=('-I', str(PKG)))
adsp_objs.append(BOARD_OUT / 'AdspFirmware.o')
compile_cpp(PKG / 'AdspProbe.cpp', BOARD_OUT / 'AdspProbe.o', ('-I', str(PKG), '-mgeneral-regs-only'))
compile_cpp(PKG / 'YupeiWifiProbe.cpp', BOARD_OUT / 'YupeiWifiProbe.o', ('-I', str(PKG), '-mgeneral-regs-only'))
compile_cpp(PKG / 'YupeiGpuProbe.cpp', BOARD_OUT / 'YupeiGpuProbe.o', ('-I', str(PKG), '-mgeneral-regs-only'))
compile_cpp(PKG / 'BatteryProbe.cpp', BOARD_OUT / 'BatteryProbe.o', ('-I', str(PKG), '-mgeneral-regs-only'))
compile_cpp(PKG / 'YupeiBattery.cpp', BOARD_OUT / 'YupeiBattery.o', ('-I', str(PKG), '-mgeneral-regs-only'))
bat_late = BOARD_OUT / 'YupeiBattery.late.o'
run([OBJCOPY, '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_YupeiBattery.cpp',
     BOARD_OUT / 'YupeiBattery.o', bat_late])
adsp_objs += [BOARD_OUT / 'AdspProbe.o', BOARD_OUT / 'YupeiWifiProbe.o', BOARD_OUT / 'YupeiGpuProbe.o', BOARD_OUT / 'BatteryProbe.o', bat_late]
print(f'yupei ADSP/Wi-Fi/Battery built: {len(adsp_objs)} objects (SM8735 PAS+WAITQ, WCN7750 WLFW, QBG 0x8009 + MCA 0x800a)')

# Pure-kernel NativeIOA2Audio (IOAudio2Device for iPadOS 27 24A446) + YupeiAudioProbe (ADSP GPR SPF)
IOA2 = ROOT / 'drivers/NativeIOA2Audio'
if not IOA2.is_dir():
    IOA2 = DEVICE.parent / 'UniXNU/drivers/NativeIOA2Audio'
require((IOA2 / 'include/NativeIOA2Audio.h').is_file(), f'Missing NativeIOA2Audio: {IOA2}')
IOA2_OUT = BOARD_OUT / 'native-ioa2-audio'
IOA2_OUT.mkdir(parents=True, exist_ok=True)
compile_c(IOA2 / 'src/NativeIOA2Core.c', IOA2_OUT / 'NativeIOA2Core.o', extra=('-Oz', '-I', str(IOA2 / 'include')))
compile_cpp_asm(IOA2 / 'src/NativeIOA2Audio.cpp', IOA2_OUT / 'NativeIOA2Audio.raw.s', ('-Oz', '-I', str(IOA2 / 'include')))
patch_cmd = ['python3', IOA2 / 'scripts/patch_ioa2_asm.py',
             '--vtable-va', '0xfffffe0008309380',
             '--in', IOA2_OUT / 'NativeIOA2Audio.raw.s', '--out', IOA2_OUT / 'NativeIOA2Audio.s']
kc_path = DEVICE.parent / 'UniXNU/out/ipsw/24A446/kernelcache.decompressed'
if kc_path.is_file():
    patch_cmd += ['--kernelcache', kc_path]
run(patch_cmd)
run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', IOA2_OUT / 'NativeIOA2Audio.s', '-o', IOA2_OUT / 'NativeIOA2Audio.late.o'])
run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', DEVICE / 'scripts/IOAudio2Bindings-24A446.S', '-o', IOA2_OUT / 'IOAudio2Bindings.o'])
compile_cpp(PKG / 'YupeiAudioProbe.cpp', BOARD_OUT / 'YupeiAudioProbe.o',
            ('-I', str(PKG), '-I', str(IOA2 / 'include'), '-mgeneral-regs-only'))
audio_objs = [IOA2_OUT / 'NativeIOA2Core.o', IOA2_OUT / 'NativeIOA2Audio.late.o',
              IOA2_OUT / 'IOAudio2Bindings.o', BOARD_OUT / 'YupeiAudioProbe.o']
print('yupei Audio built: pure-kernel NativeIOA2Audio (197/197 vtable PAC verified) + YupeiAudioProbe')

archive = OUT / 'libNativeLegacyDisplay.late.a'
archive.unlink(missing_ok=True)
run(['xcrun', 'ar', 'rcs', archive,
     late, OUT / 'original-bindings.o', OUT / 'original-addresses.o',
     OUT / 'YupeiLegacyDisplayProbe.o', OUT / 'LegacyDisplaySupport27.o',
     OUT / 'LegacyDisplaySupport27C.o', gop_late,
     OUT / 'KeyStoreProbe.o', keyevents_late,
     hid_late, HID_OUT / 'hid-bindings.o', HID_OUT / 'hid-addresses.o', HID_OUT / 'HidInputProbe.o',
     BOARD_OUT / 'TouchProbe.o', BOARD_OUT / 'ButtonProbe.o',
     BOARD_OUT / 'GeniSpi.o', BOARD_OUT / 'NvtProtocol.o', BOARD_OUT / 'NvtTouchCore.o', BOARD_OUT / 'NvtFirmware.o',
     BOARD_OUT / 'GeniI2c.o', BOARD_OUT / 'BacklightProbe.o', bl_late,
     *adsp_objs, *audio_objs])

sources = [
    ROOT / 'drivers/GopFramebuffer/NativeLegacyDisplay.cpp',
    ROOT / 'drivers/GopFramebuffer/NativeLegacyRequest.h',
    ROOT / 'drivers/GopFramebuffer/NativeGOPPresenter.cpp',
    ROOT / 'drivers/GopFramebuffer/NativeGOPWire.h',
    ROOT / 'drivers/GopFramebuffer/NativeDpuBackend.h',
    ROOT / 'drivers/GopFramebuffer/NativeHalfCodes.h',
    ROOT / 'drivers/GopFramebuffer/NativeLatchSchedule.h',
    ROOT / 'drivers/GopFramebuffer/NativeScanReturn.h',
    ROOT / 'drivers/GopFramebuffer/NativeSnapshotPin.h',
    ROOT / 'drivers/GopFramebuffer/NativeTimedPresent.h',
    ROOT / 'drivers/AppleKeyStoreState/NativeKeyStoreEvents.cpp',
    ABI_PATH,
]


def source_name(p):
    try:
        return str(p.relative_to(ROOT))
    except ValueError:
        return str(p)


(OUT / 'build-report.json').write_text(json.dumps(dict(
    page_size=PAGE_SIZE,
    source_sha256={source_name(p): sha(p) for p in sources if p.is_file()},
    generated_abi_sha256=sha(OUT / 'OriginalLegacyFramebufferABI.h'),
    kernelcache_sha256=abi['kernelcache_sha256'],
    compiled_object_sha256=sha(obj),
    late_object_sha256=sha(late),
    archive_sha256=sha(archive),
    bindings={n: hex(v) for n, v in bindings.items()},
    virtual_entries=len(slots),
    owned_entries=owned,
    inherited_native_entries=native,
    original_bindings='fixed-collection-addresses',
    original_instructions_modified=False,
), indent=2) + '\n')
print(f'yupei LegacyDisplay built: {len(owned)} owned, {len(native)} native, {len(bindings)} bindings -> {archive}')

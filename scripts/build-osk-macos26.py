#!/usr/bin/env python3
"""Build & 4 KiB-sign ErhaiTouchKeyboard.app + erhai-osk + LaunchAgents for
Xiaomi Pad 8 (yupei, macOS 27.3 arm64e, 4 KiB XNU pages) on macos-26 runner."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import sys

IDENTIFIER = 'org.erhai.inputmethod.touchkeyboard'
NAME = 'ErhaiTouchKeyboard'
APP_REL = f'Library/Input Methods/{NAME}.app'
OSK_BIN_REL = 'Library/Application Support/ErhaiOSK/erhai-osk'
TITLE = {'en': 'On-Screen Keyboard', 'zh-Hans': '屏幕键盘'}

SKYLIGHT_TBD = """--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-macos, arm64e-macos ]
install-name:    '/System/Library/PrivateFrameworks/SkyLight.framework/Versions/A/SkyLight'
exports:
  - targets:     [ arm64-macos, arm64e-macos ]
    symbols:     [ _SLSMainConnectionID, _SLSSpaceCreate, _SLSSpaceSetAbsoluteLevel,
                   _SLSShowSpaces, _SLSSpaceAddWindowsAndRemoveFromSpaces ]
...
"""

HITOOLBOX_STUB_TBD = """--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-macos, arm64e-macos ]
install-name:    '/System/Library/Frameworks/Carbon.framework/Versions/A/Frameworks/HIToolbox.framework/Versions/A/HIToolbox'
exports:
  - targets:     [ arm64-macos, arm64e-macos ]
    symbols:     [ _TISEnableInputSourceWithOptions ]
...
"""

HISERVICES_STUB_TBD = """--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-macos, arm64e-macos ]
install-name:    '/System/Library/Frameworks/ApplicationServices.framework/Versions/A/Frameworks/HIServices.framework/Versions/A/HIServices'
exports:
  - targets:     [ arm64-macos, arm64e-macos ]
    symbols:     [ __AXUIElementGetWindow ]
...
"""


def run(*cmd, **kw):
    print('+', ' '.join(str(c) for c in cmd), flush=True)
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def output_of(*cmd) -> str:
    return subprocess.run([str(c) for c in cmd], check=True, capture_output=True, text=True).stdout


def cdhash_of(binary: Path) -> str:
    """Extract SHA-256 CDHash (first 20 bytes) directly from Mach-O LC_CODE_SIGNATURE
    and verify hash_type=2 (SHA-256) and page_size=4096 (log2=12)."""
    data = binary.read_bytes()
    magic = struct.unpack_from('<I', data, 0)[0]
    assert magic == 0xfeedfacf, f'{binary}: expected 64-bit Mach-O, got {magic:#x}'
    ncmds = struct.unpack_from('<I', data, 16)[0]
    off = 32
    sig_off = sig_sz = 0
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from('<II', data, off)
        if cmd == 0x1d:  # LC_CODE_SIGNATURE
            sig_off, sig_sz = struct.unpack_from('<II', data, off + 8)
            break
        off += cmdsize
    assert sig_off and sig_sz, f'{binary}: missing LC_CODE_SIGNATURE'
    sb = data[sig_off:sig_off + sig_sz]
    sb_magic, _, count = struct.unpack_from('>III', sb, 0)
    assert sb_magic == 0xfade0cc0, f'{binary}: bad SuperBlob magic'
    cdhash = None
    for i in range(count):
        slot_type, slot_off = struct.unpack_from('>II', sb, 12 + i * 8)
        if slot_type == 0:  # CSSLOT_CODEDIRECTORY
            cd_magic, cd_len = struct.unpack_from('>II', sb, slot_off)
            assert cd_magic == 0xfade0c02, f'{binary}: bad CodeDirectory magic'
            cd = sb[slot_off:slot_off + cd_len]
            hash_type, page_size_log2 = cd[37], cd[39]
            assert hash_type == 2, f'{binary}: expected SHA-256 hash_type=2, got {hash_type}'
            assert page_size_log2 == 12, f'{binary}: expected 4 KiB pages (log2=12), got {page_size_log2}'
            cdhash = hashlib.sha256(cd).hexdigest()[:40]
            break
    assert cdhash, f'{binary}: no CodeDirectory slot found'
    out = subprocess.run(['codesign', '-dvvv', str(binary)], capture_output=True, text=True, check=True)
    m = re.search(r'^CDHash=([0-9a-fA-F]{40})', out.stdout + '\n' + out.stderr, re.MULTILINE)
    if m:
        assert m.group(1).lower() == cdhash, f'CDHash mismatch: codesign={m.group(1)} vs macho={cdhash}'
    return cdhash


def patch_sources_for_yupei(osk_dir: Path):
    # 1. OskPolicy.h: never treat Xiaomi Pad 8's built-in NativeHidInput (0x1af4:0x5042 / 0x5453) as an external keyboard.
    policy_path = osk_dir / 'OskPolicy.h'
    policy = policy_path.read_text()
    needle = 'if (vendorId == 0x22d9u && productId == 0x3869u) return false;'
    assert needle in policy, 'OskPolicy.h needle not found'
    policy = policy.replace(
        needle,
        needle + '\n    // Xiaomi Pad 8 (yupei) built-in NativeHidInput buttons/keyboard and touch digitizer.\n'
                 '    if (vendorId == 0x1af4u && (productId == 0x5042u || productId == 0x5453u)) return false;',
        1,
    )
    policy_path.write_text(policy)

    # 2. erhai-osk.m: yupei has no magnetic keyboard cover service; mark gCoverKnown immediately when absent
    # so the on-screen keyboard appears right away on LoginWindow / lockscreen without waiting 5s.
    daemon_path = osk_dir / 'erhai-osk.m'
    daemon = daemon_path.read_text()
    d_needle = 'drainCoverIterator(gCoverMatchIter, false);\n        }'
    assert d_needle in daemon, 'erhai-osk.m cover iterator needle not found'
    daemon = daemon.replace(
        d_needle,
        d_needle + '\n        if (!gCoverService) gCoverKnown = true;',
        1,
    )
    daemon_path.write_text(daemon)

    # 3. TouchKeyboard.m:
    #    (a) builtinScreen() falls back to NSScreen.screens.firstObject if CGDisplayIsBuiltin is false.
    #    (b) touchScreenContact() matches yupei NativeHidInput (0x1af4:0x5453) first, then Sm8750TouchScreen,
    #        and reads maxX / maxY independently.
    tk_path = osk_dir / 'TouchKeyboard.m'
    tk = tk_path.read_text()
    bs_old = """static NSScreen *builtinScreen(void) {
    for (NSScreen *screen in NSScreen.screens)
        if (CGDisplayIsBuiltin(displayOf(screen))) return screen;
    return nil;
}"""
    bs_new = """static NSScreen *builtinScreen(void) {
    for (NSScreen *screen in NSScreen.screens)
        if (CGDisplayIsBuiltin(displayOf(screen))) return screen;
    return NSScreen.screens.firstObject;
}"""
    assert bs_old in tk, 'TouchKeyboard.m builtinScreen needle not found'
    tk = tk.replace(bs_old, bs_new, 1)

    ts_old = 'const io_service_t service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("Sm8750TouchScreen"));'
    ts_new = """CFMutableDictionaryRef yupeiTouch = IOServiceMatching("IOHIDDevice");
        if (yupeiTouch) {
            int vid = 0x1af4, pid = 0x5453;
            CFNumberRef vidNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &vid);
            CFNumberRef pidNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &pid);
            if (vidNum) { CFDictionarySetValue(yupeiTouch, CFSTR(kIOHIDVendorIDKey), vidNum); CFRelease(vidNum); }
            if (pidNum) { CFDictionarySetValue(yupeiTouch, CFSTR(kIOHIDProductIDKey), pidNum); CFRelease(pidNum); }
        }
        io_service_t service = yupeiTouch ? IOServiceGetMatchingService(kIOMainPortDefault, yupeiTouch) : 0;
        if (!service) service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("Sm8750TouchScreen"));"""
    assert ts_old in tk, 'TouchKeyboard.m Sm8750TouchScreen needle not found'
    tk = tk.replace(ts_old, ts_new, 1)

    xy_old = """        int32_t x = 0, y = 0, max = 0;
        for (id part in (__bridge NSArray *)IOHIDElementGetChildren(IOHIDElementGetParent((__bridge IOHIDElementRef)identifier))) {
            IOHIDElementRef element = (__bridge IOHIDElementRef)part;
            const CFIndex value = valueOf(screen, element);
            switch (IOHIDElementGetUsage(element)) {
                case kHIDUsage_Dig_TipSwitch: now.down = value != 0; break;
                case kHIDUsage_GD_X: x = (int32_t)value; max = (int32_t)IOHIDElementGetLogicalMax(element); break;
                case kHIDUsage_GD_Y: y = (int32_t)value; break;
            }
        }
        const CGPoint place = turned(CGPointMake((double)x / max, (double)y / max), CGDisplayRotation(display));"""
    xy_new = """        int32_t x = 0, y = 0, maxX = 0, maxY = 0;
        for (id part in (__bridge NSArray *)IOHIDElementGetChildren(IOHIDElementGetParent((__bridge IOHIDElementRef)identifier))) {
            IOHIDElementRef element = (__bridge IOHIDElementRef)part;
            const CFIndex value = valueOf(screen, element);
            switch (IOHIDElementGetUsage(element)) {
                case kHIDUsage_Dig_TipSwitch: now.down = value != 0; break;
                case kHIDUsage_GD_X: x = (int32_t)value; maxX = (int32_t)IOHIDElementGetLogicalMax(element); break;
                case kHIDUsage_GD_Y: y = (int32_t)value; maxY = (int32_t)IOHIDElementGetLogicalMax(element); break;
            }
        }
        if (maxX <= 0) maxX = 32767;
        if (maxY <= 0) maxY = 32767;
        const CGPoint place = turned(CGPointMake((double)x / maxX, (double)y / maxY), CGDisplayRotation(display));"""
    assert xy_old in tk, 'TouchKeyboard.m X/Y max needle not found'
    tk = tk.replace(xy_old, xy_new, 1)
    tk_path.write_text(tk)
    print('Patched OskPolicy.h, erhai-osk.m, TouchKeyboard.m for Xiaomi Pad 8 (yupei)')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--repo', type=Path, required=True)
    ap.add_argument('--work', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()

    sdk = Path(output_of('xcrun', '--sdk', 'macosx', '--show-sdk-path').strip())
    sdk_ver = output_of('xcrun', '--sdk', 'macosx', '--show-sdk-version').strip()
    cc = Path(output_of('xcrun', '-f', 'clang').strip())
    ld = Path(output_of('xcrun', '-f', 'ld').strip())
    print(f'SDK={sdk} ({sdk_ver}) cc={cc} ld={ld}')

    work = args.work
    work.mkdir(parents=True, exist_ok=True)
    osk_src = work / 'osk-src'
    shutil.rmtree(osk_src, ignore_errors=True)
    shutil.copytree(args.repo / 'userland/osk', osk_src)
    patch_sources_for_yupei(osk_src)

    inc_dir = args.repo / 'drivers/common/include'
    stub_fw = work / 'stub-frameworks'
    stub_fw.mkdir(parents=True, exist_ok=True)
    extra_ld_libs = []

    if not (sdk / 'System/Library/PrivateFrameworks/SkyLight.framework').exists():
        sl = stub_fw / 'SkyLight.framework'
        sl.mkdir(parents=True, exist_ok=True)
        (sl / 'SkyLight.tbd').write_text(SKYLIGHT_TBD)
        print('Generated stub SkyLight.tbd')

    hitoolbox_tbd = sdk / 'System/Library/Frameworks/Carbon.framework/Versions/A/Frameworks/HIToolbox.framework/HIToolbox.tbd'
    if not hitoolbox_tbd.exists() or '_TISEnableInputSourceWithOptions' not in hitoolbox_tbd.read_text(errors='ignore'):
        p = work / 'HIToolbox_stub.tbd'
        p.write_text(HITOOLBOX_STUB_TBD)
        extra_ld_libs.append(str(p))
        print('Generated stub HIToolbox_stub.tbd')

    hiservices_tbd = sdk / 'System/Library/Frameworks/ApplicationServices.framework/Versions/A/Frameworks/HIServices.framework/HIServices.tbd'
    if not hiservices_tbd.exists() or '__AXUIElementGetWindow' not in hiservices_tbd.read_text(errors='ignore'):
        p = work / 'HIServices_stub.tbd'
        p.write_text(HISERVICES_STUB_TBD)
        extra_ld_libs.append(str(p))
        print('Generated stub HIServices_stub.tbd')

    out_root = args.out / 'Library'
    shutil.rmtree(args.out, ignore_errors=True)
    out_root.mkdir(parents=True, exist_ok=True)

    def link(program: str, target: Path, *frameworks: str, use_stubs: bool = False):
        obj = work / f'{program}.o'
        target.parent.mkdir(parents=True, exist_ok=True)
        run(
            cc, '-target', 'arm64e-apple-macos14.0', '-isysroot', sdk,
            '-Wall', '-Wextra', '-Werror', '-O2', '-fobjc-arc', '-fblocks',
            '-I', inc_dir,
            f'-DTOUCH_KEYBOARD_ID="{IDENTIFIER}"',
            f'-DTOUCH_KEYBOARD_PRODUCT="{NAME}"',
            f'-DTOUCH_KEYBOARD_APP="/{APP_REL}"',
            '-c', osk_src / f'{program}.m', '-o', obj,
        )
        fw_flags = [
            f'-F{sdk}/System/Library/PrivateFrameworks',
            f'-F{stub_fw}',
        ]
        all_fw = ('Carbon', 'CoreFoundation', 'CoreGraphics', 'Foundation', 'IOKit', *frameworks)
        run(
            ld, '-arch', 'arm64e', '-platform_version', 'macos', '14.0', sdk_ver,
            '-syslibroot', sdk, '-o', target, obj,
            *fw_flags,
            *(v for f in all_fw for v in ('-framework', f)),
            *(extra_ld_libs if use_stubs else []),
            '-lobjc', '-lSystem',
        )
        target.chmod(0o755)

    def sign_4k(target: Path, identifier: str, entitlements: dict):
        ent = work / f'{target.name}.entitlements.plist'
        ent.write_bytes(plistlib.dumps(entitlements))
        run(
            'codesign', '--force', '--sign', '-', '--pagesize', '4096',
            '--identifier', identifier, '--entitlements', ent, target,
        )

    # 1. erhai-osk daemon -> /Library/Application Support/ErhaiOSK/erhai-osk
    agent_bin = args.out / OSK_BIN_REL
    link('erhai-osk', agent_bin)
    sign_4k(agent_bin, 'org.erhai.osk', {'com.apple.private.accessibility.visuals': True})
    run('codesign', '--verify', '--strict', agent_bin)

    # 2. LaunchAgents -> /Library/LaunchAgents/*.plist
    agents_dir = args.out / 'Library/LaunchAgents'
    agents_dir.mkdir(parents=True, exist_ok=True)
    for plist_path in sorted(osk_src.glob('*.plist')):
        text = plist_path.read_text()
        if plist_path.name == 'org.erhai.osk.plist':
            text = text.replace('/usr/local/libexec/erhai-osk', '/' + OSK_BIN_REL)
        dst = agents_dir / plist_path.name
        dst.write_text(text)
        dst.chmod(0o644)

    # 3. ErhaiTouchKeyboard.app -> /Library/Input Methods/ErhaiTouchKeyboard.app
    app_dir = args.out / APP_REL
    tk_bin = app_dir / 'Contents/MacOS' / NAME
    link('TouchKeyboard', tk_bin, 'AppKit', 'ApplicationServices', 'InputMethodKit', 'QuartzCore', 'SkyLight', use_stubs=True)
    info = dict(
        CFBundleDevelopmentRegion='en',
        CFBundleDisplayName=TITLE['en'],
        CFBundleExecutable=NAME,
        CFBundleIdentifier=IDENTIFIER,
        CFBundleName=TITLE['en'],
        CFBundlePackageType='APPL',
        CFBundleShortVersionString='1.3.0',
        CFBundleVersion='1',
        LSMinimumSystemVersion='14.0',
        LSUIElement=True,
        InputMethodType='palette',
        ComponentInvisibleInSystemUI=True,
        InputMethodConnectionName=f'{IDENTIFIER}_Connection',
        InputMethodServerControllerClass='TouchKeyboardController',
        tsInputMethodCharacterRepertoireKey=['Latn'],
    )
    info_path = app_dir / 'Contents/Info.plist'
    info_path.write_bytes(plistlib.dumps(info))
    info_path.chmod(0o644)
    for lang, title in TITLE.items():
        strings_path = app_dir / f'Contents/Resources/{lang}.lproj/InfoPlist.strings'
        strings_path.parent.mkdir(parents=True, exist_ok=True)
        strings_path.write_bytes(plistlib.dumps({'CFBundleDisplayName': title, 'CFBundleName': title}))
        strings_path.chmod(0o644)

    sign_4k(
        app_dir,
        IDENTIFIER,
        {
            'com.apple.developer.hid.virtual.device': True,
            'com.apple.private.SkyLight.accessibility.ui': True,
            'com.apple.private.tcc.allow': ['kTCCServiceAccessibility'],
        },
    )
    run('codesign', '--verify', '--deep', '--strict', app_dir)
    run('lipo', '-archs', agent_bin)
    run('lipo', '-archs', tk_bin)

    trust = {
        'pagesize': 4096,
        'erhai_osk_rel': OSK_BIN_REL,
        'erhai_osk_cdhash': cdhash_of(agent_bin),
        'erhai_osk_sha256': hashlib.sha256(agent_bin.read_bytes()).hexdigest(),
        'touchkeyboard_rel': f'{APP_REL}/Contents/MacOS/{NAME}',
        'touchkeyboard_cdhash': cdhash_of(tk_bin),
        'touchkeyboard_sha256': hashlib.sha256(tk_bin.read_bytes()).hexdigest(),
    }
    (args.out / 'osk-trust.json').write_text(json.dumps(trust, indent=2) + '\n')
    print('=== OSK bundle ready ===')
    print(json.dumps(trust, indent=2))


if __name__ == '__main__':
    main()

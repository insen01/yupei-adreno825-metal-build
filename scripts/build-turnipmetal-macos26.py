#!/usr/bin/env python3
"""Build TurnipMetal v1.3.0 (arm64e, 4 KiB page-signed) for Xiaomi Pad 8 (yupei, SM8735, Adreno 825, chip_id 0x44030000)
natively on a macOS 26 Apple Silicon GitHub Actions runner."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request

OPTIONS = (
    'gallium-drivers= vulkan-drivers=freedreno platforms= glx=disabled egl=disabled gbm=disabled opengl=false '
    'gles1=disabled gles2=disabled llvm=disabled shared-glapi=disabled xmlconfig=disabled shader-cache=disabled '
    'tools= build-tests=false video-codecs= vulkan-layers= libunwind=disabled lmsensors=disabled valgrind=disabled '
    'expat=disabled zstd=disabled display-info=disabled xlib-lease=disabled default_library=static'
).split()
LIBRARY = 'src/freedreno/vulkan/libvulkan_freedreno.a'
TABLES = ('tu_entrypoints.cc', 'vk_common_entrypoints.c', 'vk_cmd_enqueue_entrypoints.c', 'wsi_common_entrypoints.c')
GENERATION = '<A8XX>'
LLVM_LIBRARIES = (
    'BitReader', 'ScalarOpts', 'TransformUtils', 'Analysis', 'ProfileData', 'Core',
    'Remarks', 'BitstreamReader', 'BinaryFormat', 'TargetParser', 'Support', 'Demangle',
)
PRINCIPAL = '_OBJC_CLASS_$_TurnipMetalDevice'
IOGPU_TBD = """--- !tapi-tbd
tbd-version:     4
targets:         [ arm64e-macos ]
install-name:    '/System/Library/PrivateFrameworks/IOGPU.framework/Versions/A/IOGPU'
exports:
  - targets:         [ arm64e-macos ]
    objc-classes:    [ IOGPUMetalDevice ]
...
"""

A825_MESA_PATCH = """From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001
From: yupei-macos <yupei@localhost>
Date: Fri, 2 Jan 2027 00:00:00 +0800
Subject: [PATCH] freedreno: add KGSL chip_id 0x44030000 for Adreno 825 (SM8735)

---
 src/freedreno/common/freedreno_devices.py | 1 +
 1 file changed, 1 insertion(+)

diff --git a/src/freedreno/common/freedreno_devices.py b/src/freedreno/common/freedreno_devices.py
--- a/src/freedreno/common/freedreno_devices.py
+++ b/src/freedreno/common/freedreno_devices.py
@@ -1565,6 +1565,7 @@ add_gpus([
 
 add_gpus([
         GPUId(chip_id=0xffff44030000, name="Adreno (TM) 825"),
+        GPUId(chip_id=0x44030000, name="Adreno (TM) 825"), # KGSL
     ], A6xxGPUInfo(
         CHIP.A8XX,
         [a7xx_base, a7xx_gen3, a8xx_base, a8xx_gen1, a8xx_vpc_cache_med],
-- 
2.43.0
"""


def run(*args, **kwargs):
    cmd = [str(a) for a in args]
    print('+', shlex.join(cmd), flush=True)
    return subprocess.run(cmd, check=True, **kwargs)


def output_of(*args, **kwargs):
    cmd = [str(a) for a in args]
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True, **kwargs).stdout


def mirror(sources, target):
    for stale in {p for p in target.rglob('*') if p.is_file() or p.is_symlink()} - {target / name for name in sources}:
        stale.unlink()
    for name, source in sources.items():
        copy = target / name
        if not copy.is_file() or copy.read_bytes() != source.read_bytes():
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, copy)
            os.utime(copy)


def patch_turnipmetal_for_a825(repo: Path):
    # 1. shader_abi.h: chipID = 0x44030000 (SM8735 Adreno 825)
    abi = repo / 'shader_abi.h'
    s = abi.read_text()
    old = 'constexpr uint32_t chipID = 0x44050001;'
    new = 'constexpr uint32_t chipID = 0x44030000;'
    if new not in s:
        assert old in s, 'shader_abi.h chipID anchor missing'
        abi.write_text(s.replace(old, new, 1))
        print('patched shader_abi.h -> 0x44030000')

    # 2. driver/Capabilities.mm: productName -> @"825"
    cap = repo / 'driver/Capabilities.mm'
    s = cap.read_text()
    old = '- (NSString *)productName { return @"830"; }'
    new = '- (NSString *)productName { return @"825"; }'
    if new not in s:
        assert old in s, 'Capabilities.mm productName anchor missing'
        cap.write_text(s.replace(old, new, 1))
        print('patched driver/Capabilities.mm -> @"825"')

    # 3. driver/Plugin.mm: keep WindowServer surfaces plain for yupei GopFramebuffer CPU scanout
    plug = repo / 'driver/Plugin.mm'
    s = plug.read_text()
    old = '    if (!strcmp(getprogname(), "WindowServer")) return;'
    new = '    // yupei GOP framebuffer CPU scanout: keep WindowServer surfaces plain too.'
    if old in s:
        plug.write_text(s.replace(old, new, 1))
        print('patched driver/Plugin.mm -> plain WindowServer surfaces for GOP scanout')

    # 4. mesa/0071-freedreno-add-a825-kgsl-chip-id.patch + mesa/series
    p71 = repo / 'mesa/0071-freedreno-add-a825-kgsl-chip-id.patch'
    p71.write_text(A825_MESA_PATCH)
    series = repo / 'mesa/series'
    st = series.read_text()
    if p71.name not in st:
        if not st.endswith('\n'):
            st += '\n'
        series.write_text(st + p71.name + '\n')
        print('added', p71.name, 'to mesa/series')


def fetch_mesa(repo: Path, store: Path):
    pin = tomllib.loads((repo / 'pins/mesa.lock.toml').read_text())['source']
    commit = pin['commit']
    if not store.is_dir():
        run('git', 'init', '-q', store)
    if subprocess.run(['git', '-C', store, 'cat-file', '-e', commit + '^{commit}'], stderr=subprocess.DEVNULL).returncode != 0:
        mirror_url = 'https://chromium.googlesource.com/external/gitlab.freedesktop.org/mesa/mesa'
        if subprocess.run(['git', '-C', store, 'fetch', '-q', '--depth=1', mirror_url, commit]).returncode != 0:
            run('git', '-C', store, 'fetch', '-q', '--depth=1', pin['url'], commit)
    return commit


def prepare_mesa(repo: Path, store: Path, tree: Path, commit: str):
    series = repo / 'mesa/series'
    patches = [series.parent / line for line in series.read_text().splitlines() if line and not line.startswith('#')]
    stamp, wanted = tree.with_name(tree.name + '.series'), commit + ''.join(p.read_text() for p in patches)
    if not stamp.is_file() or stamp.read_text() != wanted:
        tree.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tree.parent) as fresh:
            fresh = Path(fresh)
            with subprocess.Popen(['git', '-C', store, 'archive', commit], stdout=subprocess.PIPE) as archive:
                run('tar', '-x', '-C', fresh, stdin=archive.stdout)
                archive.wait()
                assert archive.returncode == 0
            for patch in patches:
                run('patch', '--batch', '--forward', '--fuzz=0', '-s', '-p1', '-d', fresh, '-i', patch)
            mirror({p.relative_to(fresh): p for p in fresh.rglob('*') if p.is_file()}, tree)
        stamp.write_text(wanted)
    mirror(
        {
            Path('shader_abi.h'): repo / 'shader_abi.h',
            Path('nir_commands.h'): repo / 'nir_commands.h',
            Path('backend/gpu_abi.h'): repo / 'gpu_abi.h',
            **{Path('backend', f.name): f for f in (repo / 'backend').iterdir() if f.is_file()},
        },
        tree / 'src/freedreno/vulkan/darwin',
    )


class Symbols:
    def __init__(self, names):
        self.by_function = {}
        for name in names:
            mangled = re.match(r'_Z(\d+)(.*)', name)
            function = mangled[2][:int(mangled[1])] if mangled else name
            self.by_function.setdefault(function, set()).add(name)

    def has(self, function, variant):
        start = f'_Z{len(function)}{function}'
        instance = f'{start}IL4chip{variant[2]}E' if variant else None
        return any(
            name.startswith(instance) if instance else name == function or not name.startswith(start + 'I')
            for name in self.by_function.get(function, ())
        )


class MesonBuild:
    def __init__(self, tree: Path, directory: Path, options, llvm_nm: Path, llvm_ar: Path, cross=None, native=None, jobs='8'):
        self.tree, self.directory = tree, directory
        self.nm, self.ar, self.prefix = llvm_nm, llvm_ar, '_'
        stamp = directory / '.options'
        wanted = '\n'.join([*OPTIONS, *options, cross.read_text() if cross else '', native.read_text() if native else ''])
        if not stamp.is_file() or stamp.read_text() != wanted:
            shutil.rmtree(directory, ignore_errors=True)
            run('meson', 'setup', '--wrap-mode=nodownload', directory, tree,
                *(['--cross-file', cross] if cross else []),
                *(['--native-file', native] if native else []),
                *('-D' + o for o in [*OPTIONS, *options]))
            stamp.write_text(wanted)
        run('ninja', '-C', directory, '-j' + jobs, LIBRARY)
        self.commands = {}
        for entry in json.loads((directory / 'compile_commands.json').read_text()):
            self.commands.setdefault(Path(entry['file']).name, entry)

    def symbols(self, which, *files):
        text = output_of(self.nm, which, '--format=posix', *files, cwd=self.directory, stderr=subprocess.DEVNULL)
        return {line.split()[0].removeprefix(self.prefix) for line in text.splitlines() if line and not line.endswith(':')}

    def compile(self, source: Path, like: str, output: Path, *options):
        command = shlex.split(self.commands[like]['command'])
        for opt, val in (('-o', output), ('-MF', output.with_suffix('.d')), ('-MQ', output), ('-c', source)):
            command[command.index(opt) + 1] = str(val)
        run(*command, *options, cwd=self.directory)
        return output

    def flags(self):
        command = shlex.split(self.commands['tu_shader.cc']['command'])
        return ''.join(
            f'-isystem{(self.directory / a[2:]).resolve()}\n' if a.startswith('-I') else f'{a}\n'
            for a in command if a.startswith(('-I', '-D'))
        )

    def archive(self, target: Path, vulkan: bool):
        shutil.rmtree(target.parent, ignore_errors=True)
        generated = target.parent / 'generated'
        generated.mkdir(parents=True)
        objects = [Path(line.strip()) for line in output_of('ninja', '-C', self.directory, '-t', 'query', LIBRARY).splitlines()
                   if line.endswith('.o')]
        tables = [o for o in objects if o.name.removesuffix('.o').endswith(TABLES)]
        rest = [self.directory / o for o in objects if o not in tables]
        defined = Symbols(self.symbols('--defined-only', *rest))

        made = []
        for table in TABLES:
            text = (self.directory / self.commands[table]['file']).read_text()
            text = re.sub(r'\.(\w+) = (\w+)(<A\dXX>)?,', lambda m: m[0] if defined.has(m[2], m[3]) else f'.{m[1]} = NULL,', text)
            (generated / table).write_text(text)
            made.append(self.compile(generated / table, table, generated / (table + '.o')))
        if vulkan:
            made.append(self.vulkan(defined, generated / 'vulkan.cc'))
        run(self.ar, 'rcs', target, *rest, *made)
        return target

    def vulkan(self, defined, source: Path):
        sys.path.insert(0, str(self.tree / 'src/vulkan/util'))
        from vk_entrypoints import get_entrypoints_from_xml
        lines = ['#include "tu_common.h"', '#include "vk_common_entrypoints.h"', 'extern "C" {']
        for entry in get_entrypoints_from_xml([str(self.tree / 'src/vulkan/registry/vk.xml')], False):
            if entry.alias or entry.guard or not (entry.is_device_entrypoint() or entry.is_physical_device_entrypoint()):
                continue
            names = [entry.name, *(alias.name for alias in entry.aliases)]
            for function, variant in [(f'{prefix}_{name}', variant) for prefix, variant in (('tu', GENERATION), ('tu', ''), ('vk_common', ''))
                                      for name in names]:
                if defined.has(function, variant):
                    lines.append(f'VKAPI_ATTR {entry.return_type} VKAPI_CALL vk{entry.name}({entry.decl_params()}) '
                                 f'{{ return {function}{variant}({entry.call_params()}); }}')
                    break
        source.write_text('\n'.join([*lines, '}', '']))
        return self.compile(source, 'tu_entrypoints.cc', source.with_suffix('.o'))


def write_darwin_cross(output: Path, sdk: Path, clang: Path, clangxx: Path, llvm_ar: Path):
    flags = ['-target', 'arm64e-apple-macos14.0', '-isysroot', str(sdk), '-fstack-protector-strong']
    cross = output / 'darwin.cross'
    cross.write_text(
        f"[binaries]\n"
        f"c = '{clang}'\n"
        f"cpp = '{clangxx}'\n"
        f"objc = '{clang}'\n"
        f"ar = '{llvm_ar}'\n"
        f"pkg-config = '/usr/bin/false'\n"
        f"[host_machine]\n"
        f"system = 'darwin'\ncpu_family = 'aarch64'\ncpu = 'arm64'\nendian = 'little'\n"
        f"[properties]\nneeds_exe_wrapper = true\n"
        f"[built-in options]\n"
        + ''.join(f'{k}_args = {flags!r}\n{k}_link_args = {flags!r}\n' for k in ('c', 'cpp', 'objc'))
    )
    return cross


def build_backend(repo: Path, work: Path, sdk: Path, clang: Path, clangxx: Path, llvm_nm: Path, llvm_ar: Path, jobs: str):
    out = work / 'backend'
    out.mkdir(parents=True, exist_ok=True)
    commit = fetch_mesa(repo, work / 'mesa-git')
    tree = out / 'mesa'
    prepare_mesa(repo, work / 'mesa-git', tree, commit)

    release = ['buildtype=release', 'b_ndebug=true']
    checked = ['buildtype=debugoptimized']
    without_kernel = 'freedreno-kmds=wsl'

    # Host (arm64 macOS) compiler to generate builtin_shaders.h
    # Disable pkg-config so Meson does not auto-detect Homebrew libraries (e.g. spirv-tools)
    native = out / 'darwin.native'
    nflags = ['-isysroot', str(sdk)]
    native.write_text(
        f"[binaries]\nc = '{clang}'\ncpp = '{clangxx}'\nobjc = '{clang}'\nar = '{llvm_ar}'\npkg-config = '/usr/bin/false'\n"
        f"[built-in options]\n"
        + ''.join(f'{k}_args = {nflags!r}\n{k}_link_args = {nflags!r}\n' for k in ('c', 'cpp', 'objc'))
    )
    host = MesonBuild(tree, out / 'build-host-compiler', [without_kernel, *checked], llvm_nm, llvm_ar, native=native, jobs=jobs)
    host_lib = host.archive(out / 'host-compiler/libturnip.a', vulkan=False)
    bs_src = tree / 'src/freedreno/vulkan/darwin/backend/builtin_shaders.cc'
    bs_obj = host.compile(bs_src, 'tu_shader.cc', out / 'builtin-shaders.o', '-std=c++20')
    bs_bin = out / 'builtin-shaders'
    run(clangxx, '-isysroot', sdk, bs_obj, host_lib, '-lz', '-lm', '-lpthread', '-o', bs_bin)
    bs_hdr = out / 'builtin_shaders.h'
    bs_hdr.write_text(output_of(bs_bin))

    cross = write_darwin_cross(out, sdk, clang, clangxx, llvm_ar)
    compiler = MesonBuild(tree, out / 'build-compiler', [without_kernel, *release], llvm_nm, llvm_ar, cross=cross, jobs=jobs)
    compiler.archive(out / 'compiler/libturnip.a', vulkan=False)
    (out / 'compiler/flags').write_text(compiler.flags())

    driver = MesonBuild(
        tree, out / 'build-driver',
        ['freedreno-kmds=darwin', f'turnip-builtin-shaders={bs_hdr}', *release],
        llvm_nm, llvm_ar, cross=cross, jobs=jobs,
    )
    driver.archive(out / 'driver/libadreno.a', vulkan=True)
    (out / 'driver/flags').write_text(f'-isystem{tree / "include"}\n')
    return tree, out


def download_llvm(repo: Path, llvm_dir: Path):
    lock = tomllib.loads((repo / 'pins/metal-compiler.lock.toml').read_text())['llvm']
    url_tpl = lock['url']
    llvm_dir.mkdir(parents=True, exist_ok=True)
    for name, expected in lock['sha256'].items():
        stamp = llvm_dir / f'{name}.sha256'
        if stamp.is_file() and stamp.read_text().strip() == expected and (llvm_dir / name).is_dir():
            continue
        tarball = llvm_dir / f'{name}-{lock["version"]}.src.tar.xz'
        if not tarball.is_file():
            url = url_tpl.format(name=name)
            print('downloading', url, flush=True)
            urllib.request.urlretrieve(url, tarball)
        got = hashlib.sha256(tarball.read_bytes()).hexdigest()
        assert got == expected, f'{tarball}: sha256 {got} != {expected}'
        dst = llvm_dir / name
        shutil.rmtree(dst, ignore_errors=True)
        dst.mkdir()
        run('tar', '-xf', tarball, '--strip-components=1', '-C', dst)
        tarball.unlink()
        stamp.write_text(expected)


def build_compiler(repo: Path, work: Path, backend_out: Path, sdk: Path, sdk_ver: str, clang: Path, clangxx: Path, ld: Path, llvm_ar: Path, llvm_ranlib: Path, jobs: str):
    root = work / 'compiler'
    root.mkdir(parents=True, exist_ok=True)
    llvm_src = root / 'llvm'
    download_llvm(repo, llvm_src)

    # 1. Native arm64 llvm-tblgen (exact version 21.1.8)
    native_build = root / 'llvm-native-tblgen'
    if not (native_build / 'bin/llvm-tblgen').is_file():
        native_build.mkdir(exist_ok=True)
        run(
            'cmake', '-G', 'Ninja', '-S', llvm_src / 'llvm', '-B', native_build,
            '-DCMAKE_BUILD_TYPE=Release',
            f'-DCMAKE_C_COMPILER={clang}', f'-DCMAKE_CXX_COMPILER={clangxx}',
            '-DLLVM_TARGETS_TO_BUILD=', '-DLLVM_BUILD_TOOLS=OFF', '-DLLVM_INCLUDE_TESTS=OFF',
            '-DLLVM_INCLUDE_UTILS=OFF', '-DLLVM_INCLUDE_EXAMPLES=OFF', '-DLLVM_INCLUDE_BENCHMARKS=OFF',
            '-DLLVM_INCLUDE_DOCS=OFF', '-DLLVM_ENABLE_ZLIB=OFF', '-DLLVM_ENABLE_ZSTD=OFF',
            '-DLLVM_ENABLE_LIBXML2=OFF', '-DLLVM_ENABLE_ASSERTIONS=OFF',
        )
        run('ninja', '-C', native_build, '-j' + jobs, 'llvm-tblgen')
    tblgen = native_build / 'bin/llvm-tblgen'

    # 2. arm64e LLVM bitcode static libraries
    target_flags = ['-target', 'arm64e-apple-macos26.0', '-isysroot', str(sdk), '-fstack-protector-strong']
    llvm_build = root / 'llvm-build'
    llvm_build.mkdir(exist_ok=True)
    cmake_opts = dict(
        CMAKE_SYSTEM_NAME='Darwin', CMAKE_SYSTEM_PROCESSOR='arm64', CMAKE_OSX_ARCHITECTURES='arm64e',
        CMAKE_OSX_SYSROOT=str(sdk), CMAKE_BUILD_TYPE='MinSizeRel',
        CMAKE_C_COMPILER=str(clang), CMAKE_CXX_COMPILER=str(clangxx), CMAKE_ASM_COMPILER=str(clang),
        CMAKE_AR=str(llvm_ar), CMAKE_RANLIB=str(llvm_ranlib),
        CMAKE_C_FLAGS=shlex.join(target_flags), CMAKE_CXX_FLAGS=shlex.join(target_flags),
        CMAKE_TRY_COMPILE_TARGET_TYPE='STATIC_LIBRARY',
        LLVM_TABLEGEN=str(tblgen), LLVM_HOST_TRIPLE='arm64e-apple-darwin25',
        LLVM_TARGETS_TO_BUILD='', LLVM_BUILD_TOOLS='OFF', LLVM_INCLUDE_TESTS='OFF', LLVM_INCLUDE_UTILS='OFF',
        LLVM_INCLUDE_EXAMPLES='OFF', LLVM_INCLUDE_BENCHMARKS='OFF', LLVM_INCLUDE_DOCS='OFF',
        LLVM_ENABLE_ZLIB='OFF', LLVM_ENABLE_ZSTD='OFF', LLVM_ENABLE_LIBXML2='OFF',
        LLVM_ENABLE_LIBEDIT='OFF', LLVM_ENABLE_LIBPFM='OFF', LLVM_ENABLE_ASSERTIONS='OFF',
        LLVM_ENABLE_CRASH_OVERRIDES='OFF', LLVM_ENABLE_BACKTRACES='OFF',
    )
    run('cmake', '-G', 'Ninja', '-S', llvm_src / 'llvm', '-B', llvm_build, *(f'-D{k}={v}' for k, v in cmake_opts.items()))
    run('ninja', '-C', llvm_build, '-j' + jobs, *('LLVM' + n for n in LLVM_LIBRARIES))
    llvm_libs = [llvm_build / f'lib/libLLVM{n}.a' for n in LLVM_LIBRARIES]

    # 3. Compile compiler/*.cpp and link libMetalCompiler.dylib
    turnip_comp = backend_out / 'compiler'
    includes = [f'-isystem{llvm_src / "llvm/include"}', f'-isystem{llvm_build / "include"}']
    turnip_flags = [line for line in (turnip_comp / 'flags').read_text().splitlines() if line]
    cflags = [*target_flags, '-std=c++20', '-O2', '-fno-rtti', '-fvisibility=hidden', '-Wall', *turnip_flags, *includes]
    objs_dir = root / 'objects'
    objs_dir.mkdir(exist_ok=True)
    pairs = [(src, objs_dir / (src.stem + '.o')) for src in sorted((repo / 'compiler').glob('*.cpp'))]
    with ThreadPoolExecutor(int(jobs)) as pool:
        list(pool.map(lambda p: run(clangxx, *cflags, '-c', p[0], '-o', p[1]), pairs))
    product = root / 'libMetalCompiler.dylib'
    run(
        ld, '-dylib', '-arch', 'arm64e', '-platform_version', 'macos', '26.0', sdk_ver, '-syslibroot', sdk,
        '-dead_strip', '-S', '-x', '-install_name', '@rpath/' + product.name,
        '-exported_symbol', '_MTLCompiler*', '-o', product,
        *(p[1] for p in pairs), turnip_comp / 'libturnip.a', *llvm_libs, '-lc++', '-lz', '-lSystem',
    )
    print('built compiler plugin:', product, product.stat().st_size)
    return product


def cdhash_of(binary: Path) -> str:
    import struct
    data = binary.read_bytes()
    magic, _, _, _, ncmds, _, _, _ = struct.unpack_from('<IIIIIIII', data, 0)
    assert magic == 0xfeedfacf, f'{binary}: not 64-bit Mach-O'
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
    # Cross-check with codesign -dvvv if available
    out = subprocess.run(['codesign', '-dvvv', str(binary)], capture_output=True, text=True, check=True)
    combined = out.stdout + '\n' + out.stderr
    m = re.search(r'^CDHash=([0-9a-fA-F]{40})', combined, re.MULTILINE)
    if m:
        assert m.group(1).lower() == cdhash, f'CDHash mismatch: codesign={m.group(1)} vs macho={cdhash}'
    return cdhash


def build_driver_and_bundle(repo: Path, work: Path, mesa_tree: Path, backend_out: Path, compiler_dylib: Path, out_dir: Path, sdk: Path, sdk_ver: str, clangxx: Path, ld: Path, jobs: str):
    drv_work = work / 'driver'
    objs_dir = drv_work / 'objects'
    objs_dir.mkdir(parents=True, exist_ok=True)
    flags = [
        '-target', 'arm64e-apple-macos26.0', '-isysroot', str(sdk), '-std=c++20', '-O2',
        '-fobjc-arc', '-fno-exceptions', '-fvisibility=hidden', '-fstack-protector-strong', '-Wall',
    ]
    units = sorted((repo / 'driver').rglob('*.mm'))
    with ThreadPoolExecutor(int(jobs)) as pool:
        list(pool.map(lambda u: run(clangxx, *flags, '-I', mesa_tree / 'include', '-c', u, '-o', objs_dir / (u.stem + '.o')), units))
    objs = [objs_dir / (u.stem + '.o') for u in units]

    fw_dir = drv_work / 'frameworks'
    iogpu = fw_dir / 'IOGPU.framework'
    iogpu.mkdir(parents=True, exist_ok=True)
    (iogpu / 'IOGPU.tbd').write_text(IOGPU_TBD)
    exe = drv_work / 'TurnipMetal'
    names = ['Foundation', 'CoreFoundation', 'Metal', 'IOSurface', 'IOKit', 'IOGPU']
    run(
        ld, '-arch', 'arm64e', '-platform_version', 'macos', '26.0', sdk_ver, '-syslibroot', sdk,
        '-bundle', '-dead_strip', '-exported_symbol', PRINCIPAL, '-F', fw_dir, '-S', '-o', exe,
        *objs, backend_out / 'driver/libadreno.a',
        *(arg for n in names for arg in ('-framework', n)),
        '-lobjc', '-lc++', '-lz', '-lSystem',
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    bundle = out_dir / 'TurnipMetal.bundle'
    shutil.rmtree(bundle, ignore_errors=True)
    contents = bundle / 'Contents'
    resources = contents / 'Resources'
    (contents / 'MacOS').mkdir(parents=True)
    resources.mkdir()
    shutil.copyfile(repo / 'driver/Info.plist', contents / 'Info.plist')
    shutil.copyfile(exe, contents / 'MacOS/TurnipMetal')
    (contents / 'MacOS/TurnipMetal').chmod(0o755)
    shutil.copyfile(compiler_dylib, resources / 'libAdrenoCompiler.dylib')
    (resources / 'libAdrenoCompiler.dylib').chmod(0o755)
    # compiler.identity matches metal_driver.py: sha256(unsigned plugin + shader_abi.h)
    ident = hashlib.sha256(compiler_dylib.read_bytes() + (repo / 'shader_abi.h').read_bytes()).digest()
    (resources / 'compiler.identity').write_bytes(ident)

    # Sign with 4 KiB pages for Xiaomi Pad 8 (yupei) 4 KiB XNU page tables
    run('codesign', '--force', '--sign', '-', '--pagesize', '4096', '--identifier', 'org.erhai.TurnipMetal.compiler',
        resources / 'libAdrenoCompiler.dylib')
    run('codesign', '--force', '--sign', '-', '--pagesize', '4096', '--identifier', 'org.erhai.TurnipMetal', bundle)
    run('codesign', '--verify', '--deep', '--strict', bundle)

    main_bin = contents / 'MacOS/TurnipMetal'
    comp_bin = resources / 'libAdrenoCompiler.dylib'
    trust = {
        'bundle': 'TurnipMetal.bundle',
        'chip_id': '0x44030000',
        'pagesize': 4096,
        'cdhash': cdhash_of(main_bin),
        'compiler_cdhash': cdhash_of(comp_bin),
        'main_sha256': hashlib.sha256(main_bin.read_bytes()).hexdigest(),
        'compiler_sha256': hashlib.sha256(comp_bin.read_bytes()).hexdigest(),
        'identity_sha256': ident.hex(),
    }
    (out_dir / 'trust.json').write_text(json.dumps(trust, indent=2) + '\n')
    print('=== TurnipMetal.bundle ready ===')
    print(json.dumps(trust, indent=2))
    run('lipo', '-archs', main_bin)
    run('lipo', '-archs', comp_bin)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--repo', type=Path, required=True)
    ap.add_argument('--work', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--llvm-bin', type=Path, required=True)
    ap.add_argument('--jobs', default=str(os.cpu_count() or 4))
    args = ap.parse_args()

    sdk = Path(output_of('xcrun', '--sdk', 'macosx', '--show-sdk-path').strip())
    sdk_ver = output_of('xcrun', '--sdk', 'macosx', '--show-sdk-version').strip()
    clang = Path(output_of('xcrun', '-f', 'clang').strip())
    clangxx = Path(output_of('xcrun', '-f', 'clang++').strip())
    ld = Path(output_of('xcrun', '-f', 'ld').strip())
    llvm_nm = args.llvm_bin / 'llvm-nm'
    llvm_ar = args.llvm_bin / 'llvm-ar'
    llvm_ranlib = args.llvm_bin / 'llvm-ranlib'
    print(f'SDK={sdk} ({sdk_ver}) clang={clang} ld={ld} llvm_bin={args.llvm_bin} jobs={args.jobs}')

    patch_turnipmetal_for_a825(args.repo)
    mesa_tree, backend_out = build_backend(args.repo, args.work, sdk, clang, clangxx, llvm_nm, llvm_ar, args.jobs)
    compiler_dylib = build_compiler(args.repo, args.work, backend_out, sdk, sdk_ver, clang, clangxx, ld, llvm_ar, llvm_ranlib, args.jobs)
    build_driver_and_bundle(args.repo, args.work, mesa_tree, backend_out, compiler_dylib, args.out, sdk, sdk_ver, clangxx, ld, args.jobs)


if __name__ == '__main__':
    main()

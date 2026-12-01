# Two independent bootloaders, one shared read-only _internal directory.
from pathlib import Path

root = Path(SPECPATH).parent
assets = root / '.build/assets'
common_data = [(str(root / 'frontend'), 'frontend'),
               (str(root / 'packaging/defaults.json'), 'config'),
               (str(root / 'packaging/model-catalogue.v1.json'), 'config'),
               (str(assets / 'workbench.ico'), 'assets'),
               (str(assets / 'third-party'), 'third-party'),
               (str(assets / 'build-identity.json'), 'build-info'),
               (str(root / 'packaging/requirements-win-x64.lock'), 'build-info'),
               (str(root / 'packaging/dependency-provenance.json'), 'build-info')]
# Keep the packaged onboarding on the native installer instructions.
common_data += [(str(assets / 'quick-start'), 'docs/quick-start')]

def analyze(entry):
    data = common_data[:]
    if entry == 'tray_entry.py':
        data.append((str(assets / 'replaceable/pystray'), 'replaceable/pystray'))
    return Analysis([str(root / 'packaging' / entry)], pathex=[str(root)],
        binaries=[], datas=data,
        hiddenimports=['six', 'PIL.IcoImagePlugin', 'uvicorn.logging',
                       'uvicorn.loops.asyncio', 'uvicorn.protocols.http.h11_impl',
                       'uvicorn.lifespan.on'],
        hookspath=[], runtime_hooks=[],
        excludes=['pystray', 'pytest', '_pytest', 'setuptools', 'pkg_resources', 'pip', 'tkinter',
                  'watchfiles', 'PIL._imagingft', 'PIL._imagingtk', 'PIL._imagingcms', 'PIL._avif', 'PIL._webp'],
        noarchive=False)

tray = analyze('tray_entry.py')
backend = analyze('backend_entry.py')
# Windows 10 and 11 provide these OS components. Keep CPython's VC runtime separate.
for analysis in (tray, backend):
    analysis.binaries = [
        (name, source, kind) for name, source, kind in analysis.binaries
        if Path(name).name.lower() != 'ucrtbase.dll'
        and not Path(name).name.lower().startswith(('api-ms-win-core-', 'api-ms-win-crt-'))
    ]
tray_pyz = PYZ(tray.pure)
backend_pyz = PYZ(backend.pure)

def executable(analysis, pyz, name):
    return EXE(pyz, analysis.scripts, [], exclude_binaries=True, name=name,
        debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
        console=False, disable_windowed_traceback=True,
        icon=str(assets / 'workbench.ico'), version=str(assets / (name + '.version.txt')))

tray_exe = executable(tray, tray_pyz, 'LocalAIWorkbench')
backend_exe = executable(backend, backend_pyz, 'LocalAIWorkbenchBackend')
distribution = COLLECT(tray_exe, backend_exe, tray.binaries, tray.datas,
                       backend.binaries, backend.datas, strip=False, upx=False,
                       name='LocalAIWorkbench')

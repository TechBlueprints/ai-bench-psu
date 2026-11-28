#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Print a single-file, in-memory copy of benchctl for running on a host that
has nothing installed, without writing anything there:

    python3 scripts/bundle.py | ssh <host> python3 - --direct --device /dev/ttyUSB0 probe

Only --direct makes sense this way (there is no daemon). Every module of the
package is embedded and served by an import hook, so drivers load as usual.
"""
from pathlib import Path

root = Path(__file__).resolve().parent.parent / "src"
sources = {}
for path in sorted((root / "ai_bench_psu").rglob("*.py")):
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    sources[".".join(parts)] = (is_pkg, path.read_text())
print("import importlib.abc, importlib.util, sys")
print(f"_SOURCES = {sources!r}")
print('''
class _Bundle(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name not in _SOURCES:
            return None
        return importlib.util.spec_from_loader(name, self, is_package=_SOURCES[name][0])

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        is_pkg, source = _SOURCES[module.__name__]
        if is_pkg:
            module.__path__ = []
        exec(compile(source, "<bundle>/" + module.__name__.replace(".", "/") + ".py", "exec"),
             module.__dict__)


sys.meta_path.insert(0, _Bundle())
sys.argv[0] = "benchctl"
from ai_bench_psu.cli import main
sys.exit(main())
''')

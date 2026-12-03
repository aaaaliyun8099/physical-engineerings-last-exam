"""Make newly allocated IFC GlobalIds reproducible in a self-contained task generator."""
from hashlib import sha256

def wrap(source: str, project_key: str = "") -> str:
    # Directly provided IDs and stable semantic IDs remain controlled by the
    # author. Only calls requesting a newly generated IFC ID use the local stream.
    if not isinstance(project_key,str):
        raise ValueError("project_key must be text")
    seed = sha256((project_key+"\x00"+source).encode("utf-8")).hexdigest()
    return (
        '"""Deterministic stand-alone replay of an IFC generator."""\n'
        'import itertools as _ple_itertools\n'
        'import sys as _ple_sys\n'
        'import types as _ple_types\n'
        'import uuid as _ple_uuid\n'
        'import ifcopenshell.guid as _ple_guid\n'
        f'_ple_namespace = _ple_uuid.uuid5(_ple_uuid.NAMESPACE_OID, {seed!r})\n'
        '_ple_order = _ple_itertools.count(1)\n'
        '_ple_prior = _ple_guid.new\n'
        'def _ple_new_id():\n'
        '    key = str(next(_ple_order))\n'
        '    return _ple_guid.compress(_ple_uuid.uuid5(_ple_namespace, key).hex)\n'
        'if __name__ == "__main__":\n'
        '    _ple_guid.new = _ple_new_id\n'
        '    _ple_old_main = _ple_sys.modules["__main__"]\n'
        '    _ple_main = _ple_types.ModuleType("__main__")\n'
        '    _ple_main.__file__ = __file__\n'
        '    _ple_sys.modules["__main__"] = _ple_main\n'
        '    try:\n'
        f'        exec(compile({source!r}, __file__, "exec"), _ple_main.__dict__)\n'
        '    finally:\n'
        '        _ple_sys.modules["__main__"] = _ple_old_main\n'
        '        _ple_guid.new = _ple_prior\n'
    )

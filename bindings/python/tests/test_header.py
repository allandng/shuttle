"""The binding against include/shuttle/shuttle_c.h, the source of truth.

ABI mode never sees the header, so nothing else would notice a wrong constant,
a missing function, or a drifted signature. Skipped outside the repository.
"""
import pathlib
import re

import cffi
import pytest

import shuttle_ipc
from shuttle_ipc import _ffi, errors

try:
    HEADER = (pathlib.Path(__file__).resolve().parents[3]
              / "include" / "shuttle" / "shuttle_c.h")
    TEXT = HEADER.read_text(encoding="utf-8")
except (IndexError, OSError):
    pytest.skip("shuttle_c.h is not available", allow_module_level=True)

CODE = re.sub(r"/\*.*?\*/", "", TEXT, flags=re.S)
DEFINES = {
    name: int(value.strip("()"), 0)
    for name, value in re.findall(
        r"^#define SHUTTLE_(\w+)[ \t]+(\(?-?\w+\)?)[ \t]*$", CODE, flags=re.M)
}


def declarations(source):
    """{function name: cffi type} for every function declared in ``source``."""
    ffi = cffi.FFI()
    ffi.cdef(source)
    found = {}
    for name in set(re.findall(r"\b(shuttle_\w+)\s*\(", source)):
        prototype = re.search(
            r"([\w*]+(?:\s*\*)?)\s*\b{}\s*(\([^;]*\));".format(name), source)
        found[name] = re.sub(r"\s+", " ", ffi.getctype(ffi.typeof(
            "{}(*){}".format(prototype.group(1), prototype.group(2)))))
    return found


def test_the_parser_found_the_header():
    assert DEFINES["ERR_NO_STATS"] == -15
    assert len(DEFINES) >= 26
    assert CODE.count("shuttle_channel* ch") >= 10


def test_every_constant_matches():
    for name, value in DEFINES.items():
        assert getattr(shuttle_ipc, name) == value, name
        assert name in shuttle_ipc.__all__


def test_every_error_code_has_its_own_exception():
    codes = [v for n, v in DEFINES.items() if n.startswith("ERR_")]
    classes = {type(errors.error_for_code(code)) for code in codes}
    assert len(classes) == len(codes)
    assert shuttle_ipc.ShuttleError not in classes
    assert all(errors.error_for_code(code).code == code for code in codes)


def test_every_function_matches():
    body = CODE[CODE.index("typedef struct shuttle_channel"):]
    body = body[:body.index("#ifdef __cplusplus")]
    header = declarations(body)
    assert len(header) == 17
    assert declarations(_ffi.CDEF) == header


def test_the_stats_struct_matches():
    ffi = cffi.FFI()
    ffi.cdef(_ffi.CDEF)
    struct = re.search(r"struct shuttle_stats \{(.*?)\}", CODE, re.S).group(1)
    fields = re.findall(r"uint64_t (\w+);", struct)
    assert tuple(fields) == shuttle_ipc.Stats._fields
    assert [name for name, _ in ffi.typeof("shuttle_stats").fields] == fields
    assert ffi.sizeof("shuttle_stats") == 8 * len(fields)

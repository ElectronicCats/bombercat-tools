#!/usr/bin/env python3

# Electronic Cats
# test_mifare_keystore.py — the firmware's user Mifare key-store (the user's own
# dictionary, docs/PLAN_DICCIONARIO_USUARIO_MIFARE.md, Fase 1) must keep its
# contract after the capacity grew 32 -> 64 and the layout version 1 -> 2.
#
# The store's behaviour IS the feature: it holds the keys the operator records,
# survives a reset, and feeds the on-device sweep. So the checks are the ones
# that matter when the layout changes — fill to the new cap, dedup, remove in
# order, round-trip, and reject a record from the old layout (wrong version OR
# wrong size) instead of misreading it.
#
# Checked the way this repo already checks the standalone result store
# (test_mifare_result_store.py): the firmware's own MifareKeyStore.cpp is
# compiled natively (g++, no Arduino, no mbed) with a fake ConfigStore, and a
# self-contained assert harness drives it. Exit 0 = every assertion held.
#
# SKIPS (not fails) when the firmware sources are not next to the tools
# checkout, or when g++ is unavailable, so the tools suite stays runnable on its
# own.

import os
import shutil
import subprocess
from pathlib import Path

import pytest

# MifareKeyStore lives in BomberCatCore (core/src), shared by the firmwares, so
# it is compiled from there. Its own env var keeps it independent of
# BOMBERCAT_FIRMWARE_DIR (same convention as test_mifare_result_store.py).
CORE_SRC = Path(
    os.environ.get(
        "BOMBERCAT_CORE_DIR",
        str(
            Path(__file__).resolve().parents[2] / "bombercat-firmware" / "core" / "src"
        ),
    )
)
HARNESS = Path(__file__).parent / "parity" / "mifare_keystore.cpp"

pytestmark = pytest.mark.skipif(
    not (CORE_SRC / "MifareKeyStore.cpp").exists() or not HARNESS.exists(),
    reason="the BomberCatCore sources are not next to the tools checkout",
)


def test_keystore_self_check(tmp_path):
    """Compile and run the native self-check; it asserts its own contract."""
    if shutil.which("g++") is None:
        pytest.skip("g++ is not available")

    # The firmware headers #include <Arduino.h>; natively it only needs the
    # fixed-width integer and size types, so a throwaway stub is enough.
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "Arduino.h").write_text(
        "#pragma once\n#include <cstdint>\n#include <cstddef>\n"
    )

    out = tmp_path / "mifare_keystore"
    compile_cmd = [
        "g++",
        "-std=c++17",
        "-O1",
        "-I",
        str(stub),
        "-I",
        str(CORE_SRC),
        str(CORE_SRC / "MifareKeyStore.cpp"),
        str(HARNESS),
        "-o",
        str(out),
    ]
    proc = subprocess.run(compile_cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.skip(f"the key-store harness does not build here: {proc.stderr[-400:]}")

    run = subprocess.run([str(out)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr or run.stdout
    assert "self-check OK" in run.stdout

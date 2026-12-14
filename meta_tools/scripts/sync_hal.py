#!/usr/bin/env python3
#
# Copyright (c) 2026 Realtek Semiconductor Corp.
# SPDX-License-Identifier: Apache-2.0
#
# Sync Ameba HAL sources, usrcfg and prebuilt blobs from a local Realtek SDK
# into nuwa. Nothing is committed; the changes land in two repos:
#   modules/hal/realtek/ameba   HAL sources, usrcfg
#   modules/hal/realtek         blobs (zephyr/blobs)
#
# * Sources: only files nuwa already has are overwritten; CMakeLists.txt and
#   Kconfig are never touched, nor are the files in KEEP_NUWA. A file nuwa has
#   that the SDK removed is an error.
#   The common/ trees in COMMON_TREES and the single files in COMMON_FILES are
#   shared by all boards and synced on every run, whatever -b selects.
#   An `#include "x.h"` new in an updated file, of a header the SDK has but
#   nuwa lacks, is reported as a warning; it is not added automatically.
# * Blobs: all boards are built first (TARGET_SOC picks the SoC) with the user's
#   config plus PLATFORM_ZEPHYR=y, kept on; a failed build writes nothing.
# Entry points: `west sync-hal` and `nuwa.py sync-hal`; the west command
# is registered by meta_tools' scripts/west-commands.yml.

import argparse
import filecmp
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from west.commands import WestCommand, CommandError
from west.manifest import Manifest
from west.util import west_topdir

# hal_realtek's location comes from the west manifest: the west entry gets it
# from do_run()'s self.manifest, a direct run finds the workspace from this
# script's location.
# So these are set in run().
HAL_PROJECT = "hal_realtek"
HAL_ROOT = None    # <hal_realtek>
AMEBA_ROOT = None  # <hal_realtek>/ameba
BLOBS_ROOT = None  # <hal_realtek>/zephyr/blobs/ameba

ZEPHYR_SYMBOL = "CONFIG_PLATFORM_ZEPHYR"
# y only in a release SDK, which ships prebuilt libs and cannot rebuild them.
RLS_SYMBOL = "CONFIG_AMEBA_RLS"

# nuwa board -> SDK soc dir (under component/soc/), SoC name, build dir.
BOARDS = {
    "amebasmart": {"soc": "amebasmart",  "soc_name": "RTL8730E",
                   "build_dir": "build_RTL8730E"},
    "amebadplus": {"soc": "amebadplus",  "soc_name": "RTL8721Dx",
                   "build_dir": "build_RTL8721Dx"},
    "amebag2":    {"soc": "amebagreen2", "soc_name": "RTL8721F",
                   "build_dir": "build_RTL8721F"},
}

# --only parts: sources/usrcfg per board, common shared, libs/images are blobs.
PARTS = ("sources", "usrcfg", "common", "libs", "images")

# Where each nuwa blob comes from.
#   libs   : (nuwa path, path under <sdk>)
#   images : (nuwa path, path under <sdk>/<build_dir>)

_SMART_AP_APP = "component/soc/amebasmart/project/project_ap/lib/application"
_SMART_AP_SOC = "component/soc/amebasmart/project/project_ap/lib/soc"
_SMART_HP = "component/soc/amebasmart/project/project_hp"
_DPLUS_KM4 = "component/soc/amebadplus/project/project_km4"
_DPLUS_KM4_APP = f"{_DPLUS_KM4}/lib/application"
_G2_KM4TZ = "component/soc/amebagreen2/project/project_km4tz"
_G2_KM4TZ_APP = f"{_G2_KM4TZ}/lib/application"

BLOB_MANIFEST = {
    "amebasmart": {
        "libs": [
            # WiFi / WHC / coex, linked by amebasmart/CMakeLists.txt (AP = CA32).
            *[(f"lib/{lib}", f"{_SMART_AP_APP}/{lib}") for lib in (
                "lib_coex_api.a", "lib_rtw_event.a",
                "lib_whc_ap.a", "lib_wifi_com_sec.a",
                "lib_wifi_rtk_app.a", "lib_wifi_whc_ipc_host.a", "lib_wpa_lite.a",
            )],
            # SoC libs (AP core). libpm.a is linked by tf-a (BL32), the rest by
            # amebasmart/CMakeLists.txt.
            *[(f"lib/{lib}", f"{_SMART_AP_SOC}/{lib}") for lib in (
                "lib_chipinfo.a", "lib_rom.a", "lib_pmc.a", "libpm.a",
            )],
            # The KM4 core builds its own lib_chipinfo.a; nuwa links both.
            ("lib/km4/lib_chipinfo.a", f"{_SMART_HP}/lib/soc/lib_chipinfo.a"),
            ("bin/floader_amebasmart.bin",
             f"{_SMART_HP}/gnu_utility/image_tool_flashloader/amebasmart_acut/"
             "floader_amebasmart.bin"),
        ],
        "images": [
            # KM0 runs on the LP core, so its image is built in project_lp.
            ("bin/km0_image2_all.bin", "build/project_lp/image/km0_image2_all.bin"),
            # The KM4 bootloader; the SDK publishes it as <build_dir>/boot.bin.
            ("bin/km4_boot_all.bin",   "boot.bin"),
            ("bin/km4_image2_all.bin", "build/project_hp/image/km4_image2_all.bin"),
        ],
    },
    "amebadplus": {
        "libs": [
            # WiFi / WHC / coex, linked by amebadplus/CMakeLists.txt (AP = KM4).
            # lib_usbd.a is left to the USB owner, paired with common/usb.
            *[(f"lib/{lib}", f"{_DPLUS_KM4_APP}/{lib}") for lib in (
                "lib_coex_api.a", "lib_rtw_event.a", "lib_whc_ap.a",
                "lib_wifi_com_sec.a", "lib_wifi_rtk_app.a",
                "lib_wifi_whc_ipc_host.a", "lib_wpa_lite.a",
            )],
            # SoC libs, KM4 core.
            *[(f"lib/{lib}", f"{_DPLUS_KM4}/lib/soc/{lib}") for lib in (
                "lib_bootloader.a", "lib_chipinfo.a", "lib_pmc.a",
            )],
            ("bin/floader_amebadplus.bin",
             f"{_DPLUS_KM4}/gnu_utility/image_tool_flashloader/amebadplus_acut/"
             "floader_amebadplus.bin"),
        ],
        "images": [
            # Coex links into KM0 on dplus.
            ("bin/km0_image2_all.bin", "build/project_km0/image/km0_image2_all.bin"),
            # The KM4 bootloader; the SDK publishes it as <build_dir>/boot.bin.
            ("bin/km4_boot_all.bin",   "boot.bin"),
        ],
    },
    "amebag2": {
        "libs": [
            # WiFi / WHC / coex, linked by amebag2/CMakeLists.txt (AP = KM4TZ).
            # lib_usbd.a and lib_usbh.a are left to the USB owner, paired with common/usb.
            *[(f"lib/{lib}", f"{_G2_KM4TZ_APP}/{lib}") for lib in (
                "lib_coex_api.a", "lib_rtw_event.a", "lib_whc_ap.a",
                "lib_wifi_common.a", "lib_wifi_rtk_app.a",
                "lib_wifi_whc_ipc_host.a", "lib_wpa_lite.a",
            )],
            # SoC libs, KM4TZ core.
            *[(f"lib/{lib}", f"{_G2_KM4TZ}/lib/soc/{lib}") for lib in (
                "lib_bootloader.a", "lib_chipinfo.a", "lib_pmc.a",
            )],
            ("bin/floader_amebagreen2.bin",
             f"{_G2_KM4TZ}/gnu_utility/image_tool_flashloader/amebagreen2_acut/"
             "floader_amebagreen2.bin"),
        ],
        "images": [
            # The KM4TZ bootloader; the SDK publishes it as <build_dir>/boot.bin.
            ("bin/amebagreen2_boot.bin", "boot.bin"),
            # Coex links into KM4NS (the NP) on g2.
            ("bin/km4ns_image2_all.bin", "build/project_km4ns/image/km4ns_image2_all.bin"),
        ],
    },
}

# smart with CONFIG_IMG2_FLASH=y: these go to bin/img2_flash/ (merge_bin.py --img2-flash).
IMG2_FLASH_IMAGES = ("bin/km4_boot_all.bin", "bin/km4_image2_all.bin")


# --------------------------------------------------------------------------- #
# Change detection
# --------------------------------------------------------------------------- #

# The bootloader embeds __DATE__/__TIME__.
_TIME_RE = re.compile(rb"\b\d{2}:\d{2}:\d{2}\b")
_DATE_RE = re.compile(rb"\b[A-Z][a-z]{2} [ \d]\d \d{4}\b")


def stable_hash(path: Path) -> str:
    """Content hash ignoring what changes on every rebuild: `ar` member
    timestamps and the bootloader's build date/time.
    """
    if path.suffix == ".a":
        try:
            res = subprocess.run(["ar", "p", str(path)], capture_output=True)
            if res.returncode == 0:
                return hashlib.sha256(res.stdout).hexdigest()
        except (OSError, subprocess.SubprocessError):
            pass  # fall through to raw bytes
        return hashlib.sha256(path.read_bytes()).hexdigest()
    data = path.read_bytes()
    data = _TIME_RE.sub(b"HH:MM:SS", data)
    data = _DATE_RE.sub(b"Mmm DD YYYY", data)
    return hashlib.sha256(data).hexdigest()


def copy_file(src: Path, dst: Path, apply: bool) -> str:
    """Copy src->dst if the content really differs; returns "missing",
    "unchanged" or "updated"."""
    if not src.is_file():
        return "missing"
    if dst.exists() and (filecmp.cmp(src, dst, shallow=False)
                         or stable_hash(src) == stable_hash(dst)):
        return "unchanged"
    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return "updated"


def report(label: str, updated, missing=(), apply=True) -> bool:
    """One summary line, then the changed files and any errors."""
    if updated:
        print(f"{label}: {len(updated)} " + ("updated" if apply else "to be updated"))
    else:
        print(f"{label}: up to date")
    for rel in updated:
        print(f"    {rel}")
    for rel in missing:
        print(f"    [ERROR] missing in SDK: {rel}")
    return not missing


# --------------------------------------------------------------------------- #
# SDK interaction
# --------------------------------------------------------------------------- #

SDK_ENV = None  # set by load_sdk_env()


def load_sdk_env(sdk_root: Path) -> bool:
    """Source the SDK's env.sh once (prebuilts PATH, SDK venv) and keep it."""
    global SDK_ENV
    res = subprocess.run(["bash", "-c", "source ./env.sh >&2 && env -0"],
                         cwd=str(sdk_root), capture_output=True, text=True)
    env = dict(kv.split("=", 1) for kv in res.stdout.split("\0") if "=" in kv)
    if res.returncode != 0 or "VIRTUAL_ENV" not in env:
        print(res.stderr.rstrip(), file=sys.stderr)
        print(f"error: `source {sdk_root}/env.sh` failed", file=sys.stderr)
        return False
    SDK_ENV = env
    return True


def run_ameba(sdk_root: Path, soc_name: str, extra, capture=False):
    """Run ameba.py; TARGET_SOC picks the SoC without writing soc_info.json."""
    sys.stdout.flush()
    return subprocess.run(["python", "ameba.py", *extra],
                          env={**SDK_ENV, "TARGET_SOC": soc_name},
                          cwd=str(sdk_root), text=True, capture_output=capture)


def read_config(sdk_root: Path, board: str):
    """{symbol: value} of build_<SoC>/menuconfig/.config, or None if absent."""
    # Read as text: `menuconfig --get` would write soc_info.json.
    path = sdk_root / BOARDS[board]["build_dir"] / "menuconfig" / ".config"
    if not path.is_file():
        return None
    return dict(re.findall(r"^(CONFIG_\w+)=(.*)$", path.read_text(), re.MULTILINE))


def img2_flash(board: str, cfg) -> bool:
    """True if smart's KM4 images belong in bin/img2_flash/."""
    return board == "amebasmart" and cfg.get("CONFIG_IMG2_FLASH") == "y"


def check_config(board: str, sdk_root: Path, parts, args):
    """The blob parts to sync for board, or None if its SDK config fails."""
    soc_name = BOARDS[board]["soc_name"]
    cfg = read_config(sdk_root, board)
    if cfg is None:
        print(f"{board} config: [ERROR] SDK not configured for {soc_name}; "
              f"run `ameba.py menuconfig {soc_name}` in the SDK first")
        return None
    blob_parts = [p for p in ("libs", "images") if p in parts]
    ok = True
    if "libs" in blob_parts and cfg.get(RLS_SYMBOL) == "y":
        blob_parts.remove("libs")
        if args.only:  # libs was asked for explicitly
            print(f"{board} config: [ERROR] a release SDK ({RLS_SYMBOL}=y) "
                  "does not rebuild the libs; drop libs from --only")
            ok = False
        else:
            print(f"{board} libs: skipped, a release SDK does not rebuild the "
                  "libs; the libs in nuwa are kept")
    if ok and args.no_build:
        build_dir = sdk_root / BOARDS[board]["build_dir"]
        srcs = [sdk_root / s for _d, s in BLOB_MANIFEST[board]["libs"]
                if "libs" in blob_parts]
        srcs += [build_dir / s for _d, s in BLOB_MANIFEST[board]["images"]
                 if "images" in blob_parts]
        for src in srcs:
            if not src.is_file():
                print(f"{board} blobs: [ERROR] not built: {src.relative_to(sdk_root)}")
                ok = False
    if ok and "images" in blob_parts and img2_flash(board, cfg):
        print(f"{board} images: CONFIG_IMG2_FLASH=y, KM4 boot/image2 go to bin/img2_flash/")
    return blob_parts if ok else None


def enable_zephyr(board: str, sdk_root: Path, apply: bool) -> bool:
    """Set PLATFORM_ZEPHYR=y in the SDK config if it is not, and keep it on."""
    if read_config(sdk_root, board).get(ZEPHYR_SYMBOL) == "y":
        return True
    if not apply:
        print(f"{board} config: would set {ZEPHYR_SYMBOL}=y")
        return True
    res = run_ameba(sdk_root, BOARDS[board]["soc_name"],
                    ["menuconfig", "--set", f"{ZEPHYR_SYMBOL}=y"], capture=True)
    if (read_config(sdk_root, board) or {}).get(ZEPHYR_SYMBOL) != "y":
        print(f"{board} config: [ERROR] cannot set {ZEPHYR_SYMBOL}=y")
        print((res.stdout + res.stderr).rstrip())
        return False
    print(f"{board} config: set {ZEPHYR_SYMBOL}=y (kept on)")
    return True


# --------------------------------------------------------------------------- #
# Source trees
# --------------------------------------------------------------------------- #

# Same name on both sides, but different build systems.
_NEVER_SYNC = {"CMakeLists.txt", "Kconfig"}

# Files that knowingly differ from the SDK and must keep nuwa's copy:
# path under modules/hal/realtek/ameba -> why. Each one is reported on every
# run; drop the entry once the file is reconciled with the SDK.
KEEP_NUWA = {
    "usrcfg/amebadplus/ameba_boot_trustzonecfg.c":
        "TF-M BL2 MPC config, the SDK copy is the FreeRTOS SAU config",
    "usrcfg/amebag2/ameba_boot_trustzonecfg.c":
        "TF-M BL2 MPC config, the SDK copy is the FreeRTOS SAU config",
}

# Shared by all boards: nuwa dir under modules/hal/realtek/ameba -> dir under <sdk>.
# Only dirs that match the SDK one to one are listed.
COMMON_TREES = [
    ("common/at_cmd",             "component/at_cmd"),
    # common/bluetooth, left out:
    #   rtk_coex/: nuwa's own Zephyr implementation.
    #   driver/inc/dlist.h: nuwa's Apache-2.0 rewrite of the SDK's GPL-derived os_wrapper dlist.h.
    #   driver/platform/amebad/: out of scope.
    ("common/bluetooth/driver/hci",     "component/bluetooth/driver/hci"),
    ("common/bluetooth/driver/inc/hci", "component/bluetooth/driver/inc/hci"),
    *[(f"common/bluetooth/driver/platform/{soc}",
       f"component/bluetooth/driver/platform/{soc}")
      for soc in ("amebadplus", "amebagreen2", "amebasmart")],
    ("common/bluetooth/osif",     "component/bluetooth/osif"),
    ("common/crashdump/include",  "component/soc/common/crashdump/include"),
    ("common/include",            "component/soc/common/include"),
    ("common/os_wrapper/include", "component/os/os_wrapper/include"),
    ("common/rtk_coex/source",    "component/rtk_coex"),
]

# Shared single files, for dirs where only some files match the SDK:
# nuwa dir under modules/hal/realtek/ameba -> (dir under <sdk>, files).
# Add a file once nuwa's copy and the SDK's agree (license header included).
COMMON_FILES = {
    # Left out:
    #   ameba_wificfg.c: nuwa's own Zephyr copy; the SDK has one per SoC in usrcfg.
    #   ameba_wificfg_common.h: in component/soc/usrcfg/common in the SDK.
    #   rtw_autoconf.h: nuwa's own trimmed copy.
    #   wifi_feature_dis_antdiv.c: nuwa's own Zephyr stubs, unrelated to the SDK's.
    "common/wifi/source": ("component/wifi/api", (
        "wifi_api.h",
        "wifi_api_event.h",
        "wifi_api_ext.h",
        "wifi_api_types.h",
    )),
}
# Not synced here:
#   common/usb and lib_usbd.a/lib_usbh.a: maintained by the USB owner as a pair.


def sdk_removed(sdk_dir: Path, rels) -> list:
    """Of the files the SDK lacks, those its git history once had (removed or
    renamed); the rest are nuwa's own."""
    rels = list(rels)
    if not rels:
        return []
    res = subprocess.run(
        ["git", "log", "--format=", "--name-only", "--relative", "--", *map(str, rels)],
        cwd=str(sdk_dir), text=True, capture_output=True)
    if res.returncode != 0:
        print(f"    [ERROR] git log failed in {sdk_dir}: {res.stderr.strip()}")
        return rels
    seen = set(res.stdout.split())
    return [r for r in rels if str(r) in seen]


_INCLUDE_RE = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.MULTILINE)


def _includes(path: Path) -> set:
    """The `#include "x.h"` names of path, empty if it does not exist."""
    if not path.is_file():
        return set()
    return set(_INCLUDE_RE.findall(path.read_text(errors="replace")))


def note_synced(synced: list, src: Path, dst: Path) -> None:
    """Record an updated file as (SDK copy, includes of nuwa's old copy);
    call it before dst is overwritten."""
    synced.append((src, _includes(dst)))


def sync_tree(label: str, nuwa_dir: Path, sdk_dir: Path, apply: bool,
              synced: list) -> bool:
    """Overwrite each file nuwa has with the SDK's copy at the same path;
    each updated file is appended to synced (see note_synced)."""
    if not nuwa_dir.is_dir():
        return True
    if not sdk_dir.is_dir():
        print(f"{label}: [ERROR] SDK path missing: {sdk_dir}")
        return False

    updated, absent, kept = [], [], []
    for path in sorted(nuwa_dir.rglob("*")):
        if not path.is_file() or path.name in _NEVER_SYNC:
            continue
        rel = path.relative_to(nuwa_dir)
        why = KEEP_NUWA.get(str(path.relative_to(AMEBA_ROOT)))
        if why:
            kept.append(f"{rel} ({why})")
            continue
        src = sdk_dir / rel
        if not src.is_file():
            absent.append(rel)
        elif not filecmp.cmp(src, path, shallow=False):
            updated.append(rel)
            note_synced(synced, src, path)
            if apply:
                shutil.copy2(src, path)
    ok = report(label, updated, sdk_removed(sdk_dir, absent), apply)
    for rel in kept:
        print(f"    [KEPT] nuwa copy: {rel}")
    return ok


def board_trees(board: str):
    """(nuwa dir, dir under <sdk>) of the per-board trees."""
    soc = BOARDS[board]["soc"]
    return [(f"{board}/source",  f"component/soc/{soc}"),
            (f"usrcfg/{board}",  f"component/soc/usrcfg/{soc}")]


def sync_source(board: str, sdk_root: Path, apply: bool, synced: list) -> bool:
    nuwa_rel, sdk_rel = board_trees(board)[0]
    return sync_tree(f"{board} source", AMEBA_ROOT / nuwa_rel,
                     sdk_root / sdk_rel, apply, synced)


def sync_usrcfg(board: str, sdk_root: Path, apply: bool, synced: list) -> bool:
    nuwa_rel, sdk_rel = board_trees(board)[1]
    return sync_tree(f"{board} usrcfg", AMEBA_ROOT / nuwa_rel,
                     sdk_root / sdk_rel, apply, synced)


def sync_files(label: str, nuwa_dir: Path, sdk_dir: Path, files, apply: bool,
               synced: list) -> bool:
    """Like sync_tree, but only for the listed files."""
    updated, missing, kept = [], [], []
    for rel in files:
        dst = nuwa_dir / rel
        why = KEEP_NUWA.get(str(dst.relative_to(AMEBA_ROOT)))
        if why:
            kept.append(f"{rel} ({why})")
            continue
        src = sdk_dir / rel
        old = _includes(dst)
        st = copy_file(src, dst, apply)
        if st == "updated":
            updated.append(rel)
            synced.append((src, old))
        elif st == "missing":
            missing.append(rel)
    ok = report(label, updated, missing, apply)
    for rel in kept:
        print(f"    [KEPT] nuwa copy: {rel}")
    return ok


def sync_common(sdk_root: Path, apply: bool, synced: list) -> bool:
    ok = True
    for nuwa_rel, sdk_rel in COMMON_TREES:
        ok = sync_tree(nuwa_rel, AMEBA_ROOT / nuwa_rel, sdk_root / sdk_rel,
                       apply, synced) and ok
    for nuwa_rel, (sdk_rel, files) in COMMON_FILES.items():
        ok = sync_files(nuwa_rel, AMEBA_ROOT / nuwa_rel, sdk_root / sdk_rel,
                        files, apply, synced) and ok
    return ok


def _file_names(*roots) -> set:
    names = set()
    for root in roots:
        for _dir, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            names.update(files)
    return names


def warn_new_headers(sdk_root: Path, boards, synced) -> None:
    """Warn about each `#include "x.h"` new in a synced file whose header the
    SDK has but nuwa lacks for that board: the file fails to build until the
    header is added by hand."""
    if not any(synced.values()):
        return
    sdk_headers = {}  # basename -> [path under <sdk>]
    for dirpath, dirs, files in os.walk(sdk_root / "component"):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "build"]
        for name in files:
            if name.endswith(".h"):
                sdk_headers.setdefault(name, []).append(
                    Path(dirpath, name).relative_to(sdk_root))
    seen = set()
    for board in boards:
        trees = (board_trees(board) + COMMON_TREES
                 + [(n, s) for n, (s, _files) in COMMON_FILES.items()])
        visible = _file_names(AMEBA_ROOT / board, AMEBA_ROOT / "common",
                              AMEBA_ROOT / "usrcfg" / board,
                              AMEBA_ROOT / "usrcfg" / "common",
                              HAL_ROOT / "zephyr")
        for src, old in synced[None] + synced[board]:
            for inc in sorted(_includes(src) - old):
                name = os.path.basename(inc)
                if name in visible:
                    continue
                sdk_rels = sdk_headers.get(name)
                if not sdk_rels:
                    continue  # not an SDK header (libc, zephyr, ...)
                # Prefer a copy in a tree nuwa mirrors: it maps to a nuwa path.
                where = next(((Path(n) / r.relative_to(s), r)
                              for r in sdk_rels for n, s in trees
                              if r.is_relative_to(s)),
                             (f"{name}, outside the synced trees", sdk_rels[0]))
                if where[0] not in seen:
                    seen.add(where[0])
                    print(f"[WARN] new header in SDK not in nuwa: {where[0]} "
                          f"(from {where[1]})")


# --------------------------------------------------------------------------- #
# Blobs
# --------------------------------------------------------------------------- #

def sync_libs(board: str, sdk_root: Path, apply: bool) -> bool:
    dst_root = BLOBS_ROOT / board
    updated, missing = [], []
    for nuwa_rel, sdk_rel in BLOB_MANIFEST[board]["libs"]:
        st = copy_file(sdk_root / sdk_rel, dst_root / nuwa_rel, apply)
        if st == "updated":
            updated.append(nuwa_rel)
        elif st == "missing":
            missing.append(sdk_rel)
    return report(f"{board} libs", updated, missing, apply)


def collect_images(board: str, sdk_root: Path, apply: bool) -> bool:
    """Copy the images of the last SDK build."""
    build_dir = sdk_root / BOARDS[board]["build_dir"]
    dst_root = BLOBS_ROOT / board
    flash = img2_flash(board, read_config(sdk_root, board))
    updated, missing = [], []
    for nuwa_rel, build_rel in BLOB_MANIFEST[board]["images"]:
        if flash and nuwa_rel in IMG2_FLASH_IMAGES:
            nuwa_rel = nuwa_rel.replace("bin/", "bin/img2_flash/", 1)
        st = copy_file(build_dir / build_rel, dst_root / nuwa_rel, apply)
        if st == "updated":
            updated.append(nuwa_rel)
        elif st == "missing":
            missing.append(f"{BOARDS[board]['build_dir']}/{build_rel}")
    return report(f"{board} images", updated, missing, apply)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def build_sdk(board: str, sdk_root: Path, parts, apply: bool) -> bool:
    """Turn PLATFORM_ZEPHYR on and build the SDK once."""
    soc_name = BOARDS[board]["soc_name"]
    if not enable_zephyr(board, sdk_root, apply):
        return False
    if not apply:
        print(f"{board} blobs: would build {soc_name} once and copy "
              + " + ".join(f"{len(BLOB_MANIFEST[board][p])} {p}" for p in parts))
        return True
    print(f"{board} blobs: building {soc_name} in the SDK ...", flush=True)
    if run_ameba(sdk_root, soc_name, ["build"]).returncode != 0:
        print("    [ERROR] SDK build failed")
        return False
    return True


def collect_blobs(board: str, sdk_root: Path, parts, apply: bool) -> bool:
    """Copy the libs/images of the last SDK build into nuwa."""
    ok = True
    if "images" in parts:
        ok = collect_images(board, sdk_root, apply) and ok
    if "libs" in parts:
        ok = sync_libs(board, sdk_root, apply) and ok
    return ok


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-s", "--sdk", type=Path, required=True,
                        help="Path to the Ameba SDK checkout (required).")
    parser.add_argument("-b", "--board", action="append", choices=sorted(BOARDS),
                        help="Board to sync (repeatable). Default: all boards.")
    parser.add_argument("--only", metavar="PARTS",
                        help="Comma list of " + ",".join(PARTS) + " (default: "
                             "all). Without libs/images the SDK config is not "
                             "read and ameba.py is not run.")
    parser.add_argument("--no-build", action="store_true",
                        help="Do not build the SDK or touch its config; copy "
                             "libs/images from its last build.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would change; write nothing and run no "
                             "SDK build.")


EPILOG = """\
The SDK must be configured first (`ameba.py menuconfig <SoC>`). Building
sets CONFIG_PLATFORM_ZEPHYR=y in the SDK config and keeps it on; if any
build fails, nothing is written.
A release SDK (CONFIG_AMEBA_RLS=y) skips libs; --only libs is an error there.
amebasmart with CONFIG_IMG2_FLASH=y writes its KM4 boot/image2 to bin/img2_flash/.

Examples:
  sync-hal -s ~/sdk
  sync-hal -s ~/sdk -b amebadplus --only libs,images --no-build
  sync-hal -s ~/sdk --only sources,usrcfg,common
"""


def find_hal_root(manifest=None):
    """abspath of hal_realtek from the west manifest: the one west passes in,
    else the workspace that contains this script. None after an error."""
    try:
        if manifest is None:
            manifest = Manifest.from_topdir(
                topdir=west_topdir(Path(__file__).resolve().parent))
    except Exception as e:  # WestNotFound, MalformedManifest, ...
        print(f"error: cannot load the west manifest: {e}", file=sys.stderr)
        return None
    try:
        hal = manifest.get_projects([HAL_PROJECT], allow_paths=False)[0]
    except ValueError:
        print(f"error: project {HAL_PROJECT} not found in the west manifest",
              file=sys.stderr)
        return None
    return Path(hal.abspath)


def run(args, manifest=None) -> int:
    global HAL_ROOT, AMEBA_ROOT, BLOBS_ROOT
    sdk_root = Path(os.path.expanduser(args.sdk)).resolve()
    if not (sdk_root / "ameba.py").is_file():
        print(f"error: {sdk_root} does not look like an Ameba SDK (no ameba.py)",
              file=sys.stderr)
        return 2
    HAL_ROOT = find_hal_root(manifest)
    if HAL_ROOT is None:
        return 2
    AMEBA_ROOT = HAL_ROOT / "ameba"
    BLOBS_ROOT = HAL_ROOT / "zephyr" / "blobs" / "ameba"
    for label, path in (("HAL sources", AMEBA_ROOT), ("blobs", BLOBS_ROOT)):
        if not path.is_dir():
            print(f"error: {label} not found at {path}; is the workspace "
                  "initialised (`west update`)?", file=sys.stderr)
            return 2
    parts = set(args.only.split(",")) if args.only else set(PARTS)
    if not parts <= set(PARTS):
        print(f"error: --only takes {','.join(PARTS)}", file=sys.stderr)
        return 2

    apply = not args.dry_run
    build = not args.no_build
    print(f"SDK: {sdk_root}"
          + ("" if apply else "   (DRY-RUN, nothing is written or built)"))

    # Check every board's SDK config and build them all before anything is written.
    boards = args.board or list(BOARDS)
    blobs = {}
    if parts & {"libs", "images"}:
        for board in boards:
            blobs[board] = check_config(board, sdk_root, parts, args)
        if None in blobs.values():
            print("\nNothing was written: fix the errors above and re-run.")
            return 1
        if apply and build and not load_sdk_env(sdk_root):
            return 2
        for board in boards:
            if build and blobs[board] and not build_sdk(board, sdk_root,
                                                        blobs[board], apply):
                print("\nNothing was written: fix the errors above and re-run.")
                return 1

    # SDK copies of the updated sources: None for common/, else per board.
    synced = {None: [], **{board: [] for board in boards}}
    ok = (sync_common(sdk_root, apply, synced[None]) if "common" in parts
          else True)
    for board in boards:
        if "sources" in parts:
            ok = sync_source(board, sdk_root, apply, synced[board]) and ok
        if "usrcfg" in parts:
            ok = sync_usrcfg(board, sdk_root, apply, synced[board]) and ok
        if blobs.get(board) and (apply or not build):  # dry-run: nothing built
            ok = collect_blobs(board, sdk_root, blobs[board], apply) and ok
    warn_new_headers(sdk_root, boards, synced)

    print("\nCheck before commit:")
    print(f"  - git -C {AMEBA_ROOT} diff: nuwa patches overwritten by the SDK?")
    print(f"  - git -C {HAL_ROOT} diff: blobs as expected?")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Ameba HAL sources, usrcfg and blobs from a local "
                    "Ameba SDK into nuwa.",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    return run(parser.parse_args(argv))


class SyncHal(WestCommand):
    '''"west sync-hal" command extension class.'''

    def __init__(self):
        super().__init__(
            "sync-hal",
            "sync HAL sources and blobs from a local Ameba SDK",
            "Sync Ameba HAL sources, usrcfg and blobs from a local Ameba SDK\n"
            "into the hal_realtek module of this workspace.")

    def do_add_parser(self, parser_adder):
        parser = parser_adder.add_parser(
            self.name, help=self.help, description=self.description,
            epilog=EPILOG.replace("sync-hal -s", f"west {self.name} -s"),
            formatter_class=argparse.RawDescriptionHelpFormatter)
        add_arguments(parser)
        return parser

    def do_run(self, args, unknown_args):
        rc = run(args, self.manifest)
        if rc:
            raise CommandError(returncode=rc)


if __name__ == "__main__":
    sys.exit(main())

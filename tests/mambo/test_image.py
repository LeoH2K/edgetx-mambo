"""Static checks on build/mambo/firmware.elf / .bin and on the XF image."""

import struct

import pytest
from elftools.elf.elffile import ELFFile
from elftools.elf.constants import SH_FLAGS

from conftest import need, ELF_PATH, BIN_PATH, XF_PATH, APP_BASE, XF_BASE

APP_END = XF_BASE                      # 720K window, sectors 3..9
SHARED = (0x10000000, 0x10000400)      # CrossfireSharedData
EDGETX_RAM = (0x20000000, 0x20015000)
XF_RAM = (0x20015000, 0x20020000)
EDGETX_CCM = (0x10000400, 0x10010000)


@pytest.fixture(scope="module")
def sections():
    need(ELF_PATH, "firmware.elf")
    with open(ELF_PATH, "rb") as f:
        elf = ELFFile(f)
        out = []
        lma = {}
        for seg in elf.iter_segments():
            if seg["p_type"] == "PT_LOAD":
                for sec in elf.iter_sections():
                    if seg.section_in_segment(sec):
                        lma[sec.name] = seg["p_paddr"] + (sec["sh_addr"] - seg["p_vaddr"])
        for sec in elf.iter_sections():
            if sec["sh_flags"] & SH_FLAGS.SHF_ALLOC and sec["sh_size"]:
                out.append((sec.name, sec["sh_addr"], sec["sh_size"],
                            sec["sh_type"] != "SHT_NOBITS", lma.get(sec.name)))
        return out


@pytest.fixture(scope="module")
def image():
    need(BIN_PATH, "firmware.bin")
    with open(BIN_PATH, "rb") as f:
        return f.read()


@pytest.fixture(scope="module")
def xf():
    need(XF_PATH, "XF image")
    with open(XF_PATH, "rb") as f:
        return f.read()


def inside(addr, size, region):
    return region[0] <= addr and addr + size <= region[1]


def test_vector_table_at_app_base(image, sym):
    sp, reset = struct.unpack_from("<II", image, 0)
    assert sym["_sisr_vector"] == APP_BASE
    assert sp == sym["_estack"] == EDGETX_CCM[1]
    assert reset & 1, "reset vector must be a Thumb address"
    assert reset & ~1 == sym["Reset_Handler"]
    assert APP_BASE <= reset < APP_BASE + len(image)


def test_image_fits_app_window(image):
    assert APP_BASE + len(image) <= APP_END, (
        f"image ends at 0x{APP_BASE + len(image):08x}, would overwrite XF at 0x{APP_END:08x}")


def test_every_section_in_its_region(sections):
    for name, addr, size, has_bits, lma in sections:
        if 0x08000000 <= addr < 0x08100000:
            assert inside(addr, size, (APP_BASE, APP_END)), name
        elif 0x20000000 <= addr < 0x20020000:
            assert inside(addr, size, EDGETX_RAM), f"{name} reaches XF's RAM"
        elif 0x10000000 <= addr < 0x10010000:
            assert inside(addr, size, EDGETX_CCM), f"{name} overlaps the shared block"
        else:
            pytest.fail(f"section {name} at unexpected address 0x{addr:08x}")
        if has_bits and lma is not None and lma != addr:
            assert inside(lma, size, (APP_BASE, APP_END)), f"{name} load image outside app window"


def test_no_object_in_shared_block_or_xf_ram(sym):
    for name, (addr, size) in sym.full.items():
        if size == 0:
            continue
        assert not (addr < SHARED[1] and addr + size > SHARED[0]), name
        assert not (addr < XF_RAM[1] and addr + size > XF_RAM[0]), name


def test_heap_stops_at_xf_ram(sym):
    assert sym["_heap_end"] <= XF_RAM[0]


@pytest.mark.parametrize("exc,handler", [
    (15, "SysTick_Handler"),
    (16 + 13, "DMA1_Stream2_IRQHandler"),
    (16 + 40, "EXTI15_10_IRQHandler"),
    (16 + 44, "TIM8_UP_TIM13_IRQHandler"),
])
def test_xf_vectors_routed_to_shim(image, sym, exc, handler):
    vec = struct.unpack_from("<I", image, exc * 4)[0]
    assert vec == sym[handler] | 1


# The MCU is read-protected (RDP level 1): SWD cannot repair flash, so the TBS bootloader
# (sectors 0-2, PAGE-mode recovery) and XF (sectors 10-11) must never be written by EdgeTX.
FLASH_WRITERS = ("flashWrite(", "stm32_flash_program", "stm32_flash_erase_sector",
                 "BootloaderFirmwareUpdate", "isBootloader(")
FLASH_KEYS = {"FLASH_KEY1": 0x45670123, "FLASH_KEY2": 0xCDEF89AB,
              "FLASH_OPTKEY1": 0x08192A3B, "FLASH_OPTKEY2": 0x4C5D6E7F}


def test_no_flash_programming_code_linked(sym):
    linked = [n for n in sym.full for w in FLASH_WRITERS if w in n]
    assert not linked, f"flash write/erase code is linked in: {linked}"


@pytest.mark.parametrize("name", FLASH_KEYS)
def test_no_flash_unlock_key_in_image(image, name):
    assert struct.pack("<I", FLASH_KEYS[name]) not in image, f"{name} literal found in image"


def test_xf_image_layout(xf):
    sp, reset = struct.unpack_from("<II", xf, 0)
    assert sp == 0x20020000
    assert reset == 0x080C0021
    assert XF_BASE + len(xf) <= 0x08100000
    word = lambda a: struct.unpack_from("<I", xf, a - XF_BASE)[0]
    # literals used by the XF entry code (0x080C0020): .data and .bss bounds
    data_start, data_end = word(0x080C0060), word(0x080C0064)
    bss_start, bss_end = word(0x080C0068), word(0x080C006C)
    assert XF_RAM[0] <= data_start <= data_end <= bss_start <= bss_end < XF_RAM[1]

"""
Cortex-M4 emulator for the TBS Mambo EdgeTX image (and the XF image).

Runs real compiled code from build/mambo/firmware.elf and the XF Tracer
image in Unicorn. Peripherals are a byte store with just enough behaviour
for the code under test (RCC ready bits, PWR flags, a running TIM5).
Functions that would block or touch the scheduler can be replaced with
Python stubs (`stub()`), which keeps every other instruction the real one.
"""

import os
import re
import struct
import subprocess

from elftools.elf.elffile import ELFFile
from elftools.elf.constants import SH_FLAGS
from unicorn import (Uc, UcError, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS,
                     UC_HOOK_CODE)
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
                               UC_ARM_REG_R3, UC_ARM_REG_SP, UC_ARM_REG_LR,
                               UC_ARM_REG_PC, UC_ARM_REG_IPSR, UC_CPU_ARM_CORTEX_M4)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
# MAMBO_BUILD=build/mambo_diag tests another build of the firmware
BUILD_DIR = os.path.join(ROOT, os.environ.get("MAMBO_BUILD", os.path.join("build", "mambo")))
ELF_PATH = os.path.join(BUILD_DIR, "firmware.elf")
BIN_PATH = os.path.join(BUILD_DIR, "firmware.bin")
# MAMBO_XF=re/agent_fw/tracer_mambo_tx_fw0630.bin runs another XF version
XF_PATH = os.path.join(ROOT, os.environ.get("MAMBO_XF", os.path.join("re", "agent_fw", "tracer_mambo_tx_fw0611.bin")))
NM = os.path.join(ROOT, "tools", "bin", "arm-none-eabi-nm.exe")

FLASH_BASE, FLASH_SIZE = 0x08000000, 0x100000
CCM_BASE, CCM_SIZE = 0x10000000, 0x10000
SRAM_BASE, SRAM_SIZE = 0x20000000, 0x20000
PERIPH_BASE, PERIPH_SIZE = 0x40000000, 0x80000
SCS_BASE, SCS_SIZE = 0xE0000000, 0x100000
BITBAND_PERIPH = 0x42000000

APP_BASE = 0x0800C000
XF_BASE = 0x080C0000
RET_ADDR = 0x080FFF00  # unused flash: "return to Python" address

# Peripheral addresses
RCC = 0x40023800
RCC_CR, RCC_PLLCFGR, RCC_CFGR, RCC_CSR = RCC + 0x00, RCC + 0x04, RCC + 0x08, RCC + 0x74
FLASH_ACR = 0x40023C00
PWR_CR, PWR_CSR = 0x40007000, 0x40007004
TIM5_CNT = 0x40000C24
EXTI_PR = 0x40013C14
TIM8, TIM13 = 0x40010400, 0x40001C00
TIM_DIER, TIM_SR = 0x0C, 0x10
DMA1 = 0x40026000
DMA1_LISR, DMA1_LIFCR = DMA1 + 0x00, DMA1 + 0x08
DMA1_S2CR = DMA1 + 0x10 + 0x18 * 2
SYST_LOAD = 0xE000E014
SCB_ICSR = 0xE000ED04
SHPR3_SYSTICK = 0xE000ED23  # SCB->SHP[11]

RCC_PLLCFGR_RESET = 0x24003010


# -- XF versions ---------------------------------------------------------------
# Addresses of XF internals the tests call, per XF image (keyed by sha256).
# None: the subject does not exist in that version (tests skip).

class XfVersion:
    def __init__(self, name, **kw):
        self.name = name
        self.__dict__.update(kw)

    def __repr__(self):
        return f"XF {self.name}"


def _sat16(v):
    return max(-0x8000, min(0x7FFF, v))


def _c_div(a, b):
    """C integer division (truncates toward zero)."""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


XF_VERSIONS = {
    "fb3965c54b951b2e382d1168f964b60982aa9e43dc9d3815ba4b354e501f5ede": XfVersion(
        "6.17 (tracer_mambo_tx_fw0611.bin)",
        entry=0x080C0020,
        data_init_done=0x080C004C,     # entry: after .data copy / .bss zero
        hal_init=0x080D52E0,
        systemclock_config=0x080D4348,
        osc_config_ret=0x080D43B6,     # cbz r0 after HAL_RCC_OscConfig
        clock_config_ret=0x080D43D8,   # cbz r0 after HAL_RCC_ClockConfig
        error_cpsid=(0x080D43B8, 0x080D43DA),
        crsf_pack=0x080CAC8E,          # libCrsfWrite(type, &frame[1], dst, sub, data*)
        crsf_unpack=0x080CACE4,        # unpack(type, frame, out*): used by 0x080CD8AC
        read_channels=0x080C7630,      # scales shared channels for the radio link
        channels_live=0x080C77EC,      # returns the byte at live_flag
        channels_live_from=4,          # first channel index that sets live_flag
        live_flag=0x2001B4A1,
        shared_ptr=0x2001507C,         # XF's pointer to the shared block
        direct_sticks=0x20016000,      # 0: channels 1-4 come from channels[] (getter 0x080CC930)
        n_channels=12,
        scale=lambda v: (_c_div(v * 5, 4) + 3750) & 0xFFFF,
        centre=3750,
    ),
    "8c7764cabb80a82da9e4fc20519e75cd27c8b20b0b1e3e4e2365e4a1c24f4e1c": XfVersion(
        "0x0630 (tracer_mambo_tx_fw0630.bin)",
        entry=0x080C0020,
        data_init_done=0x080C004C,
        # 0x0630 has no HAL_Init / SystemClock_Config: its board init 0x080D5240
        # only enables SYSCFG/PWR clocks (0x080D5518), no SysTick literal
        hal_init=None,
        systemclock_config=None,
        osc_config_ret=None,
        clock_config_ret=None,
        error_cpsid=None,
        crsf_pack=0x080C998A,
        crsf_unpack=0x080C99D0,        # used by the 0x3A handler at 0x080CBAxx
        read_channels=0x080C59C4,
        channels_live=0x080C5B00,      # set by channels 1-8 (6.17: only 5-8)
        channels_live_from=0,
        live_flag=0x2001952A,
        shared_ptr=0x2001507C,
        direct_sticks=0x20015300,      # getter 0x080CC1D8
        n_channels=16,
        scale=lambda v: _sat16(v << 5) & 0xFFFF,   # ssat #16, lsl #5
        centre=0,
    ),
}


def xf_version(path=None):
    """The XfVersion of the XF image at `path` (default XF_PATH); None when the
    file is missing or not in XF_VERSIONS."""
    import hashlib
    path = path or XF_PATH
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return XF_VERSIONS.get(hashlib.sha256(f.read()).hexdigest())


class Symbols:
    """Demangled symbol table from arm-none-eabi-nm."""

    def __init__(self, elf_path):
        out = subprocess.run([NM, "-C", "-S", elf_path], capture_output=True,
                             text=True, check=True).stdout
        self.full = {}
        self.base = {}
        for line in out.splitlines():
            m = re.match(r"^([0-9a-f]{8})(?: ([0-9a-f]{8}))? (\w) (.+)$", line)
            if not m:
                continue
            addr = int(m.group(1), 16)
            size = int(m.group(2), 16) if m.group(2) else 0
            name = m.group(4)
            self.full.setdefault(name, (addr, size))
            short = name.split("(")[0].strip()
            self.base.setdefault(short, (addr, size))

    def __getitem__(self, name):
        if name in self.full:
            return self.full[name][0]
        return self.base[name][0]

    def size(self, name):
        if name in self.full:
            return self.full[name][1]
        return self.base[name][1]

    def __contains__(self, name):
        return name in self.full or name in self.base


class Peripherals:
    """Byte store for 0x40000000-0x4007FFFF with a few live registers."""

    def __init__(self):
        self.mem = bytearray(PERIPH_SIZE)
        self.writes = []  # (addr, size, value)
        self.on_write = None  # optional fn(uc, addr, value) after each write
        self.tim5 = 0
        self.w32(RCC_CR, 0x00000083)  # HSION | HSIRDY
        self.w32(RCC_PLLCFGR, RCC_PLLCFGR_RESET)

    def r32(self, addr):
        return struct.unpack_from("<I", self.mem, addr - PERIPH_BASE)[0]

    def w32(self, addr, value):
        struct.pack_into("<I", self.mem, addr - PERIPH_BASE, value & 0xFFFFFFFF)

    def _get(self, off, size):
        return int.from_bytes(self.mem[off:off + size], "little")

    def _set(self, off, size, value):
        self.mem[off:off + size] = (value & ((1 << (8 * size)) - 1)).to_bytes(size, "little")

    def read(self, uc, off, size, _ud):
        addr = PERIPH_BASE + off
        if addr == TIM5_CNT:
            self.tim5 = (self.tim5 + 4200) & 0xFFFFFFFF  # 0.1 ms per read
            return self.tim5
        if addr == PWR_CSR:
            return self._get(off, size) | (1 << 14) | (1 << 3)  # VOSRDY | BRR
        return self._get(off, size)

    def write(self, uc, off, size, value, _ud):
        addr = PERIPH_BASE + off
        self.writes.append((addr, size, value))
        self._set(off, size, value)
        if RCC_CR <= addr < RCC_CR + 4:
            cr = self.r32(RCC_CR)
            cr = cr | (1 << 1) if cr & (1 << 0) else cr & ~(1 << 1)     # HSIRDY
            cr = cr | (1 << 17) if cr & (1 << 16) else cr & ~(1 << 17)  # HSERDY
            cr = cr | (1 << 25) if cr & (1 << 24) else cr & ~(1 << 25)  # PLLRDY
            self.w32(RCC_CR, cr)
        elif RCC_CFGR <= addr < RCC_CFGR + 4:
            cfgr = self.r32(RCC_CFGR)
            self.w32(RCC_CFGR, (cfgr & ~0xC) | ((cfgr & 0x3) << 2))  # SWS = SW
        elif RCC_CSR <= addr < RCC_CSR + 4:
            csr = self.r32(RCC_CSR)
            self.w32(RCC_CSR, csr | (1 << 1) if csr & 1 else csr & ~(1 << 1))  # LSIRDY
        if self.on_write:
            self.on_write(uc, addr, value)

    def writes_to(self, addr):
        return [v for a, s, v in self.writes if a == addr]


class Emulator:
    def __init__(self, load_app=True, load_xf=True):
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        self.uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
        for base, size in ((FLASH_BASE, FLASH_SIZE), (CCM_BASE, CCM_SIZE),
                           (SRAM_BASE, SRAM_SIZE), (SCS_BASE, SCS_SIZE)):
            self.uc.mem_map(base, size)
        self.periph = Peripherals()
        self.uc.mmio_map(PERIPH_BASE, PERIPH_SIZE, self.periph.read, None,
                         self.periph.write, None)
        # bit-band alias of the peripheral space (StdPeriph code uses it)
        self.uc.mmio_map(BITBAND_PERIPH, PERIPH_SIZE * 32, self._bb_read, None,
                         self._bb_write, None)
        # other bus regions some code touches (USB OTG, FSMC...): plain RAM
        for base, size in ((0x50000000, 0x60000), (0x40080000, 0x80000),
                           (0x1FFF0000, 0x10000)):
            self.uc.mem_map(base, size)
        self.sym = None
        self._hooks = []
        if load_app:
            self.load_elf(ELF_PATH)
        if load_xf:
            self.load_xf(XF_PATH)

    def _bb_split(self, off):
        word = PERIPH_BASE + ((off >> 5) & ~3)
        bit = ((off >> 2) & 7) + 8 * ((off >> 5) & 3)
        return word, bit

    def _bb_read(self, uc, off, size, _ud):
        word, bit = self._bb_split(off)
        return (self.periph.read(uc, word - PERIPH_BASE, 4, None) >> bit) & 1

    def _bb_write(self, uc, off, size, value, _ud):
        word, bit = self._bb_split(off)
        cur = self.periph.r32(word)
        new = (cur | (1 << bit)) if value & 1 else (cur & ~(1 << bit))
        self.periph.write(uc, word - PERIPH_BASE, 4, new, None)

    # -- loading -----------------------------------------------------------

    def load_elf(self, path):
        self.sym = Symbols(path)
        with open(path, "rb") as f:
            elf = ELFFile(f)
            for sec in elf.iter_sections():
                if not (sec["sh_flags"] & SH_FLAGS.SHF_ALLOC):
                    continue
                if sec["sh_type"] == "SHT_NOBITS" or sec["sh_size"] == 0:
                    continue
                self.uc.mem_write(sec["sh_addr"], sec.data())  # VMA (.data pre-initialised)

    def load_xf(self, path):
        with open(path, "rb") as f:
            self.xf_image = f.read()
        self.uc.mem_write(XF_BASE, self.xf_image)

    # -- memory ------------------------------------------------------------

    def read(self, addr, size):
        if PERIPH_BASE <= addr < PERIPH_BASE + PERIPH_SIZE:
            off = addr - PERIPH_BASE
            return bytes(self.periph.mem[off:off + size])
        return bytes(self.uc.mem_read(addr, size))

    def write(self, addr, data):
        if PERIPH_BASE <= addr < PERIPH_BASE + PERIPH_SIZE:
            off = addr - PERIPH_BASE
            self.periph.mem[off:off + len(data)] = data
        else:
            self.uc.mem_write(addr, bytes(data))

    def r8(self, a): return self.read(a, 1)[0]
    def r16(self, a): return struct.unpack("<H", self.read(a, 2))[0]
    def s16(self, a): return struct.unpack("<h", self.read(a, 2))[0]
    def r32(self, a): return struct.unpack("<I", self.read(a, 4))[0]
    def s32(self, a): return struct.unpack("<i", self.read(a, 4))[0]
    def w8(self, a, v): self.write(a, struct.pack("<B", v & 0xFF))
    def w16(self, a, v): self.write(a, struct.pack("<H", v & 0xFFFF))
    def w32(self, a, v): self.write(a, struct.pack("<I", v & 0xFFFFFFFF))

    # -- execution ---------------------------------------------------------

    def reg(self, r):
        return self.uc.reg_read(r)

    def set_reg(self, r, v):
        self.uc.reg_write(r, v)

    def set_ipsr(self, value):
        self.uc.reg_write(UC_ARM_REG_IPSR, value)

    def call(self, addr, *args, sp=0x2001F000, max_insns=2_000_000):
        """Call a Thumb function with up to 4 word arguments, return r0."""
        if isinstance(addr, str):
            addr = self.sym[addr]
        regs = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)
        assert len(args) <= 4
        for r, v in zip(regs, args):
            self.uc.reg_write(r, v & 0xFFFFFFFF)
        self.uc.reg_write(UC_ARM_REG_SP, sp)
        self.uc.reg_write(UC_ARM_REG_LR, RET_ADDR | 1)
        self.run(addr, RET_ADDR, max_insns)
        return self.uc.reg_read(UC_ARM_REG_R0)

    def run(self, start, until, max_insns=2_000_000):
        try:
            self.uc.emu_start(start | 1, until, count=max_insns)
        except UcError as e:
            pc = self.uc.reg_read(UC_ARM_REG_PC)
            raise RuntimeError(f"emulation fault at pc=0x{pc:08x}: {e}") from e
        pc = self.uc.reg_read(UC_ARM_REG_PC)
        if pc != until:
            raise TimeoutError(f"did not reach 0x{until:08x} (pc=0x{pc:08x}, "
                               f"{max_insns} instructions)")

    def stub(self, addr, fn=None):
        """Replace the function at addr with `bx lr`; fn(emu) runs first and
        may set r0 (return value). Returns a list of recorded (r0..r3)."""
        if isinstance(addr, str):
            addr = self.sym[addr]
        addr &= ~1
        calls = []
        self.uc.mem_write(addr, b"\x70\x47")  # bx lr

        def hook(uc, address, size, _ud):
            args = tuple(uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1,
                                                  UC_ARM_REG_R2, UC_ARM_REG_R3))
            calls.append(args)
            if fn:
                ret = fn(self, *args)
                if ret is not None:
                    uc.reg_write(UC_ARM_REG_R0, ret & 0xFFFFFFFF)

        self._hooks.append(self.uc.hook_add(UC_HOOK_CODE, hook, begin=addr, end=addr))
        return calls

    def watch(self, addr):
        """Record r0..r3 each time execution reaches addr (no change)."""
        hits = []

        def hook(uc, address, size, _ud):
            hits.append(tuple(uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1,
                                                       UC_ARM_REG_R2, UC_ARM_REG_R3)))

        self._hooks.append(self.uc.hook_add(UC_HOOK_CODE, hook, begin=addr, end=addr))
        return hits

    def fake_function(self, addr):
        """Place a `bx lr` at a free flash address and record calls to it."""
        return self.stub(addr)

# Notices

## What this project is

edgetx-mambo is an unofficial **custom branch of EdgeTX** for the TBS Mambo radio,
plus the tools, tests and web pages used to build, check and install it.

It is **not affiliated with, endorsed by or supported by** the EdgeTX project or
Team BlackSheep (TBS). Please do not ask either of them for help with it; open an
issue in this repository instead.

## Trademarks

TBS, Team BlackSheep, Mambo, Tracer, Crossfire and TBS Agent are trademarks of
their respective owners. EdgeTX is the name of the EdgeTX project. These names
are used here only to say what this software is compatible with and where it
comes from. No logos of TBS or EdgeTX are used.

## Licences

- The EdgeTX firmware (source in the EdgeTX fork, branch for the Mambo) is free
  software under the **GNU General Public License, version 2**. The firmware
  image offered on the website is built from that source without changes; the
  exact commit is named next to each download.
- Everything in this repository (tools, tests, notes, website) is released under
  the **GNU General Public License, version 2** as well (see `LICENSE`).

## What is *not* here, and never will be

This repository and its website do **not** contain or distribute any TBS
software: no TBS bootloader, no TBS Tracer/Crossfire transmitter firmware ("XF"),
no TBS receiver firmware, no FreedomTX images made by TBS, and no decompiled or
disassembled TBS code.

- The TBS transmitter firmware stays on the user's radio, where TBS installed it.
  EdgeTX talks to it at run time, the same way TBS's own FreedomTX firmware does.
- Users who need TBS files (for example the receiver firmware for an
  over-the-air receiver update) download them **themselves from TBS** (TBS Agent
  or the TBS download page). The website only converts a file the user picked,
  locally in their browser; nothing is uploaded.
- The emulator tests in `tests/mambo` run against TBS images that each developer
  must supply from their own radio or from TBS; they skip when the files are
  missing.

## Interoperability

The notes in `MAMBO_EDGETX_PORT.md` describe interfaces (memory layout, the USB
update protocol, the run-time interface between EdgeTX and the TBS transmitter
firmware, the SD card file formats) that had to be understood to make EdgeTX
work with TBS hardware and software. They were written in our own words for that
purpose. No copy protection or access control was bypassed: the radio's flash
read protection was never removed, all firmware was installed through TBS's own
bootloader and TBS's own update tools, and the TBS files studied are the ones
TBS publishes for download.

## No warranty

This software is provided **as is, without any warranty**, as stated in sections
11 and 12 of the GNU GPL v2. Installing custom firmware on a radio control
transmitter can make it unusable or behave unexpectedly. You use it at your own
risk.

- Always test a new setup with propellers removed.
- You are responsible for operating your radio within the rules where you live
  (frequency, power, and aviation rules). The radio link itself is still TBS's
  firmware and settings; this project does not change it.

## Contact

Questions or concerns, including from rights holders: please open an issue in
this repository. We will respond and, where appropriate, change or remove
material promptly.

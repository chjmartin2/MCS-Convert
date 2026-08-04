"""RCPLAY.COM: the universal DOS .RCT player — structural verification.

(The audio itself is verified by ear in DOSBox; here we pin the loader's
contract: header parse, chunk walk, patch targets, entry jumps, and that a
freshly saved .RCT carries streams the player can actually select.)"""

import struct

from mcs_convert import rct as R
from mcs_convert import rcplay_dos as RP
from mcs_convert.streams import perf_chunks


def _labels_and_orgs():
    sizes = [len(RP._assemble_build(*b, 0x100, 0, {},
                                    bank_at=0 if i in RP._SHARED_BANK else None))
             for i, b in enumerate(RP.BUILDS)]
    orgs, pos = [], 0x100 + RP._LOADER_SIZE
    for n in sizes:
        orgs.append(pos)
        pos += n
    heap = (pos + 15) & ~15
    labels = []
    for i, (b, org) in enumerate(zip(RP.BUILDS, orgs)):
        cap = {}
        ba = (labels[RP._BANK_OWNER]["wavetbl"] if i in RP._SHARED_BANK
              else None)
        RP._assemble_build(*b, org, 0, cap, bank_at=ba)
        labels.append(cap["labels"])
    return labels, orgs, heap


def test_rcplay_builds_and_is_com_sized():
    com = RP.build_rcplay()
    # loader + 11 engines, three of which are live-cycle combos (each embeds
    # the text5/vu[/vga] renderer set -- they bind to their body's state, so
    # the code can't be shared across bodies) + the 16 KB 8-wave PERF v3
    # bank the SBDAC body owns; must still fit one .COM segment
    assert 20 * 1024 < len(com) < 62 * 1024
    # streams load FAR (CS+0x2000, up to top of conventional memory), so the
    # .COM segment only has to hold the code itself
    assert len(com) < 0xFF00
    assert com[0] == 0xC7                             # engine-exit retarget pokes
    assert b"RCPLAY" in com and b"RCT" in com         # UI text present


def test_rcplay_has_the_browser_and_settings_ui():
    com = RP.build_rcplay()
    loader = com[:RP._LOADER_SIZE]
    assert b"*.RCT" + bytes(1) in loader          # FindFirst pattern (ASCIIZ)
    assert bytes([0xB4, 0x4E, 0xCD, 0x21]) in loader   # int 21h FindFirst
    assert bytes([0xB4, 0x4F, 0xCD, 0x21]) in loader   # int 21h FindNext
    for s in (b"RCPLAY SETTINGS", b"ENTER play", b"TARGET", b"ENGINE",
              b"DISPLAY", b"no .RCT files"):
        assert s in loader, s
    # VU builds exist for every target (the /V6-on-1voice fix)
    assert [b[:2] for b in RP.BUILDS].count(("4voice", "vu")) == 1
    assert ("tandy", "vu") in [b[:2] for b in RP.BUILDS]
    assert ("1voice", "vu") in [b[:2] for b in RP.BUILDS]
    # SoundBlaster engines: DAC (plays the 4voice stream) + OPL2 FM
    assert any(b[3] and not b[4] for b in RP.BUILDS)   # sb dac
    assert any(b[3] and b[4] for b in RP.BUILDS)       # sb fm
    assert b"SB-DAC" in loader and b"OPL-FM" in loader


def test_every_build_reads_the_far_stream():
    labels, orgs, heap = _labels_and_orgs()
    for lab in labels:
        assert lab["stream"] == 0                     # offset 0 of the FAR
        assert "imm_sseg" in lab                      # segment (patched by the
    # engines are placed back to back after the loader  loader; 0 baked = CS
    assert orgs[0] == 0x100 + RP._LOADER_SIZE         # for standalone .COMs)


def test_loader_patches_every_engine_immediate():
    from capstone import Cs, CS_ARCH_X86, CS_MODE_16
    labels, orgs, heap = _labels_and_orgs()
    com = RP.build_rcplay()
    md = Cs(CS_ARCH_X86, CS_MODE_16)
    lines = list(md.disasm(com[:RP._LOADER_SIZE], 0x100))
    stores, entries = set(), set()
    for j, ins in enumerate(lines):
        if (ins.mnemonic == "mov" and ins.op_str.startswith("word ptr [0x")
                and ins.op_str.endswith("], ax")):
            stores.add(int(ins.op_str.split("[")[1].split("]")[0], 16))
        if (ins.mnemonic == "mov" and ins.op_str.startswith("ax, 0x")
                and j + 1 < len(lines) and lines[j + 1].mnemonic == "jmp"
                and lines[j + 1].op_str == "ax"):
            entries.add(int(ins.op_str.split("0x")[1], 16))
    for (mode, vis, fg, sb, fm), lab in zip(RP.BUILDS, labels):
        dac = sb and not fm                           # DSP-clocked: no PIT div
        assert {lab["imm_total_a"], lab["imm_total_b"]} <= stores
        if not dac:
            assert lab["imm_div"] in stores
        if fg:
            assert {lab["imm_calM"], lab["imm_calref"]} <= stores
        elif mode == "4voice":
            assert lab["sampsub"] in stores
        if mode == "tandy":                           # configured SN76489 port
            assert lab["tport"] in stores
    assert entries == set(orgs)                       # a jump into every engine


def test_tandy_port_is_remapped_not_probed():
    # The SN76489 is write-only and lives on ISA clone cards (TNDY) at
    # 0x1E0/0x2C0, not just on real Tandys at 0xC0 -- so the engines carry a
    # LOGICAL 0xC0 in their streams and remap through a patchable `tport`
    # word, and a .COM can be built for a clone card's port directly.
    import struct
    from mcs_convert.streams import build_com
    s = R.RctSong(speed=4, tempo_byte0=0x80)
    pat = R.RctPattern(rows=4)
    pat.cell(0, 0).note = R.midi_to_note(69)
    pat.cell(0, 0).inst = 1
    s.patterns = {0: pat}
    s.order = [0]
    c0 = build_com(s, "tandy")
    clone = build_com(s, "tandy", tandy_port=0x2C0)
    assert len(c0) == len(clone)                      # same engine, one word
    assert struct.pack("<H", 0x2C0) in clone
    # the stream still says 0xC0 (logical): both builds' streams are identical
    assert c0.count(b"\xC0") >= clone.count(b"\xC0") > 0
    # RCPLAY's loader carries the port table for the settings cycle
    com = RP.build_rcplay()
    loader = com[:RP._LOADER_SIZE]
    assert b"@C0" in loader and b"@1E0" in loader and b"@2C0" in loader
    assert struct.pack("<H", 0x1E0) + struct.pack("<H", 0x2C0) in loader
    # ...and the machine-aware default: not a real Tandy -> v_tport = 1 (@1E0)
    labels, orgs, heap = _labels_and_orgs()
    _, lab = RP._build_loader(labels, orgs, heap, 0xFFF0 - heap, 0, None)
    default_poke = (b"\x80\x3E" + struct.pack("<H", lab["tandy_hw"]) + b"\x01"
                    b"\x74\x05"
                    b"\xC6\x06" + struct.pack("<H", lab["v_tport"]) + b"\x01")
    assert default_poke in loader


def test_saved_rct_carries_streams_rcplay_can_pick():
    # a full .RCT written with PERF chunks: every chunk parses back with the
    # target ids the loader matches on, and streams fit the player's heap
    s = R.RctSong(speed=4, tempo_byte0=0x80)
    pat = R.RctPattern(rows=8)
    pat.cell(0, 0).note = R.midi_to_note(69)
    pat.cell(0, 0).inst = 1
    pat.cell(0, 0).fx, pat.cell(0, 0).param = R.FX_VIBRATO, 0x4C
    pat.cell(2, 3).note = R.midi_to_note(84)
    s.patterns = {0: pat}
    s.order = [0]
    s.perf = perf_chunks(s)
    data = R.write_rct(s)
    com = RP.build_rcplay()
    heap_free = 0xFFF0 - 0x100 - len(com)
    back = R.read_rct(data)
    assert set(back.perf) == {R.PERF_TANDY, R.PERF_1VOICE, R.PERF_4VOICE,
                              R.PERF_SBFM}
    for target, payload in back.perf.items():
        p = R.parse_perf(payload)
        assert p["target"] == target
        assert len(p["stream"]) < heap_free           # loads into RCPLAY's heap
        assert p["divider"] > 0 and p["total_subs"] > 0
    # the on-disk chunk really is "PERF" + the id byte the loader compares
    idx = data.index(b"PERF")
    (size,) = struct.unpack_from("<I", data, idx + 4)
    assert data[idx + 8] in (1, 2, 3)                 # target byte first in payload


def test_loader_file_walk_simulated_on_a_real_rct(tmp_path):
    # A "paper DOS": replay the loader's EXACT int-21h operation sequence
    # (sequential reads + relative seeks, as assembled) over a real saved .RCT
    # and check it lands on the same PERF stream parse_perf extracts. This is
    # the math a real 8088 will execute -- off-by-one seeks would show here.
    import struct
    s = R.RctSong(speed=4, tempo_byte0=0x80)
    pat = R.RctPattern(rows=16)
    pat.cell(0, 0).note = R.midi_to_note(60)
    pat.cell(0, 0).inst = 1
    pat.cell(4, 3).note = R.midi_to_note(84)
    s.patterns = {0: pat}
    s.order = [0, 0]
    s.perf = perf_chunks(s)
    data = R.write_rct(s)

    def loader_walk(want_target):
        pos = 0

        def read(n):
            nonlocal pos
            chunk = data[pos:pos + n]
            pos += len(chunk)
            return chunk

        def seek_cur(off):
            nonlocal pos
            pos += off

        hdr = read(16)                       # file header
        assert hdr[:4] == b"RCT!" and hdr[4] == 1
        while True:
            ch = read(8)                     # chunk header
            if len(ch) < 8:
                return None                  # e_nostream
            size = struct.unpack_from("<I", ch, 4)[0]
            if ch[:4] != b"PERF":
                seek_cur(size)               # skipchunk
                continue
            ph = read(16)                    # PERF header
            if ph[0] != want_target:
                seek_cur(size - 16)          # skipperf
                continue
            # v3 (pitch-coded + wave ids) is the 4voice stream; the rest is v1
            assert ph[1] == (3 if want_target == R.PERF_4VOICE else 1)
            slen = struct.unpack_from("<I", ph, 12)[0]
            return read(slen)                # the stream RCPLAY loads

    for target in (R.PERF_TANDY, R.PERF_1VOICE, R.PERF_4VOICE, R.PERF_SBFM):
        got = loader_walk(target)
        want = R.parse_perf(s.perf[target])["stream"]
        assert got == want, f"target {target}: loader walk diverged"
    assert loader_walk(99) is None           # unknown target -> e_nostream


def test_v2_pitch_conversion_mirrors_the_loader_math():
    # A "paper DOS" of the loader's PERF v2 machinery: the 9.7 top-octave
    # table, the per-octave shift table build, and the 8.8 interpolation --
    # replicated bit-exactly in Python and compared against the EXACT
    # conversion (_spk4_pitch_to_incs) that bakes standalone .COMs. The two
    # must agree within 2 increment units at every preset rate, else the same
    # song would sound different in RCPLAY vs a standalone .COM.
    from mcs_convert.effects import flatten
    from mcs_convert.streams import spk4_stream, _spk4_pitch_to_incs
    PIT = 1193182.0
    C7 = [round(440.0 * 2.0 ** ((108 + pc - 69) / 12.0) * 65536.0 / PIT * 128)
          for pc in range(12)]

    def asm_table(div):
        tab, pc, shift = [], 0, 14
        for _ in range(97):
            v = (C7[pc] * div + (1 << (shift - 1))) >> shift
            tab.append(min(v, 0xFFFF))
            pc += 1
            if pc == 12:
                pc, shift = 0, shift - 1
        return tab

    def asm_convert(stream, div):
        tab = asm_table(div)
        out = bytearray(stream)
        i = 0
        while i < len(out):
            n = out[i]; i += 1
            for _ in range(n):
                w = out[i + 1] | (out[i + 2] << 8)
                if w:
                    idx, frac = (w >> 8) - 24, w & 0xFF
                    if idx >= 96:
                        idx, frac = 95, 0xFF
                    inc = (tab[idx] +
                           (((tab[idx + 1] - tab[idx]) * frac) >> 8)) & 0xFFFF
                    out[i + 1], out[i + 2] = inc & 0xFF, inc >> 8
                i += 4
        return bytes(out)

    # slides + vibrato = fractional pitches all over the range
    s = R.RctSong(speed=4, tempo_byte0=0x80)
    pat = R.RctPattern(rows=4)
    c = pat.cell(0, 0)
    c.note, c.inst, c.fx, c.param = R.midi_to_note(45), 1, R.FX_SLIDE_UP, 0x19
    pat.cell(1, 0).fx, pat.cell(1, 0).param = R.FX_VIBRATO, 0x8F
    pat.cell(0, 1).note, pat.cell(0, 1).inst = R.midi_to_note(84), 1
    pat.cell(0, 3).note = R.midi_to_note(84)
    s.patterns = {0: pat}
    s.order = [0]
    stream, _total = spk4_stream(flatten(s))
    for div in (149, 100, 75, 54, 36, 27):            # the RATE presets
        asm = asm_convert(stream, div)
        exact = _spk4_pitch_to_incs(stream, PIT / div)
        i = 0
        while i < len(stream):
            n = stream[i]; i += 1
            for _ in range(n):
                a_inc = asm[i + 1] | (asm[i + 2] << 8)
                e_inc = exact[i + 1] | (exact[i + 2] << 8)
                if e_inc < 0xFF00:                    # skip the aliasing clamp
                    # tolerance: the semitone-chord interpolation error is
                    # relative (~0.04% worst = under a cent); small increments
                    # bottom out at +/-2 integer units
                    assert abs(a_inc - e_inc) <= max(3, e_inc // 1000), \
                        (div, i, a_inc, e_inc)
                assert asm[i] == stream[i]            # voice/level untouched
                assert asm[i + 3] == stream[i + 3]    # viz untouched
                i += 4
    # the loader really carries the C7 data and the preset dividers
    com = RP.build_rcplay()
    loader = com[:RP._LOADER_SIZE]
    assert b"".join(struct.pack("<H", c) for c in C7) in loader
    assert b"".join(struct.pack("<H", d)
                    for d in (0, 149, 100, 75, 54, 36, 27)) in loader
    assert b"33KHZ" in loader and b"44KHZ" in loader  # the ultrasonic presets


def test_loader_cmdline_parse_simulated():
    # Mirror the assembled parser instruction-for-instruction (lodsb/dec cx/
    # loop semantics) over real PSP-style command tails. The original scanner
    # forgot `dec cx` on the not-a-slash path, ran off the command line, and
    # parsed stray 0x2F bytes in memory as flags -- /1 always came out Tandy.
    def parse(tail):
        buf = tail.encode() + b"\r" + b"\x2fT" * 40   # then GARBAGE memory that
        cx = len(tail)                                # looks like endless /T
        si = 0
        target = force = viz = 0
        fname = ""

        def lodsb():
            nonlocal si
            b = buf[si]
            si += 1
            return b

        # skipsp
        if cx == 0:
            return None
        while True:
            al = lodsb()
            if al != 0x20:
                break
            cx -= 1                                   # loop skipsp
            if cx == 0:
                return None
        # copyf
        while True:
            if al in (0x0D, 0x20):
                break
            fname += chr(al)
            al = lodsb()
            cx -= 1                                   # loop copyf
            if cx == 0:
                break
        # args (the FIXED scanner: every lodsb pairs with dec cx)
        while cx:
            al = lodsb(); cx -= 1
            if al != 0x2F:
                continue
            if not cx:
                break
            al = lodsb(); cx -= 1
            if al == ord("1"):
                target = 2
            if al == ord("4"):
                target = 3
            up = al & 0xDF
            if up == ord("T"):
                target = 1
            if up == ord("S"):
                target = 4
            if up == ord("O"):
                target = 5
            if up == ord("F"):
                force = 1
            if up == ord("X"):
                force = 2
            if up == ord("V"):
                if not cx:
                    break
                al = lodsb(); cx -= 1
                viz = al - ord("0")
        return fname, target, force, viz

    assert parse(" SONG.RCT /1") == ("SONG.RCT", 2, 0, 0)     # THE bug case
    assert parse(" SONG.RCT /T") == ("SONG.RCT", 1, 0, 0)
    assert parse(" SONG.RCT /4 /F") == ("SONG.RCT", 3, 1, 0)
    assert parse(" SONG.RCT /X /V8") == ("SONG.RCT", 0, 2, 8)
    assert parse(" SONG.RCT /t /v6") == ("SONG.RCT", 1, 0, 6)  # lowercase
    assert parse(" SONG.RCT /S") == ("SONG.RCT", 4, 0, 0)       # SB DAC
    assert parse(" SONG.RCT /o") == ("SONG.RCT", 5, 0, 0)       # OPL2 FM
    assert parse(" SONG.RCT") == ("SONG.RCT", 0, 0, 0)         # no flags at all


def test_loader_arg_scan_decrements_cx_every_char():
    # pin the machine code: in the flag scanner, every lodsb (0xAC) outside the
    # filename copy is immediately followed by dec cx (0x49)
    com = RP.build_rcplay()
    loader = com[:RP._LOADER_SIZE]
    # the scan region sits between the first jcxz-heavy parse and 'argsdone'
    # (mov byte[di],0 = C6 05 00); check the pairing property there. Anchor at
    # the parse entry (mov si,0x81) -- a bare index(0xBF) can land on an
    # address byte in the loader code that precedes the parser.
    end = loader.index(b"\xC6\x05\x00")
    psp = loader.index(b"\xBE\x81\x00")               # mov si,0x81: parse entry
    start = loader.index(b"\xBF", psp)                # mov di, fname (copyf setup)
    region = loader[start:end]
    i = 0
    unpaired = 0
    while True:
        i = region.find(b"\xAC", i)
        if i < 0:
            break
        nxt = region[i + 1]
        # a consume is counted by an explicit dec cx (0x49) or by the loop
        # instruction itself (0xE2 = dec cx + jnz, the filename copy)
        if nxt not in (0x49, 0xE2):
            unpaired += 1
        i += 1
    assert unpaired == 0                              # no un-counted consumes

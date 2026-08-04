"""RCPLAY.COM — the universal DOS .RCT player (8088+, real mode).

Two ways to run it:

    RCPLAY                     full-screen browser: lists the current
                               directory's *.RCT files, arrow keys + Enter to
                               play — or the MOUSE: click to select, click the
                               selected row (or [ PLAY ]) to play, right-click
                               toggles browser/settings, status-bar values
                               cycle on click. S opens settings, Esc quits.
                               After a song you land back in the browser.

    RCPLAY SONG.RCT [flags]    classic CLI: play one file and exit.
                               /T /1 /4  target (Tandy / 1-voice / 4-voice)
                               /F /X     engine (foreground / ISR, 4-voice)
                               /V5 /V6 /V8 /V9  display (text5 monitor / VU /
                               VGA / none -- /V9 plays over a blank screen)

A hand-assembled LOADER parses the command line, opens the file (int 21h),
walks the chunk table to the PERF stream for the chosen target, loads the
stream into FAR memory (CS+0x2000, past the 64 KB vis back-buffer, in 32 KB
chunks up to the top of conventional memory -- streams are no longer bound
by the .COM's own segment), patches the chosen engine's labeled immediates
(total sub-ticks, stream segment, PIT divider, samples/sub-tick, calibration
constants), and jumps into it. Engines read stream bytes with ES-overridden
fetches and renormalize the far pointer every record, so a stream can span
hundreds of KB (~20+ minutes; the 16-bit sub-tick counter is the remaining
ceiling). The engines are the SAME proven
player bodies the .COM exports use — assembled here with `org`/`stream_at` so
they live at fixed offsets and read the loaded stream. Every engine's DOS
exit is retargeted at startup to a common `after_play`, which returns to the
browser in menu mode (and exits in CLI mode).

Hardware probe (once, at startup): CPU type (8088/86 via the stuck FLAGS
bits, NEC V20/V30 via the AAD-immediate quirk, 286 vs 386+ via the IOPL/NT
bits), CPU speed (a PIT-timed loop, shown as 8088-equivalent MHz), Tandy
1000 machine (BIOS signature F000:C000=0x21), SoundBlaster DSP at 0x220
(reset handshake + version cmd 0xE1), OPL2/AdLib at 0x388 (the
timer-overflow probe), video tier (int 10h 1A00 VGA > 12h EGA > equipment
word CGA/TEXT, with the Tandy override), and an int 33h mouse driver. The
browser shows it all on a capability panel, and AUTO target follows the
song's hint filtered by what is actually present (an SB hint without a DSP
falls back to the 4-voice speaker; a Tandy machine with no better hint gets
its native chip). An explicit flag or settings choice always wins. /V8
falls back to the text monitor when there is no VGA.

Tandy SOUND is deliberately not probed: the SN76489 is write-only, and it
also lives on ISA clone cards (TNDY et al.) and DOSBox's tandy=on outside
real Tandy machines — so a tandy hint always plays, and the machine check
only UPGRADES a hint-less song on a real Tandy 1000. The settings screen's
"tny port" (also clickable on the caps panel) picks the physical chip port:
0xC0 (real Tandy/PCjr, DOSBox machine=tandy), or 0x1E0/0x2C0 for clone
cards (0xC0 is the AT's second DMA controller, which is why the cards
moved). The DEFAULT is machine-aware: @C0 on a detected Tandy 1000, @1E0
everywhere else (the TNDY standard, and where DOSBox-X puts Tandy sound on
non-Tandy machines). The engines carry 0xC0 in their streams as the
LOGICAL port; a patched `tport` word remaps it on the way out.

Scalability: with no /F or /X the loader uses the startup calibration — a
slow (XT-class) CPU gets the calibrated FOREGROUND engine, a fast one gets
the ISR engine with a live visualization. The VU display (/V6) works on
EVERY target; text5/VGA apply to the 4-voice ISR engine.

Runtime mix rate (PERF v2): the 4voice stream is PITCH-CODED (8.8 MIDI
words), so the RATE setting (AUTO / 8 / 12 / 16 / 22 / 33 / 44 kHz) picks
the 4voice and SB-DAC mixing rate at load time — the loader builds a
pitch->increment table for the chosen rate and converts the loaded stream
in place, then the proven increment-eating engines run untouched. AUTO
plays the author's saved rate from the PERF header; v1 (increment) streams
still play at their baked rate. The 33/44K presets are for the PC SPEAKER
on fast machines — they push the 1-bit delta-sigma carrier to ~16.6/22 kHz
(ultrasonic); the SB DAC clamps presets to its ~23 kHz normal-mode DMA
ceiling.

Embedded engine builds:
    0  4voice foreground (no display — the XT path)
    1  4voice ISR combo (MLT-TEXT + none; V cycles live)  2  4voice ISR + VGA
    3  4voice ISR + VU meters                   4  Tandy + text3 scopes
    5  Tandy + VU meters                        6  1-voice + text2 scope
    7  1-voice + VU meters                      8  SoundBlaster DAC + real VGA scope
    9  SoundBlaster OPL2 FM + text5 monitor

The SB DAC engine (/S) plays the 4voice PERF stream through the DSP (volume
levels become real amplitude via the wavetable bank); the FM engine (/O)
plays its own OPL2 register stream (PERF id 4). Both expect the card at
0x220 and fail safely (bounded DSP polls) when it is absent.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from . import dosplayer as D
from .dosplayer import _Asm, _w

_LOADER_SIZE = 0x1E00            # loader + browser + detection + file table, padded
_CAL_THRESH = 6000               # PIT counts for 2048 iterations: above = XT-slow
_MAX_FILES = 64                  # browser capacity (13 bytes each)
_LIST_ROWS = 19                  # browser rows in the file box (rows 1..19)

#: (mode, vis, foreground, sb, fm) for each embedded build. "combo" = the
#: ONE-BODY dispatch build: it compiles several displays and the V key cycles
#: them LIVE mid-song (increment 1: text5 <-> none).
BUILDS = (("4voice", "", True, False, False),       # 0 FG
          ("4voice", "combo", False, False, False),  # 1 T5 (MLT-TEXT + none, V-cycle)
          ("4voice", "vga", False, False, False),    # 2 VGA
          ("4voice", "vu", False, False, False),     # 3 VU4
          ("tandy", "combo", False, False, False),   # 4 TAN (MLT-TEXT+VU+VGA+none)
          ("tandy", "vu", False, False, False),      # 5 TANVU
          ("1voice", "combo", False, False, False),  # 6 PC1 (MLT-TEXT+VU+VGA+none)
          ("1voice", "vu", False, False, False),     # 7 PC1VU
          ("4voice", "combo", False, True, False),   # 8 SBDAC (MLT/VU/real-VGA/none)
          ("4voice", "combo", False, True, True),    # 9 SBFM (MLT/VU/none)
          ("4voice", "vga", False, True, False))     # 10 SBDACV (real VGA scope, direct)

_BANK_OWNER = 8                  # SBDAC embeds the 16 KB 8-wave bank...
_SHARED_BANK = (9, 10)           # ...SBFM + SBDACV reference it (label only)
_SHARED_BUF = (10,)              # SBDACV also shares SBDAC's 1 KB DMA ring
_STREAM_SEG = 0x2000             # streams load at CS+0x2000 (past the 64 KB
#                                  vis back buffer at CS+0x1000) and run to
#                                  the top of conventional memory


def _assemble_build(mode: str, vis: str, fg: bool, sb: bool, fm: bool,
                    org: int, stream_at: int, capture: dict,
                    bank_at: Optional[int] = None,
                    buf_at: Optional[int] = None) -> bytes:
    """One engine body at `org` reading the shared heap; label map captured.
    `bank_at`: SB builds need the volume-scaled wavetable bank; only the
    _BANK_OWNER build embeds the 4 KB of tables -- the others pass the owner's
    `wavetbl` address here and just reference it. `buf_at` shares the owner's
    DMA ring the same way (only one DAC body ever runs at a time)."""
    real = _Asm.resolve

    def grab(self):
        out = real(self)
        capture["labels"] = dict(self.labels)
        return out

    _Asm.resolve = grab
    try:
        if fg:
            return D._assemble_spk4_fg(1193, 1, b"", D._FG_FS, org=org,
                                       stream_at=stream_at)
        if mode == "4voice":
            # the full canonical 8-wave bank (16 KB): PERF v3 wave ids index
            # it directly, so any song's duty/nestri/saw notes just work
            bank = (D._sb_wave_bank_all()
                    if sb and bank_at is None else b"")
            # "combo" = the live-dispatch body (V cycles the displays mid-song).
            # FM has no real oscilloscope (the OPL makes the sound, the CPU sees
            # no samples), so its combo drops the VGA slot; the SB DAC's VGA slot
            # becomes the real-output scope automatically (dac_combo).
            if vis != "combo":
                vislist = None
            elif sb and fm:
                vislist = ["text5", "vu", "none"]
            else:
                vislist = ["text5", "vu", "vga", "none"]
            return D._assemble_spk4(100, 160, 1, b"",
                                    "text5" if vis == "combo" else vis,
                                    D._draw_skip_for("text5", None), sb=sb,
                                    wave_table=bank, fm=fm, org=org,
                                    stream_at=stream_at, wavetbl_at=bank_at,
                                    sbbuf_at=buf_at, vislist=vislist)
        sil = D._tandy_silence() if mode == "tandy" else D._spk_note_off()
        sil_bytes = bytes([len(sil)]) + b"".join(bytes([p, v]) for p, v in sil)
        # tandy/1-voice cycle MLT-TEXT/VU/none (VGA is pointless on a Tandy --
        # no VGA hardware -- and niche on the 1-voice speaker, and it's the
        # heaviest renderer, so leave it to the 4-voice combo)
        vislist = ["text5", "vu", "none"] if vis == "combo" else None
        return D._assemble(1193, 1, 1, sil_bytes, b"",
                           "text5" if vis == "combo" else vis,
                           D._draw_skip_for("text5", None), org=org,
                           stream_at=stream_at, vislist=vislist)
    finally:
        _Asm.resolve = real


def build_rcplay() -> bytes:
    """Assemble the complete RCPLAY.COM (two-pass: the loader is assembled
    once to fix its own label addresses, then again with the engine-exit
    retarget offsets that depend on them)."""
    sizes = []
    for i, (mode, vis, fg, sb, fm) in enumerate(BUILDS):
        sizes.append(len(_assemble_build(
            mode, vis, fg, sb, fm, 0x100, 0, {},
            bank_at=0 if i in _SHARED_BANK else None,
            buf_at=0 if i in _SHARED_BUF else None)))
    orgs, pos = [], 0x100 + _LOADER_SIZE
    for n in sizes:
        orgs.append(pos)
        pos += n
    heap = (pos + 15) & ~15
    max_stream = 0                                   # streams live FAR now --
    if heap > 0xFF00:                                # bounded by conventional
        raise ValueError("engine builds overflow the .COM segment")   # memory

    bodies, labels = [], []
    for i, ((mode, vis, fg, sb, fm), org) in enumerate(zip(BUILDS, orgs)):
        cap: dict = {}
        ba = labels[_BANK_OWNER]["wavetbl"] if i in _SHARED_BANK else None
        bu = labels[_BANK_OWNER]["sbbuf"] if i in _SHARED_BUF else None
        bodies.append(_assemble_build(mode, vis, fg, sb, fm, org, 0, cap,
                                      bank_at=ba, buf_at=bu))
        labels.append(cap["labels"])

    # the foreground engine quits by NOPping its own back-jump; the browser
    # must restore the original bytes before replaying it
    fg_off = labels[0]["fgjmp"] - orgs[0]
    fg_orig = bodies[0][fg_off] | (bodies[0][fg_off + 1] << 8)

    pass_a, la = _build_loader(labels, orgs, heap, max_stream, fg_orig, None)
    loader, lb = _build_loader(labels, orgs, heap, max_stream, fg_orig, la)
    assert len(pass_a) == len(loader), "loader size must be pass-stable"
    if len(loader) > _LOADER_SIZE:
        raise ValueError(f"loader is {len(loader)} bytes (> {_LOADER_SIZE})")
    loader += bytes(_LOADER_SIZE - len(loader))
    com = loader + b"".join(bodies)
    com += bytes(heap - 0x100 - len(com))
    assert len(com) == heap - 0x100
    return com


_local_n = 0


def _je_far(a: _Asm, target: str) -> None:
    """jump-if-EQUAL to a possibly-far label: jne over a near jmp."""
    global _local_n
    _local_n += 1
    skip = f"_lj{_local_n}"
    a.db(0x75).rel8(skip)                            # jne skip
    a.db(0xE9).rel16(target)                         # jmp near target
    a.label(skip)


def _jne_far(a: _Asm, target: str) -> None:
    """jump-if-NOT-equal to a possibly-far label: je over a near jmp."""
    global _local_n
    _local_n += 1
    skip = f"_lk{_local_n}"
    a.db(0x74).rel8(skip)                            # je skip
    a.db(0xE9).rel16(target)                         # jmp near target
    a.label(skip)


def _set_if_eq(a: _Asm, imm: int, var: str, val: int) -> None:
    """if al == imm: byte[var] = val."""
    global _local_n
    _local_n += 1
    skip = f"_ls{_local_n}"
    a.db(0x3C, imm)                                  # cmp al, imm
    a.db(0x75).rel8(skip)                            # jne skip
    a.db(0xC6, 0x06).abs16(var).db(val)              # mov byte[var], val
    a.label(skip)


def _puts_at(a: _Asm, s: str, row: int, col: int, attr: int) -> None:
    """Emit: draw string label `s` at (row, col) with `attr` via `puts`."""
    a.db(0xBE).abs16(s)                              # mov si, str
    a.db(0xBF).bytes(_w((row * 80 + col) * 2))       # mov di, cell offset
    a.db(0xB4, attr)                                 # mov ah, attr
    a.db(0xE8).rel16("puts")                         # call puts


def _build_loader(labels: List[dict], orgs: List[int], heap: int,
                  max_stream: int, fg_orig: int,
                  lp: Optional[dict]) -> Tuple[bytes, dict]:
    """The loader + browser + settings UI. `lp` is the previous pass's label
    map (None on pass A); the engine-exit retargets need it."""
    a = _Asm(0x100)
    (FG, T5, VGA, VU4, TAN, TANVU, PC1, PC1VU, SBDAC, SBFM,
     SBDACV) = range(11)
    after_play = (lp or {}).get("after_play", 0)

    # ---- retarget every engine's DOS exit to after_play ----------------------
    # exit21 is `mov ax,4C00 / int 21` (5 bytes); overwrite with jmp near + nops
    for lab in labels:
        rel = (after_play - (lab["exit21"] + 3)) & 0xFFFF
        a.db(0xC7, 0x06).bytes(_w(lab["exit21"]))
        a.bytes(_w(0xE9 | ((rel & 0xFF) << 8)))
        a.db(0xC7, 0x06).bytes(_w(lab["exit21"] + 2))
        a.bytes(_w(((rel >> 8) & 0xFF) | 0x9000))
        a.db(0xC6, 0x06).bytes(_w(lab["exit21"] + 4)).db(0x90)

    # ---- probe the hardware once (CPU, speed, Tandy, SB, OPL2, video, mouse);
    # results feed the caps panel, the smart AUTO target, and the mouse UI ----
    a.db(0xE8).rel16("detect_all")

    # ---- parse the command line (PSP: length at 0x80, text at 0x81) ---------
    a.db(0xBE, 0x81, 0x00)                           # mov si, 0x81
    a.db(0x8A, 0x0E, 0x80, 0x00).db(0x30, 0xED)      # mov cl,[0x80]; xor ch,ch
    a.db(0xE3).rel8("j_menu")                        # no args -> browser
    a.label("skipsp")
    a.db(0xAC)                                       # lodsb
    a.db(0x3C, 0x20).db(0x75).rel8("gotname")        # not a space -> the name
    a.db(0xE2).rel8("skipsp")                        # loop skipsp
    a.label("j_menu")
    a.db(0xC6, 0x06).abs16("menu_mode").db(0x01)
    a.db(0xE9).rel16("menu_entry")
    a.label("gotname")
    a.db(0xBF).abs16("fname")                        # mov di, fname
    a.label("copyf")
    a.db(0x3C, 0x0D).db(0x74).rel8("args")           # CR -> flags/done
    a.db(0x3C, 0x20).db(0x74).rel8("args")           # space -> flags/done
    a.db(0xAA)                                       # stosb
    a.db(0xAC)                                       # lodsb
    a.db(0xE2).rel8("copyf")                         # loop copyf
    a.db(0xEB).rel8("argsdone")                      # cx ran out
    # ---- flags (every lodsb pairs with dec cx -- see the /1-as-Tandy bug) ----
    a.label("args")
    a.db(0xE3).rel8("argsdone")                      # jcxz argsdone
    a.db(0xAC).db(0x49)                              # lodsb; dec cx
    a.db(0x3C, 0x2F).db(0x75).rel8("argnext")        # only care past a '/'
    a.db(0xE3).rel8("argsdone")
    a.db(0xAC).db(0x49)                              # lodsb (flag letter); dec cx
    _set_if_eq(a, ord("1"), "v_target", 0x02)        # /1 -> 1voice
    _set_if_eq(a, ord("4"), "v_target", 0x03)        # /4 -> 4voice
    a.db(0x24, 0xDF)                                 # and al,0xDF (uppercase)
    _set_if_eq(a, ord("T"), "v_target", 0x01)        # /T -> tandy
    _set_if_eq(a, ord("S"), "v_target", 0x04)        # /S -> SoundBlaster DAC
    _set_if_eq(a, ord("O"), "v_target", 0x05)        # /O -> OPL2 FM
    _set_if_eq(a, ord("F"), "v_force", 0x01)         # /F -> foreground
    _set_if_eq(a, ord("X"), "v_force", 0x02)         # /X -> ISR
    a.db(0x3C, 0x56).db(0x75).rel8("argnext")        # 'V' + digit?
    a.db(0xE3).rel8("argsdone")
    a.db(0xAC).db(0x49)                              # lodsb (digit); dec cx
    a.db(0x2C, 0x30)                                 # sub al,'0'
    a.db(0xA2).abs16("v_viz")                        # [v_viz] = digit
    a.label("argnext")
    a.db(0xE3).rel8("argsdone").db(0xEB).rel8("args")
    a.label("argsdone")
    a.db(0xC6, 0x05, 0x00)                           # terminate fname
    a.db(0x80, 0x3E).abs16("fname").db(0x00)         # empty name ->
    a.db(0x75, 0x03).db(0xE9).rel16("j_menu")        # ...browser (jne over jmp)

    # ---- playfile: open + header + PERF + choose engine ----------------------
    a.label("playfile")
    a.db(0xE8).rel16("mhide")                        # engines own the screen
    a.db(0xBA).abs16("fname").db(0xB8, 0x00, 0x3D).db(0xCD, 0x21)   # open r/o
    a.db(0x73, 0x03).db(0xE9).rel16("h_e_open")
    a.db(0xA3).abs16("handle")
    _read(a, "fhdr", 16, "h_e_read")
    a.db(0x81, 0x3E).abs16("fhdr").bytes(b"RC")
    _jne_far(a, "h_e_fmt")
    a.db(0x81, 0x3E).abs16("fhdr", 2).bytes(b"T!")
    _jne_far(a, "h_e_fmt")
    a.db(0x80, 0x3E).abs16("fhdr", 4).db(0x01)       # version 1?
    _jne_far(a, "h_e_fmt")
    # resolve the play target into p_target -- NEVER write v_target here (the
    # browser reuses it; auto must stay auto across plays)
    a.db(0xA0).abs16("v_target").db(0xA2).abs16("p_target")
    a.db(0x80, 0x3E).abs16("p_target").db(0x00)
    a.db(0x75).rel8("wantperf")                      # explicit choice wins
    a.db(0xC6, 0x06).abs16("p_target").db(0x03)      # default 4voice
    a.db(0xA0).abs16("fhdr", 6)                      # al = target hint
    _set_if_eq(a, 0x02, "p_target", 0x01)            # hint tandy
    _set_if_eq(a, 0x03, "p_target", 0x02)            # hint 1voice
    _set_if_eq(a, 0x05, "p_target", 0x04)            # hint sb   -> DAC
    _set_if_eq(a, 0x06, "p_target", 0x05)            # hint sbfm -> FM
    # smart AUTO: filter the hint by the hardware actually present (an explicit
    # /flag or settings choice skipped here entirely and is always honored).
    # NO tandy filter: the SN76489 is write-only — unprobeable — and lives on
    # ISA clone cards too, so a tandy hint always plays (at the configured
    # port); the machine check below only UPGRADES a real Tandy 1000.
    a.db(0xA0).abs16("p_target")                     # SB DAC: needs a DSP and
    a.db(0x3C, 0x04).db(0x75).rel8("hf2")            # a CPU fast enough for a
    a.db(0x80, 0x3E).abs16("sb_hw").db(0x01)         # per-sample ISR
    a.db(0x75).rel8("hf2d")
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))
    a.db(0x76).rel8("hf2")                           # fast enough: keep DAC
    a.label("hf2d")
    a.db(0xC6, 0x06).abs16("p_target").db(0x03)
    a.label("hf2")
    a.db(0xA0).abs16("p_target")                     # FM hint, no OPL2?
    a.db(0x3C, 0x05).db(0x75).rel8("hf3")
    a.db(0x80, 0x3E).abs16("opl_hw").db(0x01)
    a.db(0x74).rel8("hf3")
    a.db(0xC6, 0x06).abs16("p_target").db(0x03)
    a.label("hf3")
    a.db(0xA0).abs16("p_target")                     # no better hint on a Tandy
    a.db(0x3C, 0x03).db(0x75).rel8("hf4")            # machine: its native chip
    a.db(0x80, 0x3E).abs16("tandy_hw").db(0x01)
    a.db(0x75).rel8("hf4")
    a.db(0xC6, 0x06).abs16("p_target").db(0x01)
    a.label("hf4")
    a.label("wantperf")
    # the PERF id to search for: the SB DAC (4) eats the 4voice stream (3),
    # the FM engine (5) has its own stream id (4)
    a.db(0xA0).abs16("p_target").db(0xA2).abs16("p_want")
    _set_if_eq(a, 0x04, "p_want", 0x03)
    a.db(0xA0).abs16("p_target")
    _set_if_eq(a, 0x05, "p_want", 0x04)

    a.label("findperf")
    _read(a, "chdr", 8, "h_e_read", exact_to="h_e_nostream")
    a.db(0x81, 0x3E).abs16("chdr").bytes(b"PE")
    a.db(0x75).rel8("skipchunk")
    a.db(0x81, 0x3E).abs16("chdr", 2).bytes(b"RF")
    a.db(0x75).rel8("skipchunk")
    _read(a, "phdr", 16, "h_e_read")
    a.db(0xA0).abs16("phdr")                         # al = PERF target
    a.db(0x3A, 0x06).abs16("p_want")                 # cmp al,[p_want]
    a.db(0x74).rel8("gotperf")
    a.db(0x8B, 0x16).abs16("chdr", 4)                # dx = size low
    a.db(0x83, 0xEA, 0x10)                           # sub dx,16 (header read)
    a.db(0x8B, 0x0E).abs16("chdr", 6)                # cx = size high
    a.db(0x83, 0xD9, 0x00)                           # sbb cx,0
    _seek_cur(a, "h_e_read")
    a.db(0xE9).rel16("findperf")
    a.label("skipchunk")
    a.db(0x8B, 0x16).abs16("chdr", 4)
    a.db(0x8B, 0x0E).abs16("chdr", 6)
    _seek_cur(a, "h_e_read")
    a.db(0xE9).rel16("findperf")

    a.label("gotperf")
    a.db(0xA0).abs16("phdr", 1)                      # stream version: 1 is
    a.db(0x3C, 0x01).db(0x74).rel8("gp_v")           # device-ready; 2/3 are
    a.db(0x3C, 0x02).db(0x74, 0x07)                  # pitch-coded 4voice (3
    a.db(0x3C, 0x03)                                 # adds per-record wave
    _jne_far(a, "h_e_fmt")                           # banks), converted at
    a.db(0x80, 0x3E).abs16("p_want").db(0x03)        # load for the chosen
    _jne_far(a, "h_e_fmt")                           # mix rate
    a.label("gp_v")
    # ---- capacity: the stream loads FAR (CS+0x2000 up to the top of memory);
    # paragraphs needed = (32-bit length + 15) >> 4 vs the PSP's top-of-memory
    # word at [0x0002] (a .COM owns everything up to it)
    a.db(0xA1).abs16("phdr", 12)                     # dx:ax = stream length
    a.db(0x8B, 0x16).abs16("phdr", 14)
    a.db(0x05, 0x0F, 0x00).db(0x83, 0xD2, 0x00)      # += 15
    for _ in range(4):
        a.db(0xD1, 0xEA).db(0xD1, 0xD8)              # dx:ax >>= 4 (paragraphs)
    a.db(0x09, 0xD2)                                 # >1 MB of stream? never
    _jne_far(a, "h_e_big")
    a.db(0x89, 0xC1)                                 # cx = paragraphs
    a.db(0x8C, 0xC8).db(0x05).bytes(_w(_STREAM_SEG))
    a.db(0xA3).abs16("l_sseg")                       # the read cursor segment
    a.db(0x01, 0xC8)                                 # ax = base + paragraphs
    a.db(0x3B, 0x06, 0x02, 0x00)                     # fits under top-of-memory?
    a.db(0x76, 0x03).db(0xE9).rel16("h_e_big")       # ja h_e_big
    # ---- chunked read: 32 KB per int 21h call into successive segments ------
    a.label("rd_l")
    a.db(0xA1).abs16("phdr", 12)                     # anything left?
    a.db(0x0B, 0x06).abs16("phdr", 14)
    a.db(0x74).rel8("rd_done")
    a.db(0xB9).bytes(_w(0x8000))                     # cx = chunk size
    a.db(0x83, 0x3E).abs16("phdr", 14).db(0x00)
    a.db(0x75).rel8("rd_go")                         # >64 KB left: full chunk
    a.db(0xA1).abs16("phdr", 12)
    a.db(0x39, 0xC8)                                 # cmp ax,cx
    a.db(0x73).rel8("rd_go")
    a.db(0x89, 0xC1)                                 # cx = the remainder
    a.label("rd_go")
    a.db(0x8B, 0x1E).abs16("handle")                 # bx first (DS swaps next)
    a.db(0xA1).abs16("l_sseg")
    a.db(0x1E).db(0x8E, 0xD8)                        # push ds; ds = window seg
    a.db(0x31, 0xD2)                                 # dx = 0 (window offset)
    a.db(0xB4, 0x3F).db(0xCD, 0x21)                  # read
    a.db(0x1F)                                       # pop ds
    a.db(0x73, 0x03).db(0xE9).rel16("h_e_read")
    a.db(0x39, 0xC8)                                 # short read?
    _jne_far(a, "h_e_read")
    a.db(0x81, 0x06).abs16("l_sseg").bytes(_w(0x800))    # next 32 KB window
    a.db(0x29, 0x06).abs16("phdr", 12)               # remaining -= bytes read
    a.db(0x83, 0x1E).abs16("phdr", 14).db(0x00)
    a.db(0xEB).rel8("rd_l")
    a.label("rd_done")
    a.db(0x8B, 0x1E).abs16("handle").db(0xB4, 0x3E).db(0xCD, 0x21)   # close

    # ---- effective mix rate: default = the header's (author's) divider; a
    # v2 pitch-coded stream may be re-rated by the RATE setting, in which case
    # samples/sub-tick rescale and the stream converts to increments in place
    a.db(0xA1).abs16("phdr", 2).db(0xA3).abs16("e_div")
    a.db(0xA1).abs16("phdr", 4).db(0xA3).abs16("e_samps")
    a.db(0x80, 0x3E).abs16("phdr", 1).db(0x02)       # pitch-coded (v2/v3)?
    a.db(0x73, 0x03).db(0xE9).rel16("nc_done")       # jae: v1 has nothing to
    #                                                  convert (wave bits ride
    #                                                  the untouched byte 0)
    a.db(0xA0).abs16("v_rate")
    a.db(0x08, 0xC0).db(0x74).rel8("nc_tab")         # AUTO -> author's rate
    a.db(0xB4, 0x00).db(0x01, 0xC0).db(0x89, 0xC6)   # si = setting * 2
    a.db(0x8B, 0x84).abs16("t_rdiv")                 # the preset divider
    # the 33/44K presets exist to push the SPEAKER's delta-sigma carrier
    # ultrasonic; the SB DAC's normal-mode DMA tops out ~23 kHz -> clamp
    a.db(0x80, 0x3E).abs16("p_target").db(0x04)
    a.db(0x75).rel8("nc_ck")
    a.db(0x3D).bytes(_w(54)).db(0x73).rel8("nc_ck")  # divider >= 54: in spec
    a.db(0xB8).bytes(_w(54))                         # else cap at 22 kHz
    a.label("nc_ck")
    a.db(0xA3).abs16("e_div")
    a.db(0xA1).abs16("phdr", 4)                      # rescale samples/sub-tick:
    a.db(0xF7, 0x26).abs16("phdr", 2)                # dx:ax = samps * div
    a.db(0x8B, 0x1E).abs16("e_div")
    a.db(0x89, 0xD9).db(0xD1, 0xE9)                  # cx = e_div/2 (rounding)
    a.db(0x01, 0xC8).db(0x83, 0xD2, 0x00)
    a.db(0xF7, 0xF3)                                 # / e_div
    a.db(0xA3).abs16("e_samps")
    a.label("nc_tab")
    a.db(0xE8).rel16("build_ptab")                   # increments for e_div...
    a.db(0xE8).rel16("conv_v2")                      # ...written into the heap
    a.label("nc_done")

    # ---- choose + patch + go -------------------------------------------------
    a.db(0xA0).abs16("p_target")
    a.db(0x3C, 0x01)
    _je_far(a, "go_tandy")
    a.db(0x3C, 0x02)
    _je_far(a, "go_1voice")
    a.db(0x3C, 0x04)
    _je_far(a, "go_sbdac")
    a.db(0x3C, 0x05)
    _je_far(a, "go_sbfm")
    a.db(0xA0).abs16("v_force")                      # 4voice: /F fg, /X isr
    a.db(0x3C, 0x01)
    _je_far(a, "go_fg")
    a.db(0x3C, 0x02)
    _je_far(a, "go_isr")
    a.db(0xA1).abs16("cal_val")                      # AX = startup calibration
    a.db(0x3D).bytes(_w(_CAL_THRESH))
    a.db(0x76, 0x03)                                 # jbe +3 (fast -> ISR)
    a.db(0xE9).rel16("go_fg")                        # slow CPU -> foreground
    a.db(0xE9).rel16("go_isr")

    a.label("go_tandy")                              # combo: V cycles the display
    a.db(0x80, 0x3E).abs16("v_viz").db(0x06)         # explicit VU -> standalone
    _je_far(a, "go_tanvu")                            # (keeps that body reachable)
    _emit_patch_tport(a, labels[TAN])                # configured SN76489 port
    _emit_patch_curviz(a, labels[TAN], ["text5", "vu", "none"])
    _emit_patch_pv(a, labels[TAN], orgs[TAN])
    a.label("go_tanvu")
    _emit_patch_tport(a, labels[TANVU])
    _emit_patch_pv(a, labels[TANVU], orgs[TANVU])
    a.label("go_1voice")                             # combo: V cycles the display
    a.db(0x80, 0x3E).abs16("v_viz").db(0x06)
    _je_far(a, "go_1vvu")
    _emit_patch_curviz(a, labels[PC1], ["text5", "vu", "none"])
    _emit_patch_pv(a, labels[PC1], orgs[PC1])
    a.label("go_1vvu")
    _emit_patch_pv(a, labels[PC1VU], orgs[PC1VU])
    a.label("go_fg")                                 # restore the quit-NOPped jmp
    a.db(0xC7, 0x06).bytes(_w(labels[FG]["fgjmp"])).bytes(_w(fg_orig))
    _emit_patch_fg(a, labels[FG], orgs[FG])
    a.label("go_isr")                                # /V9 none -> the FG engine
    a.db(0xA0).abs16("v_viz")                        # (truly display-free);
    a.db(0x3C, 0x09)                                 # /V8 vga, /V6 vu, else text5
    _je_far(a, "go_fg")
    a.db(0x3C, 0x08)
    a.db(0x75).rel8("gi_n8")                         # not a VGA request
    a.db(0x80, 0x3E).abs16("vid_t").db(0x04)         # VGA hardware present?
    a.db(0x72).rel8("gi_n8")                         # no -> the text5 monitor
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))
    a.db(0x77).rel8("gi_n8")                         # slow CPU -> text5 (blit too
    a.db(0xE9).rel16("go_vga")                       # heavy)
    a.label("gi_n8")
    a.db(0x3C, 0x06)
    _je_far(a, "go_vu4")
    _emit_gate_vga(a, labels[T5])                    # gate the combo's VGA slot
    _emit_patch_isr(a, labels[T5], orgs[T5])
    a.label("go_vga")
    _emit_patch_isr(a, labels[VGA], orgs[VGA])
    a.label("go_vu4")
    _emit_patch_isr(a, labels[VU4], orgs[VU4])
    a.label("go_sbdac")                              # SB DAC combo (V cycles
    a.db(0xA0).abs16("v_viz").db(0x3C, 0x08)         # MLT-TEXT/VU/real-VGA/none)
    a.db(0x75).rel8("gsd_combo")                     # explicit /V8 + VGA hw ->
    a.db(0x80, 0x3E).abs16("vid_t").db(0x04)         # the standalone real-scope
    a.db(0x72).rel8("gsd_combo")                     # body (keeps it reachable)
    _emit_patch_sbdac(a, labels[SBDACV], orgs[SBDACV])
    a.label("gsd_combo")
    _emit_gate_vga(a, labels[SBDAC])                  # DAC's own VGA slot (real)
    _emit_patch_curviz(a, labels[SBDAC], ["text5", "vu", "vga", "none"])
    _emit_patch_sbdac(a, labels[SBDAC], orgs[SBDAC])
    a.label("go_sbfm")                               # FM combo (MLT-TEXT/VU/none)
    _emit_patch_curviz(a, labels[SBFM], ["text5", "vu", "none"])
    _emit_patch_isr(a, labels[SBFM], orgs[SBFM])

    # ---- after a song: back to the browser, or exit in CLI mode --------------
    a.label("after_play")
    a.db(0x80, 0x3E).abs16("menu_mode").db(0x01)
    a.db(0x74, 0x05)                                 # je +5 -> menu
    a.db(0xB8, 0x00, 0x4C).db(0xCD, 0x21)            # CLI: exit clean
    a.db(0xE9).rel16("menu_entry")

    # ---- the browser ---------------------------------------------------------
    a.label("menu_entry")
    a.db(0xB8, 0x03, 0x00).db(0xCD, 0x10)            # text mode 3 (clears)
    a.db(0xB4, 0x01).db(0xB9, 0x00, 0x20).db(0xCD, 0x10)   # hide the blinking
    a.db(0x80, 0x3E).abs16("mouse_hw").db(0x00)      # cursor; mouse reset
    a.db(0x74).rel8("me_nm")                         # (engines change video
    a.db(0x31, 0xC0).db(0xCD, 0x33)                  # modes behind its back)
    a.label("me_nm")
    a.db(0xC7, 0x06).abs16("fcount").bytes(_w(0))
    a.db(0x1E, 0x07)                                 # push ds; pop es (movsb)
    a.db(0xBA).abs16("patstr")                       # dx = "*.RCT"
    a.db(0x31, 0xC9)                                 # cx = 0 (normal attrs)
    a.db(0xB4, 0x4E).db(0xCD, 0x21)                  # FindFirst
    a.db(0x73).rel8("mf_copy")                       # found one
    a.db(0xE9).rel16("m_none")
    a.label("mf_copy")
    a.db(0xA0).abs16("fcount")                       # al = fcount (< 64)
    a.db(0xB3, 13).db(0xF6, 0xE3)                    # mov bl,13; mul bl
    a.db(0x05).abs16("ftab")                         # add ax, ftab
    a.db(0x89, 0xC7)                                 # di = slot
    a.db(0xBE, 0x9E, 0x00)                           # si = DTA+0x1E (filename)
    a.db(0xB9, 13, 0x00).db(0xF3, 0xA4)              # cx=13; rep movsb
    a.db(0xFF, 0x06).abs16("fcount")                 # fcount++
    a.db(0x83, 0x3E).abs16("fcount").db(_MAX_FILES)
    a.db(0x73).rel8("mf_done")                       # table full
    a.db(0xB4, 0x4F).db(0xCD, 0x21)                  # FindNext
    a.db(0x73).rel8("mf_copy")
    a.label("mf_done")
    a.db(0xA1).abs16("sel")                          # clamp sel < fcount
    a.db(0x3B, 0x06).abs16("fcount")
    a.db(0x72).rel8("browser")
    a.db(0xA1).abs16("fcount").db(0x48)              # sel = fcount-1
    a.db(0xA3).abs16("sel")
    a.label("browser")
    a.db(0xE8).rel16("mhide")                        # redraws under a driver
    a.db(0xE8).rel16("draw_browser")                 # cursor leave droppings
    a.db(0xE8).rel16("mshow")
    # ---- wait loop: keyboard OR mouse (int 33h AX=5 press counters miss no
    # clicks regardless of the ~18 Hz hlt poll; CX/DX = position AT the press)
    a.label("b_key")
    a.db(0xF4)                                       # hlt (wake on any IRQ)
    a.db(0xB4, 0x01).db(0xCD, 0x16)                  # key waiting?
    a.db(0x74, 0x03).db(0xE9).rel16("b_haskey")      # jz over jmp
    a.db(0x80, 0x3E).abs16("mouse_hw").db(0x00)
    a.db(0x74).rel8("b_key")                         # no mouse -> keep waiting
    a.db(0xB8, 0x05, 0x00).db(0x31, 0xDB).db(0xCD, 0x33)   # left presses since
    a.db(0x09, 0xDB)                                 # last poll (BX = count)
    a.db(0x75).rel8("b_lclick")
    a.db(0xB8, 0x05, 0x00).db(0xBB, 0x01, 0x00).db(0xCD, 0x33)   # right presses
    a.db(0x09, 0xDB)
    a.db(0x74).rel8("b_key")
    a.db(0xE9).rel16("settings")                     # right-click -> settings
    a.label("b_lclick")                              # text cell = pixel/8
    a.db(0xD1, 0xE9).db(0xD1, 0xE9).db(0xD1, 0xE9)   # shr cx,1 x3 (column)
    a.db(0xD1, 0xEA).db(0xD1, 0xEA).db(0xD1, 0xEA)   # shr dx,1 x3 (row)
    # left of the divider = the file box; right = the control panel; the
    # SYSTEM info panel (rows 19+) matches nothing and is NOT clickable
    a.db(0x83, 0xF9, 53).db(0x73).rel8("bc_r")       # col >= 53: right panel
    a.db(0x83, 0xFA, 0x01).db(0x72).rel8("bc_k")     # list rows 1..17: click
    a.db(0x83, 0xFA, _LIST_ROWS).db(0x77).rel8("bc_k")   # selects; click the
    a.db(0xA1).abs16("top").db(0x01, 0xD0)           # selected row = play
    a.db(0x83, 0xE8, 0x01)                           # index = top + row - 1
    a.db(0x3B, 0x06).abs16("fcount")
    a.db(0x73).rel8("bc_k")                          # past the end: ignore
    a.db(0x3B, 0x06).abs16("sel")
    _je_far(a, "b_play")                             # already selected -> play
    a.db(0xA3).abs16("sel")
    a.db(0xE9).rel16("browser")                      # select + redraw
    a.label("bc_r")                                  # right panel: buttons on
    a.db(0x83, 0xFA, 2).db(0x75).rel8("bc_r1")       # rows 2/4/6, values on
    a.db(0xE9).rel16("b_play")                       # rows 9/11/13/15
    a.label("bc_r1")
    a.db(0x83, 0xFA, 4).db(0x75).rel8("bc_r2")
    a.db(0xE9).rel16("settings")
    a.label("bc_r2")
    a.db(0x83, 0xFA, 6).db(0x75).rel8("bc_r3")
    a.db(0xE9).rel16("b_quit")
    a.label("bc_r3")
    a.db(0x83, 0xFA, 9).db(0x75).rel8("bc_r4")
    a.db(0xE8).rel16("cyc_t")
    a.db(0xE9).rel16("browser")
    a.label("bc_r4")
    a.db(0x83, 0xFA, 11).db(0x75).rel8("bc_r5")
    a.db(0xE8).rel16("cyc_e")
    a.db(0xE9).rel16("browser")
    a.label("bc_r5")
    a.db(0x83, 0xFA, 13).db(0x75).rel8("bc_r6")
    a.db(0xE8).rel16("cyc_v")
    a.db(0xE9).rel16("browser")
    a.label("bc_r6")
    a.db(0x83, 0xFA, 15).db(0x75).rel8("bc_r7")
    a.db(0xE8).rel16("cyc_p")
    a.db(0xE9).rel16("browser")
    a.label("bc_r7")
    a.db(0x83, 0xFA, 17).db(0x75).rel8("bc_k")
    a.db(0xE8).rel16("cyc_r")
    a.db(0xE9).rel16("browser")
    a.label("bc_k")
    a.db(0xE9).rel16("b_key")
    # ---- keyboard: consume + dispatch (unchanged keys) -----------------------
    a.label("b_haskey")
    a.db(0x30, 0xE4).db(0xCD, 0x16)                  # int 16h: read the key
    a.db(0x3C, 0x1B)                                 # Esc?
    _je_far(a, "b_quit")
    a.db(0x3C, 0x0D)                                 # Enter?
    _je_far(a, "b_play")
    a.db(0x80, 0xFC, 0x48)                           # up arrow?
    _je_far(a, "b_up")
    a.db(0x80, 0xFC, 0x50)                           # down arrow?
    _je_far(a, "b_down")
    a.db(0x24, 0xDF).db(0x3C, ord("S"))              # S -> settings
    _je_far(a, "settings")
    a.db(0xE9).rel16("b_key")
    a.label("b_up")
    a.db(0xA1).abs16("sel").db(0x09, 0xC0)           # ax=sel; or ax,ax
    a.db(0x74).rel8("b_up0")
    a.db(0x48).db(0xA3).abs16("sel")                 # sel--
    a.label("b_up0")
    a.db(0xE9).rel16("browser")
    a.label("b_down")
    a.db(0xA1).abs16("sel").db(0x40)                 # ax=sel+1
    a.db(0x3B, 0x06).abs16("fcount")
    a.db(0x73).rel8("b_dn0")                         # already at the end
    a.db(0xA3).abs16("sel")
    a.label("b_dn0")
    a.db(0xE9).rel16("browser")
    a.label("b_play")
    a.db(0xA0).abs16("sel")                          # al = sel (< 64)
    a.db(0xB3, 13).db(0xF6, 0xE3)                    # * 13
    a.db(0x05).abs16("ftab")
    a.db(0x89, 0xC6)                                 # si = slot
    a.db(0xBF).abs16("fname")                        # di = fname
    a.db(0x1E, 0x07)                                 # es = ds
    a.db(0xB9, 13, 0x00).db(0xF3, 0xA4)              # copy the name
    a.db(0xE9).rel16("playfile")
    a.label("b_quit")
    a.db(0xE8).rel16("mhide")
    a.db(0xB8, 0x03, 0x00).db(0xCD, 0x10)            # leave a clean screen
    a.db(0xB8, 0x00, 0x4C).db(0xCD, 0x21)

    # ---- option cyclers (keys, clicks, and the side panel all share these).
    # A slow CPU (startup calibration over threshold) HIDES what it can't run:
    # the per-sample ISR engine and the SB DAC target skip past on the cycle.
    a.label("cyc_t")
    a.db(0xA0).abs16("v_target").db(0xFE, 0xC0)      # target: 0..5 cycle
    a.db(0x3C, 0x06).db(0x72, 0x02).db(0xB0, 0x00)   # wrap past OPL-FM
    a.db(0x3C, 0x04).db(0x75).rel8("ct_k")           # landing on SB-DAC?
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))
    a.db(0x76).rel8("ct_k")                          # fast enough: allowed
    a.db(0xB0, 0x05)                                 # slow: skip to OPL-FM
    a.label("ct_k")
    a.db(0xA2).abs16("v_target")
    a.db(0xC3)
    a.label("cyc_e")
    a.db(0xE8).rel16("attr_ed").db(0x80, 0xFC, 0x08)   # unsupported target?
    a.db(0x75, 0x01).db(0xC3)                        # grey -> no-op
    a.db(0xA0).abs16("v_force").db(0xFE, 0xC0)       # engine: 0..2 cycle
    a.db(0x3C, 0x03).db(0x72, 0x02).db(0xB0, 0x00)
    a.db(0x3C, 0x02).db(0x75).rel8("ce_k")           # landing on ISR?
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))
    a.db(0x76).rel8("ce_k")
    a.db(0xB0, 0x00)                                 # slow: back to AUTO
    a.label("ce_k")
    a.db(0xA2).abs16("v_force")
    a.db(0xC3)
    a.label("cyc_p")
    a.db(0xE8).rel16("attr_tp").db(0x80, 0xFC, 0x08)   # non-Tandy target?
    a.db(0x75, 0x01).db(0xC3)                        # grey -> no-op
    a.db(0xA0).abs16("v_tport").db(0xFE, 0xC0)       # tandy port: 0..2 cycle
    a.db(0x3C, 0x03).db(0x72, 0x02).db(0xB0, 0x00)   # (C0 / 1E0 / 2C0)
    a.db(0xA2).abs16("v_tport")
    a.db(0xC3)
    a.label("cyc_r")
    a.db(0xE8).rel16("attr_ed").db(0x80, 0xFC, 0x08)   # unsupported target?
    a.db(0x75, 0x01).db(0xC3)                        # grey -> no-op
    a.db(0xA0).abs16("v_rate").db(0xFE, 0xC0)        # rate: AUTO/8/12/16/22/
    a.db(0x3C, 0x07).db(0x72, 0x02).db(0xB0, 0x00)   # 33/44K (33/44 push the
    a.db(0x3C, 0x05).db(0x72).rel8("cr_k")           # speaker's delta-sigma
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))   # carrier
    a.db(0x76).rel8("cr_k")                          # ultrasonic -- but a slow
    a.db(0xB0, 0x00)                                 # CPU can't mix that fast:
    a.label("cr_k")                                  # hide them (wrap to AUTO)
    a.db(0xA2).abs16("v_rate")
    a.db(0xC3)
    a.label("cyc_v")                                 # display: 0>5>6>8>9>0
    a.db(0xA0).abs16("v_viz")
    a.db(0x3C, 0x00).db(0x74).rel8("sv5")
    a.db(0x3C, 0x05).db(0x74).rel8("sv6")
    a.db(0x3C, 0x06).db(0x74).rel8("sv8")
    a.db(0x3C, 0x08).db(0x74).rel8("sv9")
    a.db(0xB0, 0x00).db(0xEB).rel8("svd")
    a.label("sv5"); a.db(0xB0, 0x05).db(0xEB).rel8("svd")
    a.label("sv6"); a.db(0xB0, 0x06).db(0xEB).rel8("svd")
    a.label("sv8")                                   # VGA (mode 13h, 64KB blit):
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))
    a.db(0x76, 0x04).db(0xB0, 0x09).db(0xEB).rel8("svd")   # slow CPU -> skip to NONE
    a.db(0xB0, 0x08).db(0xEB).rel8("svd")
    a.label("sv9"); a.db(0xB0, 0x09)                 # NONE (blank screen)
    a.label("svd")
    a.db(0xA2).abs16("v_viz")
    a.db(0xC3)

    # ---- the settings screen -------------------------------------------------
    a.label("settings")
    a.db(0xE8).rel16("mhide")
    a.db(0xE8).rel16("draw_settings")
    a.db(0xE8).rel16("mshow")
    a.label("s_key")
    a.db(0xF4)                                       # hlt
    a.db(0xB4, 0x01).db(0xCD, 0x16)                  # key waiting?
    a.db(0x74, 0x03).db(0xE9).rel16("s_haskey")
    a.db(0x80, 0x3E).abs16("mouse_hw").db(0x00)
    a.db(0x74).rel8("s_key")
    a.db(0xB8, 0x05, 0x00).db(0x31, 0xDB).db(0xCD, 0x33)   # left presses
    a.db(0x09, 0xDB)
    a.db(0x75).rel8("s_click")
    a.db(0xB8, 0x05, 0x00).db(0xBB, 0x01, 0x00).db(0xCD, 0x33)   # right presses
    a.db(0x09, 0xDB)
    a.db(0x74).rel8("s_key")
    a.db(0xE9).rel16("browser")                      # right-click -> back
    a.label("s_click")
    a.db(0xD1, 0xEA).db(0xD1, 0xEA).db(0xD1, 0xEA)   # shr dx,1 x3 (row)
    a.db(0x83, 0xFA, 4).db(0x75).rel8("sc_1")        # row 4: target
    a.db(0xE8).rel16("cyc_t")
    a.db(0xE9).rel16("settings")
    a.label("sc_1")
    a.db(0x83, 0xFA, 6).db(0x75).rel8("sc_2")        # row 6: engine
    a.db(0xE8).rel16("cyc_e")
    a.db(0xE9).rel16("settings")
    a.label("sc_2")
    a.db(0x83, 0xFA, 8).db(0x75).rel8("sc_2p")       # row 8: display
    a.db(0xE8).rel16("cyc_v")
    a.db(0xE9).rel16("settings")
    a.label("sc_2p")
    a.db(0x83, 0xFA, 10).db(0x75).rel8("sc_2r")      # row 10: tandy port
    a.db(0xE8).rel16("cyc_p")
    a.db(0xE9).rel16("settings")
    a.label("sc_2r")
    a.db(0x83, 0xFA, 12).db(0x75).rel8("sc_3")       # row 12: mix rate
    a.db(0xE8).rel16("cyc_r")
    a.db(0xE9).rel16("settings")
    a.label("sc_3")
    a.db(0x83, 0xFA, 18).db(0x75).rel8("s_key_j")    # row 18: back
    a.db(0xE9).rel16("browser")
    a.label("s_haskey")
    a.db(0x30, 0xE4).db(0xCD, 0x16)
    a.db(0x3C, 0x1B)                                 # Esc -> browser
    _je_far(a, "browser")
    a.db(0x24, 0xDF)
    a.db(0x3C, ord("T")).db(0x75).rel8("s_e")
    a.db(0xE8).rel16("cyc_t")
    a.db(0xEB).rel8("settings_j")
    a.label("s_e")
    a.db(0x3C, ord("E")).db(0x75).rel8("s_v")
    a.db(0xE8).rel16("cyc_e")
    a.db(0xEB).rel8("settings_j")
    a.label("s_v")
    a.db(0x3C, ord("V")).db(0x75).rel8("s_p")
    a.db(0xE8).rel16("cyc_v")
    a.db(0xEB).rel8("settings_j")
    a.label("s_p")
    a.db(0x3C, ord("P")).db(0x75).rel8("s_r")
    a.db(0xE8).rel16("cyc_p")
    a.db(0xEB).rel8("settings_j")
    a.label("s_r")
    a.db(0x3C, ord("R")).db(0x75).rel8("s_key_j")
    a.db(0xE8).rel16("cyc_r")
    a.label("settings_j")
    a.db(0xE9).rel16("settings")
    a.label("s_key_j")
    a.db(0xE9).rel16("s_key")

    a.label("m_none")
    a.db(0xBA).abs16("m_nofiles").db(0xB4, 0x09).db(0xCD, 0x21)
    a.db(0xB8, 0x01, 0x4C).db(0xCD, 0x21)

    # ---- drawing routines ----------------------------------------------------
    a.label("cls")                                   # clear to grey-on-black
    a.db(0xB8, 0x00, 0xB8).db(0x8E, 0xC0)            # es = 0xB800
    a.db(0x31, 0xFF)                                 # di = 0
    a.db(0xB8, 0x20, 0x07)                           # ax = attr 07, space
    a.db(0xB9).bytes(_w(2000)).db(0xF3, 0xAB)        # rep stosw
    a.db(0xC3)

    a.label("puts")                                  # si=str di=cell ah=attr
    a.db(0x53)                                       # push bx (caller's)
    a.db(0xBB, 0x00, 0xB8).db(0x8E, 0xC3)            # es = 0xB800
    a.label("puts_l")
    a.db(0xAC).db(0x08, 0xC0)                        # lodsb; or al,al
    a.db(0x74).rel8("puts_d")
    a.db(0xAB)                                       # stosw (char + attr)
    a.db(0xEB).rel8("puts_l")
    a.label("puts_d")
    a.db(0x5B).db(0xC3)                              # pop bx; ret

    # value-string lookups: al = index -> si = table + al*stride
    for name, table, stride in (("vstr_t", "t_tgt", 10), ("vstr_e", "t_eng", 7),
                                ("vstr_v", "t_viz", 10)):
        a.label(name)
        a.db(0xB4, 0x00)                             # ah = 0
        a.db(0xB2, stride).db(0xF6, 0xE2)            # mov dl,stride; mul dl
        a.db(0x05).abs16(table)                      # add ax, table
        a.db(0x89, 0xC6)                             # si = ax
        a.db(0xC3)
    # ENGINE + RATE apply only to the 4voice and SB-DAC targets; TNYPORT only
    # to Tandy. These return AH = bright (0x0E) when the current target
    # supports the option, else grey (0x08) -- the value renders greyed and
    # its click/cycle no-ops, so unsupported options read as disabled.
    a.label("attr_ed")                               # engine/rate: spk4 or DAC
    a.db(0xA0).abs16("v_target").db(0x3C, 0x03).db(0x74).rel8("ae_y")
    a.db(0x3C, 0x04).db(0x74).rel8("ae_y")
    a.db(0xB4, 0x08).db(0xC3)                        # grey
    a.label("ae_y"); a.db(0xB4, 0x0E).db(0xC3)       # bright
    a.label("attr_tp")                               # tandy port: Tandy target
    a.db(0xA0).abs16("v_target").db(0x3C, 0x01).db(0x74).rel8("at_y")
    a.db(0xB4, 0x08).db(0xC3)
    a.label("at_y"); a.db(0xB4, 0x0E).db(0xC3)
    a.label("viz_idx")                               # al 0/5/6/8/9 -> 0..4
    a.db(0x3C, 0x05).db(0x74).rel8("vi1")
    a.db(0x3C, 0x06).db(0x74).rel8("vi2")
    a.db(0x3C, 0x08).db(0x74).rel8("vi3")
    a.db(0x3C, 0x09).db(0x74).rel8("vi4")
    a.db(0xB0, 0x00).db(0xC3)
    a.label("vi1"); a.db(0xB0, 0x01).db(0xC3)
    a.label("vi2"); a.db(0xB0, 0x02).db(0xC3)
    a.label("vi3"); a.db(0xB0, 0x03).db(0xC3)
    a.label("vi4"); a.db(0xB0, 0x04).db(0xC3)

    def _val(row, col, attr):                        # puts SI at (row, col)
        a.db(0xBF).bytes(_w((row * 80 + col) * 2)).db(0xB4, attr)
        a.db(0xE8).rel16("puts")

    # ---- the browser: bordered two-column layout (single-line box) -----------
    #   row 0     top border + title
    #   rows 1-19 file box (left) | control panel (right of the col-39 bar):
    #             [ PLAY ] r2, [ SETTINGS ] r4, [ QUIT ] r6, then the
    #             clickable values TARGET r9 / ENGINE r11 / DISPLAY r13 /
    #             TNYPORT r15
    #   row 20    separator titled SYSTEM
    #   rows21-22 info panel, BLUE background = read-only (not clickable)
    #   row 23    bottom border;  row 24 key hints
    a.label("draw_browser")
    a.db(0xE8).rel16("cls")
    a.db(0xE8).rel16("draw_frame")
    _puts_at(a, "s_bplay", 2, 55, 0x0F)              # clickable buttons
    _puts_at(a, "s_bset", 4, 55, 0x0F)
    _puts_at(a, "s_bquit", 6, 55, 0x0F)
    _puts_at(a, "s_rt", 9, 54, 0x08)                 # option rows: label +
    _puts_at(a, "s_re", 11, 54, 0x08)                # clickable value
    _puts_at(a, "s_rv", 13, 54, 0x08)
    _puts_at(a, "s_rp", 15, 54, 0x08)
    _puts_at(a, "s_rr", 17, 54, 0x08)
    def _valAH(row, col):                            # puts SI at (row,col), AH set
        a.db(0xBF).bytes(_w((row * 80 + col) * 2))
        a.db(0xE8).rel16("puts")

    a.db(0xA0).abs16("v_target")
    a.db(0xE8).rel16("vstr_t")
    _val(9, 62, 0x0E)
    a.db(0xA0).abs16("v_force")                      # ENGINE (grey if n/a)
    a.db(0xE8).rel16("vstr_e").db(0xE8).rel16("attr_ed")
    _valAH(11, 62)
    a.db(0xA0).abs16("v_viz")
    a.db(0xE8).rel16("viz_idx")
    a.db(0xE8).rel16("vstr_v")
    _val(13, 62, 0x0E)
    a.db(0xA0).abs16("v_tport")                      # TNYPORT (grey if n/a)
    a.db(0xE8).rel16("vstr_p").db(0xE8).rel16("attr_tp")
    _valAH(15, 62)
    a.db(0xA0).abs16("v_rate")                       # RATE (grey if n/a)
    a.db(0xE8).rel16("vstr_r").db(0xE8).rel16("attr_ed")
    _valAH(17, 62)
    _puts_at(a, "s_rhint", 19, 54, 0x08)
    _puts_at(a, "s_keys", 24, 1, 0x08)
    a.db(0xE8).rel16("draw_caps")
    # scroll window: top <= sel <= top+LIST_ROWS-1
    a.db(0xA1).abs16("sel")
    a.db(0x3B, 0x06).abs16("top")
    a.db(0x73).rel8("dwt1")                          # sel >= top: ok
    a.db(0xA3).abs16("top")
    a.label("dwt1")
    a.db(0xA1).abs16("top").db(0x05).bytes(_w(_LIST_ROWS - 1))
    a.db(0x3B, 0x06).abs16("sel")
    a.db(0x73).rel8("dwt2")                          # sel <= top+N-1: ok
    a.db(0xA1).abs16("sel").db(0x2D).bytes(_w(_LIST_ROWS - 1))
    a.db(0xA3).abs16("top")
    a.label("dwt2")
    a.db(0xBD, 0x00, 0x00)                           # bp = row i
    a.label("dw_row")
    a.db(0xA1).abs16("top").db(0x01, 0xE8)           # ax = top + i
    a.db(0x3B, 0x06).abs16("fcount")
    a.db(0x73).rel8("dw_done")                       # past the end
    a.db(0x50)                                       # push idx
    a.db(0xB3, 13).db(0xF6, 0xE3)                    # * 13
    a.db(0x05).abs16("ftab")
    a.db(0x89, 0xC6)                                 # si = name
    a.db(0x89, 0xE8)                                 # ax = bp (row i)
    a.db(0x05, 0x01, 0x00)                           # + 1 (list starts row 1)
    a.db(0xB2, 160).db(0xF6, 0xE2)                   # * 160 bytes/row
    a.db(0x05, 0x06, 0x00)                           # + col 3 (cell*2)
    a.db(0x89, 0xC7)                                 # di = cell
    a.db(0x58)                                       # pop idx
    a.db(0x3B, 0x06).abs16("sel")
    a.db(0x74).rel8("dw_sel")
    a.db(0xB4, 0x07)                                 # normal attr
    a.db(0xEB).rel8("dw_put")
    a.label("dw_sel")
    a.db(0x56).db(0x57)                              # push si, di
    a.db(0x83, 0xEF, 0x04)                           # marker two cells left
    a.db(0xBE).abs16("s_mark").db(0xB4, 0x0A)
    a.db(0xE8).rel16("puts")
    a.db(0x5F).db(0x5E)                              # pop di, si
    a.db(0xB4, 0x0F)                                 # bright attr
    a.label("dw_put")
    a.db(0xE8).rel16("puts")
    a.db(0x45)                                       # bp++
    a.db(0x83, 0xFD, _LIST_ROWS)                     # all rows drawn?
    a.db(0x72).rel8("dw_row")
    a.label("dw_done")
    a.db(0xC3)

    a.label("draw_settings")
    a.db(0xE8).rel16("cls")
    _puts_at(a, "s_settitle", 0, 2, 0x0F)
    _puts_at(a, "s_lt", 4, 4, 0x07)
    _puts_at(a, "s_le", 6, 4, 0x07)
    _puts_at(a, "s_lv", 8, 4, 0x07)
    _puts_at(a, "s_lp", 10, 4, 0x07)
    _puts_at(a, "s_lr", 12, 4, 0x07)
    _puts_at(a, "s_n1", 13, 4, 0x08)
    _puts_at(a, "s_n2", 14, 4, 0x08)
    _puts_at(a, "s_n3", 15, 4, 0x08)
    _puts_at(a, "s_n4", 16, 4, 0x08)
    _puts_at(a, "s_n5", 17, 4, 0x08)
    _puts_at(a, "s_back", 18, 4, 0x08)
    a.db(0xA0).abs16("v_target")
    a.db(0xE8).rel16("vstr_t")
    a.db(0xBF).bytes(_w((4 * 80 + 18) * 2)).db(0xB4, 0x0E)
    a.db(0xE8).rel16("puts")
    a.db(0xA0).abs16("v_force")                      # ENGINE (grey if n/a)
    a.db(0xE8).rel16("vstr_e").db(0xE8).rel16("attr_ed")
    a.db(0xBF).bytes(_w((6 * 80 + 18) * 2))
    a.db(0xE8).rel16("puts")
    a.db(0xA0).abs16("v_viz")
    a.db(0xE8).rel16("viz_idx")
    a.db(0xE8).rel16("vstr_v")
    a.db(0xBF).bytes(_w((8 * 80 + 18) * 2)).db(0xB4, 0x0E)
    a.db(0xE8).rel16("puts")
    a.db(0xA0).abs16("v_tport")                      # TNYPORT (grey if n/a)
    a.db(0xE8).rel16("vstr_p").db(0xE8).rel16("attr_tp")
    a.db(0xBF).bytes(_w((10 * 80 + 18) * 2))
    a.db(0xE8).rel16("puts")
    a.db(0xA0).abs16("v_rate")                       # RATE (grey if n/a)
    a.db(0xE8).rel16("vstr_r").db(0xE8).rel16("attr_ed")
    a.db(0xBF).bytes(_w((12 * 80 + 18) * 2))
    a.db(0xE8).rel16("puts")
    a.db(0xE8).rel16("draw_caps")
    a.db(0xC3)

    # ---- mouse cursor helpers (no-ops without a driver) ----------------------
    a.label("mshow")
    a.db(0x80, 0x3E).abs16("mouse_hw").db(0x00)
    a.db(0x74).rel8("ms_r")
    a.db(0xB8, 0x01, 0x00).db(0xCD, 0x33)
    a.label("ms_r")
    a.db(0xC3)
    a.label("mhide")
    a.db(0x80, 0x3E).abs16("mouse_hw").db(0x00)
    a.db(0x74).rel8("mh_r")
    a.db(0xB8, 0x02, 0x00).db(0xCD, 0x33)
    a.label("mh_r")
    a.db(0xC3)

    # ---- capability panel value lookups --------------------------------------
    a.label("vstr_c")                                # al -> si (8-byte slots)
    a.db(0xB4, 0x00).db(0xB2, 0x08).db(0xF6, 0xE2)
    a.db(0x05).abs16("t_cpu").db(0x89, 0xC6)
    a.db(0xC3)
    a.label("vstr_d")                                # al -> si (6-byte slots)
    a.db(0xB4, 0x00).db(0xB2, 0x06).db(0xF6, 0xE2)
    a.db(0x05).abs16("t_vid2").db(0x89, 0xC6)
    a.db(0xC3)
    a.label("vstr_s")                                # al -> si (speed classes)
    a.db(0xB4, 0x00).db(0xB2, 0x06).db(0xF6, 0xE2)
    a.db(0x05).abs16("t_speed").db(0x89, 0xC6)
    a.db(0xC3)
    a.label("vstr_p")                                # al -> si (tandy ports)
    a.db(0xB4, 0x00).db(0xB2, 0x06).db(0xF6, 0xE2)
    a.db(0x05).abs16("t_tps").db(0x89, 0xC6)
    a.db(0xC3)
    a.label("vstr_r")                                # al -> si (mix rates)
    a.db(0xB4, 0x00).db(0xB2, 0x06).db(0xF6, 0xE2)
    a.db(0x05).abs16("t_rate").db(0x89, 0xC6)
    a.db(0xC3)
    a.label("ynstr")                                 # al flag -> si YES / --
    a.db(0x08, 0xC0)
    a.db(0x75).rel8("yn_1")
    a.db(0xBE).abs16("s_no2")
    a.db(0xC3)
    a.label("yn_1")
    a.db(0xBE).abs16("s_yes")
    a.db(0xC3)

    # ---- the screen frame: single-line borders + section bars (browser) ------
    a.label("draw_frame")
    _puts_at(a, "s_btop", 0, 0, 0x07)                # ┌─..┬..─┐
    _puts_at(a, "s_bsep", 20, 0, 0x07)               # ├─..┴..─┤
    _puts_at(a, "s_bbot", 23, 0, 0x07)               # └─....─┘
    a.db(0xB8, 0x00, 0xB8).db(0x8E, 0xC0)            # es = 0xB800
    a.db(0xB8, 0xB3, 0x07)                           # ax = │ grey
    a.db(0xBF).bytes(_w(160))                        # di = row 1, col 0
    a.db(0xB9).bytes(_w(_LIST_ROWS))                 # content rows 1..19
    a.label("df_v1")
    a.db(0x26, 0x89, 0x05)                           # col 0
    a.db(0x26, 0x89, 0x45, 104)                      # col 52 (divider)
    a.db(0x26, 0x89, 0x85).bytes(_w(158))            # col 79
    a.db(0x81, 0xC7).bytes(_w(160))                  # next row
    a.db(0xE2).rel8("df_v1")
    a.db(0xBF).bytes(_w(21 * 160))                   # info rows 21..22
    a.db(0xB9).bytes(_w(2))
    a.label("df_v2")
    a.db(0x26, 0x89, 0x05)
    a.db(0x26, 0x89, 0x85).bytes(_w(158))
    a.db(0x81, 0xC7).bytes(_w(160))
    a.db(0xE2).rel8("df_v2")
    _puts_at(a, "s_mtitle", 0, 3, 0x0F)              # titles over the borders
    _puts_at(a, "s_msys", 20, 3, 0x0F)
    a.db(0xC3)

    # ---- the SYSTEM info panel (rows 21-22): BLUE background = read-only -----
    a.label("draw_caps")
    a.db(0xB8, 0x00, 0xB8).db(0x8E, 0xC0)            # es = 0xB800
    a.db(0xBF).bytes(_w((21 * 80 + 1) * 2))          # blue fill cols 1..78
    a.db(0xB8, 0x20, 0x17)                           # space, grey-on-blue
    a.db(0xBB, 0x02, 0x00)                           # 2 rows
    a.label("dc_f")
    a.db(0xB9).bytes(_w(78)).db(0xF3, 0xAB)          # rep stosw
    a.db(0x83, 0xC7, 0x04)                           # skip the border cells
    a.db(0x4B).db(0x75).rel8("dc_f")                 # dec bx; jnz
    _puts_at(a, "s_ccpu", 21, 2, 0x17)
    a.db(0xA0).abs16("cpu_t").db(0xE8).rel16("vstr_c")
    _val(21, 6, 0x1F)
    a.db(0xA0).abs16("speed_t").db(0xE8).rel16("vstr_s")
    _val(21, 14, 0x1F)
    _puts_at(a, "s_cvid", 21, 24, 0x17)
    a.db(0xA0).abs16("vid_t").db(0xE8).rel16("vstr_d")
    _val(21, 28, 0x1F)
    _puts_at(a, "s_cmou", 21, 34, 0x17)
    a.db(0xA0).abs16("mouse_hw").db(0xE8).rel16("ynstr")
    _val(21, 40, 0x1F)
    _puts_at(a, "s_e1", 21, 46, 0x1B)                # FGND spelled out
    _puts_at(a, "s_csnd", 22, 2, 0x17)
    a.db(0xBE).abs16("s_cspk")
    _val(22, 6, 0x1F)
    _puts_at(a, "s_ctan", 22, 11, 0x17)              # shows the CONFIGURED port
    a.db(0xA0).abs16("v_tport")                      # (write-only chip, no
    a.db(0xE8).rel16("vstr_p")                       # probe); set it in the
    _val(22, 17, 0x1F)                               # panel row or settings
    _puts_at(a, "s_csb", 22, 23, 0x17)
    a.db(0xA0).abs16("sb_hw").db(0x08, 0xC0)         # version when present
    a.db(0x75).rel8("dc_sb")
    a.db(0xBE).abs16("s_no2")
    a.db(0xEB, 0x03)
    a.label("dc_sb")
    a.db(0xBE).abs16("b_sbver")
    _val(22, 26, 0x1F)
    _puts_at(a, "s_copl", 22, 35, 0x17)
    a.db(0xA0).abs16("opl_hw").db(0xE8).rel16("ynstr")
    _val(22, 40, 0x1F)
    _puts_at(a, "s_e2", 22, 46, 0x1B)                # ISR spelled out
    a.db(0xC3)

    # ---- PERF v2: build the pitch->increment table for the effective rate ----
    # inc(midi m) = C7[m mod 12] * e_div >> (7 + octaves-below-top), where C7
    # holds the top octave (MIDI 108-119) as freq*65536/PIT in 9.7 fixed point.
    # 97 entries (MIDI 24..120; the 97th feeds the interpolation), each rounded
    # and clamped to 65535 (a super-Nyquist pitch aliases either way).
    a.label("build_ptab")
    a.db(0xBB).abs16("ptab")                         # bx = write pointer
    a.db(0x31, 0xF6)                                 # si = 0 (pitch class * 2)
    a.db(0xB1, 14)                                   # cl = shift (bottom octave)
    a.db(0xBD).bytes(_w(97))                         # bp = entries
    a.label("bt_e")
    a.db(0x8B, 0x84).abs16("c7tab")                  # ax = C7[pc]
    a.db(0xF7, 0x26).abs16("e_div")                  # dx:ax = C7 * divider
    a.db(0xBF, 0x01, 0x00)                           # di = 1<<(shift-1)
    a.db(0xFE, 0xC9).db(0xD3, 0xE7).db(0xFE, 0xC1)   # (the rounding half)
    a.db(0x01, 0xF8).db(0x83, 0xD2, 0x00)            # add ax,di; adc dx,0
    a.db(0x51)                                       # push cx
    a.label("bt_s")
    a.db(0xD1, 0xEA).db(0xD1, 0xD8)                  # shr dx,1; rcr ax,1
    a.db(0xFE, 0xC9).db(0x75).rel8("bt_s")           # ... shift times
    a.db(0x59)                                       # pop cx
    a.db(0x09, 0xD2).db(0x74).rel8("bt_ok")          # residue -> clamp
    a.db(0xB8).bytes(_w(0xFFFF))
    a.label("bt_ok")
    a.db(0x89, 0x07).db(0x43, 0x43)                  # store; bx += 2
    a.db(0x83, 0xC6, 0x02)                           # next pitch class
    a.db(0x83, 0xFE, 24).db(0x72).rel8("bt_n")       # octave wrap?
    a.db(0x31, 0xF6).db(0xFE, 0xC9)                  # pc = 0; shift -= 1
    a.label("bt_n")
    a.db(0x4D).db(0x75).rel8("bt_e")                 # dec bp; jnz
    a.db(0xC3)

    # ---- PERF v2: convert the loaded 4voice stream to increments, in place --
    # walk [n][voice|lvl, pitch_lo, pitch_hi, viz]* records; each nonzero 8.8
    # pitch word becomes T[idx] + (T[idx+1]-T[idx])*frac/256 (word 0 = off).
    a.label("conv_v2")
    a.db(0x8C, 0xC8).db(0x05).bytes(_w(_STREAM_SEG))
    a.db(0x8E, 0xC0)                                 # es = the far stream
    a.db(0x31, 0xF6)                                 # si = 0
    a.db(0x8B, 0x2E).abs16("phdr", 6)                # bp = total sub-ticks
    a.label("cv_rec")
    a.db(0x26, 0xAC).db(0x88, 0xC1).db(0x30, 0xED)   # es: lodsb; cx = events
    a.db(0xE3).rel8("cv_nx")
    a.label("cv_ev")
    a.db(0x26, 0xAC)                                 # skip voice|level
    a.db(0x26, 0x8B, 0x04)                           # ax = es: pitch word
    a.db(0x09, 0xC0).db(0x74).rel8("cv_st")          # 0 = note off, stays 0
    a.db(0x88, 0xE3).db(0xB7, 0x00)                  # bx = whole MIDI
    a.db(0x83, 0xEB, 24)                             # table index = midi - 24
    a.db(0xB4, 0x00).db(0x89, 0xC7)                  # di = fraction (cents)
    a.db(0x83, 0xFB, 96).db(0x72).rel8("cv_i")       # clamp the top
    a.db(0xBB, 95, 0x00).db(0xBF).bytes(_w(0xFF))
    a.label("cv_i")
    a.db(0xD1, 0xE3)                                 # word index
    a.db(0x8B, 0x87).abs16("ptab", 2)                # T[idx+1]
    a.db(0x2B, 0x87).abs16("ptab")                   # - T[idx] = delta
    a.db(0xF7, 0xE7)                                 # * fraction
    a.db(0x88, 0xE0).db(0x88, 0xD4)                  # >> 8
    a.db(0x03, 0x87).abs16("ptab")                   # + T[idx]
    a.label("cv_st")
    a.db(0x26, 0x89, 0x04)                           # es: write the increment
    a.db(0x83, 0xC6, 0x03)                           # past word + viz
    a.db(0xE2).rel8("cv_ev")
    a.label("cv_nx")
    a.db(0x89, 0xF0)                                 # normalize: ax = si >> 4
    a.db(0xB1, 0x04).db(0xD3, 0xE8)
    a.db(0x8C, 0xC2).db(0x01, 0xC2).db(0x8E, 0xC2)   # es += ax
    a.db(0x83, 0xE6, 0x0F)                           # si &= 0x0F
    a.db(0x4D).db(0x74, 0x03).db(0xE9).rel16("cv_rec")   # dec bp; loop (near:
    a.db(0xC3)                                       # the far walk grew)

    # ---- OPL2 register write w/ bus-settle delays (al=reg, ah=val) -----------
    a.label("oplw")
    a.db(0x52)                                       # push dx
    a.db(0xBA).bytes(_w(0x388)).db(0xEE)             # out 0x388, reg
    for _ in range(6):
        a.db(0xEC)                                   # ~3.3us settle
    a.db(0x42).db(0x88, 0xE0).db(0xEE)               # inc dx; out 0x389, val
    a.db(0x4A)                                       # dec dx
    a.db(0xB9).bytes(_w(35))                         # ~23us settle
    a.label("ow_d")
    a.db(0xEC).db(0xE2).rel8("ow_d")
    a.db(0x5A)                                       # pop dx
    a.db(0xC3)

    # ---- the startup hardware probe ------------------------------------------
    a.label("detect_all")
    # CPU type: FLAGS bits 12-15 stuck high = 8088/86 tier; then the AAD-
    # immediate quirk splits Intel from NEC (V20/V30 ignore the operand);
    # 286 real mode can't SET 12-15, a 386+ can.
    a.db(0x9C)                                       # pushf (preserve)
    a.db(0x9C).db(0x58)                              # pushf; pop ax
    a.db(0x25).bytes(_w(0x0FFF))                     # clear 12-15...
    a.db(0x50).db(0x9D)                              # push ax; popf
    a.db(0x9C).db(0x58)                              # ...read back
    a.db(0x25).bytes(_w(0xF000))
    a.db(0x3D).bytes(_w(0xF000))
    a.db(0x75).rel8("dt_n86")
    a.db(0xB8, 0x02, 0x01)                           # ax = 0x0102
    a.db(0xD5, 0x08)                                 # aad 8: Intel 0x0A, NEC 0x0C
    a.db(0x3C, 0x0A)
    a.db(0x74).rel8("dt_cd")                         # Intel -> cpu_t stays 0
    a.db(0xC6, 0x06).abs16("cpu_t").db(0x01)         # V20/V30
    a.db(0xEB).rel8("dt_cd")
    a.label("dt_n86")
    a.db(0xB8).bytes(_w(0x7000))                     # try setting NT|IOPL
    a.db(0x50).db(0x9D)
    a.db(0x9C).db(0x58)
    a.db(0xA9).bytes(_w(0x7000))                     # test ax, 0x7000
    a.db(0x75).rel8("dt_386")
    a.db(0xC6, 0x06).abs16("cpu_t").db(0x02)         # 286
    a.db(0xEB).rel8("dt_cd")
    a.label("dt_386")
    a.db(0xC6, 0x06).abs16("cpu_t").db(0x03)         # 386+
    a.label("dt_cd")
    a.db(0x9D)                                       # popf
    # speed: a PIT-timed loop -> cal_val (engine AUTO reads it) quantized to a
    # relative INDEX. An absolute MHz reading can't be right for both real
    # silicon and DOSBox's instruction model (DOSBox 4.77 read ~2 MHz), so we
    # report a class: elapsed ticks fall as the CPU gets faster.
    #   >=9000  SLOW (XT 8088/86)   3000..9000 MEDIUM (286)
    #   700..3000 FAST (386)        <700  VERY FAST (486+/DOSBox-max)
    _emit_calibrate(a)                               # AX = elapsed PIT ticks
    a.db(0xA3).abs16("cal_val")
    a.db(0xB3, 0x00)                                 # bl = index (VERY FAST)
    a.db(0x3D).bytes(_w(700)).db(0x72).rel8("sp_i")
    a.db(0xB3, 0x01)                                 # FAST
    a.db(0x3D).bytes(_w(3000)).db(0x72).rel8("sp_i")
    a.db(0xB3, 0x02)                                 # MEDIUM
    a.db(0x3D).bytes(_w(9000)).db(0x72).rel8("sp_i")
    a.db(0xB3, 0x03)                                 # SLOW
    a.label("sp_i")
    a.db(0x88, 0x1E).abs16("speed_t")
    # Tandy 1000: BIOS signature byte F000:C000 = 0x21 (+ PC model byte FF)
    a.db(0xB8).bytes(_w(0xF000)).db(0x8E, 0xC0)      # es = 0xF000
    a.db(0x26, 0x80, 0x3E).bytes(_w(0xC000)).db(0x21)
    a.db(0x75).rel8("dt_tn")
    a.db(0x26, 0x80, 0x3E).bytes(_w(0xFFFE)).db(0xFF)
    a.db(0x75).rel8("dt_tn")
    a.db(0xC6, 0x06).abs16("tandy_hw").db(0x01)
    a.label("dt_tn")
    # default PSG port BY MACHINE: a real Tandy/PCjr has the chip at 0xC0; on
    # anything else a PSG can only be a clone card, whose standard home is
    # 0x1E0 (TNDY, DOSBox-X's non-Tandy mapping). Still user-cyclable.
    a.db(0x80, 0x3E).abs16("tandy_hw").db(0x01)
    a.db(0x74).rel8("dt_tp")
    a.db(0xC6, 0x06).abs16("v_tport").db(0x01)       # not a Tandy -> @1E0
    a.label("dt_tp")
    # video tier: VGA BIOS (1A00) > EGA (12h/10h) > equipment word CGA/MDA;
    # a Tandy machine's CGA-tier video is its own thing (160x200x16)
    a.db(0xB8).bytes(_w(0x1A00)).db(0xCD, 0x10)
    a.db(0x3C, 0x1A).db(0x75).rel8("dt_v12")
    a.db(0x80, 0xFB, 0x07).db(0x72, 0x02)            # bl >= 7: VGA/MCGA
    a.db(0xB3, 0x07)                                 # (collapse to one tier)
    a.db(0x80, 0xFB, 0x07).db(0x73).rel8("dt_vga")
    a.db(0x80, 0xFB, 0x04).db(0x73).rel8("dt_ega")   # 4,5 = EGA
    a.db(0x80, 0xFB, 0x02).db(0x74).rel8("dt_cga")   # 2 = CGA
    a.db(0xEB).rel8("dt_vd")                         # MDA -> TEXT (0)
    a.label("dt_v12")
    a.db(0xB4, 0x12).db(0xB3, 0x10).db(0xCD, 0x10)   # EGA info call
    a.db(0x80, 0xFB, 0x10).db(0x75).rel8("dt_ega")   # bl changed: EGA present
    a.db(0xCD, 0x11)                                 # equipment word
    a.db(0x24, 0x30).db(0x3C, 0x30)                  # video bits 11 = MDA
    a.db(0x74).rel8("dt_vd")
    a.label("dt_cga")
    a.db(0xC6, 0x06).abs16("vid_t").db(0x01)
    a.db(0xEB).rel8("dt_vd")
    a.label("dt_ega")
    a.db(0xC6, 0x06).abs16("vid_t").db(0x03)
    a.db(0xEB).rel8("dt_vd")
    a.label("dt_vga")
    a.db(0xC6, 0x06).abs16("vid_t").db(0x04)
    a.label("dt_vd")
    a.db(0x80, 0x3E).abs16("tandy_hw").db(0x01)      # Tandy override (CGA tier)
    a.db(0x75).rel8("dt_vt")
    a.db(0x80, 0x3E).abs16("vid_t").db(0x02)
    a.db(0x73).rel8("dt_vt")
    a.db(0xC6, 0x06).abs16("vid_t").db(0x02)
    a.label("dt_vt")
    # SoundBlaster DSP @0x220: reset -> 0xAA, then version (cmd 0xE1). Every
    # poll is bounded, so a missing card just times out to "absent".
    a.db(0xBA).bytes(_w(0x226)).db(0xB0, 0x01).db(0xEE)
    a.db(0xB9).bytes(_w(200))
    a.label("dt_s1"); a.db(0xE2).rel8("dt_s1")       # settle
    a.db(0x30, 0xC0).db(0xEE)                        # release reset
    a.db(0xBA).bytes(_w(0x22E)).db(0xB9).bytes(_w(1000))
    a.label("dt_s2")
    a.db(0xEC).db(0xA8, 0x80).db(0x75).rel8("dt_s3") # data available?
    a.db(0xE2).rel8("dt_s2")
    a.db(0xEB).rel8("dt_sn")                         # timeout: no DSP
    a.label("dt_s3")
    a.db(0xBA).bytes(_w(0x22A)).db(0xEC)             # read the ready byte
    a.db(0x3C, 0xAA).db(0x75).rel8("dt_sn")
    a.db(0xC6, 0x06).abs16("sb_hw").db(0x01)
    a.db(0xBA).bytes(_w(0x22C)).db(0xB9).bytes(_w(1000))   # cmd 0xE1: version
    a.label("dt_s4")
    a.db(0xEC).db(0xA8, 0x80).db(0x74).rel8("dt_s5")
    a.db(0xE2).rel8("dt_s4")
    a.db(0xEB).rel8("dt_sn")
    a.label("dt_s5")
    a.db(0xB0, 0xE1).db(0xEE)
    a.db(0xBA).bytes(_w(0x22E)).db(0xB9).bytes(_w(1000))
    a.label("dt_s6")
    a.db(0xEC).db(0xA8, 0x80).db(0x75).rel8("dt_s7")
    a.db(0xE2).rel8("dt_s6")
    a.db(0xEB).rel8("dt_sn")
    a.label("dt_s7")
    a.db(0xBA).bytes(_w(0x22A)).db(0xEC)             # major
    a.db(0x04, 0x30).db(0xA2).abs16("b_sbver")
    a.db(0xBA).bytes(_w(0x22E)).db(0xB9).bytes(_w(1000))
    a.label("dt_s8")
    a.db(0xEC).db(0xA8, 0x80).db(0x75).rel8("dt_s9")
    a.db(0xE2).rel8("dt_s8")
    a.db(0xEB).rel8("dt_sn")
    a.label("dt_s9")
    a.db(0xBA).bytes(_w(0x22A)).db(0xEC)             # minor: show its tens
    a.db(0x30, 0xE4).db(0xB3, 0x0A).db(0xF6, 0xF3)   # digit (2.01 -> "2.0")
    a.db(0x04, 0x30).db(0xA2).abs16("b_sbver", 2)
    a.label("dt_sn")
    # OPL2/AdLib @0x388: the classic timer-1 overflow probe
    a.db(0xB0, 0x04).db(0xB4, 0x60).db(0xE8).rel16("oplw")   # mask timers
    a.db(0xB0, 0x04).db(0xB4, 0x80).db(0xE8).rel16("oplw")   # reset IRQ
    a.db(0xBA).bytes(_w(0x388)).db(0xEC)
    a.db(0x24, 0xE0).db(0x88, 0xC3)                  # bl = status (expect 0)
    a.db(0xB0, 0x02).db(0xB4, 0xFF).db(0xE8).rel16("oplw")   # timer1 = 0xFF
    a.db(0xB0, 0x04).db(0xB4, 0x21).db(0xE8).rel16("oplw")   # start timer1
    a.db(0xB9).bytes(_w(130))                        # wait >80us
    a.label("dt_o1")
    a.db(0xEC).db(0xE2).rel8("dt_o1")
    a.db(0xEC).db(0x24, 0xE0).db(0x88, 0xC7)         # bh = status (expect C0)
    a.db(0xB0, 0x04).db(0xB4, 0x60).db(0xE8).rel16("oplw")   # cleanup
    a.db(0xB0, 0x04).db(0xB4, 0x80).db(0xE8).rel16("oplw")
    a.db(0x08, 0xDB).db(0x75).rel8("dt_on")
    a.db(0x80, 0xFF, 0xC0).db(0x75).rel8("dt_on")
    a.db(0xC6, 0x06).abs16("opl_hw").db(0x01)
    a.label("dt_on")
    # mouse: a non-null int 33h vector AND a driver that answers reset
    a.db(0x31, 0xC0).db(0x8E, 0xC0)                  # es = 0
    a.db(0x26, 0xA1).bytes(_w(0x00CC))               # int 33h vector
    a.db(0x26, 0x0B, 0x06).bytes(_w(0x00CE))
    a.db(0x74).rel8("dt_mn")
    a.db(0x31, 0xC0).db(0xCD, 0x33)                  # mouse reset
    a.db(0x40).db(0x75).rel8("dt_mn")                # AX must be 0xFFFF
    a.db(0xC6, 0x06).abs16("mouse_hw").db(0x01)
    a.label("dt_mn")
    a.db(0xC3)

    # ---- error handlers (menu mode: show, wait, back to the browser) ---------
    for name, msg in (("usage", "usage: RCPLAY [SONG.RCT] [/T|/1|/4|/S|/O] [/F|/X] "
                       "[/V5|/V6|/V8|/V9=none]\r\n(no file: browse this directory)$"),
                      ("e_open", "cannot open file - press a key$"),
                      ("e_fmt", "not an RCT v1 file - press a key$"),
                      ("e_read", "read error - press a key$"),
                      ("e_big", "not enough memory for this stream - press a key$"),
                      ("e_nostream", "no performance stream for this target "
                       "(re-save the file) - press a key$")):
        a.label("h_" + name)
        a.db(0xB8, 0x03, 0x00).db(0xCD, 0x10)        # clean text screen
        a.db(0xBA).abs16("m_" + name)
        a.db(0xB4, 0x09).db(0xCD, 0x21)              # print
        a.db(0x80, 0x3E).abs16("menu_mode").db(0x01)
        a.db(0x75).rel8("hx_" + name)                # CLI -> exit(1)
        a.db(0x30, 0xE4).db(0xCD, 0x16)              # wait a key
        a.db(0xE9).rel16("menu_entry")
        a.label("hx_" + name)
        a.db(0xB8, 0x01, 0x4C).db(0xCD, 0x21)
        a.label("m_" + name)
        a.bytes(msg.encode("cp437"))

    # ---- strings + variables -------------------------------------------------
    def strz(label, text):
        a.label(label)
        a.bytes(text.encode("cp437") + b"\x00")

    strz("s_mtitle", " RCPLAY 1.2 - RetroComputerist ")
    strz("s_msys", " SYSTEM ")
    strz("s_mark", "\x10")                            # CP437 ► pointer
    strz("s_keys", "\x18\x19 select  ENTER play  S settings  ESC quit   "
         "in play: V cycles display, click/key stops")
    strz("s_settitle", "RCPLAY SETTINGS")
    strz("s_lt", "T)  target  :")
    strz("s_le", "E)  engine  :")
    strz("s_lv", "V)  display :")
    strz("s_lp", "P)  tny port:")
    strz("s_lr", "R)  rate    :")
    strz("s_n1", "TARGET  AUTO plays the song's own hint on the hardware present")
    strz("s_n2", "ENGINE  FGND = self-calibrating loop, runs on any CPU, no display")
    strz("s_n3", "        ISR = timer engine + live displays; hidden on slow CPUs")
    strz("s_n4", "DISPLAY NONE = play over a blank screen. TNYPORT C0 = real Tandy")
    strz("s_n5", "RATE    AUTO = saved; 33/44K = ultrasonic spkr (DAC caps 22K)")
    strz("s_back", "T / E / V / P / R or click a row   ESC / right-click back")
    strz("s_bplay", "[ PLAY ]")
    strz("s_bset", "[ SETTINGS ]")
    strz("s_bquit", "[ QUIT ]")
    strz("s_rt", "TARGET")
    strz("s_re", "ENGINE")
    strz("s_rv", "DISPLAY")
    strz("s_rp", "TNYPORT")
    strz("s_rr", "RATE")
    strz("s_rhint", "right-click: settings")
    strz("s_e1", "FGND = ForeGrouND engine")
    strz("s_e2", "ISR = Interrupt Service Routine")
    a.label("s_btop")                                # ┌─..─┬─..─┐ + NUL
    a.bytes(bytes([0xDA]) + bytes([0xC4]) * 51 + bytes([0xC2]) +
            bytes([0xC4]) * 26 + bytes([0xBF]) + b"\x00")
    a.label("s_bsep")                                # ├─..─┴─..─┤
    a.bytes(bytes([0xC3]) + bytes([0xC4]) * 51 + bytes([0xC1]) +
            bytes([0xC4]) * 26 + bytes([0xB4]) + b"\x00")
    a.label("s_bbot")                                # └─......─┘
    a.bytes(bytes([0xC0]) + bytes([0xC4]) * 78 + bytes([0xD9]) + b"\x00")
    strz("s_ccpu", "CPU")
    strz("s_cvid", "VID")
    strz("s_cmou", "MOUSE")
    strz("s_csnd", "SND")
    strz("s_cspk", "SPKR")
    strz("s_ctan", "TANDY")
    strz("s_csb", "SB")
    strz("s_copl", "OPL2")
    strz("s_yes", "YES")
    strz("s_no2", "--")
    a.label("b_sbver")
    a.bytes(b"0.0 @220\x00")                         # DSP version patched
    a.label("t_cpu")                                 # 8-byte slots
    for v in ("8088/86", "V20/V30", "80286", "386+"):
        a.bytes(v.encode("ascii").ljust(7, b"\x20") + b"\x00")
    a.label("t_speed")                               # 6-byte slots (index 0=fast)
    for v in ("VFAST", "FAST", "MED", "SLOW"):
        a.bytes(v.encode("ascii").ljust(5, b"\x20") + b"\x00")
    a.label("t_vid2")                                # 6-byte slots
    for v in ("TEXT", "CGA", "TANDY", "EGA", "VGA"):
        a.bytes(v.encode("ascii").ljust(5, b"\x20") + b"\x00")
    a.label("t_tps")                                 # tandy port names (6-slot)
    for v in ("@C0", "@1E0", "@2C0"):
        a.bytes(v.encode("ascii").ljust(5, b"\x20") + b"\x00")
    a.label("t_tprt")                                # ...and the port words
    for port in (0x00C0, 0x01E0, 0x02C0):
        a.bytes(_w(port))
    a.label("t_rate")                                # mix-rate names (6-slot)
    for v in ("AUTO", "8KHZ", "12KHZ", "16KHZ", "22KHZ", "33KHZ", "44KHZ"):
        a.bytes(v.encode("ascii").ljust(5, b"\x20") + b"\x00")
    a.label("t_rdiv")                                # ...and their dividers
    for dv in (0, 149, 100, 75, 54, 36, 27):         # 0 = AUTO (header's rate)
        a.bytes(_w(dv))
    a.label("c7tab")                                 # top octave (MIDI 108-119)
    for pc in range(12):                             # freq*65536/PIT in 9.7
        a.bytes(_w(round(440.0 * 2.0 ** ((108 + pc - 69) / 12.0)
                         * 65536.0 / D._PIT_HZ * 128.0)))
    a.label("patstr")
    a.bytes(b"*.RCT\x00")
    a.label("m_nofiles")
    a.bytes(b"no .RCT files in this directory\r\n$")
    for label, vals, wid in (
            ("t_tgt", ("AUTO", "TANDY", "PC-SPK-1V", "PC-SPK-4V",
                       "SB-DAC", "OPL-FM"), 9),
            ("t_eng", ("AUTO", "FGND", "ISR"), 6),
            ("t_viz", ("DEFAULT", "MLT-TEXT", "VU-METER", "VGA", "NONE"), 9)):
        a.label(label)
        for v in vals:
            a.bytes(v.encode("ascii").ljust(wid, b"\x20") + b"\x00")

    a.label("handle"); a.db(0, 0)
    a.label("cal_val"); a.db(0, 0)                   # startup PIT calibration
    a.label("speed_t"); a.db(0)                      # 0 VFAST 1 FAST 2 MED 3 SLOW
    a.label("cpu_t"); a.db(0)                        # 0 8088/86 1 V20 2 286 3 386+
    a.label("vid_t"); a.db(0)                        # 0 TEXT 1 CGA 2 TANDY 3 EGA 4 VGA
    a.label("tandy_hw"); a.db(0)
    a.label("sb_hw"); a.db(0)
    a.label("opl_hw"); a.db(0)
    a.label("mouse_hw"); a.db(0)
    a.label("menu_mode"); a.db(0)
    a.label("v_target"); a.db(0)                     # 0 auto / 1 tandy / 2 1v / 3 4v
    a.label("v_force"); a.db(0)                      # 0 auto / 1 fg / 2 isr
    a.label("v_viz"); a.db(0)                        # 0 default / 5 / 6 / 8
    a.label("v_tport"); a.db(0)                      # 0 @C0 / 1 @1E0 / 2 @2C0
    a.label("v_rate"); a.db(0)                       # 0 AUTO / 1..4 presets
    a.label("e_div"); a.db(0, 0)                     # effective mix divider
    a.label("e_samps"); a.db(0, 0)                   # effective samples/sub
    a.label("l_sseg"); a.db(0, 0)                    # far-read cursor segment
    a.label("ptab"); a.bytes(bytes(97 * 2))          # pitch->increment table
    a.label("p_target"); a.db(0)                     # per-play resolved target
    a.label("p_want"); a.db(0)                       # PERF id to search for
    a.label("sel"); a.db(0, 0)
    a.label("top"); a.db(0, 0)
    a.label("fcount"); a.db(0, 0)
    a.label("fhdr"); a.bytes(bytes(16))
    a.label("chdr"); a.bytes(bytes(8))
    a.label("phdr"); a.bytes(bytes(16))
    a.label("fname"); a.bytes(bytes(80))
    a.label("ftab"); a.bytes(bytes(_MAX_FILES * 13))
    return a.resolve(), dict(a.labels)


def _read(a: _Asm, buf: str, n: int, err: str, exact_to: str = None) -> None:
    """int 21h/3F read of n bytes into `buf`; carry -> err; short read -> err
    or `exact_to` (EOF handling for the chunk walk). Far-safe branches."""
    a.db(0x8B, 0x1E).abs16("handle")                 # bx = handle
    a.db(0xB9).bytes(_w(n))                          # cx = n
    a.db(0xBA).abs16(buf)                            # dx = buf
    a.db(0xB4, 0x3F).db(0xCD, 0x21)                  # ah=0x3F; int 21
    a.db(0x73, 0x03).db(0xE9).rel16(err)             # jnc +3; jmp near err
    a.db(0x3D).bytes(_w(n))                          # cmp ax, n
    _jne_far(a, exact_to or err)                     # short read / EOF


def _seek_cur(a: _Asm, err: str) -> None:
    """int 21h/42 sub 1 (seek from current) by CX:DX. Far-safe branch."""
    a.db(0x8B, 0x1E).abs16("handle")
    a.db(0xB8, 0x01, 0x42).db(0xCD, 0x21)            # ax=0x4201
    a.db(0x73, 0x03).db(0xE9).rel16(err)             # jnc +3; jmp near err


def _emit_calibrate(a: _Asm) -> None:
    """Time 2048 iterations of a small loop on PIT ch0 (mode 2, count-by-1).
    Returns the elapsed PIT count in AX (~15000 on a 4.77 MHz 8088, a few
    hundred on anything fast). Restores the 18.2 Hz system timer after."""
    a.db(0xFA)                                       # cli
    a.db(0xB0, 0x34).db(0xE6, 0x43)                  # ch0 mode 2
    a.db(0x30, 0xC0).db(0xE6, 0x40).db(0xE6, 0x40)   # divisor 0 (65536)
    a.db(0xB0, 0x00).db(0xE6, 0x43)                  # latch
    a.db(0xE4, 0x40).db(0x88, 0xC1)                  # cl = lo
    a.db(0xE4, 0x40).db(0x88, 0xC5)                  # ch = hi
    a.db(0x51)                                       # push cx (C0)
    a.db(0xBD).bytes(_w(2048))                       # mov bp, 2048
    a.label("calx")
    a.db(0x83, 0xEB, 0x01)                           # sub bx,1 (dummy work)
    a.db(0x4D)                                       # dec bp
    a.db(0x75).rel8("calx")                          # jnz
    a.db(0xB0, 0x00).db(0xE6, 0x43)                  # latch again
    a.db(0xE4, 0x40).db(0x88, 0xC1)
    a.db(0xE4, 0x40).db(0x88, 0xC5)
    a.db(0x58)                                       # pop ax (C0)
    a.db(0x29, 0xC8)                                 # sub ax,cx (elapsed)
    a.db(0x50)                                       # push ax
    a.db(0xB0, 0x36).db(0xE6, 0x43)                  # restore ch0 mode 3
    a.db(0x30, 0xC0).db(0xE6, 0x40).db(0xE6, 0x40)   # divisor 0 -> 18.2 Hz
    a.db(0x58)                                       # pop ax
    a.db(0xFB)                                       # sti


def _patch(a: _Asm, addr: int) -> None:
    a.db(0xA3).bytes(_w(addr))                       # mov [addr], ax


def _emit_patch_common(a: _Asm, lab: dict) -> None:
    a.db(0xA1).abs16("phdr", 6)                      # ax = total sub-ticks
    _patch(a, lab["imm_total_a"])
    _patch(a, lab["imm_total_b"])
    a.db(0x8C, 0xC8).db(0x05).bytes(_w(_STREAM_SEG))   # the far stream segment
    _patch(a, lab["imm_sseg"])                       # (cs + 128 KB)


def _emit_patch_tport(a: _Asm, lab: dict) -> None:
    """Point the engine's SN76489 remap at the configured physical port
    (t_tprt[v_tport]): 0xC0 real Tandy/PCjr, 0x1E0/0x2C0 ISA clone cards."""
    a.db(0xA0).abs16("v_tport")                      # al = port index
    a.db(0xB4, 0x00)                                 # ah = 0
    a.db(0x01, 0xC0)                                 # ax *= 2 (word index)
    a.db(0x89, 0xC6)                                 # si = ax
    a.db(0x8B, 0x84).abs16("t_tprt")                 # ax = t_tprt[si]
    a.db(0xA3).bytes(_w(lab["tport"]))               # engine's tport = ax


def _emit_patch_pv(a: _Asm, lab: dict, entry: int) -> None:
    """Tandy / 1-voice: total + PIT divider, then jump in."""
    _emit_patch_common(a, lab)
    a.db(0xA1).abs16("e_div")                        # ax = effective divider
    _patch(a, lab["imm_div"])
    a.db(0xB8).bytes(_w(entry)).db(0xFF, 0xE0)       # mov ax,entry; jmp ax


def _emit_patch_isr(a: _Asm, lab: dict, entry: int) -> None:
    """4voice ISR: total + divider + samples/sub-tick (effective rate)."""
    _emit_patch_common(a, lab)
    a.db(0xA1).abs16("e_div")
    _patch(a, lab["imm_div"])
    a.db(0xA1).abs16("e_samps")                      # ax = samps_per_sub
    _patch(a, lab["sampsub"])
    a.db(0xB8).bytes(_w(entry)).db(0xFF, 0xE0)


def _emit_patch_sbdac(a: _Asm, lab: dict, entry: int) -> None:
    """SB DAC: totals + samples/sub-tick + the DSP time constant computed
    from the stream's divider (TC = 256 - round(div * 1e6/PIT), done as
    256 - ((div*54924 + 0x8000) >> 16) -- exact over div 25..200). The DAC
    engine has NO PIT divider: the DSP's own clock paces everything."""
    _emit_patch_common(a, lab)
    a.db(0xA1).abs16("e_samps")                      # ax = samps_per_sub
    _patch(a, lab["sampsub"])
    a.db(0xA1).abs16("e_div")                        # ax = effective divider
    a.db(0xBB).bytes(_w(54924))                      # bx = round(1e6/PIT * 2^16)
    a.db(0xF7, 0xE3)                                 # mul bx -> dx:ax
    a.db(0x05, 0x00, 0x80)                           # add ax,0x8000 (round)
    a.db(0x83, 0xD2, 0x00)                           # adc dx,0
    a.db(0xB8, 0x00, 0x01)                           # ax = 256
    a.db(0x29, 0xD0)                                 # al = time constant
    a.db(0xA2).bytes(_w(lab["imm_sbtc"]))
    a.db(0xB8).bytes(_w(entry)).db(0xFF, 0xE0)       # jmp engine


def _emit_patch_curviz(a: _Asm, lab: dict, vislist: list) -> None:
    """Set a combo body's initial display (cur_viz) from the chosen v_viz, so
    the browser's DISPLAY selection picks where the V-cycle STARTS. The slot
    index is looked up in THIS combo's vislist (a display it lacks maps to 0),
    so the index is always in range for the viztab."""
    def slot(name):
        return vislist.index(name) if name in vislist else 0
    a.db(0xB0, slot("text5"))                        # default (MLT-TEXT)
    a.db(0x80, 0x3E).abs16("v_viz").db(0x06)         # VU?
    a.db(0x75, 0x02).db(0xB0, slot("vu"))
    a.db(0x80, 0x3E).abs16("v_viz").db(0x08)         # VGA?
    a.db(0x75, 0x02).db(0xB0, slot("vga"))
    a.db(0x80, 0x3E).abs16("v_viz").db(0x09)         # none?
    a.db(0x75, 0x02).db(0xB0, slot("none"))
    a.db(0xA2).bytes(_w(lab["cur_viz"]))             # cur_viz = al


def _emit_gate_vga(a: _Asm, lab: dict) -> None:
    """Make the combo's VGA slot (viztab[2]) safe: point it at the real VGA
    enter routine only when VGA hardware is present AND the CPU is fast enough
    for the 64 KB/frame blit; otherwise point it at `ent_none` so cycling to
    that slot just blanks instead of garbling a display the machine can't do."""
    a.db(0xB8).bytes(_w(lab["ent_none"]))            # ax = ent_none (gated default)
    a.db(0x80, 0x3E).abs16("vid_t").db(0x04)         # VGA present?
    a.db(0x72, 0x0B)                                 # jb keep (no -> gated)
    a.db(0x81, 0x3E).abs16("cal_val").bytes(_w(_CAL_THRESH))
    a.db(0x77, 0x03)                                 # ja keep (slow -> gated)
    a.db(0xB8).bytes(_w(lab["ent_vga"]))             # ax = ent_vga (real VGA ok)
    a.db(0xA3).bytes(_w(lab["viztab"] + 4))          # viztab[2] = ax


def _emit_patch_nodraw(a: _Asm, lab: dict) -> None:
    """DISPLAY NONE (v_viz 9): NOP the engine's `call drawframe` and `call
    blit` so it plays over a blank screen (zero render cost, keys still
    polled). Any other display RESTORES the original calls -- engine bodies
    persist across plays, so both directions must be written every time."""
    global _local_n
    _local_n += 1
    nod, done = f"_nd{_local_n}", f"_ne{_local_n}"
    calls = []
    for site, target in (("wait", "drawframe"), ("dw_blit", "blit")):
        rel = (lab[target] - (lab[site] + 3)) & 0xFFFF
        calls.append((lab[site], bytes([0xE8, rel & 0xFF, (rel >> 8) & 0xFF])))
    a.db(0x80, 0x3E).abs16("v_viz").db(0x09)
    a.db(0x74).rel8(nod)
    for addr, orig in calls:                         # restore the E8 rel16s
        a.db(0xC7, 0x06).bytes(_w(addr)).bytes(orig[:2])
        a.db(0xC6, 0x06).bytes(_w(addr + 2)).db(orig[2])
    a.db(0xEB).rel8(done)
    a.label(nod)
    for addr, _orig in calls:                        # 3 x NOP each call site
        a.db(0xC7, 0x06).bytes(_w(addr)).bytes(b"\x90\x90")
        a.db(0xC6, 0x06).bytes(_w(addr + 2)).db(0x90)
    a.label(done)


def _emit_patch_fg(a: _Asm, lab: dict, entry: int) -> None:
    """Foreground: total; sub-tick divider = mix divider * samps; calibration
    window M = 30000/divider iterations, reference elapsed = M * divider.
    All from the EFFECTIVE rate, so a re-rated v2 stream calibrates right."""
    _emit_patch_common(a, lab)
    a.db(0xA1).abs16("e_div")                        # ax = mix divider
    a.db(0xF7, 0x26).abs16("e_samps")                # mul samps -> DX:AX
    _patch(a, lab["imm_div"])                        # sub-tick divider
    a.db(0xB8).bytes(_w(30000))                      # calM = 30000 / divider
    a.db(0x31, 0xD2)                                 # xor dx,dx
    a.db(0xF7, 0x36).abs16("e_div")                  # div divider
    _patch(a, lab["imm_calM"])
    a.db(0xF7, 0x26).abs16("e_div")                  # calref = calM * divider
    _patch(a, lab["imm_calref"])
    a.db(0xB8).bytes(_w(entry)).db(0xFF, 0xE0)


def save_rcplay(path: str) -> int:
    """Write RCPLAY.COM to `path`; returns its size."""
    com = build_rcplay()
    with open(path, "wb") as fh:
        fh.write(com)
    return len(com)

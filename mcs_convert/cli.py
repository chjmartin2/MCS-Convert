"""Command-line interface for MCS-Convert.

Subcommands:
  inspect FILE.nsf            print NSF header info (works today)
  convert FILE.nsf OUT.mcs    full pipeline (blocked: needs 6502 core + MCS writer)
"""

from __future__ import annotations

import argparse
import sys

from .nsf.header import NSFHeader


def _cmd_inspect(args) -> int:
    try:
        h = NSFHeader.from_file(args.file)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    region = "PAL" if h.is_pal else "NTSC"
    if h.is_dual_region:
        region += " (dual)"
    chips = ", ".join(h.expansion_chips) or "none (2A03 only)"

    print(f"File:            {args.file}")
    print(f"NSF version:     {h.version}")
    print(f"Title:           {h.song_name or '(untitled)'}")
    print(f"Artist:          {h.artist or '(unknown)'}")
    print(f"Copyright:       {h.copyright or '(unknown)'}")
    print(f"Subsongs:        {h.total_songs} (starts at {h.starting_song})")
    print(f"Region:          {region}  ~{h.play_rate_hz:.2f} Hz play rate")
    print(f"Load / Init / Play: ${h.load_addr:04X} / ${h.init_addr:04X} / ${h.play_addr:04X}")
    print(f"Bankswitching:   {'yes' if h.uses_bankswitching else 'no'}")
    print(f"Expansion chips: {chips}")
    return 0


def _cmd_play(args) -> int:
    from .gui.player import main as gui_main
    return gui_main([args.file] if args.file else [])


def _cmd_convert(args) -> int:
    from .mcs.encode import encode_song

    ext = args.input.lower().rsplit(".", 1)[-1]
    target = _com_target(args)                       # tandy/1voice/4voice or None
    try:
        if ext == "pt3":
            from .pt3 import parse_pt3
            with open(args.input, "rb") as fh:
                song, byte0 = parse_pt3(fh.read(), percussion=args.percussion,
                                        drum_sound=args.drum_sound,
                                        shape_durations=args.shape_durations)
        elif ext == "nsf":
            from .nsf.extract import extract_song
            song, byte0 = extract_song(args.input, subsong=args.subsong,
                                       percussion=args.percussion,
                                       drum_sound=args.drum_sound)
            if args.slow:                            # override the fitted tempo
                byte0 = 0x77 + 3 * min(9, args.slow)  # for slow-motion study
        elif ext == "rct":
            from .convert import rct_to_universal
            from .rct import load as load_rct
            rct_song = load_rct(args.input)
            song, byte0 = rct_to_universal(rct_song), rct_song.tempo_byte0
        else:
            print(f"error: no importer for .{ext} (supported: .pt3, .nsf, .rct)",
                  file=sys.stderr)
            return 1

        if args.output.lower().endswith(".rct"):     # save as native tracker
            from .convert import song_to_rct
            from .rct import write_rct
            from .streams import perf_chunks
            rct_song = song_to_rct(song, tempo_byte0=byte0)
            rct_song.perf = perf_chunks(rct_song, mix_rate=args.mix_rate)
            data = write_rct(rct_song)
        elif target:                                 # standalone DOS .COM player
            text_scope = (8 if args.scope_vga else 7 if args.scope_static else
                          6 if args.scope_vu else 5 if args.scope_text5 else
                          4 if args.scope_text4 else 3 if args.scope_text3 else
                          2 if args.scope_text2 else 1 if args.scope_text else 0)
            # Only the mode-9 graphics scope is hardware-bound (it is a
            # PCjr/Tandy video mode); every other visualization works on every
            # target, including the 1-voice beeper, which emits viz records.
            if args.scope and target != "tandy":
                raise ValueError("--scope is the Tandy mode-9 oscilloscope; use "
                                 "--scope-vga (mode 13h) on other targets")
            if args.scope_static and target != "4voice":
                raise ValueError("--scope-static (the whole-song poster) needs --4voice")
            if args.mix_rate and target != "4voice":
                raise ValueError("--mix-rate only applies to --4voice")
            if args.mcs and target != "4voice":
                raise ValueError("--mcs only applies to --4voice")
            if args.sb and target != "4voice":
                raise ValueError("--sb (SoundBlaster) only applies to --4voice")
            if args.arp and target != "1voice":
                raise ValueError("--arp is a 1-voice feature; use --1voice (or "
                                 "drop the .COM target for a 1-voice arp .MCS)")
            if ext == "rct":
                # native tracker input: compile the stream straight from the
                # flattened effects (slides/vibrato survive at full fidelity)
                from .streams import build_com as rct_build_com
                data = rct_build_com(rct_song, target, mix_rate=args.mix_rate,
                                     text_scope=text_scope, scope=args.scope,
                                     foreground=args.foreground, sb=args.sb,
                                     sb_port=args.sb_port, sb_fm=args.sb_fm,
                                     fps=args.fps, tandy_port=args.tandy_port)
            else:
                from .dosplayer import build_com
                data = build_com(song, target, byte0, scope=args.scope,
                                 text_scope=text_scope, mix_rate=args.mix_rate,
                                 draw_skip=args.draw_skip, fps=args.fps,
                                 mcs=args.mcs, sb=args.sb, sb_port=args.sb_port,
                                 sb_wave=args.sb_wave, spk_wave=args.spk_wave,
                                 sb_fm=args.sb_fm, foreground=args.foreground,
                                 arp=args.arp)
        else:                                        # the default .MCS song file
            # The universal Song may carry noise tracks / waveforms / effects MCS
            # can't voice — retrack() reduces to 4 square voices + drum clicks.
            from .retrack import retrack
            if args.arp:
                # a 1-voice arp .MCS: the same single arpeggiated line the beeper
                # .COM plays, quantized to the 32nd-note grid MCS can express
                data = encode_song(retrack(song, "mcs"), tempo_byte0=byte0,
                                   cap=True, voices=1, arp=True)
            else:
                data = encode_song(retrack(song, "mcs"), tempo_byte0=byte0, cap=True)
    except NotImplementedError as exc:
        print(f"not yet implemented: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    with open(args.output, "wb") as fh:
        fh.write(data)
    notes = sum(1 for t in song.tracks for n in t.notes if not n.is_rest)
    kind = (".RCT tracker song" if args.output.lower().endswith(".rct")
            else f"{target} .COM player" if target else ".MCS song")
    print(f"wrote {args.output} ({len(data)} bytes, {notes} notes, "
          f"'{song.title}') - {kind}")
    if not target:
        from .mcs.validate import validate
        corrupt = [i for i in validate(data) if i.severity == "corrupt"]
        if corrupt:
            print(f"WARNING: {len(corrupt)} issue(s) may corrupt playback in real "
                  f"MCS — run 'mcs-convert validate {args.output}'", file=sys.stderr)
    return 0


def _com_target(args) -> "str | None":
    """Which standalone-player target the flags select, if any. An output ending
    in .com defaults to Tandy; --tandy/--1voice/--4voice force it explicitly."""
    for mode in ("tandy", "1voice", "4voice"):
        if getattr(args, mode, False):
            return mode
    if args.output.lower().endswith(".com"):
        return "tandy"
    return None


def _cmd_tracker(args) -> int:
    from .gui.tracker import main as tracker_main
    return tracker_main([args.file] if args.file else [])


def _cmd_rcplaywin(args) -> int:
    from .gui.rcplay_win import main as rcplay_main
    return rcplay_main(args.files)


def _cmd_rcplay(args) -> int:
    from .rcplay_dos import save_rcplay
    n = save_rcplay(args.output)
    print(f"wrote {args.output} ({n} bytes) - universal DOS .RCT player")
    return 0


def _cmd_validate(args) -> int:
    from .mcs.validate import summary, validate
    with open(args.file, "rb") as fh:
        data = fh.read()
    print(f"{args.file}: {summary(data)}")
    return 1 if any(i.severity == "corrupt" for i in validate(data)) else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mcs-convert", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="print NSF header info")
    p_inspect.add_argument("file", help="path to a .nsf file")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_play = sub.add_parser("play", help="open the MCS/MCD viewer + player GUI")
    p_play.add_argument("file", nargs="?", help="optional .mcs/.mcd file to open")
    p_play.set_defaults(func=_cmd_play)

    p_trk = sub.add_parser("tracker",
                           help="open RCTracker, the .RCT tracker editor")
    p_trk.add_argument("file", nargs="?", help="optional .rct file to open")
    p_trk.set_defaults(func=_cmd_tracker)

    p_rpw = sub.add_parser("rcplaywin",
                           help="open RCPlay, the Windows .RCT player "
                                "(playlist + scopes)")
    p_rpw.add_argument("files", nargs="*", help=".rct files to queue")
    p_rpw.set_defaults(func=_cmd_rcplaywin)

    p_rcp = sub.add_parser("rcplay",
                           help="write RCPLAY.COM, the universal DOS .RCT "
                                "player (auto-detects CPU speed and hardware; "
                                "run as RCPLAY SONG.RCT in DOS)")
    p_rcp.add_argument("output", nargs="?", default="RCPLAY.COM",
                       help="output path (default RCPLAY.COM)")
    p_rcp.set_defaults(func=_cmd_rcplay)

    p_val = sub.add_parser("validate",
                           help="check a .MCS against real-MCS playback limits")
    p_val.add_argument("file", help="path to a .mcs/.mcd file")
    p_val.set_defaults(func=_cmd_validate)

    p_conv = sub.add_parser(
        "convert",
        help="convert a chiptune (.pt3, .nsf) to a .MCS song or a .COM player")
    p_conv.add_argument("input", help="path to a .pt3 (Vortex Tracker) or .nsf file")
    p_conv.add_argument("output", help="output path (.mcs song, or .com player)")
    # Standalone-player target: emit a self-contained DOS .COM instead of a .MCS.
    target = p_conv.add_mutually_exclusive_group()
    target.add_argument("--tandy", action="store_true",
                        help="output a .COM that plays on Tandy/PCjr (SN76489, "
                             "3 square voices)")
    target.add_argument("--1voice", dest="1voice", action="store_true",
                        help="output a .COM that plays on the PC speaker "
                             "(monophonic, top line)")
    target.add_argument("--4voice", dest="4voice", action="store_true",
                        help="output a 4-voice PC-speaker .COM (software 1-bit "
                             "mixing; currently 3 tone voices, noise voice next)")
    p_conv.add_argument("--arp", dest="arp", action="store_true",
                        help="1-voice output only: ARPEGGIATE chords -- the one "
                             "voice cycles every sounding note (octave-up below "
                             "~110 Hz) to fake polyphony, instead of keeping just "
                             "the top line. With --1voice it uses fast sub-tick "
                             "clicks; on a plain .MCS file it uses the 32nd-note "
                             "grid MCS can express")
    p_conv.add_argument("--scope", action="store_true",
                        help="Tandy .COM only: draw a 320x200 graphics "
                             "oscilloscope (4 channels + master) while playing")
    p_conv.add_argument("--scope-text", dest="scope_text", action="store_true",
                        help="Tandy .COM only: draw lighter 80x25 TEXT-mode block "
                             "scopes (60 fps on real hardware) instead of graphics")
    p_conv.add_argument("--scope-text2", dest="scope_text2", action="store_true",
                        help="Tandy .COM only: 80x25 text-mode box-drawing LINE "
                             "oscilloscope trace")
    p_conv.add_argument("--scope-text3", dest="scope_text3", action="store_true",
                        help="Tandy .COM only: 80x25 text-mode box-line 2x2 grid "
                             "+ full-width master (the graphics layout in text)")
    p_conv.add_argument("--scope-text4", dest="scope_text4", action="store_true",
                        help="Tandy .COM only: 80x25 text-mode faux spectrum "
                             "analyzer (green/yellow/red bars + peak caps)")
    p_conv.add_argument("--scope-text5", dest="scope_text5", action="store_true",
                        help="Tandy .COM only: 80x25 text-mode combined monitor "
                             "(2x2 scopes + spectrum + VU meters)")
    p_conv.add_argument("--scope-vu", dest="scope_vu", action="store_true",
                        help="Tandy/4voice .COM: lightweight 80x25 VU-meter display")
    p_conv.add_argument("--scope-static", dest="scope_static", action="store_true",
                        help="4voice .COM: a static CGA 320x200 piano-roll poster of "
                             "the whole song (drawn once; zero runtime cost -- for a real XT)")
    p_conv.add_argument("--scope-vga", dest="scope_vga", action="store_true",
                        help="Tandy/4voice .COM: hardcore VGA 320x200x256 (mode 13h) "
                             "2x2 oscilloscope grid + master -- universal, needs a fast CPU")
    p_conv.add_argument("--mix-rate", dest="mix_rate", type=int, default=None,
                        metavar="HZ",
                        help="4voice .COM only: software mixing sample rate in Hz, "
                             "any value ~1000-48000 (4000 for a real XT; ~24000 is "
                             "ultrasonic/best quality on a fast CPU or DOSBox max)")
    p_conv.add_argument("--mcs", dest="mcs", action="store_true",
                        help="4voice .COM only: drive the speaker the original Music "
                             "Construction Set way (timer-2 one-shot pulse-density "
                             "DAC) instead of the direct data-bit level")
    p_conv.add_argument("--foreground", dest="foreground", action="store_true",
                        help="4voice .COM only: run the mixer as an MCS-style "
                             "FOREGROUND loop (register accumulators, self-modified "
                             "increments, timer-2 one-shot drive) instead of a "
                             "per-sample timer ISR -- ~5x less CPU, so it clears "
                             "4 kHz on a real 4.77 MHz PC. Audio-only (no scope); "
                             "tune --mix-rate to your machine so the pitch is right")
    p_conv.add_argument("--sb", dest="sb", action="store_true",
                        help="4voice .COM only: output through a SoundBlaster (real "
                             "8-bit DAC, full-amplitude mix -- far closer to the NES/"
                             "PT3 sound than the 1-bit speaker)")
    p_conv.add_argument("--sb-port", dest="sb_port", type=lambda s: int(s, 0),
                        default=0x220, metavar="PORT",
                        help="SoundBlaster base I/O port (default 0x220)")
    p_conv.add_argument("--tandy-port", dest="tandy_port",
                        type=lambda s: int(s, 0), default=0xC0, metavar="PORT",
                        help="SN76489 I/O port for --tandy .COMs: 0xC0 on a real "
                             "Tandy/PCjr (default), 0x1E0 or 0x2C0 for ISA clone "
                             "cards (TNDY etc.)")
    p_conv.add_argument("--sb-fm", dest="sb_fm", action="store_true",
                        help="with --sb: put the TONE voices on the SoundBlaster's "
                             "OPL2 FM synth (hardware-held notes, no per-sample "
                             "CPU) and keep the noise/percussion on the DAC -- "
                             "both outputs at once, and the scopes run free")
    p_conv.add_argument("--sb-wave", dest="sb_wave", default=None,
                        choices=("native", "square", "triangle", "sine", "nestri",
                                 "pulse12", "pulse25", "pulse50", "pulse75"),
                        help="SoundBlaster wavetable: 'native' keeps the song's "
                             "own waveforms (NES duties etc.), or force one")
    p_conv.add_argument("--spk-wave", dest="spk_wave", default=None,
                        choices=("triangle", "sine", "nestri"),
                        help="4voice speaker only: model a non-square waveform "
                             "via multi-level PWM (needs --mix-rate >= 12000)")
    p_conv.add_argument("--fps", dest="fps", type=int, default=None,
                        metavar="N",
                        help="cap the scope's redraw rate (default ~10 for text "
                             "scopes, ~15 for the graphics ones); the scroll is "
                             "coupled to it, so a lower rate also calms the motion")
    p_conv.add_argument("--draw-skip", dest="draw_skip", type=int, default=None,
                        metavar="N",
                        help="raw retrace count between redraws; overrides --fps "
                             "when given (advanced)")
    p_conv.add_argument("--subsong", type=int, default=None, help="1-based subsong index")
    p_conv.add_argument("--percussion", choices=("clicks", "pitched", "drop"),
                        default="pitched",
                        help="drum-note handling: play written pitches (default), "
                             "synthesize two-tone clicks, or drop them")
    p_conv.add_argument("--drum-sound",
                        choices=("auto", "low bass", "hi-hat", "block"),
                        default="auto",
                        help="click pitch: two-tone auto (default), low bass (B2), "
                             "hi-hat (E7), or wood block (D4)")
    p_conv.add_argument("--shape-durations", action="store_true",
                        help="truncate notes to their sample's audible decay "
                             "(recovers plucks/staccato; MCS has no volume)")
    p_conv.add_argument("--slow", type=int, choices=range(0, 10), default=0,
                        metavar="N",
                        help="NSF: playback-speed step 0-9. 0 (default) plays at "
                             "the real NES speed with full timing detail; higher "
                             "values study the tune in slow motion. Note timing is "
                             "always kept at MCS's finest resolution either way.")
    p_conv.set_defaults(func=_cmd_convert)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

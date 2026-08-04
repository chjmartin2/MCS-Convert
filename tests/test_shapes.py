"""SHAP fidelity: shape playback in the flattener, PT3 capture, conversion."""

import glob
import os

from mcs_convert import rct as R
from mcs_convert.convert import song_to_rct
from mcs_convert.effects import flatten, render_flat
from mcs_convert.model import NoteEvent, Song, Track

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")


def _shaped_song(fps=50.0, seqs=None) -> R.RctSong:
    """One held C-4 on ch1 with a shape; sub-tick pinned to 20 ms so fps=50
    advances exactly one frame per sub-tick."""
    s = R.RctSong(tempo_byte0=0x80, speed=4)
    s.subtick_us = 20000
    pat = R.RctPattern(rows=8)
    pat.cell(0, 0).note = R.midi_to_note(60)
    pat.cell(0, 0).inst = 1
    s.patterns = {0: pat}
    s.order = [0]
    sh = R.RctShape(fps=fps)
    for kind, seq in (seqs or {}).items():
        sh.seqs[kind] = seq
    s.shapes[1] = sh
    s.instruments = {1: R.RctInstrument(waveform="square", volume=15, shape=1)}
    return s


def test_volume_envelope_plays_on_frame_clock():
    s = _shaped_song(seqs={"volume": R.RctShapeSeq(values=[15, 10, 5, 0])})
    flat = flatten(s)
    assert flat.channels[0].vol[:5] == [15, 10, 5, 0, 0]   # holds last (no loop)


def test_volume_envelope_loops():
    s = _shaped_song(seqs={"volume": R.RctShapeSeq(values=[15, 5], loop=0)})
    flat = flatten(s)
    assert flat.channels[0].vol[:6] == [15, 5, 15, 5, 15, 5]


def test_shape_clock_decoupled_from_tempo():
    # fps=25 with 20 ms sub-ticks = one frame per TWO sub-ticks
    s = _shaped_song(fps=25.0,
                     seqs={"volume": R.RctShapeSeq(values=[15, 10, 5, 0])})
    flat = flatten(s)
    assert flat.channels[0].vol[:8] == [15, 15, 10, 10, 5, 5, 0, 0]


def test_mix_masks_tone_and_flags_noise():
    mix = [R.SHAPE_MIX_TONE | R.SHAPE_MIX_NOISE, R.SHAPE_MIX_NOISE,
           R.SHAPE_MIX_TONE]
    s = _shaped_song(seqs={"mix": R.RctShapeSeq(values=mix)})
    ch = flatten(s).channels[0]
    assert ch.noise[:3] == [True, True, False]
    assert ch.wave[0] and ch.wave[2] and not ch.wave[1]    # frame 1: tone off
    assert ch.pitch[1] is not None                         # pitch still drives noise
    master, _ = render_flat(flatten(s), sr=8000)           # renders without error
    assert abs(master).max() > 0


def test_pitch_sequence_bends_in_cents():
    s = _shaped_song(seqs={"pitch": R.RctShapeSeq(values=[0, -100, 1200])})
    ch = flatten(s).channels[0]
    assert abs(ch.pitch[1] - (ch.pitch[0] - 1.0)) < 1e-6   # -100 cents
    assert abs(ch.pitch[2] - (ch.pitch[0] + 12.0)) < 1e-6  # +1 octave


def test_convert_binds_shapes_ornaments_and_fx():
    song = Song(title="t")
    song.shapes[2] = R.RctShape(name="pluck", fps=50.0)
    song.shapes[2].seqs["volume"] = R.RctShapeSeq(values=[15, 8, 0])
    song.ornaments[1] = R.RctOrnament(steps=[0, 4, 7], loop=0)
    tr = Track(name="A", waveform="square")
    tr.add(NoteEvent(start_tick=0, duration_ticks=4, midi_note=60,
                     effects={"shape": 2}))
    tr.add(NoteEvent(start_tick=4, duration_ticks=4, midi_note=64,
                     effects={"orn": 1}))
    tr.add(NoteEvent(start_tick=8, duration_ticks=4, midi_note=48,
                     waveform="saw"))
    song.add_track(tr)
    rct = song_to_rct(song)
    assert rct.shapes[2].seqs["volume"].values == [15, 8, 0]
    assert rct.ornaments[1].steps == [0, 4, 7]
    shaped = [i for i, ins in rct.instruments.items() if ins.shape == 2]
    assert shaped, "no instrument bound to the shape"
    assert rct.patterns[0].cell(0, 0).inst == shaped[0]
    c = rct.patterns[0].cell(4, 0)
    assert (c.fx, c.param) == (R.FX_ORNAMENT, 1)
    saw = [i for i, ins in rct.instruments.items() if ins.waveform == "saw"]
    assert rct.patterns[0].cell(8, 0).inst == saw[0]       # env-bass timbre


# ---- VT2 engine fidelity (researched semantics, pt3_lib.c/zxtune) ----------

def _synth_pt3_sample(loop, lines):
    """A minimal data blob where sample 1 lives at 0x100: [loop][len][lines]."""
    data = bytearray(0x200)
    data[0x69 + 2] = 0x00
    data[0x69 + 3] = 0x01                            # ptr -> 0x0100
    data[0x100] = loop
    data[0x101] = len(lines)
    for k, (b0, b1, t) in enumerate(lines):
        o = 0x102 + k * 4
        data[o], data[o + 1] = b0, b1
        data[o + 2:o + 4] = int(t).to_bytes(2, "little", signed=True)
    return bytes(data)


def test_amplitude_slide_bakes_decay():
    from mcs_convert.pt3 import _sample_shape
    # one line: slide-down enabled (b0=0x81), tone on / noise off / amp 15
    sh = _sample_shape(_synth_pt3_sample(0, [(0x81, 0x8F, 0)]), 1, {33})
    v = sh.seqs["volume"]
    assert v.values[0] == 14                         # slide applies frame 1
    assert v.values[-1] == 0 and v.loop == -1        # decays, holds silence
    assert v.values == sorted(v.values, reverse=True)
    assert len(v.values) == 15                       # 14..0, steady tail cut


def test_tone_accumulate_bakes_sweep():
    from mcs_convert.pt3 import _sample_shape
    # b1 = noise off | tone-ACCUMULATE | amp 15; tone dev -2 each frame
    sh = _sample_shape(_synth_pt3_sample(0, [(0x01, 0xCF, -2)]), 1, {33})
    c = sh.seqs["pitch"].values
    assert c[0] > 0 and c[1] > c[0] and c[2] > c[1]  # a rising sweep, not flat


def test_noise_deviation_captured():
    from mcs_convert.pt3 import _sample_shape
    # noise ON (b1 bit7=0), amp 15, b0 deviation +3 -> bits5-1 = 3
    sh = _sample_shape(_synth_pt3_sample(0, [(3 << 1 | 1, 0x0F, 0)]), 1, {33})
    assert sh.seqs["noiseper"].values[0] == 3


def test_ornament_fps_clock_decoupled():
    s = R.RctSong(tempo_byte0=0x80, speed=4)
    s.subtick_us = 20000                             # 50 sub-ticks/second
    pat = R.RctPattern(rows=8)
    pat.cell(0, 0).note = R.midi_to_note(60)
    pat.cell(0, 0).inst = 1
    pat.cell(0, 0).fx, pat.cell(0, 0).param = R.FX_ORNAMENT, 1
    s.patterns = {0: pat}
    s.order = [0]
    s.instruments = {1: R.RctInstrument()}
    s.ornaments = {1: R.RctOrnament(steps=[0, 12], loop=0, fps=25.0)}
    p = flatten(s).channels[0].pitch                 # 25 fps = step every 2 subs
    base = p[0]
    assert [x - base for x in p[:6]] == [0, 0, 12, 12, 0, 0]


def test_gate_effect_chops_the_note():
    s = R.RctSong(tempo_byte0=0x80, speed=4)
    pat = R.RctPattern(rows=4)
    pat.cell(0, 0).note = R.midi_to_note(60)
    pat.cell(0, 0).inst = 1
    pat.cell(0, 0).fx, pat.cell(0, 0).param = R.FX_GATE, 0x21   # 2 on, 1 off
    s.patterns = {0: pat}
    s.order = [0]
    s.instruments = {1: R.RctInstrument()}
    p = flatten(s).channels[0].pitch
    on = [x is not None for x in p[:6]]
    assert on == [True, True, False, True, True, False]


def test_ornament_fps_roundtrips_and_legacy_reads():
    s = R.RctSong()
    s.ornaments[1] = R.RctOrnament(steps=[0, 4, 7], loop=0, fps=50.0)
    s2 = R.read_rct(R.write_rct(s))
    assert abs(s2.ornaments[1].fps - 50.0) < 1 / 256
    assert s2.ornaments[1].steps == [0, 4, 7]
    # a pre-fps ORNM chunk (no u16 fps) still reads, fps defaults to 0
    import struct as _st
    legacy = bytes([2, 3, 0, 0]) + bytes([0, 4, 7])
    data = R.write_rct(R.RctSong()) + b"ORNM" + _st.pack("<I", len(legacy)) + legacy
    s3 = R.read_rct(data)
    assert s3.ornaments[2].steps == [0, 4, 7] and s3.ornaments[2].fps == 0.0


def test_render_volume_follows_hardware_log_curve():
    # sound-chip DACs are logarithmic: level 8 plays at ~0.17 of full, not
    # the ~0.64 the old perceptual curve gave (which made quiet trills blast)
    import numpy as np

    def peak_at(vol):
        s = R.RctSong(tempo_byte0=0x80, speed=4)
        pat = R.RctPattern(rows=4)
        pat.cell(0, 0).note = R.midi_to_note(60)
        pat.cell(0, 0).inst = 1
        pat.cell(0, 0).vol = vol + 1
        s.patterns = {0: pat}
        s.order = [0]
        s.instruments = {1: R.RctInstrument()}
        m, _ = render_flat(flatten(s), sr=8000)
        return float(np.abs(m).max())

    ratio = peak_at(8) / peak_at(15)
    assert 0.12 < ratio < 0.22, f"level 8 / level 15 = {ratio:.2f}"


def test_nes_volume_curve_selected_per_song():
    # NSF imports render through the NES linear/mixer curve; PT3/legacy songs
    # keep the AY log curve — one global table buried NES mid volumes
    import numpy as np

    def peak_at(vol, curve):
        s = R.RctSong(tempo_byte0=0x80, speed=4, volume_curve=curve)
        pat = R.RctPattern(rows=4)
        pat.cell(0, 0).note = R.midi_to_note(60)
        pat.cell(0, 0).inst = 1
        pat.cell(0, 0).vol = vol + 1
        s.patterns = {0: pat}
        s.order = [0]
        s.instruments = {1: R.RctInstrument()}
        m, _ = render_flat(flatten(s), sr=8000)
        return float(np.abs(m).max())

    nes = peak_at(8, "nes") / peak_at(15, "nes")
    log = peak_at(8, "log") / peak_at(15, "log")
    assert 0.52 < nes < 0.63, f"NES level 8 ratio {nes:.2f}"    # ~0.575
    assert 0.12 < log < 0.22, f"AY level 8 ratio {log:.2f}"     # ~0.169


def test_volume_curve_survives_the_file_and_defaults_log():
    s = R.RctSong(volume_curve="nes")
    assert R.read_rct(R.write_rct(s)).volume_curve == "nes"
    assert R.read_rct(R.write_rct(R.RctSong())).volume_curve == "log"


def test_nes_import_sets_curve_and_captures_shapes():
    p = os.path.join(SAMPLES, "mega-man-2-nes-[NSF-ID2018].nsf")
    if not os.path.exists(p):
        import pytest
        pytest.skip("no mega man 2 sample")
    from mcs_convert.nsf.extract import extract_song
    song, b0 = extract_song(p, subsong=1)
    assert song.volume_curve == "nes"
    assert song.shapes, "no NES envelope shapes captured"
    assert any("shape" in n.effects for t in song.tracks for n in t.notes)
    for sh in song.shapes.values():
        assert 59.0 < sh.fps < 61.0                  # NTSC frame clock
    rct = song_to_rct(song, tempo_byte0=b0)
    assert rct.volume_curve == "nes"
    assert any(ins.shape for ins in rct.instruments.values())


def test_velocity_roundtrips_exactly():
    # velocity is the 0-100 scale everywhere (100 = full): a PT3 channel
    # volume must survive Song -> RctSong exactly, not land ~21% low (/127)
    for chan_vol in range(1, 16):
        song = Song(title="v")
        tr = Track(name="A", waveform="square")
        tr.add(NoteEvent(start_tick=0, duration_ticks=4, midi_note=60,
                         velocity=round(chan_vol * 100 / 15)))
        song.add_track(tr)
        rct = song_to_rct(song)
        c = rct.patterns[0].cell(0, 0)
        got = (c.vol - 1) if c.vol else 15
        assert got == chan_vol, f"channel vol {chan_vol} became {got}"


def test_ornament_base_not_double_applied():
    # arkandoid's orn1 starts {+12,...}: the note must be stored at its
    # WRITTEN pitch (the table plays at runtime) — baking the first value in
    # played trills an octave (or two) too high
    p = os.path.join(SAMPLES, "arkandoid.pt3")
    if not os.path.exists(p):
        import pytest
        pytest.skip("no arkandoid sample")
    from mcs_convert.pt3 import parse_pt3
    song, _ = parse_pt3(open(p, "rb").read())
    orn_notes = [n for t in song.tracks for n in t.notes
                 if n.effects.get("orn") == 1]
    assert orn_notes and max(n.midi_note for n in orn_notes) < 70, \
        "ornament base offset is baked into the note again"


def test_plain_note_does_not_inherit_the_previous_ornament():
    # Oxx persists on an RCT channel: a note captured WITHOUT an ornament must
    # write an explicit O00 after an ornamented one, or the whole melody
    # arpeggiates (i_was_made_for_lovin's hook played up to an octave sharp)
    song = Song(title="t")
    song.ornaments[1] = R.RctOrnament(steps=[12, 7, 3, 0], loop=0, fps=50.0)
    tr = Track(name="A", waveform="square")
    tr.add(NoteEvent(start_tick=0, duration_ticks=4, midi_note=60,
                     effects={"orn": 1}))
    tr.add(NoteEvent(start_tick=4, duration_ticks=4, midi_note=64))  # plain
    song.add_track(tr)
    rct = song_to_rct(song)
    c = rct.patterns[0].cell(4, 0)
    assert (c.fx, c.param) == (R.FX_ORNAMENT, 0), "no explicit ornament-off"
    flat = flatten(rct)
    plain = {round(p) for p in flat.channels[0].pitch[16:32] if p is not None}
    assert plain == {64}, f"plain note arpeggiated: {sorted(plain)}"


def test_env_pitch_override_only_when_tone_masked():
    # i_was_made_for_lovin: the chorus holds envelope period 88 while the
    # WRITTEN tone line moves. Overriding every env-bass note with the env
    # pitch collapsed that bassline onto one drone note (midi 39 x1755).
    # The override may fire only when the sample MASKS its tone.
    p = os.path.join(SAMPLES, "i_was_made_for_lovin.pt3")
    if not os.path.exists(p):
        import pytest
        pytest.skip("no i_was_made_for_lovin sample")
    from mcs_convert.pt3 import parse_pt3
    song, _ = parse_pt3(open(p, "rb").read())
    ep88 = {n.midi_note for t in song.tracks for n in t.notes
            if n.waveform and n.effects.get("envper") == 88}
    assert len(ep88) > 10, f"chorus bassline flattened to {sorted(ep88)}"


def test_pt3_capture_on_real_modules():
    files = glob.glob(os.path.join(SAMPLES, "*.pt3"))
    if not files:
        import pytest
        pytest.skip("no sample .pt3 modules")
    from mcs_convert.pt3 import parse_pt3
    for f in files:
        song, _ = parse_pt3(open(f, "rb").read())
        assert song.shapes, f"{f}: no shapes captured"
        for sh in song.shapes.values():
            assert "volume" in sh.seqs or "mix" in sh.seqs or "pitch" in sh.seqs
        rct = song_to_rct(song)
        # the shape link survives patternization and the file format
        rct2 = R.read_rct(R.write_rct(rct))
        assert any(ins.shape for ins in rct2.instruments.values()), \
            f"{f}: no shaped instruments after round-trip"
        flat = flatten(rct2)
        assert flat.total_subs > 0

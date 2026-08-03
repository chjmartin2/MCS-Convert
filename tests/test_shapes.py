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

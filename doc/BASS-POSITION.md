# Where are the double basses? December 2026 re-audit

## Practical re-evaluation

The [16 December implementation and results](BASS-RELATIVE.md) include a
new offline pitch selector, paired attack measurements and blind listening
tools. Run `python3 tools/bass_relative.py recording.flac` for the updated
low-note balance estimate. The paired depth experiment had too few usable
attacks to support a verdict.

**On a finished stereo release, we can investigate lateral placement today.
We cannot reliably say how far behind the orchestra the basses sound.**
Keep the 0–10 score experimental. Changing its thresholds would leave both
the instrument identification errors and the inconsistent distance cues
in place.

For a passage where the score or listening confirms exposed double basses,
use the [offline probe](#using-the-offline-probe). Start with
`balance_fund_db`, the right-minus-left level at the estimated fundamental.
In matched renders it followed a move from left to right in 24 of 27 groups.
It gave the correct sign at **both** seats in only 17. This makes a comparison
between mixes of the same take more informative than assigning a seat from
one reading. A right-heavy bass line can sound either close or distant.

The first development priority is **knowing when we are measuring double
basses**. The probe still returned stereo cues in 25 of 27 mixes with every
bass player removed. A cello doubling an octave above shares the even
harmonics of the bass line. Looking at odd harmonics can help investigate
that overlap, but the experiment did not demonstrate reliable separation.

## What the recording can tell us

The [October result](BASS-DEPTH-AALTO-VALIDATION.md) still stands. I checked
the archived artifact and runner hashes and regenerated the same summary
from the stored measurements. Detector 1.6 produced 79 scores in 108 scenes.
Eight of 19 complete distance groups were constant and none ordered all four
distances correctly. This checks the analysis of the archived run. The new
renders below test different hypotheses.

Three questions require different evidence.

- Can a change of seat be heard in **left/right channel measurements**?
  Compare matched mixes, moving only the bass players. Then check whether
  the sign alone would locate the players in a single recording.
- Can we recover **propagation distance**? Without a clock at the source,
  shifting both channels by the same amount is indistinguishable from an
  edit. A synchronized dry source gives us that clock.
- Do the basses **sound close or far away**? None of these scenes has
  independent listener judgments. A spot mic, pan, EQ or added reverberation
  can change the image while the players stay seated.

## Using the offline probe

```sh
python3 tools/bass_position.py passage.flac
python3 tools/bass_position.py main-pair.wav --reference dry-bass.wav
```

With a stereo release, start with an exposed low passage identified by ear
or score. Compare the fundamental and harmonic R−L levels. Positive dB means
more energy on the right. If they disagree, listen for octave doubling and
other low parts. A near-zero value can also result from mono bass, opposing
sources or a spaced omni pair. It does not establish a centre seat.
The probe deliberately emits measurements without a seat or depth verdict.

Use `--reference` only with the actual mono source performance, matching
polarity, sample clock and time origin, and known zero processing delay.
An isolated track extracted from the stereo master already contains the
arrival delay. Another performance, a score, or an uncorrected close mic
cannot supply the required reference. Even a repeatable 10 ms offset adds
3.43 m. A strong reflection or spot can substitute for the main arrival.
`mean_path_m` describes the referenced player's mean path to the two
capsules under these assumptions. It gives neither a stage coordinate nor
a section average. Null means the timing checks failed.

## Experiment

The [original Aalto MP3 archives](BASS-DEPTH-AALTO-VALIDATION.md#materials-and-design)
provided all 21 Beethoven, 46 Bruckner and 39 Mahler mic-6 recordings. The
97 previously used files matched their archived SHA-256 digests. The loader
now includes nine previously skipped Bruckner strings. Each performance
appears once. There are two bass parts in Bruckner and one in each other
piece. No levels or thresholds were fitted to listening labels.

There are 27 groups (three pieces × AB/ORTF/XY × seeds 1–3), each with
eight full-excerpt mixes. Renderer 2 uses the same simulated hall, 1.9 s
midband RT and no spot. The other players' rendered waveforms are reused
unchanged. The right seat is the default layout, the left is its exact
mirror, and centre moves the section mean to the centre line at unchanged
stage y. The centre is therefore closer. Only the mirrored endpoints hold
range fixed. Four more scenes scale each player's ray to give section
mean ranges of 8/10/12/14 m at fixed bearings. This changes player heights
and spacing. The eighth removes the basses entirely. Each present mixture
has an isolated-bass counterpart. Frame selection runs anew on each signal.
Seeds repeat performances. These are development results from a simulator,
with no held-out hall or performance.

## Measurements

The stereo probe pools the union of detector 1.6 solo, with-sections and
tutti frames (29–66 Hz candidates, minimum 20 selected frames). It compares
the existing pooled comb and fundamental ratios against median per-frame
fundamental level, fundamental phase and odd-partial level. Odd harmonics
through 700 Hz avoid an ideal octave doubler. Each bin within one FFT bin
of an odd harmonic receives inverse stereo magnitude weight, normalized
to unit weighted power per frame. The peak of twice the real weighted
L*R cross spectrum averaged over frames, scanning ±2 ms at 16 kHz, gives
`concentration` and `lag_ms`. Positive lag means R arrives later. Positive
fundamental phase means R leads for a short pure delay. Phase wraps,
reflections and level differences can break these interpretations.

The reference probe uses the first recorded bass player. In each half it
computes normalized cross spectra over 8192-sample Hann blocks, weighting
by inverse mixture power plus a floor of 1% of each bin's mean power.
It requires at least 16 full blocks overall and 500 supported bins within
150–6000 Hz per half. It takes the first positive peak within 100 ms above
both 45% of the maximum and eight times the background standard deviation.
Half estimates must agree within two samples and channel estimates within
2 ms. Conversion uses 343 m/s. These are exploratory checks. Weighting was
developed on seed 1 after an unweighted pilot missed many arrivals.

## Results

All 27 mixture groups had every lateral cue at all three seats. Each entry
counts groups. The first test only asks whether moving from left to right
changes the measurement in the expected direction. The second requires
centre to fall strictly between the endpoints. The third requires the
correct sign at each endpoint, with zero counted as a miss.

| Stereo cue | Endpoints ordered | All three ordered | Both signs correct |
|---|---:|---:|---:|
| Pooled harmonic R−L | 14 | 5 | 1 |
| Pooled fundamental R−L | 24 | 21 | 17 |
| Median fundamental R−L | 25 | 19 | 17 |
| Odd-partial R−L | 24 | 16 | 9 |
| Fundamental phase | 13 | 10 | 7 |
| Odd-partial lag, reversed sign | 9 | 1 | 1 |

**Fundamental R−L is the most useful existing comparison.** This is
`balance_fund_db`, distinct from the mono fundamental-to-harmonics ratio
`fund_db` in the old score. In Beethoven ORTF seed 1, moving left to right
changed fundamental R−L from −1.09 to +1.25 dB while harmonic R−L stayed at
+0.94 and +0.93 dB. The pooled fundamental got both signs right in 7/9
ORTF, 7/9 XY and 3/9 AB groups. The median helped on isolated bass (23/27
correct sign pairs versus 12/27 pooled), but that advantage disappeared
in the orchestra. A one-group improvement in endpoint ordering is weak
evidence for replacing the pooled measurement.

**Removing all bass players still produced stereo cues in 25/27 mixes.**
The low comb can lock onto other instruments. These counts describe the
probe's output threshold, not per-note false-positive rates. Selecting a
passage independently matters more than a precise-looking level difference.

**The stereo depth hypothesis failed again.** If direct sound dominated
nearby, odd-partial concentration might decrease with range. It did so
strictly in 2/27 mixture groups (mean Spearman ρ +0.02) and 1/27 isolated
groups (mean ρ −0.34). All 27 groups varied in each condition. This gives
no basis for mapping concentration to front/back placement.

**With a synchronized reference**, the probe recovered a path in 140/189
present mixes and 0/27 absent controls. Availability was 61/63 Beethoven,
60/63 Bruckner and only 19/63 Mahler. All 140 accepted paths were within
1.1 cm of the simulated reference path. This precision reflects a shared
digital clock, exact source and known propagation model. All 15 complete
radial groups ranked correctly, with no complete Mahler group. Of 36
mirrored endpoints with spaced capsules (AB or ORTF), 24 returned paired
arrivals and all 24 put the earlier arrival on the correct side. Coincident
XY has no geometric time baseline. These figures do not predict accuracy
with real spot recordings or processed masters.

## Proposed experiment for perceived depth

The listening question is **in which mix do the double basses sound farther
behind the other strings?** Start with two mixes of the same passage. This
keeps performance, register and articulation fixed. The following work is
proposed and has not been validated.

1. **Verify the instrument and note boundaries.** Use annotated excerpts
   and separate parts to test exposed bass, cello alone, octave doubling
   and full orchestra. Count missed notes, pitch errors and detections
   when basses are silent. Compare the automatic selection with passages
   chosen independently by a listener or from the score.
2. **Measure individual attacks and decays.** Start with isolated pizzicato
   notes that leave room for a decay before the next onset. Track how energy
   on the note's partials rises and falls. Compare with similarly articulated
   notes in another string section in the same recording. Test bowed notes
   separately. The existing fixed-window pizzicato clarity cue already
   [failed to order distance consistently](BASS-DEPTH-AALTO-VALIDATION.md#distance-results).
   A musical decay includes the instrument's own sustain and cannot by
   itself identify the hall's reverberation.
3. **Test what changes the result.** With Aalto stems, vary bass position,
   spot gain and delay, room decay and microphone array separately. Include
   unchanged-position controls with different dynamics and octave doubling.
   Check whether comparison with another section improves on the original
   clarity cue or simply follows changes in the reference players.
4. **Validate against listening.** Use measured main and spot tracks to make
   level-matched pairs. Randomize playback order, hide detector results and
   allow listeners to report no audible difference. Reserve entire performances
   and halls for the final test. Report agreement with listeners alongside
   coverage and false alarms. Check whether higher confidence actually
   predicts better agreement before showing it in the live application.

Until those checks succeed, return **insufficient evidence** when the source
is ambiguous, attacks overlap or comparisons disagree. A synchronized dry
track can support the separate propagation measurement above, but it cannot
tell us which mix listeners perceive as deeper.

## Reproduction

The [measurements](bass-position-2026-12-15/positions.jsonl.gz) retain
scene settings, target, actual geometry, source and algorithm hashes and
library versions. The target overrides the base scene layout. No audio is
stored here. Regenerate the [summary](bass-position-2026-12-15/summary.json)
from the repository root with

```sh
gzip -cd doc/bass-position-2026-12-15/positions.jsonl.gz |
  python3 tools/bassval_position_report.py
```

For a fresh run, unpack each original archive into its own lowercase
piece directory under `$STEMS`. Use a fresh output directory.

```sh
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
out=$(mktemp -d)
for piece in beethoven bruckner mahler; do
  for setup in AB ORTF XY; do
    for seed in 1 2 3; do
      python3 tools/bassval_position.py "$STEMS/$piece" "$setup" "$seed" \
        > "$out/$piece-$setup-$seed.jsonl" || exit 1
    done
  done
done
cat "$out"/*.jsonl | python3 tools/bassval_position_report.py
python3 -m unittest discover -s tests -p 'test_bass*.py'
```

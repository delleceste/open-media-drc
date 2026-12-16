# Double-bass selection and relative depth experiment, 16 December 2026

**Use the new offline selector to check the stereo balance of low notes.**
It improves lateral placement on the simulated seating test. The attack and
decay measurements still leave too little evidence to rank perceived depth.
Detector 1.7 now shows the whole-track measurements on the Bass depth card.
Its experimental score is unchanged. Earlier analyses remain readable.

## Install on the hi-fi machine

From the repository root on an already configured host, update only the
bass component using the existing CMake cache. A normal full installation
also includes these files. The controller needs NumPy, SciPy and ffmpeg.

```sh
git pull --ff-only origin master
cmake -S . -B build
sudo cmake --install build --component omdrc-bass
```

Restart just the controller with `sudo service omdrcctrl restart` on
FreeBSD or `sudo systemctl restart omdrcctrl` on Linux. Reload the panel,
open **Listen → Bass depth → Show** or **Experimental → Bass depth** in the
kiosk, start a tracking session and play an orchestral track. As with all
tracking sessions, tracks can be copied to the configured music drive.
The controller reanalyses older results when a track plays in a session.
For a saved track, use **Analysed tracks → Analyse again**.

Look for **Low notes · 29–63 Hz** above the experimental score. This line
summarizes the whole track even when the timeline cursor moves. It shows
the selected frame count, median fundamental R−L when available and
the number of candidate attacks retained. Three or more retained attacks
also give median drop and decay. The probe does not alter playback or
apply a filter. The command-line JSON from `bass_depth.py --json` carries
the same measurements under `low_notes`.

## Rebuild the nine listening pairs at home

The audio stays outside Git. From the checkout, run the following command
with Python 3.11 or later, NumPy, SciPy and ffmpeg. It downloads about
392 MB of original Aalto archives, checks SHA-256, renders the controls
and randomizes the trials. Allow several GB of temporary space and run
the render before listening. The controller can be used without this step.

```sh
python3 tools/bass_demo.py build/home-trial
```

Play the A and B files in `build/home-trial/listen/` at the same volume
and record A, B or SAME in `answers.csv` for whichever places the basses
farther behind the strings. Keep the tracking card closed during blind
comparisons. After all nine answers, run
`python3 tools/bass_listening.py reveal build/home-trial`. Use a new
destination for another session. The downloaded archives are reused.
The [listening protocol](#blind-listening) also accepts your own WAV pairs.

## Try a recording

```sh
python3 tools/bass_relative.py recording.flac > measurements.json
python3 tools/bass_relative.py main.wav remix.wav --notes notes.csv > comparison.json
```

Use NumPy, SciPy and ffmpeg. In `automatic_balance`, each input has a frame
count and, with at least 20 selected frames, a median fundamental R−L level
in dB. Positive means louder on the right. Check the passage by ear or score.
An omitted level means insufficient support. A small value can reflect a
mono mix, microphone geometry or several players. It cannot confirm centre
seating. This automatic measurement uses the full file even with a note list.

For comparisons use two synchronized mixes of the same take, with no edits
or clock drift. The tool assumes alignment. Without a CSV it proposes bass
notes from the first input, so reversing the files can change which events
are compared. Supply independently identified notes for a repeatable comparison
with another string section. Example format with illustrative timings follows.

```csv
section,time,hz,articulation
bass,1.25,41.20,pizzicato
strings,3.55,82.41,pizzicato
bass,5.30,55.00,bowed
```

Use onset seconds and sounding pitch in Hz. Include adjacent notes so the
overlap check can see them. Automatic bass candidates span 29–63 Hz, below
the normal cello range. Confirmed bass notes may extend to 100 Hz. The
reference string range is 65–200 Hz. Bowed entries mark boundaries and are
excluded from the pluck analysis. Automatic candidates carry no articulation
claim. The example is too short for aggregation.

Read `notes` for attack times, levels and rejection reasons. In
`second_minus_first`, a positive `drop_db` change means a bigger drop
from early to late energy in the second mix. A positive `decay_db_s`
change means a faster fitted decay. The tool takes median paired changes
over at least three accepted notes per section and articulation. With both
sections present, `bass_minus_strings` subtracts the reference change.
These differences can also reflect overlapping instruments, dynamics and
sustain. The tool always reports insufficient evidence for perceived depth.

## Results

The [earlier position audit](BASS-POSITION.md) used the same Aalto
performances and simulator. We repeated all 27 seating groups across
three pieces, three arrays and three seeds, including removal of the basses.
The table compares the same median fundamental statistic after each selector.

| Outcome | Previous selector | New selector |
|---|---:|---:|
| Complete left, centre and right measurements | 27 | 27 |
| Right reading above left | 25 | 24 |
| Left, centre and right strictly ordered | 19 | 22 |
| Correct sign at both endpoints | 17 | 22 |
| Reported a level after removing the basses | 25 | 4 |

The new selector got both signs right in all nine ORTF and all nine XY
groups, but only four of nine AB groups. All four absent-section readings
were in Mahler. The endpoint ordering metric lost one group. Repeated seeds
share the same performances and hall. These are development results.

For the independent note check we used the [PHENICX derivatives](BASS-DEPTH-AALTO-VALIDATION.md#materials-and-design)
including Mozart. Both algorithms were scored on exactly the same dry mix
frames wholly inside 29–63 Hz annotations, with a half-semitone tolerance.
The previous report's 29–66 Hz denominator includes C2 and differs here.

| Dry mix | Eligible frames | Detector 1.6 correct | New correct | New wrong pitch | New missed |
|---|---:|---:|---:|---:|---:|
| Beethoven | 377 | 77 | 85 | 26 | 266 |
| Bruckner | 142 | 18 | 41 | 0 | 101 |
| Mahler | 165 | 12 | 39 | 5 | 121 |
| Mozart | 676 | 378 | 442 | 15 | 219 |

No cello-only frame was selected. Removing double bass from the dry sums
left two selected frames in Mozart and zero in the others. The rendered
results above show that performance degrades in reverberation. Of 12
accepted attack candidates across the four dry mixtures, eight matched an
annotated onset within 150 ms and pitch within half a semitone. Matching
does not establish pizzicato articulation. Overlapping frames are correlated.

**Depth comparison failed on coverage.** For Beethoven, Bruckner and Mahler
we rendered full ORTF excerpts, seed 1, using the recorded parts. We compared
the main mix with stage shifts of +4 and −2 m, midband RT of 1.4 and 2.6 s,
aligned and unaligned −6 dB spots, an aligned +6 dB spot, doubled bass
amplitude and bass removal. We fixed proposed note times and pitches from
the dry bass and cello stems. Even main against itself retained only 2, 2
and 0 bass attacks respectively. None of the 27 changed pairs reached three.
The existing clarity measurement is recorded alongside each condition.
There is insufficient evidence to compare the two methods' depth accuracy.
Automatic selection on the Mahler main and bass-absent mixes accepted two
attacks each, so relaxing the minimum would risk attributing other parts
to bass. Synthetic plucks verify the arithmetic only.

## Measurement details

The selector adds channel powers over 256 ms Hann frames every 64 ms and
compares each of six partials with neighbouring bins four bins away. It
requires four prominent partials including the fundamental and another
odd harmonic, at least 10% combined energy and 0.5% fundamental energy
in the analysis band. This reduces octave confusion. The level statistic
uses three bins around each selected fundamental.

Stable runs of at least two frames propose note times. The probe tracks
fixed odd partials 1, 3 and 5 in 64 ms windows every 16 ms. It looks for
a peak from 96 ms before to 144 ms after the proposed time, a 6 dB rise
and at least 3 dB decay by the final four samples of a 320 ms tail.
It rejects rebounds over 5 dB, unsupported pitches, incomplete windows,
a following onset within 480 ms, or paired peaks more than 80 ms apart.
It compares mean energy at 0–64 and 192–320 ms and fits a Theil–Sen slope
over 32–320 ms. These are exploratory thresholds.

## Blind listening

For measured recordings, prepare a CSV with columns `id,first,second`
and a unique ID plus two stereo WAV paths per row, relative to the CSV.
Use equal lengths and sample rates. Each pair is matched by whole-excerpt
stereo RMS with a shared peak ceiling. RMS matching does not guarantee
equal perceived loudness. Trial and A/B order are randomized.

```sh
python3 tools/bass_listening.py prepare pairs.csv session
python3 tools/bass_listening.py reveal session
```

Give the listener only `session/listen/`. Ask which version places the
double basses farther behind the other strings. Enter A, B or SAME in
`answers.csv`, preserving trial numbers. Run reveal only after all responses
are complete. It maps answers back to first, second or same. Keep the key
private. Use a fresh directory per listener. No listener results or measured
hall validation are claimed. Reserve new halls and performances for testing
before using these cues to predict perceived depth.

## Reproduce

The [archived measurements](bass-relative-2026-12-16/results.jsonl.gz)
include source hashes and the [summary](bass-relative-2026-12-16/summary.json)
includes individual controls. To regenerate the summary run

```sh
gzip -cd doc/bass-relative-2026-12-16/results.jsonl.gz | python3 tools/bass_relative_report.py
```

For a fresh experiment, set `STEMS` to the Aalto folders described in the
[position audit](BASS-POSITION.md#reproduction). Set `WORK` to a fresh
directory containing the unpacked `PHENICX-Anechoic` folder. Keep the
render cache and listening files local.

```sh
set -e
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
runner=tools/bassval_relative.py
for p in beethoven bruckner mahler mozart; do
  python3 "$runner" annotations "$p" --work "$WORK" > "$WORK/annotations-$p.json"
  if [ "$p" = mozart ]; then continue; fi
  for c in main near far short long aligned early strong; do
    python3 "$runner" render "$p" --work "$WORK" --stems "$STEMS" --condition "$c"
  done
  python3 "$runner" controls "$p" --work "$WORK" > "$WORK/controls-$p.json"
  for a in AB ORTF XY; do
    for s in 1 2 3; do
      python3 "$runner" seating "$p" --work "$WORK" --stems "$STEMS" --setup "$a" --seed "$s" > "$WORK/seating-$p-$a-$s.json"
    done
  done
done
cat "$WORK"/annotations-*.json "$WORK"/controls-*.json "$WORK"/seating-*.json | python3 tools/bass_relative_report.py
python3 tools/bass_listening.py demo "$WORK" "$WORK/trial"
```

The demo creates nine randomized pairs using 12-second bass-rich excerpts
of the 16 kHz renders. It includes a gain-only control. Treat this as a
listening exercise. An independent listening study still needs real recordings.

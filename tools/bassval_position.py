"""Paired seating and fixed-bearing controls for bass_position (offline)."""
import argparse
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

import bass_depth as bass
import bassval_followup
from bassval import geometry, render, scenes, stems
from bassval.__main__ import algorithm_identity, file_digest, input_identity



def controls(parts, scene):
    """Reuse unchanged non-bass waveforms. Move only the kb players."""
    if scene.spot != 'none' or scene.section_mode != 'recorded' or scene.bass_shift:
        raise ValueError('Controls require unshifted, recorded main pair only')
    base = {}
    _, truth = render.render_scene(scene, parts, bass.SR, base)
    hall = geometry.hall_with_rt(scene.rt_mid)
    centre = np.array([hall.width / 2, *render.MAIN_CENTRE[1:]])
    mics = geometry.main_pair(scene.setup, centre)

    def label(truth, p):
        truth['reference_path_m'] = float(np.mean([np.linalg.norm(p[0]-m.pos) for m in mics]))
        truth['bass_x_m'] = float(p[:, 0].mean() - centre[0])
        return truth

    initial = geometry.positions('kb', len(parts['kb']), hall,
                                 render.random_stream(scene.seed, 'kb', 'layout'))
    yield 'absent', {}, base['other_main'], None
    yield 'right', label(truth, initial), base['main'], base['bass_main']
    for target in ('centre', 'left', 8, 10, 12, 14):
        p = initial.copy()
        if target == 'left':
            p[:, 0] = hall.width - p[:, 0]
        elif target == 'centre':
            p[:, 0] += centre[0] - p[:, 0].mean()
        else:
            p = bassval_followup.radial_positions(p, centre, target)
        if not np.all((p > 0) & (p < hall.dims)):
            raise ValueError('Outside hall')
        moved = {}
        with patch.object(geometry, 'positions', return_value=p):
            _, truth = render.render_scene(scene, {'kb': parts['kb']}, bass.SR, moved)
        yield target, label(truth, p), base['other_main'] + moved['bass_main'], moved['bass_main']


def main():
    import bass_position
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('setup', choices=['AB', 'ORTF', 'XY'])
    parser.add_argument('seed', type=int)
    args = parser.parse_args()
    scene = scenes.Scene(args.folder.name, setup=args.setup, seed=args.seed)
    provenance = input_identity(str(args.folder), None, algorithm_identity())
    provenance['scripts'] = {Path(p).name: file_digest(p) for p in
                             (__file__, bass_position.__file__, bassval_followup.__file__)}
    parts = stems.load_piece(str(args.folder), bass.SR)
    for target, truth, mix, isolated in controls(parts, scene):
        print(json.dumps(dict(scene=scene.as_dict(), target=target,
                              truth=truth,
                              mix=bass_position.measure(mix, parts['kb'][0]),
                              isolated=bass_position.measure(isolated) if isolated is not None else None,
                              provenance=provenance), allow_nan=False), flush=True)


if __name__ == '__main__':
    main()

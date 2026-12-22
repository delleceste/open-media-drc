---
name: install-filters
description: Install or update the room-correction filters on this playback box and optionally select a design - pull omdrc-801N, verify, install the BruteFIR configs and coefficients, switch design. Use when the user says "install the new filter", "get @fdw6-light on this box", "pull the filters" or names a published design to try. For updating the software itself use deploy-box.
---

# Install filters on this box

`/install-filters [@design]`. Asking for this authorizes the script below,
including its one `sudo cmake --install ... --component filters`, and, when a
design is named, switching to it (this briefly interrupts playback).

1. From the open-media-drc checkout run:
   ```sh
   scripts/install-filters.sh @design    # or without a design: install only
   ```
   It reads `host.cmake`, pulls the room repository, verifies every bundle,
   installs only filter data, compares it with the repository and selects the
   design. It neither rebuilds nor restarts any service. `--list` shows what is
   published; `--help` lists the options.
2. If the user named no design, do not pick one: show the list.
3. If the script is missing or lacks an option, the checkout is old:
   `git pull --rebase --autostash`, then retry.
4. Confirm with `omdrc status` and `omdrc design`.

## When it stops

| message | do |
|---|---|
| `has uncommitted changes` | show `git status` of the room repository and ask; never discard |
| pull is not a fast-forward | show both sides of the history and ask |
| `is not published` | the design was not pushed from the design machine; tell the user |
| `names a missing directory` | fix `OMDRC_SITE_DATA_DIRS` in `host.cmake`, or clone `https://github.com/delleceste/omdrc-801N` there |
| `NOTE: ... not in host.cmake` | offer to add the geometry to `GEOMETRIES`; edit only that line |
| verification failed | stop; never bypass it or copy files by hand |
| sudo needs a password | give the user the command to run with `!` |

Headroom warnings about 8.0 dB attenuation are known and do not block.

Report: room repository commit, designs installed, active geometry and design,
and whether DRC is on (when it is off the choice is saved for the next start).

# AW Watcher Ask Away

> **This repository is not developed any further.** Use
> [aw-watcher-afk-prompt](https://github.com/tobixen/aw-watcher-afk-prompt) by tobixen instead
> ([on PyPI](https://pypi.org/project/aw-watcher-afk-prompt/)): it asks what you were doing when you
> come back to your computer, and it is actively developed.
>
> Both come from [aw-watcher-ask-away](https://github.com/Jeremiah-England/aw-watcher-ask-away),
> created by [Jeremiah England](https://github.com/Jeremiah-England). The code here was adopted from
> it in September 2026, with its full history, and was never published as a package of its own.
> See *Origin and attribution* at the bottom. Thank you, Jeremiah.


[![PyPI - Version](https://img.shields.io/pypi/v/aw-watcher-ask-away.svg)](https://pypi.org/project/aw-watcher-ask-away)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/aw-watcher-ask-away.svg)](https://pypi.org/project/aw-watcher-ask-away)

---

This [ActivityWatch](https://activitywatch.net) "watcher" asks you what you were doing in a pop-up dialogue when you get back to your computer from an AFK (away from keyboard) break.

## Installation

```console
pipx install aw-watcher-ask-away
```

([Need to install `pipx` first?](https://pypa.github.io/pipx/installation/))

## Roadmap

Most of the improvements involve a more complicated pop-up window.

- Use `pyinstaller` or something for distribution to people who are not developers and know how to install things from PyPI.
  - Set up a website, probably with a GitHub organization.
- Handle calls better/stop asking what you were doing every couple minutes when in a call.
- See whether people would rather add data to AFK events instead of creating a separate bucket. Maybe make that an option/configurable.

## Contributing

Here are some helpful links:

- [How to create an ActivityWatch watcher](https://docs.activitywatch.net/en/latest/examples/writing-watchers.html).
- ["Manually tracking away/offline-time" forum discussion](https://forum.activitywatch.net/t/manually-tracking-away-offline-time/284)

Note: I am using this project to get experience with the `hatch` project manager.
I have never use it before and I'm probably doing some things wrong there.

## License

`aw-watcher-ask-away` is distributed under the terms of the [MIT](https://spdx.org/licenses/MIT.html) license.

## Origin and attribution

- **Original author:** Jeremiah England — https://github.com/Jeremiah-England/aw-watcher-ask-away
- **Original package:** https://pypi.org/project/aw-watcher-ask-away/ (0.0.2 – 0.0.6, 2023)
- **License:** MIT, © 2023 Jeremiah England — retained verbatim in `LICENSE`.
- **Adopted:** 2026-09-08 into the ActivityWatch organization, with full git history.
- **Why this one:** its `core.py` already handles the hard parts of AFK-return prompting —
  gap detection over squashed not-AFK events (so suspend/power-off count as away),
  overlap-ratio de-duplication against aw-server timestamp jitter, zero-length event
  filtering, and writing the rating as the block itself. Extending it beats rewriting it.
- **Related:** [bcbernardo/aw-watcher-ask](https://github.com/bcbernardo/aw-watcher-ask)
  — schedule-triggered ESM prompts via Zenity; a sibling approach to the same idea.

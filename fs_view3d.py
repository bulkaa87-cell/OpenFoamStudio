"""Alias of foamview.level (the shared package foamview of MeshFix Studio).

The «3D» view of OpenFOAM Studio and of MeshFix Studio is the package
foamview (see fs_shared.py and CLAUDE.md, «Mesh repair: one code for two
programs»): foamview.level is the chain of renderers (GPU, software
adapter, VTK, CPU), its probe in a child process and the Plotter;
foamview.viewport is the «3D» view widget with the look of the model;
foamview.qtwidget is the Qt widget that foamview draws into.
`import fs_view3d` gives the same module object as `import foamview.level`:
a test can monkeypatch it. Do not add code here; change the package and
move the pin.

This module also configures foamview.level for OpenFOAM Studio: the probe
cache in the folder «OpenFOAM Studio» (as before) and the 3D level that the
settings force (fs_settings.view3d_forced; FS_3D has priority).
"""

import sys

import fs_i18n  # noqa: F401  — first: the catalogues and the language of the program
import fs_settings
import fs_shared

_level = fs_shared.module("foamview.level")
_level.configure(app_name=fs_settings.APP_NAME,
                 forced=fs_settings.view3d_forced)
sys.modules[__name__] = _level

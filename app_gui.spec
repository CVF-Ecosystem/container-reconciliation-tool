# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

project = Path(SPECPATH)
a = Analysis(
    [str(project / "app_gui.py")],
    pathex=[str(project)],
    datas=[(str(project / "locales"), "locales")],
    hiddenimports=["babel.numbers", "openpyxl", "xlsxwriter"],
    excludes=["matplotlib", "scipy", "numpy.testing", "pytest", "streamlit", "plotly", "fastapi", "uvicorn"],
)
exe = EXE(
    PYZ(a.pure),
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="ContainerReconciliation_V5.7",
    console=False,
    upx=False,
)

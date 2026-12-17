"""Chinese tutorial. Notebook cells are shown from saved outputs."""

from __future__ import annotations

project = "YETI-MCP"
author = "YETI-MCP"
release = "0.10.0"

extensions = ["myst_nb", "sphinx_rtd_theme"]
nb_execution_mode = "off"
nb_execution_timeout = 0
myst_heading_anchors = 3
myst_enable_extensions = ["colon_fence", "deflist"]

exclude_patterns = [
    "_build",
    "requirements.txt",
    "**.ipynb_checkpoints",
    "run_reports/catalog.json",
]

language = "zh_CN"
templates_path = ["../_templates"]
html_static_path = ["../_static"]
html_css_files = ["yeti.css"]
html_context = {
    "other_lang_dir": "en",
    "other_lang_label": "English",
    "display_github": True,
    "github_user": "zjx-14",
    "github_repo": "YETI-MCP",
    "github_version": "main",
    "conf_py_path": "/docs/rtd/zh/",
}

html_theme = "sphinx_rtd_theme"
html_title = "YETI-MCP"
html_theme_options = {
    "navigation_depth": 2,
    "collapse_navigation": False,
    "prev_next_buttons_location": "both",
    "style_external_links": True,
}

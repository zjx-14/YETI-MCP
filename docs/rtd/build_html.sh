#!/bin/sh
# Build the English and Chinese tutorials into docs/build/html.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
OUT="$ROOT/docs/build/html"
PY="${YETI_DOCS_PYTHON:-python3}"
"$PY" -m sphinx -b html "$ROOT/docs/rtd" "$OUT/en"
"$PY" -m sphinx -b html "$ROOT/docs/rtd/zh" "$OUT/zh"
cat > "$OUT/index.html" <<'EOF'
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>YETI-MCP</title>
  <style>
    body { font-family: "Source Sans 3", "Segoe UI", sans-serif; margin: 4rem auto; max-width: 36rem; line-height: 1.5; color: #222; }
    a { color: #2980b9; }
    ul { padding-left: 1.2rem; }
  </style>
</head>
<body>
  <h1>YETI-MCP</h1>
  <p>Choose a tutorial language.</p>
  <p>Source: <a href="https://github.com/zjx-14/YETI-MCP">github.com/zjx-14/YETI-MCP</a></p>
  <ul>
    <li><a href="en/index.html">English</a></li>
    <li><a href="zh/index.html">Chinese</a></li>
  </ul>
</body>
</html>
EOF
echo "docs html: $OUT/index.html"

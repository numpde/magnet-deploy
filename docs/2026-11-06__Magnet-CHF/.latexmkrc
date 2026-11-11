# Automatically generate hover-enabled copies after successful XeLaTeX/Biber builds.
# %D is latexmk's actual PDF output (e.g. out/main.pdf).
$success_cmd = 'python3 scripts/citation_hover.py --source %D --bib references.bib';
